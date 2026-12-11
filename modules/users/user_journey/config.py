"""Load and validate journey_config.json (events + the 30 journeys)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(__file__).with_name("journey_config.json")
KINDS = {"timestamp", "detail", "no_timestamp", "count"}


class JourneyConfigError(ValueError):
    pass


def validate_journey_config(config: dict[str, Any]) -> None:
    events = config.get("events")
    journeys = config.get("journeys")
    if not isinstance(events, dict) or not isinstance(journeys, dict):
        raise JourneyConfigError("config needs 'events' and 'journeys' objects")
    for key, ev in events.items():
        for field in ("text", "pending_text", "kind", "source"):
            if not isinstance(ev.get(field), str) or not ev[field].strip():
                raise JourneyConfigError(f"event {key!r} is missing {field!r}")
        if ev["kind"] not in KINDS:
            raise JourneyConfigError(f"event {key!r} has unknown kind {ev['kind']!r}")
    for jkey, journey in journeys.items():
        if jkey.count("|") != 3:
            raise JourneyConfigError(f"journey key {jkey!r} must be type|collection|payment|mode")
        steps = journey.get("steps") or []
        if not steps:
            raise JourneyConfigError(f"journey {jkey!r} has no steps")
        if steps[-1].get("step") != "Completion":
            raise JourneyConfigError(f"journey {jkey!r} must end with the Completion step")
        for step in steps:
            if not step.get("events"):
                raise JourneyConfigError(f"journey {jkey!r} step {step.get('step')!r} has no events")
            for ev_key in step["events"]:
                if ev_key not in events:
                    raise JourneyConfigError(f"journey {jkey!r} uses unknown event {ev_key!r}")


@lru_cache(maxsize=1)
def load_journey_config() -> dict[str, Any]:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    validate_journey_config(config)
    return config
