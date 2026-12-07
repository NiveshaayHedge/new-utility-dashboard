from datetime import datetime

from sqlalchemy import (
    Column, Integer, Text, String, Numeric, Date, DateTime, ForeignKey, UniqueConstraint
)
from sqlalchemy.orm import relationship

from database import Base


class Claim(Base):
    __tablename__ = 'claims'
    __table_args__ = {'schema': 'reimbursement'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('universal.users.id'), nullable=False)
    user_email = Column(Text, nullable=False)
    user_name = Column(Text)
    title = Column(Text, nullable=False)
    date_from = Column(Date, nullable=False)
    date_to = Column(Date, nullable=False)
    total_amount = Column(Numeric(12, 2), nullable=False, default=0)
    pdf_path = Column(Text)
    pdf_filename = Column(Text)
    status = Column(Text, default='pending')       # pending | approved | rejected
    admin_remark = Column(Text)
    status_updated_at = Column(DateTime)
    # Admin who last changed the status / wrote the remark. NULL on claims
    # reviewed before this was tracked.
    action_by_name = Column(String(255))
    action_by_email = Column(String(255))
    remark_by_name = Column(String(255))
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    items = relationship('ClaimItem', back_populates='claim', cascade='all, delete-orphan',
                         order_by='ClaimItem.sn')


class ClaimItem(Base):
    __tablename__ = 'claim_items'
    __table_args__ = {'schema': 'reimbursement'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    claim_id = Column(Integer, ForeignKey('reimbursement.claims.id'), nullable=False)
    sn = Column(Integer, nullable=False)
    item_date = Column(Date, nullable=False)
    description = Column(Text)
    amount = Column(Numeric(12, 2), nullable=False, default=0)
    # office = normal office expense; online = the user paid online and must
    # say how (card, UPI, ...). Proof of an online payment may be a phone photo.
    payment_type = Column(Text, nullable=False, default='office')   # office | online
    payment_method = Column(Text)
    comment = Column(Text)
    # LEGACY single-bill columns. New bills live in ClaimItemBill (1-5 per
    # item). These are kept only so ensure_columns() can copy old rows over.
    bill_path = Column(Text)
    bill_filename = Column(Text)
    bill_mimetype = Column(Text)

    claim = relationship('Claim', back_populates='items')
    bills = relationship('ClaimItemBill', back_populates='item',
                         cascade='all, delete-orphan', passive_deletes=True,
                         order_by='ClaimItemBill.position')


class ClaimItemBill(Base):
    """One bill file of an expense line. Each line has 1 to 5, stored in the
    order the user attached them (position 1..5). Each file stays in S3 and has
    its own download link. The claim PDF embeds them in position order."""
    __tablename__ = 'claim_item_bills'
    __table_args__ = (
        UniqueConstraint('item_id', 'position', name='uq_claim_item_bills_item_pos'),
        {'schema': 'reimbursement'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    item_id = Column(Integer, ForeignKey('reimbursement.claim_items.id', ondelete='CASCADE'),
                     nullable=False)
    position = Column(Integer, nullable=False)          # 1 through 5
    bill_path = Column(Text)
    bill_filename = Column(Text)
    bill_mimetype = Column(Text)

    item = relationship('ClaimItem', back_populates='bills')


class OrgCardPayment(Base):
    """A payment made on the organisation's card (the payer is handed the OTP).

    Unlike a Claim this is a single flat entry: the user logs date / amount /
    purpose right away and may attach the bill later. Admin closes the loop by
    marking the entry `completed` once the bill is in.
    """
    __tablename__ = 'org_card_payments'
    __table_args__ = {'schema': 'reimbursement'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('universal.users.id'), nullable=False)
    user_email = Column(Text, nullable=False)
    user_name = Column(Text)
    company = Column(Text)                          # NIMPL | NIAPL | NHLLP | NIA | Other
    payment_date = Column(Date, nullable=False)
    amount = Column(Numeric(12, 2), nullable=False, default=0)
    payment_for = Column(Text, nullable=False)
    # Who received the money (e.g. Anthropic for a Claude subscription).
    paid_to = Column(Text)
    # LEGACY single-bill columns. Bills now live in OrgCardBill (0-5 per entry,
    # attached now or later); these are kept so old rows can be copied over.
    bill_path = Column(Text)
    bill_filename = Column(Text)
    bill_mimetype = Column(Text)
    status = Column(Text, default='pending')       # pending | completed | rejected
    status_updated_at = Column(DateTime)
    # Admin's note on the entry (e.g. "bill checked, OK") — editable any time.
    admin_remark = Column(Text)
    admin_remark_at = Column(DateTime)
    # Admin who last changed the status / wrote the remark (NULL on old rows).
    action_by_name = Column(String(255))
    action_by_email = Column(String(255))
    remark_by_name = Column(String(255))
    # The user's own note on the entry - editable any time, even when completed.
    user_remark = Column(Text)
    user_remark_at = Column(DateTime)
    # Bill check by an admin, independent of the payment status:
    # pending (default / NULL on old rows) | verified | rejected
    bill_status = Column(Text, default='pending')
    bill_status_at = Column(DateTime)
    bill_action_by_name = Column(String(255))
    bill_action_by_email = Column(String(255))
    bill_remark = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    bills = relationship('OrgCardBill', back_populates='payment',
                         cascade='all, delete-orphan', passive_deletes=True,
                         order_by='OrgCardBill.position')


class OrgCardBill(Base):
    """One bill file of an org-card payment. Up to 5 per entry, kept in the
    order attached (position 1..5). Stored in the org-card S3 folder, named
    <Company>_<User>_<PaymentFor>_<YYYY-MM-DD>_<id>_b<n>_<tag>.<ext>."""
    __tablename__ = 'org_card_bills'
    __table_args__ = (
        UniqueConstraint('payment_id', 'position', name='uq_org_card_bills_payment_pos'),
        {'schema': 'reimbursement'},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    payment_id = Column(Integer, ForeignKey('reimbursement.org_card_payments.id', ondelete='CASCADE'),
                        nullable=False)
    position = Column(Integer, nullable=False)          # 1 through 5
    bill_path = Column(Text)
    bill_filename = Column(Text)
    bill_mimetype = Column(Text)

    payment = relationship('OrgCardPayment', back_populates='bills')


class Notification(Base):
    """In-app notification (the bell in the top bar). One row per recipient;
    created together with every reimbursement e-mail."""
    __tablename__ = 'notifications'
    __table_args__ = {'schema': 'reimbursement'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_email = Column(Text, nullable=False)
    message = Column(Text, nullable=False)
    link = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    read_at = Column(DateTime)


class StatusHistory(Base):
    """Who changed the status of a claim / org-card entry, from what to what,
    with the remark and the time. Filled on every status change."""
    __tablename__ = 'status_history'
    __table_args__ = {'schema': 'reimbursement'}

    id = Column(Integer, primary_key=True, autoincrement=True)
    entity_type = Column(Text, nullable=False)      # 'claim' | 'org_card'
    entity_id = Column(Integer, nullable=False)
    changed_by_name = Column(Text)
    changed_by_email = Column(Text)
    old_status = Column(Text)
    new_status = Column(Text)
    remark = Column(Text)
    changed_at = Column(DateTime, default=datetime.utcnow)


# DDL shared by ensure_columns() (app start) and migrate_db.py (fresh installs).
# Additive and idempotent only: nothing is dropped or rewritten.
NEW_DDL = [
    # The user's own remark on an org-card entry.
    "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS user_remark TEXT",
    "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS user_remark_at TIMESTAMP",
    # In-app notifications (bell).
    """
    CREATE TABLE IF NOT EXISTS reimbursement.notifications (
        id SERIAL PRIMARY KEY,
        user_email TEXT NOT NULL,
        message TEXT NOT NULL,
        link TEXT,
        created_at TIMESTAMP DEFAULT NOW(),
        read_at TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_notifications_user ON reimbursement.notifications (lower(user_email), read_at)",
    # Status change log for claims and org-card entries.
    """
    CREATE TABLE IF NOT EXISTS reimbursement.status_history (
        id SERIAL PRIMARY KEY,
        entity_type TEXT NOT NULL,
        entity_id INTEGER NOT NULL,
        changed_by_name TEXT,
        changed_by_email TEXT,
        old_status TEXT,
        new_status TEXT,
        remark TEXT,
        changed_at TIMESTAMP DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_status_history_entity ON reimbursement.status_history (entity_type, entity_id)",
    # Bill check status on org-card entries (separate from the payment status).
    # No CHECK constraint; old rows read as 'pending' (COALESCE in the code).
    "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_status TEXT DEFAULT 'pending'",
    "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_status_at TIMESTAMP",
    "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_action_by_name VARCHAR(255)",
    "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_action_by_email VARCHAR(255)",
    "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_remark TEXT",
]


def ensure_columns():
    """Idempotently add the per-item columns, the multi-bill tables and the
    org-card payments table (+ paid_to / admin remark).

    Runs at app startup like other modules' `ensure_tables`, so the schema is
    in sync without requiring a full `migrate_db.py` run. `migrate_db.py` also
    declares these columns for fresh installs.
    """
    from sqlalchemy import text
    from database import engine
    stmts = [
        "ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS bill_path TEXT",
        "ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS bill_filename TEXT",
        "ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS bill_mimetype TEXT",
        # Expense type / payment method / comment per line.
        "ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS payment_type TEXT NOT NULL DEFAULT 'office'",
        "ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS payment_method TEXT",
        "ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS comment TEXT",
        # 1-5 ordered bills per line.
        """
        CREATE TABLE IF NOT EXISTS reimbursement.claim_item_bills (
            id SERIAL PRIMARY KEY,
            item_id INTEGER NOT NULL REFERENCES reimbursement.claim_items(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 5),
            bill_path TEXT,
            bill_filename TEXT,
            bill_mimetype TEXT,
            CONSTRAINT uq_claim_item_bills_item_pos UNIQUE (item_id, position)
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_claim_item_bills_item ON reimbursement.claim_item_bills(item_id)",
        # Copy each old single bill into position 1 (only for items that have no bill rows yet).
        """
        INSERT INTO reimbursement.claim_item_bills (item_id, position, bill_path, bill_filename, bill_mimetype)
        SELECT ci.id, 1, ci.bill_path, ci.bill_filename, ci.bill_mimetype
        FROM reimbursement.claim_items ci
        WHERE ci.bill_path IS NOT NULL AND ci.bill_path <> ''
          AND NOT EXISTS (
              SELECT 1 FROM reimbursement.claim_item_bills b WHERE b.item_id = ci.id
          )
        """,
        """
        CREATE TABLE IF NOT EXISTS reimbursement.org_card_payments (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES universal.users(id),
            user_email TEXT NOT NULL,
            user_name TEXT,
            company TEXT,
            payment_date DATE NOT NULL,
            amount NUMERIC(12,2) NOT NULL DEFAULT 0,
            payment_for TEXT NOT NULL,
            bill_path TEXT,
            bill_filename TEXT,
            bill_mimetype TEXT,
            status TEXT DEFAULT 'pending',
            status_updated_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT NOW(),
            updated_at TIMESTAMP DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_org_card_payments_user ON reimbursement.org_card_payments(user_id)",
        "CREATE INDEX IF NOT EXISTS ix_org_card_payments_status ON reimbursement.org_card_payments(status)",
        # Entity whose card was used (added after the table first shipped).
        "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS company TEXT",
        # Who was paid + the admin's remark.
        "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS paid_to TEXT",
        "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS admin_remark TEXT",
        "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS admin_remark_at TIMESTAMP",
        # Up to 5 ordered bills per org-card entry.
        """
        CREATE TABLE IF NOT EXISTS reimbursement.org_card_bills (
            id SERIAL PRIMARY KEY,
            payment_id INTEGER NOT NULL REFERENCES reimbursement.org_card_payments(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 5),
            bill_path TEXT,
            bill_filename TEXT,
            bill_mimetype TEXT,
            CONSTRAINT uq_org_card_bills_payment_pos UNIQUE (payment_id, position)
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_org_card_bills_payment ON reimbursement.org_card_bills(payment_id)",
        # Copy each old single bill in as Bill 1 (only entries with no bill rows yet).
        """
        INSERT INTO reimbursement.org_card_bills (payment_id, position, bill_path, bill_filename, bill_mimetype)
        SELECT p.id, 1, p.bill_path, p.bill_filename, p.bill_mimetype
        FROM reimbursement.org_card_payments p
        WHERE p.bill_path IS NOT NULL AND p.bill_path <> ''
          AND NOT EXISTS (SELECT 1 FROM reimbursement.org_card_bills b WHERE b.payment_id = p.id)
        """,
        # Which admin last changed the status / wrote the remark (nullable;
        # old rows stay NULL and the admin pages simply show no name).
        "ALTER TABLE reimbursement.claims ADD COLUMN IF NOT EXISTS action_by_name VARCHAR(255)",
        "ALTER TABLE reimbursement.claims ADD COLUMN IF NOT EXISTS action_by_email VARCHAR(255)",
        "ALTER TABLE reimbursement.claims ADD COLUMN IF NOT EXISTS remark_by_name VARCHAR(255)",
        "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS action_by_name VARCHAR(255)",
        "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS action_by_email VARCHAR(255)",
        "ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS remark_by_name VARCHAR(255)",
    ] + NEW_DDL
    with engine.connect() as conn:
        for s in stmts:
            conn.execute(text(s))
        conn.commit()
