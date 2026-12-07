import pdfplumber
import re
import logging

logger = logging.getLogger(__name__)

# Common header keywords to identify columns
NAME_KEYWORDS = ['name', 'shareholder', 'holder', 'share holder', 'shareholders']
# 'shar' also catches truncated headers such as 'total_shar'
SHARES_KEYWORDS = ['shares', 'shar', 'holding', 'no. of shares', 'no of shares', 'quantity', 'qty', 'hol']
PERCENT_KEYWORDS = ['%', 'percentage', '% to equity', 'percent', '% of shares']
# Serial-number headers are matched exactly (after stripping punctuation and
# spaces), never by prefix: 'NO. OF SHARES' starts with 'no' but is the shares
# column, and matching it as serial left every row with 0 shares.
SERIAL_HEADERS = {
    's', 'sr', 'srl', 'sl', 'sn', 'no', '#',
    'sno', 'srno', 'slno', 'srlno', 'sino',
    's#', 'sr#', 'sl#', 'srl#',
    'serial', 'serialno', 'serialnumber',
    'seq', 'seqno', 'sequence',
}
CATEGORY_KEYWORDS = ['category', 'cat']


def parse_pdf(file_path):
    """Parse a PDF file and extract shareholder data.
    Returns a list of dicts with keys: name, shares, percentage, category
    and a confidence score.
    """
    results = []
    confidence = 0

    # Strategy 1: Table extraction with pdfplumber
    try:
        table_results, table_confidence = _strategy_table_extraction(file_path)
        if table_confidence > confidence:
            results = table_results
            confidence = table_confidence
    except Exception as e:
        logger.warning(f"Table extraction failed: {e}")

    # Strategy 2: Text-based extraction
    if confidence < 70:
        try:
            text_results, text_confidence = _strategy_text_extraction(file_path)
            if text_confidence > confidence:
                results = text_results
                confidence = text_confidence
        except Exception as e:
            logger.warning(f"Text extraction failed: {e}")

    # Safety net: a table pass that maps the name column but misses the shares
    # column yields rows with 0 shares yet still scores high on percentage alone.
    # If the text pass recovers share counts for (roughly) the same rows, use it.
    if results and all(r['shares'] == 0 for r in results):
        try:
            text_results, text_confidence = _strategy_text_extraction(file_path)
            with_shares = sum(1 for r in text_results if r['shares'] > 0)
            if (len(text_results) >= 0.8 * len(results)
                    and with_shares >= 0.8 * len(text_results)):
                logger.info("Table pass found no share counts; using text pass (%d rows)",
                            len(text_results))
                results = text_results
                confidence = max(confidence, text_confidence)
        except Exception as e:
            logger.warning(f"Text extraction fallback failed: {e}")

    return results, confidence


def _is_serial_header(header):
    """True if a header cell is a serial/row-number column: 'Sl. No', 'Srl #', 'Sno', ..."""
    key = re.sub(r'[^a-z#]', '', str(header).lower())
    return bool(key) and key in SERIAL_HEADERS


def _infer_shares_column(table, start_idx, col_map, lookahead=10):
    """Pick the shares column from data rows when the header did not name one.

    Looks at up to `lookahead` rows after the header for an unmapped column whose
    cells are whole numbers. A column that simply counts 1, 2, 3... is a serial
    number, not a share count, and is skipped. Returns the column index or -1.
    """
    mapped = {v for v in col_map.values() if v >= 0}
    candidates = {}
    for row in table[start_idx:start_idx + lookahead]:
        if not row:
            continue
        for i, cell in enumerate(row):
            if i in mapped or cell is None:
                continue
            text = str(cell).strip()
            if re.fullmatch(r'[\d,\s]+', text):
                value = _parse_number(text)
                if value > 0:
                    candidates.setdefault(i, []).append(value)

    best, best_vals = -1, []
    for i, vals in sorted(candidates.items()):
        if len(vals) < 2 or vals == list(range(vals[0], vals[0] + len(vals))):
            continue  # too little data, or a 1, 2, 3... serial column
        if len(vals) > len(best_vals):
            best, best_vals = i, vals
    return best


def _identify_columns(headers):
    """Identify which column index maps to name, shares, percentage, category."""
    col_map = {'name': -1, 'shares': -1, 'percentage': -1, 'category': -1, 'serial': -1}

    for i, header in enumerate(headers):
        if header is None:
            continue
        h = str(header).strip().lower()

        # Check serial number (exact match only, see SERIAL_HEADERS)
        if _is_serial_header(h):
            col_map['serial'] = i
            continue

        # Check name
        if any(kw in h for kw in NAME_KEYWORDS):
            col_map['name'] = i
            continue

        # Check percentage (must check before shares since some headers have both)
        if any(kw in h for kw in PERCENT_KEYWORDS):
            col_map['percentage'] = i
            continue

        # Check shares
        if any(kw in h for kw in SHARES_KEYWORDS):
            col_map['shares'] = i
            continue

        # Check category
        if any(kw in h for kw in CATEGORY_KEYWORDS):
            col_map['category'] = i
            continue

    return col_map


def _parse_number(val):
    """Parse a number from various formats: 1,00,000 or 100,000 or 100000 or 14,22,05,858."""
    if val is None:
        return 0
    val = str(val).strip()
    if not val:
        return 0
    # Remove any non-numeric chars except . , -
    val = re.sub(r'[^\d.,-]', '', val)
    if not val:
        return 0
    # Remove commas
    val = val.replace(',', '')
    try:
        # If it has a decimal point, return float then int
        if '.' in val:
            return int(float(val))
        return int(val)
    except (ValueError, OverflowError):
        return 0


def _parse_percentage(val):
    """Parse a percentage value."""
    if val is None:
        return 0.0
    val = str(val).strip().rstrip('%')
    val = re.sub(r'[^\d.,-]', '', val)
    val = val.replace(',', '')
    try:
        return float(val)
    except (ValueError, OverflowError):
        return 0.0


def _clean_name(name):
    """Clean up a shareholder name."""
    if name is None:
        return ''
    name = str(name).strip()
    # Remove leading serial numbers like "1 " or "1. "
    name = re.sub(r'^\d+[\s.)\]]+', '', name).strip()
    # Remove trailing dots
    name = name.rstrip('.')
    # Collapse whitespace
    name = re.sub(r'\s+', ' ', name)
    return name.strip()


def _strategy_table_extraction(file_path):
    """Extract data using pdfplumber table detection."""
    results = []

    with pdfplumber.open(file_path) as pdf:
        col_map = None
        header_found = False

        for page in pdf.pages:
            tables = page.extract_tables()
            if not tables:
                continue

            for table in tables:
                if not table:
                    continue

                for row_idx, row in enumerate(table):
                    if not row or all(cell is None or str(cell).strip() == '' for cell in row):
                        continue

                    # Try to identify header row. A single-cell row is a title
                    # ("TOP 500 SHAREHOLDERS LIST ..."), not a header.
                    if not header_found:
                        non_empty = [c for c in row if c is not None and str(c).strip()]
                        row_text = ' '.join(str(c).lower() for c in non_empty)
                        if len(non_empty) >= 2 and any(kw in row_text for kw in NAME_KEYWORDS):
                            col_map = _identify_columns(row)
                            if col_map['name'] >= 0:
                                # Header names the name column but not the shares
                                # column (unknown/truncated header text): infer it
                                # from the data rows that follow.
                                if col_map['shares'] < 0:
                                    col_map['shares'] = _infer_shares_column(table, row_idx + 1, col_map)
                                if col_map['shares'] >= 0 or col_map['percentage'] >= 0:
                                    header_found = True
                                    continue

                    if not header_found or col_map is None:
                        continue

                    # Extract data from row
                    if col_map['name'] >= len(row):
                        continue

                    name = _clean_name(row[col_map['name']] if col_map['name'] < len(row) else '')
                    if not name or name.lower() in ['total', 'grand total', 'totals', '']:
                        continue

                    # Skip if name looks like a number only
                    if re.match(r'^\d+$', name):
                        continue

                    shares = 0
                    if col_map['shares'] >= 0 and col_map['shares'] < len(row):
                        shares = _parse_number(row[col_map['shares']])

                    percentage = 0.0
                    if col_map['percentage'] >= 0 and col_map['percentage'] < len(row):
                        percentage = _parse_percentage(row[col_map['percentage']])

                    category = ''
                    if col_map['category'] >= 0 and col_map['category'] < len(row):
                        category = str(row[col_map['category']] or '').strip()

                    if shares > 0 or percentage > 0:
                        results.append({
                            'name': name,
                            'shares': shares,
                            'percentage': percentage,
                            'category': category
                        })

    confidence = 0
    if results:
        # Higher confidence if we got many results with shares
        has_shares = sum(1 for r in results if r['shares'] > 0)
        has_percentage = sum(1 for r in results if r['percentage'] > 0)
        valid_rows = max(has_shares, has_percentage)
        confidence = min(95, int(50 + (valid_rows / max(len(results), 1)) * 45))

    return results, confidence


def _strategy_text_extraction(file_path):
    """Extract data from text lines using regex patterns."""
    results = []

    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            if not text:
                continue

            lines = text.split('\n')
            for line in lines:
                line = line.strip()
                if not line or line.lower().startswith('total') or line.lower().startswith('grand'):
                    continue

                # Pattern: serial_number name shares [percentage] [category]
                # e.g., "1 HARSH MOHAN GUPTA 14888113 PRO"
                match = re.match(
                    r'^\d+\s+(.+?)\s+(\d[\d,]*)\s*(\d+\.?\d*)?\s*([A-Z]{2,5})?\s*$',
                    line
                )
                if match:
                    name = _clean_name(match.group(1))
                    shares = _parse_number(match.group(2))
                    percentage = _parse_percentage(match.group(3)) if match.group(3) else 0.0
                    category = match.group(4) or ''

                    if name and (shares > 0 or percentage > 0):
                        results.append({
                            'name': name,
                            'shares': shares,
                            'percentage': percentage,
                            'category': category
                        })

    confidence = 0
    if results:
        confidence = min(80, 30 + len(results) * 0.1)

    return results, confidence


def get_raw_text(file_path):
    """Extract raw text from PDF for manual review."""
    text_pages = []
    with pdfplumber.open(file_path) as pdf:
        for i, page in enumerate(pdf.pages):
            page_text = page.extract_text() or ''
            text_pages.append({'page': i + 1, 'text': page_text})
    return text_pages


def get_raw_tables(file_path):
    """Extract raw tables from PDF for manual column mapping."""
    all_rows = []
    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            tables = page.extract_tables()
            for table in tables:
                if table:
                    for row in table:
                        if row and any(cell for cell in row if cell):
                            all_rows.append([str(c).strip() if c else '' for c in row])
    return all_rows
