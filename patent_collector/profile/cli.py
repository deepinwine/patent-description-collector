"""Command line of `profile`: sizes / extract / titleindex / rules / stats / report / all. Nothing here talks to BigQuery."""
import hashlib
import json
import pathlib
import time

from . import common

EXIT_OK, EXIT_ERROR = 0, 1
BATCH_SHARDS = 150
CHECKPOINT_EVERY = 5
BATCH_TABLE = ('CREATE TABLE IF NOT EXISTS extract_batches (batch_id INTEGER, first_file VARCHAR, last_file VARCHAR, files INTEGER, '
               'rows_expected BIGINT, rows_before BIGINT, rows_after BIGINT, seconds DOUBLE, finished_at VARCHAR)')


class Log:
    def __init__(self, path):
        self.path = pathlib.Path(path)

    def __call__(self, message):
        line = f'{time.strftime("%Y-%m-%d %H:%M:%S")} {message}'
        print(line, flush=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open('a', encoding='utf-8') as fh:
            fh.write(line + '\n')


def context(args):
    root, out = pathlib.Path(args.root), pathlib.Path(args.out or common.default_out(pathlib.Path(args.root)))
    out.mkdir(parents=True, exist_ok=True)
    return root, out, common.data_dir(root), Log(out / 'profile.log')


def limits(args):
    return dict(threads=getattr(args, 'threads', None), memory_gb=getattr(args, 'memory_gb', None))


def shards_of(data, args):
    files = sorted(data.glob('*.parquet'))
    if getattr(args, 'limit_files', None):
        files = files[:args.limit_files]
    return files


def sizes(args):
    """Compressed and uncompressed size of every field, from the footers alone."""
    from . import sizes as sz
    root, out, data, log = context(args)
    resources = common.Resources().start()
    files = shards_of(data, args)
    log(f'sizes: reading the footers of {len(files)} shards')
    columns = sz.column_sizes(files)
    con, _ = common.connect()
    con.execute('CREATE OR REPLACE TABLE column_sizes (field VARCHAR, column_path VARCHAR, compressed_bytes BIGINT, '
                'uncompressed_bytes BIGINT, values BIGINT)')
    con.executemany('INSERT INTO column_sizes VALUES (?, ?, ?, ?, ?)', [(path.split('.')[0], path, *entry) for path, *entry in columns])
    con.execute("""CREATE OR REPLACE TABLE field_sizes AS SELECT field, sum(compressed_bytes) AS compressed_bytes,
                   sum(uncompressed_bytes) AS uncompressed_bytes, sum(values) AS values, count(*) AS column_paths
                   FROM column_sizes GROUP BY 1""")
    con.execute("""ALTER TABLE field_sizes ADD COLUMN share_pct DOUBLE;
                   UPDATE field_sizes SET share_pct = 100.0 * compressed_bytes / (SELECT sum(compressed_bytes) FROM field_sizes)""")
    common.write_csv(con, "SELECT field, compressed_bytes, uncompressed_bytes, round(uncompressed_bytes * 1.0 / compressed_bytes, 2) "
                          "AS compression_ratio, share_pct, values, column_paths FROM field_sizes ORDER BY compressed_bytes DESC",
                     out / 'csv' / 'field_sizes.csv')
    common.write_csv(con, "SELECT field, column_path, compressed_bytes, uncompressed_bytes, "
                          "round(uncompressed_bytes * 1.0 / compressed_bytes, 2) AS compression_ratio, values "
                          "FROM column_sizes ORDER BY compressed_bytes DESC", out / 'csv' / 'field_sizes_columns.csv')
    total = con.execute('SELECT sum(compressed_bytes), sum(uncompressed_bytes) FROM column_sizes').fetchone()
    con.close()
    file_bytes = sum(p.stat().st_size for p in files)
    summary = dict(shards=len(files), file_bytes=file_bytes, column_compressed_bytes=total[0],
                   column_uncompressed_bytes=total[1], footer_bytes=file_bytes - total[0],
                   logical_bytes_scanned=file_bytes - total[0],  # only the footers were read
                   resources=resources.snapshot())
    common.save_json(out / 'sizes_summary.json', summary)
    common.record(out, 'sizes', summary['resources'])
    log(f'sizes: {len(columns)} column paths; compressed {total[0] / 2**30:.1f} GiB, uncompressed {total[1] / 2**40:.2f} TiB; '
        f'peak memory {summary["resources"]["peak_rss_bytes"] / 2**20:.0f} MiB, {summary["resources"]["wall_seconds"]} s')
    return EXIT_OK


def extract(args):
    """The only full pass. Batches are committed one transaction at a time together with their entry in
    ``extract_batches``; the entry is written only after the row count has been checked against the footers."""
    from . import extract as ex
    root, out, data, log = context(args)
    resources = common.Resources(out / 'tmp').start()
    files = shards_of(data, args)
    presence = ex.presence(json.loads((root / '_meta' / 'schema.json').read_text(encoding='utf-8')))
    if len(files) == len(sorted(data.glob('*.parquet'))) and not common.load_json(out / 'manifest_raw_before.json'):
        common.save_json(out / 'manifest_raw_before.json', dict(common.raw_manifest(data), at=common.now()))
    identity = dict(shards=str(len(files)), shard_set=hashlib.sha256('\n'.join(p.name for p in files).encode()).hexdigest(),
                    query=hashlib.sha256((ex.QUERY + presence).encode()).hexdigest())
    con, settings = common.connect(out / common.DB_NAME, **limits(args))
    con.execute('CREATE TABLE IF NOT EXISTS extract_meta (key VARCHAR, value VARCHAR)')
    con.execute(BATCH_TABLE)
    stored = dict(con.execute('SELECT key, value FROM extract_meta').fetchall())
    earlier = {} if getattr(args, 'restart', False) or not stored else (common.load_json(out / 'resources.json') or {}).get('extract')
    logged = con.execute('SELECT count(*), coalesce(max(batch_id), 0), coalesce(min(batch_id), 0), coalesce(sum(rows_expected), 0), '
                         'coalesce(sum(rows_after - rows_before), 0) FROM extract_batches').fetchone()
    rows_now = con.execute('SELECT count(*) FROM docs').fetchone()[0] if con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'docs'").fetchone()[0] else 0
    # a complete, self-consistent batch log without an identity: an earlier version of this command did not record it
    adopt = not stored and bool(logged) and (logged[0], logged[1], logged[2]) == (-(-len(files) // BATCH_SHARDS), logged[0], 1) \
        and logged[3] == logged[4] == rows_now
    restart = getattr(args, 'restart', False) or bool(stored) and any(stored.get(key) != value for key, value in identity.items())
    if restart or not stored:
        if stored and restart:
            log('extract: the shard set or the extraction query changed since this table was started: starting over')
        elif adopt:
            log('extract: a finished extraction without its identity record: recording it')
        if not adopt:  # a fresh table: whatever an interrupted earlier run left is dropped with its log
            con.execute('DROP TABLE IF EXISTS docs')
            con.execute('DROP TABLE IF EXISTS extract_batches')
            con.execute(BATCH_TABLE)
        con.execute('DELETE FROM extract_meta')
        con.begin()
        con.executemany('INSERT INTO extract_meta VALUES (?, ?)', list(identity.items()))
        con.commit()
        stored = identity
    elif stored:
        log(f'extract: resuming an earlier run ({stored["shards"]} shards, same query)')
    ex.install_macros(con)
    groups = ex.row_groups(files)
    rows_of_file = {}
    for name, _, _, rows in groups:
        rows_of_file[name] = rows_of_file.get(name, 0) + rows
    con.execute('CREATE OR REPLACE TABLE row_groups (filename VARCHAR, row_group INTEGER, first_row BIGINT, rows BIGINT)')
    con.executemany('INSERT INTO row_groups VALUES (?, ?, ?, ?)', groups)
    con.execute('CREATE OR REPLACE TABLE locator_batch (filename VARCHAR, file_row_number INTEGER, row_group INTEGER, row_in_group INTEGER)')
    con.execute('CREATE TABLE IF NOT EXISTS docs AS ' + ex.QUERY % dict(source=ex.sql_source(files[:1]), presence=presence)
                + ' WHERE false')
    batches = [files[index:index + BATCH_SHARDS] for index in range(0, len(files), BATCH_SHARDS)]
    done, logged, logged_rows = con.execute('SELECT coalesce(max(batch_id), 0), count(*), coalesce(sum(rows_after - rows_before), 0) '
                                            'FROM extract_batches').fetchone()
    rows = con.execute('SELECT count(*) FROM docs').fetchone()[0]
    if done != logged or done > len(batches):
        raise SystemExit(f'extract_batches holds {logged} entries up to number {done}: not an uninterrupted prefix, refusing to resume')
    if rows != logged_rows:  # can only happen if the table was changed behind the batch log; resuming would duplicate rows
        raise SystemExit(f'docs holds {rows:,} rows but the batch log accounts for {logged_rows:,}: refusing to resume '
                         f'(rerun with --restart to extract again)')
    log(f'extract: {len(files)} shards in {len(batches)} batches, {done} already committed; settings {settings}')
    for batch_id in range(done + 1, len(batches) + 1):
        batch = batches[batch_id - 1]
        expected = sum(rows_of_file[str(path)] for path in batch)
        before = con.execute('SELECT count(*) FROM docs').fetchone()[0]
        clock = time.monotonic()
        con.begin()
        try:
            con.execute(ex.LOCATOR % dict(source=ex.sql_source(batch)))
            if con.execute('SELECT count(*) FROM locator_batch').fetchone()[0] != expected:
                raise RuntimeError(f'batch {batch_id}: the Parquet footers and the files announce different row counts')
            con.execute('INSERT INTO docs ' + ex.QUERY % dict(source=ex.sql_source(batch), presence=presence))
            after = con.execute('SELECT count(*) FROM docs').fetchone()[0]
            if after - before != expected:
                raise RuntimeError(f'batch {batch_id}: {after - before} rows inserted, the Parquet footers announce {expected}')
            seconds = round(time.monotonic() - clock, 1)
            con.execute('INSERT INTO extract_batches VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        [batch_id, batch[0].name, batch[-1].name, len(batch), expected, before, after, seconds, common.now()])
            con.commit()
        except BaseException:
            con.rollback()
            raise
        rows = after
        common.save_json(out / 'extract_progress.json', dict(batches=len(batches), committed=batch_id, rows=rows, at=common.now(),
                                                              note='for information only; extract_batches in the database is authoritative'))
        log(f'extract: batch {batch_id} of {len(batches)} committed: {rows:,} rows ({seconds} s, '
            f'peak memory {resources.peak_rss() / 2**30:.1f} GiB)')
        if batch_id % CHECKPOINT_EVERY == 0:
            con.execute('CHECKPOINT')
    con.execute('CHECKPOINT')
    checked = con.execute('SELECT count(*), coalesce(sum(rows_expected), 0), coalesce(sum(rows_after - rows_before), 0), '
                          'min(batch_id), max(batch_id) FROM extract_batches').fetchone()
    total_rows = con.execute('SELECT count(*) FROM docs').fetchone()[0]
    con.close()
    if len(batches) and (checked[0] != len(batches) or checked[1] != total_rows or checked[2] != total_rows
                         or checked[3] != 1 or checked[4] != len(batches)):
        raise SystemExit(f'extract: the batch log and the docs table disagree: log {checked}, docs {total_rows}')
    size = (out / common.DB_NAME).stat().st_size
    used = resources.snapshot()
    if earlier and done < len(batches):  # a resumed run: the step's figures are the sum / maximum of all its runs
        used = dict(used, wall_seconds=round(earlier['wall_seconds'] + used['wall_seconds'], 1),
                    cpu_seconds=round(earlier['cpu_seconds'] + used['cpu_seconds'], 1),
                    peak_rss_bytes=max(earlier['peak_rss_bytes'], used['peak_rss_bytes']),
                    disk_read_bytes=earlier['disk_read_bytes'] + used['disk_read_bytes'],
                    temp_dir_peak_bytes=max(earlier['temp_dir_peak_bytes'], used['temp_dir_peak_bytes']))
    summary = dict(rows=total_rows, shards=len(files), batches=len(batches), rows_expected_from_footers=sum(rows_of_file.values()),
                   logical_bytes_scanned=sum(path.stat().st_size for path in files),  # every column is read in this pass
                   database_bytes=size, settings=settings, finished_at=common.now(), resources=used)
    common.save_json(out / 'extract_summary.json', summary)
    common.record(out, 'extract', summary['resources'])
    log(f'extract: {total_rows:,} rows from {len(files)} shards; database {size / 2**30:.1f} GiB; this step in total '
        f'peak memory {used["peak_rss_bytes"] / 2**30:.1f} GiB, {used["wall_seconds"] / 60:.1f} min, '
        f'{used["disk_read_bytes"] / 2**40:.2f} TiB read from disk')
    return EXIT_OK


def titleindex(args):
    """Prototype of a separate title + abstract index on a sample, and what it would cost for the whole collection."""
    from . import titleindex as ti
    root, out, data, log = context(args)
    return ti.evaluate(root, out, data, shards_of(data, args), every=getattr(args, 'sample_every', 36) or 36,
                       limits=limits(args), log=log)


def run(args):
    actions = {'sizes': sizes, 'extract': extract, 'titleindex': titleindex}
    if args.profile_action == 'all':
        code = sizes(args) or extract(args) or titleindex(args)
        from . import pipeline
        return code or pipeline.run(args)
    if args.profile_action in ('rules', 'stats', 'report'):
        from . import pipeline
        return pipeline.run(args, only=args.profile_action)
    return actions[args.profile_action](args)
