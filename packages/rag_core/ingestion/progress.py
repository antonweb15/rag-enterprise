"""Per-document processing progress stored in ``documents.doc_metadata["progress"]``.

Cheap by design: one short UPDATE per stage, read by the admin list (polled every 3s).
"""

from __future__ import annotations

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
        "Файл не найден в хранилище. Загрузите его заново.",
    ),
    (
        ("encrypt", "password"),
        "encrypted",
        "Файл защищён паролем. Снимите защиту и загрузите снова.",
    ),
    (
        ("eof", "corrupt", "invalid", "malformed", "syntax"),
        "bad_file",
        "Файл повреждён или имеет неподдерживаемый формат. Пересохраните его и загрузите снова.",
    ),
    (
        ("no text", "empty"),
        "no_text",
        "В файле не найден текст (возможно, это скан). Загрузите версию с текстовым слоем.",
    ),
    (
        ("memory", "oom", "killed"),
        "out_of_memory",
        "Не хватило памяти для обработки. Попробуйте разбить файл на части.",
    ),
    (
        ("connect", "timeout", "timed out", "unavailable", "503", "502", "refused"),
        "service_unavailable",
        "Сервис временно недоступен. Нажмите «Повторить» через пару минут.",
    ),
)


_UNKNOWN_TEXT = (
    "Неожиданная ошибка обработки. Нажмите «Повторить»; "
    "если не поможет — передайте «Подробнее» в поддержку."
)
_EMBEDDER_TEXT = "Сервис эмбеддингов недоступен. Нажмите «Повторить» через пару минут."


def humanize_error(exc: BaseException, stage: str | None) -> dict[str, Any]:
    detail = f"{type(exc).__name__}: {exc}"[:2000]
    low = detail.lower()
    code, text = "unknown", _UNKNOWN_TEXT
    for needles, rule_code, rule_text in _RULES:
        if any(n in low for n in needles):
            code, text = rule_code, rule_text
            break
    if stage == "embedding" and code in ("service_unavailable", "unknown"):
        code, text = (
            "embedder_down",
            "Сервис эмбеддингов недоступен. Нажмите «Повторить» через пару минут.",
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
        p["stall"] = "Обработчик не взял файл — возможно, он остановлен. Нажмите «Повторить»."
    elif status == "processing" and age > PROCESSING_STALL_SECONDS:
        p["stall"] = "Обработка прервалась (нет обновлений больше 10 минут). Нажмите «Повторить»."
    return p or None
