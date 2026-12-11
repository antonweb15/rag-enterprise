"""Sends a branded test email through the configured SMTP relay (Brevo etc., SMTP_* in .env).

Usage: python scripts/send_test_email.py you@example.com
"""

from __future__ import annotations

import sys

from rag_core.contracts.settings import Settings
from rag_core.notifications.email import send_email
from rag_core.notifications.templates import render_email


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    to = sys.argv[1]
    html_body = render_email(
        "Test email",
        ["Hello!", "This is a test message from Confessa. Styling and delivery work."],
        cta_label="Open Confessa",
        cta_url="https://confessa.by",
        footer="You received this because someone ran the SMTP test script.",
    )
    text_body = "Hello!\n\nThis is a test message from Confessa.\nhttps://confessa.by"
    send_email(to, "Confessa test email", html_body, text_body, settings=Settings())
    print(f"Sent to {to}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
