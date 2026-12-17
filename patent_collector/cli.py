import argparse
import hashlib
import json
import pathlib
import sqlite3

from . import bq_pull, bulk, inputs, network, runner, store, tasks, web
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
    proxy_list = network.parse_proxies(proxy=args.proxy, proxy_file=args.proxy_file)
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
        download_figures=args.download_figures,
        save_html=not args.no_save_html,
        save_page_meta=False,
        proxies=proxy_list or None,
        transport_factory=PersistentHTTP,
        adopt_fn=lambda c: adopt(c, manifest, master),
    )


def _export_after_batch(db, workspace, args, suffix=''):
    if not (args.export_jsonl or args.export_jsonl_gz or args.export_csv or args.export_zip):
        return

    def with_suffix(path_str):
        if not suffix:
            return path_str
        p = pathlib.Path(path_str)
        if p.name.lower().endswith('.jsonl.gz'):
            return str(p.with_name(p.name[:-9] + suffix + '.jsonl.gz'))
        return str(p.with_name(p.stem + suffix + p.suffix))

    c = sqlite3.connect('file:' + str(db) + '?mode=ro', uri=True)
    try:
        if args.export_jsonl:
            store.export_jsonl(c, with_suffix(args.export_jsonl))
        if args.export_jsonl_gz:
            store.export_jsonl_gz(c, with_suffix(args.export_jsonl_gz))
        if args.export_csv:
            store.export_csv(c, with_suffix(args.export_csv), text_mode=args.text_mode)
        if args.export_zip:
            store.export_zip(c, with_suffix(args.export_zip), workspace=workspace, text_mode=args.text_mode)
    finally:
        c.close()


def batch(args):
    workspace, db = paths(args)
    proxy_list = network.parse_proxies(proxy=args.proxy, proxy_file=args.proxy_file)

    # Chunked multi-database mode for massive lists (e.g. 100k - 2M patents)
    if args.chunk_size and args.chunk_size > 0:
        if args.db:
            raise ValueError('Cannot combine --chunk-size with single --db; each shard gets its own workspace database')
        manifest_path = workspace / 'shards_manifest.json'
        if args.input or args.publications:
            parsed = inputs.load_inputs(
                paths=args.input,
                publications=args.publications,
                column=args.column,
            )
            if not parsed['records']:
                raise ValueError('No valid publication numbers found in provided input')
            manifest = bulk.split_records_to_shards(parsed['records'], workspace, chunk_size=args.chunk_size)
            print(
                json.dumps(
                    {
                        'chunked_batch_initialized': True,
                        'workspace': str(workspace),
                        'total_publications': manifest['total_publications'],
                        'chunk_size': manifest['chunk_size'],
                        'shard_count': manifest['shard_count'],
                        'duplicates_skipped': parsed['duplicates'],
                        'invalid_skipped': len(parsed['invalid']),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
        elif manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        else:
            raise ValueError('Provide --input/--publications or point --workspace to an existing chunked workspace')

        selected_indices = bulk.parse_shard_selection(args.shards, manifest['shard_count'])
        overall_code = 0
        for shard in manifest['shards']:
            if shard['index'] not in selected_indices:
                continue
            shard_ws = workspace / shard['name']
            shard_db = shard_ws / 'patents.sqlite3'
            if not shard_db.exists():
                shard_records = inputs.parse_file(workspace / shard['jsonl_gz_file'])['records']
                runner.init_custom_workspace(
                    workspace=shard_ws,
                    records=shard_records,
                    db=shard_db,
                    job_name=f"{args.job_name or workspace.name}-{shard['name']}",
                    task_name='ALL',
                )
            pubs, dataset_id = runner.load_custom_publications(shard_db, task_name='ALL')
            code = runner.collect_publications(
                workspace=shard_ws,
                db_path=shard_db,
                publications=pubs,
                active_publications=pubs,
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
                download_figures=args.download_figures,
                save_html=not args.no_save_html,
                save_page_meta=True,
                proxies=proxy_list or None,
                transport_factory=PersistentHTTP,
            )
            if code != 0:
                overall_code = code
                break
            _export_after_batch(shard_db, shard_ws, args, suffix='_' + shard['name'])
        return overall_code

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
        download_figures=args.download_figures,
        save_html=not args.no_save_html,
        save_page_meta=True,
        proxies=proxy_list or None,
        transport_factory=PersistentHTTP,
    )

    if code == 0:
        _export_after_batch(db, workspace, args)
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
    p.add_argument('--access-pause', type=int, default=1800, help='受限后最短暂停秒数，遵守更长的 Retry-After，不自动重启')
    p.add_argument('--max-access-pauses', type=int, default=1, help='兼容旧参数，首次受限即停止')
    p.add_argument('--retry-failures', action='store_true')
    p.add_argument('--download-pdf', action='store_true', help='同时下载页面提供的官方专利 PDF（支持对已完成项补下）')
    p.add_argument('--download-figures', action='store_true', help='下载并保存页面附图缩略图，支持已完成项回填')
    p.add_argument('--no-save-html', action='store_true', help='不落盘原始 html.gz 缓存（大幅节省百万级任务的磁盘空间和文件数）')
    p.add_argument('--strict-alias-dates', action='store_true', help='严格要求日期元数据才执行韩/日编号格式兼容')
    p.add_argument('--strict-kind-code', action='store_true', help='禁用无种类码公开号（如 US7654321）的自动重定向解析')
    p.add_argument('--proxy', help='HTTP 代理地址（多项时仅使用首项，留空读取 HTTPS_PROXY/HTTP_PROXY）')
    p.add_argument('--proxy-file', help='代理列表文件（仅使用首项，遇到访问限制立即停止）')
    p.add_argument('--chunk-size', type=int, default=0, help='按每 N 件自动切分多个独立子分片库（建议大任务设为 50000）')
    p.add_argument('--shards', help='配合 --chunk-size 指定只运行部分分片，如 1 或 1-4 或 1,3,5')
    p.add_argument('--text-mode', choices=['all', 'original', 'translated'], default='all', help='导出 CSV/ZIP 时的正文语言模式')
    p.add_argument('--export-jsonl', help='抓取结束后自动导出 JSONL 到指定路径')
    p.add_argument('--export-jsonl-gz', help='抓取结束后自动导出压缩 JSONL.GZ（省 75%%~80%% 空间）')
    p.add_argument('--export-csv', help='抓取结束后自动导出 CSV（Excel 兼容）到指定路径')
    p.add_argument('--export-zip', help='抓取结束后自动打包导出 ZIP（含逐件 TXT/CSV/JSONL/PDF）到指定路径')

    p = sub.add_parser('split', help='将超大公开号清单按每片 N 件切分为多个独立分片文件（用于多机/分库采集）')
    p.add_argument('-i', '--input', nargs='+', required=True)
    p.add_argument('--column')
    p.add_argument('--output', default='custom_shards')
    p.add_argument('--chunk-size', type=int, default=50000)

    p = sub.add_parser('bigquery', help='为任意公开号清单生成 Google Patents Public Data (BigQuery) 批量导出包（CSV + SQL + 脚本）')
    p.add_argument('-i', '--input', nargs='+')
    p.add_argument('-p', '--publications', nargs='+')
    p.add_argument('--column')
    p.add_argument('--output', default='bq_export')
    p.add_argument('--dataset', default='YOUR_PROJECT.patent_work')
    p.add_argument('--table', default='target_publications')
    p.add_argument('--gcs-uri', default='gs://YOUR_BUCKET/patent_export/patents-*.jsonl.gz')

    p = sub.add_parser(
        'bq-pull',
        help='不经 Cloud Storage，直接通过 BigQuery API（REST / Storage Read API）断点拉取结果到本地 Parquet + DuckDB（0 出站流量费）',
    )
    p.add_argument('--table', help='BigQuery 目标结果表（格式 project.dataset.table，直接拉取不产生任何 SQL 费用）')
    p.add_argument('--dataset', help='配合 --input/--publications 自动建表查询时的目标数据集（如 focus-dragon-473609-t2.patent_work）')
    p.add_argument('-i', '--input', nargs='+', help='可选：直接传入任意公开号清单，自动上传并执行一次 JOIN 后直拉')
    p.add_argument('-p', '--publications', nargs='+', help='可选：直接在命令行传入公开号')
    p.add_argument('--column', help='表格文件中公开号所在列名或列序号')
    p.add_argument('--sql', help='可选：自定义 BigQuery SQL 文件（先 dry-run 检查扫描量再执行）')
    p.add_argument('--project', help='GCP 项目 ID（默认从 --table 或 --dataset 自动推断）')
    p.add_argument('--location', default='US', help='BigQuery 区域位置（patents-public-data 位于 US）')
    p.add_argument('--output', default='bq_local', help='本地输出目录（生成 parquet/、patents.duckdb、missing_descriptions.txt）')
    p.add_argument('--mode', choices=['auto', 'storage', 'rest'], default='auto', help='拉取方式：auto（优先 Storage Read API，断点续传自动用 REST）/ storage / rest')
    p.add_argument('--format', choices=['parquet', 'jsonl.gz'], default='parquet', dest='output_format', help='本地落盘格式（默认 ZSTD 压缩 Parquet）')
    p.add_argument('--rows-per-file', type=int, default=25000, help='每个分片 Parquet/JSONL.GZ 文件的行数（默认 25000）')
    p.add_argument('--page-size', type=int, default=2000, help='REST API 分页大小（默认 2000）')
    p.add_argument('--prefer-languages', nargs='+', default=['zh', 'en', 'ja', 'ko'])
    p.add_argument('--max-scan-gb', type=float, default=1000.0, help='SQL 扫描量安全上限（GiB，默认 1000 即 1 TiB 免费额度，超出将自动中止）')
    p.add_argument('--dry-run', action='store_true', help='仅预估 SQL 扫描量与费用，不实际执行查询')
    p.add_argument('--no-duckdb', action='store_true', help='跳过自动生成 patents.duckdb 视图')
    p.add_argument('--drop-remote-table', action='store_true', help='全部拉取完成后自动删除 BigQuery 临时结果表以省存储费')

    from .full_export.parser import add_subparser as add_full_export_parser
    add_full_export_parser(sub)

    from .profile.parser import add_subparser as add_profile_parser
    add_profile_parser(sub)

    from .baseline.parser import add_subparser as add_baseline_parser
    add_baseline_parser(sub)

    p = sub.add_parser('import-bulk', help='将 BigQuery 导出的 JSONL / JSONL.GZ 批量导入本地库（已含全文的项后续 batch 会自动跳过）')
    p.add_argument('-i', '--input', nargs='+', required=True, help='一个或多个 BigQuery 导出的 .jsonl / .jsonl.gz 文件')
    p.add_argument('--workspace', default='work-batch')
    p.add_argument('--db')
    p.add_argument('--job-name')
    p.add_argument('--prefer-languages', nargs='+', default=['zh', 'en', 'ja', 'ko'])
    p.add_argument('--only-existing', action='store_true', help='仅回填工作目录中已存在的公开号')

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
            p.add_argument('--format', choices=['auto', 'jsonl', 'jsonl.gz', 'csv', 'zip'], default='auto')
            p.add_argument('--text-mode', choices=['all', 'original', 'translated'], default='all')
        if command == 'run':
            p.add_argument('--task', choices=['A', 'B'], required=True)
            p.add_argument('--delay', type=float, default=5)
            p.add_argument('--limit', type=int, default=0)
            p.add_argument('--retry-rounds', type=int, default=2)
            p.add_argument('--network-pause', type=int, default=300)
            p.add_argument('--max-network-pauses', type=int, default=12)
            p.add_argument('--access-pause', type=int, default=1800, help='受限后最短暂停秒数，遵守更长的 Retry-After，不自动重启')
            p.add_argument('--max-access-pauses', type=int, default=1, help='兼容旧参数，首次受限即停止')
            p.add_argument('--publications-file')
            p.add_argument('--retry-failures', action='store_true')
            p.add_argument('--download-pdf', action='store_true')
            p.add_argument('--download-figures', action='store_true', help='下载并保存页面附图缩略图，支持已完成项回填')
            p.add_argument('--no-save-html', action='store_true')
            p.add_argument('--proxy', help='HTTP 代理地址（留空自动读取 HTTPS_PROXY/HTTP_PROXY）')
            p.add_argument('--proxy-file', help='代理列表文件（仅使用首项，遇到访问限制立即停止）')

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
    elif args.command == 'split':
        parsed = inputs.load_inputs(paths=args.input, column=args.column)
        manifest = bulk.split_records_to_shards(parsed['records'], args.output, chunk_size=args.chunk_size)
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    elif args.command == 'bigquery':
        if not args.input and not args.publications:
            parser.error('Provide --input and/or --publications')
        parsed = inputs.load_inputs(paths=args.input, publications=args.publications, column=args.column)
        report = bulk.generate_bigquery_package(
            parsed['records'],
            args.output,
            dataset=args.dataset,
            table=args.table,
            gcs_uri=args.gcs_uri,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.command == 'full-export':
        from .full_export import cli as full_export_cli
        return full_export_cli.run(args)
    elif args.command == 'profile':
        from .profile import cli as profile_cli
        return profile_cli.run(args)
    elif args.command == 'baseline':
        from .baseline import cli as baseline_cli
        return baseline_cli.run(args)
    elif args.command == 'bq-pull':
        report = bq_pull.execute_and_pull(
            output_dir=args.output,
            table_id=args.table,
            dataset=args.dataset,
            input_paths=args.input,
            publications=args.publications,
            column=args.column,
            sql_file=args.sql,
            project=args.project,
            location=args.location,
            max_scan_gb=args.max_scan_gb,
            dry_run_only=args.dry_run,
            mode=args.mode,
            output_format=args.output_format,
            rows_per_file=args.rows_per_file,
            page_size=args.page_size,
            prefer_languages=args.prefer_languages,
            build_duckdb=not args.no_duckdb,
            drop_remote_table=args.drop_remote_table,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.command == 'import-bulk':
        report = bulk.import_bulk_jsonl(
            args.input,
            workspace=args.workspace,
            db=args.db,
            job_name=args.job_name,
            prefer_languages=args.prefer_languages,
            only_existing=args.only_existing,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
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
                if lower.endswith('.zip'):
                    fmt = 'zip'
                elif lower.endswith('.csv'):
                    fmt = 'csv'
                elif lower.endswith('.jsonl.gz') or lower.endswith('.gz'):
                    fmt = 'jsonl.gz'
                else:
                    fmt = 'jsonl'
            c = sqlite3.connect('file:' + str(db) + '?mode=ro', uri=True)
            try:
                if fmt == 'zip':
                    store.export_zip(c, args.output, workspace=workspace, text_mode=args.text_mode)
                elif fmt == 'csv':
                    store.export_csv(c, args.output, text_mode=args.text_mode)
                elif fmt == 'jsonl.gz':
                    store.export_jsonl_gz(c, args.output)
                else:
                    store.export_jsonl(c, args.output)
            finally:
                c.close()
    return 0
