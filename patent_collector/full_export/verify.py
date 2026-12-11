"""Acceptance of the local mirror and the DuckDB view over the original Parquet files.

Nothing here talks to BigQuery except one optional metadata read of the source table, so the whole
acceptance step is free: file checksums, Parquet footers, schema consistency and DuckDB statistics.
"""
import collections
import hashlib
import json
import os
import pathlib
import time

import duckdb
import google_crc32c
import pyarrow as pa
import pyarrow.parquet as pq

from .download import b64_to_bytes
from .export import load_json, save_json, table_snapshot

EFFECTIVE_TEXT = "len(list_filter({col}, lambda e: length(coalesce(e.text, '')) > 0)) > 0"


def data_dir(root):
    """Directory holding the downloaded shards: the folder of the finished export."""
    record = load_json(root / '_meta' / 'publications_export.json')
    return root / 'publications' / record['export_id'] if record and record.get('export_id') else None


# ---- files -----------------------------------------------------------------------------------
def file_checks(state, root, full=False, cache_path=None):
    """Recomputing the checksums reads the whole 619 GiB. ``cache_path`` (a JSON file) remembers the outcome per shard,
    keyed on size and modification time, so a run interrupted afterwards does not read it all again."""
    cache = json.loads(cache_path.read_text(encoding='utf-8')) if cache_path and cache_path.exists() else {}
    missing, size_mismatch, bad_checksum, verified, reused = [], [], [], 0, 0
    for index, row in enumerate(state.all()):
        path = root / row['name']
        if row['state'] != 'verified' or not path.exists():
            missing.append(row['name'])
            continue
        stat = path.stat()
        if stat.st_size != row['size']:
            size_mismatch.append(row['name'])
            continue
        verified += 1
        if not full:
            continue
        stamp = [stat.st_size, stat.st_mtime_ns]
        if cache.get(row['name']) == stamp + [True]:
            reused += 1
            continue
        crc, md5 = google_crc32c.Checksum(b''), hashlib.md5()
        with path.open('rb') as fh:
            for chunk in iter(lambda: fh.read(32 << 20), b''):
                crc.update(chunk)
                md5.update(chunk)
        good = crc.digest() == b64_to_bytes(row['crc32c']) and (not row['md5'] or md5.digest() == b64_to_bytes(row['md5']))
        cache[row['name']] = stamp + [good]
        if not good:
            bad_checksum.append(row['name'])
        if cache_path and index % 500 == 0:
            cache_path.write_text(json.dumps(cache), encoding='utf-8')
    if cache_path and full:
        cache_path.write_text(json.dumps(cache), encoding='utf-8')
    parts_root = root / 'publications'
    parts = sorted(str(p.relative_to(root)) for p in parts_root.rglob('*.part')) if parts_root.exists() else []
    return {'verified_files': verified, 'missing_count': len(missing), 'missing_or_unverified': missing[:20],
            'size_mismatch': size_mismatch[:20], 'checksums_recomputed': full, 'bad_checksum': bad_checksum[:20],
            'leftover_part_count': len(parts), 'leftover_part_files': parts[:20],
            'checksums_from_cache': reused, 'checksums_read_this_run': verified - reused - len(bad_checksum)}


# ---- Parquet footers and schema --------------------------------------------------------------
def _normalise(arrow_type):
    """Structure of an Arrow type with list field names and nullability stripped, for schema comparison."""
    if pa.types.is_list(arrow_type) or pa.types.is_large_list(arrow_type):
        return ('list', _normalise(arrow_type.value_type))
    if pa.types.is_struct(arrow_type):
        return ('struct', tuple((item.name, _normalise(item.type)) for item in arrow_type))
    return str(arrow_type)


def bq_to_arrow(field):
    kind = field['type']
    if kind == 'STRING':
        arrow = pa.string()
    elif kind == 'INTEGER':
        arrow = pa.int64()
    elif kind == 'BOOLEAN':
        arrow = pa.bool_()
    elif kind in ('FLOAT', 'FLOAT64'):
        arrow = pa.float64()
    elif kind == 'RECORD':
        arrow = pa.struct([pa.field(item['name'], bq_to_arrow(item)) for item in field['fields']])
    else:
        raise ValueError(f'unsupported BigQuery type {kind} for column {field["name"]}')
    return pa.list_(arrow) if field.get('mode') == 'REPEATED' else arrow


def schema_difference(bigquery_fields, parquet_schema):
    expected = [(f['name'], _normalise(bq_to_arrow(f))) for f in bigquery_fields]
    actual = [(f.name, _normalise(f.type)) for f in parquet_schema]
    differences = [f'{name}: BigQuery {a} != Parquet {b}' for (name, a), (_, b) in zip(expected, actual) if a != b]
    if [n for n, _ in expected] != [n for n, _ in actual]:
        differences.append('column names or order differ')
    return differences


def parquet_checks(state, root, bigquery_fields):
    variants, created_by, codecs = collections.Counter(), collections.Counter(), collections.Counter()
    unreadable, rows_mismatch = [], []
    rows_total = row_groups = files = 0
    for row in state.all():
        path = root / row['name']
        if row['state'] != 'verified' or not path.exists():
            continue
        try:
            with pq.ParquetFile(path) as parquet:
                meta, schema = parquet.metadata, parquet.schema_arrow.remove_metadata()
        except Exception as exc:
            unreadable.append(f'{row["name"]}: {exc}'[:200])
            continue
        variants[str(schema)] += 1
        created_by[meta.created_by] += 1
        codecs[meta.row_group(0).column(0).compression] += 1
        rows_total += meta.num_rows
        row_groups += meta.num_row_groups
        files += 1
        if row['rows'] is not None and row['rows'] != meta.num_rows:
            rows_mismatch.append(row['name'])
    common = variants.most_common(1)[0][0] if variants else None
    result = {'files': files, 'rows_total': rows_total, 'row_groups': row_groups, 'schema_variants': len(variants),
              'created_by': dict(created_by), 'codecs': dict(codecs), 'unreadable_count': len(unreadable),
              'unreadable': unreadable[:20], 'rows_mismatch_vs_download': rows_mismatch[:20]}
    return result, common


def schema_vs_bigquery(state, root, bigquery_fields):
    """Compare one downloaded file with the BigQuery schema (all files share one schema variant)."""
    for row in state.all():
        path = root / row['name']
        if row['state'] == 'verified' and path.exists():
            return schema_difference(bigquery_fields, pq.ParquetFile(path).schema_arrow)
    return ['no verified file to compare']


# ---- DuckDB ----------------------------------------------------------------------------------
def memory_budget_gb():
    """Half of what the machine can spare right now, between 4 and 20 GB: other services live on it too."""
    available = next(int(line.split()[1]) for line in pathlib.Path('/proc/meminfo').read_text().splitlines()
                     if line.startswith('MemAvailable'))
    return max(4, min(20, (available << 10) >> 31))


def connect():
    con = duckdb.connect()
    con.execute('SET threads TO 8')  # each thread holds a whole decompressed row group of text: the machine hosts other services
    con.execute(f"SET memory_limit='{memory_budget_gb()}GB'")
    con.execute('SET preserve_insertion_order=false')
    return con


def glob(data):
    return str(data / '*.parquet').replace("'", "''")


def coverage_sql(fields):
    parts = []
    for field in fields:
        quoted = '"' + field['name'].replace('"', '""') + '"'
        # a repeated field is counted when its list is not empty: that only needs the list offsets, never the values
        # (reading the values of all 37 fields at once ran out of memory on the 619 GiB collection)
        test = f'len({quoted}) > 0' if field.get('mode') == 'REPEATED' else f'{quoted} IS NOT NULL'
        parts.append(f"count(*) FILTER (WHERE {test}) AS {quoted}")
    return 'SELECT count(*) AS records, ' + ', '.join(parts) + " FROM read_parquet('{glob}', hive_partitioning=false)"


LIGHT_SQL = """
SELECT coalesce(country_code, '(null)') AS country_code, count(*) AS records,
       count(publication_number) AS with_publication_number,
       approx_count_distinct(publication_number) AS distinct_publication_numbers_approx,
       count(*) FILTER (WHERE len(title_localized) > 0) AS with_title,
       count(*) FILTER (WHERE len(abstract_localized) > 0) AS with_abstract_entry,
       count(*) FILTER (WHERE len(description_localized) > 0) AS with_description_entry,
       count(*) FILTER (WHERE len(claims_localized) > 0) AS with_claims_entry,
       min(publication_date) AS min_publication_date, max(publication_date) AS max_publication_date
FROM read_parquet('{glob}', hive_partitioning=false) GROUP BY 1 ORDER BY 2 DESC"""
EFFECTIVE_SQL = """
SELECT coalesce(country_code, '(null)') AS country_code, count(*) AS records,
       count(*) FILTER (WHERE {description}) AS with_description_text,
       count(*) FILTER (WHERE {claims}) AS with_claims_text
FROM read_parquet('{glob}', hive_partitioning=false) GROUP BY 1 ORDER BY 2 DESC"""
LANGUAGE_SQL = """
SELECT description_localized[1].language AS language, count(*) AS records
FROM read_parquet('{glob}', hive_partitioning=false) WHERE len(description_localized) > 0
GROUP BY 1 ORDER BY 2 DESC LIMIT 25"""
DUPLICATES_SQL = """
SELECT publication_number, count(*) AS n FROM read_parquet('{glob}', hive_partitioning=false)
GROUP BY 1 HAVING n > 1 ORDER BY n DESC LIMIT 20"""


def timed(con, label, sql, params, results, on_result=None):
    if label in results:  # saved by an earlier run on the same shards: not computed again
        return results[label]
    started = time.monotonic()
    cursor = con.execute(sql, params)
    columns, rows = [d[0] for d in cursor.description], cursor.fetchall()
    results[label] = {'seconds': round(time.monotonic() - started, 1),
                      'rows': [dict(zip(columns, row)) for row in rows]}
    if on_result:
        on_result(label, results[label])  # each statistic is on disk before the next one starts
    return results[label]


def duckdb_stats(data, fields, effective_text=False, where=None, on_result=None, done=None):
    con = connect()
    results = dict(done or {})
    source = f"(SELECT * FROM read_parquet('{glob(data)}', hive_partitioning=false){' WHERE ' + where if where else ''})"
    timed(con, 'by_office', LIGHT_SQL.replace("read_parquet('{glob}', hive_partitioning=false)", source), [], results, on_result)
    timed(con, 'field_coverage', coverage_sql(fields).replace("read_parquet('{glob}', hive_partitioning=false)", source), [], results, on_result)
    timed(con, 'description_languages', LANGUAGE_SQL.replace("read_parquet('{glob}', hive_partitioning=false)", source), [], results, on_result)
    timed(con, 'duplicated_publication_numbers', DUPLICATES_SQL.replace("read_parquet('{glob}', hive_partitioning=false)", source), [], results, on_result)
    if effective_text:
        sql = (EFFECTIVE_SQL.replace('{description}', EFFECTIVE_TEXT.format(col='description_localized'))
               .replace('{claims}', EFFECTIVE_TEXT.format(col='claims_localized')))
        timed(con, 'effective_text_by_office', sql.replace("read_parquet('{glob}', hive_partitioning=false)", source), [], results, on_result)
    con.close()
    return results


def write_catalog(root):
    """DuckDB database with views over the original shards; nothing is copied or re-encoded."""
    data = data_dir(root)
    if not data or not any(data.glob('*.parquet')):
        raise RuntimeError('no downloaded shard to build the catalog from')
    files = sorted(data.glob('*.parquet'))
    con = duckdb.connect(str(root / 'catalog.duckdb'))
    con.execute(f"CREATE OR REPLACE VIEW publications AS SELECT * FROM read_parquet('{glob(data)}', hive_partitioning=false)")
    head = ', '.join("'" + str(p).replace("'", "''") + "'" for p in files[:50])
    con.execute(f'CREATE OR REPLACE VIEW publications_head AS SELECT * FROM read_parquet([{head}])')
    con.execute('CREATE OR REPLACE VIEW offices AS SELECT country_code, count(*) AS records FROM publications GROUP BY 1 ORDER BY 2 DESC')
    con.close()
    return {'catalog': str(root / 'catalog.duckdb'), 'shards_in_head': min(50, len(files)), 'shards_total': len(files)}
