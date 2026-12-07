"""Delivery Dashboard routes — ported from the standalone FastAPI app into the
merged dashboard's blueprint pattern.

Access: every page/API requires `access_delivery`. The admin page and
`/admin/api/*` additionally require `access_delivery_admin` (a separate
per-user flag, FALSE by default — same pattern as reimbursement admin).
"""
import logging
from datetime import date, timedelta

from flask import (Blueprint, jsonify, redirect, render_template, request,
                   session, url_for)

from modules.auth.decorators import access_required
from modules.delivery import service as delivery_service

logger = logging.getLogger(__name__)

bp = Blueprint('delivery', __name__,
               url_prefix='/delivery',
               template_folder='templates',
               static_folder='static',
               static_url_path='/delivery/static')


def _is_delivery_admin() -> bool:
    return bool(session.get('user_access_delivery_admin'))


# ── Pages ───────────────────────────────────────────────────────────────────

@bp.route('/')
@access_required('delivery')
def index():
    return render_template('delivery.html',
                           is_delivery_admin=_is_delivery_admin())


@bp.route('/result-movement')
@access_required('delivery')
def result_movement_page():
    return render_template('delivery_result_movement.html',
                           is_delivery_admin=_is_delivery_admin())


@bp.route('/admin')
@access_required('delivery')
def admin_page():
    if not _is_delivery_admin():
        return redirect(url_for('delivery.index'))
    from modules.delivery.data_update.maxDate import last_date
    try:
        nse_date = last_date("NSE") or "Unknown"
        bse_date = last_date("BSE") or "Unknown"
    except Exception:
        nse_date = bse_date = "Unknown"
    return render_template('delivery_admin.html',
                           nse_date=nse_date, bse_date=bse_date,
                           is_delivery_admin=True)


# ── Data APIs ───────────────────────────────────────────────────────────────

@bp.route('/api/stocks')
@access_required('delivery')
def api_stocks():
    try:
        return jsonify(delivery_service.list_stocks())
    except Exception as e:
        logger.error(f"Delivery stocks list failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to fetch stocks'}), 500


@bp.route('/api/stock-data')
@access_required('delivery')
def api_stock_data():
    try:
        data = delivery_service.stock_data(
            stock=request.args.get('stock', ''),
            start_date=request.args.get('start_date', ''),
            end_date=request.args.get('end_date', ''),
            aggregation=request.args.get('aggregation', 'Day'),
        )
        return jsonify(data)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logger.error(f"Delivery stock-data failed: {e}", exc_info=True)
        return jsonify({'error': 'Internal Server Error'}), 500


@bp.route('/api/latest-dates')
@access_required('delivery')
def api_latest_dates():
    """Latest available data date per exchange — shown in the UI so users can
    see when BSE lags NSE (BSE publishes its delivery file later in the
    evening, so it is often one trading day behind until the next update)."""
    from modules.delivery.data_update.maxDate import last_date
    try:
        nse = last_date('NSE')
        bse = last_date('BSE')
        return jsonify({'NSE': nse.isoformat() if nse else None,
                        'BSE': bse.isoformat() if bse else None})
    except Exception as e:
        logger.error(f"Delivery latest-dates failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to fetch latest dates'}), 500


@bp.route('/api/analysis/daily')
@access_required('delivery')
def api_analysis_daily():
    source = (request.args.get('source') or 'NSE').upper()
    if source not in ('NSE', 'BSE', 'COMBINED'):
        return jsonify({'error': 'Source must be NSE, BSE, or COMBINED'}), 400
    try:
        data = delivery_service.daily_ath(source, request.args.get('date', '0'))
        if data is None:
            return jsonify({'error': 'Analysis failed or no data found'}), 404
        return jsonify({'success': True, 'data': data})
    except Exception as e:
        logger.error(f"Delivery daily analysis failed: {e}", exc_info=True)
        return jsonify({'error': 'Analysis failed'}), 500


@bp.route('/api/analysis/weekly')
@access_required('delivery')
def api_analysis_weekly():
    source = (request.args.get('source') or 'NSE').upper()
    if source not in ('NSE', 'BSE', 'COMBINED'):
        return jsonify({'error': 'Source must be NSE, BSE, or COMBINED'}), 400
    try:
        return jsonify({'success': True, 'data': delivery_service.weekly_ath(source)})
    except Exception as e:
        logger.error(f"Delivery weekly analysis failed: {e}", exc_info=True)
        return jsonify({'error': 'Analysis failed'}), 500


@bp.route('/api/db-explorer')
@access_required('delivery')
def api_db_explorer():
    try:
        return jsonify(delivery_service.db_explorer())
    except Exception as e:
        logger.error(f"Delivery db-explorer failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load database structure'}), 500


@bp.route('/api/result-movement')
@access_required('delivery')
def api_result_movement():
    schema = request.args.get('schema')
    table = request.args.get('table')
    if not schema or not table:
        return jsonify({'error': 'schema and table are required'}), 400
    try:
        return jsonify(delivery_service.result_movement(schema, table))
    except LookupError as e:
        return jsonify({'error': str(e)}), 404
    except Exception as e:
        logger.error(f"Delivery result-movement failed: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


# ── Admin APIs (access_delivery_admin required, 403 otherwise) ─────────────

@bp.route('/admin/api/update/<exchange>', methods=['POST'])
@access_required('delivery')
def admin_trigger_update(exchange):
    if not _is_delivery_admin():
        return jsonify({'error': 'Unauthorized access'}), 403
    exchange = exchange.upper()
    if exchange not in ('NSE', 'BSE'):
        return jsonify({'error': 'Exchange must be nse or bse'}), 400
    from modules.delivery.data_update.maxDate import last_date
    try:
        today = date.today()
        current_db_date = last_date(exchange)
        start = current_db_date if current_db_date else (today - timedelta(days=30))
        if start < today:
            # Run synchronously so the admin UI's loader reflects real progress
            # (same behaviour as the standalone app).
            if exchange == 'NSE':
                from modules.delivery.data_update.nseUpdate import nse_up
                nse_up(start, today)
            else:
                from modules.delivery.data_update.bseUpdate import bse_up
                bse_up(start, today)
            updated_date = last_date(exchange)
            return jsonify({'status': 'success',
                            'message': f'{exchange} Data Updated up to {updated_date}',
                            'last_date': str(updated_date)})
        return jsonify({'status': 'info',
                        'message': f'{exchange} already up-to-date ({start})',
                        'last_date': str(start)})
    except Exception as e:
        logger.error(f"Delivery {exchange} update failed: {e}", exc_info=True)
        return jsonify({'detail': str(e)}), 500


@bp.route('/admin/api/stocks', methods=['GET'])
@access_required('delivery')
def admin_stocks_list():
    if not _is_delivery_admin():
        return jsonify({'error': 'Unauthorized access'}), 403
    try:
        return jsonify({'data': delivery_service.admin_list_stocks()})
    except Exception as e:
        logger.error(f"Delivery admin stocks failed: {e}", exc_info=True)
        return jsonify({'detail': str(e)}), 500


@bp.route('/admin/api/stocks', methods=['POST'])
@access_required('delivery')
def admin_stocks_add():
    if not _is_delivery_admin():
        return jsonify({'error': 'Unauthorized access'}), 403
    data = request.json or {}
    symbol = (data.get('symbol') or '').strip()
    if not symbol:
        return jsonify({'detail': 'Symbol is required'}), 400
    try:
        delivery_service.admin_add_stock(
            symbol=symbol,
            scrip=data.get('scrip'),
            nse=int(data.get('nse') or 0),
            bse=int(data.get('bse') or 0))
        return jsonify({'status': 'success',
                        'message': f'Stock {symbol} added successfully'})
    except ValueError as e:
        return jsonify({'detail': str(e)}), 400
    except Exception as e:
        logger.error(f"Delivery add stock failed: {e}", exc_info=True)
        return jsonify({'detail': str(e)}), 500


@bp.route('/admin/api/stocks/<symbol>', methods=['PUT'])
@access_required('delivery')
def admin_stocks_update(symbol):
    if not _is_delivery_admin():
        return jsonify({'error': 'Unauthorized access'}), 403
    data = request.json or {}
    try:
        delivery_service.admin_update_stock(
            symbol=symbol,
            scrip=data.get('scrip'),
            nse=int(data.get('nse') or 0),
            bse=int(data.get('bse') or 0))
        return jsonify({'status': 'success',
                        'message': f'Stock {symbol} updated successfully'})
    except Exception as e:
        logger.error(f"Delivery update stock failed: {e}", exc_info=True)
        return jsonify({'detail': str(e)}), 500


@bp.route('/admin/api/test-nse-connection')
@access_required('delivery')
def admin_test_nse():
    if not _is_delivery_admin():
        return jsonify({'error': 'Unauthorized access'}), 403
    try:
        from modules.delivery.data_update.nseUpdate import test_nse_connectivity
        return jsonify({'status': 'success', 'results': test_nse_connectivity()})
    except Exception as e:
        return jsonify({'detail': str(e)}), 500
