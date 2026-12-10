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
    """Sends one real magic-link email; passes if the relay accepts it (no EmailDeliveryError)."""
    required = ["SMTP_HOST", "SMTP_FROM", "EMAIL_SMOKE_TO"]
    if any(not os.getenv(key) for key in required):
        pytest.skip("Live email env is not configured (SMTP_HOST / SMTP_FROM / EMAIL_SMOKE_TO)")

    to = os.environ["EMAIL_SMOKE_TO"]
    link = "https://acme.confessa.by/api/v1/widget/magic-link/verify?token=ci-smoke"
    subject = "CI live smoke: your sign-in link"
    text_body = (
        f"Hello!\n\nFollow this link to open the chat (the link is valid for a limited "
        f"time):\n{link}\n\nIf you did not request sign-in, simply ignore this email."
    )
    html_body = (
        f"<p>Hello!</p><p>Click the button to open the chat "
        f'(the link is valid for a limited time):</p><p><a href="{link}">Open chat</a>'
        f"</p><p>If you did not request sign-in, simply ignore this email.</p>"
    )

    # send_email reads SMTP_* from Settings() itself; raises EmailDeliveryError on any failure.
    send_email(to, subject, html_body, text_body)
