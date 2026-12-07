import os
import shutil
import logging
from datetime import datetime
from werkzeug.utils import secure_filename
from database import get_session
from modules.shareholder.models import Company, Upload, Shareholder, Holding
from modules.shareholder.parsers.pdf_parser import parse_pdf, get_raw_tables, get_raw_text
from modules.shareholder.parsers.excel_parser import parse_excel, get_raw_dataframe
from modules.shareholder.parsers.normalizer import normalize_name
import config

logger = logging.getLogger(__name__)


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in config.ALLOWED_EXTENSIONS


def get_or_create_company(name):
    session = get_session()
    try:
        company = session.query(Company).filter(Company.name == name).first()
        if not company:
            company = Company(name=name)
            session.add(company)
            session.commit()
        return company.id
    finally:
        session.close()


def save_upload(file, company_name, date_str):
    """Save uploaded file and return upload record ID. date_str is in YYYY-MM-DD format."""
    if not allowed_file(file.filename):
        raise ValueError(f"File type not allowed: {file.filename}")

    # Parse date
    try:
        dt = datetime.strptime(date_str, '%Y-%m-%d')
        day, month, year = dt.day, dt.month, dt.year
    except ValueError:
        raise ValueError(f"Invalid date format: {date_str}. Expected YYYY-MM-DD.")

    company_id = get_or_create_company(company_name)

    # Create directory structure: uploads/company_name/year/
    company_dir = os.path.join(config.UPLOAD_FOLDER, secure_filename(company_name), str(year))
    os.makedirs(company_dir, exist_ok=True)

    filename = secure_filename(file.filename)
    file_path = os.path.join(company_dir, filename)
    file.save(file_path)

    session = get_session()
    try:
        upload = Upload(
            company_id=company_id,
            day=day,
            month=month,
            year=year,
            original_filename=file.filename,
            file_path=file_path,
            parsed_status='pending'
        )
        session.add(upload)
        session.commit()
        return upload.id
    finally:
        session.close()


def _to_positive_float(value):
    """float(value) if it is a number greater than zero, else None."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _describe_layout(results):
    """Summarise which of shares / percentage the parsed rows carry.

    Shareholder files come in three layouts: shares only, shares + percentage,
    or percentage only. Every view in this module compares share counts, so the
    upload UI must not auto-save rows that have none. The returned keys drive
    that decision in the browser.
    """
    total = len(results)
    with_shares = sum(1 for r in results if _to_positive_float(r.get('shares')))
    with_pct = sum(1 for r in results if _to_positive_float(r.get('percentage')))
    has_shares = total > 0 and with_shares >= 0.5 * total
    has_percentage = total > 0 and with_pct >= 0.5 * total

    if has_shares and has_percentage:
        layout = 'shares_and_percentage'
    elif has_shares:
        layout = 'shares_only'
    elif has_percentage:
        layout = 'percentage_only'
    else:
        layout = 'none'

    warning = None
    if total and not has_shares:
        if has_percentage:
            warning = ('This file lists percentage held but no share counts. '
                       'Enter the total outstanding shares to compute them before saving.')
        else:
            warning = ('No share counts were found in this file. Check the preview and '
                       'use manual column mapping if the columns were misread.')

    return {
        'layout': layout,
        'has_shares': has_shares,
        'has_percentage': has_percentage,
        'rows_with_shares': with_shares,
        'rows_with_percentage': with_pct,
        'needs_outstanding_shares': bool(total) and not has_shares and has_percentage,
        'warning': warning,
    }


def parse_upload(upload_id, outstanding_shares=None):
    """Parse an uploaded file and return preview data.

    `outstanding_shares` (total shares of the company) is optional. When given,
    it fills in whichever of shares / percentage the file lacks.
    """
    session = get_session()
    try:
        upload = session.query(Upload).get(upload_id)
        if not upload:
            raise ValueError(f"Upload {upload_id} not found")

        ext = os.path.splitext(upload.file_path)[1].lower()
        results = []
        confidence = 0

        if ext == '.pdf':
            results, confidence = parse_pdf(upload.file_path)
        elif ext in ('.xlsx', '.xls', '.csv'):
            results, confidence = parse_excel(upload.file_path)
        else:
            raise ValueError(f"Unsupported file type: {ext}")

        # With total outstanding shares, fill in whichever of the two the file
        # lacks: shares from percentage (percentage-only files) or percentage
        # from shares (shares-only files such as Pondy Oxide 13-03-2026).
        total_shares = _to_positive_float(outstanding_shares)
        if total_shares:
            for row in results:
                perc = _to_positive_float(row.get('percentage'))
                shares = _to_positive_float(row.get('shares'))
                if perc and not shares:
                    row['shares'] = int(round(perc / 100.0 * total_shares))
                elif shares and not perc:
                    row['percentage'] = round(shares / total_shares * 100.0, 2)

        return {
            'upload_id': upload_id,
            'filename': upload.original_filename,
            'results': results,
            'confidence': confidence,
            'row_count': len(results),
            **_describe_layout(results),
        }
    finally:
        session.close()


def confirm_parsed_data(upload_id, data):
    """Save confirmed parsed data to database."""
    session = get_session()
    try:
        upload = session.query(Upload).get(upload_id)
        if not upload:
            raise ValueError(f"Upload {upload_id} not found")

        # Normalize all names upfront
        rows = []
        norm_names = set()
        for row in data:
            name = (row.get('name') or '').strip()
            if not name:
                continue
            norm = normalize_name(name)
            norm_names.add(norm)
            rows.append((name, norm, int(float(row.get('shares') or 0)),
                         float(row.get('percentage') or 0), row.get('category') or ''))

        # Every view in this module compares share counts, so a save without a
        # single share count is never useful (this is how the zero-share Pondy
        # Oxide uploads happened). Reject it before touching existing data.
        if rows and not any(shares > 0 for _, _, shares, _, _ in rows):
            raise ValueError(
                'None of the rows has a share count. If the file lists only percentage '
                'held, enter the total outstanding shares so share counts can be '
                'computed, then save again.'
            )

        # Clear any existing holdings for this upload
        session.query(Holding).filter(Holding.upload_id == upload_id).delete()

        # Bulk-fetch existing shareholders in one query
        existing = session.query(Shareholder).filter(
            Shareholder.normalized_name.in_(norm_names)
        ).all()
        shareholder_map = {s.normalized_name: s for s in existing}

        # Create missing shareholders in bulk
        missing = [
            Shareholder(name=name, normalized_name=norm)
            for name, norm, *_ in rows
            if norm not in shareholder_map
        ]
        if missing:
            session.bulk_save_objects(missing, return_defaults=True)
            session.flush()
            # Refresh map with newly created shareholders
            new_shareholders = session.query(Shareholder).filter(
                Shareholder.normalized_name.in_({s.normalized_name for s in missing})
            ).all()
            for s in new_shareholders:
                shareholder_map[s.normalized_name] = s

        # Bulk-insert holdings
        holdings = []
        for name, norm, shares, percentage, category in rows:
            sh = shareholder_map.get(norm)
            if not sh:
                continue
            holdings.append(Holding(
                upload_id=upload_id,
                shareholder_id=sh.id,
                num_shares=shares,
                percentage=percentage,
                raw_name=name,
                category=category
            ))

        session.bulk_save_objects(holdings)
        count = len(holdings)
        upload.parsed_status = 'parsed'
        upload.row_count = count
        session.commit()
        return count
    except ValueError:
        session.rollback()  # validation rejection, reported to the user as-is
        raise
    except Exception as e:
        session.rollback()
        logger.error(f"Error saving parsed data: {e}")
        raise
    finally:
        session.close()


def get_upload_history():
    """Get all uploads with company info."""
    session = get_session()
    try:
        uploads = session.query(Upload, Company).join(Company).order_by(
            Upload.created_at.desc()
        ).all()
        result = []
        for upload, company in uploads:
            result.append({
                'id': upload.id,
                'company_name': company.name,
                'company_id': company.id,
                'day': upload.day,
                'month': upload.month,
                'year': upload.year,
                'filename': upload.original_filename,
                'status': upload.parsed_status,
                'row_count': upload.row_count,
                'created_at': upload.created_at
            })
        return result
    finally:
        session.close()


def get_upload_data(upload_id):
    """Get parsed holdings data for an upload."""
    session = get_session()
    try:
        holdings = session.query(Holding, Shareholder).join(Shareholder).filter(
            Holding.upload_id == upload_id
        ).order_by(Holding.num_shares.desc()).all()

        result = []
        for holding, shareholder in holdings:
            result.append({
                'name': shareholder.name,
                'normalized_name': shareholder.normalized_name,
                'shares': holding.num_shares,
                'percentage': holding.percentage,
                'category': holding.category,
                'raw_name': holding.raw_name
            })
        return result
    finally:
        session.close()


def delete_upload(upload_id):
    """Delete an upload and its data. If it's the last upload for the company, delete the company too."""
    session = get_session()
    try:
        upload = session.query(Upload).get(upload_id)
        if not upload:
            raise ValueError(f"Upload {upload_id} not found")

        company_id = upload.company_id

        # Collect shareholder IDs used by this upload before deleting
        shareholder_ids = [
            row[0] for row in
            session.query(Holding.shareholder_id)
            .filter(Holding.upload_id == upload_id)
            .distinct()
        ]

        # Bulk-delete holdings for this upload
        session.query(Holding).filter(Holding.upload_id == upload_id).delete(synchronize_session=False)

        # Delete file from disk
        if upload.file_path and os.path.exists(upload.file_path):
            try:
                file_path = upload.file_path
                year_dir = os.path.dirname(file_path)
                comp_dir = os.path.dirname(year_dir)
                
                os.remove(file_path)
                
                # Cleanup empty year dir
                if os.path.exists(year_dir) and not os.listdir(year_dir):
                    os.rmdir(year_dir)
                    # Cleanup empty company dir
                    if os.path.exists(comp_dir) and not os.listdir(comp_dir):
                        os.rmdir(comp_dir)
            except OSError as e:
                logger.warning(f"File cleanup failed for upload {upload_id}: {e}")

        session.delete(upload)
        session.flush()

        # Check if company has any remaining uploads
        remaining = session.query(Upload).filter(Upload.company_id == company_id).count()

        # Delete orphaned shareholders (no holdings left anywhere)
        if shareholder_ids:
            still_used = {
                row[0] for row in
                session.query(Holding.shareholder_id)
                .filter(Holding.shareholder_id.in_(shareholder_ids))
                .distinct()
            }
            orphan_ids = [sid for sid in shareholder_ids if sid not in still_used]
            if orphan_ids:
                session.query(Shareholder).filter(
                    Shareholder.id.in_(orphan_ids)
                ).delete(synchronize_session=False)

        # If last upload, delete the company too
        if remaining == 0:
            company = session.query(Company).get(company_id)
            if company:
                session.delete(company)

        session.commit()
        return {'deleted_company': remaining == 0, 'company_id': company_id}
    except Exception as e:
        session.rollback()
        raise
    finally:
        session.close()


def delete_company(company_id):
    """Delete a company and all its data including orphaned shareholders."""
    from sqlalchemy import text
    import shutil # Added import for shutil
    session = get_session()
    try:
        company = session.query(Company).get(company_id)
        if not company:
            raise ValueError(f"Company {company_id} not found")

        # Get all upload IDs for this company
        upload_ids = [u.id for u in session.query(Upload.id).filter(Upload.company_id == company_id)]

        if upload_ids:
            # Collect shareholder IDs referenced by this company's holdings
            shareholder_ids = [
                row[0] for row in
                session.query(Holding.shareholder_id)
                .filter(Holding.upload_id.in_(upload_ids))
                .distinct()
            ]

            # Bulk-delete all holdings for this company
            session.query(Holding).filter(
                Holding.upload_id.in_(upload_ids)
            ).delete(synchronize_session=False)

            # Delete entire company directory from disk
            company_path = os.path.join(config.UPLOAD_FOLDER, secure_filename(company.name))
            if os.path.exists(company_path):
                try:
                    shutil.rmtree(company_path)
                except OSError as e:
                    logger.warning(f"Company directory cleanup failed for {company.name}: {e}")

            # Delete all uploads for this company
            session.query(Upload).filter(Upload.company_id == company_id).delete(synchronize_session=False)

            # Delete shareholders that no longer have any holdings (orphans)
            if shareholder_ids:
                still_used = {
                    row[0] for row in
                    session.query(Holding.shareholder_id)
                    .filter(Holding.shareholder_id.in_(shareholder_ids))
                    .distinct()
                }
                orphan_ids = [sid for sid in shareholder_ids if sid not in still_used]
                if orphan_ids:
                    session.query(Shareholder).filter(
                        Shareholder.id.in_(orphan_ids)
                    ).delete(synchronize_session=False)

        session.delete(company)
        session.commit()
    except Exception as e:
        session.rollback()
        raise
    finally:
        session.close()


def get_companies():
    """Get all companies."""
    session = get_session()
    try:
        companies = session.query(Company).order_by(Company.name).all()
        return [{'id': c.id, 'name': c.name} for c in companies]
    finally:
        session.close()


def get_uploads_for_company(company_id):
    """Get all uploads for a specific company."""
    session = get_session()
    try:
        uploads = session.query(Upload).filter(
            Upload.company_id == company_id,
            Upload.parsed_status == 'parsed'
        ).order_by(Upload.year, Upload.month).all()

        return [{
            'id': u.id,
            'day': u.day,
            'month': u.month,
            'year': u.year,
            'filename': u.original_filename,
            'row_count': u.row_count
        } for u in uploads]
    finally:
        session.close()


def save_manual_mapping(upload_id, raw_data, name_col, shares_col, pct_col=None, cat_col=None):
    """Save data using manual column mapping."""
    results = []
    for row in raw_data:
        name = str(row.get(name_col, '')).strip()
        if not name or name.lower() in ['nan', 'total', 'grand total', '']:
            continue

        shares = 0
        try:
            shares_val = str(row.get(shares_col, '0')).replace(',', '').strip()
            shares = int(float(shares_val)) if shares_val and shares_val.lower() != 'nan' else 0
        except (ValueError, TypeError):
            pass

        percentage = 0.0
        if pct_col:
            try:
                pct_val = str(row.get(pct_col, '0')).replace('%', '').replace(',', '').strip()
                percentage = float(pct_val) if pct_val and pct_val.lower() != 'nan' else 0.0
            except (ValueError, TypeError):
                pass

        category = ''
        if cat_col:
            category = str(row.get(cat_col, '')).strip()
            if category.lower() == 'nan':
                category = ''

        if shares > 0 or percentage > 0:
            results.append({
                'name': name,
                'shares': shares,
                'percentage': percentage,
                'category': category
            })

    if results:
        return confirm_parsed_data(upload_id, results)
    return 0
