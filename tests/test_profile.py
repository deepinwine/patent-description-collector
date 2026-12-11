import argparse
import csv
import json
import pathlib
import shutil
import tempfile
import unittest
import warnings

import pyarrow as pa
import pyarrow.parquet as pq

warnings.simplefilter('ignore', ResourceWarning)

TEXT = pa.list_(pa.struct([('text', pa.string()), ('language', pa.string()), ('truncated', pa.bool_())]))
CODE = pa.list_(pa.struct([('code', pa.string()), ('inventive', pa.bool_()), ('first', pa.bool_()), ('tree', pa.string())]))
PARTY = pa.list_(pa.struct([('name', pa.string()), ('country_code', pa.string())]))
STRINGS, DATES = ['publication_number', 'application_number', 'country_code', 'kind_code', 'application_kind', 'family_id'], \
                  ['publication_date', 'filing_date', 'grant_date', 'priority_date']
LISTS = dict(title_localized=TEXT, abstract_localized=TEXT, claims_localized=TEXT, description_localized=TEXT,
             ipc=CODE, cpc=CODE, uspc=CODE, fi=CODE, fterm=CODE, assignee_harmonized=PARTY)
TYPE = dict({name: pa.string() for name in STRINGS}, **{name: pa.int64() for name in DATES}, **LISTS)
SCHEMA = [dict(name=name, type='STRING', mode='NULLABLE') for name in STRINGS] \
    + [dict(name=name, type='INTEGER', mode='NULLABLE') for name in DATES] \
    + [dict(name=name, type='RECORD', mode='REPEATED', fields=[]) for name in LISTS]


def texts(*entries):
    """[(language, text)] -> one list<struct> value; a bare string is an English entry."""
    return [{'language': language, 'text': text, 'truncated': False}
            for entry in entries for language, text in (entry if isinstance(entry, tuple) else ('en', entry),)]


def codes(*values):
    return [{'code': code, 'inventive': True, 'first': False, 'tree': ''} for code in values]


def document(number, country, kind, app_kind, family, date, title=(), abstract=(), claims=(), description=(),
             ipc=(), cpc=(), uspc=(), fi=(), fterm=(), assignees=()):
    return dict(publication_number=number, application_number=number.replace('-', '') + '-APP', country_code=country,
                kind_code=kind, application_kind=app_kind, family_id=family, publication_date=date, filing_date=date,
                grant_date=0, priority_date=0, title_localized=list(title), abstract_localized=list(abstract),
                claims_localized=list(claims), description_localized=list(description), ipc=list(ipc), cpc=list(cpc),
                uspc=list(uspc), fi=list(fi), fterm=list(fterm), assignee_harmonized=list(assignees))


def sample_documents():
    """Twelve documents that exercise every definition the profile relies on."""
    full = (texts('1. A method'), texts('A detailed description.'))
    return [
        # full text in English, DRAM by a new-scheme code, the same CPC code listed twice
        document('US-0000001-A', 'US', 'A', 'A', '100', 20200114, texts('Semiconductor device'), texts('A DRAM cell'), *full,
                 ipc=codes('H10B12/30'), cpc=codes('H10B12/31', 'H10B12/31'),
                 assignees=[{'name': 'ACME SEMICONDUCTOR CO', 'country_code': 'US'}]),
        # claims only: the description is whitespace, which is not effective text; legacy memory codes
        document('US-0000002-B2', 'US', 'B2', 'A', '100', 20210302, texts('Memory'), texts('Cell'), texts('1. A cell'),
                 texts(('en', '   \n\t ')), ipc=codes('G11C11/3425'), cpc=codes('G11C11/35')),
        # Chinese title and abstract only, legacy H01L, no assignee, an empty English title entry
        document('CN-0000003-A', 'CN', 'A', 'A', '200', 20150601, texts(('zh', '半导体器件'), ('en', '')),
                 texts(('zh', '一种器件')), ipc=codes('H01L21/02'), cpc=codes('H01L29/66')),
        # Japanese description without claims, split over two Japanese entries; legacy transistor codes; an F-term
        document('JP-0000004-A', 'JP', 'A', 'A', '', 19980305, texts(('ja', '薄膜トランジスタ')), texts(('ja', '要約'), ('ja', '続き')), (),
                 texts(('ja', '本発明は…')), ipc=codes('H01L29/785', 'H01L29/42392'), fi=codes('H01L21/02@A'),
                 fterm=codes('5F140BA02', '5F140BD10')),
        # title that is an empty string and an abstract whose text is NULL: neither is effective text
        document('EP-0000005-A1', 'EP', 'A1', 'A', '300', 20240210,
                 [{'language': 'en', 'text': '', 'truncated': False}], [{'language': 'en', 'text': None, 'truncated': False}],
                 ipc=codes('H04N25/00')),
        # an old United States patent that only carries the historical US classification
        document('US-0000006-A', 'US', 'A', 'A', '', 19550607, texts('Transistor'), uspc=codes('257/123.', '438/1')),
        # Korean utility model, FinFET by a new-scheme code; "nanosheet" alone is not a GAA classification
        document('KR-0000007-U', 'KR', 'U', 'U', '400', 20230101, texts('Gate-all-around transistor'),
                 texts('A nanosheet transistor'), ipc=codes('H10D30/62')),
        # advanced packaging by new codes and by an F-term, ordinary packaging by a legacy code
        document('TW-0000008-A', 'TW', 'A', 'A', '', 20210520, texts('Through-silicon via'), texts('Hybrid bonding structure'),
                 cpc=codes('H10W80/00', 'H01L23/00'), fterm=codes('5F068AA01')),
        # a three-dimensional EEPROM arrangement: NAND only in the broad tier; a full-text document
        document('KR-0000009-A', 'KR', 'A', 'A', '', 20100312, texts('Non-volatile memory'), texts('Vertical channel memory'),
                 texts('1. A memory'), texts('A description.'), ipc=codes('H10B41/20')),
        # industry chain: a coating-process US class that is not used, equipment and "semiconductor" terms, and a testing
        # theme -- one candidate, at tier 2 by the terms, not one per kind of hit
        document('US-0000010-A', 'US', 'A', 'A', '', 20080808, texts('Lithography apparatus'),
                 texts('Etching system for semiconductor wafers'), uspc=codes('427/98'), fterm=codes('2G003AA01')),
        # image sensor with full text naming several CIS directions and the business-related ones
        document('US-0000011-A', 'US', 'A', 'A', '', 20240402, texts('Back-side illuminated image sensor'),
                 texts('A back-side illuminated image sensor with deep trench isolation, a microlens, a voice coil motor '
                       'for optical image stabilization and an image signal processor'), *full,
                 ipc=codes('H10F39/12', 'H10F39/199', 'H04N25/773'), cpc=codes('H04N25/70'), assignees=[{'name': 'PHOTON CO', 'country_code': 'KR'}]),
        # a lens drive without the words "image sensor": no CIS candidate and no CIS direction; a semiconductor candidate
        # only through the mask theme, which is industry chain (tier 3) and F-term, i.e. of neither code generation
        document('KR-0000012-A', 'KR', 'A', 'A', '', 20200101, texts('Voice coil motor'),
                 texts('Optical image stabilization for a camera module'), fterm=codes('2H195AA01')),
        # an OLED display patent: a semiconductor candidate through the organic-device class alone, in no other field
        document('TW-0000013-A', 'TW', 'A', 'A', '', 20190605, texts('Organic light-emitting display'),
                 texts('An OLED display device'), (), (), ipc=codes('H10K50/11'), cpc=codes('H10K59/80')),
        # no classification at all and the word "semiconductor" in the title: a candidate through a term only
        document('SG-0000014-A', 'SG', 'A', 'A', '', 20170505, texts('Semiconductor device'), texts('A device')),
    ]


def crc32c_base64(blob):
    import base64
    import struct
    crc = __import__('google_crc32c').Checksum(b'')
    crc.update(blob)
    return base64.b64encode(crc.digest()).decode()


def write_shards(root, documents, shards=2):
    """Two shards written with four rows per row group, plus everything the acceptance reads back."""
    import base64
    import hashlib
    meta = root / '_meta'
    meta.mkdir(parents=True)
    data = root / 'publications' / 'TEST'
    data.mkdir(parents=True)
    (meta / 'publications_export.json').write_text(json.dumps({'export_id': 'TEST'}), encoding='utf-8')
    (meta / 'schema.json').write_text(json.dumps(SCHEMA), encoding='utf-8')
    columns = list(documents[0])
    chunk = -(-len(documents) // shards)
    for number in range(shards):
        part = documents[number * chunk:(number + 1) * chunk]
        table = pa.table({name: pa.array([row[name] for row in part], type=TYPE[name]) for name in columns})
        pq.write_table(table, data / f'part-{number:05d}.parquet', compression='zstd', row_group_size=4)
    objects = []
    for path in sorted(data.glob('*.parquet')):
        blob = path.read_bytes()
        objects.append(dict(name=f'publications/TEST/{path.name}', generation=7, size=len(blob), crc32c=crc32c_base64(blob),
                            md5Hash=base64.b64encode(hashlib.md5(blob).digest()).decode(), timeCreated='2026-12-11T00:00:00Z'))
    (meta / 'publications_objects.jsonl').write_text(''.join(json.dumps(item) + '\n' for item in objects), encoding='utf-8')


def read(path):
    with open(path, newline='', encoding='utf-8') as fh:
        return list(csv.DictReader(fh))


def args(root, out, **extra):
    fields = dict(root=str(root), out=str(out), threads=2, memory_gb=1.0, limit_files=None, restart=False, sample_every=1)
    return argparse.Namespace(**dict(fields, **extra))


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.root = self.tmp / 'data'
        write_shards(self.root, sample_documents())
        self.out = self.tmp / 'profile'

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_profile(self):
        from patent_collector.profile import cli
        self.assertEqual(cli.run(args(self.root, self.out, profile_action='all')), 0)

    def rows(self, sql):
        import duckdb
        con = duckdb.connect(str(self.out / 'profile.duckdb'), read_only=True)
        try:
            cursor = con.execute(sql)
            names = [item[0] for item in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]
        finally:
            con.close()

    def table(self, name):
        return {row['field']: row for row in read(self.out / 'csv' / name)}

    def test_sizes_come_from_the_footers(self):
        from patent_collector.profile import cli
        self.assertEqual(cli.sizes(args(self.root, self.out)), 0)
        fields = {row['field']: row for row in read(self.out / 'csv' / 'field_sizes.csv')}
        total = sum(int(row['compressed_bytes']) for row in fields.values())
        files = sum(path.stat().st_size for path in (self.root / 'publications' / 'TEST').glob('*.parquet'))
        self.assertLessEqual(total, files)                       # column bytes never exceed the file
        self.assertGreater(total, files - 64 * 1024)             # and the footers are small
        self.assertGreater(int(fields['description_localized']['uncompressed_bytes']), 0)
        self.assertAlmostEqual(sum(float(row['share_pct']) for row in fields.values()), 100.0, delta=0.05)

    def test_effective_text_ignores_empty_strings_nulls_and_whitespace(self):
        self.run_profile()
        full = self.rows("SELECT * FROM docs WHERE publication_number = 'US-0000001-A'")[0]
        self.assertTrue(full['has_title'] and full['has_abstract'] and full['has_claims'] and full['has_description'])
        self.assertTrue(full['nonblank_claims'] and full['nonblank_description'])
        self.assertEqual((full['description_chars'], full['description_chars_en'], full['description_entries']), (23, 23, 1))
        self.assertEqual((full['description_langs'], full['description_chars_by_lang']), (['en'], [23]))
        claims_only = self.rows("SELECT * FROM docs WHERE publication_number = 'US-0000002-B2'")[0]
        self.assertTrue(claims_only['has_claims'])
        self.assertFalse(claims_only['has_description'])         # whitespace only
        self.assertTrue(claims_only['nonblank_description'])     # which the acceptance's own definition still counts
        chinese = self.rows("SELECT * FROM docs WHERE publication_number = 'CN-0000003-A'")[0]
        self.assertTrue(chinese['has_title'])                    # the Chinese entry counts
        self.assertFalse(chinese['en_title'])                    # the empty English entry does not
        self.assertEqual(chinese['title_langs'], ['en', 'zh'])
        japanese = self.rows("SELECT * FROM docs WHERE publication_number = 'JP-0000004-A'")[0]
        self.assertEqual((japanese['abstract_entries'], japanese['abstract_langs'], japanese['abstract_chars_by_lang']), (2, ['ja'], [4]))
        self.assertTrue(japanese['has_description'] and not japanese['en_description'])
        broken = self.rows("SELECT * FROM docs WHERE publication_number = 'EP-0000005-A1'")[0]
        self.assertFalse(broken['has_title'] or broken['has_abstract'] or broken['nonblank_abstract'])
        self.assertEqual((full['cpc_codes'], full['assignees']), (['H10B12/31'], ['ACME SEMICONDUCTOR CO']))
        self.assertEqual(sorted(japanese['fterm_codes']), ['5F140BA02', '5F140BD10'])

    def test_locator_points_at_the_document(self):
        import pyarrow.parquet as pq
        self.run_profile()
        located = self.rows('SELECT publication_number, shard, row_group, row_in_group FROM docs')
        self.assertEqual(len(located), 14)
        for row in located:
            table = pq.ParquetFile(self.root / 'publications' / 'TEST' / row['shard']).read_row_group(
                row['row_group'], columns=['publication_number'])
            self.assertEqual(table.column(0)[row['row_in_group']].as_py(), row['publication_number'])

    def test_every_field_of_the_table_has_a_presence_flag(self):
        self.run_profile()
        row = self.rows("SELECT * FROM docs WHERE publication_number = 'US-0000006-A'")[0]
        self.assertTrue(row['uspc_present'] and row['claims_localized_present'] is False)
        self.assertTrue(row['fterm_present'] is False and row['assignee_harmonized_present'] is False)
        self.assertTrue(row['title_localized_present'] and row['publication_number_present'])
        self.assertTrue(row['grant_date_blank'] and row['priority_date_blank'])
        self.assertFalse(row['publication_number_blank'] or row['publication_date_blank'])

    def test_country_counts_and_coverage(self):
        self.run_profile()
        countries = {row['country']: row for row in read(self.out / 'csv' / 'documents_by_country.csv')}
        self.assertEqual(int(countries['US']['documents']), 5)
        self.assertEqual(int(countries['US']['with_full_text']), 2)
        self.assertEqual(int(countries['US']['with_claims']), 3)
        self.assertEqual(int(countries['US']['with_description']), 2)   # the whitespace-only description does not count
        self.assertEqual(int(countries['US']['families']), 1)          # two documents of family 100, the rest have none
        self.assertEqual(int(countries['CN']['with_full_text']), 0)
        cube = read(self.out / 'csv' / 'coverage_cube.csv')
        overall = next(row for row in cube if row['level'] == 'all')
        self.assertEqual((int(overall['documents']), int(overall['with_full_text'])), (14, 3))   # US-1, KR-9, US-11
        self.assertEqual(int(overall['whitespace_only_description']), 1)
        year = next(row for row in cube if row['level'] == 'year' and row['pub_year'] == '2021')
        self.assertEqual(int(year['documents']), 2)                  # TW-8 and US-2

    def test_families_are_counted_apart_from_documents(self):
        self.run_profile()
        profile = json.loads((self.out / 'data_profile.json').read_text(encoding='utf-8'))
        self.assertEqual(profile['dataset']['documents'], 14)
        self.assertEqual(profile['families']['families'], 4)         # 100, 200, 300, 400
        self.assertEqual(profile['families']['multi_publication'], 1)
        self.assertEqual(profile['families']['largest_family'], 2)

    def test_candidates_are_counted_by_tier_and_every_rule_is_sourced(self):
        self.run_profile()
        counts = self.table('field_candidates.csv')
        self.assertEqual(counts['dram']['tier1_documents'], '1')      # US-1 by H10B 12/30
        self.assertEqual(counts['gaa']['tier1_documents'], '1')      # JP-4 by the legacy code H01L 29/42392
        self.assertEqual(counts['gaa']['tier2_keyword_documents'], '1')
        self.assertEqual(counts['finfet']['tier1_documents'], '2')   # KR-7 by H10D 30/62, JP-4 by H01L 29/785
        self.assertEqual(counts['nand']['tier1_documents'], '0')     # H10B 41/20 is a broad (three-dimensional) code
        self.assertEqual(counts['nand']['tier2_code_documents'], '1')
        self.assertEqual(counts['flash']['tier1_documents'], '1')
        self.assertEqual(counts['cis']['tier1_documents'], '1')      # US-11 by H10F 39/12
        self.assertEqual(counts['cis']['tier2_code_documents'], '2')  # EP-5 by H04N 25/00, US-2 by the legacy CCD code
        self.assertEqual(counts['advanced_packaging']['tier1_documents'], '1')
        self.assertEqual(counts['semiconductor']['tier3_documents'], '1')   # KR-12: the mask theme, by code only
        hit = self.rows("SELECT tier, via_code, via_keyword FROM doc_field WHERE field = 'semiconductor' "
                        "AND publication_number = 'US-0000010-A'")
        self.assertEqual(len(hit), 1)                                  # a tier-3 code and a tier-2 term make one candidate, not two
        self.assertEqual((hit[0]['tier'], hit[0]['via_code'], hit[0]['via_keyword']), (2, False, True))
        generations = ('only_new_codes', 'only_legacy_codes', 'both_code_generations', 'without_generation_codes')
        for row in counts.values():                                    # the four columns add up to the candidates of the field
            self.assertEqual(sum(int(row[column]) for column in generations), int(row['documents']), row['field'])
        # new: US-1, US-7, KR-9, US-11, EP-5, TW-13; legacy: US-2, CN-3, JP-4, US-6 (USPC only); both: TW-8;
        # neither: US-10 and KR-12 (terms and F-term only) and SG-14 (no classification at all)
        self.assertEqual([counts['semiconductor'][column] for column in generations], ['6', '4', '1', '3'])
        self.assertEqual(counts['finfet']['only_legacy_codes'], '1')   # JP-4: its F-term theme does not make it new-generation
        rules = read(self.out / 'csv' / 'screening_rules.csv')
        self.assertGreater(len(rules), 100)
        for rule in rules:
            for column in ('basis', 'version', 'confidence', 'scope', 'title'):
                self.assertTrue(rule[column].strip(), (rule['rule_id'], column))
            self.assertIn(rule['confidence'], ('high', 'medium', 'low'))
            self.assertIn(rule['tier'], ('1', '2', '3'))
        self.assertNotIn('low', {rule['confidence'] for rule in rules})  # nothing is left unconfirmed
        self.assertTrue({r['scheme'] for r in rules} >= {'classification', 'uspc', 'fterm', 'keyword'})
        self.assertFalse([r for r in rules if r['scheme'] == 'uspc' and r['prefix'][:4] in ('148/', '427/', '430/', '361/', '437/')])
        self.assertFalse([r for r in rules if r['prefix'] in ('H01L29/66545', 'H01L29/0673', 'H01L29/78696')])   # not FinFET or GAA after all
        for prefix in ('H01L27/108', 'H01L27/11524', 'H01L27/146', 'H04N5/369', 'H10F39/12', '5F083AD'):   # both generations of every field
            self.assertTrue([r for r in rules if r['prefix'] == prefix], prefix)
        h10n = [r for r in rules if r['prefix'].startswith('H10N')]
        self.assertGreaterEqual(len(h10n), 10)                       # H10N is gone through group by group
        self.assertTrue(all(r['prefix'] != 'H10N' for r in h10n))

    def test_cis_directions_and_business_related_tags(self):
        self.run_profile()
        directions = {row['label']: row for row in read(self.out / 'csv' / 'cis_directions.csv')}
        self.assertEqual(len(directions), 16)
        self.assertEqual(directions['BSI 背照式']['documents'], '1')
        self.assertEqual((directions['BSI 背照式']['kind'], float(directions['BSI 背照式']['full_text_pct'])), ('direction', 100.0))
        self.assertEqual(directions['DTI 深沟隔离']['documents'], '1')
        self.assertEqual(directions['DTI 深沟隔离']['by_code'], '0')          # H10F 39/807 is "pixel isolation structures": too broad for DTI
        self.assertEqual(directions['Microlens 微透镜']['documents'], '1')
        self.assertEqual((directions['SPAD 单光子雪崩二极管']['documents'], directions['SPAD 单光子雪崩二极管']['by_code']), ('1', '1'))   # by H04N 25/773
        self.assertEqual((directions['BSI 背照式']['by_code'], directions['Microlens 微透镜']['by_code']), ('1', '0'))   # BSI also by H10F 39/199; microlens by word only
        self.assertEqual((directions['VCM 音圈电机（业务关联）']['documents'], directions['VCM 音圈电机（业务关联）']['by_code']), ('1', '0'))   # by the word only
        self.assertEqual(directions['多像素共享元件（放大器、FD 共享等）']['documents'], '0')   # listed although nobody hits it: no keyword rule
        self.assertEqual(directions['Lightpipe 光波导']['documents'], '0')
        for label in ('OIS 光学防抖（业务关联）', 'VCM 音圈电机（业务关联）', 'ISP 图像信号处理器（业务关联）'):
            self.assertEqual((directions[label]['kind'], directions[label]['documents']), ('business', '1'))
        # every direction code carries the official title it rests on, with its basis and version
        from patent_collector.profile import rules as rl
        codes = read(self.out / 'csv' / 'cis_direction_codes.csv')
        self.assertEqual(len(codes), sum(len(items) for items in rl.CIS_DIRECTION_CODES.values()))
        for row in codes:
            for column in ('title', 'basis', 'version', 'confidence', 'scope'):
                self.assertTrue(row[column].strip(), (row['prefix'], column))
        prefixes = {row['prefix']: row for row in codes}
        self.assertEqual(prefixes['H04N25/131']['direction'], 'cis_rgb_ir')
        self.assertIn('infrared', prefixes['H04N25/131']['title'])
        for dropped in ('H10F39/807', 'H04N25/10', 'H04N23/687'):            # read and found too broad for the direction
            self.assertNotIn(dropped, prefixes)

    def test_semiconductor_total_is_split_by_what_it_rests_on(self):
        self.run_profile()
        composition = {row['basis']: row for row in read(self.out / 'csv' / 'semiconductor_composition.csv')}
        counts = self.table('field_candidates.csv')
        self.assertEqual(sum(int(row['documents']) for row in composition.values()), int(counts['semiconductor']['documents']))
        self.assertEqual(int(composition['organic_or_light_emitting_only']['documents']), 1)   # TW-13: OLED display, H10K only
        self.assertEqual(int(composition['keyword_only']['documents']), 1)                     # SG-14: the word only, no classification at all
        self.assertEqual(int(composition['in_a_field']['documents']), 8)                       # US-1, US-2, JP-4, EP-5, KR-7, TW-8, KR-9, US-11
        self.assertEqual(int(composition['other_codes']['documents']), 4)                      # CN-3, US-6, KR-12 and US-10: in no other field, other codes
        self.assertAlmostEqual(sum(float(row['share_pct']) for row in composition.values()), 100.0, delta=0.05)
        report = (self.out / 'REPORT.md').read_text(encoding='utf-8')
        self.assertIn('只带有机器件或发光器件分类号', report)

    def test_size_of_a_plain_file_is_not_reported_as_zero(self):
        from patent_collector.profile import common
        folder = self.tmp / 'solo'
        folder.mkdir()
        path = folder / 'a-file.bin'
        path.write_bytes(b'x' * 4096)
        self.assertEqual(common.dir_bytes(path), 4096)
        self.assertEqual(common.dir_bytes(folder), 4096)        # the directory holds that file and nothing else
        self.assertEqual(common.dir_bytes(self.tmp / 'missing'), 0)

    def test_missing_full_text_lists_for_the_four_offices(self):
        self.run_profile()
        china = read(self.out / 'csv' / 'missing_fulltext_CN.csv')
        self.assertEqual([(row['publication_number'], row['missing']) for row in china], [('CN-0000003-A', 'description+claims')])
        japan = read(self.out / 'csv' / 'missing_fulltext_JP.csv')
        self.assertEqual([(row['publication_number'], row['missing']) for row in japan], [('JP-0000004-A', 'claims')])
        self.assertEqual((japan[0]['shard'], japan[0]['row_group'], japan[0]['row_in_group']), ('part-00000.parquet', '0', '3'))   # the locator travels with the list
        korea = read(self.out / 'csv' / 'missing_fulltext_KR.csv')
        self.assertEqual([row['publication_number'] for row in korea], ['KR-0000007-U', 'KR-0000012-A'])   # both have their full text missing
        self.assertEqual(read(self.out / 'csv' / 'missing_fulltext_EP.csv')[0]['fields'], 'cis;semiconductor')

    def test_extraction_is_atomic_and_resumes_without_duplicates(self):
        from patent_collector.profile import cli, common, extract as ex
        from patent_collector.profile import extract as extract_module
        cli.BATCH_SHARDS = 1                                       # one batch per shard
        self.assertEqual(cli.extract(args(self.root, self.out)), 0)
        self.assertEqual(self.rows('SELECT count(*) AS n, max(batch_id) AS b FROM extract_batches'), [dict(n=2, b=2)])
        self.assertEqual(self.rows('SELECT count(*) AS n FROM docs'), [dict(n=14)])
        # a run that dies after the rows were inserted but before the batch entry was written leaves nothing behind
        pathlib.Path(self.out / 'profile.duckdb').unlink()
        cli.BATCH_SHARDS = 2                                       # a single batch holding everything
        original = common.now
        common.now = lambda: (_ for _ in ()).throw(KeyboardInterrupt('died between the rows and the log'))
        try:
            with self.assertRaises(KeyboardInterrupt):
                cli.extract(args(self.root, self.out))
        finally:
            common.now = original
        self.assertEqual(self.rows('SELECT count(*) AS n FROM docs'), [dict(n=0)])
        self.assertEqual(self.rows('SELECT count(*) AS n FROM extract_batches'), [dict(n=0)])
        self.assertEqual(cli.extract(args(self.root, self.out)), 0)
        self.assertEqual(self.rows('SELECT count(*) AS n FROM docs'), [dict(n=14)])
        # a table changed behind the batch log is refused
        import duckdb
        con = duckdb.connect(str(self.out / 'profile.duckdb'))
        con.execute('DELETE FROM extract_batches')
        con.close()
        with self.assertRaises(SystemExit):
            cli.extract(args(self.root, self.out))
        # and a batch whose rows do not match the Parquet footers is rolled back
        pathlib.Path(self.out / 'profile.duckdb').unlink()
        real = extract_module.row_groups
        extract_module.row_groups = lambda files: [(name, group, first, rows + 1) for name, group, first, rows in real(files)]
        try:
            with self.assertRaises(RuntimeError):
                cli.extract(args(self.root, self.out))
        finally:
            extract_module.row_groups = real
        self.assertEqual(self.rows('SELECT count(*) AS n FROM docs'), [dict(n=0)])

    def test_report_profile_and_resources_name_the_definitions(self):
        self.run_profile()
        profile = json.loads((self.out / 'data_profile.json').read_text(encoding='utf-8'))
        self.assertTrue(profile['raw_files_untouched']['identical'])
        self.assertEqual(profile['raw_files_untouched']['after']['files'], 2)
        self.assertEqual(profile['coverage']['overall']['documents'], 14)
        self.assertEqual(len(profile['tech_fields']['rules']), len(read(self.out / 'csv' / 'screening_rules.csv')))
        used = json.loads((self.out / 'resources.json').read_text(encoding='utf-8'))
        for step in ('sizes', 'extract', 'titleindex', 'rules', 'stats', 'report'):
            self.assertIn(step, used)
            self.assertGreater(used[step]['peak_rss_bytes'], 0)
        self.assertTrue(set(used) - {'report'} <= {row['key'] for row in profile['resources']['table']})   # the report's own figures land there after it is written
        report = (self.out / 'REPORT.md').read_text(encoding='utf-8')
        for heading in ('资源占用', '各国家/地区文献数量', '同族', '各字段实际压缩存储容量', '筛选规则', '分三层', 'CIS 各方向',
                        '缺失全文的候选清单', '定位与索引', '验收与画像合并的评估', '产物清单', '云端临时导出的清理方案'):
            self.assertIn(heading, report)
        self.assertIn('空字符串、空数组、纯空白都不算', report)
        self.assertIn('候选', report)
        for name in ('documents_by_country.csv', 'coverage_cube.csv', 'field_sizes.csv', 'screening_rules.csv',
                     'field_candidates.csv', 'cis_directions.csv', 'field_by_applicant.csv', 'missing_fulltext_CN.csv',
                     'text_profile_by_country.csv'):
            self.assertTrue((self.out / 'csv' / name).exists(), name)


class AcceptanceFromProfileTests(unittest.TestCase):
    rows, table = ProfileTests.rows, ProfileTests.table

    def setUp(self):
        ProfileTests.setUp(self)
        self.out = self.root / 'profile'   # where `full-export verify` looks for the extraction

    def tearDown(self):
        ProfileTests.tearDown(self)

    def run_profile(self):
        from patent_collector.profile import cli
        self.assertEqual(cli.run(args(self.root, self.out, profile_action='all')), 0)

    def test_acceptance_statistics_come_from_the_profile(self):
        self.run_profile()
        from patent_collector.full_export import cli as export_cli
        from patent_collector.profile import acceptance as pa
        ns = args(self.root, self.out, bucket='TEST', credentials=None, project=None, budget_usd=250.0, reserve_usd=50.0,
                  full=True, effective_text=True)
        self.assertEqual(export_cli.verify(ns), 0)                  # a first pass creates the download state
        import sqlite3
        state = sqlite3.connect(self.root / '_meta' / 'state.sqlite')
        state.execute("UPDATE objects SET state = 'verified'")       # as the downloader leaves it
        state.commit()
        state.close()
        self.assertEqual(export_cli.verify(ns), 0)
        duckdb_stats = json.loads((self.root / '_meta' / 'acceptance.json').read_text(encoding='utf-8'))
        self.assertEqual(duckdb_stats['files']['bad_checksum'], [])
        self.assertIn('profile/profile.duckdb', duckdb_stats['duckdb_source'])
        stats = duckdb_stats['duckdb']
        self.assertEqual(set(stats), set(pa.LABELS))
        office = {row['country_code']: row for row in stats['by_office']['rows']}
        effective = {row['country_code']: row for row in stats['effective_text_by_office']['rows']}
        self.assertEqual((effective['US']['records'], effective['US']['with_description_text'], effective['US']['with_claims_text']), (5, 3, 3))  # 3: the whitespace-only text counts under the acceptance's definition
        self.assertEqual(office['US']['distinct_publication_numbers'], 5)
        self.assertEqual(stats['field_coverage']['rows'][0]['records'], 14)
        self.assertEqual(stats['duplicated_publication_numbers']['rows'], [])
        self.assertTrue(all(stat['seconds'] >= 0 for stat in stats.values()))
