import pandas as pd
import requests
import psycopg2
from psycopg2.extras import execute_batch
from datetime import datetime, timedelta
import io
import zipfile
import time

from modules.delivery.service import DB_CONFIG as db_config

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.bseindia.com/"
}

# BSE server is slow — needs longer timeout than the old 15s
BSE_TIMEOUT = 45


def fetch_with_retry(url, max_retries=3, timeout=BSE_TIMEOUT):
    """Fetches a URL with retry and exponential backoff."""
    last_error = None
    for attempt in range(1, max_retries + 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            if r.status_code == 200:
                return r
            elif r.status_code in (429, 503):
                wait = 3 * attempt
                print(f"⏳ Got {r.status_code}, retrying in {wait}s ({attempt}/{max_retries})...", end=" ", flush=True)
                time.sleep(wait)
            else:
                return r  # 404, 403 etc — no point retrying
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout) as e:
            last_error = e
            if attempt < max_retries:
                wait = 3 * attempt
                print(f"⏳ Timeout, retrying in {wait}s ({attempt}/{max_retries})...", end=" ", flush=True)
                time.sleep(wait)
            else:
                raise
        except Exception:
            raise
    return r


def sql_upd_bse(df):
    """Inserts processed BSE DataFrame into PostgreSQL."""
    conn = None
    try:
        conn = psycopg2.connect(**db_config)
        cursor = conn.cursor()

        # BSE reports no delivery for some scrips — treat the full traded
        # volume as delivered so those stocks aren't stored with 0.
        df['DLV_Qty'] = pd.to_numeric(df['DLV_Qty'], errors='coerce').fillna(0)
        df['Volume'] = pd.to_numeric(df['Volume'], errors='coerce').fillna(0)
        zero_dlv = df['DLV_Qty'] <= 0
        if zero_dlv.any():
            df.loc[zero_dlv, 'DLV_Qty'] = df.loc[zero_dlv, 'Volume']
            print(f"    ℹ️ {int(zero_dlv.sum())} rows had delivery 0 — stored volume as delivery")

        query = """
            INSERT INTO data_delivery.data_bse (symbol, T_date, scrip_code, open, high, low, close, volume, delivery_vol)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
        """
        data = [
            (row['Symbol'], row['Date'], row['SCRIP_CODE'], row['Open'], row['High'], 
             row['Low'], row['Close'], row['Volume'], row['DLV_Qty']) 
            for _, row in df.iterrows()
        ]
        execute_batch(cursor, query, data)
        conn.commit()
        print(f"    ✅ Successfully inserted {len(df)} rows")
    except Exception as e:
        print(f"❌ PostgreSQL Error: {e}")
        if conn: conn.rollback()
    finally:
        if conn: conn.close()

def bse_up(start_date, end_date):
    """Main loop to fetch and process BSE data."""
    if isinstance(start_date, str): start_date = datetime.strptime(start_date, "%Y-%m-%d").date()
    if isinstance(end_date, str): end_date = datetime.strptime(end_date, "%Y-%m-%d").date()

    print(f"🚀 --- STARTING BSE UPDATE: {start_date} to {end_date} ---")
    
    days_fetched = 0
    days_failed = 0

    curr = start_date + timedelta(days=1)
    
    while curr <= end_date:
        if curr.weekday() < 5:
            print(f"🔍 Checking BSE: {curr}...", end=" ", flush=True)
            try:
                # 1. Fetch Bhavcopy
                b_url = f"https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{curr.strftime('%Y%m%d')}_F_0000.CSV"
                br = fetch_with_retry(b_url, max_retries=3, timeout=BSE_TIMEOUT)
                
                if br.status_code == 200:
                    bhav_df = pd.read_csv(io.BytesIO(br.content))
                    # T (trade-to-trade) and Z/ZP (surveillance) are regular
                    # equities too — stocks get MOVED into these groups (e.g.
                    # E2E -> T on 2026-08-11) and would otherwise silently
                    # drop out of the data from that day on.
                    bhav_df = bhav_df[bhav_df["SctySrs"].isin(
                        ["A", "B", "X", "XT", "M", "MT", "MS", "T", "Z", "ZP"])].copy()
                    bhav_df.rename(columns={
                        'TckrSymb': 'Symbol',
                        'FinInstrmId': 'SCRIP_CODE',
                        'OpnPric': 'Open',
                        'HghPric': 'High',
                        'LwPric': 'Low',
                        'ClsPric': 'Close',
                        'TradDt': 'Date',
                        'TtlTradgVol': 'Volume'
                    }, inplace=True)
                    bhav_df = bhav_df.assign(Date=pd.to_datetime(bhav_df['Date']).dt.date)

                    # 2. Fetch Delivery
                    g_url = f"https://www.bseindia.com/BSEDATA/gross/{curr.year}/SCBSEALL{curr.day:02d}{curr.month:02d}.zip"
                    gr = fetch_with_retry(g_url, max_retries=3, timeout=BSE_TIMEOUT)

                    if gr.status_code == 200:
                        try:
                            with zipfile.ZipFile(io.BytesIO(gr.content)) as z:
                                with z.open(z.namelist()[0]) as f:
                                    gross_df = pd.read_csv(f, delimiter='|')
                            gross_df.rename(columns={
                                'SCRIP CODE': 'SCRIP_CODE',
                                'DELIVERY QTY': 'DLV_Qty',
                                "DAY'S VOLUME": 'GrossVolume',
                                'DATE': 'Date'
                            }, inplace=True)
                            gross_df['Date'] = pd.to_datetime(gross_df['Date'].astype(str).str.zfill(8), format='%d%m%Y').dt.date
                            # LEFT join: scrips absent from the delivery file
                            # (common for T2T where every trade IS delivery)
                            # keep their bhavcopy row; sql_upd_bse then stores
                            # volume as delivery for the missing/zero ones.
                            final_df = pd.merge(bhav_df, gross_df[['SCRIP_CODE', 'Date', 'DLV_Qty']], on=['SCRIP_CODE', 'Date'], how='left')
                            print("✅ Found (Bhav + Delivery). Processing...")
                            if not final_df.empty:
                                sql_upd_bse(final_df)
                                days_fetched += 1
                            else:
                                print("    ⚠️ Merge produced empty result — no matching SCRIP_CODEs")
                                days_failed += 1
                        except zipfile.BadZipFile:
                            print(f"⚠️ Delivery ZIP not a valid zip — skipping {curr}, no data stored.")
                            days_failed += 1
                    else:
                        print(f"⚠️ Delivery ZIP not available (status {gr.status_code}) — skipping {curr}, no data stored.")
                        days_failed += 1
                else:
                    print(f"❌ Bhavcopy Not Available (status: {br.status_code})")
                    days_failed += 1
            except Exception as e:
                print(f"⚠️ Error: {e}")
                days_failed += 1
        else:
            print(f"☕ Skipping Weekend: {curr}")
            
        curr += timedelta(days=1)

    print(f"\n📊 Summary: {days_fetched} days fetched, {days_failed} days failed")
    print("🔄 Refreshing BSE Materialized View...")
    conn = None
    try:
        conn = psycopg2.connect(**db_config)
        with conn.cursor() as cur:
            cur.execute("REFRESH MATERIALIZED VIEW data_delivery.mv_symbol_delivery_ranks_bse;")
            conn.commit()
            print("✅ BSE materialized view refreshed.")
            cur.execute("REFRESH MATERIALIZED VIEW data_delivery.mv_symbol_delivery_ranks_combined;")
            conn.commit()
            print("✅ Combined materialized view refreshed.")
    except Exception as e:
        print(f"❌ Error refreshing view: {e}")
    finally:
        if conn: conn.close()
        
    print("--- 🚀 BSE SCRIPT FINISHED 🚀 ---")