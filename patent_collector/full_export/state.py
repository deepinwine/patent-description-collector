"""SQLite (WAL) state of the download: one row per exported object.

The database is the source of truth for "what is on disk"; ``synchronous=FULL`` keeps it never ahead of
the data files, so the download resumes safely after a crash or a reboot.
"""
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS objects (
    name TEXT PRIMARY KEY,
    generation INTEGER NOT NULL,
    size INTEGER NOT NULL,
    crc32c TEXT NOT NULL,
    md5 TEXT,
    time_created TEXT,
    state TEXT NOT NULL DEFAULT 'pending',
    bytes_done INTEGER NOT NULL DEFAULT 0,
    wire_bytes INTEGER NOT NULL DEFAULT 0,
    requests INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    rows INTEGER,
    schema_hash TEXT,
    error TEXT,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS objects_state ON objects(state);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


class State:
    def __init__(self, path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=120)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('PRAGMA synchronous=FULL')
        self.conn.executescript(SCHEMA)
        self.lock = threading.Lock()

    def close(self):
        with self.lock:
            self.conn.close()

    def load_objects(self, objects):
        with self.lock:
            self.conn.executemany(
                'INSERT OR IGNORE INTO objects (name, generation, size, crc32c, md5, time_created) VALUES (?, ?, ?, ?, ?, ?)',
                [(o['name'], int(o['generation']), int(o['size']), o['crc32c'], o.get('md5Hash'), o.get('timeCreated')) for o in objects])

    def reset_in_flight(self):
        with self.lock:
            self.conn.execute("UPDATE objects SET state = 'pending' WHERE state = 'downloading'")

    def get(self, name):
        with self.lock:
            row = self.conn.execute('SELECT * FROM objects WHERE name = ?', (name,)).fetchone()
        return dict(row) if row else None

    def update(self, name, **fields):
        values = {k: v for k, v in fields.items() if v is not None or k == 'error'}
        if not values:
            return
        values['updated_at'] = time.time()
        assignments = ', '.join(f'{key} = ?' for key in values)
        with self.lock:
            self.conn.execute(f'UPDATE objects SET {assignments} WHERE name = ?', (*values.values(), name))

    def all(self):
        with self.lock:
            return [dict(row) for row in self.conn.execute('SELECT * FROM objects ORDER BY name')]

    def counts(self):
        with self.lock:
            rows = self.conn.execute(
                'SELECT state, COUNT(*) AS n, SUM(size) AS size, SUM(bytes_done) AS bytes_done, '
                'SUM(wire_bytes) AS wire_bytes, SUM(rows) AS rows FROM objects GROUP BY state').fetchall()
        return {row['state']: dict(row) for row in rows}

    def set_meta(self, key, value):
        with self.lock:
            self.conn.execute('INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)', (key, str(value)))

    def get_meta(self, key):
        with self.lock:
            row = self.conn.execute('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
        return row['value'] if row else None
