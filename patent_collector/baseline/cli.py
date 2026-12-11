"""Command line of `baseline`: snapshot / verify / drill. The data directory is only read; everything written goes to the
directories given on the command line."""
import json
import pathlib

from . import drill, snapshot as sn

REPO = pathlib.Path(__file__).resolve().parents[2]
SKIP = ('field_counts', 'extract_meta')     # too long for the terminal; they are in the report file


def shown(value, limit=5):
    """A copy of a report for the terminal: long lists are cut to a few examples."""
    if isinstance(value, dict):
        return {key: shown(item, limit) for key, item in value.items() if key not in SKIP}
    if isinstance(value, list) and len(value) > limit:
        return f'{len(value)} 项，例如 {value[:limit]}'
    return value


def run(args):
    root = pathlib.Path(args.root)
    if args.baseline_action == 'snapshot':
        manifest = sn.build(root, args.out, pathlib.Path(args.repo or REPO), args.seed, args.commands,
                            hash_db=not args.no_hash_db)
        print(json.dumps(dict(snapshot_id=manifest['snapshot_id'], manifest=manifest['paths']['manifest'],
                              shards=manifest['shards']['count'], shard_table=manifest['shards']['table'],
                              database_sha256=manifest['profile']['database']['sha256'],
                              code=dict(commit=manifest['code']['commit'], tags_at_head=manifest['code']['tags_at_head'],
                                        uncommitted=manifest['code']['uncommitted']),
                              rules=manifest['rules']['counts'], dependencies=manifest['dependencies'],
                              devices=manifest['devices']), ensure_ascii=False, indent=2))
        return 0
    if args.baseline_action == 'gcs':
        import datetime
        from . import gcs
        result = gcs.save(root, args.out, datetime.datetime.fromisoformat(args.as_of) if args.as_of else None)
        print(json.dumps(shown(result), ensure_ascii=False, indent=2))
        return 0
    repo = pathlib.Path(args.repo) if getattr(args, 'repo', None) else pathlib.Path(sn.load_json(args.manifest)['paths']['repo'])
    if args.baseline_action == 'verify':
        report = sn.verify(root, repo, args.manifest, args.checksums, args.sample, args.hash_db)
        if args.out:
            sn.save_json(args.out, report)
        print(json.dumps(shown(report), ensure_ascii=False, indent=2))
        return 0 if report['ok'] else 1
    report = drill.run(root, args.manifest, args.dest, args.shards, args.rules, args.meta, skip_db=args.skip_db)
    print(json.dumps(shown(report), ensure_ascii=False, indent=2))
    return 0 if report['ok'] else 1
