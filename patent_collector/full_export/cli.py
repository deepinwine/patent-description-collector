"""Command line of `full-export`: preflight / export / download / status.

The download keeps every exported Parquet object byte-for-byte. Before it starts, the disk, the official
egress price and the budget are checked; the number of threads is chosen by timing real shards, which
stay as part of the result.
"""
import concurrent.futures as cf
import datetime
import html
import json
import os
import pathlib
import re
import shutil
import sys
import time

import requests

from . import cost as co
from . import download as dl
from . import export as ex
from . import state as st
from .gcp import GcpRest

TUNE_LEVELS = (1, 4, 8, 16)
TUNE_SECONDS = 30
ASSUMED_BYTES_PER_SECOND = 5_000_000  # for the storage horizon until a real speed is measured
MIN_FREE_BYTES = 20 << 30
POST_DOWNLOAD_STORAGE_HOURS = 24
HOLD_HOURS = 24  # longest wait for a decision when the projection is between hard stop and budget
GCS_PRICING_URL = 'https://cloud.google.com/storage/pricing?hl=en'
EXIT_OK, EXIT_ERROR, EXIT_STOPPED, EXIT_BUDGET = 0, 1, 3, 4


def log(message):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), message, flush=True)


def stop_file(root):
    return root / '_meta' / 'STOP'


def load_objects(root):
    path = root / '_meta' / 'publications_objects.jsonl'
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def transferred(state, ledger):
    """What earlier runs already received: every object's wire bytes from the state, plus node probes kept only in the ledger."""
    rows = state.all()
    probes = [entry for entry in ledger.read() if entry.get('stage') == 'node_probe']
    return (sum(row['wire_bytes'] or 0 for row in rows) + sum(int(entry.get('bytes') or 0) for entry in probes),
            sum(row['requests'] or 0 for row in rows))


def context(root, credentials, budget_usd, reserve_usd):
    meta = root / '_meta'
    model = co.CostModel.load(meta / 'prices.json')
    ledger = co.Ledger(meta / 'ledger.jsonl')
    tracker = co.BudgetTracker(model, ledger, hard_stop_usd=float(budget_usd) - float(reserve_usd))
    state = st.State(meta / 'state.sqlite')
    objects = load_objects(root)
    state.load_objects(objects)
    tracker.wire_bytes, tracker.requests = transferred(state, ledger)  # without this a restart would forget what was paid
    tracker.add_cloud_objects(sum(int(o['size']) for o in objects), _timestamp(min(o['timeCreated'] for o in objects)))
    return model, ledger, tracker, state, objects


def _timestamp(value):
    return datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))


# ---- preflight ------------------------------------------------------------------------------
def check_disk(root, state):
    free = shutil.disk_usage(root).free
    remaining = sum(r['size'] - r['bytes_done'] for r in state.all() if r['state'] != 'verified')
    if free < remaining + MIN_FREE_BYTES:
        raise SystemExit(f'not enough disk: {free / co.GIB:.1f} GiB free, {remaining / co.GIB:.1f} GiB still to download')
    return free, remaining


def check_egress_price(model, root):
    """Re-read the official Cloud Storage egress price for the proxy's region and keep the higher one."""
    result = {'tier': None, 'listed_usd_per_gib': None, 'used_usd_per_gib': model.prices['gcs_egress_per_gib'], 'source': None}
    try:
        result['exit_country'] = requests.get('https://ipinfo.io/json', timeout=20).json().get('country')
    except Exception as exc:
        result['exit_country'] = f'unknown ({type(exc).__name__})'
    china = result['exit_country'] == 'CN'
    result['tier'] = 'China' if china else 'Asia (excluding China)'
    text = None
    for source in (GCS_PRICING_URL, '/tmp/patents_docs_dl/gcs_pricing.txt'):
        try:
            if source.startswith('http'):
                page = requests.get(source, headers={'Accept-Language': 'en-US'}, timeout=60).text
                text = html.unescape(re.sub(r'(?s)<[^>]+>', ' ', re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>', ' ', page)))
                result['source'] = source
            else:
                text = pathlib.Path(source).read_text(encoding='utf-8')
                result['source'] = 'saved copy of ' + GCS_PRICING_URL
            break
        except Exception:
            text = None
    if text:
        heading = 'Data transfer to China Destinations' if china else 'Data transfer to Asia Destinations'
        match = re.search(heading + r'.{0,400}?\$\s*([\d.]+)\s*/\s*1 gibibyte', text, re.S)
        if match:
            result['listed_usd_per_gib'] = float(match.group(1))
            result['used_usd_per_gib'] = max(model.prices['gcs_egress_per_gib'], result['listed_usd_per_gib'])
    model.prices['gcs_egress_per_gib'] = result['used_usd_per_gib']
    model.prices['egress_checked_on'] = co.utcnow()
    (root / '_meta' / 'prices.json').write_text(json.dumps(model.prices, indent=2) + '\n', encoding='utf-8')
    (root / '_meta' / 'egress_price_check.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    return result


def preflight(args):
    root = pathlib.Path(args.root)
    gcp = GcpRest(args.credentials, args.project)
    model, ledger, tracker, state, objects = context(root, args.credentials, args.budget_usd, args.reserve_usd)
    table = ex.table_snapshot(gcp, ex.SOURCE_TABLE)
    free, remaining = check_disk(root, state)
    price = check_egress_price(model, root)
    next(gcp.list_objects(args.bucket, prefix=''), None)
    counts = state.counts()
    print(json.dumps({
        'table': {k: table.get(k) for k in ('numRows', 'numBytes', 'lastModifiedTime', 'etag')},
        'objects': len(objects), 'export_gib': round(sum(int(o['size']) for o in objects) / co.GIB, 2),
        'local_states': {k: v['n'] for k, v in counts.items()}, 'remaining_gib': round(remaining / co.GIB, 2),
        'disk_free_gib': round(free / co.GIB, 1), 'egress': price,
        'storage_usd_per_gib_day': model.storage_usd(co.GIB, 86400),
        'hard_stop_usd': tracker.hard_stop_usd, 'budget_usd': args.budget_usd, 'safety_reserve_usd': args.reserve_usd,
    }, ensure_ascii=False, indent=2))
    return EXIT_OK


def export(args):
    root = pathlib.Path(args.root)
    gcp = GcpRest(args.credentials, args.project)
    model, ledger, tracker, state, objects = context(root, args.credentials, args.budget_usd, args.reserve_usd)
    job = ex.Export(root, gcp, args.bucket, table=ex.SOURCE_TABLE)

    def gate():
        worst = model.storage_usd(int(ex.table_snapshot(gcp, ex.SOURCE_TABLE)['numBytes']), 24 * 3600)
        co.Budget(ledger, model, args.budget_usd, args.reserve_usd).check(
            'extract export of the full table', tracker.buckets(), step_max_usd=worst, record=True)
        return True

    record = job.run(on_poll=lambda j: log(f'job {record_id(j)}: {j["status"].get("state")}'),
                     on_error=lambda exc: log(f'poll failed, retrying: {exc}'), before_submit=gate)
    if not ex.job_ok(record.get('job', {})):
        raise SystemExit(f'export job did not finish cleanly: {record.get("job", {}).get("status")}')
    record, objects = job.collect()
    total = sum(int(o['size']) for o in objects)
    print(json.dumps({'job_id': record['job_id'], 'export_id': record['export_id'], 'objects': len(objects),
                      'gib': round(total / co.GIB, 2)}, ensure_ascii=False, indent=2))
    return EXIT_OK


def record_id(job):
    return job.get('jobReference', {}).get('jobId', '?')


# ---- download -------------------------------------------------------------------------------
def tune(root, gcp, bucket, state, tracker, levels, seconds, stop):
    results = []
    for workers in levels:
        tracker.stop_event.clear()
        before, started = tracker.wire_bytes, time.monotonic()
        downloader = dl.Downloader(root, gcp, bucket, state, tracker, workers=workers, stop_file=stop, log=log)
        result = downloader.run(seconds=seconds)
        if tracker.blocked or result['stop_reason'] not in (None, 'time budget of this run reached'):
            raise dl.Stopped(result['stop_reason'])  # a signal, the STOP file or the budget ends the timing as well
        wire, elapsed = tracker.wire_bytes - before, time.monotonic() - started
        results.append({'workers': workers, 'bytes': wire, 'seconds': round(elapsed, 1), 'mb_per_second': round(wire / elapsed / 1e6, 2)})
        log(f'tune: {workers} thread(s) -> {wire / elapsed / 1e6:.1f} MB/s ({wire / co.GIB:.2f} GiB in {elapsed:.0f} s)')
    best = max(r['mb_per_second'] for r in results)
    chosen = next(r['workers'] for r in results if r['mb_per_second'] >= best * 0.9)
    (root / '_meta' / 'concurrency_test.json').write_text(json.dumps({'levels': results, 'chosen': chosen}, indent=2) + '\n', encoding='utf-8')
    tracker.stop_event.clear()
    return chosen, results


def early_exit(tracker, reason):
    """Exit code of a download that ended before everything was verified; a rerun resumes from the checkpoints."""
    if tracker.blocked:
        log('BUDGET STOP: ' + ', '.join(f'{k} ${v:.2f}' for k, v in tracker.buckets().items()))
        return EXIT_BUDGET
    log(f'stopped: {reason}; rerun to resume')
    return EXIT_STOPPED


def download(args):
    root = pathlib.Path(args.root)
    stop = stop_file(root)
    gcp = GcpRest(args.credentials, args.project)
    model, ledger, tracker, state, objects = context(root, args.credentials, args.budget_usd, args.reserve_usd)
    if stop.exists():
        raise SystemExit(f'{stop} exists: remove it to allow the download to run')
    free, remaining = check_disk(root, state)
    price = check_egress_price(model, root)
    log(f'egress price ${price["used_usd_per_gib"]}/GiB ({price["tier"]}, proxy exit {price["exit_country"]}, source {price["source"]})')
    tracker.set_undownloaded(remaining)
    horizon = max(remaining / ASSUMED_BYTES_PER_SECOND, 24 * 3600) + POST_DOWNLOAD_STORAGE_HOURS * 3600
    tracker.cleanup_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=horizon)
    buckets = tracker.buckets()
    log('cost before the download: ' + ', '.join(f'{k} ${v:.2f}' for k, v in buckets.items()) + f' (hard stop ${tracker.hard_stop_usd:.2f})')
    try:
        co.Budget(ledger, model, args.budget_usd, args.reserve_usd).check('download', buckets, record=True)
    except co.BudgetExceeded as exc:
        return hold(root, model, tracker, exc, args.budget_usd)
    gcp.warm_up()
    if args.workers:
        workers = args.workers
    else:
        try:
            workers, _ = tune(root, gcp, args.bucket, state, tracker, args.tune, args.tune_seconds, stop)
        except dl.Stopped as exc:
            return early_exit(tracker, str(exc))
    tracker.set_undownloaded(sum(r['size'] - r['bytes_done'] for r in state.all() if r['state'] != 'verified'))
    log(f'downloading with {workers} thread(s)')
    for round_no in range(1, args.max_rounds + 1):
        tracker.stop_event.clear()
        downloader = dl.Downloader(root, gcp, args.bucket, state, tracker, workers=workers, stop_file=stop, log=log,
                                   min_free_bytes=MIN_FREE_BYTES,
                                   max_bytes_per_second=args.max_mbps * 1_000_000 if args.max_mbps else None)
        result = downloader.run()
        if result['unfinished'] == 0:
            log(f'done: {result["objects"]["verified"]} objects, {result["rows_verified"]:,} rows, '
                f'{tracker.wire_bytes / co.GIB:.1f} GiB transferred')
            return EXIT_OK
        if tracker.blocked or stop.exists() or result['stop_reason']:  # budget, signal, STOP file, low disk: not a retry
            return early_exit(tracker, result['stop_reason'])
        log(f'round {round_no}: {result["unfinished"]} object(s) unfinished ({json.dumps(result["objects"])}); retrying in a minute')
        time.sleep(60)
    return EXIT_ERROR


def hold(root, model, tracker, exc, budget_usd):
    """Over the hard stop: keep the cloud export, report, and wait for a decision instead of downloading or deleting."""
    now = datetime.datetime.now(datetime.timezone.utc)
    buckets = tracker.buckets()
    within_budget = exc.projected_usd <= float(budget_usd)
    hold = {
        'at': co.utcnow(), 'projected_usd': round(exc.projected_usd, 2), 'hard_stop_usd': tracker.hard_stop_usd,
        'budget_usd': budget_usd, 'within_budget': within_budget,
        'buckets_usd': {key: round(value, 2) for key, value in buckets.items()},
        'cloud_objects_kept': True,
        'storage_usd_per_day_while_waiting': model.storage_usd(tracker.cloud_bytes, 86400),
        'wait_until': (now + datetime.timedelta(hours=HOLD_HOURS)).isoformat(timespec='seconds') if within_budget else None,
    }
    (root / '_meta' / 'HOLD.json').write_text(json.dumps(hold, indent=2) + '\n', encoding='utf-8')
    if within_budget:
        log(f'HOLD: projected ${exc.projected_usd:.2f} is above the hard stop ${tracker.hard_stop_usd:.2f} but within the '
            f'${float(budget_usd):.2f} budget. Cloud export kept; waiting at most {HOLD_HOURS} h for a decision '
            f'(storage about ${hold["storage_usd_per_day_while_waiting"]:.2f}/day). To continue, lower --reserve-usd accordingly.')
    else:
        log(f'HOLD: projected ${exc.projected_usd:.2f} exceeds the ${float(budget_usd):.2f} budget. Nothing downloaded, '
            'cloud export kept; waiting for instructions.')
    return EXIT_BUDGET


def status(args):
    root = pathlib.Path(args.root)
    model, ledger, tracker, state, objects = context(root, args.credentials, args.budget_usd, args.reserve_usd)
    counts = state.counts()
    remaining = sum(r['size'] - r['bytes_done'] for r in state.all() if r['state'] != 'verified')
    tracker.set_undownloaded(remaining)
    tracker.cleanup_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=POST_DOWNLOAD_STORAGE_HOURS)
    print(json.dumps({'objects': {k: v['n'] for k, v in counts.items()}, 'rows_verified': (counts.get('verified') or {}).get('rows'),
                      'remaining_gib': round(remaining / co.GIB, 2), 'disk_free_gib': round(shutil.disk_usage(root).free / co.GIB, 1),
                      'cost_usd': {k: round(v, 4) for k, v in tracker.buckets().items()},
                      'last_status': json.loads((root / '_meta' / 'status.json').read_text(encoding='utf-8')) if (root / '_meta' / 'status.json').exists() else None},
                     ensure_ascii=False, indent=2))
    return EXIT_OK


# ---- acceptance, catalog, report, cleanup ---------------------------------------------------
def _source(root):
    return (ex.load_json(root / '_meta' / 'publications_export.json') or {}), (ex.load_json(root / '_meta' / 'schema.json') or [])


def verify(args):
    from . import verify as vf
    root = pathlib.Path(args.root)
    model, ledger, tracker, state, objects = context(root, args.credentials, args.budget_usd, args.reserve_usd)
    record, fields = _source(root)
    started = time.monotonic()
    counts = state.counts()
    report = {
        'generated_at': co.utcnow(),
        'export': {'job_id': record.get('job_id'), 'export_id': record.get('export_id'), 'objects': len(objects),
                   'bytes': sum(int(o['size']) for o in objects)},
        'object_states': {k: v['n'] for k, v in counts.items()},
        'files': vf.file_checks(state, root, full=args.full, cache_path=root / '_meta' / 'file_checksum_cache.json'),
        'source_at_export': {'before': record.get('source_before'), 'after': record.get('source_after')},
    }
    if args.credentials or os.environ.get('GOOGLE_APPLICATION_CREDENTIALS'):
        try:
            report['source_now'] = ex.table_snapshot(GcpRest(args.credentials, args.project), ex.SOURCE_TABLE)
        except Exception as exc:  # the acceptance must not fail because a metadata read did
            report['source_now'] = {'error': str(exc)[:200]}
    report['parquet'], report['parquet']['schema_arrow'] = vf.parquet_checks(state, root, fields)
    report['schema_diff_vs_bigquery'] = vf.schema_vs_bigquery(state, root, fields) if fields else ['schema.json missing']
    # on disk before the DuckDB statistics: that step is the one that can run out of memory, and these took 16 minutes
    (root / '_meta' / 'acceptance_files.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')
    rows = state.all()
    wire = sum(r['wire_bytes'] or 0 for r in rows)
    useful = sum(r['size'] for r in rows if r['state'] == 'verified')
    tracker.set_undownloaded(sum(r['size'] - r['bytes_done'] for r in rows if r['state'] != 'verified'))
    report['traffic'] = {'wire_bytes': wire, 'useful_bytes': useful, 'retransmit_bytes': wire - useful,
                         'http_requests': sum(r['requests'] or 0 for r in rows)}
    report['cost_usd'] = {k: round(v, 4) for k, v in tracker.buckets().items()}
    report['disk'] = {'data_bytes': sum(p.stat().st_size for p in (root / 'publications').rglob('*') if p.is_file()),
                      'free_bytes': shutil.disk_usage(root).free}
    data = vf.data_dir(root)
    if data and any(data.glob('*.parquet')):
        from ..profile import acceptance as profile_stats
    if data and any(data.glob('*.parquet')):
        source = f'{data.name}:{sum(1 for _ in data.glob("*.parquet"))}'
        saved = ex.load_json(root / '_meta' / 'acceptance_duckdb.json') or {}
        done = saved if saved.get('_source') == source else {}  # statistics an earlier run saved for these very shards
        progress = dict(done)

        def keep(label, result):  # the DuckDB statistics are the step that can run out of memory: save each one as it completes
            progress[label] = result
            ex.save_json(root / '_meta' / 'acceptance_duckdb.json', dict(progress, _source=source))

        con = profile_stats.open_complete(root, report['parquet']['rows_total'])  # the profile extraction of exactly these shards
        if con is not None:
            log('DuckDB statistics come from the profile extraction (profile/profile.duckdb); the shards are not scanned again')
            try:
                report['duckdb'] = profile_stats.statistics(con, log=log)
            finally:
                con.close()
            for label, result in report['duckdb'].items():
                if label in profile_stats.LABELS:
                    keep(label, result)
            report['duckdb_source'] = 'profile/profile.duckdb: computed from the single-pass extraction, not from a new scan of the shards'
        else:
            report['duckdb'] = vf.duckdb_stats(data, fields, effective_text=args.effective_text, on_result=keep, done=done)
            report['duckdb_source'] = 'direct scan of the shards'
    report['elapsed_seconds'] = round(time.monotonic() - started, 1)
    (root / '_meta' / 'acceptance.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')
    report['duckdb'] = {key: value for key, value in report['duckdb'].items() if key != '_source'}
    summary = {k: report[k] for k in ('object_states', 'files', 'parquet', 'schema_diff_vs_bigquery', 'traffic', 'cost_usd', 'elapsed_seconds')}
    if 'duckdb' in report:
        summary['duckdb_seconds'] = {k: v['seconds'] for k, v in report['duckdb'].items()}
        summary['offices'] = len(report['duckdb']['by_office']['rows'])
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return EXIT_OK


def catalog(args):
    from . import verify as vf
    print(json.dumps(vf.write_catalog(pathlib.Path(args.root)), ensure_ascii=False, indent=2))
    return EXIT_OK


def report(args):
    root = pathlib.Path(args.root)
    acceptance = ex.load_json(root / '_meta' / 'acceptance.json')
    if not acceptance:
        raise SystemExit('run `full-export verify` first')
    totals = ex.load_json(root / '_meta' / 'export_totals.json') or {}
    tune = ex.load_json(root / '_meta' / 'concurrency_test.json') or {}
    nodes = ex.load_json(root / '_meta' / 'node_rank.json') or ex.load_json(root / '_meta' / 'node_test.json') or {}
    candidates = (ex.load_json(root / '_meta' / 'node_candidates.json') or {}).get('order') or []
    switches = [entry for entry in co.Ledger(root / '_meta' / 'ledger.jsonl').read() if entry.get('stage') == 'node_switch']
    rows = [json.loads(line) for line in (root / '_meta' / 'progress.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()] if (root / '_meta' / 'progress.jsonl').exists() else []
    rates = [r['bytes_per_second'] for r in rows if r.get('bytes_per_second')]
    first, last = (rows[0], rows[-1]) if rows else ({}, {})
    span = (datetime.datetime.fromisoformat(last['at']) - datetime.datetime.fromisoformat(first['at'])).total_seconds() if len(rows) > 1 else 0
    traffic, cost = acceptance['traffic'], acceptance['cost_usd']
    gib = co.GIB
    by_office = {r['country_code']: r for r in acceptance.get('duckdb', {}).get('by_office', {}).get('rows', [])}
    effective = acceptance.get('duckdb', {}).get('effective_text_by_office', {}).get('rows', [])
    source_bytes = int((acceptance.get('source_at_export', {}).get('after') or {}).get('numBytes') or 0)
    lines = [
        '# Google Patents 公开数据表全量下载报告', '', f'生成时间：{co.utcnow()}', '',
        '## 规模与完整性', '',
        f'- 源表：`patents-public-data.patents.publications`，导出任务 `{acceptance["export"]["job_id"]}`（导出编号 {acceptance["export_id"]}）',
        f'- 导出时源表：{int(source_bytes):,} 字节（{source_bytes / gib:,.1f} GiB），{int((acceptance.get("source_at_export", {}).get("after") or {}).get("numRows") or 0):,} 行',
        f'- 导出文件：{acceptance["export"]["objects"]:,} 个 Parquet（ZSTD），压缩后 {acceptance["export"]["bytes"] / gib:,.1f} GiB',
        f'- 压缩率：{source_bytes / acceptance["export"]["bytes"]:.2f} 倍' if acceptance['export']['bytes'] else '- 压缩率：n/a',
        f'- 本地记录数（Parquet 元数据合计）：{acceptance["parquet"]["rows_total"]:,}；Schema 变体数：{acceptance["parquet"]["schema_variants"]}；与 BigQuery Schema 的差异：{acceptance["schema_diff_vs_bigquery"] or "无"}',
        f'- 文件状态：{acceptance["object_states"]}；缺失 {acceptance["files"]["missing_count"]}，大小不符 {len(acceptance["files"]["size_mismatch"])}，校验值重算：{"是" if acceptance["files"]["checksums_recomputed"] else "否（沿用下载时的校验）"}，不符 {len(acceptance["files"]["bad_checksum"])}，残留临时文件 {acceptance["files"]["leftover_part_count"]}',
        f'- 磁盘占用：{acceptance["disk"]["data_bytes"] / gib:,.1f} GiB', '',
        '## 各专利局记录数与有效文本覆盖率', '',
        '| 专利局 | 记录数 | 占比 | 有说明书条目 | 有权项条目 | 说明书有效文本 | 权项有效文本 |', '|---|---:|---:|---:|---:|---:|---:|',
    ]
    total = acceptance['parquet']['rows_total'] or 1
    for row in acceptance.get('duckdb', {}).get('by_office', {}).get('rows', []):
        eff = next((e for e in effective if e['country_code'] == row['country_code']), {})
        pct = lambda a, b: f'{100 * a / b:.1f}%' if b else 'n/a'
        lines.append(f"| {row['country_code']} | {row['records']:,} | {pct(row['records'], total)} | {pct(row['with_description_entry'], row['records'])} | {pct(row['with_claims_entry'], row['records'])} | "
                     f"{pct(eff.get('with_description_text'), row['records']) if eff else '未统计'} | {pct(eff.get('with_claims_text'), row['records']) if eff else '未统计'} |")
    if acceptance.get('duckdb', {}).get('effective_text_by_office'):
        all_text = acceptance['duckdb'].get('effective_text_by_office', {}).get('rows', [])
        n = sum(r['records'] for r in all_text) or 1
        lines += ['', f'合计：说明书有效文本覆盖率 {100 * sum(r["with_description_text"] for r in all_text) / n:.2f}%，权项有效文本覆盖率 {100 * sum(r["with_claims_text"] for r in all_text) / n:.2f}%']
    else:
        lines += ['', '（有效文本覆盖率需要 `full-export verify --effective-text`，本次未统计；上表的“条目”只表示数组非空。）']
    lines += [
        '', '## 流量、费用与速度', '',
        f'- 实际下载流量：{traffic["wire_bytes"] / gib:,.1f} GiB（有效 {traffic["useful_bytes"] / gib:,.1f} GiB，重传 {traffic["retransmit_bytes"] / gib:,.2f} GiB），HTTP 请求 {traffic["http_requests"]:,} 次',
        f'- 费用（美元）：已发生 {cost.get("incurred", 0):.2f}（其中出站 {traffic["wire_bytes"] / gib * model_price(root):.2f}），未下载 {cost.get("undownloaded", 0):.2f}，存储待计 {cost.get("storage", 0):.2f}；硬停线 200.00，预算 250.00',
        f'- 下载速度：平均 {traffic["useful_bytes"] / span / 1e6:.1f} MB/s（{span / 3600:.1f} 小时），峰值 {max(rates) / 1e6 if rates else 0:.1f} MB/s',
        f'- 线程数：{tune.get("chosen") or "见下载日志"}；代理节点实测吞吐（8 线程、新连接）最快：' + ', '.join(f"{r['node']} {r['mb_per_second']} MB/s（出口 {r.get('exit', '?')}）" for r in sorted(nodes.get('second') or nodes.get('phase1') or [], key=lambda r: -r['mb_per_second'])[:3]),
        f'- 代理节点：按 `_meta/node_candidates.json` 的顺序选用（{" → ".join(candidates) if candidates else "未记录"}），下载期间按速度自动切换 {len(switches)} 次',
        '', '## 如何使用', '',
        '```sql', f"CONNECT '{root / 'catalog.duckdb'}';", 'SELECT count(*) FROM publications;', 'SELECT * FROM publications WHERE publication_number = \'US7654321B2\';',
        'SELECT country_code, count(*) FROM publications GROUP BY 1 ORDER BY 2 DESC;', 'SELECT * FROM publications_head LIMIT 5;  -- 50 个分片的快速样本', '```', '',
        f'数据文件：`{root}/publications/{acceptance["export_id"]}/*.parquet`（Google 导出的原始文件，未改写）。`full-export status` 查看进度，`_meta/ledger.jsonl` 是费用台账，`_meta/node_test.json` 是节点测速记录。',
    ]
    text = '\n'.join(lines) + '\n'
    (root / '_meta' / 'REPORT.md').write_text(text, encoding='utf-8')
    print(text)
    return EXIT_OK


def model_price(root):
    return co.CostModel.load(root / '_meta' / 'prices.json').prices['gcs_egress_per_gib']


def cleanup(args):
    root = pathlib.Path(args.root)
    model, ledger, tracker, state, objects = context(root, args.credentials, args.budget_usd, args.reserve_usd)
    unfinished = sum(v['n'] for k, v in state.counts().items() if k != 'verified')
    acceptance = ex.load_json(root / '_meta' / 'acceptance.json')
    healthy = acceptance and not unfinished and not acceptance['files']['missing_count'] and not acceptance['files']['bad_checksum'] and not acceptance['parquet']['unreadable_count']
    if unfinished or not healthy:
        message = f'{unfinished} object(s) not verified locally' if unfinished else 'no clean acceptance report; run `full-export verify` first'
        if not args.yes or not args.force:
            raise SystemExit(f'refusing to delete the cloud export: {message} (nothing deleted)')
    gcp = GcpRest(args.credentials, args.project)
    names = [o['name'] for o in objects]
    if not args.yes:
        print(f'{len(names)} object(s) would be deleted from gs://{args.bucket}; rerun with --yes')
        return EXIT_OK
    with cf.ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda name: gcp.delete_object(args.bucket, name), names))
    left = sum(1 for _ in gcp.list_objects(args.bucket, prefix='publications/'))
    tracker.remove_cloud_objects(sum(int(o['size']) for o in objects))
    ledger.append(type='note', event='cloud cleanup', deleted_objects=len(names), remaining_objects=left)
    ex.save_json(root / '_meta' / 'cleanup.json', {'at': co.utcnow(), 'deleted': len(names), 'remaining': left})
    print(json.dumps({'deleted': len(names), 'remaining_under_prefix': left}))
    return EXIT_OK


ACTIONS = {'preflight': preflight, 'export': export, 'download': download, 'status': status,
           'verify': verify, 'catalog': catalog, 'report': report, 'cleanup': cleanup}


def run(args):
    return ACTIONS[args.export_action](args)
