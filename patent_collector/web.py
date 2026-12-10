"""Built-in HTTP server and job manager for uploading arbitrary patent lists and batch downloading."""
import base64
import csv
import datetime
import io
import json
import mimetypes
import pathlib
import re
import shutil
import sqlite3
import tempfile
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import inputs, network, runner, store

JOB_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
PUB_ID_RE = re.compile(r'^[A-Za-z0-9_-]{2,40}$')
MAX_BODY_BYTES = 128 * 1024 * 1024  # 128 MB for local file uploads


def _slugify(name):
    cleaned = re.sub(r'[^A-Za-z0-9_-]+', '-', str(name or '')).strip('-').lower()
    return cleaned[:32] if cleaned else 'batch'


def _decode_file_payloads(files_payload):
    blobs = []
    for item in files_payload or []:
        name = str(item.get('name') or 'upload.txt')
        # Keep only basename to prevent any path manipulation
        name = pathlib.Path(name).name or 'upload.txt'
        raw_b64 = item.get('content_base64') or ''
        if ',' in raw_b64 and raw_b64.startswith('data:'):
            raw_b64 = raw_b64.split(',', 1)[1]
        blobs.append((name, base64.b64decode(raw_b64)))
    return blobs


class JobManager:
    """Manages custom batch collection workspaces and background runner threads."""

    def __init__(self, jobs_dir, transport_factory=None, default_proxy=None):
        self.jobs_dir = pathlib.Path(jobs_dir).resolve()
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.transport_factory = transport_factory
        self.default_proxy = default_proxy
        self._lock = threading.Lock()
        self._active = {}  # job_id -> {'thread': Thread, 'stop_event': Event, 'progress': dict}

    def _workspace(self, job_id):
        if not JOB_ID_RE.fullmatch(str(job_id or '')):
            raise ValueError('Invalid job_id')
        ws = (self.jobs_dir / job_id).resolve()
        if ws.parent != self.jobs_dir:
            raise ValueError('Invalid job path')
        return ws

    def is_running(self, job_id):
        with self._lock:
            entry = self._active.get(job_id)
            if not entry:
                return False
            if entry['thread'].is_alive():
                return True
            self._active.pop(job_id, None)
            return False

    def _read_config(self, ws):
        cfg_path = ws / 'job_config.json'
        if cfg_path.exists():
            try:
                return json.loads(cfg_path.read_text(encoding='utf-8'))
            except Exception:
                return {}
        return {}

    def _write_config(self, ws, config):
        runner.write_json(ws / 'job_config.json', config)

    def _read_progress(self, job_id, ws):
        with self._lock:
            entry = self._active.get(job_id)
            if entry and entry['thread'].is_alive() and entry.get('progress'):
                return dict(entry['progress'])
        prog_path = ws / 'progress.json'
        if prog_path.exists():
            try:
                return json.loads(prog_path.read_text(encoding='utf-8'))
            except Exception:
                return None
        return None

    def _summarize_workspace(self, job_id, ws):
        db_path = ws / 'patents.sqlite3'
        if not db_path.exists():
            return None
        running = self.is_running(job_id)
        progress = self._read_progress(job_id, ws)
        config = self._read_config(ws)
        c = sqlite3.connect('file:' + str(db_path) + '?mode=ro', uri=True)
        try:
            settings = dict(c.execute('SELECT key, value FROM settings').fetchall())
            total = c.execute('SELECT COUNT(*) FROM patents').fetchone()[0]
            complete = c.execute("SELECT COUNT(*) FROM patents WHERE status='complete'").fetchone()[0]
            # Single aggregated query for latest attempt outcome per non-complete patent
            rows = c.execute(
                """
                SELECT a.outcome, COUNT(*)
                FROM patents p
                JOIN (
                    SELECT publication, MAX(id) AS max_id
                    FROM attempts
                    GROUP BY publication
                ) latest ON latest.publication = p.publication
                JOIN attempts a ON a.id = latest.max_id
                WHERE p.status != 'complete' AND a.outcome IS NOT NULL
                GROUP BY a.outcome
                """
            ).fetchall()
            outcome_counts = {outcome: count for outcome, count in rows}
            failed = sum(outcome_counts.values())
            pending = max(0, total - complete - failed)
            pdf_count = len(list((ws / 'pdf').rglob('*.pdf'))) if (ws / 'pdf').exists() else 0
        finally:
            c.close()

        state = 'running' if running else (progress.get('state') if progress else 'ready')
        if not running and state == 'running':
            state = 'stopped'
        return {
            'job_id': job_id,
            'job_name': settings.get('job_name') or config.get('job_name') or job_id,
            'workspace': str(ws),
            'dataset_id': settings.get('dataset_id', ''),
            'created_at': settings.get('created_at', ''),
            'updated_at': (progress or {}).get('updated_at') or settings.get('updated_at', ''),
            'running': running,
            'state': state,
            'counts': {
                'total': total,
                'complete': complete,
                'pending': pending,
                'failed': failed,
                'pdf_count': pdf_count,
                'outcomes': outcome_counts,
            },
            'progress': progress,
            'options': {
                'delay': config.get('delay', 3.0),
                'retry_rounds': config.get('retry_rounds', 2),
                'download_pdf': bool(config.get('download_pdf', False)),
                'save_html': bool(config.get('save_html', True)),
                'require_alias_dates': bool(config.get('require_alias_dates', False)),
                'allow_kind_redirect': bool(config.get('allow_kind_redirect', True)),
                'proxy': config.get('proxy', self.default_proxy or ''),
                'limit': int(config.get('limit', 0)),
            },
        }

    def list_jobs(self):
        jobs = []
        if not self.jobs_dir.exists():
            return jobs
        for child in sorted(self.jobs_dir.iterdir()):
            if child.is_dir() and JOB_ID_RE.fullmatch(child.name) and (child / 'patents.sqlite3').exists():
                summary = self._summarize_workspace(child.name, child)
                if summary:
                    jobs.append(summary)
        jobs.sort(key=lambda j: (j['running'], j.get('updated_at') or j.get('created_at') or ''), reverse=True)
        return jobs

    def get_job(self, job_id):
        ws = self._workspace(job_id)
        summary = self._summarize_workspace(job_id, ws)
        if not summary:
            raise FileNotFoundError(f'Job not found: {job_id}')
        return summary

    def preview_inputs(self, files_payload=None, text=None, column=None):
        blobs = _decode_file_payloads(files_payload)
        parsed = inputs.load_inputs(file_blobs=blobs, text=text, column=column or None)
        sample = []
        for pub, src, row_num, meta in parsed['records'][:25]:
            title = ''
            for k in ('Title', 'title', '标题', '发明名称', '专利名称'):
                if meta.get(k):
                    title = str(meta[k])
                    break
            sample.append({'publication': pub, 'source': src, 'row': row_num, 'title': title})
        return {
            'unique_publications': parsed['unique_publications'],
            'input_rows': parsed['input_rows'],
            'duplicates': parsed['duplicates'],
            'invalid_count': len(parsed['invalid']),
            'invalid_sample': parsed['invalid'][:20],
            'columns': parsed['columns'],
            'selected_column': parsed['selected_column'],
            'sample': sample,
        }

    def create_or_append_job(
        self,
        *,
        files_payload=None,
        text=None,
        column=None,
        job_name=None,
        job_id=None,
        delay=None,
        retry_rounds=None,
        download_pdf=None,
        save_html=None,
        require_alias_dates=None,
        allow_kind_redirect=None,
        proxy=None,
        limit=None,
        auto_start=True,
    ):
        blobs = _decode_file_payloads(files_payload)
        parsed = inputs.load_inputs(file_blobs=blobs, text=text, column=column or None)
        if not parsed['records']:
            raise ValueError('未解析到有效的专利公开号，请检查文件内容或格式')

        is_append = bool(job_id)
        if is_append:
            if self.is_running(job_id):
                raise RuntimeError('任务正在运行中，请先暂停后再追加公开号')
            ws = self._workspace(job_id)
        else:
            stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
            default_name = job_name or (blobs[0][0] if blobs else f'batch-{stamp}')
            base_id = f'{stamp}-{_slugify(pathlib.Path(default_name).stem)}'
            candidate_id = base_id[:64]
            suffix = 1
            while (self.jobs_dir / candidate_id).exists():
                candidate_id = f'{base_id[:58]}-{suffix}'
                suffix += 1
            job_id = candidate_id
            job_name = default_name
            ws = self._workspace(job_id)

        init_info = runner.init_custom_workspace(
            ws,
            parsed['records'],
            job_name=job_name,
        )
        cfg = self._read_config(ws)
        if not is_append:
            cfg.setdefault('delay', 3.0)
            cfg.setdefault('retry_rounds', 2)
            cfg.setdefault('download_pdf', False)
            cfg.setdefault('save_html', True)
            cfg.setdefault('require_alias_dates', False)
            cfg.setdefault('allow_kind_redirect', True)
            cfg.setdefault('proxy', self.default_proxy or '')
            cfg.setdefault('limit', 0)
        if job_name:
            cfg['job_name'] = job_name
        elif 'job_name' not in cfg:
            cfg['job_name'] = job_id
        if delay is not None:
            cfg['delay'] = max(0.0, float(delay))
        if retry_rounds is not None:
            cfg['retry_rounds'] = max(0, int(retry_rounds))
        if download_pdf is not None:
            cfg['download_pdf'] = bool(download_pdf)
        if save_html is not None:
            cfg['save_html'] = bool(save_html)
        if require_alias_dates is not None:
            cfg['require_alias_dates'] = bool(require_alias_dates)
        if allow_kind_redirect is not None:
            cfg['allow_kind_redirect'] = bool(allow_kind_redirect)
        if proxy is not None:
            cfg['proxy'] = str(proxy).strip()
        if limit is not None:
            cfg['limit'] = max(0, int(limit))
        self._write_config(ws, cfg)

        if auto_start:
            self.start_job(job_id)

        summary = self.get_job(job_id)
        summary['import_report'] = {
            'added': init_info['added'],
            'input_rows': parsed['input_rows'],
            'unique_in_upload': parsed['unique_publications'],
            'duplicates': parsed['duplicates'],
            'invalid_count': len(parsed['invalid']),
            'invalid_sample': parsed['invalid'][:20],
        }
        return summary

    def start_job(
        self,
        job_id,
        *,
        delay=None,
        retry_rounds=None,
        retry_failures=False,
        download_pdf=None,
        save_html=None,
        require_alias_dates=None,
        allow_kind_redirect=None,
        proxy=None,
        limit=None,
    ):
        ws = self._workspace(job_id)
        db_path = ws / 'patents.sqlite3'
        if not db_path.exists():
            raise FileNotFoundError(f'Job not found: {job_id}')

        with self._lock:
            existing = self._active.get(job_id)
            if existing and existing['thread'].is_alive():
                return self._summarize_workspace(job_id, ws)

            # Clear any leftover STOP flag before starting
            for flag in ('STOP', '停止采集.flag'):
                fp = ws / flag
                if fp.exists():
                    fp.unlink()

            cfg = self._read_config(ws)
            if delay is not None:
                cfg['delay'] = max(0.0, float(delay))
            if retry_rounds is not None:
                cfg['retry_rounds'] = max(0, int(retry_rounds))
            if download_pdf is not None:
                cfg['download_pdf'] = bool(download_pdf)
            if save_html is not None:
                cfg['save_html'] = bool(save_html)
            if require_alias_dates is not None:
                cfg['require_alias_dates'] = bool(require_alias_dates)
            if allow_kind_redirect is not None:
                cfg['allow_kind_redirect'] = bool(allow_kind_redirect)
            if proxy is not None:
                cfg['proxy'] = str(proxy).strip()
            if limit is not None:
                cfg['limit'] = max(0, int(limit))
            self._write_config(ws, cfg)

            pubs, dataset_id = runner.load_custom_publications(db_path, task_name='ALL')
            stop_event = threading.Event()
            state_box = {'stop_event': stop_event, 'progress': None, 'thread': None}

            def on_progress(prog):
                state_box['progress'] = prog

            effective_proxies = network.parse_proxies(proxy=cfg.get('proxy') or self.default_proxy)

            def worker():
                try:
                    runner.collect_publications(
                        workspace=ws,
                        db_path=db_path,
                        publications=pubs,
                        active_publications=pubs,
                        task_name='ALL',
                        dataset_id=dataset_id,
                        delay=float(cfg.get('delay', 3.0)),
                        limit=int(cfg.get('limit', 0)),
                        retry_rounds=int(cfg.get('retry_rounds', 2)),
                        retry_failures=bool(retry_failures),
                        require_alias_dates=bool(cfg.get('require_alias_dates', False)),
                        allow_kind_redirect=bool(cfg.get('allow_kind_redirect', True)),
                        download_pdf=bool(cfg.get('download_pdf', False)),
                        save_html=bool(cfg.get('save_html', True)),
                        save_page_meta=True,
                        proxies=effective_proxies or None,
                        transport_factory=self.transport_factory,
                        stop_event=stop_event,
                        on_progress=on_progress,
                        quiet=True,
                    )
                except Exception as exc:
                    runner.write_json(
                        ws / 'progress.json',
                        {
                            'state': 'failed',
                            'error': str(exc),
                            'updated_at': store.now(),
                            'task': 'ALL',
                            'task_total': len(pubs),
                        },
                    )

            thread = threading.Thread(target=worker, name=f'collector-{job_id}', daemon=True)
            state_box['thread'] = thread
            self._active[job_id] = state_box
            thread.start()

        return self.get_job(job_id)

    def stop_job(self, job_id):
        ws = self._workspace(job_id)
        if not (ws / 'patents.sqlite3').exists():
            raise FileNotFoundError(f'Job not found: {job_id}')
        (ws / 'STOP').write_text('stopped via web ui\n', encoding='utf-8')
        with self._lock:
            entry = self._active.get(job_id)
            if entry:
                entry['stop_event'].set()
        return self.get_job(job_id)

    def stop_all(self):
        with self._lock:
            entries = list(self._active.items())
        for job_id, entry in entries:
            entry['stop_event'].set()
            ws = self.jobs_dir / job_id
            if ws.exists():
                (ws / 'STOP').write_text('server shutdown\n', encoding='utf-8')
        for _, entry in entries:
            entry['thread'].join(timeout=5)

    def delete_job(self, job_id):
        if self.is_running(job_id):
            raise RuntimeError('任务正在运行中，请先停止后再删除')
        ws = self._workspace(job_id)
        if not ws.exists():
            raise FileNotFoundError(f'Job not found: {job_id}')
        shutil.rmtree(ws)
        return {'deleted': True, 'job_id': job_id}

    def list_patents(self, job_id, status_filter='all', query='', offset=0, limit=50):
        ws = self._workspace(job_id)
        db_path = ws / 'patents.sqlite3'
        if not db_path.exists():
            raise FileNotFoundError(f'Job not found: {job_id}')
        offset = max(0, int(offset))
        limit = max(1, min(200, int(limit)))
        q_lower = str(query or '').strip().lower()

        where_clauses = []
        if status_filter == 'complete':
            where_clauses.append("p.status = 'complete'")
        elif status_filter == 'pending':
            where_clauses.append("p.status != 'complete' AND la.outcome IS NULL")
        elif status_filter == 'failed':
            where_clauses.append("p.status != 'complete' AND la.outcome IS NOT NULL")

        cte = """
            WITH latest_attempts AS (
                SELECT a.publication, a.outcome, a.http_status, a.detail, a.attempted_at
                FROM attempts a
                JOIN (SELECT publication, MAX(id) AS max_id FROM attempts GROUP BY publication) m
                  ON a.id = m.max_id
            ),
            latest_docs AS (
                SELECT d.publication, d.language, length(d.description_text) AS description_chars,
                       d.source_url, d.method, d.retrieved_at
                FROM documents d
                JOIN (SELECT publication, MAX(id) AS max_id FROM documents GROUP BY publication) m
                  ON d.id = m.max_id
            )
        """
        from_sql = """
            FROM patents p
            LEFT JOIN latest_attempts la ON la.publication = p.publication
            LEFT JOIN latest_docs ld ON ld.publication = p.publication
        """
        params = []
        if q_lower:
            where_clauses.append('(LOWER(p.publication) LIKE ? OR LOWER(p.metadata_json) LIKE ?)')
            like = f'%{q_lower}%'
            params.extend([like, like])
        where_sql = (' WHERE ' + ' AND '.join(where_clauses)) if where_clauses else ''

        def row_to_item(r):
            pub, meta_raw, status, outcome, http_status, detail, lang, chars, src_url, method, retrieved_at = r
            meta = json.loads(meta_raw or '{}')
            gp = meta.get('_google_patents') or {}
            title = store._meta_val(meta, gp, ('Title', 'title', '标题', '发明名称', '专利名称'), 'title')
            return {
                'publication': pub,
                'status': status,
                'title': title,
                'publication_date': store._meta_val(
                    meta, gp, ('Publication Date', 'publication_date', '公开日', '公开（公告）日'), 'publication_date'
                ),
                'language': lang or gp.get('language', ''),
                'description_chars': chars or 0,
                'source_url': src_url or gp.get('canonical_url', ''),
                'method': method or '',
                'retrieved_at': retrieved_at or '',
                'outcome': outcome or ('complete' if status == 'complete' else 'pending'),
                'http_status': http_status,
                'detail': (detail or '')[:300],
                'pdf_file': gp.get('pdf_file', ''),
            }

        select_cols = """
            SELECT p.publication, p.metadata_json, p.status,
                   la.outcome, la.http_status, la.detail,
                   ld.language, ld.description_chars, ld.source_url, ld.method, ld.retrieved_at
        """
        c = sqlite3.connect('file:' + str(db_path) + '?mode=ro', uri=True)
        try:
            if not q_lower:
                total = c.execute(cte + ' SELECT COUNT(*) ' + from_sql + where_sql, params).fetchone()[0]
                rows = c.execute(
                    cte + select_cols + from_sql + where_sql + ' ORDER BY p.rowid LIMIT ? OFFSET ?',
                    [*params, limit, offset],
                ).fetchall()
                items = [row_to_item(r) for r in rows]
                return {'total': total, 'offset': offset, 'limit': limit, 'items': items}

            rows = c.execute(cte + select_cols + from_sql + where_sql + ' ORDER BY p.rowid', params).fetchall()
            matched = []
            for r in rows:
                item = row_to_item(r)
                if q_lower in item['publication'].lower() or q_lower in item['title'].lower():
                    matched.append(item)
            return {'total': len(matched), 'offset': offset, 'limit': limit, 'items': matched[offset : offset + limit]}
        finally:
            c.close()

    def get_patent_detail(self, job_id, publication):
        ws = self._workspace(job_id)
        db_path = ws / 'patents.sqlite3'
        if not db_path.exists():
            raise FileNotFoundError(f'Job not found: {job_id}')
        if not PUB_ID_RE.fullmatch(str(publication or '')):
            raise ValueError('Invalid publication')
        c = sqlite3.connect('file:' + str(db_path) + '?mode=ro', uri=True)
        try:
            row = c.execute(
                'SELECT publication, metadata_json, status FROM patents WHERE publication=?',
                (publication,),
            ).fetchone()
            if not row:
                raise FileNotFoundError(f'Publication not found: {publication}')
            meta = json.loads(row[1] or '{}')
            gp = meta.get('_google_patents') or {}
            doc_keys = [col[1] for col in c.execute('PRAGMA table_info(documents)')]
            docs = []
            for drow in c.execute('SELECT * FROM documents WHERE publication=? ORDER BY id', (publication,)):
                d = dict(zip(doc_keys, drow))
                d['paragraphs'] = json.loads(d.pop('paragraphs_json'))
                docs.append(d)
            attempts = [
                {'attempted_at': r[0], 'url': r[1], 'http_status': r[2], 'outcome': r[3], 'detail': r[4]}
                for r in c.execute(
                    'SELECT attempted_at, url, http_status, outcome, detail FROM attempts WHERE publication=? ORDER BY id DESC LIMIT 20',
                    (publication,),
                )
            ]
            return {
                'publication': row[0],
                'status': row[2],
                'metadata': meta,
                'google_patents': gp,
                'documents': docs,
                'attempts': attempts,
            }
        finally:
            c.close()

    def build_export_file(self, job_id, kind, text_mode='all'):
        ws = self._workspace(job_id)
        db_path = ws / 'patents.sqlite3'
        if not db_path.exists():
            raise FileNotFoundError(f'Job not found: {job_id}')
        if text_mode not in ('all', 'original', 'translated'):
            text_mode = 'all'
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix='patent-export-'))
        if kind == 'db':
            out = tmp_dir / f'{job_id}.sqlite3'
            src = sqlite3.connect(db_path, timeout=30)
            dst = sqlite3.connect(out)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            return out, f'{job_id}.sqlite3', 'application/octet-stream', tmp_dir

        c = sqlite3.connect('file:' + str(db_path) + '?mode=ro', uri=True)
        try:
            if kind == 'jsonl':
                out = tmp_dir / f'{job_id}.jsonl'
                store.export_jsonl(c, out)
                return out, f'{job_id}.jsonl', 'application/x-ndjson; charset=utf-8', tmp_dir
            if kind in ('jsonl.gz', 'jsonl_gz'):
                out = tmp_dir / f'{job_id}.jsonl.gz'
                store.export_jsonl_gz(c, out)
                return out, f'{job_id}.jsonl.gz', 'application/gzip', tmp_dir
            if kind == 'csv':
                out = tmp_dir / f'{job_id}.csv'
                store.export_csv(c, out, text_mode=text_mode)
                return out, f'{job_id}.csv', 'text/csv; charset=utf-8', tmp_dir
            if kind == 'zip':
                out = tmp_dir / f'{job_id}_patents.zip'
                store.export_zip(c, out, workspace=ws, text_mode=text_mode)
                return out, f'{job_id}_patents.zip', 'application/zip', tmp_dir
            if kind == 'failures':
                out = tmp_dir / f'{job_id}_failures.csv'
                with out.open('w', encoding='utf-8-sig', newline='') as f:
                    writer = csv.writer(f)
                    writer.writerow(['publication', 'outcome', 'http_status', 'detail'])
                    rows = c.execute(
                        """
                        SELECT p.publication, COALESCE(a.outcome, 'not_attempted'), a.http_status, COALESCE(a.detail, '')
                        FROM patents p
                        LEFT JOIN (
                            SELECT publication, MAX(id) AS max_id FROM attempts GROUP BY publication
                        ) m ON m.publication = p.publication
                        LEFT JOIN attempts a ON a.id = m.max_id
                        WHERE p.status != 'complete'
                        ORDER BY p.rowid
                        """
                    )
                    for row in rows:
                        writer.writerow(row)
                return out, f'{job_id}_failures.csv', 'text/csv; charset=utf-8', tmp_dir
            raise ValueError(f'Unsupported export format: {kind}')
        finally:
            c.close()


def create_server(host='127.0.0.1', port=8000, jobs_dir='work-jobs', transport_factory=None, default_proxy=None):
    manager = JobManager(jobs_dir=jobs_dir, transport_factory=transport_factory, default_proxy=default_proxy)
    ui_html = pathlib.Path(__file__).with_name('web_ui.html').read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # Quiet standard stderr access log unless explicitly debugging
            return

        def _send_json(self, payload, status=HTTPStatus.OK):
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self):
            length = int(self.headers.get('Content-Length', '0') or '0')
            if length > MAX_BODY_BYTES:
                raise ValueError('Upload payload too large (max 128MB)')
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode('utf-8'))

        def _send_file(self, path, download_name, content_type):
            size = path.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(size))
            quoted = urllib.parse.quote(download_name)
            self.send_header(
                'Content-Disposition',
                f"attachment; filename=\"{download_name}\"; filename*=UTF-8''{quoted}",
            )
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            with path.open('rb') as f:
                shutil.copyfileobj(f, self.wfile)

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if path in ('/', '/index.html'):
                    self.send_response(HTTPStatus.OK)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(ui_html)))
                    self.end_headers()
                    self.wfile.write(ui_html)
                    return
                if path == '/api/jobs':
                    self._send_json({'jobs': manager.list_jobs()})
                    return
                parts = [p for p in path.split('/') if p]
                if len(parts) >= 3 and parts[0] == 'api' and parts[1] == 'jobs':
                    job_id = parts[2]
                    if len(parts) == 3:
                        self._send_json(manager.get_job(job_id))
                        return
                    if len(parts) == 4 and parts[3] == 'patents':
                        res = manager.list_patents(
                            job_id,
                            status_filter=qs.get('status', ['all'])[0],
                            query=qs.get('q', [''])[0],
                            offset=int(qs.get('offset', ['0'])[0]),
                            limit=int(qs.get('limit', ['50'])[0]),
                        )
                        self._send_json(res)
                        return
                    if len(parts) == 5 and parts[3] == 'patents':
                        self._send_json(manager.get_patent_detail(job_id, urllib.parse.unquote(parts[4])))
                        return
                    if len(parts) == 5 and parts[3] == 'download':
                        text_mode = qs.get('text_mode', ['all'])[0]
                        out_path, filename, content_type, tmp_dir = manager.build_export_file(
                            job_id, parts[4], text_mode=text_mode
                        )
                        try:
                            self._send_file(out_path, filename, content_type)
                        finally:
                            shutil.rmtree(tmp_dir, ignore_errors=True)
                        return
                self._send_json({'error': 'Not found'}, status=HTTPStatus.NOT_FOUND)
            except FileNotFoundError as e:
                self._send_json({'error': str(e)}, status=HTTPStatus.NOT_FOUND)
            except ValueError as e:
                self._send_json({'error': str(e)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as e:
                self._send_json({'error': str(e)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            parts = [p for p in path.split('/') if p]
            try:
                body = self._read_json_body()
                if path == '/api/preview':
                    res = manager.preview_inputs(
                        files_payload=body.get('files'),
                        text=body.get('text'),
                        column=body.get('column'),
                    )
                    self._send_json(res)
                    return
                if path == '/api/jobs':
                    res = manager.create_or_append_job(
                        files_payload=body.get('files'),
                        text=body.get('text'),
                        column=body.get('column'),
                        job_name=body.get('job_name'),
                        job_id=body.get('job_id'),
                        delay=body.get('delay'),
                        retry_rounds=body.get('retry_rounds'),
                        download_pdf=body.get('download_pdf'),
                        save_html=body.get('save_html'),
                        require_alias_dates=body.get('require_alias_dates'),
                        allow_kind_redirect=body.get('allow_kind_redirect'),
                        proxy=body.get('proxy'),
                        limit=body.get('limit'),
                        auto_start=body.get('auto_start', True),
                    )
                    self._send_json(res, status=HTTPStatus.CREATED)
                    return
                if len(parts) == 4 and parts[0] == 'api' and parts[1] == 'jobs':
                    job_id, action = parts[2], parts[3]
                    if action == 'start':
                        res = manager.start_job(
                            job_id,
                            delay=body.get('delay'),
                            retry_rounds=body.get('retry_rounds'),
                            retry_failures=bool(body.get('retry_failures', False)),
                            download_pdf=body.get('download_pdf'),
                            save_html=body.get('save_html'),
                            require_alias_dates=body.get('require_alias_dates'),
                            allow_kind_redirect=body.get('allow_kind_redirect'),
                            proxy=body.get('proxy'),
                            limit=body.get('limit'),
                        )
                        self._send_json(res)
                        return
                    if action == 'stop':
                        self._send_json(manager.stop_job(job_id))
                        return
                    if action == 'append':
                        res = manager.create_or_append_job(
                            files_payload=body.get('files'),
                            text=body.get('text'),
                            column=body.get('column'),
                            job_id=job_id,
                            auto_start=bool(body.get('auto_start', False)),
                        )
                        self._send_json(res)
                        return
                self._send_json({'error': 'Not found'}, status=HTTPStatus.NOT_FOUND)
            except FileNotFoundError as e:
                self._send_json({'error': str(e)}, status=HTTPStatus.NOT_FOUND)
            except (ValueError, RuntimeError) as e:
                self._send_json({'error': str(e)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as e:
                self._send_json({'error': str(e)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_DELETE(self):
            parsed = urllib.parse.urlsplit(self.path)
            parts = [p for p in parsed.path.split('/') if p]
            try:
                if len(parts) == 3 and parts[0] == 'api' and parts[1] == 'jobs':
                    self._send_json(manager.delete_job(parts[2]))
                    return
                self._send_json({'error': 'Not found'}, status=HTTPStatus.NOT_FOUND)
            except FileNotFoundError as e:
                self._send_json({'error': str(e)}, status=HTTPStatus.NOT_FOUND)
            except (ValueError, RuntimeError) as e:
                self._send_json({'error': str(e)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as e:
                self._send_json({'error': str(e)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    server = ThreadingHTTPServer((host, int(port)), Handler)
    server.manager = manager
    return server


def serve(host='127.0.0.1', port=8000, jobs_dir='work-jobs', open_browser=False, proxy=None):
    server = create_server(host=host, port=port, jobs_dir=jobs_dir, default_proxy=proxy)
    actual_port = server.server_address[1]
    url = f'http://{host}:{actual_port}'
    print(f'Patent Batch Collector Web UI running at {url} (jobs dir: {pathlib.Path(jobs_dir).resolve()})', flush=True)
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nStopping active jobs and shutting down...', flush=True)
    finally:
        server.manager.stop_all()
        server.server_close()
