from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
import config

engine = create_engine(config.SQLALCHEMY_DATABASE_URI, pool_pre_ping=True, pool_size=5)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()


def get_session():
    return SessionLocal()


def init_db():
    """Verify schemas exist; never create the application tables here.
    The `niveshaay_dash` DB and tables are owned by `migrate_db.py`.
    """
    from sqlalchemy import text
    with engine.connect() as conn:
        for schema in ('universal', 'shareholder', 'ipo', 'reimbursement'):
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))
        conn.commit()
