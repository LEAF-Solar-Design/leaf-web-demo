"""Exact-cent TEST RATES material; no persistence or takeoff computation."""
from calendar import isleap
import copy
from datetime import date, datetime
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
import hashlib
import json
import math
import re
import uuid

from solar_design_graph import GraphValidationError


MAX_BYTES = 262144
SCHEMA = "leaf.solar-estimate.v1"
RATE_SCHEMA = "leaf.solar-estimate-rate-card.v1"
_MARKUP_IDS = ("estimate.overhead", "estimate.profit")
_SHIFT_LABOR_ID = "estimate.shift_labor"
_OVERTIME_LIMITS = {
    "worked_minutes": 1_000_000,
    "ordinary_hour_cents": 1_000_000_000,
    "threshold_minutes": 1_000_000,
    "extra_premium_percent": 1000,
}


def _fail(code):
    raise GraphValidationError(code)


def _canonical(value):
    # Check before serialization/copying, including cyclic and overly deep inputs.
    stack = [(value, 0)]
    nodes = 0
    size = 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > 32768 or depth > 24:
            _fail("ESTIMATE_LIMIT_EXCEEDED")
        if type(item) is dict:
            if len(item) > 4096 or any(type(k) is not str for k in item):
                _fail("ESTIMATE_INPUT_INVALID")
            stack.extend((k, depth + 1) for k in item)
            stack.extend((v, depth + 1) for v in item.values())
        elif type(item) is list:
            if len(item) > 4096:
                _fail("ESTIMATE_LIMIT_EXCEEDED")
            stack.extend((v, depth + 1) for v in item)
        elif type(item) is str:
            try:
                size += len(item.encode("utf-8"))
            except UnicodeError:
                _fail("ESTIMATE_INPUT_INVALID")
        elif type(item) is int:
            if item.bit_length() > 64:
                _fail("ESTIMATE_LIMIT_EXCEEDED")
        elif type(item) is float:
            if not math.isfinite(item):
                _fail("ESTIMATE_INPUT_INVALID")
        elif item is not None and type(item) is not bool:
            _fail("ESTIMATE_INPUT_INVALID")
        if size > MAX_BYTES:
            _fail("ESTIMATE_LIMIT_EXCEEDED")
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(raw) > MAX_BYTES:
        _fail("ESTIMATE_LIMIT_EXCEEDED")
    return raw


def _hash(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _hex(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _text(value, limit):
    return type(value) is str and bool(value.strip()) and len(value) <= limit


def _decimal(value):
    if (type(value) is not str or len(value) > 40
            or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) is None):
        return None
    number = Decimal(value)
    return number if number <= Decimal("1000000000000") else None


def _increment(value):
    decimal = _decimal(value)
    if decimal is not None:
        return Fraction(decimal) if decimal > 0 else None
    if type(value) is not str or len(value) > 40 or re.fullmatch(r"[0-9]+/[0-9]+", value) is None:
        return None
    numerator, denominator = map(int, value.split("/"))
    if not denominator or not 0 < numerator <= 1000000000000 * denominator:
        return None
    return Fraction(numerator, denominator)


def _tier_schedule(rate):
    bands = rate["tiers"]
    if rate["tier_mode"] not in ("volume", "marginal") or type(bands) is not list or not 1 <= len(bands) <= 128:
        _fail("ESTIMATE_RATE_CARD_INVALID")
    lower = Fraction(0)
    result = []
    for index, band in enumerate(bands):
        if type(band) is not dict or band.keys() != {"up_to", "rate"}:
            _fail("ESTIMATE_RATE_CARD_INVALID")
        price = _decimal(band["rate"])
        upper = band["up_to"]
        if price is None or (upper is None) != (index == len(bands) - 1):
            _fail("ESTIMATE_RATE_CARD_INVALID")
        if upper is not None:
            bound = _decimal(str(upper) if type(upper) is int else upper)
            if bound is None or bound <= lower:
                _fail("ESTIMATE_RATE_CARD_INVALID")
            upper = Fraction(bound)
            lower = upper
        result.append((upper, Fraction(price)))
    return result


def _tier_charge(quantity, schedule, mode, *, tier_quantity):
    lower = Fraction(0)
    charge = Fraction(0)
    for upper, rate in schedule:
        last_band = upper is None or tier_quantity <= upper
        if mode == "volume":
            if last_band:
                return quantity * rate
        else:
            end = quantity if last_band else upper
            charge += (end - lower) * rate
            if last_band:
                return charge
        lower = upper


def _escalation_factor(policy):
    if (type(policy) is not dict
            or policy.keys() != {"base_date", "as_of", "annual_basis_points", "compound", "rounding"}
            or policy["compound"] != "anniversary" or policy["rounding"] != "half_even_final_cent"
            or type(policy["annual_basis_points"]) is not int
            or not 0 <= policy["annual_basis_points"] <= 10000):
        _fail("ESTIMATE_RATE_CARD_INVALID")
    try:
        base = date.fromisoformat(policy["base_date"])
        as_of = date.fromisoformat(policy["as_of"])
    except (TypeError, ValueError):
        _fail("ESTIMATE_RATE_CARD_INVALID")
    if (base.isoformat() != policy["base_date"] or as_of.isoformat() != policy["as_of"]
            or as_of < base):
        _fail("ESTIMATE_RATE_CARD_INVALID")
    month_day = (base.month, base.day)
    if month_day == (2, 29) and not isleap(as_of.year):
        month_day = (2, 28)
    completed_years = as_of.year - base.year - ((as_of.month, as_of.day) < month_day)
    if completed_years > 100:
        _fail("ESTIMATE_RATE_CARD_INVALID")
    return Fraction(10000 + policy["annual_basis_points"], 10000) ** completed_years


def _overhead_profit_policy(policy):
    if (type(policy) is not dict
            or policy.keys() != {"method", "overhead_bps", "profit_bps", "order", "rounding"}
            or policy["method"] not in ("additive", "sequential")
            or policy["order"] != ["overhead", "profit"]
            or policy["rounding"] != "half_even_each_charge"
            or not all(type(policy[key]) is int and 0 <= policy[key] <= 10000
                       for key in ("overhead_bps", "profit_bps"))):
        _fail("ESTIMATE_RATE_CARD_INVALID")
    return policy


def _markup_rows(policy, subtotal_cents):
    overhead = round(Fraction(subtotal_cents * policy["overhead_bps"], 10000))
    profit_basis = subtotal_cents + overhead if policy["method"] == "sequential" else subtotal_cents
    profit = round(Fraction(profit_basis * policy["profit_bps"], 10000))
    charges = (
        (_MARKUP_IDS[0], "Overhead", subtotal_cents, policy["overhead_bps"], overhead),
        (_MARKUP_IDS[1], "Profit", profit_basis, policy["profit_bps"], profit),
    )
    rows = [{
        "line_id": line_id, "category": "estimate_markup", "description": label,
        "unit": "ea", "quantity": "1", "status": "computed", "reason": None, "priceable": True,
        "source": {"method": policy["method"], "basis_cents": str(basis), "basis_points": bps},
        "rate": None, "amount": format(Decimal(amount).scaleb(-2), ".2f"), "pricing_reason": None,
    } for line_id, label, basis, bps, amount in charges]
    return rows, overhead + profit


def _shift_labor(policy, escalation):
    if (type(policy) is not dict or policy.keys() != _OVERTIME_LIMITS.keys()
            or not all(type(policy[key]) is int and 0 <= policy[key] <= limit
                       for key, limit in _OVERTIME_LIMITS.items())):
        _fail("ESTIMATE_RATE_CARD_INVALID")
    worked = policy["worked_minutes"]
    overtime = max(0, worked - policy["threshold_minutes"])
    premium = policy["extra_premium_percent"]
    weighted_minutes = worked * 100 + overtime * premium
    cents = round(Fraction(weighted_minutes * policy["ordinary_hour_cents"], 6000) * escalation)
    return {
        "line_id": _SHIFT_LABOR_ID, "category": "estimate_labor", "description": "Shift labor",
        "unit": "min", "quantity": str(worked), "status": "computed", "reason": None, "priceable": True,
        "source": {**policy, "overtime_minutes": overtime},
        "rate": None, "amount": format(Decimal(cents).scaleb(-2), ".2f"), "pricing_reason": None,
    }, cents


def _retainage_payment(policy, contract_cents):
    if (type(policy) is not dict
            or policy.keys() != {"contract_basis", "withhold_basis_points", "released_cents"}
            or policy["contract_basis"] != "priced_subtotal"
            or type(policy["withhold_basis_points"]) is not int
            or not 0 <= policy["withhold_basis_points"] <= 10000
            or type(policy["released_cents"]) is not int or policy["released_cents"] < 0
            or contract_cents is None):
        _fail("ESTIMATE_RATE_CARD_INVALID")
    # Payment cents cross the JSON boundary into JavaScript.
    if contract_cents > 2 ** 53 - 1:
        _fail("ESTIMATE_LIMIT_EXCEEDED")
    accrued = round(Fraction(contract_cents * policy["withhold_basis_points"], 10000))
    withheld = accrued - policy["released_cents"]
    if withheld < 0:
        _fail("ESTIMATE_RATE_CARD_INVALID")
    return {"withheld_cents": withheld, "payable_cents": contract_cents - withheld}


def _binding(binding):
    ids = ("organization_id", "project_id", "drawing_id", "input_version_id")
    if type(binding) is not dict or set(binding) != set(ids) | {"intake_sha256", "graph_sha256"}:
        _fail("ESTIMATE_SOURCE_INVALID")
    for key in ids:
        value = binding[key]
        try:
            valid = type(value) is str and str(uuid.UUID(value)) == value
        except (ValueError, AttributeError):
            valid = False
        if not valid:
            _fail("ESTIMATE_SOURCE_INVALID")
    if not all(_hex(binding[key]) for key in ("intake_sha256", "graph_sha256")):
        _fail("ESTIMATE_SOURCE_INVALID")


def _rate_timestamp(value):
    if type(value) is not str or re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value
    ) is None:
        _fail("ESTIMATE_RATE_CARD_INVALID")
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        _fail("ESTIMATE_RATE_CARD_INVALID")
    return value


def price_takeoff(summary, rate_card, *, source_binding):
    """Price eligible E1 rows and explicit cost inputs while preserving the source takeoff."""
    for value in (summary, rate_card, source_binding):
        _canonical(value)
    _binding(source_binding)
    if (type(summary) is not dict or summary.get("schema") != "leaf.solar-takeoff.v1"
            or type(summary.get("complete")) is not bool
            or set(summary) - {"schema", "maturity", "complete", "head", "source", "settings", "counts", "lines"}
            or type(summary.get("lines")) is not list):
        _fail("ESTIMATE_TAKEOFF_INVALID")
    source = summary.get("source")
    if (type(source) is not dict
            or set(source) != {"drawing_id", "project_id", "graph_sha256", "drawing_version"}
            or type(source["drawing_version"]) is not int or source["drawing_version"] < 1):
        _fail("ESTIMATE_SOURCE_INVALID")
    if any(source[key] != source_binding[key] for key in ("drawing_id", "project_id", "graph_sha256")):
        _fail("ESTIMATE_SOURCE_MISMATCH")
    lines = summary["lines"]
    if len(lines) > 128:
        _fail("ESTIMATE_LIMIT_EXCEEDED")
    inventory = {}
    required = {"line_id", "category", "description", "unit", "status", "reason", "priceable", "source"}
    for line in lines:
        if (type(line) is not dict or not required <= set(line)
                or set(line) - required - {"quantity"}
                or not _text(line["line_id"], 96) or line["line_id"] in inventory
                or not _text(line["unit"], 120)
                or type(line["category"]) is not str or type(line["description"]) is not str
                or line["status"] not in ("computed", "unavailable", "not-computed")
                or type(line["priceable"]) is not bool or type(line["source"]) is not dict
                or (line["reason"] is not None and type(line["reason"]) is not str)):
            _fail("ESTIMATE_TAKEOFF_INVALID")
        inventory[line["line_id"]] = line
    card_fields = {"schema", "label", "version", "currency", "rates"}
    if (type(rate_card) is not dict or not card_fields <= rate_card.keys()
            or rate_card.keys() - card_fields - {"as_of", "cost_escalation", "retainage", "overhead_profit", "overtime"}
            or rate_card["schema"] != RATE_SCHEMA or rate_card["label"] != "TEST RATES"
            or rate_card["currency"] != "USD" or not _text(rate_card["version"], 120)
            or type(rate_card["rates"]) is not list):
        _fail("ESTIMATE_RATE_CARD_INVALID")
    if len(rate_card["rates"]) > 128:
        _fail("ESTIMATE_LIMIT_EXCEEDED")
    dated = "as_of" in rate_card
    if dated and rate_card["as_of"] is None:
        _fail("MISSING_ASOF")
    as_of = _rate_timestamp(rate_card["as_of"]) if dated else None
    escalation = _escalation_factor(rate_card["cost_escalation"]) if "cost_escalation" in rate_card else 1
    markup = _overhead_profit_policy(rate_card["overhead_profit"]) if "overhead_profit" in rate_card else None
    if markup is not None and any(line_id in inventory for line_id in _MARKUP_IDS):
        _fail("ESTIMATE_TAKEOFF_INVALID")
    rates = {}
    increments = {}
    tier_schedules = {}
    scheduled_lines = set()
    required_rate_fields = {"line_id", "unit", "rate"}
    minimum_fields = {"minimum_amount", "minimum_semantics"}
    basis_fields = {"price_basis", "basis_unit"}
    increment_fields = {"increment", "increment_semantics"}
    tier_fields = {"tiers", "tier_mode"}
    term_pairs = (minimum_fields, basis_fields, increment_fields, tier_fields)
    allowed_fields = (required_rate_fields | minimum_fields | basis_fields | increment_fields
                      | tier_fields | {"tier_quantity_basis"})
    if dated:
        required_rate_fields |= {"start", "end"}
        allowed_fields |= {"start", "end"}
    for rate in rate_card["rates"]:
        if (type(rate) is not dict or not required_rate_fields <= rate.keys()
                or rate.keys() - allowed_fields
                or any(len(rate.keys() & pair) == 1 for pair in term_pairs)
                or not _text(rate["line_id"], 96) or rate["line_id"] not in inventory
                or (not dated and rate["line_id"] in rates) or not _text(rate["unit"], 120)
                or _decimal(rate["rate"]) is None):
            _fail("ESTIMATE_RATE_CARD_INVALID")
        if "minimum_amount" in rate:
            if (_decimal(rate["minimum_amount"]) is None
                    or re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2}0*)?", rate["minimum_amount"]) is None
                    or rate["minimum_semantics"] != "per_line_floor_after_rounding"):
                _fail("ESTIMATE_RATE_CARD_INVALID")
        if "price_basis" in rate and (
                not _decimal(rate["price_basis"]) or rate["basis_unit"] != rate["unit"]):
            _fail("ESTIMATE_RATE_CARD_INVALID")
        increment = None
        if "increment" in rate:
            increment = _increment(rate["increment"])
            if increment is None or rate["increment_semantics"] != "ceil_quantity_before_pricing":
                _fail("ESTIMATE_RATE_CARD_INVALID")
        if "tier_quantity_basis" in rate and (
                rate["tier_quantity_basis"] not in ("measured", "billed")
                or rate.get("tier_mode") != "volume" or "increment" not in rate):
            _fail("ESTIMATE_RATE_CARD_INVALID")
        schedule = _tier_schedule(rate) if "tiers" in rate else None
        line_id = rate["line_id"]
        if dated:
            start, end = _rate_timestamp(rate["start"]), _rate_timestamp(rate["end"])
            if start >= end:
                _fail("ESTIMATE_RATE_CARD_INVALID")
            if rate["unit"] != inventory[line_id]["unit"]:
                continue
            scheduled_lines.add(line_id)
            if not start <= as_of < end:
                continue
            if line_id in rates:
                _fail("RATE_WINDOW_OVERLAP")
        rates[line_id] = rate
        if increment is not None:
            increments[line_id] = increment
        if schedule is not None:
            tier_schedules[line_id] = schedule
    takeoff = copy.deepcopy(summary)
    takeoff["lines"].sort(key=lambda row: row["line_id"])
    card = copy.deepcopy(rate_card)
    if dated:
        card["rates"].sort(key=lambda row: (row["line_id"], row["start"], row["end"], _canonical(row)))
    else:
        card["rates"].sort(key=lambda row: row["line_id"])
    output = []
    cents = 0
    priced = 0
    # A fresh context also isolates rounding, traps and exponent limits from callers.
    with localcontext(Context(prec=100, rounding=ROUND_HALF_EVEN)):
        for line in takeoff["lines"]:
            rate = rates.get(line["line_id"])
            quantity = _decimal(line.get("quantity"))
            if line["status"] != "computed":
                reason = "NONCOMPUTED_LINE"
            elif not line["priceable"]:
                reason = "NONPRICEABLE_LINE"
            elif quantity is None:
                reason = "QUANTITY_MISSING" if line.get("quantity") is None else "QUANTITY_INVALID"
            elif rate is None:
                reason = "RATE_WINDOW_GAP" if line["line_id"] in scheduled_lines else "RATE_MISSING"
            elif rate["unit"] != line["unit"]:
                reason = "UNIT_MISMATCH"
            else:
                reason = None
            amount = None
            billed_quantity = None
            if reason is None:
                increment = increments.get(line["line_id"])
                schedule = tier_schedules.get(line["line_id"])
                price = _decimal(rate["rate"])
                if increment is not None or schedule is not None or "price_basis" in rate or escalation != 1:
                    billing = Fraction(quantity)
                    if increment is not None:
                        billing = math.ceil(billing / increment) * increment
                        billed_quantity = str(billing)
                    basis = Fraction(_decimal(rate["price_basis"])) if "price_basis" in rate else 1
                    tier_quantity = (Fraction(quantity) if rate.get("tier_quantity_basis") == "measured"
                                     else billing)
                    charge = (_tier_charge(billing, schedule, rate["tier_mode"], tier_quantity=tier_quantity)
                              if schedule is not None
                              else billing * Fraction(price))
                    charge_cents = charge * escalation * 100 / basis
                    amount = Decimal(round(charge_cents)).scaleb(-2)
                else:
                    amount = (quantity * price).quantize(Decimal("0.01"))
                if "minimum_amount" in rate:
                    amount = max(amount, _decimal(rate["minimum_amount"]))
                cents += int(amount * 100)
                priced += 1
            row = copy.deepcopy(line)
            row.update(rate=rate["rate"] if rate else None,
                       amount=format(amount, ".2f") if amount is not None else None,
                       pricing_reason=reason)
            if billed_quantity is not None:
                row["billed_quantity"] = billed_quantity
            output.append(row)
        if "overtime" in card:
            if _SHIFT_LABOR_ID in inventory:
                _fail("ESTIMATE_TAKEOFF_INVALID")
            labor, labor_cents = _shift_labor(card["overtime"], escalation)
            output.append(labor)
            cents += labor_cents
        has_subtotal = priced > 0 or "overtime" in card
        if markup is not None and has_subtotal:
            rows, markup_cents = _markup_rows(markup, cents)
            output.extend(rows)
            cents += markup_cents
        subtotal = format(Decimal(cents) / 100, ".2f") if has_subtotal else None
    estimate = {"schema": SCHEMA, "label": "TEST RATES", "currency": "USD",
                "rate_version": card["version"], "complete": summary["complete"] and priced == len(lines),
                "priced_subtotal": subtotal, "unpriced_count": len(lines) - priced,
                "source_binding": copy.deepcopy(source_binding), "takeoff": takeoff,
                "rate_card": card, "takeoff_sha256": _hash(takeoff),
                "rate_card_sha256": _hash(card), "lines": output}
    if "retainage" in card:
        estimate["payment"] = _retainage_payment(card["retainage"], cents if has_subtotal else None)
    estimate["content_sha256"] = _hash(estimate)
    _canonical(estimate)
    return estimate


def _validate(estimate):
    _canonical(estimate)
    if type(estimate) is not dict or estimate.get("schema") != SCHEMA:
        _fail("ESTIMATE_SCHEMA_INVALID")
    for key in ("content_sha256", "takeoff_sha256", "rate_card_sha256"):
        if not _hex(estimate.get(key)):
            _fail("ESTIMATE_DIGEST_INVALID")
    payload = {key: value for key, value in estimate.items() if key != "content_sha256"}
    if _hash(payload) != estimate["content_sha256"]:
        _fail("ESTIMATE_DIGEST_MISMATCH")
    expected = price_takeoff(estimate.get("takeoff"), estimate.get("rate_card"),
                             source_binding=estimate.get("source_binding"))
    # Canonical bytes distinguish booleans, integers and floats, unlike Python equality.
    if _canonical(estimate) != _canonical(expected):
        _fail("ESTIMATE_MATERIAL_MISMATCH")


def encode_estimate(estimate):
    """Validate material and return its canonical UTF-8 bytes."""
    _validate(estimate)
    return _canonical(estimate)


def decode_estimate(raw):
    """Reject duplicate keys and rederive all pricing before accepting material."""
    if type(raw) not in (bytes, str):
        _fail("ESTIMATE_INPUT_INVALID")
    try:
        if len(raw) > MAX_BYTES:
            _fail("ESTIMATE_LIMIT_EXCEEDED")
        text = raw.decode("utf-8") if type(raw) is bytes else raw
        if len(text.encode("utf-8")) > MAX_BYTES:
            _fail("ESTIMATE_LIMIT_EXCEEDED")

        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    _fail("ESTIMATE_DUPLICATE_KEY")
                result[key] = value
            return result

        def nonfinite(token):
            _fail("ESTIMATE_INPUT_INVALID")

        estimate = json.loads(text, object_pairs_hook=pairs, parse_constant=nonfinite)
    except (ValueError, UnicodeError, RecursionError) as error:
        if isinstance(error, GraphValidationError):
            raise
        _fail("ESTIMATE_INPUT_INVALID")
    _validate(estimate)
    return estimate
