"""Dispatch disjoint patent shards and accept finished SQLite snapshots on the storage host."""

import argparse
from contextlib import closing
import fcntl
from hashlib import file_digest
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

from . import bulk, tasks

NAME = re.compile(r'shard_\d{4}')
STATES = {'finished', 'finished_with_gaps'}
REMOTE = re.compile(r'(?:[\w.-]+@)?[\w.-]+')
REMOTE_PATH = re.compile(r'/[\w./-]+')


def digest(path):
    with path.open('rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def expected(input_file, count, task_hash):
    numbers = input_file.read_text().splitlines()
    if len(numbers) != count or len(set(numbers)) != count or tasks.task_digest(numbers) != task_hash:
        raise ValueError('Task publication list does not match its manifest')
    return set(numbers)


def dispatch(root, selection, output):
    """Run with the local collector stopped, then restart reservation-aware workers."""
    workspace = root/'work'
    manifest = json.loads((workspace/'shards_manifest.json').read_text())
    chosen = bulk.parse_shard_selection(selection, manifest['shard_count'])
    reservations = root/'hpc-reservations'
    reservations.mkdir(exist_ok=True)
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with (reservations/'dispatch.lock').open('a') as lock, tempfile.TemporaryDirectory(dir=output.parent) as temp:
        fcntl.flock(lock, fcntl.LOCK_EX)
        batch = Path(temp)/'job'
        batch.mkdir()
        entries = []
        for index in chosen:
            shard = manifest['shards'][index-1]
            name = shard['name']
            if not NAME.fullmatch(name):
                raise ValueError('Invalid shard name')
            if (workspace/name).exists() or (root/'parquet'/name).exists() or (reservations/name).exists():
                raise ValueError(f'{name} already started or assigned')
            source = workspace/shard['txt_file']
            expected(source, shard['count'], shard['sha256'])
            shutil.copyfile(source, batch/(name+'.txt'))
            entries.append({k: shard[k] for k in ('name','count','sha256')})
        (batch/'job.json').write_text(json.dumps(entries, indent=2)+'\n')
        # Reserve before publishing the job. A crash here leaves parked shards, never overlapping work.
        for entry in entries:
            (reservations/entry['name']).write_text(json.dumps(entry)+'\n')
        batch.rename(output)
    return len(entries)


def sqlite_publications(database):
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite quick_check failed')
        return {row[0] for row in db.execute('SELECT publication FROM patents')}


def validate_delivery(database):
    """An assigned number alone is not evidence that its download succeeded."""
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        total, done, empty, blocked = db.execute("""
            SELECT count(*), count(*) FILTER (WHERE p.status='complete'),
                   count(*) FILTER (WHERE p.status='complete' AND length(trim(coalesce(d.description_text,'')))=0),
                   count(*) FILTER (WHERE p.status!='complete' AND
                      (a.outcome='blocked' OR a.http_status IN (301,302,303,307,308,403,429,503)))
            FROM patents p LEFT JOIN attempts a ON a.id=(
                SELECT max(id) FROM attempts WHERE publication=p.publication)
            LEFT JOIN documents d ON d.id=(
                SELECT max(id) FROM documents WHERE publication=p.publication)
        """).fetchone()
        if not done or empty or blocked:
            raise ValueError(f'Unsafe delivery: {done}/{total} complete, {empty} empty, {blocked} blocked')
        return done


def upload(remote, inbox, name, package):
    if not REMOTE.fullmatch(remote) or not REMOTE_PATH.fullmatch(inbox) or '..' in Path(inbox).parts:
        raise ValueError('Use an SSH host alias and absolute inbox path')
    opts = ['-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=15']
    # Names and inbox have conservative character allowlists. A directory is visible only after all files arrive.
    stage = subprocess.check_output(['ssh',*opts,remote,'mktemp','-d',inbox+'/.incoming.XXXXXXXX'],text=True).strip()
    if not REMOTE_PATH.fullmatch(stage) or not stage.startswith(inbox+'/.incoming.'):
        raise ValueError('Invalid staging path returned by receiver')
    subprocess.run(['scp',*opts,str(package/'patents.sqlite3'),str(package/'receipt.json'),f'{remote}:{stage}/'],
                   check=True)
    target = f'{inbox}/{name}'
    # A lost ACK after promotion is resolved by comparing the existing receipt, without overwriting it.
    command = (f'if mv -T -n {stage} {target} && test ! -d {stage}; then exit 0; fi; '
               f'cmp -s {stage}/receipt.json {target}/receipt.json && '
               f'rm -f {stage}/receipt.json {stage}/patents.sqlite3 && rmdir {stage}')
    subprocess.run(['ssh',*opts,remote,command],check=True)


def run_shard(job, scratch, slot, slots, remote, inbox, outbox=None, *, one_shard=False, only=None):
    entries = json.loads((job/'job.json').read_text())
    if only is not None:
        entries = [row for row in entries if row['name'] == only]
        if len(entries) != 1 or slots != 1 or not one_shard:
            raise ValueError("Ambiguous recovery assignment")
    if not 1 <= slot <= slots <= 64:
        raise ValueError('Require 1 <= slot <= slots <= 64')
    if bool(outbox) == bool(remote) or bool(remote) != bool(inbox):
        raise ValueError('Use --outbox for coordinator pull, or --remote and --inbox for SSH push')
    if outbox:
        outbox.mkdir(parents=True, exist_ok=True)
    scratch.mkdir(parents=True, exist_ok=True)
    pause = scratch/'PAUSED-access'
    for entry in entries[slot-1::slots]:
        name = entry['name']
        if not NAME.fullmatch(name):
            raise ValueError('Invalid shard name')
        if pause.exists():
            return 75
        ack = scratch/(name+'.sent')
        if ack.exists():
            if ack.read_text() != entry['sha256']:
                raise ValueError(f'Scratch belongs to a different assignment: {name}')
            continue
        task = job/(name+'.txt')
        want = expected(task, entry['count'], entry['sha256'])
        with (scratch/(name+'.lock')).open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if outbox and (outbox/name/'receipt.json').exists():
                receipt = json.loads((outbox/name/'receipt.json').read_text())
                if any(receipt.get(k) != v for k,v in entry.items()):
                    raise ValueError(f'Conflicting outbox result: {name}')
                ack.write_text(entry['sha256'])
                continue
            work = scratch/name
            database = work/'patents.sqlite3'
            progress = work/'progress.json'
            state = json.loads(progress.read_text())['state'] if progress.exists() else ''
            if state == 'paused_access_limit':
                pause.touch()
                return 75
            if state not in STATES:
                command = [sys.executable,'-m','patent_collector','batch','--workspace',str(work),
                           '--delay','5','--retry-rounds','2','--max-access-pauses','1',
                           '--max-network-pauses','2','--no-save-html','--strict-kind-code']
                if not database.exists():
                    command += ['--input', str(task)]
                with subprocess.Popen(command) as process:
                    try:
                        while process.poll() is None:
                            state = json.loads(progress.read_text()).get('state') if progress.exists() else None
                            if state == 'paused_access_limit':
                                pause.touch()
                            if pause.exists():
                                # No new dispatches. Let the worker commit its block and deadline.
                                try:
                                    process.wait(timeout=5)
                                except subprocess.TimeoutExpired:
                                    process.terminate()
                                return 75
                            time.sleep(2)
                    finally:
                        if process.poll() is None:
                            process.terminate()
                state = json.loads(progress.read_text())['state'] if progress.exists() else ''
                if state == 'paused_access_limit':
                    pause.touch()
                    return 75
                if process.returncode or state not in STATES:
                    return process.returncode or 1
            if sqlite_publications(database) != want:
                raise ValueError(f'Wrong publication set in {name}')
            try:
                validate_delivery(database)
            except ValueError as exc:
                pause.write_text(f'{name}: {exc}\n')
                print(str(exc), file=sys.stderr, flush=True)
                return 75
            # Reuse the frozen payload across retries, including after a lost SSH acknowledgement.
            package = work/'transfer'
            if not (package/'receipt.json').exists():
                package.mkdir(exist_ok=True)
                payload = package/'patents.sqlite3'
                with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)) as source,                      closing(sqlite3.connect(payload)) as copy:
                    source.backup(copy)
                receipt = dict(entry, state=state, sqlite_sha256=digest(payload))
                (package/'receipt.tmp').write_text(json.dumps(receipt,sort_keys=True)+'\n')
                (package/'receipt.tmp').replace(package/'receipt.json')
            if outbox:
                package.rename(outbox/name)
            else:
                upload(remote, inbox, name, package)
            ack.write_text(entry['sha256'])
            shutil.rmtree(work)
            if one_shard:
                break
    return 0


def receive(root, name, inbox, snapshot):
    from .warehouse import build
    if not NAME.fullmatch(name):
        raise ValueError('Invalid shard name')
    marker = root/'hpc-reservations'/name
    with marker.open() as reservation:
        fcntl.flock(reservation, fcntl.LOCK_EX)
        entry = json.load(reservation)
        batch = inbox/name
        receipt = json.loads((batch/'receipt.json').read_text())
        if any(receipt.get(k) != v for k,v in entry.items()) or receipt.get('state') not in STATES:
            raise ValueError('Receipt does not match its reservation')
        db = batch/'patents.sqlite3'
        if digest(db) != receipt.get('sqlite_sha256'):
            raise ValueError('Result checksum mismatch')
        manifest = json.loads((root/'work'/'shards_manifest.json').read_text())
        shard = next(s for s in manifest['shards'] if s['name']==name)
        want = expected(root/'work'/shard['txt_file'], entry['count'], entry['sha256'])
        if sqlite_publications(db) != want:
            raise ValueError('Result publication set mismatch')
        validate_delivery(db)
        work = root/'work'/name
        output = root/'parquet'/name
        work.mkdir(exist_ok=True)
        durable = work/'patents.sqlite3'
        if durable.exists() and digest(durable) != receipt['sqlite_sha256']:
            raise ValueError('Refusing to overwrite a different local checkpoint')
        if (output/'patents.duckdb').is_file():
            return {'already_exported': name}
        if not durable.exists():
            temporary = work/'patents.receiving'
            shutil.copyfile(db, temporary)
            if digest(temporary) != receipt['sqlite_sha256']:
                raise ValueError('Copy checksum mismatch')
            temporary.replace(durable)
        # Warehouse writes the readiness marker (patents.duckdb) last.
        if output.exists():
            output.rename(output.with_name(name+f'.incomplete-{time.time_ns()}'))
        return build(work, snapshot, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command',required=True)
    send = sub.add_parser('dispatch')
    send.add_argument('--root',type=Path,required=True)
    send.add_argument('--shards',required=True)
    send.add_argument('--output',type=Path,required=True)
    worker = sub.add_parser('run')
    for arg in ('job','scratch'):
        worker.add_argument('--'+arg,type=Path,required=True)
    for arg in ('slot','slots'):
        worker.add_argument('--'+arg,type=int,required=True)
    for arg in ('remote','inbox'):
        worker.add_argument('--'+arg)
    worker.add_argument('--outbox',type=Path)
    accept = sub.add_parser('receive')
    for arg in ('root','inbox','snapshot'):
        accept.add_argument('--'+arg,type=Path,required=True)
    accept.add_argument('shard')
    a = parser.parse_args()
    if a.command == 'dispatch':
        print(json.dumps({'shards':dispatch(a.root.resolve(),a.shards,a.output.resolve())}))
    elif a.command == 'run':
        sys.exit(run_shard(a.job.resolve(),a.scratch.resolve(),a.slot,a.slots,a.remote,a.inbox,a.outbox.resolve() if a.outbox else None))
    else:
        print(json.dumps(receive(a.root.resolve(),a.shard,a.inbox.resolve(),a.snapshot.resolve())))


if __name__ == '__main__':
    main()
