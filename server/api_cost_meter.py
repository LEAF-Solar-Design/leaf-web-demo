"""Conversation ledger attribution and bounded UTC cost summaries."""
from datetime import datetime, timezone
from decimal import Decimal
import os

from api_prices import TOKEN_FIELDS, estimate_turn_cost, normalize_usage, price_table_metadata


def cost_meter_enabled():
    return os.getenv("LEAF_STUDIO_COST_METER", "on").strip().lower() in {"1", "true", "yes", "on"}


def resolve_credential(*, dispatch_source, resolved_source, provider):
    if provider in ("openai", "gateway") and not dispatch_source and not resolved_source:
        return "workspace_provider"
    if provider not in (None, "anthropic") or (dispatch_source and resolved_source):
        return None
    if resolved_source:
        return "own_key" if resolved_source == "tenant_linked" else None
    return {"ephemeral": "own_key", "stored_byok": "byok", "trial": "trial"}.get(dispatch_source)


def usage_record_fields(usage, *, dispatch_source, dispatch_kind=None):
    row = normalize_usage(usage)
    resolved = usage.get("resolved_grant_source")
    credential = resolve_credential(dispatch_source=dispatch_source, resolved_source=resolved,
                                    provider=row["provider"])
    row.update(usage_schema=2, credential=credential)
    if dispatch_source and resolved:
        row["usage_flags"].append("credential_conflict")
    kind = dispatch_kind if dispatch_source else usage.get("resolved_grant_kind")
    if credential == "trial":
        row["grant_kind"] = "leaf"
    elif credential == "byok":
        row["grant_kind"] = "api_key"
    elif credential == "own_key" and kind in ("oauth", "api_key"):
        row["grant_kind"] = kind
    if type(usage.get("degraded_mode")) is bool:
        row["degraded_mode"] = usage["degraded_mode"]
    if type(usage.get("cost_tokens")) is int and usage["cost_tokens"] >= 0:
        row["cost_tokens"] = usage["cost_tokens"]
    if "sdk_total_cost_usd" in row:
        row["usd_est"] = float(row["sdk_total_cost_usd"])
    return row


def enrich_turn_usage(usage, *, dispatch_source):
    fields = usage_record_fields(usage, dispatch_source=dispatch_source)
    return {**usage, "list_price": estimate_turn_cost(fields)}


def timestamp(value):
    ts = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    return ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def periods(now):
    today = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return {"today": today, "month": today.replace(day=1), "all_time": None}


QUALITY_FLAGS = {
    "partial_turns": "partial_tokens", "unknown_model_turns": "estimated_unknown_model",
    "sdk_mismatch_turns": "sdk_cost_mismatch", "mixed_model_turns": "estimated_mixed_model",
    "prompt_tier_turns": "estimated_prompt_tier", "unpriced_provider_turns": "unpriced_provider",
    "alias_turns": "estimated_alias", "credential_conflicts": "credential_conflict",
    "token_conflicts": "token_conflict",
}


class _Bucket:
    def __init__(self):
        self.turns = self.measured = 0
        self.usd = Decimal("0")
        self.tokens = dict.fromkeys(TOKEN_FIELDS, 0)
        self.partial = False

    def add(self, tokens, price, count):
        self.turns += count
        if price["cost_usd"] is not None:
            self.usd += Decimal(price["cost_usd"])
            self.measured += count
        for key, value in tokens.items():
            if value is not None:
                self.tokens[key] += value
        if price["unmetered"] or None in tokens.values() or "partial_tokens" in price["flags"] or "token_conflict" in price["flags"]:
            self.partial = True

    def result(self, truncated=False):
        coverage = "truncated" if truncated else "partial" if self.partial else "complete"
        observed = format(self.usd, ".9f") if self.measured or coverage == "complete" else None
        return {"total_usd": observed if coverage == "complete" else None,
                "observed_usd": observed, "turns": self.turns,
                "tokens": self.tokens, "coverage": coverage}


def unavailable_summary(*, admin=False, period="month", now=None):
    now = now or datetime.now(timezone.utc)
    data = {"enabled": True, "estimate": True, "timezone": "UTC", "period": period,
            "scope": "all" if admin else "workspace", "price_table": price_table_metadata(),
            "updated_at": now.isoformat(), "quality": None, "degraded_mode": True}
    for key in periods(now):
        data[key] = dict(total_usd=None, turns=None, tokens=None, coverage="unknown")
    if admin:
        data.update(top_tenants=None, tenant_count=None)
    else:
        data.update(by_model=None, by_credential=None, by_provider=None, recent_turns=None)
    return data


def summarize_cost(rows, *, now, recent_limit, truncated, admin=False, period="month"):
    data = unavailable_summary(admin=admin, period=period, now=now)
    starts = periods(now)
    incomplete = set(starts) if truncated is True else set(truncated or ())
    totals = {key: _Bucket() for key in starts}
    groups = {"tenant_id": {}} if admin else {"model": {}, "credential": {}, "provider": {}}
    quality = dict.fromkeys(QUALITY_FLAGS, 0)
    quality.update(unmetered_turns=0, unknown_credential_turns=0, truncated=bool(incomplete))
    recent = []
    seen = set()
    for record in sorted(rows, key=lambda r: timestamp(r["ts"]), reverse=True):
        ts = timestamp(record["ts"])
        if ts >= now:
            continue
        row = normalize_usage(record)
        if row.get("provider_request_id"):
            identity = (record["tenant_id"], row["provider_request_id"])
            if identity in seen:
                continue
            seen.add(identity)
        price = estimate_turn_cost(row)
        count = record.get("_group_count", 1)
        tokens = {key: row.get(pair[0]) for key, pair in TOKEN_FIELDS.items()}
        credential = record.get("credential")
        if credential not in ("own_key", "byok", "trial", "workspace_provider"):
            credential = None
        quality["unknown_credential_turns"] += count if credential is None else 0
        quality["unmetered_turns"] += count if price["unmetered"] else 0
        for key, flag in QUALITY_FLAGS.items():
            if flag in price["flags"]:
                quality[key] += count
        for key, start in starts.items():
            if start is None or ts >= start:
                totals[key].add(tokens, price, count)
        if not admin and "_group_count" not in record and len(recent) < min(50, recent_limit):
            recent.append({"ts": ts.isoformat(), "session_id": record.get("session_id"),
                           "turn_id": record.get("turn_id"), "model": row["model"],
                           "provider": row["provider"], "gateway_preset": row.get("gateway_preset"),
                           "models": row["models"], "credential": credential, "tokens": tokens,
                           "sdk_total_cost_usd": row.get("sdk_total_cost_usd"), **price})
        if starts[period] and ts < starts[period]:
            continue
        dimensions = {"provider": row.get("gateway_preset", row["provider"]), "model": row["model"], "credential": credential, "tenant_id": record["tenant_id"]}
        for key, buckets in groups.items():
            buckets.setdefault(dimensions[key], _Bucket()).add(tokens, price, count)
    for key, total in totals.items():
        data[key] = total.result(key in incomplete)
    data.update(quality=quality, degraded_mode=bool(incomplete or totals["all_time"].partial))
    if not admin:
        data["recent_turns"] = recent
    for key, buckets in groups.items():
        ordered = sorted(buckets.items(), key=lambda item: item[1].usd, reverse=True)
        if admin:
            if period in incomplete:
                continue
            data["tenant_count"] = len(ordered)
            if totals[period].partial:
                continue
            ordered = ordered[:20]
        data["top_tenants" if admin else "by_" + key] = [
            {key: name, **bucket.result(period in incomplete)} for name, bucket in ordered]
    return data
