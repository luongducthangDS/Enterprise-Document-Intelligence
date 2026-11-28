"""OpenTelemetry tracing theo GenAI semantic convention — MẶC ĐỊNH TẮT.

Bật bằng `OTEL_ENABLED=true`. Thiếu package, thiếu SDK hoặc exporter lỗi thì
tracing tự tắt và span chỉ là no-op: quan sát không bao giờ được làm hỏng
request. Span no-op vẫn trả về object có cùng API (`set`, `usage`, `error`,
`trace_id`) để caller không phải rẽ nhánh.

Cây span khớp với cấu trúc thật của một lượt hỏi:

    invoke_agent                     (service.answer / astream_answer, 1 span/request)
      node.condense_and_route        (mỗi node LangGraph 1 span con)
      node.knowledge_lookup
      node.retrieve
      ...
        chat <model>                 (mỗi lệnh gọi gateway 1 span, có token usage)

LangGraph chạy node trong task con nên span của node tự nằm dưới span request
nhờ context propagation của contextvars — không cần truyền tay trace context.

Thuộc tính đặt theo tên chuẩn (`gen_ai.*`) để Langfuse/Phoenix/Tempo đọc được
mà không cần mapping riêng; phần đặc thù dự án để dưới tiền tố `p153.`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

try:
    from opentelemetry import trace

    _AVAILABLE = True
except Exception:  # pragma: no cover - package không bắt buộc
    trace = None  # type: ignore[assignment]
    _AVAILABLE = False

_TRACER: Any = None
_CONFIGURED = False


def _tracer() -> Any:
    """Khởi tạo provider đúng một lần. Trả về None nghĩa là mọi span là no-op."""
    global _TRACER, _CONFIGURED
    if _CONFIGURED:
        return _TRACER
    _CONFIGURED = True
    from src.config import get_settings

    settings = get_settings()
    if not settings.otel_enabled or not _AVAILABLE:
        return None
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

        provider = TracerProvider(resource=Resource.create({"service.name": settings.otel_service_name}))
        endpoint = (settings.otel_otlp_endpoint or "").strip()
        if endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        if settings.otel_console or not endpoint:
            # Không có endpoint LÀ collector: in ra stdout để dev thấy span ngay.
            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
        trace.set_tracer_provider(provider)
        _TRACER = trace.get_tracer("p153.agent")
    except Exception as e:  # noqa: BLE001 - thiếu exporter/sai endpoint không được chặn app
        logger.warning("OTel init failed, tracing disabled: %r", e)
        _TRACER = None
    return _TRACER


class Span:
    """Bọc span OTel (hoặc None) để caller không cần kiểm None."""

    __slots__ = ("_span",)

    def __init__(self, span: Any = None) -> None:
        self._span = span

    def set(self, **attrs: Any) -> Span:
        if self._span is not None:
            for key, value in attrs.items():
                if value is not None:
                    self._span.set_attribute(key, value)
        return self

    def usage(self, usage: dict | None) -> Span:
        usage = usage or {}
        return self.set(
            **{
                "gen_ai.usage.input_tokens": usage.get("prompt_tokens"),
                "gen_ai.usage.output_tokens": usage.get("completion_tokens"),
            }
        )

    def error(self, exc: BaseException) -> Span:
        if self._span is not None:
            self._span.record_exception(exc)
            self._span.set_status(trace.Status(trace.StatusCode.ERROR, str(exc)[:200]))
        return self

    @property
    def trace_id(self) -> str | None:
        if self._span is None:
            return None
        ctx = self._span.get_span_context()
        return format(ctx.trace_id, "032x") if ctx and ctx.trace_id else None


@contextmanager
def _start(name: str, attributes: dict | None = None) -> Iterator[Span]:
    tracer = _tracer()
    if tracer is None:
        yield Span()
        return
    with tracer.start_as_current_span(name) as otel_span:
        span = Span(otel_span)
        if attributes:
            span.set(**attributes)
        yield span


def agent_span(query: str, mode: str, request_id: str | None = None) -> Any:
    """Span gốc của một lượt hỏi. Không đặt nội dung câu hỏi, chỉ độ dài."""
    return _start(
        "invoke_agent",
        {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "p153-document-agent",
            "p153.mode": mode,
            "p153.request_id": request_id,
            "p153.query_chars": len(query or ""),
        },
    )


def node_span(name: str) -> Any:
    return _start(f"node.{name}", {"p153.node": name})


def llm_span(kind: str, model: str, **fields: Any) -> Any:
    """Span một lệnh gọi gateway (chat/embedding/rerank)."""
    attributes = {
        "gen_ai.operation.name": kind,
        "gen_ai.request.model": model,
        **{f"p153.{k}": v for k, v in fields.items() if v is not None},
    }
    prefix = {"chat": "chat", "embedding": "embeddings", "rerank": "rerank"}.get(kind, kind)
    return _start(f"{prefix} {model}", attributes)


def current_trace_id() -> str | None:
    if not _AVAILABLE:
        return None
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx and ctx.trace_id else None
