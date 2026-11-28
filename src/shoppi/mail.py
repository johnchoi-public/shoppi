"""Outgoing email (optional): sign-up confirmation and password-reset links.

Configured with SHOPPI_SMTP_*. With no SMTP host set, `get_mailer()` is None and
the app runs without these flows (see config.py).

Messages are plain text and contain exactly one link. The one-time token rides
in the URL *fragment* (`/reset#<token>`), which browsers never send to a server,
so it doesn't end up in access logs or Referer headers.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

from shoppi.config import get_settings

log = logging.getLogger("shoppi")


class Mailer(Protocol):
    def send(self, to: str, subject: str, body: str) -> None: ...


class SmtpMailer:
    def send(self, to: str, subject: str, body: str) -> None:
        s = get_settings()
        msg = EmailMessage()
        msg["From"] = s.smtp_from or s.smtp_username or f"shoppi@{s.smtp_host}"
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        context = ssl.create_default_context()
        if s.smtp_security == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=15, context=context)
        else:
            server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15)
        with server:
            if s.smtp_security == "starttls":
                server.starttls(context=context)
            if s.smtp_username:
                server.login(s.smtp_username, s.smtp_password or "")
            server.send_message(msg)


_override: Mailer | None = None
_overridden = False


def set_mailer(mailer: Mailer | None, *, enabled: bool = True) -> None:
    """Replace the mailer (tests). `set_mailer(None, enabled=False)` goes back to configuration."""
    global _override, _overridden
    _override, _overridden = mailer, enabled


def get_mailer() -> Mailer | None:
    if _overridden:
        return _override
    return SmtpMailer() if get_settings().smtp_host else None


def send_quietly(to: str, subject: str, body: str) -> None:
    """Send in the background of a request. A failure is logged, never shown: the
    response must look the same whether or not there was anything to send."""
    mailer = get_mailer()
    if mailer is None:
        return
    try:
        mailer.send(to, subject, body)
    except Exception:
        log.exception("could not send email (%s)", subject)


def _link(path: str, token: str) -> str:
    return f"{get_settings().base_url}{path}#{token}"


def signup_message(token: str) -> tuple[str, str]:
    # Nothing the person typed (shop name, their name) goes in here: the address is
    # unproven, so the form must not be a way to send someone else chosen text.
    return ("Confirm your email to finish setting up Shoppi",
            f"Open this link and enter the password you chose, to finish setting up your shop on Shoppi:\n\n{_link('/verify', token)}\n\n"
            "It works once and expires in 24 hours. If you didn't ask for this, ignore this message: nothing has been created,\n"
            "and nothing will be unless someone enters the password that was chosen with this request.\n")


def already_registered_message() -> tuple[str, str]:
    return ("Your Shoppi account",
            "Someone tried to set up a new Shoppi shop with this email address, which already has an account.\n\n"
            f"If that was you, sign in here: {get_settings().base_url}/login\n"
            "If you've forgotten your password, use \"Forgot password?\" on that page.\n\n"
            "If it wasn't you, there is nothing to do: no changes were made.\n")


def reset_message(token: str) -> tuple[str, str]:
    return ("Reset your Shoppi password",
            f"Open this link to choose a new password:\n\n{_link('/reset', token)}\n\n"
            "It works once and expires in an hour. If you didn't ask for this, ignore this message: your password has not changed.\n")
