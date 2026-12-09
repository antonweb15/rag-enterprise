"""Vendor-neutral transactional email over plain SMTP (stdlib only).

Implements a single :func:`send_email` helper on top of :mod:`smtplib` + STARTTLS. No third-party
dependency and no vendor SDK: the SMTP relay is selected entirely through the ``SMTP_*`` fields of
:class:`~rag_core.contracts.settings.Settings` (Brevo in production, but any relay works). This is
the only outbound-email path in the product; it backs the widget private-mode magic-link flow.

Design notes
------------
- **Fail-loud, not silent.** A misconfigured relay or an SMTP error raises
  :class:`EmailDeliveryError`; callers that must stay neutral to the end user (e.g. the magic-link
  endpoint, which never reveals whether an address is allowed) catch and log it themselves.
- **multipart/alternative.** Both ``text_body`` and ``html_body`` are sent so plain-text clients
  and the deliverability score both stay healthy.
- **Blocking I/O.** ``smtplib`` is synchronous; async callers must offload via
  ``asyncio.to_thread``.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from rag_core.contracts.settings import Settings

logger = logging.getLogger(__name__)


class EmailDeliveryError(RuntimeError):
    """Raised when an email cannot be built or delivered via SMTP."""


def send_email(
    to: str,
    subject: str,
    html_body: str,
    text_body: str,
    *,
    settings: Settings | None = None,
) -> None:
    """Sends a transactional email over SMTP + STARTTLS.

    Parameters mirror the common transactional shape: a single recipient, a subject, and both an
    HTML and a plain-text body (``multipart/alternative``). SMTP connection/auth/sender are read
    from :class:`Settings` (``SMTP_HOST``/``SMTP_PORT``/``SMTP_USER``/``SMTP_PASSWORD``/
    ``SMTP_FROM``/``SMTP_FROM_NAME``). Raises :class:`EmailDeliveryError` on any failure so the
    caller decides how to surface it (the magic-link endpoint swallows it to stay neutral).
    """
    cfg = settings or Settings()

    if not cfg.smtp_host or not cfg.smtp_from:
        raise EmailDeliveryError(
            "SMTP is not configured (SMTP_HOST / SMTP_FROM are required to send email)"
        )

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr((cfg.smtp_from_name or "", cfg.smtp_from))
    message["To"] = to
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")

    try:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as client:
            client.ehlo()
            client.starttls(context=ssl.create_default_context())
            client.ehlo()
            if cfg.smtp_user and cfg.smtp_password:
                client.login(cfg.smtp_user, cfg.smtp_password)
            client.send_message(message)
    except (smtplib.SMTPException, OSError) as exc:
        logger.warning("SMTP delivery failed for recipient: %s", exc)
        raise EmailDeliveryError(f"Failed to deliver email: {exc}") from exc
