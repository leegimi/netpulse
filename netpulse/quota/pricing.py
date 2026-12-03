"""2026-12-01 Standard rate card. Amounts stay unrounded in the ledger."""

from datetime import datetime, timezone
from typing import Any

_PER_MILLION = 1_000_000
_DEC_2026 = datetime(2026, 12, 1, tzinfo=timezone.utc)
_JAN_2027 = datetime(2027, 1, 1, tzinfo=timezone.utc)
_CODEX_RATES = {
    "gpt-6.2-sol": ((2.00, 0.10, 10.00), (50.0, 2.5, 250.0)),
    "gpt-6.2-astra": ((8.00, 0.40, 40.00), (200.0, 10.0, 1000.0)),
    "gpt-6.1-sol": ((2.00, 0.10, 10.00), (50.0, 2.5, 250.0)),
    "gpt-6.1-terra": ((1.00, 0.05, 5.00), (25.0, 1.25, 125.0)),
    "gpt-6-luna": ((0.10, 0.01, 0.50), (2.5, 0.25, 12.5)),
}
_NO_RATES = (0.0, 0.0, 0.0)


def compute_codex_cost(
    model_id: str,
    uncached_input: int,
    cached_input: int,
    output_tokens: int,
    *,
    request_total_input: int | None = None,
    cache_write_30m: int = 0,
    cache_write_12h: int = 0,
    is_billable: bool = True,
) -> dict[str, Any]:
    """Compute USD reference value and Codex credit equivalents."""
    model = model_id.strip().lower()
    usd, credits = _CODEX_RATES.get(model, (_NO_RATES, _NO_RATES))
    if not is_billable:
        usd = credits = _NO_RATES
    request_input = uncached_input + cached_input if request_total_input is None else request_total_input
    long_context = is_billable and model == "gpt-6.2-sol" and request_input > 272_000
    input_multiplier, output_multiplier = (2.0, 1.5) if long_context else (1.0, 1.0)
    input_charge = uncached_input * usd[0]
    if is_billable and model == "gpt-6.2-sol":
        if min(cache_write_30m, cache_write_12h) < 0 or cache_write_30m + cache_write_12h > uncached_input:
            raise ValueError("Cache writes must be within uncached input")
        # Write prices replace the ordinary input charge on these tokens.
        input_charge += cache_write_30m * (2.50 - usd[0]) + cache_write_12h * (5.00 - usd[0])
    usd_input = input_charge * input_multiplier / _PER_MILLION
    usd_cached = cached_input * usd[1] * input_multiplier / _PER_MILLION
    usd_output = output_tokens * usd[2] * output_multiplier / _PER_MILLION
    return {
        "api_usd": usd_input + usd_cached + usd_output,
        "codex_credits": (
            (uncached_input * credits[0] + cached_input * credits[1]) * input_multiplier
            + output_tokens * credits[2] * output_multiplier
        ) / _PER_MILLION,
        "usd_uncached_in": usd_input,
        "usd_cached_in": usd_cached,
        "usd_output": usd_output,
        "cache_saved_usd": cached_input * (usd[0] - usd[1]) * input_multiplier / _PER_MILLION,
        "long_context_applied": long_context,
        "pricing_known": model in _CODEX_RATES or not is_billable,
    }


def get_model_api_rates(model_id: str, dt: datetime | None = None) -> tuple[float, float, float, str]:
    """Return Antigravity input, cache read, output and family name."""
    model = model_id.strip().lower().replace("gemini-3-8-", "gemini-3.8-")
    at = dt or datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)

    if model.startswith("gemini-4-neon"):
        return 3.00, 0.15, 15.00, "Gemini 4 Neon"
    if model.startswith("gemini-4-hydrogen"):
        return 1.50, 0.075, 7.50, "Gemini 4 Hydrogen"
    for family, label in (("carbon", "Carbon"), ("argon", "Argon")):
        if model.startswith(f"gemini-4-{family}"):
            if at >= _DEC_2026:
                return 4.00, 0.20, 20.00, f"Gemini 4 {label}"
            return 2.00, 0.10, 10.00, f"Gemini 4 {label} (促销价)"
    if model.startswith("gemini-3.8-flash"):
        if at >= _JAN_2027:
            return 1.50, 0.15, 7.50, "Gemini 3.8 Flash"
        return 0.75, 0.075, 3.75, "Gemini 3.8 Flash (促销价)"
    if model.startswith(("claude-opus-5-5", "claude-opus-5.5")):
        return 4.00, 0.20, 20.00, "Claude Opus 5.5"
    if model.startswith(("claude-sonnet-5-5", "claude-sonnet-5.5")):
        return 2.00, 0.10, 10.00, "Claude Sonnet 5.5"
    if model.startswith("gpt-oss"):
        return 0.15, 0.015, 0.60, "GPT-OSS 120B"
    return 3.00, 0.15, 15.00, "Gemini Frontier (默认估算)"


def get_agy_pricing_catalog() -> list[dict[str, Any]]:
    models = (
        ("gemini-4-neon", "全 1M 上下文统一价"),
        ("gemini-4-hydrogen", "浏览器及轻量子代理"),
        ("gemini-4-carbon", "2026-12-01 起标准价"),
        ("gemini-4-argon", "2026-12-01 起标准价"),
        ("gemini-3.8-flash", "2027-01-01 起输入 1.50、缓存读 0.15、输出 7.50"),
        ("claude-opus-5-5", "API 等值费率"),
        ("claude-sonnet-5-5", "API 等值费率"),
    )
    catalog = []
    for model, note in models:
        rate_in, rate_cached, rate_out, label = get_model_api_rates(model)
        catalog.append({"model": label, "input": rate_in, "cache_read": rate_cached, "output": rate_out, "note": note})
    return catalog


def is_agy_gemini_pool_model(model_id: str | None) -> bool:
    """Return True if an Antigravity model bills against the Gemini Models quota pool."""
    model = (model_id or "").strip().lower()
    return not model.startswith(("claude", "gpt"))


def compute_agy_turn_usd(
    model_id: str,
    uncached_input: int,
    cache_read: int,
    output_tokens: int,
    dt: datetime | None = None,
) -> tuple[float, float, float, float]:
    rate_in, rate_cached, rate_out, _ = get_model_api_rates(model_id, dt)
    return (
        uncached_input * rate_in / _PER_MILLION,
        cache_read * rate_cached / _PER_MILLION,
        output_tokens * rate_out / _PER_MILLION,
        cache_read * max(0.0, rate_in - rate_cached) / _PER_MILLION,
    )
