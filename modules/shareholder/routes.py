import os
import logging

from flask import Blueprint, render_template, request, jsonify, Response, send_file

from modules.auth.decorators import access_required
from modules.shareholder.services.upload_service import (
    save_upload, parse_upload, confirm_parsed_data, get_upload_history,
    get_upload_data, delete_upload, delete_company, get_companies, get_uploads_for_company,
    save_manual_mapping, allowed_file
)
from modules.shareholder.services.comparison_service import (
    compare_uploads, get_chart_data, get_shareholder_trend,
    get_distribution_data, export_comparison_csv
)
from modules.shareholder.parsers.excel_parser import get_raw_dataframe
from modules.shareholder.parsers.pdf_parser import get_raw_tables

logger = logging.getLogger(__name__)
bp = Blueprint('shareholder', __name__, template_folder='templates')


# ============ PAGE ROUTES ============

@bp.route('/dashboard')
@access_required('shareholder')
def dashboard_page():
    companies = get_companies()
    return render_template('dashboard.html', companies=companies)


@bp.route('/history')
@access_required('shareholder')
def history_page():
    uploads = get_upload_history()
    companies = get_companies()
    return render_template('history.html', uploads=uploads, companies=companies)


@bp.route('/upload')
@access_required('shareholder')
def upload_page():
    from flask import redirect, url_for
    return redirect(url_for('shareholder.dashboard_page'))


# ============ API ROUTES ============

@bp.route('/api/upload', methods=['POST'])
@access_required('shareholder')
def api_upload():
    try:
        if 'file' not in request.files:
            return jsonify({'error': 'No file provided'}), 400
        file = request.files['file']
        if file.filename == '':
            return jsonify({'error': 'No file selected'}), 400
        if not allowed_file(file.filename):
            return jsonify({'error': 'File type not allowed. Use PDF, XLSX, XLS, or CSV.'}), 400

        company_name = request.form.get('company_name', '').strip()
        new_company = request.form.get('new_company', '').strip()
        date_str = request.form.get('date', '')
        if new_company:
            company_name = new_company
        if not company_name:
            return jsonify({'error': 'Company name is required'}), 400
        if not date_str:
            return jsonify({'error': 'Date is required'}), 400

        upload_id = save_upload(file, company_name, date_str)
        return jsonify({'upload_id': upload_id, 'message': 'File uploaded successfully'})
    except Exception as e:
        logger.error(f"Upload error: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/parse/<int:upload_id>', methods=['POST'])
@access_required('shareholder')
def api_parse(upload_id):
    try:
        data = request.get_json(silent=True) or {}
        outstanding_shares = data.get('outstanding_shares')
        result = parse_upload(upload_id, outstanding_shares=outstanding_shares)
        return jsonify(result)
    except Exception as e:
        logger.error(f"Parse error: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/confirm/<int:upload_id>', methods=['POST'])
@access_required('shareholder')
def api_confirm(upload_id):
    try:
        data = request.json.get('data', [])
        if not data:
            return jsonify({'error': 'No data to save'}), 400
        count = confirm_parsed_data(upload_id, data)
        return jsonify({'message': f'Saved {count} shareholder records', 'count': count})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logger.error(f"Confirm error: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/companies', methods=['GET'])
@access_required('shareholder')
def api_companies():
    return jsonify(get_companies())


@bp.route('/api/company/<int:company_id>', methods=['DELETE'])
@access_required('shareholder')
def api_delete_company(company_id):
    try:
        delete_company(company_id)
        return jsonify({'message': 'Company deleted successfully'})
    except Exception as e:
        logger.error(f"Delete company error: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/uploads/<int:company_id>', methods=['GET'])
@access_required('shareholder')
def api_uploads(company_id):
    return jsonify(get_uploads_for_company(company_id))


@bp.route('/api/upload/<int:upload_id>', methods=['GET'])
@access_required('shareholder')
def api_get_upload(upload_id):
    return jsonify(get_upload_data(upload_id))


@bp.route('/api/upload/<int:upload_id>', methods=['DELETE'])
@access_required('shareholder')
def api_delete_upload(upload_id):
    try:
        result = delete_upload(upload_id)
        return jsonify({'message': 'Upload deleted successfully', **result})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/compare', methods=['POST'])
@access_required('shareholder')
def api_compare():
    try:
        upload_id_1 = request.json.get('upload_id_1')
        upload_id_2 = request.json.get('upload_id_2')
        top_n = request.json.get('top_n', 30)
        if not upload_id_1 or not upload_id_2:
            return jsonify({'error': 'Two upload IDs are required'}), 400
        result = compare_uploads(int(upload_id_1), int(upload_id_2), int(top_n))
        return jsonify(result)
    except Exception as e:
        logger.error(f"Compare error: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/chart-data', methods=['POST'])
@access_required('shareholder')
def api_chart_data():
    try:
        upload_id_1 = request.json.get('upload_id_1')
        upload_id_2 = request.json.get('upload_id_2')
        result = get_chart_data(int(upload_id_1), int(upload_id_2))
        return jsonify(result)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/trend', methods=['POST'])
@access_required('shareholder')
def api_trend():
    try:
        company_id = request.json.get('company_id')
        shareholder_name = request.json.get('shareholder_name')
        trend = get_shareholder_trend(int(company_id), shareholder_name)
        return jsonify(trend)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/distribution/<int:upload_id>', methods=['GET'])
@access_required('shareholder')
def api_distribution(upload_id):
    try:
        return jsonify(get_distribution_data(upload_id))
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/export-csv', methods=['POST'])
@access_required('shareholder')
def api_export_csv():
    try:
        upload_id_1 = request.json.get('upload_id_1')
        upload_id_2 = request.json.get('upload_id_2')
        csv_data = export_comparison_csv(int(upload_id_1), int(upload_id_2))
        return Response(
            csv_data,
            mimetype='text/csv',
            headers={'Content-Disposition': 'attachment; filename=comparison_report.csv'}
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/download/<int:upload_id>', methods=['GET'])
@access_required('shareholder')
def api_download(upload_id):
    try:
        from database import get_session
        from modules.shareholder.models import Upload
        db = get_session()
        try:
            upload = db.query(Upload).get(upload_id)
            if not upload:
                return jsonify({'error': 'Upload not found'}), 404
            if not upload.file_path or not os.path.exists(upload.file_path):
                return jsonify({'error': 'Original file not found on server'}), 404
            return send_file(upload.file_path, as_attachment=True, download_name=upload.original_filename)
        finally:
            db.close()
    except Exception as e:
        logger.error(f"Download error: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/raw-data/<int:upload_id>', methods=['GET'])
@access_required('shareholder')
def api_raw_data(upload_id):
    try:
        from database import get_session
        from modules.shareholder.models import Upload
        db = get_session()
        try:
            upload = db.query(Upload).get(upload_id)
            if not upload:
                return jsonify({'error': 'Upload not found'}), 404
            ext = os.path.splitext(upload.file_path)[1].lower()
            if ext in ('.xlsx', '.xls', '.csv'):
                rows, columns = get_raw_dataframe(upload.file_path)
                return jsonify({'rows': rows, 'columns': columns, 'type': 'excel'})
            elif ext == '.pdf':
                raw_rows = get_raw_tables(upload.file_path)
                columns = [f'Col_{i}' for i in range(max(len(r) for r in raw_rows))] if raw_rows else []
                rows = [{f'Col_{i}': r[i] if i < len(r) else '' for i in range(len(columns))} for r in raw_rows]
                return jsonify({'rows': rows[:100], 'columns': columns, 'type': 'pdf'})
        finally:
            db.close()
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@bp.route('/api/manual-map/<int:upload_id>', methods=['POST'])
@access_required('shareholder')
def api_manual_map(upload_id):
    try:
        name_col = request.json.get('name_col')
        shares_col = request.json.get('shares_col')
        pct_col = request.json.get('pct_col')
        cat_col = request.json.get('cat_col')
        raw_data = request.json.get('data', [])
        if not name_col or not shares_col:
            return jsonify({'error': 'Name and shares columns are required'}), 400
        count = save_manual_mapping(upload_id, raw_data, name_col, shares_col, pct_col, cat_col)
        return jsonify({'message': f'Saved {count} records', 'count': count})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500
