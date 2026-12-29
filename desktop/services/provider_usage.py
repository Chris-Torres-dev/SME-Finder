from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any
from uuid import uuid4


GEMINI_PRICING_SNAPSHOT_DATE = "2026-07-14"
GEMINI_PRICING_SOURCE = "https://ai.google.dev/gemini-api/docs/pricing"

# Paid-tier standard text rates in USD per one million tokens. Usage is
# provider-reported; cost remains an estimate because account tier and billing
# adjustments are not exposed by the generate-content response.
GEMINI_STANDARD_PRICING = {
    "gemini-2.5-flash": {"input": Decimal("0.30"), "output": Decimal("2.50"), "cached": Decimal("0.03")},
    "gemini-2.5-flash-lite": {"input": Decimal("0.10"), "output": Decimal("0.40"), "cached": Decimal("0.01")},
    "gemini-2.5-flash-lite-preview-09-2025": {"input": Decimal("0.10"), "output": Decimal("0.40"), "cached": Decimal("0.01")},
    "gemini-2.5-pro": {"input": Decimal("1.25"), "output": Decimal("10.00"), "cached": Decimal("0.125")},
}


def gemini_usage_event(
    response: Any,
    *,
    model: str,
    operation: str,
    success: bool,
    retry_count: int = 0,
    failure_category: str = "",
) -> dict[str, Any]:
    usage = _value(response, "usage_metadata")
    prompt_tokens = _token_count(usage, "prompt_token_count")
    candidate_tokens = _token_count(usage, "candidates_token_count")
    thought_tokens = _token_count(usage, "thoughts_token_count")
    cached_tokens = min(prompt_tokens, _token_count(usage, "cached_content_token_count"))
    output_tokens = candidate_tokens + thought_tokens
    total_tokens = _token_count(usage, "total_token_count") or prompt_tokens + output_tokens
    estimate = estimate_gemini_cost(
        model,
        input_tokens=prompt_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached_tokens,
    )
    return {
        "request_id": str(uuid4()),
        "provider": "gemini",
        "operation": str(operation or "provider_call"),
        "model": str(model or ""),
        "success": bool(success),
        "retry_count": max(0, int(retry_count)),
        "failure_category": str(failure_category or ""),
        "input_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        "candidate_tokens": candidate_tokens,
        "thought_tokens": thought_tokens,
        "cached_input_tokens": cached_tokens,
        "total_tokens": total_tokens,
        "usage_source": "provider_reported" if usage is not None else "unavailable",
        **estimate,
    }


def estimate_gemini_cost(
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
) -> dict[str, Any]:
    rates = GEMINI_STANDARD_PRICING.get(str(model or "").strip())
    common = {
        "pricing_snapshot_date": GEMINI_PRICING_SNAPSHOT_DATE,
        "pricing_source": GEMINI_PRICING_SOURCE,
        "cost_basis": "estimated_paid_tier_standard_list_price",
    }
    if rates is None:
        return {
            **common,
            "estimated_input_cost_usd": None,
            "estimated_output_cost_usd": None,
            "estimated_total_cost_usd": None,
        }
    cached = min(max(0, int(cached_input_tokens)), max(0, int(input_tokens)))
    uncached = max(0, int(input_tokens)) - cached
    divisor = Decimal(1_000_000)
    input_cost = (Decimal(uncached) * rates["input"] + Decimal(cached) * rates["cached"]) / divisor
    output_cost = Decimal(max(0, int(output_tokens))) * rates["output"] / divisor
    return {
        **common,
        "estimated_input_cost_usd": float(input_cost),
        "estimated_output_cost_usd": float(output_cost),
        "estimated_total_cost_usd": float(input_cost + output_cost),
    }


def summarize_provider_usage(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {
            "operation": "",
            "model": "",
            "requests": 0,
            "failures": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
        }
    )
    for event in events:
        metadata = event.get("metadata") or {}
        if not isinstance(metadata, dict) or metadata.get("provider") != "gemini":
            continue
        operation = str(metadata.get("operation") or event.get("event_type") or "provider_call")
        model = str(metadata.get("model") or "unknown")
        row = grouped[(operation, model)]
        row["operation"] = operation
        row["model"] = model
        row["requests"] += 1
        row["failures"] += int(metadata.get("success") is False)
        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens"):
            row[key] += _safe_int(metadata.get(key))
        row["estimated_cost_usd"] += _safe_float(metadata.get("estimated_total_cost_usd"))
    return sorted(grouped.values(), key=lambda row: (row["operation"], row["model"]))


def _value(value: Any, key: str) -> Any:
    if value is None:
        return None
    if isinstance(value, dict):
        return value.get(key)
    return getattr(value, key, None)


def _token_count(usage: Any, key: str) -> int:
    return _safe_int(_value(usage, key))


def _safe_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float:
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0
