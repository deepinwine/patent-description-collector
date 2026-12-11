"""Resumable parallel download of the exported Parquet objects, kept byte-for-byte as Google wrote them.

Every object is addressed by (name, generation). Each response is checked (206, Content-Range,
Content-Length, x-goog-generation) before a byte is appended, and each finished file is checked
against GCS (CRC32C primary, MD5 secondary), so a resumed download can neither append wrong bytes
nor silently truncate.
"""
import base64
import hashlib
import http.client
import json
import os
import pathlib
import random
import re
import shutil
import signal
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import google.auth.exceptions as gauth_exceptions
import google_crc32c
import pyarrow.parquet as pq
import requests
import urllib3

from .cost import utcnow
from .state import State

CHUNK_BYTES = 64 << 10  # read size: a stop, a retry or the budget check is noticed within this many bytes per thread
PROGRESS_BYTES = 32 << 20
PROGRESS_SECONDS = 10
SLOW_BYTES, SLOW_SECONDS = 1 << 20, 20  # a connection delivering less than this is dropped and asked again
CONTENT_RANGE = re.compile(r'^bytes (\d+)-(\d+)/(\d+|\*)$')
TRANSIENT = (requests.exceptions.RequestException, urllib3.exceptions.HTTPError, http.client.HTTPException,
             gauth_exceptions.TransportError, TimeoutError, ConnectionError)


class Stopped(Exception):
    """The run was asked to stop (budget, STOP file, signal, low disk); progress is kept for the resume."""


class Retry(Exception):
    """Transient failure: back off, then resume from the last checkpoint."""


class Corrupt(Exception):
    """Checksum or length mismatch: the local part is discarded and the object is fetched again."""


def b64_to_bytes(value):
    return base64.b64decode(value.strip().replace('-', '+').replace('_', '/'))


def parse_hash_header(value):
    return dict(part.strip().split('=', 1) for part in (value or '').split(',') if '=' in part)


def parquet_facts(path):
    """Row count and a fingerprint of the schema, read from the Parquet footer only."""
    with pq.ParquetFile(path) as parquet:
        schema = parquet.schema_arrow.remove_metadata()
        return parquet.metadata.num_rows, hashlib.sha1(str(schema).encode()).hexdigest()[:16]


class RateLimiter:
    """Optional ceiling on bytes per second, shared by all threads."""

    def __init__(self, bytes_per_second=None):
        self.rate = bytes_per_second
        self.lock = threading.Lock()
        self.next_time = 0.0

    def acquire(self, num_bytes):
        if not self.rate:
            return
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next_time)
            self.next_time = start + num_bytes / self.rate
        if start > now:
            time.sleep(start - now)


class Downloader:
    def __init__(self, root, gcp, bucket, state, budget, workers=8, max_attempts=10, read_timeout=30,
                 stop_file=None, min_free_bytes=10 << 30, max_bytes_per_second=None, log=print):
        self.root = pathlib.Path(root)
        self.gcp = gcp
        self.bucket = bucket
        self.state = state
        self.budget = budget
        self.workers = workers
        self.max_attempts = max_attempts
        self.read_timeout = read_timeout
        self.stop_file = pathlib.Path(stop_file) if stop_file else None
        self.min_free_bytes = min_free_bytes
        self.limiter = RateLimiter(max_bytes_per_second)
        self.log = log
        self.meta = self.root / '_meta'
        self.stop = budget.stop_event
        self.stop_reason = None
        self._last_report_at = None
        self._last_report_wire = 0
        self._last_ledger_at = 0.0

    # ---- paths and stop handling -------------------------------------------------------------
    def final_path(self, name):
        return self.root / name

    def part_path(self, name):
        return self.root / (name + '.part')

    def request_stop(self, reason):
        if self.stop_reason is None:
            self.stop_reason = reason
            self.log(f'STOP requested: {reason}')
        self.stop.set()

    def _check_stopped(self):
        if self.stop_file and self.stop_file.exists():
            self.request_stop('STOP file present')
        if self.stop.is_set():
            raise Stopped(self.stop_reason)

    # ---- reconciliation with the disk --------------------------------------------------------
    def recover(self):
        """Make the database agree with the files after any start, clean or not."""
        self.state.reset_in_flight()
        for row in self.state.all():
            name = row['name']
            final, part = self.final_path(name), self.part_path(name)
            if row['state'] == 'verified':
                if not final.exists():
                    self.state.update(name, state='pending', bytes_done=0, error='final file missing')
                continue
            if final.exists():
                # renamed but the database was not updated: verify instead of trusting
                if self._file_matches(row, final):
                    self._mark_verified(name, final)
                    continue
                final.unlink()
            if part.exists() and part.stat().st_size < row['bytes_done']:
                self.state.update(name, bytes_done=part.stat().st_size)

    def _file_matches(self, row, path):
        if path.stat().st_size != row['size']:
            return False
        crc, md5 = google_crc32c.Checksum(b''), hashlib.md5()
        with path.open('rb') as fh:
            for chunk in iter(lambda: fh.read(16 << 20), b''):
                crc.update(chunk)
                md5.update(chunk)
        return self._digests_match(row, crc, md5)

    @staticmethod
    def _digests_match(row, crc, md5):
        if crc.digest() != b64_to_bytes(row['crc32c']):
            return False
        return not row['md5'] or md5.digest() == b64_to_bytes(row['md5'])

    def _mark_verified(self, name, path):
        try:
            rows, schema_hash = parquet_facts(path)
        except Exception as exc:
            raise Corrupt(f'unreadable Parquet footer: {str(exc)[:160]}') from exc
        self.state.update(name, state='verified', bytes_done=path.stat().st_size, rows=rows, schema_hash=schema_hash, error=None)

    # ---- one object ---------------------------------------------------------------------------
    def download_object(self, row):
        name = row['name']
        try:
            attempts, reached = 1, row['bytes_done']  # attempts since the checkpoint last moved by SLOW_BYTES
            while True:
                self._check_stopped()
                try:
                    self._fetch(self.state.get(name) or row)  # read again: the last attempt may have moved the checkpoint
                    return
                except Corrupt as exc:
                    error = f'attempt {attempts}: {exc}'
                    self.part_path(name).unlink(missing_ok=True)
                    self.state.update(name, bytes_done=0, error=error)
                except (Retry, *TRANSIENT) as exc:
                    error = f'attempt {attempts}: {type(exc).__name__}: {str(exc)[:160]}'
                    self.state.update(name, error=error)
                self.log(f'RETRY {name} {error}')
                done = (self.state.get(name) or row)['bytes_done']
                if done - reached >= SLOW_BYTES:
                    attempts, reached = 0, done  # it got somewhere before failing: count the next attempts from here
                if attempts == self.max_attempts:
                    self.state.update(name, state='failed')
                    raise Retry(f'{name}: giving up after {attempts} attempts without progress ({error})') from None
                self.stop.wait(min(2 ** attempts, 120) * (0.5 + random.random()))  # back off, unless asked to stop
                attempts += 1
        except Stopped:
            self.state.update(name, state='pending')
            raise
        finally:
            current = self.state.get(name) or row
            remaining = 0 if current['state'] == 'verified' else max(0, current['size'] - current['bytes_done'])
            self.budget.release(name, remaining)

    def _check_response(self, response, offset, size, generation, row):
        status = response.status_code
        if status not in (200, 206):
            raise Retry(f'HTTP {status}: {response.text[:200]}')
        headers = response.headers
        got_generation = headers.get('x-goog-generation')
        if got_generation is not None and got_generation != str(generation):
            raise Retry(f'x-goog-generation {got_generation} != {generation}')
        content_range = headers.get('Content-Range')
        if status == 206 or content_range:
            match = CONTENT_RANGE.match(content_range or '')
            if not match:
                raise Retry(f'malformed Content-Range {content_range!r}')
            start, end, total = int(match.group(1)), int(match.group(2)), match.group(3)
            if start != offset or end != size - 1 or total not in (str(size), '*'):
                raise Retry(f'unexpected Content-Range {content_range!r} at offset {offset} of {size}')
        elif offset:
            raise Retry('full body returned while resuming')
        if int(headers.get('Content-Length') or -1) != size - offset:
            raise Retry('Content-Length does not match the remaining bytes')
        hashes = parse_hash_header(headers.get('x-goog-hash'))
        if 'crc32c' in hashes and b64_to_bytes(hashes['crc32c']) != b64_to_bytes(row['crc32c']):
            raise Retry('x-goog-hash crc32c differs from the object metadata')

    def _fetch(self, row):
        name, size, generation = row['name'], row['size'], row['generation']
        part = self.part_path(name)
        part.parent.mkdir(parents=True, exist_ok=True)
        offset = row['bytes_done']
        if part.exists():
            on_disk = part.stat().st_size
            if on_disk > offset:
                with part.open('r+b') as fh:
                    fh.truncate(offset)  # bytes past the checkpoint were never accounted for
            elif on_disk < offset:
                offset = on_disk
                self.state.update(name, bytes_done=offset)
        crc, md5 = google_crc32c.Checksum(b''), hashlib.md5()
        with part.open('r+b' if part.exists() else 'w+b') as fh:
            left = offset
            while left:  # fold the bytes already on disk into the checksums
                chunk = fh.read(min(CHUNK_BYTES, left))
                if not chunk:
                    raise Corrupt('part file is shorter than its checkpoint')
                crc.update(chunk)
                md5.update(chunk)
                left -= len(chunk)
            url = self.gcp.object_url(self.bucket, name)
            base_wire, base_requests = row['wire_bytes'] or 0, row['requests'] or 0
            fetched, since_bytes, since_time, made = 0, 0, time.monotonic(), 0
            while offset < size:
                self._check_stopped()
                self.limiter.acquire(CHUNK_BYTES)
                headers = {'Range': 'bytes=%d-' % offset, 'Accept-Encoding': 'identity'}
                try:
                    response = self.gcp.session.get(url, params={'alt': 'media', 'generation': generation},
                                                    headers=headers, stream=True, timeout=(30, self.read_timeout))
                except TRANSIENT as exc:
                    raise Retry(f'{type(exc).__name__}: {str(exc)[:160]}') from exc
                window, window_started = 0, time.monotonic()
                try:
                    with response:
                        made += 1
                        self._check_response(response, offset, size, generation, row)
                        for chunk in response.iter_content(CHUNK_BYTES):
                            if not chunk:
                                continue
                            self._check_stopped()
                            fh.write(chunk)
                            crc.update(chunk)
                            md5.update(chunk)
                            offset += len(chunk)
                            fetched, since_bytes, window = fetched + len(chunk), since_bytes + len(chunk), window + len(chunk)
                            self.budget.progress(name, len(chunk))
                            if time.monotonic() - window_started >= SLOW_SECONDS:
                                # a connection that crawls without breaking is worse than a new one: proxies throttle
                                # or smother connections that have been running for a while, fresh ones are fast
                                if window < SLOW_BYTES and not self.limiter.rate:
                                    raise Retry(f'{window >> 10} KiB in {SLOW_SECONDS} s on one connection: asking again')
                                window, window_started = 0, time.monotonic()
                            if since_bytes >= PROGRESS_BYTES or time.monotonic() - since_time >= PROGRESS_SECONDS:
                                self._checkpoint(name, fh, offset, base_wire + fetched, base_requests + made)
                                since_bytes, since_time = 0, time.monotonic()
                finally:
                    if since_bytes:
                        # the stream was cut or the run was stopped: keep what arrived, the next attempt starts there
                        self._checkpoint(name, fh, offset, base_wire + fetched, base_requests + made)
                        since_bytes = 0
                if offset < size:
                    time.sleep(1)  # the stream ended early: continue with a fresh range request
            self._checkpoint(name, fh, offset, base_wire + fetched, base_requests + made)
        if not self._digests_match(row, crc, md5):
            raise Corrupt('CRC32C/MD5 mismatch against the object metadata')
        os.replace(part, self.final_path(name))
        self._mark_verified(name, self.final_path(name))

    def _checkpoint(self, name, fh, offset, wire_bytes, requests):
        fh.flush()
        os.fsync(fh.fileno())
        self.state.update(name, bytes_done=offset, wire_bytes=wire_bytes, requests=requests)

    # ---- the run ------------------------------------------------------------------------------
    def _room_on_disk(self, row):
        free = shutil.disk_usage(self.root).free
        if free < row['size'] - row['bytes_done'] + self.min_free_bytes:
            self.request_stop(f'low disk: {free / (1 << 30):.1f} GiB free')
            return False
        return True

    def run(self, seconds=None, report_seconds=30):
        started, last_report = time.monotonic(), time.monotonic()
        self.recover()
        pending = [row for row in self.state.all() if row['state'] != 'verified']
        self.budget.set_undownloaded(sum(row['size'] - row['bytes_done'] for row in pending))
        queue = iter(pending)
        self.log(f'{len(pending)} object(s) left, {self.workers} worker(s)')
        self.report()
        previous = {}
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, lambda signum, frame: self.request_stop(f'signal {signum}'))
            with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix='gcs') as pool:
                futures = {}
                while True:
                    if self.stop.is_set():
                        break
                    if seconds is not None and time.monotonic() - started >= seconds:
                        self.request_stop('time budget of this run reached')
                        break
                    while len(futures) < self.workers:
                        row = next(queue, None)
                        if row is None or not self._room_on_disk(row):
                            break
                        self.budget.reserve(row['name'], row['size'] - row['bytes_done'])
                        self.state.update(row['name'], state='downloading', attempts=row['attempts'] + 1)
                        futures[pool.submit(self.download_object, self.state.get(row['name']))] = row['name']
                    if not futures:
                        break
                    done, _ = wait(futures, timeout=5, return_when=FIRST_COMPLETED)
                    self._collect(futures, done)
                    if time.monotonic() - last_report >= report_seconds:
                        self.report()
                        last_report = time.monotonic()
                if futures:
                    wait(list(futures))
                    self._collect(futures, list(futures))
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        status = self.report()
        left = self.state.counts()
        unfinished = sum(block['n'] for name, block in left.items() if name != 'verified')
        return dict(status, unfinished=unfinished)

    def _collect(self, futures, done):
        for future in done:
            name = futures.pop(future)
            try:
                future.result()
            except Stopped:
                pass
            except Exception as exc:
                self.log(f'FAILED {name}: {exc}')

    # ---- progress, cost and ledger ------------------------------------------------------------
    def report(self):
        counts = self.state.counts()
        total_bytes = sum(block['size'] or 0 for block in counts.values())
        done_bytes = sum(block['bytes_done'] or 0 for block in counts.values())
        remaining = total_bytes - done_bytes
        now, wire = time.monotonic(), self.budget.wire_bytes
        rate = (wire - self._last_report_wire) / (now - self._last_report_at) if self._last_report_at else None
        self._last_report_at, self._last_report_wire = now, wire
        buckets = self.budget.buckets()
        status = {
            'at': utcnow(), 'workers': self.workers, 'objects': {name: block['n'] for name, block in counts.items()},
            'rows_verified': (counts.get('verified') or {}).get('rows') or 0,
            'bytes_done': done_bytes, 'bytes_total': total_bytes, 'remaining_bytes': remaining,
            'wire_bytes': wire, 'bytes_per_second': rate, 'eta_seconds': remaining / rate if rate else None,
            'free_bytes': shutil.disk_usage(self.root).free, 'stop_reason': self.stop_reason,
            'cost_usd': {key: round(value, 4) for key, value in buckets.items()},
            'projected_usd': round(sum(buckets.values()), 4),
        }
        tmp = self.meta / 'status.json.tmp'
        tmp.write_text(json.dumps(status, indent=2) + '\n', encoding='utf-8')
        tmp.replace(self.meta / 'status.json')
        with (self.meta / 'progress.jsonl').open('a', encoding='utf-8') as fh:
            fh.write(json.dumps(status) + '\n')
        total_objects = sum(block['n'] for block in counts.values())
        self.log('{} verified, {} left | {:.1f}/{} GiB | {} | ETA {} | wire {:.1f} GiB | projected ${:.2f} | {} GiB free'.format(
            status['objects'].get('verified', 0), total_objects - status['objects'].get('verified', 0),
            done_bytes / (1 << 30), total_bytes / (1 << 30),
            f'{rate / 1e6:.1f} MB/s' if rate else 'warming up',
            f'{remaining / rate / 3600:.1f} h' if rate else 'n/a', wire / (1 << 30), status['projected_usd'],
            status['free_bytes'] / (1 << 30)))
        if time.time() - self._last_ledger_at >= 600:
            self._last_ledger_at = time.time()
            self.budget.ledger.append(type='actual', stage='download', wire_bytes=wire,
                                      **{'%s_usd' % key: round(value, 4) for key, value in buckets.items()})
        return status
