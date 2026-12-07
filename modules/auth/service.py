import smtplib
import random
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import config

logger = logging.getLogger(__name__)


def generate_otp():
    return str(random.randint(100000, 999999))


def send_otp_email(to_email, otp_code):
    sender_email = config.MAIL_USERNAME
    sender_password = config.MAIL_PASSWORD

    if not sender_email or not sender_password:
        logger.error("Mail credentials not configured in .env")
        return False

    subject = "Your Login OTP"
    body = (
        f"Hello,\n\nYour One-Time Password (OTP) for login is: {otp_code}\n\n"
        f"This OTP is valid for {config.OTP_VALID_SECS // 60} minutes.\n\n"
        f"Regards,\nNiveshaay Utility Dashboard"
    )

    msg = MIMEMultipart()
    msg['From'] = sender_email
    msg['To'] = to_email
    msg['Subject'] = subject
    msg.attach(MIMEText(body, 'plain'))

    try:
        server = smtplib.SMTP(config.MAIL_SERVER, config.MAIL_PORT)
        if config.MAIL_USE_TLS:
            server.starttls()
        server.login(sender_email, sender_password)
        server.send_message(msg)
        server.quit()
        return True
    except Exception as e:
        logger.error(f"Failed to send email to {to_email}: {e}")
        return False
