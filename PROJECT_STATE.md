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
| ARCHITECTURE | `docs/ARCHITECTURE.md` |
| ROADMAP | `docs/ROADMAP.md` |
| DATA_DICTIONARY | `docs/DATA_DICTIONARY.md`（画像库 `docs` 表的字段见 `docs/DATA_PROFILE_GUIDE.md`“索引库里有什么”） |
| DECISIONS | `docs/DECISIONS.md` |
| CHANGELOG | `CHANGELOG.md` |
| RECOVERY | `docs/RECOVERY.md`（恢复步骤与演练记录；采集端 B 机恢复见 `docs/RECOVER_B.md`，是另一件事） |

## 环境（开工时实测，2026-12-11）

- 仓库：`/home/jacob/Desktop/patent-description-collector`，分支 `main`，基线 `v2.1.0` = `20f333a`（2026-12-11 建的本地标签，此前仓库没有标签），远端 `origin`（私有仓库，本轮不推送）。
- 版本惯例：`patent_collector/__init__.py` 的 `__version__`（现为 2.0.0），README 用 v1.1.0 / v2.0 的写法；提交说明用 `feat(范围): …` / `fix(范围): …` 的中文说明。
- Git 身份原本在本克隆里未配置；本轮提交沿用历史提交的同一作者，只在仓库本地设置，不改全局。
- Python 3.14.4（`.venv`），duckdb 2.0.1，pyarrow 26.0.1，lxml 6.2.1，pypdf 6.21.4。
- 两块物理盘：nvme0n1（Acer N7000 4TB，序列号 ASBK63470100872）→ `/mnt/backup`；nvme1n1（Great Wall GT70 4TB）→ `/`。没有 NAS 或外接盘挂载。

## 批次记录（追加）

| 时间 | 批次 | 结果 | 证据 |
|---|---|---|---|
| 12-11 14:40 | 开工核对 | 已读 README、Git 状态、acceptance.json 结构、磁盘布局；建 `TASKS.md`、本文件 | `TASKS.md` |
| 12-11 14:40 | 基线前全仓测试 | `.venv/bin/python -m unittest discover -s tests` → 74 项通过，返回码 0 | `/mnt/backup/patents-public-data/phase2/p0/tests_before_baseline.log` |
| 12-11 14:43 | 敏感信息与大文件检查 | 要提交的文件里没有密钥、账号邮箱、个人路径；最大 `rules.py` 73 KB。`.v2c/` 加入忽略，`bq_test/` 保持未跟踪 | `docs/DECISIONS.md` D-002 |
| 12-11 14:44 | 本地基线提交与标签 | 提交 `20f333ad278e9eac5777642cd4b7be62066e31a9`，附注标签 `v2.1.0` 指向同一提交，未推送 | `git show v2.1.0` |
| 12-11 14:53 | 快照模块 | `patent_collector/baseline/`（snapshot / verify / drill / gcs）+ 4 项测试；全仓 78 项通过（返回码 0） | `tests/test_baseline.py`、`phase2/p0/tests_phase2_commit_a.log` |
| 12-11 14:55 | 云端现状 | 只看本地记录：14,413 个对象 618.8 GiB，最后从云端取到对象 2026-12-10T19:02Z；已花约 $74.85，保留每天 $0.53 | `/mnt/backup/patents-public-data/phase2/p0/gcs_position.json` |
| 12-11 15:00 | 提交 | `f18f8a8`：baseline 模块、测试、TASKS / PROJECT_STATE 与 ARCHITECTURE / DATA_DICTIONARY / DECISIONS / ROADMAP / CHANGELOG | `git log` |
| 12-11 15:05 | 快照清单 | `baseline snapshot` → `snapshot_manifest.json`：快照号 `ab60d0d7a856ba0200cab736fb3fd7cae66606e546815cb4015825ef7bbe66e4`，画像库 SHA-256 `ff94880a…c802f`，14,413 个分片的身份表；代码提交 `dc3274f`（基线标签 `v2.1.0` = `20f333a`） | `phase2/p0/snapshot_manifest.json`、`snapshot_shards.csv.gz`、`snapshot.log` |
| 12-11 15:05 | 核对 | `baseline verify --checksums sample --sample 20 --hash-db` → 返回码 0：分片数量、大小、修改时间、抽 20 个的校验值、画像库哈希、全部产物与元数据都没变 | `phase2/p0/verify_report.json` |
| 12-11 14:59 | 恢复演练（第一次） | 分片、元数据、画像库、回读都通过；“规则”一步 30 条全不匹配——我拿文件行序去比按序号排序的表，是演练代码的缺陷 | `phase2/p0/drill_report_attempt1.json` |
| 12-11 15:01 | 恢复演练（第二次，通过） | 改成按序号比对后重跑，返回码 0：20 个分片校验值一致、10 个元数据文件哈希一致、306 条规则与画像完全相同、画像库副本哈希一致（1.735 亿行、31 张表）、回读 100 个公开号全对；恢复到系统盘 `/home/jacob/patent-phase2/recovery-drill/`（共 28.1 GiB，**保留**，作为画像库在本机的第二份） | `phase2/p0/drill_report.json`、`docs/RECOVERY.md` |
| 12-11 15:05 | P0 完成 | 八个主题都已可定位（RECOVERY.md 写完）；全仓测试通过后提交。**P1、P2、P3 可以开始** | 本文件、`TASKS.md` |
