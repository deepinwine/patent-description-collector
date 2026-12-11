import base64
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import struct
import tempfile
import threading
import time
import unittest
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pyarrow as pa
import pyarrow.parquet as pq
import requests

from patent_collector.full_export import cost as co, download as dl, state as st

warnings.simplefilter('ignore', ResourceWarning)


def _b64(raw):
    return base64.b64encode(raw).decode()


class FakeGcs:
    """Local stand-in for the media-download endpoint: honours Range, sends GCS-style headers, can misbehave on demand."""

    def __init__(self):
        self.objects, self.ranges = {}, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                url = urlparse(self.path)
                obj = fake.objects.get(url.path.lstrip('/'))
                if obj is None:
                    self.send_error(404)
                    return
                if parse_qs(url.query).get('generation') != [str(obj['generation'])]:
                    self.send_error(404)
                    return
                data = obj['data']
                match = re.match(r'bytes=(\d+)-$', self.headers.get('Range') or '')
                start = int(match.group(1)) if match else 0
                fake.ranges.append((url.path, start))
                if obj.pop('wrong_range_once', False):
                    start = max(0, start - 10)
                headers = {'Content-Type': 'application/octet-stream', 'Accept-Ranges': 'bytes',
                           'x-goog-generation': str(obj['generation']),
                           'x-goog-hash': 'crc32c=%s,md5=%s' % (_b64(struct.pack('>I', obj['crc'])), _b64(obj['md5']))}
                if obj.pop('wrong_generation_once', False):
                    headers['x-goog-generation'] = str(obj['generation'] + 1)
                body = data[start:]
                if obj.pop('corrupt_once', False) and body:
                    body = bytes([body[0] ^ 0xFF]) + body[1:]
                self.send_response(206)
                self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, len(data) - 1, len(data)))
                self.send_header('Content-Length', str(len(body)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                cut = obj['cuts'].pop(0) if obj.get('cuts') else obj.pop('cut_after_once', None)
                trickle = obj.pop('trickle_once', None)  # (bytes at once, bytes per piece, seconds between pieces)
                sent = 0
                try:
                    while sent < len(body):
                        chunk = body[sent:sent + 65536]
                        if cut is not None and sent + len(chunk) > cut:
                            self.wfile.write(body[sent:cut])
                            sent = len(body)
                            break
                        if trickle and sent >= trickle[0]:
                            time.sleep(trickle[2])
                            chunk = body[sent:sent + trickle[1]]
                        self.wfile.write(chunk)
                        sent += len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                if cut is not None:
                    self.close_connection = True

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.session = requests.Session()

    def add(self, name, data, generation=7, **faults):
        self.objects[name] = dict(data=data, generation=generation, crc=_crc_int(data),
                                  md5=hashlib.md5(data).digest(), **faults)

    def object_url(self, bucket, name):
        return 'http://127.0.0.1:%d/%s' % (self.port, name)

    def warm_up(self):
        pass

    def close(self):
        self.server.shutdown()


def _crc_int(data):
    return struct.unpack('>I', __import__('google_crc32c').Checksum(data).digest())[0]


class FullExportDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        (self.tmp / '_meta').mkdir()
        self.gcs = FakeGcs()
        self.files = {}
        for i in range(3):
            table = pa.table({'publication_number': pa.array(['US%dB2' % i] * 5000), 'country_code': pa.array(['US'] * 5000),
                              'n': pa.array(list(range(5000)))}, metadata={'k': 'v%d' % i})
            path = self.tmp / ('src%d.parquet' % i)
            pq.write_table(table, path, compression='zstd', row_group_size=700)
            self.files['publications/x/part-%d.parquet' % i] = path.read_bytes()
            self.gcs.add('publications/x/part-%d.parquet' % i, self.files['publications/x/part-%d.parquet' % i])
        self.objects = [{'name': name, 'generation': 7, 'size': len(data), 'crc32c': _b64(struct.pack('>I', _crc_int(data))),
                         'md5Hash': _b64(hashlib.md5(data).digest()), 'timeCreated': '2026-12-10T12:57:31Z'}
                        for name, data in self.files.items()]

    def tearDown(self):
        self.gcs.close()
        shutil.rmtree(self.tmp, ignore_errors=True)  # /tmp is a tmpfs here: 50 MB objects must not stay in memory

    def build(self, hard_stop=200.0, **kwargs):
        model = co.CostModel(co.DEFAULT_PRICES)
        ledger = co.Ledger(self.tmp / '_meta' / 'ledger.jsonl')
        budget = co.BudgetTracker(model, ledger, hard_stop_usd=hard_stop)
        budget.set_undownloaded(sum(o['size'] for o in self.objects))
        state = st.State(self.tmp / '_meta' / 'state.sqlite')
        state.load_objects(self.objects)
        logs = []
        downloader = dl.Downloader(self.tmp, self.gcs, 'bucket', state, budget, log=logs.append,
                                   stop_file=self.tmp / '_meta' / 'STOP', **kwargs)
        return downloader, state, budget, logs

    def add_big_object(self):
        """A second object far larger than the checkpoint interval (32 MiB)."""
        big = 'publications/x/part-big.parquet'
        path = self.tmp / 'big.parquet'
        pq.write_table(pa.table({'t': pa.array([os.urandom(1000) for _ in range(50000)])}), path, compression='none')
        data = path.read_bytes()
        path.unlink()
        self.files[big] = data
        self.gcs.add(big, data)
        self.objects = self.objects[:1] + [{'name': big, 'generation': 7, 'size': len(data), 'crc32c': _b64(struct.pack('>I', _crc_int(data))),
                                            'md5Hash': _b64(hashlib.md5(data).digest()), 'timeCreated': '2026-12-10T12:57:31Z'}]
        return data

    def stop_past(self, downloader, name, offset):
        """STOP file hook: once ``offset`` bytes of ``name`` are on disk, the next check stops the run."""
        stop_file, part = self.tmp / '_meta' / 'STOP', self.tmp / (name + '.part')
        original = downloader._check_stopped

        def check_then_stop():
            original()
            if not stop_file.exists() and part.exists() and part.stat().st_size >= offset:
                stop_file.write_text('stop')
        return check_then_stop

    def download_with_signal_at_first_checkpoint(self, **options):
        """`full-export download` against the fake server; SIGTERM is sent once the big object passes its first checkpoint."""
        import argparse
        from patent_collector.full_export import cli
        (self.tmp / '_meta' / 'publications_objects.jsonl').write_text(''.join(json.dumps(o) + '\n' for o in self.objects), encoding='utf-8')
        logs, fired = [], []
        saved = cli.GcpRest, cli.check_egress_price, cli.log, cli.MIN_FREE_BYTES, dl.Downloader._checkpoint
        original = saved[4]

        def checkpoint_then_signal(downloader, name, *args):
            result = original(downloader, name, *args)
            if name.endswith('part-big.parquet') and not fired:
                fired.append(name)
                os.kill(os.getpid(), signal.SIGTERM)
            return result

        cli.GcpRest = lambda *_, **__: self.gcs
        cli.check_egress_price = lambda model, root: {'used_usd_per_gib': model.prices['gcs_egress_per_gib'], 'tier': 'Asia',
                                                      'exit_country': 'JP', 'source': 'test'}
        cli.log = logs.append
        cli.MIN_FREE_BYTES = 0  # /tmp may have less than 20 GiB free
        dl.Downloader._checkpoint = checkpoint_then_signal
        try:
            code = cli.download(argparse.Namespace(root=str(self.tmp), bucket='bucket', credentials=None, project=None,
                                                   budget_usd=250.0, reserve_usd=50.0, tune=[1, 2], tune_seconds=60, max_mbps=None,
                                                   max_rounds=3, **options))
        finally:
            cli.GcpRest, cli.check_egress_price, cli.log, cli.MIN_FREE_BYTES, dl.Downloader._checkpoint = saved
        return code, '\n'.join(logs)

    def assertAllVerified(self, state, wire_exact=True):
        rows = state.all()
        self.assertEqual([r['state'] for r in rows], ['verified'] * len(self.objects), [(r['name'], r['state'], r['error']) for r in rows])
        for row in rows:
            self.assertEqual((self.tmp / row['name']).read_bytes(), self.files[row['name']])
            self.assertFalse((self.tmp / (row['name'] + '.part')).exists())
            self.assertEqual(row['rows'], 50000 if row['name'].endswith('part-big.parquet') else 5000)
            self.assertTrue(row['schema_hash'])
        wire = sum(r['wire_bytes'] for r in rows)
        expected = sum(o['size'] for o in self.objects)
        self.assertEqual(wire, expected) if wire_exact else self.assertGreaterEqual(wire, expected)

    def test_plain_download_keeps_files_byte_identical(self):
        downloader, state, budget, _ = self.build(workers=2)
        result = downloader.run()
        self.assertEqual(result['unfinished'], 0)
        self.assertAllVerified(state)
        self.assertFalse(budget.stop_event.is_set())

    def test_interrupted_stream_is_resumed_with_a_range_request(self):
        first = 'publications/x/part-0.parquet'
        self.gcs.objects[first]['cut_after_once'] = 10000
        saved, dl.CHUNK_BYTES = dl.CHUNK_BYTES, 4096  # the small objects are only 17 KB; one read is one chunk
        try:
            downloader, state, budget, _ = self.build(workers=1)
            downloader.run()
        finally:
            dl.CHUNK_BYTES = saved
        self.assertEqual(state.get(first)['state'], 'verified')
        self.assertEqual((self.tmp / first).read_bytes(), self.files[first])
        # the retry starts after the chunks that were kept; only the chunk being read when the stream broke is fetched again
        self.assertEqual([start for name, start in self.gcs.ranges if name == '/' + first], [0, 8192])
        self.assertEqual(state.get(first)['wire_bytes'], 17168)

    def test_cut_stream_carries_on_from_what_was_already_kept(self):
        big = 'publications/x/part-big.parquet'
        self.add_big_object()
        self.gcs.objects[big]['cut_after_once'] = 40 << 20
        downloader, state, budget, logs = self.build(workers=1)
        downloader.run()
        self.assertAllVerified(state)
        starts = sorted(set(start for name, start in self.gcs.ranges if name == '/' + big))
        self.assertEqual(starts, [0, 40 << 20])  # the retry starts where the first request was cut, not where the object began

    def test_wrong_content_range_is_never_appended(self):
        first = 'publications/x/part-0.parquet'
        self.gcs.objects[first]['cut_after_once'] = 10000
        self.gcs.objects[first]['wrong_range_once'] = True
        downloader, state, budget, logs = self.build(workers=1)
        downloader.run()
        self.assertAllVerified(state, wire_exact=False)

    def test_corrupted_body_is_detected_and_refetched(self):
        self.gcs.objects['publications/x/part-1.parquet']['corrupt_once'] = True
        downloader, state, budget, logs = self.build(workers=1)
        downloader.run()
        self.assertAllVerified(state, wire_exact=False)
        self.assertTrue(any('CRC32C/MD5 mismatch' in line for line in logs))

    def test_generation_mismatch_fails_the_object_instead_of_writing(self):
        self.gcs.objects['publications/x/part-2.parquet']['wrong_generation_once'] = True
        downloader, state, budget, logs = self.build(workers=1)
        downloader.run()
        self.assertAllVerified(state)
        self.assertTrue(any('x-goog-generation' in line for line in logs), logs)

    def test_crawling_connection_is_dropped_and_asked_again(self):
        big = 'publications/x/part-big.parquet'
        self.add_big_object()
        self.gcs.objects[big]['trickle_once'] = (1 << 20, 16 << 10, 0.2)  # 1 MiB at once, then 16 KiB every 0.2 s
        saved, dl.SLOW_BYTES, dl.SLOW_SECONDS = (dl.SLOW_BYTES, dl.SLOW_SECONDS), 256 << 10, 1
        try:
            downloader, state, budget, logs = self.build(workers=1)
            started = time.monotonic()
            downloader.run()
            elapsed = time.monotonic() - started
        finally:
            dl.SLOW_BYTES, dl.SLOW_SECONDS = saved
        self.assertAllVerified(state)  # what the crawling connection delivered was kept, nothing was fetched twice
        starts = [start for name, start in self.gcs.ranges if name == '/' + big]
        self.assertEqual((starts[0], len(starts)), (0, 2), starts)
        self.assertGreaterEqual(starts[1], 1 << 20)  # the new connection carries on from there
        self.assertTrue(any('asking again' in line for line in logs), logs)
        self.assertLess(elapsed, 15)  # instead of sitting on the crawling connection

    def test_cuts_do_not_exhaust_the_attempts_while_the_object_makes_progress(self):
        big = 'publications/x/part-big.parquet'
        self.add_big_object()
        self.gcs.objects[big]['cuts'] = [10 << 20] * 5  # every request is cut after 10 MiB
        downloader, state, budget, logs = self.build(workers=1, max_attempts=3)
        downloader.run()
        self.assertAllVerified(state)
        self.assertGreaterEqual(state.get(big)['requests'], 5)  # more requests than the attempt limit
        self.assertFalse(any('giving up' in line for line in logs), logs)

    def test_stop_file_mid_download_then_resume_after_restart(self):
        big = 'publications/x/part-big.parquet'
        data = self.add_big_object()
        downloader, state, budget, _ = self.build(workers=1)
        downloader._check_stopped = self.stop_past(downloader, big, 40 << 20)  # some MiB past the periodic checkpoint
        result = downloader.run()
        self.assertEqual(result['stop_reason'], 'STOP file present')
        partial = state.get(big)
        self.assertEqual(partial['state'], 'pending')
        self.assertTrue(40 << 20 <= partial['bytes_done'] < len(data), partial['bytes_done'])  # what arrived since the checkpoint is kept
        self.gcs.ranges.clear()
        # a brand-new process: new state connection, new downloader, the database is all it knows
        state = st.State(self.tmp / '_meta' / 'state.sqlite')
        downloader = dl.Downloader(self.tmp, self.gcs, 'bucket', state, budget, workers=1, log=lambda *_: None)
        budget.stop_event.clear()
        downloader.run()
        rows = {r['name']: r for r in state.all()}
        self.assertEqual(rows[big]['state'], 'verified')
        self.assertEqual((self.tmp / big).read_bytes(), data)
        self.assertIn(('/' + big, partial['bytes_done']), self.gcs.ranges)
        self.assertEqual(rows[big]['wire_bytes'], len(data))  # so no byte was fetched twice

    def test_restart_keeps_what_earlier_runs_already_paid_for(self):
        import datetime
        from patent_collector.full_export import cli
        self.add_big_object()
        (self.tmp / '_meta' / 'publications_objects.jsonl').write_text(''.join(json.dumps(o) + '\n' for o in self.objects), encoding='utf-8')
        downloader, state, budget, _ = self.build(workers=1)
        downloader._check_stopped = self.stop_past(downloader, 'publications/x/part-big.parquet', 40 << 20)
        downloader.run()
        self.assertGreater(budget.wire_bytes, 40 << 20)
        budget.add_cloud_objects(sum(o['size'] for o in self.objects), datetime.datetime.fromisoformat('2026-12-10T12:57:31+00:00'))
        before = budget.buckets()
        budget.ledger.append(type='note', stage='node_probe', node='some node', bytes=123)  # probe traffic lives only in the ledger
        model, ledger, tracker, state, objects = cli.context(self.tmp, None, 250.0, 50.0)
        tracker.set_undownloaded(sum(r['size'] - r['bytes_done'] for r in state.all() if r['state'] != 'verified'))  # as `download` does
        after = tracker.buckets()
        per_byte = model.prices['gcs_egress_per_gib'] / co.GIB
        self.assertEqual(tracker.wire_bytes, budget.wire_bytes + 123)
        self.assertAlmostEqual(after['incurred'] + after['undownloaded'] + after['storage'],
                               before['incurred'] + before['undownloaded'] + before['storage'] + 123 * per_byte, delta=1e-6)

    def test_signal_ends_the_download_instead_of_starting_another_round(self):
        from patent_collector.full_export import cli
        self.add_big_object()
        code, logs = self.download_with_signal_at_first_checkpoint(workers=1)
        self.assertEqual(code, cli.EXIT_STOPPED)
        self.assertIn('STOP requested: signal 15', logs)  # sent to the process, seen by the downloader
        self.assertIn('stopped: signal 15', logs)
        self.assertNotIn('round 1:', logs)
        row = st.State(self.tmp / '_meta' / 'state.sqlite').get('publications/x/part-big.parquet')
        self.assertEqual(row['state'], 'pending')
        self.assertTrue(0 < row['bytes_done'] < row['size'])

    def test_signal_ends_the_thread_timing_as_well(self):
        from patent_collector.full_export import cli
        self.add_big_object()
        code, logs = self.download_with_signal_at_first_checkpoint(workers=None)
        self.assertEqual(code, cli.EXIT_STOPPED)
        self.assertNotIn('tune: 2 thread(s)', logs)
        self.assertNotIn('downloading with', logs)

    def test_budget_hard_stop_blocks_the_download(self):
        downloader, state, budget, _ = self.build(workers=2)
        budget._enforce()
        # 100 TiB undownloaded at $0.12/GiB can never fit under $200
        budget.set_undownloaded(100 << 40)
        self.assertTrue(budget.stop_event.is_set())
        downloader.run()
        self.assertEqual(sum(b['n'] for b in state.counts().values() if True), 3)
        self.assertEqual(state.counts()['pending']['n'], 3)
        self.assertEqual(self.gcs.ranges, [])

    def test_state_database_uses_wal(self):
        downloader, state, budget, _ = self.build()
        mode = state.conn.execute('PRAGMA journal_mode').fetchone()['journal_mode']
        self.assertEqual(mode, 'wal')


class BudgetBucketTests(unittest.TestCase):
    def test_buckets_are_disjoint_and_sum_to_the_projection(self):
        import datetime
        model = co.CostModel(co.DEFAULT_PRICES)
        ledger = co.Ledger(pathlib.Path(tempfile.mkdtemp()) / 'ledger.jsonl')
        tracker = co.BudgetTracker(model, ledger, hard_stop_usd=200.0)
        created = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)
        tracker.add_cloud_objects(1024 * co.GIB, created)
        tracker.set_undownloaded(1024 * co.GIB)
        before = tracker.buckets()
        self.assertAlmostEqual(before['undownloaded'], 1024 * 0.12, places=6)
        self.assertAlmostEqual(before['incurred'], model.storage_usd(1024 * co.GIB, 3600), places=6)
        tracker.reserve('a', 300 * co.GIB)
        tracker.progress('a', 100 * co.GIB)
        moved = tracker.buckets()
        self.assertAlmostEqual(moved['incurred'] - before['incurred'], 100 * co.GIB / co.GIB * 0.12, places=6)
        self.assertAlmostEqual(moved['reserved'], 200 * co.GIB / co.GIB * 0.12, places=6)
        self.assertAlmostEqual(moved['undownloaded'], (1024 - 300) * 0.12, places=6)
        self.assertAlmostEqual(tracker.projected(), sum(moved.values()), places=6)
        tracker.release('a', 200 * co.GIB)
        back = tracker.buckets()
        self.assertAlmostEqual(back['reserved'], 0.0)
        self.assertAlmostEqual(back['undownloaded'], (1024 - 300 + 200) * 0.12, places=6)

    def test_budget_gate_blocks_and_records(self):
        model = co.CostModel(co.DEFAULT_PRICES)
        ledger = co.Ledger(pathlib.Path(tempfile.mkdtemp()) / 'ledger.jsonl')
        budget = co.Budget(ledger, model, budget_usd=250.0, reserve_usd=50.0)
        self.assertEqual(budget.hard_stop_usd, 200.0)
        self.assertEqual(budget.check('export', {'storage': 2.5}, step_max_usd=0.0, record=True), 2.5)
        with self.assertRaises(co.BudgetExceeded):
            budget.check('download', {'incurred': 2.5, 'undownloaded': 198.0})
        self.assertEqual([r['decision'] for r in ledger.read() if r['type'] == 'gate'], ['allow', 'block'])


if __name__ == '__main__':
    unittest.main()


class VerifyHelperTests(unittest.TestCase):
    def test_schema_normalisation_ignores_nullability_and_list_field_names(self):
        from patent_collector.full_export import verify as vf
        fields = [{'name': 'a', 'type': 'STRING', 'mode': 'NULLABLE'},
                  {'name': 'd', 'type': 'INTEGER', 'mode': 'NULLABLE'},
                  {'name': 't', 'type': 'RECORD', 'mode': 'REPEATED',
                   'fields': [{'name': 'text', 'type': 'STRING', 'mode': 'NULLABLE'},
                              {'name': 'truncated', 'type': 'BOOLEAN', 'mode': 'NULLABLE'}]}]
        from_google = pa.schema([pa.field('a', pa.string(), nullable=False), pa.field('d', pa.int64()),
                                 pa.field('t', pa.list_(pa.field('element', pa.struct([('text', pa.string()), ('truncated', pa.bool_())]), nullable=False)))])
        self.assertEqual(vf.schema_difference(fields, from_google), [])
        renamed = pa.schema([pa.field('a', pa.string()), pa.field('d', pa.int64()),
                             pa.field('t', pa.list_(pa.field('list', pa.struct([('text', pa.string()), ('truncated', pa.int64())]))))])
        self.assertEqual(len(vf.schema_difference(fields, renamed)), 1)

    def test_coverage_sql_marks_repeated_columns_as_nonempty_lists(self):
        from patent_collector.full_export import verify as vf
        sql = vf.coverage_sql([{'name': 'a', 'type': 'STRING', 'mode': 'NULLABLE'},
                               {'name': 't', 'type': 'RECORD', 'mode': 'REPEATED'}])
        self.assertIn('count(*) FILTER (WHERE "a" IS NOT NULL) AS "a"', sql)
        self.assertIn('count(*) FILTER (WHERE len("t") > 0) AS "t"', sql)
        self.assertNotIn('%', sql)

    def test_duckdb_stats_on_real_parquet(self):
        from patent_collector.full_export import verify as vf
        with tempfile.TemporaryDirectory() as d:
            data = pathlib.Path(d)
            pq.write_table(pa.table({'country_code': ['US', 'CN', None],
                                     'publication_number': ['US1B2', 'CN1A', None],
                                     'description_localized': [[{'text': 'abc', 'language': 'en', 'truncated': False}], [], [{'text': '', 'language': 'en', 'truncated': False}]],
                                     'claims_localized': [[], [{'text': 'claim', 'language': 'en', 'truncated': False}], None],
                                     'title_localized': [['x'], [], None],
                                     'abstract_localized': [[], None, []],
                                     'publication_date': pa.array([100, None, 200], type=pa.int64())}), data / 'a.parquet')
            stats = vf.duckdb_stats(data, [{'name': 'country_code', 'type': 'STRING', 'mode': 'NULLABLE'}], effective_text=True)
            rows = {r['country_code']: r for r in stats['by_office']['rows']}
            self.assertEqual(rows['US']['records'], 1)
            self.assertEqual(rows['US']['with_description_entry'], 1)
            effective = {r['country_code']: r for r in stats['effective_text_by_office']['rows']}
            self.assertEqual(effective['US']['with_description_text'], 1)
            self.assertEqual(effective['(null)']['with_description_text'], 0)  # entry exists but the text is empty
            self.assertEqual(effective['CN']['with_claims_text'], 1)
