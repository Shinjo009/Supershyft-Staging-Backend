"""Pure User Journey engine: turns per-event facts into lines, steps and a journey status.

No database access here, so every rule in the spec (PART 4) can be unit tested directly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

LINE_DONE = "done"
LINE_PENDING = "pending"
LINE_FAILED = "failed"

STEP_COMPLETED = "completed"
STEP_IN_PROGRESS = "in_progress"
STEP_PENDING = "pending"
STEP_FAILED = "failed"

JOURNEY_COMPLETED = "completed"
JOURNEY_NEEDS_ATTENTION = "needs_attention"
JOURNEY_IN_PROGRESS = "in_progress"
JOURNEY_NOT_STARTED = "not_started"

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


@dataclass
class Fact:
    """What the database says about one event for one user + engagement."""

    done: bool = False
    at: datetime | None = None
    on_date: date | None = None
    values: dict[str, Any] = field(default_factory=dict)
    failed: bool = False
    reason: str | None = None
    # Optional detail rows shown under the line (e.g. the notification log).
    items: list[dict[str, Any]] | None = None


def render(template: str, values: dict[str, Any]) -> str:
    def repl(m: re.Match[str]) -> str:
        val = values.get(m.group(1))
        return "--" if val is None or val == "" else str(val)

    return _PLACEHOLDER.sub(repl, template)


def build_line(key: str, event: dict[str, Any], fact: Fact) -> dict[str, Any]:
    kind = event["kind"]
    if fact.failed and event.get("can_fail"):
        state = LINE_FAILED
    elif fact.done:
        state = LINE_DONE
    else:
        state = LINE_PENDING

    if state == LINE_PENDING:
        # Optional progress wording (e.g. "2 of 5 categories") when every value is known.
        progress = event.get("progress_text")
        needed = _PLACEHOLDER.findall(progress or "")
        if progress and all(fact.values.get(n) is not None for n in needed):
            text = render(progress, fact.values)
        else:
            text = render(event["pending_text"], fact.values)
    elif state == LINE_FAILED and event.get("failed_text"):
        text = render(event["failed_text"], fact.values)
    else:
        text = render(event["text"], fact.values) if fact.values or "{" not in event["text"] else event["pending_text"]

    # Right-hand side, per PART 4.4 "Lines by kind".
    right: dict[str, Any] = {"type": "none"}
    if state == LINE_DONE:
        if fact.at is not None:
            right = {"type": "time", "value": fact.at.isoformat()}
        elif fact.on_date is not None:
            right = {"type": "date", "value": fact.on_date.isoformat()}
        elif kind == "no_timestamp":
            right = {"type": "done"}
        elif kind == "timestamp":
            right = {"type": "done"}
    elif state == LINE_FAILED and fact.at is not None:
        right = {"type": "time", "value": fact.at.isoformat()}

    line = {
        "key": key,
        "kind": kind,
        "state": state,
        "text": text,
        "reason": fact.reason if state == LINE_FAILED else None,
        "right": right,
    }
    if fact.items is not None:
        line["items"] = fact.items
    return line


def build_steps(journey: dict[str, Any], events: dict[str, Any], facts: dict[str, Fact]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for step in journey["steps"]:
        lines = [build_line(k, events[k], facts.get(k) or Fact()) for k in step["events"]]
        done = sum(1 for ln in lines if ln["state"] == LINE_DONE)
        steps.append(
            {
                "name": step["step"],
                "lines": lines,
                "done": done,
                "total": len(lines),
                "_any_failed": any(ln["state"] == LINE_FAILED for ln in lines),
            }
        )

    # Step state (PART 4.3): Failed > Completed > In progress > Pending.
    previous_all_completed = True
    for step in steps:
        if step.pop("_any_failed"):
            state = STEP_FAILED
        elif step["done"] == step["total"]:
            state = STEP_COMPLETED
        elif step["done"] > 0 or previous_all_completed:
            state = STEP_IN_PROGRESS
        else:
            state = STEP_PENDING
        step["state"] = state
        previous_all_completed = previous_all_completed and state == STEP_COMPLETED
    return steps


def journey_status(steps: list[dict[str, Any]]) -> str:
    # A failure anywhere wins, and the journey is completed only when every step is:
    # a closed engagement with no Bio AI report or a failed payment is not "completed".
    if any(s["state"] == STEP_FAILED for s in steps):
        return JOURNEY_NEEDS_ATTENTION
    if steps and all(s["state"] == STEP_COMPLETED for s in steps):
        return JOURNEY_COMPLETED
    if any(s["done"] > 0 for s in steps):
        return JOURNEY_IN_PROGRESS
    return JOURNEY_NOT_STARTED


def journey_key(engagement_type: str | None, collection: str | None, payment: str | None, mode: str | None,
                config: dict[str, Any]) -> str:
    """Build the config key; dimensions that a type does not use become '-'."""
    t = (engagement_type or "").strip()
    has_blood = t in {"bio_ai", "bio_ai_with_consultation", "blood_test", "blood_test_with_consultation"}
    has_consult = t in {"bio_ai_with_consultation", "blood_test_with_consultation", "consultation"}
    c = (collection or "").strip() if has_blood else "-"
    m = (mode or "").strip() if has_consult else "-"
    p = (payment or "").strip()
    return f"{t}|{c or '?'}|{p or '?'}|{m or '?'}"


def build_journey(config: dict[str, Any], key: str, facts: dict[str, Fact]) -> dict[str, Any] | None:
    journey = config["journeys"].get(key)
    if journey is None:
        return None
    steps = build_steps(journey, config["events"], facts)
    return {"name": journey["name"], "key": key, "status": journey_status(steps), "steps": steps}
