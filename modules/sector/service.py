"""Sector service.

Company master data: modules/sector/data/companies.csv (a screener export),
loaded once into memory (thread-safe). Replace the CSV and restart to refresh
company details / add new companies.

Organisation is user-managed and persisted in the `sector` schema:
  - a company can belong to MANY sectors (company_sectors). On first start
    every company is seeded into its CSV "Industry Group" (blank -> "Others");
    after that users add/remove memberships freely (a company must keep at
    least one sector, so it never disappears from the explorer).
  - users can create new sectors (custom_sectors)
  - sub-sectors belong to a sector; a company can be in MANY sub-sectors of a
    sector it belongs to. Leaving a sector also removes it from that sector's
    sub-sectors.
  - one shared free-text note per company (company_notes).
"""
import csv
import os
import threading
from collections import Counter, defaultdict
from datetime import timedelta

_DATA_FILE = os.path.join(os.path.dirname(__file__), 'data', 'companies.csv')

_lock = threading.Lock()
_universe = None   # flat list of company dicts (market-cap desc)
_by_isin = None    # {isin: company dict}

_PUBLIC_KEYS = ('name', 'nse_code', 'bse_code', 'isin', 'industry',
                'price', 'market_cap', 'pe')


def _num(value):
    """Parse a CSV numeric cell; blank/invalid -> None."""
    value = (value or '').strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _load():
    """Flat company list from the CSV, cached. Each dict carries `csv_sector`
    (the seed sector) which is stripped from API responses."""
    global _universe, _by_isin
    if _universe is not None:
        return _universe
    with _lock:
        if _universe is not None:
            return _universe
        companies = []
        with open(_DATA_FILE, newline='', encoding='utf-8-sig') as f:
            for row in csv.DictReader(f):
                name = (row.get('Name') or '').strip()
                isin = (row.get('ISIN Code') or '').strip()
                if not name or not isin:
                    continue
                companies.append({
                    'name': name,
                    'nse_code': (row.get('NSE Code') or '').strip(),
                    'bse_code': (row.get('BSE Code') or '').strip(),
                    'isin': isin,
                    'industry': (row.get('Industry') or '').strip(),
                    'price': _num(row.get('Current Price')),
                    'market_cap': _num(row.get('Market Capitalization')),
                    'pe': _num(row.get('Price to Earning')),
                    'csv_sector': (row.get('Industry Group') or '').strip()
                                  or 'Others',
                })
        companies.sort(key=lambda c: c['market_cap'] or 0, reverse=True)
        _universe = companies
        _by_isin = {c['isin']: c for c in companies}
    return _universe


def _public(company, **extra):
    d = {k: company[k] for k in _PUBLIC_KEYS}
    d.update(extra)
    return d


def _ist(dt):
    """UTC datetime -> 'YYYY-MM-DD HH:MM' in IST (matches the base.html filter)."""
    return (dt + timedelta(hours=5, minutes=30)).strftime('%Y-%m-%d %H:%M') if dt else None


def _db():
    from database import get_session
    return get_session()


# ── Seeding / migration ─────────────────────────────────────────────────────

def ensure_seeded():
    """Give every CSV company with no sector membership its CSV default.
    Runs at startup; idempotent. Also migrates the old one-sector-per-company
    override table (pre-2026-08-18) into memberships and drops it."""
    from sqlalchemy import text
    from modules.sector.models import CompanySector
    _load()
    db = _db()
    try:
        overrides = {}
        has_old = db.execute(text(
            "SELECT 1 FROM information_schema.tables WHERE table_schema='sector' "
            "AND table_name='company_sector_overrides'")).first()
        if has_old:
            overrides = dict(db.execute(text(
                "SELECT isin, sector_name FROM sector.company_sector_overrides")).all())
        have = {r[0] for r in db.query(CompanySector.isin).distinct().all()}
        new_rows = [CompanySector(isin=c['isin'],
                                  sector_name=overrides.get(c['isin'], c['csv_sector']),
                                  company_name=c['name'], added_by='csv')
                    for c in _universe if c['isin'] not in have]
        if new_rows:
            db.bulk_save_objects(new_rows)
        if has_old:
            db.execute(text("DROP TABLE sector.company_sector_overrides"))
        db.commit()
        return len(new_rows)
    finally:
        db.close()


# ── Lookups ─────────────────────────────────────────────────────────────────

def _membership_map(db):
    """{isin: [sector, ...]} for every membership row."""
    from modules.sector.models import CompanySector
    m = defaultdict(list)
    for isin, sector in db.query(CompanySector.isin, CompanySector.sector_name).all():
        m[isin].append(sector)
    return m


def _sector_name_set(db):
    """Every known sector name: CSV groups + custom + anything with members."""
    from modules.sector.models import CustomSector, CompanySector
    names = {c['csv_sector'] for c in _load()}
    names |= {n for (n,) in db.query(CustomSector.name).all()}
    names |= {n for (n,) in db.query(CompanySector.sector_name).distinct().all()}
    return names


def sector_exists(sector, db=None):
    own = db is None
    db = db or _db()
    try:
        return sector in _sector_name_set(db)
    finally:
        if own:
            db.close()


def list_sectors():
    """[{'name', 'count'}, ...] alphabetical, 'Others' last; zero-count
    sectors (new custom ones, or emptied ones) stay selectable."""
    db = _db()
    try:
        counts = Counter()
        for sectors in _membership_map(db).values():
            counts.update(sectors)
        names = sorted(_sector_name_set(db) | set(counts),
                       key=lambda s: (s == 'Others', s.lower()))
        return [{'name': s, 'count': counts.get(s, 0)} for s in names]
    finally:
        db.close()


def companies_full(sector):
    """Members of `sector` (market-cap desc) with their full organisation:
    `sectors` (all memberships), `sub_sector_ids` (within this sector),
    `note`, `note_by`, `note_at`. None if the sector is unknown."""
    from modules.sector.models import SubSectorCompany, CompanyNote
    _load()
    db = _db()
    try:
        if not sector_exists(sector, db):
            return None
        members = _membership_map(db)
        subs = defaultdict(list)
        for isin, sid in (db.query(SubSectorCompany.isin, SubSectorCompany.sub_sector_id)
                          .filter(SubSectorCompany.sector_name == sector).all()):
            subs[isin].append(sid)
        notes = {n.isin: n for n in db.query(CompanyNote).all()}
        out = []
        for c in _universe:
            mine = members.get(c['isin'], [])
            if sector not in mine:
                continue
            n = notes.get(c['isin'])
            out.append(_public(
                c,
                sectors=sorted(mine, key=str.lower),
                sub_sector_ids=subs.get(c['isin'], []),
                note=n.note if n else '',
                note_by=n.updated_by if n else None,
                note_at=_ist(n.updated_at) if n else None,
            ))
        return out
    finally:
        db.close()


# ── Sectors ─────────────────────────────────────────────────────────────────

def create_sector(name, user_email):
    """Create a custom sector. Returns (sector_dict, error_message)."""
    from modules.sector.models import CustomSector
    name = (name or '').strip()
    if not name:
        return None, 'Sector name is required'
    if len(name) > 80:
        return None, 'Sector name is too long (max 80 chars)'
    db = _db()
    try:
        if name.lower() in {s.lower() for s in _sector_name_set(db)}:
            return None, 'A sector with this name already exists'
        db.add(CustomSector(name=name, created_by=user_email))
        db.commit()
        return {'name': name, 'count': 0}, None
    finally:
        db.close()


def add_company_sector(isin, sector, user_email):
    """Add a company to a sector (keeps its other sectors). Error or None."""
    from modules.sector.models import CompanySector
    _load()
    company = _by_isin.get(isin)
    if company is None:
        return 'Unknown company'
    db = _db()
    try:
        if not sector_exists(sector, db):
            return 'Unknown sector'
        exists = db.query(CompanySector).filter_by(isin=isin, sector_name=sector).first()
        if exists:
            return 'Company is already in this sector'
        db.add(CompanySector(isin=isin, sector_name=sector,
                             company_name=company['name'], added_by=user_email))
        db.commit()
        return None
    finally:
        db.close()


def remove_company_sector(isin, sector):
    """Remove a company from a sector — and from that sector's sub-sectors.
    A company must keep at least one sector. Error or None."""
    from modules.sector.models import CompanySector, SubSectorCompany
    db = _db()
    try:
        rows = db.query(CompanySector).filter_by(isin=isin).all()
        target = next((r for r in rows if r.sector_name == sector), None)
        if target is None:
            return 'Company is not in this sector'
        if len(rows) == 1:
            return 'A company must belong to at least one sector — add it to another sector first'
        db.query(SubSectorCompany).filter_by(isin=isin, sector_name=sector).delete()
        db.delete(target)
        db.commit()
        return None
    finally:
        db.close()


# ── Sub-sectors ─────────────────────────────────────────────────────────────

def list_sub_sectors(sector):
    """[{'id', 'name', 'count'}, ...] for one sector, alphabetical."""
    from sqlalchemy import func
    from modules.sector.models import SubSector, SubSectorCompany
    db = _db()
    try:
        rows = (db.query(SubSector.id, SubSector.name,
                         func.count(SubSectorCompany.id))
                .outerjoin(SubSectorCompany,
                           SubSectorCompany.sub_sector_id == SubSector.id)
                .filter(SubSector.sector_name == sector)
                .group_by(SubSector.id, SubSector.name)
                .order_by(func.lower(SubSector.name))
                .all())
        return [{'id': i, 'name': n, 'count': c} for i, n, c in rows]
    finally:
        db.close()


def create_sub_sector(sector, name, user_email):
    """Create a sub-sector. Returns (sub_sector_dict, error_message)."""
    from sqlalchemy import func
    from modules.sector.models import SubSector
    name = (name or '').strip()
    if not name:
        return None, 'Sub-sector name is required'
    if len(name) > 80:
        return None, 'Sub-sector name is too long (max 80 chars)'
    db = _db()
    try:
        if not sector_exists(sector, db):
            return None, 'Unknown sector'
        exists = (db.query(SubSector)
                  .filter(SubSector.sector_name == sector,
                          func.lower(SubSector.name) == name.lower())
                  .first())
        if exists:
            return None, 'A sub-sector with this name already exists'
        ss = SubSector(sector_name=sector, name=name, created_by=user_email)
        db.add(ss)
        db.commit()
        return {'id': ss.id, 'name': ss.name, 'count': 0}, None
    finally:
        db.close()


def delete_sub_sector(sub_sector_id):
    """Delete a sub-sector (assignments cascade). True if it existed."""
    from modules.sector.models import SubSector, SubSectorCompany
    db = _db()
    try:
        ss = db.query(SubSector).filter_by(id=sub_sector_id).first()
        if ss is None:
            return False
        db.query(SubSectorCompany).filter_by(sub_sector_id=ss.id).delete()
        db.delete(ss)
        db.commit()
        return True
    finally:
        db.close()


def add_sub_sector_company(sector, isin, sub_sector_id):
    """Put a company (a member of `sector`) into one of its sub-sectors.
    Error or None."""
    from modules.sector.models import SubSector, SubSectorCompany, CompanySector
    _load()
    company = _by_isin.get(isin)
    if company is None:
        return 'Unknown company'
    db = _db()
    try:
        if not db.query(CompanySector).filter_by(isin=isin, sector_name=sector).first():
            return 'Company is not in this sector'
        ss = db.query(SubSector).filter_by(id=sub_sector_id).first()
        if ss is None or ss.sector_name != sector:
            return 'Unknown sub-sector for this sector'
        if db.query(SubSectorCompany).filter_by(sub_sector_id=sub_sector_id, isin=isin).first():
            return 'Company is already in this sub-sector'
        db.add(SubSectorCompany(sub_sector_id=sub_sector_id, sector_name=sector,
                                isin=isin, company_name=company['name']))
        db.commit()
        return None
    finally:
        db.close()


def remove_sub_sector_company(isin, sub_sector_id):
    """Remove a company from one sub-sector. Error or None."""
    from modules.sector.models import SubSectorCompany
    db = _db()
    try:
        row = db.query(SubSectorCompany).filter_by(sub_sector_id=sub_sector_id, isin=isin).first()
        if row is None:
            return 'Company is not in this sub-sector'
        db.delete(row)
        db.commit()
        return None
    finally:
        db.close()


# ── Notes ───────────────────────────────────────────────────────────────────

def set_company_note(isin, note, user_email):
    """Upsert the shared note for a company; blank clears it.
    Returns (note_dict_or_None, error_message)."""
    from datetime import datetime
    from modules.sector.models import CompanyNote
    _load()
    company = _by_isin.get(isin)
    if company is None:
        return None, 'Unknown company'
    note = (note or '').strip()
    if len(note) > 5000:
        return None, 'Note is too long (max 5000 chars)'
    db = _db()
    try:
        row = db.query(CompanyNote).filter_by(isin=isin).first()
        if not note:
            if row is not None:
                db.delete(row)
            db.commit()
            return {'note': '', 'note_by': None, 'note_at': None}, None
        if row is None:
            row = CompanyNote(isin=isin, company_name=company['name'], note=note)
            db.add(row)
        row.note = note
        row.updated_by = user_email
        row.updated_at = datetime.utcnow()
        db.commit()
        return {'note': row.note, 'note_by': row.updated_by,
                'note_at': _ist(row.updated_at)}, None
    finally:
        db.close()
