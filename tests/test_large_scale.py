import gzip
import json
import pathlib
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from patent_collector import bulk, cli, network, pdf_text, runner, store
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


if __name__ == '__main__':
    unittest.main()
