"""The single pass over the shards.

It reads each shard once and writes ``docs`` into ``profile.duckdb``:

* where the document is: shard file, row group and row inside that group, so that any text can later be fetched
  straight from the Parquet file (``read_row_group`` or ``read_parquet(..., file_row_number=true)``);
* the small bibliographic fields, the distinct classification codes and the harmonised applicants;
* for each of the four text fields: whether an effective text is present (non-whitespace), whether an English text
  is present, the number of entries, the languages, the characters per language, the total and English character
  counts and whether Google truncated the entry -- enough to judge later whether a full text is complete and
  whether it is the original or a translation;
* "is anything present" for every field of the table, which is what the acceptance statistics are made of;
* keyword flags taken from the English title and abstract.

The pass is committed batch by batch; see ``cli.extract``. The rows of a batch and its entry in
``extract_batches`` are written in one transaction, and the entry is only written after the inserted row count
has been checked against the Parquet footers. A run that dies therefore always resumes after the last committed
batch: nothing twice, nothing lost.
"""
KEYWORDS = {  # column suffix -> regular expression, matched case-insensitively in the English title and abstract
    'semiconductor': r'semiconductor|integrated circuits?\b|\bic chips?\b',
    'cis': r'(?:cmos|contact|solid-?state) image sensors?|image sensors?\b',
    'dram': r'\bdram\b|dynamic random-?access memory',
    'nand': r'\bnand\b',
    'finfet': r'fin[- ]?fets?\b|fin field[- ]effect|\bfinned\b',
    'gaa': r'gate-?all-?around|\bgaa\b|nano-?sheets?\b|nano-?wires?\b',
    'packaging': r'through-?silicon vias?\b|\btsvs?\b|wafer-?level packag|\bwlp\b|fan-?out|flip-?chip'
                 r'|2\.5\s?d\b|\b3d ics?\b|chiplets?\b|system-?in-?package|advanced packaging|hybrid bonding'
                 r'|panel-?level packag',
    # image-sensor directions; the acronyms (BSI, DTI, OIS, ISP ...) are only read inside the CIS candidates
    'cis_bsi': r'back-?side[- ]illuminat|\bBSI\b',
    'cis_dti': r'deep[- ]trench isolation|\bDTI\b',
    'cis_bdti': r'back[- ]side deep[- ]trench|back[- ]side DTI|\bBDTI\b',
    'cis_cfa': r'color[- ]filters?',
    'cis_ocf': r'on[- ]chip[- ]color[- ]filter|\bOCF\b',
    'cis_microlens': r'micro-?lens(?:es)?',
    'cis_lightpipe': r'light[- ](?:pipe|guide|tunnel)',
    'cis_fd_shared': r'floating[- ]diffusion[^.;]{0,80}shar|shar\w*[^.;]{0,80}floating[- ]diffusion|shared pixels?|pixel shar',
    'cis_rgb_ir': r'RGB-?IR|RGB[- ]?infrared|\bRGBI\b',
    'cis_spad': r'single[- ]photon avalanche|\bSPADs?\b|single[- ]photon (?:detectors?|diodes?|imagers?|counting)',
    'cis_stacked': r'stacked (?:image |solid[- ]state |CMOS |back[- ]side )?(?:sensors?|imagers?|chips?|wafers?)'
                   r'|3D[- ]stacked|vertically[- ]stacked',
    'cis_hybrid_bonding': r'hybrid bonding|directly bonded|Cu[- ]?Cu bond|oxide[- ]oxide bond'
                          r'|wafer[- ]to[- ]wafer bond|die[- ]to[- ]wafer bond',
    'cis_ois': r'optical image stabili|\bOIS\b',
    'cis_vcm': r'voice[- ]coil|\bVCM\b',
    'cis_isp': r'image signal process|\bISP\b|image processor|image processing (?:unit|circuit|chip)',
    # neighbouring fields and the industry chain
    'sram': r'\bSRAMs?\b|static random[- ]access memory',
    'emerging_memory': r'\bMRAMs?\b|\bRRAMs?\b|\bReRAMs?\b|\bFeRAMs?\b|\bFRAMs?\b|phase[- ]change memory'
                       r'|resistive (?:random[- ]access )?memory|magnetoresistive (?:random[- ]access )?memory'
                       r'|ferroelectric (?:random[- ]access )?memory',
    'power': r'\bIGBTs?\b|insulated[- ]gate (?:bipolar|gate) transistors?|power (?:MOSFETs?|devices?|modules?|semiconductors?)'
             r'|\bSiC\b|\bGaN\b|silicon carbide|gallium nitride|wide[- ]band[- ]?gap',
    'memory_controller': r'memory controllers?|flash controllers?|storage controllers?|\bSSDs?\b|solid[- ]state drives?',
    'equipment': r'lithograph\w* (?:apparatus|equipment|devices?|systems?|machines?)|etching (?:apparatus|equipment|devices?|systems?)'
                 r'|deposition (?:apparatus|equipment|devices?|systems?)|chemical[- ]mechanical planari|\bCMP\b'
                 r'|wafer (?:stage|handler|prober)|probers?|inspect\w* (?:apparatus|equipment|systems?|devices?)'
                 r'|defect inspection|metrology',
    'materials': r'photoresists?|resist compositions?|atomic layer deposition|\bALD\b|chemical vapor deposition|\bCVD\b'
                 r'|sputtering|precursors? (?:for|used (?:in|for)) (?:deposition|CVD|ALD)',
    'eda': r'design automation|\bEDA\b|circuit design (?:tools?|methods?|systems?)|layout (?:tools?|generation)'
           r'|logic synthesis|netlists?',
    'testing': r'wafer (?:tests?|testing|level tests?)|probe (?:cards?|tests?)|burn[- ]in tests?|reliability tests?'
               r'|test structures? (?:for|of) semiconductor',
}
TEXT_FIELDS = [('title_localized', 'title'), ('abstract_localized', 'abstract'),
               ('claims_localized', 'claims'), ('description_localized', 'description')]

MACROS = """
CREATE OR REPLACE MACRO nonblank(col) AS
    coalesce(len(list_filter(col, lambda e: length(coalesce(e.text, '')) > 0)) > 0, false);
CREATE OR REPLACE MACRO effective(col) AS
    coalesce(len(list_filter(col, lambda e: regexp_matches(coalesce(e.text, ''), '[^[:space:]]'))) > 0, false);
CREATE OR REPLACE MACRO english(col) AS
    coalesce(len(list_filter(list_filter(col, lambda e: e.language = 'en'),
                             lambda e: regexp_matches(coalesce(e.text, ''), '[^[:space:]]'))) > 0, false);
CREATE OR REPLACE MACRO chars(col) AS
    CAST(coalesce(list_aggregate(list_transform(col, lambda e: length(coalesce(e.text, ''))), 'sum'), 0) AS BIGINT);
CREATE OR REPLACE MACRO chars_in(col, lang) AS
    CAST(coalesce(list_aggregate(list_transform(list_filter(col, lambda e: coalesce(e.language, '') = lang),
                                          lambda e: length(coalesce(e.text, ''))), 'sum'), 0) AS BIGINT);
CREATE OR REPLACE MACRO langs(col) AS
    coalesce(list_distinct(list_transform(col, lambda e: coalesce(e.language, ''))), []);
CREATE OR REPLACE MACRO chars_by_lang(col) AS
    list_transform(langs(col), lambda lang: chars_in(col, lang));
CREATE OR REPLACE MACRO truncated(col) AS
    coalesce(list_has(list_transform(col, lambda e: coalesce(e.truncated, false)), true), false);
CREATE OR REPLACE MACRO clean_list(col) AS
    coalesce(list_distinct(list_filter(col, lambda c: c IS NOT NULL AND c <> '')), []);
CREATE OR REPLACE MACRO clean_codes(col) AS clean_list(list_transform(col, lambda x: x.code));
"""

TEXT_FLAGS = """  nonblank({col}) AS nonblank_{name}, effective({col}) AS has_{name}, english({col}) AS en_{name},
  chars({col}) AS {name}_chars, chars_in({col}, 'en') AS {name}_chars_en, len({col}) AS {name}_entries,
  langs({col}) AS {name}_langs, chars_by_lang({col}) AS {name}_chars_by_lang, truncated({col}) AS {name}_truncated"""

# %-formatting, not str.format: the regular expressions contain braces
QUERY = """
WITH raw AS (
  SELECT regexp_extract(p.filename, '([^/]+)$', 1) AS shard, l.row_group, l.row_in_group,
         publication_number, application_number, country_code, kind_code, application_kind, family_id,
         publication_date, filing_date, grant_date, priority_date,
""" + ',\n'.join(TEXT_FLAGS.format(col=col, name=name) for col, name in TEXT_FIELDS) + """,
         coalesce(english(title_localized) OR english(abstract_localized), false) AS has_english_any,
         coalesce(description_localized[1].language, '') AS description_first_lang,
         clean_codes(ipc) AS ipc_codes, clean_codes(cpc) AS cpc_codes,
         clean_list(list_transform(list_filter(cpc, lambda x: x.inventive), lambda x: x.code)) AS cpc_inventive,
         clean_codes(uspc) AS uspc_codes, clean_codes(fi) AS fi_codes, clean_codes(fterm) AS fterm_codes,
         clean_list(list_transform(assignee_harmonized, lambda x: x.name)) AS assignees,
         list_transform(assignee_harmonized, lambda x: coalesce(x.country_code, ''))[1] AS assignee_country,
         array_to_string(list_transform(list_filter(list_concat(title_localized, abstract_localized),
                                                    lambda e: e.language = 'en'),
                                        lambda e: coalesce(e.text, '')), ' ') AS keyword_text,
%(presence)s
  FROM read_parquet(%(source)s, filename=true, file_row_number=true) AS p
  LEFT JOIN locator_batch l ON l.filename = p.filename AND l.file_row_number = p.file_row_number
)
SELECT * EXCLUDE (keyword_text),
""" + ',\n'.join(f"       coalesce(regexp_matches(keyword_text, '(?i){pattern}'), false) AS kw_{name}"
                for name, pattern in KEYWORDS.items()) + """
FROM raw
"""


# (file, row number in the file) -> (row group, row in the group), from the footers' row counts. Built on the two
# narrow pseudo-columns alone: an inequality join on the wide projection would have to buffer all the text.
LOCATOR = """
CREATE OR REPLACE TABLE locator_batch AS
SELECT p.filename, CAST(p.file_row_number AS INTEGER) AS file_row_number, CAST(rg.row_group AS INTEGER) AS row_group,
       CAST(p.file_row_number - rg.first_row AS INTEGER) AS row_in_group
FROM read_parquet(%(source)s, filename=true, file_row_number=true) AS p
ASOF JOIN row_groups rg ON p.filename = rg.filename AND p.file_row_number >= rg.first_row
"""


def install_macros(con):
    """The text-flag macros live in the database catalog."""
    for statement in MACROS.strip().split(';'):
        if statement.strip():
            con.execute(statement)


def presence(fields):
    """One "is anything present" flag per schema field (repeated: the list is not empty; scalar: not NULL), which is
    the acceptance's definition, and for the scalar fields also a "is blank" flag (NULL, '' or 0)."""
    parts = []
    for field in fields:
        name = field['name']
        if field.get('mode') == 'REPEATED':
            parts.append(f'len({name}) > 0 AS {name}_present')
            continue
        parts.append(f'{name} IS NOT NULL AS {name}_present')
        empty = f'{name} = 0' if field['type'] in ('INTEGER', 'FLOAT', 'FLOAT64', 'BOOLEAN') else f"{name} = ''"
        parts.append(f'({name} IS NULL OR {empty}) AS {name}_blank')
    return ',\n'.join(parts)


def sql_source(files):
    return '[' + ', '.join("'" + str(path).replace("'", "''") + "'" for path in files) + ']'


def row_groups(files):
    """(file, row group, first row index in the file, rows) from the footers: maps DuckDB's file_row_number to a group."""
    import pyarrow.parquet as pq
    groups = []
    for path in files:
        with pq.ParquetFile(path) as parquet:
            first = 0
            for index in range(parquet.metadata.num_row_groups):
                rows = parquet.metadata.row_group(index).num_rows
                groups.append((str(path), index, first, rows))
                first += rows
    return groups
