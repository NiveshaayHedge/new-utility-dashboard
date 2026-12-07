"""
One-time migration: create `niveshaay_dash` DB on the same RDS host and copy
data from the legacy `data_dashboards` DB into 3 organised schemas.

  Old (untouched)                              New (niveshaay_dash)
  -----------------------------------          -----------------------------------
  info_ipo.users                          -->  universal.users  (+ access cols)
  shareholdings_change.sh_companies       -->  shareholder.companies
  shareholdings_change.sh_uploads         -->  shareholder.uploads
  shareholdings_change.sh_shareholders    -->  shareholder.shareholders
  shareholdings_change.sh_holdings        -->  shareholder.holdings
  info_ipo.upcoming_drhp_mainboard        -->  ipo.upcoming_drhp_mainboard
  info_ipo.company_reports                -->  ipo.company_reports

Idempotent: re-running is safe — `IF NOT EXISTS` everywhere and INSERTs are
guarded by `WHERE NOT EXISTS` so we never duplicate rows.

Usage:
    python migrate_db.py
"""

import os
import sys
import psycopg2
from psycopg2 import sql
from psycopg2.extras import execute_values
from dotenv import load_dotenv

load_dotenv()

# DB credentials come from the environment (.env) — no secrets hardcoded here.
HOST = os.getenv('DB_HOST', '')
PORT = int(os.getenv('DB_PORT', 5432))
USER = os.getenv('DB_USER', '')
PASS = os.getenv('DB_PASS', '')
OLD_DB = 'data_dashboards'
NEW_DB = 'niveshaay_dash'


def connect(dbname):
    return psycopg2.connect(host=HOST, port=PORT, user=USER, password=PASS, dbname=dbname)


def step_create_database():
    print(f"\n=== Creating database '{NEW_DB}' if missing ===", flush=True)
    conn = psycopg2.connect(host=HOST, port=PORT, user=USER, password=PASS, dbname='postgres')
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (NEW_DB,))
    if cur.fetchone():
        print(f"  [skip] {NEW_DB} already exists")
    else:
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(NEW_DB)))
        print(f"  [created] {NEW_DB}")
    cur.close(); conn.close()


def step_create_schemas_and_tables():
    print(f"\n=== Creating schemas + tables in {NEW_DB} ===")
    conn = connect(NEW_DB); conn.autocommit = False; cur = conn.cursor()

    cur.execute("CREATE SCHEMA IF NOT EXISTS universal")
    cur.execute("CREATE SCHEMA IF NOT EXISTS shareholder")
    cur.execute("CREATE SCHEMA IF NOT EXISTS ipo")
    cur.execute("CREATE SCHEMA IF NOT EXISTS concall")
    cur.execute("CREATE SCHEMA IF NOT EXISTS reimbursement")
    cur.execute("CREATE SCHEMA IF NOT EXISTS us_companies")
    cur.execute("CREATE SCHEMA IF NOT EXISTS sector")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS universal.users (
            id SERIAL PRIMARY KEY,
            username TEXT,
            email TEXT UNIQUE NOT NULL,
            role TEXT,
            is_admin BOOLEAN DEFAULT FALSE,
            access_shareholder BOOLEAN DEFAULT TRUE,
            access_concall BOOLEAN DEFAULT TRUE,
            access_ipo BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS shareholder.companies (
            id SERIAL PRIMARY KEY,
            name VARCHAR(500) NOT NULL UNIQUE,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS shareholder.uploads (
            id SERIAL PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES shareholder.companies(id) ON DELETE CASCADE,
            month INTEGER NOT NULL,
            year INTEGER NOT NULL,
            day INTEGER NOT NULL DEFAULT 1,
            original_filename VARCHAR(500) NOT NULL,
            file_path VARCHAR(1000),
            parsed_status VARCHAR(50) DEFAULT 'pending',
            row_count INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS shareholder.shareholders (
            id SERIAL PRIMARY KEY,
            name VARCHAR(500) NOT NULL,
            normalized_name VARCHAR(500) NOT NULL,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_sh_shareholders_norm ON shareholder.shareholders(normalized_name)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS shareholder.holdings (
            id SERIAL PRIMARY KEY,
            upload_id INTEGER NOT NULL REFERENCES shareholder.uploads(id) ON DELETE CASCADE,
            shareholder_id INTEGER NOT NULL REFERENCES shareholder.shareholders(id),
            num_shares BIGINT DEFAULT 0,
            percentage DOUBLE PRECISION DEFAULT 0.0,
            raw_name VARCHAR(500),
            category VARCHAR(50),
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS ipo.upcoming_drhp_mainboard (
            company TEXT,
            offer_type TEXT,
            sale_type TEXT,
            drhp_filing_date DATE,
            sebi_approval_date DATE,
            estimated_issue_size TEXT,
            exchange TEXT,
            c_1st_lead_manager TEXT,
            industry TEXT,
            compare TEXT,
            scraped_at TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ipo.company_reports (
            id SERIAL PRIMARY KEY,
            report_date DATE,
            company TEXT,
            link TEXT,
            type TEXT,
            analyst TEXT,
            research_pdf TEXT,
            admin_decision TEXT,
            admin_comment TEXT,
            analyst_view TEXT,
            analyst_decision TEXT,
            atc TEXT,
            financials TEXT,
            ipo_released_status TEXT,
            UNIQUE (report_date, company)
        )
    """)

    # Concall cache: one row per (company, concall date, prompt hash). Re-running
    # the same prompt for the same company+date hits the cache instead of the LLM.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS concall.concalls (
            id SERIAL PRIMARY KEY,
            company_name TEXT NOT NULL,
            sector TEXT,
            isin TEXT,
            concall_date DATE NOT NULL,
            event_time TIMESTAMPTZ,
            prompt_hash TEXT NOT NULL,
            is_custom_prompt BOOLEAN DEFAULT FALSE,
            response_text TEXT,
            upgrades_json JSONB,
            created_at TIMESTAMP DEFAULT NOW(),
            UNIQUE (company_name, concall_date, prompt_hash)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_concalls_date ON concall.concalls(concall_date)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_concalls_company ON concall.concalls(company_name)")

    # One row per user request. Background worker updates `status` + counts.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS concall.jobs (
            id SERIAL PRIMARY KEY,
            user_email TEXT NOT NULL,
            user_name TEXT,
            start_date DATE,
            end_date DATE,
            mcap TEXT,
            isin TEXT,
            company_name TEXT,
            companies_json JSONB,
            upcoming BOOLEAN DEFAULT FALSE,
            max_concalls INTEGER,
            custom_prompt TEXT,
            prompt_hash TEXT,
            is_custom_prompt BOOLEAN DEFAULT FALSE,
            status TEXT DEFAULT 'pending',   -- pending|running|done|failed
            total_concalls INTEGER DEFAULT 0,
            cached_count INTEGER DEFAULT 0,
            fetched_count INTEGER DEFAULT 0,
            failed_count INTEGER DEFAULT 0,
            progress_message TEXT,
            error TEXT,
            started_at TIMESTAMP DEFAULT NOW(),
            finished_at TIMESTAMP
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_jobs_user ON concall.jobs(user_email)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_jobs_status ON concall.jobs(status)")
    # Company-mode jobs (search by symbol/scrip code/name; multi-select list).
    cur.execute("ALTER TABLE concall.jobs ADD COLUMN IF NOT EXISTS company_name TEXT")
    cur.execute("ALTER TABLE concall.jobs ADD COLUMN IF NOT EXISTS companies_json JSONB")

    # ---- Reimbursement tables ----
    cur.execute("""
        CREATE TABLE IF NOT EXISTS reimbursement.claims (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES universal.users(id),
            user_email TEXT NOT NULL,
            user_name TEXT,
            title TEXT NOT NULL,
            date_from DATE NOT NULL,
            date_to DATE NOT NULL,
            total_amount NUMERIC(12,2) NOT NULL DEFAULT 0,
            pdf_path TEXT,
            pdf_filename TEXT,
            status TEXT DEFAULT 'pending',
            admin_remark TEXT,
            status_updated_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT NOW(),
            updated_at TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_claims_user ON reimbursement.claims(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_claims_status ON reimbursement.claims(status)")
    # Admin who last changed the status / wrote the remark (mirrors reimbursement/models.ensure_columns).
    cur.execute("ALTER TABLE reimbursement.claims ADD COLUMN IF NOT EXISTS action_by_name VARCHAR(255)")
    cur.execute("ALTER TABLE reimbursement.claims ADD COLUMN IF NOT EXISTS action_by_email VARCHAR(255)")
    cur.execute("ALTER TABLE reimbursement.claims ADD COLUMN IF NOT EXISTS remark_by_name VARCHAR(255)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS reimbursement.claim_items (
            id SERIAL PRIMARY KEY,
            claim_id INTEGER NOT NULL REFERENCES reimbursement.claims(id) ON DELETE CASCADE,
            sn INTEGER NOT NULL,
            item_date DATE NOT NULL,
            description TEXT,
            amount NUMERIC(12,2) NOT NULL DEFAULT 0,
            bill_path TEXT,
            bill_filename TEXT,
            bill_mimetype TEXT
        )
    """)
    # Per-item bill columns (each expense must carry its own bill/screenshot).
    cur.execute("ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS bill_path TEXT")
    cur.execute("ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS bill_filename TEXT")
    cur.execute("ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS bill_mimetype TEXT")
    # Expense type (office | online), payment method and comment per line.
    cur.execute("ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS payment_type TEXT NOT NULL DEFAULT 'office'")
    cur.execute("ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS payment_method TEXT")
    cur.execute("ALTER TABLE reimbursement.claim_items ADD COLUMN IF NOT EXISTS comment TEXT")
    # 1-5 ordered bill files per expense line (mirrors reimbursement/models.ensure_columns).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS reimbursement.claim_item_bills (
            id SERIAL PRIMARY KEY,
            item_id INTEGER NOT NULL REFERENCES reimbursement.claim_items(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 5),
            bill_path TEXT,
            bill_filename TEXT,
            bill_mimetype TEXT,
            CONSTRAINT uq_claim_item_bills_item_pos UNIQUE (item_id, position)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_claim_item_bills_item ON reimbursement.claim_item_bills(item_id)")
    # Copy each legacy single bill in as Bill 1 (only lines with no bill rows yet).
    cur.execute("""
        INSERT INTO reimbursement.claim_item_bills (item_id, position, bill_path, bill_filename, bill_mimetype)
        SELECT ci.id, 1, ci.bill_path, ci.bill_filename, ci.bill_mimetype
        FROM reimbursement.claim_items ci
        WHERE ci.bill_path IS NOT NULL AND ci.bill_path <> ''
          AND NOT EXISTS (SELECT 1 FROM reimbursement.claim_item_bills b WHERE b.item_id = ci.id)
    """)

    # Org-card payments: flat log of payments made on the organisation's card.
    # Bill is optional at creation (attached later); admin marks it completed.
    cur.execute("""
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
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_org_card_payments_user ON reimbursement.org_card_payments(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_org_card_payments_status ON reimbursement.org_card_payments(status)")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS company TEXT")
    # Who was paid + the admin's remark (mirrors reimbursement/models.ensure_columns).
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS paid_to TEXT")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS admin_remark TEXT")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS admin_remark_at TIMESTAMP")
    # Admin who last changed the status / wrote the remark.
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS action_by_name VARCHAR(255)")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS action_by_email VARCHAR(255)")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS remark_by_name VARCHAR(255)")
    # User remark on org-card entries, in-app notifications, status history.
    # (Same statements as reimbursement/models.ensure_columns; idempotent.)
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS user_remark TEXT")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS user_remark_at TIMESTAMP")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS reimbursement.notifications (
            id SERIAL PRIMARY KEY,
            user_email TEXT NOT NULL,
            message TEXT NOT NULL,
            link TEXT,
            created_at TIMESTAMP DEFAULT NOW(),
            read_at TIMESTAMP
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_notifications_user ON reimbursement.notifications (lower(user_email), read_at)")
    cur.execute("""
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
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_status_history_entity ON reimbursement.status_history (entity_type, entity_id)")
    # Bill check status on org-card entries (separate from the payment status).
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_status TEXT DEFAULT 'pending'")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_status_at TIMESTAMP")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_action_by_name VARCHAR(255)")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_action_by_email VARCHAR(255)")
    cur.execute("ALTER TABLE reimbursement.org_card_payments ADD COLUMN IF NOT EXISTS bill_remark TEXT")
    # Up to 5 ordered bills per org-card entry.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS reimbursement.org_card_bills (
            id SERIAL PRIMARY KEY,
            payment_id INTEGER NOT NULL REFERENCES reimbursement.org_card_payments(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 5),
            bill_path TEXT,
            bill_filename TEXT,
            bill_mimetype TEXT,
            CONSTRAINT uq_org_card_bills_payment_pos UNIQUE (payment_id, position)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_org_card_bills_payment ON reimbursement.org_card_bills(payment_id)")
    cur.execute("""
        INSERT INTO reimbursement.org_card_bills (payment_id, position, bill_path, bill_filename, bill_mimetype)
        SELECT p.id, 1, p.bill_path, p.bill_filename, p.bill_mimetype
        FROM reimbursement.org_card_payments p
        WHERE p.bill_path IS NOT NULL AND p.bill_path <> ''
          AND NOT EXISTS (SELECT 1 FROM reimbursement.org_card_bills b WHERE b.payment_id = p.id)
    """)

    # ---- US Companies tracking tables ----
    cur.execute("""
        CREATE TABLE IF NOT EXISTS us_companies.companies (
            id SERIAL PRIMARY KEY,
            symbol TEXT NOT NULL UNIQUE,
            name TEXT,
            exchange TEXT,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS us_companies.user_companies (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES universal.users(id),
            user_email TEXT NOT NULL,
            user_name TEXT,
            company_id INTEGER NOT NULL
                REFERENCES us_companies.companies(id) ON DELETE CASCADE,
            whatsapp_number TEXT,
            created_at TIMESTAMP DEFAULT NOW(),
            UNIQUE (user_id, company_id)
        )
    """)
    cur.execute("ALTER TABLE us_companies.user_companies ADD COLUMN IF NOT EXISTS whatsapp_number TEXT")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_user_companies_user ON us_companies.user_companies(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_user_companies_company ON us_companies.user_companies(company_id)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS us_companies.user_settings (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL UNIQUE REFERENCES universal.users(id),
            whatsapp_number TEXT,
            created_at TIMESTAMP DEFAULT NOW(),
            updated_at TIMESTAMP DEFAULT NOW()
        )
    """)

    # ---- Sector explorer tables ----
    # A company can belong to MANY sectors and MANY sub-sectors; one shared
    # note per company. Memberships are seeded from the CSV at app startup
    # (modules.sector.service.ensure_seeded).
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sector.company_sectors (
            id SERIAL PRIMARY KEY,
            isin TEXT NOT NULL,
            sector_name TEXT NOT NULL,
            company_name TEXT,
            added_by TEXT,
            created_at TIMESTAMP DEFAULT NOW(),
            UNIQUE (isin, sector_name)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_company_sectors_sector"
                " ON sector.company_sectors(sector_name)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sector.custom_sectors (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sector.sub_sectors (
            id SERIAL PRIMARY KEY,
            sector_name TEXT NOT NULL,
            name TEXT NOT NULL,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT NOW(),
            UNIQUE (sector_name, name)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sector.sub_sector_companies (
            id SERIAL PRIMARY KEY,
            sub_sector_id INTEGER NOT NULL
                REFERENCES sector.sub_sectors(id) ON DELETE CASCADE,
            sector_name TEXT NOT NULL,
            isin TEXT NOT NULL,
            company_name TEXT,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    # Older deployments enforced ONE sub-sector per company per sector.
    cur.execute("ALTER TABLE sector.sub_sector_companies"
                " DROP CONSTRAINT IF EXISTS sector_sub_sector_companies_sector_isin_key")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_sub_sector_companies_sub_isin"
                " ON sector.sub_sector_companies(sub_sector_id, isin)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_sub_sector_companies_sub_sector"
                " ON sector.sub_sector_companies(sub_sector_id)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sector.company_notes (
            id SERIAL PRIMARY KEY,
            isin TEXT NOT NULL UNIQUE,
            company_name TEXT,
            note TEXT NOT NULL,
            updated_by TEXT,
            updated_at TIMESTAMP DEFAULT NOW()
        )
    """)

    # ---- IPO DRHP agent tables (canonical copy; modules/ipo/agent/models.ensure_tables mirrors) ----
    cur.execute("CREATE SCHEMA IF NOT EXISTS ipo_agent")  # LangGraph checkpoints live here
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ipo.drhp_filings (
            id SERIAL PRIMARY KEY,
            company_report_id INTEGER NOT NULL UNIQUE,
            company_key TEXT NOT NULL,
            company_name TEXT NOT NULL,
            report_date DATE,
            doc_kind TEXT NOT NULL,
            doc_label TEXT,
            eligible BOOLEAN NOT NULL DEFAULT FALSE,
            skip_reason TEXT,
            sebi_page_url TEXT, pdf_url TEXT, dap_url TEXT, pdf_sha256 TEXT,
            pdf_pages INTEGER, pdf_bytes BIGINT, pdf_s3_url TEXT,
            pipeline_source_id INTEGER, segment TEXT, duplicate_of_filing_id INTEGER,
            status TEXT NOT NULL DEFAULT 'detected',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT, last_error_node TEXT,
            locked_by TEXT, locked_at TIMESTAMPTZ, next_attempt_at TIMESTAMPTZ,
            regen_of_two_pager_id INTEGER, thread_id TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_drhp_filings_company_key ON ipo.drhp_filings(company_key)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_drhp_filings_status ON ipo.drhp_filings(status)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ipo.two_pagers (
            id SERIAL PRIMARY KEY,
            filing_id INTEGER NOT NULL REFERENCES ipo.drhp_filings(id) ON DELETE CASCADE,
            version INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending_review',
            company_key TEXT NOT NULL, company_name TEXT,
            s3_pdf_url TEXT, s3_json_url TEXT, s3_md_url TEXT,
            brief_json JSONB NOT NULL,
            moat_verdict TEXT, action_verdict TEXT, confidence TEXT,
            methodology_json JSONB, quality_json JSONB, page_count INTEGER,
            parent_two_pager_id INTEGER, regen_reason TEXT, thread_id TEXT,
            generated_at TIMESTAMPTZ DEFAULT NOW(), generation_ms INTEGER,
            reviewed_at TIMESTAMPTZ, reviewed_by TEXT,
            UNIQUE (filing_id, version)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_two_pagers_company_key ON ipo.two_pagers(company_key)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_two_pagers_status ON ipo.two_pagers(status)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ipo.two_pager_reviews (
            id SERIAL PRIMARY KEY,
            two_pager_id INTEGER NOT NULL REFERENCES ipo.two_pagers(id) ON DELETE CASCADE,
            filing_id INTEGER NOT NULL,
            reviewer_email TEXT NOT NULL, reviewer_name TEXT,
            decision TEXT NOT NULL,
            overall_feedback TEXT, section_feedback JSONB, tags TEXT[],
            regenerate BOOLEAN DEFAULT FALSE,
            company_verdict TEXT, company_verdict_reason TEXT,
            lessons_json JSONB, distilled_at TIMESTAMPTZ, distill_error TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_two_pager_reviews_two_pager ON ipo.two_pager_reviews(two_pager_id)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ipo.agent_lessons (
            id SERIAL PRIMARY KEY,
            lesson TEXT NOT NULL,
            kind TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'global',
            section_key TEXT, polarity TEXT DEFAULT 'do',
            confidence REAL DEFAULT 0.5, evidence_count INTEGER DEFAULT 1,
            active BOOLEAN DEFAULT TRUE, superseded_by INTEGER,
            source_review_ids INTEGER[], created_by TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW(), last_confirmed_at TIMESTAMPTZ,
            embedding DOUBLE PRECISION[], applied_count INTEGER DEFAULT 0, approved_count INTEGER DEFAULT 0,
            rejected_count INTEGER DEFAULT 0, last_applied_at TIMESTAMPTZ
        )
    """)
    for col, typ in (('embedding', 'DOUBLE PRECISION[]'), ('applied_count', 'INTEGER DEFAULT 0'),
                     ('approved_count', 'INTEGER DEFAULT 0'), ('rejected_count', 'INTEGER DEFAULT 0'),
                     ('last_applied_at', 'TIMESTAMPTZ')):
        cur.execute(f"ALTER TABLE ipo.agent_lessons ADD COLUMN IF NOT EXISTS {col} {typ}")
    cur.execute("ALTER TABLE ipo.two_pagers ADD COLUMN IF NOT EXISTS company_text TEXT")
    cur.execute("ALTER TABLE ipo.two_pagers ADD COLUMN IF NOT EXISTS company_embedding DOUBLE PRECISION[]")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_agent_lessons_scope ON ipo.agent_lessons(scope)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_agent_lessons_active ON ipo.agent_lessons(active)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ipo.agent_runs (
            id SERIAL PRIMARY KEY,
            filing_id INTEGER, two_pager_id INTEGER, thread_id TEXT,
            node TEXT NOT NULL, status TEXT NOT NULL,
            started_at TIMESTAMPTZ DEFAULT NOW(), finished_at TIMESTAMPTZ, duration_ms INTEGER,
            error TEXT, meta JSONB
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_agent_runs_filing ON ipo.agent_runs(filing_id)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ipo.agent_settings (
            key TEXT PRIMARY KEY, value JSONB, updated_at TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    # ---- Add reimbursement access columns to universal.users ----
    cur.execute("ALTER TABLE universal.users ADD COLUMN IF NOT EXISTS access_reimbursement BOOLEAN DEFAULT TRUE")
    cur.execute("ALTER TABLE universal.users ADD COLUMN IF NOT EXISTS access_reimbursement_admin BOOLEAN DEFAULT FALSE")
    cur.execute("ALTER TABLE universal.users ADD COLUMN IF NOT EXISTS access_us_companies BOOLEAN DEFAULT TRUE")
    # Delivery Dashboard: module access + a separate admin flag (data updates,
    # stock master). Admin defaults to FALSE for everyone.
    cur.execute("ALTER TABLE universal.users ADD COLUMN IF NOT EXISTS access_delivery BOOLEAN DEFAULT TRUE")
    cur.execute("ALTER TABLE universal.users ADD COLUMN IF NOT EXISTS access_delivery_admin BOOLEAN DEFAULT FALSE")
    cur.execute("ALTER TABLE universal.users ADD COLUMN IF NOT EXISTS access_sector BOOLEAN DEFAULT TRUE")

    conn.commit(); cur.close(); conn.close()
    print("  [done] schemas + tables ready")


def _log(msg):
    print(msg, flush=True)


def step_copy_data():
    _log(f"\n=== Copying data {OLD_DB} -> {NEW_DB} ===")
    src = connect(OLD_DB); src_cur = src.cursor()
    dst = connect(NEW_DB); dst.autocommit = False; dst_cur = dst.cursor()

    # ---- universal.users (from info_ipo.users) ----
    src_cur.execute("SELECT id, username, email, role, created_at FROM info_ipo.users ORDER BY id")
    rows = src_cur.fetchall()
    rows_with_admin = [
        (uid, username, email, role,
         (role or '').strip().lower() == 'admin',
         True, True, True, created_at)
        for (uid, username, email, role, created_at) in rows
    ]
    execute_values(dst_cur, """
        INSERT INTO universal.users
            (id, username, email, role, is_admin, access_shareholder, access_concall, access_ipo, created_at)
        VALUES %s
        ON CONFLICT (email) DO NOTHING
    """, rows_with_admin, page_size=500)
    dst_cur.execute(
        "SELECT setval(pg_get_serial_sequence('universal.users','id'), COALESCE(MAX(id), 1)) FROM universal.users"
    )
    _log(f"  universal.users: {len(rows)} source rows copied")

    # ---- shareholder.companies ----
    src_cur.execute("SELECT id, name, created_at FROM shareholdings_change.sh_companies ORDER BY id")
    rows = src_cur.fetchall()
    execute_values(dst_cur, """
        INSERT INTO shareholder.companies (id, name, created_at)
        VALUES %s
        ON CONFLICT (name) DO NOTHING
    """, rows, page_size=500)
    dst_cur.execute(
        "SELECT setval(pg_get_serial_sequence('shareholder.companies','id'), COALESCE(MAX(id), 1)) FROM shareholder.companies"
    )
    _log(f"  shareholder.companies: {len(rows)} source rows copied")

    # ---- shareholder.uploads ----
    src_cur.execute("""
        SELECT id, company_id, month, year, day, original_filename, file_path,
               parsed_status, row_count, created_at
        FROM shareholdings_change.sh_uploads ORDER BY id
    """)
    rows = src_cur.fetchall()
    execute_values(dst_cur, """
        INSERT INTO shareholder.uploads
            (id, company_id, month, year, day, original_filename, file_path, parsed_status, row_count, created_at)
        VALUES %s
        ON CONFLICT (id) DO NOTHING
    """, rows, page_size=500)
    dst_cur.execute(
        "SELECT setval(pg_get_serial_sequence('shareholder.uploads','id'), COALESCE(MAX(id), 1)) FROM shareholder.uploads"
    )
    _log(f"  shareholder.uploads: {len(rows)} source rows copied")

    # ---- shareholder.shareholders ----
    src_cur.execute("""
        SELECT id, name, normalized_name, created_at
        FROM shareholdings_change.sh_shareholders ORDER BY id
    """)
    rows = src_cur.fetchall()
    execute_values(dst_cur, """
        INSERT INTO shareholder.shareholders (id, name, normalized_name, created_at)
        VALUES %s
        ON CONFLICT (id) DO NOTHING
    """, rows, page_size=1000)
    dst_cur.execute(
        "SELECT setval(pg_get_serial_sequence('shareholder.shareholders','id'), COALESCE(MAX(id), 1)) FROM shareholder.shareholders"
    )
    _log(f"  shareholder.shareholders: {len(rows)} source rows copied")

    # ---- shareholder.holdings ----
    src_cur.execute("""
        SELECT id, upload_id, shareholder_id, num_shares, percentage, raw_name, category, created_at
        FROM shareholdings_change.sh_holdings ORDER BY id
    """)
    rows = src_cur.fetchall()
    execute_values(dst_cur, """
        INSERT INTO shareholder.holdings
            (id, upload_id, shareholder_id, num_shares, percentage, raw_name, category, created_at)
        VALUES %s
        ON CONFLICT (id) DO NOTHING
    """, rows, page_size=1000)
    dst_cur.execute(
        "SELECT setval(pg_get_serial_sequence('shareholder.holdings','id'), COALESCE(MAX(id), 1)) FROM shareholder.holdings"
    )
    _log(f"  shareholder.holdings: {len(rows)} source rows copied")

    # ---- ipo.upcoming_drhp_mainboard ----
    # No PK on source; copy by truncate-and-reload to keep idempotent
    dst_cur.execute("TRUNCATE ipo.upcoming_drhp_mainboard")
    src_cur.execute("""
        SELECT company, offer_type, sale_type, drhp_filing_date, sebi_approval_date,
               estimated_issue_size, exchange, c_1st_lead_manager, industry, compare, scraped_at
        FROM info_ipo.upcoming_drhp_mainboard
    """)
    rows = src_cur.fetchall()
    execute_values(dst_cur, """
        INSERT INTO ipo.upcoming_drhp_mainboard
            (company, offer_type, sale_type, drhp_filing_date, sebi_approval_date,
             estimated_issue_size, exchange, c_1st_lead_manager, industry, compare, scraped_at)
        VALUES %s
    """, rows, page_size=500)
    _log(f"  ipo.upcoming_drhp_mainboard: {len(rows)} source rows reloaded")

    # ---- ipo.company_reports ----
    src_cur.execute("""
        SELECT report_date, company, link, type, analyst, research_pdf,
               admin_decision, admin_comment, analyst_view, analyst_decision,
               atc, financials, ipo_released_status
        FROM info_ipo.company_reports
    """)
    rows = src_cur.fetchall()
    execute_values(dst_cur, """
        INSERT INTO ipo.company_reports
            (report_date, company, link, type, analyst, research_pdf,
             admin_decision, admin_comment, analyst_view, analyst_decision,
             atc, financials, ipo_released_status)
        VALUES %s
        ON CONFLICT (report_date, company) DO NOTHING
    """, rows, page_size=500)
    _log(f"  ipo.company_reports: {len(rows)} source rows copied")

    dst.commit()
    src_cur.close(); src.close()
    dst_cur.close(); dst.close()
    _log("  [done] data copy complete")


def step_verify():
    print(f"\n=== Verifying row counts ===")
    src = connect(OLD_DB); src_cur = src.cursor()
    dst = connect(NEW_DB); dst_cur = dst.cursor()

    pairs = [
        ('info_ipo.users', 'universal.users'),
        ('shareholdings_change.sh_companies', 'shareholder.companies'),
        ('shareholdings_change.sh_uploads', 'shareholder.uploads'),
        ('shareholdings_change.sh_shareholders', 'shareholder.shareholders'),
        ('shareholdings_change.sh_holdings', 'shareholder.holdings'),
        ('info_ipo.upcoming_drhp_mainboard', 'ipo.upcoming_drhp_mainboard'),
        ('info_ipo.company_reports', 'ipo.company_reports'),
    ]

    ok = True
    print(f"  {'old':45s} {'new':30s} {'src':>8s} {'dst':>8s}")
    for old, new in pairs:
        src_cur.execute(f"SELECT COUNT(*) FROM {old}")
        s = src_cur.fetchone()[0]
        dst_cur.execute(f"SELECT COUNT(*) FROM {new}")
        d = dst_cur.fetchone()[0]
        flag = '' if s == d else '  MISMATCH'
        if s != d:
            ok = False
        print(f"  {old:45s} {new:30s} {s:>8d} {d:>8d}{flag}")

    src_cur.close(); src.close()
    dst_cur.close(); dst.close()
    if not ok:
        print("\n  WARNING: some counts differ — check the migration output above.")
        sys.exit(1)
    print("  [OK] all counts match")


if __name__ == '__main__':
    step_create_database()
    step_create_schemas_and_tables()
    step_copy_data()
    step_verify()
    print("\nDONE.")
