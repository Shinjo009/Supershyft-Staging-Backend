"""Pure rules: config + metrics + conditions -> steps, lines, states and Needs attention.

No database access here, so every rule is unit tested without fixtures.

Line states:  done (green tick), partial (amber dot), pending (amber ring). There is no failed
state. Message lines show only how many people the message was sent to (failed sends are not
shown). Needs attention lives only on the step named by display.needs_attention_step (Closure).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from modules.engagements.camp_journey.config import placeholders
from modules.engagements.camp_journey.metrics import CampMetrics, fmt_date, fmt_time


def fmt_count(value: int) -> str:
    """Indian digit grouping, as the admin panel shows numbers: 1,486 and 1,23,456."""
    sign, digits = ("-", str(-value)) if value < 0 else ("", str(value))
    if len(digits) <= 3:
        return sign + digits
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return sign + ",".join(groups + [tail])


def _fmt(value: Any) -> str:
    if isinstance(value, datetime):
        return fmt_time(value)
    if isinstance(value, date):
        return fmt_date(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return fmt_count(value)
    return str(value)


def render(template: str | None, values: dict[str, Any]) -> str | None:
    """Fill {metric.key} placeholders; None when the template is empty or any value is missing."""
    if not template:
        return None
    out = template
    for key in placeholders(template):
        value = values.get(key)
        if value is None or value == "":
            return None
        out = out.replace("{" + key + "}", _fmt(value))
    return out


def _present(value: Any) -> bool:
    return value not in (None, "", 0, False)


def _allowed(item: dict[str, Any], conditions: dict[str, bool]) -> bool:
    return all(conditions.get(name, False) for name in item.get("requires") or [])


def _iso(value: Any) -> str | None:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return None


def build_line(line: dict[str, Any], metrics: CampMetrics, *, today: date) -> dict[str, Any] | None:
    values = metrics.values
    kind = line["kind"]
    out: dict[str, Any] = {"key": line["key"], "kind": kind}

    if kind == "message":
        stats = metrics.messages.get((line["event"], line["channel"]))
        if not stats or not stats.get("visible"):
            return None  # no rule and nothing sent: the line does not apply to this camp
        sent = int(stats["sent"])
        out["state"] = "done" if sent > 0 else "pending"
        out["right"] = {"type": "messages", "sent": sent}
        out["text"] = render(line["text"], values) or line["text"]
    elif kind == "count":
        n = int(values.get(line["metric"]) or 0)
        d = int(values.get(line["of"]) or 0)
        if line.get("done_when") == "any":  # e.g. opting in: some participants is the normal outcome
            out["state"] = "done" if n > 0 else "pending"
        else:
            out["state"] = "done" if d > 0 and n >= d else ("partial" if n > 0 else "pending")
        # show_total false: the right side shows only the number, not "n / d" (state still uses d).
        out["right"] = {"type": "count", "n": n, "d": d} if line.get("show_total", True) else {"type": "number", "n": n}
        out["text"] = render(line["text"], values) or render(line.get("pending_text"), values) or _strip(line["text"])
    elif kind == "date":
        when = values.get(line["metric"])
        reached = isinstance(when, date) and today >= when
        out["state"] = "done" if reached else "pending"
        # The date is already in the text; the right side says Done once reached, else shows the date.
        out["right"] = {"type": "done"} if reached else ({"type": "date", "value": _iso(when)} if when else {"type": "none"})
        template = line["text"] if reached else (line.get("pending_text") or line["text"])
        out["text"] = render(template, values) or _strip(line.get("pending_text") or line["text"])
    else:  # fact
        value = values.get(line["metric"])
        done = _present(value)
        text_done = render(line["text"], values) if done else None
        if done and text_done is None:
            done = False  # a placeholder in the done text is missing: treat as not set yet
        out["state"] = "done" if done else "pending"
        out["text"] = text_done if done else (
            render(line.get("pending_text"), values) or _strip(line.get("pending_text") or line["text"])
        )
        mode = line.get("right", "done")
        if not done or mode == "none":
            out["right"] = {"type": "none"}
        elif mode == "time":
            out["right"] = {"type": "time", "value": _iso(value)} if _iso(value) else {"type": "done"}
        else:
            out["right"] = {"type": "done"}

    out["sub"] = render(line.get("sub"), values) if out["state"] != "pending" or kind == "count" else None
    return out


def _strip(template: str) -> str:
    """Last resort text: drop placeholders so a line never shows raw {braces}."""
    text = template
    for key in placeholders(template):
        text = text.replace("{" + key + "}", "")
    return " ".join(text.replace(" ,", ",").replace("()", "").split()).strip(" :,")


def step_state(lines: list[dict[str, Any]]) -> str:
    if lines and all(l["state"] == "done" for l in lines):
        return "completed"
    if any(l["state"] in ("done", "partial") for l in lines):
        return "in_progress"
    return "pending"


def journey_status(steps: list[dict[str, Any]]) -> str:
    states = [s["state"] for s in steps]
    if states and all(s == "completed" for s in states):
        return "completed"
    if all(s == "pending" for s in states):
        return "not_started"
    return "in_progress"


def build_camp_journey(
    config: dict[str, Any],
    metrics: CampMetrics,
    *,
    conditions: dict[str, bool],
    today: date,
) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    for step in config["steps"]:
        if not _allowed(step, conditions):
            continue
        lines = []
        for line in step["lines"]:
            if not _allowed(line, conditions):
                continue
            built = build_line(line, metrics, today=today)
            if built is not None:
                lines.append(built)
        if not lines:
            continue
        steps.append({
            "key": step["key"],
            "name": step["name"],
            "subtitle": render(step.get("subtitle"), metrics.values),
            "state": step_state(lines),
            "done": sum(1 for l in lines if l["state"] == "done"),
            "total": len(lines),
            "lines": lines,
        })

    shown = {s["key"] for s in steps}
    attention = []
    for item in config.get("attention") or []:
        if not _allowed(item, conditions):
            continue
        n = int(metrics.values.get(item["metric"]) or 0)
        if n <= 0:
            continue
        attention.append({
            "key": item["key"],
            "n": n,
            "text": item["text"],
            "goto": item["goto"] if item["goto"] in shown else None,
        })
    target = config["display"]["needs_attention_step"]
    for step in steps:
        if step["key"] == target:
            step["attention"] = attention

    return {"status": journey_status(steps), "steps": steps}
