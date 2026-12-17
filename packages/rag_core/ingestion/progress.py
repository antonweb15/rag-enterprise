"""Per-document processing progress stored in ``documents.doc_metadata["progress"]``.

Cheap by design: one short UPDATE per stage, read by the admin list (polled every 3s).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

STAGES: tuple[str, ...] = (
    "uploaded",
    "queued",
    "downloading",
    "parsing",
    "chunking",
    "embedding",
    "saving",
    "indexed",
)

QUEUE_STALL_SECONDS = 120
PROCESSING_STALL_SECONDS = 600

# A blanket 10-minute threshold is wrong for ``parsing``: a scanned or image-heavy PDF legitimately
# takes much longer, and the worker only writes a progress row between stages (plus a heartbeat).
# Fast stages stay strict so a really dead worker is still reported quickly.
STAGE_STALL_SECONDS: dict[str, int] = {
    "downloading": 300,
    "parsing": 3600,
    "chunking": 300,
    "embedding": 900,
    "saving": 300,
}


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def advance(progress: object, stage: str, **extra: Any) -> dict[str, Any]:
    """Returns a new progress dict moved to ``stage`` (records duration of the previous one)."""
    p: dict[str, Any] = dict(progress) if isinstance(progress, dict) else {}
    now = datetime.now(UTC)
    steps = list(p.get("steps") or [])
    prev, prev_started = p.get("stage"), p.get("stage_started_at")
    if prev and prev != stage and prev_started:
        try:
            sec = (now - datetime.fromisoformat(prev_started)).total_seconds()
            steps.append({"stage": prev, "sec": round(sec, 1)})
        except ValueError:
            pass
    p.update(stage=stage, stage_started_at=now.isoformat(), steps=steps, **extra)
    p.setdefault("started_at", now.isoformat())
    p.pop("error", None)
    return p


_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (
        ("nosuchkey", "not found", "no such file", "filenotfound", "404"),
        "file_missing",
        "File not found in storage. Please upload it again.",
    ),
    (
        ("encrypt", "password"),
        "encrypted",
        "File is password-protected. Remove the protection and upload it again.",
    ),
    (
        ("eof", "corrupt", "invalid", "malformed", "syntax"),
        "bad_file",
        "File is corrupted or has an unsupported format. Re-save it and upload again.",
    ),
    (
        ("no text", "empty"),
        "no_text",
        "No text found in the file (it may be a scan). Upload a version with a text layer.",
    ),
    (
        ("page too large", "page is too large", "decompression bomb"),
        "page_too_large",
        "This PDF page is too large to index (the parser renders pages as images). "
        "Split the document into smaller pages or export it at a lower resolution.",
    ),
    (
        ("conversion", "convert", "unsupported", "too large", "exceeds"),
        "parse_failed",
        "The parser could not read this file. It may be too large or in an unsupported "
        "layout. Try a smaller file or re-export it to PDF/text first.",
    ),
    (
        ("parse timed out", "parse_timeout"),
        "parse_timeout",
        "Reading the file took too long and was stopped. Try a smaller file, "
        "or export it to PDF with a text layer.",
    ),
    (
        ("memory", "oom", "killed"),
        "out_of_memory",
        "Not enough memory to process the file. Try splitting it into parts.",
    ),
    (
        ("connect", "timeout", "timed out", "unavailable", "503", "502", "refused"),
        "service_unavailable",
        "Service is temporarily unavailable. Click 'Retry' in a couple of minutes.",
    ),
)


_UNKNOWN_TEXT = (
    "Unexpected processing error. Click 'Retry'; "
    "if it keeps failing, send the 'Details' to support."
)
_EMBEDDER_TEXT = "Embedding service is unavailable. Click 'Retry' in a couple of minutes."


def humanize_error(exc: BaseException, stage: str | None) -> dict[str, Any]:
    detail = f"{type(exc).__name__}: {exc}"[:2000]
    low = detail.lower()
    code, text = "unknown", _UNKNOWN_TEXT
    for needles, rule_code, rule_text in _RULES:
        if any(re.search(rf"\b{re.escape(n)}", low) for n in needles):
            code, text = rule_code, rule_text
            break
    if stage == "embedding" and code in ("service_unavailable", "unknown"):
        code, text = (
            "embedder_down",
            "Embedding service is unavailable. Click 'Retry' in a couple of minutes.",
        )
    return {"stage": stage, "code": code, "text": text, "detail": detail}


def with_stall(progress: object, status: str, updated_at: datetime | None) -> dict[str, Any] | None:
    """Adds a ``stall`` hint for documents stuck in the queue or mid-processing."""
    p: dict[str, Any] = dict(progress) if isinstance(progress, dict) else {}
    if status not in ("pending", "processing"):
        return p or None
    ref = p.get("stage_started_at")
    try:
        since = datetime.fromisoformat(ref) if ref else updated_at
    except ValueError:
        since = updated_at
    if since is None:
        return p or None
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    age = (datetime.now(UTC) - since).total_seconds()
    if status == "pending" and age > QUEUE_STALL_SECONDS:
        p["stall"] = "The worker has not picked up the file - it may be stopped. Click 'Retry'."
    elif status == "processing":
        stage = p.get("stage")
        limit = STAGE_STALL_SECONDS.get(str(stage), PROCESSING_STALL_SECONDS)
        if age > limit:
            p["stall"] = (
                f"Still working on this file ({int(age // 60)} min with no updates). "
                "Large or scanned documents can take a while - you can wait, "
                "or click 'Retry' to start over."
            )
    return p or None
