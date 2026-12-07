import io
import os
import re
import uuid
import zipfile
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from flask import (
    Blueprint, render_template, request, jsonify, session, send_file, redirect,
    url_for
)
from werkzeug.utils import secure_filename
from werkzeug.datastructures import FileStorage
from sqlalchemy import func
from sqlalchemy.orm import object_session

from modules.auth.decorators import login_required, access_required
from modules.reimbursement.models import (
    Claim, ClaimItem, ClaimItemBill, OrgCardPayment, OrgCardBill,
    Notification, StatusHistory
)
from modules.reimbursement import pdf_builder, notify
from modules.common.s3 import (
    upload_file, delete_file, download_bytes, generate_presigned_url
)
from database import get_session
import config

logger = logging.getLogger(__name__)
bp = Blueprint('reimbursement', __name__,
               url_prefix='/reimbursement',
               template_folder='templates')

# Bill files: screenshots (images) or PDF bills. PDFs are rasterized into the
# generated claim PDF; images are embedded directly.
ALLOWED_BILL_EXTS = {'pdf', 'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'}

# Every expense line carries 1 to 5 bill files, kept in the order attached.
MAX_BILLS_PER_ITEM = 5
BILL_FOLDER = 'reimbursements/bills'
# office = normal office expense; online = paid online (payment method required).
PAYMENT_TYPES = ('office', 'online')


def _reimbursement_access(f):
    """Decorator: user must have access_reimbursement."""
    return access_required('reimbursement')(f)


# ============ SERIALIZERS / HELPERS ============

IST_OFFSET = timedelta(hours=5, minutes=30)


def _ist(dt, fmt='%d %b %Y %H:%M'):
    """Times are stored in UTC (datetime.utcnow); show them in Indian time."""
    return (dt + IST_OFFSET).strftime(fmt) if dt else ''


def _current_admin():
    """(name, email) of the logged-in admin, for "action by" / "remark by".
    Name falls back to the part of the e-mail before '@' when blank."""
    email = (session.get('user_email') or '').strip()
    name = (session.get('user_name') or '').strip() or email.split('@')[0]
    return (name or None), (email or None)


def _admin_fields(row):
    """Who last actioned / remarked a claim or org-card entry. Only sent to
    admin pages; empty strings for rows reviewed before this was tracked."""
    return {
        'action_by_name': row.action_by_name or '',
        'action_by_email': row.action_by_email or '',
        'remark_by_name': row.remark_by_name or '',
    }


MAX_REMARK_LEN = 1000


def _is_admin():
    return bool(session.get('user_access_reimbursement_admin', False))


def _record_history(db, entity_type, entity_id, old_status, new_status, remark,
                    by_name=None, by_email=None):
    """Add one row to reimbursement.status_history (committed by the caller)."""
    if by_name is None and by_email is None:
        by_name, by_email = _current_admin()
    db.add(StatusHistory(entity_type=entity_type, entity_id=entity_id,
                         changed_by_name=by_name, changed_by_email=by_email,
                         old_status=old_status, new_status=new_status,
                         remark=(remark or None)))


def _file_redirect(path, name, mimetype=None):
    """Redirect to a short-lived S3 link for one stored file.

    Default: the file OPENS in the browser (PDF viewer / image). With
    ?dl=1 in the URL it downloads instead."""
    download = request.args.get('dl') == '1'
    signed = generate_presigned_url(
        path,
        target_bucket=config.S3_BUCKET_REIMBURSEMENT,
        download_name=name or 'file',
        inline=not download,
        content_type=mimetype or None,
    )
    if not signed:
        return jsonify({'error': 'Could not generate the file link'}), 500
    return redirect(signed)


def _sorted_bills(item):
    return sorted(item.bills, key=lambda b: (b.position or 0, b.id or 0))


def _item_dict(item):
    bills = _sorted_bills(item)
    return {
        'id': item.id,
        'sn': item.sn,
        'item_date': item.item_date.strftime('%Y-%m-%d') if item.item_date else '',
        'description': item.description or '',
        'amount': float(item.amount) if item.amount else 0,
        'payment_type': item.payment_type or 'office',
        'payment_method': item.payment_method or '',
        'comment': item.comment or '',
        'bills': [{'position': b.position, 'bill_filename': b.bill_filename or ''}
                  for b in bills],
        'has_bill': bool(bills),
    }


def _claim_dict(c, admin=False):
    d = {
        'id': c.id,
        'title': c.title,
        'user_name': c.user_name or c.user_email,
        'user_email': c.user_email,
        'date_from': c.date_from.strftime('%d %b %Y') if c.date_from else '',
        'date_to': c.date_to.strftime('%d %b %Y') if c.date_to else '',
        'total_amount': float(c.total_amount) if c.total_amount else 0,
        'status': c.status or 'pending',
        'admin_remark': c.admin_remark or '',
        'pdf_filename': c.pdf_filename or '',
        'status_updated_at': _ist(c.status_updated_at),
        'created_at': _ist(c.created_at),
        'items': [_item_dict(i) for i in c.items],
    }
    if admin:
        d.update(_admin_fields(c))
    return d


def _editable_claim_dict(c):
    """Form-friendly serialization (ISO dates) for the new/edit pages."""
    return {
        'id': c.id,
        'title': c.title or '',
        'status': c.status or 'pending',
        'date_from': c.date_from.strftime('%Y-%m-%d') if c.date_from else '',
        'date_to': c.date_to.strftime('%Y-%m-%d') if c.date_to else '',
        'total_amount': float(c.total_amount) if c.total_amount else 0,
        'items': [_item_dict(i) for i in c.items],
    }


def _parse_amount(raw):
    try:
        return Decimal(str(raw or 0))
    except (InvalidOperation, ValueError):
        return Decimal('0')


def _recalc_total(claim):
    claim.total_amount = sum((i.amount or Decimal('0')) for i in claim.items) or Decimal('0')


def _renumber(claim):
    for idx, it in enumerate(sorted(claim.items, key=lambda x: (x.sn or 0, x.id or 0)), start=1):
        it.sn = idx


def _allowed_bill(filename):
    ext = (filename.rsplit('.', 1)[-1] if '.' in filename else '').lower()
    return ext in ALLOWED_BILL_EXTS


def _item_bill_paths(item):
    """Every S3 object that belongs to a line (new bill rows + the legacy
    single bill, de-duplicated because the migration copies one into the other)."""
    paths = []
    for b in item.bills:
        if b.bill_path and b.bill_path not in paths:
            paths.append(b.bill_path)
    if item.bill_path and item.bill_path not in paths:
        paths.append(item.bill_path)
    return paths


def _delete_s3_paths(paths):
    for p in paths:
        if p and p.startswith('http'):
            try:
                delete_file(p, target_bucket=config.S3_BUCKET_REIMBURSEMENT)
            except Exception as e:
                logger.error(f"S3 delete failed for {p}: {e}")


def _get_owned_claim(db, claim_id, require_editable=True):
    """Fetch a claim the current user owns. If require_editable, the claim must
    be a draft or pending. Returns (claim, error_response_or_None)."""
    claim = db.query(Claim).filter_by(id=claim_id).first()
    if not claim:
        return None, (jsonify({'error': 'Claim not found'}), 404)
    if claim.user_id != session.get('user_id'):
        return None, (jsonify({'error': 'Access denied'}), 403)
    if require_editable and (claim.status or 'pending') not in ('draft', 'pending'):
        return None, (jsonify({'error': 'This claim can no longer be edited'}), 400)
    return claim, None


def _apply_header(claim, title, date_from, date_to):
    """Apply header fields to a claim. Returns an error string or None."""
    if not title:
        return 'Title is required'
    if not date_from or not date_to:
        return 'Date range is required'
    try:
        df = datetime.strptime(date_from, '%Y-%m-%d').date()
        dt = datetime.strptime(date_to, '%Y-%m-%d').date()
    except ValueError:
        return 'Invalid date format'
    if df > dt:
        return 'From date must be before To date'
    claim.title = title
    claim.date_from = df
    claim.date_to = dt
    return None


# ============ PAGE ROUTES ============

@bp.route('/')
@_reimbursement_access
def index():
    """Dashboard — own claims (including drafts) for regular users."""
    db = get_session()
    try:
        claims = (db.query(Claim)
                  .filter_by(user_id=session.get('user_id'))
                  .order_by(Claim.created_at.desc())
                  .all())
        claims_data = [_claim_dict(c) for c in claims]
        return render_template('reimbursement.html', claims=claims_data)
    finally:
        db.close()


@bp.route('/admin')
@_reimbursement_access
def admin():
    """Dashboard — all submitted claims for admin (drafts excluded)."""
    if not session.get('user_access_reimbursement_admin', False):
        from flask import url_for
        return redirect(url_for('reimbursement.index'))

    db = get_session()
    try:
        claims = (db.query(Claim)
                  .filter(Claim.status != 'draft')
                  .order_by(Claim.created_at.desc())
                  .all())
        claims_data = [_claim_dict(c, admin=True) for c in claims]
        return render_template('reimbursement_admin.html', claims=claims_data)
    finally:
        db.close()


@bp.route('/new')
@_reimbursement_access
def new_claim():
    """New claim page. Resumes the user's saved draft (cart) if one exists."""
    db = get_session()
    try:
        draft = (db.query(Claim)
                 .filter_by(user_id=session.get('user_id'), status='draft')
                 .order_by(Claim.created_at.desc())
                 .first())
        claim_data = _editable_claim_dict(draft) if draft else None
        return render_template('reimbursement_new.html', claim=claim_data)
    finally:
        db.close()


@bp.route('/edit/<int:claim_id>')
@_reimbursement_access
def edit_claim(claim_id):
    """Edit page — only the owner can edit, and only while draft/pending."""
    db = get_session()
    try:
        claim = db.query(Claim).filter_by(id=claim_id).first()
        if not claim or claim.user_id != session.get('user_id'):
            return redirect('/reimbursement/')
        if (claim.status or 'pending') not in ('draft', 'pending'):
            return redirect('/reimbursement/')
        return render_template('reimbursement_edit.html',
                               claim=_editable_claim_dict(claim))
    finally:
        db.close()


# ============ CLAIM SUMMARY PDF ============

class _PdfError(Exception):
    """Summary PDF could not be built/uploaded; message is shown to the user."""


def _build_and_upload_claim_pdf(claim):
    """Build the summary PDF from the claim's lines + bills, upload it and
    point claim.pdf_path at it. Returns the previous PDF path (delete it only
    after the caller's commit). Raises _PdfError."""
    ordered = sorted(claim.items, key=lambda x: (x.sn or 0, x.id or 0))
    pdf_items = []
    for it in ordered:
        bill_blobs = []
        for b in _sorted_bills(it):
            try:
                content = download_bytes(b.bill_path,
                                         target_bucket=config.S3_BUCKET_REIMBURSEMENT)
            except Exception as e:
                logger.error(f"Bill download failed (item {it.id}, pos {b.position}): {e}")
                raise _PdfError(f'Could not read bill {b.position} of entry {it.sn}')
            bill_blobs.append({
                'position': b.position,
                'content': content,
                'mimetype': b.bill_mimetype,
                'filename': b.bill_filename,
            })
        pdf_items.append({
            'sn': it.sn,
            'item_date': it.item_date.strftime('%Y-%m-%d') if it.item_date else '',
            'description': it.description or '',
            'amount': it.amount,
            'payment_type': it.payment_type or 'office',
            'payment_method': it.payment_method or '',
            'comment': it.comment or '',
            'bills': bill_blobs,
        })

    claim_meta = {
        'title': claim.title,
        'user_name': claim.user_name or claim.user_email,
        'user_email': claim.user_email,
        'date_from': claim.date_from.strftime('%d %b %Y') if claim.date_from else '',
        'date_to': claim.date_to.strftime('%d %b %Y') if claim.date_to else '',
        'total_amount': claim.total_amount,
    }

    try:
        pdf_bytes = pdf_builder.build_claim_pdf(claim_meta, pdf_items)
    except Exception as e:
        logger.error(f"PDF generation failed: {e}")
        raise _PdfError('Could not generate the claim PDF')

    pdf_name = f"claim_{claim.id}.pdf"
    pdf_fs = FileStorage(
        stream=io.BytesIO(pdf_bytes),
        filename=pdf_name,
        content_type='application/pdf',
    )
    old_pdf_path = claim.pdf_path
    try:
        new_pdf_path = upload_file(pdf_fs, 'reimbursements',
                                   target_bucket=config.S3_BUCKET_REIMBURSEMENT)
    except Exception as e:
        logger.error(f"Generated PDF upload failed: {e}")
        raise _PdfError('Could not upload the generated PDF')

    claim.pdf_path = new_pdf_path
    claim.pdf_filename = pdf_name
    return old_pdf_path


def _delete_old_pdf(old_pdf_path, claim):
    if old_pdf_path and old_pdf_path != claim.pdf_path and old_pdf_path.startswith('http'):
        delete_file(old_pdf_path, target_bucket=config.S3_BUCKET_REIMBURSEMENT)


# ============ DRAFT / CART API ============

def _ensure_draft(db, claim_id, title, date_from, date_to):
    """Return (claim, error). If claim_id given, fetch that owned editable claim;
    otherwise reuse the user's open draft or create a new one. Header fields are
    applied in all cases."""
    if claim_id:
        claim, err = _get_owned_claim(db, claim_id)
        if err:
            return None, err
        msg = _apply_header(claim, title, date_from, date_to)
        if msg:
            return None, (jsonify({'error': msg}), 400)
        return claim, None

    claim = (db.query(Claim)
             .filter_by(user_id=session.get('user_id'), status='draft')
             .order_by(Claim.created_at.desc())
             .first())
    if claim is not None:
        msg = _apply_header(claim, title, date_from, date_to)
        if msg:
            return None, (jsonify({'error': msg}), 400)
        return claim, None

    # New draft: apply (and validate) the header BEFORE flushing, since
    # date_from / date_to are NOT NULL on the table.
    claim = Claim(
        user_id=session.get('user_id'),
        user_email=session.get('user_email', ''),
        user_name=session.get('user_name', ''),
        status='draft',
        total_amount=Decimal('0'),
    )
    msg = _apply_header(claim, title, date_from, date_to)
    if msg:
        return None, (jsonify({'error': msg}), 400)
    db.add(claim)
    db.flush()
    return claim, None


@bp.route('/api/claim/header', methods=['POST'])
@_reimbursement_access
def api_save_header():
    """Persist the claim header (title + dates) to a draft/editable claim so it
    survives a reload even before any entries are added."""
    db = get_session()
    try:
        claim_id = request.form.get('claim_id') or None
        if claim_id:
            claim_id = int(claim_id)
        claim, err = _ensure_draft(
            db, claim_id,
            request.form.get('title', '').strip(),
            request.form.get('date_from', '').strip(),
            request.form.get('date_to', '').strip(),
        )
        if err:
            return err
        db.commit()
        return jsonify({'claim_id': claim.id})
    except Exception as e:
        db.rollback()
        logger.error(f"Header save error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/claim/item', methods=['POST'])
@_reimbursement_access
def api_add_item():
    """Add one expense entry (type, optional comment, 1-5 bills) to the cart/draft."""
    db = get_session()
    uploaded = []            # S3 paths uploaded in this request (cleaned up on failure)
    committed = False
    try:
        # ---- validate everything BEFORE touching S3 or the database ----
        payment_type = request.form.get('payment_type', '').strip().lower()
        if payment_type not in PAYMENT_TYPES:
            return jsonify({'error': 'Select the expense type: Office or Online'}), 400

        payment_method = request.form.get('payment_method', '').strip()
        if payment_type == 'online' and not payment_method:
            return jsonify({'error': 'Payment method is required for an online payment'}), 400

        comment = request.form.get('comment', '').strip()

        # 'bills' is the multi-file field; 'bill' kept for older cached pages.
        files = [f for f in (request.files.getlist('bills') + request.files.getlist('bill'))
                 if f and f.filename]
        if not files:
            return jsonify({'error': 'Attach at least one bill / screenshot for every entry'}), 400
        if len(files) > MAX_BILLS_PER_ITEM:
            return jsonify({'error': f'You can attach at most {MAX_BILLS_PER_ITEM} bills to one entry'}), 400
        for f in files:
            if not _allowed_bill(f.filename):
                return jsonify({'error': 'Bills must be an image (PNG/JPG/etc.) or a PDF'}), 400

        item_date = request.form.get('item_date', '').strip()
        if not item_date:
            return jsonify({'error': 'Entry date is required'}), 400
        try:
            item_date_d = datetime.strptime(item_date, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Invalid entry date'}), 400

        amount = _parse_amount(request.form.get('amount', '0'))
        if amount <= 0:
            return jsonify({'error': 'Amount must be greater than 0'}), 400

        claim_id = request.form.get('claim_id') or None
        if claim_id:
            claim_id = int(claim_id)
        claim, err = _ensure_draft(
            db, claim_id,
            request.form.get('title', '').strip(),
            request.form.get('date_from', '').strip(),
            request.form.get('date_to', '').strip(),
        )
        if err:
            return err

        # ---- upload each file to S3 (in order), then insert positions 1..n ----
        stored = []
        try:
            for f in files:
                path = upload_file(f, BILL_FOLDER,
                                   target_bucket=config.S3_BUCKET_REIMBURSEMENT)
                uploaded.append(path)
                stored.append((path, secure_filename(f.filename) or 'bill', f.mimetype or ''))
        except Exception as e:
            logger.error(f"Bill S3 upload failed: {e}")
            _delete_s3_paths(uploaded)
            db.rollback()
            return jsonify({'error': 'Failed to upload bill'}), 500

        next_sn = (max([i.sn or 0 for i in claim.items], default=0)) + 1
        item = ClaimItem(
            claim_id=claim.id,
            sn=next_sn,
            item_date=item_date_d,
            description=request.form.get('description', '').strip(),
            amount=amount,
            payment_type=payment_type,
            payment_method=payment_method,
            comment=comment,
        )
        for pos, (path, name, mime) in enumerate(stored, start=1):
            item.bills.append(ClaimItemBill(position=pos, bill_path=path,
                                            bill_filename=name, bill_mimetype=mime))
        claim.items.append(item)
        db.flush()
        _recalc_total(claim)
        db.commit()
        committed = True

        return jsonify({
            'claim_id': claim.id,
            'item': _item_dict(item),
            'total_amount': float(claim.total_amount),
        })
    except Exception as e:
        db.rollback()
        if not committed:
            _delete_s3_paths(uploaded)
        logger.error(f"Add item error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/item/<int:item_id>/delete', methods=['POST'])
@_reimbursement_access
def api_delete_item(item_id):
    """Remove an entry from the cart/draft and delete its bill from S3."""
    db = get_session()
    try:
        item = db.query(ClaimItem).filter_by(id=item_id).first()
        if not item:
            return jsonify({'error': 'Entry not found'}), 404
        claim, err = _get_owned_claim(db, item.claim_id)
        if err:
            return err

        bill_paths = _item_bill_paths(item)      # every bill file of this line
        claim.items.remove(item)
        db.flush()
        _renumber(claim)
        _recalc_total(claim)
        db.commit()

        _delete_s3_paths(bill_paths)

        return jsonify({
            'total_amount': float(claim.total_amount),
            'items': [_item_dict(i) for i in claim.items],
        })
    except Exception as e:
        db.rollback()
        logger.error(f"Delete item error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/claim/<int:claim_id>/discard', methods=['POST'])
@_reimbursement_access
def api_discard_draft(claim_id):
    """Discard a draft entirely (and its bills). Only drafts can be discarded."""
    db = get_session()
    try:
        claim = db.query(Claim).filter_by(id=claim_id).first()
        if not claim or claim.user_id != session.get('user_id'):
            return jsonify({'error': 'Access denied'}), 403
        if (claim.status or '') != 'draft':
            return jsonify({'error': 'Only drafts can be discarded'}), 400

        bill_paths = []
        for i in claim.items:
            for p in _item_bill_paths(i):
                if p not in bill_paths:
                    bill_paths.append(p)
        db.delete(claim)
        db.commit()

        _delete_s3_paths(bill_paths)

        return jsonify({'message': 'Draft discarded'})
    except Exception as e:
        db.rollback()
        logger.error(f"Discard draft error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/claim/<int:claim_id>/finalize', methods=['POST'])
@_reimbursement_access
def api_finalize(claim_id):
    """Submit a draft (or save edits to a pending claim): validate that every
    entry has 1-5 bills, auto-generate the claim PDF (the final payment
    document), set status to pending and e-mail the claimant."""
    db = get_session()
    try:
        claim, err = _get_owned_claim(db, claim_id)
        if err:
            return err

        # Header may have been edited on the form — apply the latest values.
        msg = _apply_header(
            claim,
            request.form.get('title', (claim.title or '')).strip(),
            request.form.get('date_from', '').strip() or (claim.date_from.strftime('%Y-%m-%d') if claim.date_from else ''),
            request.form.get('date_to', '').strip() or (claim.date_to.strftime('%Y-%m-%d') if claim.date_to else ''),
        )
        if msg:
            return jsonify({'error': msg}), 400

        if not claim.items:
            return jsonify({'error': 'Add at least one expense entry before submitting'}), 400
        missing = [i.sn for i in claim.items if not i.bills]
        if missing:
            return jsonify({'error': f'Every entry must have a bill attached (missing on entry {missing[0]})'}), 400
        too_many = [i.sn for i in claim.items if len(i.bills) > MAX_BILLS_PER_ITEM]
        if too_many:
            return jsonify({'error': f'Entry {too_many[0]} has more than {MAX_BILLS_PER_ITEM} bills'}), 400
        bad_online = [i.sn for i in claim.items
                      if (i.payment_type or 'office') == 'online' and not (i.payment_method or '').strip()]
        if bad_online:
            return jsonify({'error': f'Entry {bad_online[0]} is an online payment — add its payment method'}), 400

        _renumber(claim)
        _recalc_total(claim)

        # --- Build the claim PDF from the cover details + each item's bills ---
        try:
            old_pdf_path = _build_and_upload_claim_pdf(claim)
        except _PdfError as e:
            return jsonify({'error': str(e)}), 500

        old_status = claim.status or 'pending'
        claim.status = 'pending'
        claim.updated_at = datetime.utcnow()
        if old_status != 'pending':          # draft -> pending = submitted
            _record_history(db, 'claim', claim.id, old_status, 'pending', 'Submitted by the user',
                            by_name=claim.user_name or None, by_email=claim.user_email)
        db.commit()

        # Remove the previously-generated PDF (if any) after a successful commit.
        _delete_old_pdf(old_pdf_path, claim)

        # (e) "PDF received" to the claimant + "new claim" to the admins, mail
        # and bell. Failures are only logged; the saved claim is never undone.
        notify.claim_submitted(claim)

        return jsonify({'message': 'Claim submitted successfully', 'claim_id': claim.id})
    except Exception as e:
        db.rollback()
        logger.error(f"Finalize error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


# ============ ADMIN / SHARED API ============

@bp.route('/api/claim/<int:claim_id>/status', methods=['POST'])
@login_required
def api_update_status(claim_id):
    """Admin decides a claim (approve / reject), or sends an approved or
    rejected claim back to pending so the user can edit and resubmit it."""
    if not session.get('user_access_reimbursement_admin', False):
        return jsonify({'error': 'Admin access required'}), 403

    try:
        data = request.get_json(silent=True) or {}
        new_status = data.get('status', '').strip().lower()
        remark = data.get('remark', '').strip()

        if new_status not in ('approved', 'rejected', 'pending'):
            return jsonify({'error': 'Status must be approved, rejected or pending'}), 400

        db = get_session()
        try:
            claim = db.query(Claim).filter_by(id=claim_id).first()
            if not claim:
                return jsonify({'error': 'Claim not found'}), 404
            if (claim.status or '') == 'draft':
                return jsonify({'error': 'Draft claims cannot be actioned'}), 400
            if (claim.status or 'pending') == new_status:
                return jsonify({'error': f'Claim is already {new_status}'}), 400

            if len(remark) > MAX_REMARK_LEN:
                return jsonify({'error': f'Remark is too long (max {MAX_REMARK_LEN} characters)'}), 400
            admin_name, admin_email = _current_admin()
            old_status = claim.status or 'pending'
            claim.status = new_status
            claim.admin_remark = remark
            claim.action_by_name = admin_name
            claim.action_by_email = admin_email
            # The remark is replaced on every status change, so its author is
            # this admin (or nobody when the remark was left empty).
            claim.remark_by_name = admin_name if remark else None
            # "Action Taken" only means something once a decision exists; a claim
            # sent back to pending has none.
            claim.status_updated_at = datetime.utcnow() if new_status != 'pending' else None
            claim.updated_at = datetime.utcnow()
            _record_history(db, 'claim', claim.id, old_status, new_status, remark,
                            admin_name, admin_email)
            db.commit()

            # (f) Status mail + bell to the claimant, remark included
            # (failure is logged, never raised).
            notify.claim_status_changed(claim, new_status, remark)

            msg = ('Claim moved back to pending' if new_status == 'pending'
                   else f'Claim {new_status} successfully')
            return jsonify({'message': msg})
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    except Exception as e:
        logger.error(f"Status update error: {e}")
        return jsonify({'error': str(e)}), 500


@bp.route('/api/claim/<int:claim_id>/pdf')
@_reimbursement_access
def api_download_pdf(claim_id):
    """Open the auto-generated summary PDF of a claim (?dl=1 downloads it)."""
    db = get_session()
    try:
        claim = db.query(Claim).filter_by(id=claim_id).first()
        if not claim:
            return jsonify({'error': 'Claim not found'}), 404

        is_admin = session.get('user_access_reimbursement_admin', False)
        if not is_admin and claim.user_id != session.get('user_id'):
            return jsonify({'error': 'Access denied'}), 403

        if not claim.pdf_path:
            return jsonify({'error': 'PDF not found'}), 404

        if claim.pdf_path.startswith('http'):
            return _file_redirect(claim.pdf_path, claim.pdf_filename or 'claim.pdf', 'application/pdf')
        else:
            if not os.path.exists(claim.pdf_path):
                return jsonify({'error': 'PDF not found'}), 404
            return send_file(claim.pdf_path, as_attachment=request.args.get('dl') == '1',
                             download_name=claim.pdf_filename or 'claim.pdf',
                             mimetype='application/pdf')
    finally:
        db.close()


def _redirect_to_bill(item_id, position):
    """Presigned redirect to one bill file (owner or reimbursement admin)."""
    db = get_session()
    try:
        item = db.query(ClaimItem).filter_by(id=item_id).first()
        if not item:
            return jsonify({'error': 'Entry not found'}), 404
        claim = db.query(Claim).filter_by(id=item.claim_id).first()
        is_admin = session.get('user_access_reimbursement_admin', False)
        if not is_admin and (not claim or claim.user_id != session.get('user_id')):
            return jsonify({'error': 'Access denied'}), 403

        bill = (db.query(ClaimItemBill)
                .filter_by(item_id=item_id, position=position).first())
        if not bill or not bill.bill_path:
            return jsonify({'error': 'Bill not found'}), 404

        if bill.bill_path.startswith('http'):
            return _file_redirect(bill.bill_path, bill.bill_filename or 'bill', bill.bill_mimetype)
        return jsonify({'error': 'Bill not found'}), 404
    finally:
        db.close()


@bp.route('/api/item/<int:item_id>/bill/<int:position>')
@_reimbursement_access
def api_view_bill(item_id, position):
    """Open bill number `position` (1-5) of an entry (?dl=1 downloads it)."""
    return _redirect_to_bill(item_id, position)


@bp.route('/api/item/<int:item_id>/bill')
@_reimbursement_access
def api_view_first_bill(item_id):
    """Old single-bill link — opens bill 1."""
    return _redirect_to_bill(item_id, 1)


# ============ ORG CARD PAYMENTS ============
# Payments made on the organisation's card (the payer is handed the OTP). A
# flat log rather than a multi-item claim: the user records date / amount /
# purpose / who was paid immediately and can attach up to 5 bills now or
# later; the admin writes a remark and marks the entry completed. Bills live
# in their own S3 folder and are named
# `<Company>_<User>_<PaymentFor>_<YYYY-MM-DD>_<id>_b<n>_<tag>.<ext>` so they are
# easy to locate in the bucket by entity, who paid and what for.

ORG_CARD_BILL_FOLDER = 'reimbursements/org_card_bills'
# Entity whose card was used. The user must pick one before logging a payment.
ORG_CARD_COMPANIES = ['NIMPL', 'NIAPL', 'NHLLP', 'NIA', 'Other']
MAX_ORG_CARD_BILLS = 5


def _slug(text, max_len=40):
    """S3-safe slug: letters, digits and underscores only, trimmed to max_len."""
    s = re.sub(r'[^A-Za-z0-9]+', '_', (text or '').strip()).strip('_')
    return s[:max_len].rstrip('_') or 'na'


def _org_card_bill_key(payment, original_filename, position):
    ext = (original_filename.rsplit('.', 1)[-1] if '.' in original_filename else 'bin').lower()
    date_part = payment.payment_date.strftime('%Y-%m-%d') if payment.payment_date else 'nodate'
    who = _slug(payment.user_name or (payment.user_email or '').split('@')[0], 30)
    entity = _slug(payment.company or 'NA', 10)
    # Short random tag: a removed-then-re-added bill can never overwrite an
    # existing S3 object that happens to have the same position number.
    tag = uuid.uuid4().hex[:6]
    return f"{entity}_{who}_{_slug(payment.payment_for)}_{date_part}_{payment.id}_b{position}_{tag}.{ext}"


def _org_card_bills(p):
    return sorted(p.bills, key=lambda b: (b.position or 0, b.id or 0))


def _org_card_bill_paths(p):
    """Every S3 object of an entry (bill rows + the legacy single bill)."""
    paths = []
    for b in p.bills:
        if b.bill_path and b.bill_path not in paths:
            paths.append(b.bill_path)
    if p.bill_path and p.bill_path not in paths:
        paths.append(p.bill_path)
    return paths


ORG_CARD_STATUSES = ('pending', 'completed', 'rejected')


BILL_STATUSES = ('pending', 'verified', 'rejected')


def _bill_status(p):
    """Bill check status; old rows (NULL) count as pending."""
    return p.bill_status or 'pending'


def _org_card_reopened_at(db, ids, entity_type='org_card'):
    """{entry id: time it was last moved back to pending} from status_history."""
    if not ids:
        return {}
    rows = (db.query(StatusHistory.entity_id, func.max(StatusHistory.changed_at))
            .filter(StatusHistory.entity_type == entity_type,
                    StatusHistory.new_status == 'pending',
                    StatusHistory.old_status != 'pending',
                    StatusHistory.entity_id.in_(list(ids)))
            .group_by(StatusHistory.entity_id).all())
    return {i: t for i, t in rows}


def _org_card_status_info(p, reopened_map=None):
    """Text for the line under the status badge, for all 3 statuses, e.g.
    'Rejected on 07 Dec 2026, 03:45 PM' + decided_by 'Name'."""
    status = p.status or 'pending'
    fmt = '%d %b %Y, %I:%M %p'
    if status in ('completed', 'rejected'):
        label = 'Completed' if status == 'completed' else 'Rejected'
        return {'status_text': f"{label} on {_ist(p.status_updated_at, fmt)}" if p.status_updated_at else label,
                'decided_by': p.action_by_name or ''}
    # pending: reopened by an admin, or waiting since it was logged
    if p.action_by_name:
        if reopened_map is not None:
            when = reopened_map.get(p.id)
        else:
            sess = object_session(p)
            when = _org_card_reopened_at(sess, [p.id]).get(p.id) if sess else None
        return {'status_text': f"Moved back to Pending on {_ist(when, fmt)}" if when else 'Moved back to Pending',
                'decided_by': p.action_by_name}
    return {'status_text': f"Pending since {_ist(p.created_at, fmt)}" if p.created_at else 'Pending',
            'decided_by': ''}


def _org_card_bill_info(p, has_bill, bills_reopened_map=None):
    """Bill check fields + the line under the 'Bills' badge."""
    status = _bill_status(p)
    fmt = '%d %b %Y, %I:%M %p'
    if status in ('verified', 'rejected'):
        label = 'Verified' if status == 'verified' else 'Rejected'
        text = f"{label} on {_ist(p.bill_status_at, fmt)}" if p.bill_status_at else label
        by = p.bill_action_by_name or ''
    elif p.bill_action_by_name:
        # an admin moved the bills back to pending
        if bills_reopened_map is not None:
            when = bills_reopened_map.get(p.id)
        else:
            sess = object_session(p)
            when = _org_card_reopened_at(sess, [p.id], 'org_card_bills').get(p.id) if sess else None
        text = f"Moved back to Pending on {_ist(when, fmt)}" if when else 'Moved back to Pending'
        by = p.bill_action_by_name
    else:
        text, by = ('Waiting for check' if has_bill else 'No bills yet'), ''
    return {
        'bill_status': status,
        'bill_status_at': _ist(p.bill_status_at, fmt),
        'bill_status_text': text,
        'bill_decided_by': by,
        'bill_remark': p.bill_remark or '',
    }


def _org_card_dict(p, admin=False, reopened_map=None, bills_reopened_map=None):
    bills = _org_card_bills(p)
    d = {
        'id': p.id,
        'user_name': p.user_name or p.user_email,
        'user_email': p.user_email,
        'company': p.company or '',
        'payment_date': p.payment_date.strftime('%d %b %Y') if p.payment_date else '',
        'payment_date_iso': p.payment_date.strftime('%Y-%m-%d') if p.payment_date else '',
        'amount': float(p.amount) if p.amount else 0,
        'payment_for': p.payment_for or '',
        'paid_to': p.paid_to or '',
        'bills': [{'position': b.position, 'bill_filename': b.bill_filename or ''} for b in bills],
        'has_bill': bool(bills),
        'bill_filename': bills[0].bill_filename if bills else '',
        'admin_remark': p.admin_remark or '',
        'admin_remark_at': _ist(p.admin_remark_at),
        'user_remark': p.user_remark or '',
        'user_remark_at': _ist(p.user_remark_at),
        'status': p.status or 'pending',
        'status_updated_at': _ist(p.status_updated_at),
        'created_at': _ist(p.created_at),
    }
    d.update(_org_card_status_info(p, reopened_map))
    d.update(_org_card_bill_info(p, d['has_bill'], bills_reopened_map))
    if admin:
        d.update(_admin_fields(p))
        d['bill_action_by_email'] = p.bill_action_by_email or ''
    return d


def _get_owned_org_card(db, payment_id, require_pending=True):
    """Fetch an org-card entry the current user owns. If require_pending, the
    entry must still be pending. Returns (payment, error_response_or_None)."""
    p = db.query(OrgCardPayment).filter_by(id=payment_id).first()
    if not p:
        return None, (jsonify({'error': 'Entry not found'}), 404)
    if p.user_id != session.get('user_id'):
        return None, (jsonify({'error': 'Access denied'}), 403)
    if require_pending and (p.status or 'pending') != 'pending':
        return None, (jsonify({'error': f'This entry is {p.status} and can no longer be changed'}), 400)
    return p, None


def _org_card_files_from_request():
    """Bill files sent with the request ('bills' multi-file; 'bill' for older
    cached pages). Returns (files, error_message_or_None)."""
    files = [f for f in (request.files.getlist('bills') + request.files.getlist('bill'))
             if f and f.filename]
    for f in files:
        if not _allowed_bill(f.filename):
            return files, 'Bills must be an image (PNG/JPG/etc.) or a PDF'
    return files, None


def _store_org_card_bills(payment, files):
    """Upload `files` for `payment` after its existing bills (positions n+1..).
    Returns the uploaded S3 paths. On an upload failure deletes the ones
    already uploaded and raises."""
    start = len(payment.bills)
    uploaded = []
    try:
        for i, f in enumerate(files, start=start + 1):
            original = secure_filename(f.filename) or 'bill'
            key = _org_card_bill_key(payment, original, i)
            path = upload_file(f, ORG_CARD_BILL_FOLDER,
                               target_bucket=config.S3_BUCKET_REIMBURSEMENT,
                               key_name=key)
            uploaded.append(path)
            payment.bills.append(OrgCardBill(position=i, bill_path=path,
                                             bill_filename=key, bill_mimetype=f.mimetype or ''))
    except Exception:
        _delete_s3_paths(uploaded)
        raise
    payment.updated_at = datetime.utcnow()
    return uploaded


# ---- pages ----

@bp.route('/org-card')
@_reimbursement_access
def org_card():
    """Org Card Payments — the logged-in user's own entries."""
    db = get_session()
    try:
        rows = (db.query(OrgCardPayment)
                .filter_by(user_id=session.get('user_id'))
                .order_by(OrgCardPayment.payment_date.desc(), OrgCardPayment.id.desc())
                .all())
        reopened = _org_card_reopened_at(db, [p.id for p in rows if (p.status or 'pending') == 'pending'
                                              and p.action_by_name])
        bills_reopened = _org_card_reopened_at(db, [p.id for p in rows if _bill_status(p) == 'pending'
                                                    and p.bill_action_by_name], 'org_card_bills')
        return render_template('reimbursement_org_card.html',
                               payments=[_org_card_dict(p, reopened_map=reopened,
                                                       bills_reopened_map=bills_reopened) for p in rows],
                               companies=ORG_CARD_COMPANIES,
                               max_bills=MAX_ORG_CARD_BILLS)
    finally:
        db.close()


@bp.route('/org-card/admin')
@_reimbursement_access
def org_card_admin():
    """Org Card Payments — every user's entries, for admin to review and complete."""
    if not session.get('user_access_reimbursement_admin', False):
        return redirect(url_for('reimbursement.org_card'))
    db = get_session()
    try:
        rows = (db.query(OrgCardPayment)
                .order_by(OrgCardPayment.payment_date.desc(), OrgCardPayment.id.desc())
                .all())
        reopened = _org_card_reopened_at(db, [p.id for p in rows if (p.status or 'pending') == 'pending'
                                              and p.action_by_name])
        bills_reopened = _org_card_reopened_at(db, [p.id for p in rows if _bill_status(p) == 'pending'
                                                    and p.bill_action_by_name], 'org_card_bills')
        return render_template('reimbursement_org_card_admin.html',
                               payments=[_org_card_dict(p, admin=True, reopened_map=reopened,
                                                       bills_reopened_map=bills_reopened) for p in rows],
                               companies=ORG_CARD_COMPANIES)
    finally:
        db.close()


# ---- user API ----

@bp.route('/api/org-card', methods=['POST'])
@_reimbursement_access
def api_org_card_create():
    """Log a card payment. Bills (0-5) are optional here — they can be attached later."""
    db = get_session()
    uploaded = []
    committed = False
    try:
        raw_date = request.form.get('payment_date', '').strip()
        if not raw_date:
            return jsonify({'error': 'Payment date is required'}), 400
        try:
            payment_date = datetime.strptime(raw_date, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Invalid payment date'}), 400

        amount = _parse_amount(request.form.get('amount', '0'))
        if amount <= 0:
            return jsonify({'error': 'Amount must be greater than 0'}), 400

        payment_for = request.form.get('payment_for', '').strip()
        if not payment_for:
            return jsonify({'error': 'Payment for is required'}), 400

        paid_to = request.form.get('paid_to', '').strip()
        if not paid_to:
            return jsonify({'error': 'Paid to is required (who received the payment)'}), 400

        company = request.form.get('company', '').strip()
        if company not in ORG_CARD_COMPANIES:
            return jsonify({'error': 'Select the company whose card was used'}), 400

        files, ferr = _org_card_files_from_request()
        if ferr:
            return jsonify({'error': ferr}), 400
        if len(files) > MAX_ORG_CARD_BILLS:
            return jsonify({'error': f'You can attach at most {MAX_ORG_CARD_BILLS} bills to one entry'}), 400

        p = OrgCardPayment(
            user_id=session.get('user_id'),
            user_email=session.get('user_email', ''),
            user_name=session.get('user_name', ''),
            company=company,
            payment_date=payment_date,
            amount=amount,
            payment_for=payment_for,
            paid_to=paid_to,
            status='pending',
        )
        db.add(p)
        db.flush()                      # the id is part of the S3 object name

        if files:
            try:
                uploaded = _store_org_card_bills(p, files)
            except Exception as e:
                db.rollback()
                logger.error(f"Org card bill upload failed: {e}")
                return jsonify({'error': 'Failed to upload bill'}), 500

        db.commit()
        committed = True
        # (d) mail + bell to the admins (logged only on failure).
        notify.org_card_logged(p, len(files), is_new_entry=True)
        return jsonify({'message': 'Payment logged', 'payment': _org_card_dict(p)})
    except Exception as e:
        db.rollback()
        if not committed:
            _delete_s3_paths(uploaded)
        logger.error(f"Org card create error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/org-card/<int:payment_id>/bill', methods=['POST'])
@_reimbursement_access
def api_org_card_attach_bill(payment_id):
    """Add bills to one of the user's entries (up to 5 in total).

    Pending entries may add (and remove) bills freely. A completed entry can
    still receive bills if it has none yet, but once a completed entry has a
    bill its bills can no longer be changed."""
    db = get_session()
    uploaded = []
    committed = False
    try:
        files, ferr = _org_card_files_from_request()
        if not files:
            return jsonify({'error': 'Choose a bill / screenshot to attach'}), 400
        if ferr:
            return jsonify({'error': ferr}), 400

        p, err = _get_owned_org_card(db, payment_id, require_pending=False)
        if err:
            return err
        if (p.status or 'pending') == 'rejected':
            return jsonify({'error': 'This entry was rejected — its bills can no longer be changed. '
                                     'You can delete it and log a new entry.'}), 400
        if (p.status or 'pending') == 'completed' and p.bills:
            return jsonify({'error': 'This entry is completed — its bills can no longer be changed'}), 400
        # Bill check rule (the payment rules above win): verified bills are locked.
        if _bill_status(p) == 'verified':
            return jsonify({'error': 'The bills of this entry were verified — they can no longer be changed'}), 400
        room = MAX_ORG_CARD_BILLS - len(p.bills)
        if len(files) > room:
            return jsonify({'error': f'An entry can have at most {MAX_ORG_CARD_BILLS} bills '
                                     f'({len(p.bills)} already attached)'}), 400

        try:
            uploaded = _store_org_card_bills(p, files)
        except Exception as e:
            db.rollback()
            logger.error(f"Org card bill upload failed: {e}")
            return jsonify({'error': 'Failed to upload bill'}), 500
        # New bills after a bills rejection: the bill check starts again.
        if _bill_status(p) == 'rejected':
            p.bill_status = 'pending'
            p.bill_status_at = None
            p.bill_action_by_name = p.bill_action_by_email = None
            _record_history(db, 'org_card_bills', p.id, 'rejected', 'pending',
                            f'{len(files)} new bill(s) added by the user',
                            by_name=session.get('user_name') or None, by_email=session.get('user_email'))
        db.commit()
        committed = True

        n = len(files)
        # (d) mail + bell to the admins.
        notify.org_card_logged(p, n, is_new_entry=False)
        return jsonify({'message': f'{n} bill{"s" if n != 1 else ""} attached',
                        'payment': _org_card_dict(p)})
    except Exception as e:
        db.rollback()
        if not committed:
            _delete_s3_paths(uploaded)
        logger.error(f"Org card attach bill error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/org-card/<int:payment_id>/bill/<int:position>/delete', methods=['POST'])
@_reimbursement_access
def api_org_card_remove_bill(payment_id, position):
    """Owner removes one bill from a pending entry; later bills move up one."""
    db = get_session()
    try:
        p, err = _get_owned_org_card(db, payment_id)
        if err:
            return err
        if _bill_status(p) == 'verified':
            return jsonify({'error': 'The bills of this entry were verified — they can no longer be changed'}), 400
        bill = next((b for b in p.bills if b.position == position), None)
        if not bill:
            return jsonify({'error': 'Bill not found'}), 404

        paths = [bill.bill_path] if bill.bill_path else []
        # Legacy column pointed at the same object as Bill 1 — clear it too.
        if p.bill_path and p.bill_path in paths:
            p.bill_path = p.bill_filename = p.bill_mimetype = None
        p.bills.remove(bill)
        db.flush()
        # Renumber the remaining bills 1..n, one at a time so the
        # (payment_id, position) unique constraint is never violated.
        for new_pos, b in enumerate(_org_card_bills(p), start=1):
            if b.position != new_pos:
                b.position = new_pos
                db.flush()
        p.updated_at = datetime.utcnow()
        db.commit()

        _delete_s3_paths(paths)
        return jsonify({'message': 'Bill removed', 'payment': _org_card_dict(p)})
    except Exception as e:
        db.rollback()
        logger.error(f"Org card remove bill error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/org-card/<int:payment_id>/delete', methods=['POST'])
@_reimbursement_access
def api_org_card_delete(payment_id):
    """Owner removes one of their pending or rejected entries (and all its
    bills from S3). Completed entries stay - they are the Accounts record."""
    db = get_session()
    try:
        p, err = _get_owned_org_card(db, payment_id, require_pending=False)
        if err:
            return err
        if (p.status or 'pending') not in ('pending', 'rejected'):
            return jsonify({'error': 'A completed entry cannot be deleted'}), 400
        paths = _org_card_bill_paths(p)
        db.delete(p)
        db.commit()
        _delete_s3_paths(paths)
        return jsonify({'message': 'Entry removed'})
    except Exception as e:
        db.rollback()
        logger.error(f"Org card delete error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


# ---- admin / shared API ----

@bp.route('/api/org-card/<int:payment_id>/status', methods=['POST'])
@login_required
def api_org_card_status(payment_id):
    """Admin sets an org-card entry's status (admin only - checked here on the
    server from the logged-in user's access, refreshed from the database on
    every request).

    'completed' closes the entry (remark optional); 'rejected' needs a reason,
    saved as the admin remark; 'pending' reopens a completed / rejected entry
    (the user regains the right to change the bills). The admin UI asks for
    confirmation before every change."""
    if not _is_admin():
        return jsonify({'error': 'Admin access required'}), 403

    data = request.get_json(silent=True) or {}
    new_status = (data.get('status') or '').strip().lower()
    if new_status not in ORG_CARD_STATUSES:
        return jsonify({'error': 'Status must be completed, rejected or pending'}), 400
    remark = data.get('remark')
    if remark is not None and not isinstance(remark, str):
        return jsonify({'error': 'Remark must be text'}), 400
    if remark is not None and len(remark.strip()) > MAX_REMARK_LEN:
        return jsonify({'error': f'Remark is too long (max {MAX_REMARK_LEN} characters)'}), 400
    if new_status == 'rejected' and not (remark or '').strip():
        return jsonify({'error': 'Please write the reason for rejecting this entry'}), 400

    db = get_session()
    try:
        p = db.query(OrgCardPayment).filter_by(id=payment_id).first()
        if not p:
            return jsonify({'error': 'Entry not found'}), 404
        if (p.status or 'pending') == new_status:
            return jsonify({'error': f'Entry is already {new_status}'}), 400

        admin_name, admin_email = _current_admin()
        old_status = p.status or 'pending'
        p.status = new_status
        p.action_by_name = admin_name
        p.action_by_email = admin_email
        # Decision time: set for completed and rejected, cleared for pending.
        p.status_updated_at = datetime.utcnow() if new_status in ('completed', 'rejected') else None
        if remark is not None and remark.strip() != (p.admin_remark or ''):
            p.admin_remark = remark.strip() or None
            p.admin_remark_at = datetime.utcnow() if p.admin_remark else None
            p.remark_by_name = admin_name if p.admin_remark else None
        p.updated_at = datetime.utcnow()
        _record_history(db, 'org_card', p.id, old_status, new_status,
                        (remark or '').strip() or None, admin_name, admin_email)
        db.commit()
        # (a) completed / (b) back to pending / rejected: mail + bell to the
        # user. The remark / reason is part of this mail, so no separate remark
        # mail. A mail failure is only logged (inside notify / mail).
        notify.org_card_status_changed(p, new_status, (remark or '').strip())
        msg = {'completed': 'Marked as completed', 'rejected': 'Entry rejected',
               'pending': 'Moved back to pending'}[new_status]
        return jsonify({'message': msg, 'payment': _org_card_dict(p, admin=True)})
    except Exception as e:
        db.rollback()
        logger.error(f"Org card status error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/org-card/<int:payment_id>/bill-status', methods=['POST'])
@login_required
def api_org_card_bill_status(payment_id):
    """Admin checks the bills of an entry (separate from the payment status):
    verified (needs at least one bill, remark optional), rejected (reason
    required - the user sees it) or pending (reopen). Admin only - checked here
    on the server. Every change goes to status_history as 'org_card_bills'."""
    if not _is_admin():
        return jsonify({'error': 'Admin access required'}), 403

    data = request.get_json(silent=True) or {}
    new_status = (data.get('status') or '').strip().lower()
    if new_status not in BILL_STATUSES:
        return jsonify({'error': 'Bill status must be verified, rejected or pending'}), 400
    remark = data.get('remark')
    if remark is not None and not isinstance(remark, str):
        return jsonify({'error': 'Remark must be text'}), 400
    remark = (remark or '').strip()
    if len(remark) > MAX_REMARK_LEN:
        return jsonify({'error': f'Remark is too long (max {MAX_REMARK_LEN} characters)'}), 400
    if new_status == 'rejected' and not remark:
        return jsonify({'error': 'Please write the reason for rejecting the bills'}), 400

    db = get_session()
    try:
        p = db.query(OrgCardPayment).filter_by(id=payment_id).first()
        if not p:
            return jsonify({'error': 'Entry not found'}), 404
        old_status = _bill_status(p)
        if old_status == new_status:
            return jsonify({'error': f'Bills are already {new_status}'}), 400
        has_bill = bool(_org_card_bills(p)) or bool(p.bill_path)
        if new_status == 'verified' and not has_bill:
            return jsonify({'error': 'This entry has no bill yet — there is nothing to verify'}), 400

        admin_name, admin_email = _current_admin()
        p.bill_status = new_status
        p.bill_action_by_name = admin_name
        p.bill_action_by_email = admin_email
        # Decision time: set for verified and rejected, cleared for pending.
        p.bill_status_at = datetime.utcnow() if new_status in ('verified', 'rejected') else None
        p.bill_remark = remark or None
        p.updated_at = datetime.utcnow()
        _record_history(db, 'org_card_bills', p.id, old_status, new_status, remark or None,
                        admin_name, admin_email)
        db.commit()
        if new_status in ('verified', 'rejected'):
            notify.org_card_bills_status_changed(p, new_status, remark)   # mail + bell; failure only logged
        msg = {'verified': 'Bills verified', 'rejected': 'Bills rejected',
               'pending': 'Bills moved back to pending'}[new_status]
        return jsonify({'message': msg, 'payment': _org_card_dict(p, admin=True)})
    except Exception as e:
        db.rollback()
        logger.error(f"Org card bill status error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/org-card/<int:payment_id>/remark', methods=['POST'])
@login_required
def api_org_card_remark(payment_id):
    """Admin writes / edits / clears the remark on an entry (any status)."""
    if not session.get('user_access_reimbursement_admin', False):
        return jsonify({'error': 'Admin access required'}), 403
    data = request.get_json(silent=True) or {}
    remark = (data.get('remark') or '').strip()
    if len(remark) > MAX_REMARK_LEN:
        return jsonify({'error': f'Remark is too long (max {MAX_REMARK_LEN} characters)'}), 400

    db = get_session()
    try:
        p = db.query(OrgCardPayment).filter_by(id=payment_id).first()
        if not p:
            return jsonify({'error': 'Entry not found'}), 404
        changed = (remark or None) != (p.admin_remark or None)
        p.admin_remark = remark or None
        p.admin_remark_at = datetime.utcnow() if remark else None
        p.remark_by_name = _current_admin()[0] if remark else None
        p.updated_at = datetime.utcnow()
        db.commit()
        if changed:
            notify.org_card_remark_changed(p)        # (c) mail + bell to the user
        return jsonify({'message': 'Remark saved' if remark else 'Remark cleared',
                        'payment': _org_card_dict(p, admin=True)})
    except Exception as e:
        db.rollback()
        logger.error(f"Org card remark error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


def _redirect_to_org_card_bill(payment_id, position):
    """Presigned redirect to one bill of an entry (owner or admin)."""
    db = get_session()
    try:
        p = db.query(OrgCardPayment).filter_by(id=payment_id).first()
        if not p:
            return jsonify({'error': 'Entry not found'}), 404
        is_admin = session.get('user_access_reimbursement_admin', False)
        if not is_admin and p.user_id != session.get('user_id'):
            return jsonify({'error': 'Access denied'}), 403

        bill = next((b for b in p.bills if b.position == position), None)
        if bill:
            path, name, mime = bill.bill_path, bill.bill_filename, bill.bill_mimetype
        elif position == 1 and p.bill_path:
            path, name, mime = p.bill_path, p.bill_filename, p.bill_mimetype   # legacy row not copied yet
        else:
            return jsonify({'error': 'No bill attached'}), 404
        if not path or not path.startswith('http'):
            return jsonify({'error': 'No bill attached'}), 404
        return _file_redirect(path, name or 'bill', mime)
    finally:
        db.close()


@bp.route('/api/org-card/<int:payment_id>/bill/<int:position>')
@_reimbursement_access
def api_org_card_view_bill_pos(payment_id, position):
    """Open bill number `position` (1-5) of an entry, owner or admin (?dl=1 downloads)."""
    return _redirect_to_org_card_bill(payment_id, position)


@bp.route('/api/org-card/<int:payment_id>/bill')
@_reimbursement_access
def api_org_card_view_bill(payment_id):
    """Old single-bill link — opens bill 1."""
    return _redirect_to_org_card_bill(payment_id, 1)


# ============ CLAIM LINES: ADD / REMOVE BILLS, EDIT COMMENT ============
# A line (expense entry) of a draft or pending claim can get more bills later
# (up to 5 in total) and lose one, without re-creating the line. Positions stay
# 1..n with no gaps. For a pending claim the summary PDF is rebuilt straight
# away, so the PDF the admin sees always matches the bills.

def _owned_item(db, item_id, require_editable=True):
    item = db.query(ClaimItem).filter_by(id=item_id).first()
    if not item:
        return None, None, (jsonify({'error': 'Entry not found'}), 404)
    claim, err = _get_owned_claim(db, item.claim_id, require_editable=require_editable)
    if err:
        return None, None, err
    return item, claim, None


def _claim_line_response(claim, item, message):
    return jsonify({
        'message': message,
        'item': _item_dict(item),
        'total_amount': float(claim.total_amount or 0),
        'claim': _claim_dict(claim),
    })


@bp.route('/api/item/<int:item_id>/bills', methods=['POST'])
@_reimbursement_access
def api_item_add_bills(item_id):
    """Owner adds 1+ bills to a line of a draft/pending claim (max 5 in total)."""
    db = get_session()
    uploaded = []
    committed = False
    try:
        files = [f for f in request.files.getlist('bills') if f and f.filename]
        if not files:
            return jsonify({'error': 'Choose a bill / screenshot to add'}), 400
        for f in files:
            if not _allowed_bill(f.filename):
                return jsonify({'error': 'Bills must be an image (PNG/JPG/etc.) or a PDF'}), 400

        item, claim, err = _owned_item(db, item_id)
        if err:
            return err
        have = len(item.bills)
        if have + len(files) > MAX_BILLS_PER_ITEM:
            room = MAX_BILLS_PER_ITEM - have
            return jsonify({'error': f'A line can have at most {MAX_BILLS_PER_ITEM} bills '
                                     f'({have} already attached, {room} more allowed)'}), 400

        try:
            for pos, f in enumerate(files, start=have + 1):
                path = upload_file(f, BILL_FOLDER, target_bucket=config.S3_BUCKET_REIMBURSEMENT)
                uploaded.append(path)
                item.bills.append(ClaimItemBill(position=pos, bill_path=path,
                                                bill_filename=secure_filename(f.filename) or 'bill',
                                                bill_mimetype=f.mimetype or ''))
        except Exception as e:
            logger.error(f"Bill S3 upload failed: {e}")
            db.rollback()
            _delete_s3_paths(uploaded)
            return jsonify({'error': 'Failed to upload bill'}), 500
        db.flush()

        old_pdf = None
        if (claim.status or '') == 'pending':
            try:
                old_pdf = _build_and_upload_claim_pdf(claim)
            except _PdfError as e:
                db.rollback()
                _delete_s3_paths(uploaded)
                return jsonify({'error': f'{e} - the bill was not added'}), 500
        claim.updated_at = datetime.utcnow()
        db.commit()
        committed = True
        _delete_old_pdf(old_pdf, claim)

        n = len(files)
        return _claim_line_response(claim, item, f'{n} bill{"s" if n != 1 else ""} added')
    except Exception as e:
        db.rollback()
        if not committed:
            _delete_s3_paths(uploaded)
        logger.error(f"Add line bills error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/item/<int:item_id>/bill/<int:position>/delete', methods=['POST'])
@_reimbursement_access
def api_item_remove_bill(item_id, position):
    """Owner removes one bill from a line of a draft/pending claim. A line keeps
    at least one bill; later bills move up one place."""
    db = get_session()
    try:
        item, claim, err = _owned_item(db, item_id)
        if err:
            return err
        bill = next((b for b in item.bills if b.position == position), None)
        if not bill:
            return jsonify({'error': 'Bill not found'}), 404
        if len(item.bills) <= 1:
            return jsonify({'error': 'Every line needs at least one bill. Add the new bill first, '
                                     'or remove the whole line.'}), 400

        paths = [bill.bill_path] if bill.bill_path else []
        # The legacy single-bill column points at the same file as Bill 1.
        if item.bill_path and item.bill_path in paths:
            item.bill_path = item.bill_filename = item.bill_mimetype = None
        item.bills.remove(bill)
        db.flush()
        # Renumber 1..n one at a time so (item_id, position) stays unique.
        for new_pos, b in enumerate(_sorted_bills(item), start=1):
            if b.position != new_pos:
                b.position = new_pos
                db.flush()

        old_pdf = None
        if (claim.status or '') == 'pending':
            try:
                old_pdf = _build_and_upload_claim_pdf(claim)
            except _PdfError as e:
                db.rollback()
                return jsonify({'error': f'{e} - the bill was not removed'}), 500
        claim.updated_at = datetime.utcnow()
        db.commit()
        _delete_old_pdf(old_pdf, claim)
        _delete_s3_paths(paths)
        return _claim_line_response(claim, item, 'Bill removed')
    except Exception as e:
        db.rollback()
        logger.error(f"Remove line bill error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


@bp.route('/api/item/<int:item_id>/comment', methods=['POST'])
@_reimbursement_access
def api_item_comment(item_id):
    """Owner writes / edits the comment (their remark) on one of their lines.
    Allowed in any status - it is only a note. A pending claim's summary PDF
    is rebuilt so it shows the new comment."""
    data = request.get_json(silent=True) or {}
    comment = (data.get('comment') or '').strip()
    if len(comment) > MAX_REMARK_LEN:
        return jsonify({'error': f'Comment is too long (max {MAX_REMARK_LEN} characters)'}), 400
    db = get_session()
    try:
        item, claim, err = _owned_item(db, item_id, require_editable=False)
        if err:
            return err
        item.comment = comment or None
        old_pdf = None
        if (claim.status or '') == 'pending':
            try:
                old_pdf = _build_and_upload_claim_pdf(claim)
            except _PdfError as e:
                db.rollback()
                return jsonify({'error': f'{e} - the comment was not saved'}), 500
        db.commit()
        _delete_old_pdf(old_pdf, claim)
        return _claim_line_response(claim, item, 'Comment saved' if comment else 'Comment cleared')
    except Exception as e:
        db.rollback()
        logger.error(f"Line comment error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


# ============ ORG CARD: USER REMARK ============

@bp.route('/api/org-card/<int:payment_id>/user-remark', methods=['POST'])
@_reimbursement_access
def api_org_card_user_remark(payment_id):
    """Owner writes / edits / clears their own remark - any status, also after
    completion (it is only a note). The admin remark is not touched."""
    data = request.get_json(silent=True) or {}
    remark = (data.get('remark') or '').strip()
    if len(remark) > MAX_REMARK_LEN:
        return jsonify({'error': f'Remark is too long (max {MAX_REMARK_LEN} characters)'}), 400
    db = get_session()
    try:
        p, err = _get_owned_org_card(db, payment_id, require_pending=False)
        if err:
            return err
        p.user_remark = remark or None
        p.user_remark_at = datetime.utcnow() if remark else None
        p.updated_at = datetime.utcnow()
        db.commit()
        return jsonify({'message': 'Your remark saved' if remark else 'Your remark cleared',
                        'payment': _org_card_dict(p)})
    except Exception as e:
        db.rollback()
        logger.error(f"Org card user remark error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


# ============ NOTIFICATIONS (bell) ============

def _my_email():
    return (session.get('user_email') or '').strip().lower()


@bp.route('/api/notifications')
@_reimbursement_access
def api_notifications():
    """Latest 20 notifications of the logged-in user + the unread count."""
    db = get_session()
    try:
        email = _my_email()
        base = db.query(Notification).filter(Notification.user_email == email)
        unread = base.filter(Notification.read_at.is_(None)).count()
        rows = base.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(20).all()
        return jsonify({
            'unread': unread,
            'items': [{'id': n.id, 'message': n.message, 'link': n.link or '',
                       'created_at': _ist(n.created_at, '%d %b %Y, %I:%M %p'),
                       'read': n.read_at is not None} for n in rows],
        })
    finally:
        db.close()


@bp.route('/api/notifications/read', methods=['POST'])
@_reimbursement_access
def api_notifications_read():
    """Mark the user's notifications as read: the given ids, or all of them."""
    data = request.get_json(silent=True) or {}
    ids = [int(i) for i in (data.get('ids') or []) if str(i).isdigit()]
    db = get_session()
    try:
        q = db.query(Notification).filter(Notification.user_email == _my_email(),
                                          Notification.read_at.is_(None))
        if ids:
            q = q.filter(Notification.id.in_(ids))
        n = q.update({Notification.read_at: datetime.utcnow()}, synchronize_session=False)
        db.commit()
        return jsonify({'marked': n})
    except Exception as e:
        db.rollback()
        logger.error(f"Mark notifications read error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()


# ============ ADMIN RECORDS: HISTORY, EXCEL, ZIP ============

@bp.route('/api/history/<entity_type>/<int:entity_id>')
@_reimbursement_access
def api_history(entity_type, entity_id):
    """Status history of one claim / org-card entry (admin only)."""
    if not _is_admin():
        return jsonify({'error': 'Admin access required'}), 403
    if entity_type not in ('claim', 'org_card'):
        return jsonify({'error': 'Unknown entry type'}), 400
    db = get_session()
    try:
        # An org-card entry has two kinds of change: payment and bills.
        types = ['org_card', 'org_card_bills'] if entity_type == 'org_card' else [entity_type]
        rows = (db.query(StatusHistory)
                .filter(StatusHistory.entity_type.in_(types), StatusHistory.entity_id == entity_id)
                .order_by(StatusHistory.changed_at.desc(), StatusHistory.id.desc())
                .all())
        return jsonify({'items': [{
            'kind': ('Bills' if h.entity_type == 'org_card_bills' else 'Payment') if entity_type == 'org_card' else '',
            'changed_at': _ist(h.changed_at, '%d %b %Y, %I:%M %p'),
            'by': h.changed_by_name or h.changed_by_email or '',
            'by_email': h.changed_by_email or '',
            'old_status': h.old_status or '',
            'new_status': h.new_status or '',
            'remark': h.remark or '',
        } for h in rows]})
    finally:
        db.close()


def _ids_from_request():
    raw = request.form.get('ids') or request.args.get('ids') or ''
    return [int(x) for x in raw.split(',') if x.strip().isdigit()]


def _xlsx_response(sheet_title, headers, rows, link_cols, filename, widths):
    """rows: lists of cell values; a cell in `link_cols` may be (text, url)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='1F7A42')
        c.alignment = Alignment(vertical='center', wrap_text=True)
    link_font = Font(color='1D4ED8', underline='single')
    for r in rows:
        ws.append([v[0] if isinstance(v, tuple) else v for v in r])
        row_idx = ws.max_row
        for col_idx, v in enumerate(r, start=1):
            if isinstance(v, tuple) and v[1]:
                cell = ws.cell(row=row_idx, column=col_idx)
                cell.hyperlink = v[1]
                cell.font = link_font
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for col_name in ('Amount', 'Line amount', 'Claim total'):
        if col_name in headers:
            letter = get_column_letter(headers.index(col_name) + 1)
            for cell in ws[letter][1:]:
                cell.number_format = '#,##0.00'
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=filename,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@bp.route('/admin/export.xlsx', methods=['GET', 'POST'])
@_reimbursement_access
def admin_export_claims():
    """Excel of claims, one row per expense line. Exports the claims currently
    shown on the admin page (their ids are posted), or all submitted claims."""
    if not _is_admin():
        return redirect(url_for('reimbursement.index'))
    ids = _ids_from_request()
    base = notify.base_url()
    db = get_session()
    try:
        q = db.query(Claim).filter(Claim.status != 'draft')
        if ids:
            q = q.filter(Claim.id.in_(ids))
        claims = q.order_by(Claim.created_at.desc()).all()
        headers = ['Claim ID', 'Submitted by', 'Email', 'Claim title', 'Period from', 'Period to',
                   'Submitted on (IST)', 'Status', 'Decided on (IST)', 'Action by', 'Admin remark',
                   'Line', 'Line date', 'Description', 'Type', 'Payment method', 'User comment',
                   'Line amount', 'Claim total', 'No. of bills',
                   'Bill 1', 'Bill 2', 'Bill 3', 'Bill 4', 'Bill 5', 'Summary PDF']
        rows = []
        for c in claims:
            pdf = ('Summary PDF', f"{base}/reimbursement/api/claim/{c.id}/pdf") if c.pdf_path else ''
            head = [c.id, c.user_name or c.user_email, c.user_email, c.title,
                    c.date_from.strftime('%d %b %Y') if c.date_from else '',
                    c.date_to.strftime('%d %b %Y') if c.date_to else '',
                    _ist(c.created_at), (c.status or 'pending').title(), _ist(c.status_updated_at),
                    c.action_by_name or '', c.admin_remark or '']
            items = sorted(c.items, key=lambda x: (x.sn or 0, x.id or 0)) or [None]
            for it in items:
                if it is None:
                    rows.append(head + [''] * 6 + ['', float(c.total_amount or 0), 0] + [''] * 5 + [pdf])
                    continue
                bills = _sorted_bills(it)
                links = [(f"Bill {b.position}", f"{base}/reimbursement/api/item/{it.id}/bill/{b.position}")
                         for b in bills][:5]
                rows.append(head + [
                    it.sn, it.item_date.strftime('%d %b %Y') if it.item_date else '',
                    it.description or '', (it.payment_type or 'office').title(),
                    it.payment_method or '', it.comment or '',
                    float(it.amount or 0), float(c.total_amount or 0), len(bills),
                ] + links + [''] * (5 - len(links)) + [pdf])
        widths = [9, 22, 28, 30, 12, 12, 18, 11, 18, 16, 30, 6, 12, 30, 9, 14, 30, 12, 12, 8,
                  9, 9, 9, 9, 9, 13]
        stamp = (datetime.utcnow() + IST_OFFSET).strftime('%Y-%m-%d_%H%M')
        return _xlsx_response('Claims', headers, rows, None, f'reimbursement_claims_{stamp}.xlsx', widths)
    finally:
        db.close()


@bp.route('/org-card/admin/export.xlsx', methods=['GET', 'POST'])
@_reimbursement_access
def org_card_admin_export():
    """Excel of org-card entries, one row per entry (the ones shown, or all)."""
    if not _is_admin():
        return redirect(url_for('reimbursement.org_card'))
    ids = _ids_from_request()
    base = notify.base_url()
    db = get_session()
    try:
        q = db.query(OrgCardPayment)
        if ids:
            q = q.filter(OrgCardPayment.id.in_(ids))
        rows_db = q.order_by(OrgCardPayment.payment_date.desc(), OrgCardPayment.id.desc()).all()
        headers = ['Entry ID', 'Paid by', 'Email', 'Company', 'Payment date', 'Payment for', 'Paid to',
                   'Amount', 'Status', 'Logged on (IST)', 'Decided on (IST)', 'Decided by',
                   'Admin remark', 'Admin remark by', 'User remark', 'No. of bills',
                   'Bills status', 'Bills decided on (IST)', 'Bills decided by', 'Bills remark',
                   'Bill 1', 'Bill 2', 'Bill 3', 'Bill 4', 'Bill 5']
        rows = []
        for p in rows_db:
            bills = _org_card_bills(p)
            links = [(f"Bill {b.position}", f"{base}/reimbursement/api/org-card/{p.id}/bill/{b.position}")
                     for b in bills][:5]
            rows.append([
                p.id, p.user_name or p.user_email, p.user_email, p.company or '',
                p.payment_date.strftime('%d %b %Y') if p.payment_date else '',
                p.payment_for or '', p.paid_to or '', float(p.amount or 0),
                (p.status or 'pending').title(), _ist(p.created_at), _ist(p.status_updated_at),
                (p.action_by_name or '') if (p.status or '') in ('completed', 'rejected') else '',
                p.admin_remark or '', p.remark_by_name or '', p.user_remark or '', len(bills),
                _bill_status(p).title(),
                _ist(p.bill_status_at) if _bill_status(p) in ('verified', 'rejected') else '',
                (p.bill_action_by_name or '') if _bill_status(p) in ('verified', 'rejected') else '',
                p.bill_remark or '',
            ] + links + [''] * (5 - len(links)))
        widths = [9, 22, 28, 10, 13, 30, 22, 12, 11, 18, 18, 16, 30, 16, 30, 8, 12, 18, 16, 30, 9, 9, 9, 9, 9]
        stamp = (datetime.utcnow() + IST_OFFSET).strftime('%Y-%m-%d_%H%M')
        return _xlsx_response('Bills and Payment', headers, rows, None,
                              f'bills_and_payment_{stamp}.xlsx', widths)
    finally:
        db.close()


def _zip_response(files, zip_name, extra_text=None):
    """files: [(name inside the zip, stored S3 url)]. Missing files are listed
    in _MISSING.txt instead of failing the whole download. extra_text:
    {name: text} small text files added as they are (e.g. entry details)."""
    buf = io.BytesIO()
    missing = []
    used = set()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for arcname, url in files:
            arcname = re.sub(r'[^A-Za-z0-9._ -]', '_', arcname)
            while arcname in used:
                arcname = '_' + arcname
            used.add(arcname)
            data = None
            try:
                data = download_bytes(url, target_bucket=config.S3_BUCKET_REIMBURSEMENT)
            except Exception as e:
                logger.error(f"ZIP: could not read {url}: {e}")
            if data is None:
                missing.append(arcname)
                continue
            zf.writestr(arcname, data)
        for name, txt in (extra_text or {}).items():
            zf.writestr(name, txt)
        if missing:
            zf.writestr('_MISSING.txt', 'These files could not be read from storage:\n'
                        + '\n'.join(missing) + '\n')
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=zip_name, mimetype='application/zip')


@bp.route('/api/claim/<int:claim_id>/bills.zip')
@_reimbursement_access
def api_claim_bills_zip(claim_id):
    """All bills of a claim (every line) + its summary PDF as one ZIP."""
    db = get_session()
    try:
        claim = db.query(Claim).filter_by(id=claim_id).first()
        if not claim:
            return jsonify({'error': 'Claim not found'}), 404
        if not _is_admin() and claim.user_id != session.get('user_id'):
            return jsonify({'error': 'Access denied'}), 403
        files = []
        if claim.pdf_path and claim.pdf_path.startswith('http'):
            files.append((f"Summary_claim_{claim.id}.pdf", claim.pdf_path))
        for it in sorted(claim.items, key=lambda x: (x.sn or 0, x.id or 0)):
            for b in _sorted_bills(it):
                if b.bill_path:
                    files.append((f"Entry{it.sn}_Bill{b.position}_{b.bill_filename or 'bill'}", b.bill_path))
        who = _slug(claim.user_name or (claim.user_email or '').split('@')[0], 30)
        return _zip_response(files, f"claim_{claim.id}_{who}_bills.zip")
    finally:
        db.close()


@bp.route('/api/org-card/<int:payment_id>/bills.zip')
@_reimbursement_access
def api_org_card_bills_zip(payment_id):
    """All bills of one org-card entry as one ZIP."""
    db = get_session()
    try:
        p = db.query(OrgCardPayment).filter_by(id=payment_id).first()
        if not p:
            return jsonify({'error': 'Entry not found'}), 404
        if not _is_admin() and p.user_id != session.get('user_id'):
            return jsonify({'error': 'Access denied'}), 403
        files = [(f"Bill{b.position}_{b.bill_filename or 'bill'}", b.bill_path)
                 for b in _org_card_bills(p) if b.bill_path]
        if not files and p.bill_path:
            files = [(f"Bill1_{p.bill_filename or 'bill'}", p.bill_path)]
        status = p.status or 'pending'
        info = '\n'.join([
            f"Bills and Payment entry #{p.id}",
            f"Paid by:          {p.user_name or ''} <{p.user_email or ''}>",
            f"Company:          {p.company or ''}",
            f"Payment date:     {p.payment_date.strftime('%d %b %Y') if p.payment_date else ''}",
            f"Payment for:      {p.payment_for or ''}",
            f"Paid to:          {p.paid_to or ''}",
            f"Amount:           {float(p.amount or 0):,.2f}",
            f"Status:           {status.title()}",
            f"Decided on (IST): {_ist(p.status_updated_at) if status in ('completed', 'rejected') else ''}",
            f"Decided by:       {(p.action_by_name or '') if status in ('completed', 'rejected') else ''}",
            f"Admin remark:     {p.admin_remark or ''}",
            f"User remark:      {p.user_remark or ''}",
            f"Bills:            {len(files)}",
            f"Bills status:     {_bill_status(p).title()}",
            f"Bills decided on: {_ist(p.bill_status_at) if _bill_status(p) in ('verified', 'rejected') else ''}",
            f"Bills decided by: {(p.bill_action_by_name or '') if _bill_status(p) in ('verified', 'rejected') else ''}",
            f"Bills remark:     {p.bill_remark or ''}",
        ]) + '\n'
        return _zip_response(files, f"org_card_{p.id}_{_slug(p.payment_for, 30)}_bills.zip",
                             extra_text={'_ENTRY_INFO.txt': info})
    finally:
        db.close()
