import asyncio
import json
import logging
import threading
from collections.abc import Callable
from typing import Any

import requests

from src.config import get_settings
from src.services.fpt_client import chat_completion
from src.services.resilience import CircuitBreaker

logger = logging.getLogger(__name__)


def thinking_arg(enabled: bool) -> bool | None:
    """Đổi cờ config (bool) sang tham số `enable_thinking` của gateway.

    `enabled=True` -> None, tức KHÔNG gửi field nào cả: payload giữ nguyên
    đúng như trước khi có tính năng này, nên nhánh "bật thinking" không phải là
    một hành vi mới cần đo lại. Chỉ khi tắt mới gửi field xuống gateway.
    """
    return None if enabled else False


def structured_format(name: str, schema: dict) -> dict | None:
    """`response_format` cho gateway — theo khả năng đã biết của từng provider.

    - OpenAI/Gemini: JSON Schema đầy đủ (`strict`) để model bị ràng buộc kiểu và
      enum, không chỉ "phải là JSON".
    - FPT Marketplace (đường GLM/DeepSeek): `json_object` — chỉ ràng buộc cú
      pháp, không ràng buộc schema. Gateway không nhận field này thì
      `_post_chat_completion` tự bỏ và gọi lại.

    `None` khi STRUCTURED_OUTPUTS=false: mọi call site quay về parse prompt như cũ.
    """
    settings = get_settings()
    if not settings.structured_outputs:
        return None
    if settings.llm_provider in ("gemini", "openai"):
        return {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}}
    return {"type": "json_object"}


def _gemini_chat_model(model: str | None) -> str:
    """Đổi tên model cấu hình cho FPT/OpenAI sang model Gemini cùng vai trò."""
    settings = get_settings()
    if model and model.lower().startswith("gemini"):
        return model
    if model and model == settings.judge_model:
        return settings.gemini_judge_model
    fast = {settings.router_model, settings.hallucination_model, settings.clarify_model, "gpt-4o-mini"}
    if model and model in fast:
        return settings.gemini_fast_model
    return settings.gemini_model


def resolve_llm_endpoint(
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> tuple[str, str, str]:
    """Phân giải (model, base_url, api_key) dựa trên cấu hình USE_GLM và Provider."""
    settings = get_settings()

    # Nếu caller đã chỉ định rõ cả base_url và api_key và model thì dùng nguyên
    if base_url and api_key and model:
        return model, base_url, api_key

    if settings.llm_provider == "gemini":
        return _gemini_chat_model(model), base_url or settings.gemini_base_url, api_key or settings.gemini_api_key

    # 1. Nhánh USE_GLM = ON (True) -> Dùng GLM-5.2 qua FPT Cloud
    if settings.use_glm:
        target_model = model or (
            settings.llm_model
            if (settings.llm_model and not settings.llm_model.lower().startswith("gpt-"))
            else "GLM-5.2"
        )
        if target_model.lower().startswith("gpt-4o-mini"):
            target_model = (
                settings.router_model
                if (settings.router_model and not settings.router_model.lower().startswith("gpt-"))
                else "DeepSeek-V4-Flash"
            )
        elif target_model.lower().startswith("gpt-4o"):
            target_model = "GLM-5.2"

        resolved_base_url = base_url or settings.fpt_base_url
        resolved_api_key = api_key or settings.fpt_api_key
        return target_model, resolved_base_url, resolved_api_key

    # 2. Nhánh USE_GLM = OFF (False) -> Dùng OpenAI (gpt-4o / gpt-4o-mini)
    target_model = model or "gpt-4o"
    if target_model in ("GLM-5.2", "glm-5.2"):
        target_model = "gpt-4o"
    elif target_model in ("DeepSeek-V4-Flash", "deepseek-v4-flash"):
        target_model = "gpt-4o-mini"

    is_openai = True
    if settings.llm_provider == "fpt":
        is_openai = False

    resolved_base_url = base_url or (settings.openai_base_url if is_openai else settings.fpt_base_url)
    resolved_api_key = api_key or (settings.openai_api_key if is_openai else settings.fpt_api_key)

    return target_model, resolved_base_url, resolved_api_key


def resolve_embedding_endpoint(
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> tuple[str, str, str]:
    """Phân giải (model, base_url, api_key) cho Embedding dựa trên USE_GLM."""
    settings = get_settings()
    if base_url and api_key and model:
        return model, base_url, api_key

    if settings.llm_provider == "gemini":
        return model or settings.gemini_embedding_model, base_url or settings.gemini_base_url, api_key or settings.gemini_api_key

    if settings.use_glm:
        target_model = model or settings.embedding_model
        resolved_base_url = base_url or settings.fpt_base_url
        resolved_api_key = api_key or settings.fpt_api_key
    else:
        target_model = model or settings.openai_embedding_model or "text-embedding-3-small"
        resolved_base_url = base_url or settings.openai_base_url
        resolved_api_key = api_key or settings.openai_api_key

    return target_model, resolved_base_url, resolved_api_key


def resolve_vlm_endpoint(
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> tuple[str, str, str]:
    """Phân giải (model, base_url, api_key) cho VLM (Vision / PDF) dựa trên USE_GLM."""
    settings = get_settings()
    if base_url and api_key and model:
        return model, base_url, api_key

    if settings.llm_provider == "gemini":
        return model or settings.gemini_model, base_url or settings.gemini_base_url, api_key or settings.gemini_api_key

    if settings.use_glm:
        target_model = model or "Qwen2.5-VL-7B-Instruct"
        resolved_base_url = base_url or settings.fpt_base_url
        resolved_api_key = api_key or settings.fpt_api_key
    else:
        target_model = model or settings.openai_vlm_model or "gpt-4o"
        resolved_base_url = base_url or settings.openai_base_url
        resolved_api_key = api_key or settings.openai_api_key

    return target_model, resolved_base_url, resolved_api_key


def resolve_reranker_endpoint(
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> tuple[str, str, str]:
    """Phân giải (model, base_url, api_key) cho Reranker dựa trên USE_GLM."""
    settings = get_settings()
    if base_url and api_key and model:
        return model, base_url, api_key

    if settings.llm_provider == "gemini":
        return settings.gemini_fast_model, base_url or settings.gemini_base_url, api_key or settings.gemini_api_key

    if settings.use_glm:
        target_model = model or settings.reranker_model
        resolved_base_url = base_url or settings.fpt_base_url
        resolved_api_key = api_key or settings.fpt_api_key
    else:
        target_model = model or getattr(settings, "openai_reranker_model", None) or "gpt-4o-mini"
        resolved_base_url = base_url or settings.openai_base_url
        resolved_api_key = api_key or settings.openai_api_key

    return target_model, resolved_base_url, resolved_api_key


async def acall_llm(
    system: str,
    user: str,
    # Determinism mặc định (PR-01/TASK-004): mọi call site mới không khai báo
    # nhiệt độ sẽ chạy ở 0.0. Call site cần sampling phải ghi rõ lý do khi truyền
    # giá trị khác.
    temperature: float = 0.0,
    model: str | None = None,
    enable_thinking: bool | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout: int = 30,
    retries: int = 0,
    response_format: dict | None = None,
) -> str:
    """Gọi LLM (OpenAI hoặc FPT.AI Marketplace) mà không block event loop —
    fpt_client.chat_completion dùng requests đồng bộ nên chạy trong thread pool.

    `model=None` dùng `llm_model` (model của agent). Truyền model khác khi cần
    tách vai — vd eval dùng `judge_model` để không rơi vào circular evaluation.

    `enable_thinking=None` giữ nguyên mặc định của model; `False` tắt
    chain-of-thought (xem fpt_client._post_chat_completion để biết số đo).

    Fallback (LLM_FALLBACK_PROVIDER) chỉ kích hoạt khi caller KHÔNG tự ghim
    endpoint. Truyền base_url/api_key là dấu hiệu "tôi đang đo đúng provider
    này" (A/B model, judge của eval) — tráo sang provider khác ở đó sẽ làm hỏng
    chính phép đo, nên các call đó luôn raise lỗi gốc.
    """
    effective_model, effective_base_url, effective_api_key = resolve_llm_endpoint(
        model=model,
        base_url=base_url,
        api_key=api_key,
    )

    def _call(target_model: str, target_base_url: str, target_key: str, target_timeout: int) -> Any:
        return asyncio.to_thread(
            chat_completion,
            system,
            user,
            model=target_model,
            base_url=target_base_url,
            api_key=target_key,
            temperature=temperature,
            enable_thinking=enable_thinking,
            timeout=target_timeout,
            retries=retries,
            response_format=response_format,
        )

    fallback = None if (base_url or api_key) else resolve_fallback_endpoint(model)
    if fallback is None:
        return await _call(effective_model, effective_base_url, effective_api_key, timeout)

    fallback_model, fallback_base_url, fallback_key = fallback
    breaker = _breaker_for(effective_base_url, effective_model)

    if not breaker.allow():
        logger.info(
            "[llm_fallback] "
            + json.dumps(
                {"skipped_primary": f"{effective_model}@{effective_base_url}", "breaker": breaker.state, "fallback_model": fallback_model},
                ensure_ascii=False,
            )
        )
        return await _call_fallback(
            _call, fallback_model, fallback_base_url, fallback_key, _fallback_timeout(timeout), cause=None
        )

    try:
        answer = await _call(effective_model, effective_base_url, effective_api_key, timeout)
    except Exception as exc:
        if not is_provider_failure(exc):
            breaker.release_probe()
            raise
        breaker.record_failure()
        logger.warning(
            "[llm_fallback] "
            + json.dumps(
                {
                    "primary": f"{effective_model}@{effective_base_url}",
                    "error": _describe(exc),
                    "breaker": breaker.state,
                    "fallback_model": fallback_model,
                },
                ensure_ascii=False,
            )
        )
        return await _call_fallback(
            _call, fallback_model, fallback_base_url, fallback_key, _fallback_timeout(timeout), cause=exc
        )

    breaker.record_success()
    return answer


async def _call_fallback(
    call: Callable[[str, str, str, int], Any],
    model: str,
    base_url: str,
    api_key: str,
    timeout: int,
    cause: BaseException | None,
) -> Any:
    try:
        return await call(model, base_url, api_key, timeout)
    except Exception as exc:
        # Giữ nguyên lỗi gốc trong chuỗi `__cause__` để log không mất dấu
        # provider chính đã hỏng vì lý do gì.
        raise exc from cause


def _fallback_timeout(primary_timeout: int) -> int:
    settings = get_settings()
    configured = settings.llm_fallback_timeout_s
    return configured if configured > 0 else primary_timeout


# Lỗi thuộc về PROVIDER, không thuộc về nội dung request. 400/422 cố tình
# không nằm ở đây: payload sai thì provider nào cũng từ chối.
_FALLBACK_STATUS = {401, 403, 404, 408, 429, 500, 502, 503, 504, 524}


def is_provider_failure(exc: BaseException) -> bool:
    if isinstance(exc, requests.exceptions.HTTPError):
        status = exc.response.status_code if exc.response is not None else None
        return status is None or status >= 500 or status in _FALLBACK_STATUS
    # Timeout, connection reset, DNS: không có response để phân loại.
    return isinstance(exc, requests.exceptions.RequestException)


def _describe(exc: BaseException) -> str:
    if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


_BREAKERS: dict[tuple[str, str], CircuitBreaker] = {}
_BREAKERS_LOCK = threading.Lock()


def _breaker_for(base_url: str, model: str) -> CircuitBreaker:
    key = (base_url, model)
    with _BREAKERS_LOCK:
        breaker = _BREAKERS.get(key)
        if breaker is None:
            settings = get_settings()
            breaker = CircuitBreaker(
                name=f"llm:{model}@{base_url}",
                failure_threshold=settings.llm_breaker_failures,
                cooldown_s=settings.llm_breaker_cooldown_s,
            )
            _BREAKERS[key] = breaker
        return breaker


def reset_breakers() -> None:
    """Xoá breaker trong bộ nhớ (dùng cho test và khi smoke sau khi đổi credential)."""
    with _BREAKERS_LOCK:
        _BREAKERS.clear()


def resolve_fallback_endpoint(model: str | None = None) -> tuple[str, str, str] | None:
    """Endpoint dự phòng cho chat LLM, hoặc None khi chưa cấu hình.

    Model được map theo vai giống endpoint chính: fallback Gemini nhận
    `gemini_fast_model` cho các call site dùng model phân loại, để router không
    đột nhiên chạy bằng model đắt hơn 10x khi provider chính chết.
    """
    settings = get_settings()
    provider = settings.llm_fallback_provider.strip().lower()
    if not provider:
        return None

    if provider == "gemini":
        base_url = settings.llm_fallback_base_url or settings.gemini_base_url
        api_key = settings.llm_fallback_api_key or settings.gemini_api_key
        target = settings.llm_fallback_model or _gemini_chat_model(model)
    elif provider == "fpt":
        base_url = settings.llm_fallback_base_url or settings.fpt_base_url
        api_key = settings.llm_fallback_api_key or settings.fpt_api_key
        target = settings.llm_fallback_model or model or settings.llm_model
    else:
        base_url = settings.llm_fallback_base_url or settings.openai_base_url
        api_key = settings.llm_fallback_api_key or settings.openai_api_key
        target = settings.llm_fallback_model or model or "gpt-4o"

    if not api_key:
        # Cấu hình nửa vời không được biến thành lỗi lúc chạy: không có key thì
        # coi như tắt fallback và để lỗi provider chính nổi lên như cũ.
        logger.warning("[llm_fallback] provider=%s nhưng thiếu API key; fallback tắt", provider)
        return None
    return target, base_url, api_key
