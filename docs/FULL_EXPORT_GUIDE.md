# Google Patents 公开数据表全量下载（`full-export`）

把 BigQuery 公开表 `patents-public-data.patents.publications`（约 1.7 亿行、37 个顶层字段）**原样**落到本地：
免费 Extract Job → Cloud Storage（Parquet + ZSTD）→ 断点续传下载 → DuckDB 视图。全程不执行任何 SQL，不重写、不重分区本地文件。

## 费用模型

| 项目 | 价格（2026-12 官方页） | 说明 |
|---|---|---|
| Extract Job | 免费 | 共享槽位池每天上限 50 TiB |
| Cloud Storage 下行 | $0.12/GiB | 到亚洲（不含中国）目的地；中国 $0.23、澳大利亚 $0.19 |
| Cloud Storage 存储 | $0.000035616/GiB·小时 | US 多区域 Standard，约每 GiB 每天 0.085 美分 |
| 跨区 | $0 | 桶与表同在 US 多区域时免费；桶放到别的区域会按 GiB 收费 |

整表压缩后 618.8 GiB，下行约 74 美元。预算默认 250 美元、安全余量 50 美元，硬停线是两者之差（200 美元）。

费用按互不重叠的桶核算，直接相加：`已发生`（已收到的流量 + 已计的存储）、`并发预留`（正在下载的对象剩余字节）、`未下载`、`存储`（到计划清理时刻为止）、`安全余量`。
所有线程共用一把锁做预留：每领一个对象就把它的剩余字节从“未下载”挪到“并发预留”，每收到一块就挪进“已发生”，对象放弃时再还回“未下载”。
每次启动都从状态库和费用台账把“已发生”恢复回来（状态库记着每个对象实际收到的字节数，台账记着节点测速的流量），所以重启、换节点续传不会把已经花掉的钱算丢。
预计费用一旦会越过硬停线，程序置位停止事件，不再请求任何字节。预计费用落在硬停线与总预算之间时，程序保留云端文件、写 `_meta/HOLD.json` 并停下等决定，不下载也不删除。

## 准备

1. 服务账号密钥 JSON，需要：BigQuery `roles/bigquery.jobUser`（跑 Extract Job）、目标桶上的 `roles/storage.objectAdmin`。
2. 存储桶建在 **US 多区域** 或 `us-central1`，否则导出会产生跨区费。服务账号不需要项目级的 `storage.buckets.list`。
3. 依赖：`pyarrow`、`duckdb`、`google-cloud-bigquery` 之外还需要 `google-crc32c`（随 google 云客户端一起安装）。

## 流程

```bash
# 0. 不花钱的检查：源表快照、磁盘剩余、官方出站单价、桶可访问、预算
python -m patent_collector full-export preflight --root /mnt/backup/patents-public-data --bucket <桶名>

# 1. 提交全表 Extract Job（Parquet + ZSTD）并列出导出对象
python -m patent_collector full-export export --root /mnt/backup/patents-public-data --bucket <桶名>

# 2. 下载（断点续传）。不给 --workers 时先用正式分片实测各档线程再自动选择
python -m patent_collector full-export download --root /mnt/backup/patents-public-data --bucket <桶名>

# 3. 查看进度与费用分桶
python -m patent_collector full-export status --root /mnt/backup/patents-public-data

# 4. 验收：文件校验值、Parquet 元数据、总记录数、Schema 一致性、DuckDB 统计
python -m patent_collector full-export verify --root /mnt/backup/patents-public-data --full --effective-text

# 5. DuckDB 视图与最终报告
python -m patent_collector full-export catalog --root /mnt/backup/patents-public-data
python -m patent_collector full-export report --root /mnt/backup/patents-public-data

# 6. 验收干净后删除云端临时对象（存储费到此为止）
python -m patent_collector full-export cleanup --root /mnt/backup/patents-public-data --bucket <桶名> --yes
```

密钥用 `--credentials` 指定，或设环境变量 `GOOGLE_APPLICATION_CREDENTIALS`。

## 下载怎么保证不出错

- **不重复导出**：提交 Extract Job 之前先把 Job ID 和导出目录写进 `_meta/publications_export.json`。网络断了就按这个 Job ID 去查、续等，查不到才用同一个 Job ID 重提。
- **不重复下载、不追加错字节**：每个对象按 `(name, generation)` 请求。每个响应都先核对 HTTP 206、`Content-Range`、`Content-Length`、`x-goog-generation`，核对通过的字节才写盘；不对就丢弃这个响应重新请求，不会往文件里追加。
- **完整性**：每个文件下完用 google-crc32c 与 GCS 记录的校验值比对，MD5 作辅助；再读 Parquet 页脚记录行数与 Schema 指纹。
- **可恢复**：状态库是 SQLite（WAL、`synchronous=FULL`），每 32 MiB 或 10 秒落一次检查点，连接中断或收到停止信号时也立即落一次。之后的每次重试都从检查点续传，不从头重下；异常退出、断电、重启后重跑 `download` 即可。
- **不被慢连接拖住**：代理节点常把跑了一会儿的连接压到每秒几十 KB 而不断开。一条连接 20 秒内收不到 1 MiB、或连续 30 秒没有任何数据，就丢弃它重新请求（从检查点续传，不丢已收到的字节）。只要每次重试都有进展，重试次数就重新计，不会因为反复断线而放弃某个文件。
- **同一时间只能有一个下载进程**，否则两个进程会下载同一批对象。后台运行建议用 systemd 用户单元：

```bash
systemd-run --user --unit=patents-full-export --collect \
  --working-directory=<仓库目录> \
  --property=StandardOutput=append:/mnt/backup/patents-public-data/_meta/download.log \
  --property=TimeoutStopSec=200 \
  <venv>/bin/python -u -m patent_collector full-export download \
  --root /mnt/backup/patents-public-data --bucket <桶名> --workers 16
```

停止：`systemctl --user stop patents-full-export`（在途进度落检查点后退出，通常几秒），或在 `_meta/` 下建一个名为 `STOP` 的文件。

## 目录

```
<root>/
  publications/<导出编号>/part-*.parquet     Google 导出的原始分片，未改写
  catalog.duckdb                            publications / publications_head / offices 三个视图
  _meta/
    publications_export.json                导出任务、源表导出前后的快照
    publications_objects.jsonl              对象清单（名称、大小、generation、CRC32C、MD5）
    state.sqlite                            每个对象的状态与进度（WAL）
    ledger.jsonl                            费用台账（只追加）
    progress.jsonl / status.json            进度、速度、ETA、磁盘、费用分桶
    concurrency_test.json                   线程数测速结果
    acceptance.json / REPORT.md             验收结果与最终报告
    prices.json                             单价表，可手工修正
```

## 用 DuckDB 查询

```sql
CONNECT '/mnt/backup/patents-public-data/catalog.duckdb';
SELECT count(*) FROM publications;
SELECT * FROM publications WHERE publication_number = 'US7654321B2';
SELECT country_code, count(*) AS records FROM publications GROUP BY 1 ORDER BY 2 DESC;
SELECT * FROM publications_head LIMIT 5;      -- 50 个分片的快速样本
```

`publications` 是直接建在原始 Parquet 上的视图，不复制数据；每次查询只读用到的列。公开号索引、按国家分区、OpenSearch 全文检索都可以在这些原始文件上另行建设。

## 常见情况

- **速度很慢**：先分清是哪一段慢——直连国内源快而走代理慢，就是代理线路的问题，不在程序。换节点后带 `--workers` 重启 `download` 即可，进度不丢。按延迟选节点的自动切换会在节点测活失败时覆盖手动选择，而延迟低的节点未必有吞吐，要以实际下载速度为准。
- **`HOLD.json` 出现**：预计费用在硬停线与总预算之间。确认后用 `--reserve-usd` 调低余量再运行，或删除云端导出。
- **代理出口在中国大陆或澳大利亚**：出站单价更高，`preflight` 和 `download` 会重新读官方页面并按对应档位计算。
