import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest
import warnings

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from patent_collector.baseline import drill, snapshot as sn
from patent_collector.profile import rules as rl

warnings.simplefilter('ignore', ResourceWarning)

LINUX_TOOLS = shutil.which('findmnt') and shutil.which('lsblk') and shutil.which('git')
NUMBERS = [['US-0000001-A', 'US-0000002-A'], ['CN-0000003-A'], ['JP-0000004-A', 'KR-0000005-A', 'EP-0000006-A']]
SHARD = 'part-{:012d}.parquet'


def write_shard(path, numbers, filler=b''):
    pq.write_table(pa.table(dict(publication_number=numbers)), path)
    if filler:
        with open(path, 'ab') as fh:              # bytes Parquet never looks at: the size changes, the rows do not
            fh.write(filler)


def fake_root(root):
    """A data directory in miniature: three shards, the export's metadata, and a profile database with locators."""
    data = root / 'publications' / 'TEST'
    (root / '_meta').mkdir(parents=True)
    data.mkdir(parents=True)
    for index, numbers in enumerate(NUMBERS):
        write_shard(data / SHARD.format(index), numbers)
    objects, cache = [], {}
    for path in sorted(data.glob('*.parquet')):
        crc, md5 = sn.checksums_file(path)
        objects.append(dict(name=f'publications/TEST/{path.name}', generation=str(1796907452300000 + len(objects)),
                            size=str(path.stat().st_size), md5Hash=md5, crc32c=crc))
        cache[objects[-1]['name']] = [path.stat().st_size, path.stat().st_mtime_ns, True]
    meta = root / '_meta'
    (meta / 'publications_export.json').write_text(json.dumps(dict(export_id='TEST', job_id='job_TEST', bucket='bucket',
                                                                 finished_at='2026-12-10T13:01:49+00:00')), encoding='utf-8')
    (meta / 'publications_objects.jsonl').write_text(''.join(json.dumps(item) + '\n' for item in objects), encoding='utf-8')
    (meta / 'file_checksum_cache.json').write_text(json.dumps(cache), encoding='utf-8')
    (meta / 'schema.json').write_text('[]', encoding='utf-8')
    (meta / 'acceptance.json').write_text(json.dumps(dict(generated_at='x', parquet=dict(rows_total=6), files={})), encoding='utf-8')
    profile = root / 'profile'
    (profile / 'csv').mkdir(parents=True)
    con = duckdb.connect(str(profile / 'profile.duckdb'))
    con.execute('CREATE TABLE docs (publication_number VARCHAR, shard VARCHAR, row_group INTEGER, row_in_group INTEGER)')
    for index, numbers in enumerate(NUMBERS):
        for row, number in enumerate(numbers):
            con.execute('INSERT INTO docs VALUES (?, ?, 0, ?)', [number, SHARD.format(index), row])
    con.execute("CREATE TABLE extract_meta AS SELECT * FROM (VALUES ('shards', '3'), ('shard_set', 'abc'), ('query', 'def')) AS t(key, value)")
    con.execute("CREATE TABLE field_counts AS SELECT * FROM (VALUES ('semiconductor', 4), ('cis', 2)) AS t(field, documents)")
    rl.load(con)                                   # the rule table lives in the profile database and is exported from it
    for name in ('screening_rules.csv', 'cis_direction_codes.csv'):
        con.execute(f"COPY (SELECT * FROM rules ORDER BY field, tier, rule_id) TO '{profile / 'csv' / name}' (FORMAT CSV, HEADER)")
    con.close()
    (profile / 'csv' / 'field_candidates.csv').write_text('field,documents\nsemiconductor,4\ncis,2\n', encoding='utf-8')
    (profile / 'csv' / 'documents_by_country.csv').write_text('country,documents\nUS,2\n', encoding='utf-8')
    (profile / 'REPORT.md').write_text('# report\n', encoding='utf-8')
    (profile / 'data_profile.json').write_text('{}', encoding='utf-8')


def fake_repo(repo):
    """A Git repository holding the version file and the real rule table, with one commit and one tag; returns the commit."""
    (repo / 'patent_collector' / 'profile').mkdir(parents=True)
    (repo / 'patent_collector' / '__init__.py').write_text("__version__ = '9.9.9'\n", encoding='utf-8')
    shutil.copyfile(rl.__file__, repo / 'patent_collector' / 'profile' / 'rules.py')

    def git(*args):
        return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()
    git('init', '-q')
    git('config', 'user.name', 'Test')
    git('config', 'user.email', 'test@example.invalid')
    git('add', '--', 'patent_collector')
    git('commit', '-q', '-m', 'baseline')
    git('tag', '-a', 'v9.9.9', '-m', 'baseline')
    return git('rev-parse', 'HEAD')


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.root = self.tmp / 'data'
        fake_root(self.root)
        self.repo = self.tmp / 'repo'
        self.commit = fake_repo(self.repo)
        self.out = self.tmp / 'p0'
        self.manifest_path = self.out / sn.MANIFEST

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self):
        return sn.build(self.root, self.out, self.repo, 20261211, ['python -m patent_collector profile all'], hash_db=True)

    def test_snapshot_pins_every_shard_and_binds_locators_to_it(self):
        manifest = self.build()
        self.assertEqual((manifest['shards']['count'], manifest['shards']['rows']), (3, 6))
        self.assertEqual(manifest['snapshot_id'], sn.snapshot_id(sn.shard_rows(self.root)))
        self.assertEqual((manifest['code']['commit'], manifest['code']['tags_at_head'], manifest['code']['version']),
                         (self.commit, ['v9.9.9'], '9.9.9'))
        self.assertEqual(manifest['rules']['counts'], {'code:high': 278, 'code:medium': 10, 'keyword': 18})
        self.assertEqual(len(manifest['meta']), 5)
        self.assertEqual(manifest['profile']['database']['docs_rows'], 6)
        self.assertEqual(manifest['profile']['database']['sha256'], sn.sha256_file(self.root / 'profile' / 'profile.duckdb'))
        table = sn.shard_table_of(manifest, self.manifest_path)
        key = sn.locator_key(manifest, self.manifest_path, SHARD.format(1))
        self.assertEqual(key, dict(snapshot_id=manifest['snapshot_id'], shard=SHARD.format(1),
                                   bytes=int(table[SHARD.format(1)]['bytes']), crc32c=table[SHARD.format(1)]['crc32c']))
        self.assertEqual(sorted(item['path'] for item in manifest['profile']['products'])[:2],
                         ['REPORT.md', 'csv/cis_direction_codes.csv'])
        # the shard table is reproducible: building it again gives the same bytes, and so the same snapshot id
        again = self.tmp / 'again'
        rebuilt = sn.build(self.root, again, self.repo, 20261211, hash_db=False)
        self.assertEqual((again / sn.SHARD_TABLE).read_bytes(), (self.out / sn.SHARD_TABLE).read_bytes())
        self.assertEqual(rebuilt['snapshot_id'], manifest['snapshot_id'])
        self.assertIsNone(rebuilt['profile']['database']['sha256'])

    def test_verify_passes_on_unchanged_data_and_names_what_moved(self):
        self.build()
        report = sn.verify(self.root, self.repo, self.manifest_path, 'all')
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['shards']['checksums_checked'], 3)
        shard = self.root / 'publications' / 'TEST' / SHARD.format(1)
        # the same rows with one more byte at the end: the size gives it away
        write_shard(shard, NUMBERS[1], filler=b'x')
        report = sn.verify(self.root, self.repo, self.manifest_path, 'none')
        self.assertFalse(report['ok'])
        self.assertEqual(report['shards']['size_mismatch'], [shard.name])
        # other rows padded to the same size: only the checksum notices
        recorded = int(sn.shard_table_of(json.loads(self.manifest_path.read_text(encoding='utf-8')), self.manifest_path)[shard.name]['bytes'])
        write_shard(shard, ['CN-9999999-A'])
        write_shard(shard, ['CN-9999999-A'], filler=b'\0' * (recorded - shard.stat().st_size))
        report = sn.verify(self.root, self.repo, self.manifest_path, 'all')
        self.assertEqual((report['shards']['size_mismatch'], report['shards']['checksum_mismatch']), ([], [shard.name]))
        self.assertEqual(report['shards']['checksums_checked'], 3)
        # a changed product and a changed database are named as well
        write_shard(shard, NUMBERS[1])
        (self.root / 'profile' / 'REPORT.md').write_text('# changed\n', encoding='utf-8')
        con = duckdb.connect(str(self.root / 'profile' / 'profile.duckdb'))
        con.execute('CREATE TABLE extra AS SELECT 1')
        con.close()
        report = sn.verify(self.root, self.repo, self.manifest_path, 'none', hash_db=True)
        self.assertEqual(report['profile']['products_changed'], ['REPORT.md'])
        self.assertFalse(report['profile']['sha256_ok'])      # the content moved, even where the file size did not
        self.assertFalse(report['profile']['mtime_ok'])
        self.assertTrue(report['code']['commit_ok'])          # the code itself has not moved

    def test_command_line_runs_snapshot_verify_and_drill(self):
        import contextlib
        import io
        import sys
        from patent_collector import cli
        arguments = ['snapshot', '--root', str(self.root), '--out', str(self.tmp / 'cli'), '--repo', str(self.repo), '--no-hash-db',
                     '--record-command', 'python -m patent_collector profile all']
        def run(argv):
            saved, sys.argv = sys.argv, ['patent_collector', 'baseline', *argv]
            try:
                with contextlib.redirect_stdout(io.StringIO()) as captured:
                    code = cli.main()
            finally:
                sys.argv = saved
            return code, captured.getvalue()
        code, output = run(arguments)
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)['shards'], 3)
        self.assertEqual(json.loads((self.tmp / 'cli' / sn.MANIFEST).read_text(encoding='utf-8'))['commands'],
                         ['python -m patent_collector profile all'])
        manifest = str(self.tmp / 'cli' / sn.MANIFEST)
        self.assertEqual(run(['verify', '--root', str(self.root), '--manifest', manifest, '--checksums', 'all'])[0], 0)
        self.assertEqual(run(['drill', '--root', str(self.root), '--manifest', manifest, '--dest', str(self.tmp / 'cli-drill'),
                              '--shards', '1', '--meta', '1', '--skip-db'])[0], 0)
        # a product changed after the snapshot: verify names it and returns 1, and so does the drill
        (self.root / 'profile' / 'REPORT.md').write_text('# moved\n', encoding='utf-8')
        code, output = run(['verify', '--root', str(self.root), '--manifest', manifest, '--checksums', 'none'])
        self.assertEqual((code, json.loads(output)['profile']['products_changed']), (1, ['REPORT.md']))
        code, output = run(['drill', '--root', str(self.root), '--manifest', manifest, '--dest', str(self.tmp / 'cli-drill2'),
                            '--shards', '1', '--meta', '1', '--skip-db'])
        self.assertEqual((code, json.loads(output)['steps']['rules']['products_changed']), (1, ['REPORT.md']))

    @unittest.skipUnless(LINUX_TOOLS, 'needs findmnt, lsblk and git')
    def test_drill_restores_a_seeded_sample_and_reads_documents_back(self):
        manifest = self.build()
        dest = self.tmp / 'drill'
        report = drill.run(self.root, self.manifest_path, dest, shards=2, rules=30, meta=2, per_shard=5)
        self.assertTrue(report['ok'], json.dumps(report, ensure_ascii=False, default=str))
        steps = report['steps']
        self.assertEqual((len(steps['shards']['sample']), steps['shards']['restored']), (2, 2))
        self.assertEqual(steps['read back']['publication_numbers'],
                         sum(len(NUMBERS[int(name[5:17])]) for name in steps['shards']['sample']))
        self.assertEqual(steps['read back']['wrong'], [])
        self.assertEqual(steps['rules']['rules_in_restored_code'], 306)
        self.assertEqual(steps['profile database']['matches_manifest'], True)
        self.assertEqual(steps['profile database']['field_counts'], {'semiconductor': 4, 'cis': 2})
        self.assertEqual(steps['metadata']['sample'], sorted(steps['metadata']['sample']))
        self.assertTrue((dest / 'restore' / 'repo' / 'patent_collector' / 'profile' / 'rules.py').exists())
        self.assertTrue((dest / 'drill_report.json').exists())
        self.assertEqual(steps['read back']['locator_keys'][0]['snapshot_id'], manifest['snapshot_id'])
        # the same seed picks the same sample again, in a fresh directory
        again = drill.run(self.root, self.manifest_path, self.tmp / 'drill2', shards=2, rules=30, meta=2)
        self.assertEqual((again['steps']['shards']['sample'], again['steps']['metadata']['sample'], again['steps']['rules']['sampled_rule_ids']),
                         (steps['shards']['sample'], steps['metadata']['sample'], steps['rules']['sampled_rule_ids']))
        # restoring into a directory that already holds a restore is refused
        with self.assertRaises(SystemExit):
            drill.run(self.root, self.manifest_path, dest)
        # a shard silently replaced by other rows of the same size is caught by its checksum
        victim = self.root / 'publications' / 'TEST' / steps['shards']['sample'][0]
        size = victim.stat().st_size
        write_shard(victim, ['XX-0000000-A'])
        write_shard(victim, ['XX-0000000-A'], filler=b'\0' * (size - victim.stat().st_size))
        broken = drill.run(self.root, self.manifest_path, self.tmp / 'drill3', shards=2, skip_db=True)
        self.assertFalse(broken['ok'])
        self.assertEqual(broken['steps']['shards']['checksum_mismatch'], [victim.name])
        self.assertTrue(broken['steps']['profile database']['skipped'] and broken['steps']['read back']['skipped'])


if __name__ == '__main__':
    unittest.main()
