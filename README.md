# 专利说明书批量采集（支持任意公开号清单 + 双机分片）

支持**上传或导入任意专利公开号清单**（Web 界面拖拽上传 / 粘贴公开号，或命令行批量执行），从 Google Patents 批量获取专利说明书全文、标题、摘要、权利要求及可选官方 PDF，保存到独立 SQLite 数据库并支持一键导出 **ZIP（逐件 TXT + CSV + JSONL + PDF）/ CSV / JSONL**。同时完全保留原有的 42,024 件双机 A/B 分片采集与合并流程。

适用 Python 3.10 及以上版本，兼容 Windows、macOS 和 Linux，无需额外安装 Web 框架。

---

## 快速开始：上传任意公开号清单批量下载（v2.0 新增）

### 1. 安装依赖

macOS / Linux：

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Windows PowerShell：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 方式一：Web 界面拖拽上传任意清单（推荐）

启动本地 Web 服务并自动在浏览器打开：

```sh
python -m patent_collector serve --open
```

默认地址：`http://127.0.0.1:8000`（可用 `--port 8080 --jobs-dir work-jobs` 自定义端口和任务目录）。

在浏览器页面中可以：
- **上传任意公开号清单文件**：支持 `.txt` / `.csv` / `.tsv` / `.xlsx` / `.json` / `.jsonl` / `.jsonl.gz`（可同时拖入多个文件），自动识别 `公开号` / `公开（公告）号` / `Publication Number` 等列（也支持手动切换列或无表头纯号表）。
- **直接粘贴公开号**：每行一个、逗号/空格分隔，或直接粘贴 Google Patents 链接。
- **解析预览与自动去重**：启动前即时展示有效公开号数量、重复项和无效项。
- **断点续抓与实时控制**：实时查看进度、成功/失败分类、在线预览每件专利正文；支持随时暂停、继续、仅重试失败项、向已有任务追加更多公开号。
- **可选同时下载官方 PDF**：勾选「同时下载专利官方 PDF」后，会在保存正文的同时下载页面提供的 `citation_pdf_url`。
- **一键打包下载结果**：支持下载完整 **ZIP 压缩包**（内含 `patents/<公开号>.txt`、`summary.csv`、`failures.csv`、`patents.jsonl` 及已下载的 `pdf/`）、Excel 兼容 CSV、JSONL、失败清单或 SQLite 数据库。

### 3. 方式二：命令行 `batch` 一键批量下载

无需先运行 `prepare` / `init`，直接传入任意清单文件或公开号即可：

```sh
# 传入任意 TXT / CSV / TSV / XLSX / JSONL 文件（支持多个文件同时传入）
python -m patent_collector batch \
  --input my_patents.txt more_patents.xlsx \
  --workspace work-custom \
  --export-zip work-custom/patents.zip

# 或直接在命令行传入公开号 / Google Patents 链接
python -m patent_collector batch \
  --publications US11234567B2 CN112345678A EP3456789A1 \
  --workspace work-quick \
  --download-pdf \
  --export-csv work-quick/patents.csv

# 中断后直接续抓（自动跳过已完成项）
python -m patent_collector batch --workspace work-custom

# 仅重试失败项
python -m patent_collector batch --workspace work-custom --retry-failures

# 手动导出任意格式（根据后缀自动识别 .zip / .csv / .jsonl）
python -m patent_collector export --workspace work-custom --output work-custom/out.zip
python -m patent_collector export --workspace work-custom --output work-custom/out.csv
python -m patent_collector export --workspace work-custom --output work-custom/out.jsonl
```

常用参数：
- `--column <列名或列序号>`：手动指定 CSV/TSV/XLSX 中的公开号列（默认自动识别）。
- `--delay <秒>`：每件请求间隔（`batch` 默认 3 秒，`run` 默认 5 秒）。
- `--proxy <URL>`：指定 HTTP 代理（如 `http://127.0.0.1:7890`）；留空时也会自动读取环境变量 `HTTPS_PROXY` / `HTTP_PROXY`。
- `--download-pdf`：同时下载页面提供的官方专利 PDF（保存到 `workspace/pdf/`，对已完成但缺少 PDF 的专利也可自动补下）。
- `--text-mode all|original|translated`：导出 CSV/ZIP 时选择完整文本、优先原文（如中/日/韩文）或优先英文译文。
- `--strict-alias-dates`：对无日期列的纯号清单，默认允许韩/日编号格式自动兼容；加上此参数则强制要求日期核验。
- `--strict-kind-code`：`batch` 默认允许无种类码公开号（如 `US7654321`）按 Google 唯一重定向解析到 `US7654321B2`；加上此参数则严格拒绝。

如果需要将**自定义清单**也拆分为两台电脑的 A/B 互斥分片，`prepare` 现已同样支持 `.txt` / `.csv` / `.tsv` / `.xlsx` / `.jsonl`：

```sh
python -m patent_collector prepare --sources my_list.csv --output custom_data
```

### 4. 十万至百万级大规模采集（分库 / BigQuery 零流量费直拉 Parquet + DuckDB）

针对 10 万 – 200 万+ 公开号清单，本仓库已内置两级哈希目录分桶（`html/ab/cd/...`、`pdf/ab/cd/...`）、`--no-save-html`、`.jsonl.gz` 流式压缩导出、`split` / `batch --chunk-size` 自动分库、固定代理配置（`--proxy-file`），以及 **不经 Cloud Storage 直接用 BigQuery API 拉取到本地 Parquet + DuckDB（0 出站流量费）**：

```sh
# 安装 BigQuery + Parquet + DuckDB 可选依赖
python -m pip install -r requirements-bigquery.txt

# 方式 A：零 GCS 流量费，直接从 BigQuery 结果表断点拉取到本地 Parquet + DuckDB（支持 REST / Storage Read API）
python -m patent_collector bq-pull \
  --table YOUR_PROJECT.patent_work.matched_patents_fulltext \
  --output bq_local \
  --mode auto \
  --drop-remote-table

# 或传入公开号清单自动建表查询（内置 --max-scan-gb 1000 免费额度安全上限，支持 --dry-run 预估费用）并直拉：
python -m patent_collector bq-pull \
  --input my_2m_list.csv \
  --dataset YOUR_PROJECT.patent_work \
  --output bq_local

# 对 BigQuery 缺全文的剩余公开号，直接用自动生成的清单增量补抓：
python -m patent_collector batch --input bq_local/missing_descriptions.txt --workspace work-tail --no-save-html --proxy-file proxies.txt
```

详见 [百万级专利采集与存储避坑指南（含 BigQuery 直拉 / USPTO / EPO / WIPO / CNIPA 获取方式）](docs/LARGE_SCALE_GUIDE.md)。

### 采集附图

给 `batch` 或 `run` 加 `--download-figures`，可将 Google Patents 页面提供的附图缩略图保存到 SQLite 的 `patent_figures` 表。沿用相同工作目录重跑会回填已完成专利的附图，优先使用已有的 HTML 缓存。通过 `--export-zip` 导出的附图位于 `figures/`，数据库合并也会保留附图。需要官方 PDF（包含原始附图页，如发布文本提供）时，同时加 `--download-pdf`。

### 5. 整张 Google Patents 公开表全量落地（`full-export`）

不需要公开号清单，把 BigQuery 公开表 `patents-public-data.patents.publications`（约 1.7 亿行、全部字段）原样下载到本地 Parquet：
免费 Extract Job → Cloud Storage → 断点续传 → DuckDB 视图。带预算硬停、对象 generation 绑定和 CRC32C 校验，全程不执行 SQL。

```sh
python -m patent_collector full-export preflight --root /mnt/backup/patents-public-data --bucket YOUR_BUCKET
python -m patent_collector full-export export     --root /mnt/backup/patents-public-data --bucket YOUR_BUCKET
python -m patent_collector full-export download   --root /mnt/backup/patents-public-data --bucket YOUR_BUCKET
python -m patent_collector full-export verify     --root /mnt/backup/patents-public-data --full --effective-text
python -m patent_collector full-export catalog    --root /mnt/backup/patents-public-data
```

详见 [全量下载指南（费用模型、断点续传、验收与清理）](docs/FULL_EXPORT_GUIDE.md)。

### 6. 本地全量数据的数据画像（`profile`，v2.1 新增）

对已落地的本地 Parquet 做一次画像，全部计算在本地 DuckDB 上完成，不提交 BigQuery 查询、不改原始文件：各国文献量与有效文本覆盖率、同族、各字段实际压缩容量、半导体等领域的三层候选与新旧分类号代际、CIS 各方向、中日韩欧缺全文清单。只全扫描一遍，其余统计都读抽取出的索引库（带分片、行组、组内行号的定位信息）。

```sh
python -m patent_collector profile all --root /mnt/backup/patents-public-data
```

详见 [数据画像使用指南](docs/DATA_PROFILE_GUIDE.md)。

---

## 原有固定总表与双机分片流程（完全兼容）

本仓库为私有仓库。`data/sources/` 保存 5 份原始 Excel；合计 42,024 行、42,024 个不同公开号。所有原始字段也合并在 `data/patent_master.jsonl.gz`，包括标题、申请人、日期、摘要、技术功效、权利要求和分类号，以及源文件名、行号。该文件是原始总表，不是已采集的说明书。

| 文件 | 用途 |
|---|---|
| `data/patent_master.jsonl.gz` | 单文件全字段总表，按行解压读取 |
| `data/master.csv` | 42,024 件公开号与来源行号的可检查索引 |
| `data/manifest.json` | 数据集编号、源文件 SHA-256、两份任务的顺序和校验值 |
| `data/tasks/A.txt` | 第 1—21,012 件，正序，本机负责 |
| `data/tasks/B.txt` | 第 42,024—21,013 件，倒序，另一台负责 |

两份任务各 21,012 件，交集为零，并集覆盖全部公开号。**保持仓库提供的任务文件和顺序，不要按机器上的文件时间重新排序，也不要自行重新切分。** 程序启动时检查清单哈希；修改任务会拒绝运行。

切换前原数据库已有少量后半正文，这些仍保留。B 机可能重新取得这少量记录，最终按“公开号＋正文 SHA-256”去重，不会丢弃原成果。两台都应使用各自的工作目录和数据库。

## B 机大量 404 的修复

请先阅读 [B 机编号修复与补抓步骤](docs/RECOVER_B.md)。v1.1.0 增加韩国编号、历史注册号和日本年号适配，日期核验，以及韩国公报 PDF 文字层补取。保持原数据库和任务清单不变，更新依赖后可先用 `--retry-failures` 补抓。

## 另一台电脑：运行 B 分片

先在另一台电脑登录有权访问本私有仓库的 GitHub 账号，再克隆：

```sh
gh repo clone deepinwine/patent-description-collector
cd patent-description-collector
```

也可以在 GitHub 页面下载并解压 ZIP，然后进入解压目录。

macOS / Linux：

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Windows PowerShell：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Windows 以下命令中的 `python` 可替换为 `.\.venv\Scripts\python.exe`，无需修改 PowerShell 执行策略。

初始化全字段总表（只导入元数据，不进行网络请求）：

```sh
python -m patent_collector init --workspace work-B
```

先少量验证，再运行全部后半任务：

```sh
python -m patent_collector run --task B --workspace work-B --limit 5
python -m patent_collector run --task B --workspace work-B
```

必须指定 `--task B`。程序只读取 B 清单，自动跳过该数据库中已经取得正文的公开号。后一次命令接着前一次的断点，不需重新初始化。

无需智慧芽账号、Google 账号或 API 密钥。网络必须能正常访问 Google Patents。

## A 机与已有数据库

新工作目录使用：

```sh
python -m patent_collector init --workspace work-A
python -m patent_collector run --task A --workspace work-A
```

已有本项目前身的数据库时，不要清空或重新下载，停止旧采集进程后指定原数据库：

```sh
python -m patent_collector run --task A --workspace /path/to/existing-work --db /path/to/existing-work/OCF专利全文.sqlite3
```

程序核对数据库公开号集合与当前总表一致后接续。所有已取得的正文、元数据、证据、分类和哈希记录保留。不要同时运行旧版采集器。

## 查看进度、停止和恢复

```sh
python -m patent_collector status --workspace work-B
```

`work-B/progress.json` 每件更新，包含本分片完成数、剩余数、最新公开号、状态和时间。`all_database_complete` 是本数据库的总完成数，`task_complete` 才是当前分片完成数。进度文件是最后一次记录，意外退出后需结合更新时间和系统进程判断是否仍运行。

- 正常停止：按 Ctrl+C，或在工作目录创建空文件 `STOP`。程序逐件提交事务。
- 恢复：移走 `STOP`，重新执行相同的 `run --task B --workspace work-B` 命令。
- 连接失败和临时网关故障（408、500、502、504）每轮最多尝试 3 次。重试前分别等待 3 秒、6 秒，跳转和重试也受请求间隔限制。连续 5 件连接失败后暂停，默认最多 12 轮网络暂停。
- 只跟随同站 HTTPS 专利页跳转。遇到验证页（含 HTTP 200）、跳转到验证地址、未解析的重定向、401、403、429、503 或带等待要求的错误响应，立即停止并返回退出码 2。不会切换代理或自动恢复。
- `progress.json` 中的 `paused_access_limit` 表示访问暂停。查看 `http_status`、`access_reason` 和 `not_before`（Unix 秒）。`access-pause.json` 记录最早可重试时间，取 `--access-pause`（默认 1800 秒）和服务器 `Retry-After` 中的较长值。旧参数 `--max-access-pauses` 仅用于兼容。等待结束且确认允许访问后，可手动重跑原命令。由任务池管理时保留共享暂停标记，按任务池的单件复核流程恢复。
- 任务有请求但整片没有一件完成时记为 `finished_empty` 并返回退出码 2。`batch` 仅在成功返回时自动导出该分片，受限或失败时保留已有导出文件和 SQLite 断点。
- 404、无说明书、正文公开号不符：分别记录，不用摘要、权项或同族其他公报冒充。部分列表编号与 Google 的编号格式存在差异，这些记录需要另行核对编号后补抓，不能仅凭 404 判定专利不存在。
- 本轮结束还会有限补抓连接失败项。未完成项见 `failures.csv`；`finished_with_gaps` 表示任务已遍历但仍有缺口，不等于全文齐全。

默认每件间隔 5 秒并复用 HTTPS 连接。两台网络条件不同，实际提速不一定正好翻倍。电脑休眠、断网会影响进度；关闭终端可能结束前台程序。需要长期后台运行时，使用操作系统常规进程管理工具，并保留日志。

## 输出结构

```text
work-B/
  patents.sqlite3
  html/                    # 取得的原始网页，gzip 压缩
  pdf/                     # 缺网页正文时取得的韩国公报 PDF
  progress.json
  failures.csv             # 本轮结束/暂停时生成
```

SQLite 表兼容原项目：`patents` 原始字段及状态；`inputs` 来源行；`documents` 正文、段落、URL、语言和哈希；`attempts` 请求记录；`classifications` 分类及证据；`settings` 数据集及分片身份。

说明书段落保留 `original_id`、`original_num`。`sequence` 仅是导出顺序，不冒充原公报段落编号。页面包含原文与翻译时，在段落中分列 `original_text` 和 `translated_text`；`description_text` 保留页面全部文字，`language` 是页面语言。图式、化学结构图和公式图片以原网页/原公报为准，程序未对这些图片做 OCR。PDF 补取文档以 source_page 标明实际页码，method 区分网页与 PDF 提取。

`complete` 表示取得匹配公开号的说明书文字，不表示技术分类、相关性或法律状态已经复核。其他状态的具体原因查 `attempts`。

## 合并两台结果

两台先停止采集，再完整复制各自工作目录，包含数据库、HTML 缓存和尚存的 `-wal` 文件。最好保持 SQLite 正常关闭，勿只复制正在写入的主文件，也不要让两台同时写网盘上的同一个数据库。

在放有两个工作目录的电脑运行，指定一个**新的输出目录/数据库**：

```sh
python -m patent_collector merge --target merged/patents.sqlite3 --inputs work-A/patents.sqlite3 work-B/patents.sqlite3
python -m patent_collector export --db merged/patents.sqlite3 --output merged/patents.jsonl
```

已有 A 机数据库可替换上面的 `work-A/patents.sqlite3` 路径。合并会核对相同 `dataset_id`、验证正文哈希、去重、复制可找到且哈希一致的 HTML，并重新映射分类证据的文档 ID。缺少原始 HTML 会明确统计，已保存的正文仍保留，不会伪造原文文件。

合并后的 SQLite / JSONL 用于后续分类。更改分类口径时可以重读本地正文，无需重新抓取已保存的内容。数据库、正文和日志不通过 Git 提交；本仓库只托管代码、固定总表及任务清单。

## 读取压缩总表

```python
import gzip, json
with gzip.open('data/patent_master.jsonl.gz', 'rt', encoding='utf-8') as rows:
    for line in rows:
        patent = json.loads(line)
        print(patent['publication'], patent['data']['Title'])
```

## 测试

```sh
python -m unittest discover -s tests -v
```

测试覆盖分片边界、逆序与已完成项跳过、任务篡改、UTF-8、原文与翻译分离、公开号不符、权项不能替代说明书、连接重试、访问限制、数据库去重、合并冲突及证据文档编号重映射。

早期流程参考：<https://github.com/deepinwine/google_patents_downloads>。当前版本在此基础需求上独立整理为可断点运行、可分片和可合并的采集流程。
