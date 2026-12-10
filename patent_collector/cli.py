import argparse
import hashlib
import json
import pathlib
import sqlite3

from . import inputs, runner, store, tasks, web
from .network import PersistentHTTP

write_json = runner.write_json
process_lock = runner.process_lock


def paths(args):
    workspace = pathlib.Path(args.workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace, pathlib.Path(args.db).resolve() if args.db else workspace / 'patents.sqlite3'


def dataset(args):
    path = pathlib.Path(args.manifest).resolve()
    manifest = json.loads(path.read_text(encoding='utf-8'))
    pubs = tasks.validate_dataset(manifest, path.parent)
    return path, manifest, pubs


def adopt(c, manifest, pubs):
    existing = c.execute("SELECT value FROM settings WHERE key='dataset_id'").fetchone()
    if existing and existing[0] != manifest['dataset_id']:
        raise ValueError('Database dataset_id differs from manifest')
    if {r[0] for r in c.execute('SELECT publication FROM patents')} != set(pubs):
        raise ValueError('Database publication list differs from master; initialize with the source files')
    c.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', ('dataset_id', manifest['dataset_id']))
    c.commit()


def initialize(args):
    workspace, db = paths(args)
    path, manifest, pubs = dataset(args)
    sources = pathlib.Path(args.sources)
    for entry in manifest['sources']:
        p = sources / entry['file']
        if hashlib.sha256(p.read_bytes()).hexdigest() != entry['sha256']:
            raise ValueError('Source checksum mismatch: ' + str(p))
    c = store.connect(db)
    try:
        existing = c.execute("SELECT value FROM settings WHERE key='dataset_id'").fetchone()
        if existing and existing[0] != manifest['dataset_id']:
            raise ValueError('Workspace belongs to another dataset')
        with c:
            for pub, file, row, metadata in tasks.iter_records(manifest, path.parent, sources):
                c.execute(
                    'INSERT OR IGNORE INTO patents(publication,metadata_json) VALUES(?,?)',
                    (pub, json.dumps(metadata, ensure_ascii=False)),
                )
                c.execute('INSERT OR IGNORE INTO inputs VALUES(?,?,?)', (pub, file, row))
        adopt(c, manifest, pubs)
        print(json.dumps({'initialized': True, 'database': str(db), 'publications': len(pubs)}, ensure_ascii=False))
    finally:
        c.close()


def run(args):
    workspace, db = paths(args)
    if not db.exists():
        raise ValueError('Run init first, or pass --db for the existing database')
    path, manifest, master = dataset(args)
    publications = tasks.load_task(manifest, path.parent, args.task)
    active_publications = publications
    if args.publications_file:
        selected = [p.strip() for p in pathlib.Path(args.publications_file).read_text(encoding='utf-8').splitlines() if p.strip()]
        if not set(selected) <= set(publications):
            raise ValueError('Requested publication does not belong to this task')
        active_publications = [p for p in publications if p in set(selected)]
    return runner.collect_publications(
        workspace=workspace,
        db_path=db,
        publications=publications,
        active_publications=active_publications,
        task_name=args.task,
        dataset_id=manifest['dataset_id'],
        delay=args.delay,
        limit=args.limit,
        retry_rounds=args.retry_rounds,
        network_pause=args.network_pause,
        max_network_pauses=args.max_network_pauses,
        access_pause=args.access_pause,
        max_access_pauses=args.max_access_pauses,
        retry_failures=args.retry_failures,
        require_alias_dates=True,
        allow_kind_redirect=False,
        download_pdf=args.download_pdf,
        save_page_meta=False,
        proxy=args.proxy,
        transport_factory=PersistentHTTP,
        adopt_fn=lambda c: adopt(c, manifest, master),
    )


def batch(args):
    workspace, db = paths(args)
    if args.input or args.publications:
        parsed = inputs.load_inputs(
            paths=args.input,
            publications=args.publications,
            column=args.column,
        )
        if not parsed['records']:
            raise ValueError('No valid publication numbers found in provided input')
        default_name = args.job_name or (pathlib.Path(args.input[0]).name if args.input else workspace.name)
        info = runner.init_custom_workspace(
            workspace=workspace,
            records=parsed['records'],
            db=db,
            job_name=default_name,
            task_name='ALL',
        )
        print(
            json.dumps(
                {
                    'batch_loaded': True,
                    'workspace': info['workspace'],
                    'database': info['database'],
                    'added': info['added'],
                    'total_publications': info['total_publications'],
                    'duplicates_skipped': parsed['duplicates'],
                    'invalid_skipped': len(parsed['invalid']),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    elif not db.exists():
        raise ValueError('Provide --input and/or --publications, or point --workspace/--db to an existing batch database')

    publications, dataset_id = runner.load_custom_publications(db, task_name='ALL')
    if not publications:
        raise ValueError('No publications found in workspace database')

    code = runner.collect_publications(
        workspace=workspace,
        db_path=db,
        publications=publications,
        active_publications=publications,
        task_name='ALL',
        dataset_id=dataset_id,
        delay=args.delay,
        limit=args.limit,
        retry_rounds=args.retry_rounds,
        network_pause=args.network_pause,
        max_network_pauses=args.max_network_pauses,
        access_pause=args.access_pause,
        max_access_pauses=args.max_access_pauses,
        retry_failures=args.retry_failures,
        require_alias_dates=args.strict_alias_dates,
        allow_kind_redirect=not args.strict_kind_code,
        download_pdf=args.download_pdf,
        save_page_meta=True,
        proxy=args.proxy,
        transport_factory=PersistentHTTP,
    )

    if args.export_jsonl or args.export_csv or args.export_zip:
        c = sqlite3.connect('file:' + str(db) + '?mode=ro', uri=True)
        try:
            if args.export_jsonl:
                store.export_jsonl(c, args.export_jsonl)
            if args.export_csv:
                store.export_csv(c, args.export_csv, text_mode=args.text_mode)
            if args.export_zip:
                store.export_zip(c, args.export_zip, workspace=workspace, text_mode=args.text_mode)
        finally:
            c.close()
    return code


def main():
    parser = argparse.ArgumentParser(
        description='支持上传/导入任意公开号清单及双机分片断点续抓的 Google Patents 批量下载工具'
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('prepare', help='从任意清单文件（TXT/CSV/TSV/XLSX/JSONL）生成双机分片 manifest 与 A/B 清单')
    p.add_argument('--sources', nargs='+', required=True)
    p.add_argument('--output', default='data')
    p.add_argument('--column', help='CSV/TSV/XLSX 中公开号所在列名或列序号（默认自动识别）')

    p = sub.add_parser('batch', help='直接导入任意公开号清单（TXT/CSV/TSV/XLSX/JSONL 或命令行号列表）并批量下载')
    p.add_argument('-i', '--input', nargs='+', help='一个或多个公开号清单文件（支持 .txt/.csv/.tsv/.xlsx/.json/.jsonl）')
    p.add_argument('-p', '--publications', nargs='+', help='直接在命令行传入一个或多个公开号或 Google Patents URL')
    p.add_argument('--column', help='表格文件中公开号所在列名或列序号（默认自动识别）')
    p.add_argument('--workspace', default='work-batch')
    p.add_argument('--db')
    p.add_argument('--job-name')
    p.add_argument('--delay', type=float, default=3)
    p.add_argument('--limit', type=int, default=0)
    p.add_argument('--retry-rounds', type=int, default=2)
    p.add_argument('--network-pause', type=int, default=300)
    p.add_argument('--max-network-pauses', type=int, default=12)
    p.add_argument('--access-pause', type=int, default=1800)
    p.add_argument('--max-access-pauses', type=int, default=3)
    p.add_argument('--retry-failures', action='store_true')
    p.add_argument('--download-pdf', action='store_true', help='同时下载页面提供的官方专利 PDF（支持对已完成项补下）')
    p.add_argument('--strict-alias-dates', action='store_true', help='严格要求日期元数据才执行韩/日编号格式兼容')
    p.add_argument('--strict-kind-code', action='store_true', help='禁用无种类码公开号（如 US7654321）的自动重定向解析')
    p.add_argument('--proxy', help='HTTP 代理地址（如 http://127.0.0.1:7890；留空自动读取 HTTPS_PROXY/HTTP_PROXY）')
    p.add_argument('--text-mode', choices=['all', 'original', 'translated'], default='all', help='导出 CSV/ZIP 时的正文语言模式')
    p.add_argument('--export-jsonl', help='抓取结束后自动导出 JSONL 到指定路径')
    p.add_argument('--export-csv', help='抓取结束后自动导出 CSV（Excel 兼容）到指定路径')
    p.add_argument('--export-zip', help='抓取结束后自动打包导出 ZIP（含逐件 TXT/CSV/JSONL/PDF）到指定路径')

    p = sub.add_parser('serve', aliases=['web'], help='启动本地 Web 界面，支持拖拽上传任意公开号清单并批量下载')
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=8000)
    p.add_argument('--jobs-dir', default='work-jobs')
    p.add_argument('--proxy', help='默认 HTTP 代理地址（如 http://127.0.0.1:7890）')
    p.add_argument('--open', action='store_true', dest='open_browser', help='启动后自动在浏览器打开')

    for command in ['init', 'run', 'status', 'export']:
        p = sub.add_parser(command)
        p.add_argument('--workspace', default='work')
        p.add_argument('--db')
        if command in ('init', 'run'):
            p.add_argument('--manifest', default='data/manifest.json')
        if command == 'init':
            p.add_argument('--sources', default='data/sources')
        if command == 'export':
            p.add_argument('--output', required=True)
            p.add_argument('--format', choices=['auto', 'jsonl', 'csv', 'zip'], default='auto')
            p.add_argument('--text-mode', choices=['all', 'original', 'translated'], default='all')
        if command == 'run':
            p.add_argument('--task', choices=['A', 'B'], required=True)
            p.add_argument('--delay', type=float, default=5)
            p.add_argument('--limit', type=int, default=0)
            p.add_argument('--retry-rounds', type=int, default=2)
            p.add_argument('--network-pause', type=int, default=300)
            p.add_argument('--max-network-pauses', type=int, default=12)
            p.add_argument('--access-pause', type=int, default=1800)
            p.add_argument('--max-access-pauses', type=int, default=3)
            p.add_argument('--publications-file')
            p.add_argument('--retry-failures', action='store_true')
            p.add_argument('--download-pdf', action='store_true')
            p.add_argument('--proxy', help='HTTP 代理地址（留空自动读取 HTTPS_PROXY/HTTP_PROXY）')

    p = sub.add_parser('merge')
    p.add_argument('--target', required=True)
    p.add_argument('--inputs', nargs='+', required=True)

    args = parser.parse_args()
    if args.command == 'prepare':
        print(json.dumps(tasks.prepare(args.sources, args.output, column=args.column), ensure_ascii=False, indent=2))
    elif args.command == 'init':
        initialize(args)
    elif args.command == 'run':
        if args.delay < 0 or args.limit < 0:
            parser.error('delay/limit must be non-negative')
        return run(args)
    elif args.command == 'batch':
        if args.delay < 0 or args.limit < 0:
            parser.error('delay/limit must be non-negative')
        return batch(args)
    elif args.command in ('serve', 'web'):
        web.serve(
            host=args.host,
            port=args.port,
            jobs_dir=args.jobs_dir,
            open_browser=args.open_browser,
            proxy=args.proxy,
        )
    elif args.command == 'merge':
        print(json.dumps(store.merge_databases(args.target, args.inputs), ensure_ascii=False, indent=2))
    else:
        workspace, db = paths(args)
        if not db.exists():
            raise ValueError('Database not found: ' + str(db))
        if args.command == 'status':
            c = sqlite3.connect('file:' + str(db) + '?mode=ro', uri=True)
            report = {
                'checked_at': store.now(),
                'counts': dict(c.execute('SELECT status,COUNT(*) FROM patents GROUP BY status')),
                'last_progress': json.loads((workspace / 'progress.json').read_text(encoding='utf-8'))
                if (workspace / 'progress.json').exists()
                else None,
            }
            c.close()
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            fmt = args.format
            if fmt == 'auto':
                lower = str(args.output).lower()
                fmt = 'zip' if lower.endswith('.zip') else 'csv' if lower.endswith('.csv') else 'jsonl'
            c = sqlite3.connect('file:' + str(db) + '?mode=ro', uri=True)
            try:
                if fmt == 'zip':
                    store.export_zip(c, args.output, workspace=workspace, text_mode=args.text_mode)
                elif fmt == 'csv':
                    store.export_csv(c, args.output, text_mode=args.text_mode)
                else:
                    store.export_jsonl(c, args.output)
            finally:
                c.close()
    return 0
