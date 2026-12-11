# RECOVERY — 什么必须保全、怎么恢复、演练结果、云端清理方案

权威位置：本文件。采集端 B 机的编号补抓见 `docs/RECOVER_B.md`，那是另一件事。当前状态见 `PROJECT_STATE.md`。

## 1. 资产、第二份副本、能不能重建

两块物理盘：数据盘 nvme0n1（Acer N7000 4TB，序列号 ASBK63470100872，挂载 `/mnt/backup`）；系统盘 nvme1n1（Great Wall GT70 4TB，挂载 `/`）。没有 NAS、没有外接盘。

| 资产 | 位置 | 第二份副本 | 重建办法 | 结论 |
|---|---|---|---|---|
| 原始分片 14,413 个，618.8 GiB | `/mnt/backup/patents-public-data/publications/20261210T125728Z/`（nvme0n1） | **只有云端**：GCS 桶 `patents-global-export-202612` 同名前缀 14,413 个对象。证据日期 2026-12-10T19:02Z（最后一次从云端取到对象），**本轮未实时核验** | BigQuery 公开表还在：免费导出约 4 分钟 + 重新下载约 $74.25 流量、5.3 小时 | 本机没有第二份；盘坏且云端已清就要重做一遍导出和下载 |
| 导出与下载记录 `_meta/`（约 9.6 MB） | 数据盘 | 演练目录里有抽样的 10 个文件 | **不能重建**：下载台账、价格、验收结果是历史记录 | 必须保全（很小） |
| 画像库 `profile.duckdb`，27.2 GiB | 数据盘 | **系统盘**：`/home/jacob/patent-phase2/recovery-drill/restore/profile/profile.duckdb`（2026-12-11 演练时复制，SHA-256 与清单一致） | `profile extract`（约 50 分钟，重读 618.8 GiB）+ rules / stats / report（约 4 分钟） | 本机两块盘各一份 |
| 画像报告与统计表（`REPORT.md`、`csv/` 1.5 GiB、`data_profile.json`） | 数据盘 | 演练目录里有 7 份小产物的副本 | 从画像库重算约 4 分钟；代码在基线 `v2.1.0` | 可重建 |
| 代码仓库（含 `.git`） | 系统盘 `/home/jacob/Desktop/patent-description-collector` | 远端 GitHub 私有仓库，**只到 `db50cb2`**；基线 `20f333a` 及之后的提交没有推送 | — | 本轮的提交只在本机 |
| 标题摘要索引原型库 8.9 GiB | 数据盘 `profile/` | 无 | `profile titleindex` 约 1 分钟 | 可丢弃、可重建 |
| 快照清单与分片身份表 | 数据盘 `phase2/p0/` | 无（668 KB + 18 KB） | `baseline snapshot` 重算约 2 分钟 | 可重建，但要和它描述的那一版数据对上 |

## 2. 恢复步骤

**先确认手里的定位还能用**（分片被换过、重排过，行组号和组内行号就指到别的文献）：

```sh
python -m patent_collector baseline verify --root /mnt/backup/patents-public-data \
    --manifest /mnt/backup/patents-public-data/phase2/p0/snapshot_manifest.json --checksums sample --hash-db
```

返回码 0 表示与快照一致；报告里会点名 `missing`、`size_mismatch`、`mtime_changed`、`checksum_mismatch`、`products_changed`。

**分片**：本地坏了个别分片而云端还在——从云端取同名对象（generation 见 `snapshot_shards.csv.gz`），放回原位后核对 CRC32C；云端已清——重做 `full-export export`（免费）和 `download`（约 $74.25 流量费，要你确认），再用 `full-export verify` 验收，然后重新 `baseline snapshot`（分片内容相同则快照号不变，旧定位仍然有效）。

**画像库**：用系统盘上的副本 `/home/jacob/patent-phase2/recovery-drill/restore/profile/profile.duckdb` 覆盖回去（先 `baseline verify --hash-db` 核对副本）；副本也坏了——`git checkout v2.1.0` 后依次跑 `profile extract`、`rules`、`stats`、`report`。

**元数据 `_meta/`**：从演练目录 `restore/_meta/` 补抽样的文件；其余文件没有副本，丢了就是丢了（不影响数据本身，影响的是费用与验收的凭据）。

**代码**：本地仓库坏了——从远端克隆只能回到 `db50cb2`；之后的提交（`20f333a` 基线及第二阶段）需要本机的 `.git`。本轮不推送，所以 `.git` 目录要自己保管好。

**在本机演练一遍**（约 1 分钟，复制 30 GB 到系统盘）：

```sh
python -m patent_collector baseline drill --root /mnt/backup/patents-public-data \
    --manifest /mnt/backup/patents-public-data/phase2/p0/snapshot_manifest.json \
    --dest /home/jacob/patent-phase2/recovery-drill   # 目录里已有 restore/ 时会拒绝，先挪走
```

## 3. 演练记录（2026-12-11 14:59–15:01）

种子 20261211，从数据盘恢复到系统盘的隔离目录，共 30,162,854,853 字节（28.1 GiB），全程只读源目录。报告：`/mnt/backup/patents-public-data/phase2/p0/drill_report.json`。

| 步骤 | 抽样 | 结果 |
|---|---|---|
| 分片 | 20 个（933 MB，36 个行组） | 20 个 CRC32C、MD5 与导出记录一致，全部能当 Parquet 打开 |
| 元数据 | `_meta/` 里 10 个文件（3.5 MB） | SHA-256 与清单一致 |
| 规则 | 从 Git 的提交 `dc3274f` 恢复代码；抽 30 条逐条比对 | 重生成的规则表 306 条与画像的 `screening_rules.csv` 306 条完全相同；14 份小产物哈希一致 |
| 画像库 | 整库 29,226,446,848 字节 | 复制时没有 `.wal`、复制前后源文件大小和修改时间不变；副本 SHA-256 `ff94880a…c802f` 与清单一致；打开后 173,516,400 行、31 张表，各领域文献数与 `field_candidates.csv` 相同 |
| 回读 | 每个分片 5 个公开号，共 100 个 | 经**恢复出来的**画像库查定位，到**恢复出来的**分片里读，100 个全对 |

第一次演练时“规则”一步报了 30 条全部不一致：是我拿文件行序去比按序号排序的表（画像导出的规则表按领域、层级排序）。改成按序号比对后重跑通过；第一次的报告留在 `drill_report_attempt1.json`。

## 4. 备份缺口

1. **没有离开这台机器的备份。** 分片的唯一第二份在云端，而且本轮没有实时核验它还在。
2. **代码的本轮提交没有推送**，只在本机系统盘上。
3. `_meta/` 的历史记录只有一份（10 MB 以内），建议随代码一起保管。
4. 恢复演练只在本机的两块盘之间做过；**没有验证过从云端取回**（会产生流量费，未授权）。

## 5. 云端清理方案（本轮只给方案，不执行）

现状（只看本地记录，`baseline gcs`，证据日期 2026-12-10T19:02Z）：桶 `patents-global-export-202612` 的 `publications/20261210T125728Z/` 下 14,413 个对象、664,405,031,871 字节（618.8 GiB）。已花：下载流量约 $74.46，存储费截至 2026-12-11T06:53Z 约 $0.40。保留它每天约 $0.53（单价 $0.026/GiB·月，2026-12-10 核对）：7 天 $3.70，30 天 $15.87，90 天 $47.60，180 天 $95.21，365 天 $193.06。账号当时是免费试用，实际是否扣费取决于赠送额度——**未核验**。

**执行前需要的证据**（都要你授权，列桶会消耗免费额度）：

1. 只读核对：对象数、总字节数、generation 与 `_meta/publications_objects.jsonl` 一致。
2. 本地验收仍然成立：`full-export verify` 通过，`baseline verify --checksums all` 返回 0。
3. 想清楚要不要留后路：删了之后重建这份数据要再花约 $74 流量费和 5.3 小时。

**执行**（需要你确认）：`python -m patent_collector full-export cleanup --root /mnt/backup/patents-public-data --bucket patents-global-export-202612 --yes`——程序先检查验收结果，不通过就拒绝删除。

**不动的东西**：桶本身、保留策略、IAM、账单设置、本地 `_meta/` 的导出记录、本地原始 Parquet（包括 HTML 字段）。
