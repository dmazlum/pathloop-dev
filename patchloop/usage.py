"""Summarize reported usage without treating unknown usage as free."""
from __future__ import annotations

import json
import math
import os
import tempfile
from decimal import Decimal
from pathlib import Path

from .runtime import PatchloopError


def recorded_calls(state: dict) -> list[dict]:
    """Include dispatches that failed or were interrupted before a graph checkpoint."""
    saved = state.get("calls", [])
    if not state.get("worktree"):
        return saved
    path = Path(state["worktree"]).parent / "dispatch.json"
    try:
        pending = json.loads(path.read_text())
    except FileNotFoundError:
        return saved
    except ValueError as error:
        raise PatchloopError("Unreadable agent dispatch record.") from error
    return saved + pending["calls"][len(saved) - pending["offset"]:]


def reserve(state: dict, call: dict) -> list[dict]:
    # The CLI holds the run lock. Keep only the tail absent from the synchronous
    # checkpoint. Once it advances, the saved results supersede these reservations.
    calls = recorded_calls(state)
    check_budget({**state, "calls": calls})
    offset = len(state.get("calls", []))
    path = Path(state["worktree"]).parent / "dispatch.json"
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump({"offset": offset, "calls": [*calls[offset:], {**call, "unconfirmed": True}]}, stream)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return calls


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
    groups = {}
    for call in calls:
        key = f"{call.get('role', 'unknown')}:{call.get('round', 'unknown')}"
        groups.setdefault(key, []).append(call)
    totals["by_round"] = {key: _totals(group, pricing) for key, group in groups.items()}
    for key, group in groups.items():
        if group[0].get("role") == "review" and "part" in group[0]:
            totals["by_round"][key]["completed_parts"] = sum(not call.get("unconfirmed") for call in group)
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
