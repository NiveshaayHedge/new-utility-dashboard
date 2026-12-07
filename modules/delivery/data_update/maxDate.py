from datetime import date
import psycopg2

from modules.delivery.service import DB_CONFIG as db_config

def last_date(exchange: str) -> date | None:
    conn = cursor = None
    try:
        conn = psycopg2.connect(**db_config)
        cursor = conn.cursor()

        table = "nse" if exchange.upper() == "NSE" else "bse"

        cursor.execute(f'SELECT MAX(t_date) FROM data_delivery.data_{table};')
        result = cursor.fetchone()

        return result[0] if result and result[0] else None

    except psycopg2.Error as e:
        print("PostgreSQL error in last_date():", e)
        return None

    finally:
        if cursor: cursor.close()
        if conn:   conn.close()
