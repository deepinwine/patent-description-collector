"""Everything after the single pass: apply the screening rules, then compute the statistics from ``profile.duckdb``.

Each step reads only the columns it needs from the ``docs`` table, never the Parquet shards.
"""
import json
import pathlib
import time

from . import common, rules as rl

# one aggregate list shared by every statistics table, so that the CSV files have the same columns
AGG = """count(*) AS documents,
       sum(has_title::INT) AS with_title, sum(has_abstract::INT) AS with_abstract,
       sum(has_claims::INT) AS with_claims, sum(has_description::INT) AS with_description,
       sum(full_text::INT) AS with_full_text, sum((en_claims AND en_description)::INT) AS with_english_full_text,
       min(pub_year) AS first_year, max(pub_year) AS last_year"""
COUNTS = 'documents, families, with_title, with_abstract, with_claims, with_description, with_full_text, with_english_full_text'
PCT = """round(100.0 * with_title / documents, 2) AS title_pct, round(100.0 * with_abstract / documents, 2) AS abstract_pct,
       round(100.0 * with_claims / documents, 2) AS claims_pct, round(100.0 * with_description / documents, 2) AS description_pct,
       round(100.0 * with_full_text / documents, 2) AS full_text_pct,
       round(100.0 * with_english_full_text / documents, 2) AS english_full_text_pct,
       round(100.0 * families / documents, 2) AS families_per_100_documents"""
# A document is counted once per field, at its best tier. Tiers 2 and 3 are split by what the document was hit by:
# "code" are the documents with a classification-code hit of that tier or better (F-term, USPC and IPC / CPC / FI alike),
# "keyword" the rest.
TIERS = """sum((tier = 1)::INT) AS tier1_documents, sum((tier = 1 AND full_text)::INT) AS tier1_with_full_text,
       sum((tier = 2 AND via_code)::INT) AS tier2_code_documents, sum((tier = 2 AND via_code AND full_text)::INT) AS tier2_code_with_full_text,
       sum((tier = 2 AND NOT via_code)::INT) AS tier2_keyword_documents, sum((tier = 2 AND NOT via_code AND full_text)::INT) AS tier2_keyword_with_full_text,
       sum((tier = 3 AND via_chain_code)::INT) AS tier3_code_documents, sum((tier = 3 AND via_chain_code AND full_text)::INT) AS tier3_code_with_full_text,
       sum((tier = 3 AND NOT via_chain_code)::INT) AS tier3_keyword_documents, sum((tier = 3 AND NOT via_chain_code AND full_text)::INT) AS tier3_keyword_with_full_text,
       sum((tier = 3)::INT) AS tier3_documents, sum((tier = 3 AND full_text)::INT) AS tier3_with_full_text"""
TIER_COLUMNS = ('tier1_documents', 'tier1_with_full_text', 'tier2_code_documents', 'tier2_code_with_full_text',
                'tier2_keyword_documents', 'tier2_keyword_with_full_text', 'tier3_code_documents', 'tier3_code_with_full_text',
                'tier3_keyword_documents', 'tier3_keyword_with_full_text', 'tier3_documents', 'tier3_with_full_text')
# Which code generations a document's new-scheme (H10B, H04N 25/00, ...) and legacy (H01L, G11C, USPC) symbols belong to.
# F-term themes and keyword hits belong to neither, and the four columns add up to ``documents``.
GENERATION = """sum((via_new AND NOT via_legacy)::INT) AS only_new_codes,
       sum((via_legacy AND NOT via_new)::INT) AS only_legacy_codes,
       sum((via_new AND via_legacy)::INT) AS both_code_generations,
       sum((NOT via_new AND NOT via_legacy)::INT) AS without_generation_codes"""
GENERATION_COLUMNS = ('only_new_codes', 'only_legacy_codes', 'both_code_generations', 'without_generation_codes')
LIST_OFFICES = ('CN', 'JP', 'KR', 'EP')
LIST_FIELDS = ('semiconductor', 'cis', 'dram', 'nand', 'finfet', 'gaa', 'advanced_packaging', 'flash', 'packaging')
FIELD_COUNTS = ', '.join(f'coalesce(c.{column}, 0) AS {column}' for column in (
    'documents', 'families', *TIER_COLUMNS, 'with_title', 'with_abstract', 'with_full_text', 'with_english_full_text',
    'with_english_text', *GENERATION_COLUMNS))


class Step:
    def __init__(self, log, label):
        self.log, self.label = log, label

    def __enter__(self):
        self.started = time.monotonic()
        self.log(f'{self.label}: started')

    def __exit__(self, *_):
        self.log(f'{self.label}: done in {(time.monotonic() - self.started) / 60:.1f} min')


class Measured:
    """What a step really used (peak memory, time, temporary files), added to resources.json afterwards."""

    def __init__(self, out, step, log):
        self.out, self.step, self.log = out, step, log
        self.resources = common.Resources(pathlib.Path(out) / 'tmp')

    def __enter__(self):
        self.resources.start()

    def __exit__(self, *_):
        used = self.resources.snapshot()
        common.record(self.out, self.step, used)
        self.log(f'{self.step}: peak memory {used["peak_rss_bytes"] / 2**30:.1f} GiB, {used["wall_seconds"] / 60:.1f} min, '
                 f'temporary files up to {used["temp_dir_peak_bytes"] / 2**30:.1f} GiB')


def export(con, query, path):
    """Write a query as CSV; ``path`` is replaced only once the file is complete."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.csv.tmp')
    con.execute(f"COPY ({query}) TO '{tmp}' (FORMAT CSV, HEADER, DELIMITER ',')")
    tmp.replace(path)


def families(table, *keys):
    """Subquery over (field, keys..., family_id): exact distinct families without a DISTINCT aggregate inside a
    GROUP BY, which needs a hash table as large as the whole collection and ran out of memory in the first acceptance run."""
    return f"SELECT DISTINCT {', '.join(('field',) + keys)}, family_id FROM {table} WHERE family_id <> ''"


def docs_view(con):
    """``d``: docs plus publication year, the "has both claims and description" flag and filled-in country / kind."""
    con.execute("""CREATE OR REPLACE VIEW d AS SELECT *, coalesce(nullif(country_code, ''), '(none)') AS country,
                   coalesce(nullif(kind_code, ''), '(none)') AS kind,
                   CASE WHEN publication_date BETWEEN 17000101 AND 21001231 THEN CAST(publication_date // 10000 AS INTEGER) END AS pub_year,
                   coalesce(nullif(assignee_country, ''), '(unknown)') AS applicant_country,
                   (has_claims AND has_description) AS full_text FROM docs""")


# ---- screening -------------------------------------------------------------------------------
def apply_rules(con, out, log):
    """rules -> code_catalog -> code_field -> doc_field (one row per document and field, with its best tier)."""
    docs_view(con)
    with Step(log, 'rules'):
        rows = rl.load(con)
        buckets = rl.indexed()
        index_of = {id(rule): index for index, rule in enumerate(rl.RULES, 1)}
        catalog = rl.code_catalog(con)
        mapping = [(scheme, code, rule['field'], rule['tier'], index_of[id(rule)], rule['era'])
                   for scheme, code in catalog for rule in rl.match(scheme, code, buckets)]
        con.execute('CREATE OR REPLACE TABLE code_field (scheme VARCHAR, code VARCHAR, field VARCHAR, tier INTEGER, rule_id INTEGER, era VARCHAR)')
        con.executemany('INSERT INTO code_field VALUES (?, ?, ?, ?, ?, ?)', mapping)
        log(f'rules: {len(rows)} rules ({len(rl.KEYWORD_RULES)} of them keyword rules); {len(mapping):,} code-rule pairs over '
            f'{con.execute("SELECT count(*) FROM code_catalog").fetchone()[0]:,} distinct codes')
    with Step(log, 'doc_field'):
        # every hit is collected first, then folded into one row per document and field: the best tier and what it was hit by
        con.execute("""CREATE OR REPLACE TABLE doc_hit (publication_number VARCHAR, field VARCHAR, tier INTEGER, via_new BOOLEAN,
                       via_legacy BOOLEAN, via_code BOOLEAN, via_keyword BOOLEAN)""")
        con.execute("""INSERT INTO doc_hit
            WITH dc AS (
              SELECT publication_number, 'ipc' AS scheme, unnest(ipc_codes) AS code FROM docs
              UNION ALL SELECT publication_number, 'cpc', unnest(cpc_codes) FROM docs
              UNION ALL SELECT publication_number, 'fi', unnest(fi_codes) FROM docs
              UNION ALL SELECT publication_number, 'fterm', unnest(fterm_codes) FROM docs
              UNION ALL SELECT publication_number, 'uspc', unnest(uspc_codes) FROM docs)
            SELECT dc.publication_number, cf.field, min(cf.tier), bool_or(cf.era = 'new'), bool_or(cf.era = 'legacy'), true, false
            FROM dc JOIN code_field cf USING (scheme, code) GROUP BY 1, 2""")
        # the keyword rules: documents whose English title or abstract carries the term (inside the base field, if any)
        for field, base, column, tier in rl.KEYWORD_RULES:
            inside = 'TRUE' if base == '*' else (
                f"EXISTS (SELECT 1 FROM doc_hit b WHERE b.publication_number = d.publication_number AND b.field = '{base}')")
            con.execute(f"INSERT INTO doc_hit SELECT d.publication_number, '{field}', {tier}, false, false, false, true FROM d "
                        f"WHERE d.{column} AND {inside}")
        # the semiconductor total is the union of every other field and its own rules
        con.execute("""INSERT INTO doc_hit
            SELECT publication_number, 'semiconductor', min(tier), bool_or(via_new), bool_or(via_legacy), bool_or(via_code), bool_or(via_keyword)
            FROM doc_hit WHERE field <> 'semiconductor' GROUP BY 1""")
        # ``via_code`` says whether a code hit of tier 1 or 2 exists and ``via_chain_code`` whether one of tier 3 exists,
        # which is what splits tiers 2 and 3; the generations are read from the hits of every tier
        con.execute("""CREATE OR REPLACE TABLE doc_field AS
            SELECT publication_number, field, min(tier) AS tier, bool_or(via_new) AS via_new, bool_or(via_legacy) AS via_legacy,
                   bool_or(via_code AND tier <= 2) AS via_code, bool_or(via_code AND tier = 3) AS via_chain_code,
                   bool_or(via_keyword) AS via_keyword
            FROM doc_hit GROUP BY 1, 2""")
        con.execute('DROP TABLE doc_hit')
    with Step(log, 'field_doc'):
        con.execute("""CREATE OR REPLACE TABLE field_doc AS
            SELECT f.field, f.tier, f.via_code, f.via_chain_code, f.via_new, f.via_legacy, d.publication_number, d.country, d.pub_year, d.kind, d.family_id,
                   d.has_english_any, d.has_title, d.has_abstract, d.has_claims, d.has_description, d.full_text, d.en_claims, d.en_description,
                   d.applicant_country
            FROM doc_field f JOIN d USING (publication_number)""")
    with Step(log, 'field_candidates'):
        con.execute(f"""CREATE OR REPLACE TABLE field_counts AS
            SELECT f.field, {FIELD_COUNTS}, c.first_year, c.last_year FROM (
                SELECT * FROM (VALUES {', '.join("('%s')" % field for field in rl.ORDER)}) AS t(field)) f
            LEFT JOIN (
                SELECT a.*, coalesce(fl.families, 0) AS families FROM (
                    SELECT field, {AGG}, {TIERS}, {GENERATION}, sum(has_english_any::INT) AS with_english_text
                    FROM field_doc GROUP BY 1) a
                LEFT JOIN (SELECT field, count(*) AS families FROM ({families('field_doc')}) GROUP BY 1) fl USING (field)) c USING (field)""")
        export(con, "SELECT *, round(100.0 * with_full_text / documents, 2) AS full_text_pct FROM field_counts ORDER BY documents DESC",
               out / 'csv' / 'field_candidates.csv')
        export(con, "SELECT * FROM rules ORDER BY field, tier, rule_id", out / 'csv' / 'screening_rules.csv')
        export(con, """SELECT c.scheme, c.code, c.documents, string_agg(f.field, ';' ORDER BY f.field) AS fields,
                       string_agg(DISTINCT CAST(f.tier AS VARCHAR), ';' ORDER BY CAST(f.tier AS VARCHAR)) AS tiers
                       FROM code_catalog c LEFT JOIN (SELECT DISTINCT scheme, code, field, tier FROM code_field) f USING (scheme, code)
                       GROUP BY 1, 2, 3 ORDER BY scheme, code""", out / 'csv' / 'code_catalog.csv')
    semiconductor_composition(con, out, log)


# Organic devices (H10K, H01L 51) and light-emitting devices (H10H, H01L 33) are semiconductors, but OLED displays, LEDs and
# the like are not what the integrated-circuit fields are about, so the candidates that carry no other semiconductor code
# are counted apart, and the total can be read without them.
ORGANIC_OR_LIGHT = ("starts_with(c.code, 'H10K') OR starts_with(c.code, 'H01L51') OR starts_with(c.code, 'H10H') "
                    "OR starts_with(c.code, 'H01L33')")
COMPOSITION = (('in_a_field', '同时属于至少一个细分领域'), ('other_codes', '只属于“半导体（总）”，带其他半导体分类号'),
               ('organic_or_light_emitting_only', '只属于“半导体（总）”，只带有机器件（H10K、H01L 51）或发光器件（H10H、H01L 33）的分类号'),
               ('keyword_only', '只属于“半导体（总）”，没有命中任何半导体分类号，只有主题词'))


def semiconductor_composition(con, out, log):
    """What the candidates of the semiconductor total rest on: a sub-field, other codes, only organic or light-emitting
    codes, or only the terms."""
    with Step(log, 'semiconductor_composition'):
        con.execute('CREATE OR REPLACE TABLE composition (rank INTEGER, basis VARCHAR, label VARCHAR)')
        con.executemany('INSERT INTO composition VALUES (?, ?, ?)',
                        [(rank, basis, label) for rank, (basis, label) in enumerate(COMPOSITION, 1)])
        # a document that is in several fields is one candidate of the semiconductor total, so "in a field" is counted once per document
        con.execute(f"""CREATE OR REPLACE TABLE semiconductor_composition AS
            WITH only_total AS (
              SELECT f.publication_number, f.tier FROM doc_field f
              WHERE f.field = 'semiconductor'
                AND NOT EXISTS (SELECT 1 FROM doc_field o WHERE o.publication_number = f.publication_number AND o.field <> 'semiconductor')),
            flagged AS (
              SELECT c.publication_number, bool_or({ORGANIC_OR_LIGHT}) AS organic_or_light,
                     bool_or(NOT ({ORGANIC_OR_LIGHT})) AS other
              FROM (SELECT publication_number, unnest(list_concat(ipc_codes, cpc_codes, fi_codes, fterm_codes, uspc_codes)) AS code
                    FROM docs WHERE publication_number IN (SELECT publication_number FROM only_total)) c
              JOIN (SELECT DISTINCT code FROM code_field) cf ON cf.code = c.code
              GROUP BY 1),
            basis AS (
              SELECT t.publication_number,
                     CASE WHEN g.publication_number IS NULL THEN 'keyword_only'
                          WHEN g.organic_or_light AND NOT g.other THEN 'organic_or_light_emitting_only' ELSE 'other_codes' END AS basis
              FROM only_total t LEFT JOIN flagged g USING (publication_number)
              UNION ALL
              SELECT DISTINCT publication_number, 'in_a_field' FROM doc_field WHERE field <> 'semiconductor')
            SELECT b.basis, count(*) AS documents, sum(fd.full_text::INT) AS with_full_text
            FROM basis b JOIN field_doc fd ON fd.field = 'semiconductor' AND fd.publication_number = b.publication_number
            GROUP BY 1""")
        export(con, """SELECT c.basis, c.label, coalesce(s.documents, 0) AS documents,
                       coalesce(round(100.0 * s.documents / sum(s.documents) OVER (), 2), 0) AS share_pct,
                       coalesce(s.with_full_text, 0) AS with_full_text,
                       CASE WHEN coalesce(s.documents, 0) > 0 THEN round(100.0 * s.with_full_text / s.documents, 2) END AS full_text_pct
                       FROM composition c LEFT JOIN semiconductor_composition s USING (basis) ORDER BY c.rank""",
               out / 'csv' / 'semiconductor_composition.csv')


def cis_directions(con, out, log):
    """The image-sensor directions: CIS candidates whose English title or abstract names the direction, and the
    business-related OIS / VCM / ISP tagged apart as tier 3."""
    with Step(log, 'cis_directions'):
        con.execute('CREATE OR REPLACE TABLE cis_direction AS SELECT * FROM (VALUES '
                    + ', '.join(f"('{key}', '{label}', {tier})" for key, label, tier in rl.CIS_DIRECTIONS) + ') AS t(direction, label, tier)')
        con.execute('CREATE OR REPLACE TABLE cis_direction_code (direction VARCHAR, prefix VARCHAR, title VARCHAR)')
        con.executemany('INSERT INTO cis_direction_code VALUES (?, ?, ?)',
                        [(key, prefix, title) for key, items in rl.CIS_DIRECTION_CODES.items() for prefix, title in items])
        # a direction is tagged by a term in the English title or abstract, or by a code whose official title describes it;
        # the terms -- acronyms like BSI, DTI, ISP included -- are only read inside the CIS candidates (tiers 1 and 2)
        terms = ' UNION ALL '.join(f"SELECT publication_number, '{key}' AS direction FROM d WHERE kw_{key}"
                                   for key, _, _ in rl.CIS_DIRECTIONS if key not in rl.CIS_CODE_ONLY)
        con.execute(f"""CREATE OR REPLACE TABLE cis_direction_hit AS
            SELECT direction, publication_number, bool_or(by_code) AS by_code FROM (
              SELECT dc.direction, k.publication_number, TRUE AS by_code
              FROM (SELECT publication_number, unnest(list_concat(ipc_codes, cpc_codes, fi_codes)) AS code FROM docs
                    WHERE publication_number IN (SELECT publication_number FROM doc_field WHERE field = 'cis' AND tier <= 2)) k
              JOIN cis_direction_code dc ON starts_with(k.code, dc.prefix)
              UNION ALL
              SELECT t.direction, t.publication_number, FALSE FROM ({terms}) t
              WHERE t.publication_number IN (SELECT publication_number FROM doc_field WHERE field = 'cis' AND tier <= 2))
            GROUP BY 1, 2""")
        # every direction is listed, also the ones nobody hit
        con.execute("""CREATE OR REPLACE TABLE cis_direction_doc AS
            SELECT t.direction, t.label, CASE t.tier WHEN 3 THEN 'business' ELSE 'direction' END AS kind, d.publication_number,
                   d.country, d.pub_year, d.family_id, d.full_text, d.has_abstract, d.en_abstract, coalesce(h.by_code, FALSE) AS by_code
            FROM cis_direction t LEFT JOIN cis_direction_hit h USING (direction) LEFT JOIN d USING (publication_number)""")
        # every direction code with the official title it rests on
        export(con, """SELECT c.direction, t.label, c.prefix, c.title, '{basis}' AS basis, '{version}' AS version, '{confidence}' AS confidence,
                       '只用来给 CIS 候选（第 1、2 层）标方向，不决定是否是候选' AS scope
                       FROM cis_direction_code c JOIN cis_direction t USING (direction) ORDER BY c.direction, c.prefix""".format(
                           **rl.CIS_DIRECTION_CODE_SOURCE), out / 'csv' / 'cis_direction_codes.csv')
        export(con, """SELECT a.*, coalesce(fl.families, 0) AS families,
                       CASE WHEN documents > 0 THEN round(100.0 * with_full_text / documents, 2) END AS full_text_pct FROM (
                       SELECT direction, label, kind, count(publication_number) AS documents,
                              coalesce(sum(full_text::INT), 0) AS with_full_text, min(pub_year) AS first_year, max(pub_year) AS last_year,
                              sum(by_code::INT) AS by_code FROM cis_direction_doc GROUP BY 1, 2, 3) a
                       LEFT JOIN (SELECT direction, count(*) AS families FROM (SELECT DISTINCT direction, family_id FROM cis_direction_doc
                                  WHERE publication_number IS NOT NULL AND family_id <> '') GROUP BY 1) fl USING (direction)
                       ORDER BY kind, documents DESC""", out / 'csv' / 'cis_directions.csv')
        export(con, """SELECT label, kind, country, count(publication_number) AS documents, sum(full_text::INT) AS with_full_text,
                       round(100.0 * sum(full_text::INT) / count(publication_number), 2) AS full_text_pct
                       FROM cis_direction_doc GROUP BY 1, 2, 3 ORDER BY kind, label, documents DESC""",
               out / 'csv' / 'cis_directions_by_country.csv')


# ---- statistics ------------------------------------------------------------------------------
def family_stats(con, out, log):
    with Step(log, 'families'):
        con.execute("""CREATE OR REPLACE TABLE family_country AS SELECT family_id, country, count(*) AS publications, bool_or(full_text) AS has_full_text
                       FROM d WHERE family_id <> '' GROUP BY 1, 2""")
        con.execute("""CREATE OR REPLACE TABLE family AS SELECT f.*, c.countries FROM (
                           SELECT family_id, count(*) AS publications, min(pub_year) AS first_year, max(pub_year) AS last_year,
                                  bool_or(full_text) AS has_full_text FROM d WHERE family_id <> '' GROUP BY 1) f
                       JOIN (SELECT family_id, count(*) AS countries FROM family_country GROUP BY 1) c USING (family_id)""")


def country_stats(con, out, log):
    """Documents and coverage per country; the family counts come from a de-duplicated table built in the same step."""
    with Step(log, 'country_stats'):
        con.execute(f"""CREATE OR REPLACE TABLE country_stats AS
            SELECT a.*, coalesce(fl.families, 0) AS families FROM (SELECT country, {AGG} FROM d GROUP BY 1) a
            LEFT JOIN (SELECT country, count(*) AS families FROM (SELECT DISTINCT country, family_id FROM d WHERE family_id <> '') GROUP BY 1) fl USING (country)""")
        export(con, f"SELECT country, {COUNTS}, {PCT}, first_year, last_year FROM country_stats ORDER BY documents DESC",
               out / 'csv' / 'documents_by_country.csv')


def family_exports(con, out, log):
    """Family tables per country; needs ``country_stats`` as well, so it runs after both were built."""
    with Step(log, 'family tables'):
        con.execute("""CREATE OR REPLACE TABLE families_by_country AS
            SELECT fc.country, count(*) AS families, sum(fc.publications) AS documents_in_families,
                   sum((f.countries >= 2)::INT) AS families_with_foreign_members,
                   sum((f.countries >= 2)::INT * fc.publications) AS documents_in_multicountry_families,
                   sum(fc.has_full_text::INT) AS families_with_full_text, max(f.publications) AS largest_family
            FROM family_country fc JOIN family f USING (family_id) GROUP BY 1""")
        export(con, """SELECT c.country, c.documents, c.families, c.documents - c.families AS without_family,
                       b.families_with_foreign_members, round(100.0 * b.families_with_foreign_members / b.families, 2) AS families_with_foreign_members_pct,
                       b.documents_in_multicountry_families, b.families_with_full_text, b.largest_family
                       FROM families_by_country b JOIN country_stats c USING (country) ORDER BY c.documents DESC""",
               out / 'csv' / 'families_by_country.csv')
        export(con, """SELECT * FROM (SELECT CASE WHEN publications <= 10 THEN CAST(publications AS VARCHAR) WHEN publications <= 20 THEN '11-20'
                       WHEN publications <= 50 THEN '21-50' WHEN publications <= 100 THEN '51-100' ELSE '>100' END AS publications,
                       count(*) AS families FROM family GROUP BY 1) ORDER BY try_cast(publications AS INTEGER), publications""",
               out / 'csv' / 'family_size_distribution.csv')
        export(con, "SELECT countries, count(*) AS families FROM family GROUP BY 1 ORDER BY 1", out / 'csv' / 'family_country_count_distribution.csv')
        export(con, """SELECT family_id, publications, countries, first_year, last_year, has_full_text FROM family
                       ORDER BY publications DESC, family_id LIMIT 100""", out / 'csv' / 'largest_families.csv')


def coverage_cube(con, out, log):
    """Documents and full-text coverage by country, publication year and kind, with every roll-up in one scan."""
    with Step(log, 'coverage_cube'):
        con.execute("""CREATE OR REPLACE TABLE coverage_cube AS
            SELECT country, pub_year, kind,
                   CASE WHEN GROUPING(country) = 1 AND GROUPING(pub_year) = 1 AND GROUPING(kind) = 1 THEN 'all'
                        WHEN GROUPING(country) = 0 AND GROUPING(pub_year) = 0 AND GROUPING(kind) = 0 THEN 'country-year-kind'
                        WHEN GROUPING(country) = 0 AND GROUPING(pub_year) = 0 THEN 'country-year'
                        WHEN GROUPING(country) = 0 AND GROUPING(kind) = 0 THEN 'country-kind'
                        WHEN GROUPING(pub_year) = 0 AND GROUPING(kind) = 0 THEN 'year-kind'
                        WHEN GROUPING(country) = 0 THEN 'country' WHEN GROUPING(pub_year) = 0 THEN 'year' ELSE 'kind' END AS level,
                   count(*) AS documents, sum(has_title::INT) AS with_title, sum(has_abstract::INT) AS with_abstract,
                   sum(has_claims::INT) AS with_claims, sum(has_description::INT) AS with_description,
                   sum(full_text::INT) AS with_full_text, sum((has_claims AND NOT has_description)::INT) AS claims_without_description,
                   sum((has_description AND NOT has_claims)::INT) AS description_without_claims,
                   sum((en_claims AND en_description)::INT) AS with_english_full_text,
                   sum((nonblank_claims AND NOT has_claims)::INT) AS whitespace_only_claims,
                   sum((nonblank_description AND NOT has_description)::INT) AS whitespace_only_description
            FROM d GROUP BY GROUPING SETS ((country, pub_year, kind), (country, pub_year), (country, kind), (country),
                                           (pub_year, kind), (pub_year), (kind), ())""")
        # a dimension that is rolled up reads "(all)"; one that is present but unknown reads "(unknown)"
        shown = """CASE WHEN level LIKE 'country%' THEN coalesce(country, '(unknown)') ELSE '(all)' END AS country,
                   CASE WHEN level LIKE '%year%' THEN coalesce(CAST(pub_year AS VARCHAR), '(unknown)') ELSE '(all)' END AS pub_year,
                   CASE WHEN level LIKE '%kind%' THEN coalesce(kind, '(unknown)') ELSE '(all)' END AS kind,
                   documents, with_title, with_abstract, with_claims, with_description, with_full_text,
                   claims_without_description, description_without_claims, with_english_full_text,
                   whitespace_only_claims, whitespace_only_description,
                   round(100.0 * with_title / documents, 2) AS title_pct, round(100.0 * with_abstract / documents, 2) AS abstract_pct,
                   round(100.0 * with_claims / documents, 2) AS claims_pct, round(100.0 * with_description / documents, 2) AS description_pct,
                   round(100.0 * with_full_text / documents, 2) AS full_text_pct,
                   round(100.0 * with_english_full_text / documents, 2) AS english_full_text_pct"""
        export(con, f"SELECT level, {shown} FROM coverage_cube ORDER BY level, country, pub_year, kind", out / 'csv' / 'coverage_cube.csv')
        for name, level in (('coverage_by_country_year', 'country-year'), ('coverage_by_year', 'year'), ('coverage_by_kind', 'kind'),
                            ('coverage_country_year_kind', 'country-year-kind')):
            export(con, f"SELECT {shown} FROM coverage_cube WHERE level = '{level}' ORDER BY country, pub_year, kind",
                   out / 'csv' / f'{name}.csv')


def text_profile(con, out, log):
    """How complete and how original the texts are: entries, languages, characters and truncation per text field."""
    with Step(log, 'text_profile'):
        con.execute("""CREATE OR REPLACE TABLE text_profile AS
            SELECT country, count(*) AS documents,
                   sum(nonblank_title::INT) AS title_nonblank, sum(has_title::INT) AS title_effective, sum(en_title::INT) AS title_english,
                   sum(title_chars) AS title_characters, sum(title_chars_en) AS title_characters_english,
                   sum((title_entries > 1)::INT) AS title_several_entries, sum((len(title_langs) > 1)::INT) AS title_several_languages,
                   sum(title_truncated::INT) AS title_truncated,
                   sum(nonblank_abstract::INT) AS abstract_nonblank, sum(has_abstract::INT) AS abstract_effective, sum(en_abstract::INT) AS abstract_english,
                   sum(abstract_chars) AS abstract_characters, sum(abstract_chars_en) AS abstract_characters_english,
                   sum((abstract_entries > 1)::INT) AS abstract_several_entries, sum((len(abstract_langs) > 1)::INT) AS abstract_several_languages,
                   sum(abstract_truncated::INT) AS abstract_truncated,
                   sum(nonblank_claims::INT) AS claims_nonblank, sum(has_claims::INT) AS claims_effective, sum(en_claims::INT) AS claims_english,
                   sum(claims_chars) AS claims_characters, sum(claims_chars_en) AS claims_characters_english,
                   sum((len(claims_langs) > 1)::INT) AS claims_several_languages, sum(claims_truncated::INT) AS claims_truncated,
                   sum(nonblank_description::INT) AS description_nonblank, sum(has_description::INT) AS description_effective,
                   sum(en_description::INT) AS description_english,
                   sum(description_chars) AS description_characters, sum(description_chars_en) AS description_characters_english,
                   sum((len(description_langs) > 1)::INT) AS description_several_languages, sum(description_truncated::INT) AS description_truncated
            FROM d GROUP BY 1 ORDER BY documents DESC""")
        export(con, 'SELECT * FROM text_profile', out / 'csv' / 'text_profile_by_country.csv')
        export(con, """SELECT country, unnest(description_langs) AS language, count(*) AS documents
                       FROM d WHERE has_description GROUP BY 1, 2 ORDER BY 1, documents DESC""",
               out / 'csv' / 'description_languages_by_country.csv')
        export(con, """SELECT list_sort(description_langs) AS languages, count(*) AS documents, round(avg(description_chars), 0) AS average_characters,
                       min(description_chars) AS min_characters, max(description_chars) AS max_characters
                       FROM d WHERE has_description GROUP BY 1 ORDER BY documents DESC""", out / 'csv' / 'description_language_sets.csv')
        export(con, """SELECT country, kind,
                       CASE WHEN description_chars < 1000 THEN '< 1k' WHEN description_chars < 5000 THEN '1k-5k' WHEN description_chars < 20000 THEN '5k-20k'
                            WHEN description_chars < 50000 THEN '20k-50k' WHEN description_chars < 100000 THEN '50k-100k' ELSE '>= 100k' END AS description_characters,
                       count(*) AS documents FROM d WHERE has_description GROUP BY 1, 2, 3 ORDER BY 1, 2, min(description_chars)""",
               out / 'csv' / 'description_length_by_country_kind.csv')


def field_stats(con, out, log):
    with Step(log, 'field_stats'):
        con.execute("""CREATE OR REPLACE TABLE field_doc_assignee AS
            SELECT fd.*, a.assignee FROM field_doc fd JOIN (
                SELECT publication_number, unnest(assignees) AS assignee FROM docs
                UNION ALL SELECT publication_number, '(no assignee)' FROM docs WHERE len(assignees) = 0) a USING (publication_number)""")
        for name, keys in (('field_by_country', ('country',)), ('field_by_year', ('pub_year',)),
                           ('field_by_country_year', ('country', 'pub_year', 'kind')),
                           ('field_by_applicant_country', ('applicant_country',))):
            columns = ', '.join(keys)
            con.execute(f"""CREATE OR REPLACE TABLE {name} AS
                           SELECT a.*, coalesce(fl.families, 0) AS families FROM (
                               SELECT field, {columns}, {AGG}, {TIERS}, {GENERATION}
                               FROM field_doc GROUP BY field, {columns}) a
                           LEFT JOIN (SELECT field, {columns}, count(*) AS families FROM ({families('field_doc', *keys)}) GROUP BY ALL) fl USING (field, {columns})""")
            export(con, f"SELECT field, {columns}, {COUNTS}, {', '.join(TIER_COLUMNS)}, {PCT}, {', '.join(GENERATION_COLUMNS)}, "
                        f"first_year, last_year FROM {name} ORDER BY field, documents DESC, {', '.join(keys)}", out / 'csv' / f'{name}.csv')
        con.execute(f"""CREATE OR REPLACE TABLE field_by_applicant AS
                        SELECT a.*, coalesce(fl.families, 0) AS families FROM (
                            SELECT field, assignee, {AGG}, {TIERS}, {GENERATION} FROM field_doc_assignee GROUP BY field, assignee) a
                        LEFT JOIN (SELECT field, assignee, count(*) AS families FROM ({families('field_doc_assignee', 'assignee')}) GROUP BY ALL) fl
                        USING (field, assignee)""")
        export(con, f"SELECT field, assignee, {COUNTS}, {', '.join(TIER_COLUMNS)}, round(100.0 * with_full_text / documents, 2) AS full_text_pct, "
                    "first_year, last_year FROM field_by_applicant WHERE documents >= 5 ORDER BY field, documents DESC, assignee",
               out / 'csv' / 'field_by_applicant.csv')


def missing_fulltext(con, out, log):
    """Candidates from the list offices whose claims or description are missing, with the codes that matched."""
    offices = ', '.join(f"'{office}'" for office in LIST_OFFICES)
    listed = ', '.join(f"'{field}'" for field in LIST_FIELDS)
    with Step(log, 'missing_fulltext'):
        con.execute(f"""CREATE OR REPLACE TABLE list_candidate AS
            SELECT publication_number, list(distinct field ORDER BY field) AS fields, min(tier) AS tier,
                   bool_or(via_new) AS via_new, bool_or(via_legacy) AS via_legacy, bool_or(via_keyword) AS via_keyword
            FROM doc_field WHERE field IN ({listed}) AND publication_number IN (SELECT publication_number FROM d WHERE country IN ({offices}))
            GROUP BY 1""")
        con.execute(f"""CREATE OR REPLACE TABLE list_codes AS SELECT dc.publication_number, list(distinct dc.code ORDER BY dc.code) AS matched_codes
            FROM (SELECT publication_number, unnest(ipc_codes) AS code FROM docs WHERE country_code IN ({offices})
                  UNION ALL SELECT publication_number, unnest(cpc_codes) FROM docs WHERE country_code IN ({offices})
                  UNION ALL SELECT publication_number, unnest(fi_codes) FROM docs WHERE country_code IN ({offices})
                  UNION ALL SELECT publication_number, unnest(fterm_codes) FROM docs WHERE country_code IN ({offices})
                  UNION ALL SELECT publication_number, unnest(uspc_codes) FROM docs WHERE country_code IN ({offices})) dc
            JOIN code_field cf ON cf.code = dc.code GROUP BY 1""")
        export(con, """SELECT f.field, d.country, count(*) AS documents, sum((NOT d.full_text)::INT) AS missing_full_text,
                       sum((NOT d.has_description)::INT) AS missing_description, sum((NOT d.has_claims)::INT) AS missing_claims,
                       sum((NOT d.has_abstract)::INT) AS missing_abstract, sum((NOT d.has_title)::INT) AS missing_title,
                       round(100.0 * (count(*) - sum(d.full_text::INT)) / count(*), 2) AS missing_full_text_pct
                       FROM doc_field f JOIN d USING (publication_number) GROUP BY 1, 2 ORDER BY 1, 3 DESC""",
               out / 'csv' / 'fulltext_gaps_by_country.csv')
        for office in LIST_OFFICES:
            export(con, f"""SELECT d.publication_number, d.kind, d.publication_date, d.pub_year, d.family_id, c.tier,
                        array_to_string(list_slice(d.assignees, 1, 3), '; ') AS assignees,
                        CASE WHEN c.via_new AND c.via_legacy THEN 'new+legacy' WHEN c.via_new THEN 'new' WHEN c.via_legacy THEN 'legacy'
                             WHEN c.via_keyword THEN 'keyword' ELSE 'fterm' END AS code_generation,
                        array_to_string(c.fields, ';') AS fields, array_to_string(coalesce(m.matched_codes, []), ';') AS matched_codes,
                        CASE WHEN NOT d.has_description AND NOT d.has_claims THEN 'description+claims'
                             WHEN NOT d.has_description THEN 'description' ELSE 'claims' END AS missing,
                        d.has_title, d.has_abstract, d.en_abstract, d.title_chars, d.abstract_chars, d.shard, d.row_group, d.row_in_group
                        FROM d JOIN list_candidate c USING (publication_number) LEFT JOIN list_codes m USING (publication_number)
                        WHERE d.country = '{office}' AND NOT d.full_text ORDER BY d.publication_number""",
                   out / 'csv' / f'missing_fulltext_{office}.csv')


def acceptance_reuse(con, root, out, log):
    """What `full-export verify` reuses: the five DuckDB statistics of the acceptance computed from the profile database.
    Timed here, and compared row by row with the figures of the direct scan in ``_meta/acceptance.json``."""
    from . import acceptance as pa
    direct = (common.load_json(root / '_meta' / 'acceptance.json') or {}).get('duckdb') or {}

    counted = ('distinct_publication_numbers', 'distinct_publication_numbers_approx')

    def rows_of(items):  # rows as a set: the distinct publication numbers per office are exact in the profile-based figures
        # and approximate in the direct scan's, and ties in "ORDER BY records" may come out in a different order
        return sorted(json.dumps({key: value for key, value in row.items() if key not in counted}, sort_keys=True) for row in items or [])

    started = time.monotonic()
    from_profile = pa.statistics(con, log=lambda message: None)
    result = dict(wall_seconds=round(time.monotonic() - started, 1), extra_bytes_scanned=0,
                  per_statistic={key: item['seconds'] for key, item in from_profile.items()},
                  direct_seconds={key: (value or {}).get('seconds') for key, value in direct.items()},
                  identical_to_direct_scan={key: bool(direct) and rows_of(item['rows']) == rows_of((direct.get(key) or {}).get('rows'))
                                            for key, item in from_profile.items()})
    exact = {row['country_code']: row['distinct_publication_numbers'] for row in from_profile['by_office']['rows']}
    approximate = [row['distinct_publication_numbers_approx'] for row in (direct.get('by_office') or {}).get('rows') or []]
    result['distinct_count_approximation_max_relative_deviation'] = max(
        (abs(exact.get(row['country_code'], 0) - row['distinct_publication_numbers_approx']) / exact[row['country_code']]
         for row in (direct.get('by_office') or {}).get('rows') or [] if exact.get(row['country_code'])), default=None)
    common.save_json(out / 'acceptance_from_profile.json', result)
    log('acceptance: the five DuckDB statistics from the profile database in {} s; identical to the direct scan: {}'.format(
        result['wall_seconds'], all(result['identical_to_direct_scan'].values())))
    return result


def run(args, only=None):

    from .cli import context, limits
    root, out, data, log = context(args)
    con, settings = common.connect(out / common.DB_NAME, **limits(args))
    log(f'profile database {out / common.DB_NAME}, settings {settings}')
    only = [only] if only else ['rules', 'stats', 'report']
    if 'rules' in only:
        with Measured(out, 'rules', log):
            apply_rules(con, out, log)
            cis_directions(con, out, log)
    if 'stats' in only:
        built = ('doc_field', 'semiconductor_composition', 'cis_direction_code')   # what the statistics and the report read
        if con.execute(f"SELECT count(*) FROM duckdb_tables() WHERE table_name IN {built}").fetchone()[0] < len(built):
            apply_rules(con, out, log)
            cis_directions(con, out, log)
        with Measured(out, 'stats', log):
            family_stats(con, out, log)
            country_stats(con, out, log)
            family_exports(con, out, log)
            coverage_cube(con, out, log)
            text_profile(con, out, log)
            field_stats(con, out, log)
            missing_fulltext(con, out, log)
    if 'report' in only:
        from . import report
        with Measured(out, 'report', log):
            reused = acceptance_reuse(con, root, out, log)
            report.build(con, out, root, data, log, reused)
    con.close()
    return 0
