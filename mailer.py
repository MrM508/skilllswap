"""Tiny SMTP mailer. Without SMTP_HOST configured, messages are written to the log
(handy in development: copy the verification / reset link from the console)."""
import logging
import os
import smtplib
from email.message import EmailMessage

log = logging.getLogger(__name__)


def send_mail(to, subject, body):
    host = os.environ.get("SMTP_HOST")
    if not host:
        log.warning("SMTP not configured. Mail to %s | %s\n%s", to, subject, body)
        return False
    msg = EmailMessage()
    msg["From"] = os.environ.get("SMTP_FROM", "SkillSwap <no-reply@localhost>")
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=15) as smtp:
            if os.environ.get("SMTP_TLS", "1") == "1":
                smtp.starttls()
            user = os.environ.get("SMTP_USER")
            if user:
                smtp.login(user, os.environ.get("SMTP_PASSWORD", ""))
            smtp.send_message(msg)
        return True
    except (smtplib.SMTPException, OSError):
        log.exception("Could not send mail to %s", to)
        return False
