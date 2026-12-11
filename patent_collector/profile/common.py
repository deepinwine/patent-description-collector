"""Shared settings of the profile commands: where things live, resource limits and measurement, checks of the raw files."""
import datetime
import hashlib
import json
import os
import pathlib
import threading
import time

import duckdb

DEFAULT_OUT_NAME = 'profile'
DB_NAME = 'profile.duckdb'


def data_dir(root):
    """Directory of the finished export, read from the export record."""
    record = json.loads((root / '_meta' / 'publications_export.json').read_text(encoding='utf-8'))
    return root / 'publications' / record['export_id']


def default_out(root):
    return root / DEFAULT_OUT_NAME


def duckdb_settings(con, threads=None, memory_gb=None, temp_gb=100, temp_dir=None):
    """Keep DuckDB inside a budget: the machine hosts other services, so leave cores and memory to them."""
    threads = threads or max(4, (os.cpu_count() or 8) - 8)
    available_gb = next(int(line.split()[1]) for line in pathlib.Path('/proc/meminfo').read_text().splitlines()
                        if line.startswith('MemAvailable')) / 2**20
    memory_gb = min(memory_gb or 12, max(4, available_gb / 2))
    con.execute(f'SET threads TO {int(threads)}')
    con.execute(f"SET memory_limit='{memory_gb:.1f}GB'")
    con.execute('SET preserve_insertion_order=false')
    if temp_dir:
        pathlib.Path(temp_dir).mkdir(parents=True, exist_ok=True)
        con.execute(f"SET temp_directory='{temp_dir}'")
        con.execute(f"SET max_temp_directory_size='{int(temp_gb)}GB'")
    return {'threads': int(threads), 'memory_gb': round(memory_gb, 1), 'temp_dir': str(temp_dir) if temp_dir else None,
            'temp_max_gb': int(temp_gb)}


def connect(db_path=None, read_only=False, **limits):
    """Open ``profile.duckdb`` (or an in-memory database) inside the resource budget; returns (connection, settings)."""
    con = duckdb.connect(str(db_path) if db_path else ':memory:', read_only=read_only)
    limits.setdefault('temp_dir', (pathlib.Path(db_path).parent / 'tmp') if db_path else None)
    return con, duckdb_settings(con, **limits)


class Resources:
    """What a command really used: wall and CPU time, peak resident memory, bytes read from disk and the peak size of
    the temporary directory. Linux only (/proc). The peak-memory counter of the process is reset by ``start()``."""

    def __init__(self, temp_dir=None):
        self.temp_dir = pathlib.Path(temp_dir) if temp_dir else None
        self.started = self.clock = None
        self.read0 = self.peak_temp = 0
        self.stop = threading.Event()
        self.thread = None

    @staticmethod
    def read_bytes():
        for line in pathlib.Path('/proc/self/io').read_text().splitlines():
            if line.startswith('read_bytes:'):
                return int(line.split()[1])
        return 0

    def start(self):
        try:
            pathlib.Path('/proc/self/clear_refs').write_text('5')  # resets VmHWM, the peak resident size
        except OSError:
            pass
        self.started, self.clock = time.monotonic(), time.process_time()
        self.read0, self.peak_temp = self.read_bytes(), 0
        if self.temp_dir:
            self.thread = threading.Thread(target=self._watch, daemon=True)
            self.thread.start()
        return self

    def _watch(self):
        while not self.stop.wait(2):
            self.peak_temp = max(self.peak_temp, dir_bytes(self.temp_dir))

    @staticmethod
    def peak_rss():
        for line in pathlib.Path('/proc/self/status').read_text().splitlines():
            if line.startswith('VmHWM:'):
                return int(line.split()[1]) * 1024
        return 0

    def snapshot(self, **extra):
        self.stop.set()
        if self.thread:
            self.thread.join()
        snapshot = dict(wall_seconds=round(time.monotonic() - self.started, 1),
                        cpu_seconds=round(time.process_time() - self.clock, 1),
                        peak_rss_bytes=self.peak_rss(), disk_read_bytes=self.read_bytes() - self.read0,
                        temp_dir_peak_bytes=self.peak_temp)
        snapshot.update(extra)
        return snapshot


def record(out, step, snapshot):
    """Add one step's numbers to ``resources.json``."""
    path = pathlib.Path(out) / 'resources.json'
    records = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    records[step] = dict(snapshot, at=now())
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return records


def dir_bytes(path):
    """Size of a file, or of every file below a directory, in bytes; 0 for what does not exist."""
    path = pathlib.Path(path)
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(entry.stat().st_size for entry in path.rglob('*') if entry.is_file())


def raw_manifest(data):
    """Path, size and modification time of every shard, to prove later that nothing was modified or removed."""
    files = sorted(data.glob('*.parquet'))
    digest = hashlib.sha256()
    for path in files:
        stat = path.stat()
        digest.update(f'{path.name}\t{stat.st_size}\t{stat.st_mtime_ns}\n'.encode())
    return {'files': len(files), 'bytes': sum(p.stat().st_size for p in files),
            'manifest_sha256': digest.hexdigest()}


def save_json(path, payload):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')


def load_json(path):
    path = pathlib.Path(path)
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else None


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


def write_csv(con, query, path, params=None):
    """Run ``query`` and write it as plain UTF-8 CSV (identifiers stay ASCII, so Excel needs no BOM); returns the row count."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.csv.tmp')
    con.execute(f"COPY ({query}) TO '{tmp}' (FORMAT CSV, HEADER, DELIMITER ',')", params or [])
    tmp.replace(path)
    return con.execute(f"SELECT count(*) FROM read_csv('{path}', header=true, all_varchar=true, strict_mode=false)").fetchone()[0]
