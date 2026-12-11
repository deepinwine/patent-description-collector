# CHANGELOG

格式参照 Keep a Changelog，版本号参照仓库的 `patent_collector/__init__.py`。标签只在本地，本轮不推送。

## [Unreleased] — 第二阶段

### 新增

- `baseline snapshot`：快照清单 `snapshot_manifest.json` 与分片身份表 `snapshot_shards.csv.gz`——每个分片的身份和原有校验值、画像库状态与哈希、代码提交和标签、规则版本、依赖版本、命令、随机种子、输入输出路径、所在物理设备。
- `baseline verify`：拿磁盘现状对照清单（分片数量、大小、修改时间、抽样或全部校验值、画像库、产物、元数据），返回码 0 表示一致。
- `baseline drill`：按固定种子抽样分片、元数据、规则和画像库，恢复到隔离目录并验证（校验值、打开 Parquet、经恢复出来的画像库回读公开号、用 Git 里恢复的代码重生成规则表并逐条比对）。
- 2026-12-11 的演练：20 个分片、10 个元数据文件、306 条规则、整份画像库（27.2 GiB）恢复到另一块物理盘，全部通过；回读 100 个公开号全对。第一次演练的规则比对按文件行序进行、误报不一致，已改成按规则序号比对。
- `baseline gcs`：只看本地记录给出云端现状——证据日期、容量依据、按保留天数估算的存储费；不访问云端。
- 文档：`PROJECT_STATE.md`、`TASKS.md`、`docs/ARCHITECTURE.md`、`docs/DATA_DICTIONARY.md`、`docs/DECISIONS.md`、`docs/ROADMAP.md`、`docs/RECOVERY.md`。

## [v2.1.0] — 2026-12-11 画像基线

本地提交 `20f333a`，对应 `/mnt/backup/patents-public-data/profile/`（2026-12-11 14:05 生成的报告）。

### 新增（相对上一个已提交状态 db50cb2）

- `full-export`：整张 Google Patents 公开表免费导出、断点续传、校验验收、目录与报告。
- `profile`：本地数据画像——一遍抽取成索引库（带分片、行组、组内行号的定位），各国覆盖率、同族、字段压缩容量、半导体等领域三层候选与新旧分类号代际、CIS 各方向、中日韩欧缺全文清单、标题摘要索引评估、验收统计从索引库复算。
- `docs/FULL_EXPORT_GUIDE.md`、`docs/DATA_PROFILE_GUIDE.md`。

### 测试

`python -m unittest discover -s tests`：74 项通过。
