"""Send approved enquiries from the user's own mailbox via SMTP."""

from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage

from .config import Config

log = logging.getLogger("flatfind.sender")


class SendError(Exception):
    pass


def smtp_configured(cfg: Config) -> bool:
    s = cfg.secrets
    return bool(s.smtp_host and s.smtp_user and s.smtp_password)


def send_email(cfg: Config, to_email: str, subject: str, body: str) -> None:
    s = cfg.secrets
    if not smtp_configured(cfg):
        raise SendError("SMTP is not configured (SMTP_HOST/SMTP_USER/SMTP_PASSWORD)")

    msg = EmailMessage()
    msg["From"] = s.smtp_from or s.smtp_user
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    try:
        if s.smtp_port == 587:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as server:
                server.starttls()
                server.login(s.smtp_user, s.smtp_password)
                server.send_message(msg)
        else:
            with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=30) as server:
                server.login(s.smtp_user, s.smtp_password)
                server.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        raise SendError(f"SMTP send failed: {e}") from e
    log.info("Sent enquiry to %s: %s", to_email, subject)
