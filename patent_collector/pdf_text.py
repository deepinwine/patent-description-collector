"""Conservative fallback for Korean patent-office PDFs and official PDF downloader with retries."""
import hashlib
import http.client
import io
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from lxml import html
from .network import build_urllib_opener


def compact(text):
    return re.sub(r'\s+', '', text).lower()


def extract_description_pages(pages):
    alltext = '\n'.join(pages)
    fold = compact(alltext)
    if '전문내용을수록하지않았' in fold or 'nofulltextwasincluded' in fold:
        raise ValueError('pdf_fulltext_omitted')
    if not any(x in fold for x in ['발명의상세한설명', '고안의상세한설명']):
        raise ValueError('pdf_no_verified_detail_heading_or_needs_ocr')
    active = False
    finished = False
    paragraphs = []
    for page_number, page in enumerate(pages, 1):
        lines = []
        for line in page.splitlines():
            key = compact(line).strip('[]')
            if not active:
                if key in ('명세서', '발명의상세한설명', '고안의상세한설명'):
                    active = True
                else:
                    continue
            if re.fullmatch(r'(?:\(57\))?청구의?범위', key):
                finished = True
                break
            lines.append(line)
        text = '\n'.join(lines).strip()
        if text:
            paragraphs.append({
                'sequence': len(paragraphs) + 1,
                'original_id': None,
                'original_num': None,
                'source_page': page_number,
                'text': text,
            })
        if finished:
            break
    text = '\n\n'.join(p['text'] for p in paragraphs)
    if not active or not finished or len(text) < 500 or sum('\uac00' <= ch <= '\ud7a3' for ch in text) < 100:
        raise ValueError('pdf_insufficient_specification_text')
    if '\ufffd' in text:
        raise ValueError('pdf_text_encoding_needs_review')
    return paragraphs


def validate_pdf_header(pages, google_publication):
    match = re.fullmatch(r'KR(\d+)([A-Z]\d?)', google_publication)
    if not match:
        raise ValueError('pdf_unsupported_identifier')
    digits = match[1]
    allowed = [digits]
    if len(digits) == 9 and digits[:2] not in ('10', '20'):
        allowed.append('19' + digits)
    header = '\n'.join(pages[:2])
    field = re.search(r'\(11\)\s*([^\n]*(?:\n[^\n]*)?)', header)
    if not field:
        raise ValueError('pdf_missing_number_field')
    header_digits = re.sub(r'[^0-9]', '', field[1])
    if not any(p in header_digits for p in allowed):
        raise ValueError('pdf_header_identifier_mismatch')


def fetch_pdf_bytes(url, proxy=None, retries=3, pause=time.sleep, opener=None):
    """Download a validated PDF from patentimages.storage.googleapis.com with limited retries."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname != 'patentimages.storage.googleapis.com':
        raise ValueError('pdf_unexpected_host')
    client = opener or build_urllib_opener(proxy=proxy, target_host=parsed.hostname)
    last_err = None
    for attempt in range(1, max(1, int(retries)) + 1):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with client.open(req, timeout=45) as response:
                raw = response.read(50 * 1024 * 1024 + 1)
            if not raw.startswith(b'%PDF') or len(raw) > 50 * 1024 * 1024:
                raise ValueError('pdf_invalid_or_too_large')
            return raw
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (400, 401, 403, 404, 410):
                raise
            if attempt < retries:
                pause(2 * attempt)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            last_err = e
            if attempt < retries:
                pause(2 * attempt)
    raise last_err


def save_pdf_bytes(raw, publication, workspace):
    sha = hashlib.sha256(raw).hexdigest()
    name = f'pdf/{sha[:2]}/{sha[2:4]}/{publication}.{sha}.pdf'
    path = pathlib.Path(workspace) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(raw)
    return name, sha


def fallback(result, publication, workspace, require_alias_dates=True, proxy=None):
    if result.get('document') or result.get('http_status') != 200 or not publication.startswith('KR') or not result.get('identifier_resolution'):
        return result
    if result.get('error') not in ('no_description', 'description_too_short', 'description_placeholder'):
        return result
    proof = dict(result['identifier_resolution'])
    date_checks = proof.get('date_checks') or {}
    if date_checks:
        if not all(date_checks.values()):
            return result
    elif require_alias_dates:
        return result
    tree = html.fromstring(result['body'])
    urls = tree.xpath('//meta[@name="citation_pdf_url"]/@content')
    if not urls:
        return result
    url = urls[0]
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname != 'patentimages.storage.googleapis.com':
        return result
    result['pdf_url'] = url
    try:
        from pypdf import PdfReader
        raw = fetch_pdf_bytes(url, proxy=proxy)
        name, sha = save_pdf_bytes(raw, publication, workspace)
        result['pdf_source_file'] = name
        reader = PdfReader(io.BytesIO(raw))
        pages = [p.extract_text() or '' for p in reader.pages]
        validate_pdf_header(pages, proof['google_publication'])
        paragraphs = extract_description_pages(pages)
        text = '\n\n'.join(p['text'] for p in paragraphs)
        proof.update({
            'pdf_url': url,
            'pdf_pages': len(pages),
            'html_source_sha256': hashlib.sha256(result['body']).hexdigest(),
            'extraction': 'korean_pdf_specification_until_claims',
            'source_pages': [p['source_page'] for p in paragraphs],
        })
        result['document'] = {
            'publication': publication,
            'language': 'ko',
            'source_url': url,
            'source_sha256': sha,
            'description_sha256': hashlib.sha256(text.encode()).hexdigest(),
            'description_text': text,
            'paragraphs': paragraphs,
            'identifier_resolution': proof,
        }
        result['document_method'] = 'google_patents_pdf_text'
        result['identifier_resolution'] = proof
        result.pop('error', None)
    except Exception as e:
        result['pdf_error'] = type(e).__name__ + ': ' + str(e)
    return result


def download_official_pdf(result, publication, workspace, proxy=None, retries=3, pause=time.sleep, opener=None):
    """Download the official patent PDF from citation_pdf_url when available."""
    if result.get('pdf_source_file'):
        return result['pdf_source_file']
    pdf_url = result.get('pdf_url') or (result.get('page_metadata') or {}).get('pdf_url') or ''
    if not pdf_url and result.get('http_status') == 200 and result.get('body'):
        tree = html.fromstring(result['body'])
        urls = tree.xpath('//meta[@name="citation_pdf_url"]/@content')
        pdf_url = urls[0] if urls else ''
    if not pdf_url:
        return None
    parsed = urllib.parse.urlsplit(pdf_url)
    if parsed.scheme != 'https' or parsed.hostname != 'patentimages.storage.googleapis.com':
        return None
    result['pdf_url'] = pdf_url
    try:
        raw = fetch_pdf_bytes(pdf_url, proxy=proxy, retries=retries, pause=pause, opener=opener)
        name, _ = save_pdf_bytes(raw, publication, workspace)
        result['pdf_source_file'] = name
        return name
    except Exception as e:
        result['pdf_download_error'] = type(e).__name__ + ': ' + str(e)
        return None
