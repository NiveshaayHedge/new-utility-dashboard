"""In-app daily data-update scheduler for the Delivery Dashboard.

Ported from delivery_dash/scheduler.py — there it ran as a separate process;
here it runs as an APScheduler background thread inside the single gunicorn
worker (the same reason concall's job threads work: `--workers 1`).

Schedule: Monday-Friday at 19:00 IST (Asia/Kolkata). Each run checks whether
today's NSE/BSE data is already in the database (e.g. an admin pressed the
manual update button earlier) and fetches only what's missing. The update
functions themselves refresh the three materialized views afterwards.

A Postgres advisory lock guarantees only one updater works at a time, even if
several app instances run or a manual admin update overlaps the schedule.

Disable with DELIVERY_SCHEDULER_ENABLED=false (e.g. for local development
against the production database).
"""
import logging
import os
from datetime import date, timedelta

import psycopg2

from modules.delivery.service import DB_CONFIG

logger = logging.getLogger(__name__)

# Arbitrary constant identifying "the daily update job" across all processes.
# Must match nothing else that takes advisory locks on this database.
ADVISORY_LOCK_KEY = 728394651

_scheduler = None


def run_scheduled_update():
    today = date.today()
    logger.warning(f"[delivery-scheduler] Daily check started for {today}")

    conn = None
    try:
        conn = psycopg2.connect(**DB_CONFIG)
        conn.autocommit = True
        cur = conn.cursor()

        # Guard: only one updater at a time (scheduler vs manual vs another instance)
        cur.execute("SELECT pg_try_advisory_lock(%s);", (ADVISORY_LOCK_KEY,))
        if not cur.fetchone()[0]:
            logger.warning("[delivery-scheduler] An update is already running elsewhere — skipping")
            return

        try:
            from modules.delivery.data_update.maxDate import last_date
            from modules.delivery.data_update.nseUpdate import nse_up
            from modules.delivery.data_update.bseUpdate import bse_up

            nse_last = last_date("NSE")
            start_nse = nse_last if nse_last else (today - timedelta(days=30))
            if start_nse < today:
                logger.warning(f"[delivery-scheduler] NSE data missing ({start_nse} → {today}), updating...")
                nse_up(start_nse, today)
            else:
                logger.warning(f"[delivery-scheduler] NSE already up-to-date ({nse_last})")

            bse_last = last_date("BSE")
            start_bse = bse_last if bse_last else (today - timedelta(days=30))
            if start_bse < today:
                logger.warning(f"[delivery-scheduler] BSE data missing ({start_bse} → {today}), updating...")
                bse_up(start_bse, today)
            else:
                logger.warning(f"[delivery-scheduler] BSE already up-to-date ({bse_last})")

            logger.warning("[delivery-scheduler] Daily check finished")
        finally:
            cur.execute("SELECT pg_advisory_unlock(%s);", (ADVISORY_LOCK_KEY,))
    except Exception as e:
        logger.error(f"[delivery-scheduler] Error during scheduled update: {e}", exc_info=True)
    finally:
        if conn:
            conn.close()


def start_scheduler():
    """Start the background scheduler once per process. Safe to call again."""
    global _scheduler
    if _scheduler is not None:
        return
    if (os.environ.get('DELIVERY_SCHEDULER_ENABLED') or 'true').lower() == 'false':
        logger.warning("[delivery-scheduler] Disabled via DELIVERY_SCHEDULER_ENABLED=false")
        return

    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    sched = BackgroundScheduler(timezone="Asia/Kolkata", daemon=True)
    sched.add_job(
        run_scheduled_update,
        CronTrigger(day_of_week="mon-fri", hour=19, minute=0, timezone="Asia/Kolkata"),
        id="delivery_daily_update",
        max_instances=1,
        coalesce=True,           # missed runs (process was down) collapse into one
        misfire_grace_time=3600  # still run if fired up to 1h late
    )
    sched.start()
    _scheduler = sched
    job = sched.get_job("delivery_daily_update")
    logger.warning(f"[delivery-scheduler] Running — Mon-Fri 19:00 IST. Next run: {job.next_run_time}")
