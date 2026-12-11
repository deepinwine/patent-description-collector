"""Argument parser of `profile`; kept free of heavy imports so the main CLI can always register it."""
ACTION_HELP = {
    'sizes': '各字段实际压缩存储容量（只读 Parquet 页脚，不读数据）',
    'extract': '唯一的一遍全表扫描：定位信息、小字段、有效文本标志、分类号、申请人写入 profile.duckdb（分批事务提交，可续跑）',
    'titleindex': '在抽样分片上建标题摘要索引原型，测容量和性能，推算全库的代价',
    'rules': '把半导体分类筛选规则装入 profile.duckdb，标出各领域、各层级的候选文献',
    'stats': '只在 profile.duckdb 上计算全部统计表并写成 CSV',
    'report': '生成 JSON 数据画像和 Markdown 分析报告',
    'all': '依次执行 sizes、extract、titleindex、rules、stats、report',
}


def add_subparser(sub):
    p = sub.add_parser('profile', help='全球专利数据库数据画像：只用本地 DuckDB 和 Parquet，不访问 BigQuery')
    actions = p.add_subparsers(dest='profile_action', required=True)
    for name, text in ACTION_HELP.items():
        a = actions.add_parser(name, help=text)
        a.add_argument('--root', default='.', help='数据目录（含 publications/ 和 _meta/）')
        a.add_argument('--out', help='输出目录（默认 <数据目录>/profile）')
        if name in ('extract', 'titleindex', 'rules', 'stats', 'report', 'all'):
            a.add_argument('--threads', type=int, help='DuckDB 线程数（默认 CPU 核数减 8，至少 4）')
            a.add_argument('--memory-gb', type=float, help='DuckDB 内存上限 GB（默认可用内存的一半，至多 12）')
        if name in ('extract', 'titleindex', 'all'):
            a.add_argument('--limit-files', type=int, help='只处理前 N 个分片（试跑用）')
        if name in ('extract', 'all'):
            a.add_argument('--restart', action='store_true', help='丢掉已有抽取结果从头开始')
        if name in ('titleindex', 'all'):
            a.add_argument('--sample-every', type=int, default=36, help='每几个分片取一个做标题摘要索引原型（默认 36）')
    return p
