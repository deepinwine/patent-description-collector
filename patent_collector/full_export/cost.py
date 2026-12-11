"""Cost ledger and budget guard for `full-export`.

Every dollar figure in the pipeline comes from here. Prices live in ``_meta/prices.json`` so they can be
corrected without a code change, the ledger is an append-only JSONL audit trail, and :class:`Budget` is the
program-level stop: no cost-incurring step starts unless its worst case still fits under the hard stop.
"""
import datetime
import json
import os
import pathlib
import threading

GIB = float(1 << 30)
DEFAULT_PRICES = {
    'gcs_storage_per_gib_hour': 0.000035616,  # Cloud Storage, multi-region (US), Standard storage
    'gcs_egress_per_gib': 0.12,               # Data transfer to Asia destinations, 0-10 TiB tier
    'inter_region_per_gib': 0.0,              # BigQuery US multi-region -> bucket in US multi-region
    'bq_extract_job_usd': 0.0,                # Extract jobs on the shared slot pool
    'prices_checked_on': '2026-12-10',
    'prices_source': 'https://cloud.google.com/bigquery/pricing , https://cloud.google.com/storage/pricing',
}
ALERT_THRESHOLDS_USD = (50, 100, 150, 200, 230, 250)


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


class CostModel:
    def __init__(self, prices):
        self.prices = prices

    @classmethod
    def load(cls, path):
        path = pathlib.Path(path)
        if not path.exists():
            path.write_text(json.dumps(DEFAULT_PRICES, indent=2) + '\n', encoding='utf-8')
        return cls(json.loads(path.read_text(encoding='utf-8')))

    def storage_usd(self, size_bytes, seconds):
        return size_bytes / GIB * self.prices['gcs_storage_per_gib_hour'] * seconds / 3600

    def egress_usd(self, num_bytes):
        return num_bytes / GIB * self.prices['gcs_egress_per_gib']


class Ledger:
    """Append-only JSONL. ``type`` is one of config / estimate / actual / gate / alert / note."""

    def __init__(self, path):
        self.path = pathlib.Path(path)
        self._lock = threading.Lock()

    def append(self, **entry):
        record = {'ts': utcnow(), **entry}
        with self._lock, self.path.open('a', encoding='utf-8') as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + '\n')
            fh.flush()
            os.fsync(fh.fileno())

    def read(self):
        if not self.path.exists():
            return []
        records = []
        for line in self.path.read_text(encoding='utf-8').splitlines():
            if line.strip():
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # torn last line after a crash
        return records


class BudgetExceeded(RuntimeError):
    def __init__(self, step, projected_usd, hard_stop_usd, buckets):
        detail = ', '.join(f'{key} ${value:.2f}' for key, value in buckets.items())
        super().__init__(f'budget stop before "{step}": projected ${projected_usd:.2f} > hard stop ${hard_stop_usd:.2f} ({detail})')
        self.step = step
        self.projected_usd = projected_usd
        self.hard_stop_usd = hard_stop_usd
        self.buckets = buckets


class BudgetTracker:
    """Thread-safe cost buckets shared by all download threads.

    The buckets are disjoint and are simply summed, so nothing is dropped or counted twice:

    incurred      egress already received (wire bytes, re-transmits included) + storage already billed
    reserved      egress of the part of the objects that are being downloaded right now
    undownloaded  egress of the objects nobody is downloading yet
    storage       storage still to be billed until the planned cleanup time

    The hard stop (task budget minus the safety reserve) is enforced on the sum: once it would be
    crossed, ``stop_event`` is set and no further byte is requested.
    """

    def __init__(self, model, ledger, hard_stop_usd, thresholds=ALERT_THRESHOLDS_USD):
        self.model = model
        self.ledger = ledger
        self.hard_stop_usd = float(hard_stop_usd)
        self.thresholds = thresholds
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.wire_bytes = 0
        self.requests = 0
        self.cloud_bytes = 0
        self.cloud_created = None  # datetime, UTC
        self.reservations = {}  # object name -> bytes still to fetch
        self.undownloaded_bytes = 0
        self.cleanup_at = None  # datetime, UTC; storage is budgeted until then
        self.alerted = set()
        self.blocked = False

    def add_cloud_objects(self, size_bytes, created_at):
        with self.lock:
            self.cloud_bytes += int(size_bytes)
            if created_at and (self.cloud_created is None or created_at < self.cloud_created):
                self.cloud_created = created_at
            self._enforce()

    def remove_cloud_objects(self, size_bytes):
        with self.lock:
            self.cloud_bytes -= int(size_bytes)
            self._enforce()

    def set_undownloaded(self, num_bytes):
        with self.lock:
            self.undownloaded_bytes = int(num_bytes)
            self._enforce()

    def reserve(self, name, remaining_bytes):
        """Move an object from "not started" to "in flight"; its remaining bytes are reserved as a worst case."""
        with self.lock:
            if name in self.reservations:
                raise RuntimeError(f'{name} reserved twice')
            self.undownloaded_bytes -= remaining_bytes
            self.reservations[name] = remaining_bytes
            self._enforce()

    def progress(self, name, num_bytes, requests=0):
        with self.lock:
            self.wire_bytes += num_bytes
            self.requests += requests
            if name in self.reservations:
                self.reservations[name] = max(0, self.reservations[name] - num_bytes)
            self._enforce()

    def release(self, name, remaining_bytes):
        """Give an unfinished object back to "not started" (retry later or resume after a stop)."""
        with self.lock:
            self.reservations.pop(name, None)
            self.undownloaded_bytes += max(0, remaining_bytes)
            self._enforce()

    def buckets(self, now=None):
        now = now or datetime.datetime.now(datetime.timezone.utc)
        model = self.model
        incurred = model.egress_usd(self.wire_bytes) + self.requests * 0.0004 / 10000
        reserved = model.egress_usd(sum(self.reservations.values()))
        undownloaded = model.egress_usd(self.undownloaded_bytes)
        storage = 0.0
        if self.cloud_bytes and self.cloud_created:
            until = self.cleanup_at or now
            total = model.storage_usd(self.cloud_bytes, max(0.0, (until - self.cloud_created).total_seconds()))
            billed = model.storage_usd(self.cloud_bytes, max(0.0, (now - self.cloud_created).total_seconds()))
            storage = max(0.0, total - billed)
            incurred += billed
        return {'incurred': incurred, 'reserved': reserved, 'undownloaded': undownloaded, 'storage': storage}

    def projected(self, now=None):
        return sum(self.buckets(now).values())

    def _enforce(self):
        buckets = self.buckets()
        projected = sum(buckets.values())
        for threshold in self.thresholds:
            if projected > threshold and threshold not in self.alerted:
                self.alerted.add(threshold)
                self.ledger.append(type='alert', threshold_usd=threshold, projected_usd=round(projected, 4), **_rounded(buckets))
        if projected > self.hard_stop_usd and not self.blocked:
            self.blocked = True
            self.ledger.append(type='gate', decision='block', step='download', projected_usd=round(projected, 4),
                               hard_stop_usd=self.hard_stop_usd, **_rounded(buckets))
            self.stop_event.set()


def _rounded(buckets):
    return {f'{key}_usd': round(value, 4) for key, value in buckets.items()}


class Budget:
    """Gate for one-shot steps: allowed only if every bucket plus the step's worst case fits under the hard stop."""

    def __init__(self, ledger, model, budget_usd=250.0, reserve_usd=50.0, thresholds=ALERT_THRESHOLDS_USD):
        self.ledger = ledger
        self.model = model
        self.budget_usd = float(budget_usd)
        self.reserve_usd = float(reserve_usd)
        self.hard_stop_usd = self.budget_usd - self.reserve_usd
        self.thresholds = thresholds
        self.alerted = set()

    def check(self, step, buckets, step_max_usd=0.0, record=False):
        total = sum(buckets.values()) + step_max_usd
        for threshold in self.thresholds:
            if total > threshold and threshold not in self.alerted:
                self.alerted.add(threshold)
                self.ledger.append(type='alert', threshold_usd=threshold, step=step, projected_usd=round(total, 4))
        parts = {f'{key}_usd': round(value, 4) for key, value in buckets.items()}
        parts.update(step=step, step_max_usd=round(step_max_usd, 4), projected_usd=round(total, 4), hard_stop_usd=self.hard_stop_usd)
        if total > self.hard_stop_usd:
            self.ledger.append(type='gate', decision='block', **parts)
            raise BudgetExceeded(step, total, self.hard_stop_usd, buckets)
        if record:
            self.ledger.append(type='gate', decision='allow', **parts)
        return total
