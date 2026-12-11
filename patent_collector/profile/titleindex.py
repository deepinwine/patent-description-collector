"""Prototype of a separate title + abstract index: built on a sample of the shards, measured, and the cost for the
whole collection extrapolated. It reads only the title and abstract columns of the sampled shards."""
import pathlib
import time

import pyarrow.parquet as pq

from . import common, extract as ex, sizes as sz

DB_NAME = 'title_abstract_index_sample.duckdb'
COLUMNS = ('title_localized.', 'abstract_localized.')
ENGLISH = """CREATE OR REPLACE TABLE ta_english AS SELECT publication_number, country_code, publication_date, shard, row_group,
             row_in_group, title_en, abstract_en FROM ta ORDER BY publication_number"""

CREATE = """
CREATE TABLE ta AS
WITH raw AS (
  SELECT p.publication_number, p.country_code, p.publication_date, p.family_id,
         regexp_extract(p.filename, '([^/]+)$', 1) AS shard, l.row_group, l.row_in_group, title_localized, abstract_localized
  FROM read_parquet(%(source)s, filename=true, file_row_number=true) AS p
  LEFT JOIN locator_batch l ON l.filename = p.filename AND l.file_row_number = p.file_row_number)
SELECT publication_number, country_code, publication_date, family_id, shard, row_group, row_in_group,
       array_to_string(list_transform(list_filter(title_localized, lambda e: e.language = 'en'), lambda e: coalesce(e.text, '')), ' ') AS title_en,
       array_to_string(list_transform(list_filter(abstract_localized, lambda e: e.language = 'en'), lambda e: coalesce(e.text, '')), ' ') AS abstract_en,
       list_transform(title_localized, lambda e: {'language': coalesce(e.language, ''), 'text': coalesce(e.text, '')}) AS titles,
       list_transform(abstract_localized, lambda e: {'language': coalesce(e.language, ''), 'text': coalesce(e.text, '')}) AS abstracts
FROM raw ORDER BY publication_number
"""


def timed(con, sql, params=None):
    started = time.monotonic()
    rows = con.execute(sql, params or []).fetchall()
    return rows, time.monotonic() - started


def file_size(path):
    return path.stat().st_size + (pathlib.Path(str(path) + '.wal').stat().st_size if pathlib.Path(str(path) + '.wal').exists() else 0)


def lookup_benchmark(con, table, picked, path):
    """One lookup at a time and a batch, without and with an ART index on the publication number."""
    con.execute('CHECKPOINT')
    before = file_size(path)
    _, one = timed(con, f'SELECT shard, row_group, row_in_group FROM {table} WHERE publication_number = ?', [picked[0]])
    _, batch = timed(con, f'SELECT count(*) FROM {table} WHERE publication_number IN (SELECT unnest(?))', [picked])
    con.execute(f'CREATE OR REPLACE INDEX {table}_pn ON {table}(publication_number)')
    con.execute('CHECKPOINT')
    index_bytes = file_size(path) - before
    _, indexed = timed(con, f'SELECT shard, row_group, row_in_group FROM {table} WHERE publication_number = ?', [picked[1]])
    con.execute(f'DROP INDEX {table}_pn')
    con.execute('CHECKPOINT')
    return dict(one_lookup_ms=round(one * 1000, 2), batched_lookups_per_second=round(len(picked) / batch),
                one_lookup_with_index_ms=round(indexed * 1000, 2), index_bytes=index_bytes,
                index_bytes_per_document=round(index_bytes / con.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 1))


def evaluate(root, out, data, files, every, limits, log):
    out = pathlib.Path(out)
    resources = common.Resources(out / 'tmp').start()
    sample = files[::every]
    columns = [column for column in sz.column_sizes(sample) if column[0].startswith(COLUMNS)]
    scanned = sum(column[1] for column in columns)
    total_documents = sum(rows for _, _, _, rows in ex.row_groups(files))
    log(f'titleindex: {len(sample)} of {len(files)} shards (every {every}th); title and abstract columns {scanned / 2**30:.2f} GiB compressed')
    path = out / DB_NAME
    for stale in (path, pathlib.Path(str(path) + '.wal')):
        stale.unlink(missing_ok=True)
    con, settings = common.connect(path, **limits)
    con.execute('CREATE TABLE row_groups (filename VARCHAR, row_group INTEGER, first_row BIGINT, rows BIGINT)')
    con.executemany('INSERT INTO row_groups VALUES (?, ?, ?, ?)', ex.row_groups(sample))
    con.execute(ex.LOCATOR % dict(source=ex.sql_source(sample)))  # narrow: the text columns never meet the inequality join
    con.execute('SET preserve_insertion_order=true')  # rows are stored in publication-number order: cheap point lookups
    _, build = timed(con, CREATE % dict(source=ex.sql_source(sample)))
    con.execute('CHECKPOINT')
    rows = con.execute('SELECT count(*) FROM ta').fetchone()[0]
    all_languages = file_size(path)
    con.execute(ENGLISH)
    con.execute('CHECKPOINT')
    english_only = file_size(path) - all_languages
    scale = total_documents / rows
    picked = [row[0] for row in con.execute('SELECT publication_number FROM ta USING SAMPLE 200').fetchall()]
    result = dict(
        sample_shards=len(sample), every=every, sample_documents=rows, whole_collection_documents=total_documents,
        scale_factor=round(scale, 2), logical_bytes_scanned=scanned,
        uncompressed_text_bytes=sum(column[2] for column in columns), build_seconds=round(build, 1), settings=settings,
        sample=dict(
            all_languages_bytes=all_languages, all_languages_bytes_per_document=round(all_languages / rows, 1),
            english_only_bytes=english_only, english_only_bytes_per_document=round(english_only / rows, 1),
            with_english_title=con.execute('SELECT count(*) FROM ta WHERE length(title_en) > 0').fetchone()[0],
            with_english_abstract=con.execute('SELECT count(*) FROM ta WHERE length(abstract_en) > 0').fetchone()[0],
            with_title_in_other_language=con.execute(
                "SELECT count(*) FROM ta WHERE len(list_filter(titles, lambda t: t.language <> 'en')) > 0").fetchone()[0],
            english_abstract_characters=con.execute('SELECT coalesce(sum(length(abstract_en)), 0) FROM ta').fetchone()[0],
            english_title_characters=con.execute('SELECT coalesce(sum(length(title_en)), 0) FROM ta').fetchone()[0]),
        lookup={table: lookup_benchmark(con, table, picked, path) for table in ('ta', 'ta_english')})
    con.execute('DROP INDEX IF EXISTS ta_pn')
    _, scan = timed(con, 'SELECT count(*), avg(length(abstract_en)) FROM ta_english')
    _, search = timed(con, "SELECT count(*) FROM ta_english WHERE contains(lower(abstract_en), 'finfet')")
    matches = con.execute("SELECT count(*) FROM ta_english WHERE contains(lower(abstract_en), 'finfet')").fetchone()[0]
    # end to end: locate a document through the index and read its texts out of the Parquet shard
    located = con.execute('SELECT publication_number, shard, row_group, row_in_group FROM ta_english USING SAMPLE 20').fetchall()
    con.close()
    started = time.monotonic()
    for number, shard, group, row in located:
        table = pq.ParquetFile(data / shard).read_row_group(group, columns=['publication_number', 'title_localized', 'abstract_localized'])
        if table.column('publication_number')[row].as_py() != number:
            raise RuntimeError(f'{number}: the locator points at another row')
    fetch_ms = (time.monotonic() - started) * 1000 / len(located)
    result['search'] = dict(term='finfet', matches=matches, seconds_sample=round(search, 1), scan_seconds_sample=round(scan, 1),
                            scan_mb_per_second=round(result['sample']['english_abstract_characters'] / scan / 1e6, 1))
    result['fetch_from_parquet_ms'] = round(fetch_ms, 1)
    result['whole_collection_estimate'] = dict(
        all_languages_gib=round(all_languages * scale / 2**30, 1), english_only_gib=round(english_only * scale / 2**30, 1),
        build_minutes_at_sample_rate=round(build * scale / 60), full_scan_seconds=round(scan * scale),
        term_search_seconds=round(search * scale))
    result['resources'] = resources.snapshot()
    common.save_json(out / 'title_abstract_index_evaluation.json', result)
    common.record(out, 'titleindex', result['resources'])
    estimate = result['whole_collection_estimate']
    log(f'titleindex: {rows:,} documents, {all_languages / 2**20:.0f} MiB with all languages, {english_only / 2**20:.0f} MiB English only; '
        f'whole collection about {estimate["all_languages_gib"]} GiB / {estimate["english_only_gib"]} GiB; '
        f'one lookup {result["lookup"]["ta_english"]["one_lookup_ms"]} ms; {fetch_ms:.1f} ms to read the texts from Parquet')
    return 0
