"""Download validated patent figure thumbnails for an identified publication."""

import hashlib
from http.client import HTTPException
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from lxml import html

MAX_IMAGE_BYTES = 16 * 1024 * 1024
FORMATS = {
    'image/png': (b'\x89PNG\r\n\x1a\n',),
    'image/jpeg': (b'\xff\xd8\xff',),
    'image/gif': (b'GIF87a', b'GIF89a'),
    'image/tiff': (b'II*\x00', b'MM\x00*'),
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def figure_urls(body):
    tree = html.fromstring(body)
    urls = tree.xpath('//li[@itemprop="images"]//img[@itemprop="thumbnail"]/@src')
    for url in dict.fromkeys(urls):
        parts = urlsplit(url)
        if parts.scheme == 'https' and parts.netloc == 'patentimages.storage.googleapis.com':
            yield url


def save_figures(connection, publication, body, *, proxy=None, delay=0, stopped=lambda: False):
    existing = {row[0] for row in connection.execute(
        'SELECT source_url FROM patent_figures WHERE publication=?', (publication,)
    )}
    handlers = [NoRedirect()]
    if proxy:
        handlers.append(ProxyHandler({'https': proxy}))
    opener = build_opener(*handlers)
    added, errors = 0, []
    urls = list(figure_urls(body))
    for sequence, url in enumerate(urls, 1):
        if stopped():
            return added, errors, False
        if url in existing:
            continue
        try:
            with opener.open(url, timeout=20) as response:
                media_type = response.headers.get_content_type()
                data = response.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES or not data.startswith(FORMATS.get(media_type, ())):
                raise ValueError('Unsupported image format or image exceeds 16 MiB')
        except (OSError, HTTPException, ValueError) as exc:
            errors.append(f'{url}: {exc}')
            if isinstance(exc, HTTPError) and exc.code in (403, 429, 503):
                break
        else:
            connection.execute(
                'INSERT OR IGNORE INTO patent_figures VALUES(?,?,?,?,?,?,?)',
                (publication, url, sequence, media_type, len(data), hashlib.sha256(data).hexdigest(), data),
            )
            added += 1
        if delay > 0:
            time.sleep(delay)
    return added, errors, not errors
