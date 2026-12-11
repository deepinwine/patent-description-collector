"""Preliminary screening rules for semiconductor-related patents, matched on classification-code prefixes.

Three tiers, counted apart (a count here is always a number of *candidates*, never a number of classified patents):

1  核心技术直接命中  the official title of the symbol names the technology itself;
2  宽泛分类及关键词命中  a broader symbol (class, main group, a family that cannot separate the subject), a manufacturing
   process, or a term in the English title or abstract;
3  产业链及业务关联技术  equipment, materials, lithography, testing, design tools, modules and the like around the technology.

``era`` says which classification generation a rule belongs to. CPC introduced the H10B / H10D / H10F / H10H / H10K /
H10N / H10P / H10W classes and H04N 25/00 (image sensors) with its 2023-01 edition, taking over the H01L device groups,
the G11C memories and H04N 5/335 (H01L 24/00, bonding, had been created in 2019). The IPC followed in three steps, each
recorded in the WIPO scheme as "(transferred to ...)": H01L 21 (memory manufacture), 27 and 35-51 in 2023.01; H01L 29
and 31 in 2025.01; the rest of H01L 21, 23, 24 and 25 in 2026.01. ``new`` are the symbols of that scheme, ``legacy``
the symbols of the scheme before it -- and, being the classification the United States used until 2015, the USPC.
F-term themes and the keyword rules belong to neither generation. Google has already moved many older documents onto the
new symbols, and many older documents still carry only the legacy ones, so either generation alone misses a large share.

A document belongs to a field when any of its IPC, CPC or FI codes (scheme ``classification``; FI is written in IPC
symbols), F-term themes (``fterm``) or US codes (``uspc``, the historical US classification) starts with one of the
field's prefixes and none of the prefixes excluded for that rule; its tier is the best one among the hits. The keyword
rules add documents whose English title or abstract carries a term.

Every rule records where it comes from. ``basis`` names the official scheme, definition or migration record it was
taken from, ``version`` the edition of that source, ``confidence`` how sure the mapping is (``high``: the title of the
symbol itself read in an official scheme, definition or classification page; ``medium``: an official migration table,
or the title of a parent group or of the whole class read instead of the symbol's own; ``low``: not confirmed
officially -- such a rule is only kept while it is being checked), ``scope`` what the rule does and does not cover.
Which codes co-occur on the same documents was only used to check rules and to decide what to look up.

The official sources, each read as single web pages (no bulk classification file was downloaded):
* the current CPC scheme and definition pages on the USPTO site (cpc-H10B.html, defH10F.html, ...);
* J-PlatPat, the JPO's classification site: the F-term theme pages, the FI pages, and the JPO's own old-to-new table;
* the WIPO IPC scheme of 2022.01, the last edition before the transfer, for the titles of the legacy IPC symbols, and
  its 2023.01 / 2025.01 / 2026.01 editions for the transfer notes;
* for symbols that only the CPC had and that no longer exist (H01L 29/785, 27/108, 21/823431 ...): the USPTO CPC
  definition page and the CPC scheme of H01L as of 2021, read through the Internet Archive's copies of those pages.
"""
CORE, BROAD, CHAIN = 1, 2, 3
TIER_LABELS = {CORE: '核心技术直接命中', BROAD: '宽泛分类及关键词命中', CHAIN: '产业链及业务关联技术'}
NEW, OLD, FTERM, KEYWORD = 'new', 'legacy', 'f-term', 'keyword'      # values of ``era``
ERA_LABELS = {NEW: '新号', OLD: '旧号', FTERM: 'F-term', KEYWORD: '主题词'}
CPC_SCHEME = 'CPC 官方分类表（USPTO，cpc-{page}.html）'
CPC_DEFINITION = 'CPC 官方定义（USPTO，def{page}.html）'
JPO_FI_PAGE = 'J-PlatPat FI 分类表（JPO/INPIT，FI/en/fiMainGroup/fiMainGroup_en_{page}.html）'
FT_PAGE = 'J-PlatPat F-term 主题页（JPO/INPIT，F_TERM/{lang}/fTermList/fTermList_{lang}_{theme}.html）'
IPC_2022 = 'WIPO IPC 官方分类表 2022.01（wipo.int/…/ITsupport/Version20220101/transformations/ipc/20220101/en/htm/）'
IPC_TRANSFER = 'WIPO IPC 官方迁移记录（2023.01、2025.01、2026.01 版分类表中的“transferred to”注）'
IPC_VERSION = 'IPC 2022.01（标题）；迁移注取自 IPC 2023.01 / 2025.01 / 2026.01'
CPC_2021_SCHEME = 'CPC 官方分类表 H01L，CPC 2021.02（cooperativepatentclassification.org/cpc/scheme/H/scheme-H01L.pdf，'
CPC_2021_SCHEME += '经互联网档案馆 2021-02-18 的存档副本读取）'
CPC_2021_DEFINITION = 'USPTO 官方 CPC 定义页 defH01L.html，CPC 2021.03（经互联网档案馆 2021-03-21 的存档副本读取）'
CPC_2021_VERSION = 'CPC 2021.02 / 2021.03（迁移前的最后一版）'
US_CLASS_TITLES = 'USPTO 大类标题表（uspto.gov/web/patents/classification/selectnumwithtitle.htm）'
FIELDS = [
    ('semiconductor', '半导体（总）', 'H01L 全类与新的 H10B/H10D/H10F/H10H/H10K/H10N/H10P/H10W 各类、旧体系存储器与图像传感器各组、美国历史分类 257/438/365；并上其余各领域'),
    ('cis', 'CIS（CMOS 图像传感器）', '图像传感器：新号 H10F 39/12、39/15、39/18 与 H04N 25/70、25/76–25/79（H10F 30/00、77/00 与 H04N 25/00 为上位）；'
     '旧号 H01L 27/146、27/148 与 H04N 5/369、5/374、5/3745、5/378（H04N 5/335 一族、H01L 27/144 为上位）'),
    ('dram', 'DRAM', '新号 H10B 12/00；旧号 H01L 27/108、27/1023 和 G11C 11/401、11/404、11/406（G11C 11/34、11/40 为上位）'),
    ('nand', 'NAND 闪存', '官方名称写明“带单元选择晶体管，例如 NAND”的小组：新号 H10B 41/35、41/41、43/35，旧号 H01L 27/11524、27/11529、27/1157；'
     '新号里只写明三维布置的归上位层；另加 G11C 16/0483（多个存储晶体管串联的单元）和“属于闪存且英文标题或摘要含 NAND”'),
    ('flash', '闪存/EEPROM（含 NOR）', '新号 H10B 41/00、43/00；旧号 H01L 27/11517、27/11563（27/115 整组为上位）、G11C 11/56、G11C 16/00。它是 NAND 的上位集'),
    ('sram', 'SRAM', '新号 H10B 10/00；旧号 H01L 27/11、27/1025 和 G11C 11/41'),
    ('emerging_memory', '新型存储器（FeRAM/MRAM/ReRAM）', '新号 H10B 51/00、53/00、61/00、63/00；旧号 H01L 27/11502、27/11585 和 G11C 11/5657、11/5607 等'),
    ('finfet', 'FinFET', '官方名称写明 FinFET / MuGFET 的小组：新号 H10D 30/62（器件）、30/024（制造）；旧号 H01L 29/785、29/66795、21/823431、21/823821、27/0886、27/0924'),
    ('gaa', 'GAA（环栅/纳米片）', '新号 H10D 30/501（叠层纳米线/纳米片沟道）、30/019（其制造）、30/6735（栅极完全环绕沟道）；'
     '旧号 H01L 29/42392（完全环绕沟道）、29/775（一维沟道），H01L 29/0669（纳米线形半导体体）归上位层'),
    ('power', '功率半导体（IGBT/SiC/GaN）', '新号 H10D 12/00（IGBT）；旧号 H01L 29/739（受场效应控制的双极器件，已迁入 H10D 12/00）；碳化硅、氮化镓目前只有主题词规则'),
    ('packaging', '封装（总）', '新号 H10W 70/72/74/76/78/80/90/95、H01L 24/00；旧号 H01L 23/00、25/00、21/60'),
    ('advanced_packaging', '先进封装', '硅通孔、中介层/重布线层、直接键合、多芯片封装构型：新号 H10W 20/20、70/00、80/00、90/00，H10P 10/00；'
     '旧号 H01L 23/481、21/76898、23/498、23/538、25/065；另加封装分类号且英文标题或摘要含先进封装主题词'),
]
FIELD_LABELS = dict((key, label) for key, label, _ in FIELDS)
FIELD_NOTES = dict((key, note) for key, label, note in FIELDS)
ORDER = [key for key, _, _ in FIELDS]
CIS_DIRECTIONS = [  # (suffix of the keyword column in docs, label, tier) -- direction = tier 2, business-related = tier 3
    ('cis_bsi', 'BSI 背照式', CORE), ('cis_stacked', 'Stacked CIS 堆叠', CORE), ('cis_hybrid_bonding', 'Hybrid Bonding 混合键合', CORE),
    ('cis_dti', 'DTI 深沟隔离', CORE), ('cis_bdti', 'BDTI 背面深沟隔离', CORE), ('cis_cfa', 'CFA 彩色滤光片', CORE),
    ('cis_ocf', 'OCF 片上彩色滤光片', CORE), ('cis_microlens', 'Microlens 微透镜', CORE), ('cis_lightpipe', 'Lightpipe 光波导', CORE),
    ('cis_fd_shared', 'FD 共享浮置扩散', CORE), ('cis_shared', '多像素共享元件（放大器、FD 共享等）', CORE),
    ('cis_rgb_ir', 'RGB-IR 彩色滤光片', CORE), ('cis_spad', 'SPAD 单光子雪崩二极管', CORE),
    ('cis_ois', 'OIS 光学防抖（业务关联）', CHAIN), ('cis_vcm', 'VCM 音圈电机（业务关联）', CHAIN), ('cis_isp', 'ISP 图像信号处理器（业务关联）', CHAIN),
]
CIS_CODE_ONLY = ('cis_shared',)   # directions without a keyword rule: they are read from their codes alone
NEW, OLD = 'new', 'legacy'


def R(field, tier, scheme, prefix, era, title, basis, version, confidence, scope, excluded=()):
    return dict(field=field, tier=tier, scheme=scheme, prefix=prefix, era=era, title=title, excluded=tuple(excluded),
                basis=basis, version=version, confidence=confidence, scope=scope)


# ---- the new scheme: titles read in the official CPC definitions and schemes (USPTO site) ----------------
H10B, H10D, H10F, H10N, H10P, H10W, G11C_SCHEME = (CPC_SCHEME.format(page=page) for page in ('H10B', 'H10D', 'H10F', 'H10N', 'H10P', 'H10W', 'G11C'))
H10F_SCHEME = CPC_SCHEME.format(page='H10F')
LEGACY_VERSION = 'CPC 现行分类表（cpc-G11C.html，这些组自 2013/2018/2021 年起未变）'
H01L_SCHEME = CPC_SCHEME.format(page='H01L')
H01L_VERSION = 'CPC 现行分类表（cpc-H01L.html；器件主组已迁出，制造与封装主组仍在）'
NEW_VERSION = 'CPC 2026-02（IPC 自 2025.01 起采用同一套 H10 分类号）'
DEVICE, MEMORY, PHOTO = '半导体器件本身', '存储器件本身', '光敏器件本身'
RULES = [
    # ---- 半导体（总）: the H10 classes, H01L per main group, the memory and image-sensor groups, the historical US classes
    R('semiconductor', CORE, 'classification', 'H10D', NEW, 'H10D 半导体器件', H10D, NEW_VERSION, 'high', DEVICE),
    R('semiconductor', CORE, 'classification', 'H10B', NEW, 'H10B 电子存储器器件', H10B, NEW_VERSION, 'high', MEMORY),
    R('semiconductor', CORE, 'classification', 'H10F', NEW, 'H10F 对红外、光或粒子辐射敏感的无机半导体器件', H10F, NEW_VERSION, 'high', PHOTO),
    R('semiconductor', BROAD, 'classification', 'H10P', NEW, 'H10P H10 类器件的通用制造工艺', H10P, NEW_VERSION, 'high', '制造工艺，不是器件本身'),
    R('semiconductor', BROAD, 'classification', 'H10W', NEW, 'H10W 隔离、互连与封装', H10W, NEW_VERSION, 'high', '互连与封装，不是器件本身'),
    # H10N is not dropped as a whole: each main group gets the tier its official title warrants
    R('semiconductor', CHAIN, 'classification', 'H10N10/', NEW, 'H10N 10/00 不同材料结的热电器件（塞贝克、珀尔帖效应）', H10N, NEW_VERSION, 'high', '热电器件：产业链关联，不是半导体器件'),
    R('semiconductor', CHAIN, 'classification', 'H10N15/', NEW, 'H10N 15/00 无结热电器件、热磁器件', H10N, NEW_VERSION, 'high', '热电器件：产业链关联'),
    R('semiconductor', CHAIN, 'classification', 'H10N19/', NEW, 'H10N 19/00 含热电或热磁元件的集成器件或组装件', H10N, NEW_VERSION, 'high', '热电器件：产业链关联'),
    R('semiconductor', CHAIN, 'classification', 'H10N30/', NEW, 'H10N 30/00 压电或电致伸缩器件', H10N, NEW_VERSION, 'high', '压电器件：产业链关联'),
    R('semiconductor', CHAIN, 'classification', 'H10N35/', NEW, 'H10N 35/00 磁致伸缩器件', H10N, NEW_VERSION, 'high', '磁致伸缩器件：产业链关联'),
    R('semiconductor', CHAIN, 'classification', 'H10N39/', NEW, 'H10N 39/00 含压电、电致伸缩或磁致伸缩元件的集成器件或组装件', H10N, NEW_VERSION, 'high', '产业链关联'),
    R('semiconductor', BROAD, 'classification', 'H10N50/', NEW, 'H10N 50/00 伽伐尼磁器件（磁阻、自旋电子、霍尔类除外）', H10N, NEW_VERSION, 'high', '固态器件，但不是常规半导体器件'),
    R('semiconductor', BROAD, 'classification', 'H10N52/', NEW, 'H10N 52/00 霍尔效应器件', H10N, NEW_VERSION, 'high', '固态器件，但不是常规半导体器件'),
    R('semiconductor', BROAD, 'classification', 'H10N59/', NEW, 'H10N 59/00 含伽伐尼磁或霍尔元件的集成器件或组装件', H10N, NEW_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H10N60/', NEW, 'H10N 60/00 超导器件', H10N, NEW_VERSION, 'high', '固态器件，但不是半导体器件'),
    R('semiconductor', BROAD, 'classification', 'H10N69/', NEW, 'H10N 69/00 含超导元件的集成器件或组装件', H10N, NEW_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H10N70/', NEW, 'H10N 70/00 无势垒的固态器件（整流、放大、振荡、开关）', H10N, NEW_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H10N79/', NEW, 'H10N 79/00 含无势垒固态元件的集成器件或组装件', H10N, NEW_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H10N80/', NEW, 'H10N 80/00 体负阻效应器件（如耿氏二极管）', H10N, NEW_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H10N89/', NEW, 'H10N 89/00 含体负阻元件的集成器件或组装件', H10N, NEW_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H10N97/', NEW, 'H10N 97/00 其他电固态薄膜或厚膜器件', H10N, NEW_VERSION, 'high', '固态器件'),
    R('semiconductor', CORE, 'classification', 'H10H', NEW, 'H10H 无机发光半导体器件（20/00 单个器件，如发光二极管；29/00 含发光元件的集成器件或组装件）',
      JPO_FI_PAGE.format(page='H10H'), NEW_VERSION, 'high', '发光器件本身'),
    R('semiconductor', BROAD, 'classification', 'H10K', NEW, 'H10K 有机器件（10/00 开关用器件、30/00 光敏、50/00 发光、71/00 制造、85/00 材料）',
      JPO_FI_PAGE.format(page='H10K'), NEW_VERSION, 'high', '整类计入宽泛层：有机器件及其制造、材料'),
    # ---- CIS, new scheme: titles read in the official CPC scheme (H04N, H10F) and definition (H10F) pages
    R('cis', CORE, 'classification', 'H10F39/12', NEW, 'H10F 39/12 图像传感器', H10F_SCHEME, NEW_VERSION, 'high', '图像传感器本身'),
    R('cis', CORE, 'classification', 'H10F39/15', NEW, 'H10F 39/15 电荷耦合器件 [CCD] 图像传感器', H10F_SCHEME, NEW_VERSION, 'high', 'CCD 图像传感器'),
    R('cis', CORE, 'classification', 'H10F39/18', NEW, 'H10F 39/18 互补金属氧化物半导体 [CMOS] 图像传感器；光电二极管阵列图像传感器', H10F_SCHEME, NEW_VERSION, 'high', 'CMOS 图像传感器'),
    R('cis', CORE, 'classification', 'H10F39/191', NEW, 'H10F 39/191 光电导型图像传感器', H10F_SCHEME, NEW_VERSION, 'high', '图像传感器'),
    R('cis', CORE, 'classification', 'H10F39/196', NEW, 'H10F 39/196 结型场效应晶体管 [JFET] 图像传感器、静电感应晶体管 [SIT] 图像传感器', H10F_SCHEME, NEW_VERSION, 'high', '图像传感器'),
    R('cis', CORE, 'classification', 'H10F39/197', NEW, 'H10F 39/197 双极晶体管图像传感器', H10F_SCHEME, NEW_VERSION, 'high', '图像传感器'),
    R('cis', CORE, 'classification', 'H10F39/198', NEW, 'H10F 39/198 接触式图像传感器 [CIS]', H10F_SCHEME, NEW_VERSION, 'high', '接触式图像传感器（另一种 CIS）'),
    R('cis', CORE, 'classification', 'H10F39/199', NEW, 'H10F 39/199 背照式图像传感器', H10F_SCHEME, NEW_VERSION, 'high', '背照式（BSI）'),
    R('cis', CORE, 'classification', 'H10F39/80', NEW, 'H10F 39/80 图像传感器的结构细节（39/8053 彩色滤光片、39/8063 微透镜、39/807 像素隔离结构、39/813 多像素共享元件等）',
      H10F_SCHEME, NEW_VERSION, 'high', '图像传感器结构细节'),
    R('cis', CORE, 'classification', 'H10F39/014', NEW, 'H10F 39/014 CMOS 图像传感器的制造或处理', H10F_SCHEME, NEW_VERSION, 'high', 'CMOS 图像传感器制造'),
    R('cis', BROAD, 'classification', 'H10F39/011', NEW, 'H10F 39/011 图像传感器的制造或处理（39/014 之上）', H10F_SCHEME, NEW_VERSION, 'high', '图像传感器制造'),
    R('cis', BROAD, 'classification', 'H04N25/', NEW, 'H04N 25/00 固体图像传感器 [SSIS] 的电路及其控制', CPC_SCHEME.format(page='H04N'),
      'CPC 现行分类表（cpc-H04N.html，25/00 自 2023-01 起）', 'high', '图像传感器的电路与结构细节'),
    R('cis', CORE, 'classification', 'H04N25/70', NEW, 'H04N 25/70 SSIS 的架构及与其相关的电路', CPC_SCHEME.format(page='H04N'), 'CPC 现行分类表（cpc-H04N.html）', 'high', '图像传感器架构'),
    R('cis', CORE, 'classification', 'H04N25/76', NEW, 'H04N 25/76 寻址型传感器，例如 MOS 或 CMOS 传感器', CPC_SCHEME.format(page='H04N'), 'CPC 现行分类表（cpc-H04N.html）', 'high', 'CMOS 图像传感器'),
    R('cis', CORE, 'classification', 'H04N25/77', NEW, 'H04N 25/77 像素电路，例如存储、模数转换、像素放大器、共享电路或共享部件', CPC_SCHEME.format(page='H04N'), 'CPC 现行分类表（cpc-H04N.html）', 'high', '像素电路'),
    R('cis', CORE, 'classification', 'H04N25/78', NEW, 'H04N 25/78 寻址型传感器的读出电路', CPC_SCHEME.format(page='H04N'), 'CPC 现行分类表（cpc-H04N.html）', 'high', '读出电路'),
    R('cis', CORE, 'classification', 'H04N25/79', NEW, 'H04N 25/79 电路分散在不同或多个基板、芯片或电路板上的安排，例如堆叠图像传感器', CPC_SCHEME.format(page='H04N'),
      'CPC 现行分类表（cpc-H04N.html）', 'high', '堆叠图像传感器'),
    # the camera side of the image sensors: business-related
    R('cis', CHAIN, 'classification', 'H04N23/00', NEW, 'H04N 23/00 包含电子图像传感器的照相机或相机模组及其控制', CPC_SCHEME.format(page='H04N'),
      'CPC 现行分类表（cpc-H04N.html，23/00 自 2023-01 起）', 'high', '业务关联：相机模组'),
    R('cis', CHAIN, 'classification', 'H04N23/68', NEW, 'H04N 23/68 用于稳定地拾取场景，例如补偿相机机身振动', CPC_SCHEME.format(page='H04N'), 'CPC 现行分类表（cpc-H04N.html）', 'high', '业务关联：防抖（OIS）'),
    R('cis', CHAIN, 'classification', 'H04N23/682', NEW, 'H04N 23/682 振动或运动模糊校正', CPC_SCHEME.format(page='H04N'), 'CPC 现行分类表（cpc-H04N.html）', 'high', '业务关联：防抖'),
    R('cis', CHAIN, 'classification', 'H04N23/687', NEW, 'H04N 23/687 通过移动镜头或传感器的位置', CPC_SCHEME.format(page='H04N'), 'CPC 现行分类表（cpc-H04N.html）', 'high', '业务关联：镜头/传感器驱动（含音圈电机）'),
    R('cis', CHAIN, 'classification', 'H04N25/75', NEW, 'H04N 25/75 用于提供、修改或处理像素阵列图像信号的电路', CPC_SCHEME.format(page='H04N'), 'CPC 现行分类表（cpc-H04N.html）', 'high', '业务关联：片上图像信号处理（ISP）'),
    R('cis', CHAIN, 'classification', 'H04N23/84', NEW, 'H04N 23/84 用于处理彩色信号', CPC_SCHEME.format(page='H04N'), 'CPC 现行分类表（cpc-H04N.html）', 'high', '业务关联：图像信号处理（ISP）'),
]

# ---- Japan: F-term themes (scheme ``fterm``). Titles and FI coverage read on the official J-PlatPat PMGS pages
# (https://www.j-platpat.inpit.go.jp/cache/classify/patent/PMGS_HTML/jpp/F_TERM/en/fTermList/fTermList_en_<code>.html,
# theme lists .../themeCode/themeCode<digit>.html). FI itself is IPC syntax with JPO subdivisions and facet codes, so
# the ``classification`` rules cover it; that FI follows the H10 classes is stated by the JPO
# (https://www.jpo.go.jp/system/patent/gaiyo/bunrui/fi/h10.html), whose old-to-new table is: H01L21 -> H10D/H10N/H10P/H10W,
# H01L23/25 -> H10W, H01L27 -> H10B/D/F/H/K/N, H01L29 -> H10D/K, H01L31 -> H10F/K, H01L33 -> H10H,
# H01L35-49 -> H10N, H01L51 -> H10K.
FT_VERSION = 'F-term 2026（R8 改订后）'
JPO_H10 = 'JPO「新設クラスH10（半導体装置）の新旧対応情報」'
JP_VERSION = '2026-05 公开页'
US = 'USPTO 美国专利分类表（uspc{cls}/sched{cls}.htm）'
US_VERSION = 'USPC 2015 年停用前的最后版本'
U = lambda cls: US.format(cls=cls)
# ---- the United States: the historical USPC (scheme ``uspc``); only subclasses whose official title was read
USPC_RULES = [
    R('semiconductor', CORE, 'uspc', '257/', OLD, 'USPC 257 有源固态器件（晶体管、固态二极管等）', U(257) + '；大类定义', US_VERSION, 'high', '器件本身；整个大类'),
    R('semiconductor', BROAD, 'uspc', '438/', OLD, 'USPC 438 半导体器件制造：工艺', U(438), US_VERSION, 'high', '制造工艺，不是器件本身'),
    R('semiconductor', BROAD, 'uspc', '365/', OLD, 'USPC 365 静态信息存储与检索', U(365), US_VERSION, 'high', '存储器电路，不是器件本身'),
    # USPC 437 (abolished) is not used either: its class title could not be read on an official page.
    R('semiconductor', BROAD, 'uspc', '326/', OLD, 'USPC 326 电子数字逻辑电路', US_CLASS_TITLES, US_VERSION, 'high', '数字电路，不是器件本身'),
    R('semiconductor', CHAIN, 'uspc', '117/', OLD, 'USPC 117 单晶、取向晶体生长与外延工艺', US_CLASS_TITLES, US_VERSION, 'high', '产业链：材料与晶体生长（不限于半导体晶体）'),
    # USPC 148 金属处理、427 涂覆工艺、430 辐射成像化学、361 电气系统与器件 are classes whose titles do not limit them to
    # semiconductors (80k to 375k documents each); their subclass titles were not confirmed, so they are not used.
    # CIS
    R('cis', CORE, 'uspc', '257/291', OLD, '257/291 成像阵列', U(257), US_VERSION, 'high', '图像传感器器件'),
    R('cis', CORE, 'uspc', '257/431', OLD, '257/431 光（辐射响应器件）', U(257), US_VERSION, 'high', '光敏器件'),
    R('cis', CORE, 'uspc', '257/440', OLD, '257/440 不同部分响应不同波长（如彩色成像器）', U(257), US_VERSION, 'high', '彩色图像传感器'),
    R('cis', CORE, 'uspc', '257/443', OLD, '257/443 矩阵或阵列（如单线阵列）', U(257), US_VERSION, 'high', '图像传感器阵列'),
    R('cis', CORE, 'uspc', '257/E31.0', OLD, '257/E31.xxx 对电磁辐射响应的半导体器件（E31.075 为电荷耦合器件）', U(257), US_VERSION, 'high', '光敏器件，含 CCD'),
    R('cis', CORE, 'uspc', '348/294', OLD, '348/294 固体图像传感器', U(348), US_VERSION, 'high', '图像传感器'),
    R('cis', CORE, 'uspc', '348/308', OLD, '348/308 每个像素处有开关晶体管和光电池（MOS 型图像传感器）', U(348), US_VERSION, 'high', '图像传感器'),
    R('cis', CORE, 'uspc', '348/306', OLD, '348/306 电荷注入器件（CID）', U(348), US_VERSION, 'high', '图像传感器'),
    R('cis', CORE, 'uspc', '348/311', OLD, '348/311 电荷耦合结构', U(348), US_VERSION, 'high', 'CCD'),
    R('cis', CORE, 'uspc', '348/317', OLD, '348/317 帧场转移型', U(348), US_VERSION, 'high', 'CCD'),
    R('cis', CORE, 'uspc', '348/320', OLD, '348/320 行间读出', U(348), US_VERSION, 'high', 'CCD'),
    R('cis', BROAD, 'uspc', '250/208.1', OLD, '250/208.1 多个光敏图像检测元件阵列', U(250), US_VERSION, 'high', '光敏阵列，不限于图像传感器'),
    R('cis', BROAD, 'uspc', '250/208.3', OLD, '250/208.3 带电子扫描', U(250), US_VERSION, 'high', '光敏阵列'),
    R('cis', BROAD, 'uspc', '250/370.14', OLD, '250/370.14 特定检测结构（如 MOS、PIN）', U(250), US_VERSION, 'medium', '光敏检测结构'),
    R('cis', CHAIN, 'uspc', '348/222.1', OLD, '348/222.1 图像信号产生器与通用图像信号处理的组合', U(348), US_VERSION, 'high', '业务关联：图像信号处理（ISP）'),
    R('cis', CHAIN, 'uspc', '348/241', OLD, '348/241 含噪声或无用信号抑制', U(348), US_VERSION, 'medium', '业务关联：图像信号处理'),
    R('cis', CHAIN, 'uspc', '348/243', OLD, '348/243 暗电流', U(348), US_VERSION, 'medium', '业务关联：图像信号处理'),
    R('cis', CHAIN, 'uspc', '348/246', OLD, '348/246 缺陷像素（如信号替换）', U(348), US_VERSION, 'medium', '业务关联：图像信号处理'),
    # memories
    R('dram', CORE, 'uspc', '257/E27.084', OLD, '257/E27.084 动态随机存储器（DRAM）结构', U(257), US_VERSION, 'high', 'DRAM 单元结构'),
    R('dram', CORE, 'uspc', '257/E27.085', OLD, '257/E27.085 单晶体管存储单元结构', U(257), US_VERSION, 'high', 'DRAM 单元结构'),
    R('dram', CORE, 'uspc', '257/296', OLD, '257/296 绝缘栅电容或绝缘栅晶体管与电容的组合（如动态存储单元）', U(257), US_VERSION, 'high', 'DRAM 单元结构'),
    R('dram', CORE, 'uspc', '257/301', OLD, '257/301 沟槽中的电容', U(257), US_VERSION, 'high', 'DRAM 单元结构'),
    R('dram', CORE, 'uspc', '257/303', OLD, '257/303 叠层电容', U(257), US_VERSION, 'high', 'DRAM 单元结构'),
    R('dram', BROAD, 'uspc', '365/222', OLD, '365/222 数据刷新', U(365), US_VERSION, 'high', 'DRAM 电路'),
    R('sram', CORE, 'uspc', '257/E27.098', OLD, '257/E27.098 静态随机存储器（SRAM）结构', U(257), US_VERSION, 'high', 'SRAM 单元结构'),
    R('sram', BROAD, 'uspc', '365/154', OLD, '365/154 触发器（电学）', U(365), US_VERSION, 'medium', '存储触发器，标题未写 SRAM'),
    R('nand', CORE, 'uspc', '365/185.17', OLD, '365/185.17 逻辑连接（如 NAND 串）', U(365), US_VERSION, 'high', 'NAND 串结构'),
    R('flash', CORE, 'uspc', '365/185.01', OLD, '365/185.01 浮栅', U(365), US_VERSION, 'high', '浮栅存储器（闪存/EEPROM）'),
    R('flash', CORE, 'uspc', '365/185.33', OLD, '365/185.33 闪速存储器', U(365), US_VERSION, 'high', '闪存'),
    R('flash', CORE, 'uspc', '365/184', OLD, '365/184 可变阈值', U(365), US_VERSION, 'high', '浮栅类存储器'),
    R('flash', CORE, 'uspc', '257/314', OLD, '257/314 可变阈值（如浮栅存储器件）', U(257), US_VERSION, 'high', '浮栅类存储器件'),
    R('flash', CORE, 'uspc', '257/315', OLD, '257/315 带浮栅电极', U(257), US_VERSION, 'high', '浮栅类存储器件'),
    R('flash', CORE, 'uspc', '257/324', OLD, '257/324 多层绝缘体（如 MNOS 结构）', U(257), US_VERSION, 'high', '电荷俘获类存储器件'),
    # packaging
    R('packaging', CORE, 'uspc', '257/678', OLD, '257/678 外壳或封装', U(257), US_VERSION, 'high', '封装'),
    R('packaging', CORE, 'uspc', '257/690', OLD, '257/690 带触点或引线', U(257), US_VERSION, 'high', '封装'),
    R('packaging', CORE, 'uspc', '257/734', OLD, '257/734–257/787 与电触点或引线组合；梁式引线、凸点、球、芯片键合、丝键合、封装', U(257), US_VERSION, 'high', '封装（257/734 起到 257/787）', excluded=('257/E',)),
    R('packaging', CORE, 'uspc', '257/E23.', OLD, '257/E23.xxx 半导体器件的封装、互连与标记', U(257), US_VERSION, 'high', '封装'),
    R('packaging', CORE, 'uspc', '257/E21.499', OLD, '257/E21.499 半导体器件的组装（贴装、封装等）', U(257), US_VERSION, 'high', '封装'),
    R('packaging', CORE, 'uspc', '257/E21.504', OLD, '257/E21.504 封装层、涂覆', U(257), US_VERSION, 'high', '封装'),
    R('packaging', CORE, 'uspc', '257/E25.', OLD, '257/E25.xxx 多个半导体器件的组装件', U(257), US_VERSION, 'high', '多芯片组装'),
    R('packaging', CORE, 'uspc', '438/106', OLD, '438/106 半导体封装（贴装、封装等）或对已封装半导体的处理', U(438), US_VERSION, 'high', '封装工艺'),
    R('advanced_packaging', CORE, 'uspc', '438/455', OLD, '438/455 多个半导体基板的键合', U(438), US_VERSION, 'high', '晶圆/基板键合'),
    R('advanced_packaging', CORE, 'uspc', '257/E23.021', OLD, '257/E23.021 凸点或球触点', U(257), US_VERSION, 'high', '倒装凸点'),
    R('advanced_packaging', CORE, 'uspc', '438/128', OLD, '438/128 制作器件阵列并选择性地互连', U(438), US_VERSION, 'medium', '阵列互连'),
]
# F-term themes. The theme pages of J-PlatPat give the theme's title and the FI symbols it covers; nine themes carry
# no title on the English page and are read on the Japanese page. ``fterm`` codes in the data are the five-character
# theme, two letters for the viewpoint and two digits (5F083AD01), so a prefix may reach into the viewpoint.
FT_JA = ('5F121', '5F122', '5F123', '5F139', '5F203', '5F144', '5F120', '5F246', '5F116')


def F(field, tier, theme, title, scope):
    lang = 'ja' if theme in FT_JA else 'en'
    return R(field, tier, 'fterm', theme, FTERM, f'{theme} {title}', FT_PAGE.format(lang=lang, theme=theme), FT_VERSION, 'high', scope)


FTERM_RULES = [
    # semiconductor devices themselves
    F('semiconductor', CORE, '5F140', '绝缘栅型场效应晶体管（Insulated gate type field-effect transistor）', 'MOSFET 器件本身；不是 FinFET 专属'),
    F('semiconductor', CORE, '5F102', '结型场效应晶体管（JUNCTION FIELD-EFFECT TRANSISTORS）', '器件本身'),
    F('semiconductor', CORE, '5F111', '纵型 MOS 晶体管（Vertical MOS transistors）', '器件本身'),
    F('semiconductor', CORE, '5F110', '薄膜晶体管（Thin film transistor）', '器件本身'),
    F('semiconductor', CORE, '5F203', '双极晶体管（バイポーラトランジスタ）', '器件本身'),
    F('semiconductor', CORE, '5F087', '二极管（Diodes）', '器件本身'),
    F('semiconductor', CORE, '5F121', '半导体装置的本体（半導体装置の本体）', '器件本身'),
    F('semiconductor', CORE, '5F123', '动作上有特点的半导体装置（動作に特徴のある半導体装置）', '器件本身'),
    F('semiconductor', CORE, '5F038', '半导体集成电路（SEMICONDUCTOR INTEGRATED CIRCUITS）', '集成电路'),
    F('semiconductor', CORE, '5F082', '双极集成电路（Bipolar integrated circuits）', '集成电路'),
    F('semiconductor', CORE, '5F048', 'MOS 集成电路及双极-MOS 集成电路（MOSIC AND BI-MOSIC）', '集成电路'),
    F('semiconductor', CORE, '5F083', '半导体存储器，全部观点（SEMICONDUCTOR MEMORIES）', '存储器件本身；其中 DRAM、SRAM、铁电、EEPROM 各观点另列'),
    F('semiconductor', CORE, '5F173', '半导体激光器（SEMICONDUCTOR LASERS）', '器件本身'),
    F('semiconductor', CORE, '5F241', 'LED 器件，封装除外（LED DEVICES (OTHER THAN PACKAGES)）', '发光器件本身'),
    # broader themes and manufacturing processes (processes are tier 2, as H01L 21/00 and H10P are)
    F('semiconductor', BROAD, '5F139', '耐压结构（耐圧構造）', '器件的耐压结构'),
    F('semiconductor', BROAD, '5F122', '电子器件 2（電子デバイス２）', '主题页只有标题，没有观点表'),
    F('semiconductor', BROAD, '5F081', '混合集成电路（Hybrid integrated circuits）', '混合集成电路，不限于半导体'),
    F('semiconductor', BROAD, '5F080', '三维集成电路（3D integrated circuits）', '三维集成'),
    F('semiconductor', BROAD, '5F064', '集成电路的设计与制造（DESIGN AND MANUFACTURE OF INTEGRATED CIRCUITS）', '设计与制造'),
    F('semiconductor', BROAD, '5F033', '半导体集成电路器件的内部配线（Internal circuitry in semiconductor integrated circuit devices）', '片内互连'),
    F('semiconductor', BROAD, '5F045', '气相生长，金属层除外（Vapor-phase growth）', '制造工艺'),
    F('semiconductor', BROAD, '5F058', '绝缘膜的形成（FORMATION OF INSULATING FILMS）', '制造工艺'),
    F('semiconductor', BROAD, '5F043', '湿法刻蚀（WET ETCHING）', '制造工艺'),
    F('semiconductor', BROAD, '5F004', '半导体的干法刻蚀（Dry etching of semiconductors）', '制造工艺'),
    F('semiconductor', BROAD, '5F042', '扩散（Diffusion）', '制造工艺'),
    F('semiconductor', BROAD, '5F054', '退火（Anneal）', '制造工艺'),
    F('semiconductor', BROAD, '5F032', '元件分离（ELEMENT SEPARATION）', '制造工艺'),
    F('semiconductor', BROAD, '5F152', '再结晶技术（RECRYSTALLISATION TECHNIQUES）', '制造工艺'),
    F('semiconductor', BROAD, '5F246', '半导体的露光处理（半導体の露光処理）', '制造工艺'),
    F('semiconductor', BROAD, '5F056', '电子束曝光（ELECTRON BEAM EXPOSURE）', '制造工艺'),
    F('semiconductor', BROAD, '5F157', '半导体的清洗、干燥（CLEANING OR DRYING SEMICONDUCTORS）', '制造工艺'),
    F('semiconductor', BROAD, '5F116', '晶圆等的制造（ウェハ等の製造）', '制造工艺'),
    F('semiconductor', BROAD, '5F063', '划片（DICING）', '制造工艺'),
    # the industry chain: testing, masks and lithography (not limited to semiconductors)
    F('semiconductor', CHAIN, '4M106', '半导体等的试验、测量（TESTING OR MEASURING OF SEMICONDUCTORS OR THE LIKE）', '产业链：测试'),
    F('semiconductor', CHAIN, '2G003', '各个半导体器件的试验（TESTING OF INDIVIDUAL SEMICONDUCTOR DEVICES）', '产业链：测试'),
    F('semiconductor', CHAIN, '2H195', '照相制版中的原稿准备与掩模（PREPARING PLATES AND MASK IN PHOTOMECHANICAL PROCESS）', '产业链：掩模版，不限于半导体'),
    F('semiconductor', CHAIN, '2H225', '光刻用材料（MATERIALS FOR PHOTOLITHOGRAPHY）', '产业链：光刻材料'),
    F('semiconductor', CHAIN, '2H196', '光敏聚合物及光刻胶处理（PHOTOSENSITIVE POLYMER AND PHOTORESIST PROCESSING）', '产业链：光刻胶'),
    F('semiconductor', CHAIN, '2H197', '对光敏材料的曝光与定位（EXPOSURE AND POSITIONING AGAINST PHOTORESIST PHOTOSENSITIVE MATERIALS）', '产业链：曝光'),
    # the fields
    F('finfet', BROAD, '5F140', '绝缘栅型场效应晶体管', '涵盖全部绝缘栅场效应管，不是 FinFET 专属'),
    F('cis', CORE, '4M118', '固体摄像元件（SOLID STATE IMAGE PICK-UP ELEMENTS）', '图像传感器本身'),
    F('cis', BROAD, '5F149', '受光元件（LIGHT-RECEIVING ELEMENTS）', '光敏元件，不限于图像传感器'),
    F('dram', CORE, '5F083AD', '5F083 的 AD 观点：DRAM', 'DRAM'),
    F('sram', CORE, '5F083BS', '5F083 的 BS 观点：SRAM', 'SRAM'),
    F('sram', CORE, '5B015', '静态随机存取存储器（Static random-access memory）', 'SRAM'),
    F('flash', CORE, '5F083EP', '5F083 的 EP 观点：EPROM 或 EEPROM 的结构', '闪存/EEPROM'),
    F('flash', BROAD, '5F101', '非易失性存储器（Non-volatile memory）', '非易失存储器，不分 NAND 与 NOR'),
    F('emerging_memory', CORE, '4M119', 'MRAM 或自旋存储技术（MRAM OR SPIN MEMORY TECHNIQUES）', 'MRAM'),
    F('emerging_memory', CORE, '5F083FR', '5F083 的 FR 观点：铁电存储器', 'FeRAM'),
    # packaging
    F('packaging', CORE, '5F037', '半导体或固态器件的组装件（Semiconductor or solid-state device assemblies）', '封装'),
    F('packaging', CORE, '5F034', '半导体或固态器件的贴装（Semiconductor or solid-state device mounting）', '贴装'),
    F('packaging', CORE, '5F035', '完整半导体或固态器件的支撑（Supporting of complete semiconductor or solid state devices）', '支撑'),
    F('packaging', CORE, '5F047', '芯片贴装（DIE BONDING）', '贴装'),
    F('packaging', CORE, '5F061', '半导体或固态器件的密封与被覆（ENCAPSULATION OF AND COATINGS FOR SEMICONDUCTOR OR SOLID STATE DEVICES）', '封装'),
    F('packaging', CORE, '4M109', '半导体或固态器件的密封、被覆结构与材料', '封装'),
    F('packaging', CORE, '5F144', '连接器、键合，芯片贴装除外（コネクタ・ボンディング（除ダイアタッチ））', '键合与凸点'),
    F('packaging', CORE, '5F142', 'LED 器件的封装（LED DEVICE PACKAGES）', '发光器件封装'),
    F('packaging', CORE, '5F066', '二极管、晶体管的引线框架（Diode and transistor lead frames）', '引线框架'),
    F('packaging', CORE, '5F067', '集成电路用引线框架（LEAD FRAMES FOR INTEGRATED CIRCUITS）', '引线框架'),
    F('advanced_packaging', CORE, '5F068', '芯片间配线（Wiring among chips）', '芯片间互连'),
    F('advanced_packaging', CORE, '5F080', '三维集成电路（3D integrated circuits）', '三维集成'),
    F('advanced_packaging', BROAD, '5F120', '晶圆等的键合、解键合（ウェハ等のボンディング・ディボンディング）', '晶圆键合'),
]
# ---- the new scheme, field by field: titles read in the official CPC schemes (H10B, H10D, H10W) and definitions
# (H10F); "BROAD" wherever the official title does not name the technology itself
NEW_DEVICE_RULES = [
    R('dram', CORE, 'classification', 'H10B12/', NEW, 'H10B 12/00 动态随机存储器（DRAM）器件（12/30 为 1T1C 单元，12/31 叠层电容，12/36 FinFET 晶体管等）', H10B, NEW_VERSION, 'high', 'DRAM 器件本身'),
    R('sram', CORE, 'classification', 'H10B10/', NEW, 'H10B 10/00 静态随机存储器（SRAM）器件', H10B, NEW_VERSION, 'high', 'SRAM 器件本身'),
    R('emerging_memory', CORE, 'classification', 'H10B51/', NEW, 'H10B 51/00 含铁电存储晶体管的铁电存储器（FeRAM）器件', H10B, NEW_VERSION, 'high', 'FeRAM 器件'),
    R('emerging_memory', CORE, 'classification', 'H10B53/', NEW, 'H10B 53/00 含铁电存储电容的铁电存储器（FeRAM）器件', H10B, NEW_VERSION, 'high', 'FeRAM 器件'),
    R('emerging_memory', CORE, 'classification', 'H10B61/', NEW, 'H10B 61/00 磁存储器器件（如 MRAM）', H10B, NEW_VERSION, 'high', 'MRAM 器件'),
    R('emerging_memory', CORE, 'classification', 'H10B63/', NEW, 'H10B 63/00 电阻变化存储器器件（如 ReRAM）', H10B, NEW_VERSION, 'high', 'ReRAM 器件'),
    R('nand', CORE, 'classification', 'H10B41/35', NEW, 'H10B 41/35 带单元选择晶体管，例如 NAND', H10B, NEW_VERSION, 'high', 'NAND 单元结构'),
    R('nand', CORE, 'classification', 'H10B41/41', NEW, 'H10B 41/41 存储区带单元选择晶体管，例如 NAND', H10B, NEW_VERSION, 'high', 'NAND'),
    R('nand', CORE, 'classification', 'H10B43/35', NEW, 'H10B 43/35 带单元选择晶体管，例如 NAND', H10B, NEW_VERSION, 'high', 'NAND（电荷俘获）'),
    R('nand', BROAD, 'classification', 'H10B41/20', NEW, 'H10B 41/20 浮栅 EEPROM 的三维布置', H10B, NEW_VERSION, 'high', '三维结构，多为 3D NAND，但标题未写 NAND'),
    R('nand', BROAD, 'classification', 'H10B41/23', NEW, 'H10B 41/23 源漏不同高度、倾斜沟道', H10B, NEW_VERSION, 'high', '三维结构，标题未写 NAND'),
    R('nand', BROAD, 'classification', 'H10B41/27', NEW, 'H10B 41/27 含垂直沟道部分，如 U 形沟道', H10B, NEW_VERSION, 'high', '三维结构，标题未写 NAND'),
    R('nand', BROAD, 'classification', 'H10B43/20', NEW, 'H10B 43/20 电荷俘获 EEPROM 的三维布置', H10B, NEW_VERSION, 'high', '三维结构，标题未写 NAND'),
    R('nand', BROAD, 'classification', 'H10B43/23', NEW, 'H10B 43/23 源漏不同高度、倾斜沟道', H10B, NEW_VERSION, 'high', '三维结构，标题未写 NAND'),
    R('nand', BROAD, 'classification', 'H10B43/27', NEW, 'H10B 43/27 含垂直沟道部分，如 U 形沟道', H10B, NEW_VERSION, 'high', '三维结构，标题未写 NAND'),
    R('flash', CORE, 'classification', 'H10B41/', NEW, 'H10B 41/00 浮栅 EEPROM 器件', H10B, NEW_VERSION, 'high', '闪存/EEPROM 器件（含 NAND 与 NOR）'),
    R('flash', CORE, 'classification', 'H10B43/', NEW, 'H10B 43/00 电荷俘获栅绝缘层 EEPROM 器件', H10B, NEW_VERSION, 'high', '闪存/EEPROM 器件（含 NAND 与 NOR）'),
    R('power', CORE, 'classification', 'H10D12/', NEW, 'H10D 12/00 场效应控制的双极器件，如绝缘栅双极晶体管（IGBT）', H10D, NEW_VERSION, 'high', 'IGBT 器件本身'),
    R('finfet', CORE, 'classification', 'H10D30/62', NEW, 'H10D 30/62 fin 场效应晶体管（FinFET）', H10D, NEW_VERSION, 'high', 'FinFET 器件'),
    R('finfet', CORE, 'classification', 'H10D30/024', NEW, 'H10D 30/024 FinFET 的制造或处理', H10D, NEW_VERSION, 'high', 'FinFET 制造'),
    R('gaa', CORE, 'classification', 'H10D30/501', NEW, 'H10D 30/501 叠层纳米线、纳米片或纳米带沟道的 FET', H10D, NEW_VERSION, 'high', 'GAA 器件'),
    R('gaa', CORE, 'classification', 'H10D30/019', NEW, 'H10D 30/019 叠层纳米线、纳米片或纳米带沟道 FET 的制造', H10D, NEW_VERSION, 'high', 'GAA 制造'),
    R('gaa', CORE, 'classification', 'H10D30/6735', NEW, 'H10D 30/6735 栅极完全环绕沟道（gate-all-around）', H10D, NEW_VERSION, 'high', 'GAA 器件'),
    R('cis', BROAD, 'classification', 'H10F30/', NEW, 'H10F 30/00 单个辐射敏感半导体器件（光电二极管、光电晶体管、光敏电阻）', CPC_DEFINITION.format(page='H10F'), NEW_VERSION, 'high', '光敏器件，不限于图像传感器'),
    R('cis', BROAD, 'classification', 'H10F77/', NEW, 'H10F 77/00 H10F 类器件的结构细节', CPC_DEFINITION.format(page='H10F'), NEW_VERSION, 'high', '光敏器件细节'),
    R('cis', BROAD, 'classification', 'H10D44/', NEW, 'H10D 44/00 电荷转移器件', CPC_DEFINITION.format(page='H10D'), NEW_VERSION, 'medium', 'CCD 等电荷转移器件，F-term 4M118 的 FI 覆盖范围含此组'),
    R('cis', BROAD, 'classification', 'H10K39/', NEW, 'H10K 39/00 含至少一个有机辐射敏感元件的集成器件或组装件（F-term 4M118 的 FI 覆盖范围含 39/32–39/34）', JPO_FI_PAGE.format(page='H10K') + '；' + FT_PAGE.format(lang='en', theme='4M118') + ' 的 FI 覆盖范围', NEW_VERSION, 'high', '有机图像传感器及含有机光敏元件的集成器件'),
    R('packaging', CORE, 'classification', 'H10W70/', NEW, 'H10W 70/00 封装基板；中介层；重布线层', H10W, NEW_VERSION, 'high', '封装'),
    R('packaging', CORE, 'classification', 'H10W72/', NEW, 'H10W 72/00 封装内的互连或连接件（凸点、键合线、贴装）', H10W, NEW_VERSION, 'high', '封装'),
    R('packaging', CORE, 'classification', 'H10W74/', NEW, 'H10W 74/00 封装材料与密封', H10W, NEW_VERSION, 'high', '封装'),
    R('packaging', CORE, 'classification', 'H10W76/', NEW, 'H10W 76/00 容器；填充物；密封件', H10W, NEW_VERSION, 'high', '封装'),
    R('packaging', CORE, 'classification', 'H10W78/', NEW, 'H10W 78/00 封装芯片的可拆卸支撑件', H10W, NEW_VERSION, 'high', '封装'),
    R('packaging', CORE, 'classification', 'H10W90/', NEW, 'H10W 90/00 封装构型（多芯片、层叠封装）', H10W, NEW_VERSION, 'high', '封装构型'),
    R('packaging', CORE, 'classification', 'H10W95/', NEW, 'H10W 95/00 其他封装工艺', H10W, NEW_VERSION, 'high', '封装工艺'),
    R('advanced_packaging', CORE, 'classification', 'H10W20/20', NEW, 'H10W 20/20 晶圆或基片内的互连，例如硅通孔（TSV）', H10W, NEW_VERSION, 'high', '硅通孔'),
    R('advanced_packaging', CORE, 'classification', 'H10W80/', NEW, 'H10W 80/00 芯片、晶圆或基片的直接键合（子组 80/301：键合技术，如混合键合）', H10W, NEW_VERSION, 'high', '直接键合（混合键合）'),
    R('advanced_packaging', CORE, 'classification', 'H10P10/', NEW, 'H10P 10/00 晶圆、基板或器件部分的键合', H10P, NEW_VERSION, 'high', '键合'),
    R('advanced_packaging', CORE, 'classification', 'H10W90/', NEW, 'H10W 90/00 封装构型（多芯片、层叠封装）', H10W, NEW_VERSION, 'high', '封装构型'),
    R('advanced_packaging', BROAD, 'classification', 'H10W70/', NEW, 'H10W 70/00 封装基板；中介层；重布线层', H10W, NEW_VERSION, 'high', '中介层/重布线层属于先进封装，但普通封装基板也在此组'),
]
# ---- the legacy scheme. Where each H01L main group went is the WIPO IPC's own record: the titles below are read in
# the IPC scheme of 2022.01 (the last edition before the transfer) and in the "transferred to" notes of its 2023.01 /
# 2025.01 / 2026.01 editions. Symbols that only the CPC had (H01L 29/785, 27/108, 21/823431 ...) are read in the CPC
# scheme and definition pages of 2021. Symbols whose official title names the technology are tier 1; the family that
# cannot separate it is tier 2.
IPC_BOTH = IPC_2022 + '；' + IPC_TRANSFER
IPC_H04N = IPC_2022 + ' 的 H04N.htm；' + IPC_TRANSFER
LEGACY_RULES = [
    # ---- semiconductor, main groups
    R('semiconductor', CORE, 'classification', 'H01L', OLD, 'H01L 半导体器件：器件各主组 27/00（共衬底上多个元件构成的器件，即集成电路）、29/00（整流、放大、振荡、开关用半导体器件）、'
      '31/00（对辐射敏感的器件）、33/00（发光器件）', IPC_BOTH + '；' + CPC_2021_DEFINITION, IPC_VERSION, 'high', '器件本身；制造、封装和其他固态器件的主组另列',
      excluded=('H01L21', 'H01L23', 'H01L24', 'H01L25', 'H01L35', 'H01L37', 'H01L39', 'H01L41', 'H01L43', 'H01L45', 'H01L47', 'H01L49', 'H01L51')),
    R('semiconductor', BROAD, 'classification', 'H01L21', OLD, 'H01L 21/00 适应于制造或处理半导体或固态器件及其部件的工艺或装置', H01L_SCHEME, H01L_VERSION, 'high', '制造工艺，不是器件本身'),
    R('semiconductor', BROAD, 'classification', 'H01L23', OLD, 'H01L 23/00 半导体或其他固态器件的细节（外壳、引线、冷却、互连）；IPC 2026.01 起迁入 H10W 各组',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '封装'),
    R('semiconductor', BROAD, 'classification', 'H01L25', OLD, 'H01L 25/00 由多个独立的半导体或其他固态器件组成的组装件；IPC 2026.01 起迁入 H10B/D/F/H/K 的集成器件组和 H10W 90/00',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '组装与封装'),
    R('semiconductor', CHAIN, 'classification', 'H01L35', OLD, 'H01L 35/00 由不同材料结构成的热电器件（塞贝克、珀尔帖效应）或热磁器件；IPC 2023.01 起迁入 H10N 10/00',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '产业链关联：热电器件不是半导体器件'),
    R('semiconductor', CHAIN, 'classification', 'H01L37', OLD, 'H01L 37/00 无结热电器件、热磁器件（能斯脱-厄廷豪森效应）；IPC 2023.01 起迁入 H10N 15/00',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '产业链关联：热电器件'),
    R('semiconductor', BROAD, 'classification', 'H01L39', OLD, 'H01L 39/00 超导器件；IPC 2023.01 起迁入 H10N 60/00', CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '固态器件，不是半导体器件'),
    R('semiconductor', CHAIN, 'classification', 'H01L41', OLD, 'H01L 41/00 压电、电致伸缩、磁致伸缩器件；IPC 2023.01 起迁入 H10N 30/00、35/00',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '产业链关联'),
    R('semiconductor', BROAD, 'classification', 'H01L43', OLD, 'H01L 43/00 利用伽伐尼磁或类似磁效应的器件（含霍尔器件）；IPC 2023.01 起迁入 H10N 50/00、52/00',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H01L45', OLD, 'H01L 45/00 无势垒或表面势垒的固态器件（介质三极管、奥夫辛斯基效应器件）；IPC 2023.01 起迁入 H10N 70/10',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H01L47', OLD, 'H01L 47/00 体负阻效应器件（如耿氏器件）；IPC 2023.01 起迁入 H10N 80/10',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H01L49', OLD, 'H01L 49/00 其他组未包含的固态器件（含薄膜、厚膜器件）；IPC 2023.01 起迁入 H10N 97/00',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '固态器件'),
    R('semiconductor', BROAD, 'classification', 'H01L51', OLD, 'H01L 51/00 以有机材料为有源部分的固态器件；IPC 2023.01 起迁入 H10K',
      CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', '有机器件'),
    # ---- semiconductor, the memory and image-sensor groups of the legacy scheme
    R('semiconductor', BROAD, 'classification', 'G11C11/34', OLD, 'G11C 11/34 用半导体器件的数字存储器', G11C_SCHEME, LEGACY_VERSION, 'high', '旧体系存储器电路'),
    R('semiconductor', BROAD, 'classification', 'G11C11/35', OLD, 'G11C 11/35 耗尽层电荷存储，例如电荷耦合器件', G11C_SCHEME, LEGACY_VERSION, 'high', '旧体系存储器电路'),
    R('semiconductor', BROAD, 'classification', 'G11C11/40', OLD, 'G11C 11/40 用晶体管的数字存储器', G11C_SCHEME, LEGACY_VERSION, 'high', '旧体系存储器电路'),
    R('semiconductor', BROAD, 'classification', 'G11C11/41', OLD, 'G11C 11/41 正反馈静态单元（不需刷新）', G11C_SCHEME, LEGACY_VERSION, 'high', '旧体系存储器电路'),
    R('semiconductor', BROAD, 'classification', 'G11C11/56', OLD, 'G11C 11/56 有两个以上稳定态的存储元件（电压、电流、相位、频率的台阶表示）', G11C_SCHEME, LEGACY_VERSION, 'high', '旧体系存储器；其下是浮栅、电荷俘获、铁电、相变等'),
    R('semiconductor', BROAD, 'classification', 'G11C16/', OLD, 'G11C 16/00 可擦可编程只读存储器', G11C_SCHEME, LEGACY_VERSION, 'high', '旧体系存储器电路'),
    R('semiconductor', BROAD, 'classification', 'G11C5/02', OLD, 'G11C 5/02 存储元件的布置，例如矩阵阵列', G11C_SCHEME, LEGACY_VERSION, 'high', '旧体系存储器电路'),
    R('semiconductor', BROAD, 'classification', 'G11C7/10', OLD, 'G11C 7/10 输入输出数据接口安排（接口电路、缓冲器）', G11C_SCHEME, LEGACY_VERSION, 'high', '旧体系存储器电路'),
    R('semiconductor', BROAD, 'classification', 'H04N5/33', OLD, 'H04N 5/33 红外辐射的变换', IPC_H04N, IPC_VERSION, 'high', '旧体系：辐射变换，是图像传感器各组的上位链之一'),
    R('semiconductor', BROAD, 'classification', 'H04N3/15', OLD, 'H04N 3/15 图像传感器的扫描细节（旧号）', CPC_2021_DEFINITION + '中 H01L 27/14609 的定义', CPC_2021_VERSION, 'medium',
      '旧体系图像传感器；符号自身的标题未读到，依据是 CPC 官方定义里对它的引述'),
    # ---- CIS, legacy
    R('cis', CORE, 'classification', 'H01L27/146', OLD, 'H01L 27/146 图像传感器结构（Imager structures）', IPC_BOTH, IPC_VERSION, 'high', '图像传感器结构本身；IPC 2025.01 起迁入 H10F 39/12、39/18'),
    R('cis', CORE, 'classification', 'H01L27/148', OLD, 'H01L 27/148 电荷耦合图像传感器（Charge coupled imagers）', IPC_BOTH, IPC_VERSION, 'high', 'CCD 图像传感器；IPC 2025.01 起迁入 H10F 39/15'),
    R('cis', BROAD, 'classification', 'H01L27/144', OLD, 'H01L 27/144 受辐射控制的器件（Devices controlled by radiation）', IPC_BOTH, IPC_VERSION, 'high', '辐射控制器件，不限于图像传感器；IPC 2025.01 起迁入 H10F 39/10'),
    R('cis', CORE, 'classification', 'H04N5/369', OLD, 'H04N 5/369 固体图像传感器的架构及其相关电路', IPC_H04N, IPC_VERSION, 'high', '图像传感器架构；IPC 2023.01 起迁入 H04N 25/70–25/709、25/79'),
    R('cis', CORE, 'classification', 'H04N5/374', OLD, 'H04N 5/374 寻址型传感器，例如 MOS 或 CMOS 传感器', IPC_H04N, IPC_VERSION, 'high', 'CMOS 图像传感器；IPC 2023.01 起迁入 H04N 25/76–25/768'),
    R('cis', CORE, 'classification', 'H04N5/3745', OLD, 'H04N 5/3745 像素内或一组像素上附加元件，例如存储器、模数转换器', IPC_H04N, IPC_VERSION, 'high', '像素电路；IPC 2023.01 起迁入 H04N 25/77–25/778'),
    R('cis', CORE, 'classification', 'H04N5/378', OLD, 'H04N 5/378 读出电路，例如相关双采样电路、输出放大器或模数转换器', IPC_H04N, IPC_VERSION, 'high', '读出电路；IPC 2023.01 起迁入 H04N 25/75、25/78'),
    R('cis', BROAD, 'classification', 'H04N5/335', OLD, 'H04N 5/335 使用固体图像传感器 [SSIS]', IPC_H04N, IPC_VERSION, 'high', '固体图像传感器各组之上；IPC 2023.01 起迁入 H04N 25/00'),
    R('cis', BROAD, 'classification', 'H04N5/341', OLD, 'H04N 5/341 通过控制扫描电路从图像传感器提取像素数据', IPC_H04N, IPC_VERSION, 'high', 'IPC 2023.01 起迁入 H04N 25/40、25/47'),
    R('cis', BROAD, 'classification', 'H04N5/345', OLD, 'H04N 5/345 部分读取图像传感器阵列', IPC_H04N, IPC_VERSION, 'high', 'IPC 2023.01 起迁入 H04N 25/44–25/447'),
    R('cis', BROAD, 'classification', 'H04N5/353', OLD, 'H04N 5/353 积分时间的控制', IPC_H04N, IPC_VERSION, 'high', 'IPC 2023.01 起迁入 H04N 25/53–25/535'),
    R('cis', BROAD, 'classification', 'H04N5/355', OLD, 'H04N 5/355 动态范围的控制', IPC_H04N, IPC_VERSION, 'high', 'IPC 2023.01 起迁入 H04N 25/57–25/59'),
    R('cis', BROAD, 'classification', 'H04N5/357', OLD, 'H04N 5/357 噪声处理，例如检测、校正、降低或去除噪声', IPC_H04N, IPC_VERSION, 'high', 'IPC 2023.01 起迁入 H04N 25/60–25/618'),
    R('cis', BROAD, 'classification', 'H04N3/15', OLD, 'H04N 3/15 图像传感器的扫描细节（旧号）', CPC_2021_DEFINITION + '中 H01L 27/14609 的定义', CPC_2021_VERSION, 'medium',
      '旧体系图像传感器；符号自身的标题未读到，依据是 CPC 官方定义里对它的引述'),
    R('cis', BROAD, 'classification', 'G11C11/35', OLD, 'G11C 11/35 耗尽层电荷存储，例如电荷耦合器件', G11C_SCHEME, LEGACY_VERSION, 'high', 'CCD'),
    # ---- DRAM, SRAM, NAND, flash and the newer memories, legacy. G11C titles are read in the official G11C scheme; the
    # H01L 27/1xx structure groups in the IPC scheme (2017.01) with their transfer notes.
    R('dram', CORE, 'classification', 'H01L27/108', OLD, 'H01L 27/108 动态随机存取存储器结构（Dynamic random access memory structures）', IPC_BOTH, IPC_VERSION, 'high', 'DRAM 结构本身；IPC 2023.01 起迁入 H10B 12/00'),
    R('dram', CORE, 'classification', 'H01L27/1023', OLD, 'H01L 27/1023 双极型动态随机存取存储器结构', CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', 'DRAM 结构；IPC 2023.01 起迁入 H10B 12/10'),
    R('dram', CORE, 'classification', 'G11C11/401', OLD, 'G11C 11/401 形成需要刷新或电荷再生的单元，即动态单元', G11C_SCHEME, LEGACY_VERSION, 'high', 'DRAM 电路'),
    R('dram', CORE, 'classification', 'G11C11/404', OLD, 'G11C 11/404 每单元一个电荷转移栅（如 MOS 晶体管）', G11C_SCHEME, LEGACY_VERSION, 'high', '动态单元电路'),
    R('dram', CORE, 'classification', 'G11C11/406', OLD, 'G11C 11/406 刷新或电荷再生周期的管理或控制', G11C_SCHEME, LEGACY_VERSION, 'high', 'DRAM 电路'),
    R('dram', CORE, 'classification', 'G11C11/407', OLD, 'G11C 11/407… 场效应型存储单元的辅助电路', G11C_SCHEME, LEGACY_VERSION, 'medium', '动态单元电路'),
    R('dram', BROAD, 'classification', 'G11C11/34', OLD, 'G11C 11/34 用半导体器件的数字存储器', G11C_SCHEME, LEGACY_VERSION, 'high', '半导体存储器总类（不含 11/35 电荷耦合器件）', excluded=('G11C11/35',)),
    R('dram', BROAD, 'classification', 'G11C11/40', OLD, 'G11C 11/40 用晶体管的数字存储器', G11C_SCHEME, LEGACY_VERSION, 'high', '存储器电路'),
    R('sram', CORE, 'classification', 'H01L27/11', OLD, 'H01L 27/11 静态随机存取存储器结构（Static random access memory structures）', IPC_BOTH, IPC_VERSION, 'high', 'SRAM 结构本身；IPC 2023.01 起迁入 H10B 10/00'),
    R('sram', CORE, 'classification', 'H01L27/1025', OLD, 'H01L 27/1025 双极型静态存储单元结构', CPC_2021_DEFINITION + '；' + IPC_TRANSFER, IPC_VERSION, 'high', 'SRAM 结构；IPC 2023.01 起迁入 H10B 10/10'),
    R('sram', CORE, 'classification', 'G11C11/41', OLD, 'G11C 11/41 形成正反馈静态单元，即不需刷新或电荷再生的单元', G11C_SCHEME, LEGACY_VERSION, 'high', 'SRAM 电路'),
    R('sram', CORE, 'classification', 'G11C11/411', OLD, 'G11C 11/411 只用双极晶体管', G11C_SCHEME, LEGACY_VERSION, 'high', 'SRAM 电路'),
    R('sram', CORE, 'classification', 'G11C11/412', OLD, 'G11C 11/412 只用场效应晶体管', G11C_SCHEME, LEGACY_VERSION, 'high', 'SRAM 电路'),
    R('nand', CORE, 'classification', 'H01L27/11524', OLD, 'H01L 27/11524 带单元选择晶体管，例如 NAND（浮栅）', IPC_BOTH, IPC_VERSION, 'high', 'NAND 结构本身；IPC 2023.01 起迁入 H10B 41/35'),
    R('nand', CORE, 'classification', 'H01L27/11529', OLD, 'H01L 27/11529 存储区带单元选择晶体管，例如 NAND', IPC_BOTH, IPC_VERSION, 'high', 'NAND 结构本身；IPC 2023.01 起迁入 H10B 41/41'),
    R('nand', CORE, 'classification', 'H01L27/1157', OLD, 'H01L 27/1157 带单元选择晶体管，例如 NAND（电荷俘获）', IPC_BOTH, IPC_VERSION, 'high', 'NAND 结构本身；IPC 2023.01 起迁入 H10B 43/35'),
    R('nand', BROAD, 'classification', 'G11C16/0483', OLD, 'G11C 16/0483 包含多个存储晶体管串联的单元', G11C_SCHEME, LEGACY_VERSION, 'high', '官方标题未写 NAND，结构上即 NAND 串'),
    R('flash', CORE, 'classification', 'H01L27/11517', OLD, 'H01L 27/11517 带浮栅', IPC_BOTH, IPC_VERSION, 'high', '浮栅闪存/EEPROM 结构；IPC 2023.01 起迁入 H10B 41/00'),
    R('flash', CORE, 'classification', 'H01L27/11563', OLD, 'H01L 27/11563 带电荷俘获栅绝缘层，例如 MNOS 或 NROM', IPC_BOTH, IPC_VERSION, 'high', '电荷俘获闪存/EEPROM；IPC 2023.01 起迁入 H10B 43/00'),
    R('flash', BROAD, 'classification', 'H01L27/115', OLD, 'H01L 27/115 电可编程只读存储器及其多步制造方法', IPC_BOTH, IPC_VERSION, 'high', '整组，含浮栅、电荷俘获和铁电各组；IPC 2023.01 起迁入 H10B 69/00'),
    R('flash', CORE, 'classification', 'G11C11/5621', OLD, 'G11C 11/5621 浮栅电荷存储', G11C_SCHEME, LEGACY_VERSION, 'high', '浮栅闪存/EEPROM，含 NAND 与 NOR'),
    R('flash', CORE, 'classification', 'G11C11/5671', OLD, 'G11C 11/5671 绝缘体中的电荷俘获', G11C_SCHEME, LEGACY_VERSION, 'high', '电荷俘获闪存/EEPROM'),
    R('flash', CORE, 'classification', 'G11C16/04', OLD, 'G11C 16/04 可变阈值晶体管，如 FAMOS', G11C_SCHEME, LEGACY_VERSION, 'high', '浮栅类存储器电路'),
    R('flash', CORE, 'classification', 'G11C16/', OLD, 'G11C 16/00 可擦可编程只读存储器', G11C_SCHEME, LEGACY_VERSION, 'high', 'EPROM/EEPROM 电路'),
    R('flash', BROAD, 'classification', 'G11C11/5628', OLD, 'G11C 11/5628 编程或写入电路、数据输入电路', G11C_SCHEME, LEGACY_VERSION, 'high', '闪存电路'),
    R('flash', BROAD, 'classification', 'G11C11/5635', OLD, 'G11C 11/5635 擦除电路', G11C_SCHEME, LEGACY_VERSION, 'high', '闪存电路'),
    R('flash', BROAD, 'classification', 'G11C11/5642', OLD, 'G11C 11/5642 感测或读出电路、数据输出电路', G11C_SCHEME, LEGACY_VERSION, 'high', '闪存电路'),
    R('emerging_memory', CORE, 'classification', 'H01L27/11502', OLD, 'H01L 27/11502 带铁电存储电容', IPC_BOTH, IPC_VERSION, 'high', 'FeRAM 结构；IPC 2023.01 起迁入 H10B 53/00'),
    R('emerging_memory', CORE, 'classification', 'H01L27/11585', OLD, 'H01L 27/11585 栅电极含一层起铁电存储作用的材料（MFS、MFMIS）', IPC_BOTH, IPC_VERSION, 'high', 'FeRAM 结构；IPC 2023.01 起迁入 H10B 51/00'),
    R('emerging_memory', CORE, 'classification', 'G11C11/5657', OLD, 'G11C 11/5657 铁电存储元件', G11C_SCHEME, LEGACY_VERSION, 'high', 'FeRAM'),
    R('emerging_memory', CORE, 'classification', 'G11C11/5614', OLD, 'G11C 11/5614 导电桥接 RAM（CBRAM）或可编程金属化单元（PMC）', G11C_SCHEME, LEGACY_VERSION, 'high', 'CBRAM/PMC'),
    R('emerging_memory', CORE, 'classification', 'G11C11/5678', OLD, 'G11C 11/5678 非晶/晶相变存储元件', G11C_SCHEME, LEGACY_VERSION, 'high', '相变存储器'),
    R('emerging_memory', CORE, 'classification', 'G11C11/5685', OLD, 'G11C 11/5685 金属氧化物存储材料（如钙钛矿）的存储元件', G11C_SCHEME, LEGACY_VERSION, 'high', 'ReRAM'),
    R('emerging_memory', CORE, 'classification', 'G11C11/5607', OLD, 'G11C 11/5607 磁存储元件', G11C_SCHEME, LEGACY_VERSION, 'high', '磁存储器（MRAM）'),
    # ---- FinFET and GAA, legacy: CPC-only symbols whose official title names the structure (CPC 2021.02). Three symbols
    # first taken for FinFET / GAA were dropped after reading their titles: H01L 29/66545 is a replacement-gate process,
    # 29/0673 the orientation of semiconductor regions, 29/78696 the channel structure of thin-film transistors.
    R('finfet', CORE, 'classification', 'H01L29/785', OLD, 'H01L 29/785 沟道在半导体本体竖直侧壁内呈水平电流流动，例如 FinFET、MuGFET', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', 'FinFET 器件本身'),
    R('finfet', CORE, 'classification', 'H01L29/66795', OLD, 'H01L 29/66795 电流在半导体本体竖直侧壁内水平流动，例如 FinFET、MuGFET', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', 'FinFET 器件本身'),
    R('finfet', CORE, 'classification', 'H01L21/823431', OLD, 'H01L 21/823431 竖直侧壁水平电流晶体管（FinFET、MuGFET）的特定制造方法', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', 'FinFET 制造'),
    R('finfet', CORE, 'classification', 'H01L21/823821', OLD, 'H01L 21/823821 竖直侧壁水平电流晶体管（FinFET、MuGFET）的特定制造方法（互补场效应晶体管之下）', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', 'FinFET 制造'),
    R('finfet', CORE, 'classification', 'H01L27/0886', OLD, 'H01L 27/0886 含竖直侧壁水平电流晶体管（FinFET、MuGFET）的集成电路', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', '含 FinFET 的集成电路'),
    R('finfet', CORE, 'classification', 'H01L27/0924', OLD, 'H01L 27/0924 含竖直侧壁水平电流晶体管（FinFET、MuGFET）的互补 MIS 场效应晶体管集成电路', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', '含 FinFET 的集成电路'),
    R('gaa', CORE, 'classification', 'H01L29/42392', OLD, 'H01L 29/42392 完全环绕沟道，例如 gate-all-around', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', '环栅器件本身'),
    R('gaa', CORE, 'classification', 'H01L29/775', OLD, 'H01L 29/775 一维载流子气体沟道，例如量子线场效应晶体管', IPC_BOTH, IPC_VERSION, 'high', '纳米线沟道器件；IPC 2025.01 起迁入 H10D 30/43'),
    R('gaa', BROAD, 'classification', 'H01L29/0669', OLD, 'H01L 29/0669 半导体体为纳米线或纳米管', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', '纳米线形的半导体体，标题未写环栅'),
    # ---- power, legacy
    R('power', BROAD, 'classification', 'H01L29/739', OLD, 'H01L 29/739 双极晶体管中受场效应控制的，例如双极静电感应晶体管', IPC_BOTH, IPC_VERSION, 'high', 'IPC 2025.01 起迁入 H10D 12/00（IGBT）；标题未写 IGBT'),
    # ---- packaging, legacy
    R('packaging', CORE, 'classification', 'H01L23/', OLD, 'H01L 23/00 半导体或其他固态器件的细节（外壳、引线、封装、散热）', H01L_SCHEME, H01L_VERSION, 'high', '封装'),
    R('packaging', CORE, 'classification', 'H01L25/', OLD, 'H01L 25/00 由多个半导体或其他固态器件组成的组装件', H01L_SCHEME, H01L_VERSION, 'high', '组装与封装'),
    R('packaging', CORE, 'classification', 'H01L21/60', OLD, 'H01L 21/60 连接引线或其他导电构件，用于器件工作时引入或引出电流', IPC_2022, IPC_VERSION, 'high', '引线键合、贴装'),
    R('packaging', CORE, 'classification', 'H01L24/', NEW, 'H01L 24/00 连接或断开半导体或固态本体的安排及其方法（2019 年起）', H01L_SCHEME, H01L_VERSION, 'high', '键合、连接'),
    R('advanced_packaging', CORE, 'classification', 'H01L23/481', OLD, 'H01L 23/481 内部引线连接，例如过孔连接、穿通结构', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', '过孔/穿通连接；IPC 2026.01 起迁入 H10W 20/40–20/49、70/60–72/00'),
    R('advanced_packaging', CORE, 'classification', 'H01L21/76898', OLD, 'H01L 21/76898 器件内元件间的互连（21/768）形成于半导体基片之中', CPC_2021_SCHEME, CPC_2021_VERSION, 'high', '穿过基片的互连，即硅通孔的制造'),
    R('advanced_packaging', CORE, 'classification', 'H01L24/80', NEW, 'H01L 24/80 用附着在或形成于待连接表面上的键合手段连接半导体或固态本体（2015 年起）', H01L_SCHEME, H01L_VERSION, 'high', '键合'),
    R('advanced_packaging', BROAD, 'classification', 'H01L23/498', OLD, 'H01L 23/498 绝缘基板上的引线或引线框架，如芯片载体；组件之间的引线框架互连', H01L_SCHEME, H01L_VERSION, 'high', '封装基板与引线框架：先进封装与普通封装都在此'),
    R('advanced_packaging', BROAD, 'classification', 'H01L23/538', OLD, 'H01L 23/538 多个半导体芯片之间的互连结构，形成于绝缘基板上或基板内', H01L_SCHEME, H01L_VERSION, 'high', '封装基板上的芯片间互连'),
    R('advanced_packaging', BROAD, 'classification', 'H01L25/065', OLD, 'H01L 25/065 所述器件为 H01L 27/00 那一类的器件（集成电路类器件的组装件）', IPC_BOTH, IPC_VERSION, 'high', '集成电路类器件的组装；普通多芯片封装也在'),
]
# FI is written in IPC symbols, so the ``classification`` rules match FI codes as well; no rule of its own is needed.
RULES += NEW_DEVICE_RULES + LEGACY_RULES + USPC_RULES + FTERM_RULES

CFA = 'Arrangement of colour filter arrays [CFA]; Filter mosaics'
CIS_DIRECTION_CODES = {  # direction -> [(prefix, official title of the symbol)]: a direction is read from a code only where
    # the code's own title says it. Read in the CPC scheme pages of H10F, H04N and H10W (USPTO site) on 2026-12-11.
    'cis_bsi': [('H10F39/199', 'Back-illuminated image sensors')],
    'cis_stacked': [('H04N25/79', 'Arrangements of circuitry being divided between different or multiple substrates, chips or '
                                  'circuit boards, e.g. stacked image sensors')],
    # what the industry calls hybrid bonding is direct bonding; 80/301 names it: { Bonding techniques, e.g. hybrid bonding }
    'cis_hybrid_bonding': [('H10W80/', 'H10W 80/00 Direct bonding of chips, wafers or substrates')],
    'cis_cfa': [('H10F39/8053', 'Colour filters'), ('H04N25/11', CFA),
                ('H04N25/134', CFA + ' / characterised by the spectral characteristics of the filter elements / based on three '
                                      'different wavelength filter elements'),
                ('H04N25/135', CFA + ' / characterised by the spectral characteristics of the filter elements / based on four or '
                                      'more different wavelength filter elements')],
    'cis_microlens': [('H10F39/8063', 'Microlenses')],
    'cis_shared': [('H10F39/813', 'Electronic components shared by multiple pixels, e.g. one amplifier shared by two pixels'),
                   ('H04N25/778', 'Pixel circuitry, e.g. memories, A/D converters, pixel amplifiers, shared circuits or shared '
                                  'components / comprising amplifiers shared between a plurality of pixels, i.e. at least one part '
                                  'of the amplifier must be on the sensor array itself')],
    'cis_rgb_ir': [('H04N25/131', CFA + ' / characterised by the spectral characteristics of the filter elements / including '
                                      'elements passing infrared wavelengths')],
    'cis_spad': [('H04N25/773', 'Pixel circuitry, e.g. memories, A/D converters, pixel amplifiers, shared circuits or shared '
                                'components / comprising photon counting circuits, e.g. single photon detection [SPD] or single '
                                'photon avalanche diodes [SPAD]')],
    'cis_ois': [('H04N23/68', 'for stable pick-up of the scene, e.g. compensating for camera body vibrations')],
    'cis_isp': [('H04N25/75', 'Circuitry for providing, modifying or processing image signals from the pixel array'),
                ('H04N23/84', 'Camera processing pipelines; Components thereof / for processing colour signals')],
}
CIS_DIRECTION_CODE_SOURCE = dict(  # basis, version and confidence of the direction codes, written next to each of them
    basis='CPC 官方分类表（USPTO，cpc-H10F.html、cpc-H04N.html、cpc-H10W.html）', version='CPC 2026-02', confidence='high')
# Codes whose title was read and found too broad for the direction they first seemed to name; the direction is read from
# the keyword alone: H10F 39/807 "Pixel isolation structures" (not only deep-trench isolation), H04N 25/10 "for transforming
# different wavelengths into image signals", H04N 23/687 "by shifting the lens or sensor position" (image stabilisation, not
# a voice-coil motor), and for a floating diffusion shared by several pixels H10F 39/813 / H04N 25/778 (any component shared
# by pixels, given their own direction as ``cis_shared``).
KEYWORD_RULES = [  # (field, field the document must already be in ('*' = anywhere), keyword column, tier)
    ('semiconductor', '*', 'kw_semiconductor', BROAD),
    ('cis', '*', 'kw_cis', BROAD),
    ('dram', '*', 'kw_dram', BROAD),
    ('nand', 'flash', 'kw_nand', BROAD),
    ('finfet', '*', 'kw_finfet', BROAD),
    # "nanowire", "nanosheet" and "power module" name many things that are not semiconductor devices: the term only
    # counts for a document that is a semiconductor candidate by a code or by the words semiconductor / integrated circuit
    ('gaa', 'semiconductor', 'kw_gaa', BROAD),
    ('sram', '*', 'kw_sram', BROAD),
    ('emerging_memory', '*', 'kw_emerging_memory', BROAD),
    ('power', 'semiconductor', 'kw_power', BROAD),
    ('advanced_packaging', 'packaging', 'kw_packaging', BROAD),
    ('semiconductor', '*', 'kw_equipment', CHAIN), ('semiconductor', '*', 'kw_materials', CHAIN),
    ('semiconductor', '*', 'kw_eda', CHAIN), ('semiconductor', '*', 'kw_testing', CHAIN),
    # storage controllers and solid-state drives are the chain of NAND flash, not of DRAM (the same terms cover both)
    ('nand', '*', 'kw_memory_controller', CHAIN),
    ('cis', 'cis', 'kw_cis_ois', CHAIN), ('cis', 'cis', 'kw_cis_vcm', CHAIN), ('cis', 'cis', 'kw_cis_isp', CHAIN),
]


def indexed(rules=None):
    """Rules grouped by (scheme, first four characters of the prefix): what ``match`` needs."""
    buckets = {}
    for rule in rules or RULES:
        buckets.setdefault((rule['scheme'], rule['prefix'][:4]), []).append(rule)
    return buckets


def match(scheme, code, buckets):
    """Rules that a code of ``scheme`` (ipc / cpc / fi / fterm / uspc) satisfies, in rule-table order."""
    scheme = 'classification' if scheme in ('ipc', 'cpc', 'fi') else scheme
    hits = []
    for rule in buckets.get((scheme, code[:4]), []):
        if code.startswith(rule['prefix']) and not any(code.startswith(item) for item in rule['excluded']):
            hits.append(rule)
    return hits


def load(con):
    """Write the rules into the ``rules`` table, the keyword rules included (scheme = 'keyword')."""
    rows = [(index, rule['field'], rule['tier'], rule['scheme'], rule['prefix'], rule['era'], rule['title'], ';'.join(rule['excluded']),
             rule['basis'], rule['version'], rule['confidence'], rule['scope']) for index, rule in enumerate(RULES, 1)]
    rows += [(len(rows) + index, field, tier, 'keyword', f"{base} + {column}", KEYWORD, f'英文标题或摘要命中 {column}',
              '', '主题词规则：分类号分不开的对象用主题词补充', 'profile/extract.py KEYWORDS（2026-12-11）', 'medium',
              f'{"任意文献" if base == "*" else f"已属于“{base}”领域"}；只查英文标题和摘要')
             for index, (field, base, column, tier) in enumerate(KEYWORD_RULES, 1)]
    con.execute("""CREATE OR REPLACE TABLE rules (rule_id INTEGER, field VARCHAR, tier INTEGER, scheme VARCHAR, prefix VARCHAR, era VARCHAR,
                   title VARCHAR, excluded VARCHAR, basis VARCHAR, version VARCHAR, confidence VARCHAR, scope VARCHAR)""")
    con.executemany('INSERT INTO rules VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows)
    return rows


def code_catalog(con):
    """Distinct codes per scheme with the number of documents carrying them."""
    parts = [f"SELECT '{scheme}' AS scheme, unnest({column}) AS code FROM docs" for scheme, column in
             [('ipc', 'ipc_codes'), ('cpc', 'cpc_codes'), ('uspc', 'uspc_codes'), ('fi', 'fi_codes'), ('fterm', 'fterm_codes')]]
    con.execute('CREATE OR REPLACE TABLE code_catalog AS SELECT scheme, code, count(*) AS documents FROM ('
                + ' UNION ALL '.join(parts) + ') GROUP BY 1, 2')
    return con.execute('SELECT scheme, code FROM code_catalog').fetchall()
