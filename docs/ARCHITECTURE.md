# ARCHITECTURE — 这个仓库由什么组成

权威位置：本文件。各部分的详细用法见 `README.md`、`docs/LARGE_SCALE_GUIDE.md`、`docs/FULL_EXPORT_GUIDE.md`、`docs/DATA_PROFILE_GUIDE.md`。

## 代码（`patent_collector/`）

| 模块 | 命令 | 做什么 | 数据落点 |
|---|---|---|---|
| 采集器（`cli` `parser` `inputs` `network` `runner` `store` `tasks` `web` `bulk` `identifiers` `pdf_text`） | `prepare` `init` `run` `batch` `serve` `merge` `export` `status` | 按公开号清单从 Google Patents 逐件采集，SQLite 工作目录，双机分片 | `work-*/patents.sqlite3`（不进 Git） |
| `bq_pull.py` | `bq-pull` `bigquery` `import-bulk` | BigQuery 结果表直拉到本地 Parquet + DuckDB | 调用方指定 |
| `full_export/` | `full-export preflight/export/download/verify/catalog/report/cleanup` | 整张公开表免费导出到 Cloud Storage、断点续传落地、校验验收 | `<root>/publications/<export_id>/`、`<root>/_meta/` |
| `profile/` | `profile sizes/extract/titleindex/rules/stats/report/all` | 本地数据画像：一遍抽取成索引库，其余统计只读索引库 | `<root>/profile/` |
| `baseline/`（第二阶段新增） | `baseline snapshot/verify/drill/gcs` | 快照清单、磁盘对照、恢复演练、云端现状（只看本地记录） | 调用方指定（本轮 `<root>/phase2/p0/`） |

分层的规矩：`parser.py` 不引入重依赖，主命令行总能注册子命令；重模块在分派时才导入。`baseline` 子命令的选项不要用
`--command`（会覆盖主命令行的 `command`），记命令用 `--record-command`。

## 数据（都不进 Git）

```
/mnt/backup/patents-public-data/            ← 数据根目录（nvme0n1）
  publications/20261210T125728Z/*.parquet    原始分片 14,413 个，618.8 GiB，只读
  _meta/                                     导出记录、对象清单、校验值缓存、下载台账、验收结果
  profile/                                   画像库 profile.duckdb（27.2 GiB）、REPORT.md、csv/（第二阶段起只读）
  phase2/                                    第二阶段的独立输出目录（可丢弃、可重建）
    p0/  p1/  p2/  p3/  tmp/
/home/jacob/patent-phase2/recovery-drill/    恢复演练的隔离目录（在另一块盘 nvme1n1 上）
```

## 定位键（locator）

一篇文献的位置是（分片文件名, 行组号, 组内行号）。行组号和组内行号只在分片内容不变时有意义，所以任何带定位的产物
都要同时带快照号和该分片的校验值（`baseline.locator_key`）：`snapshot_id` + `shard` + `bytes` + `crc32c`。
用到定位之前先跑 `baseline verify`：分片大小或校验值变了，旧的定位就不能再用。

## 第二阶段要加的部分（设计见 `docs/ROADMAP.md`）

- P1 分类质量：`patent_collector/quality/`——抽样、标注表、指标。
- P2 全文补充：`patent_collector/supplement/`——来源清单、预算台账、流式解析、补充层 Parquet。
- P3 检索：`patent_collector/search/`——建索引（本地可丢弃）、查询语法、回读原文。

每个新模块读原始分片和画像库时只读；自己的东西只写 `phase2/` 下自己的子目录。
