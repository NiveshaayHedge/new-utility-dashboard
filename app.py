"""Niveshaay Utility Dashboard — merged Flask app.

Modules (under `modules/`):
  - auth         : OTP login, decorators (login_required, access_required)
  - shareholder  : shareholding tracker (dashboard, history, comparison)
  - reimbursement: expense claims (1-5 bills per line, office/online, status mails)
  - us_companies : US companies tracker
  - delivery     : delivery dashboard + daily data-update scheduler
  - sector       : sector explorer
  - common       : shared base.html, login.html, verify_otp.html, access_denied.html,
                   s3.py (S3 upload helper)

(Con Call and the IPO dashboard moved to their own repository.)

Each module registers a Flask blueprint and ships its own templates/services.
DB: `niveshaay_dash` with schemas `universal`, `shareholder`, `reimbursement`, ...
"""
import os
import time
import logging
from datetime import timedelta

from flask import Flask, g, jsonify, request, session

from database import init_db, get_session
import config

# Module blueprints
from modules.auth.routes import bp as auth_bp
from modules.auth.models import User
from modules.shareholder.routes import bp as shareholder_bp
from modules.reimbursement.routes import bp as reimbursement_bp
from modules.us_companies.routes import bp as us_companies_bp
from modules.delivery.routes import bp as delivery_bp
from modules.sector.routes import bp as sector_bp


logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger(__name__)


def create_app() -> Flask:
    app = Flask(
        __name__,
        # Search common/<module>/templates folders for templates.
        # Each module blueprint adds its own template
        # folders via `template_folder=...`; here we set the project-wide
        # default to the `modules/common/templates` folder.
        template_folder='modules/common/templates',
        static_folder='static',
    )
    app.config['MAX_CONTENT_LENGTH'] = config.MAX_CONTENT_LENGTH
    app.secret_key = os.environ.get('FLASK_SECRET_KEY', '')
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)

    # Server clock for the live IST clock in the top bar (base.html). The
    # browser ticks from this, so a wrong laptop clock/time zone doesn't matter.
    @app.route('/api/server-time')
    def server_time():
        return jsonify({'epoch_ms': int(time.time() * 1000)})

    # Filter: convert UTC -> IST for display
    @app.template_filter('ist')
    def to_ist(dt):
        if dt is None:
            return ""
        return (dt + timedelta(hours=5, minutes=30)).strftime('%Y-%m-%d %H:%M')

    @app.before_request
    def check_htmx():
        g.htmx_request = 'HX-Request' in request.headers

    @app.before_request
    def refresh_user_access():
        """Pull fresh access flags from `universal.users` on every request so
        DB changes (admin toggling access_*) take effect immediately — no need
        for the user to log out and back in. If the user has been deleted,
        clear the session."""
        if not session.get('logged_in'):
            return
        # Skip static + auth routes to keep them cheap and avoid loops.
        # Also skip the US-companies search typeahead: it fires on every
        # keystroke and access is already enforced from the session by
        # @access_required, so a remote-DB refresh per keystroke is wasteful.
        path = request.path or ''
        if (path.startswith('/static') or path.startswith('/logout')
                or path.startswith('/verify_otp')
                or path.startswith('/api/server-time')
                or path.startswith('/us-companies/api/search')):
            return
        email = session.get('user_email')
        if not email:
            return
        db = get_session()
        try:
            u = db.query(User).filter_by(email=email).first()
            if u is None:
                session.clear()
                return
            session['user_is_admin'] = bool(u.is_admin)
            session['user_access_shareholder'] = bool(u.access_shareholder)
            session['user_access_concall'] = bool(u.access_concall)
            session['user_access_ipo'] = bool(u.access_ipo)
            session['user_access_reimbursement'] = bool(u.access_reimbursement)
            session['user_access_reimbursement_admin'] = bool(u.access_reimbursement_admin)
            session['user_access_us_companies'] = bool(u.access_us_companies)
            session['user_access_delivery'] = bool(u.access_delivery)
            session['user_access_delivery_admin'] = bool(u.access_delivery_admin)
            session['user_access_sector'] = bool(u.access_sector)
            session['user_role'] = u.role
            session['user_name'] = u.username
        finally:
            db.close()

    @app.context_processor
    def inject_htmx():
        return dict(htmx_request=getattr(g, 'htmx_request', False))

    # Verify DB schemas exist (the actual tables are managed by migrate_db.py)
    init_db()

    # Register blueprints
    app.register_blueprint(auth_bp)
    app.register_blueprint(shareholder_bp)
    app.register_blueprint(reimbursement_bp)
    app.register_blueprint(us_companies_bp)
    app.register_blueprint(delivery_bp)
    app.register_blueprint(sector_bp)

    # Ensure upload folders exist
    os.makedirs(config.UPLOAD_FOLDER, exist_ok=True)

    # Ensure the US-companies tracking tables exist.
    from modules.us_companies.models import ensure_tables as _ensure_usc_tables
    _ensure_usc_tables()

    # Ensure the reimbursement columns / multi-bill table exist (claim_items,
    # claim_item_bills) and copy legacy single bills in as Bill 1.
    from modules.reimbursement.models import ensure_columns as _ensure_reimb_cols
    _ensure_reimb_cols()

    # Ensure the delivery access flags exist on universal.users.
    from modules.delivery.models import ensure_columns as _ensure_delivery_cols
    _ensure_delivery_cols()

    # Ensure the sector access flag + sub-sector tables exist.
    from modules.sector.models import (
        ensure_columns as _ensure_sector_cols,
        ensure_tables as _ensure_sector_tables,
    )
    _ensure_sector_cols()
    _ensure_sector_tables()
    # Seed sector memberships for any CSV company that has none yet (first
    # start, or after the CSV gains new companies).
    from modules.sector import service as _sector_service
    _sector_service.ensure_seeded()

    # Warm the US-companies search list in the background at startup so the
    # search bar filters locally (instant) from the very first keystroke.
    from modules.us_companies import fmp_client as _fmp
    _fmp.preload_universe_async()

    # Start the delivery data-update scheduler (Mon-Fri 19:00 IST). Runs as a
    # background thread in the single gunicorn worker; a Postgres advisory
    # lock prevents overlap with manual admin updates or other instances.
    from modules.delivery.scheduler import start_scheduler as _start_delivery_scheduler
    _start_delivery_scheduler()

    return app


app = create_app()


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5001))
    app.run(debug=True, host='0.0.0.0', port=port)
