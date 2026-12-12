"""Summarize reported usage without treating unknown usage as free."""
from __future__ import annotations

import math
from decimal import Decimal

from .runtime import PatchloopError


def _tokens(data: dict, key: str) -> int | None:
    value = data.get(key)
    return value if type(value) is int and value >= 0 else None


def _charge(call: dict, pricing: dict) -> tuple[int | None, int | None, Decimal | None, bool]:
    data = call.get("usage")
    data = data if isinstance(data, dict) else {}
    incoming = _tokens(data, "input_tokens")
    outgoing = _tokens(data, "output_tokens")
    # Claude reports cached input separately. Codex includes it in input_tokens.
    if incoming is not None:
        incoming += sum(_tokens(data, name) or 0 for name in ("cache_creation_input_tokens", "cache_read_input_tokens"))
    cost = call.get("cost_usd", data.get("cost_usd"))
    if type(cost) in (float, int) and 0 <= cost < math.inf:
        return incoming, outgoing, Decimal(str(cost)), False
    rates = pricing.get(call.get("model"))
    if rates and incoming is not None and outgoing is not None:
        charge = incoming * Decimal(str(rates["input"])) + outgoing * Decimal(str(rates["output"]))
        return incoming, outgoing, charge / 1_000_000, True
    return incoming, outgoing, None, False


def _totals(calls: list[dict], pricing: dict) -> dict:
    inputs = outputs = unknown_tokens = unknown_cost = estimates = 0
    total = Decimal(0)
    for call in calls:
        incoming, outgoing, charge, estimate = _charge(call, pricing)
        inputs += incoming or 0
        outputs += outgoing or 0
        unknown_tokens += incoming is None or outgoing is None
        if charge is None:
            unknown_cost += 1
        else:
            total += charge
            estimates += estimate
    return {
        "calls": len(calls), "input_tokens": inputs, "output_tokens": outputs,
        "total_tokens": inputs + outputs, "missing_token_calls": unknown_tokens,
        "cost_usd": float(total) if not unknown_cost else None, "known_cost_usd": float(total),
        "missing_cost_calls": unknown_cost, "estimated_calls": estimates,
    }


def summarize(calls: list[dict], settings: dict) -> dict:
    pricing = settings.get("pricing", {})
    totals = _totals(calls, pricing)
    totals["by_role"] = {
        role: _totals(matching, pricing)
        for role in ("plan", "develop", "review")
        if (matching := [call for call in calls if call.get("role") == role])
    }
    totals.update({key: settings[key] for key in ("max_tokens", "budget_usd") if key in settings})
    return totals


def check_budget(state: dict) -> None:
    settings = state.get("settings", {})
    if "max_tokens" not in settings and "budget_usd" not in settings:
        return
    totals = _totals(state.get("calls", []), settings.get("pricing", {}))
    if "max_tokens" in settings:
        if totals["missing_token_calls"]:
            raise PatchloopError("Cannot enforce max_tokens because an agent did not report token counts.")
        if totals["total_tokens"] >= settings["max_tokens"]:
            raise PatchloopError("Token budget reached. Use retry with a higher --max-tokens limit.")
    if "budget_usd" in settings:
        if totals["missing_cost_calls"]:
            raise PatchloopError("Cannot enforce budget_usd without reported costs or per-model pricing and usage.")
        if totals["cost_usd"] >= settings["budget_usd"]:
            raise PatchloopError("USD budget reached. Use retry with a higher --budget-usd limit.")
