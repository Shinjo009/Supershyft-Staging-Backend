"""Load and validate camp_journey_config.json.

Everything a viewer reads on the Camp Journey tab (step order, line texts, conditions, the Needs
attention items) lives in the JSON. Validation runs when the file is loaded, so a broken edit
fails loudly at start up (and in the test suite) instead of showing a half built journey.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from modules.engagements.camp_journey.metrics import METRIC_KEYS

CONFIG_PATH = Path(__file__).with_name("camp_journey_config.json")

LINE_KINDS = {"fact", "count", "message", "date"}
CONDITIONS = {"consultation", "bio_ai", "fitprint"}
CHANNELS = {"whatsapp", "email"}
RIGHT_MODES = {"done", "time", "none"}
DONE_WHEN = {"all", "any"}
PLACEHOLDER = re.compile(r"\{([a-z_]+\.[a-z_]+)\}")


class CampJourneyConfigError(ValueError):
    pass


def placeholders(template: str | None) -> list[str]:
    return PLACEHOLDER.findall(template or "")


def _check_text(where: str, template: Any, *, required: bool) -> None:
    if template is None and not required:
        return
    if not isinstance(template, str) or not template.strip():
        raise CampJourneyConfigError(f"{where} needs a non empty text")
    for key in placeholders(template):
        if key not in METRIC_KEYS:
            raise CampJourneyConfigError(f"{where} uses unknown placeholder {{{key}}}")


def _check_requires(where: str, requires: Any) -> None:
    if requires is None:
        return
    if not isinstance(requires, list) or not all(isinstance(r, str) for r in requires):
        raise CampJourneyConfigError(f"{where} 'requires' must be a list of names")
    unknown = set(requires) - CONDITIONS
    if unknown:
        raise CampJourneyConfigError(f"{where} has unknown condition(s) {sorted(unknown)}")


def _check_metric(where: str, key: Any) -> None:
    if key not in METRIC_KEYS:
        raise CampJourneyConfigError(f"{where} uses unknown metric {key!r}")


def validate_camp_journey_config(config: dict[str, Any]) -> None:
    if not isinstance(config, dict):
        raise CampJourneyConfigError("config must be an object")
    if not isinstance(config.get("version"), int):
        raise CampJourneyConfigError("config needs an integer 'version'")

    applies = config.get("applies_to") or {}
    if not isinstance(applies.get("blood_collection_type"), str):
        raise CampJourneyConfigError("applies_to.blood_collection_type is required")

    types = config.get("engagement_types")
    if not isinstance(types, dict) or not types:
        raise CampJourneyConfigError("config needs 'engagement_types'")
    for code, flags in types.items():
        if not isinstance(flags, dict) or set(flags) != {"bio_ai", "consultation"} or not all(
            isinstance(v, bool) for v in flags.values()
        ):
            raise CampJourneyConfigError(f"engagement type {code!r} needs boolean 'bio_ai' and 'consultation'")

    steps = config.get("steps")
    if not isinstance(steps, list) or not steps:
        raise CampJourneyConfigError("config needs a non empty 'steps' list")
    step_keys: set[str] = set()
    line_keys: set[str] = set()
    for step in steps:
        skey = step.get("key")
        if not isinstance(skey, str) or not skey:
            raise CampJourneyConfigError("every step needs a 'key'")
        if skey in step_keys:
            raise CampJourneyConfigError(f"duplicate step key {skey!r}")
        step_keys.add(skey)
        where = f"step {skey!r}"
        _check_text(where, step.get("name"), required=True)
        _check_text(f"{where} subtitle", step.get("subtitle"), required=False)
        _check_requires(where, step.get("requires"))
        lines = step.get("lines")
        if not isinstance(lines, list) or not lines:
            raise CampJourneyConfigError(f"{where} needs at least one line")
        for line in lines:
            lkey = line.get("key")
            if not isinstance(lkey, str) or not lkey:
                raise CampJourneyConfigError(f"{where} has a line without 'key'")
            if lkey in line_keys:
                raise CampJourneyConfigError(f"duplicate line key {lkey!r}")
            line_keys.add(lkey)
            lwhere = f"line {lkey!r}"
            kind = line.get("kind")
            if kind not in LINE_KINDS:
                raise CampJourneyConfigError(f"{lwhere} has unknown kind {kind!r}")
            _check_requires(lwhere, line.get("requires"))
            _check_text(lwhere, line.get("text"), required=True)
            _check_text(f"{lwhere} pending_text", line.get("pending_text"), required=False)
            _check_text(f"{lwhere} sub", line.get("sub"), required=False)
            if kind == "message":
                if not isinstance(line.get("event"), str) or not line["event"]:
                    raise CampJourneyConfigError(f"{lwhere} needs an 'event'")
                if line.get("channel") not in CHANNELS:
                    raise CampJourneyConfigError(f"{lwhere} channel must be one of {sorted(CHANNELS)}")
            else:
                _check_metric(lwhere, line.get("metric"))
            if kind == "count":
                _check_metric(f"{lwhere} 'of'", line.get("of"))
            if "show_total" in line and (kind != "count" or not isinstance(line["show_total"], bool)):
                raise CampJourneyConfigError(f"{lwhere} 'show_total' must be true or false on a count line")
            if "done_when" in line and (kind != "count" or line["done_when"] not in DONE_WHEN):
                raise CampJourneyConfigError(f"{lwhere} 'done_when' must be one of {sorted(DONE_WHEN)} on a count line")
            if "right" in line and (kind != "fact" or line["right"] not in RIGHT_MODES):
                raise CampJourneyConfigError(f"{lwhere} 'right' must be one of {sorted(RIGHT_MODES)} on a fact line")

    display = config.get("display") or {}
    if display.get("show_percentage") is not False:
        raise CampJourneyConfigError("display.show_percentage must be false")
    attention_step = display.get("needs_attention_step")
    if attention_step not in step_keys:
        raise CampJourneyConfigError("display.needs_attention_step must name a step")
    if steps[-1].get("key") != attention_step:
        raise CampJourneyConfigError("the Needs attention step must be the last step")

    attention = config.get("attention")
    if not isinstance(attention, list):
        raise CampJourneyConfigError("config needs an 'attention' list")
    seen: set[str] = set()
    for item in attention:
        akey = item.get("key")
        if not isinstance(akey, str) or not akey or akey in seen:
            raise CampJourneyConfigError(f"attention item key {akey!r} is missing or duplicated")
        seen.add(akey)
        awhere = f"attention {akey!r}"
        _check_metric(awhere, item.get("metric"))
        _check_text(awhere, item.get("text"), required=True)
        _check_requires(awhere, item.get("requires"))
        if item.get("goto") not in step_keys:
            raise CampJourneyConfigError(f"{awhere} 'goto' must name a step")


@lru_cache(maxsize=1)
def load_camp_journey_config() -> dict[str, Any]:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    validate_camp_journey_config(config)
    return config
