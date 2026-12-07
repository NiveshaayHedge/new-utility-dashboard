"""Sector module models.

Company master data (name, codes, industry, price...) comes from the bundled
CSV at modules/sector/data/companies.csv. Everything users organise lives in
the `sector` schema:

  company_sectors       which sector(s) a company belongs to — MANY-TO-MANY.
                        Seeded once from the CSV's Industry Group (see
                        service.ensure_seeded), then fully user-managed.
  custom_sectors        user-created sectors (on top of the CSV groups)
  sub_sectors           one row per (sector, sub-sector name)
  sub_sector_companies  which sub-sector(s) a company is in — a company can
                        be in many sub-sectors (UNIQUE(sub_sector_id, isin))
  company_notes         one free-text comment/view per company, shared by
                        all users (last editor + time recorded)
"""
from datetime import datetime

from sqlalchemy import (
    Column, Integer, Text, DateTime, ForeignKey, UniqueConstraint,
)

from database import Base, engine


class CompanySector(Base):
    """A company (ISIN) belongs to a sector. Many rows per company allowed."""
    __tablename__ = 'company_sectors'
    __table_args__ = (
        UniqueConstraint('isin', 'sector_name',
                         name='sector_company_sectors_isin_sector_key'),
        {'schema': 'sector'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    isin = Column(Text, nullable=False)
    sector_name = Column(Text, nullable=False)
    company_name = Column(Text)  # denormalised for readability in the DB
    added_by = Column(Text)      # user email ('csv' for the seeded default)
    created_at = Column(DateTime, default=datetime.utcnow)


class CustomSector(Base):
    """A user-created sector (extends the CSV's Industry Group list)."""
    __tablename__ = 'custom_sectors'
    __table_args__ = (
        UniqueConstraint('name', name='sector_custom_sectors_name_key'),
        {'schema': 'sector'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(Text, nullable=False)
    created_by = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


class SubSector(Base):
    """A user-created sub-sector within one sector."""
    __tablename__ = 'sub_sectors'
    __table_args__ = (
        UniqueConstraint('sector_name', 'name',
                         name='sector_sub_sectors_sector_name_key'),
        {'schema': 'sector'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    sector_name = Column(Text, nullable=False)
    name = Column(Text, nullable=False)
    created_by = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


class SubSectorCompany(Base):
    """A company (ISIN) is in a sub-sector. Many sub-sectors per company."""
    __tablename__ = 'sub_sector_companies'
    __table_args__ = (
        UniqueConstraint('sub_sector_id', 'isin',
                         name='ux_sub_sector_companies_sub_isin'),
        {'schema': 'sector'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    sub_sector_id = Column(
        Integer,
        ForeignKey('sector.sub_sectors.id', ondelete='CASCADE'),
        nullable=False,
    )
    sector_name = Column(Text, nullable=False)  # the sub-sector's sector
    isin = Column(Text, nullable=False)
    company_name = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)


class CompanyNote(Base):
    """One shared free-text note (view / comment) per company."""
    __tablename__ = 'company_notes'
    __table_args__ = (
        UniqueConstraint('isin', name='sector_company_notes_isin_key'),
        {'schema': 'sector'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    isin = Column(Text, nullable=False)
    company_name = Column(Text)
    note = Column(Text, nullable=False)
    updated_by = Column(Text)
    updated_at = Column(DateTime, default=datetime.utcnow,
                        onupdate=datetime.utcnow)


def ensure_tables():
    """Idempotently create the `sector` schema + tables and apply the
    one-sub-sector -> many-sub-sectors constraint change on older deployments.

    Tables are canonically declared in migrate_db.py too; this lets the
    feature stand up at app startup without re-running the full migration.
    """
    from sqlalchemy import text
    with engine.connect() as conn:
        conn.execute(text('CREATE SCHEMA IF NOT EXISTS sector'))
        conn.commit()
    Base.metadata.create_all(
        engine,
        tables=[CompanySector.__table__, CustomSector.__table__,
                SubSector.__table__, SubSectorCompany.__table__,
                CompanyNote.__table__],
    )
    with engine.connect() as conn:
        # Older deployments enforced ONE sub-sector per company per sector.
        conn.execute(text(
            'ALTER TABLE sector.sub_sector_companies '
            'DROP CONSTRAINT IF EXISTS sector_sub_sector_companies_sector_isin_key'))
        conn.execute(text(
            'CREATE UNIQUE INDEX IF NOT EXISTS ux_sub_sector_companies_sub_isin '
            'ON sector.sub_sector_companies (sub_sector_id, isin)'))
        conn.execute(text(
            'CREATE INDEX IF NOT EXISTS ix_company_sectors_sector '
            'ON sector.company_sectors (sector_name)'))
        conn.commit()


def ensure_columns():
    """Add the sector access flag to universal.users
    (mirrors delivery/concall ensure_columns; migrate_db.py has it too)."""
    from sqlalchemy import text
    with engine.connect() as conn:
        conn.execute(text(
            "ALTER TABLE universal.users "
            "ADD COLUMN IF NOT EXISTS access_sector BOOLEAN DEFAULT TRUE"))
        conn.commit()
