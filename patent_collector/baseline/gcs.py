"""The cloud side of the export, from the records on disk only.

Nothing here talks to Google Cloud: listing the bucket is a billable class of operation and costs free-tier quota, so the
position is reconstructed from the export's own records (object list, download ledger, price table) and dated accordingly.
What it cannot know -- whether the objects are still there, the bucket's storage class, the credit balance -- is listed as
not verified instead of being assumed.
"""
import datetime
import json
import pathlib
import sqlite3

from ..profile.common import load_json

GIB = 2 ** 30
RETENTION_DAYS = (7, 30, 90, 180, 365)


def position(root, as_of=None):
    """Objects, evidence dates and the cost of keeping them, for ``RETENTION_DAYS`` days from ``as_of``."""
    meta = pathlib.Path(root) / '_meta'
    export = load_json(meta / 'publications_export.json') or {}
    prices = load_json(meta / 'prices.json') or {}
    objects = [json.loads(line) for line in (meta / 'publications_objects.jsonl').read_text(encoding='utf-8').splitlines()
               if line.strip()]
    created = sorted(item['timeCreated'] for item in objects)
    con = sqlite3.connect(f'file:{meta / "state.sqlite"}?mode=ro', uri=True)
    try:
        states = dict(con.execute('SELECT state, count(*) FROM objects GROUP BY state').fetchall())
        last_verified = con.execute('SELECT max(updated_at) FROM objects').fetchone()[0]
        first_verified = con.execute('SELECT min(updated_at) FROM objects').fetchone()[0]
        wire_bytes = con.execute('SELECT sum(wire_bytes) FROM objects').fetchone()[0]
    finally:
        con.close()
    as_of = as_of or datetime.datetime.now(datetime.timezone.utc)
    first = datetime.datetime.fromisoformat(created[0].replace('Z', '+00:00'))
    gib = sum(int(item['size']) for item in objects) / GIB
    per_hour = prices.get('gcs_storage_per_gib_hour')
    per_day = gib * per_hour * 24
    hours = (as_of - first).total_seconds() / 3600
    return dict(
        bucket=export.get('bucket'), prefix=str(pathlib.PurePosixPath(objects[0]['name']).parent) if objects else None,
        objects=len(objects), bytes=sum(int(item['size']) for item in objects), gib=round(gib, 1),
        object_states_in_ledger=states,
        evidence=dict(
            objects_created_between=[created[0], created[-1]],
            last_object_verified_from_cloud=datetime.datetime.fromtimestamp(last_verified, datetime.timezone.utc).isoformat(
                timespec='seconds') if last_verified else None,
            basis='the export\'s object list (_meta/publications_objects.jsonl) and the download ledger (_meta/state.sqlite); '
                  'no request was made to the cloud in this phase',
            live_checked=False),
        not_verified=['the objects are still in the bucket (nobody deleted them as far as the records go)',
                      'the bucket\'s storage class; Standard in US multi-region is assumed, as the price table records',
                      'the credit balance and what was actually charged; the account was a free trial on 2026-12-10'],
        spent=dict(
            egress_usd_by_wire_bytes=round(wire_bytes / GIB * prices['gcs_egress_per_gib'], 2),
            storage_accrued_usd=round(gib * per_hour * hours, 2), accrued_through=as_of.isoformat(timespec='seconds'),
            total_usd=round(wire_bytes / GIB * prices['gcs_egress_per_gib'] + gib * per_hour * hours, 2),
            note='computed here from the recorded prices; the tracker of the download reported 74.714 US dollars incurred by '
                 '2026-12-11T00:17Z, which is the same egress plus the storage of those hours'),
        keeping_it=dict(price_usd_per_gib_hour=per_hour, price_usd_per_day=round(per_day, 4), price_source=prices.get('prices_source'),
                        price_checked_on=prices.get('prices_checked_on'),
                        more_usd_by_retention_days={str(days): round(days * per_day, 2) for days in RETENTION_DAYS}),
        redownload_if_deleted=dict(egress_usd=round(gib * prices['gcs_egress_per_gib'], 2),
                                   note='the export job itself is free and took about 4 minutes; downloading the objects took '
                                        f'{(last_verified - first_verified) / 3600:.1f} hours through the proxy at 20–84 MiB/s'))


def save(root, out, as_of=None):
    from ..profile.common import save_json
    result = position(root, as_of)
    save_json(out, dict(result, schema='patent-collector/gcs-position/1'))
    return result
