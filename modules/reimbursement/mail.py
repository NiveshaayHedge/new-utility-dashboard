"""Reimbursement e-mails.

To the claimant (claim.user_email):
  * send_pdf_received   - on submit: "Payment PDF received. Status: pending."
  * send_status_changed - on approve / reject / back to pending (with remark).
Everything else (org-card completed / reopened / remark, new org-card entry or
bills, new claim for admins) uses send_notice - one short mail with a few
"label: value" rows and a link. notify.py decides who gets what and also
writes the in-app notification for each mail.

SMTP settings come from config (MAIL_SERVER, MAIL_PORT, MAIL_USE_TLS,
MAIL_USERNAME, MAIL_PASSWORD, MAIL_DEFAULT_SENDER) - nothing is hardcoded.
Every function swallows and logs its own errors and returns True/False, so a
mail problem can never stop a claim from being saved.
"""
import html
import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import config

logger = logging.getLogger(__name__)

# Addresses that must never receive ANY e-mail from the Reimbursement portal.
# They still get the in-app bell. Arjun Mali asked for no reimbursement mails.
NO_MAIL_EMAILS = {"arjun.mali@niveshaay.com"}


def _is_blocked(to_email):
    e = (to_email or "").strip().lower()
    extra = {x.strip().lower() for x in
             (getattr(config, 'REIMBURSEMENT_BELL_ONLY_EMAILS', None) or [])}
    return e in NO_MAIL_EMAILS or e in extra


_STATUS_TEXT = {
    'pending': 'Pending',
    'approved': 'Approved',
    'rejected': 'Rejected',
}


def _as_bool(v, default=True):
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() in ('1', 'true', 'yes', 'on')
    return bool(v)


def _send(to_email, subject, text_body, html_body):
    """Send one mail. Returns True on success, False (and logs) on any failure."""
    if _is_blocked(to_email):
        logger.info("Reimbursement mail skipped for blocked address")
        return True     # same as a successful send, so callers see no error
    if not to_email:
        logger.error("Reimbursement mail skipped: no recipient")
        return False
    try:
        server = getattr(config, 'MAIL_SERVER', None)
        port = int(getattr(config, 'MAIL_PORT', 587) or 587)
        use_tls = _as_bool(getattr(config, 'MAIL_USE_TLS', True))
        username = getattr(config, 'MAIL_USERNAME', None)
        password = getattr(config, 'MAIL_PASSWORD', None)
        sender = getattr(config, 'MAIL_DEFAULT_SENDER', None) or username
        if not server or not sender:
            logger.error("Reimbursement mail skipped: MAIL_SERVER / sender not configured")
            return False

        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = sender
        msg['To'] = to_email
        msg.attach(MIMEText(text_body, 'plain', 'utf-8'))
        msg.attach(MIMEText(html_body, 'html', 'utf-8'))

        with smtplib.SMTP(server, port, timeout=20) as smtp:
            smtp.ehlo()
            if use_tls:
                smtp.starttls()
                smtp.ehlo()
            if username and password:
                smtp.login(username, password)
            smtp.sendmail(sender, [to_email], msg.as_string())
        logger.info(f"Reimbursement mail sent to {to_email}: {subject}")
        return True
    except Exception as e:
        logger.error(f"Reimbursement mail to {to_email} failed: {e}")
        return False


def _kind_label(payment_types):
    """['office','online',...] -> 'office', 'online' or 'office and online'."""
    kinds = {(t or 'office').lower() for t in payment_types}
    if kinds >= {'office', 'online'}:
        return 'office and online'
    if 'online' in kinds:
        return 'online'
    return 'office'


def _wrap_html(rows, footer, link=None):
    cells = ''.join(
        f'<tr><td style="padding:6px 14px 6px 0;color:#64748b;font-size:13px;vertical-align:top;">{html.escape(k)}</td>'
        f'<td style="padding:6px 0;color:#1e293b;font-size:13px;font-weight:600;white-space:pre-wrap;">{html.escape(str(v))}</td></tr>'
        for k, v in rows)
    button = (f'<p style="margin-top:16px;"><a href="{html.escape(link, quote=True)}" '
              'style="background:#1f7a42;color:#fff;text-decoration:none;padding:9px 16px;'
              'border-radius:7px;font-size:13px;font-weight:600;">Open in Utility Dashboard</a></p>'
              if link else '')
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:560px;">'
        f'<table style="border-collapse:collapse;">{cells}</table>'
        f'{button}'
        f'<p style="color:#64748b;font-size:12px;margin-top:18px;">{html.escape(footer)}</p>'
        '</div>')


def _text_body(heading, rows, link=None):
    return (heading + "\n\n"
            + '\n'.join(f"{k}: {v}" for k, v in rows)
            + (f"\n\nOpen: {link}" if link else '')
            + "\n\nRegards,\nNiveshaay Utility Dashboard")


def send_notice(to_email, subject, heading, rows, link=None):
    """Generic short notification mail: a heading, "label: value" rows and an
    optional link. Returns True/False; never raises."""
    body = ('<p style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#0d3d21;'
            f'font-weight:700;">{html.escape(heading)}</p>'
            + _wrap_html(rows, 'Regards, Niveshaay Utility Dashboard', link))
    return _send(to_email, subject, _text_body(heading, rows, link), body)


def send_pdf_received(claimant_name, claimant_email, claim_title, payment_types, link=None):
    """Mail sent when a claim is submitted."""
    kind = _kind_label(payment_types)
    subject = f"Payment PDF received - {claim_title} (Status: pending)"
    rows = [
        ('Claimant', claimant_name or claimant_email),
        ('Claim title', claim_title),
        ('Expense lines', kind),
        ('Status', 'Pending'),
    ]
    return send_notice(claimant_email, subject, "Payment PDF received. Status: pending.", rows, link)


def send_status_changed(claimant_name, claimant_email, claim_title, new_status, remark='', link=None,
                        changed_at=''):
    """Mail sent when an admin approves, rejects or sends a claim back to pending."""
    label = _STATUS_TEXT.get(new_status, str(new_status).title())
    subject = f"Reimbursement {label.lower()} - {claim_title}"
    rows = [
        ('Claimant', claimant_name or claimant_email),
        ('Claim title', claim_title),
        ('New status', label),
    ]
    rows.append(('Admin remark', remark or '-'))
    if changed_at:
        rows.append(('Date / time', changed_at))
    return send_notice(claimant_email, subject, f"Your payment PDF status is now: {label}.", rows, link)
