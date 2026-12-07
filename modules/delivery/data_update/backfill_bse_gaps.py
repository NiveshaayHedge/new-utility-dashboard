"""One-off, duplicate-safe BSE backfill.

Re-fetches BSE bhavcopy + delivery files for a date range and inserts ONLY
(scrip_code, t_date) rows that are not already in data_delivery.data_bse.
Use it to fill gaps left by the old updater (e.g. T/Z-group stocks that were
excluded by the series filter until 2026-08-18 — E2E, ABAN, ...), without
duplicating the rows that were stored at the time.

Usage (from the project root):
    venv/bin/python -m modules.delivery.data_update.backfill_bse_gaps 2026-08-11 2026-08-14
"""
import io
import sys
import zipfile
from datetime import datetime, timedelta

import pandas as pd
import psycopg2
from psycopg2.extras import execute_batch

from modules.delivery.service import DB_CONFIG as db_config
from modules.delivery.data_update.bseUpdate import (
    fetch_with_retry, BSE_TIMEOUT,
)

SERIES = ["A", "B", "X", "XT", "M", "MT", "MS", "T", "Z", "ZP"]


def fetch_day(day):
    """Bhavcopy + delivery merged frame for one date, or None if unavailable."""
    b_url = (f"https://www.bseindia.com/download/BhavCopy/Equity/"
             f"BhavCopy_BSE_CM_0_0_0_{day.strftime('%Y%m%d')}_F_0000.CSV")
    br = fetch_with_retry(b_url, max_retries=3, timeout=BSE_TIMEOUT)
    if br.status_code != 200:
        print(f"  bhavcopy unavailable for {day} (status {br.status_code})")
        return None
    bhav = pd.read_csv(io.BytesIO(br.content))
    bhav = bhav[bhav["SctySrs"].isin(SERIES)].copy()
    bhav.rename(columns={
        'TckrSymb': 'Symbol', 'FinInstrmId': 'SCRIP_CODE', 'OpnPric': 'Open',
        'HghPric': 'High', 'LwPric': 'Low', 'ClsPric': 'Close',
        'TradDt': 'Date', 'TtlTradgVol': 'Volume'}, inplace=True)
    bhav['Date'] = pd.to_datetime(bhav['Date']).dt.date

    g_url = (f"https://www.bseindia.com/BSEDATA/gross/{day.year}/"
             f"SCBSEALL{day.day:02d}{day.month:02d}.zip")
    gr = fetch_with_retry(g_url, max_retries=3, timeout=BSE_TIMEOUT)
    if gr.status_code != 200:
        print(f"  delivery zip unavailable for {day} (status {gr.status_code})")
        return None
    with zipfile.ZipFile(io.BytesIO(gr.content)) as z:
        with z.open(z.namelist()[0]) as f:
            gross = pd.read_csv(f, delimiter='|')
    gross.rename(columns={'SCRIP CODE': 'SCRIP_CODE',
                          'DELIVERY QTY': 'DLV_Qty', 'DATE': 'Date'},
                 inplace=True)
    gross['Date'] = pd.to_datetime(
        gross['Date'].astype(str).str.zfill(8), format='%d%m%Y').dt.date

    df = pd.merge(bhav, gross[['SCRIP_CODE', 'Date', 'DLV_Qty']],
                  on=['SCRIP_CODE', 'Date'], how='left')
    df['DLV_Qty'] = pd.to_numeric(df['DLV_Qty'], errors='coerce').fillna(0)
    df['Volume'] = pd.to_numeric(df['Volume'], errors='coerce').fillna(0)
    # Same rule as the daily updater: zero/missing delivery -> full volume.
    zero = df['DLV_Qty'] <= 0
    df.loc[zero, 'DLV_Qty'] = df.loc[zero, 'Volume']
    return df


def backfill(start, end):
    conn = psycopg2.connect(**db_config)
    try:
        inserted_total = 0
        day = start
        while day <= end:
            if day.weekday() >= 5:
                day += timedelta(days=1)
                continue
            print(f"Backfilling {day}...")
            df = fetch_day(day)
            if df is None or df.empty:
                day += timedelta(days=1)
                continue
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT scrip_code FROM data_delivery.data_bse WHERE t_date = %s",
                    (day,))
                existing = {r[0] for r in cur.fetchall()}
                fresh = df[~df['SCRIP_CODE'].isin(existing)]
                if fresh.empty:
                    print("  nothing missing for this day")
                else:
                    execute_batch(cur, """
                        INSERT INTO data_delivery.data_bse
                            (symbol, t_date, scrip_code, open, high, low,
                             close, volume, delivery_vol)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """, [(r['Symbol'], r['Date'], r['SCRIP_CODE'], r['Open'],
                           r['High'], r['Low'], r['Close'], r['Volume'],
                           r['DLV_Qty']) for _, r in fresh.iterrows()])
                    conn.commit()
                    inserted_total += len(fresh)
                    print(f"  inserted {len(fresh)} missing rows "
                          f"(had {len(existing)}, fetched {len(df)})")
            day += timedelta(days=1)

        print(f"\nTotal inserted: {inserted_total}")
        if inserted_total:
            print("Refreshing materialized views...")
            with conn.cursor() as cur:
                cur.execute("REFRESH MATERIALIZED VIEW data_delivery.mv_symbol_delivery_ranks_bse")
                conn.commit()
                cur.execute("REFRESH MATERIALIZED VIEW data_delivery.mv_symbol_delivery_ranks_combined")
                conn.commit()
            print("Done.")
    finally:
        conn.close()


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit("Usage: python -m modules.delivery.data_update.backfill_bse_gaps "
                 "<start YYYY-MM-DD> <end YYYY-MM-DD>")
    backfill(datetime.strptime(sys.argv[1], '%Y-%m-%d').date(),
             datetime.strptime(sys.argv[2], '%Y-%m-%d').date())
