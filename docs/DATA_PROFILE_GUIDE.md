# 全球专利数据库数据画像（`profile`）

对本地原始 Parquet（`patents-public-data.patents.publications`，14,413 个分片、618.8 GiB）做一次数据画像。**全部计算在本地 DuckDB 上完成，不向 BigQuery 提交任何查询，不修改、不删除原始文件。** 筛选规则的依据读的是官方分类网页（USPTO、J-PlatPat、WIPO 的小页面，合计约 30 MB），没有下载任何专利数据。

## 怎么跑

```bash
cd <仓库目录>
PY=.venv/bin/python
ROOT=/mnt/backup/patents-public-data

$PY -m patent_collector profile sizes      --root $ROOT                     # 各字段实际压缩存储容量：只读 Parquet 页脚，几秒
$PY -m patent_collector profile extract    --root $ROOT --threads 10 --memory-gb 10   # 唯一一遍全表扫描，约 50 分钟
$PY -m patent_collector profile titleindex --root $ROOT --sample-every 36    # 在抽样分片上建标题摘要索引原型并测容量、性能
$PY -m patent_collector profile rules      --root $ROOT                     # 筛选规则 → 各领域、各层级的候选文献
$PY -m patent_collector profile stats      --root $ROOT                     # 全部统计表（CSV）
$PY -m patent_collector profile report     --root $ROOT                     # JSON 数据画像 + Markdown 报告
# 或一次跑完：
$PY -m patent_collector profile all        --root $ROOT
```

输出都在 `$ROOT/profile/`：`csv/`（统计表）、`data_profile.json`、`REPORT.md`、`profile.log`、`resources.json`（各步骤的内存峰值、用时、扫描字节、临时文件峰值）、`profile.duckdb`（索引库：抽取完约 24 GiB，加上规则和统计的中间表约 27 GiB）。

## 索引库里有什么

`profile.duckdb` 的 `docs` 表每行一篇文献（173,516,400 行）：

- **定位信息**：`shard`（原始 Parquet 文件名）、`row_group`（文件内的行组编号）、`row_in_group`（组内行号），都从 0 起。按公开号取全文不用扫全库：

  ```python
  import duckdb, pyarrow.parquet as pq
  con = duckdb.connect("/mnt/backup/patents-public-data/profile/profile.duckdb", read_only=True)
  shard, group, row = con.execute(
      "SELECT shard, row_group, row_in_group FROM docs WHERE publication_number = ?", ["US-2020216669-A1"]).fetchone()
  table = pq.ParquetFile(f"/mnt/backup/patents-public-data/publications/20261210T125728Z/{shard}") \
      .read_row_group(group, columns=["claims_localized", "description_localized"])
  claims, description = table.column("claims_localized")[row], table.column("description_localized")[row]
  ```

- **著录项**：公开号、申请号、国家、文献种类、申请种类、同族号、公开/申请/授权/优先权日期、申请人（规范化名称、国别）。
- **分类号**：IPC、CPC（含“发明性”CPC）、FI、F-term、USPC，每个文献一个去重后的列表。
- **文本情况**（标题、摘要、权利要求、说明书各一组）：是否有非空字符串（`nonblank_*`，验收口径）、是否有有效文本（`has_*`，非空白）、是否有英文（`en_*`）、条目数、语言列表、各语言的字符数、总字符数、英文标题/摘要的字符数、截断标志。判断全文是否完整看字符数和截断标志；判断原文还是翻译看语言列表与公开国。
- **每个字段“是否有值”**（`*_present`），以及标量字段“是否为空”（`*_blank`）。验收的 DuckDB 统计就是从这些列算的。
- **主题词标记**（`kw_*`）：英文标题和摘要里是否出现半导体、DRAM、NAND、FinFET、GAA、封装、设备、材料、设计工具、测试等说法，以及 CIS 各方向（BSI、DTI、CFA、SPAD、堆叠、混合键合…）和 OIS、VCM、ISP。

## 为什么要抽取一遍

直接在 618.8 GiB 上做统计，每张表都要重新扫全部或大部分数据；验收的五项 DuckDB 统计直接算就用了 31 分钟、读了约 2 TiB。`extract` 只扫一遍，把上面这些写进索引库，之后所有统计只读这个库。验收重跑时，如果索引库里恰好是同一批分片的完整抽取，`full-export verify` 的 DuckDB 统计直接从索引库算，口径不变。

## 分批与续跑

`extract` 每批 150 个分片。一批的数据和它在 `extract_batches` 里的记录在**同一个事务**里提交，而且记录是在核对“插入的行数 = Parquet 页脚宣布的行数”之后才写的，所以中断后重跑总是从最后提交的一批接着来，不会重复入库，也不会漏掉分片。启动时把分片集指纹和查询指纹记进 `extract_meta`；续跑前核对批次日志是连续的、索引库的行数与日志一致，对不上就拒绝续跑（`--restart` 才从头开始）。

## 口径

- **有效文本**：至少一个语言条目含非空白字符。空字符串、空数组、纯空白都不算。**全文齐全** = 权利要求和说明书都有效。
- **文献数**按公开号计；**同族数**按 Google 的 `family_id` 去重（基于优先权的窄同族，不是 INPADOC 扩展同族）。
- **公开年份**取 `publication_date` 的年份；缺失记为 `(unknown)`。**文献种类**是各局原始的 `kind_code`。
- **申请人**用规范化名称 `assignee_harmonized`，多申请人各计一次；无申请人记 `(no assignee)`。
- **候选文献分三层**，分别统计，都是候选数，不是分类准确的专利数。一篇文献在一个领域只计一次，取它命中的最好一层：
  1. 核心技术直接命中——分类号的官方名称点明该技术；
  2. 宽泛分类及关键词命中——上位分类号、制造工艺，或英文标题/摘要里的主题词；
  3. 产业链及业务关联技术——设备、材料、光刻、测试、设计工具，以及 CIS 的镜头模组、防抖、图像信号处理等。
  第 2、3 层在统计表里再各分成两列：“分类号”是带有该层或更好层次分类号命中的文献（F-term、USPC 也算），“主题词”是其余只靠主题词进入的文献。第 3 层的主题词一列噪声最大（metrology、CVD、sputtering、photoresist 这类用语，既没有半导体分类号也没提半导体）。
- 两条主题词规则有限定：“纳米线”“纳米片”“功率模块”这类说法只在文献同时是半导体候选（有分类号命中，或标题摘要里提到半导体、集成电路）时才算 GAA 或功率；存储控制器、固态硬盘的用语只算 NAND 的产业链，不算 DRAM 的。
- **筛选规则**在 `patent_collector/profile/rules.py`，每条带层级、分类体系、属于哪一代分类号、含义、依据、版本、置信度、适用范围，见 `csv/screening_rules.csv`。规则同时覆盖两代分类号：CPC 2023 年 1 月版起的 H10B、H10D、H10F、H10H、H10K、H10N、H10P、H10W、H04N 25/00，和之前的 H01L 各器件主组、G11C、H04N 5/335 等；另有日本 F-term 和美国历史分类（USPC）的规则。FI 用的是 IPC 分类号，由 IPC/CPC 规则一并匹配。
- **代际**：IPC/CPC/FI 和 USPC 的命中才算“新号”或“旧号”，F-term 和主题词不算；`field_candidates.csv` 里的“仅新号 / 仅旧号 / 新旧都有 / 无 IPC/CPC/FI 命中”四列之和等于该领域的文献数。
- **规则的依据**都是官方页面：现行 CPC 分类表与定义页（USPTO），J-PlatPat 的 F-term 主题页和 FI 页、JPO 的新旧对应页，USPTO 的美国专利分类表和大类标题表；旧号用 WIPO IPC 2022.01 版的标题和 2023.01 / 2025.01 / 2026.01 版的迁移注，CPC 独有的旧小组（H01L 29/785、27/108、21/823431 等）用 2021 年的 CPC 分类表和定义页（经互联网档案馆的存档副本读取）。置信度 `high` 指读到了该分类号自身的官方标题，`medium` 指依据官方迁移对照表、上位组或整类的标题。分类号的共现关系只用来检查规则、决定去查什么。
- **没有采用的分类号**：USPC 148、427、430、361（标题不限于半导体）、437（已废止，读不到官方标题）；H01L 29/66545、29/0673、29/78696（读完官方标题，与 FinFET / GAA 无关）。H10N 按主组分别归层，没有整类排除。
- **CIS 方向**（DTI、BDTI、CFA、OCF、Microlens、Lightpipe、FD 共享、RGB-IR、SPAD、BSI、Stacked CIS、Hybrid Bonding）在 CIS 候选（第 1、2 层）里认定，两条线：英文标题摘要里的主题词，或官方标题本身就是该方向的分类号。每个分类号的官方标题、依据、版本记在 `csv/cis_direction_codes.csv`；标题比方向宽的没有用（H10F 39/807 是“像素隔离结构”，不算 DTI；H04N 23/687 是防抖时移动镜头或传感器，不是 VCM），所以 DTI、VCM、BDTI、OCF、Lightpipe 只有主题词一条线。FD 共享只按主题词认；H10F 39/813、H04N 25/778 的官方标题是“多个像素共用的元件”，单列为“多像素共享元件”一行。OIS、VCM、ISP 作为业务关联单列。
- **半导体（总）的构成**（`csv/semiconductor_composition.csv`）：总数按官方分类号圈定，包含有机器件（H10K、H01L 51）和发光器件（H10H、H01L 33）。只带这两类分类号、没有任何其他半导体分类号的候选单列一档；要偏集成电路的口径，就从总数里减去它。

## 资源

DuckDB 的线程数和内存上限可以用 `--threads`、`--memory-gb` 指定；默认留出 8 个核、内存不超过可用内存的一半（至多 12 GB），临时文件在 `profile/tmp/`。读原始 Parquet 时每个线程会把一个完整的行组解压在内存里，实际占用约为上限的 1.5 倍，线程数不宜多。
