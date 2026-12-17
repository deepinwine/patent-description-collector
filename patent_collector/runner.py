"""Reusable resumable patent collection runner for both fixed-manifest and arbitrary lists."""
import contextlib
import csv
import gzip
import hashlib
import json
import os
import pathlib
import time
from . import access, store, tasks
from .figures import save_figures
from .identifiers import fetch_description
from .network import AccessLimited, NetworkFailure, PersistentHTTP
from .pdf_text import download_official_pdf, fallback as pdf_fallback


def write_json(path, data):
    path = pathlib.Path(path)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)


@contextlib.contextmanager
def process_lock(workspace):
    workspace = pathlib.Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    path = workspace / 'collector.lock'
    with path.open('a+b') as f:
        f.seek(0)
        f.write(b'0')
        f.flush()
        f.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise RuntimeError('A collector is already running in this workspace') from e
        try:
            yield
        finally:
            f.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_UN)


def ensure_task_table(c):
    c.executescript(
        'CREATE TABLE IF NOT EXISTS task_members(task TEXT,position INTEGER,publication TEXT,PRIMARY KEY(task,publication));'
        'CREATE INDEX IF NOT EXISTS task_member_pub ON task_members(publication);'
    )


def init_custom_workspace(workspace, records, db=None, job_name=None, task_name='ALL'):
    """Initialize or append arbitrary publication records into a custom workspace SQLite database."""
    workspace = pathlib.Path(workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    db_path = pathlib.Path(db).resolve() if db else workspace / 'patents.sqlite3'
    c = store.connect(db_path)
    try:
        ensure_task_table(c)
        mode_row = c.execute("SELECT value FROM settings WHERE key='mode'").fetchone()
        assigned_row = c.execute("SELECT value FROM settings WHERE key='assigned_task'").fetchone()
        if mode_row and mode_row[0] != 'custom':
            raise ValueError('Workspace belongs to a fixed-manifest dataset; use a separate workspace for custom lists')
        if not mode_row and assigned_row and assigned_row[0] in ('A', 'B'):
            raise ValueError('Workspace belongs to a fixed A/B shard; use a separate workspace for custom lists')

        existing_pubs = {
            r[0] for r in c.execute('SELECT publication FROM task_members WHERE task=?', (task_name,))
        }
        max_pos = c.execute(
            'SELECT COALESCE(MAX(position), 0) FROM task_members WHERE task=?',
            (task_name,),
        ).fetchone()[0]

        added = 0
        with c:
            for pub, source_file, source_row, metadata in records:
                meta_json = json.dumps(metadata or {}, ensure_ascii=False)
                cur = c.execute(
                    'INSERT OR IGNORE INTO patents(publication,metadata_json) VALUES(?,?)',
                    (pub, meta_json),
                )
                if cur.rowcount == 0 and metadata:
                    old = c.execute('SELECT metadata_json FROM patents WHERE publication=?', (pub,)).fetchone()
                    if old and old[0] in ('', '{}'):
                        c.execute('UPDATE patents SET metadata_json=? WHERE publication=?', (meta_json, pub))
                c.execute(
                    'INSERT OR IGNORE INTO inputs(publication,source_file,source_row) VALUES(?,?,?)',
                    (pub, str(source_file), int(source_row)),
                )
                if pub not in existing_pubs:
                    max_pos += 1
                    c.execute(
                        'INSERT OR IGNORE INTO task_members(task,position,publication) VALUES(?,?,?)',
                        (task_name, max_pos, pub),
                    )
                    existing_pubs.add(pub)
                    added += 1

            all_pubs = [
                r[0]
                for r in c.execute(
                    'SELECT publication FROM task_members WHERE task=? ORDER BY position',
                    (task_name,),
                )
            ]
            if not all_pubs:
                raise ValueError('No valid publication numbers provided')
            dataset_id = tasks.task_digest(all_pubs)
            now = store.now()
            c.execute("INSERT OR REPLACE INTO settings VALUES('mode','custom')")
            c.execute("INSERT OR REPLACE INTO settings VALUES('assigned_task',?)", (task_name,))
            c.execute("INSERT OR REPLACE INTO settings VALUES('dataset_id',?)", (dataset_id,))
            c.execute("INSERT OR IGNORE INTO settings VALUES('created_at',?)", (now,))
            c.execute("INSERT OR REPLACE INTO settings VALUES('updated_at',?)", (now,))
            if job_name:
                c.execute("INSERT OR REPLACE INTO settings VALUES('job_name',?)", (str(job_name),))

        return {
            'workspace': str(workspace),
            'database': str(db_path),
            'added': added,
            'total_publications': len(all_pubs),
            'dataset_id': dataset_id,
            'publications': all_pubs,
        }
    finally:
        c.close()


def load_custom_publications(db_path, task_name='ALL'):
    c = store.connect(db_path)
    try:
        ensure_task_table(c)
        pubs = [
            r[0]
            for r in c.execute(
                'SELECT publication FROM task_members WHERE task=? ORDER BY position',
                (task_name,),
            )
        ]
        if not pubs:
            pubs = [r[0] for r in c.execute('SELECT publication FROM patents ORDER BY rowid')]
        dataset_row = c.execute("SELECT value FROM settings WHERE key='dataset_id'").fetchone()
        dataset_id = dataset_row[0] if dataset_row else (tasks.task_digest(pubs) if pubs else '')
        return pubs, dataset_id
    finally:
        c.close()


def collect_publications(
    workspace,
    db_path,
    publications,
    active_publications,
    task_name,
    dataset_id,
    *,
    delay=5.0,
    limit=0,
    retry_rounds=2,
    network_pause=300,
    max_network_pauses=12,
    access_pause=1800,
    max_access_pauses=1,
    retry_failures=False,
    require_alias_dates=True,
    allow_kind_redirect=False,
    download_pdf=False,
    download_figures=False,
    save_html=True,
    save_page_meta=False,
    proxy=None,
    proxies=None,
    transport_factory=None,
    adopt_fn=None,
    stop_event=None,
    on_progress=None,
    quiet=False,
):
    """Run collection. max_access_pauses is accepted for compatibility, always stop on first block."""
    workspace = pathlib.Path(workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    db_path = pathlib.Path(db_path).resolve()
    transport_cls = transport_factory or PersistentHTTP

    with process_lock(workspace):
        c = store.connect(db_path)
        if proxies:
            transport = transport_cls(proxies=proxies)
        elif proxy:
            transport = transport_cls(proxy=proxy)
        else:
            transport = transport_cls()
        if adopt_fn:
            adopt_fn(c)
        ensure_task_table(c)
        assigned = c.execute("SELECT value FROM settings WHERE key='assigned_task'").fetchone()
        if assigned and assigned[0] != task_name:
            transport.close()
            c.close()
            raise ValueError('Use a separate workspace for a different task')
        c.execute("INSERT OR REPLACE INTO settings VALUES('assigned_task',?)", (task_name,))
        c.executemany(
            'INSERT OR IGNORE INTO task_members VALUES(?,?,?)',
            ((task_name, i, p) for i, p in enumerate(publications, 1)),
        )
        c.commit()

        started_mono = time.monotonic()
        progress = {
            'started_at': store.now(),
            'pid': os.getpid(),
            'task': task_name,
            'dataset_id': dataset_id,
            'task_total': len(publications),
            'requested': 0,
            'newly_complete': 0,
            'errors': 0,
            'pdfs_backfilled': 0,
            'state': 'running',
            'database': str(db_path),
        }
        network_streak = 0
        network_pauses = 0
        processed_limit = 0

        def stopped():
            if stop_event is not None and stop_event.is_set():
                return True
            return (workspace / 'STOP').exists() or (workspace / '停止采集.flag').exists()

        def sleep_interruptible(seconds):
            if seconds <= 0:
                return True
            until = time.monotonic() + seconds
            while time.monotonic() < until:
                if stopped():
                    return False
                time.sleep(min(0.5, max(0.0, until - time.monotonic())))
            return True

        def emit(state=None, **extra):
            if state:
                progress['state'] = state
            progress.update(extra)
            progress['updated_at'] = store.now()
            progress['task_complete'] = c.execute(
                "SELECT COUNT(*) FROM task_members t JOIN patents p ON p.publication=t.publication WHERE t.task=? AND p.status='complete'",
                (task_name,),
            ).fetchone()[0]
            progress['task_remaining'] = len(publications) - progress['task_complete']
            progress['all_database_complete'] = c.execute(
                "SELECT COUNT(*) FROM patents WHERE status='complete'"
            ).fetchone()[0]
            if progress['requested'] > 0 and progress['task_remaining'] > 0:
                elapsed = max(0.01, time.monotonic() - started_mono)
                rate = elapsed / progress['requested']
                progress['avg_seconds_per_item'] = round(rate, 2)
                progress['eta_seconds'] = int(round(rate * progress['task_remaining']))
            else:
                progress['eta_seconds'] = 0 if progress['task_remaining'] == 0 else None
            write_json(workspace / 'progress.json', progress)
            if (workspace / '采集进度.json').exists():
                write_json(
                    workspace / '采集进度.json',
                    {
                        'updated_at': progress['updated_at'],
                        'total_patents': c.execute('SELECT COUNT(*) FROM patents').fetchone()[0],
                        'status': dict(c.execute('SELECT status,COUNT(*) FROM patents GROUP BY status')),
                        'documents': c.execute('SELECT COUNT(*) FROM documents').fetchone()[0],
                        'run': progress,
                    },
                )
            if (workspace / '全量运行状态.json').exists():
                write_json(
                    workspace / '全量运行状态.json',
                    {
                        'updated_at': progress['updated_at'],
                        'pid': os.getpid(),
                        'state': progress['state'],
                        'task': task_name,
                    },
                )
            if on_progress:
                on_progress(dict(progress))
            if not quiet:
                print(json.dumps(progress, ensure_ascii=False), flush=True)

        def wait(seconds, state):
            emit(state, retry_after_seconds=seconds)
            until = time.monotonic() + seconds
            while time.monotonic() < until:
                if stopped():
                    return False
                time.sleep(min(1.0, max(0.0, until - time.monotonic())))
            emit('running')
            return True

        def pause_access(pub, exc):
            # Keep a durable deadline even if the supervisor restarts the process.
            seconds = max(0, access_pause, exc.retry_after)
            hold = {
                'access_reason': exc.reason, 'http_status': exc.status, 'publication': pub,
                'not_before': time.time() + seconds,
            }
            write_json(workspace / access.PAUSE_FILE, hold)
            url = 'https://patents.google.com/patent/' + pub + '/en'
            c.execute(
                'INSERT INTO attempts(publication,attempted_at,url,http_status,outcome,detail) VALUES(?,?,?,?,?,?)',
                (pub, store.now(), url, exc.status, 'blocked', str(exc)),
            )
            c.commit()
            access.signal_pool()
            transport.close()
            progress['requested'] += 1
            progress['errors'] += 1
            emit('paused_access_limit', retry_after_seconds=seconds, **hold)
            return False

        def attempt(pub):
            nonlocal network_streak, network_pauses, processed_limit
            url = 'https://patents.google.com/patent/' + pub + '/en'
            progress['current_publication'] = pub
            if stopped():
                emit('stopped')
                return False
            try:
                metadata = json.loads(
                    c.execute('SELECT metadata_json FROM patents WHERE publication=?', (pub,)).fetchone()[0]
                )
                result = fetch_description(
                    pub,
                    metadata,
                    transport.request,
                    require_alias_dates=require_alias_dates,
                    allow_kind_redirect=allow_kind_redirect,
                )
                if download_figures and result.get('identifier_resolution'):
                    collect_figures(pub, result['body'], result['requested_url'])
                result = pdf_fallback(
                    result,
                    pub,
                    workspace,
                    require_alias_dates=require_alias_dates,
                    proxy=proxy,
                )
                code = result['http_status']
                raw = result['body']
                url = result['requested_url']
                if code != 200:
                    outcome = 'not_found' if code == 404 else 'http_error'
                    detail = json.dumps(result['events'])
                else:
                    raw_sha = hashlib.sha256(raw).hexdigest()
                    if save_html:
                        name = f'html/{raw_sha[:2]}/{raw_sha[2:4]}/{pub}.{raw_sha}.html.gz'
                        local = workspace / name
                        local.parent.mkdir(parents=True, exist_ok=True)
                        with gzip.open(local, 'wb') as f:
                            f.write(raw)
                    else:
                        name = f'discarded:{raw_sha}'
                    pdf_file = result.get('pdf_source_file')
                    active_proxy = getattr(transport, 'current_proxy', None) or proxy
                    if download_pdf and not pdf_file and result.get('identifier_resolution'):
                        pdf_file = download_official_pdf(result, pub, workspace, proxy=active_proxy)
                    if save_page_meta or pdf_file:
                        store.save_page_metadata(c, pub, result.get('page_metadata'), pdf_file=pdf_file)
                    d = result.get('document')
                    if d:
                        store.save_document(
                            c,
                            d,
                            result.get('pdf_source_file', name)
                            if result.get('document_method') == 'google_patents_pdf_text'
                            else name,
                            result.get('document_method', 'google_patents_http_keepalive'),
                        )
                        outcome = 'complete'
                        detail = json.dumps(
                            {
                                'events': result['events'],
                                'characters': len(d['description_text']),
                                'paragraphs': len(d['paragraphs']),
                                'identifier_resolution': result.get('identifier_resolution'),
                                **({'pdf_file': pdf_file} if pdf_file else {}),
                            },
                            ensure_ascii=False,
                        )
                        progress['newly_complete'] += 1
                    else:
                        reason = result.get('error', 'no_description')
                        outcome = (
                            'no_description'
                            if reason in ('no_description', 'description_too_short', 'description_placeholder')
                            else 'identity_mismatch'
                            if reason.startswith(('identity', 'publication_mismatch'))
                            else 'parse_error'
                        )
                        detail = json.dumps(
                            {
                                'reason': reason,
                                'events': result['events'],
                                'identifier_resolution': result.get('identifier_resolution'),
                                'pdf_url': result.get('pdf_url'),
                                'pdf_error': result.get('pdf_error'),
                                **({'pdf_file': pdf_file} if pdf_file else {}),
                            },
                            ensure_ascii=False,
                        )
            except AccessLimited as e:
                return pause_access(pub, e)
            except NetworkFailure as e:
                outcome = 'network_error'
                detail = str(e)
                code = None

            c.execute(
                'INSERT INTO attempts(publication,attempted_at,url,http_status,outcome,detail) VALUES(?,?,?,?,?,?)',
                (pub, store.now(), url, code, outcome, detail),
            )
            c.commit()
            progress['requested'] += 1
            processed_limit += 1
            progress['errors'] += int(outcome != 'complete')
            network_streak = network_streak + 1 if outcome == 'network_error' else 0
            emit('running')
            if network_streak >= 5:
                network_pauses += 1
                network_streak = 0
                transport.close()
                if network_pauses >= max_network_pauses:
                    emit('paused_network_failure')
                    return False
                if not wait(network_pause, 'waiting_network'):
                    emit('stopped')
                    return False
            if limit and processed_limit >= limit:
                emit('limit_reached')
                return False
            if delay > 0 and not sleep_interruptible(delay):
                emit('stopped')
                return False
            return True

        def collect_figures(pub, body, url):
            active_proxy = getattr(transport, 'current_proxy', None) or proxy
            count, errors, complete = save_figures(
                c, pub, body, proxy=active_proxy, delay=delay, stopped=stopped,
            )
            outcome = 'figures_complete' if complete else 'figures_incomplete'
            c.execute(
                'INSERT INTO attempts(publication,attempted_at,url,outcome,detail) VALUES(?,?,?,?,?)',
                (pub, store.now(), url, outcome, json.dumps({'added': count, 'errors': errors})),
            )

        def backfill_figures():
            if not download_figures:
                return True
            attempted = 0
            for pub in active_publications:
                if stopped():
                    return False
                if limit and attempted >= limit:
                    break
                row = c.execute("""
                    SELECT metadata_json FROM patents WHERE publication=? AND status='complete'
                    AND NOT EXISTS (SELECT 1 FROM attempts
                                    WHERE publication=? AND outcome='figures_complete')
                """, (pub, pub)).fetchone()
                if not row:
                    continue
                attempted += 1
                cached = c.execute("""
                    SELECT source_file,source_sha256,source_url FROM documents
                    WHERE publication=? AND method='google_patents_http_keepalive' ORDER BY id DESC LIMIT 1
                """, (pub,)).fetchone()
                if cached and cached[0].endswith('.html.gz'):
                    try:
                        with gzip.open(workspace / cached[0], 'rb') as saved:
                            body = saved.read()
                    except (OSError, EOFError):
                        body = b''
                    if hashlib.sha256(body).hexdigest() == cached[1]:
                        collect_figures(pub, body, cached[2])
                        c.commit()
                        continue
                try:
                    result = fetch_description(
                        pub, json.loads(row[0]), transport.request,
                        require_alias_dates=require_alias_dates, allow_kind_redirect=allow_kind_redirect,
                    )
                except AccessLimited as e:
                    return pause_access(pub, e)
                if result.get('identifier_resolution'):
                    collect_figures(pub, result['body'], result['requested_url'])
                    c.commit()
                if delay > 0 and not sleep_interruptible(delay):
                    return False
            return True

        def backfill_missing_pdfs():
            """Download official PDFs for already-completed patents using stored pdf_url or cached HTML."""
            if not download_pdf:
                return True
            for pub in active_publications:
                if stopped():
                    emit('stopped')
                    return False
                row = c.execute('SELECT status, metadata_json FROM patents WHERE publication=?', (pub,)).fetchone()
                if not row or row[0] != 'complete':
                    continue
                meta = json.loads(row[1] or '{}')
                gp = meta.get('_google_patents') or {}
                existing_pdf = gp.get('pdf_file')
                if existing_pdf:
                    p = pathlib.Path(existing_pdf)
                    p = p if p.is_absolute() else workspace / p
                    if p.exists():
                        continue
                # Check if PDF already used as document source
                doc_row = c.execute(
                    'SELECT source_file, method FROM documents WHERE publication=? ORDER BY id DESC LIMIT 1',
                    (pub,),
                ).fetchone()
                if doc_row and doc_row[1] == 'google_patents_pdf_text':
                    p = pathlib.Path(doc_row[0])
                    p = p if p.is_absolute() else workspace / p
                    if p.exists():
                        continue
                fake_result = {'http_status': 200, 'page_metadata': gp}
                if not gp.get('pdf_url') and doc_row and doc_row[0]:
                    html_path = pathlib.Path(doc_row[0])
                    html_path = html_path if html_path.is_absolute() else workspace / html_path
                    if html_path.exists() and html_path.suffix == '.gz':
                        try:
                            fake_result['body'] = gzip.open(html_path, 'rb').read()
                        except Exception:
                            pass
                if not gp.get('pdf_url') and not fake_result.get('body'):
                    continue
                progress['current_publication'] = f'{pub} (PDF)'
                pdf_file = download_official_pdf(fake_result, pub, workspace, proxy=proxy)
                if pdf_file:
                    store.save_page_metadata(
                        c,
                        pub,
                        {'pdf_url': fake_result.get('pdf_url')} if fake_result.get('pdf_url') else None,
                        pdf_file=pdf_file,
                    )
                    c.commit()
                    progress['pdfs_backfilled'] += 1
                    emit('running')
            return True

        try:
            if isinstance(transport, PersistentHTTP):
                transport.min_interval = max(0, delay)
            hold = access.active_pause(workspace)
            if hold:
                if hold['access_reason'] != 'pool_paused':
                    emit('paused_access_limit', **hold)
                return 2
            emit('running')
            success = backfill_missing_pdfs() and backfill_figures()
            if success:
                for round_number in range(retry_rounds + 1):
                    pending = []
                    for pub in active_publications:
                        if c.execute('SELECT status FROM patents WHERE publication=?', (pub,)).fetchone()[0] == 'complete':
                            continue
                        if (
                            retry_failures
                            and round_number == 0
                            and not c.execute('SELECT 1 FROM attempts WHERE publication=?', (pub,)).fetchone()
                        ):
                            continue
                        if round_number:
                            last = c.execute(
                                'SELECT outcome FROM attempts WHERE publication=? ORDER BY id DESC LIMIT 1',
                                (pub,),
                            ).fetchone()
                            if not last or last[0] != 'network_error':
                                continue
                        pending.append(pub)
                    progress['round'] = round_number + 1
                    for pub in pending:
                        if not attempt(pub):
                            success = False
                            break
                    if not success:
                        break
            if (success or progress['state'] == 'limit_reached') and progress['requested'] and not progress['task_complete']:
                emit('finished_empty')
            elif success:
                emit('finished' if progress['task_remaining'] == 0 else 'finished_with_gaps')
            with (workspace / 'failures.csv').open('w', encoding='utf-8-sig', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(['publication', 'outcome', 'http_status', 'detail'])
                for pub in active_publications:
                    if c.execute('SELECT status FROM patents WHERE publication=?', (pub,)).fetchone()[0] != 'complete':
                        row = c.execute(
                            'SELECT outcome,http_status,detail FROM attempts WHERE publication=? ORDER BY id DESC LIMIT 1',
                            (pub,),
                        ).fetchone()
                        writer.writerow([pub, *(row or ('not_attempted', None, ''))])
            return 0 if progress['state'] in ('finished', 'finished_with_gaps', 'limit_reached') else 2
        except access.PoolPaused:
            emit('stopped', access_reason='pool_paused')
            return 2
        except KeyboardInterrupt:
            emit('stopped')
            return 2
        except Exception as e:
            emit('failed', error=str(e))
            raise
        finally:
            transport.close()
            c.close()
