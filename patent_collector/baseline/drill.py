"""Recovery drill: restore a seeded sample of every asset into an isolated directory and prove the copies are usable.

Assets and what "usable" means for each:

* shards -- a fixed-seed sample is copied, its CRC32C / MD5 recomputed, the Parquet file opened, and publication numbers
  are read back through the locators of the *restored* profile database;
* metadata -- a sample of the export's ``_meta`` files, compared by SHA-256 with the manifest;
* rules -- the code is restored from Git (``git archive`` of the manifest's commit) into the isolated directory, its rule
  table is regenerated there and compared with the profile's ``screening_rules.csv``;
* profile database -- copied while nothing writes to it (no write-ahead log, size and time unchanged across the copy),
  hashed against the manifest, opened read-only and checked against the profile's own statistics.

The drill never writes to the source and refuses to restore into a directory that already holds a restore.
"""
import csv
import importlib.util
import io
import pathlib
import random
import shutil
import subprocess
import tarfile
import time

import duckdb
import pyarrow.parquet as pq

from . import snapshot as sn

COPIED_PRODUCTS = ('REPORT.md', 'data_profile.json', 'acceptance_from_profile.json', 'resources.json', 'extract_summary.json',
                   'sizes_summary.json', 'title_abstract_index_evaluation.json')
COPIED_CSV = ('field_candidates.csv', 'screening_rules.csv', 'cis_direction_codes.csv', 'semiconductor_composition.csv',
              'cis_directions.csv', 'documents_by_country.csv', 'field_sizes.csv')
RULE_KEY = ('rule_id', 'field', 'tier', 'scheme', 'prefix', 'era', 'title', 'excluded', 'basis', 'version', 'confidence', 'scope')


class Step:
    """One step of the drill: what was done, whether it passed, and how long it took."""

    def __init__(self, report, name):
        self.report, self.detail, self.clock = report, report['steps'].setdefault(name, dict(ok=True)), time.monotonic()

    def __enter__(self):
        return self.detail

    def __exit__(self, *_):
        self.detail.update(seconds=round(time.monotonic() - self.clock, 1))
        self.report['ok'] = self.report['ok'] and self.detail['ok']


def copy(source, target):
    """Copy one file; returns (bytes, seconds)."""
    clock = time.monotonic()
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return target.stat().st_size, round(time.monotonic() - clock, 1)


def load_rules(path):
    """The rule module of the restored tree, executed on its own (it imports nothing from the package)."""
    spec = importlib.util.spec_from_file_location('restored_rules', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rule_rows(module):
    """The rule table a rule module writes, as tuples of strings."""
    con = duckdb.connect(':memory:')
    try:
        module.load(con)
        return [tuple(str(value) for value in row) for row in
                con.execute(f"SELECT {', '.join(RULE_KEY)} FROM rules ORDER BY rule_id").fetchall()]
    finally:
        con.close()


def csv_rule_rows(path):
    """The profile's rule table as tuples, in rule-id order: the file itself is exported by field and tier."""
    with open(path, newline='', encoding='utf-8') as text:
        rows = [tuple(row[key] for key in RULE_KEY) for row in csv.DictReader(text)]
    return sorted(rows, key=lambda row: int(row[0]))


def run(root, manifest_path, dest, shards=20, rules=20, meta=10, per_shard=5, skip_db=False):
    """Restore into ``dest/restore``; returns the report, which is also written to ``dest/drill_report.json``."""
    root, dest = pathlib.Path(root), pathlib.Path(dest)
    manifest = sn.load_json(manifest_path)
    rng = random.Random(manifest['random_seed'])
    table = sn.shard_table_of(manifest, manifest_path)
    out = dest / 'restore'
    if out.exists():
        raise SystemExit(f'{out} already holds a restore: the drill restores into a new directory (move it away first)')
    out.mkdir(parents=True)
    devices = dict(source=sn.device_of(root), target=sn.device_of(dest))
    source_disk, target_disk = devices['source']['disk'] or {}, devices['target']['disk'] or {}
    report = dict(schema=sn.SCHEMA, manifest=str(manifest_path), snapshot_id=manifest['snapshot_id'], seed=manifest['random_seed'],
                  started_at=sn.now(), ok=True, steps={}, dest=str(dest), restore=str(out), devices=devices,
                  independent_medium=any(source_disk.get(key) != target_disk.get(key) for key in ('serial', 'uuid')))
    data, profile = sn.data_dir(root), root / 'profile'

    with Step(report, 'shards') as step:
        chosen = sorted(rng.sample(sorted(table), min(shards, len(table))))
        step.update(sample=chosen, restored=0, bytes=0, row_groups=0, checksum_mismatch=[], unreadable=[])
        for name in chosen:
            size, _ = copy(data / name, out / data.name / name)
            crc, md5 = sn.checksums_file(out / data.name / name)
            if crc != table[name]['crc32c'] or (table[name]['md5'] and md5 != table[name]['md5']):
                step['checksum_mismatch'].append(name)
            try:
                parquet = pq.ParquetFile(out / data.name / name)
            except Exception as error:  # noqa: BLE001 -- the drill reports what cannot be opened
                step['unreadable'].append(dict(shard=name, error=str(error)[:200]))
                continue
            step['restored'] += 1
            step['bytes'] += size
            step['row_groups'] += parquet.metadata.num_row_groups
        step['ok'] = step['restored'] == len(chosen) and not step['checksum_mismatch'] and not step['unreadable']

    with Step(report, 'metadata') as step:
        saved = {item['path']: item for item in manifest['meta']}
        chosen = sorted(rng.sample(sorted(saved), min(meta, len(saved))))
        step.update(sample=chosen, bytes=0, changed=[])
        for name in chosen:
            step['bytes'] += copy(root / name, out / name)[0]
            if sn.sha256_file(out / name) != saved[name]['sha256']:
                step['changed'].append(name)
        step['ok'] = not step['changed']

    with Step(report, 'rules') as step:
        code = out / 'repo'
        archive = subprocess.run(['git', '-C', manifest['paths']['repo'], 'archive', '--format=tar', manifest['code']['commit']],
                                 capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(code, filter='data')        # only regular files and directories, inside ``code``
        step['code_commit'] = manifest['code']['commit']
        step['copied'] = []
        for name in COPIED_CSV:
            if (profile / 'csv' / name).exists():
                copy(profile / 'csv' / name, out / 'profile' / 'csv' / name)
                step['copied'].append(f'csv/{name}')
        for name in COPIED_PRODUCTS:
            if (profile / name).exists():
                copy(profile / name, out / 'profile' / name)
                step['copied'].append(name)
        saved = {item['path']: item['sha256'] for item in manifest['profile']['products'] + manifest['rules']['products']}
        step['products_changed'] = [name for name in step['copied'] if sn.sha256_file(out / 'profile' / name) != saved[name]]
        # the rule table regenerated from the restored code, compared with the profile's own table
        regenerated = rule_rows(load_rules(code / 'patent_collector' / 'profile' / 'rules.py'))
        recorded = csv_rule_rows(out / 'profile' / 'csv' / 'screening_rules.csv')
        step.update(rules_in_restored_code=len(regenerated), rules_in_profile=len(recorded))
        index = rng.sample(range(min(len(regenerated), len(recorded))), min(rules, min(len(regenerated), len(recorded))))
        step['sampled_rule_ids'] = sorted(identifier + 1 for identifier in index)
        step['rule_mismatch'] = [identifier + 1 for identifier in index if regenerated[identifier] != recorded[identifier]]
        step['ok'] = (len(regenerated) == len(recorded) and regenerated == recorded and not step['rule_mismatch']
                      and not step['products_changed'])

    with Step(report, 'profile database') as step:
        if skip_db:
            step.update(skipped=True, note='skipped on request')
        else:
            db = profile / 'profile.duckdb'
            wal = pathlib.Path(str(db) + '.wal')
            before = db.stat()
            step['wal_present_at_copy'] = wal.exists()
            if wal.exists():                           # copied along, so the restored file replays what was not checkpointed
                copy(wal, out / 'profile' / wal.name)
            size, seconds = copy(db, out / 'profile' / 'profile.duckdb')
            after = db.stat()
            step.update(bytes=size, copy_seconds=seconds,
                        source_unchanged_across_copy=(before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns))
            digest = sn.sha256_file(out / 'profile' / 'profile.duckdb')
            step.update(sha256=digest, matches_manifest=digest == manifest['profile']['database']['sha256'])
            con = duckdb.connect(str(out / 'profile' / 'profile.duckdb'), read_only=True)
            try:
                step['docs_rows'] = con.execute('SELECT count(*) FROM docs').fetchone()[0]
                step['extract_meta'] = dict(con.execute('SELECT key, value FROM extract_meta').fetchall())
                step['tables'] = con.execute('SELECT count(*) FROM duckdb_tables()').fetchone()[0]
                step['field_counts'] = dict(con.execute('SELECT field, documents FROM field_counts').fetchall())
            finally:
                con.close()
            with open(out / 'profile' / 'csv' / 'field_candidates.csv', newline='', encoding='utf-8') as text:
                recorded = {row['field']: int(row['documents']) for row in csv.DictReader(text)}
            saved = manifest['profile']['database']
            step['ok'] = (step['source_unchanged_across_copy'] and step['matches_manifest'] and step['field_counts'] == recorded
                          and step['docs_rows'] == saved['docs_rows'] and step['extract_meta'] == saved['extract_meta'])

    with Step(report, 'read back') as step:
        if skip_db or not report['steps']['profile database']['ok']:
            step.update(skipped=True, note='needs the restored profile database')
        else:
            chosen = report['steps']['shards']['sample']
            con = duckdb.connect(str(out / 'profile' / 'profile.duckdb'), read_only=True)
            try:
                located = {}
                for shard, number, group, row in con.execute(
                        f"SELECT shard, publication_number, row_group, row_in_group FROM docs WHERE shard IN "
                        f"({', '.join('?' * len(chosen))}) ORDER BY shard, row_group, row_in_group", chosen).fetchall():
                    if len(located.setdefault(shard, [])) < per_shard:
                        located[shard].append((number, group, row))
            finally:
                con.close()
            step.update(publication_numbers=0, wrong=[], missing_shard=[shard for shard in chosen if not located.get(shard)])
            for shard in chosen:
                parquet = pq.ParquetFile(out / data.name / shard)
                for number, group, row in located.get(shard, []):
                    found = parquet.read_row_group(group, columns=['publication_number']).column(0)[row].as_py()
                    step['publication_numbers'] += 1
                    if found != number:
                        step['wrong'].append(dict(shard=shard, row_group=group, row_in_group=row, expected=number, found=found))
            step['ok'] = step['publication_numbers'] > 0 and not step['wrong'] and not step['missing_shard']
            step['locator_keys'] = [sn.locator_key(manifest, table, shard) for shard in chosen[:3]]

    report.update(finished_at=sn.now(), bytes_restored=sum(step.get('bytes', 0) for step in report['steps'].values()))
    sn.save_json(dest / 'drill_report.json', report)
    return report
