"""Read documents out of the original shards through their locators.

The profile database says in which shard, row group and row a publication number sits. This module goes there, checks
that the shard is still the one of the snapshot (size, modification time, on request CRC32C), reads the row group and
proves that the row is the document by comparing the publication number it carries. When any of that fails it raises
``SnapshotMismatch``: an old locator must never silently return another document.
"""
import pathlib

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .baseline import snapshot as sn

TEXT_FIELDS = ('title_localized', 'abstract_localized', 'claims_localized', 'description_localized')
SCALAR_FIELDS = ('publication_number', 'application_number', 'application_number_formatted', 'country_code', 'kind_code',
                 'application_kind', 'family_id', 'pct_number', 'publication_date', 'filing_date', 'grant_date', 'priority_date')
CODE_FIELDS = ('ipc', 'cpc', 'uspc', 'fi', 'fterm')
PARTY_FIELDS = ('inventor', 'inventor_harmonized', 'assignee', 'assignee_harmonized')
LIST_FIELDS = CODE_FIELDS + PARTY_FIELDS
LOCATOR_COLUMNS = """publication_number, shard, row_group, row_in_group, country_code, kind_code, application_kind, family_id,
    publication_date, filing_date, grant_date, priority_date, has_title, has_abstract, has_claims, has_description,
    en_title, en_abstract, en_claims, en_description, title_langs, abstract_langs, claims_langs, description_langs,
    description_first_lang, assignees, assignee_country, ipc_codes, cpc_codes, uspc_codes, fi_codes, fterm_codes"""


class SnapshotMismatch(RuntimeError):
    """The shard on disk is not the one the locator was computed on, or the row does not carry the expected number."""


class Reader:
    """``Reader(root, manifest)``: ``locate`` publication numbers through the profile database, ``read`` their texts."""

    def __init__(self, root, manifest_path, check='size'):
        self.root, self.check = pathlib.Path(root), check
        self.manifest_path = pathlib.Path(manifest_path)
        self.manifest = sn.load_json(self.manifest_path)
        self.shards = sn.shard_table_of(self.manifest, self.manifest_path)
        self.data = sn.data_dir(self.root)
        self.con = duckdb.connect(str(self.root / 'profile' / 'profile.duckdb'), read_only=True)
        self.files = {}

    def close(self):
        self.con.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def locate(self, numbers):
        """Locator rows of these publication numbers; numbers that are not in the collection are left out."""
        self.con.register('wanted', pa.table(dict(publication_number=pa.array(list(numbers), pa.string()))))
        try:
            cursor = self.con.execute(f'SELECT {LOCATOR_COLUMNS} FROM docs WHERE publication_number IN (SELECT publication_number FROM wanted)')
            names = [item[0] for item in cursor.description]
            return {row[0]: dict(zip(names, row)) for row in cursor.fetchall()}
        finally:
            self.con.unregister('wanted')

    def check_shard(self, shard):
        """The shard on disk must still be the one of the snapshot; returns the key that identifies it."""
        row, path = self.shards.get(shard), self.data / shard
        stat = path.stat() if path.exists() else None
        if row is None or stat is None or stat.st_size != int(row['bytes']):
            found = None if stat is None else f'{stat.st_size} bytes'
            raise SnapshotMismatch(f'{shard} on disk is {found or "missing"}, the snapshot has '
                                   f'{row["bytes"] if row else "no such shard"} bytes: run baseline verify')
        if self.check in ('mtime', 'crc') and row['mtime_ns'] and int(row['mtime_ns']) != stat.st_mtime_ns:
            raise SnapshotMismatch(f'{shard} was modified since the snapshot: run baseline verify')
        if self.check == 'crc':
            crc, _ = sn.checksums_file(path)
            if crc != row['crc32c']:
                raise SnapshotMismatch(f'{shard} no longer has the checksum of the snapshot: run baseline verify')
        return sn.locator_key(self.manifest, self.shards, shard)

    def parquet(self, shard):
        if shard not in self.files:
            self.check_shard(shard)
            self.files[shard] = pq.ParquetFile(self.data / shard)
        return self.files[shard]

    def rows(self, locations, columns):
        """``{number: {column: value}}`` for the located documents, read row group by row group."""
        columns = tuple(dict.fromkeys(('publication_number', *columns)))
        groups = {}
        for number, row in locations.items():
            groups.setdefault((row['shard'], row['row_group']), []).append((number, row['row_in_group']))
        out = {number: {} for number in locations}
        for (shard, group), members in sorted(groups.items()):
            parquet = self.parquet(shard)
            table = parquet.read_row_group(group, columns=[column for column in columns if column in parquet.schema_arrow.names])
            numbers = table.column('publication_number')
            for number, row in members:
                found = numbers[row].as_py() if 0 <= row < len(numbers) else None
                if found != number:
                    raise SnapshotMismatch(f'{shard}, row group {group}, row {row} carries {found!r}, not {number!r}: '
                                           f'the locator does not belong to this shard content')
                out[number].update({column: table.column(column)[row].as_py() for column in table.column_names})
        return out

    @staticmethod
    def texts(entries):
        """Entries of one localized column -> {language: text}; empty entries are dropped."""
        found = {}
        for entry in entries or []:
            text = (entry.get('text') or '').strip()
            if text:
                found.setdefault(entry.get('language') or '', []).append(text)
        return {language: '\n'.join(parts) for language, parts in found.items()}

    def read(self, locations, fields=TEXT_FIELDS, with_lists=False):
        """Texts (and optionally codes and parties) of the located documents."""
        rows = self.rows(locations, tuple(fields) + (LIST_FIELDS if with_lists else ()))
        for number, row in rows.items():
            for field in fields:
                row[field] = self.texts(row.get(field))
        return rows

    def document(self, number, fields=TEXT_FIELDS, with_lists=True):
        """One document: its locator with the key of its shard, the scalar fields, the texts by language, codes, parties."""
        located = self.locate([number])
        if not located:
            return None
        row = located[number]
        values = self.rows({number: row}, tuple(SCALAR_FIELDS) + tuple(fields) + LIST_FIELDS)[number]
        return dict(publication_number=number, locator=dict(row, **self.check_shard(row['shard'])),
                    scalars={field: values.get(field) for field in SCALAR_FIELDS},
                    texts={field: self.texts(values.get(field)) for field in fields},
                    codes={field: [item.get('code') for item in values.get(field) or [] if item.get('code')] for field in CODE_FIELDS},
                    # parties: lists of (name, country); the inventor columns hold plain names
                    parties={field: [(item, None) if isinstance(item, str) else (item.get('name'), item.get('country_code'))
                                     for item in values.get(field) or []] for field in PARTY_FIELDS})
