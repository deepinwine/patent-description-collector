import base64
import http.client
import json
import os
import pathlib
import ssl
import time
import urllib.parse
import urllib.request

from . import access
from .access import AccessLimited


class NetworkFailure(Exception):
    pass


def _should_bypass_proxy(hostname):
    no_proxy = os.environ.get('NO_PROXY') or os.environ.get('no_proxy') or ''
    if not no_proxy:
        return False
    host = hostname.lower()
    for item in no_proxy.split(','):
        entry = item.strip().lower()
        if not entry:
            continue
        if entry == '*':
            return True
        clean = entry.lstrip('.')
        if host == clean or host.endswith('.' + clean):
            return True
    return False


def resolve_proxy(proxy=None, target_host='patents.google.com'):
    """Resolve an HTTP CONNECT proxy URL from explicit argument or environment variables."""
    if proxy is not None:
        raw = str(proxy).strip()
        if not raw:
            return None
    else:
        if _should_bypass_proxy(target_host):
            return None
        raw = (
            os.environ.get('HTTPS_PROXY')
            or os.environ.get('https_proxy')
            or os.environ.get('HTTP_PROXY')
            or os.environ.get('http_proxy')
            or ''
        ).strip()
        if not raw:
            return None
    if '://' not in raw:
        raw = 'http://' + raw
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ('http', 'https'):
        raise ValueError(f'Unsupported proxy scheme (use http://host:port): {raw}')
    if not parsed.hostname:
        raise ValueError(f'Invalid proxy URL: {raw}')
    return raw


def build_urllib_opener(proxy=None, target_host='patentimages.storage.googleapis.com'):
    proxy_url = resolve_proxy(proxy=proxy, target_host=target_host)
    if proxy_url:
        handler = urllib.request.ProxyHandler({'http': proxy_url, 'https': proxy_url})
        return urllib.request.build_opener(handler)
    return urllib.request.build_opener()


def _make_https_connection(proxy=None):
    ctx = ssl.create_default_context()
    proxy_url = resolve_proxy(proxy=proxy, target_host='patents.google.com')
    if not proxy_url:
        return http.client.HTTPSConnection('patents.google.com', timeout=45, context=ctx)
    parsed = urllib.parse.urlsplit(proxy_url)
    port = parsed.port or (443 if parsed.scheme == 'https' else 8080)
    conn = http.client.HTTPSConnection(parsed.hostname, port, timeout=45, context=ctx)
    headers = {}
    if parsed.username is not None:
        user = urllib.parse.unquote(parsed.username)
        pwd = urllib.parse.unquote(parsed.password or '')
        token = base64.b64encode(f'{user}:{pwd}'.encode('utf-8')).decode('ascii')
        headers['Proxy-Authorization'] = 'Basic ' + token
    conn.set_tunnel('patents.google.com', 443, headers=headers or None)
    return conn


def parse_proxies(proxy=None, proxies=None, proxy_file=None):
    """Parse one or more proxy URLs from comma-separated string, list, or text file."""
    raw_items = []
    if proxy:
        for part in str(proxy).split(','):
            part = part.strip()
            if part:
                raw_items.append(part)
    if proxies:
        for item in proxies:
            for part in str(item).split(','):
                part = part.strip()
                if part:
                    raw_items.append(part)
    if proxy_file:
        for line in pathlib.Path(proxy_file).read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#'):
                raw_items.append(line)
    resolved = []
    seen = set()
    for item in raw_items:
        url = resolve_proxy(proxy=item)
        if url and url not in seen:
            seen.add(url)
            resolved.append(url)
    return resolved


class PersistentHTTP:
    def __init__(self, factory=None, proxy=None, proxies=None):
        self.connection = None
        self.min_interval = 0.0
        self.last_request = None
        self.proxies = parse_proxies(proxy=proxy, proxies=proxies)
        self._proxy_index = 0
        self._rotations_since_success = 0
        self.proxy = self.proxies[0] if self.proxies else None
        self.factory = factory or (lambda: _make_https_connection(proxy=self.current_proxy))

    @property
    def current_proxy(self):
        if not self.proxies:
            return None
        return self.proxies[self._proxy_index]

    def rotate_proxy(self):
        """Advance to the next proxy in the pool; return False after a full cycle without success."""
        if len(self.proxies) <= 1:
            return False
        if self._rotations_since_success >= len(self.proxies) - 1:
            self._rotations_since_success = 0
            return False
        self.close()
        self._proxy_index = (self._proxy_index + 1) % len(self.proxies)
        self.proxy = self.proxies[self._proxy_index]
        self._rotations_since_success += 1
        return True

    def close(self):
        if self.connection:
            self.connection.close()
        self.connection = None

    def request(self, url):
        visited = set()
        while True:
            parsed = access.patent_url(url)
            visited.add(url)
            if self.last_request is not None:
                remaining = self.last_request + self.min_interval - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
            access.before_request()
            self.last_request = time.monotonic()
            try:
                if self.connection is None:
                    self.connection = self.factory()
                self.connection.request(
                    'GET',
                    parsed.path + ('?' + parsed.query if parsed.query else ''),
                    headers={'User-Agent': 'PatentDescriptionCollector/1.0', 'Connection': 'keep-alive'},
                )
                response = self.connection.getresponse()
                status = response.status
                header = getattr(response, 'getheader', lambda name: None)
                retry = access.retry_seconds(header('Retry-After'))
                if status in access.REDIRECTS:
                    target, reason = access.redirect_target(url, header('Location'), visited)
                    # No redirect body, Location or cookies are retained.
                    self.close()
                    if target and len(visited) < 4 and not retry:
                        url = target
                        continue
                    reason = reason or ('retry_after' if retry else 'redirect_limit')
                else:
                    reason = access.access_reason(status, b'')
                    if retry and status >= 400:
                        reason = reason or 'retry_after'
                if reason:
                    self.close()
                    raise AccessLimited(reason, status, reason=reason, retry_after=retry)
                body = response.read()
                if response.will_close:
                    self.close()
                reason = access.access_reason(status, body)
                if reason:
                    self.close()
                    raise AccessLimited(reason, status, reason=reason, retry_after=retry)
                self._rotations_since_success = 0
                return 0, status, body, ''
            except (OSError, http.client.HTTPException) as error:
                self.close()
                # HTTP exception text can contain a raw status line or URL.
                return (
                    35 if isinstance(error, ssl.SSLError) else 28 if isinstance(error, TimeoutError) else 56,
                    0, b'', type(error).__name__,
                )


def curl_request(url):
    """Compatibility entry point using the same redirect policy as batch jobs."""
    client = PersistentHTTP()
    try:
        return client.request(url)
    finally:
        client.close()


def retrieve(url, request, pause=time.sleep):
    events = []
    for attempt in range(1, 4):
        retry = 0
        try:
            rc, code, body, detail = request(url)
            # Also protect callers that inject a different four-tuple transport.
            reason = access.access_reason(code, body)
        except AccessLimited as exc:
            rc, code, body, detail = 0, exc.status, b'', ''
            reason, retry = exc.reason, exc.retry_after
        event = {'attempt': attempt, 'curl_exit': rc, 'http_status': code,
                 'bytes': len(body), 'detail': reason or detail}
        events.append(event)
        if reason:
            access.signal_pool()
            if retry:
                event['retry_after_seconds'] = retry
            raise AccessLimited(json.dumps(events), code, reason=reason, retry_after=retry)
        if rc == 0 and code not in (408, 500, 502, 504):
            return {'http_status': code, 'body': body, 'events': events}
        if rc and rc not in (6, 7, 18, 28, 35, 52, 55, 56):
            break
        if attempt < 3:
            pause(3 * attempt)
    raise NetworkFailure(json.dumps(events, ensure_ascii=False))
