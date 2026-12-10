import base64
import http.client
import json
import os
import pathlib
import ssl
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request


class AccessLimited(Exception):
    pass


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
        current_url = url
        status = 0
        body = b''
        for _ in range(4):
            parsed = urllib.parse.urlsplit(current_url)
            if parsed.scheme != 'https' or parsed.hostname != 'patents.google.com':
                raise ValueError('Unexpected source URL')
            try:
                if self.connection is None:
                    self.connection = self.factory()
                self.connection.request(
                    'GET',
                    parsed.path + ('?' + parsed.query if parsed.query else ''),
                    headers={'User-Agent': 'Mozilla/5.0', 'Connection': 'keep-alive'},
                )
                response = self.connection.getresponse()
                body = response.read()
                status = response.status
                if response.will_close:
                    self.close()
                if status in (301, 302, 303, 307, 308):
                    location = response.getheader('Location') if hasattr(response, 'getheader') else None
                    if location:
                        next_url = urllib.parse.urljoin(current_url, location)
                        next_parsed = urllib.parse.urlsplit(next_url)
                        if next_parsed.scheme == 'https' and next_parsed.hostname == 'patents.google.com':
                            current_url = next_url
                            continue
                if status not in (403, 429, 503):
                    self._rotations_since_success = 0
                return 0, status, body, ''
            except (OSError, http.client.HTTPException) as e:
                self.close()
                return (
                    35 if isinstance(e, ssl.SSLError) else 28 if isinstance(e, TimeoutError) else 56,
                    0,
                    b'',
                    str(e)[:1000],
                )
        return 0, status, body, ''


def curl_request(url):
    with tempfile.TemporaryDirectory(prefix='ocf-fetch-') as temp:
        body = pathlib.Path(temp) / 'body.html'
        result = subprocess.run(
            [
                '/usr/bin/curl', '--silent', '--show-error', '--location',
                '--connect-timeout', '15', '--max-time', '45',
                '--user-agent', 'Mozilla/5.0',
                '--output', str(body), '--write-out', '%{http_code}', url,
            ],
            capture_output=True,
        )
        code = int(result.stdout.decode().strip() or '0')
        return (
            result.returncode,
            code,
            body.read_bytes() if body.exists() else b'',
            result.stderr.decode(errors='replace')[:1000],
        )


def retrieve(url, request, pause=time.sleep):
    events = []
    for attempt in range(1, 4):
        rc, code, body, detail = request(url)
        events.append({'attempt': attempt, 'curl_exit': rc, 'http_status': code, 'bytes': len(body), 'detail': detail})
        if code in (403, 429, 503):
            raise AccessLimited(json.dumps(events, ensure_ascii=False))
        if rc == 0:
            return {'http_status': code, 'body': body, 'events': events}
        if rc not in (6, 7, 18, 28, 35, 52, 55, 56):
            break
        if attempt < 3:
            pause(3 * attempt)
    raise NetworkFailure(json.dumps(events, ensure_ascii=False))
