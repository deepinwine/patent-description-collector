"""The DuckDB statistics of the acceptance, computed from ``profile.duckdb`` instead of a new pass over the shards.

`full-export verify` has five statistics that each scanned all 619 GiB (31 minutes together, about 2 TiB read from
disk). The profile extraction already reads every shard once and keeps what these statistics need, so they are
computed here from that database with the same definitions. Nothing is relaxed: the statistics only come from the
profile database when it holds a complete extraction of exactly the same shards, and the distinct publication
numbers per office are exact instead of approximate.
"""
import hashlib
import pathlib
import time

import duckdb

from .cli import BATCH_SHARDS
from .common import data_dir

LABELS = ('by_office', 'field_coverage', 'description_languages', 'duplicated_publication_numbers', 'effective_text_by_office')


def open_complete(root, expected_rows):
    """Read-only connection to the profile database when it holds a complete extraction of exactly the shards under
    ``root`` with ``expected_rows`` rows; otherwise None."""
    db = pathlib.Path(root) / 'profile' / 'profile.duckdb'
    if not db.exists():
        return None
    files = sorted(data_dir(pathlib.Path(root)).glob('*.parquet'))
    con = duckdb.connect(str(db), read_only=True)
    con.execute('SET threads TO 8')
    con.execute("SET memory_limit='6GB'")
    con.execute('SET preserve_insertion_order=false')
    if not con.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name IN ('docs', 'extract_batches', 'extract_meta')").fetchone()[0] == 3:
        con.close()
        return None
    meta = dict(con.execute('SELECT key, value FROM extract_meta').fetchall())
    logged = con.execute('SELECT count(*), coalesce(max(batch_id), 0), coalesce(min(batch_id), 0), coalesce(sum(rows_expected), 0), '
                         'coalesce(sum(rows_after - rows_before), 0) FROM extract_batches').fetchone()
    rows = con.execute('SELECT count(*) FROM docs').fetchone()[0]
    batches, highest, lowest, expected, inserted = logged
    complete = (meta.get('shard_set') == hashlib.sha256('\n'.join(p.name for p in files).encode()).hexdigest()
                and meta.get('shards') == str(len(files))
                and (batches, highest, lowest) == (-(-len(files) // BATCH_SHARDS), batches, 1)
                and expected == inserted == rows == expected_rows)
    if not complete:
        con.close()
        return None
    return con


def statistics(con, log=print):
    """The five statistics, with the keys and definitions of ``full_export.verify``."""
    results = {}

    def timed(label, sql):
        started = time.monotonic()
        cursor = con.execute(sql)
        names = [item[0] for item in cursor.description]
        results[label] = {'seconds': round(time.monotonic() - started, 1),
                          'rows': [dict(zip(names, row)) for row in cursor.fetchall()]}
        log(f'verify: {label} from the profile database in {results[label]["seconds"]} s')

    timed('by_office', """
        SELECT a.*, coalesce(fl.families, 0) AS distinct_publication_numbers FROM (
            SELECT coalesce(country_code, '(null)') AS country_code, count(*) AS records, count(publication_number) AS with_publication_number,
                   sum(title_localized_present::INT) AS with_title, sum(abstract_localized_present::INT) AS with_abstract_entry,
                   sum(description_localized_present::INT) AS with_description_entry, sum(claims_localized_present::INT) AS with_claims_entry,
                   min(publication_date) AS min_publication_date, max(publication_date) AS max_publication_date
            FROM docs GROUP BY 1) a
        LEFT JOIN (SELECT coalesce(country_code, '(null)') AS country_code, count(*) AS families
                   FROM (SELECT DISTINCT country_code, publication_number FROM docs) GROUP BY 1) fl USING (country_code)
        ORDER BY records DESC""")
    results['by_office']['note'] = 'distinct_publication_numbers is an exact count here (the direct scan could only approximate it)'
    timed('field_coverage', 'SELECT count(*) AS records, ' + ', '.join(
        f"sum({name}::INT) AS {name[:-8]}" for (name,) in con.execute(
            "SELECT column_name FROM duckdb_columns() WHERE table_name = 'docs' AND ends_with(column_name, '_present') "
            'ORDER BY column_index').fetchall()) + ' FROM docs')
    timed('description_languages', """
        SELECT description_first_lang AS language, count(*) AS records FROM docs WHERE description_localized_present
        GROUP BY 1 ORDER BY 2 DESC LIMIT 25""")
    timed('duplicated_publication_numbers',
          'SELECT publication_number, count(*) AS n FROM docs GROUP BY 1 HAVING n > 1 ORDER BY 2 DESC, 1 LIMIT 20')
    timed('effective_text_by_office', """
        SELECT coalesce(country_code, '(null)') AS country_code, count(*) AS records, sum(nonblank_description::INT) AS with_description_text,
               sum(nonblank_claims::INT) AS with_claims_text FROM docs GROUP BY 1 ORDER BY 2 DESC""")
    return results
