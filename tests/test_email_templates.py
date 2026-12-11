from pathlib import Path

from rag_core.notifications.templates import render_email

ROOT = Path(__file__).resolve().parent.parent


def test_render_email_has_button_and_plain_link() -> None:
    html = render_email(
        "Sign in", ["Hello!"], cta_label="Open chat", cta_url="https://x.test/a?t=1&b=2"
    )
    assert html.count('href="https://x.test/a?t=1&amp;b=2"') == 2
    assert "Open chat" in html
    assert "#2F2FE0" in html
    assert "confessa" in html


def test_render_email_escapes_text() -> None:
    html = render_email("<b>t</b>", ["<script>x</script>"])
    assert "<script>" not in html
    assert "&lt;b&gt;" in html


def test_admin_has_no_legacy_jade_colors() -> None:
    src = (ROOT / "apps" / "admin" / "src" / "main.ts").read_text().lower()
    for legacy in ("#0c1512", "#13201c", "#26332e", "#2e706d", "#4fb39b", "#8aa096"):
        assert legacy not in src
