"""Google Patents access decisions. Never persist a challenge URL, body or cookies."""

import json
import math
import os
import re
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import urljoin, urlsplit

REDIRECTS = (301, 302, 303, 307, 308)
PAUSE_FILE = "access-pause.json"
_LIMITS = {
    401: "authentication_required",
    403: "forbidden",
    429: "rate_limited",
    503: "service_unavailable",
}
_FORM = re.compile(
    rb"""<form\b[^>]{0,4096}\b(?:id\s*=\s*["']?captcha-form\b|action\s*=\s*["']?[^"'\s>]*?/sorry/)"""
)
_PATH = re.compile(r"/patent/[a-zA-Z0-9._-]+(?:/[a-zA-Z-]+)?/?")


class AccessLimited(Exception):
    def __init__(self, message, status=None, *, reason="access_limit", retry_after=0):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.retry_after = retry_after


class PoolPaused(Exception):
    """Another worker paused this pool before a request could be dispatched."""


def retry_seconds(value, now=None):
    """Accept HTTP delay-seconds or an absolute HTTP-date, rounding up."""
    if not isinstance(value, str):
        return 0
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,18}", value):
        return int(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(
            0, math.ceil(date.timestamp() - (time.time() if now is None else now))
        )
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def access_reason(status, body):
    if status in REDIRECTS:
        return "unresolved_redirect"
    if status != 200:
        return _LIMITS.get(status)
    head = body[:65536].lower()
    if _FORM.search(head) or (
        b"<form" in head
        and (
            b"g-recaptcha" in head
            or b"unusual traffic from your computer network" in head
        )
    ):
        return "challenge_page"
    return None


def patent_url(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() not in ("patents.google.com", "patents.google.com:443")
        or not _PATH.fullmatch(parsed.path)
    ):
        raise ValueError("Unexpected patent URL")
    return parsed


def redirect_target(current, location, visited):
    if not isinstance(location, str) or not location.strip():
        return None, "unresolved_redirect"
    try:
        destination = urljoin(current, location).split("#", 1)[0]
        if urlsplit(destination).path.startswith("/sorry/"):
            return None, "google_access_challenge"
        patent_url(destination)
    except ValueError:
        return None, "unresolved_redirect"
    if destination in visited:
        return None, "redirect_loop"
    return destination, None


def pool_dir():
    folder = os.environ.get("PATENT_POOL_DIR")
    return Path(folder) if folder else None


def before_request():
    """Respect the local pool's inter-process limiter on every hop and retry."""
    folder = pool_dir()
    if folder is None:
        return
    marker = folder / "PAUSED-access"
    if not folder.is_dir() or marker.exists():
        raise PoolPaused
    # The standalone package does not require the optional HPC scheduler.
    if find_spec(".hpc_pool", __package__) is not None:
        from .hpc_pool import pace

        pace(folder)
    if marker.exists():
        raise PoolPaused


def signal_pool():
    folder = pool_dir()
    if folder is not None:
        try:
            (folder / "PAUSED-access").touch(exist_ok=False)
        except FileExistsError:
            pass  # Keep the operator's hold and its original timestamp.


def active_pause(workspace):
    """The collector lock serializes access to the workspace pause record."""
    path = Path(workspace) / PAUSE_FILE
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        remaining = math.ceil(saved["not_before"] - time.time())
        if remaining > 0:
            return {**saved, "retry_after_seconds": remaining}
    folder = pool_dir()
    if folder is not None and (folder / "PAUSED-access").exists():
        return {"access_reason": "pool_paused"}
    return None
