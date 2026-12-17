"""Reimbursement notifications: e-mail + in-app bell, in one place.

For every event below this module
  1. writes one row per recipient in reimbursement.notifications (the bell), and
  2. sends the e-mail(s) through mail.py in a background thread, so a slow or
     broken mail server never slows down or stops the user's action.
Every failure is logged only.

Events
  a) org-card entry marked Completed          -> the user
  b) org-card entry moved back to Pending     -> the user
  a2) org-card entry Rejected (with reason)   -> the user
  a3) org-card BILLS Verified / Rejected       -> the user
  c) admin adds / changes an org-card remark  -> the user
  d) new org-card entry, or bills added       -> all reimbursement admins
  e) claim submitted                          -> the claimant + all admins
  f) claim status changed (with the remark)   -> the claimant

Admins = REIMBURSEMENT_ADMIN_EMAILS (comma separated, optional) if set,
otherwise every user with access_reimbursement_admin = true.
"""
import logging
import threading
from datetime import datetime, timedelta

from flask import has_request_context, request
from sqlalchemy import text

import config
from database import get_session
from modules.reimbursement import mail
from modules.reimbursement.models import Notification

logger = logging.getLogger(__name__)

# Tests switch this off to send synchronously.
SEND_IN_BACKGROUND = True

# Admins who get the bell for admin events (new entry / bills added / new
# claim) but NOT the admin e-mails. Arjun Mali asked for fewer Outlook mails,
# so he keeps the bell only. Mails about his own claims / entries are unchanged.
# Extra addresses can be added with REIMBURSEMENT_BELL_ONLY_EMAILS in .env.
BELL_ONLY_ADMIN_EMAILS = {"arjun.mali@niveshaay.com"}


def _admin_mail_recipients(admins):
    """Admins minus the bell-only ones (compared trimmed, lower case)."""
    skip = {e.strip().lower() for e in BELL_ONLY_ADMIN_EMAILS}
    skip |= {e.strip().lower() for e in (getattr(config, 'REIMBURSEMENT_BELL_ONLY_EMAILS', None) or [])}
    return [a for a in admins if a and a.strip().lower() not in skip]


IST = timedelta(hours=5, minutes=30)


# ---------------------------------------------------------------- helpers ----

def base_url():
    """Public address for links in mails / Excel (APP_BASE_URL, else this request's)."""
    if getattr(config, 'APP_BASE_URL', ''):
        return config.APP_BASE_URL
    if has_request_context():
        return request.url_root.rstrip('/')
    return ''


def abs_link(path):
    return f"{base_url()}{path}" if path else ''


def ist_now_text():
    return (datetime.utcnow() + IST).strftime('%d %b %Y, %I:%M %p IST')


def inr(amount):
    """1234567.5 -> '₹12,34,567.50' (Indian grouping)."""
    try:
        v = float(amount or 0)
    except (TypeError, ValueError):
        v = 0.0
    neg = v < 0
    whole, frac = f"{abs(v):.2f}".split('.')
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ','.join(groups + [tail])
    return f"{'-' if neg else ''}₹{whole}.{frac}"


def admin_emails():
    """Who receives the admin mails (lower-case, de-duplicated)."""
    configured = getattr(config, 'REIMBURSEMENT_ADMIN_EMAILS', None) or []
    if configured:
        return list(dict.fromkeys(configured))
    db = get_session()
    try:
        rows = db.execute(text(
            "SELECT lower(email) FROM universal.users "
            "WHERE access_reimbursement_admin = TRUE AND email IS NOT NULL AND email <> ''"))
        return list(dict.fromkeys(r[0] for r in rows))
    except Exception as e:
        logger.error(f"Could not read reimbursement admins: {e}")
        return []
    finally:
        db.close()


def _add_notifications(recipients, message, link_path):
    """One bell row per recipient. Own session, so it never affects the caller."""
    recipients = [r.strip().lower() for r in recipients if r and r.strip()]
    if not recipients:
        return
    db = get_session()
    try:
        for r in dict.fromkeys(recipients):
            db.add(Notification(user_email=r, message=message[:1000], link=link_path))
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Could not save notification '{message[:60]}': {e}")
    finally:
        db.close()


def _run(jobs):
    for fn, args, kwargs in jobs:
        try:
            fn(*args, **kwargs)
        except Exception as e:      # mail.py already logs; this is a last guard
            logger.error(f"Notification mail failed: {e}")


def _send_mails(jobs):
    if not jobs:
        return
    if SEND_IN_BACKGROUND:
        threading.Thread(target=_run, args=(jobs,), daemon=True).start()
    else:
        _run(jobs)


def _org_card_rows(p, extra=()):
    rows = [
        ('Company', p.company or '-'),
        ('Paid to', p.paid_to or '-'),
        ('Amount', inr(p.amount)),
        ('Payment for', p.payment_for or '-'),
        ('Payment date', p.payment_date.strftime('%d %b %Y') if p.payment_date else '-'),
    ]
    rows.extend(extra)
    return rows


# ----------------------------------------------------------------- events ----

def org_card_status_changed(p, new_status, remark):
    """(a) completed / (b) back to pending / rejected -> the user."""
    when = ist_now_text()
    link_path = '/reimbursement/org-card'
    if new_status == 'rejected':
        reason = remark or p.admin_remark or '-'
        admin = p.action_by_name or p.action_by_email or 'Accounts'
        rows = _org_card_rows(p, [('Status', 'Rejected'),
                                  ('Reason', reason),
                                  ('Rejected by', admin),
                                  ('Date / time', when)])
        subject = f"Bills and Payment: payment rejected - {p.payment_for}"
        heading = ("Your Bills and Payment entry was rejected. You cannot change its bills; "
                   "you can delete it and log a new entry.")
        message = f"Bills and Payment entry \"{p.payment_for}\" ({inr(p.amount)}) was rejected by {admin}. Reason: {reason}"
        _add_notifications([p.user_email], message, link_path)
        _send_mails([(mail.send_notice, (p.user_email, subject, heading, rows, abs_link(link_path)), {})])
        return
    label = 'Completed' if new_status == 'completed' else 'Pending'
    rows = _org_card_rows(p, [('Status', label),
                              ('Admin remark', remark or p.admin_remark or '-'),
                              ('Date / time', when)])
    if new_status == 'completed':
        subject = f"Bills and Payment: payment completed - {p.payment_for}"
        heading = "Your Bills and Payment entry has been checked and the payment marked Completed."
        message = f"Bills and Payment entry \"{p.payment_for}\" ({inr(p.amount)}) was marked Completed."
    else:
        subject = f"Bills and Payment: payment moved back to pending - {p.payment_for}"
        heading = "Your Bills and Payment entry was moved back to Pending. You can change its bills again."
        message = f"Bills and Payment entry \"{p.payment_for}\" ({inr(p.amount)}) was moved back to Pending."
    _add_notifications([p.user_email], message, link_path)
    _send_mails([(mail.send_notice, (p.user_email, subject, heading, rows, abs_link(link_path)), {})])


def org_card_bills_status_changed(p, new_status, remark):
    """Bills Verified / Bills Rejected -> the user (mail + bell)."""
    link_path = '/reimbursement/org-card'
    admin = p.bill_action_by_name or p.bill_action_by_email or 'Accounts'
    n = len(p.bills)
    if new_status == 'rejected':
        label, extra = 'Rejected', [('Reason', remark or p.bill_remark or '-')]
        subject = f"Bills and Payment: bills rejected - {p.payment_for}"
        heading = ("The bills of your Bills and Payment entry were rejected. Please remove the wrong "
                   "bill(s) and add the correct ones - the check then starts again.")
        message = (f"Bills of \"{p.payment_for}\" ({inr(p.amount)}) were rejected by {admin}. "
                   f"Reason: {remark or p.bill_remark or '-'}")
    else:
        label, extra = 'Verified', [('Remark', remark or '-')]
        subject = f"Bills and Payment: bills verified - {p.payment_for}"
        heading = "The bills of your Bills and Payment entry were checked and verified."
        message = (f"Bills of \"{p.payment_for}\" ({inr(p.amount)}) were verified by {admin}."
                   + (f" Remark: {remark}" if remark else ''))
    rows = _org_card_rows(p, [('Bills', f"{label} ({n} bill{'s' if n != 1 else ''})")] + extra +
                          [('By', admin), ('Date / time', ist_now_text())])
    _add_notifications([p.user_email], message, link_path)
    _send_mails([(mail.send_notice, (p.user_email, subject, heading, rows, abs_link(link_path)), {})])


def org_card_remark_changed(p):
    """(c) admin adds / changes / clears the remark -> the user."""
    link_path = '/reimbursement/org-card'
    remark = p.admin_remark or '(remark removed)'
    rows = _org_card_rows(p, [('Admin remark', remark), ('Date / time', ist_now_text())])
    subject = f"Bills and Payment: admin remark - {p.payment_for}"
    message = f"Admin remark on \"{p.payment_for}\": {remark}"
    _add_notifications([p.user_email], message, link_path)
    _send_mails([(mail.send_notice,
                  (p.user_email, subject, "Accounts added or changed a remark on your Bills and Payment entry.",
                   rows, abs_link(link_path)), {})])


def org_card_logged(p, n_new_bills, is_new_entry):
    """(d) new entry, or bills added to an entry -> all admins."""
    admins = admin_emails()
    if not admins:
        logger.warning("No reimbursement admin found to notify (set REIMBURSEMENT_ADMIN_EMAILS)")
        return
    link_path = '/reimbursement/org-card/admin'
    who = p.user_name or p.user_email
    total_bills = len(p.bills)
    rows = [('Logged by', f"{who} ({p.user_email})")] + _org_card_rows(p, [
        ('Bills', f"{total_bills}" + (f" ({n_new_bills} new)" if not is_new_entry and n_new_bills else '')),
        ('Date / time', ist_now_text())])
    if is_new_entry:
        subject = f"Bills and Payment: new entry - {who}: {inr(p.amount)} to {p.paid_to or '-'}"
        heading = "A new Bills and Payment entry was logged."
        message = (f"{who} logged a Bills and Payment entry: {p.company or '-'}, {inr(p.amount)} "
                   f"to {p.paid_to or '-'} ({total_bills} bill{'s' if total_bills != 1 else ''}).")
    else:
        subject = f"Bills and Payment: bills added - {who}: {p.payment_for}"
        heading = f"{n_new_bills} bill{'s were' if n_new_bills != 1 else ' was'} added to a Bills and Payment entry."
        message = (f"{who} added {n_new_bills} bill{'s' if n_new_bills != 1 else ''} to "
                   f"\"{p.payment_for}\" ({inr(p.amount)}). Now {total_bills} bill{'s' if total_bills != 1 else ''}.")
    _add_notifications(admins, message, link_path)
    _send_mails([(mail.send_notice, (a, subject, heading, rows, abs_link(link_path)), {})
                 for a in _admin_mail_recipients(admins)])


def claim_submitted(claim):
    """(e) claim submitted -> the claimant ("PDF received") + all admins."""
    who = claim.user_name or claim.user_email
    n_lines = len(claim.items)
    n_bills = sum(len(i.bills) for i in claim.items)
    pdf_path = f"/reimbursement/api/claim/{claim.id}/pdf"
    jobs = [(mail.send_pdf_received,
             (who, claim.user_email, claim.title, [i.payment_type or 'office' for i in claim.items]),
             {'link': abs_link('/reimbursement/')})]
    _add_notifications([claim.user_email],
                       f"Your claim \"{claim.title}\" ({inr(claim.total_amount)}) was received. Status: Pending.",
                       '/reimbursement/')
    admins = admin_emails()
    if admins:
        rows = [
            ('Submitted by', f"{who} ({claim.user_email})"),
            ('Claim title', claim.title),
            ('Total', inr(claim.total_amount)),
            ('Expense lines', str(n_lines)),
            ('Bills', str(n_bills)),
            ('Summary PDF', abs_link(pdf_path)),
            ('Date / time', ist_now_text()),
        ]
        subject = f"New reimbursement claim - {who}: {claim.title} ({inr(claim.total_amount)})"
        _add_notifications(admins,
                           f"New claim from {who}: \"{claim.title}\", {inr(claim.total_amount)}, "
                           f"{n_lines} line{'s' if n_lines != 1 else ''}, {n_bills} bill{'s' if n_bills != 1 else ''}.",
                           '/reimbursement/admin')
        jobs += [(mail.send_notice, (a, subject, "A reimbursement claim was submitted and is waiting for review.",
                                     rows, abs_link('/reimbursement/admin')), {})
                 for a in _admin_mail_recipients(admins)]
    else:
        logger.warning("No reimbursement admin found to notify (set REIMBURSEMENT_ADMIN_EMAILS)")
    _send_mails(jobs)


def claim_status_changed(claim, new_status, remark):
    """(f) approve / reject / back to pending -> the claimant (remark included)."""
    label = {'approved': 'Approved', 'rejected': 'Rejected', 'pending': 'Pending'}.get(new_status, new_status)
    message = f"Your claim \"{claim.title}\" is now {label}." + (f" Remark: {remark}" if remark else '')
    _add_notifications([claim.user_email], message, '/reimbursement/')
    _send_mails([(mail.send_status_changed,
                  (claim.user_name or claim.user_email, claim.user_email, claim.title, new_status, remark),
                  {'link': abs_link('/reimbursement/'), 'changed_at': ist_now_text()})])
