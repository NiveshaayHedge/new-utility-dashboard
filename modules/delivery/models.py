"""Delivery module owns no tables in niveshaay_dash — its data lives in the
external delivery databases (config.DELIVERY_DB_NAME / _NAME2). This module
only guarantees the users-table access flags exist on older deployments."""


def ensure_columns():
    """Add the delivery access flags to universal.users
    (mirrors reimbursement/concall ensure_columns; migrate_db.py has them too)."""
    from sqlalchemy import text
    from database import engine
    with engine.connect() as conn:
        conn.execute(text(
            "ALTER TABLE universal.users "
            "ADD COLUMN IF NOT EXISTS access_delivery BOOLEAN DEFAULT TRUE"))
        conn.execute(text(
            "ALTER TABLE universal.users "
            "ADD COLUMN IF NOT EXISTS access_delivery_admin BOOLEAN DEFAULT FALSE"))
        conn.commit()
