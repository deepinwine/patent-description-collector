"""Argument parser of `baseline`; kept free of heavy imports so the main CLI can always register it."""
ACTION_HELP = {
    'snapshot': '写快照清单：每个分片的身份与校验值、画像库状态、代码提交与标签、规则版本、依赖版本、命令、随机种子、路径',
    'verify': '拿磁盘现状对照快照清单：分片数量、大小、修改时间、抽样或全部校验值、画像库与产物；只读',
    'drill': '恢复演练：按固定种子抽样分片、元数据、规则和画像库，恢复到隔离目录并验证可用；不写源目录',
    'gcs': '云端现状，只看本地记录、不访问云端：证据日期、容量依据、按保留天数估算的存储费',
}


def add_subparser(sub):
    p = sub.add_parser('baseline', help='可复现基线：快照清单、核对与恢复演练')
    actions = p.add_subparsers(dest='baseline_action', required=True)
    for name, text in ACTION_HELP.items():
        a = actions.add_parser(name, help=text)
        a.add_argument('--root', required=True, help='数据目录（含 publications/、_meta/、profile/）')
        if name == 'snapshot':
            a.add_argument('--out', required=True, help='清单的输出目录（本轮独立目录，如 <数据目录>/phase2/p0）')
            a.add_argument('--repo', help='代码仓库（默认：本程序所在的仓库）')
            a.add_argument('--seed', type=int, default=20261211, help='记入清单的随机种子，后续抽样都用它')
            a.add_argument('--record-command', dest='commands', action='append', default=[], help='记入清单的命令，可重复')
            # the option's dest must not be ``command``: that is the name of the top-level subcommand
            a.add_argument('--no-hash-db', action='store_true', help='不计算画像库的 SHA-256（默认计算，要读一遍 27 GiB）')
        if name in ('verify', 'drill'):
            a.add_argument('--manifest', required=True, help='snapshot 写出的 snapshot_manifest.json')
            a.add_argument('--repo', help='代码仓库（默认用清单里记的路径）')
        if name == 'verify':
            a.add_argument('--checksums', choices=('none', 'sample', 'all'), default='sample',
                           help='重算哪些分片的校验值：不算、按种子抽样（默认 20 个）、全部（要读 618.8 GiB）')
            a.add_argument('--sample', type=int, default=20, help='抽样校验的分片数')
            a.add_argument('--hash-db', action='store_true', help='同时重算画像库的 SHA-256')
            a.add_argument('--out', help='把完整报告写成 JSON')
        if name == 'drill':
            a.add_argument('--dest', required=True, help='隔离目录（恢复到它的 restore/ 子目录，建议放在另一块物理盘上）')
            a.add_argument('--shards', type=int, default=20, help='抽样恢复的分片数')
            a.add_argument('--rules', type=int, default=20, help='逐条比对的规则数')
            a.add_argument('--meta', type=int, default=10, help='抽样恢复的元数据文件数')
            a.add_argument('--skip-db', action='store_true', help='不复制画像库（轻量演练）')
        if name == 'gcs':
            a.add_argument('--out', required=True, help='结果写成 JSON 的路径')
            a.add_argument('--as-of', help='估算截止时刻（ISO 8601），默认现在')
    return p
