"""Live SMTP smoke: sends ONE real magic-link email through the production Brevo relay.

Marked ``live_email`` so it is excluded from the default unit run (``pytest -q -m "not
integration"``) and only executed explicitly (``pytest -q -m live_email``) as the LAST step of the
CI backend job - i.e. only when every preceding gate (lint/mypy/tests/security/eval/load) is green.

Locally (and in any environment without the SMTP secrets) the test ``skip``s instead of failing.
The message mirrors the product magic-link email (``multipart/alternative``: text + html) so the
smoke exercises the exact outbound path: STARTTLS on 587 -> login on Brevo -> message accepted.
"""

from __future__ import annotations

import os

import pytest

from rag_core.notifications.email import send_email


@pytest.mark.live_email
def test_live_magic_link_email_via_brevo() -> None:
    """Sends one real CI test email; passes if the relay accepts it (no EmailDeliveryError)."""
    required = ["SMTP_HOST", "SMTP_FROM", "EMAIL_SMOKE_TO"]
    if any(not os.getenv(key) for key in required):
        pytest.skip("Live email env is not configured (SMTP_HOST / SMTP_FROM / EMAIL_SMOKE_TO)")

    to = os.environ["EMAIL_SMOKE_TO"]
    subject = "GitHub Actions Email Test"
    text_body = (
        "GitHub Actions Email Test\n\n"
        "Success! This is an automated message from your CI pipeline confirming "
        "that email delivery through the production SMTP relay is working.\n\n"
        "No action is required."
    )
    html_body = (
        '<div style="margin:0;padding:24px;background-color:#f4f6fb;'
        'font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:520px;margin:0 auto;background:#ffffff;border-radius:16px;'
        'overflow:hidden;box-shadow:0 6px 24px rgba(20,30,60,0.10);">'
        '<tr><td style="background:linear-gradient(135deg,#6a5cff 0%,#20c6ff 100%);'
        'padding:32px 28px;text-align:center;">'
        '<div style="font-size:40px;line-height:1;margin-bottom:10px;">&#9989;</div>'
        '<h1 style="margin:0;color:#ffffff;font-size:24px;font-weight:700;">'
        "GitHub Actions Email Test</h1></td></tr>"
        '<tr><td style="padding:32px 28px;color:#2b2f45;">'
        '<p style="margin:0 0 16px;font-size:18px;font-weight:600;color:#1a7f37;">'
        "Success &#127881;</p>"
        '<p style="margin:0 0 16px;font-size:15px;line-height:1.6;color:#4a5068;">'
        "This is an automated message from your <strong>CI pipeline</strong> confirming "
        "that email delivery through the production SMTP relay is working correctly.</p>"
        '<p style="margin:0;font-size:14px;line-height:1.6;color:#8990a8;">'
        "No action is required &mdash; you can safely ignore this email.</p></td></tr>"
        '<tr><td style="padding:18px 28px;background:#f4f6fb;text-align:center;'
        'font-size:12px;color:#9aa0b8;">Sent automatically by GitHub Actions CI</td></tr>'
        "</table></div>"
    )

    # send_email reads SMTP_* from Settings() itself; raises EmailDeliveryError on any failure.
    send_email(to, subject, html_body, text_body)
