"""Sector explorer routes.

Pick a sector and see every company in it; companies can belong to MANY
sectors and MANY sub-sectors, and each company carries one shared note.

Access: everything requires `access_sector` (default TRUE, like delivery).
"""
import logging

from flask import Blueprint, jsonify, render_template, request, session

from modules.auth.decorators import access_required
from modules.sector import service as sector_service

logger = logging.getLogger(__name__)

bp = Blueprint('sector', __name__,
               url_prefix='/sector',
               template_folder='templates')


def _json():
    return request.get_json(silent=True) or {}


def _str(payload, key):
    return (payload.get(key) or '').strip()


# ── Pages ───────────────────────────────────────────────────────────────────

@bp.route('/')
@access_required('sector')
def index():
    return render_template('sector.html',
                           sectors=sector_service.list_sectors())


# ── Companies of a sector ───────────────────────────────────────────────────

@bp.route('/api/companies')
@access_required('sector')
def api_companies():
    sector = (request.args.get('sector') or '').strip()
    if not sector:
        return jsonify({'error': 'sector is required'}), 400
    try:
        companies = sector_service.companies_full(sector)
        if companies is None:
            return jsonify({'error': 'Unknown sector'}), 404
        sub_sectors = sector_service.list_sub_sectors(sector)
    except Exception as e:
        logger.error(f"Sector companies lookup failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to fetch companies'}), 500
    return jsonify({'sector': sector, 'companies': companies,
                    'sub_sectors': sub_sectors})


# ── Sectors ─────────────────────────────────────────────────────────────────

@bp.route('/api/sectors', methods=['POST'])
@access_required('sector')
def api_create_sector():
    try:
        sector, err = sector_service.create_sector(
            _str(_json(), 'name'), session.get('user_email'))
    except Exception as e:
        logger.error(f"Sector create failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to create sector'}), 500
    if err:
        return jsonify({'error': err}), 400
    return jsonify({'sector': sector}), 201


@bp.route('/api/company-sectors', methods=['PUT'])
@access_required('sector')
def api_company_sectors():
    """Add a company to a sector or remove it from one.
    Body: {isin, sector, action: 'add' | 'remove'}"""
    p = _json()
    isin, sector, action = _str(p, 'isin'), _str(p, 'sector'), _str(p, 'action')
    if not isin or not sector or action not in ('add', 'remove'):
        return jsonify({'error': 'isin, sector and action (add|remove) are required'}), 400
    try:
        if action == 'add':
            err = sector_service.add_company_sector(isin, sector, session.get('user_email'))
        else:
            err = sector_service.remove_company_sector(isin, sector)
    except Exception as e:
        logger.error(f"Company sector {action} failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to update company sectors'}), 500
    if err:
        return jsonify({'error': err}), 400
    return jsonify({'ok': True})


# ── Sub-sectors ─────────────────────────────────────────────────────────────

@bp.route('/api/sub-sectors')
@access_required('sector')
def api_list_sub_sectors():
    sector = (request.args.get('sector') or '').strip()
    if not sector:
        return jsonify({'error': 'sector is required'}), 400
    try:
        return jsonify({'sub_sectors': sector_service.list_sub_sectors(sector)})
    except Exception as e:
        logger.error(f"Sub-sector list failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to fetch sub-sectors'}), 500


@bp.route('/api/sub-sectors', methods=['POST'])
@access_required('sector')
def api_create_sub_sector():
    p = _json()
    sector = _str(p, 'sector')
    if not sector:
        return jsonify({'error': 'sector is required'}), 400
    try:
        sub_sector, err = sector_service.create_sub_sector(
            sector, _str(p, 'name'), session.get('user_email'))
    except Exception as e:
        logger.error(f"Sub-sector create failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to create sub-sector'}), 500
    if err:
        return jsonify({'error': err}), 400
    return jsonify({'sub_sector': sub_sector}), 201


@bp.route('/api/sub-sectors/<int:sub_sector_id>', methods=['DELETE'])
@access_required('sector')
def api_delete_sub_sector(sub_sector_id):
    try:
        deleted = sector_service.delete_sub_sector(sub_sector_id)
    except Exception as e:
        logger.error(f"Sub-sector delete failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to delete sub-sector'}), 500
    if not deleted:
        return jsonify({'error': 'Sub-sector not found'}), 404
    return jsonify({'ok': True})


@bp.route('/api/assignment', methods=['PUT'])
@access_required('sector')
def api_assignment():
    """Add a company to / remove it from a sub-sector.
    Body: {sector, isin, sub_sector_id, action: 'add' | 'remove'}"""
    p = _json()
    sector, isin, action = _str(p, 'sector'), _str(p, 'isin'), _str(p, 'action')
    sub_sector_id = p.get('sub_sector_id')
    if not sector or not isin or action not in ('add', 'remove'):
        return jsonify({'error': 'sector, isin and action (add|remove) are required'}), 400
    if not isinstance(sub_sector_id, int):
        return jsonify({'error': 'sub_sector_id must be an integer'}), 400
    try:
        if action == 'add':
            err = sector_service.add_sub_sector_company(sector, isin, sub_sector_id)
        else:
            err = sector_service.remove_sub_sector_company(isin, sub_sector_id)
    except Exception as e:
        logger.error(f"Sub-sector {action} failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to update assignment'}), 500
    if err:
        return jsonify({'error': err}), 400
    return jsonify({'ok': True})


# ── Notes ───────────────────────────────────────────────────────────────────

@bp.route('/api/company-note', methods=['PUT'])
@access_required('sector')
def api_company_note():
    """Set (or clear, with blank text) the shared note of a company."""
    p = _json()
    isin = _str(p, 'isin')
    if not isin:
        return jsonify({'error': 'isin is required'}), 400
    try:
        result, err = sector_service.set_company_note(
            isin, p.get('note') or '', session.get('user_email'))
    except Exception as e:
        logger.error(f"Company note save failed: {e}", exc_info=True)
        return jsonify({'error': 'Failed to save note'}), 500
    if err:
        return jsonify({'error': err}), 400
    return jsonify(result)
