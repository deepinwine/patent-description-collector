# DATA_DICTIONARY — 数据资产里每个字段是什么意思

权威位置：本文件。画像库 `docs` 表的列按组说明在 `docs/DATA_PROFILE_GUIDE.md` 的“索引库里有什么”，这里不重复，只列本轮新增和需要逐字段定义的部分。

## 快照清单 `snapshot_manifest.json`（`baseline snapshot` 写出）

| 字段 | 含义 |
|---|---|
| `schema` | 清单格式的版本号，现为 `patent-collector/snapshot/1` |
| `snapshot_id` | 全部分片身份（文件名、大小、CRC32C、MD5、generation）按文件名排序后的 SHA-256。分片集合或任一分片的内容变了，它就变 |
| `random_seed` | 本轮抽样用的随机种子（20261211），之后所有抽样都引用它 |
| `export_id` / `export` | 导出批次号、导出作业号、存储桶、完成时间、源表 |
| `shards.count/bytes/rows` | 分片数、总字节数、总行数（行数取自验收记录） |
| `shards.table` | 分片身份表 `snapshot_shards.csv.gz` 的文件名、SHA-256、行数、列名 |
| `shards.identity` / `shards.order` | 身份的来源；以及“行号依赖内容”这条规矩的说明 |
| `acceptance` | 验收记录的生成时间、文件校验结果、费用与流量 |
| `meta[]` | `_meta/` 下被固定的文件：路径（相对数据根目录）、字节数、SHA-256 |
| `profile.database` | 画像库：路径、字节数、修改时间、有没有 `.wal`、SHA-256、`extract_meta`（分片数、分片集指纹、查询指纹）、`docs` 行数、各表估计行数 |
| `profile.products[]` | 画像产物（`REPORT.md`、`data_profile.json`、`csv/*.csv` 等）的路径、字节数、SHA-256 |
| `profile.run` | 画像各步骤实测的资源（即 `resources.json`） |
| `code` | 仓库路径、提交、分支、指向该提交的标签、全部标签、未提交的路径、版本号、`rules.py` 的 SHA-256 |
| `rules.products[]` / `rules.counts` | 规则表三份 CSV 的哈希；分类号规则按置信度、主题词规则的条数 |
| `dependencies` | Python 版本和关键包版本；完整列表在同目录 `dependencies.freeze.txt` |
| `devices` | 数据、画像库、代码各自所在的挂载点、分区和物理盘（设备名、序列号、型号、UUID） |
| `commands` | 生成这批产物用的命令（人工记录） |
| `paths` | 分片目录、元数据目录、画像目录、仓库、清单的绝对路径 |

## 分片身份表 `snapshot_shards.csv.gz`

| 列 | 含义 |
|---|---|
| `shard` | 分片文件名，如 `part-000000000000.parquet`；也就是画像库 `docs.shard` 的值 |
| `bytes` | 导出时记录的对象大小 |
| `crc32c` | 导出时 Cloud Storage 记录的 CRC32C（base64），下载时逐个核对过 |
| `md5` | 同上的 MD5（base64） |
| `generation` | 对象的 generation 号，绑定到具体的一次上传 |
| `mtime_ns` | 本地文件的修改时间（纳秒），来自校验值缓存；只用于发现“文件被换过” |

## 定位键 `locator_key`

`snapshot_id`、`shard`、`bytes`、`crc32c` 四个字段。带定位的产物每条记录都要带它，或者带 `snapshot_id` 并能按 `shard` 查到校验值。

## 规则表 `screening_rules.csv`（画像产物）

每行一条规则：`rule_id`、`field`（领域）、`tier`（1 核心 / 2 宽泛及关键词 / 3 产业链及业务关联）、`scheme`
（`classification` = IPC/CPC/FI，`uspc`，`fterm`，`keyword`）、`prefix`（分类号前缀，数据里的写法不带空格）、`era`
（`new` 新号 / `legacy` 旧号 / `f-term` / `keyword`）、`title`（官方标题或中文释义）、`excluded`（该规则排除的更窄前缀）、
`basis`、`version`、`confidence`、`scope`。CIS 方向用的分类号另在 `cis_direction_codes.csv`（方向、前缀、官方标题、依据、版本、置信度、适用范围）。

## 后续阶段新增（做的时候补在这里）

- P1：抽样清单、标注表、指标表的列。
- P2：补充层 Parquet 的列。
- P3：检索命中记录的列。
