"""Outgoing email: sign-in codes and invitations. PROTECTED PATH.

Messages carry secrets (a temporary password, a login code), so nothing here logs a message body, and the
`outbox` mailer, which writes messages to disk, exists for development and tests only.
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
import ssl
import time
import uuid
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

from ..core.config import EmailConfig

log = logging.getLogger("factory.mail")
SMTP_TIMEOUT = 10.0
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class MailError(Exception):
    """A message could not be sent. The text is safe to log (it never contains the message)."""


class Mailer:
    configured = True

    def send(self, to: str, subject: str, body: str) -> None:
        raise NotImplementedError


class NullMailer(Mailer):
    configured = False

    def send(self, to: str, subject: str, body: str) -> None:
        raise MailError("email is not configured ([email] kind)")


class OutboxMailer(Mailer):
    """Writes each message as a JSON file (mode 600) instead of sending it. Development and tests only."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)

    def send(self, to: str, subject: str, body: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dir.chmod(0o700)
        path = self.dir / f"{time.time_ns()}-{uuid.uuid4().hex[:6]}.json"
        path.write_text(json.dumps({"to": to, "subject": subject, "body": body}))
        path.chmod(0o600)

    def messages(self) -> list[dict]:
        return [json.loads(p.read_text()) for p in sorted(self.dir.glob("*.json"))] if self.dir.exists() else []


class SmtpMailer(Mailer):
    def __init__(self, cfg: EmailConfig, password: str = ""):
        self.cfg, self.password = cfg, password
        implicit_tls = cfg.port == 465
        if cfg.username and not (implicit_tls or cfg.starttls or cfg.host in _LOCAL_HOSTS):
            raise ValueError("email: refusing to send SMTP credentials without TLS (set starttls = true)")

    def send(self, to: str, subject: str, body: str) -> None:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.cfg.from_addr, to, subject
        msg["Date"], msg["Message-ID"] = formatdate(localtime=False), make_msgid()
        msg.set_content(body)
        try:
            ctx = ssl.create_default_context()
            if self.cfg.port == 465:
                smtp = smtplib.SMTP_SSL(self.cfg.host, self.cfg.port, timeout=SMTP_TIMEOUT, context=ctx)
            else:
                smtp = smtplib.SMTP(self.cfg.host, self.cfg.port, timeout=SMTP_TIMEOUT)
            with smtp:
                if self.cfg.port != 465 and self.cfg.starttls:
                    smtp.starttls(context=ctx)
                if self.cfg.username:
                    smtp.login(self.cfg.username, self.password)
                smtp.send_message(msg)
        except (smtplib.SMTPException, OSError) as e:
            raise MailError(f"SMTP delivery failed: {type(e).__name__}") from None


def make_mailer(cfg: EmailConfig, data_dir: Path) -> Mailer:
    if cfg.kind == "smtp":
        return SmtpMailer(cfg, os.environ.get("FACTORY_SMTP_PASSWORD", ""))
    if cfg.kind == "outbox":
        log.warning("email kind \"outbox\": messages, including passwords and login codes, are written to "
                    "%s in plaintext. Development only.", Path(data_dir) / "outbox")
        return OutboxMailer(Path(data_dir) / "outbox")
    return NullMailer()


# ---- message texts
def login_code_message(title: str, code: str, minutes: int) -> tuple[str, str]:
    return (f"Your {title} sign-in code",
            f"Your {title} sign-in code is: {code}\n\n"
            f"It expires in {minutes} minutes and works once. If you did not try to sign in, someone may know "
            f"your password: change it and tell an administrator.\n")


def invite_message(title: str, username: str, password: str, login_url: str, hours: int) -> tuple[str, str]:
    return (f"Your {title} account",
            f"An administrator created an account for you on {title}.\n\n"
            f"  Username: {username}\n"
            f"  Temporary password: {password}\n\n"
            f"Sign in here: {login_url}\n\n"
            f"You will be emailed a verification code at each sign-in, and asked to choose your own password "
            f"first. The temporary password stops working after {hours} hours.\n")
