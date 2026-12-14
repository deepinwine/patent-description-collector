"""Build a DuckDB catalog over a collector workspace, without copying image BLOBs."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import tempfile

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq


def publication_number(publication):
    """Use the snapshot's full number, including the document kind code."""
    match = re.fullmatch(r'([A-Z]{2})([0-9]+)([A-Z][0-9]*)', publication)
    return '-'.join(match.groups()) if match else None


DOCUMENTS = pa.schema([
    ('publication_number', pa.string()), ('collector_publication', pa.string()),
    ('status', pa.string()), ('title', pa.string()),
    ('abstract', pa.string()), ('abstract_original', pa.string()),
    ('claims', pa.string()), ('claims_original', pa.string()),
    ('description_text', pa.string()), ('paragraphs_json', pa.string()),
    ('language', pa.string()), ('source_url', pa.string()),
    ('method', pa.string()), ('retrieved_at', pa.string()),
    ('source_sha256', pa.string()), ('description_sha256', pa.string()),
    ('pdf_path', pa.string()), ('sqlite_path', pa.string()),
])
FIGURES = pa.schema([
    ('publication_number', pa.string()), ('collector_publication', pa.string()),
    ('sequence', pa.int64()), ('image_role', pa.string()), ('source_url', pa.string()),
    ('media_type', pa.string()), ('byte_count', pa.int64()), ('sha256', pa.string()),
    ('sqlite_path', pa.string()),
])


def documents(connection, database):
    rows = connection.execute("""
        SELECT p.publication,p.status,p.metadata_json,d.*
        FROM patents p LEFT JOIN documents d ON d.id = (
            SELECT max(id) FROM documents WHERE publication=p.publication
        )
    """)
    for row in rows:
        publication = row['publication']
        metadata = (json.loads(row['metadata_json']).get('_google_patents') or {})
        pdf = metadata.get('pdf_file')
        if not pdf and row['method'] == 'google_patents_pdf_text':
            pdf = row['source_file']
        yield {
            'publication_number': publication_number(publication),
            'collector_publication': publication,
            'status': row['status'],
            **{key: metadata.get(key) for key in ('title', 'abstract', 'abstract_original', 'claims', 'claims_original')},
            **{key: row[key] for key in ('description_text', 'paragraphs_json', 'language', 'method',
                                         'retrieved_at', 'source_sha256', 'description_sha256')},
            'source_url': row['source_url'] or metadata.get('canonical_url'),
            'pdf_path': str(database.parent / pdf) if pdf else None,
            'sqlite_path': str(database),
        }


def figures(connection, database):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='patent_figures'").fetchone():
        return
    for row in connection.execute("""
        SELECT publication,sequence,source_url,media_type,byte_count,sha256 FROM patent_figures
    """):
        item = dict(row)
        publication = item.pop('publication')
        yield {
            **item, 'publication_number': publication_number(publication), 'image_role': 'thumbnail',
            'collector_publication': publication, 'sqlite_path': str(database),
        }


def export_rows(databases, path, schema, read):
    with pq.ParquetWriter(path, schema, compression='zstd') as writer:
        batch = []
        for database in databases:
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                for row in read(connection, database):
                    batch.append(row)
                    if len(batch) == 2048:
                        writer.write_table(pa.Table.from_pylist(batch, schema=schema))
                        batch.clear()
        if batch:
            writer.write_table(pa.Table.from_pylist(batch, schema=schema))


def sql_string(path):
    return "'" + str(path).replace("'", "''") + "'"


def build(workspace, snapshot, output):
    workspace, snapshot, output = (Path(path).resolve() for path in (workspace, snapshot, output))
    databases = sorted(workspace.rglob('patents.sqlite3'))
    if not databases:
        raise ValueError(f'No patents.sqlite3 found in {workspace}')
    profile = snapshot / 'profile' / 'profile.duckdb'
    if not profile.is_file():
        raise ValueError(f'Missing snapshot profile: {profile}')
    if output.exists():
        raise FileExistsError(f'Choose a new output directory: {output}')
    output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='.warehouse-', dir=output.parent) as temp:
        staging = Path(temp) / 'catalog'
        staging.mkdir()
        export_rows(databases, staging / 'documents.parquet', DOCUMENTS, documents)
        export_rows(databases, staging / 'figures.parquet', FIGURES, figures)
        with closing(duckdb.connect()) as connection:
            connection.execute(f'ATTACH {sql_string(profile)} AS bq (READ_ONLY)')
            connection.execute("""
                CREATE TEMP TABLE requested AS
                SELECT DISTINCT publication_number FROM read_parquet(?) WHERE publication_number IS NOT NULL
            """, [str(staging / 'documents.parquet')])
            connection.execute(f"""
                COPY (
                    SELECT b.publication_number,b.country_code,b.kind_code,b.family_id,b.publication_date,
                           b.shard,b.row_group,b.row_in_group,b.has_description,b.has_claims
                    FROM bq.docs b SEMI JOIN requested USING (publication_number)
                ) TO {sql_string(staging / 'bigquery_locators.parquet')} (FORMAT PARQUET, COMPRESSION ZSTD)
            """)
            stats = connection.execute("""
                SELECT count(*), count(*) FILTER (WHERE status='complete'),
                       count(*) FILTER (WHERE b.publication_number IS NOT NULL)
                FROM read_parquet(?) d
                LEFT JOIN (SELECT DISTINCT publication_number FROM read_parquet(?)) b USING (publication_number)
            """, [str(staging / 'documents.parquet'), str(staging / 'bigquery_locators.parquet')]).fetchone()
        staging.rename(output)
        catalog = Path(temp) / 'patents.duckdb'
        with closing(duckdb.connect(str(catalog))) as connection:
            for view, path in [('documents', 'documents.parquet'), ('figures', 'figures.parquet'),
                               ('bigquery_locators', 'bigquery_locators.parquet')]:
                connection.execute(f'CREATE VIEW {view} AS SELECT * FROM read_parquet({sql_string(output / path)})')
            connection.execute("""
                CREATE VIEW patents AS
                SELECT d.*, b.country_code AS bq_country_code, b.kind_code AS bq_kind_code,
                       b.family_id AS bq_family_id, b.publication_date AS bq_publication_date,
                       b.shard AS bq_shard,b.row_group AS bq_row_group,b.row_in_group AS bq_row_in_group,
                       b.has_description AS bq_has_description,b.has_claims AS bq_has_claims,
                       coalesce(f.figure_count, 0) AS figure_count
                FROM documents d LEFT JOIN bigquery_locators b USING (publication_number)
                LEFT JOIN (SELECT sqlite_path, collector_publication, count(*) AS figure_count
                           FROM figures GROUP BY ALL) f USING (sqlite_path, collector_publication)
            """)
        catalog.rename(output / 'patents.duckdb')
    return dict(zip(('documents', 'complete', 'matched_bigquery'), stats))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--snapshot', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.workspace, args.snapshot, args.output)))


if __name__ == '__main__':
    main()
