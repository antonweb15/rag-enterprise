"""Langfuse Trace Sink implementation (`core/eval_and_ops.md` §2, `IMPLEMENTATION_PLAN.md` Stage H).

Provides:
- `LangfuseTraceSink`: Concrete implementation of `BaseTraceSink` sending trace spans,
  tokens, latencies, metadata and user feedback scores to a self-hosted or cloud Langfuse instance.
- Fire-and-forget delivery: Ingestion errors / Langfuse outages never block or fail RAG responses.
- Automatic PII masking & stripping of raw document/chunk texts.
- Per-environment sampling and retention metadata.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from rag_core.contracts.enums import DeploymentMode
from rag_core.contracts.interfaces import BaseTraceSink
from rag_core.contracts.models import TraceContext
from rag_core.contracts.settings import Settings
from rag_core.tracing.masking import mask_pii

logger = logging.getLogger(__name__)

# Transport signature for testing/mocking:
# (url, headers, json_bytes, timeout) -> (status_code, response_bytes)
HttpTransportFn = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]


def _default_http_post(
    url: str,
    headers: dict[str, str],
    payload: bytes,
    timeout: float = 3.0,
) -> tuple[int, bytes]:
    """Synchronous HTTP POST executed in thread pool."""
    req = urllib.request.Request(
        url=url,
        data=payload,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def _span_id() -> str:
    """16-char hex OTEL span id (8 random bytes)."""
    return uuid4().hex[:16]


def _trace_id_hex(trace_id: str) -> str:
    """Converts the sink's UUID trace id to the 32-char hex OTEL trace id."""
    return UUID(trace_id).hex


def _str_attr(key: str, value: str) -> dict[str, Any]:
    """Builds a string-valued OTEL AnyValue attribute."""
    return {"key": key, "value": {"stringValue": value}}


def _json_str(value: Any) -> str:
    """Serializes a value to a compact JSON string for an OTEL attribute."""
    return json.dumps(value, ensure_ascii=False, default=str)


class LangfuseTraceSink(BaseTraceSink):
    """Production Langfuse trace sink adhering to the Stage-H observability contract."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        host: str | None = None,
        public_key: str | None = None,
        secret_key: str | None = None,
        project_id: str | None = None,
        sample_rate: float | None = None,
        retention_days: int | None = None,
        mask_fields: Sequence[str] | None = None,
        deployment_mode: DeploymentMode | None = None,
        http_transport: HttpTransportFn | None = None,
        buffer_size_limit: int = 5000,
        request_timeout: float = 3.0,
        auto_flush: bool = True,
    ) -> None:
        cfg = settings or Settings()
        raw_host = host or cfg.langfuse_host or "https://cloud.langfuse.com"
        self.host = raw_host.rstrip("/")
        self.public_key = public_key if public_key is not None else cfg.langfuse_public_key
        self.secret_key = secret_key if secret_key is not None else cfg.langfuse_secret_key
        self.project_id = project_id if project_id is not None else cfg.langfuse_project_id
        self.sample_rate = sample_rate if sample_rate is not None else cfg.trace_sample_rate
        self.retention_days = (
            retention_days if retention_days is not None else cfg.trace_retention_days
        )
        self.mask_fields = (
            list(mask_fields) if mask_fields is not None else list(cfg.trace_mask_fields)
        )
        self.deployment_mode = (
            deployment_mode if deployment_mode is not None else cfg.deployment_mode
        )
        self._http_transport = http_transport or _default_http_post
        self._buffer_size_limit = buffer_size_limit
        self._request_timeout = request_timeout
        self._auto_flush = auto_flush

        # Unsampled trace ids are only meaningful for the in-flight request (a trace lives
        # milliseconds); the set is bounded so sampling never leaks memory over time.
        self._unsampled_trace_cap = 10_000
        self._unsampled_traces: set[str] = set()
        # OTEL spans (trace root + observations) flushed to POST /api/public/otel/v1/traces.
        self._spans_buffer: list[dict[str, Any]] = []
        # Legacy score-create events, still accepted by POST /api/public/ingestion.
        self._events_buffer: list[dict[str, Any]] = []
        # trace_id -> root span id, so child observations can reference their parent.
        self._trace_roots: dict[str, str] = {}
        self._lock = asyncio.Lock()

    @property
    def is_configured(self) -> bool:
        """Returns True when both Langfuse public and secret keys are present."""
        return bool(self.public_key and self.secret_key)

    async def start_trace(self, ctx: TraceContext, name: str, input: dict[str, Any]) -> str:
        """Starts a trace as an OTEL root span carrying the TraceContext attributes."""
        trace_id = str(uuid4())

        if not self.is_configured:
            return trace_id

        # Evaluate sampling rate
        if self.sample_rate < 1.0 and random.random() >= self.sample_rate:
            if len(self._unsampled_traces) >= self._unsampled_trace_cap:
                self._unsampled_traces.clear()
            self._unsampled_traces.add(trace_id)
            return trace_id

        env_val = (
            ctx.environment.value if hasattr(ctx.environment, "value") else str(ctx.environment)
        )
        chan_val = ctx.channel.value if hasattr(ctx.channel, "value") else str(ctx.channel)
        level_val = (
            int(ctx.access_level.value)
            if hasattr(ctx.access_level, "value")
            else int(ctx.access_level)
        )

        metadata: dict[str, Any] = {
            "tenant_id": str(ctx.tenant_id),
            "environment": env_val,
            "channel": chan_val,
            "access_level": level_val,
            "trace_retention_days": self.retention_days,
        }
        if ctx.deployment_id:
            metadata["deployment_id"] = str(ctx.deployment_id)
        if ctx.license_id:
            metadata["license_id"] = str(ctx.license_id)
        if self.project_id:
            metadata["project_id"] = self.project_id

        root_span_id = _span_id()
        self._trace_roots[trace_id] = root_span_id
        span = {
            "trace_id": trace_id,
            "span_id": root_span_id,
            "parent_span_id": None,
            "name": name,
            "obs_type": "trace",
            "start_ns": time.time_ns(),
            "end_ns": None,
            "input": mask_pii(input, self.mask_fields, strip_raw_chunk_text=True),
            "output": None,
            "metadata": None,
            "trace_name": name,
            "user_id": str(ctx.user_id) if ctx.user_id else None,
            "session_id": str(ctx.session_id) if ctx.session_id else None,
            "environment": env_val,
            "tags": [chan_val, env_val],
            "trace_metadata": metadata,
            "model": None,
            "usage": None,
        }
        await self._enqueue_span(span)
        return trace_id

    async def log_span(
        self,
        trace_id: str,
        name: str,
        *,
        latency_ms: float,
        input: dict[str, Any],
        output: dict[str, Any],
        metadata: dict[str, Any],
    ) -> None:
        """Logs a child observation as an OTEL span referencing its parent trace."""
        if not self.is_configured or trace_id in self._unsampled_traces:
            return

        end_ns = time.time_ns()
        start_ns = end_ns - int(latency_ms * 1_000_000)

        sanitized_input = mask_pii(input, self.mask_fields, strip_raw_chunk_text=True)
        sanitized_output = mask_pii(output, self.mask_fields, strip_raw_chunk_text=True)
        sanitized_metadata = mask_pii(metadata, self.mask_fields, strip_raw_chunk_text=True)

        obs_type = "generation" if name == "llm_call" else "span"
        model: Any | None = None
        usage: dict[str, Any] | None = None
        if obs_type == "generation":
            model = (
                sanitized_output.get("model_id")
                or sanitized_metadata.get("model_id")
                or "default_model"
            )
            prompt_tokens = sanitized_output.get("prompt_tokens")
            completion_tokens = sanitized_output.get("completion_tokens")
            if prompt_tokens is not None or completion_tokens is not None:
                usage = {
                    "input": prompt_tokens or 0,
                    "output": completion_tokens or 0,
                    "total": (prompt_tokens or 0) + (completion_tokens or 0),
                    "unit": "TOKENS",
                }

        span = {
            "trace_id": trace_id,
            "span_id": _span_id(),
            "parent_span_id": self._trace_roots.get(trace_id),
            "name": name,
            "obs_type": obs_type,
            "start_ns": start_ns,
            "end_ns": end_ns,
            "input": sanitized_input,
            "output": sanitized_output,
            "metadata": sanitized_metadata,
            "trace_name": None,
            "user_id": None,
            "session_id": None,
            "environment": None,
            "tags": None,
            "trace_metadata": None,
            "model": model,
            "usage": usage,
        }
        await self._enqueue_span(span)

    async def log_score(
        self,
        trace_id: str,
        name: str,
        value: float,
        comment: str | None = None,
    ) -> None:
        """Logs user feedback 👍/👎 (+1.0 / -1.0) or LLM evaluation score."""
        if not self.is_configured or trace_id in self._unsampled_traces:
            return

        score_body: dict[str, Any] = {
            "id": str(uuid4()),
            "traceId": trace_id,
            "name": name,
            "value": float(value),
            "timestamp": datetime.now(UTC).isoformat(),
        }
        if comment:
            score_body["comment"] = mask_pii(comment, self.mask_fields)

        event = {
            "id": str(uuid4()),
            "type": "score-create",
            "timestamp": datetime.now(UTC).isoformat(),
            "body": score_body,
        }

        await self._enqueue_event(event)

    async def flush(self) -> None:
        """Flushes buffered spans (OTEL) and scores (legacy) to Langfuse; never raises."""
        if not self.is_configured:
            async with self._lock:
                self._spans_buffer.clear()
                self._events_buffer.clear()
            return

        async with self._lock:
            spans_to_send = list(self._spans_buffer)
            scores_to_send = list(self._events_buffer)
            self._spans_buffer.clear()
            self._events_buffer.clear()

        if spans_to_send:
            await self._send_spans_safe(spans_to_send)
        if scores_to_send:
            await self._send_scores_safe(scores_to_send)

    async def _enqueue_span(self, span: dict[str, Any]) -> None:
        """Appends an OTEL span and schedules an asynchronous background flush if enabled."""
        async with self._lock:
            if len(self._spans_buffer) >= self._buffer_size_limit:
                self._spans_buffer.pop(0)
            self._spans_buffer.append(span)

        if self._auto_flush:
            with contextlib.suppress(RuntimeError):
                asyncio.create_task(self.flush())

    async def _enqueue_event(self, event: dict[str, Any]) -> None:
        """Appends a score event and schedules an asynchronous background flush if enabled."""
        async with self._lock:
            if len(self._events_buffer) >= self._buffer_size_limit:
                self._events_buffer.pop(0)
            self._events_buffer.append(event)

        if self._auto_flush:
            with contextlib.suppress(RuntimeError):
                asyncio.create_task(self.flush())

    def _build_otel_payload(self, spans: list[dict[str, Any]]) -> dict[str, Any]:
        """Converts internal span dicts into an OTLP/JSON ``ExportTraceServiceRequest``."""
        max_child_end: dict[str, int] = {}
        for s in spans:
            if s["obs_type"] != "trace" and s["end_ns"] is not None:
                tid = s["trace_id"]
                max_child_end[tid] = max(max_child_end.get(tid, 0), int(s["end_ns"]))

        otel_spans: list[dict[str, Any]] = []
        for s in spans:
            start_ns = int(s["start_ns"])
            end_ns = (
                int(s["end_ns"])
                if s["end_ns"] is not None
                else max(max_child_end.get(s["trace_id"], start_ns), start_ns)
            )
            otel_span: dict[str, Any] = {
                "traceId": _trace_id_hex(s["trace_id"]),
                "spanId": s["span_id"],
                "name": s["name"],
                "kind": 1,
                "startTimeUnixNano": str(start_ns),
                "endTimeUnixNano": str(end_ns),
                "attributes": self._span_attributes(s),
            }
            if s["parent_span_id"]:
                otel_span["parentSpanId"] = s["parent_span_id"]
            otel_spans.append(otel_span)

        return {
            "resourceSpans": [
                {
                    "resource": {"attributes": [_str_attr("service.name", "rag-enterprise")]},
                    "scopeSpans": [{"scope": {"name": "rag-enterprise"}, "spans": otel_spans}],
                }
            ]
        }

    def _span_attributes(self, s: dict[str, Any]) -> list[dict[str, Any]]:
        """Builds the Langfuse attribute list for a trace root or observation span."""
        if s["obs_type"] == "trace":
            attrs: list[dict[str, Any]] = []
            attrs.append(_str_attr("langfuse.trace.name", str(s["trace_name"])))
            if s["input"]:
                attrs.append(_str_attr("langfuse.trace.input", _json_str(s["input"])))
            if s["user_id"]:
                attrs.append(_str_attr("langfuse.user.id", str(s["user_id"])))
            if s["session_id"]:
                attrs.append(_str_attr("langfuse.session.id", str(s["session_id"])))
            if s["environment"]:
                attrs.append(_str_attr("langfuse.environment", str(s["environment"])))
            if s["tags"]:
                attrs.append(
                    {
                        "key": "langfuse.trace.tags",
                        "value": {
                            "arrayValue": {"values": [{"stringValue": str(t)} for t in s["tags"]]}
                        },
                    }
                )
            for k, v in (s["trace_metadata"] or {}).items():
                attrs.append(_str_attr(f"langfuse.trace.metadata.{k}", _json_str(v)))
            return attrs

        attrs = [_str_attr("langfuse.observation.type", str(s["obs_type"]))]
        if s["input"]:
            attrs.append(_str_attr("langfuse.observation.input", _json_str(s["input"])))
        if s["output"]:
            attrs.append(_str_attr("langfuse.observation.output", _json_str(s["output"])))
        for k, v in (s["metadata"] or {}).items():
            attrs.append(_str_attr(f"langfuse.observation.metadata.{k}", _json_str(v)))
        if s["obs_type"] == "generation":
            if s["model"]:
                attrs.append(_str_attr("langfuse.observation.model.name", str(s["model"])))
            if s["usage"]:
                attrs.append(_str_attr("langfuse.observation.usage_details", _json_str(s["usage"])))
        return attrs

    async def _send_spans_safe(self, spans: list[dict[str, Any]]) -> None:
        """POSTs OTLP/JSON traces to the Langfuse OTEL ingestion endpoint (never raises)."""
        url = f"{self.host}/api/public/otel/v1/traces"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.secret_key}",
            "x-langfuse-ingestion-version": "4",
        }
        if self.project_id:
            headers["langfuse-project-id"] = self.project_id

        try:
            payload_bytes = json.dumps(self._build_otel_payload(spans), default=str).encode("utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to serialize Langfuse OTEL payload: %s", exc)
            return

        await self._post_safe(url, headers, payload_bytes, "Langfuse trace ingestion failed")

    async def _send_scores_safe(self, scores: list[dict[str, Any]]) -> None:
        """POSTs score-create events to the legacy ingestion endpoint (still accepts scores)."""
        url = f"{self.host}/api/public/ingestion"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "X-Langfuse-Sdk-Name": "python-enterprise-rag",
            "X-Langfuse-Sdk-Version": "0.1.0",
        }
        if self.public_key and self.secret_key:
            auth_str = f"{self.public_key}:{self.secret_key}"
            b64_auth = base64.b64encode(auth_str.encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {b64_auth}"

        try:
            payload_bytes = json.dumps({"batch": scores}, default=str).encode("utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to serialize Langfuse score payload: %s", exc)
            return

        await self._post_safe(url, headers, payload_bytes, "Langfuse score ingestion failed")

    async def _post_safe(
        self,
        url: str,
        headers: dict[str, str],
        payload_bytes: bytes,
        failure_msg: str,
    ) -> None:
        """Fire-and-forget HTTP POST: Langfuse failures never propagate to the caller."""
        try:
            await asyncio.to_thread(
                self._http_transport,
                url,
                headers,
                payload_bytes,
                self._request_timeout,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s (fire-and-forget suppressed): %s", failure_msg, exc)
