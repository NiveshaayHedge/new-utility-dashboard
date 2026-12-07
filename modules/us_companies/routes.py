"""US Companies — Flask blueprint.

Serves the main page (server-rendered) and thin JSON proxy routes to FMP.
"""
import logging
import re

from flask import Blueprint, render_template, request, jsonify, session

from modules.auth.decorators import access_required
from modules.us_companies import fmp_client
from modules.us_companies.models import TrackedCompany, UserCompany, UserSetting
from database import get_session

logger = logging.getLogger(__name__)


def _normalize_whatsapp(raw):
    """Normalise a WhatsApp number to '+<digits>' or '<digits>'.

    Returns (value, error). Empty input clears the number (value='').
    """
    s = (raw or '').strip()
    if not s:
        return '', None
    # Keep a single leading '+', drop spaces/dashes/parens.
    plus = s.startswith('+')
    digits = re.sub(r'\D', '', s)
    if not (8 <= len(digits) <= 15):
        return None, "Enter a valid WhatsApp number (8–15 digits, with country code)."
    return ('+' + digits) if plus else digits, None


def _saved_whatsapp(db, user_id):
    row = db.query(UserSetting).filter_by(user_id=user_id).first()
    return row.whatsapp_number if row else None

bp = Blueprint(
    'us_companies', __name__,
    template_folder='templates',
    url_prefix='/us-companies',
)


# ── Page route ───────────────────────────────────────────────────────

@bp.route('/')
@access_required('us_companies')
def index():
    # Warm the in-memory company list in the background so the search bar
    # filters locally (instant) instead of hitting FMP on every keystroke.
    fmp_client.preload_universe_async()
    return render_template('us_companies.html')


# ── WhatsApp number (per-user, used for report delivery) ─────────────

@bp.route('/api/whatsapp')
@access_required('us_companies')
def api_whatsapp_get():
    db = get_session()
    try:
        return jsonify({"whatsapp_number": _saved_whatsapp(db, session.get('user_id'))})
    except Exception as e:
        logger.error(f"US Companies whatsapp-get error: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


@bp.route('/api/whatsapp', methods=['POST'])
@access_required('us_companies')
def api_whatsapp_save():
    """Save the user's WhatsApp number and stamp it onto all their entries."""
    data = request.get_json(silent=True) or {}
    number, err = _normalize_whatsapp(data.get('whatsapp_number'))
    if err:
        return jsonify({"error": err}), 400

    uid = session.get('user_id')
    db = get_session()
    try:
        setting = db.query(UserSetting).filter_by(user_id=uid).first()
        if setting is None:
            setting = UserSetting(user_id=uid, whatsapp_number=number)
            db.add(setting)
        else:
            setting.whatsapp_number = number
        # Keep every tracking entry in sync with the canonical number.
        (db.query(UserCompany)
         .filter_by(user_id=uid)
         .update({UserCompany.whatsapp_number: number}))
        db.commit()
        return jsonify({"whatsapp_number": number})
    except Exception as e:
        db.rollback()
        logger.error(f"US Companies whatsapp-save error: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


# ── Tracking API (per-user watchlist) ───────────────────────────────

@bp.route('/api/tracked')
@access_required('us_companies')
def api_tracked_list():
    """Return the companies the current user is tracking (newest first)."""
    db = get_session()
    try:
        rows = (
            db.query(TrackedCompany, UserCompany.created_at)
            .join(UserCompany, UserCompany.company_id == TrackedCompany.id)
            .filter(UserCompany.user_id == session.get('user_id'))
            .order_by(UserCompany.created_at.desc())
            .all()
        )
        return jsonify([
            {
                "symbol": c.symbol,
                "name": c.name,
                "exchange": c.exchange,
                "added_at": added.isoformat() if added else None,
            }
            for c, added in rows
        ])
    except Exception as e:
        logger.error(f"US Companies tracked-list error: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


@bp.route('/api/tracked', methods=['POST'])
@access_required('us_companies')
def api_tracked_add():
    """Add a company to the current user's tracking list.

    Upserts the shared company row by symbol, then creates the user mapping
    (no-op if the user already tracks it).
    """
    data = request.get_json(silent=True) or {}
    symbol = (data.get('symbol') or '').strip().upper()
    if not symbol:
        return jsonify({"error": "symbol is required"}), 400
    name = (data.get('name') or '').strip() or None
    exchange = (data.get('exchange') or '').strip() or None

    db = get_session()
    try:
        company = db.query(TrackedCompany).filter_by(symbol=symbol).first()
        if company is None:
            company = TrackedCompany(symbol=symbol, name=name, exchange=exchange)
            db.add(company)
            db.flush()  # assign company.id
        else:
            # Backfill metadata we may have learned since the row was created.
            if name and not company.name:
                company.name = name
            if exchange and not company.exchange:
                company.exchange = exchange

        already = (
            db.query(UserCompany)
            .filter_by(user_id=session.get('user_id'), company_id=company.id)
            .first()
        )
        if already is None:
            db.add(UserCompany(
                user_id=session.get('user_id'),
                user_email=session.get('user_email'),
                user_name=session.get('user_name'),
                company_id=company.id,
                whatsapp_number=_saved_whatsapp(db, session.get('user_id')),
            ))
        db.commit()
        return jsonify({
            "symbol": company.symbol,
            "name": company.name,
            "exchange": company.exchange,
            "tracked": True,
        })
    except Exception as e:
        db.rollback()
        logger.error(f"US Companies track-add error: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


@bp.route('/api/tracked/<symbol>', methods=['DELETE'])
@access_required('us_companies')
def api_tracked_remove(symbol):
    """Remove a company from the current user's tracking list.

    Deletes the user's mapping. If no other user still tracks the company, the
    shared company row is removed too so the catalog doesn't keep orphans.
    """
    sym = (symbol or '').strip().upper()
    db = get_session()
    try:
        company = db.query(TrackedCompany).filter_by(symbol=sym).first()
        if company is not None:
            (db.query(UserCompany)
             .filter_by(user_id=session.get('user_id'), company_id=company.id)
             .delete())
            db.flush()
            # If nobody tracks it anymore, drop the company row as well.
            remaining = (db.query(UserCompany)
                         .filter_by(company_id=company.id)
                         .count())
            if remaining == 0:
                db.delete(company)
            db.commit()
        return jsonify({"symbol": sym, "tracked": False})
    except Exception as e:
        db.rollback()
        logger.error(f"US Companies track-remove error: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


# ── JSON API proxy routes ────────────────────────────────────────────

@bp.route('/api/search')
@access_required('us_companies')
def api_search():
    try:
        q = request.args.get('q', '')
        return jsonify(fmp_client.search(q))
    except Exception as e:
        logger.error(f"US Companies search error: {e}")
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/overview')
@access_required('us_companies')
def api_overview(symbol):
    try:
        return jsonify(fmp_client.overview(symbol))
    except Exception as e:
        logger.error(f"US Companies overview error: {e}")
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/statements/<stmt_type>')
@access_required('us_companies')
def api_statements(symbol, stmt_type):
    try:
        period = request.args.get('period', 'annual')
        limit = int(request.args.get('limit', 10))
        return jsonify(fmp_client.statements(symbol, stmt_type, period, limit))
    except Exception as e:
        logger.error(f"US Companies statements error: {e}")
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/key-metrics')
@access_required('us_companies')
def api_key_metrics(symbol):
    try:
        period = request.args.get('period', 'annual')
        return jsonify(fmp_client.key_metrics(symbol, period))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/ratios')
@access_required('us_companies')
def api_ratios(symbol):
    try:
        period = request.args.get('period', 'annual')
        return jsonify(fmp_client.ratios(symbol, period))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/estimates')
@access_required('us_companies')
def api_estimates(symbol):
    try:
        period = request.args.get('period', 'annual')
        return jsonify(fmp_client.estimates(symbol, period))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/analyst-activity')
@access_required('us_companies')
def api_analyst_activity(symbol):
    try:
        return jsonify(fmp_client.analyst_activity(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/prices')
@access_required('us_companies')
def api_prices(symbol):
    try:
        return jsonify(fmp_client.prices(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/peers')
@access_required('us_companies')
def api_peers(symbol):
    try:
        return jsonify(fmp_client.peers(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/segments/<kind>')
@access_required('us_companies')
def api_segments(symbol, kind):
    try:
        period = request.args.get('period', 'annual')
        return jsonify(fmp_client.segments(symbol, kind, period))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/dividends')
@access_required('us_companies')
def api_dividends(symbol):
    try:
        return jsonify(fmp_client.dividends(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/splits')
@access_required('us_companies')
def api_splits(symbol):
    try:
        return jsonify(fmp_client.splits(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/filings')
@access_required('us_companies')
def api_filings(symbol):
    try:
        return jsonify(fmp_client.filings(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/news')
@access_required('us_companies')
def api_news(symbol):
    try:
        return jsonify(fmp_client.news(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/earnings')
@access_required('us_companies')
def api_earnings(symbol):
    try:
        return jsonify(fmp_client.earnings(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/transcript-dates')
@access_required('us_companies')
def api_transcript_dates(symbol):
    try:
        return jsonify(fmp_client.transcript_dates(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/transcript')
@access_required('us_companies')
def api_transcript(symbol):
    try:
        year = request.args.get('year')
        quarter = request.args.get('quarter')
        if not year or not quarter:
            return jsonify({"error": "year and quarter are required"}), 400
        return jsonify(fmp_client.transcript(symbol, year, quarter))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/press-releases')
@access_required('us_companies')
def api_press_releases(symbol):
    try:
        return jsonify(fmp_client.press_releases(symbol))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route('/api/company/<symbol>/institutional')
@access_required('us_companies')
def api_institutional(symbol):
    try:
        return jsonify(fmp_client.institutional_ownership(symbol))
    except Exception as e:
        logger.error(f"US Companies institutional error: {e}")
        return jsonify({"error": str(e)}), 500
