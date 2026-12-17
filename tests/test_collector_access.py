"""Offline HTTP replays for the Google Patents collector and its resume contract."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import Mock, patch

from patent_collector import access, cli, network, runner

URL = "https://patents.google.com/patent/CN112345678A/en"
PUBS = ["CN112345678A", "CN112345679A"]


def page(pub):
    return (
        f'<html lang="en"><link rel="canonical" href="https://patents.google.com/patent/{pub}/en">'
        '<section itemprop="description"><p>'
        + "A detailed description. " * 30
        + '</p></section><section itemprop="claims"><p>1. Device.</p></section></html>'
    ).encode()


def response(status, body=b"", **headers):
    item = Mock(status=status, will_close=False)
    item.read.return_value = body
    item.getheader.side_effect = headers.get
    return item


def client_for(*responses):
    conn = Mock()
    conn.getresponse.side_effect = responses
    return network.PersistentHTTP(factory=lambda: conn), conn


class AccessTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"PATENT_POOL_DIR": ""}))

    def test_only_patent_redirects_are_followed_and_paced(self):
        client, conn = client_for(
            response(302, Location="/patent/CN112345678A/zh"), response(200, b"ok")
        )
        client.min_interval = 5
        with (
            patch.object(access, "before_request") as pace,
            patch.object(network.time, "sleep") as wait,
        ):
            self.assertEqual(network.retrieve(URL, client.request)["body"], b"ok")
        self.assertEqual(pace.call_count, 2)
        self.assertEqual(conn.request.call_count, 2)
        self.assertEqual(conn.request.call_args.args[1], "/patent/CN112345678A/zh")
        wait.assert_called_once()

    def test_blocked_targets_never_followed_or_logged(self):
        for location in [
            None,
            "/sorry/index?token=private",
            "https://www.google.com/sorry/index?token=private",
            "https://example.org/patent/US1A1",
            "http://patents.google.com/patent/US1A1",
            "https://user@patents.google.com/patent/US1A1",
            "https://patents.google.com:8000/patent/US1A1",
            "https://[invalid",
            "/patent/../sorry/",
            "/accounts/login",
            URL,
        ]:
            with self.subTest(location=location):
                item = response(302, b"private", Location=location)
                client, conn = client_for(item)
                with self.assertRaises(network.AccessLimited) as raised:
                    network.retrieve(URL, client.request)
                self.assertEqual(raised.exception.status, 302)
                self.assertNotIn("private", str(raised.exception))
                self.assertEqual(conn.request.call_count, 1)
                item.read.assert_not_called()

    def test_unbounded_redirect_chain_does_not_become_missing_text(self):
        client, conn = client_for(
            *(response(301, Location=f"/patent/US{n}B2") for n in range(4))
        )
        with self.assertRaises(network.AccessLimited) as raised:
            network.retrieve(URL, client.request)
        self.assertEqual(raised.exception.reason, "redirect_limit")
        self.assertEqual(conn.request.call_count, 4)

    def test_challenge_page_vs_patent_about_captchas(self):
        for html in [
            b"<form id='captcha-form'>",
            b'<FORM action="/sorry/index">',
            b'<form><div class="g-recaptcha">',
        ]:
            client, _ = client_for(response(200, html))
            with self.assertRaises(network.AccessLimited) as raised:
                network.retrieve(URL, client.request)
            self.assertEqual(raised.exception.reason, "challenge_page")
        raw = page(PUBS[0]).replace(
            b"description.", b"description of captcha-form and /sorry/."
        )
        self.assertIsNone(access.access_reason(200, raw))

    def test_retry_after_clock_and_headers(self):
        self.assertEqual(
            access.retry_seconds(" Thu, 01 Jan 1970 00:02:00 GMT ", now=19.5), 101
        )
        self.assertEqual(
            access.retry_seconds("Thu, 01 Jan 1970 00:02:00 GMT", now=125), 0
        )
        for value in [None, "", "-8", "1.2", "not a date", "9" * 5000]:
            self.assertEqual(access.retry_seconds(value), 0)
        for status in [401, 403, 429, 503, 502, 302]:
            item = response(
                status, **{"Retry-After": "3600", "Location": "/patent/US1A1/en"}
            )
            client, conn = client_for(item)
            with self.assertRaises(network.AccessLimited) as raised:
                network.retrieve(URL, client.request)
            self.assertEqual(raised.exception.retry_after, 3600)
            self.assertEqual(conn.request.call_count, 1)
            item.read.assert_not_called()

    def test_transient_gateway_is_retried_but_404_is_terminal(self):
        pause = Mock()
        client, conn = client_for(response(502), response(504), response(404))
        result = network.retrieve(URL, client.request, pause)
        self.assertEqual(result["http_status"], 404)
        self.assertEqual(conn.request.call_count, 3)
        self.assertEqual([call.args[0] for call in pause.call_args_list], [3, 6])


class ResumeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"PATENT_POOL_DIR": ""}))
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.work = self.root / "work"
        self.db = self.work / "patents.sqlite3"
        runner.init_custom_workspace(
            self.work, [(pub, "list", i, {}) for i, pub in enumerate(PUBS)]
        )
        _, self.sid = runner.load_custom_publications(self.db)

    def collect(self, client, **kwargs):
        return runner.collect_publications(
            self.work,
            self.db,
            PUBS,
            PUBS,
            "ALL",
            self.sid,
            transport_factory=lambda: client,
            delay=0,
            quiet=True,
            retry_rounds=0,
            max_access_pauses=99,
            save_html=False,
            save_page_meta=True,
            **kwargs,
        )

    def progress(self):
        return json.loads((self.work / "progress.json").read_text())

    def test_cooldown_survives_restarts_then_resumes_only_pending(self):
        client, conn = client_for(
            response(200, page(PUBS[0])), response(429, **{"Retry-After": "7200"})
        )
        with patch.object(access.time, "time", return_value=10000):
            self.assertEqual(self.collect(client), 2)
        self.assertEqual(conn.request.call_count, 2)
        self.assertEqual(self.progress()["task_complete"], 1)
        self.assertEqual(self.progress()["state"], "paused_access_limit")
        self.assertEqual(self.progress()["not_before"], 17200)
        client, conn = client_for(response(200, page(PUBS[1])))
        with patch.object(access.time, "time", return_value=17199.5):
            self.assertEqual(self.collect(client), 2)
        conn.request.assert_not_called()
        self.assertEqual(self.progress()["retry_after_seconds"], 1)
        with patch.object(access.time, "time", return_value=17201):
            self.assertEqual(self.collect(client), 0)
        self.assertEqual(conn.request.call_count, 1)
        self.assertIn(PUBS[1], conn.request.call_args.args[1])
        self.assertEqual(self.progress()["task_complete"], 2)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT outcome,http_status FROM attempts ORDER BY id"
                ).fetchall(),
                [("complete", 200), ("blocked", 429), ("complete", 200)],
            )

    def test_challenge_pauses_other_workers_and_preserves_pending(self):
        folder = self.root / "pool"
        folder.mkdir()
        os.environ["PATENT_POOL_DIR"] = str(folder)
        client = Mock()
        client.request.return_value = (0, 302, b"private", "/sorry/index?key=private")
        self.assertEqual(self.collect(client), 2)
        self.assertTrue((folder / "PAUSED-access").exists())
        self.assertEqual(client.request.call_count, 1)
        client.rotate_proxy.assert_not_called()
        self.assertEqual(self.progress()["task_remaining"], 2)
        self.assertNotIn(
            "private", (self.work / "failures.csv").read_text(encoding="utf-8-sig")
        )
        peer, conn = client_for(response(200))
        with self.assertRaises(access.PoolPaused):
            peer.request(URL)
        conn.request.assert_not_called()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(
                db.execute("select count(*) from documents").fetchone()[0], 0
            )
            self.assertEqual(
                db.execute(
                    "select count(*) from patents where status='pending'"
                ).fetchone()[0],
                2,
            )

    def test_html_verification_on_figure_backfill_keeps_text(self):
        client, _ = client_for(*(response(200, page(pub)) for pub in PUBS))
        self.assertEqual(self.collect(client), 0)
        client, conn = client_for(response(200, b'<form id="captcha-form">'))
        self.assertEqual(self.collect(client, download_figures=True), 2)
        self.assertEqual(conn.request.call_count, 1)
        self.assertEqual(self.progress()["task_complete"], 2)
        self.assertEqual(self.progress()["access_reason"], "challenge_page")

    def test_empty_job_cannot_replace_an_existing_export(self):
        output = self.root / "file.jsonl"
        output.write_text("previous")
        argv = [
            "collector",
            "batch",
            "--workspace",
            str(self.work),
            "--export-jsonl",
            str(output),
            "--delay",
            "0",
        ]
        client, _ = client_for(response(404), response(404))
        with (
            patch("sys.argv", argv),
            patch.object(cli, "PersistentHTTP", return_value=client),
            patch("builtins.print"),
        ):
            self.assertEqual(cli.main(), 2)
        self.assertEqual(self.progress()["state"], "finished_empty")
        self.assertEqual(output.read_text(), "previous")

    def test_cancelled_chunk_does_not_auto_export_or_start_next_chunk(self):
        src = self.root / "pubs.txt"
        src.write_text("\n".join(PUBS), encoding="utf-8")
        work = self.root / "chunked"
        argv = [
            "collector",
            "batch",
            "--workspace",
            str(work),
            "--input",
            str(src),
            "--chunk-size",
            "1",
            "--delay",
            "0",
            "--export-jsonl",
            str(self.root / "blocked.jsonl"),
        ]
        client, conn = client_for(
            response(302, Location="/sorry/index?continuation=private")
        )
        with (
            patch("sys.argv", argv),
            patch.object(cli, "PersistentHTTP", return_value=client),
            patch("builtins.print"),
        ):
            self.assertEqual(cli.main(), 2)
        self.assertEqual(conn.request.call_count, 1)
        self.assertFalse((work / "shard_0002" / "patents.sqlite3").exists())
        self.assertFalse(list(self.root.glob("blocked*.jsonl")))
        report = json.loads((work / "shard_0001" / "progress.json").read_text())
        self.assertEqual(report["access_reason"], "google_access_challenge")
        self.assertEqual(report["http_status"], 302)
