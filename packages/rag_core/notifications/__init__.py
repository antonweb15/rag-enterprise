"""Outbound notifications (email channel).

Vendor-neutral transactional email over plain SMTP (stdlib ``smtplib`` + STARTTLS). Introduced
for the widget private-mode magic-link flow (see ``services.api.widget_app``). No third-party
SDK or vendor lock-in: any SMTP relay (Brevo, Postmark, SES, self-hosted) works via the
``SMTP_*`` settings.
"""

from __future__ import annotations

from rag_core.notifications.email import EmailDeliveryError, send_email

__all__ = ["EmailDeliveryError", "send_email"]
