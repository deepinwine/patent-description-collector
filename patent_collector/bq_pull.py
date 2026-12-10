"""Direct BigQuery API puller (zero GCS / zero egress) -> local ZSTD Parquet + DuckDB.

Supports:
- Standard BigQuery REST API (`tabledata.list` via `client.list_rows`, $0 extraction, $0 egress,
  100% deterministic row-level checkpoint resume via `start_index`).
- BigQuery Storage Read API (`google-cloud-bigquery-storage`, gRPC + Arrow streaming, first
  300 TiB/month free, 10-50x faster than REST).
- Optional 1-shot SQL execution with `--max-scan-gb` dry-run safety guard before pulling.
- Automatic local DuckDB zero-copy view creation over Parquet shards and `missing_descriptions.txt`
  generation for incremental tail-filling via `patent_collector batch`.
"""
import gzip
import json
import pathlib
import time

from . import bulk, inputs, runner, store
from .parser import norm

PARQUET_COLUMNS = [
    'publication',
    'bq_publication_number',
    'application_number',
    'family_id',
    'country_code',
    'kind_code',
    'publication_date',
    'filing_date',
    'grant_date',
    'title',
    'title_lang',
    'abstract',
    'abstract_lang',
    'description',
    'description_lang',
    'description_chars',
    'has_description',
    'claims',
    'claims_lang',
    'assignees',
    'inventors',
    'ipc_codes',
    'cpc_codes',
    'lookup_rule',
]


def _extract_codes(entries):
    codes = []
    for item in entries or []:
        if isinstance(item, dict):
            code = str(item.get('code') or '').strip()
            if code:
                codes.append(code)
        elif isinstance(item, str) and item.strip():
            codes.append(item.strip())
    return list(dict.fromkeys(codes))


def _row_to_dict(row):
    if isinstance(row, dict):
        return row
    if hasattr(row, 'items'):
        return dict(row.items())
    return dict(row)


def normalize_bq_row(raw_row, prefer_languages=('zh', 'en', 'ja', 'ko')):
    """Flatten a BigQuery patents-public-data row into a clean Parquet/DuckDB/LLM-ready dict."""
    row = _row_to_dict(raw_row)
    raw_pub = row.get('requested_publication') or row.get('publication') or row.get('publication_number') or ''
    pub = norm(str(raw_pub))
    bq_pub = str(row.get('publication_number') or raw_pub or '')

    title, title_lang = bulk._pick_localized(row.get('title_localized') or row.get('title'), prefer_languages)
    abstract, abstract_lang = bulk._pick_localized(row.get('abstract_localized') or row.get('abstract'), prefer_languages)
    desc, desc_lang = bulk._pick_localized(row.get('description_localized') or row.get('description'), prefer_languages)
    claims, claims_lang = bulk._pick_localized(row.get('claims_localized') or row.get('claims'), prefer_languages)

    assignees = bulk._extract_names(row.get('assignee_harmonized') or row.get('assignee'))
    inventors = bulk._extract_names(row.get('inventor_harmonized') or row.get('inventor'))
    ipc_codes = _extract_codes(row.get('ipc'))
    cpc_codes = _extract_codes(row.get('cpc'))

    desc_clean = desc.strip()
    return {
        'publication': pub,
        'bq_publication_number': bq_pub,
        'application_number': str(row.get('application_number') or ''),
        'family_id': str(row.get('family_id') or ''),
        'country_code': str(row.get('country_code') or (pub[:2] if len(pub) >= 2 else '')),
        'kind_code': str(row.get('kind_code') or ''),
        'publication_date': bulk._format_bq_date(row.get('publication_date')),
        'filing_date': bulk._format_bq_date(row.get('filing_date')),
        'grant_date': bulk._format_bq_date(row.get('grant_date')),
        'title': title,
        'title_lang': title_lang,
        'abstract': abstract,
        'abstract_lang': abstract_lang,
        'description': desc_clean,
        'description_lang': desc_lang,
        'description_chars': len(desc_clean),
        'has_description': len(desc_clean) >= 100,
        'claims': claims,
        'claims_lang': claims_lang,
        'assignees': '; '.join(assignees),
        'inventors': '; '.join(inventors),
        'ipc_codes': '; '.join(ipc_codes),
        'cpc_codes': '; '.join(cpc_codes),
        'lookup_rule': str(row.get('lookup_rule') or ''),
    }


def write_chunk_parquet(rows, path, compression='zstd'):
    """Atomically write normalized rows to a ZSTD-compressed Parquet file."""
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as e:
        raise RuntimeError(
            '缺少 pyarrow 依赖，无法写出 Parquet。请运行：pip install -r requirements-bigquery.txt '
            '或改用 --format jsonl.gz'
        ) from e

    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    columns = {col: [r.get(col) for r in rows] for col in PARQUET_COLUMNS}
    schema = pa.schema([
        ('publication', pa.string()),
        ('bq_publication_number', pa.string()),
        ('application_number', pa.string()),
        ('family_id', pa.string()),
        ('country_code', pa.string()),
        ('kind_code', pa.string()),
        ('publication_date', pa.string()),
        ('filing_date', pa.string()),
        ('grant_date', pa.string()),
        ('title', pa.string()),
        ('title_lang', pa.string()),
        ('abstract', pa.string()),
        ('abstract_lang', pa.string()),
        ('description', pa.large_string()),
        ('description_lang', pa.string()),
        ('description_chars', pa.int64()),
        ('has_description', pa.bool_()),
        ('claims', pa.large_string()),
        ('claims_lang', pa.string()),
        ('assignees', pa.string()),
        ('inventors', pa.string()),
        ('ipc_codes', pa.string()),
        ('cpc_codes', pa.string()),
        ('lookup_rule', pa.string()),
    ])
    table = pa.Table.from_pydict(columns, schema=schema)
    pq.write_table(table, temp, compression=compression)
    temp.replace(path)
    return path


def write_chunk_jsonl_gz(rows, path):
    """Atomically write normalized rows to a gzipped JSONL file."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    with gzip.open(temp, 'wt', encoding='utf-8') as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    temp.replace(path)
    return path


def build_duckdb_catalog(output_dir, db_name='patents.duckdb', output_format='parquet'):
    """Create/update a zero-copy DuckDB database with views over downloaded Parquet/JSONL.GZ shards."""
    try:
        import duckdb
    except ImportError:
        return None

    root = pathlib.Path(output_dir).resolve()
    db_path = root / db_name
    if output_format == 'parquet':
        data_glob = str((root / 'parquet' / '*.parquet').as_posix())
        if not list((root / 'parquet').glob('*.parquet')):
            return None
        reader_sql = f"read_parquet('{data_glob}')"
    else:
        data_glob = str((root / 'jsonl_gz' / '*.jsonl.gz').as_posix())
        if not list((root / 'jsonl_gz').glob('*.jsonl.gz')):
            return None
        reader_sql = f"read_json_auto('{data_glob}')"

    con = duckdb.connect(str(db_path))
    try:
        con.execute(f'CREATE OR REPLACE VIEW patents AS SELECT * FROM {reader_sql};')
        con.execute('CREATE OR REPLACE VIEW patents_with_description AS SELECT * FROM patents WHERE has_description;')
        con.execute('CREATE OR REPLACE VIEW patents_missing_description AS SELECT * FROM patents WHERE NOT has_description;')
        total = con.execute('SELECT COUNT(*) FROM patents').fetchone()[0]
        with_desc = con.execute('SELECT COUNT(*) FROM patents_with_description').fetchone()[0]
        return {'duckdb': str(db_path), 'total_rows': total, 'with_description': with_desc}
    finally:
        con.close()


def _require_bigquery_client(project=None):
    try:
        from google.cloud import bigquery
    except ImportError as e:
        raise RuntimeError(
            '缺少 google-cloud-bigquery 依赖。请运行：\n'
            '  python -m pip install -r requirements-bigquery.txt\n'
            '并确认已完成认证（gcloud auth application-default login 或设置 GOOGLE_APPLICATION_CREDENTIALS）。'
        ) from e
    return bigquery, bigquery.Client(project=project) if project else bigquery.Client()


def _try_storage_client():
    try:
        from google.cloud import bigquery_storage
        return bigquery_storage.BigQueryReadClient()
    except Exception:
        return None


def _parse_table_ref(table_id):
    parts = [p.strip('`') for p in str(table_id).strip().split('.') if p.strip()]
    if len(parts) != 3:
        raise ValueError(f'BigQuery table must be in format project.dataset.table, got: {table_id}')
    return parts[0], parts[1], parts[2]


def _write_missing_list(root, matched_with_desc, matched_without_desc, requested_pubs=None):
    missing = list(dict.fromkeys(matched_without_desc))
    seen_missing = set(missing)
    if requested_pubs:
        for pub in requested_pubs:
            if pub not in matched_with_desc and pub not in seen_missing:
                missing.append(pub)
                seen_missing.add(pub)
    out = pathlib.Path(root) / 'missing_descriptions.txt'
    out.write_text(('\n'.join(missing) + '\n') if missing else '', encoding='utf-8')
    return out, len(missing)


def run_materialized_query(
    *,
    client,
    bigquery_mod,
    sql_text,
    location='US',
    max_scan_gb=1000.0,
    dry_run_only=False,
):
    """Dry-run a BigQuery SQL query to verify scan cost against max_scan_gb, then execute."""
    dry_cfg = bigquery_mod.QueryJobConfig(dry_run=True, use_query_cache=False)
    dry_job = client.query(sql_text, job_config=dry_cfg, location=location)
    estimated_bytes = int(dry_job.total_bytes_processed or 0)
    estimated_gb = round(estimated_bytes / (1024 ** 3), 3)
    estimated_cost_usd = round(max(0.0, (estimated_bytes / (1024 ** 4)) - 1.0) * 6.25, 2)
    dry_report = {
        'dry_run': True,
        'estimated_bytes': estimated_bytes,
        'estimated_gb': estimated_gb,
        'max_scan_gb': max_scan_gb,
        'estimated_cost_after_free_1tib_usd': estimated_cost_usd,
    }
    print(json.dumps(dry_report, ensure_ascii=False), flush=True)
    if dry_run_only:
        return dry_report
    if max_scan_gb is not None and max_scan_gb > 0 and estimated_gb > max_scan_gb:
        raise ValueError(
            f'查询预估扫描量 {estimated_gb} GiB 超过安全上限 --max-scan-gb {max_scan_gb} GiB，已中止执行。'
            f'确认费用后可调高 --max-scan-gb 再运行。'
        )
    job = client.query(sql_text, location=location)
    job.result()
    return {
        **dry_report,
        'dry_run': False,
        'job_id': job.job_id,
        'total_bytes_billed': int(job.total_bytes_billed or 0),
    }


def pull_table(
    table_id,
    output_dir,
    *,
    project=None,
    mode='auto',
    output_format='parquet',
    rows_per_file=25000,
    page_size=2000,
    prefer_languages=('zh', 'en', 'ja', 'ko'),
    build_duckdb=True,
    drop_remote_table=False,
    requested_publications=None,
    client=None,
    storage_client=None,
    quiet=False,
):
    """Pull all rows from a materialized BigQuery table directly via API (no GCS, $0 egress).

    Supports exact row-level resume via `pull_state.json` (`next_row_index`).
    """
    if mode not in ('auto', 'storage', 'rest'):
        raise ValueError(f'Unsupported pull mode: {mode}')
    if output_format not in ('parquet', 'jsonl.gz'):
        raise ValueError(f'Unsupported output_format: {output_format}')

    proj_id, dataset_id, tbl_name = _parse_table_ref(table_id)
    if client is None:
        _, client = _require_bigquery_client(project=project or proj_id)

    root = pathlib.Path(output_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    state_path = root / 'pull_state.json'
    state = (
        json.loads(state_path.read_text(encoding='utf-8'))
        if state_path.exists()
        else {
            'table': table_id,
            'output_format': output_format,
            'next_row_index': 0,
            'next_part_index': 1,
            'rows_written': 0,
            'with_description': 0,
            'without_description': 0,
            'files': [],
            'state': 'running',
        }
    )
    if state.get('table') != table_id:
        raise ValueError(f"Output directory belongs to another BigQuery table: {state.get('table')}")

    table_obj = client.get_table(table_id)
    total_rows = int(getattr(table_obj, 'num_rows', 0) or 0)
    state['total_rows'] = total_rows

    # Decide transport: fresh pull in auto/storage uses Storage Read API if available;
    # resumed pull (next_row_index > 0) uses deterministic REST start_index cursor.
    use_storage = False
    if mode == 'storage':
        if state['next_row_index'] > 0:
            raise ValueError('已有断点进度，Storage Read API 不支持按行号断点续传，请改用 --mode auto 或 --mode rest 继续')
        if storage_client is None:
            storage_client = _try_storage_client()
        if storage_client is None:
            raise RuntimeError('缺少 google-cloud-bigquery-storage 依赖，请运行 pip install -r requirements-bigquery.txt')
        use_storage = True
    elif mode == 'auto' and state['next_row_index'] == 0:
        if storage_client is None:
            storage_client = _try_storage_client()
        use_storage = storage_client is not None

    state['active_mode'] = 'storage' if use_storage else 'rest'

    sub_dir = root / ('parquet' if output_format == 'parquet' else 'jsonl_gz')
    sub_dir.mkdir(parents=True, exist_ok=True)
    ext = '.parquet' if output_format == 'parquet' else '.jsonl.gz'
    writer_fn = write_chunk_parquet if output_format == 'parquet' else write_chunk_jsonl_gz

    matched_with_desc = set()
    matched_without_desc = []
    # Reload existing missing_descriptions if resuming
    missing_file = root / 'missing_descriptions.txt'
    if state['next_row_index'] > 0 and missing_file.exists():
        matched_without_desc.extend(
            [x.strip() for x in missing_file.read_text(encoding='utf-8').splitlines() if x.strip()]
        )

    started_mono = time.monotonic()
    buffer = []

    def stopped():
        return (root / 'STOP').exists()

    def flush_buffer():
        if not buffer:
            return
        part_idx = state['next_part_index']
        out_file = sub_dir / f'part_{part_idx:05d}{ext}'
        writer_fn(buffer, out_file)
        count = len(buffer)
        with_d = sum(1 for r in buffer if r['has_description'])
        without_d = count - with_d
        for r in buffer:
            if r['publication']:
                if r['has_description']:
                    matched_with_desc.add(r['publication'])
                else:
                    matched_without_desc.append(r['publication'])
        buffer.clear()
        state['next_part_index'] = part_idx + 1
        state['rows_written'] += count
        state['next_row_index'] += count
        state['with_description'] += with_d
        state['without_description'] += without_d
        state['files'].append(str(out_file.relative_to(root)))
        state['updated_at'] = store.now()
        elapsed = max(0.01, time.monotonic() - started_mono)
        state['rows_per_second'] = round(state['rows_written'] / elapsed, 1)
        runner.write_json(state_path, state)
        if not quiet:
            print(
                json.dumps(
                    {
                        'event': 'chunk_written',
                        'file': state['files'][-1],
                        'rows_written': state['rows_written'],
                        'total_rows': total_rows,
                        'with_description': state['with_description'],
                        'without_description': state['without_description'],
                        'mode': state['active_mode'],
                        'rows_per_second': state['rows_per_second'],
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

    interrupted = False
    try:
        if state['next_row_index'] < total_rows or total_rows == 0:
            if use_storage:
                row_iter = client.list_rows(table_obj).to_arrow_iterable(bqstorage_client=storage_client)
                for batch in row_iter:
                    if stopped():
                        interrupted = True
                        break
                    for raw in batch.to_pylist():
                        buffer.append(normalize_bq_row(raw, prefer_languages=prefer_languages))
                        if len(buffer) >= rows_per_file:
                            flush_buffer()
                            if stopped():
                                interrupted = True
                                break
                    if interrupted:
                        break
            else:
                # Standard REST API pagination (tabledata.list) with exact start_index resume
                row_iter = client.list_rows(
                    table_obj,
                    start_index=state['next_row_index'],
                    page_size=page_size,
                )
                for raw in row_iter:
                    if stopped():
                        interrupted = True
                        break
                    buffer.append(normalize_bq_row(raw, prefer_languages=prefer_languages))
                    if len(buffer) >= rows_per_file:
                        flush_buffer()
                        if stopped():
                            interrupted = True
                            break
        flush_buffer()
    except KeyboardInterrupt:
        flush_buffer()
        interrupted = True

    state['state'] = 'stopped' if interrupted else 'finished'
    state['updated_at'] = store.now()
    runner.write_json(state_path, state)

    missing_path, missing_count = _write_missing_list(
        root,
        matched_with_desc,
        matched_without_desc,
        requested_pubs=requested_publications,
    )

    duckdb_info = None
    if build_duckdb and state['files']:
        duckdb_info = build_duckdb_catalog(root, output_format=output_format)

    dropped = False
    if drop_remote_table and not interrupted:
        client.delete_table(table_id, not_found_ok=True)
        dropped = True

    summary = {
        'table': table_id,
        'output_dir': str(root),
        'mode': state['active_mode'],
        'output_format': output_format,
        'state': state['state'],
        'total_rows': total_rows,
        'rows_written': state['rows_written'],
        'with_description': state['with_description'],
        'without_description': state['without_description'],
        'files_written': len(state['files']),
        'missing_descriptions_file': str(missing_path),
        'missing_descriptions_count': missing_count,
        'duckdb': duckdb_info,
        'remote_table_dropped': dropped,
    }
    runner.write_json(root / 'pull_summary.json', summary)
    return summary


def execute_and_pull(
    *,
    output_dir,
    table_id=None,
    dataset=None,
    input_paths=None,
    publications=None,
    column=None,
    sql_file=None,
    project=None,
    location='US',
    max_scan_gb=1000.0,
    dry_run_only=False,
    mode='auto',
    output_format='parquet',
    rows_per_file=25000,
    page_size=2000,
    prefer_languages=('zh', 'en', 'ja', 'ko'),
    build_duckdb=True,
    drop_remote_table=False,
    client=None,
    storage_client=None,
    quiet=False,
):
    """End-to-end zero-GCS BigQuery pipeline: optional upload+SQL (with dry-run cap) -> direct API pull."""
    root = pathlib.Path(output_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    requested_pubs = None

    bigquery_mod = None
    if client is None:
        inferred_project = project
        if not inferred_project and table_id and '.' in table_id:
            inferred_project = table_id.split('.')[0].strip('`')
        elif not inferred_project and dataset and '.' in dataset:
            inferred_project = dataset.split('.')[0].strip('`')
        bigquery_mod, client = _require_bigquery_client(project=inferred_project)

    query_report = None
    if input_paths or publications:
        if not dataset:
            raise ValueError('使用 --input / --publications 自动查表时必须指定 --dataset（如 focus-dragon-473609-t2.patent_work）')
        parsed = inputs.load_inputs(paths=input_paths, publications=publications, column=column)
        if not parsed['records']:
            raise ValueError('No valid publication numbers found in provided input')
        requested_pubs = parsed['publications']

        bq_pkg = bulk.generate_bigquery_package(
            parsed['records'],
            root / 'bq_query_pkg',
            dataset=dataset,
            table='target_publications',
        )
        if not table_id:
            table_id = f'{dataset}.matched_patents_fulltext'

        # Ensure dataset exists in US multi-region and upload target publication CSV
        ds_obj = bigquery_mod.Dataset(dataset)
        ds_obj.location = location
        client.create_dataset(ds_obj, exists_ok=True)

        load_cfg = bigquery_mod.LoadJobConfig(
            source_format=bigquery_mod.SourceFormat.CSV,
            skip_leading_rows=1,
            write_disposition=bigquery_mod.WriteDisposition.WRITE_TRUNCATE,
            schema=[
                bigquery_mod.SchemaField('requested_publication', 'STRING'),
                bigquery_mod.SchemaField('lookup_publication', 'STRING'),
                bigquery_mod.SchemaField('rule', 'STRING'),
            ],
        )
        with pathlib.Path(bq_pkg['upload_csv']).open('rb') as f:
            load_job = client.load_table_from_file(
                f,
                f'{dataset}.target_publications',
                job_config=load_cfg,
                location=location,
            )
            load_job.result()

        sql_text = pathlib.Path(bq_pkg['query_sql']).read_text(encoding='utf-8')
        query_report = run_materialized_query(
            client=client,
            bigquery_mod=bigquery_mod,
            sql_text=sql_text,
            location=location,
            max_scan_gb=max_scan_gb,
            dry_run_only=dry_run_only,
        )
        if dry_run_only:
            return query_report
    elif sql_file:
        if not table_id:
            raise ValueError('使用 --sql 执行自定义建表查询时，请同时通过 --table 指定该 SQL 写入的结果表 ID')
        sql_text = pathlib.Path(sql_file).read_text(encoding='utf-8')
        query_report = run_materialized_query(
            client=client,
            bigquery_mod=bigquery_mod,
            sql_text=sql_text,
            location=location,
            max_scan_gb=max_scan_gb,
            dry_run_only=dry_run_only,
        )
        if dry_run_only:
            return query_report

    if not table_id:
        raise ValueError('请提供 --table <project.dataset.table>，或同时提供 --input 和 --dataset')

    pull_report = pull_table(
        table_id,
        root,
        project=project,
        mode=mode,
        output_format=output_format,
        rows_per_file=rows_per_file,
        page_size=page_size,
        prefer_languages=prefer_languages,
        build_duckdb=build_duckdb,
        drop_remote_table=drop_remote_table,
        requested_publications=requested_pubs,
        client=client,
        storage_client=storage_client,
        quiet=quiet,
    )
    if query_report:
        pull_report['query'] = query_report
    return pull_report
