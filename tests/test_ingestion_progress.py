from __future__ import annotations

from datetime import UTC, datetime, timedelta

from rag_core.ingestion.progress import advance, humanize_error, with_stall


def test_advance_records_previous_step_duration() -> None:
    p = advance(None, "downloading")
    p = advance(p, "parsing", size_bytes=10)
    assert p["stage"] == "parsing"
    assert p["size_bytes"] == 10
    assert [s["stage"] for s in p["steps"]] == ["downloading"]


def test_advance_clears_previous_error() -> None:
    p = advance({"stage": "embedding", "error": {"code": "x"}}, "queued")
    assert "error" not in p


def test_humanize_error_maps_known_failures() -> None:
    assert humanize_error(FileNotFoundError("missing.txt"), "downloading")["code"] == "file_missing"
    err = humanize_error(ConnectionError("connection refused"), "embedding")
    assert err["code"] == "embedder_down"
    assert err["stage"] == "embedding"
    assert "ConnectionError" in err["detail"]
    assert humanize_error(RuntimeError("boom"), "parsing")["code"] == "unknown"


def test_with_stall_flags_stuck_documents() -> None:
    old = datetime.now(UTC) - timedelta(minutes=5)
    pending = with_stall({"stage": "queued", "stage_started_at": old.isoformat()}, "pending", None)
    assert pending is not None and "stall" in pending
    fresh = with_stall(advance(None, "parsing"), "processing", None)
    assert fresh is not None and "stall" not in fresh
    assert with_stall(None, "indexed", old) is None
