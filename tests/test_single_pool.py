"""Local-only tests for the POSIX collection worker. No network or transfers."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

if os.name == "posix" and sys.version_info >= (3, 11):
    from patent_collector import hpc, hpc_pool, store, tasks


@unittest.skipUnless(
    os.name == "posix" and sys.version_info >= (3, 11), "Linux HPC worker"
)
class SinglePool(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.job = self.home / "job"
        self.scratch = self.home / "scratch"
        self.outbox = self.home / "outbox"
        for p in self.job, self.scratch, self.outbox:
            p.mkdir()
        self.name = "shard_0001"
        pubs = ["CN123456789A"]
        self.job_row = dict(name=self.name, count=1, sha256=tasks.task_digest(pubs))
        (self.job / "job.json").write_text(json.dumps([self.job_row]))
        (self.job / (self.name + ".txt")).write_text(pubs[0] + "\n")

    def test_held_pool_never_starts_and_concurrency_is_bounded(self):
        (self.scratch / "PAUSED-access").touch()
        with patch.object(hpc, "run_shard") as collect:
            self.assertEqual(hpc_pool.run(self.home, self.job), 75)
            with self.assertRaises(ValueError):
                hpc_pool.run(self.home, self.job, 2)
            collect.assert_not_called()

    def test_delivery_waits_for_acknowledgement(self):
        (self.scratch / (self.name + ".sent")).write_text(self.job_row["sha256"])
        package = self.outbox / self.name
        package.mkdir()
        (package / "receipt.json").write_text(json.dumps(self.job_row))
        args = ([self.job_row], self.scratch, self.outbox)
        self.assertEqual(hpc_pool.plan(*args), ([], {self.name}))
        (self.scratch / (self.name + ".confirmed")).touch()
        self.assertEqual(hpc_pool.plan(*args), ([], set()))

    def test_empty_legacy_shard_is_not_published(self):
        folder = self.scratch / self.name
        folder.mkdir()
        database = folder / "patents.sqlite3"
        with closing(store.connect(database)) as db, db:
            db.execute("INSERT INTO patents VALUES ('CN123456789A','{}','pending')")
            db.execute(
                "INSERT INTO attempts(publication,http_status,outcome) VALUES ('CN123456789A',302,'blocked')"
            )
        (folder / "progress.json").write_text('{"state":"finished_with_gaps"}')
        with patch("builtins.print"):
            self.assertEqual(
                hpc.run_shard(self.job, self.scratch, 1, 1, None, None, self.outbox), 75
            )
        self.assertTrue((self.scratch / "PAUSED-access").exists())
        self.assertTrue(database.exists())
        self.assertFalse(list(self.outbox.iterdir()))
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM attempts").fetchone()[0], 1
            )
