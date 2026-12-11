# PROJECT_STATE — 当前状态（上下文恢复入口）

恢复顺序：读本文件 → 读 `TASKS.md`（任务书逐条清单与状态板）→ 对照下面的批次记录 → 继续第一个未完成项。
每个阶段结束时只更新受影响的部分；批次记录是追加的，失败也照记。

## 本轮是什么

第二阶段（2026-12-11 下达）：在 `patent-description-collector` 及其本地数据上，做到三件事——复现一个有版本的基线；
知道分类规则在哪些技术和语言上会漏检或误检；用一个真实专利检索式找到文献、读到对应版本的原文并追溯来源。
P0 先做并通过；P1、P2、P3 可并行；重型磁盘或内存任务错峰；P4—P8 只做设计。授权边界见 `TASKS.md` 状态板下方。

## 只读输入（本轮不写）

| 资产 | 位置 | 规模（上一轮交付） |
|---|---|---|
| 原始 Parquet 分片 | `/mnt/backup/patents-public-data/publications/20261210T125728Z/` | 14,413 个文件，664,405,031,871 字节（618.8 GiB），173,516,400 行 |
| 导出与验收元数据 | `/mnt/backup/patents-public-data/_meta/` | `acceptance.json`、`file_checksum_cache.json`、`publications_objects.jsonl`、`schema.json` 等 |
| 画像库 | `/mnt/backup/patents-public-data/profile/profile.duckdb` | 27.2 GiB，`docs` 表 173,516,400 行 |
| 画像报告与统计表 | `/mnt/backup/patents-public-data/profile/REPORT.md`、`csv/`、`data_profile.json` | 33 个 CSV；四局缺全文清单合计 5,842,819 行 |

## 本轮输出目录（可丢弃、可重建）

| 目录 | 内容 |
|---|---|
| `/mnt/backup/patents-public-data/phase2/p0/` | 快照清单、恢复演练记录 |
| `/mnt/backup/patents-public-data/phase2/p1/` | 抽样清单、标注表、指标 |
| `/mnt/backup/patents-public-data/phase2/p2/` | 样本下载台账、补充层 Parquet |
| `/mnt/backup/patents-public-data/phase2/p3/` | 检索测试索引、基准结果 |
| `/mnt/backup/patents-public-data/phase2/tmp/` | 临时文件 |
| `/home/jacob/patent-phase2/recovery-drill/` | 恢复演练的隔离目录（在另一块物理盘 nvme1n1 上） |

## 八个主题在哪里

| 主题 | 权威位置 |
|---|---|
| PROJECT_STATE | 本文件 |
| TASKS | `TASKS.md` |
| ARCHITECTURE | `docs/ARCHITECTURE.md`（待建；现状概述暂见 `README.md`） |
| ROADMAP | `docs/ROADMAP.md`（待建） |
| DATA_DICTIONARY | `docs/DATA_DICTIONARY.md`（待建；画像库字段见 `docs/DATA_PROFILE_GUIDE.md`“索引库里有什么”） |
| DECISIONS | `docs/DECISIONS.md`（待建） |
| CHANGELOG | `CHANGELOG.md`（待建） |
| RECOVERY | `docs/RECOVERY.md`（待建；采集端 B 机恢复见 `docs/RECOVER_B.md`，是另一件事） |

## 环境（开工时实测，2026-12-11）

- 仓库：`/home/jacob/Desktop/patent-description-collector`，分支 `main` @ `db50cb2`，**没有任何标签**，远端 `origin`（私有仓库，本轮不推送）。
- 版本惯例：`patent_collector/__init__.py` 的 `__version__`（现为 2.0.0），README 用 v1.1.0 / v2.0 的写法；提交说明用 `feat(范围): …` / `fix(范围): …` 的中文说明。
- Git 身份在本克隆里未配置；历史提交的作者一致，本轮提交沿用同一作者（只在仓库本地设置），不全局改。
- Python 3.14.4（`.venv`），duckdb 2.0.1，pyarrow 26.0.1，lxml 6.2.1，pypdf 6.21.4。
- 两块物理盘：nvme0n1（Acer N7000 4TB，序列号 ASBK63470100872）→ `/mnt/backup`；nvme1n1（Great Wall GT70 4TB）→ `/`。没有 NAS 或外接盘挂载。

## 批次记录（追加）

| 时间 | 批次 | 结果 | 证据 |
|---|---|---|---|
| 12-11 14:40 | 开工核对 | 已读 README、Git 状态、acceptance.json 结构、磁盘布局；建 `TASKS.md`、本文件 | `TASKS.md` |
