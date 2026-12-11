"""Argument parser of `full-export`; kept free of heavy imports so the main CLI can always register it."""
TUNE_LEVELS = (1, 4, 8, 16)
TUNE_SECONDS = 30
ACTION_HELP = {
    'preflight': '只做不花钱的检查：源表快照、磁盘空间、官方出站单价、桶访问、预算',
    'export': '提交（或续等）全表 Extract Job 并列出导出的对象',
    'download': '下载全部导出对象为本地原始 Parquet（断点续传，超预算自动停）',
    'status': '查看进度、剩余量与费用分桶',
    'verify': '验收：文件校验值、Parquet 元数据、总记录数、Schema 一致性、DuckDB 统计',
    'catalog': '建立 DuckDB 视图，直接读取原始 Parquet（不复制、不重写）',
    'report': '生成最终报告（体积、压缩率、记录数、各局记录数、流量、费用、速度、全文覆盖率）',
    'cleanup': '验收通过后删除 Cloud Storage 里的临时导出对象',
}


def add_subparser(sub):
    p = sub.add_parser('full-export', help='Google Patents 公开数据表全量导出到本地 Parquet（Extract Job → Cloud Storage → 原样下载），带预算硬停与断点续传')
    actions = p.add_subparsers(dest='export_action', required=True)
    for name in ACTION_HELP:
        a = actions.add_parser(name, help=ACTION_HELP[name])
        a.add_argument('--root', default='.', help='数据目录（含 _meta/）')
        if name in ('preflight', 'export', 'download', 'cleanup'):
            a.add_argument('--bucket', required=True, help='Cloud Storage 存储桶名称')
        if name != 'catalog':
            a.add_argument('--credentials', help='服务账号密钥路径（默认取 GOOGLE_APPLICATION_CREDENTIALS）')
            a.add_argument('--project', help='GCP 项目 ID（默认取密钥里的项目）')
        a.add_argument('--budget-usd', type=float, default=250.0, help='任务总预算（美元，默认 250）')
        a.add_argument('--reserve-usd', type=float, default=50.0, help='安全余量（美元，默认 50）；预算减去余量即硬停线')
        if name == 'download':
            a.add_argument('--workers', type=int, help='并发线程数；不给则用正式分片实测各档线程后自动选择')
            a.add_argument('--tune', type=int, nargs='+', default=list(TUNE_LEVELS), help='测速的线程数档位（默认 1 4 8 16）')
            a.add_argument('--tune-seconds', type=int, default=TUNE_SECONDS, help='每档测速时长（秒，默认 30）')
            a.add_argument('--max-mbps', type=float, help='可选的全局限速（MB/s）')
            a.add_argument('--max-rounds', type=int, default=30, help='失败对象自动重试的轮数上限（默认 30）')
        if name == 'verify':
            a.add_argument('--full', action='store_true', help='重算每个本地文件的 CRC32C/MD5（完整读一遍磁盘）')
            a.add_argument('--effective-text', action='store_true', help='统计各局说明书/权利要求的有效文本覆盖率（要读完全部正文列，较慢）')
        if name == 'cleanup':
            a.add_argument('--yes', action='store_true', help='确认删除云端对象（不给出则只列出将要删除的数量）')
    return p
