"""Flexible publication list parser supporting TXT, CSV, TSV, XLSX, JSON, JSONL, and inline text."""
import csv
import gzip
import io
import json
import pathlib
import re
from .parser import norm

KNOWN_PUB_HEADERS = [
    'publication number',
    'publication_number',
    'publication',
    'pub_number',
    'pub_no',
    'pubno',
    'patent number',
    'patent_number',
    'patent_no',
    'patentno',
    'patent',
    'doc_number',
    'docdb',
    '公开号',
    '公开（公告）号',
    '公开(公告)号',
    '公开/公告号',
    '公告号',
    '专利公开号',
    '专利号',
    '文献号',
]

NON_PUB_PREFIXES = {
    'ROW', 'COL', 'COLS', 'FILE', 'LINE', 'ITEM', 'PAGE', 'TEST', 'DATA',
    'LIST', 'NOTE', 'PART', 'BOOK', 'CASE', 'USER', 'NAME', 'CODE', 'DATE',
    'YEAR', 'NUM', 'NO', 'ID', 'SHEET', 'FIELD', 'INDEX', 'HEADER', 'TITLE',
}

GOOGLE_PATENT_URL_RE = re.compile(r'patents\.google\.com/patent/([A-Za-z0-9_-]+)', re.IGNORECASE)
PUB_PATTERN_RE = re.compile(r'^([A-Z]{2,4})(\d[A-Z0-9]*)$')


def extract_publication(value):
    """Extract and normalize a single patent publication number, or return None if invalid."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    url_match = GOOGLE_PATENT_URL_RE.search(raw)
    if url_match:
        raw = url_match.group(1)
    # Strip trailing /en, /zh etc. if user pasted a partial path like patent/US1234567B2/en
    if '/' in raw and raw.lower().startswith(('patent/', '/patent/')):
        parts = [p for p in raw.split('/') if p]
        if len(parts) >= 2:
            raw = parts[1]
    cleaned = norm(raw)
    if len(cleaned) < 4 or len(cleaned) > 32:
        return None
    match = PUB_PATTERN_RE.fullmatch(cleaned)
    if not match:
        return None
    prefix = match.group(1)
    if prefix in NON_PUB_PREFIXES:
        return None
    return cleaned


def _decode_bytes(raw_bytes):
    for encoding in ('utf-8-sig', 'utf-8', 'gb18030', 'latin-1'):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode('utf-8', errors='replace')


def _header_key(value):
    return re.sub(r'\s+', ' ', str(value or '').strip()).lower()


def _resolve_column(headers, rows, column=None):
    """Choose publication column index and whether row 0 is a header row."""
    if not headers:
        return 0, False

    # Explicit column specified by user (either header name or integer index)
    if column is not None and str(column).strip() != '':
        col_str = str(column).strip()
        for idx, h in enumerate(headers):
            if str(h).strip() == col_str or _header_key(h) == _header_key(col_str):
                return idx, True
        if col_str.isdigit():
            idx = int(col_str)
            if 0 <= idx < len(headers):
                has_header = not any(extract_publication(cell) for cell in headers)
                return idx, has_header
        raise ValueError(f'Publication column not found: {column}')

    # 1. Exact match against known publication column names
    normalized_headers = [_header_key(h) for h in headers]
    for candidate in KNOWN_PUB_HEADERS:
        if candidate in normalized_headers:
            return normalized_headers.index(candidate), True

    # 2. Partial match for Chinese/English publication header keywords
    for idx, h in enumerate(normalized_headers):
        if any(k in h for k in ('公开号', '公告号', 'publication', 'patent_no', 'patent no', 'pub_no', 'pub no')):
            if 'date' not in h and '日' not in h and 'year' not in h and '年' not in h and 'type' not in h:
                return idx, True

    # 3. Check if first row itself looks like data (headerless file)
    first_row_pubs = [idx for idx, cell in enumerate(headers) if extract_publication(cell)]
    if first_row_pubs:
        return first_row_pubs[0], False

    # 4. Auto-detect column from sample data rows
    sample = rows[:30]
    if sample:
        width = max(len(headers), max((len(r) for r in sample), default=0))
        scores = []
        for idx in range(width):
            hits = sum(1 for r in sample if idx < len(r) and extract_publication(r[idx]))
            scores.append((hits, -idx, idx))
        best_hits, _, best_idx = max(scores)
        if best_hits > 0:
            return best_idx, True

    return None, True


def _serialize_cell(value):
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    return value


def parse_text_content(text, source_name='inline.txt'):
    """Parse free-form text containing publication numbers (newline, comma, semicolon, tab, or space separated)."""
    records = []
    invalid = []
    for line_no, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith('#') or line.startswith('//'):
            continue
        # Preserve thousands-separator commas inside numbers like "US 11,234,567 B2"
        line = re.sub(r'(?<=\d),(?=\d{3}(?!\d))', '', line)
        # First split on explicit delimiters: comma, Chinese comma/dunhao, semicolon, tab, pipe
        segments = re.split(r'[,，、;；\t|]+', line)
        for seg in segments:
            seg = seg.strip()
            if not seg:
                continue
            # Check if whitespace-separated tokens are multiple individual publications
            parts = seg.split()
            if len(parts) > 1:
                extracted_parts = [extract_publication(p) for p in parts]
                if sum(1 for x in extracted_parts if x) >= 2:
                    for raw_tok, pub in zip(parts, extracted_parts):
                        if pub:
                            records.append((pub, source_name, line_no, {}))
                        else:
                            if _header_key(raw_tok) not in KNOWN_PUB_HEADERS:
                                invalid.append({'source': source_name, 'row': line_no, 'value': raw_tok})
                    continue
            pub = extract_publication(seg)
            if pub:
                records.append((pub, source_name, line_no, {}))
            else:
                if _header_key(seg) not in KNOWN_PUB_HEADERS:
                    invalid.append({'source': source_name, 'row': line_no, 'value': seg})
    return {
        'records': records,
        'invalid': invalid,
        'columns': [],
        'selected_column': None,
    }


def parse_delimited_bytes(raw_bytes, source_name='input.csv', column=None, delimiter=None):
    """Parse CSV or TSV bytes with automatic encoding, delimiter, and column detection."""
    text = _decode_bytes(raw_bytes)
    non_empty_lines = [line for line in text.splitlines() if line.strip()]
    if not non_empty_lines:
        return {'records': [], 'invalid': [], 'columns': [], 'selected_column': None}

    if delimiter is None:
        if source_name.lower().endswith('.tsv'):
            delimiter = '\t'
        else:
            sample = '\n'.join(non_empty_lines[:10])
            counts = {d: sample.count(d) for d in (',', '\t', ';')}
            best_delim = max(counts, key=counts.get)
            delimiter = best_delim if counts[best_delim] > 0 else ','

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    all_rows = [row for row in reader if any(str(cell).strip() for cell in row)]
    if not all_rows:
        return {'records': [], 'invalid': [], 'columns': [], 'selected_column': None}

    first_row = [str(x).strip() for x in all_rows[0]]
    data_rows = all_rows[1:]
    col_idx, has_header = _resolve_column(first_row, data_rows, column=column)
    if col_idx is None:
        # Fallback: single-column plain text list saved with .csv extension
        if len(first_row) == 1:
            return parse_text_content(text, source_name=source_name)
        raise ValueError(f'Publication column not found in {source_name}')

    headers = first_row if has_header else [f'col_{i + 1}' for i in range(len(first_row))]
    iter_rows = list(enumerate(data_rows, 2)) if has_header else list(enumerate(all_rows, 1))

    records = []
    invalid = []
    for row_num, row in iter_rows:
        if col_idx >= len(row) or not str(row[col_idx]).strip():
            continue
        raw_val = str(row[col_idx]).strip()
        pub = extract_publication(raw_val)
        if not pub:
            invalid.append({'source': source_name, 'row': row_num, 'value': raw_val})
            continue
        metadata = {}
        if has_header:
            metadata = {k: v for k, v in zip(headers, row) if k and v != ''}
        records.append((pub, source_name, row_num, metadata))

    return {
        'records': records,
        'invalid': invalid,
        'columns': headers if has_header else [],
        'selected_column': headers[col_idx] if has_header and col_idx < len(headers) else str(col_idx),
    }


def parse_excel_bytes(raw_bytes, source_name='input.xlsx', column=None):
    """Parse an Excel (.xlsx/.xlsm) workbook into publication records and metadata."""
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        ws.reset_dimensions()
        rows_iter = ws.iter_rows(values_only=True)
        first_row = None
        for row in rows_iter:
            if row and any(x is not None and str(x).strip() != '' for x in row):
                first_row = [str(x).strip() if x is not None else '' for x in row]
                break
        if first_row is None:
            return {'records': [], 'invalid': [], 'columns': [], 'selected_column': None}

        # Buffer first 30 data rows for auto-detection if needed
        buffered = []
        for row in rows_iter:
            if row and any(x is not None and str(x).strip() != '' for x in row):
                buffered.append(row)
                if len(buffered) >= 30:
                    break

        col_idx, has_header = _resolve_column(first_row, buffered, column=column)
        if col_idx is None:
            raise ValueError(f'Publication column not found: {source_name}')

        headers = first_row if has_header else [f'col_{i + 1}' for i in range(len(first_row))]
        records = []
        invalid = []

        def process_row(row_num, row):
            if col_idx >= len(row) or row[col_idx] is None or str(row[col_idx]).strip() == '':
                return
            raw_val = str(row[col_idx]).strip()
            pub = extract_publication(raw_val)
            if not pub:
                invalid.append({'source': source_name, 'row': row_num, 'value': raw_val})
                return
            metadata = {}
            if has_header:
                metadata = {k: _serialize_cell(v) for k, v in zip(headers, row) if k}
            records.append((pub, source_name, row_num, metadata))

        if not has_header:
            process_row(1, first_row)
            start_row = 2
        else:
            start_row = 2

        row_num = start_row
        for row in buffered:
            process_row(row_num, row)
            row_num += 1
        for row in rows_iter:
            if not row or not any(x is not None and str(x).strip() != '' for x in row):
                row_num += 1
                continue
            process_row(row_num, row)
            row_num += 1

        return {
            'records': records,
            'invalid': invalid,
            'columns': headers if has_header else [],
            'selected_column': headers[col_idx] if has_header and col_idx < len(headers) else str(col_idx),
        }
    finally:
        wb.close()


def parse_json_bytes(raw_bytes, source_name='input.jsonl', column=None):
    """Parse JSON array, JSONL, or gzipped JSONL into publication records."""
    if source_name.lower().endswith('.gz'):
        text = _decode_bytes(gzip.decompress(raw_bytes))
    else:
        text = _decode_bytes(raw_bytes)
    stripped = text.strip()
    if not stripped:
        return {'records': [], 'invalid': [], 'columns': [], 'selected_column': None}

    items = []
    if stripped.startswith('['):
        parsed = json.loads(stripped)
        if not isinstance(parsed, list):
            raise ValueError(f'Unsupported JSON structure in {source_name}')
        items = list(enumerate(parsed, 1))
    else:
        for idx, line in enumerate(stripped.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            items.append((idx, json.loads(line)))

    records = []
    invalid = []
    columns = []
    selected_col = column
    for row_num, item in items:
        if isinstance(item, str):
            pub = extract_publication(item)
            if pub:
                records.append((pub, source_name, row_num, {}))
            else:
                invalid.append({'source': source_name, 'row': row_num, 'value': item})
        elif isinstance(item, dict):
            if not columns:
                columns = list(item.keys())
            raw_val = None
            metadata = {}
            if column and column in item:
                raw_val = item[column]
                metadata = item.get('data') if isinstance(item.get('data'), dict) else item
            else:
                # Match known keys
                key_map = {_header_key(k): k for k in item.keys()}
                for cand in KNOWN_PUB_HEADERS:
                    if cand in key_map:
                        matched_key = key_map[cand]
                        selected_col = selected_col or matched_key
                        raw_val = item[matched_key]
                        break
                if isinstance(item.get('data'), dict):
                    metadata = item['data']
                elif isinstance(item.get('metadata'), dict):
                    metadata = item['metadata']
                else:
                    metadata = item
            pub = extract_publication(raw_val)
            if pub:
                records.append((pub, source_name, row_num, metadata))
            else:
                invalid.append({'source': source_name, 'row': row_num, 'value': str(raw_val or '')})
        else:
            invalid.append({'source': source_name, 'row': row_num, 'value': str(item)})

    return {
        'records': records,
        'invalid': invalid,
        'columns': columns,
        'selected_column': selected_col,
    }


def parse_bytes(raw_bytes, filename, column=None):
    """Dispatch parsing based on filename extension."""
    lower = filename.lower()
    if lower.endswith('.xls'):
        raise ValueError('暂不支持旧版 .xls 格式，请用 Excel 另存为 .xlsx 或 .csv 后再上传')
    if lower.endswith(('.xlsx', '.xlsm')):
        return parse_excel_bytes(raw_bytes, source_name=filename, column=column)
    if lower.endswith('.csv'):
        return parse_delimited_bytes(raw_bytes, source_name=filename, column=column)
    if lower.endswith('.tsv'):
        return parse_delimited_bytes(raw_bytes, source_name=filename, column=column, delimiter='\t')
    if lower.endswith(('.json', '.jsonl', '.jsonl.gz')):
        return parse_json_bytes(raw_bytes, source_name=filename, column=column)
    # Default: plain text (.txt, .list, etc.)
    return parse_text_content(_decode_bytes(raw_bytes), source_name=filename)


def parse_file(path, column=None):
    """Read and parse a local file containing patent publication numbers."""
    p = pathlib.Path(path)
    return parse_bytes(p.read_bytes(), p.name, column=column)


def load_inputs(paths=None, text=None, publications=None, file_blobs=None, column=None):
    """Combine multiple input sources, deduplicate preserving order, and return a summary dict."""
    raw_records = []
    invalid = []
    columns = []
    selected_column = None

    def collect(parsed):
        nonlocal columns, selected_column
        raw_records.extend(parsed['records'])
        invalid.extend(parsed['invalid'])
        if not columns and parsed.get('columns'):
            columns = parsed['columns']
        if selected_column is None and parsed.get('selected_column'):
            selected_column = parsed['selected_column']

    if paths:
        for p in paths:
            collect(parse_file(p, column=column))

    if file_blobs:
        for filename, raw_bytes in file_blobs:
            collect(parse_bytes(raw_bytes, filename, column=column))

    if text and text.strip():
        collect(parse_text_content(text, source_name='pasted_list.txt'))

    if publications:
        joined = '\n'.join(str(p) for p in publications if str(p).strip())
        if joined.strip():
            collect(parse_text_content(joined, source_name='cli_args.txt'))

    deduped = []
    seen = {}
    duplicates = 0
    for pub, source_file, source_row, metadata in raw_records:
        if pub in seen:
            duplicates += 1
            # Merge metadata if first entry lacked metadata and duplicate has it
            idx = seen[pub]
            if metadata and not deduped[idx][3]:
                deduped[idx] = (deduped[idx][0], deduped[idx][1], deduped[idx][2], metadata)
            continue
        seen[pub] = len(deduped)
        deduped.append((pub, source_file, source_row, metadata))

    return {
        'records': deduped,
        'publications': [r[0] for r in deduped],
        'input_rows': len(raw_records),
        'unique_publications': len(deduped),
        'duplicates': duplicates,
        'invalid': invalid,
        'columns': columns,
        'selected_column': selected_column,
    }
