"""Tổng hợp số liệu vận hành từ run log JSONL (`src/observability/run_log.py`).

Mục đích: trả lời bằng MỘT bảng những câu hỏi vận hành luôn bị hỏi — p50/p95
latency, cost/query, tỷ lệ ABSTAIN/ERROR, tool nào được gọi nhiều, model nào
đang gánh traffic, retry/backoff có thường xuyên không. Logic nằm ở đây (không
nằm trong script) để test được mà không cần file hay CLI.

Không đọc nội dung câu hỏi/câu trả lời: run_log mặc định cũng không ghi chúng,
và snapshot chỉ làm việc trên các trường số học/metadata.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from statistics import mean
from typing import Any


def percentile(values: list[float], p: float) -> float | None:
    """Percentile theo nearest-rank — đủ cho log vận hành, không cần nội suy.

    Nearest-rank chosen deliberately: với n nhỏ (vài chục request/ngày) nội suy
    tuyến tính tạo ra con số p95 "mượt" mà không ứng với request nào có thật,
    khó đối chiếu khi mở đúng trace đó ra xem.
    """
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return float(ordered[min(rank, len(ordered)) - 1])


def load_records(paths: Iterable[str | Path]) -> tuple[list[dict[str, Any]], list[str]]:
    """Đọc nhiều file JSONL. Dòng hỏng bị bỏ qua và trả về trong `errors`.

    Trả kèm danh sách lỗi thay vì raise: một file log đang được ghi dở có thể
    có dòng cuối bị cắt, không nên làm hỏng toàn bộ snapshot.
    """
    records: list[dict[str, Any]] = []
    errors: list[str] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.exists():
            errors.append(f"{path}: not found")
            continue
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as e:
                    errors.append(f"{path}:{lineno}: {e.msg}")
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
                else:
                    errors.append(f"{path}:{lineno}: not an object")
    return records, errors


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Tính snapshot từ danh sách record đã parse (xem `run_log.build_record`)."""
    latencies = [v for r in records if (v := _num(r.get("latency_ms"))) is not None]
    statuses = Counter(str(r.get("status") or "UNKNOWN") for r in records)
    intents = Counter(str(r.get("intent") or "UNKNOWN") for r in records)
    modes = Counter(str(r.get("mode") or "UNKNOWN") for r in records)
    run_kinds = Counter(str(r.get("run_kind") or "live") for r in records)
    abstain_reasons = Counter(
        str(r.get("reason_code") or r.get("escalate_reason") or "UNKNOWN")
        for r in records
        if (r.get("status") or "") == "ABSTAIN"
    )

    costs: list[float] = []
    prompt_tokens = completion_tokens = retries = chat_calls = unpriced = 0
    models: Counter[str] = Counter()
    prompt_versions: Counter[str] = Counter()
    tool_calls: Counter[str] = Counter()
    tool_errors = 0

    for record in records:
        llm = record.get("llm") or {}
        cost = _num(llm.get("cost_usd"))
        if cost is not None:
            costs.append(cost)
        prompt_tokens += int(llm.get("prompt_tokens") or 0)
        completion_tokens += int(llm.get("completion_tokens") or 0)
        retries += int(llm.get("retries") or 0)
        chat_calls += int(llm.get("chat_calls") or 0)
        unpriced += int(llm.get("unpriced_tokens") or 0)
        for model, usage in (llm.get("by_model") or {}).items():
            models[model] += int((usage or {}).get("calls") or 0)
        for prompt_hash in llm.get("prompt_versions") or []:
            prompt_versions[str(prompt_hash)] += 1

        for step in record.get("trajectory") or []:
            tool = str((step or {}).get("tool") or "UNKNOWN")
            tool_calls[tool] += 1
            if (step or {}).get("error"):
                tool_errors += 1

    stamps = sorted(str(r.get("ts") or "") for r in records if r.get("ts"))
    n = len(records)
    return {
        "runs": n,
        "window": {"from": stamps[0] if stamps else None, "to": stamps[-1] if stamps else None},
        "status": dict(statuses),
        "intent": dict(intents),
        "mode": dict(modes),
        "run_kind": dict(run_kinds),
        "abstain_reasons": dict(abstain_reasons),
        "latency_ms": {
            "p50": percentile(latencies, 50),
            "p95": percentile(latencies, 95),
            "mean": round(mean(latencies), 1) if latencies else None,
        },
        "latency_ms_by_status": {
            status: {
                "p50": percentile(group, 50),
                "p95": percentile(group, 95),
            }
            for status in sorted(statuses)
            if (group := [
                v for r in records
                if str(r.get("status") or "UNKNOWN") == status
                and (v := _num(r.get("latency_ms"))) is not None
            ])
        },
        "cost": {
            "total_usd": round(sum(costs), 6),
            "avg_usd": round(sum(costs) / n, 6) if n and costs else None,
            "unpriced_tokens": unpriced,
        },
        "tokens": {
            "prompt": prompt_tokens,
            "completion": completion_tokens,
            "prompt_per_run": round(prompt_tokens / n, 1) if n else None,
        },
        "calls": {
            "chat_total": chat_calls,
            "chat_per_run": round(chat_calls / n, 2) if n else None,
            "retries": retries,
            "retries_per_run": round(retries / n, 3) if n else None,
        },
        "models": dict(models),
        "prompt_versions": dict(prompt_versions),
        "tools": {"calls": dict(tool_calls), "errors": tool_errors},
    }


def format_snapshot(snapshot: dict[str, Any]) -> str:
    """Render dạng text để dán vào chat/PR/README."""
    def dist(counter: dict[str, Any]) -> str:
        return ", ".join(f"{k}={v}" for k, v in sorted(counter.items(), key=lambda kv: -kv[1]))

    lat = snapshot["latency_ms"]
    lines = [
        "=== RUN LOG SNAPSHOT ===",
        f"runs: {snapshot['runs']} | window: {snapshot['window']['from']} -> {snapshot['window']['to']}",
        f"status: {dist(snapshot['status'])}",
        f"intent: {dist(snapshot['intent'])}",
        f"mode: {dist(snapshot['mode'])} | run_kind: {dist(snapshot['run_kind'])}",
        f"latency_ms: p50={lat['p50']} p95={lat['p95']} mean={lat['mean']}",
    ]
    for status, values in snapshot["latency_ms_by_status"].items():
        lines.append(f"  latency[{status}]: p50={values['p50']} p95={values['p95']}")
    cost = snapshot["cost"]
    lines += [
        f"cost_usd: total={cost['total_usd']} avg={cost['avg_usd']} unpriced_tokens={cost['unpriced_tokens']}",
        f"tokens: prompt={snapshot['tokens']['prompt']} completion={snapshot['tokens']['completion']} "
        f"prompt/run={snapshot['tokens']['prompt_per_run']}",
        f"calls: chat={snapshot['calls']['chat_total']} ({snapshot['calls']['chat_per_run']}/run) "
        f"retries={snapshot['calls']['retries']}",
        f"models: {dist(snapshot['models'])}",
        f"prompt_versions: {dist(snapshot['prompt_versions'])}",
        f"tools: {dist(snapshot['tools']['calls'])} | errors={snapshot['tools']['errors']}",
    ]
    if snapshot["abstain_reasons"]:
        lines.append(f"abstain_reasons: {dist(snapshot['abstain_reasons'])}")
    return "\n".join(lines)
