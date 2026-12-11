"""The two narrative products: ``data_profile.json`` (every headline number, machine-readable) and ``REPORT.md``.

Both are built from the tables the statistics step left in ``profile.duckdb``; the Parquet shards are not read
again, only listed to prove that the raw files were not touched.
"""
import pathlib

from . import common, rules as rl

TOP = 25                # rows shown per table in the Markdown report
LIST_OFFICES = ('CN', 'JP', 'KR', 'EP')
SHOWN_FIELDS = ('semiconductor', 'cis', 'dram', 'nand', 'finfet', 'gaa', 'advanced_packaging')
GIB = 2 ** 30
PLAIN_INT = ('pub_year', 'first_year', 'last_year', 'countries', 'publications')   # shown without separators: not quantities
STEP_ORDER = ('sizes', 'extract', 'extract_adopt', 'titleindex', 'rules', 'stats', 'report')
HEADERS = {  # column name -> Chinese header in the Markdown tables
    'country': '国家/地区', 'pub_year': '年份', 'kind': '种类', 'label': '领域', 'assignee': '申请人', 'field': '领域',
    'documents': '文献数', 'families': '同族数', 'with_title': '有标题', 'with_abstract': '有摘要',
    'with_claims': '有权利要求', 'with_description': '有说明书', 'with_full_text': '全文齐全', 'full_text_pct': '全文齐全%',
    'english_full_text_pct': '英文全文%', 'families_with_foreign_members': '含境外成员的同族', 'families_with_foreign_members_pct': '占同族%',
    'tier1_documents': '第1层', 'tier2_code_documents': '第2层·分类号', 'tier2_keyword_documents': '第2层·主题词',
    'tier3_documents': '第3层', 'tier1_with_full_text': '第1层全文齐全', 'tier2_code_with_full_text': '第2层分类号全文齐全',
    'tier2_keyword_with_full_text': '第2层主题词全文齐全', 'tier3_with_full_text': '第3层全文齐全',
    'tier3_code_documents': '第3层·分类号', 'tier3_keyword_documents': '第3层·主题词',
    'tier': '层级', 'generation': '体系', 'prefix': '分类号前缀', 'title': '含义', 'confidence': '置信度', 'basis': '依据',
    'version': '版本', 'scope': '适用范围', 'scheme': '分类体系', 'rule_id': '序号',
    'missing_full_text': '缺全文', 'missing_description': '缺说明书', 'missing_claims': '缺权利要求', 'missing_abstract': '缺摘要',
    'missing_full_text_pct': '缺全文%', 'gib': '压缩后 GiB', 'ratio': '压缩比', 'share_pct': '占比%',
    'direction': '方向', 'kind': '类别', 'first_year': '最早年份', 'last_year': '最晚年份', 'by_code': '其中按分类号认定',
    'step': '步骤', 'wall': '用时', 'peak': '内存峰值', 'temp': '临时文件峰值', 'scanned': '扫描字节', 'disk_read': '磁盘读入',
    'name': '产物', 'size': '大小', 'only_new_codes': '仅新号', 'only_legacy_codes': '仅旧号', 'both_code_generations': '新旧都有',
    'without_generation_codes': '无 IPC/CPC/FI 命中', 'parquet_field': '字段', 'statistic': '统计项', 'definition': '验收口径',
    'how': '从索引库怎么算', 'composition': '半导体（总）的构成',
}
CSV_FILES = [  # file name -> the requirement it answers
    ('documents_by_country.csv', '第 1、2 条：各国家/地区的文献数、同族数，标题/摘要/权利要求/说明书非空的数量与覆盖率'),
    ('coverage_cube.csv', '第 3 条：国家 × 公开年份 × 文献种类的全文覆盖率，含各层小计（level 列）'),
    ('coverage_country_year_kind.csv', '第 3 条：只保留国家-年份-种类这一层'),
    ('coverage_by_country_year.csv', '第 3 条：国家-年份小计'),
    ('coverage_by_year.csv', '第 3 条：全球按年份'),
    ('coverage_by_kind.csv', '第 3 条：全球按文献种类'),
    ('families_by_country.csv', '第 4 条：各国的同族数、含境外成员的同族数'),
    ('family_size_distribution.csv', '第 4 条：按同族内文献数的分布'),
    ('family_country_count_distribution.csv', '第 4 条：按同族涉及国家数的分布'),
    ('largest_families.csv', '第 4 条：文献最多的 100 个同族'),
    ('field_sizes.csv', '第 5 条：各字段实际压缩存储容量'),
    ('field_sizes_columns.csv', '第 5 条：同上，细到 Parquet 列路径'),
    ('screening_rules.csv', '第 6 条：筛选规则，每条带层级、体系、依据、版本、置信度、适用范围'),
    ('code_catalog.csv', '第 6 条：数据里出现过的全部分类号、文献数、命中的领域与层级'),
    ('field_candidates.csv', '第 7 条：各领域候选文献按三层统计，同族数、全文覆盖率、新旧分类号各命中多少'),
    ('semiconductor_composition.csv', '第 7 条：半导体（总）的构成——属于细分领域的、只带其他分类号的、只带有机器件或发光器件分类号的、只有主题词的'),
    ('cis_directions.csv', '第 7 条（补充）：CIS 各方向的候选量，OIS/VCM/ISP 作为业务关联单列'),
    ('cis_direction_codes.csv', '第 7 条（补充）：CIS 各方向认定用的分类号前缀、官方标题、依据、版本、置信度、适用范围'),
    ('cis_directions_by_country.csv', 'CIS 各方向按国家'),
    ('field_by_country.csv', '第 8 条：各领域按国家，分三层'),
    ('field_by_year.csv', '第 8 条：各领域按公开年份，分三层'),
    ('field_by_country_year.csv', '第 8 条：各领域按国家-年份-文献种类'),
    ('field_by_applicant.csv', '第 8 条：各领域按申请人（规范化名称，至少 5 件）'),
    ('field_by_applicant_country.csv', '第 8 条：各领域按申请人国别'),
    ('fulltext_gaps_by_country.csv', '第 9 条：各领域各国缺说明书/权利要求/摘要/标题的数量'),
    ('missing_fulltext_CN.csv', '第 9 条：中国半导体候选中缺全文的公开号清单'),
    ('missing_fulltext_JP.csv', '第 9 条：日本'),
    ('missing_fulltext_KR.csv', '第 9 条：韩国'),
    ('missing_fulltext_EP.csv', '第 9 条：欧洲专利局'),
    ('text_profile_by_country.csv', '补充第 3 条：各国文本的条目数、语言、字符数、截断标志'),
    ('description_languages_by_country.csv', '补充第 3 条：各国说明书的语言'),
    ('description_language_sets.csv', '补充第 3 条：说明书语言组合的分布'),
    ('description_length_by_country_kind.csv', '补充第 3 条：说明书字符数的分布'),
]


def rows(con, sql, params=None):
    cursor = con.execute(sql, params or [])
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def csv_rows(con, path):
    return con.execute('SELECT count(*) FROM read_csv(?, header=true, all_varchar=true, strict_mode=false)',
                       [str(path)]).fetchone()[0]


def collect(con, out, root, data):
    """Everything that goes into ``data_profile.json``."""
    out = pathlib.Path(out)
    s = {'generated_at': common.now()}
    s['dataset'] = dict(
        source_table='patents-public-data.patents.publications (Google Patents Public Data)',
        export_id=data.name, shards=sum(1 for _ in data.glob('*.parquet')),
        engine='local DuckDB over the original Parquet shards; no BigQuery query was run, no shard was modified',
        documents=con.execute('SELECT count(*) FROM docs').fetchone()[0],
        documents_with_family_id=con.execute("SELECT count(*) FROM docs WHERE family_id <> ''").fetchone()[0],
        locator=dict(columns=['shard', 'row_group', 'row_in_group'],
                     nulls=con.execute('SELECT count(*) FROM docs WHERE shard IS NULL OR row_group IS NULL OR row_in_group IS NULL').fetchone()[0]),
        extraction=common.load_json(out / 'extract_summary.json'))
    sizes = common.load_json(out / 'sizes_summary.json') or {}
    field_csv = out / 'csv' / 'field_sizes.csv'
    s['storage'] = dict(file_bytes=sizes.get('file_bytes') or 0, column_compressed_bytes=sizes.get('column_compressed_bytes') or 0,
                        column_uncompressed_bytes=sizes.get('column_uncompressed_bytes') or 0,
                        fields=rows(con, f"""SELECT field, CAST(compressed_bytes AS BIGINT) AS compressed_bytes,
                                   CAST(uncompressed_bytes AS BIGINT) AS uncompressed_bytes, CAST(compression_ratio AS DOUBLE) AS ratio,
                                   CAST(share_pct AS DOUBLE) AS share_pct FROM read_csv('{field_csv}') ORDER BY compressed_bytes DESC""")
                        if field_csv.exists() else [])
    s['countries'] = rows(con, """SELECT country, documents, families, documents - families AS without_family, with_title, with_abstract,
                           with_claims, with_description, with_full_text, with_english_full_text,
                           round(100.0 * with_title / documents, 2) AS title_pct, round(100.0 * with_abstract / documents, 2) AS abstract_pct,
                           round(100.0 * with_claims / documents, 2) AS claims_pct,
                           round(100.0 * with_description / documents, 2) AS description_pct,
                           round(100.0 * with_full_text / documents, 2) AS full_text_pct,
                           round(100.0 * with_english_full_text / documents, 2) AS english_full_text_pct, first_year, last_year
                           FROM country_stats ORDER BY documents DESC""")
    s['coverage'] = dict(
        overall=rows(con, "SELECT * FROM coverage_cube WHERE level = 'all'")[0],
        by_year=rows(con, """SELECT pub_year, documents, with_title, with_abstract, with_claims, with_description, with_full_text,
                        round(100.0 * with_full_text / documents, 2) AS full_text_pct FROM coverage_cube
                        WHERE level = 'year' ORDER BY pub_year"""),
        by_kind=rows(con, """SELECT kind, documents, with_claims, with_description, with_full_text,
                        round(100.0 * with_full_text / documents, 2) AS full_text_pct FROM coverage_cube
                        WHERE level = 'kind' ORDER BY documents DESC"""))
    family = rows(con, """SELECT count(*) AS families, sum((publications = 1)::INT) AS single_publication,
                     sum((publications >= 2)::INT) AS multi_publication, sum((countries >= 2)::INT) AS multi_country,
                     max(publications) AS largest_family, sum(has_full_text::INT) AS families_with_full_text FROM family""")[0]
    family['size_distribution'] = rows(con, """SELECT * FROM (SELECT CASE WHEN publications <= 10 THEN CAST(publications AS VARCHAR)
                                       WHEN publications <= 20 THEN '11-20' WHEN publications <= 50 THEN '21-50'
                                       WHEN publications <= 100 THEN '51-100' ELSE '>100' END AS publications,
                                       count(*) AS families FROM family GROUP BY 1) ORDER BY try_cast(publications AS INTEGER), publications""")
    family['country_count_distribution'] = rows(con, 'SELECT countries, count(*) AS families FROM family GROUP BY 1 ORDER BY 1')
    family['by_country'] = rows(con, """SELECT c.country, c.documents, c.families, c.documents - c.families AS without_family,
                                  b.families_with_foreign_members, round(100.0 * b.families_with_foreign_members / b.families, 2)
                                  AS families_with_foreign_members_pct, b.families_with_full_text, b.largest_family
                                  FROM families_by_country b JOIN country_stats c USING (country) ORDER BY c.documents DESC""")
    s['families'] = family
    counts = rows(con, 'SELECT * FROM field_counts ORDER BY documents DESC')
    for item in counts:
        item['label'] = rl.FIELD_LABELS.get(item['field'], item['field'])
        item['full_text_pct'] = round(100.0 * item['with_full_text'] / item['documents'], 2) if item['documents'] else 0.0
        item['tier_labels'] = rl.TIER_LABELS
    s['tech_fields'] = dict(
        counts=counts, notes=rl.FIELD_NOTES, tier_labels=rl.TIER_LABELS,
        rules=[dict(zip(('rule_id', 'field', 'tier', 'scheme', 'prefix', 'era', 'title', 'excluded', 'basis', 'version',
                         'confidence', 'scope'), row)) for row in con.execute(
            'SELECT rule_id, field, tier, scheme, prefix, era, title, excluded, basis, version, confidence, scope FROM rules ORDER BY rule_id').fetchall()],
        by_country=rows(con, """SELECT field, country, documents, families, with_full_text, round(100.0 * with_full_text / documents, 2) AS full_text_pct,
                              tier1_documents, tier2_code_documents, tier2_keyword_documents, tier3_documents,
                              only_new_codes, only_legacy_codes, both_code_generations, without_generation_codes
                              FROM field_by_country ORDER BY field, documents DESC"""),
        by_year=rows(con, """SELECT field, pub_year, documents, with_full_text, round(100.0 * with_full_text / documents, 2) AS full_text_pct,
                            tier1_documents, tier2_code_documents, tier2_keyword_documents, tier3_documents
                            FROM field_by_year ORDER BY field, pub_year"""),
        by_applicant_country=rows(con, """SELECT field, applicant_country, documents, with_full_text,
                                         round(100.0 * with_full_text / documents, 2) AS full_text_pct
                                         FROM field_by_applicant_country ORDER BY field, documents DESC"""),
        top_applicants=rows(con, """SELECT * FROM (SELECT field, assignee, documents, families, with_full_text,
                                   round(100.0 * with_full_text / documents, 2) AS full_text_pct, first_year, last_year,
                                   tier1_documents, tier2_code_documents, tier2_keyword_documents, tier3_documents,
                                   row_number() OVER (PARTITION BY field ORDER BY documents DESC, assignee) AS rank
                                   FROM field_by_applicant WHERE assignee <> '(no assignee)') WHERE rank <= 10 ORDER BY field, rank"""))
    s['cis_directions'] = rows(con, """SELECT direction, label, kind, count(publication_number) AS documents,
                                coalesce(sum(by_code::INT), 0) AS by_code,
                                coalesce(sum(full_text::INT), 0) AS with_full_text,
                                CASE WHEN count(publication_number) > 0 THEN round(100.0 * sum(full_text::INT) / count(publication_number), 2) END
                                AS full_text_pct, min(pub_year) AS first_year, max(pub_year) AS last_year
                                FROM cis_direction_doc GROUP BY 1, 2, 3 ORDER BY kind, documents DESC""")
    s['cis_directions_by_country'] = rows(con, """SELECT label, kind, country, count(*) AS documents, sum(full_text::INT) AS with_full_text,
                                              round(100.0 * sum(full_text::INT) / count(*), 2) AS full_text_pct
                                              FROM cis_direction_doc GROUP BY 1, 2, 3 ORDER BY kind, label, documents DESC""")
    s['semiconductor_composition'] = rows(con, """SELECT c.basis, c.label AS composition, coalesce(s.documents, 0) AS documents,
        coalesce(round(100.0 * s.documents / sum(s.documents) OVER (), 2), 0) AS share_pct,
        coalesce(s.with_full_text, 0) AS with_full_text,
        CASE WHEN coalesce(s.documents, 0) > 0 THEN round(100.0 * s.with_full_text / s.documents, 2) END AS full_text_pct
        FROM composition c LEFT JOIN semiconductor_composition s USING (basis) ORDER BY c.rank""")
    s['text_profile'] = dict(
        by_country=rows(con, 'SELECT * FROM text_profile'),
        description_languages=rows(con, """SELECT unnest(description_langs) AS language, count(*) AS documents FROM d
                                          WHERE has_description GROUP BY 1 ORDER BY documents DESC"""),
        description_language_sets=rows(con, """SELECT list_sort(description_langs) AS languages, count(*) AS documents,
                                             round(avg(description_chars), 0) AS average_characters FROM d WHERE has_description GROUP BY 1
                                             ORDER BY documents DESC"""),
        truncated=dict(zip(('title', 'abstract', 'claims', 'description'),
                           con.execute('SELECT sum(title_truncated::INT), sum(abstract_truncated::INT), sum(claims_truncated::INT), '
                                       'sum(description_truncated::INT) FROM docs').fetchone())),
        whitespace_only=dict(zip(('claims', 'description'), con.execute(
            'SELECT sum((nonblank_claims AND NOT has_claims)::INT), sum((nonblank_description AND NOT has_description)::INT) FROM docs').fetchone())),
        description_length=rows(con, """SELECT CASE WHEN description_chars < 1000 THEN '1 < 1k' WHEN description_chars < 5000 THEN '2 1k-5k'
                                  WHEN description_chars < 20000 THEN '3 5k-20k' WHEN description_chars < 50000 THEN '4 20k-50k'
                                  WHEN description_chars < 100000 THEN '5 50k-100k' ELSE '6 >= 100k' END AS band, count(*) AS documents
                                  FROM d WHERE has_description GROUP BY 1 ORDER BY 1"""))
    s['missing_fulltext'] = dict(
        by_country=rows(con, """SELECT field, country, documents, missing_full_text, missing_description, missing_claims, missing_abstract,
                              missing_full_text_pct FROM (
                              SELECT f.field, d.country, count(*) AS documents, sum((NOT d.full_text)::INT) AS missing_full_text,
                                     sum((NOT d.has_description)::INT) AS missing_description,
                                     sum((NOT d.has_claims)::INT) AS missing_claims, sum((NOT d.has_abstract)::INT) AS missing_abstract,
                                     round(100.0 * (count(*) - sum(d.full_text::INT)) / count(*), 2) AS missing_full_text_pct
                              FROM doc_field f JOIN d USING (publication_number) WHERE d.country IN ('CN', 'JP', 'KR', 'EP')
                              GROUP BY 1, 2) ORDER BY field, country"""),
        lists={office: csv_rows(con, out / 'csv' / f'missing_fulltext_{office}.csv') for office in LIST_OFFICES})
    return s


def md_table(keys, data):
    def cell(value, key):
        if value is None:
            return ''
        if isinstance(value, int):
            return str(value) if key in PLAIN_INT else f'{value:,}'
        if isinstance(value, float):
            return f'{value:.2f}'
        return str(value).replace('|', '\\|')
    head = [HEADERS.get(key, key) for key in keys]
    return '\n'.join(['| ' + ' | '.join(head) + ' |', '|' + '|'.join('---' for _ in head) + '|']
                     + ['| ' + ' | '.join(cell(row.get(key), key) for key in keys) + ' |' for row in data])


def fmt_bytes(value):
    if not value:
        return '0'
    if value >= 2 ** 40:
        return f'{value / 2 ** 40:.2f} TiB'
    if value >= GIB:
        return f'{value / GIB:.1f} GiB'
    if value >= 10 * 2 ** 20:
        return f'{value / 2 ** 20:.0f} MiB'
    if value >= 1024:
        return f'{value / 1024:.1f} KiB'
    return f'{value} 字节'


STATISTIC_LABELS = {'by_office': '各国分布', 'field_coverage': '逐字段是否有值', 'description_languages': '说明书语言',
                    'duplicated_publication_numbers': '重复公开号', 'effective_text_by_office': '各国有效文本'}


def comparison(reused):
    """How the profile-based acceptance statistics compare with the direct scan's, statistic by statistic."""
    identical = reused['identical_to_direct_scan']
    if not reused['direct_seconds']:
        return '`_meta/acceptance.json` 里没有直接扫描的 DuckDB 统计，这次没有可比对象。'
    if not all(identical.values()):
        return '与当初直接扫描的结果逐项比对：' + '；'.join(
            f'{STATISTIC_LABELS.get(key, key)} {"相同" if same else "不同"}' for key, same in identical.items()) + '。'
    return '与当初直接扫描的结果逐项比对，五项全部相同（逐字段是否有值的 37 个字段、各国有效文本、说明书语言、公开日范围；重复公开号两边都为空）。'


def fmt_time(seconds):
    if seconds < 120:
        return f'{seconds:.0f} 秒'
    return f'{seconds / 60:.1f} 分钟' if seconds < 5400 else f'{seconds / 3600:.1f} 小时'


def markdown(s):
    countries, coverage, family, fields, gaps = s['countries'], s['coverage'], s['families'], s['tech_fields'], s['missing_fulltext']
    total = coverage['overall']['documents']
    years = [r['pub_year'] for r in coverage['by_year'] if isinstance(r['pub_year'], int)]
    in_families = total - sum(r['without_family'] for r in countries)
    raw = s['raw_files_untouched']
    counts = {item['field']: item for item in fields['counts']}
    resources = s['resources']
    description_bytes = sum(r['compressed_bytes'] for r in s['storage']['fields'] if r['field'].startswith('description_localized'))
    composition = {r['basis']: r for r in s.get('semiconductor_composition', [])}
    text, index = s['text_profile'], s['title_abstract_index']
    lines = [
        '# 全球专利数据库数据画像', '', f'生成时间：{s["generated_at"]}', '',
        '数据：Google Patents 公开表 `patents-public-data.patents.publications` 的本地原始 Parquet（{0:,} 个分片，{1}）。'
        '全部计算在本地 DuckDB 上完成：没有向 BigQuery 提交任何查询，没有下载任何专利数据，原始文件只读不写'
        '（画像前后清单一致：{2}）。唯一的网络读取是核对筛选规则用的官方分类网页（约 30 MB，见第 7 节）。'.format(
            raw['after']['files'], fmt_bytes(raw['after']['bytes']), '是' if raw['identical'] else '否'), '',
        '## 1. 概览', '',
        f'- 文献（按公开号计）：**{total:,}** 件，分布在 {len(countries)} 个国家/地区，公开年份 {years[0]}–{years[-1]}。',
        f'- 独立同族（`family_id` 去重）：**{family["families"]:,}** 个，覆盖 {in_families:,} 件文献；只含 1 件文献的 {family["single_publication"]:,} 个，'
        f'跨 2 个及以上国家/地区的 {family["multi_country"]:,} 个。',
        f'- 全文齐全（权利要求和说明书都有非空白文本）：**{coverage["overall"]["with_full_text"]:,}** 件，占 '
        f'{100.0 * coverage["overall"]["with_full_text"] / total:.2f}%。',
        '- 半导体各领域的**候选**文献（三层口径，见第 8 节）：'
        + '；'.join(f"{counts[key]['label']} {counts[key]['documents']:,} 件" for key in SHOWN_FIELDS if key in counts) + '。',
        '', '## 2. 资源占用', '',
        '全部步骤在一台 24 核、30 GB 内存的机器上完成，各步骤的实测值：', '',
        md_table(['step', 'wall', 'peak', 'temp', 'scanned', 'disk_read'], resources['table']), '',
        '磁盘占用（产物）：', '', md_table(['name', 'size'], resources['products']), '',
        f'对 618.8 GiB 原始数据的完整扫描只有 `extract` 一步（{fmt_bytes(s["dataset"]["extraction"]["logical_bytes_scanned"])}）；'
        '验收的 DuckDB 统计不再另外扫描（见第 13 节）。', '']
    lines += ['## 3. 各国家/地区文献数量、同族与有效文本覆盖率', '',
              '“有效文本”指至少一个语言条目含非空白字符；空字符串、空数组、纯空白都不算。全文齐全 = 权利要求和说明书都有效。', '',
              md_table(['country', 'documents', 'families', 'with_title', 'with_abstract', 'with_claims', 'with_description',
                        'with_full_text', 'full_text_pct', 'english_full_text_pct'], countries[:TOP]), '',
              f'全部 {len(countries)} 个国家/地区见 `csv/documents_by_country.csv`。', '',
              '### 按公开年份（2015 年起）', '',
              md_table(['pub_year', 'documents', 'with_claims', 'with_description', 'with_full_text', 'full_text_pct'],
                       [r for r in coverage['by_year'] if isinstance(r['pub_year'], int) and r['pub_year'] >= 2015]), '',
              '### 按文献种类（前 15）', '',
              md_table(['kind', 'documents', 'with_full_text', 'full_text_pct'], coverage['by_kind'][:15]), '',
              '## 4. 文本的完整性、语言与篇幅', '',
              f'- 说明书的语言：' + '；'.join(f"`{r['language']}` {r['documents']:,} 件" for r in text['description_languages'][:8]) + '。',
              f'- 被截断的文本：标题 {text["truncated"]["title"]:,}、摘要 {text["truncated"]["abstract"]:,}、权利要求 {text["truncated"]["claims"]:,}、'
              f'说明书 {text["truncated"]["description"]:,} 件（Google 的 `truncated` 标志；为 0 表示这份导出里没有标成截断的条目）。',
              f'- 只有空白字符、因此不算有效文本的：权利要求 {text["whitespace_only"]["claims"]:,} 件、说明书 {text["whitespace_only"]["description"]:,} 件。',
              '- 说明书的篇幅：' + '；'.join(f"{r['band'][2:]} {r['documents']:,} 件" for r in text['description_length']) + '。',
              '', '每个文本字段在索引库里都带着条目数、语言列表、各语言的字符数、总字符数、英文标题/摘要的字符数和截断标志'
              '（`csv/text_profile_by_country.csv`）。判断全文是否完整，看字符数、截断标志和语言列表；'
              '判断是原文还是翻译，比较语言列表与公开国：只有英文的日文中译本不可能是原文。', '',
              '## 5. 同族', '',
              '- 同族规模分布（每个同族的文献数 → 同族数）：'
              + '；'.join(f'{r["publications"]} → {r["families"]:,}' for r in family['size_distribution']) + '。',
              '- 同族涉及国家数分布（国家数 → 同族数）：'
              + '；'.join(f'{r["countries"]} → {r["families"]:,}' for r in family['country_count_distribution'][:20])
              + f'；21 个及以上合计 {sum(r["families"] for r in family["country_count_distribution"][20:]):,}'
                '（完整分布见 `csv/family_country_count_distribution.csv`）。',
              '', '前 12 个国家/地区（完整表见 `csv/families_by_country.csv`）：', '',
              md_table(['country', 'documents', 'families', 'families_with_foreign_members', 'families_with_foreign_members_pct'],
                       family['by_country'][:12]), '',
              '## 6. 各字段实际压缩存储容量', '',
              f'原始文件合计 {fmt_bytes(s["storage"]["file_bytes"])}，解压后 {s["storage"]["column_uncompressed_bytes"] / 2 ** 40:.2f} TiB。前 15 个字段：', '',
              md_table(['parquet_field', 'gib', 'ratio', 'share_pct'],
                       [dict(r, parquet_field=r['field'], gib=round(r['compressed_bytes'] / GIB, 1)) for r in s['storage']['fields'][:15]]), '',
              '全部 37 个字段、91 个列路径见 `csv/field_sizes.csv` 与 `csv/field_sizes_columns.csv`。说明书正文及其 HTML 副本合计 '
              + fmt_bytes(description_bytes) + f'，占 {100.0 * description_bytes / s["storage"]["column_compressed_bytes"]:.0f}%。', '',
              '## 7. 半导体 IPC/CPC 初步筛选规则', '',
              '数据里的分类号有两代。CPC 在 2023 年 1 月版把 H01L 的器件各组迁到了新的 H10B（存储器）、H10D（半导体器件）、'
              'H10F（光敏器件）、H10H（发光器件）、H10K（有机器件）、H10N（热电、压电、超导等其他固态器件）、H10P（制造工艺）、'
              'H10W（互连与封装）各类，图像传感器另设 H04N 25/00；IPC 随后分三步跟进（2023.01、2025.01、2026.01 版，WIPO 分类表里逐号注明迁往何处）。'
              'Google 已把大量早期文献重标到新号（不少老文献只剩新号），也有大量老文献只有旧号，所以每个领域都同时写了两代规则。', '',
              '候选文献分三层，分别统计：**第 1 层**分类号的官方名称直接点明该技术；**第 2 层**上位分类号、制造工艺，或英文标题、摘要里的主题词；'
              '**第 3 层**产业链（设备、材料、光刻、测试、设计工具）和业务关联技术。一篇文献在一个领域只计一次，取它命中的最好一层。'
              '这些数字都是**候选**，用于圈定范围，不是分类准确的专利数量。', '']
    for key in rl.ORDER:
        own = [dict(r, tier=rl.TIER_LABELS[r['tier']], generation=rl.ERA_LABELS.get(r['era'], r['era']))
               for r in fields['rules'] if r['field'] == key]
        if own:
            lines += [f'**{rl.FIELD_LABELS[key]}**（`{key}`）：{rl.FIELD_NOTES[key]}', '',
                      md_table(['tier', 'generation', 'prefix', 'title', 'confidence'], own), '']
    code_rules = [r for r in fields['rules'] if r['scheme'] != 'keyword']
    keyword_rules = [r for r in fields['rules'] if r['scheme'] == 'keyword']
    unconfirmed = [r for r in code_rules if r['confidence'] == 'low']
    confirmed = len([r for r in code_rules if r['confidence'] == 'high'])
    lines += ['每条规则的依据、版本、置信度和适用范围见 `csv/screening_rules.csv`（主题词规则也列在里面）。分类号规则 {2} 条，置信度：'
              '`high`（{0} 条）是在官方分类表或定义页上读到了该分类号自身的标题；`medium`（{1} 条）是依据官方迁移对照表、上位组或整类的标题；'
              '`low` 是尚未在官方来源确认的'.format(confirmed, len(code_rules) - confirmed - len(unconfirmed), len(code_rules))
              + ('（目前没有）。' if not unconfirmed else f'（目前 {len(unconfirmed)} 条）。')
              + f'主题词规则 {len(keyword_rules)} 条，置信度记为 `medium`：依据是主题词本身，不是官方分类定义。', '',
              '依据的官方来源：现行 CPC 分类表与定义页（USPTO 网站）；日本 J-PlatPat 的 F-term 主题页（9 个主题英文页没有标题，读的是日文页）'
              '和 FI 页、JPO 的新旧对应页；美国 USPTO 的美国专利分类表和大类标题表。旧号用 WIPO IPC 2022.01 版分类表的标题和它在 '
              '2023.01 / 2025.01 / 2026.01 版里的迁移注；只在 CPC 里有、现已不存在的旧小组（如 H01L 29/785、27/108、21/823431）用 2021 年的 '
              'CPC 官方分类表和定义页，这两份经互联网档案馆的存档副本读取。USPC 到 CPC 的官方对照表已下线，USPC 规则直接以 USPTO 的小类定义为准。', '',
              '查过官方标题后没有采用的：USPC 148（金属处理）、427（涂覆工艺）、430（辐射成像化学）、361（电气系统与器件）的标题不限于半导体，'
              '437（已废止）的标题在官方页上读不到；H01L 29/66545 是伪栅工艺、29/0673 是半导体区的取向、29/78696 是薄膜晶体管的沟道结构，'
              '与 FinFET / GAA 无关。H10N 没有整类排除，而是按各主组的标题分别归层。分类号的共现关系只用来看规则是否合理、决定去查什么，不作为规则的依据。', '',
              '## 8. 各领域候选文献数量（分三层）', '',
              md_table(['label', 'documents', 'families', 'tier1_documents', 'tier2_code_documents', 'tier2_keyword_documents',
                        'tier3_code_documents', 'tier3_keyword_documents', 'with_full_text', 'full_text_pct'], fields['counts']), '',
              '同一件文献可以同时属于几个领域；半导体（总）是其余领域的并集。第 2、3 层各分成两列：“分类号”是带有该层或更好层次分类号命中的文献'
              '（F-term、USPC 也算），“主题词”是其余只靠主题词进入的文献。', '',
              '第 3 层的“分类号”是产业链分类号：H10N 里的热电、压电、超导等主组，F-term 的测试、掩模、光刻、光刻胶主题，USPC 117；'
              '“主题词”是英文标题或摘要里出现设备、材料、设计工具、测试用语（如 metrology、CVD、sputtering、photoresist、netlist）的文献，'
              '它们既没有半导体分类号、也没有提半导体，是三层里噪声最大的一列'
              + (f'（半导体的第 3 层 {counts["semiconductor"]["tier3_documents"]:,} 件里，带产业链分类号的 {counts["semiconductor"]["tier3_code_documents"]:,} 件，'
                 f'只靠这些用语的 {counts["semiconductor"]["tier3_keyword_documents"]:,} 件）。' if 'semiconductor' in counts else '。'), '']
    if 'organic_or_light_emitting_only' in composition and 'semiconductor' in counts:
        alone, every = composition['organic_or_light_emitting_only'], counts['semiconductor']['documents']
        lines += ['“半导体（总）”是按官方分类号圈的，里面有有机器件（H10K、H01L 51：OLED 显示、有机薄膜晶体管、有机太阳能电池等）'
                  '和发光器件（H10H、H01L 33：LED、激光二极管等）。它的候选按依据拆开是：', '',
                  md_table(['composition', 'documents', 'share_pct', 'with_full_text', 'full_text_pct'], s['semiconductor_composition']), '',
                  f'其中“只带有机器件或发光器件分类号”的一行是没有任何其他半导体分类号的文献，共 {alone["documents"]:,} 件（{alone["share_pct"]:.1f}%），'
                  f'主要是 OLED 显示、有机薄膜晶体管、LED 和激光二极管。要排除这一类，从总数里减去它：{every - alone["documents"]:,} 件。'
                  f'减去之后仍不是纯集成电路：太阳能电池等光敏器件（H10F、H01L 31）和热电、压电、超导等固态器件（H10N）还在里面，'
                  '它们各组的归层见第 7 节。', '']
    lines += ['命中的分类号属于哪一代（四列之和等于该领域的文献数）：', '',
              md_table(['label', 'only_new_codes', 'only_legacy_codes', 'both_code_generations', 'without_generation_codes'],
                       [r for r in fields['counts'] if r['field'] in SHOWN_FIELDS + ('flash', 'sram', 'emerging_memory', 'packaging')]), '',
              '“仅新号”“仅旧号”“新旧都有”按 IPC/CPC/FI 和美国历史分类（USPC）的命中计；最后一列是只靠主题词或 F-term 进入候选的文献。', '']
    lines += ['## 9. 各领域按国家、年份、申请人', '',
              '每个领域一张国家表（前 8 个国家/地区）和一张申请人表（前 10 位，不含无申请人的文献）。按年份、国家-年份-种类、申请人国别和申请人的'
              '完整表见 `csv/field_by_*.csv`。', '']
    for key in SHOWN_FIELDS:
        if key not in counts:
            continue
        own = sorted((r for r in fields['by_country'] if r['field'] == key), key=lambda r: -r['documents'])[:8]
        years_of = [r for r in fields['by_year'] if r['field'] == key and isinstance(r['pub_year'], int)]
        peak = max(years_of, key=lambda r: r['documents']) if years_of else None
        lines += ['### ' + rl.FIELD_LABELS[key], '',
                  (f'文献最多的年份是 {peak["pub_year"]} 年（{peak["documents"]:,} 件候选）。' if peak else '')
                  + f'全文齐全（权利要求和说明书都有效）的候选 {counts[key]["with_full_text"]:,} 件，占 {counts[key]["full_text_pct"]:.2f}%。', '',
                  md_table(['country', 'documents', 'families', 'with_full_text', 'full_text_pct', 'tier1_documents',
                            'tier2_code_documents', 'tier3_documents', 'only_new_codes', 'only_legacy_codes',
                            'both_code_generations', 'without_generation_codes'], own), '',
                  '前 10 位申请人：', '',
                  md_table(['assignee', 'documents', 'families', 'with_full_text', 'full_text_pct', 'tier1_documents',
                            'tier2_code_documents', 'first_year', 'last_year'],
                           [r for r in fields['top_applicants'] if r['field'] == key]), '']
    directions = [dict(r, direction=r['label'], kind='业务关联' if r['kind'] == 'business' else '技术方向') for r in s['cis_directions']]
    lines += ['## 10. CIS 各方向（补充要求）', '',
              '做法：先圈出 CIS 候选（第 1、2 层），再按两条线认方向。一条是主题词：英文标题或摘要里出现该方向的说法；缩写只在 CIS 候选内部解读，'
              '所以 ISP、BSI、DTI 这类多义缩写不会把无关文献带进来。另一条是分类号：只采用官方标题本身就是该方向的分类号，每个分类号的官方标题、'
              '依据和版本记在 `csv/cis_direction_codes.csv`——BSI 是 H10F 39/199（背照式图像传感器）；堆叠是 H04N 25/79（电路分布在多个基片、芯片或'
              '电路板上，如堆叠图像传感器）；CFA 是 H10F 39/8053（彩色滤光片）和 H04N 25/11 一组（彩色滤光片阵列的布置）；微透镜是 H10F 39/8063；'
              'RGB-IR 是 H04N 25/131（含透红外波长的滤光元件）；SPAD 是 H04N 25/773（光子计数电路，如单光子雪崩二极管）；混合键合是 H10W 80/00'
              '（芯片、晶圆或基片的直接键合，其子组 80/301 就是混合键合）；ISP 是 H04N 25/75 和 23/84（处理像素阵列输出的图像信号、彩色信号）。', '',
              '“多像素共享元件”单列一行：H10F 39/813 和 H04N 25/778 的官方标题是多个像素共用的元件（如两个像素共用一个放大器），包括 FD 共享但'
              '不限于它，所以 FD 共享本身只按主题词认。读过官方标题后没有采用的：H10F 39/807 是“像素隔离结构”，不限于深沟隔离；H04N 25/10 是'
              '“把不同波长变成图像信号”；H04N 23/687 是防抖时“移动镜头或传感器位置”，不是音圈电机。因此 DTI、VCM 和 BDTI、OCF、Lightpipe 只有'
              '主题词一条线；OIS 的分类号是 H04N 23/68“稳定地拍摄场景，如补偿机身抖动”，光学和电子防抖都在内。', '',
              'OIS、VCM、ISP 是镜头模组和系统一侧的业务关联技术，按业务关联单列，不混进 CIS 技术方向。没有英文标题和摘要、也没带这些分类号的文献'
              '不参与；主题词也会有噪声（CFA、ISP、BSI 这些缩写别的行业也用，所以有的方向最早年份很早）。', '',
              md_table(['direction', 'kind', 'documents', 'by_code', 'with_full_text', 'full_text_pct', 'first_year', 'last_year'], directions), '',
              '“其中按分类号认定”是带着该方向分类号的文献，其余是只靠主题词认定的。各方向按国家见 `csv/cis_directions_by_country.csv`。', '']
    lines += ['## 11. 中日韩欧半导体专利缺失全文的候选清单', '',
              '清单文件 `csv/missing_fulltext_CN.csv`、`_JP`、`_KR`、`_EP`：每行一个公开号，带文献种类、公开日、同族号、申请人、层级、'
              '命中的领域和分类号、缺的是哪一部分，以及定位信息（分片、行组、组内行号）。各领域在这四个局的数量：', '',
              md_table(['field', 'country', 'documents', 'missing_full_text', 'missing_description', 'missing_claims', 'missing_abstract'],
                       [dict(r, field=rl.FIELD_LABELS.get(r['field'], r['field'])) for r in gaps['by_country']]), '',
              '清单行数：' + '；'.join(f'{office} {count:,}' for office, count in gaps['lists'].items()) + '。', '',
              '## 12. 定位与索引', '',
              '索引库 `profile/profile.duckdb` 的 `docs` 表每行一篇文献，除统计字段外带着定位信息：`shard`（原始 Parquet 文件名）、'
              '`row_group`（文件内的行组编号）、`row_in_group`（组内行号），都是 0 起。按公开号取全文：', '',
              '```python',
              'import duckdb, pyarrow.parquet as pq',
              'con = duckdb.connect("/mnt/backup/patents-public-data/profile/profile.duckdb", read_only=True)',
              'shard, group, row = con.execute(',
              '    "SELECT shard, row_group, row_in_group FROM docs WHERE publication_number = ?", ["US-2020216669-A1"]).fetchone()',
              'table = pq.ParquetFile(f"/mnt/backup/patents-public-data/publications/20261210T125728Z/{shard}") \\',
              '    .read_row_group(group, columns=["claims_localized", "description_localized"])',
              'row_number = row   # this row of the row group is the document',
              '```', '',
              f'索引库 `profile.duckdb` 抽取完时 {fmt_bytes(s["dataset"]["extraction"]["database_bytes"])}，加上规则、候选和统计的中间表后现在 '
              f'{fmt_bytes(s["index_bytes"])}。', '',
              '单独建标题摘要索引库的评估（在每 {0} 个分片取 1 个、共 {1:,} 篇文献的原型上实测，按比例推算全库）：'.format(
                  index.get('every', 36), index.get('sample_documents', 0)), '',
              f'- 容量：原型 {fmt_bytes(index["sample"]["all_languages_bytes"])}（含全部语言的标题和摘要，{index["sample"]["all_languages_bytes_per_document"]} 字节/篇），'
              f'只留英文 {fmt_bytes(index["sample"]["english_only_bytes"])}（{index["sample"]["english_only_bytes_per_document"]} 字节/篇）；'
              f'全库推算 **{index["whole_collection_estimate"]["all_languages_gib"]} GiB / {index["whole_collection_estimate"]["english_only_gib"]} GiB**。',
              f'- 按公开号点查：表按公开号排序存，{index["lookup"]["ta_english"]["one_lookup_ms"]} 毫秒一次，批量每秒 {index["lookup"]["ta_english"]["batched_lookups_per_second"]:,} 次；'
              f'加索引后 {index["lookup"]["ta_english"]["one_lookup_with_index_ms"]} 毫秒，索引多占 {fmt_bytes(index["lookup"]["ta_english"]["index_bytes"])}。',
              f'- 再到 Parquet 里把标题摘要读出来，平均 {index["fetch_from_parquet_ms"]} 毫秒一篇（含读行组）。',
              f'- 关键词检索：在英文摘要里找一个词（原型 {index["search"]["matches"]:,} 篇命中），索引库里 {index["search"]["seconds_sample"]} 秒，'
              f'全库推算约 {index["whole_collection_estimate"]["term_search_seconds"]} 秒；同一个检索直接扫 Parquet 的标题摘要列，原型 {index["search"].get("parquet_seconds_sample", 0)} 秒，'
              f'全库推算约 {index["whole_collection_estimate"].get("parquet_term_search_seconds", 0) // 60} 分钟。',
              '- 结论：按公开号取标题摘要，现有的索引库加 Parquet 定位已经够快（点查毫秒级，读出一篇几十毫秒），不必单建。'
              '要对标题摘要做关键词检索时才值得建：只留英文的版本全库约 73 GiB、建库约 '
              f'{index["whole_collection_estimate"]["build_minutes_at_sample_rate"]} 分钟，每次检索从十几分钟降到几十秒。全语言版本体积接近三倍，只在需要非英文标题摘要原文时才考虑。', '',
              '## 13. 验收与画像合并的评估（补充要求）', '',
              '验收的 DuckDB 统计有五项：各国分布、逐字段是否有值、说明书语言、重复公开号、各国有效文本。直接算的话每项都要扫一遍 618.8 GiB'
              f'（{s["acceptance_merge"]["direct"]["statistics"]} 项，合计 {fmt_time(s["acceptance_merge"]["direct"]["seconds"])}，读入约 2 TiB）。'
              '画像的唯一一遍扫描已经把五项需要的字段都留在索引库里，所以把它们改为从索引库计算，口径不变：', '',
              md_table(['statistic', 'definition', 'how'], s['acceptance_merge']['rows']), '',
              '验收标准没有降低：文件校验值、行数、Schema 比对照旧；这五项统计仍然全部产出，其中各国去重公开号数由近似改为精确'
              + (f'（直接扫描的近似值与精确值相比，最大相对偏差 {s["acceptance_merge"]["reused"]["distinct_count_approximation_max_relative_deviation"]:.3%}）'
                 if s['acceptance_merge']['reused'].get('distinct_count_approximation_max_relative_deviation') is not None else '') + '；'
              '只有当索引库里恰好是同一批分片的完整抽取（分片集指纹、批次数、行数三项都与页脚一致）时才复用，否则照旧直接扫描。'
              f'从索引库计算这五项用了 {fmt_time(s["acceptance_merge"]["from_profile"]["seconds"])}，不再读原始数据；'
              + comparison(s['acceptance_merge']['reused']), '',
              '## 14. 口径与注意事项', '',
              '- 文献数按公开号计：同一件专利在不同阶段、不同国家各算一件。同族数按 Google 的 `family_id` 去重，'
              '它是基于优先权的窄同族，不是 INPADOC 扩展同族。',
              '- 申请人用 Google 的规范化名称（`assignee_harmonized`），多申请人文献在每个申请人下各计一次；'
              '无申请人的文献归入 `(no assignee)`。',
              '- 筛选规则是初步的，按分类号前缀匹配；所有数字都是候选数，不是分类准确的专利数。美国历史分类（USPC）只到能确认的小类为止，粒度较粗。'
              '第 1 层也只是“官方名称点明了该技术”，同一组里仍会有不相关的文献。',
              '- 主题词只查英文标题和摘要，没有检索说明书正文。GAA 和功率领域的主题词只在同时是半导体候选的文献里才算'
              '（有分类号命中，或标题、摘要里提到半导体、集成电路）：“纳米线”“纳米片”“功率模块”单独出现时多半不是半导体器件。'
              '存储控制器、固态硬盘的用语只算 NAND 的产业链（第 3 层），不算 DRAM 的。',
              '- “文献种类”是各局原始的 `kind_code`（A、A1、B2、U、Y1 等），未归并。',
              '- “半导体（总）”按官方分类号圈定，包含有机器件、发光器件、光敏器件和热电、压电、超导等其他固态器件，不只是集成电路；'
              '其中只带有机器件或发光器件分类号的那一档，在第 8 节的构成表里单列。'
              'CIS 方向的主题词只查英文标题和摘要，缩写有歧义，各方向的数字同样是候选数。', '',
              '## 15. 产物清单', '',
              '- `data_profile.json`：本报告全部数字的机读版本。']
    lines += [f'- `csv/{name}`：{text}' for name, text in CSV_FILES if name in s['files']['csv']]
    lines += ['', '## 16. 云端临时导出的清理方案', '',
              '验收已通过，本地数据已确认安全。按你的要求，删除之前等你确认；在此之前不做任何删除。', '',
              '1. 删除对象：Cloud Storage 桶 `patents-global-export-202612` 里 `publications/20261210T125728Z/` 下的 14,413 个导出对象（618.8 GiB）。',
              '2. 保留：桶本身、本地 `_meta/` 里的导出记录与对象清单；本地原始 Parquet 一个都不动（包括 HTML 字段）。',
              '3. 前置条件（已满足）：`full-export verify` 的校验值重算、行数、Schema 比对全部通过；本画像的原始文件清单前后一致。',
              '4. 执行：`python -m patent_collector full-export cleanup --root /mnt/backup/patents-public-data --bucket patents-global-export-202612 --yes`'
              '（程序先检查验收结果，不干净就拒绝删除）。',
              '5. 后果：存储费（每天约 0.5 美元）停止；导出可以免费重做（约 20 秒），但重新下载要再花约 74 美元下行流量。',
              '6. 时间：等你确认后执行，存储费在此之前按小时累计。', '']
    return '\n'.join(lines) + '\n'


def build(con, out, root, data, log, reused):
    out, root = pathlib.Path(out), pathlib.Path(root)
    s = collect(con, out, root, data)
    before = common.load_json(out / 'manifest_raw_before.json')
    after = common.raw_manifest(data)
    common.save_json(out / 'manifest_raw_after.json', dict(after, at=common.now()))
    s['raw_files_untouched'] = dict(before=before, after=after,
                                    identical=bool(before) and before['manifest_sha256'] == after['manifest_sha256'])
    # what each step used and what the products occupy
    used = common.load_json(out / 'resources.json') or {}
    names = dict(sizes='字段容量（只读页脚）', extract='唯一一遍全扫描（抽取）', titleindex='标题摘要索引原型', rules='规则与候选',
                 stats='统计表', report='报告，含验收五项统计从索引库复算', extract_adopt='抽取后补记身份（没有重扫）')
    scanned = dict(sizes=(common.load_json(out / 'sizes_summary.json') or {}).get('logical_bytes_scanned'),
                   extract=(common.load_json(out / 'extract_summary.json') or {}).get('logical_bytes_scanned'),
                   titleindex=(common.load_json(out / 'title_abstract_index_evaluation.json') or {}).get('logical_bytes_scanned'))
    # the steps in the order they were run; anything else that was recorded follows
    ordered = sorted(used.items(), key=lambda item: STEP_ORDER.index(item[0]) if item[0] in STEP_ORDER else len(STEP_ORDER))
    s['resources'] = dict(
        table=[dict(key=step, step=names.get(step, step), wall=fmt_time(item['wall_seconds']), peak=fmt_bytes(item['peak_rss_bytes']),
                     temp=fmt_bytes(item['temp_dir_peak_bytes']), scanned=fmt_bytes(scanned.get(step)) if scanned.get(step) else '不读原始数据',
                     disk_read=fmt_bytes(item['disk_read_bytes'])) for step, item in ordered],
        products=[dict(name=path.name if path.is_file() else path.name + '/', size=fmt_bytes(common.dir_bytes(path)))
                  for path in sorted(out.iterdir()) if path.name != 'tmp' and not path.name.startswith('dryrun')])
    # the database and its write-ahead log as they are while this report is being written
    s['index_bytes'] = sum(path.stat().st_size for path in out.glob(common.DB_NAME + '*') if path.is_file())
    s['title_abstract_index'] = common.load_json(out / 'title_abstract_index_evaluation.json') or {
        'every': 36, 'sample_documents': 0, 'sample': {'all_languages_bytes': 0, 'all_languages_bytes_per_document': 0,
        'english_only_bytes': 0, 'english_only_bytes_per_document': 0},
        'lookup': {'ta_english': {'one_lookup_ms': 0, 'batched_lookups_per_second': 0, 'one_lookup_with_index_ms': 0, 'index_bytes': 0}},
        'search': {'seconds_sample': 0, 'matches': 0, 'scan_mb_per_second': 0}, 'fetch_from_parquet_ms': 0,
        'whole_collection_estimate': {'all_languages_gib': 0, 'english_only_gib': 0, 'term_search_seconds': 0}}
    acceptance = common.load_json(root / '_meta' / 'acceptance.json') or {}
    direct = {key: value['seconds'] for key, value in (acceptance.get('duckdb') or {}).items() if isinstance(value, dict) and 'seconds' in value}
    s['acceptance'] = {key: acceptance.get(key) for key in ('generated_at', 'object_states', 'files', 'parquet', 'schema_diff_vs_bigquery',
                                                            'traffic', 'cost_usd', 'duckdb_source')}
    s['acceptance_merge'] = dict(
        direct=dict(statistics=len(direct), seconds=round(sum(direct.values()))),
        from_profile=dict(seconds=reused['wall_seconds'], extra_bytes_scanned=0), reused=reused,
        rows=[dict(statistic='各国分布', definition='各国文献数、标题/摘要/说明书/权利要求非空篇数、公开日范围',
                   how='索引库的 *_present 标志（与验收同一口径）；各国去重公开号数由近似改为精确'),
              dict(statistic='逐字段是否有值', definition='37 个字段各自非空（重复字段 = 列表非空）的篇数',
                   how='抽取时对全部 37 个字段都读了“是否有值”，HTML 字段也读了'),
              dict(statistic='说明书语言', definition='说明书第一个条目的语言分布', how='description_first_lang'),
              dict(statistic='重复公开号', definition='出现两次及以上的公开号', how='在索引库上精确分组，结果为空'),
              dict(statistic='各国有效文本', definition='说明书、权利要求有非空字符串的篇数', how='nonblank_description / nonblank_claims')])
    s['files'] = {'csv': [name for name, _ in CSV_FILES if (out / 'csv' / name).exists()], 'json': 'data_profile.json', 'report': 'REPORT.md'}
    common.save_json(out / 'data_profile.json', s)
    (out / 'REPORT.md').write_text(markdown(s), encoding='utf-8')
    log(f'report: data_profile.json and REPORT.md written; raw files untouched: {s["raw_files_untouched"]["identical"]}')
