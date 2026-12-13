"""Reconcile findings only after all parts of a review have returned."""
from __future__ import annotations

import hashlib
import re

SEVERITIES = ("low", "medium", "high", "critical")
BLOCKING = {"high", "critical"}


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.casefold())) - {
        "a", "an", "the", "in", "of", "to", "for", "is", "are", "and", "by", "still", "please",
    }


def _identity(item: dict | str, known: dict) -> str:
    if isinstance(item, dict):
        key = item["id"].strip()
        if key in known:
            return key
        message = item["message"]
    else:
        message = item
        key = "legacy-" + hashlib.sha256(" ".join(sorted(_words(message))).encode()).hexdigest()[:12]
    # Keep distinct structured IDs separate. Only infer identity from prose
    # when one side of the comparison came from a legacy wrapper.
    words = _words(message)
    for previous, row in known.items():
        if isinstance(item, dict) and not previous.startswith("legacy-"):
            continue
        other = _words(row["message"])
        common = len(words & other)
        if words and (words == other or common >= 3 and 2 * common >= .75 * (len(words) + len(other))):
            return previous
    return key


def reconcile(previous: list[dict], items: list, number: int, *, complete: bool) -> list[dict]:
    known = {row["id"]: row for row in previous}
    seen = set()
    for item in items:
        key = _identity(item, known)
        finding = ({"message": item, "severity": "high", "scope": "defect"}
                   if isinstance(item, str) else item)
        prior = known.get(key)
        if key in seen:
            if SEVERITIES.index(prior["severity"]) >= SEVERITIES.index(finding["severity"]):
                continue
            status = prior["status"]
        elif not prior:
            status = "new"
        else:
            status = "reopened" if prior["status"] == "resolved" else "open"
        known[key] = {
            **finding, "id": key, "status": status, "first_round": prior["first_round"] if prior else number,
            "last_round": number, "blocking": finding["severity"] in BLOCKING,
        }
        seen.add(key)
    return [row if key in seen or not complete else {**row, "status": "resolved"}
            for key, row in known.items()]


def blockers(rows: list[dict]) -> dict[str, str]:
    return {row["id"]: row["message"] for row in rows if row["status"] != "resolved" and row["blocking"]}


def context(rows: list[dict]) -> list[dict]:
    # Include every open blocker, plus only a few recently closed issues.
    active = blockers(rows)
    recent = sorted((row for row in rows if row["blocking"] and row["id"] not in active),
                    key=lambda row: row["last_round"], reverse=True)
    selected = [row for row in rows if row["id"] in active] + recent[:3]
    return [{"id": row["id"], "status": row["status"], "message": row["message"][:300]}
            for row in selected]
