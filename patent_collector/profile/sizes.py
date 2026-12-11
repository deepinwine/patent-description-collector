"""Compressed and uncompressed size of every Parquet column, from the file footers alone: no data page is read."""
import collections
import concurrent.futures as cf
import pathlib

import pyarrow.parquet as pq


def file_sizes(path):
    """{column path: [compressed bytes, uncompressed bytes, values]} of one shard plus its size and row count."""
    sizes = collections.defaultdict(lambda: [0, 0, 0])
    with pq.ParquetFile(path) as parquet:
        meta = parquet.metadata
        for group_no in range(meta.num_row_groups):
            group = meta.row_group(group_no)
            for column_no in range(group.num_columns):
                chunk = group.column(column_no)
                entry = sizes[chunk.path_in_schema]
                entry[0] += chunk.total_compressed_size
                entry[1] += chunk.total_uncompressed_size
                entry[2] += chunk.num_values
        rows = meta.num_rows
    return sizes, path.stat().st_size, rows


def column_sizes(files, workers=8):
    """Sum of every column path over all ``files``: [(path, compressed, uncompressed, values)]."""
    total = collections.defaultdict(lambda: [0, 0, 0])
    with cf.ThreadPoolExecutor(workers) as pool:
        for sizes, _, _ in pool.map(file_sizes, files):
            for path, entry in sizes.items():
                target = total[path]
                target[0] += entry[0]
                target[1] += entry[1]
                target[2] += entry[2]
    return sorted((path, *entry) for path, entry in total.items())


def by_field(columns):
    """The same rolled up to the top-level fields: [(field, compressed, uncompressed, values, column paths)]."""
    fields = {}
    for path, compressed, uncompressed, values in columns:
        name = path.split('.')[0]
        entry = fields.setdefault(name, [0, 0, 0, []])
        entry[0] += compressed
        entry[1] += uncompressed
        entry[2] += values
        entry[3].append(path)
    return sorted((name, compressed, uncompressed, values, len(paths)) for name, (compressed, uncompressed, values, paths) in fields.items())
