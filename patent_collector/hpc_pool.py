"""Bound concurrent recovery by unconfirmed shards as well as running collectors."""

import fcntl
import json
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import hpc

INTERVAL = 3.0


def pace(folder):
    """Space outgoing requests across processes, including retry attempts."""
    pause = folder / "PAUSED-access"
    with (folder / "pacing.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.seek(0)
        last = float(lock.read() or 0)
        time.sleep(max(0.0, min(INTERVAL, last + INTERVAL - time.monotonic())))
        if pause.exists():
            raise SystemExit(75)
        lock.truncate(0)
        lock.write(str(time.monotonic()))
        lock.flush()


def state(path, data):
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def plan(entries, scratch, outbox):
    seen = set()
    pending, waiting = [], set()
    for i, row in enumerate(entries):
        name = row["name"]
        if name in seen or not hpc.NAME.fullmatch(name):
            raise ValueError("Invalid or repeated shard")
        seen.add(name)
        sent = scratch / (name + ".sent")
        confirmed = scratch / (name + ".confirmed")
        receipt = outbox / name / "receipt.json"
        if sent.exists():
            if sent.read_text() != row["sha256"]:
                raise ValueError("Assignment changed " + name)
            if not confirmed.is_file():
                if not receipt.is_file() and not confirmed.is_file():
                    raise ValueError("Missing transfer " + name)
                waiting.add(name)
        elif confirmed.exists():
            raise ValueError("Orphaned confirmation " + name)
        else:
            progress = scratch / name / "progress.json"
            if progress.exists() and json.loads(progress.read_text())["state"] in (
                "paused_access_limit",
                "waiting_access_limit",
            ):
                (scratch / "PAUSED-access").touch()
                return [], set()
            pending.append(i)
    return pending, waiting


def run(home, job, slots=1):
    if slots != 1:
        raise ValueError("Use a single HPC collector")
    scratch, outbox = home / "scratch", home / "outbox"
    pause = scratch / "PAUSED-access"
    with (scratch / "resume.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if pause.exists():
            return 75
        gate = job.parent / "pool-not-before"
        if gate.exists() and time.time() < float(gate.read_text()):
            return 0
        entries = json.loads((job / "job.json").read_text())
        pending, waiting = plan(entries, scratch, outbox)
        running, backoff = {}, {}
        start = time.time()
        last = 0
        os.environ["PATENT_ROUTE_STAMP"] = str(scratch / "route.stamp")
        os.environ["PATENT_POOL_DIR"] = str(scratch)
        with ThreadPoolExecutor(max_workers=slots) as pool:
            while pending or waiting or running:
                if pause.exists():
                    return 75
                for i, f in list(running.items()):
                    if not f.done():
                        continue
                    del running[i]
                    name = entries[i]["name"]
                    try:
                        code = f.result()
                    except Exception:
                        pause.touch()
                        raise
                    if code == 75:
                        pause.touch()
                        return 75
                    if code:
                        progress = scratch / name / "progress.json"
                        if (
                            progress.exists()
                            and json.loads(progress.read_text())["state"] == "paused_network_failure"
                        ):
                            backoff[i] = time.time() + 300
                            pending.append(i)
                            continue
                        pause.write_text(f"{name} unexpected exit {code}")
                        return 75
                    waiting.add(name)
                waiting = {n for n in waiting if not (scratch / (n + ".confirmed")).is_file()}
                now = time.time()
                if now - last >= 5:
                    state(
                        scratch / "pool.json",
                        {
                            "start": start,
                            "time": now,
                            "slots": slots,
                            "pending": len(pending),
                            "running": [entries[i]["name"] for i in running],
                            "waiting": sorted(waiting),
                        },
                    )
                    last = now
                ready = next((i for i in pending if backoff.get(i, 0) <= now), None)
                if (
                    ready is not None
                    and len(waiting) + len(running) < slots
                    and shutil.disk_usage(home).free > 20 * 2**30
                ):
                    pending.remove(ready)
                    running[ready] = pool.submit(
                        hpc.run_shard,
                        job,
                        scratch,
                        1,
                        1,
                        None,
                        None,
                        outbox,
                        one_shard=True,
                        only=entries[ready]["name"],
                    )
                    time.sleep(0.45)
                else:
                    time.sleep(2)
        if pause.exists():
            return 75
        (job.parent / "done").touch()
        state(
            scratch / "pool.json",
            {
                "start": start,
                "time": time.time(),
                "slots": slots,
                "pending": 0,
                "running": [],
                "waiting": [],
            },
        )
        return 0


if __name__ == "__main__":
    sys.exit(run(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()))
