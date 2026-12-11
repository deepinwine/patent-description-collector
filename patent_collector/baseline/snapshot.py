"""The snapshot manifest of a run: what exactly a profile, a sample or a search index was computed from.

The rows of a Parquet shard are in the order the export wrote them, so a locator (shard, row group, row in the group)
only means something for one content of that shard. The manifest therefore pins the identity of every shard (name, size,
CRC32C, MD5, generation) from the export's object list, and records the state of the profile database, the code, the
rules and the dependencies. Products that carry locators quote ``snapshot_id`` and the shard checksum next to them
(``locator_key``); ``verify`` compares the disk with the manifest later and names what moved.
"""
import base64
import csv
import datetime
import gzip
import hashlib
import io
import json
import pathlib
import platform
import random
import subprocess
import sys

import duckdb
import google_crc32c
from importlib.metadata import version as package_version

from ..profile.common import data_dir, load_json, save_json

SCHEMA = 'patent-collector/snapshot/1'
SHARD_TABLE = 'snapshot_shards.csv.gz'
MANIFEST = 'snapshot_manifest.json'
SHARD_COLUMNS = ('shard', 'bytes', 'crc32c', 'md5', 'generation', 'mtime_ns')
META_FILES = ('acceptance.json', 'acceptance_duckdb.json', 'acceptance_files.json', 'file_checksum_cache.json', 'ledger.jsonl',
              'publications_export.json', 'publications_objects.jsonl', 'schema.json', 'table_metadata.json', 'status.json',
              'prices.json', 'export_totals.json')
PRODUCTS = ('REPORT.md', 'data_profile.json', 'acceptance_from_profile.json', 'resources.json', 'extract_summary.json',
            'sizes_summary.json', 'title_abstract_index_evaluation.json')
PACKAGES = ('duckdb', 'pyarrow', 'google-crc32c', 'lxml', 'pypdf', 'google-cloud-bigquery', 'requests')


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


# ---- hashes -----------------------------------------------------------------------------------
def sha256_file(path, chunk=8 << 20):
    digest = hashlib.sha256()
    with pathlib.Path(path).open('rb') as fh:
        for block in iter(lambda: fh.read(chunk), b''):
            digest.update(block)
    return digest.hexdigest()


def checksums_file(path, chunk=8 << 20):
    """(CRC32C, MD5) of a file, as the base64 strings Cloud Storage uses."""
    crc, md5 = google_crc32c.Checksum(b''), hashlib.md5()
    with pathlib.Path(path).open('rb') as fh:
        for block in iter(lambda: fh.read(chunk), b''):
            crc.update(block)
            md5.update(block)
    return base64.b64encode(crc.digest()).decode(), base64.b64encode(md5.digest()).decode()


def file_state(path, base=None):
    """Path, size and SHA-256 of a file; the path is written relative to ``base`` when given."""
    path = pathlib.Path(path)
    return dict(path=str(path.relative_to(base)) if base else str(path), bytes=path.stat().st_size, sha256=sha256_file(path))


def file_states(paths, base=None):
    return [file_state(path, base) for path in sorted(paths) if path.exists()]


# ---- shards -----------------------------------------------------------------------------------
def shard_rows(root):
    """Every shard as the export recorded it (``_meta/publications_objects.jsonl``), with the state of the local file."""
    data = data_dir(root)
    cache = load_json(root / '_meta' / 'file_checksum_cache.json') or {}
    rows = []
    for line in (root / '_meta' / 'publications_objects.jsonl').read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        name = pathlib.PurePosixPath(item['name']).name
        path = data / name
        present = path.exists()
        stat = path.stat() if present else None
        rows.append(dict(shard=name, bytes=int(item['size']), crc32c=item.get('crc32c') or '', md5=item.get('md5Hash') or '',
                         generation=str(item.get('generation') or ''),
                         mtime_ns=(cache.get(item['name']) or [None, None])[1] if item['name'] in cache else (
                             stat.st_mtime_ns if stat else None),
                         local_bytes=stat.st_size if stat else None, present=present))
    rows.sort(key=lambda row: row['shard'])
    return rows


def snapshot_id(rows):
    """Digest of the ordered shard identities: the same shards in the same state always give the same id."""
    digest = hashlib.sha256()
    for row in sorted(rows, key=lambda row: row['shard']):
        digest.update(f"{row['shard']}\t{row['bytes']}\t{row['crc32c']}\t{row['md5']}\t{row['generation']}\n".encode())
    return digest.hexdigest()


def write_shard_table(rows, path):
    """Shard identities as a gzip CSV whose header time is fixed, so the file is reproducible byte for byte."""
    buffer = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=buffer, mtime=0) as gz:
        with io.TextIOWrapper(gz, encoding='utf-8', newline='') as text:
            writer = csv.DictWriter(text, fieldnames=SHARD_COLUMNS, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
    pathlib.Path(path).write_bytes(buffer.getvalue())
    return dict(path=pathlib.Path(path).name, sha256=hashlib.sha256(buffer.getvalue()).hexdigest(), rows=len(rows),
                columns=list(SHARD_COLUMNS))


def read_shard_table(path):
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as text:
        return list(csv.DictReader(text))


def shard_table_of(manifest, manifest_path):
    return {row['shard']: row for row in read_shard_table(pathlib.Path(manifest_path).parent / manifest['shards']['table']['path'])}


def locator_key(manifest, manifest_path, shard):
    """What has to travel with a locator: the snapshot it was computed on and the identity of the shard it points into.
    ``manifest_path`` may also be the already loaded shard table (a dict keyed by shard name)."""
    table = manifest_path if isinstance(manifest_path, dict) else shard_table_of(manifest, manifest_path)
    row = table[shard]
    return dict(snapshot_id=manifest['snapshot_id'], shard=shard, bytes=int(row['bytes']), crc32c=row['crc32c'])


# ---- code, profile, devices -------------------------------------------------------------------
def git(repo, *args):
    # only line ends are cut: the leading space of `` M path`` lines of ``status --porcelain`` has to stay
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=True).stdout.rstrip('\n')


def code_state(repo):
    """The commit, its tags and what is not committed. Remote addresses are left out: they may carry tokens."""
    repo = pathlib.Path(repo)
    version = next(line.split("'")[1] for line in (repo / 'patent_collector' / '__init__.py').read_text(encoding='utf-8').splitlines()
                   if line.startswith('__version__'))
    return dict(repo=str(repo), commit=git(repo, 'rev-parse', 'HEAD'), branch=git(repo, 'rev-parse', '--abbrev-ref', 'HEAD'),
                tags_at_head=git(repo, 'tag', '--points-at', 'HEAD').split(),
                tags={name: git(repo, 'rev-parse', name + '^{commit}') for name in git(repo, 'tag', '-l').split()},
                uncommitted=[line[3:] for line in git(repo, 'status', '--porcelain').splitlines()], version=version)


def profile_state(out, hash_db=True):
    """The profile database as it rests on disk, opened read-only: its identity, size and what it says about itself."""
    db = pathlib.Path(out) / 'profile.duckdb'
    before = db.stat()
    con = duckdb.connect(str(db), read_only=True)
    try:
        state = dict(extract_meta=dict(con.execute('SELECT key, value FROM extract_meta').fetchall()),
                     docs_rows=con.execute('SELECT count(*) FROM docs').fetchone()[0],
                     tables=dict(con.execute('SELECT table_name, estimated_size FROM duckdb_tables()').fetchall()))
    finally:
        con.close()
    after = db.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RuntimeError('the profile database changed while it was being read: something is writing to it')
    wal = pathlib.Path(str(db) + '.wal')
    state.update(path=str(db), bytes=after.st_size, mtime_ns=after.st_mtime_ns, wal_present=wal.exists(),
                 sha256=sha256_file(db) if hash_db else None)
    return state


def device_of(path):
    """Mount point and physical device of a path, from findmnt and lsblk."""
    info = json.loads(subprocess.run(['findmnt', '-J', '-T', str(path), '-o', 'TARGET,SOURCE,FSTYPE,UUID'], capture_output=True,
                                     text=True, check=True).stdout)['filesystems'][0]
    tree = json.loads(subprocess.run(['lsblk', '-J', '-o', 'NAME,KNAME,TYPE,SERIAL,MODEL,UUID'], capture_output=True, text=True,
                                     check=True).stdout)['blockdevices']
    source = pathlib.Path(info['source']).name
    stack = [(node, node) for node in tree]
    device = disk = None
    while stack:
        node, top = stack.pop(0)
        if node.get('kname') == source:
            device, disk = node, top
        stack[0:0] = [(child, top) for child in node.get('children', [])]
    if device is None:
        return dict(mount=info['target'], source=info['source'], fstype=info['fstype'], uuid=info.get('uuid'), disk=None)
    return dict(mount=info['target'], source=info['source'], fstype=info['fstype'], uuid=info.get('uuid'),
                disk=dict(name=disk.get('kname'), serial=disk.get('serial'), model=disk.get('model'), uuid=disk.get('uuid'),
                          partition=device.get('kname'), partition_uuid=device.get('uuid')))


def dependencies():
    return dict(python=platform.python_version(), implementation=platform.python_implementation(),
                packages={name: package_version(name) for name in PACKAGES})


def rule_counts(path):
    """Code rules by confidence, keyword rules apart."""
    counts = {}
    with open(path, newline='', encoding='utf-8') as text:
        for row in csv.DictReader(text):
            key = 'keyword' if row['scheme'] == 'keyword' else f"code:{row['confidence']}"
            counts[key] = counts.get(key, 0) + 1
    return counts


# ---- build ------------------------------------------------------------------------------------
def build(root, out, repo, seed, commands=(), hash_db=True):
    """Write the manifest, the shard table and the frozen dependency list into ``out``; returns the manifest."""
    root, out, repo = pathlib.Path(root), pathlib.Path(out), pathlib.Path(repo)
    out.mkdir(parents=True, exist_ok=True)
    rows = shard_rows(root)
    missing = [row['shard'] for row in rows if not row['present']]
    if missing:
        raise SystemExit(f'{len(missing)} shards of the export are missing on disk, the first being {missing[0]}')
    export = load_json(root / '_meta' / 'publications_export.json') or {}
    acceptance = load_json(root / '_meta' / 'acceptance.json') or {}
    profile = root / 'profile'
    code = code_state(repo)
    manifest = dict(
        schema=SCHEMA, created_at=now(), snapshot_id=snapshot_id(rows), random_seed=seed, data_root=str(root),
        export_id=export.get('export_id'),
        export=dict(job_id=export.get('job_id'), bucket=export.get('bucket'), finished_at=export.get('finished_at'),
                    source_table=export.get('source_table')),
        shards=dict(count=len(rows), bytes=sum(row['bytes'] for row in rows),
                    rows=int((acceptance.get('parquet') or {}).get('rows_total') or 0),
                    table=write_shard_table(rows, out / SHARD_TABLE),
                    identity='name, size, CRC32C and MD5 as the export recorded them (_meta/publications_objects.jsonl)',
                    order='the row number of a document depends on the content of its shard: a locator is valid only for '
                          'a shard with exactly this checksum'),
        acceptance=dict(generated_at=acceptance.get('generated_at'),
                        files={key: value for key, value in (acceptance.get('files') or {}).items() if not isinstance(value, list)},
                        cost_usd=acceptance.get('cost_usd'), traffic=acceptance.get('traffic')),
        meta=[dict(name=name, **file_state(root / '_meta' / name, root)) for name in META_FILES
              if (root / '_meta' / name).exists()],      # path relative to the data root, as verify and the drill read it
        profile=dict(database=profile_state(profile, hash_db),
                     products=file_states([profile / name for name in PRODUCTS] + sorted((profile / 'csv').glob('*.csv')), profile),
                     run=load_json(profile / 'resources.json') or {}),
        code=dict(code, rules_py_sha256=sha256_file(repo / 'patent_collector' / 'profile' / 'rules.py')),
        rules=dict(products=file_states([profile / 'csv' / name for name in ('screening_rules.csv', 'cis_direction_codes.csv',
                                                                             'semiconductor_composition.csv')], profile),
                   counts=rule_counts(profile / 'csv' / 'screening_rules.csv')),
        dependencies=dependencies(),
        devices=dict(data=device_of(root), profile=device_of(profile), code=device_of(repo), drill=None),
        commands=list(commands),
        paths=dict(shards=str(data_dir(root)), meta=str(root / '_meta'), profile=str(profile), repo=str(repo),
                   manifest=str(out / MANIFEST)))
    save_json(out / MANIFEST, manifest)
    frozen = subprocess.run([sys.executable, '-m', 'pip', 'freeze', '--local'], capture_output=True, text=True).stdout
    (out / 'dependencies.freeze.txt').write_text(frozen, encoding='utf-8')
    return manifest


# ---- verify -----------------------------------------------------------------------------------
def verify(root, repo, manifest_path, checksums='sample', sample=20, hash_db=False):
    """Compare the disk with the manifest and name what moved. Reads only; ``checksums`` is none, sample or all."""
    root, repo, manifest = pathlib.Path(root), pathlib.Path(repo), load_json(manifest_path)
    rows = shard_rows(root)
    table = shard_table_of(manifest, manifest_path)
    data = data_dir(root)
    present = [row for row in rows if row['present']]
    chosen = {'none': [], 'all': [row['shard'] for row in present],
              'sample': sorted(random.Random(manifest['random_seed']).sample([row['shard'] for row in present],
                                                                            min(sample, len(present))))}[checksums]
    expected = {row['shard']: row for row in rows}
    bad = []
    for name in chosen:
        crc, md5 = checksums_file(data / name)
        if crc != expected[name]['crc32c'] or (expected[name]['md5'] and md5 != expected[name]['md5']):
            bad.append(name)
    report = dict(manifest=str(manifest_path), snapshot_id=manifest['snapshot_id'], checked_at=now(),
                  shards=dict(count=len(rows), count_ok=len(rows) == manifest['shards']['count'],
                              identity_ok=snapshot_id(rows) == manifest['snapshot_id'],
                              missing=[row['shard'] for row in rows if not row['present']],
                              size_mismatch=[row['shard'] for row in present if row['local_bytes'] != row['bytes']],
                              mtime_changed=[row['shard'] for row in present
                                             if table.get(row['shard'], {}).get('mtime_ns') not in (None, '', str(row['mtime_ns']))],
                              checksums=checksums, checksums_checked=len(chosen), checksum_mismatch=bad))
    profile = root / 'profile'
    saved = manifest['profile']['database']
    state = profile_state(profile, hash_db=False) if (profile / 'profile.duckdb').exists() else None
    report['profile'] = dict(
        present=state is not None,
        bytes_ok=bool(state and state['bytes'] == saved['bytes']),
        mtime_ok=bool(state and state['mtime_ns'] == saved['mtime_ns']),
        wal_present=bool(state and state['wal_present']),
        extract_meta_ok=bool(state and state['extract_meta'] == saved['extract_meta']),
        docs_rows_ok=bool(state and state['docs_rows'] == saved['docs_rows']))
    if state and hash_db and saved['sha256']:
        report['profile']['sha256_ok'] = sha256_file(profile / 'profile.duckdb') == saved['sha256']
    current = {item['path']: item for item in file_states([profile / item['path'] for item in manifest['profile']['products']], profile)}
    report['profile']['products_changed'] = [item['path'] for item in manifest['profile']['products']
                                             if item['path'] not in current or current[item['path']]['sha256'] != item['sha256']]
    current = {item['path']: item for item in file_states([root / item['path'] for item in manifest['meta']], root)}
    report['meta_changed'] = [item['path'] for item in manifest['meta']
                              if item['path'] not in current or current[item['path']]['sha256'] != item['sha256']]
    code = code_state(repo)
    report['code'] = dict(commit=code['commit'], commit_ok=code['commit'] == manifest['code']['commit'],
                          uncommitted=code['uncommitted'], tags_at_head=code['tags_at_head'])
    report['ok'] = (all(report['shards'][key] for key in ('count_ok', 'identity_ok'))
                    and all(report['profile'][key] for key in ('bytes_ok', 'mtime_ok', 'extract_meta_ok', 'docs_rows_ok'))
                    and not any(report['shards'][key] for key in ('missing', 'size_mismatch', 'mtime_changed', 'checksum_mismatch'))
                    and not report['profile']['products_changed'] and not report['meta_changed'])
    return report
