"""Pricing and budget arithmetic in USD."""

from datetime import date
from decimal import Decimal

from .data import read_json, read_rows

MILLION = Decimal(1_000_000)
PRICE_FIELDS = ("input_per_1m", "output_per_1m", "cached_input_per_1m")


def amount(value):
    if isinstance(value, bool):
        raise ValueError("金額には数値を指定してください．")
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        raise ValueError("金額には数値を指定してください．") from None
    if not number.is_finite() or number < 0:
        raise ValueError("金額には有限の非負数を指定してください．")
    return number


def load_pricing(path, model, today, allow_stale):
    data = read_json(path)
    checked_on = date.fromisoformat(data["checked_on"])
    if checked_on != today and not allow_stale:
        raise ValueError("JST の今日の日付で料金を確認してください．")
    entry = data["models"][model]
    prices = {field: amount(entry[field]) for field in PRICE_FIELDS}
    if prices["cached_input_per_1m"] > prices["input_per_1m"]:
        raise ValueError("キャッシュ料金が通常の入力料金を超えています．")
    # Some models bill prompt cache writes above the normal input price.
    prices["cache_write_per_1m"] = amount(entry.get("cache_write_per_1m", entry["input_per_1m"]))
    if prices["cache_write_per_1m"] < prices["input_per_1m"]:
        raise ValueError("キャッシュ書き込みの料金が通常の入力料金より低くなっています．")
    return {"checked_on": checked_on.isoformat(), "source": data["source"],
            "prices": {field: float(value) for field, value in prices.items()}}, prices


def cost(prices, input_tokens, output_tokens, cached_tokens=0, cache_write_tokens=0, reasoning_tokens=0):
    # Reasoning tokens are part of the output count, so they are not added again.
    write = prices.get("cache_write_per_1m", prices["input_per_1m"])
    return ((input_tokens - cached_tokens - cache_write_tokens) * prices["input_per_1m"]
            + cached_tokens * prices["cached_input_per_1m"]
            + cache_write_tokens * write
            + output_tokens * prices["output_per_1m"]) / MILLION


def worst_cost(prices, estimate, max_tokens):
    """Upper bound before a call: every input token may be a cache write."""
    return cost(prices, estimate, max_tokens, cache_write_tokens=estimate)


def estimated_tokens(messages):
    # Include message framing as well as the text and role.
    return 8 + sum(len(item["content"]) + len(item["role"]) + 8 for item in messages)


def ledger_totals(path, month, run_id=None):
    month_cost = run_cost = unknown_cost = Decimal(0)
    for row in read_rows(path):
        value = amount(row["call_cost_usd"])
        if row["month"] == month:
            month_cost += value
        if row["run_id"] == run_id:
            run_cost += value
            if row.get("billing_unknown"):
                unknown_cost += value
    return month_cost, run_cost, unknown_cost


def gate(run_cost, month_cost, worst, run_cap, month_cap):
    if run_cost + worst > run_cap:
        return "run_cap"
    if month_cost + worst > month_cap:
        return "month_cap"
    return None
