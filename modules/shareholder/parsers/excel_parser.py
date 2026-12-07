import pandas as pd
import re
import logging
import os

logger = logging.getLogger(__name__)

NAME_KEYWORDS = ['name', 'shareholder', 'holder', 'share holder', 'shareholders']
# 'shar' also catches truncated headers such as 'total_shar'
SHARES_KEYWORDS = ['shares', 'shar', 'holding', 'no. of shares', 'no of shares', 'quantity', 'qty', 'hol',
                    'total shares']
PERCENT_KEYWORDS = ['%', 'percentage', '% to equity', 'percent', '% of shares', '% to equity']
CATEGORY_KEYWORDS = ['category', 'cat']


def _read_xls_df(file_path, header=0):
    """Try multiple strategies to read an .xls file."""
    errors = []
    # Strategy 1: xlrd (proper .xls binary format)
    try:
        return pd.read_excel(file_path, engine='xlrd', header=header)
    except Exception as e:
        errors.append(f"xlrd: {e}")

    # Strategy 2: openpyxl (sometimes .xls files are actually xlsx)
    try:
        return pd.read_excel(file_path, engine='openpyxl', header=header)
    except Exception as e:
        errors.append(f"openpyxl: {e}")

    # Strategy 3: treat as CSV (some web-exported "xls" files are really HTML/CSV)
    try:
        return pd.read_csv(file_path, header=header, encoding='utf-8', sep=None, engine='python')
    except Exception as e:
        errors.append(f"csv: {e}")

    # Strategy 4: try as CSV with latin-1 encoding
    try:
        return pd.read_csv(file_path, header=header, encoding='latin-1', sep=None, engine='python')
    except Exception as e:
        errors.append(f"csv-latin1: {e}")

    raise ValueError(f"Cannot read .xls file with any strategy: {'; '.join(errors)}")


def parse_excel(file_path):
    """Parse Excel/CSV file and extract shareholder data."""
    ext = os.path.splitext(file_path)[1].lower()

    try:
        if ext == '.csv':
            df = pd.read_csv(file_path)
        elif ext == '.xls':
            df = _read_xls_df(file_path)
        else:
            df = pd.read_excel(file_path, engine='openpyxl')
    except Exception as e:
        logger.error(f"Failed to read file: {e}")
        return [], 0

    results, confidence = _extract_from_dataframe(df)

    # If low confidence, try reading with different header rows
    if confidence < 50:
        for header_row in range(1, 6):
            try:
                if ext == '.csv':
                    df2 = pd.read_csv(file_path, header=header_row)
                elif ext == '.xls':
                    df2 = _read_xls_df(file_path, header=header_row)
                else:
                    df2 = pd.read_excel(file_path, header=header_row, engine='openpyxl')
                r2, c2 = _extract_from_dataframe(df2)
                if c2 > confidence:
                    results = r2
                    confidence = c2
            except Exception:
                continue

    return results, confidence


def _extract_from_dataframe(df):
    """Extract shareholder data from a pandas DataFrame."""
    if df.empty:
        return [], 0

    col_map = _identify_columns(df.columns.tolist())

    if col_map['name'] is None or (col_map['shares'] is None and col_map['percentage'] is None):
        return [], 0

    results = []
    for _, row in df.iterrows():
        name = str(row[col_map['name']]).strip() if pd.notna(row[col_map['name']]) else ''
        if not name or name.lower() in ['nan', 'total', 'grand total', 'totals', '']:
            continue

        # Skip if name is just a number
        if re.match(r'^\d+\.?\d*$', name):
            continue

        shares = 0
        if col_map['shares'] is not None:  # percentage-only sheets have no shares column
            shares = _parse_number(row[col_map['shares']])

        percentage = 0.0
        if col_map['percentage'] is not None:
            try:
                percentage = float(str(row[col_map['percentage']]).replace('%', '').replace(',', '').strip())
            except (ValueError, TypeError):
                percentage = 0.0

        category = ''
        if col_map['category'] is not None:
            category = str(row[col_map['category']]).strip() if pd.notna(row[col_map['category']]) else ''
            if category.lower() == 'nan':
                category = ''

        if shares > 0 or percentage > 0:
            results.append({
                'name': name,
                'shares': shares,
                'percentage': percentage,
                'category': category
            })

    confidence = 0
    if results:
        has_shares = sum(1 for r in results if r['shares'] > 0)
        has_percentage = sum(1 for r in results if r['percentage'] > 0)
        valid_rows = max(has_shares, has_percentage)
        confidence = min(95, int(60 + (valid_rows / max(len(results), 1)) * 35))

    return results, confidence


def _identify_columns(columns):
    """Map DataFrame columns to our expected fields."""
    col_map = {'name': None, 'shares': None, 'percentage': None, 'category': None}

    cols_lower = [(str(c).strip().lower(), c) for c in columns]

    for col_lower, col_original in cols_lower:
        if any(kw in col_lower for kw in NAME_KEYWORDS):
            col_map['name'] = col_original
        elif any(kw in col_lower for kw in PERCENT_KEYWORDS):
            col_map['percentage'] = col_original
        elif any(kw in col_lower for kw in SHARES_KEYWORDS):
            col_map['shares'] = col_original
        elif any(kw in col_lower for kw in CATEGORY_KEYWORDS):
            col_map['category'] = col_original

    # If we found 'holder' in the name column but it's actually HOLDER_FOL, fix it
    if col_map['name'] is not None:
        name_lower = str(col_map['name']).lower()
        if 'fol' in name_lower or 'folio' in name_lower:
            # This is a folio column, not the name column. Look for actual name.
            col_map['name'] = None
            for col_lower, col_original in cols_lower:
                if col_lower in ['holder', 'name'] and 'fol' not in col_lower:
                    col_map['name'] = col_original
                    break

    # Special handling for columns like "HOLDER" which is actually name
    if col_map['name'] is None:
        for col_lower, col_original in cols_lower:
            if col_lower == 'holder':
                col_map['name'] = col_original
                break

    return col_map


def _parse_number(val):
    """Parse a number from various formats."""
    if val is None or pd.isna(val):
        return 0
    val = str(val).strip()
    if not val or val.lower() == 'nan':
        return 0
    val = re.sub(r'[^\d.,-]', '', val)
    val = val.replace(',', '')
    if not val:
        return 0
    try:
        if '.' in val:
            return int(float(val))
        return int(val)
    except (ValueError, OverflowError):
        return 0


def get_raw_dataframe(file_path, max_rows=50):
    """Get raw DataFrame for preview."""
    ext = os.path.splitext(file_path)[1].lower()
    try:
        if ext == '.csv':
            df = pd.read_csv(file_path, nrows=max_rows)
        elif ext == '.xls':
            df = _read_xls_df(file_path)
            df = df.head(max_rows)
        else:
            df = pd.read_excel(file_path, nrows=max_rows, engine='openpyxl')
        return df.fillna('').to_dict('records'), df.columns.tolist()
    except Exception as e:
        logger.error(f"Failed to read raw data: {e}")
        return [], []
