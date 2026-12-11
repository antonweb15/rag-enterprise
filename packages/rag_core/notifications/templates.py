"""Branded transactional email layout (Confessa final Aura palette, docs/brand/BRAND.md).

Email clients strip ``<style>`` blocks and CSS variables, so the layout uses tables and inline
styles only. The wordmark is text (SVG is not rendered by most clients).
"""

from __future__ import annotations

from html import escape

_BG = "#F5F4F0"
_SURF = "#FFFFFF"
_INK = "#0F0F12"
_MUTED = "#6B6A66"
_LINE = "#E5E3DD"
_ACCENT = "#2F2FE0"
_SPARK = "#D4FF3A"
_FONT = "Geist,'Segoe UI',Helvetica,Arial,sans-serif"


def render_email(
    title: str,
    paragraphs: list[str],
    cta_label: str | None = None,
    cta_url: str | None = None,
    footer: str = "",
) -> str:
    """Renders a branded HTML email. All text arguments are plain text and get escaped."""
    body = "".join(
        f'<p style="margin:0 0 14px;font-size:16px;line-height:1.55;color:{_MUTED}">{escape(p)}</p>'
        for p in paragraphs
    )
    cta = ""
    if cta_label and cta_url:
        url = escape(cta_url, quote=True)
        cta = (
            '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:24px 0">'
            f'<tr><td style="border-radius:999px;background:{_ACCENT}">'
            f'<a href="{url}" style="display:inline-block;padding:14px 32px;font-family:{_FONT};'
            f"font-size:16px;font-weight:600;color:#FFFFFF;text-decoration:none;"
            f'border-radius:999px">{escape(cta_label)}</a></td></tr></table>'
            f'<p style="margin:0 0 6px;font-size:13px;color:{_MUTED}">'
            "If the button does not work, copy this link into your browser:</p>"
            f'<p style="margin:0 0 14px;font-size:13px;word-break:break-all">'
            f'<a href="{url}" style="color:{_ACCENT}">{url}</a></p>'
        )
    foot = (
        f'<p style="margin:20px 0 0;font-size:12px;line-height:1.5;color:{_MUTED}">'
        f"{escape(footer)}</p>"
        if footer
        else ""
    )
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light only">'
        f"<title>{escape(title)}</title></head>"
        f'<body style="margin:0;padding:0;background:{_BG}">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{_BG};font-family:{_FONT}"><tr><td align="center" '
        'style="padding:40px 16px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:520px">'
        f'<tr><td style="padding:0 8px 20px;font-size:22px;font-weight:700;'
        f'letter-spacing:-.6px;color:{_INK}">confessa'
        f'<span style="display:inline-block;width:8px;height:8px;margin-left:6px;'
        f'border-radius:50%;background:{_SPARK}"></span></td></tr>'
        f'<tr><td style="background:{_SURF};border:1px solid {_LINE};border-radius:28px;'
        'padding:40px 36px">'
        f'<h1 style="margin:0 0 14px;font-size:26px;line-height:1.15;letter-spacing:-.6px;'
        f'font-weight:700;color:{_INK}">{escape(title)}</h1>'
        f"{body}{cta}{foot}</td></tr>"
        f'<tr><td style="padding:20px 8px 0;font-size:12px;color:{_MUTED}">'
        "Here you will be heard.</td></tr>"
        "</table></td></tr></table></body></html>"
    )
