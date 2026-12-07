"""Delivery Dashboard data layer — ported from the standalone FastAPI app.

Two external databases (separate server from niveshaay_dash):
  - engine1 (DELIVERY_DB_NAME): schema `data_delivery` — daily NSE/BSE bhavcopy
    + delivery volumes (`data_nse`, `data_bse`), the stock master
    (`list_stocks`), and the delivery-rank materialized views.
  - engine2 (DELIVERY_DB_NAME2): the result-movement tables, browsed
    schema-by-schema by the DB explorer.
"""
from __future__ import annotations

import logging
from datetime import datetime

import numpy as np
import pandas as pd
import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from sqlalchemy import create_engine

import config

logger = logging.getLogger(__name__)

engine1 = create_engine(config.DELIVERY_DATABASE_URI, pool_pre_ping=True, pool_size=5)
engine2 = create_engine(config.DELIVERY_DATABASE_URI2, pool_pre_ping=True, pool_size=3)

DB_CONFIG = {
    "host": config.DELIVERY_DB_HOST,
    "user": config.DELIVERY_DB_USER,
    "password": config.DELIVERY_DB_PASS,
    "dbname": config.DELIVERY_DB_NAME,
    "port": int(config.DELIVERY_DB_PORT or 5432),
}
DB_CONFIG2 = {**DB_CONFIG, "dbname": config.DELIVERY_DB_NAME2}


def get_db_connection():
    return psycopg2.connect(**DB_CONFIG)


def get_db_connection2():
    return psycopg2.connect(**DB_CONFIG2)


# Master configuration for NSE vs BSE vs COMBINED (materialized views)
MARKET_CONFIG = {
    'NSE': {
        'table': 'data_delivery.mv_symbol_delivery_ranks_nse',
        'id_col': 'id_col',
        'display_col': 'display_col',
        'weekly_display': 't.display_col',
        'weekly_join': 't.id_col = ws.id_col',
    },
    'BSE': {
        'table': 'data_delivery.mv_symbol_delivery_ranks_bse',
        'id_col': 'id_col',
        'display_col': 'display_col',
        'weekly_display': 't.display_col',
        'weekly_join': 't.id_col = ws.id_col',
    },
    # NSE + BSE delivery summed per symbol/day, OHLC from NSE
    'COMBINED': {
        'table': 'data_delivery.mv_symbol_delivery_ranks_combined',
        'id_col': 'id_col',
        'display_col': 'display_col',
        'weekly_display': 't.display_col',
        'weekly_join': 't.id_col = ws.id_col',
    },
}


def _resolve_date(cursor, table, date_input):
    """Resolves '0'/empty to the max date, else returns the requested date."""
    if date_input and date_input not in ('0', 0):
        return date_input
    cursor.execute(f'SELECT MAX(t_date) FROM {table}')
    result = cursor.fetchone()
    if result:
        if isinstance(result, dict):
            return list(result.values())[0]
        return result[0]
    return None


# ── Stock list + per-stock data ─────────────────────────────────────────────

def list_stocks() -> list[dict]:
    """All available stocks with exchange suffix (SYMBOL-NSE / -BSE / -Both)."""
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT CONCAT(symbol, '-NSE') AS symbol_with_exchange
                FROM data_delivery.list_stocks WHERE "NSE" = 1
                UNION ALL
                SELECT CONCAT(symbol, '-BSE') AS symbol_with_exchange
                FROM data_delivery.list_stocks WHERE "BSE" = 1
                UNION ALL
                SELECT CONCAT(symbol, '-Both') AS symbol_with_exchange
                FROM data_delivery.list_stocks WHERE "NSE" = 1 AND "BSE" = 1
                ORDER BY symbol_with_exchange ASC
            """)
            return [{"symbol": row["symbol_with_exchange"]} for row in cursor.fetchall()]
    finally:
        conn.close()


def stock_data(stock: str, start_date: str, end_date: str,
               aggregation: str = 'Day') -> list[dict]:
    """Historical (or week/month-aggregated) OHLC + delivery data for one stock.

    `stock` is 'SYMBOL-NSE' / 'SYMBOL-BSE' / 'SYMBOL-Both'.
    """
    # rsplit: symbols themselves can contain hyphens (BOSCH-HCIL, *-RE) —
    # only the LAST '-' separates the exchange suffix.
    parts = stock.rsplit('-', 1)
    if len(parts) != 2 or not parts[0] or parts[1].upper() not in ('NSE', 'BSE', 'BOTH'):
        raise ValueError("Invalid format. Use 'SYMBOL-EXCHANGE' (e.g., RELIANCE-NSE)")
    for d in (start_date, end_date):
        datetime.strptime(d, '%Y-%m-%d')  # raises ValueError on bad input
    stock_symbol, exchange = parts[0], parts[1].upper()

    conn = get_db_connection()
    try:
        params = (stock_symbol, start_date, end_date)
        if exchange == 'NSE':
            query = """SELECT t_date, open, high, low, close, volume, delivery_vol
                       FROM data_delivery.data_nse
                       WHERE symbol = %s AND t_date BETWEEN %s AND %s ORDER BY t_date ASC"""
        elif exchange == 'BSE':
            query = """SELECT t_date, open, high, low, close, volume, delivery_vol
                       FROM data_delivery.data_bse
                       WHERE symbol = %s AND t_date BETWEEN %s AND %s ORDER BY t_date ASC"""
        else:  # BOTH — full outer join, volumes summed
            query = """
                SELECT COALESCE(n.t_date, b.t_date) AS t_date,
                       COALESCE(n.open, b.open) AS open,
                       COALESCE(n.high, b.high) AS high,
                       COALESCE(n.low, b.low) AS low,
                       COALESCE(n.close, b.close) AS close,
                       (COALESCE(n.volume, 0) + COALESCE(b.volume, 0)) AS volume,
                       (COALESCE(n.delivery_vol, 0) + COALESCE(b.delivery_vol, 0)) AS delivery_vol
                FROM data_delivery.data_nse n
                FULL OUTER JOIN data_delivery.data_bse b
                       ON n.symbol = b.symbol AND n.t_date = b.t_date
                WHERE COALESCE(n.symbol, b.symbol) = %s
                  AND COALESCE(n.t_date, b.t_date) BETWEEN %s AND %s
                ORDER BY t_date ASC
            """

        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(query, params)
            raw_data = cursor.fetchall()
        if not raw_data:
            return []

        df = pd.DataFrame(raw_data)
        numeric_cols = ['open', 'high', 'low', 'close', 'volume', 'delivery_vol']
        for col in numeric_cols:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0)
        df['t_date'] = pd.to_datetime(df['t_date'])

        if aggregation != 'Day':
            freq_map = {'Week': 'W', 'Month': 'M'}
            if aggregation in freq_map:
                df['Period'] = df['t_date'].dt.to_period(freq_map[aggregation]).dt.start_time
                df = df.groupby('Period').agg({
                    'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last',
                    'volume': 'sum', 'delivery_vol': 'sum',
                }).reset_index().rename(columns={'Period': 't_date'})

        mean_dlv = df['delivery_vol'].mean()
        mean_dlv = 1 if mean_dlv == 0 else mean_dlv
        df['adt'] = (df['delivery_vol'] / mean_dlv).round(2)
        df['delivery_percent'] = np.where(
            df['volume'] > 0, (df['delivery_vol'] / df['volume']) * 100, 0
        ).round(2)
        df['per_change'] = df['close'].pct_change().fillna(0).mul(100).round(2)

        df = df.rename(columns={'t_date': 'date', 'delivery_vol': 'delivery_volume'})
        df['date'] = df['date'].dt.strftime('%Y-%m-%d')
        df = df.replace({np.nan: None, np.inf: 0, -np.inf: 0})
        return df.to_dict(orient='records')
    finally:
        conn.close()


# ── ATH analysis (daily rank + weekly) ──────────────────────────────────────

def daily_ath(source: str, target_date=0) -> list[dict] | None:
    """Daily High Delivery stocks (delivery_rank <= 13) for a date ('0'=latest)."""
    if source not in MARKET_CONFIG:
        return None
    cfg = MARKET_CONFIG[source]
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            actual_date = _resolve_date(cursor, cfg['table'], target_date)
    finally:
        conn.close()

    if isinstance(actual_date, (datetime, pd.Timestamp)):
        actual_date = actual_date.strftime('%Y-%m-%d')
    if not actual_date:
        return []

    query = f"""
        SELECT display_col AS "Symbol",
               t_date AS "Date",
               delivery_vol AS "DLV_QTY",
               close AS "Close",
               delivery_rank
        FROM {cfg['table']}
        WHERE t_date = %(date_param)s AND delivery_rank <= 13
        ORDER BY delivery_rank ASC, delivery_vol DESC
    """
    df = pd.read_sql(query, engine1, params={"date_param": actual_date})
    if df.empty:
        return []
    df['Date'] = pd.to_datetime(df['Date']).dt.strftime('%Y-%m-%d')
    df['DLV_QTY'] = df['DLV_QTY'].astype(int)
    df['Close'] = df['Close'].astype(float).round(2)
    df = df.replace({np.nan: None})
    return df.to_dict(orient='records')


def weekly_ath(source: str) -> list[dict]:
    """Stocks whose current-week delivery beats every previous week."""
    if source not in MARKET_CONFIG:
        return []
    cfg = MARKET_CONFIG[source]
    query = f"""
    WITH weekly_stats AS (
        SELECT {cfg['id_col']},
               DATE_TRUNC('week', t_date)::date as week_start,
               SUM(delivery_vol) as total_week_dlv,
               MAX(t_date) as last_trading_date
        FROM {cfg['table']}
        WHERE {cfg['id_col']} IS NOT NULL
        GROUP BY {cfg['id_col']}, DATE_TRUNC('week', t_date)
    ),
    latest_week_ref AS (
        SELECT MAX(week_start) as current_week FROM weekly_stats
    ),
    hist_max AS (
        SELECT {cfg['id_col']},
               MAX(total_week_dlv) as max_prev_week_dlv
        FROM weekly_stats
        WHERE week_start < (SELECT current_week FROM latest_week_ref)
        GROUP BY {cfg['id_col']}
    )
    SELECT {cfg['weekly_display']} as "Symbol",
           ws.week_start as "Date",
           ws.total_week_dlv as "DLV_QTY",
           t.close as "Close"
    FROM weekly_stats ws
    JOIN hist_max hm ON ws.{cfg['id_col']} = hm.{cfg['id_col']}
    JOIN latest_week_ref lw ON ws.week_start = lw.current_week
    JOIN {cfg['table']} t ON {cfg['weekly_join']} AND t.t_date = ws.last_trading_date
    WHERE ws.total_week_dlv > hm.max_prev_week_dlv
    ORDER BY ws.total_week_dlv DESC
    """
    df = pd.read_sql(query, engine1)
    if df.empty:
        return []
    df['DLV_QTY'] = df['DLV_QTY'].astype(int)
    df['Close'] = df['Close'].astype(float).round(2)
    df['Date'] = pd.to_datetime(df['Date']).dt.strftime('%a, %d %b %Y')
    df = df.replace({np.nan: None})
    return df.to_dict(orient='records')


# ── Result movement (DB2) ───────────────────────────────────────────────────

def db_explorer() -> dict:
    """Schemas → tables of the result-movement database."""
    conn = get_db_connection2()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("""
                SELECT table_schema as "schema", table_name as "table"
                FROM information_schema.tables
                WHERE table_schema NOT IN ('information_schema', 'pg_catalog')
                  AND table_type = 'BASE TABLE'
                ORDER BY table_schema, table_name
            """)
            rows = cursor.fetchall()
        explorer_data: dict = {}
        for row in rows:
            explorer_data.setdefault(row['schema'], []).append(row['table'])
        return explorer_data
    finally:
        conn.close()


def result_movement(schema: str, table: str) -> dict:
    """Result-date prices from DB2 merged with the latest close from DB1."""
    is_nse = 'nse' in table.lower()
    source_table_name = 'data_nse' if is_nse else 'data_bse'

    conn1 = get_db_connection()
    conn2 = get_db_connection2()
    try:
        # Step 1: latest close per symbol from the delivery DB
        with conn1.cursor(cursor_factory=RealDictCursor) as cursor1:
            query_date = sql.SQL("SELECT MAX(t_date) as max_date FROM {}.{}").format(
                sql.Identifier('data_delivery'), sql.Identifier(source_table_name))
            cursor1.execute(query_date)
            date_res = cursor1.fetchone()
            latest_date_raw = date_res['max_date'] if date_res else None
            if not latest_date_raw:
                raise LookupError("No price data found in the delivery database")

            query_prices = sql.SQL(
                "SELECT symbol, close as cmp FROM {}.{} WHERE t_date = %s").format(
                sql.Identifier('data_delivery'), sql.Identifier(source_table_name))
            cursor1.execute(query_prices, (latest_date_raw,))
            df_prices = pd.DataFrame(cursor1.fetchall())

        # Step 2: result rows from the result-movement DB
        with conn2.cursor(cursor_factory=RealDictCursor) as cursor2:
            if is_nse:
                col_selector = sql.Identifier('symbol')
            else:
                # BSE 'scrip' is Integer — cast to TEXT before coalescing
                col_selector = sql.SQL("COALESCE(symbol, CAST(scrip AS TEXT))")
            query_results = sql.SQL(
                "SELECT {} as symbol, date, br_price as brd FROM {}.{}").format(
                col_selector, sql.Identifier(schema), sql.Identifier(table))
            cursor2.execute(query_results)
            df_results = pd.DataFrame(cursor2.fetchall())

        if df_results.empty:
            return {"success": True, "data": [],
                    "message": "No data in selected result table"}

        df_results.columns = [x.lower() for x in df_results.columns]
        if not df_prices.empty:
            df_prices.columns = [x.lower() for x in df_prices.columns]
        if 'date' in df_results.columns:
            df_results['date'] = pd.to_datetime(df_results['date']).dt.strftime('%Y-%m-%d')

        data = []
        if 'symbol' in df_results.columns and 'symbol' in df_prices.columns:
            merged_df = pd.merge(df_results, df_prices, on='symbol', how='inner')
            if not merged_df.empty:
                merged_df['cmp'] = pd.to_numeric(merged_df['cmp'], errors='coerce')
                merged_df['brd'] = pd.to_numeric(merged_df['brd'], errors='coerce')
                merged_df['per_ch'] = ((merged_df['cmp'] - merged_df['brd'])
                                       / merged_df['brd'] * 100).round(2)
                merged_df = merged_df.replace({np.nan: None, np.inf: 0, -np.inf: 0})
                final_df = merged_df.rename(columns={
                    'symbol': 'Symbol', 'date': 'Date', 'brd': 'BRD',
                    'cmp': 'CMP', 'per_ch': 'PerCh'})
                data = final_df[['Symbol', 'Date', 'BRD', 'CMP', 'PerCh']].to_dict(orient='records')

        return {
            "success": True,
            "latest_date": str(latest_date_raw),
            "title": f"{'NSE' if is_nse else 'BSE'} Result Movement: {table}",
            "data": data,
        }
    finally:
        conn1.close()
        conn2.close()


# ── Admin: stock master ─────────────────────────────────────────────────────

def admin_list_stocks() -> list[dict]:
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute('SELECT * FROM data_delivery.list_stocks ORDER BY symbol ASC')
            return list(cursor.fetchall())
    finally:
        conn.close()


def admin_add_stock(symbol: str, scrip: int | None, nse: int, bse: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 FROM data_delivery.list_stocks WHERE symbol = %s",
                           (symbol,))
            if cursor.fetchone():
                raise ValueError("Symbol already exists")
            cursor.execute(
                'INSERT INTO data_delivery.list_stocks (scrip, symbol, "NSE", "BSE") '
                'VALUES (%s, %s, %s, %s)',
                (scrip, symbol, nse, bse))
            conn.commit()
    finally:
        conn.close()


def admin_update_stock(symbol: str, scrip: int | None, nse: int, bse: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                'UPDATE data_delivery.list_stocks SET scrip = %s, "NSE" = %s, "BSE" = %s '
                'WHERE symbol = %s',
                (scrip, nse, bse, symbol))
            conn.commit()
    finally:
        conn.close()
