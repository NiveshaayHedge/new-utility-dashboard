"""US Companies — tracking models.

Two tables in the `us_companies` schema:

  companies        one row per unique U.S. company (keyed by ticker symbol)
  user_companies   many-to-many mapping of users <-> companies

A company is stored once; any number of users can track it via a row in
`user_companies`.  This shape lets later automation (events / news / corporate
actions) iterate companies once and fan out to every subscribed user.
"""
from datetime import datetime

from sqlalchemy import (
    Column, Integer, Text, DateTime, ForeignKey, UniqueConstraint,
)

from database import Base, engine


class TrackedCompany(Base):
    """A unique U.S. company tracked by at least one user."""
    __tablename__ = 'companies'
    __table_args__ = (
        UniqueConstraint('symbol', name='us_companies_companies_symbol_key'),
        {'schema': 'us_companies'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(Text, nullable=False)
    name = Column(Text)
    exchange = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


class UserCompany(Base):
    """Maps a user to a company they track. One row per (user, company)."""
    __tablename__ = 'user_companies'
    __table_args__ = (
        UniqueConstraint('user_id', 'company_id',
                         name='us_companies_user_company_key'),
        {'schema': 'us_companies'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('universal.users.id'), nullable=False)
    # Denormalised user identity (mirrors concall.jobs / reimbursement.claims)
    # so automation can read the subscriber list without a join to users.
    user_email = Column(Text, nullable=False)
    user_name = Column(Text)
    company_id = Column(
        Integer,
        ForeignKey('us_companies.companies.id', ondelete='CASCADE'),
        nullable=False,
    )
    # Denormalised copy of the user's WhatsApp number so automation iterating
    # entries can send each report without a second lookup.
    whatsapp_number = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


class UserSetting(Base):
    """Per-user settings for the US-companies module (one row per user).

    Holds the canonical WhatsApp number so it survives even when the user has
    no tracked companies yet, and pre-fills the input on load.
    """
    __tablename__ = 'user_settings'
    __table_args__ = (
        UniqueConstraint('user_id', name='us_companies_user_settings_user_key'),
        {'schema': 'us_companies'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('universal.users.id'), nullable=False)
    whatsapp_number = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


def ensure_tables() -> None:
    """Idempotently create the schema + tables.

    Tables are canonically declared in migrate_db.py too; this lets the
    feature stand up at app startup without re-running the full migration.
    """
    from sqlalchemy import text
    with engine.connect() as conn:
        conn.execute(text('CREATE SCHEMA IF NOT EXISTS us_companies'))
        conn.commit()
    Base.metadata.create_all(
        engine,
        tables=[TrackedCompany.__table__, UserCompany.__table__,
                UserSetting.__table__],
    )
    # create_all won't add columns to a pre-existing table — do it idempotently.
    with engine.connect() as conn:
        conn.execute(text(
            'ALTER TABLE us_companies.user_companies '
            'ADD COLUMN IF NOT EXISTS whatsapp_number TEXT'
        ))
        conn.commit()
