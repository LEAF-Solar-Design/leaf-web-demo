"""Studio conversation list prices in USD per million tokens."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re

PRICE_TABLE_VERSION = "2026-12-12.1"
PRICE_TABLE_AS_OF = "2026-12-12"
PRICE_TABLE_SOURCE = (
    "Anthropic list prices via claude-api skill model table (cached 2026-11-03), "
    "checked 2026-12-12; cache write 1.25x input and cache read 0.1x input are assumptions where not stated"
)


@dataclass(frozen=True)
class ModelPrice:
    input: Decimal
    output: Decimal
    cache_write: Decimal
    cache_read: Decimal
    assumptions: tuple[str, ...]


def _rate(i, o, w, r, assumed=("cache_write", "cache_read")):
    return ModelPrice(*map(Decimal, (i, o, w, r)), assumed)


_OPUS = _rate("5", "25", "6.25", "0.50")
_FABLE = _rate("10", "50", "12.50", "1")
# Both Haiku tiers use the same assumed cache prices.
_HIGH = _rate("0.50", "2.50", "0.125", "0.01")
PRICES = {
    "claude-opus-5-5": _rate("4", "20", "5", "0.20", ("cache_write",)),
    "claude-opus-5": _OPUS,
    "claude-opus-4-8": _OPUS,
    "claude-opus-4-7": _OPUS,
    "claude-opus-4-6": _OPUS,
    "claude-sonnet-5-5": _rate("2", "10", "2.50", "0.10", ("cache_write",)),
    "claude-sonnet-5": _rate("2", "10", "2.50", "0.20"),
    "claude-sonnet-4-6": _rate("3", "15", "3.75", "0.30"),
    "claude-haiku-5-5": _rate("0.10", "0.50", "0.125", "0.01"),
    "claude-haiku-4-5": _rate("1", "5", "1.25", "0.10"),
    "claude-fable-5-2": _rate("8", "40", "10", "0.20", ("cache_write",)),
    "claude-fable-5-1": _FABLE,
    "claude-fable-5": _FABLE,
}
_ALIASES = {prefix + family: "claude-" + family + ("-5" if family == "fable" else "-5-5")
            for prefix in ("", "claude-") for family in ("sonnet", "opus", "haiku", "fable")}
TOKEN_FIELDS = {
    "input": ("tokens_in", "input_tokens"),
    "output": ("tokens_out", "output_tokens"),
    "cache_write": ("cache_creation_tokens", "cache_creation_input_tokens"),
    "cache_read": ("cache_read_tokens", "cache_read_input_tokens"),
}


def price_table_metadata():
    return {"version": PRICE_TABLE_VERSION, "as_of": PRICE_TABLE_AS_OF,
            "source": PRICE_TABLE_SOURCE, "assumed": {k: list(v.assumptions) for k, v in PRICES.items()},
            "haiku_high_tier_cache": "Same assumed cache rates as the base tier"}


def _name(raw):
    if not isinstance(raw, str):
        return ""
    return re.sub(r"-[0-9]{8}$", "", raw.strip().lower().removesuffix("[1m]").strip())


def normalize_model_id(raw):
    name = _name(raw)
    return name if name in PRICES else _ALIASES.get(name)


def _reported(usage):
    models = usage.get("models")
    if isinstance(models, list) and models:
        return models
    return [usage.get("model")]


def resolve_usage_models(usage):
    names = []
    for raw in _reported(usage):
        name = _name(raw)
        # Keep unknown provider model names, never arbitrary grant material.
        safe = re.fullmatch(r"(?:claude|qwen|gpt|llama|gemini|mistral)[a-z0-9._:-]{0,70}", name)
        names.append(normalize_model_id(name) or (name if safe else "unknown"))
    return tuple(dict.fromkeys(names))


def amount(value):
    try:
        n = Decimal(str(value))
        if n.is_finite() and 0 <= n < Decimal("1e16"):
            return format(n, ".9f")
    except (InvalidOperation, ValueError):
        pass
    return None


def normalize_usage(usage):
    flags = set()
    previous = usage.get("usage_flags")
    if isinstance(previous, list):
        flags.update(x for x in previous if isinstance(x, str) and x in {
            "estimated_alias", "credential_conflict", "token_conflict", "partial_tokens"})
    models = resolve_usage_models(usage)
    if any(_name(m) in _ALIASES for m in _reported(usage)):
        flags.add("estimated_alias")
    provider = usage.get("provider") or "anthropic"
    result = {"models": list(models), "model": models[0] if len(models) == 1 else "mixed",
              "provider": provider if provider in ("anthropic", "anthropic_compatible", "local", "openai") else "other"}
    for current, old in TOKEN_FIELDS.values():
        values = [usage[k] for k in (current, old) if type(usage.get(k)) is int
                  and 0 <= usage[k] < 10**15]
        if values:
            result[current] = values[0]
            if len(set(values)) > 1:
                flags.add("token_conflict")
        else:
            flags.add("partial_tokens")
    missing = usage.get("unmetered")
    classes = [k for pair in TOKEN_FIELDS.values() for k in pair]
    result["unmetered"] = [k for k in classes + ["turns", "cost_tokens", "total_cost_usd"]
                           if isinstance(missing, list) and k in missing]
    if any(k in classes for k in result["unmetered"]):
        flags.add("partial_tokens")
    sdk = amount(usage.get("sdk_total_cost_usd", usage.get("total_cost_usd", usage.get("usd_est"))))
    if sdk is not None:
        result["sdk_total_cost_usd"] = sdk
    result["usage_flags"] = sorted(flags)
    return result


def price_for_model(model, *, prompt_tokens=None):
    canonical = normalize_model_id(model)
    if not canonical:
        return _FABLE, ("estimated_unknown_model",)
    flags = ("estimated_alias",) if _name(model) in _ALIASES else ()
    if canonical == "claude-haiku-5-5" and (prompt_tokens or 0) > 100000:
        return _HIGH, flags + ("estimated_prompt_tier",)
    return PRICES[canonical], flags


def estimate_turn_cost(record):
    row = normalize_usage(record)
    flags = set(row["usage_flags"])
    counts = {k: row[pair[0]] for k, pair in TOKEN_FIELDS.items() if pair[0] in row}
    cost = None
    if row["provider"] != "anthropic":
        flags.add("unpriced_provider")
    elif counts:
        prompt = sum(v for k, v in counts.items() if k != "output")
        rates = []
        for model in row["models"]:
            price, extra = price_for_model(model, prompt_tokens=prompt)
            rates.append(price)
            flags.update(extra)
        if len(rates) > 1:
            flags.add("estimated_mixed_model")
        usd = sum(n * max(getattr(p, k) for p in rates) for k, n in counts.items()) / Decimal("1000000")
        cost = format(usd, ".9f")
        sdk = row.get("sdk_total_cost_usd")
        if sdk is not None and abs(Decimal(sdk) - usd) > usd * Decimal("0.05"):
            flags.add("sdk_cost_mismatch")
    return {"cost_usd": cost, "version": PRICE_TABLE_VERSION, "estimate": True,
            "unmetered": cost is None, "flags": sorted(flags)}
