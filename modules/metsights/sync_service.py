"""Metsights record sync and questionnaire answer import."""

from __future__ import annotations

import json
import logging
import random
import re
from datetime import date, datetime, time, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from db.transaction import release_request_transaction
from db.seed.blood_parameters_registry import (
    ADVANCED_BLOOD_PARAMETER_CATEGORY_KEY,
    ADVANCED_BLOOD_PARAMETER_QUESTION_ORDER,
    BLOOD_PARAMETER_CATEGORY_KEY,
    BLOOD_PARAMETER_DETAIL_FIELD,
    BLOOD_PARAMETER_QUESTION_ORDER,
)
from db.seed.questionnaire_field_config import (
    CHOICE_TO_METSIGHTS_VALUE,
    DAILY_ACTIVE_DURATION_PUSH_MAP,
    HEALTH_PRIORITIES_LABEL_TO_VALUE,
    HEALTH_PRIORITIES_OPTION_VALUES,
    METSIGHTS_PUSH_AS_LIST,
    NONE_CLEARS_MULTISELECT_FIELDS,
    RANDOM_SINGLE_FROM_MULTISELECT_FIELDS,
    SCALE_TO_CHOICE_CONVERTERS,
)
from modules.assessments.essentials_vitals import (
    OPTIONAL_VITALS_CATEGORY_KEYS,
    category_optional_for_essentials_completion,
    is_metsights_essentials,
)
from modules.assessments.models import AssessmentCategoryProgress, AssessmentInstance
from modules.audit.cron_sync_logging import (
    finalize_integration_sync_log_isolated,
    persist_integration_sync_log_isolated,
)
from modules.audit.models import IntegrationSyncLog
from modules.audit.repository import AuditRepository
from modules.diagnostics.models import DiagnosticPackage
from modules.assessments.service import AssessmentsService
from modules.engagements.models import EngagementType
from modules.engagements.service import EngagementsService
from modules.metsights.anthropometry_validation import prepare_anthropometry_payload as _prepare_anthropometry_payload
from modules.metsights.integration_logging import metsights_api_url
from modules.metsights.service import MetsightsService
from modules.metsights.strategies import apply_pull_strategy, apply_push_strategy
from modules.platform_settings.service import PlatformSettingsService
from modules.questionnaire.models import QuestionnaireCategory, QuestionnaireDefinition, QuestionnaireResponse
from modules.questionnaire.repository import QuestionnaireRepository
from modules.users.repository import UsersRepository

_CATEGORY_KEY_TO_API_PATH: dict[str, str] = {
    "physical-measurement": "physical-measurement",
    "vitals": "vitals",
    "diet-lifestyle-parameters": "diet-lifestyle-parameters",
    "fitness-parameters": "fitness-parameters",
    BLOOD_PARAMETER_CATEGORY_KEY: BLOOD_PARAMETER_CATEGORY_KEY,
    # External API has one blood module. Hormones are fields on blood-parameters.
    ADVANCED_BLOOD_PARAMETER_CATEGORY_KEY: BLOOD_PARAMETER_CATEGORY_KEY,
}

_METSIGHTS_TO_SUPERSHYFT_CATEGORY_KEYS: dict[str, list[str]] = {
    "physical-measurement": ["anthropometry"],
    "vitals": ["health_vitals"],
    "diet-lifestyle-parameters": ["lifestyle_habits", "nutrition_log"],
    "fitness-parameters": ["anthropometry"],
    BLOOD_PARAMETER_CATEGORY_KEY: [],
    ADVANCED_BLOOD_PARAMETER_CATEGORY_KEY: [],
}

logger = logging.getLogger(__name__)

_REPORT_ALREADY_GENERATED_MESSAGE = (
    "BioAI report has already been generated for this record. Answers cannot be pushed or updated."
)


async def _resolve_active_diagnostic_package_id(db: AsyncSession, preferred_id: int) -> int:
    """Use ``preferred_id`` when active; otherwise first active diagnostic package."""

    row = (
        await db.execute(select(DiagnosticPackage).where(DiagnosticPackage.diagnostic_package_id == preferred_id).limit(1))
    ).scalar_one_or_none()
    if row is not None and (row.status or "").lower() == "active":
        return int(preferred_id)
    alt = (
        await db.execute(
            select(DiagnosticPackage.diagnostic_package_id)
            .where(DiagnosticPackage.status == "active")
            .order_by(DiagnosticPackage.diagnostic_package_id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if alt is None:
        raise AppError(
            status_code=422,
            error_code="INVALID_STATE",
            message="No active diagnostic package available for engagement creation",
        )
    return int(alt)

_ASSESSMENT_CODE_TO_TYPE_CODE: dict[str, str] = {
    "MET_BASIC": "1",
    "MET_PRO": "2",
    "MY_FITNESS_PRINT": "7",
}

_METADATA_FIELDS = frozenset(
    {
        "id",
        "created_at",
        "updated_at",
        "is_complete",
    }
)

# Metsights stores ``[]`` for these multi-choice fields to mean "None".
# Import must not skip empty lists for them (see pull_passthrough).
_EMPTY_LIST_IMPORT_KEYS = frozenset(
    {
        "diagnosed_diseases",
        "family_health_history",
        "diagnosed_diseases_medications",
    }
)

# (measurement_field_name, metsights_unit_choice_code) -> ``questionnaire_options.option_value`` (Metsights OPTIONS codes).
_METSIGHTS_UNIT_CODE_TO_DB_OPTION: dict[tuple[str, str], str] = {
    ("height", "0"): "0",
    ("height", "2"): "2",
    ("weight", "0"): "0",
    ("weight", "1"): "1",
    ("waist_circumference", "0"): "0",
    ("waist_circumference", "1"): "1",
    ("hip_circumference", "0"): "0",
    ("hip_circumference", "1"): "1",
    ("body_fat", "0"): "0",
    ("bmi", "0"): "0",
    ("systolic_blood_pressure", "0"): "0",
    ("diastolic_blood_pressure", "0"): "0",
    ("heart_rate", "0"): "0",
    ("respiratory_rate", "0"): "0",
    ("hrv_sdnn", "0"): "0",
    ("daily_active_duration", "0"): "0",  # kept for reverse-push only; import uses SCALE_TO_CHOICE_CONVERTERS
    ("daily_active_duration", "1"): "1",  # kept for reverse-push only; import uses SCALE_TO_CHOICE_CONVERTERS
    ("weight_loss_goal", "0"): "0",
    ("weight_loss_goal", "1"): "1",
}

# Keys accepted by Metsights record PATCH payloads (aligned with OPTIONS / diet-lifestyle-parameters / fitness-parameters).
_METSIGHTS_SUBMIT_PHYSICAL_KEYS = frozenset({"height", "weight", "waist_circumference", "hip_circumference", "body_fat"})
_METSIGHTS_SUBMIT_VITALS_KEYS = frozenset({"systolic_blood_pressure", "diastolic_blood_pressure"})
_METSIGHTS_SUBMIT_DIET_LIFESTYLE_KEYS = frozenset(
    {
        "living_region",
        "diet_preference",
        "food_groups",
        "healthy_breakfast_frequency",
        "fresh_fruit_frequency",
        "fresh_vegetable_frequency",
        "baked_goods_frequency",
        "red_meat_frequency",
        "butter_dish_frequency",
        "dessert_frequency",
        "caffeine_frequency",
        "caffeine_type",
        "iodized_salt_status",
        "extra_salt_frequency",
        "sitting_hours",
        "physical_activity_frequency",
        "sleeping_hours",
        "alcohol_frequency",
        "tobacco_frequency",
        "family_health_history",
        "family_health_history_other",
        "diagnosed_diseases",
        "diagnosed_diseases_other",
        "diagnosed_diseases_medications",
        "diagnosed_diseases_medications_other",
    }
)
_METSIGHTS_SUBMIT_FITNESS_ONLY_KEYS = frozenset(
    {
        "exercise_frequency_week",
        "exercise_level",
        "daily_active_duration",
        "water_intake_frequency",
        "sickness_frequency",
        "health_priorities",
        "goal_preference",
        "weight_loss_goal",
    }
)
_METSIGHTS_SUBMIT_BLOOD_KEYS = frozenset(BLOOD_PARAMETER_QUESTION_ORDER)
_METSIGHTS_SUBMIT_ADVANCED_BLOOD_KEYS = frozenset(ADVANCED_BLOOD_PARAMETER_QUESTION_ORDER)

# Questionnaire sub-resources that should be marked complete when pushing (Metsights UI sections).
_METSIGHTS_QUESTIONNAIRE_RESOURCES = frozenset({
    "physical-measurement",
    "vitals",
    "diet-lifestyle-parameters",
    "fitness-parameters",
})


def _question_type_for_submit(raw: str | None) -> str:
    t = (raw or "").strip().lower()
    return {"multi_choice": "multiple_choice"}.get(t, t)


def _pad_health_priorities_to_two(codes: list[str]) -> list[str]:
    """Ensure up to two distinct Metsights option codes, padding when only one is provided."""

    pool = sorted(HEALTH_PRIORITIES_OPTION_VALUES)
    result: list[str] = []
    for code in codes:
        if code in HEALTH_PRIORITIES_OPTION_VALUES and code not in result:
            result.append(code)
        if len(result) >= 2:
            return result[:2]
    if not result:
        return []
    if len(result) == 1:
        primary = result[0]
        try:
            idx = pool.index(primary)
        except ValueError:
            idx = 0
        start_idx = idx
        while len(result) < 2:
            idx = (idx + 1) % len(pool)
            candidate = pool[idx]
            if candidate not in result:
                result.append(candidate)
            if idx == start_idx:
                break
    return result[:2]


def _resolve_health_priority_option_code(raw: Any) -> str | None:
    """Normalize a stored answer fragment to a Metsights option_value (0–5)."""

    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() == "none":
        return None
    if s in HEALTH_PRIORITIES_OPTION_VALUES:
        return s
    by_label = HEALTH_PRIORITIES_LABEL_TO_VALUE.get(_normalize_label(s))
    if by_label:
        return by_label
    fl = _label_fingerprint(s)
    for label, code in HEALTH_PRIORITIES_LABEL_TO_VALUE.items():
        if _label_fingerprint(label) == fl:
            return code
    return None


def _health_priorities_to_metsights_fields(answer: Any) -> dict[str, Any]:
    """Send the user's selected priorities; pad to two distinct codes when only one is chosen."""

    raw_items: list[Any]
    if isinstance(answer, list):
        raw_items = answer
    elif answer is not None:
        raw_items = [answer]
    else:
        return {}

    codes: list[str] = []
    for item in raw_items:
        code = _resolve_health_priority_option_code(item)
        if code and code not in codes:
            codes.append(code)

    padded = _pad_health_priorities_to_two(codes)
    return {"health_priorities": padded} if padded else {}


def _answer_to_metsights_fields(question_key: str, question_type: str, answer: Any) -> dict[str, Any]:
    """Map one DB answer to Metsights JSON keys (may include sibling ``*_unit`` for scales)."""

    qkey = (question_key or "").strip()
    if not qkey:
        return {}
    qtype = _question_type_for_submit(question_type)

    # UI may still store multiple_choice (array) or labels; expand before Metsights push.
    if qkey == "health_priorities":
        return _health_priorities_to_metsights_fields(answer)

    if qtype == "scale":
        if not isinstance(answer, dict):
            return {}
        raw_val = answer.get("value")
        unit_raw = answer.get("unit")
        if raw_val is None or unit_raw is None or str(unit_raw).strip() == "":
            return {}
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            return {}
        return {qkey: val, f"{qkey}_unit": str(unit_raw).strip()}

    if qtype == "text":
        s = str(answer).strip() if answer is not None else ""
        if not s:
            return {}
        return {qkey: s}

    if qtype == "multiple_choice":
        if not isinstance(answer, list):
            return {}

        # Change 5: if the only selection is "none", skip the field entirely.
        if qkey in NONE_CLEARS_MULTISELECT_FIELDS:
            cleaned = [str(x).strip() for x in answer if x is not None and str(x).strip() not in ("", "none")]
            if not cleaned:
                # User chose "None" — send nothing to metsights.
                return {}
            return {qkey: cleaned}

        # Change 7: fields where Metsights only accepts a single value but our DB
        # stores all the user's selections (multiple_choice).  Pick one at random
        # so every valid selection has an equal chance of being pushed.
        if qkey in RANDOM_SINGLE_FROM_MULTISELECT_FIELDS:
            seq = [
                str(x).strip()
                for x in answer
                if x is not None
                and str(x).strip() != ""
                and str(x).strip().lower() != "none"
            ]
            if not seq:
                return {}
            return {qkey: random.choice(seq)}

        seq = [
            str(x).strip()
            for x in answer
            if x is not None
            and str(x).strip() != ""
            and str(x).strip().lower() != "none"
        ]
        return {qkey: seq} if seq else {}

    if qtype == "single_choice":
        if answer is None:
            return {}

        # Change 1: daily_active_duration — our bucket option_value → metsights float+unit.
        if qkey == "daily_active_duration":
            bucket = str(answer).strip()
            mapping = DAILY_ACTIVE_DURATION_PUSH_MAP.get(bucket)
            if mapping is None:
                return {}
            mets_val, mets_unit = mapping
            return {qkey: mets_val, f"{qkey}_unit": mets_unit}

        if qkey == "iodized_salt_status":
            if isinstance(answer, bool):
                return {qkey: answer}
            low = str(answer).strip().lower()
            if low in ("true", "1", "yes"):
                return {qkey: True}
            if low in ("false", "0", "no"):
                return {qkey: False}
            return {}

        s = str(answer).strip()
        if not s:
            return {}

        # Changes 2/3/4: remap new option values to their metsights equivalents.
        field_map = CHOICE_TO_METSIGHTS_VALUE.get(qkey)
        if field_map and s in field_map:
            s = field_map[s]

        if qkey in METSIGHTS_PUSH_AS_LIST:
            return {qkey: [s]}

        return {qkey: s}

    return {}


def _metsights_fields_for_response(qdef: QuestionnaireDefinition, answer: Any) -> dict[str, Any]:
    """Map one questionnaire response using Metsights sync config when push is enabled."""
    key = (qdef.question_key or "").strip()
    if not key:
        return {}
    sync_cfg = qdef.metsights_sync or {}
    push_cfg = sync_cfg.get("push") or {}
    if push_cfg.get("enabled", False):
        return apply_push_strategy(key, answer, sync_cfg)
    return _answer_to_metsights_fields(key, str(qdef.question_type or ""), answer)


def _pick_metsights_payload_for_bases(merged: dict[str, Any], bases: frozenset[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for base in bases:
        if base in merged:
            out[base] = merged[base]
        uk = f"{base}_unit"
        if uk in merged:
            out[uk] = merged[uk]
    return out


class _FieldMeta:
    """Metadata for a single Metsights OPTIONS field."""
    __slots__ = ("valid_choices", "required", "label_to_value")

    def __init__(
        self,
        valid_choices: set[str],
        required: bool,
        label_to_value: dict[str, str] | None = None,
    ):
        self.valid_choices = valid_choices
        self.required = required
        self.label_to_value = label_to_value or {}


def _choice_label_keys(label: str) -> list[str]:
    """Normalized lookup keys for an OPTIONS choice label."""
    keys: list[str] = []
    nl = _normalize_label(label)
    if nl:
        keys.append(nl)
    fp = _label_fingerprint(label)
    if fp and fp not in keys:
        keys.append(fp)
    return keys


_BOOLEAN_CHOICE_TRUTHY = frozenset({"true", "1", "yes", "y"})
_BOOLEAN_CHOICE_FALSY = frozenset({"false", "0", "no", "n"})


def _is_boolean_choice_set(allowed: set[str]) -> bool:
    if not allowed or len(allowed) > 4:
        return False
    lowered = {str(v).strip().lower() for v in allowed if str(v).strip()}
    return bool(lowered) and lowered <= {"true", "false"}


def _resolve_boolean_choice(raw: str | bool, allowed: set[str]) -> str | None:
    """Map local true/false (or bool) to the exact Metsights OPTIONS choice code."""
    if not _is_boolean_choice_set(allowed):
        return None
    if isinstance(raw, bool):
        target = "true" if raw else "false"
    else:
        low = str(raw).strip().lower()
        if low in _BOOLEAN_CHOICE_TRUTHY:
            target = "true"
        elif low in _BOOLEAN_CHOICE_FALSY:
            target = "false"
        else:
            return None
    for choice in allowed:
        if str(choice).strip().lower() == target:
            return str(choice).strip()
    return None


def _resolve_choice_value(raw: str, meta: _FieldMeta) -> str | None:
    """Resolve a stored answer (code or display label) to a Metsights choice code."""
    sv = (raw or "").strip()
    if not sv:
        return None
    if sv in meta.valid_choices:
        return sv
    for key in _choice_label_keys(sv):
        hit = meta.label_to_value.get(key)
        if hit is not None:
            return hit
    from modules.metsights.strategies import normalize_metsights_unit_code

    unit_code = normalize_metsights_unit_code(sv)
    if unit_code is not None and unit_code in meta.valid_choices:
        return unit_code
    boolean_hit = _resolve_boolean_choice(sv, meta.valid_choices)
    if boolean_hit is not None:
        return boolean_hit
    return None


def _extract_field_metadata_from_options(options_envelope: dict[str, Any]) -> dict[str, _FieldMeta]:
    """Parse an OPTIONS response to extract valid choice values and required flag per field.

    Returns ``{field_name: _FieldMeta}`` for every field that has a ``choices``
    list (including ``child.choices`` for list fields).
    """
    result: dict[str, _FieldMeta] = {}
    actions = options_envelope.get("actions") if isinstance(options_envelope, dict) else None
    if not isinstance(actions, dict):
        return result
    for method_actions in actions.values():
        if not isinstance(method_actions, dict):
            continue
        for field_key, field_info in method_actions.items():
            if not isinstance(field_info, dict):
                continue
            required = bool(field_info.get("required", False))
            choices = field_info.get("choices")
            child = field_info.get("child")
            if isinstance(child, dict) and child.get("choices"):
                choices = child["choices"]
            if not isinstance(choices, list):
                if required:
                    if field_key not in result:
                        result[field_key] = _FieldMeta(set(), True, {})
                    else:
                        result[field_key].required = True
                continue
            valid: set[str] = set()
            label_map: dict[str, str] = {}
            for c in choices:
                if isinstance(c, dict):
                    v = c.get("value")
                    if v is None:
                        continue
                    code = str(v).strip()
                    if not code:
                        continue
                    valid.add(code)
                    lab = c.get("label") or c.get("display_name") or c.get("name")
                    if lab is not None and str(lab).strip():
                        for key in _choice_label_keys(str(lab)):
                            label_map.setdefault(key, code)
                else:
                    valid.add(str(c).strip())
            if valid:
                if field_key not in result:
                    result[field_key] = _FieldMeta(valid, required, label_map)
                else:
                    result[field_key].valid_choices |= valid
                    result[field_key].required = result[field_key].required or required
                    for k, v in label_map.items():
                        result[field_key].label_to_value.setdefault(k, v)
    return result


def _validate_payload_against_options(
    payload: dict[str, Any],
    field_meta: dict[str, _FieldMeta],
) -> dict[str, Any]:
    """Remove or remap fields whose values are not in valid Metsights choices.

    Prefers resolving display labels via OPTIONS choice labels. Numeric codes that
    are slightly off may fall back to the closest valid choice for required fields.
    Unmapped non-numeric labels are dropped (never blindly rewritten to ``\"0\"``).
    """
    cleaned: dict[str, Any] = {}
    for key, value in payload.items():
        if key in _METADATA_FIELDS:
            continue
        meta = field_meta.get(key)
        if meta is None:
            # Still normalize known unit labels on ``*_unit`` fields.
            if key.endswith("_unit") and not isinstance(value, (list, dict, bool)):
                from modules.metsights.strategies import normalize_metsights_unit_code

                unit_code = normalize_metsights_unit_code(str(value))
                cleaned[key] = unit_code if unit_code is not None else value
            else:
                cleaned[key] = value
            continue
        allowed = meta.valid_choices
        if not allowed:
            # Scale / numeric fields are often required in OPTIONS but have no choices list.
            cleaned[key] = value
            continue
        if isinstance(value, list):
            filtered: list[Any] = []
            for item in value:
                resolved = _resolve_choice_value(str(item).strip(), meta)
                if resolved is not None:
                    filtered.append(resolved)
            cleaned[key] = filtered
        elif isinstance(value, bool):
            resolved_bool = _resolve_boolean_choice(value, allowed)
            if resolved_bool is not None:
                cleaned[key] = resolved_bool
                continue
            bool_str = "true" if value else "false"
            if bool_str in allowed:
                cleaned[key] = bool_str
            elif str(value) in allowed:
                cleaned[key] = value
            else:
                logger.warning("Skipping field %s: bool value %r not in valid choices", key, value)
        else:
            sv = str(value).strip()
            resolved = _resolve_choice_value(sv, meta)
            if resolved is not None:
                if resolved != sv:
                    logger.info("Resolved field %s label %r -> %r", key, sv, resolved)
                cleaned[key] = resolved
            elif meta.required and sv.isdigit():
                fallback = _find_closest_choice(sv, allowed)
                logger.warning("Remapping required field %s: %r -> %r (closest valid)", key, sv, fallback)
                cleaned[key] = fallback
            else:
                logger.warning("Skipping field %s: value %r not in valid choices %s", key, sv, allowed)
    return cleaned


def _find_closest_choice(invalid_value: str, allowed: set[str]) -> str:
    """Pick the numerically closest valid choice, falling back to the first sorted value."""
    try:
        target = int(invalid_value)
    except (ValueError, TypeError):
        return sorted(allowed)[0]
    best: str | None = None
    best_dist = float("inf")
    for v in sorted(allowed):
        try:
            dist = abs(int(v) - target)
        except (ValueError, TypeError):
            continue
        if dist < best_dist:
            best_dist = dist
            best = v
    return best if best is not None else sorted(allowed)[0]


def _normalize_metsights_type_code(record_row: dict[str, Any]) -> str | None:
    subscription = record_row.get("subscription")
    if isinstance(subscription, dict):
        assessment = subscription.get("assessment")
        if isinstance(assessment, dict):
            nested_code = str(assessment.get("assessment_type_code") or "").strip()
            if nested_code in ("1", "2", "7"):
                return nested_code
            nested_name = str(assessment.get("assessment_type") or assessment.get("name") or "").strip()
            if nested_name:
                low = nested_name.lower()
                if "fitprint" in low or "fitness print" in low:
                    return "7"
                if "pro" in low:
                    return "2"
                if "basic" in low or "essentials" in low:
                    return "1"
    code = str(record_row.get("assessment_code") or "").strip().upper()
    if code in _ASSESSMENT_CODE_TO_TYPE_CODE:
        return _ASSESSMENT_CODE_TO_TYPE_CODE[code]
    at = str(record_row.get("assessment_type") or "").strip()
    if at in ("1", "2", "7"):
        return at
    low = at.lower()
    if "fitprint" in low or "fitness print" in low or "my_fitness" in low:
        return "7"
    if "met pro" in low or "metsights pro" in low:
        return "2"
    if "basic" in low:
        return "1"
    return None


def _parse_iso_date(raw: Any) -> date:
    if raw is None:
        return date.today()
    s = str(raw).strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return date.today()


def _normalize_label(s: str) -> str:
    t = (s or "").strip().lower()
    t = t.replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", t)


def _label_fingerprint(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _normalize_label(s))


def _merge_choices_into(target: dict[str, dict[str, str]], field_key: str, choices_raw: Any) -> None:
    fk = (field_key or "").strip()
    if not fk or choices_raw is None:
        return
    bucket = target.setdefault(fk, {})
    if isinstance(choices_raw, dict):
        for code, lab in choices_raw.items():
            bucket[str(code).strip()] = str(lab).strip() if lab is not None else ""
        return
    if isinstance(choices_raw, list):
        for item in choices_raw:
            if not isinstance(item, dict):
                continue
            c = item.get("value")
            if c is None:
                c = item.get("code") or item.get("id")
            lab = item.get("label") or item.get("display_name") or item.get("name")
            if c is None:
                continue
            bucket[str(c).strip()] = str(lab).strip() if lab is not None else ""


def _build_field_choice_maps(options_envelope: dict[str, Any]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    data = options_envelope.get("data") if isinstance(options_envelope, dict) else None
    if not isinstance(data, dict):
        return out
    qc = data.get("questions_config")
    if isinstance(qc, list):
        for item in qc:
            if not isinstance(item, dict):
                continue
            key = str(
                item.get("key") or item.get("field") or item.get("name") or item.get("question_key") or ""
            ).strip()
            if key:
                _merge_choices_into(out, key, item.get("choices") or item.get("options"))
    for k, v in data.items():
        if k in _METADATA_FIELDS or not isinstance(v, dict):
            continue
        ch = v.get("choices") or v.get("options")
        if ch is not None:
            _merge_choices_into(out, str(k).strip(), ch)
    return out


def _option_value_display_pairs(db_options: Any) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for o in db_options:
        ov = getattr(o, "option_value", None)
        if ov is None:
            continue
        dn = getattr(o, "display_name", None)
        rows.append((str(ov), str(dn or "")))
    return rows


def _match_option_value_for_label(label: str, db_options: Any) -> str | None:
    nl = _normalize_label(label)
    if not nl:
        return None
    fl = _label_fingerprint(label)
    best: str | None = None
    for ov, dn in _option_value_display_pairs(db_options):
        nv = _normalize_label(ov)
        nd = _normalize_label(dn)
        if nl == nv or nl == nd:
            return ov
        if fl and fl == _label_fingerprint(dn):
            return ov
        if nd and (nl in nd or nd in nl):
            best = ov
    return best


def _map_metsights_choice_to_option_value(
    *,
    raw_code: Any,
    code_to_label: dict[str, str],
    db_options: Any,
) -> str | None:
    if raw_code is None:
        return None
    code_s = str(raw_code).strip()
    if not code_s:
        return None
    for ov, _dn in _option_value_display_pairs(db_options):
        if _normalize_label(ov) == _normalize_label(code_s):
            return ov
    label = code_to_label.get(code_s)
    if label:
        hit = _match_option_value_for_label(str(label), db_options)
        if hit:
            return hit
    return _match_option_value_for_label(code_s, db_options)


_CHOICE_QUESTION_TYPES = frozenset({"single_choice", "multiple_choice"})


def _normalize_pulled_choice_answer(
    answer: Any,
    *,
    question_type: str | None,
    db_options: Any,
    code_to_label: dict[str, str] | None = None,
) -> tuple[Any | None, str | None]:
    """Map pulled choice answers to local ``option_value`` codes.

    Returns ``(normalized_answer, skip_reason)``. ``skip_reason`` is ``None`` when
    the answer is kept (non-choice types are returned unchanged).
    """
    qtype = _question_type_for_submit(question_type)
    if qtype not in _CHOICE_QUESTION_TYPES:
        return answer, None

    code_map = code_to_label or {}
    if qtype == "multiple_choice":
        seq = answer if isinstance(answer, list) else [answer]
        mapped: list[str] = []
        for item in seq:
            if item is None or str(item).strip() == "":
                continue
            mv = _map_metsights_choice_to_option_value(
                raw_code=item,
                code_to_label=code_map,
                db_options=db_options,
            )
            if mv is None:
                return None, f"unmappable:{item!r}"
            if mv not in mapped:
                mapped.append(mv)
        if not mapped:
            return None, "empty_after_map"
        return mapped, None

    mv = _map_metsights_choice_to_option_value(
        raw_code=answer,
        code_to_label=code_map,
        db_options=db_options,
    )
    if mv is None:
        return None, f"unmappable:{answer!r}"
    return mv, None


def _pick_scale_unit_string(canonical_candidate: str | None, db_unit_options: Any) -> str | None:
    if not canonical_candidate:
        return None
    nc = _normalize_label(canonical_candidate)
    for ov, _dn in _option_value_display_pairs(db_unit_options):
        if _normalize_label(ov) == nc:
            return ov
    return None


def _scale_answer_mapped(
    field: str,
    payload: dict[str, Any],
    value: Any,
    choice_maps: dict[str, dict[str, str]],
    db_unit_options: Any,
) -> dict[str, Any] | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    unit_key = f"{field}_unit"
    unit_raw = payload.get(unit_key)
    if unit_raw is None:
        return None
    ukey = str(unit_raw).strip()
    unit_codes = choice_maps.get(unit_key) or {}
    canonical = _METSIGHTS_UNIT_CODE_TO_DB_OPTION.get((field, ukey))
    if canonical is None:
        canonical = _METSIGHTS_UNIT_CODE_TO_DB_OPTION.get((field, ukey.lower()))
    if canonical is None:
        ulab = unit_codes.get(ukey)
        if ulab:
            picked = _match_option_value_for_label(str(ulab), db_unit_options)
            if picked:
                canonical = picked
    if canonical is None:
        canonical = _map_metsights_choice_to_option_value(
            raw_code=ukey,
            code_to_label=unit_codes,
            db_options=db_unit_options,
        )
    final_unit = _pick_scale_unit_string(canonical, db_unit_options)
    if final_unit is None:
        return None
    return {"value": float(value), "unit": final_unit}


def _resources_for_assessment_type(type_code: str) -> list[str]:
    tc = (type_code or "").strip()
    if tc in ("1", "2"):
        return [
            "diet-lifestyle-parameters",
            "physical-measurement",
            "vitals",
            BLOOD_PARAMETER_CATEGORY_KEY,
            ADVANCED_BLOOD_PARAMETER_CATEGORY_KEY,
        ]
    if tc == "7":
        return ["fitness-parameters"]
    return []


_ASSESSMENT_TYPE_LABELS: dict[str, str] = {
    "1": "Metsights Basic",
    "2": "Metsights Pro",
    "7": "FitPrint Full",
}

# Scale / free-text fields may not expose ``choices`` in OPTIONS; keep explicit fallbacks.
_FALLBACK_REQUIRED_FIELDS_BY_CATEGORY: dict[str, frozenset[str]] = {
    "fitness-parameters": frozenset({"height", "weight", "waist_circumference"}),
    "physical-measurement": frozenset({"height", "weight"}),
}


def _validate_category_for_assessment_type(*, type_code: str, category_key: str) -> None:
    """Ensure the Metsights category is valid for the record's assessment type."""
    allowed = _resources_for_assessment_type(type_code)
    if category_key in allowed:
        return
    type_label = _ASSESSMENT_TYPE_LABELS.get(type_code, f"type {type_code}")
    if type_code == "7":
        hint = (
            f"'{category_key}' must be submitted on your Metsights Basic/Pro assessment, "
            "not FitPrint Full. FitPrint only accepts 'fitness-parameters'."
        )
    elif type_code in ("1", "2"):
        hint = (
            f"'{category_key}' is not available on {type_label}. "
            f"Allowed categories: {', '.join(allowed)}."
        )
    else:
        hint = f"Category '{category_key}' is not supported for assessment type {type_code!r}."
    raise AppError(status_code=422, error_code="INVALID_STATE", message=hint)


def _validate_required_metsights_fields(
    payload: dict[str, Any],
    field_meta: dict[str, _FieldMeta],
    *,
    category_key: str,
) -> None:
    """Reject pushes that omit Metsights-required fields (before calling the external API)."""
    required: set[str] = set(_FALLBACK_REQUIRED_FIELDS_BY_CATEGORY.get(category_key, frozenset()))
    for field_name, meta in field_meta.items():
        if meta.required and not field_name.endswith("_unit"):
            required.add(field_name)

    missing = sorted(
        field_name
        for field_name in required
        if payload.get(field_name) is None or payload.get(field_name) == ""
    )
    if not missing:
        return

    if category_key == "fitness-parameters":
        detail = " Complete anthropometry (height, weight, waist circumference) in the questionnaire first."
    elif category_key == "physical-measurement":
        detail = " Complete height and weight in the questionnaire first."
    else:
        detail = ""
    raise AppError(
        status_code=422,
        error_code="INVALID_INPUT",
        message=f"Missing required fields for {category_key}: {', '.join(missing)}.{detail}",
    )


# Record detail nests each module under these keys. Blood hormones are part of
# ``blood_parameter``; there is no separate advanced-blood module.
_RESOURCE_TO_DETAIL_FIELD: dict[str, str] = {
    "physical-measurement": "physical_measurement",
    "vitals": "vital_parameter",
    "diet-lifestyle-parameters": "diet_lifestyle_parameter",
    "fitness-parameters": "fitness_parameter",
    BLOOD_PARAMETER_CATEGORY_KEY: BLOOD_PARAMETER_DETAIL_FIELD,
    ADVANCED_BLOOD_PARAMETER_CATEGORY_KEY: BLOOD_PARAMETER_DETAIL_FIELD,
}


class MetsightsSyncService:
    def __init__(
        self,
        *,
        metsights_service: MetsightsService,
        users_repository: UsersRepository,
        engagements_service: EngagementsService,
        assessments_service: AssessmentsService,
        platform_settings_service: PlatformSettingsService,
        questionnaire_repository: QuestionnaireRepository,
    ):
        self._metsights = metsights_service
        self._users = users_repository
        self._engagements = engagements_service
        self._assessments = assessments_service
        self._platform = platform_settings_service
        self._questionnaire = questionnaire_repository

    def _ensure_sync_access(self, *, current_user_id: int, target_user_id: int, employee_ok: bool) -> None:
        if int(target_user_id) == int(current_user_id):
            return
        if employee_ok:
            return
        raise AppError(
            status_code=403,
            error_code="FORBIDDEN",
            message="You do not have permission to perform this action",
        )

    @staticmethod
    def _push_placeholder_url(*, record_id: str | None = None, resource: str = "push") -> str:
        mrid = (record_id or "unknown").strip() or "unknown"
        return metsights_api_url(f"records/{mrid}/{resource}")

    async def _create_pending_sync_log(
        self,
        db: AsyncSession,
        *,
        engagement_id: int | None,
        user_id: int | None,
        api_url: str,
        request_payload: dict | None = None,
    ) -> IntegrationSyncLog:
        audit_repo = AuditRepository()
        return await audit_repo.create_sync_log(
            db,
            IntegrationSyncLog(
                engagement_id=engagement_id,
                user_id=user_id,
                provider="metsights",
                api_endpoint_url=api_url,
                request_payload=request_payload,
                status="pending",
            ),
        )

    async def _finalize_sync_log(
        self,
        db: AsyncSession,
        *,
        sync_log_id: int,
        status: str,
        response_payload: dict | None = None,
        error_message: str | None = None,
        persist: bool = False,
    ) -> None:
        audit_repo = AuditRepository()
        await audit_repo.update_sync_log_status(
            db,
            sync_log_id=sync_log_id,
            status=status,
            response_payload=response_payload,
            error_message=error_message,
        )
        if persist:
            await db.commit()

    async def _log_skipped_metsights_sync(
        self,
        db: AsyncSession,
        *,
        engagement_id: int | None,
        user_id: int | None,
        api_url: str,
        reason: str,
        request_payload: dict | None = None,
    ) -> None:
        audit_repo = AuditRepository()
        await audit_repo.create_sync_log(
            db,
            IntegrationSyncLog(
                engagement_id=engagement_id,
                user_id=user_id,
                provider="metsights",
                api_endpoint_url=api_url,
                request_payload=request_payload,
                response_payload={"skipped": True, "reason": reason},
                status="skipped",
            ),
        )

    async def log_skipped_push(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        user_id: int,
        reason: str,
        assessment_instance_id: int | None = None,
    ) -> None:
        """Log a skipped bulk/employee push attempt (no Metsights API call)."""
        response_payload: dict[str, Any] = {"skipped": True, "reason": reason}
        if assessment_instance_id is not None:
            response_payload["assessment_instance_id"] = assessment_instance_id
        audit_repo = AuditRepository()
        await audit_repo.create_sync_log(
            db,
            IntegrationSyncLog(
                engagement_id=engagement_id,
                user_id=user_id,
                provider="metsights",
                api_endpoint_url=self._push_placeholder_url(),
                response_payload=response_payload,
                status="skipped",
            ),
        )

    async def sync_completed_metsights_records(
        self,
        db: AsyncSession,
        *,
        target_user_id: int,
        current_user_id: int,
        employee_ok: bool,
        engagement_code: str | None,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> dict[str, Any]:
        self._ensure_sync_access(
            current_user_id=current_user_id,
            target_user_id=target_user_id,
            employee_ok=employee_ok,
        )

        user = await self._users.get_user_by_id(db, target_user_id)
        if user is None:
            raise AppError(status_code=404, error_code="USER_NOT_FOUND", message="User does not exist")

        profile_id = (user.metsights_profile_id or "").strip()
        if not profile_id:
            raise AppError(
                status_code=422,
                error_code="METSIGHTS_PROFILE_REQUIRED",
                message="User has no Metsights profile id; complete profile sync first",
            )

        raw_list = await self._metsights.list_profile_records(profile_id=profile_id, completed="1")
        if not isinstance(raw_list, list):
            raw_list = []

        fixed_engagement = None
        if engagement_code and str(engagement_code).strip():
            fixed_engagement = await self._engagements.get_by_code(db, str(engagement_code).strip())
            if fixed_engagement is None:
                raise AppError(status_code=404, error_code="ENGAGEMENT_NOT_FOUND", message="Engagement does not exist")

        created: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []

        default_slot = time(10, 0)

        for row in raw_list:
            if not isinstance(row, dict):
                continue
            mrid = str(row.get("id") or "").strip()
            if not mrid:
                errors.append({"record": row, "reason": "missing record id"})
                continue

            type_code = _normalize_metsights_type_code(row)
            if not type_code:
                skipped.append({"metsights_record_id": mrid, "reason": "unknown assessment type"})
                continue

            package = await self._assessments.get_package_by_assessment_type_code(
                db,
                assessment_type_code=type_code,
            )
            if package is None:
                skipped.append({"metsights_record_id": mrid, "reason": f"no active package for type {type_code}"})
                continue

            existing = await self._assessments.get_instance_by_metsights_record_id(db, metsights_record_id=mrid)
            if existing is not None:
                skipped.append({"metsights_record_id": mrid, "reason": "already imported"})
                continue

            engagement = fixed_engagement
            if engagement is None:
                eng_date = _parse_iso_date(row.get("date"))
                ap_id = int(package.package_id)
                try:
                    _ap, diag_id = await self._platform.resolve_b2c_default_package_ids(db)
                    default_diag = int(diag_id)
                except Exception:
                    default_diag = 1
                default_diag = await _resolve_active_diagnostic_package_id(db, default_diag)
                await self._platform.ensure_active_b2c_packages(db, ap_id, default_diag)
                from sqlalchemy import select as _sel
                _et_result = await db.execute(_sel(EngagementType.id).where(EngagementType.code == "bio_ai"))
                _bio_ai_id = _et_result.scalar_one_or_none()
                engagement = await self._engagements.create_b2c_engagement(
                    db,
                    user_first_name=user.first_name,
                    engagement_date=eng_date,
                    city=user.city,
                    assessment_package_id=ap_id,
                    diagnostic_package_id=default_diag,
                    engagement_type=_bio_ai_id,
                    address=user.address,
                    pincode=user.pin_code,
                    state=getattr(user, "state", None),
                    country=getattr(user, "country", None),
                )
            else:
                if engagement.assessment_package_id is None or int(engagement.assessment_package_id) != int(package.package_id):
                    skipped.append(
                        {
                            "metsights_record_id": mrid,
                            "reason": "engagement package does not match record assessment type",
                        }
                    )
                    continue

            if not await self._engagements.user_has_slot_for_engagement(
                db, user_id=target_user_id, engagement_id=engagement.engagement_id
            ):
                eng_date = _parse_iso_date(row.get("date"))
                try:
                    await self._engagements.enroll_user_in_engagement(
                        db,
                        engagement=engagement,
                        user_id=target_user_id,
                        engagement_date=eng_date,
                        slot_start_time=default_slot
                    )
                except AppError as exc:
                    errors.append({"metsights_record_id": mrid, "reason": str(exc.message)})
                    continue
                except Exception as exc:
                    logger.exception("enroll failed for metsights sync")
                    errors.append({"metsights_record_id": mrid, "reason": str(exc)})
                    continue

                target_user = await self._users.get_user_by_id(db, target_user_id)
                if target_user is not None:
                    await self._engagements.notify_onboarding_assistants_after_enrollment(
                        db,
                        engagement=engagement,
                        user=target_user,
                        source=engagement.engagement_code or "metsights-sync",
                        collection_date=eng_date.isoformat(),
                        collection_time=default_slot.isoformat(),
                    )

            ms_complete = bool(row.get("is_complete"))

            try:
                instance = await self._assessments.create_instance_for_metsights_record(
                    db,
                    user_id=target_user_id,
                    engagement_id=engagement.engagement_id,
                    package_id=int(package.package_id),
                    metsights_record_id=mrid,
                    metsights_is_complete=ms_complete,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    endpoint=endpoint,
                )
            except AppError as exc:
                errors.append({"metsights_record_id": mrid, "reason": str(exc.message)})
                continue
            except Exception as exc:
                logger.exception("create_instance_for_metsights_record failed")
                errors.append({"metsights_record_id": mrid, "reason": str(exc)})
                continue

            created.append(
                {
                    "metsights_record_id": mrid,
                    "assessment_instance_id": instance.assessment_instance_id,
                    "engagement_id": engagement.engagement_id,
                }
            )

        return {"created": created, "skipped": skipped, "errors": errors}

    async def import_questionnaire_answers_for_instance(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
        current_user_id: int,
        employee_ok: bool,
    ) -> dict[str, Any]:
        row = await self._assessments.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)
        if row is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")

        instance = row
        self._ensure_sync_access(
            current_user_id=current_user_id,
            target_user_id=int(instance.user_id),
            employee_ok=employee_ok,
        )

        mrid = (instance.metsights_record_id or "").strip()
        if not mrid:
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message="Assessment instance has no Metsights record id",
            )

        package = await self._assessments.get_package_by_id(db, int(instance.package_id))
        if package is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_PACKAGE_NOT_FOUND", message="Assessment package not found")

        type_code = (package.assessment_type_code or "").strip()
        resources = _resources_for_assessment_type(type_code)
        if not resources:
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message=f"No Metsights questionnaire resources mapped for assessment type {type_code!r}",
            )

        engagement_id = int(instance.engagement_id) if instance.engagement_id else None
        participant_user_id = int(instance.user_id)
        package_id = int(instance.package_id)

        imported = 0
        skipped_questions: list[str] = []
        record_detail_cache: dict[str, Any] | None = None
        record_detail_fetched = False

        async def _get_record_detail_cached() -> dict[str, Any] | None:
            nonlocal record_detail_cache, record_detail_fetched
            if record_detail_fetched:
                return record_detail_cache
            record_detail_fetched = True
            try:
                detail = await self._metsights.get_record_detail(record_id=mrid)
            except AppError:
                record_detail_cache = None
                return None
            record_detail_cache = detail if isinstance(detail, dict) else None
            return record_detail_cache

        async def _ingest_payload(
            resource: str,
            payload: dict[str, Any],
            choice_maps: dict[str, dict[str, str]],
        ) -> int:
            nonlocal imported
            resource_imported = 0
            for field_name, raw_val in payload.items():
                if field_name in _METADATA_FIELDS:
                    continue
                if str(field_name).endswith("_unit"):
                    continue
                if raw_val is None:
                    continue
                if raw_val == []:
                    continue

                qdef = await self._questionnaire.get_definition_by_key(db, question_key=str(field_name))
                if qdef is None:
                    skipped_questions.append(f"{resource}.{field_name}")
                    continue

                resolved_cat_ids = await self._questionnaire.resolve_category_ids_for_question(
                    db,
                    question_id=int(qdef.question_id),
                    package_id=package_id,
                )
                if not resolved_cat_ids:
                    skipped_questions.append(f"{resource}.{field_name}.no_category")
                    continue

                qtype = (qdef.question_type or "").strip().lower()
                qtype = {"multi_choice": "multiple_choice"}.get(qtype, qtype)
                db_opts = await self._questionnaire.list_options_for_question(db, question_id=int(qdef.question_id))

                answer: Any = None

                if qtype == "scale":
                    answer = _scale_answer_mapped(str(field_name), payload, raw_val, choice_maps, db_opts)
                    if answer is None:
                        skipped_questions.append(f"{resource}.{field_name}")
                        continue
                elif qtype == "single_choice" and field_name in SCALE_TO_CHOICE_CONVERTERS and isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                    # Field was previously a scale type in metsights but is now a
                    # single_choice in our DB.  Use the converter from the config.
                    unit_key = f"{field_name}_unit"
                    unit_raw = payload.get(unit_key, "0")
                    converted = SCALE_TO_CHOICE_CONVERTERS[field_name](float(raw_val), str(unit_raw).strip())
                    if converted is None:
                        skipped_questions.append(f"{resource}.{field_name}:no_bucket")
                        continue
                    answer = converted
                elif qtype == "text":
                    answer = str(raw_val).strip() if raw_val is not None else None
                    if not answer:
                        continue
                elif qtype == "multiple_choice":
                    seq = raw_val if isinstance(raw_val, list) else [raw_val]
                    code_map = choice_maps.get(str(field_name)) or {}
                    mapped: list[str] = []
                    bad = False
                    for item in seq:
                        if item is None or str(item).strip() == "":
                            continue
                        mv = _map_metsights_choice_to_option_value(
                            raw_code=item,
                            code_to_label=code_map,
                            db_options=db_opts,
                        )
                        if mv is None:
                            skipped_questions.append(f"{resource}.{field_name}:{item!r}")
                            bad = True
                            break
                        if mv not in mapped:
                            mapped.append(mv)
                    if bad or not mapped:
                        continue
                    answer = mapped
                elif qtype == "single_choice":
                    code_map = choice_maps.get(str(field_name)) or {}
                    mv = _map_metsights_choice_to_option_value(
                        raw_code=raw_val,
                        code_to_label=code_map,
                        db_options=db_opts,
                    )
                    if mv is None:
                        skipped_questions.append(f"{resource}.{field_name}:{raw_val!r}")
                        continue
                    answer = mv
                else:
                    skipped_questions.append(f"{resource}.{field_name}.type={qtype}")
                    continue

                existing = await self._questionnaire.get_response_by_instance_and_question_id(
                    db,
                    assessment_instance_id=assessment_instance_id,
                    question_id=int(qdef.question_id),
                )
                if existing is not None:
                    existing.answer = answer
                    existing.category_ids = resolved_cat_ids
                    await self._questionnaire.update_response(db, existing)
                else:
                    await self._questionnaire.create_response(
                        db,
                        QuestionnaireResponse(
                            assessment_instance_id=assessment_instance_id,
                            question_id=int(qdef.question_id),
                            category_ids=resolved_cat_ids,
                            answer=answer,
                        ),
                    )
                imported += 1
                resource_imported += 1
            return resource_imported

        def _payload_has_answer(payload: dict[str, Any]) -> bool:
            for fn, rv in payload.items():
                if fn in _METADATA_FIELDS or str(fn).endswith("_unit"):
                    continue
                if rv is None or rv == [] or rv == "":
                    continue
                return True
            return False

        for resource in resources:
            api_resource = _CATEGORY_KEY_TO_API_PATH.get(resource, resource)
            api_url = metsights_api_url(f"records/{mrid}/{api_resource}")
            await release_request_transaction(db)
            sync_log_id = await persist_integration_sync_log_isolated(
                provider="metsights",
                api_url=api_url,
                engagement_id=engagement_id,
                user_id=participant_user_id,
            )

            try:
                payload = await self._metsights.get_record_subresource_or_none(
                    record_id=mrid,
                    resource=api_resource,
                )
                source = resource

                # Fallback: Metsights returns 405 for GET on some sub-resources
                # (e.g. ``/fitness-parameters/`` and ``/vitals/``). Read the same data
                # from the record detail envelope in that case, or when the sub-resource
                # simply has no usable answers yet (e.g. FitPrint records always go here
                # because their fitness parameters are only exposed via record detail).
                if not isinstance(payload, dict) or not _payload_has_answer(payload):
                    detail = await _get_record_detail_cached()
                    if isinstance(detail, dict):
                        nested_key = _RESOURCE_TO_DETAIL_FIELD.get(resource)
                        nested = detail.get(nested_key) if nested_key else None
                        if isinstance(nested, dict) and _payload_has_answer(nested):
                            payload = nested
                            source = f"record_detail.{nested_key}"

                if not isinstance(payload, dict) or not _payload_has_answer(payload):
                    await finalize_integration_sync_log_isolated(
                        sync_log_id=sync_log_id,
                        status="skipped",
                        response_payload={"skipped": True, "reason": "no_ingestable_data"},
                    )
                    continue

                skipped_before = len(skipped_questions)
                opt_env = await self._metsights.options_record_subresource(
                    record_id=mrid,
                    resource=api_resource,
                )
                choice_maps = _build_field_choice_maps(opt_env if isinstance(opt_env, dict) else {})
                resource_imported = await _ingest_payload(source, payload, choice_maps)
                resource_skipped = skipped_questions[skipped_before:]
                await finalize_integration_sync_log_isolated(
                    sync_log_id=sync_log_id,
                    status="success",
                    response_payload={"imported": resource_imported, "skipped": resource_skipped},
                )
            except Exception as exc:
                await finalize_integration_sync_log_isolated(
                    sync_log_id=sync_log_id,
                    status="failed",
                    error_message=str(exc),
                )
                raise

        return {
            "assessment_instance_id": assessment_instance_id,
            "metsights_record_id": mrid,
            "responses_upserted": imported,
            "skipped_categories": [],
            "skipped_questions": skipped_questions,
        }

    async def _find_fitprint_instance_for_user_engagement(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        engagement_id: int,
    ) -> AssessmentInstance | None:
        """Return the user's FitPrint (type ``7``) instance in an engagement, if any."""

        instances = await self._assessments.list_instances_for_engagement(db, engagement_id=int(engagement_id))
        for inst in instances:
            if int(inst.user_id) != int(user_id):
                continue
            package = await self._assessments.get_package_by_id(db, int(inst.package_id))
            if package is None or (package.assessment_type_code or "").strip() != "7":
                continue
            if (inst.metsights_record_id or "").strip():
                return inst
        return None

    async def _patch_metsights_sections(
        self,
        *,
        db: AsyncSession,
        engagement_id: int | None,
        user_id: int | None,
        record_id: str,
        type_code: str,
        merged: dict[str, Any],
        mark_complete: bool,
        options_cache: dict[str, dict[str, _FieldMeta]] | None,
        patched: list[str],
        skipped_sections: list[str],
        section_errors: list[str] | None = None,
        categories: list[str] | None = None,
        complete_resources: set[str] | None = None,
    ) -> None:
        """Push merged questionnaire fields to Metsights sub-resources for one record.

        When *categories* is set, only those resource keys are patched.
        When *complete_resources* is set, ``is_complete`` is sent only for those resources
        (the ones whose local category is complete); ``None`` keeps the submit-path behaviour.
        """

        mrid = (record_id or "").strip()
        if not mrid:
            return

        allowed = set(categories) if categories is not None else None

        async def _patch_section(resource: str, body: dict[str, Any]) -> None:
            if allowed is not None and resource not in allowed:
                return
            api_resource = _CATEGORY_KEY_TO_API_PATH.get(resource, resource)
            api_url = metsights_api_url(f"records/{mrid}/{api_resource}")
            payload = {k: v for k, v in body.items() if k not in _METADATA_FIELDS}
            if not payload:
                logger.info(
                    "Skipping Metsights %s for record %s: empty payload (no matching questionnaire keys)",
                    resource,
                    mrid,
                )
                skipped_sections.append(resource)
                await self._log_skipped_metsights_sync(
                    db,
                    engagement_id=engagement_id,
                    user_id=user_id,
                    api_url=api_url,
                    reason="empty_payload",
                )
                return
            await release_request_transaction(db)
            field_meta = await self._fetch_field_metadata_for_resource(mrid, api_resource, cache=options_cache)
            if field_meta:
                payload = _validate_payload_against_options(payload, field_meta)
                if not payload:
                    logger.warning(
                        "Metsights %s for record %s: all fields invalid after validation",
                        resource,
                        mrid,
                    )
                    skipped_sections.append(resource)
                    if section_errors is not None:
                        section_errors.append(resource)
                    await self._log_skipped_metsights_sync(
                        db,
                        engagement_id=engagement_id,
                        user_id=user_id,
                        api_url=api_url,
                        reason="all_fields_invalid",
                    )
                    return
            payload = _prepare_anthropometry_payload(payload)
            if (
                mark_complete
                and resource in _METSIGHTS_QUESTIONNAIRE_RESOURCES
                and (complete_resources is None or resource in complete_resources)
            ):
                payload["is_complete"] = True
            # Field names only: the values are participant health data.
            logger.info("Pushing to Metsights %s for record %s: fields=%s", resource, mrid, sorted(payload))

            sync_log_id = await persist_integration_sync_log_isolated(
                provider="metsights",
                api_url=api_url,
                engagement_id=engagement_id,
                user_id=user_id,
                request_payload=dict(payload),
            )
            try:
                await self._metsights.upsert_record_subresource(
                    record_id=mrid,
                    resource=api_resource,
                    body=payload,
                )
                patched.append(resource)
                await finalize_integration_sync_log_isolated(
                    sync_log_id=sync_log_id,
                    status="success",
                    response_payload={"pushed": True},
                )
            except Exception as exc:
                await finalize_integration_sync_log_isolated(
                    sync_log_id=sync_log_id,
                    status="failed",
                    error_message=str(exc),
                )
                logger.warning(
                    "Metsights push %s for record %s failed: %s (fields=%s)",
                    resource,
                    mrid,
                    exc,
                    sorted(payload),
                )
                if section_errors is not None:
                    section_errors.append(resource)
                else:
                    raise

        tc = (type_code or "").strip()
        if tc in ("1", "2"):
            phys = _pick_metsights_payload_for_bases(merged, _METSIGHTS_SUBMIT_PHYSICAL_KEYS)
            vit = _pick_metsights_payload_for_bases(merged, _METSIGHTS_SUBMIT_VITALS_KEYS)
            diet = _pick_metsights_payload_for_bases(merged, _METSIGHTS_SUBMIT_DIET_LIFESTYLE_KEYS)
            blood = _pick_metsights_payload_for_bases(merged, _METSIGHTS_SUBMIT_BLOOD_KEYS)
            advanced_blood = _pick_metsights_payload_for_bases(merged, _METSIGHTS_SUBMIT_ADVANCED_BLOOD_KEYS)
            await _patch_section("physical-measurement", phys)
            await _patch_section("vitals", vit)
            await _patch_section("diet-lifestyle-parameters", diet)
            await _patch_section(BLOOD_PARAMETER_CATEGORY_KEY, blood)
            await _patch_section(ADVANCED_BLOOD_PARAMETER_CATEGORY_KEY, advanced_blood)
        elif tc == "7":
            bases = (
                _METSIGHTS_SUBMIT_PHYSICAL_KEYS
                | _METSIGHTS_SUBMIT_DIET_LIFESTYLE_KEYS
                | _METSIGHTS_SUBMIT_FITNESS_ONLY_KEYS
            )
            fit = _pick_metsights_payload_for_bases(merged, bases)
            await _patch_section("fitness-parameters", fit)

    async def _fetch_field_metadata_for_resource(
        self,
        record_id: str,
        resource: str,
        cache: dict[str, dict[str, _FieldMeta]] | None = None,
    ) -> dict[str, _FieldMeta]:
        """Fetch OPTIONS for a Metsights resource and return field metadata.

        When *cache* is provided, the result is stored under ``resource`` and
        reused on subsequent calls with the same *resource* key.  This avoids
        redundant OPTIONS calls when pushing multiple participants.
        """
        if cache is not None and resource in cache:
            return cache[resource]
        try:
            opts = await self._metsights.options_record_subresource(record_id=record_id, resource=resource)
            result = _extract_field_metadata_from_options(opts)
        except Exception:
            result = {}
        if cache is not None:
            cache[resource] = result
        return result

    async def push_questionnaire_to_metsights_for_submit(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
        current_user_id: int,
        source_assessment_instance_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """POST or PATCH Metsights record subresources from local ``questionnaire_responses`` (submit path).

        When *source_assessment_instance_ids* is provided, responses are aggregated
        from all listed instances (order matters -- later entries win on duplicate
        question keys).  The target instance's ``metsights_record_id`` and package
        type determine *where* the data is pushed.
        """

        instance = await self._assessments.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)
        if instance is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")
        if int(instance.user_id) != int(current_user_id):
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action",
            )

        mrid = (instance.metsights_record_id or "").strip()
        package = await self._assessments.get_package_by_id(db, int(instance.package_id))
        if package is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_PACKAGE_NOT_FOUND", message="Assessment package not found")

        type_code = (package.assessment_type_code or "").strip()
        if type_code not in ("1", "2", "7"):
            return {"pushed": False, "reason": "assessment_type_has_no_metsights_questionnaire_resources"}

        if not mrid:
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message="Assessment has no Metsights record id; cannot push questionnaire",
            )

        await self._ensure_bioai_report_not_generated(record_id=mrid, assessment_type_code=type_code)

        # Determine which instance ids to pull responses from.
        effective_source_ids: list[int]
        if source_assessment_instance_ids:
            for src_id in source_assessment_instance_ids:
                if int(src_id) == int(assessment_instance_id):
                    continue
                src = await self._assessments.get_instance_by_id(db, assessment_instance_id=int(src_id))
                if src is None:
                    raise AppError(
                        status_code=422,
                        error_code="INVALID_STATE",
                        message=f"Source assessment instance {src_id} does not exist",
                    )
                if int(src.user_id) != int(current_user_id):
                    raise AppError(
                        status_code=422,
                        error_code="INVALID_STATE",
                        message=f"Source assessment instance {src_id} belongs to a different user",
                    )
            effective_source_ids = list(source_assessment_instance_ids)
        else:
            effective_source_ids = [assessment_instance_id]

        responses = await self._questionnaire.list_responses_for_instances(
            db,
            assessment_instance_ids=effective_source_ids,
            committed_only=True,
        )

        # Build an ordered list so that responses from later source ids overwrite earlier ones.
        source_order = {sid: idx for idx, sid in enumerate(effective_source_ids)}
        responses.sort(key=lambda r: (source_order.get(int(r.assessment_instance_id), 0), int(r.response_id)))

        qids = list({int(r.question_id) for r in responses})
        defs_map = await self._questionnaire.get_definitions_by_ids(db, question_ids=qids)

        merged: dict[str, Any] = {}
        for resp in responses:
            qdef = defs_map.get(int(resp.question_id))
            if qdef is None:
                continue
            key = (qdef.question_key or "").strip()
            if not key:
                continue
            merged.update(_metsights_fields_for_response(qdef, resp.answer))

        patched: list[str] = []
        skipped_sections: list[str] = []

        engagement_id = int(instance.engagement_id) if instance.engagement_id else None
        participant_user_id = int(current_user_id)

        await self._patch_metsights_sections(
            db=db,
            engagement_id=engagement_id,
            user_id=participant_user_id,
            record_id=mrid,
            type_code=type_code,
            merged=merged,
            mark_complete=True,
            options_cache=None,
            patched=patched,
            skipped_sections=skipped_sections,
        )

        if type_code in ("1", "2") and instance.engagement_id is not None:
            fitprint_inst = await self._find_fitprint_instance_for_user_engagement(
                db,
                user_id=int(current_user_id),
                engagement_id=int(instance.engagement_id),
            )
            if fitprint_inst is not None:
                fp_rid = (fitprint_inst.metsights_record_id or "").strip()
                if fp_rid:
                    await self._patch_metsights_sections(
                        db=db,
                        engagement_id=engagement_id,
                        user_id=participant_user_id,
                        record_id=fp_rid,
                        type_code="7",
                        merged=merged,
                        mark_complete=True,
                        options_cache=None,
                        patched=patched,
                        skipped_sections=skipped_sections,
                    )

        if not patched and skipped_sections:
            logger.warning(
                "Metsights push for instance %s (record %s) produced no data — "
                "all sections skipped. effective_source_ids=%s, response_count=%s, merged_keys=%s",
                assessment_instance_id, mrid, effective_source_ids, len(responses), list(merged.keys()),
            )

        return {
            "assessment_instance_id": assessment_instance_id,
            "metsights_record_id": mrid,
            "resources_patched": patched,
        }

    async def push_questionnaire_for_instance(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
        source_assessment_instance_ids: list[int] | None = None,
        options_cache: dict[str, dict[str, _FieldMeta]] | None = None,
        categories: list[str] | None = None,
    ) -> dict[str, Any]:
        """Push local questionnaire answers to Metsights for a single instance (employee path).

        Unlike ``push_questionnaire_to_metsights_for_submit`` this skips user
        ownership checks so employees can push on behalf of participants.
        ``is_complete`` is sent only for sections whose local category is complete, and those
        categories are marked ``is_submitted`` once Metsights accepts them.
        Each section is pushed independently so one failure does not block others.
        Returns a summary dict; never raises on empty responses (just reports skipped).

        Pass *options_cache* (a mutable dict) to reuse OPTIONS metadata across
        multiple calls, avoiding redundant Metsights OPTIONS requests when
        pushing an entire engagement.

        When *categories* is set, only those Metsights sub-resources are patched.
        """

        instance = await self._assessments.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)
        if instance is None:
            return {"assessment_instance_id": assessment_instance_id, "pushed": False, "reason": "instance_not_found"}

        engagement_id = int(instance.engagement_id) if instance.engagement_id else None
        participant_user_id = int(instance.user_id)

        mrid = (instance.metsights_record_id or "").strip()
        if not mrid:
            await self._log_skipped_metsights_sync(
                db,
                engagement_id=engagement_id,
                user_id=participant_user_id,
                api_url=self._push_placeholder_url(),
                reason="no_metsights_record_id",
            )
            return {"assessment_instance_id": assessment_instance_id, "pushed": False, "reason": "no_metsights_record_id"}

        package = await self._assessments.get_package_by_id(db, int(instance.package_id))
        if package is None:
            return {"assessment_instance_id": assessment_instance_id, "pushed": False, "reason": "package_not_found"}

        type_code = (package.assessment_type_code or "").strip()
        if type_code not in ("1", "2", "7"):
            return {"assessment_instance_id": assessment_instance_id, "pushed": False, "reason": "unsupported_assessment_type"}

        effective_source_ids: list[int]
        if source_assessment_instance_ids:
            effective_source_ids = list(source_assessment_instance_ids)
        else:
            effective_source_ids = [assessment_instance_id]

        responses = await self._questionnaire.list_responses_for_instances(
            db,
            assessment_instance_ids=effective_source_ids,
            committed_only=True,
        )
        if not responses:
            await self._log_skipped_metsights_sync(
                db,
                engagement_id=engagement_id,
                user_id=participant_user_id,
                api_url=self._push_placeholder_url(record_id=mrid),
                reason="no_responses",
            )
            return {"assessment_instance_id": assessment_instance_id, "pushed": False, "reason": "no_responses"}

        source_order = {sid: idx for idx, sid in enumerate(effective_source_ids)}
        responses.sort(key=lambda r: (source_order.get(int(r.assessment_instance_id), 0), int(r.response_id)))

        qids = list({int(r.question_id) for r in responses})
        defs_map = await self._questionnaire.get_definitions_by_ids(db, question_ids=qids)

        merged: dict[str, Any] = {}
        for resp in responses:
            qdef = defs_map.get(int(resp.question_id))
            if qdef is None:
                continue
            key = (qdef.question_key or "").strip()
            if not key:
                continue
            merged.update(_metsights_fields_for_response(qdef, resp.answer))

        if not merged:
            await self._log_skipped_metsights_sync(
                db,
                engagement_id=engagement_id,
                user_id=participant_user_id,
                api_url=self._push_placeholder_url(record_id=mrid),
                reason="no_mappable_answers",
            )
            return {"assessment_instance_id": assessment_instance_id, "pushed": False, "reason": "no_mappable_answers"}

        patched: list[str] = []
        skipped_sections: list[str] = []
        section_errors: list[str] = []
        complete_resources = await self._locally_complete_category_keys(
            db, assessment_instance_ids=effective_source_ids
        )

        await self._patch_metsights_sections(
            db=db,
            engagement_id=engagement_id,
            user_id=participant_user_id,
            record_id=mrid,
            type_code=type_code,
            merged=merged,
            mark_complete=True,
            options_cache=options_cache,
            patched=patched,
            skipped_sections=skipped_sections,
            section_errors=section_errors,
            categories=categories,
            complete_resources=complete_resources,
        )

        if type_code in ("1", "2") and instance.engagement_id is not None:
            fitprint_inst = await self._find_fitprint_instance_for_user_engagement(
                db,
                user_id=int(instance.user_id),
                engagement_id=int(instance.engagement_id),
            )
            if fitprint_inst is not None:
                fp_rid = (fitprint_inst.metsights_record_id or "").strip()
                if fp_rid:
                    await self._patch_metsights_sections(
                        db=db,
                        engagement_id=engagement_id,
                        user_id=participant_user_id,
                        record_id=fp_rid,
                        type_code="7",
                        merged=merged,
                        mark_complete=True,
                        options_cache=options_cache,
                        patched=patched,
                        skipped_sections=skipped_sections,
                        section_errors=section_errors,
                        categories=categories,
                        complete_resources=complete_resources,
                    )

        if patched:
            await self._mark_categories_submitted(
                db,
                assessment_instance_id=assessment_instance_id,
                category_keys=set(patched) & complete_resources,
            )

        result: dict[str, Any] = {
            "assessment_instance_id": assessment_instance_id,
            "metsights_record_id": mrid,
            "pushed": len(patched) > 0,
            "resources_patched": patched,
            "section_errors": section_errors,
        }
        if not patched:
            result["reason"] = "section_errors" if section_errors else "no_sections_to_push"
        return result

    async def _locally_complete_category_keys(
        self, db: AsyncSession, *, assessment_instance_ids: list[int]
    ) -> set[str]:
        """Metsights category keys that are complete locally on any of the given instances."""
        if not assessment_instance_ids:
            return set()
        rows = await db.execute(
            select(QuestionnaireCategory.category_key)
            .join(
                AssessmentCategoryProgress,
                AssessmentCategoryProgress.category_id == QuestionnaireCategory.category_id,
            )
            .where(
                AssessmentCategoryProgress.assessment_instance_id.in_(assessment_instance_ids),
                AssessmentCategoryProgress.status == "complete",
                QuestionnaireCategory.category_of == "metsights",
            )
        )
        return {str(k).strip() for (k,) in rows.all() if k}

    async def _mark_categories_submitted(
        self, db: AsyncSession, *, assessment_instance_id: int, category_keys: set[str]
    ) -> None:
        if not category_keys:
            return
        rows = await db.execute(
            select(AssessmentCategoryProgress)
            .join(
                QuestionnaireCategory,
                QuestionnaireCategory.category_id == AssessmentCategoryProgress.category_id,
            )
            .where(
                AssessmentCategoryProgress.assessment_instance_id == int(assessment_instance_id),
                QuestionnaireCategory.category_key.in_(sorted(category_keys)),
                QuestionnaireCategory.category_of == "metsights",
            )
        )
        for progress in rows.scalars().all():
            if not progress.is_submitted:
                progress.is_submitted = True
        await db.flush()

    # ------------------------------------------------------------------
    # Strategy-based push (category-level submit)
    # ------------------------------------------------------------------

    async def _resolve_metsights_record_type_code(self, record_id: str) -> str | None:
        """Return Metsights assessment type code (1/2/7) from live record detail."""
        mrid = (record_id or "").strip()
        if not mrid:
            return None
        try:
            detail = await self._metsights.get_record_detail(record_id=mrid)
        except AppError:
            return None
        if not isinstance(detail, dict):
            return None
        return _normalize_metsights_type_code(detail)

    async def _ensure_record_type_matches_package(
        self,
        *,
        record_id: str,
        local_type_code: str,
        package_code: str | None = None,
    ) -> str:
        """Verify Metsights record type matches the local package; return effective type code."""
        local = (local_type_code or "").strip()
        metsights_type = await self._resolve_metsights_record_type_code(record_id)
        if metsights_type and local and metsights_type != local:
            pkg = (package_code or "assessment").strip()
            metsights_label = _ASSESSMENT_TYPE_LABELS.get(metsights_type, f"type {metsights_type}")
            local_label = _ASSESSMENT_TYPE_LABELS.get(local, f"type {local}")
            raise AppError(
                status_code=422,
                error_code="METSIGHTS_RECORD_TYPE_MISMATCH",
                message=(
                    f"Metsights record {record_id} is {metsights_label}, but this {pkg} instance "
                    f"expects {local_label}. Reconnect the correct Metsights record for this assessment "
                    "(employee: Connect Metsights Records) before submitting."
                ),
            )
        return metsights_type or local

    async def _ensure_bioai_report_not_generated(
        self,
        *,
        record_id: str,
        assessment_type_code: str | None,
    ) -> None:
        """Raise when MetSights record already has a Bio AI report (``has_report``).

        Uses a non-generating record lookup — not GET reports/metsights, which creates the report.
        """
        if await self._metsights.is_bioai_report_generated(
            record_id=record_id,
            assessment_type_code=assessment_type_code,
        ):
            raise AppError(
                status_code=422,
                error_code="REPORT_ALREADY_GENERATED",
                message=_REPORT_ALREADY_GENERATED_MESSAGE,
            )

    async def submit_category_to_metsights(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
        user_id: int,
        category_key: str,
        category_of: str = "metsights",
    ) -> dict[str, Any]:
        """Push answers for a single Metsights category using the strategy engine."""
        instance = await self._assessments.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)
        if instance is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")
        if int(instance.user_id) != int(user_id):
            raise AppError(status_code=403, error_code="FORBIDDEN", message="You do not have permission to perform this action")

        mrid = (instance.metsights_record_id or "").strip()
        if not mrid:
            raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment has no Metsights record id")

        package = await self._assessments.get_package_by_id(db, int(instance.package_id))
        type_code = (package.assessment_type_code or "").strip() if package is not None else ""
        await self._ensure_bioai_report_not_generated(record_id=mrid, assessment_type_code=type_code)

        return await self._push_category_to_metsights(
            db,
            assessment_instance_id=assessment_instance_id,
            user_id=user_id,
            category_key=category_key,
            category_of=category_of,
        )

    async def _push_category_to_metsights(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
        user_id: int,
        category_key: str,
        category_of: str = "metsights",
    ) -> dict[str, Any]:
        """Push answers for a single Metsights category (no BioAI report guard)."""
        from modules.assessments.repository import AssessmentsRepository

        assessments_repo = AssessmentsRepository()

        category = await self._questionnaire.get_category_by_key_and_category_of(
            db, category_key=category_key, category_of=category_of,
        )
        if category is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Category '{category_key}' with category_of='{category_of}' does not exist",
            )

        instance = await self._assessments.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)
        if instance is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")
        if int(instance.user_id) != int(user_id):
            raise AppError(status_code=403, error_code="FORBIDDEN", message="You do not have permission to perform this action")

        mrid = (instance.metsights_record_id or "").strip()
        if not mrid:
            raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment has no Metsights record id")

        package = await self._assessments.get_package_by_id(db, int(instance.package_id))
        local_type_code = (package.assessment_type_code or "").strip() if package is not None else ""
        package_code = (package.package_code or "").strip() if package is not None else None
        category_id = int(category.category_id)

        engagement_id = int(instance.engagement_id) if instance.engagement_id else None

        all_instances = await assessments_repo.list_all_instances_for_engagement(db, engagement_id=engagement_id) if engagement_id else [instance]
        source_ids = [int(inst.assessment_instance_id) for inst in all_instances if int(inst.user_id) == int(user_id)]

        questions = await self._questionnaire.list_questions_by_category(db, category_id=category_id)
        if not questions:
            raise AppError(status_code=422, error_code="INVALID_STATE", message="No questions found for this category")

        not_enabled = []
        for q in questions:
            sync_cfg = q.metsights_sync or {}
            push_cfg = sync_cfg.get("push") or {}
            if not push_cfg.get("enabled", False):
                not_enabled.append(q.question_key)
        if not_enabled:
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message=f"Push not enabled for questions: {', '.join(not_enabled)}",
            )

        question_ids = [int(q.question_id) for q in questions]
        # Never push load-prev copies (`is_carried_forward`); only user-committed answers.
        responses = await self._questionnaire.list_responses_for_instances(
            db,
            assessment_instance_ids=source_ids,
            committed_only=True,
        )
        responses_map: dict[int, Any] = {}
        for r in responses:
            if int(r.question_id) in question_ids:
                responses_map[int(r.question_id)] = r.answer

        api_path = _CATEGORY_KEY_TO_API_PATH.get(category_key)
        if api_path is None:
            raise AppError(status_code=422, error_code="INVALID_STATE", message=f"No Metsights API path for category '{category_key}'")

        metsights_payload: dict[str, Any] = {}
        for q in questions:
            answer = responses_map.get(int(q.question_id))
            if answer is None:
                continue
            sync_cfg = q.metsights_sync or {}
            fields = apply_push_strategy(q.question_key, answer, sync_cfg)
            metsights_payload.update(fields)

        api_url = metsights_api_url(f"records/{mrid}/{api_path}")

        await release_request_transaction(db)

        effective_type_code = await self._ensure_record_type_matches_package(
            record_id=mrid,
            local_type_code=local_type_code,
            package_code=package_code,
        )
        _validate_category_for_assessment_type(type_code=effective_type_code, category_key=category_key)

        field_meta = await self._fetch_field_metadata_for_resource(mrid, api_path, cache=None)
        if field_meta:
            metsights_payload = _validate_payload_against_options(metsights_payload, field_meta)
        _validate_required_metsights_fields(metsights_payload, field_meta, category_key=category_key)
        metsights_payload = _prepare_anthropometry_payload(metsights_payload)

        if not metsights_payload:
            if (
                is_metsights_essentials(
                    type_code=local_type_code,
                    package_code=package_code,
                )
                and category_key in OPTIONAL_VITALS_CATEGORY_KEYS
            ):
                return {
                    "assessment_instance_id": assessment_instance_id,
                    "category": category_key,
                    "metsights_record_id": mrid,
                    "status": "skipped",
                    "reason": "optional_vitals_empty",
                    "fields_pushed": [],
                }
            raise AppError(
                status_code=422,
                error_code="INVALID_INPUT",
                message=f"No valid answers to push for category '{category_key}'",
            )

        sync_log_id = await persist_integration_sync_log_isolated(
            provider="metsights",
            api_url=api_url,
            engagement_id=engagement_id,
            user_id=user_id,
            request_payload=metsights_payload,
        )

        try:
            metsights_payload["is_complete"] = True
            await self._metsights.upsert_record_subresource(record_id=mrid, resource=api_path, body=metsights_payload)
            await finalize_integration_sync_log_isolated(
                sync_log_id=sync_log_id,
                status="success",
                response_payload={"pushed": True},
            )
        except AppError as exc:
            await finalize_integration_sync_log_isolated(
                sync_log_id=sync_log_id,
                status="failed",
                error_message=str(exc.message),
            )
            raise
        except Exception as exc:
            await finalize_integration_sync_log_isolated(
                sync_log_id=sync_log_id,
                status="failed",
                error_message=str(exc),
            )
            raise AppError(
                status_code=503,
                error_code="METSIGHTS_PUSH_FAILED",
                message=f"Failed to push to Metsights: {exc}",
            ) from exc

        now = datetime.now(timezone.utc)

        from modules.questionnaire.service import QuestionnaireService

        q_service = QuestionnaireService(
            repository=self._questionnaire,
            users_repository=self._users,
        )
        is_complete = await q_service.is_category_complete(
            db,
            assessment_instance_id=assessment_instance_id,
            category_id=category_id,
            user_id=user_id,
        )

        progress = await assessments_repo.get_category_progress(
            db,
            assessment_instance_id=assessment_instance_id,
            category_id=category_id,
        )
        if is_complete:
            if progress is None:
                await assessments_repo.create_category_progress(
                    db,
                    AssessmentCategoryProgress(
                        assessment_instance_id=assessment_instance_id,
                        category_id=category_id,
                        status="complete",
                        is_submitted=True,
                        completed_at=now,
                    ),
                )
            else:
                progress.status = "complete"
                progress.is_submitted = True
                progress.completed_at = now
                await assessments_repo.update_category_progress(db, progress)
        else:
            if progress is not None:
                progress.is_submitted = True
                await assessments_repo.update_category_progress(db, progress)

        # Also mark is_submitted on related supershyft categories that share the same questions
        await self._mark_related_categories_submitted(
            db, assessments_repo=assessments_repo,
            assessment_instance_id=assessment_instance_id, metsights_category_key=category_key,
        )

        return {
            "assessment_instance_id": assessment_instance_id,
            "category": category_key,
            "metsights_record_id": mrid,
            "status": "success",
            "fields_pushed": list(metsights_payload.keys()),
        }

    # ------------------------------------------------------------------
    # Strategy-based pull (category-level import)
    # ------------------------------------------------------------------

    async def import_category_from_metsights(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
        user_id: int,
        category_key: str,
        category_of: str = "metsights",
        reload: int = 0,
        employee_ok: bool = False,
        record_detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Pull answers for a single Metsights category using the strategy engine.

        ``record_detail`` — optional already-fetched ``GET /records/:id/`` payload.
        When provided, nested sub-resource fields are preferred over an extra GET
        (avoids 405 round-trips for vitals / fitness / advanced-blood).
        """
        from modules.assessments.repository import AssessmentsRepository

        assessments_repo = AssessmentsRepository()

        category = await self._questionnaire.get_category_by_key_and_category_of(
            db, category_key=category_key, category_of=category_of,
        )
        if category is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Category '{category_key}' with category_of='{category_of}' does not exist",
            )

        instance = await self._assessments.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)
        if instance is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")

        self._ensure_sync_access(
            current_user_id=user_id,
            target_user_id=int(instance.user_id),
            employee_ok=employee_ok,
        )

        mrid = (instance.metsights_record_id or "").strip()
        if not mrid:
            raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment has no Metsights record id")

        package_id = int(instance.package_id)
        category_id = int(category.category_id)
        owner_user_id = int(instance.user_id)

        engagement_id = int(instance.engagement_id) if instance.engagement_id else None
        api_path = _CATEGORY_KEY_TO_API_PATH.get(category_key)
        if api_path is None:
            raise AppError(status_code=422, error_code="INVALID_STATE", message=f"No Metsights API path for category '{category_key}'")

        if reload == 0:
            existing_responses = await self._questionnaire.list_responses_for_instance(
                db,
                assessment_instance_id=assessment_instance_id,
                category_id=category_id,
                committed_only=True,
            )
            if existing_responses:
                await self._update_all_category_progress_for_instance(
                    db, assessments_repo=assessments_repo,
                    assessment_instance_id=assessment_instance_id,
                    package_id=package_id,
                    user_id=owner_user_id,
                )
                api_url = metsights_api_url(f"records/{mrid}/{api_path}")
                await self._log_skipped_metsights_sync(
                    db,
                    engagement_id=engagement_id,
                    user_id=owner_user_id,
                    api_url=api_url,
                    reason="responses already exist, use reload=1 to overwrite",
                )
                return {
                    "assessment_instance_id": assessment_instance_id,
                    "category": category_key,
                    "status": "skipped",
                    "reason": "responses already exist, use reload=1 to overwrite",
                }

        api_url = metsights_api_url(f"records/{mrid}/{api_path}")
        sync_log_id = await persist_integration_sync_log_isolated(
            provider="metsights",
            api_url=api_url,
            engagement_id=engagement_id,
            user_id=owner_user_id,
        )

        await release_request_transaction(db)

        try:
            metsights_payload: dict[str, Any] | None = None
            # Prefer nested fields from a caller-supplied record detail (no extra HTTP).
            if isinstance(record_detail, dict):
                nested_key = _RESOURCE_TO_DETAIL_FIELD.get(api_path)
                nested = record_detail.get(nested_key) if nested_key else None
                if isinstance(nested, dict):
                    metsights_payload = nested

            if metsights_payload is None:
                metsights_payload = await self._metsights.get_record_subresource_or_none(
                    record_id=mrid, resource=api_path,
                )
            if not isinstance(metsights_payload, dict):
                detail = record_detail if isinstance(record_detail, dict) else await self._metsights.get_record_detail(
                    record_id=mrid,
                )
                if isinstance(detail, dict):
                    nested_key = _RESOURCE_TO_DETAIL_FIELD.get(api_path)
                    nested = detail.get(nested_key) if nested_key else None
                    if isinstance(nested, dict):
                        metsights_payload = nested
                    else:
                        metsights_payload = {}
                else:
                    metsights_payload = {}
        except AppError as exc:
            await finalize_integration_sync_log_isolated(
                sync_log_id=sync_log_id, status="failed", error_message=str(exc.message),
            )
            raise
        except Exception as exc:
            await finalize_integration_sync_log_isolated(
                sync_log_id=sync_log_id, status="failed", error_message=str(exc),
            )
            raise AppError(
                status_code=503,
                error_code="METSIGHTS_PULL_FAILED",
                message=f"Failed to fetch from Metsights: {exc}",
            ) from exc

        imported = 0
        skipped: list[str] = []
        metsights_section_complete = bool(
            isinstance(metsights_payload, dict) and metsights_payload.get("is_complete")
        )

        import_keys = [
            str(field_name)
            for field_name, raw_val in metsights_payload.items()
            if field_name not in _METADATA_FIELDS
            and not str(field_name).endswith("_unit")
            and raw_val is not None
            and raw_val != ""
            and not (raw_val == [] and str(field_name) not in _EMPTY_LIST_IMPORT_KEYS)
        ]
        definitions_by_key = await self._questionnaire.get_definitions_by_keys(
            db, question_keys=import_keys,
        )

        choice_question_ids = [
            int(defn.question_id)
            for defn in definitions_by_key.values()
            if _question_type_for_submit(getattr(defn, "question_type", None)) in _CHOICE_QUESTION_TYPES
        ]
        options_by_question_id: dict[int, list[Any]] = {}
        if choice_question_ids:
            for opt in await self._questionnaire.list_options_for_question_ids(
                db, question_ids=choice_question_ids
            ):
                options_by_question_id.setdefault(int(opt.question_id), []).append(opt)

        for field_name, raw_val in metsights_payload.items():
            if field_name in _METADATA_FIELDS or str(field_name).endswith("_unit"):
                continue
            if raw_val is None or raw_val == "":
                continue
            # Empty lists normally mean "no answer", but disease/history fields
            # use [] to mean "None" and must be pulled as ["none"].
            if raw_val == [] and str(field_name) not in _EMPTY_LIST_IMPORT_KEYS:
                continue

            qdef = definitions_by_key.get(str(field_name))
            if qdef is None:
                skipped.append(f"{field_name}:no_definition")
                continue

            sync_cfg = qdef.metsights_sync or {}
            if isinstance(sync_cfg, str):
                try:
                    sync_cfg = json.loads(sync_cfg)
                except Exception:
                    sync_cfg = {}
            if not isinstance(sync_cfg, dict):
                sync_cfg = {}
            pull_cfg = sync_cfg.get("pull") or {}
            if not pull_cfg.get("enabled", False):
                skipped.append(f"{field_name}:pull_not_enabled")
                continue

            answer = apply_pull_strategy(str(field_name), metsights_payload, sync_cfg)
            if answer is None:
                skipped.append(f"{field_name}:strategy_returned_none")
                continue

            qtype = _question_type_for_submit(getattr(qdef, "question_type", None))
            if qtype in _CHOICE_QUESTION_TYPES:
                db_opts = options_by_question_id.get(int(qdef.question_id)) or []
                answer, skip_reason = _normalize_pulled_choice_answer(
                    answer,
                    question_type=getattr(qdef, "question_type", None),
                    db_options=db_opts,
                )
                if skip_reason is not None:
                    skipped.append(f"{field_name}:{skip_reason}")
                    continue

            pull_resolved_ids = await self._questionnaire.resolve_category_ids_for_question(
                db, question_id=int(qdef.question_id), package_id=package_id,
            )
            if not pull_resolved_ids:
                pull_resolved_ids = [category_id]

            existing = await self._questionnaire.get_response_by_instance_and_question_id(
                db, assessment_instance_id=assessment_instance_id, question_id=int(qdef.question_id),
            )
            if existing is not None:
                existing.answer = answer
                existing.category_ids = pull_resolved_ids
                await self._questionnaire.update_response(db, existing)
            else:
                await self._questionnaire.create_response(
                    db,
                    QuestionnaireResponse(
                        assessment_instance_id=assessment_instance_id,
                        question_id=int(qdef.question_id),
                        category_ids=pull_resolved_ids,
                        answer=answer,
                    ),
                )
            imported += 1

        await finalize_integration_sync_log_isolated(
            sync_log_id=sync_log_id,
            status="success",
            response_payload={"imported": imported, "skipped": skipped},
        )

        await self._update_all_category_progress_for_instance(
            db, assessments_repo=assessments_repo,
            assessment_instance_id=assessment_instance_id,
            package_id=package_id,
            user_id=owner_user_id,
            mark_submitted=True,
        )

        # Metsights FitPrint (and some Pro sections) can be ``is_complete`` without
        # every SuperShyft-required field (e.g. living_region / salt questions are
        # absent from fitness-parameters). Trust Metsights section completeness so
        # admin journey does not stay Partial after a successful import.
        if metsights_section_complete:
            await self._mark_imported_category_complete(
                db,
                assessments_repo=assessments_repo,
                assessment_instance_id=assessment_instance_id,
                category_id=category_id,
            )

        await self._mark_related_categories_submitted(
            db, assessments_repo=assessments_repo,
            assessment_instance_id=assessment_instance_id, metsights_category_key=category_key,
        )

        return {
            "assessment_instance_id": assessment_instance_id,
            "category": category_key,
            "metsights_record_id": mrid,
            "responses_imported": imported,
            "skipped": skipped,
            "metsights_section_complete": metsights_section_complete,
        }

    async def _mark_imported_category_complete(
        self,
        db: AsyncSession,
        *,
        assessments_repo: "AssessmentsRepository",
        assessment_instance_id: int,
        category_id: int,
    ) -> None:
        """Force-complete a category after Metsights reports ``is_complete`` for the section."""
        now = datetime.now(timezone.utc)
        progress = await assessments_repo.get_category_progress(
            db,
            assessment_instance_id=assessment_instance_id,
            category_id=category_id,
        )
        if progress is None:
            await assessments_repo.create_category_progress(
                db,
                AssessmentCategoryProgress(
                    assessment_instance_id=assessment_instance_id,
                    category_id=category_id,
                    status="complete",
                    is_submitted=True,
                    completed_at=now,
                ),
            )
            return

        changed = False
        if (progress.status or "").strip().lower() != "complete":
            progress.status = "complete"
            progress.completed_at = now
            changed = True
        if not progress.is_submitted:
            progress.is_submitted = True
            changed = True
        if changed:
            await assessments_repo.update_category_progress(db, progress)

    async def _update_all_category_progress_for_instance(
        self,
        db: AsyncSession,
        *,
        assessments_repo: "AssessmentsRepository",
        assessment_instance_id: int,
        package_id: int,
        user_id: int,
        mark_submitted: bool = False,
    ) -> None:
        """Check all categories for an instance and update progress status.

        Delegates to QuestionnaireService.is_category_complete so that
        visibility rules, prefill, and full answer validation are applied
        consistently with the user-facing upsert path.

        When ``mark_submitted`` is True (used after MetSights import),
        completed categories also get ``is_submitted=True``.
        """
        from modules.questionnaire.service import QuestionnaireService

        q_service = QuestionnaireService(
            repository=self._questionnaire,
            users_repository=self._users,
        )

        package_categories = await assessments_repo.list_package_categories(
            db, package_id=package_id,
        )
        package = await self._assessments.get_package_by_id(db, package_id)
        essentials = is_metsights_essentials(
            type_code=(package.assessment_type_code if package else None),
            package_code=(package.package_code if package else None),
        )
        now = datetime.now(timezone.utc)
        all_complete = True

        for link in package_categories:
            cat = await self._questionnaire.get_category_by_id(db, link.category_id)
            if cat is None:
                continue
            cat_key = (cat.category_key or "").strip()

            all_required_answered = await q_service.is_category_complete(
                db,
                assessment_instance_id=assessment_instance_id,
                category_id=int(cat.category_id),
                user_id=user_id,
            )

            progress = await assessments_repo.get_category_progress(
                db,
                assessment_instance_id=assessment_instance_id,
                category_id=int(cat.category_id),
            )

            if all_required_answered:
                if progress is None:
                    await assessments_repo.create_category_progress(
                        db,
                        AssessmentCategoryProgress(
                            assessment_instance_id=assessment_instance_id,
                            category_id=int(cat.category_id),
                            status="complete",
                            is_submitted=mark_submitted,
                            completed_at=now,
                        ),
                    )
                else:
                    changed = False
                    if (progress.status or "").strip().lower() != "complete":
                        progress.status = "complete"
                        progress.completed_at = now
                        changed = True
                    if mark_submitted and not progress.is_submitted:
                        progress.is_submitted = True
                        changed = True
                    if changed:
                        await assessments_repo.update_category_progress(db, progress)
            else:
                optional_gap = (
                    essentials and category_optional_for_essentials_completion(cat_key)
                )
                if not optional_gap:
                    all_complete = False
                if progress is None:
                    # Keep a progress row so admin journey / ops tables can show
                    # Partial when some answers were imported but the category is
                    # not fully complete.
                    await assessments_repo.create_category_progress(
                        db,
                        AssessmentCategoryProgress(
                            assessment_instance_id=assessment_instance_id,
                            category_id=int(cat.category_id),
                            status="incomplete",
                            is_submitted=False,
                            completed_at=None,
                        ),
                    )
                elif (progress.status or "").strip().lower() == "complete":
                    progress.status = "incomplete"
                    progress.completed_at = None
                    await assessments_repo.update_category_progress(db, progress)

        if all_complete and package_categories:
            instance = await self._assessments.get_instance_by_id(
                db, assessment_instance_id=assessment_instance_id,
            )
            if instance is not None and (instance.status or "").lower() != "completed":
                instance.status = "completed"
                instance.completed_at = now
                await assessments_repo.update_instance(db, instance)

    async def _mark_related_categories_submitted(
        self,
        db: AsyncSession,
        *,
        assessments_repo: "AssessmentsRepository",
        assessment_instance_id: int,
        metsights_category_key: str,
    ) -> None:
        """After pushing a metsights category, mark the related supershyft categories as is_submitted too."""
        supershyft_keys = _METSIGHTS_TO_SUPERSHYFT_CATEGORY_KEYS.get(metsights_category_key, [])
        if not supershyft_keys:
            return
        now = datetime.now(timezone.utc)
        for ss_key in supershyft_keys:
            ss_cat = await self._questionnaire.get_category_by_key_and_category_of(
                db, category_key=ss_key, category_of="supershyft",
            )
            if ss_cat is None:
                continue
            progress = await assessments_repo.get_category_progress(
                db,
                assessment_instance_id=assessment_instance_id,
                category_id=int(ss_cat.category_id),
            )
            if progress is None:
                continue
            if not progress.is_submitted:
                progress.is_submitted = True
                if (progress.status or "").strip().lower() != "complete":
                    progress.status = "complete"
                    progress.completed_at = now
                await assessments_repo.update_category_progress(db, progress)
