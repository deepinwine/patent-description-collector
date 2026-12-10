import base64
import csv
import gzip
import io
import json
import pathlib
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from unittest.mock import Mock, patch

from openpyxl import Workbook

from patent_collector import cli, inputs, tasks, web
from patent_collector.identifiers import fetch_description
from patent_collector.parser import parse_metadata
from patent_collector.store import connect


def make_patent_html(pub, title='Sample Patent', pub_date='2021-05-10', filing_date='2019-11-01', body=None):
    desc = body if body is not None else ('Detailed technical description paragraph. ' * 25)
    return (
        f'<html lang="en">'
        f'<head>'
        f'<link rel="canonical" href="https://patents.google.com/patent/{pub}/en">'
        f'<meta name="DC.title" content="{title}">'
        f'<meta name="DC.contributor" scheme="inventor" content="Alice Zhang">'
        f'<meta name="DC.contributor" scheme="assignee" content="Example Corp">'
        f'<meta name="citation_pdf_url" content="https://patentimages.storage.googleapis.com/aa/bb/{pub}.pdf">'
        f'</head>'
        f'<body>'
        f'<time itemprop="publicationDate" datetime="{pub_date}"></time>'
        f'<time itemprop="filingDate" datetime="{filing_date}"></time>'
        f'<section itemprop="abstract"><p>Short abstract summary for {pub}.</p></section>'
        f'<section itemprop="description"><p id="p-0001" num="0001">{desc}</p></section>'
        f'<section itemprop="claims"><p>1. A device comprising {pub}.</p></section>'
        f'</body></html>'
    ).encode('utf-8')


class InputLoaderTests(unittest.TestCase):
    def test_text_parsing_handles_urls_spaces_delimiters_dedup_and_invalid(self):
        raw = """
        # Comment line
        公开号
        US 2020/0123456 A1
        US 11,234,567 B2, US 10,123,456 B1
        CN112345678A, EP3456789A1；KR1020160083794A
        https://patents.google.com/patent/JP2020123456A/en US11234567B2
        CN112345678A
        not_a_patent
        """
        res = inputs.load_inputs(text=raw)
        self.assertEqual(
            res['publications'],
            ['US20200123456A1', 'US11234567B2', 'US10123456B1', 'CN112345678A', 'EP3456789A1', 'KR1020160083794A', 'JP2020123456A'],
        )
        self.assertEqual(res['duplicates'], 2)
        self.assertEqual(len(res['invalid']), 1)
        self.assertEqual(res['invalid'][0]['value'], 'not_a_patent')

    def test_legacy_xls_raises_helpful_error(self):
        with self.assertRaisesRegex(ValueError, r'\.xls'):
            inputs.parse_bytes(b'dummy', 'legacy.xls')

    def test_csv_gbk_and_headerless_and_custom_column(self):
        csv_text = '序号,公开（公告）号,标题,公开日\n1,CN112345678A,测试发明,2022-01-01\n2,US11234567B2,Test,2022-02-02\n'
        parsed = inputs.parse_bytes(csv_text.encode('gb18030'), 'export.csv')
        self.assertEqual([r[0] for r in parsed['records']], ['CN112345678A', 'US11234567B2'])
        self.assertEqual(parsed['selected_column'], '公开（公告）号')
        self.assertEqual(parsed['records'][0][3]['标题'], '测试发明')

        # Headerless CSV
        headerless = b'US1111111B2\nCN2222222A\n'
        parsed2 = inputs.parse_bytes(headerless, 'bare.csv')
        self.assertEqual([r[0] for r in parsed2['records']], ['US1111111B2', 'CN2222222A'])

        # Custom column selection
        custom = 'id,my_custom_code\n1,EP1234567A1\n'.encode('utf-8')
        parsed3 = inputs.parse_bytes(custom, 'custom.csv', column='my_custom_code')
        self.assertEqual([r[0] for r in parsed3['records']], ['EP1234567A1'])

    def test_xlsx_and_jsonl_parsing(self):
        wb = Workbook()
        ws = wb.active
        ws.append(['公开号', '发明名称', '申请日'])
        ws.append(['CN109876543A', '一种光学器件', '2020-03-04'])
        ws.append(['KR1020160083794A', 'Korean Device', '2015-09-08'])
        buf = io.BytesIO()
        wb.save(buf)
        parsed = inputs.parse_bytes(buf.getvalue(), 'patents.xlsx')
        self.assertEqual([r[0] for r in parsed['records']], ['CN109876543A', 'KR1020160083794A'])
        self.assertEqual(parsed['records'][0][3]['发明名称'], '一种光学器件')

        jsonl_bytes = gzip.compress(
            (json.dumps({'publication': 'WO2021123456A1', 'data': {'Title': 'WIPO'}}) + '\n').encode('utf-8')
        )
        parsed_j = inputs.parse_bytes(jsonl_bytes, 'list.jsonl.gz')
        self.assertEqual([r[0] for r in parsed_j['records']], ['WO2021123456A1'])
        self.assertEqual(parsed_j['records'][0][3]['Title'], 'WIPO')

    def test_prepare_accepts_txt_and_csv(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            src = root / 'my_list.txt'
            src.write_text('US1000001A1\nUS1000002A1\nUS1000003A1\nUS1000004A1\n', encoding='utf-8')
            manifest = tasks.prepare([src], root / 'out')
            self.assertEqual(manifest['unique_publications'], 4)
            self.assertEqual(tasks.load_task(manifest, root / 'out', 'A'), ['US1000001A1', 'US1000002A1'])
            self.assertEqual(tasks.load_task(manifest, root / 'out', 'B'), ['US1000004A1', 'US1000003A1'])


class MetadataAndAliasTests(unittest.TestCase):
    def test_parse_metadata_and_relaxed_alias_without_dates(self):
        raw = make_patent_html('KR20160083794A', title='Optical Filter', pub_date='2016-07-12', filing_date='2015-09-08')
        meta = parse_metadata(raw)
        self.assertEqual(meta['title'], 'Optical Filter')
        self.assertEqual(meta['publication_date'], '2016-07-12')
        self.assertEqual(meta['assignees'], ['Example Corp'])
        self.assertIn('Short abstract', meta['abstract'])
        self.assertIn('1. A device', meta['claims'])

        # Without dates, strict mode rejects alias while batch/relaxed mode allows it
        req = Mock(side_effect=lambda url: (0, 200, raw, '') if '/KR20160083794A/' in url else (0, 404, b'', ''))
        strict_res = fetch_description('KR1020160083794A', {}, req, pause=Mock(), require_alias_dates=True)
        self.assertIsNone(strict_res.get('document'))
        self.assertIn('identity_missing_dates_for_alias', strict_res['error'])

        relaxed_res = fetch_description('KR1020160083794A', {}, req, pause=Mock(), require_alias_dates=False)
        self.assertIsNotNone(relaxed_res.get('document'))
        self.assertEqual(relaxed_res['document']['publication'], 'KR1020160083794A')
        self.assertEqual(relaxed_res['identifier_resolution']['date_verification'], 'not_provided')

        # Even in relaxed mode, mismatched Chinese dates are strictly rejected
        bad_dates = fetch_description(
            'KR1020160083794A',
            {'公开日': '2099-01-01'},
            req,
            pause=Mock(),
            require_alias_dates=False,
        )
        self.assertIsNone(bad_dates.get('document'))
        self.assertIn('identity_publication_date_mismatch', bad_dates['error'])

    def test_kindless_redirect_and_bilingual_section_cleaning(self):
        bilingual_html = (
            '<html lang="en">'
            '<head>'
            '<link rel="canonical" href="https://patents.google.com/patent/CN112345678A/en">'
            '<meta name="DC.title" content="Optical Film">'
            '</head>'
            '<body>'
            '<section itemprop="abstract"><h2>Abstract</h2><p><span class="google-src-text">一种光学膜摘要。</span>An optical film abstract.</p></section>'
            '<section itemprop="description"><p id="p-1" num="0001"><span class="google-src-text">' + ('中文说明书正文内容' * 20) + '</span>' + ('English description text ' * 20) + '</p></section>'
            '<section itemprop="claims"><h2>Claims (1)</h2><p><span class="google-src-text">1. 一种光学膜。</span>1. An optical film.</p></section>'
            '</body></html>'
        ).encode('utf-8')
        meta = parse_metadata(bilingual_html)
        self.assertEqual(meta['abstract'], 'An optical film abstract.')
        self.assertEqual(meta['abstract_original'], '一种光学膜摘要。')
        self.assertEqual(meta['claims'], '1. An optical film.')
        self.assertEqual(meta['claims_original'], '1. 一种光学膜。')

        req = Mock(return_value=(0, 200, bilingual_html, ''))
        # Without kind code -> allowed when allow_kind_redirect=True
        ok_res = fetch_description('CN112345678', {}, req, pause=Mock(), require_alias_dates=False, allow_kind_redirect=True)
        self.assertIsNotNone(ok_res.get('document'))
        self.assertEqual(ok_res['document']['publication'], 'CN112345678')
        self.assertEqual(ok_res['identifier_resolution']['google_publication'], 'CN112345678A')
        self.assertEqual(ok_res['identifier_resolution']['rule'], 'kind_code_redirect')

        # Wrong kind code (CN112345678B vs CN112345678A) MUST still be rejected
        bad_res = fetch_description('CN112345678B', {}, req, pause=Mock(), require_alias_dates=False, allow_kind_redirect=True)
        self.assertIsNone(bad_res.get('document'))
        self.assertIn('identity_publication_mismatch', bad_res['error'])

    def test_proxy_resolution_and_pdf_retry_and_backfill(self):
        import os
        from patent_collector import network, pdf_text, runner

        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://127.0.0.1:7890', 'NO_PROXY': ''}, clear=False):
            self.assertEqual(network.resolve_proxy(), 'http://127.0.0.1:7890')
            conn = network._make_https_connection()
            self.assertEqual((conn.host, conn.port), ('127.0.0.1', 7890))
            self.assertEqual(conn._tunnel_host, 'patents.google.com')
            self.assertEqual(conn._tunnel_port, 443)

        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://127.0.0.1:7890', 'NO_PROXY': 'google.com'}, clear=False):
            self.assertIsNone(network.resolve_proxy())

        # PDF fetch retry: fails once with URLError, succeeds on attempt 2
        good_resp = Mock()
        good_resp.__enter__ = Mock(return_value=good_resp)
        good_resp.__exit__ = Mock(return_value=False)
        good_resp.read.return_value = b'%PDF-1.4\nhello world'
        fake_opener = Mock()
        fake_opener.open.side_effect = [urllib.error.URLError('transient'), good_resp]
        raw = pdf_text.fetch_pdf_bytes(
            'https://patentimages.storage.googleapis.com/a/b/US1.pdf',
            retries=3,
            pause=Mock(),
            opener=fake_opener,
        )
        self.assertTrue(raw.startswith(b'%PDF'))
        self.assertEqual(fake_opener.open.call_count, 2)

        # PDF backfill for an already-completed patent without re-fetching HTML
        with tempfile.TemporaryDirectory() as d:
            ws = pathlib.Path(d)
            raw_html = make_patent_html('US7777777B2', title='Backfill Test')
            client = Mock()
            client.request.return_value = (0, 200, raw_html, '')
            info = runner.init_custom_workspace(ws, [('US7777777B2', 'list.txt', 1, {})])
            rc = runner.collect_publications(
                workspace=ws,
                db_path=info['database'],
                publications=['US7777777B2'],
                active_publications=['US7777777B2'],
                task_name='ALL',
                dataset_id=info['dataset_id'],
                delay=0,
                retry_rounds=0,
                download_pdf=False,
                save_page_meta=True,
                transport_factory=lambda: client,
                quiet=True,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(client.request.call_count, 1)

            # Second run with download_pdf=True backfills PDF without calling HTML transport again!
            client2 = Mock()
            with patch.object(pdf_text, 'fetch_pdf_bytes', return_value=b'%PDF-1.4\nbackfilled') as mock_pdf:
                rc2 = runner.collect_publications(
                    workspace=ws,
                    db_path=info['database'],
                    publications=['US7777777B2'],
                    active_publications=['US7777777B2'],
                    task_name='ALL',
                    dataset_id=info['dataset_id'],
                    delay=0,
                    retry_rounds=0,
                    download_pdf=True,
                    save_page_meta=True,
                    transport_factory=lambda: client2,
                    quiet=True,
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(client2.request.call_count, 0)
            self.assertEqual(mock_pdf.call_count, 1)
            self.assertEqual(len(list((ws / 'pdf').rglob('*.pdf'))), 1)


class BatchCliAndExportTests(unittest.TestCase):
    def test_batch_cli_download_resume_append_and_exports(self):
        pages = {
            'US1111111B2': make_patent_html('US1111111B2', title='First Patent'),
            'CN2222222A': make_patent_html('CN2222222A', title='Second Patent'),
            'EP3333333A1': make_patent_html('EP3333333A1', title='Third Patent'),
        }

        def fake_request(url):
            for pub, body in pages.items():
                if f'/{pub}/' in url:
                    return 0, 200, body, ''
            return 0, 404, b'not found', ''

        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            ws = root / 'work-batch'
            list1 = root / 'list1.txt'
            list1.write_text('US1111111B2\nCN2222222A\nUS9999999X1\n', encoding='utf-8')
            zip_out = root / 'bundle.zip'
            csv_out = root / 'summary.csv'
            jsonl_out = root / 'out.jsonl'

            client = Mock()
            client.request.side_effect = fake_request

            argv = [
                'patent_collector', 'batch',
                '--input', str(list1),
                '--workspace', str(ws),
                '--delay', '0',
                '--retry-rounds', '0',
                '--export-zip', str(zip_out),
                '--export-csv', str(csv_out),
                '--export-jsonl', str(jsonl_out),
            ]
            with patch('sys.argv', argv), patch.object(cli, 'PersistentHTTP', return_value=client):
                rc = cli.main()
            self.assertEqual(rc, 0)
            self.assertEqual(client.request.call_count, 3)

            # Verify exports
            self.assertTrue(zip_out.exists())
            with zipfile.ZipFile(zip_out) as zf:
                names = set(zf.namelist())
                self.assertIn('patents/US1111111B2.txt', names)
                self.assertIn('patents/CN2222222A.txt', names)
                self.assertNotIn('patents/US9999999X1.txt', names)
                self.assertIn('summary.csv', names)
                self.assertIn('failures.csv', names)
                self.assertIn('patents.jsonl', names)
                txt = zf.read('patents/US1111111B2.txt').decode('utf-8')
                self.assertIn('Title: First Patent', txt)
                self.assertIn('=== DESCRIPTION ===', txt)

            with csv_out.open(encoding='utf-8-sig') as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 3)
            by_pub = {r['publication']: r for r in rows}
            self.assertEqual(by_pub['US1111111B2']['status'], 'complete')
            self.assertEqual(by_pub['US1111111B2']['title'], 'First Patent')
            self.assertEqual(by_pub['US9999999X1']['status'], 'pending')

            # Append a new patent via CLI --publications; completed items are skipped
            client2 = Mock()
            client2.request.side_effect = fake_request
            argv2 = [
                'patent_collector', 'batch',
                '--publications', 'US1111111B2', 'EP3333333A1',
                '--workspace', str(ws),
                '--delay', '0',
                '--retry-rounds', '0',
            ]
            with patch('sys.argv', argv2), patch.object(cli, 'PersistentHTTP', return_value=client2):
                rc2 = cli.main()
            self.assertEqual(rc2, 0)
            # Only US9999999X1 (pending/404) and EP3333333A1 (new) should be requested, NOT US1111111B2 or CN2222222A!
            requested_urls = [call.args[0] for call in client2.request.call_args_list]
            self.assertEqual(len(requested_urls), 2)
            self.assertTrue(any('/EP3333333A1/' in u for u in requested_urls))
            self.assertFalse(any('/US1111111B2/' in u for u in requested_urls))


class WebServerTests(unittest.TestCase):
    def test_web_upload_batch_download_and_exports(self):
        pages = {
            'US1010101B2': make_patent_html('US1010101B2', title='Web Patent One'),
            'CN2020202A': make_patent_html('CN2020202A', title='Web Patent Two'),
            'EP3030303A1': make_patent_html('EP3030303A1', title='Web Patent Three'),
        }

        class FakeTransport:
            def close(self):
                pass

            def request(self, url):
                for pub, body in pages.items():
                    if f'/{pub}/' in url:
                        return 0, 200, body, ''
                return 0, 404, b'missing', ''

        with tempfile.TemporaryDirectory() as d:
            server = web.create_server('127.0.0.1', 0, jobs_dir=d, transport_factory=FakeTransport)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{port}'

            def req_json(method, path, payload=None):
                data = json.dumps(payload).encode('utf-8') if payload is not None else None
                req = urllib.request.Request(
                    base + path,
                    data=data,
                    method=method,
                    headers={'Content-Type': 'application/json'} if data is not None else {},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode('utf-8'))

            try:
                # 1. HTML UI loads
                with urllib.request.urlopen(base + '/', timeout=5) as resp:
                    html_body = resp.read().decode('utf-8')
                    self.assertEqual(resp.status, 200)
                    self.assertIn('专利公开号批量下载工具', html_body)

                # 2. Preview CSV upload + pasted text
                csv_bytes = '公开号,标题\nUS1010101B2,Custom Title\n'.encode('utf-8')
                files_payload = [{'name': 'batch.csv', 'content_base64': base64.b64encode(csv_bytes).decode('ascii')}]
                st, preview = req_json('POST', '/api/preview', {'files': files_payload, 'text': 'CN2020202A\nUS1010101B2'})
                self.assertEqual(st, 200)
                self.assertEqual(preview['unique_publications'], 2)
                self.assertEqual(preview['duplicates'], 1)

                # 3. Create job with custom options (delay=0.25, download_pdf=False) and auto-start
                st, created = req_json(
                    'POST',
                    '/api/jobs',
                    {
                        'files': files_payload,
                        'text': 'CN2020202A',
                        'job_name': '测试批次',
                        'delay': 0.25,
                        'retry_rounds': 0,
                        'auto_start': True,
                    },
                )
                self.assertEqual(st, 201)
                job_id = created['job_id']

                # 4. Wait for completion
                deadline = time.monotonic() + 10
                job = created
                while time.monotonic() < deadline:
                    _, job = req_json('GET', f'/api/jobs/{job_id}')
                    if not job['running'] and job['counts']['complete'] == 2:
                        break
                    time.sleep(0.05)
                self.assertFalse(job['running'])
                self.assertEqual(job['counts']['complete'], 2)
                self.assertEqual(job['state'], 'finished')

                # 5. List & inspect patent detail
                _, listing = req_json('GET', f'/api/jobs/{job_id}/patents?status=complete&q=US1010101B2')
                self.assertEqual(listing['total'], 1)
                _, detail = req_json('GET', f'/api/jobs/{job_id}/patents/US1010101B2')
                self.assertEqual(detail['status'], 'complete')
                self.assertEqual(len(detail['documents']), 1)

                # 6. Test downloads (ZIP with text_mode, CSV, JSONL, DB)
                with urllib.request.urlopen(f'{base}/api/jobs/{job_id}/download/zip?text_mode=original', timeout=10) as resp:
                    zf = zipfile.ZipFile(io.BytesIO(resp.read()))
                    self.assertIn('patents/US1010101B2.txt', zf.namelist())
                    self.assertIn('patents/CN2020202A.txt', zf.namelist())

                with urllib.request.urlopen(f'{base}/api/jobs/{job_id}/download/csv?text_mode=translated', timeout=10) as resp:
                    csv_data = resp.read().decode('utf-8-sig')
                    self.assertIn('US1010101B2', csv_data)
                    self.assertIn('CN2020202A', csv_data)

                with urllib.request.urlopen(f'{base}/api/jobs/{job_id}/download/jsonl', timeout=10) as resp:
                    lines = [json.loads(x) for x in resp.read().decode('utf-8').splitlines() if x.strip()]
                    self.assertEqual(len(lines), 2)

                with urllib.request.urlopen(f'{base}/api/jobs/{job_id}/download/db', timeout=10) as resp:
                    raw_db = resp.read()
                    self.assertTrue(raw_db.startswith(b'SQLite format 3\x00'))

                # 7. Append another publication and verify original delay (0.25) is preserved!
                _, appended = req_json('POST', f'/api/jobs/{job_id}/append', {'text': 'EP3030303A1', 'auto_start': True})
                self.assertEqual(appended['counts']['total'], 3)
                self.assertAlmostEqual(appended['options']['delay'], 0.25)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    _, job = req_json('GET', f'/api/jobs/{job_id}')
                    if not job['running'] and job['counts']['complete'] == 3:
                        break
                    time.sleep(0.05)
                self.assertEqual(job['counts']['complete'], 3)

                # 8. Invalid job_id path traversal rejected
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f'{base}/api/jobs/..%2Fetc', timeout=5)
                self.assertIn(ctx.exception.code, (400, 404))

                # 9. Delete job cleanly
                _, deleted = req_json('DELETE', f'/api/jobs/{job_id}')
                self.assertTrue(deleted['deleted'])
            finally:
                server.manager.stop_all()
                server.shutdown()
                server.server_close()


if __name__ == '__main__':
    unittest.main()
