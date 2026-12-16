"""Keep internal average blood values out of results shown to members.

When a full lab report has no value for a mandatory Metsights field, an average from
``BLOOD_PARAMETER_INTERNAL_FALLBACKS`` is written to ``questionnaire_responses`` so the push can
complete. It is not a measurement, so it must never be shown as one.

Stored answers do not say which ones are averages. A value is treated as an average only when it equals
the configured one and either:

* the lab report for the same engagement has other results but not this one, or
* at least ``MIN_MATCHES_WITHOUT_LAB`` answers equal their configured average, which real results do not do.

A single real result that happens to equal an average (for example HbA1c 5.2) is therefore kept.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from db.seed.blood_parameters_registry import (
    BLOOD_PARAMETER_INTERNAL_FALLBACKS,
    PRO_FEMALE_HORMONE_PLACEHOLDERS,
)

MIN_MATCHES_WITHOUT_LAB = 3

_AVERAGES: dict[str, float] = {
    key: float(value)
    for key, (value, _unit) in {
        **BLOOD_PARAMETER_INTERNAL_FALLBACKS,
        **PRO_FEMALE_HORMONE_PLACEHOLDERS,
    }.items()
}


def _equals_average(key: str, raw_value: Any) -> bool:
    average = _AVERAGES.get(key)
    if average is None:
        return False
    try:
        return abs(float(raw_value) - average) < 1e-9
    except (TypeError, ValueError):
        return False


def drop_internal_averages(flat: dict[str, Any], *, lab_keys: Collection[str]) -> dict[str, Any]:
    """Return ``flat`` without internal averages. ``lab_keys`` are the keys the lab report has values for."""
    matches = {key for key, value in flat.items() if key not in lab_keys and _equals_average(key, value)}
    if not matches or (not lab_keys and len(matches) < MIN_MATCHES_WITHOUT_LAB):
        return flat
    hidden = matches | {f"{key}_unit" for key in matches}
    return {key: value for key, value in flat.items() if key not in hidden}
