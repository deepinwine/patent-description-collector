import gzip
import json
import pathlib
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from patent_collector import bq_pull, bulk, cli, network, pdf_text, runner, store
from test_batch_and_web import make_patent_html


class LargeScaleStorageTests(unittest.TestCase):
    def test_two_level_sharded_html_and_pdf_and_no_save_html(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            ws1 = root / 'ws-sharded'
            raw_html = make_patent_html('US1234567B2', title='Sharded HTML Test')
            client = Mock()
            client.request.return_value = (0, 200, raw_html, '')
            info = runner.init_custom_workspace(ws1, [('US1234567B2', 'a.txt', 1, {})])
            with patch.object(pdf_text, 'fetch_pdf_bytes', return_value=b'%PDF-1.4\nsharded'):
                rc = runner.collect_publications(
                    workspace=ws1,
                    db_path=info['database'],
                    publications=['US1234567B2'],
                    active_publications=['US1234567B2'],
                    task_name='ALL',
                    dataset_id=info['dataset_id'],
                    delay=0,
                    retry_rounds=0,
                    download_pdf=True,
                    save_html=True,
                    save_page_meta=True,
                    transport_factory=lambda: client,
                    quiet=True,
                )
            self.assertEqual(rc, 0)
            html_files = list((ws1 / 'html').rglob('*.html.gz'))
            pdf_files = list((ws1 / 'pdf').rglob('*.pdf'))
            self.assertEqual(len(html_files), 1)
            self.assertEqual(len(pdf_files), 1)
            # Verify 2-level nested directories: html/<2>/<2>/<file>
            rel_html = html_files[0].relative_to(ws1).parts
            rel_pdf = pdf_files[0].relative_to(ws1).parts
            self.assertEqual(len(rel_html), 4)
            self.assertEqual(len(rel_pdf), 4)
            self.assertEqual(len(rel_html[1]), 2)
            self.assertEqual(len(rel_html[2]), 2)

            # Test --no-save-html: no html directory created, document still saved & merges cleanly
            ws2 = root / 'ws-no-html'
            info2 = runner.init_custom_workspace(ws2, [('US1234567B2', 'a.txt', 1, {})])
            rc2 = runner.collect_publications(
                workspace=ws2,
                db_path=info2['database'],
                publications=['US1234567B2'],
                active_publications=['US1234567B2'],
                task_name='ALL',
                dataset_id=info2['dataset_id'],
                delay=0,
                retry_rounds=0,
                save_html=False,
                save_page_meta=True,
                transport_factory=lambda: client,
                quiet=True,
            )
            self.assertEqual(rc2, 0)
            self.assertFalse((ws2 / 'html').exists())
            report = store.merge_databases(root / 'merged.sqlite3', [info2['database']])
            self.assertEqual(report['complete'], 1)
            self.assertEqual(report['raw_files_missing'], 0)

            # Test jsonl.gz export
            gz_out = root / 'out.jsonl.gz'
            c = sqlite3.connect('file:' + str(info2['database']) + '?mode=ro', uri=True)
            try:
                store.export_jsonl_gz(c, gz_out)
            finally:
                c.close()
            with gzip.open(gz_out, 'rt', encoding='utf-8') as f:
                rows = [json.loads(line) for line in f if line.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['publication'], 'US1234567B2')
            self.assertEqual(rows[0]['status'], 'complete')


class ChunkedBatchAndSplitTests(unittest.TestCase):
    def test_split_and_chunked_batch_runs_selected_shard_only(self):
        pages = {
            f'US100000{i}B2': make_patent_html(f'US100000{i}B2', title=f'Patent {i}')
            for i in range(1, 6)
        }

        def fake_request(url):
            for pub, body in pages.items():
                if f'/{pub}/' in url:
                    return 0, 200, body, ''
            return 0, 404, b'', ''

        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            src = root / 'five.txt'
            src.write_text('\n'.join(pages.keys()) + '\n', encoding='utf-8')
            ws = root / 'chunked'
            gz_export = root / 'exp.jsonl.gz'
            client = Mock()
            client.request.side_effect = fake_request

            argv = [
                'patent_collector', 'batch',
                '--input', str(src),
                '--workspace', str(ws),
                '--chunk-size', '2',
                '--shards', '2',
                '--delay', '0',
                '--retry-rounds', '0',
                '--no-save-html',
                '--export-jsonl-gz', str(gz_export),
            ]
            with patch('sys.argv', argv), patch.object(cli, 'PersistentHTTP', return_value=client):
                rc = cli.main()
            self.assertEqual(rc, 0)
            # Chunk size 2 over 5 items -> shard 1: [1,2], shard 2: [3,4], shard 3: [5]
            self.assertEqual(client.request.call_count, 2)
            self.assertTrue((ws / 'shard_0002' / 'patents.sqlite3').exists())
            self.assertFalse((ws / 'shard_0001' / 'patents.sqlite3').exists())
            shard_gz = root / 'exp_shard_0002.jsonl.gz'
            self.assertTrue(shard_gz.exists())
            with gzip.open(shard_gz, 'rt', encoding='utf-8') as f:
                pubs = [json.loads(line)['publication'] for line in f]
            self.assertEqual(pubs, ['US1000003B2', 'US1000004B2'])


class BigQueryAndProxyRotationTests(unittest.TestCase):
    def test_bigquery_generate_import_and_incremental_tail_crawl(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            records = [
                ('US7654321B2', 'list.txt', 1, {}),
                ('CN112345678A', 'list.txt', 2, {}),
                ('KR1020160083794A', 'list.txt', 3, {}),
            ]
            bq_dir = root / 'bq'
            report = bulk.generate_bigquery_package(records, bq_dir, dataset='myproj.patents')
            self.assertEqual(report['unique_publications'], 3)
            self.assertEqual(report['countries'], ['CN', 'KR', 'US'])
            sql_text = (bq_dir / 'query.sql').read_text(encoding='utf-8')
            self.assertIn("p.country_code IN ('CN', 'KR', 'US')", sql_text)
            csv_text = (bq_dir / 'upload_publications.csv').read_text(encoding='utf-8')
            # Korean alias variant should be expanded for BigQuery matching
            self.assertIn('KR1020160083794A,KR20160083794A', csv_text)

            # Simulate BigQuery export: US has full description, CN has abstract only (no fulltext)
            bq_gz = root / 'bq_part_000.jsonl.gz'
            bq_rows = [
                {
                    'requested_publication': 'US7654321B2',
                    'publication_number': 'US-7654321-B2',
                    'publication_date': 20100202,
                    'filing_date': 20061227,
                    'title_localized': [{'text': 'Fluid Sampling', 'language': 'en'}],
                    'abstract_localized': [{'text': 'Abstract from BQ.', 'language': 'en'}],
                    'description_localized': [{'text': 'Full BigQuery specification paragraph. ' * 20, 'language': 'en'}],
                    'claims_localized': [{'text': '1. A claim from BQ.', 'language': 'en'}],
                    'assignee_harmonized': [{'name': 'Schlumberger'}],
                },
                {
                    'requested_publication': 'CN112345678A',
                    'publication_number': 'CN-112345678-A',
                    'publication_date': 20210115,
                    'title_localized': [{'text': '中文标题', 'language': 'zh'}],
                    'abstract_localized': [{'text': '中文摘要', 'language': 'zh'}],
                    'description_localized': [],
                },
            ]
            with gzip.open(bq_gz, 'wt', encoding='utf-8') as f:
                for r in bq_rows:
                    f.write(json.dumps(r, ensure_ascii=False) + '\n')

            ws = root / 'work-hybrid'
            runner.init_custom_workspace(ws, records)
            imp = bulk.import_bulk_jsonl([bq_gz], workspace=ws)
            self.assertEqual(imp['descriptions_imported'], 1)
            self.assertEqual(imp['metadata_only_pending'], 1)

            # Now run incremental batch: US7654321B2 MUST be skipped; only CN & KR are fetched!
            client = Mock()
            client.request.side_effect = lambda url: (
                (0, 200, make_patent_html('CN112345678A', title='CN Full'), '')
                if '/CN112345678A/' in url
                else (0, 200, make_patent_html('KR20160083794A', title='KR Full'), '')
                if '/KR20160083794A/' in url
                else (0, 404, b'', '')
            )
            argv = [
                'patent_collector', 'batch',
                '--workspace', str(ws),
                '--delay', '0',
                '--retry-rounds', '0',
                '--no-save-html',
            ]
            with patch('sys.argv', argv), patch.object(cli, 'PersistentHTTP', return_value=client):
                rc = cli.main()
            self.assertEqual(rc, 0)
            called_urls = [c.args[0] for c in client.request.call_args_list]
            self.assertFalse(any('US7654321B2' in u for u in called_urls))
            self.assertTrue(any('CN112345678A' in u for u in called_urls))
            self.assertTrue(any('KR20160083794A' in u for u in called_urls))

    def test_proxy_pool_rotates_on_access_limit_and_stops_after_full_cycle(self):
        client = network.PersistentHTTP(proxies=['http://127.0.0.1:7890', 'http://127.0.0.1:7891'])
        self.assertEqual(client.current_proxy, 'http://127.0.0.1:7890')
        self.assertTrue(client.rotate_proxy())
        self.assertEqual(client.current_proxy, 'http://127.0.0.1:7891')
        # Full cycle completed without a successful request -> returns False to trigger cooldown
        self.assertFalse(client.rotate_proxy())

        # Verify parse_proxies reads proxy file and ignores comments
        with tempfile.TemporaryDirectory() as d:
            pf = pathlib.Path(d) / 'proxies.txt'
            pf.write_text('# comment\n127.0.0.1:7890\nhttp://127.0.0.1:7891\n127.0.0.1:7890\n', encoding='utf-8')
            parsed = network.parse_proxies(proxy_file=pf)
            self.assertEqual(parsed, ['http://127.0.0.1:7890', 'http://127.0.0.1:7891'])


class BigQueryDirectPullTests(unittest.TestCase):
    def _sample_bq_rows(self):
        return [
            {
                'requested_publication': f'US700000{i}B2',
                'publication_number': f'US-700000{i}-B2',
                'country_code': 'US',
                'kind_code': 'B2',
                'publication_date': 20200101 + i,
                'filing_date': 20180101 + i,
                'title_localized': [{'text': f'Patent Title {i}', 'language': 'en'}],
                'abstract_localized': [{'text': f'Abstract {i}', 'language': 'en'}],
                'description_localized': (
                    [{'text': f'Detailed specification text {i}. ' * 15, 'language': 'en'}] if i <= 3 else []
                ),
                'claims_localized': [{'text': f'1. Claim {i}.', 'language': 'en'}],
                'assignee_harmonized': [{'name': 'Acme Corp'}],
                'ipc': [{'code': 'G02B5/00'}],
            }
            for i in range(1, 6)
        ]

    def test_rest_pull_resume_missing_list_and_drop_table(self):
        rows = self._sample_bq_rows()
        table_id = 'myproj.patent_work.matched_patents_fulltext'
        table_obj = Mock(num_rows=len(rows))
        calls = []

        class FakeClient:
            def __init__(self):
                self.deleted = []

            def get_table(self, tid):
                self.tid = tid
                return table_obj

            def list_rows(self, tbl, start_index=0, page_size=2000):
                calls.append(start_index)
                return iter(rows[start_index:])

            def delete_table(self, tid, not_found_ok=True):
                self.deleted.append(tid)

        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d) / 'bq_local'
            client = FakeClient()

            # Simulate interruption after chunk 1 (2 rows) by writing STOP during write_chunk_jsonl_gz
            orig_writer = bq_pull.write_chunk_jsonl_gz
            wrote = {'n': 0}

            def stop_after_first(chunk_rows, path):
                res = orig_writer(chunk_rows, path)
                wrote['n'] += 1
                if wrote['n'] == 1:
                    (out / 'STOP').write_text('pause\n', encoding='utf-8')
                return res

            with patch.object(bq_pull, 'write_chunk_jsonl_gz', side_effect=stop_after_first):
                rep1 = bq_pull.pull_table(
                    table_id,
                    out,
                    mode='rest',
                    output_format='jsonl.gz',
                    rows_per_file=2,
                    build_duckdb=False,
                    drop_remote_table=True,
                    client=client,
                    quiet=True,
                )
            self.assertEqual(rep1['state'], 'stopped')
            self.assertEqual(rep1['rows_written'], 2)
            # Interrupted pull MUST NOT drop the remote table!
            self.assertEqual(client.deleted, [])

            # Remove STOP and resume in auto mode -> automatically continues with REST start_index=2!
            (out / 'STOP').unlink()
            rep2 = bq_pull.pull_table(
                table_id,
                out,
                mode='auto',
                output_format='jsonl.gz',
                rows_per_file=2,
                build_duckdb=False,
                drop_remote_table=True,
                requested_publications=[f'US700000{i}B2' for i in range(1, 7)],
                client=client,
                quiet=True,
            )
            self.assertEqual(calls, [0, 2])
            self.assertEqual(rep2['mode'], 'rest')
            self.assertEqual(rep2['state'], 'finished')
            self.assertEqual(rep2['rows_written'], 5)
            self.assertEqual(rep2['with_description'], 3)
            self.assertEqual(rep2['without_description'], 2)
            self.assertTrue(rep2['remote_table_dropped'])
            self.assertEqual(client.deleted, [table_id])

            # Missing descriptions should contain US7000004B2, US7000005B2 (empty desc) AND US7000006B2 (unmatched)
            missing = (out / 'missing_descriptions.txt').read_text(encoding='utf-8').splitlines()
            self.assertIn('US7000004B2', missing)
            self.assertIn('US7000005B2', missing)
            self.assertIn('US7000006B2', missing)
            self.assertNotIn('US7000003B2', missing)

    def test_storage_read_api_mode_and_parquet_if_available(self):
        rows = self._sample_bq_rows()
        table_id = 'myproj.patent_work.matched_patents_fulltext'

        class FakeBatch:
            def __init__(self, items):
                self._items = items

            def to_pylist(self):
                return self._items

        class FakeRowIter:
            def to_arrow_iterable(self, bqstorage_client=None):
                assert bqstorage_client is not None
                yield FakeBatch(rows[:3])
                yield FakeBatch(rows[3:])

        client = Mock()
        client.get_table.return_value = Mock(num_rows=len(rows))
        client.list_rows.return_value = FakeRowIter()
        storage_client = Mock()

        try:
            import pyarrow  # noqa: F401
            fmt = 'parquet'
        except ImportError:
            fmt = 'jsonl.gz'

        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d) / 'bq_storage'
            rep = bq_pull.pull_table(
                table_id,
                out,
                mode='storage',
                output_format=fmt,
                rows_per_file=3,
                client=client,
                storage_client=storage_client,
                quiet=True,
            )
            self.assertEqual(rep['mode'], 'storage')
            self.assertEqual(rep['state'], 'finished')
            self.assertEqual(rep['rows_written'], 5)
            self.assertEqual(rep['files_written'], 2)

    def test_dry_run_and_max_scan_gb_safety_guard(self):
        fake_bq = Mock()
        fake_bq.QueryJobConfig = lambda **kw: kw
        client = Mock()
        # Simulate a query that would scan 1500 GiB (> 1000 GiB cap)
        dry_job = Mock(total_bytes_processed=1500 * (1024 ** 3))
        client.query.return_value = dry_job

        # dry_run_only returns estimate without executing actual query
        report = bq_pull.run_materialized_query(
            client=client,
            bigquery_mod=fake_bq,
            sql_text='SELECT 1',
            max_scan_gb=1000.0,
            dry_run_only=True,
        )
        self.assertTrue(report['dry_run'])
        self.assertEqual(report['estimated_gb'], 1500.0)
        self.assertEqual(client.query.call_count, 1)

        # Exceeding max_scan_gb raises ValueError BEFORE executing actual query!
        with self.assertRaisesRegex(ValueError, '超过安全上限'):
            bq_pull.run_materialized_query(
                client=client,
                bigquery_mod=fake_bq,
                sql_text='SELECT 1',
                max_scan_gb=1000.0,
                dry_run_only=False,
            )
        self.assertEqual(client.query.call_count, 2)

    def test_all_cli_subcommand_help_strings_render_cleanly(self):
        import contextlib
        import io
        for subcmd in [
            [], ['prepare'], ['batch'], ['split'], ['bigquery'], ['bq-pull'],
            ['import-bulk'], ['serve'], ['init'], ['run'], ['status'], ['export'], ['merge'],
        ]:
            buf = io.StringIO()
            with patch('sys.argv', ['patent_collector', *subcmd, '--help']), contextlib.redirect_stdout(buf):
                with self.assertRaises(SystemExit) as ctx:
                    cli.main()
            self.assertEqual(ctx.exception.code, 0)
            self.assertTrue(len(buf.getvalue()) > 20)


if __name__ == '__main__':
    unittest.main()
