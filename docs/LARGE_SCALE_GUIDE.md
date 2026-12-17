# 百万级专利采集与存储避坑指南（10 万 – 200 万+ 规模）

当公开号清单达到 **10 万 – 200 万件** 时，单目录文件上限、超大单 SQLite 文件以及单 IP 网页爬虫限流会成为主要瓶颈。本仓库已内置完整的工程防护与 **BigQuery 公开集 + 增量补抓混合方案**。

---

## 一、存储空间估算（以 200 万件为例）

| 形态 | 200 万件约占空间 | 建议硬盘 |
|---|---:|---|
| 仅归档纯文本压缩（`--no-save-html` + 按片导出 `.jsonl.gz` 后归档） | **50 – 100 GB** | 200 GB SSD |
| 保留分片 SQLite + 原始 `html.gz`（不含 PDF） | **300 – 600 GB** | 1 TB SSD |
| 保留正文 + 同时下载官方 PDF（`--download-pdf`） | **2.0 – 5.5 TB** | 6 – 8 TB |

---

## 二、仓库内置的三大避坑机制

### 1. 避免单目录百万文件拖垮文件系统
- **两级 SHA-256 目录分桶（已默认开启）**：新保存的原始网页和 PDF 自动按哈希前 4 位分散到 65,536 个子目录（如 `html/ab/cd/<公开号>.<sha>.html.gz`、`pdf/ab/cd/<公开号>.<sha>.pdf`），200 万文件平均每个叶目录仅约 30 个文件。
- **可选不落盘原始 HTML（`--no-save-html`）**：仍完整校验哈希和提取正文/摘要/权项，直接省去 60–140 GB 磁盘空间与 200 万个文件 inode。

### 2. 避免 400 GB 巨型单 SQLite 库
- **自动按片分库（`batch --chunk-size 50000` 或 `split`）**：将 200 万件按每 5 万件拆成 40 个独立分片工作目录与 SQLite 库（单库仅 5–10 GB），支持多台电脑各自跑指定分片（`--shards 1-10`、`--shards 11-20`）。
- **流式压缩导出（`.jsonl.gz`）**：支持 `export --output shard_0001.jsonl.gz` 或 `batch --export-jsonl-gz ...`，比未压缩 JSONL 省 75%–80% 空间；单片归档验证后可安全清理临时 SQLite。

```sh
# 方式 A：直接按每 5 万件自动分库运行（支持多机用 --shards 分担）
python -m patent_collector batch \
  --input my_2m_patents.csv \
  --workspace work-2m \
  --chunk-size 50000 \
  --shards 1-10 \
  --no-save-html \
  --export-jsonl-gz archives/out.jsonl.gz

# 方式 B：先用 split 切分，再分发给不同机器独立运行
python -m patent_collector split --input my_2m_patents.csv --output my_shards --chunk-size 50000
python -m patent_collector batch --input my_shards/shards/shard_0001.jsonl.gz --workspace work-s1 --no-save-html
```

### 3. 先导入批量数据，再补缺失正文

按完整公开号核对 BigQuery 和专利局批量数据，先通过 `import-bulk` 导入可用全文。对仍有缺口且允许访问的记录再用 `batch` 补采。`--proxy-file` 只使用第一个地址。遇到验证或访问限制时保存断点并停止，详见 [暂停与恢复](../README.md#查看进度停止和恢复)。

共享同一 `PATENT_POOL_DIR` 的任务在请求前检查 `PAUSED-access`。任一任务受限时创建该标记，已经发出的请求仍可能完成。独立安装的采集器只共享暂停信号，统一的进程间请求间隔由部署环境中的任务池调度器提供。

---

## 三、如何获取官方批量专利数据包

### 渠道 1：Google Patents Public Data（BigQuery，最推荐，本仓库已内置两种直拉/导出模式）

Google Cloud 上公开托管了与 IFI CLAIMS 合作的 **`patents-public-data.patents.publications`** 公开表：
- **覆盖范围**：全球几乎所有国家/地区的著录项、标题、摘要、分类号（IPC/CPC）、引证；其中 **美国（US）专利** 覆盖完整的说明书全文（`description_localized`）和权利要求（`claims_localized`），部分其他局也有全文或摘要。
- **费用**：BigQuery 每月送 **1 TB 免费查询额度**（新账号另赠 \$300 试用金）；超额按扫描量计费（\$6.25/TiB）。

#### 方式 1A（最省钱，推荐）：`bq-pull` 不经 Cloud Storage 直拉到本地 Parquet + DuckDB（0 出站流量费）

直接通过 BigQuery API（优先 **Storage Read API**，每月前 **300 TiB 免费**、gRPC+Arrow 高速读取；中断续传自动切换 **REST `tabledata.list`** 按行号 `start_index` 精确续传，**0 提取费、0 公网出站流量费**）拉回本地，自动写成 ZSTD 压缩 Parquet 并生成 `patents.duckdb` 零拷贝视图，同时自动生成 `missing_descriptions.txt` 供爬虫补抓缺口！

```sh
# 1. 安装 BigQuery + Parquet + DuckDB 可选依赖并完成本机 ADC 登录
python -m pip install -r requirements-bigquery.txt
gcloud auth application-default login

# 2A. 如果你已经在 BigQuery 网页里跑好了结果表，直接零 SQL 费断点直拉到本地：
python -m patent_collector bq-pull \
  --table YOUR_PROJECT.patent_work.matched_patents_fulltext \
  --output bq_local \
  --mode auto \
  --format parquet \
  --drop-remote-table

# 2B. 或者直接传入本地公开号清单：自动上传 CSV -> dry-run 安全检查（默认上限 1000 GiB）-> 建表 -> 直拉 Parquet + DuckDB：
python -m patent_collector bq-pull \
  --input my_2m_patents.csv \
  --dataset YOUR_PROJECT.patent_work \
  --output bq_local \
  --max-scan-gb 1000 \
  --drop-remote-table

# 若只想先免费预估扫描量与费用、不实际执行：加上 --dry-run

# 3. 拉完后直接用 DuckDB 秒查 200 万件 Parquet：
# duckdb bq_local/patents.duckdb "SELECT country_code, COUNT(*), SUM(CASE WHEN has_description THEN 1 ELSE 0 END) FROM patents GROUP BY 1;"

# 4. 对 BigQuery 缺全文或未命中的剩余公开号，自动用爬虫增量补抓：
python -m patent_collector batch \
  --input bq_local/missing_descriptions.txt \
  --workspace work-tail \
  --no-save-html \
  --proxy-file proxies.txt
```

> 暂停与断点续传：在 `bq_local/` 创建 `STOP` 文件或按 `Ctrl+C` 即可优雅停止；重新运行相同的 `bq-pull --table ... --output bq_local` 会自动读取 `pull_state.json` 的 `next_row_index` 从精确行号继续拉取，绝不重复计费。

#### 方式 1B：通过 Cloud Storage 导出 `.jsonl.gz` 再导入 SQLite（`bigquery` + `import-bulk`）
  1. 用 `bigquery` 命令生成上传 CSV、SQL 和 `bq` 执行脚本：
     ```sh
     python -m patent_collector bigquery \
       --input my_2m_patents.csv \
       --output bq_export \
       --dataset YOUR_PROJECT.patent_work \
       --gcs-uri "gs://YOUR_BUCKET/patent_export/patents-*.jsonl.gz"
     ```
  2. 执行 `bq_export/run_bigquery.sh` 导出 `.jsonl.gz` 到 GCS 并用 `gsutil -m cp` 下载到本地 `bq_downloads/`。
  3. 导入本地工作目录，随后跑 `batch` **自动跳过已有全文的专利，只补抓缺失的尾数**：
     ```sh
     python -m patent_collector import-bulk --input bq_downloads/*.jsonl.gz --workspace work-batch
     python -m patent_collector batch --workspace work-batch --no-save-html --proxy-file proxies.txt
     ```

### 渠道 2：USPTO Open Data Portal（美国专利全量 XML，完全免费）
- **官网入口**：<https://data.uspto.gov>（Bulk Data Directory 与 Bulk Data API）
- **数据内容**：历年与每周更新的美国授权专利全文 XML（Patent Grant Full Text Data/XML）与公开申请全文 XML（Patent Application Full Text Data/XML），含完整说明书与权利要求。
- **获取方式**：在网页 Bulk Data Directory 按年份/周打包下载，或申请免费 API Key 通过 `/apis/bulk-data/search` 和 `/download` 脚本批量拉取 ZIP。

### 渠道 3：EPO Bulk Data Distribution Service（欧洲专利全文 + 全球著录项，免费公开区）
- **官网入口**：欧洲专利局 Bulk Data（[EPO Bulk Data](https://www.epo.org/en/searching-for-patents/data/bulk-data-sets) / BDDS）
- **数据内容**：
  - **EP Full-Text Data**：欧洲专利（EP）完整全文 XML（说明书 + 权利要求）。
  - **DOCDB / INPADOC**：全球主要专利局的著录项、同族与法律状态数据。
- **注意**：EPO 的 **OPS（Open Patent Services）** 是小批量按需查询 API，**严禁用于百万级批量拉取**；百万级请走 BDDS 批量数据包通道。

### 渠道 4：WIPO PATENTSCOPE Bulk Data（PCT 国际申请 WO）
- **官网入口**：<https://www.wipo.int/patentscope/en/data/>
- **数据内容**：PCT（WO）国际公开全文 XML、周报及序列表。
- **获取方式**：需向 WIPO 提交数据订阅/访问申请（科研/非商业机构可申请免费或减免协议，通过官方 SFTP/下载通道拉取）。

### 渠道 5：国家知识产权局 CNIPA（中国专利全文）
- **官网入口**：专利数据服务试验系统 <https://data.cnipa.gov.cn>
- **数据内容**：中国发明公开、发明授权、实用新型、外观设计等官方批量 XML/著录项数据包。
- **获取方式**：个人或机构实名注册账号后，在平台提交数据使用申请，审批通过即可按年/按周免费批量下载官方数据包。
