import pandas as pd
import requests
import psycopg2
from psycopg2.extras import execute_batch
from datetime import date, timedelta, datetime
import io
import time

from modules.delivery.service import DB_CONFIG as db_config

# --- NSE Session Management ---
session = requests.Session()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Referer": "https://www.nseindia.com/all-reports"
}

def establish_nse_session():
    """Warms up the session by visiting NSE pages to get cookies."""
    session.headers.update(HEADERS)
    
    # Try multiple endpoints to establish cookies
    warmup_urls = [
        "https://www.nseindia.com",
        "https://www.nseindia.com/all-reports",
        "https://nsearchives.nseindia.com",
    ]
    
    for url in warmup_urls:
        try:
            r = session.get(url, timeout=15)
            print(f"  🔗 Session warmup {url}: status={r.status_code}")
            if r.status_code == 200:
                time.sleep(1)
                return  # Got a working session
        except Exception as e:
            print(f"  ⚠️ Session warmup failed for {url}: {e}")
    
    print("  ⚠️ Warning: Could not fully initialize NSE session — proceeding anyway")

def fetch_with_retry(url, max_retries=3, timeout=20):
    """Fetches a URL with retry and exponential backoff."""
    for attempt in range(1, max_retries + 1):
        try:
            r = session.get(url, timeout=timeout)
            if r.status_code == 200:
                return r
            elif r.status_code in (429, 503):
                # Rate-limited or server busy — wait and retry
                wait = 2 ** attempt
                print(f"⏳ Got {r.status_code}, retrying in {wait}s (attempt {attempt}/{max_retries})...", end=" ", flush=True)
                time.sleep(wait)
            else:
                # 404, 403, etc. — no point retrying
                return r
        except requests.exceptions.Timeout:
            if attempt < max_retries:
                print(f"⏳ Timeout, retrying (attempt {attempt}/{max_retries})...", end=" ", flush=True)
                time.sleep(2)
            else:
                raise
        except Exception:
            raise
    return r  # Return last response after all retries

def sql_upd(df):
    """Inserts processed DataFrame into PostgreSQL."""
    conn = None
    try:
        conn = psycopg2.connect(**db_config)
        cursor = conn.cursor()
        
        df = df.rename(columns={
            'DATE1': 'Date', 'OPEN_PRICE': 'Open', 'HIGH_PRICE': 'High',
            'LOW_PRICE': 'Low', 'CLOSE_PRICE': 'Close', 'TTL_TRD_QNTY': 'Volume',
            'DELIV_QTY': 'DLV_QTY'
        })
        
        df['Date'] = pd.to_datetime(df['Date'], errors='coerce').dt.date
        for col in ['Open', 'High', 'Low', 'Close', 'Volume', 'DLV_QTY']:
            df[col] = pd.to_numeric(df[col], errors='coerce').round(2)

        df = df.fillna(0)

        # NSE reports no delivery for some series (SME/T2T) — treat the full
        # traded volume as delivered so those stocks aren't stored with 0.
        zero_dlv = df['DLV_QTY'] <= 0
        if zero_dlv.any():
            df.loc[zero_dlv, 'DLV_QTY'] = df.loc[zero_dlv, 'Volume']
            print(f"    ℹ️ {int(zero_dlv.sum())} rows had delivery 0 — stored volume as delivery")

        query = """
        INSERT INTO data_delivery.data_nse (t_date, symbol, open, high, low, close, volume, delivery_vol)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
        """
        
        data_to_insert = [
            (row['Date'], row['SYMBOL'], row['Open'], row['High'], row['Low'],
             row['Close'], row['Volume'], row['DLV_QTY'])
            for _, row in df.iterrows()
        ]
        
        execute_batch(cursor, query, data_to_insert)
        conn.commit()
        print(f"    ✅ Successfully inserted {len(data_to_insert)} rows")
    except Exception as e:
        print(f"❌ PostgreSQL Error: {e}")
        if conn: conn.rollback()
    finally:
        if conn: conn.close()

def process_nse_data(content, is_zip=True):
    """Processes raw bytes into a cleaned DataFrame."""
    try:
        if is_zip:
            df = pd.read_csv(io.BytesIO(content), compression='zip')
        else:
            df = pd.read_csv(io.BytesIO(content))
            
        df.columns = df.columns.str.strip().str.upper()
        df['SYMBOL'] = df['SYMBOL'].str.strip().str.upper()

        # Normalize column names: ZIP bhav copies use different names than the fallback CSV
        # ZIP uses:      OPEN, HIGH, LOW, CLOSE, TIMESTAMP, TOTTRDQTY (no DELIV_QTY)
        # Fallback uses:  OPEN_PRICE, HIGH_PRICE, LOW_PRICE, CLOSE_PRICE, DATE1, TTL_TRD_QNTY, DELIV_QTY
        header_map = {
            'TIMESTAMP': 'DATE1', 'TOTTRDQTY': 'TTL_TRD_QNTY',
            'OPEN': 'OPEN_PRICE', 'HIGH': 'HIGH_PRICE', 
            'LOW': 'LOW_PRICE', 'CLOSE': 'CLOSE_PRICE'
        }
        df = df.rename(columns=header_map)
        
        if 'DELIV_QTY' not in df.columns:
            df['DELIV_QTY'] = 0 

        # Clean DELIV_QTY: NSE uses " -" for missing delivery data
        df['DELIV_QTY'] = df['DELIV_QTY'].replace(
            to_replace=[' -', '-', '', ' '], value=0
        )
        df['DELIV_QTY'] = pd.to_numeric(df['DELIV_QTY'], errors='coerce').fillna(0)

        valid_series = ['EQ', 'BE', 'SM', 'ST', 'SME', 'BZ']
        df = df[df['SERIES'].str.strip().str.upper().isin(valid_series)]
        
        df = df.dropna(subset=['SYMBOL', 'DATE1'])
        if not df.empty:
            sql_upd(df)
        else:
            print("    ⚠️ DataFrame empty after filtering — no rows to insert")
            
    except Exception as e:
        print(f"❌ Processing Error: {e}")

def refresh_nse_view():
    """Refreshes the NSE and combined (NSE+BSE) materialized views."""
    conn = None
    try:
        conn = psycopg2.connect(**db_config)
        cursor = conn.cursor()
        cursor.execute("REFRESH MATERIALIZED VIEW data_delivery.mv_symbol_delivery_ranks_nse;")
        conn.commit()
        print("✅ NSE materialized view refreshed.")
        cursor.execute("REFRESH MATERIALIZED VIEW data_delivery.mv_symbol_delivery_ranks_combined;")
        conn.commit()
        print("✅ Combined materialized view refreshed.")
    except Exception as e:
        print(f"❌ Error refreshing view: {e}")
    finally:
        if conn: conn.close()

def nse_up(start_date, end_date):
    """Main loop to fetch and process NSE data."""
    if isinstance(start_date, datetime): start_date = start_date.date()
    if isinstance(end_date, datetime): end_date = end_date.date()
    
    print(f"🚀 --- STARTING NSE UPDATE: {start_date} to {end_date} ---")
    establish_nse_session()

    days_fetched = 0
    days_failed = 0

    current_date = start_date + timedelta(days=1)
    while current_date <= end_date:
        if current_date.weekday() < 5:
            print(f"🔍 Checking NSE: {current_date}...", end=" ", flush=True)
            
            date_str = current_date.strftime("%d%m%Y")
            day = current_date.strftime("%d")
            month = current_date.strftime("%b").upper()
            year = current_date.strftime("%Y")

            # --- URL Priority: Try the WORKING fallback CSV first ---
            # (NSE decommissioned the old archives.nseindia.com ZIP endpoint)
            url_primary = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{date_str}.csv"
            url_zip_legacy = f"https://archives.nseindia.com/content/historical/EQUITIES/{year}/{month}/cm{day}{month}{year}bhav.csv.zip"

            fetched = False
            try:
                # Attempt 1: Flat CSV from nsearchives (currently the only working source)
                r = fetch_with_retry(url_primary, max_retries=2, timeout=20)
                if r.status_code == 200:
                    content_type = r.headers.get("Content-Type", "")
                    if "csv" in content_type or "text" in content_type:
                        print("✅ Found (CSV). Processing...")
                        process_nse_data(r.content, is_zip=False)
                        fetched = True
                    else:
                        print(f"⚠️ Got 200 but unexpected Content-Type: {content_type}")
                else:
                    print(f"📡 CSV status: {r.status_code}", end=" ", flush=True)

                # Attempt 2: Legacy ZIP from archives (fallback, may come back online)
                if not fetched:
                    r2 = fetch_with_retry(url_zip_legacy, max_retries=1, timeout=15)
                    if r2.status_code == 200:
                        print("✅ Found (Legacy ZIP). Processing...")
                        process_nse_data(r2.content, is_zip=True)
                        fetched = True
                    else:
                        print(f"❌ Not Available (CSV: {r.status_code}, ZIP: {r2.status_code})")

                if fetched:
                    days_fetched += 1
                else:
                    days_failed += 1

            except Exception as e:
                print(f"⚠️ Error: {e}")
                days_failed += 1
            
            time.sleep(1)
        else:
            print(f"☕ Skipping Weekend: {current_date}")
            
        current_date += timedelta(days=1)

    print(f"\n📊 Summary: {days_fetched} days fetched, {days_failed} days failed")
    print("🔄 Refreshing NSE Materialized View...")
    refresh_nse_view()
    print("--- 🚀 NSE SCRIPT FINISHED 🚀 ---")


def test_nse_connectivity():
    """Diagnostic function: tests all NSE URLs and returns status report.
    Used by the admin diagnostic endpoint.
    """
    results = {}
    test_session = requests.Session()
    test_session.headers.update(HEADERS)

    # Test 1: NSE Homepage (session/cookie check)
    try:
        r = test_session.get("https://www.nseindia.com", timeout=10)
        results["nse_homepage"] = {"status": r.status_code, "ok": r.status_code == 200}
    except Exception as e:
        results["nse_homepage"] = {"status": "error", "ok": False, "error": str(e)}

    # Test 2: Recent date — primary CSV
    test_date = date.today() - timedelta(days=1)
    # Find last weekday
    while test_date.weekday() >= 5:
        test_date -= timedelta(days=1)
    
    date_str = test_date.strftime("%d%m%Y")
    csv_url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{date_str}.csv"
    try:
        r = test_session.get(csv_url, timeout=15)
        results["nsearchives_csv"] = {
            "url": csv_url,
            "status": r.status_code,
            "ok": r.status_code == 200,
            "content_type": r.headers.get("Content-Type", "N/A"),
            "size_bytes": len(r.content) if r.status_code == 200 else 0
        }
    except Exception as e:
        results["nsearchives_csv"] = {"url": csv_url, "status": "error", "ok": False, "error": str(e)}

    # Test 3: Legacy ZIP
    day = test_date.strftime("%d")
    month = test_date.strftime("%b").upper()
    year = test_date.strftime("%Y")
    zip_url = f"https://archives.nseindia.com/content/historical/EQUITIES/{year}/{month}/cm{day}{month}{year}bhav.csv.zip"
    try:
        r = test_session.get(zip_url, timeout=15)
        results["archives_zip"] = {
            "url": zip_url,
            "status": r.status_code,
            "ok": r.status_code == 200
        }
    except Exception as e:
        results["archives_zip"] = {"url": zip_url, "status": "error", "ok": False, "error": str(e)}

    # Overall assessment
    csv_ok = results.get("nsearchives_csv", {}).get("ok", False)
    zip_ok = results.get("archives_zip", {}).get("ok", False)
    
    if csv_ok:
        results["diagnosis"] = "✅ NSE data source is reachable. CSV endpoint working."
    elif zip_ok:
        results["diagnosis"] = "⚠️ Only legacy ZIP endpoint works. CSV endpoint blocked — possible geo-restriction."
    else:
        results["diagnosis"] = "❌ ALL NSE endpoints blocked. Likely geo-restriction or IP ban. Consider hosting in India (AWS ap-south-1)."

    return results