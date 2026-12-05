"""Convert partial v3 extraction results into reviewable station-model inputs."""
from __future__ import annotations

import argparse
import copy
import hashlib
import math
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

from cad.bay_templates import (
    BayTemplateError,
    load_template_set,
    resolve_station_templates,
    validate_project_profile,
)
from cad.station_model import (
    BAY_TYPES,
    SCHEMA_VERSION as STATION_MODEL_SCHEMA_VERSION,
    StationModelError,
    validate_station_model,
)


EXTRACTION_SCHEMA_VERSION = 3
REVIEW_SCHEMA_VERSION = 1
ACCEPTED_STATUSES = frozenset(
    {
        "EVIDENCE_QUOTE_MATCHED_REVIEW_REQUIRED",
        "MANUAL_IMPORT_REVIEW_REQUIRED",
    }
)
_TBD_VALUES = frozenset({"", "NA", "N/A", "UNRESOLVED", "TBD", "NONE", "-", "—"})
_ARRANGEMENT_NAMES = {
    "single": "single_busbar",
    "single busbar": "single_busbar",
    "single bus-bar": "single_busbar",
    "double": "double_busbar",
    "double busbar": "double_busbar",
    "double bus-bar": "double_busbar",
    "multiple": "multiple_busbar",
    "multiple busbar": "multiple_busbar",
    "multiple bus-bar": "multiple_busbar",
}
FIELD_MAPPINGS = (
    {
        "extraction_field": "GIS double_busbar arrangement; SWGR level role",
        "target": "unaccepted station template_set and per-level override proposals",
    },
    {
        "extraction_field": "GIS/Type/Arrangement",
        "target": "review-input.voltage_levels[].arrangement",
    },
    {
        "extraction_field": "Explicit nominal/system voltage",
        "target": "review-input.voltage_levels[].kv",
    },
    {
        "extraction_field": "GIS/Bays/OHL Feeder",
        "target": "review-input.bays[] (line/overhead)",
    },
    {
        "extraction_field": "GIS/Bays/Cable Feeder",
        "target": "review-input.bays[] (line/cable; equipped spare included once)",
    },
    {
        "extraction_field": "GIS/Bays/Transformer Feeder",
        "target": "review-input.bays[] (transformer_hv)",
    },
    {
        "extraction_field": "GIS/Bays/Bus Coupler",
        "target": "review-input.bays[] (bus_coupler)",
    },
    {
        "extraction_field": "GIS/Bays/Bus Section; SWGR/Bus Section/No.",
        "target": "review-input.section_links[] (type/endpoints TBD)",
    },
    {
        "extraction_field": "GIS/Bays/Bus VT Module",
        "target": "review-input.bays[] (bus_vt)",
    },
    {
        "extraction_field": "SWGR/Transformer Incomer/No.",
        "target": "review-input.bays[] (transformer_lv)",
    },
    {
        "extraction_field": "SWGR/Outgoing Feeder/No.",
        "target": "review-input.bays[] (outgoing)",
    },
    {
        "extraction_field": "SWGR/Future Feeder",
        "target": "review-input.manual_overrides.bay_quantities[] "
        "(future outgoing; manual override required)",
    },
    {
        "extraction_field": "Power Transformer/No./Main, Future, Spare",
        "target": "review-input.transformers[] (pairing TBD)",
    },
    {
        "extraction_field": "Power Transformer/Rating/Voltage",
        "target": "existing GIS/outgoing level proposals only for a unique ratio and unique level pair; otherwise candidates",
    },
)


class AdapterError(ValueError):
    """Invalid extraction, review input, or adapter output configuration."""


def _fallback_parse_int(value: str | int | None) -> int | None:
    if isinstance(value, int):
        return value if 0 <= value <= 1000 else None
    string = str(value or "").strip()
    if not string or string.upper() in {"NA", "N/A", "NONE", "—", "-"}:
        return None
    match = re.fullmatch(
        r"(\d+)(?:\.0+)?(?:\s*\([a-zA-Z]+\))?"
        r"(?:\s*(?:bays?|nos?\.?|units?|sets?|feeders?|each|ea\.?))?",
        string,
        re.I,
    )
    if not match:
        return None
    quantity = int(match.group(1))
    return quantity if quantity <= 1000 else None


def _fallback_interpreted_quantity(value: Any) -> tuple[int | None, bool]:
    quantity = _fallback_parse_int(value)
    if quantity is not None:
        return quantity, False
    if value is None:
        return None, False
    text = str(value).strip()
    match = re.fullmatch(
        r"\s*(\d+)\s*(?:main|active|existing|feeders?|bays?)?\s*\+\s*"
        r"(\d+)\s*(?:(?:equipped\s+)?spares?|spares?\s+equipped)"
        r"(?:\s+(?:bay|bays))?\s*",
        text,
        re.I,
    )
    if match:
        return int(match[1]) + int(match[2]), True
    match = re.fullmatch(
        r"\s*(\d+)\s*\+\s*(\d+)\s*(?:\(inter\s*tie\)\s*)?"
        r"\((?:equipped\s+)?spare\)\s*",
        text,
        re.I,
    )
    if match:
        return int(match[1]) + int(match[2]), True
    return None, False


def _planner_quantity_helpers() -> tuple[Callable[..., Any], Callable[..., Any]]:
    try:
        from cad.gis_planner import _interpreted_quantity, parse_int
    except ModuleNotFoundError as exc:
        if exc.name != "openpyxl":
            raise
        return _fallback_parse_int, _fallback_interpreted_quantity
    return parse_int, _interpreted_quantity


def _normalise(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _is_tbd(value: Any) -> bool:
    return value is None or _normalise(value).upper() in _TBD_VALUES


def _row_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return tuple(
        _normalise(row.get(key))
        for key in ("section", "component", "parameter")
    )  # type: ignore[return-value]


def _row_id(row: dict[str, Any], index: int) -> str:
    value = row.get("id")
    return str(value) if value is not None else f"row-{index + 1}"


def _load_extraction(path: Path) -> tuple[dict[str, Any], str]:
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise AdapterError(
            f"{path}:{exc.lineno}:{exc.colno}: invalid JSON: {exc.msg}"
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise AdapterError(f"{path}: could not read UTF-8 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise AdapterError("$: expected a JSON object")
    if isinstance(data.get("schema_version"), bool) or data.get("schema_version") != EXTRACTION_SCHEMA_VERSION:
        raise AdapterError("$.schema_version: expected 3")
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise AdapterError("$.rows: expected an array")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise AdapterError(f"$.rows[{index}]: expected an object")
        for field in ("section", "component", "parameter"):
            if field in row and not isinstance(row[field], str):
                raise AdapterError(f"$.rows[{index}].{field}: expected a string")
    return data, hashlib.sha256(raw).hexdigest()


def _accepted_row_value(row: dict[str, Any]) -> tuple[Any, str | None]:
    status = row.get("status")
    if status not in ACCEPTED_STATUSES:
        return None, f"status {status!r} is not importable"
    value = row.get("value")
    if _is_tbd(value):
        return None, "value is TBD"
    return value, None


def _find_row(
    rows: list[dict[str, Any]],
    section: str,
    component: str,
    parameter: str,
) -> tuple[dict[str, Any] | None, str | None]:
    expected = tuple(_normalise(value) for value in (section, component, parameter))
    matches = [row for row in rows if _row_key(row) == expected]
    if len(matches) > 1:
        return None, f"duplicate extraction field {section}/{component}/{parameter}"
    return (matches[0], None) if matches else (None, None)


def _int_from_row(row: dict[str, Any] | None) -> tuple[int | None, bool, str | None]:
    if row is None:
        return None, False, "field is absent"
    value, issue = _accepted_row_value(row)
    if issue:
        return None, False, issue
    _, interpreted = _planner_quantity_helpers()
    quantity, includes_spare = interpreted(value)
    if quantity is None:
        return None, False, f"ambiguous quantity {value!r}"
    return quantity, includes_spare, None


def _spare_parts(value: Any) -> tuple[int, int] | None:
    text = str(value or "").strip()
    patterns = (
        r"(\d+)\s*(?:main|active|existing|feeders?|bays?)?\s*\+\s*(\d+)\s*"
        r"(?:(?:equipped\s+)?spares?|spares?\s+equipped)(?:\s+(?:bay|bays))?",
        r"(\d+)\s*\+\s*(\d+)\s*(?:\(inter\s*tie\)\s*)?"
        r"\((?:equipped\s+)?spare\)",
    )
    for pattern in patterns:
        match = re.fullmatch(pattern, text, re.I)
        if match:
            return int(match.group(1)), int(match.group(2))
    return None


def _system_voltage_value(row: dict[str, Any]) -> float | None:
    labels = " ".join(
        _normalise(row.get(field)) for field in ("section", "component", "parameter")
    )
    quote = (
        _normalise(row.get("evidence"))
        if row.get("status") == "EVIDENCE_QUOTE_MATCHED_REVIEW_REQUIRED"
        else ""
    )
    quote_match = re.search(
        r"\b(?:nominal|system)\s+voltage\b[^0-9]{0,24}(\d+(?:\.\d+)?)\s*kV\b",
        quote,
        re.I,
    )
    if quote_match is None:
        quote_match = re.search(
            r"(\d+(?:\.\d+)?)\s*kV\b[^;\n]{0,24}\b(?:nominal|system)\s+voltage\b",
            quote,
            re.I,
        )
    explicit_label = re.search(r"\b(?:nominal|system)\s+voltage\b", labels) is not None
    if quote_match is None and not explicit_label:
        return None
    value, issue = _accepted_row_value(row)
    if issue:
        return None
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*kV\s*", str(value), re.I)
    if quote_match is not None:
        kv = float(quote_match.group(1))
        if match is None or float(match.group(1)) != kv:
            return None
    elif match is not None:
        kv = float(match.group(1))
    else:
        return None
    return kv if kv > 0 else None


def _arrangement_value(row: dict[str, Any] | None) -> tuple[str | None, int | None]:
    if row is None:
        return None, None
    value, issue = _accepted_row_value(row)
    if issue:
        return None, None
    text = _normalise(value)
    arrangement = _ARRANGEMENT_NAMES.get(text)
    count_match = re.fullmatch(r"(\d+)\s*(?:busbars?|bus-bars?)", text)
    if count_match:
        count = int(count_match.group(1))
        if count == 1:
            return "single_busbar", count
        if count == 2:
            return "double_busbar", count
        if count >= 3:
            return "multiple_busbar", count
    if arrangement == "single_busbar":
        return arrangement, 1
    if arrangement == "double_busbar":
        return arrangement, 2
    return arrangement, None


def _explicit_bus_count(row: dict[str, Any] | None) -> int | None:
    quantity, _, issue = _int_from_row(row)
    return quantity if issue is None else None


def _ratio_values(row: dict[str, Any]) -> tuple[float, float] | None:
    value, issue = _accepted_row_value(row)
    if issue:
        return None
    match = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*(?:kV\s*)?/\s*"
        r"(\d+(?:\.\d+)?)\s*kV\s*",
        str(value),
        re.I,
    )
    if not match:
        return None
    first, second = float(match.group(1)), float(match.group(2))
    if first <= 0 or second <= 0 or first == second:
        return None
    return (max(first, second), min(first, second))


def _field_stub(
    row: dict[str, Any],
    index: int,
    *,
    quantity: int,
    target: str,
    item_kind: str,
    level_id: str | None,
    medium: str | None = None,
    status: str = "in_service",
    spare_count: int = 0,
) -> list[dict[str, Any]]:
    source_status = row.get("status")
    source_id = _row_id(row, index)
    items: list[dict[str, Any]] = []
    active_count = max(0, quantity - spare_count)
    for ordinal in range(1, quantity + 1):
        is_spare = ordinal > active_count
        suffix = "spare" if is_spare else "bay"
        prefix = target.replace("_", "-").replace(".", "-")
        item: dict[str, Any] = {
            "id": f"{prefix}-{suffix}-{ordinal if is_spare else ordinal:03d}",
            "type": item_kind,
            "name": None,
            "voltage_level_id": level_id,
            "template_id": None,
            "bus_connections": [],
            "accepted": False,
            "source_status": source_status,
            "source_rows": [source_id],
            "proposed_status": "spare" if is_spare else status,
            "source_scope": {
                "type": item_kind,
                "medium": medium,
                "voltage_level_id": level_id,
                "proposed_status": "spare" if is_spare else status,
            },
            "quantity_unconfirmed": True,
        }
        if medium is not None:
            item["medium"] = medium
        items.append(item)
    return items


def _make_review_input(
    data: dict[str, Any],
    source_hash: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = data["rows"]
    row_indexes = {id(row): index for index, row in enumerate(rows)}
    review: dict[str, Any] = {
        "schema_version": REVIEW_SCHEMA_VERSION,
        "source_sha256": source_hash,
        "instructions": "Edit TBD values; set accepted=true per item or accept_groups entry. Remove rejected stubs.",
        "accept_groups": {
            "template_set": False,
            "voltage_levels": False,
            "bays": False,
            "section_links": False,
            "transformers": False,
            "project_profile": False,
        },
        "template_set": {"value": None, "accepted": False},
        "voltage_levels": [],
        "bays": [],
        "section_links": [],
        "transformers": [],
        "transformer_voltage_candidates": [],
        "manual_overrides": {
            "future_bays": {"value": None, "accepted": False, "source": "manual"},
            "bay_quantities": [],
        },
        "project_profile": {"values": {}},
    }
    report_rows: list[dict[str, Any]] = []
    unresolved_quantities: list[dict[str, Any]] = []

    def report(row: dict[str, Any] | None, index: int | None, target: str | None, note: str | None = None) -> None:
        if row is None or index is None:
            return
        report_rows.append(
            {
                "row_id": _row_id(row, index),
                "field": {
                    "section": row.get("section"),
                    "component": row.get("component"),
                    "parameter": row.get("parameter"),
                },
                "raw_value": row.get("value"),
                "source_status": row.get("status"),
                "source_kind": (
                    "pts_quote"
                    if row.get("status") == "EVIDENCE_QUOTE_MATCHED_REVIEW_REQUIRED"
                    else "manual_import"
                    if row.get("status") == "MANUAL_IMPORT_REVIEW_REQUIRED"
                    else "unresolved"
                ),
                "pages": row.get("pages"),
                "reference": row.get("reference"),
                "evidence": row.get("evidence"),
                "import_status": (
                    "unconfirmed"
                    if row.get("status") in ACCEPTED_STATUSES
                    else "TBD"
                ),
                "mapping_target": target,
                "note": note,
            }
        )

    level_specs: dict[str, dict[str, Any]] = {}

    def get_level(role: str) -> dict[str, Any]:
        level_id = {"gis": "vl-gis", "outgoing": "vl-outgoing"}.get(
            role, f"vl-{role}"
        )
        return level_specs.setdefault(
            role,
            {
                "id": level_id,
                "voltage_level_role": role,
                "name": None,
                "kv": None,
                "arrangement": None,
                "template_set": {
                    "value": "outgoing-switchgear-draft"
                    if role == "outgoing"
                    else None,
                    "accepted": False,
                },
                "busbars": [],
                "accepted": False,
                "source_rows": [],
                "status": "unconfirmed",
            },
        )

    kv_conflicts: set[str] = set()

    def set_level_kv(
        role: str, level: dict[str, Any], kv: float, row: dict[str, Any], index: int
    ) -> None:
        if role in kv_conflicts:
            return
        if level["kv"] is None:
            level["kv"] = kv
        elif level["kv"] != kv:
            level["kv"] = None
            kv_conflicts.add(role)
            unresolved_quantities.append(
                {
                    "field": f"{role} nominal/system voltage",
                    "row_index": index,
                    "issue": "conflicting explicit values; choose one manually",
                }
            )

    known_level_fields = (
        ("GIS", "Type", "Arrangement", "gis"),
        ("GIS", "System Voltage", "Nominal", "gis"),
        ("GIS", "Nominal Voltage", "System", "gis"),
        ("SWGR", "Rating", "System", "outgoing"),
        ("SWGR", "System Voltage", "Nominal", "outgoing"),
        ("SWGR", "Nominal Voltage", "System", "outgoing"),
    )
    for section, component, parameter, role in known_level_fields:
        row, duplicate = _find_row(rows, section, component, parameter)
        if duplicate:
            unresolved = {
                "field": f"{section}/{component}/{parameter}",
                "issue": duplicate,
            }
            override_key = quantity_override_key(role, kind, medium)
            if override_key is not None:
                unresolved["override_key"] = override_key
            unresolved_quantities.append(unresolved)
            continue
        if row is None:
            continue
        index = row_indexes[id(row)]
        level = get_level(role)
        level["source_rows"].append(_row_id(row, index))
        if parameter.casefold() == "arrangement":
            arrangement, count = _arrangement_value(row)
            if arrangement is not None:
                level["arrangement"] = arrangement
                if role == "gis" and arrangement == "double_busbar":
                    level["template_set"] = {
                        "value": "gis-double-bus-draft",
                        "accepted": False,
                    }
                if count is not None:
                    level["busbars"] = [
                        {
                            "id": f"bb-{role}-{ordinal:02d}",
                            "name": None,
                            "sections": [],
                            "accepted": False,
                            "source_rows": [_row_id(row, index)],
                            "status": "unconfirmed",
                        }
                        for ordinal in range(1, count + 1)
                    ]
                report(row, index, f"review-input.voltage_levels[{level['id']}].arrangement")
            else:
                report(row, index, None, "arrangement is not explicit or is unresolved")
        else:
            kv = _system_voltage_value(row)
            if kv is not None:
                set_level_kv(role, level, kv, row, index)
                report(row, index, f"review-input.voltage_levels[{level['id']}].kv")
            else:
                report(
                    row,
                    index,
                    None,
                    "not an explicit nominal/system voltage; not used as kV",
                )

    if any(_normalise(row.get("section")) == "gis" for row in rows):
        get_level("gis")
    if any(_normalise(row.get("section")) == "swgr" for row in rows):
        get_level("outgoing")

    # Also accept an unambiguous system-voltage field in an evolving v3 schema,
    # but never equipment voltage ratings or an unlabeled voltage value.
    for index, row in enumerate(rows):
        kv = _system_voltage_value(row)
        if kv is None or _row_id(row, index) in {
            source_id
            for level in level_specs.values()
            for source_id in level["source_rows"]
        }:
            continue
        section = _normalise(row.get("section"))
        role = "gis" if section == "gis" else "outgoing" if section == "swgr" else None
        if role is None:
            report(row, index, None, "explicit voltage has no unambiguous voltage-level context")
            continue
        level = get_level(role)
        set_level_kv(role, level, kv, row, index)
        level["source_rows"].append(_row_id(row, index))
        report(row, index, f"review-input.voltage_levels[{level['id']}].kv")

    # Section-level bus counts are explicit counts, not a basis for inventing
    # bus-section counts or topology.
    for section, role in (("GIS", "gis"), ("SWGR", "outgoing")):
        count_row, duplicate = _find_row(rows, section, "Bus", "No.")
        if duplicate:
            unresolved_quantities.append({"field": f"{section}/Bus/No.", "issue": duplicate})
            continue
        count = _explicit_bus_count(count_row)
        if count_row is not None and count is not None:
            level = get_level(role)
            existing_count = len(level["busbars"])
            if existing_count and existing_count != count:
                level["busbars"] = []
                level["arrangement"] = None
                unresolved_quantities.append(
                    {
                        "field": f"{section}/Bus/No.",
                        "row_index": row_indexes[id(count_row)],
                        "raw_value": count,
                        "issue": "busbar count conflicts with the explicit arrangement",
                    }
                )
            elif not level["busbars"]:
                level["busbars"] = [
                    {
                        "id": f"bb-{role}-{ordinal:02d}",
                        "name": None,
                        "sections": [],
                        "accepted": False,
                        "source_rows": [
                            _row_id(count_row, row_indexes[id(count_row)])
                        ],
                        "status": "unconfirmed",
                    }
                    for ordinal in range(1, count + 1)
                ]
            if level["arrangement"] is None:
                level["arrangement"] = (
                    "single_busbar"
                    if count == 1
                    else "double_busbar"
                    if count == 2
                    else "multiple_busbar"
                )
            level["source_rows"].append(_row_id(count_row, row_indexes[id(count_row)]))
            report(count_row, row_indexes[id(count_row)], f"review-input.voltage_levels[{level['id']}].busbars")

    ratio_rows: list[tuple[int, dict[str, Any], float, float]] = []
    for index, row in enumerate(rows):
        section, component, parameter = _row_key(row)
        if "transformer" not in f"{section} {component}" or "voltage" not in parameter:
            continue
        ratio = _ratio_values(row)
        if ratio is None:
            continue
        high, low = ratio
        ratio_rows.append((index, row, high, low))

    assigned_ratio = False
    if (
        len(ratio_rows) == 1
        and "gis" in level_specs
        and "outgoing" in level_specs
        and "gis" not in kv_conflicts
        and "outgoing" not in kv_conflicts
    ):
        index, row, high, low = ratio_rows[0]
        gis_level = level_specs["gis"]
        outgoing_level = level_specs["outgoing"]
        if gis_level["kv"] in {None, high} and outgoing_level["kv"] in {None, low}:
            source_id = _row_id(row, index)
            for level, value in ((gis_level, high), (outgoing_level, low)):
                level["kv"] = value
                level["source_rows"].append(source_id)
                level["kv_proposal"] = {
                    "value": value,
                    "source_rows": [source_id],
                    "status": "unconfirmed",
                }
            report(
                row,
                index,
                "review-input.voltage_levels[].kv_proposal",
                "single transformer ratio proposed for the unique GIS/HV and outgoing/LV levels",
            )
            assigned_ratio = True

    if not assigned_ratio:
        for index, row, high, low in ratio_rows:
            source_id = _row_id(row, index)
            slug = re.sub(r"[^a-z0-9]+", "-", source_id.casefold()).strip("-")
            review["transformer_voltage_candidates"].append(
                {
                    "id": f"ratio-{slug}",
                    "high_kv": high,
                    "low_kv": low,
                    "source_rows": [source_id],
                    "status": "unconfirmed",
                    "accepted": False,
                    "note": "Ratio values are candidates only; assign them to voltage levels manually.",
                }
            )
            report(
                row,
                index,
                f"review-input.transformer_voltage_candidates[ratio-{slug}]",
                "ratio cannot be assigned unambiguously to one GIS/HV and outgoing/LV level",
            )

    level_proposals = [
        (level, level.get("template_set", {}).get("value"))
        for level in level_specs.values()
    ]
    base_template_set: str | None = None
    if level_proposals and all(name for _, name in level_proposals):
        names = {name for _, name in level_proposals}
        if len(names) == 1:
            base_template_set = next(iter(names))
        elif (
            level_specs.get("gis", {}).get("template_set", {}).get("value")
            == "gis-double-bus-draft"
            and level_specs.get("outgoing", {}).get("template_set", {}).get("value")
            == "outgoing-switchgear-draft"
        ):
            base_template_set = "gis-double-bus-draft"
    if base_template_set is not None:
        review["template_set"] = {
            "value": base_template_set,
            "accepted": False,
        }

    review["voltage_levels"].extend(level_specs.values())

    level_ids = {role: spec["id"] for role, spec in level_specs.items()}

    def quantity_override_key(
        role: str | None,
        item_kind: str,
        medium: str | None,
    ) -> dict[str, Any] | None:
        level_id = level_ids.get(role) if role else None
        if item_kind not in BAY_TYPES or level_id is None:
            return None
        return {
            "voltage_level_id": level_id,
            "type": item_kind,
            "medium": medium,
            "proposed_status": "in_service",
        }

    def add_quantity(
        row: dict[str, Any] | None,
        section: str,
        component: str,
        parameter: str,
        target: str,
        item_kind: str,
        *,
        role: str | None,
        medium: str | None = None,
    ) -> None:
        if row is None:
            return
        index = row_indexes[id(row)]
        quantity, includes_spare, issue = _int_from_row(row)
        spare_count = 0
        if target == "line.cable" and quantity is not None:
            if includes_spare:
                parts = _spare_parts(row.get("value"))
                if parts is None:
                    quantity, issue = None, "spare-equipped quantity could not be separated"
                else:
                    spare_count = parts[1]
                    spare_row, spare_duplicate = _find_row(
                        rows, "GIS", "Bays", "Spare Equipped"
                    )
                    if spare_duplicate:
                        quantity, issue = None, spare_duplicate
                    elif spare_row is not None:
                        separate_spare, _, spare_issue = _int_from_row(spare_row)
                        if (
                            spare_issue is None
                            and separate_spare is not None
                            and separate_spare > quantity
                        ):
                            quantity, issue = None, (
                                "included and separately extracted spare counts conflict"
                            )
            else:
                spare_row, spare_duplicate = _find_row(rows, "GIS", "Bays", "Spare Equipped")
                if spare_duplicate:
                    quantity, issue = None, spare_duplicate
                else:
                    spare, _, spare_issue = _int_from_row(spare_row)
                    if spare_issue:
                        if spare_row is not None and (
                            _is_tbd(spare_row.get("value"))
                            or spare_row.get("status") not in ACCEPTED_STATUSES
                        ):
                            spare_count = 0
                            unresolved_quantities.append(
                                {
                                    "field": "GIS/Bays/Spare Equipped",
                                    "row_index": row_indexes[id(spare_row)],
                                    "raw_value": spare_row.get("value"),
                                    "source_status": spare_row.get("status"),
                                    "issue": spare_issue,
                                    "blocking": False,
                                }
                            )
                            report(
                                spare_row,
                                row_indexes[id(spare_row)],
                                None,
                                "spare quantity is TBD; no spare stubs were created",
                            )
                        else:
                            quantity, issue = None, (
                                "cable spare quantity is not established; "
                                f"{spare_issue}"
                            )
                    else:
                        assert spare is not None
                        spare_count = spare
                        quantity += spare
        if quantity is None or issue:
            optional_count = any(
                marker in f"{_normalise(section)} {_normalise(component)} {_normalise(parameter)}"
                for marker in (" spare", "future ")
            ) or _normalise(parameter) in {"future", "spare", "future feeder"}
            unresolved_quantities.append(
                {
                    "field": f"{section}/{component}/{parameter}",
                    "row_index": index,
                    "raw_value": row.get("value"),
                    "source_status": row.get("status"),
                    "issue": issue or "quantity unresolved",
                    "blocking": not optional_count,
                }
            )
            override_key = quantity_override_key(role, item_kind, medium)
            if override_key is not None:
                unresolved_quantities[-1]["override_key"] = override_key
            report(row, index, None, issue or "quantity unresolved; no stubs created")
            return
        if quantity > 1000:
            unresolved_quantities.append(
                {
                    "field": f"{section}/{component}/{parameter}",
                    "row_index": index,
                    "raw_value": row.get("value"),
                    "issue": "quantity exceeds supported maximum 1000",
                    "blocking": True,
                }
            )
            override_key = quantity_override_key(role, item_kind, medium)
            if override_key is not None:
                unresolved_quantities[-1]["override_key"] = override_key
            report(row, index, None, "quantity exceeds supported maximum 1000")
            return
        level_id = level_ids.get(role) if role else None
        if target.startswith("section_link"):
            for ordinal in range(1, quantity + 1):
                review["section_links"].append(
                    {
                        "id": f"{target.replace('.', '-')}-{ordinal:03d}",
                        "name": None,
                        "voltage_level_id": level_id,
                        "type": None,
                        "template_id": None,
                        "from": None,
                        "to": None,
                        "accepted": False,
                        "source_status": row.get("status"),
                        "source_rows": [_row_id(row, index)],
                        "status": "unconfirmed",
                    }
                )
        elif item_kind == "transformer":
            for ordinal in range(1, quantity + 1):
                review["transformers"].append(
                    {
                        "id": f"{target.replace('.', '-')}-{ordinal:03d}",
                        "name": None,
                        "hv": None,
                        "lv": None,
                        "rating_mva": None,
                        "proposed_status": (
                            "future" if target.endswith("future") else "spare"
                            if target.endswith("spare")
                            else "in_service"
                        ),
                        "accepted": False,
                        "source_status": row.get("status"),
                        "source_rows": [_row_id(row, index)],
                        "status": "unconfirmed",
                    }
                )
        else:
            review["bays"].extend(
                _field_stub(
                    row,
                    index,
                    quantity=quantity,
                    target=target,
                    item_kind=item_kind,
                    level_id=level_id,
                    medium=medium,
                    spare_count=spare_count,
                )
            )
        report(
            row,
            index,
            f"review-input.{('section_links' if target.startswith('section_link') else 'transformers' if item_kind == 'transformer' else 'bays')}",
            (
                f"resolved quantity {quantity}"
                + (f", including {spare_count} equipped spare(s)" if spare_count else "")
                + "; stubs require acceptance"
            ),
        )

    quantity_mappings = (
        ("GIS", "Bays", "OHL Feeder", "line.overhead", "line", "gis", "overhead"),
        ("GIS", "Bays", "Cable Feeder", "line.cable", "line", "gis", "cable"),
        ("GIS", "Bays", "Transformer Feeder", "transformer_hv", "transformer_hv", "gis", None),
        ("GIS", "Bays", "Bus Coupler", "bus_coupler", "bus_coupler", "gis", None),
        ("GIS", "Bays", "Bus Section", "section_link.gis", "section_link", "gis", None),
        ("GIS", "Bays", "Bus VT Module", "bus_vt", "bus_vt", "gis", None),
        ("SWGR", "Transformer Incomer", "No.", "transformer_lv", "transformer_lv", "outgoing", None),
        ("SWGR", "Outgoing Feeder", "No.", "outgoing", "outgoing", "outgoing", None),
        ("SWGR", "Bus Section", "No.", "section_link.swgr", "section_link", "outgoing", None),
        ("SWGR", "STATCOM Feeder", "No.", "statcom", "statcom", "outgoing", None),
        ("SWGR", "Aux Transformer Feeder", "No.", "station_service", "station_service", "outgoing", None),
        ("Power Transformer", "No.", "Main", "transformer.main", "transformer", None, None),
        ("Power Transformer", "No.", "Future", "transformer.future", "transformer", None, None),
        ("Power Transformer", "No.", "Spare", "transformer.spare", "transformer", None, None),
    )
    for section, component, parameter, target, kind, role, medium in quantity_mappings:
        row, duplicate = _find_row(rows, section, component, parameter)
        if duplicate:
            unresolved_quantities.append(
                {"field": f"{section}/{component}/{parameter}", "issue": duplicate}
            )
            continue
        add_quantity(
            row,
            section,
            component,
            parameter,
            target,
            kind,
            role=role,
            medium=medium,
        )

    # Extraction-supplied future quantities are not trusted as drawing counts;
    # cad.gis_planner.py deliberately requires a manual future-bay override.
    future_row, future_duplicate = _find_row(rows, "GIS", "Bays", "Future")
    if future_duplicate:
        unresolved_quantities.append({"field": "GIS/Bays/Future", "issue": future_duplicate})
    if future_row is not None:
        unresolved_quantities.append(
            {
                "field": "GIS/Bays/Future",
                "row_index": row_indexes[id(future_row)],
                "raw_value": future_row.get("value"),
                "source_status": future_row.get("status"),
                "issue": "future quantity requires an explicit manual override",
                "blocking": False,
            }
        )
        report(
            future_row,
            row_indexes[id(future_row)],
            None,
            "future quantity requires an explicit manual override",
        )

    outgoing_future_rows = [
        row
        for row in rows
        if _normalise(row.get("section")) == "swgr"
        and "future" in _normalise(row.get("component"))
        and "feeder" in f"{_normalise(row.get('component'))} {_normalise(row.get('parameter'))}"
    ]
    outgoing_future_row = outgoing_future_rows[0] if len(outgoing_future_rows) == 1 else None
    outgoing_future_duplicate = (
        f"duplicate SWGR future-feeder fields ({len(outgoing_future_rows)} rows)"
        if len(outgoing_future_rows) > 1
        else None
    )
    if outgoing_future_duplicate:
        unresolved_quantities.append(
            {
                "field": "SWGR/Future Feeder",
                "issue": outgoing_future_duplicate,
                "blocking": False,
            }
        )
    if outgoing_future_row is not None:
        index = row_indexes[id(outgoing_future_row)]
        override_key = {
            "voltage_level_id": level_ids.get("outgoing"),
            "type": "outgoing",
            "medium": None,
            "proposed_status": "future",
        }
        unresolved_quantities.append(
            {
                "field": "SWGR/Future Feeder",
                "row_index": index,
                "raw_value": outgoing_future_row.get("value"),
                "source_status": outgoing_future_row.get("status"),
                "issue": "future feeder count requires an accepted manual quantity override",
                "override_key": override_key,
                "blocking": False,
            }
        )
        report(
            outgoing_future_row,
            index,
            "review-input.manual_overrides.bay_quantities[]",
            "future outgoing feeder quantity is informational; an accepted manual override creates stubs",
        )

    unresolved_row_indexes = {
        item.get("row_index")
        for item in unresolved_quantities
        if isinstance(item, dict) and item.get("row_index") is not None
    }
    for index, row in enumerate(rows):
        labels = " ".join(
            _normalise(row.get(key)) for key in ("section", "component", "parameter")
        )
        if not any(term in labels for term in ("spare", "future")):
            continue
        if row.get("status") in ACCEPTED_STATUSES and not _is_tbd(row.get("value")):
            continue
        if index in unresolved_row_indexes:
            continue
        unresolved_quantities.append(
            {
                "field": "/".join(
                    str(row.get(key, "")) for key in ("section", "component", "parameter")
                ),
                "row_index": index,
                "raw_value": row.get("value"),
                "source_status": row.get("status"),
                "issue": "optional spare/future quantity is TBD",
                "blocking": False,
            }
        )

    # Keep every extraction row visible, including fields with no safe mapping.
    reported_ids = {item["row_id"] for item in report_rows}
    for index, row in enumerate(rows):
        if _row_id(row, index) not in reported_ids:
            report(row, index, None, "no unambiguous station-model or template-slot mapping")

    # Arrange list members one per bay in generated JSON for straightforward
    # manual review. A user-supplied review file is retained byte-for-byte.
    review["unresolved_quantities"] = unresolved_quantities
    _suggest_template_ids(review)
    return review, report_rows, unresolved_quantities


def _suggest_template_ids(review: dict[str, Any]) -> None:
    set_cache: dict[str, dict[str, Any]] = {}
    default_set = review.get("template_set", {}).get("value")
    levels = {
        str(level.get("id")): level
        for level in review.get("voltage_levels", [])
        if isinstance(level, dict)
    }

    def templates_for(level: dict[str, Any]) -> list[dict[str, Any]]:
        level_selection = level.get("template_set")
        set_name = (
            level_selection.get("value")
            if isinstance(level_selection, dict) and level_selection.get("value")
            else default_set
        )
        if not isinstance(set_name, str) or not set_name:
            return []
        if set_name not in set_cache:
            try:
                set_cache[set_name] = load_template_set(set_name)
            except BayTemplateError:
                return []
        return set_cache[set_name].get("templates", [])

    for bay in review.get("bays", []):
        if not isinstance(bay, dict) or bay.get("template_id"):
            continue
        level = levels.get(str(bay.get("voltage_level_id")))
        if level is None:
            continue
        matches = [
            template
            for template in templates_for(level)
            if template.get("entity_type") == "bay"
            and template.get("bay_type") == bay.get("type")
            and (
                bay.get("medium") is None
                or template.get("medium") is None
                or template.get("medium") == bay.get("medium")
            )
        ]
        if len(matches) == 1:
            bay["template_id"] = matches[0]["id"]
            bay["template_id_proposal"] = matches[0]["id"]

    for link in review.get("section_links", []):
        if not isinstance(link, dict) or link.get("template_id"):
            continue
        level = levels.get(str(link.get("voltage_level_id")))
        if level is None:
            continue
        matches = [
            template
            for template in templates_for(level)
            if template.get("entity_type") == "section_link"
            and template.get("section_link_type") == link.get("type")
        ]
        if len(matches) == 1:
            link["template_id"] = matches[0]["id"]
            link["template_id_proposal"] = matches[0]["id"]


def _has_review_edits(item: dict[str, Any], group: str) -> bool:
    if item.get("accepted") is True or item.get("name"):
        return True
    if group == "bays":
        scope = item.get("source_scope", {})
        if isinstance(scope, dict) and any(
            item.get(key) != scope.get(key)
            for key in ("type", "medium", "voltage_level_id", "proposed_status")
            if key in scope
        ):
            return True
        return bool(
            (
                item.get("template_id")
                and item.get("template_id") != item.get("template_id_proposal")
            )
            or item.get("bus_connections")
            or item.get("overrides")
            or item.get("ratings")
        )
    if group == "section_links":
        return bool(
            (
                item.get("template_id")
                and item.get("template_id") != item.get("template_id_proposal")
            )
            or item.get("type")
            or item.get("from")
            or item.get("to")
        )
    if group == "transformers":
        return bool(item.get("hv") or item.get("lv") or item.get("rating_mva"))
    if group == "voltage_levels":
        return bool(
            item.get("kv")
            or item.get("arrangement")
            or item.get("template_set", {}).get("accepted")
            or item.get("busbars")
        )
    if group == "busbars":
        return bool(item.get("name") or item.get("sections"))
    return False


def _merge_review_list(
    generated: list[Any],
    previous: list[Any],
    group: str,
    conflicts: list[dict[str, Any]],
) -> tuple[list[Any], set[tuple[str, str]]]:
    previous_by_id = {
        str(item.get("id")): item
        for item in previous
        if isinstance(item, dict) and item.get("id") is not None
    }
    merged: list[Any] = []
    edited_ids: set[tuple[str, str]] = set()
    seen: set[str] = set()
    for generated_item in generated:
        if not isinstance(generated_item, dict) or generated_item.get("id") is None:
            merged.append(copy.deepcopy(generated_item))
            continue
        item_id = str(generated_item["id"])
        seen.add(item_id)
        previous_item = previous_by_id.get(item_id)
        if previous_item is None:
            merged.append(copy.deepcopy(generated_item))
            continue
        combined = copy.deepcopy(generated_item)
        combined.update(copy.deepcopy(previous_item))
        if group == "voltage_levels":
            combined["busbars"], nested_edited = _merge_review_list(
                generated_item.get("busbars", []),
                previous_item.get("busbars", []),
                "busbars",
                conflicts,
            )
            edited_ids.update(nested_edited)
        elif group == "busbars":
            combined["sections"] = copy.deepcopy(
                previous_item.get("sections", generated_item.get("sections", []))
            )
        if previous_item != generated_item and _has_review_edits(previous_item, group):
            edited_ids.add((group, item_id))
        merged.append(combined)
    for item in previous:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        item_id = str(item["id"])
        if item_id in seen:
            continue
        manual_stub = (
            group == "bays"
            and item.get("source_status") == "MANUAL_OVERRIDE"
            and item.get("quantity_unconfirmed") is True
        )
        if not manual_stub and not _has_review_edits(item, group):
            if group == "busbars" and not item.get("source_rows"):
                merged.append(copy.deepcopy(item))
            continue
        merged.append(copy.deepcopy(item))
        if _has_review_edits(item, group):
            edited_ids.add((group, item_id))
            manual_busbar = group == "busbars" and not item.get("source_rows")
            if not manual_stub and not manual_busbar:
                conflicts.append(
                    {
                        "field": f"review_input.{group}[{item_id}]",
                        "issue": "edited item no longer matches an extraction stub; preserved for review",
                        "blocking": group in {"bays", "section_links", "transformers"},
                    }
                )
    return merged, edited_ids


def _merge_review_inputs(
    generated: dict[str, Any],
    previous: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], set[tuple[str, str]]]:
    merged = copy.deepcopy(generated)
    conflicts: list[dict[str, Any]] = []
    edited_ids: set[tuple[str, str]] = set()
    for key in ("template_set", "accept_groups", "project_profile", "manual_overrides"):
        if key in previous:
            merged[key] = copy.deepcopy(previous[key])
    if "source_sha256" in previous:
        merged["source_sha256"] = previous["source_sha256"]
    for key in ("voltage_levels", "bays", "section_links", "transformers"):
        merged[key], edited = _merge_review_list(
            generated.get(key, []),
            previous.get(key, []),
            key,
            conflicts,
        )
        edited_ids.update(edited)
    for key in ("transformer_voltage_candidates",):
        merged[key], edited = _merge_review_list(
            generated.get(key, []),
            previous.get(key, []),
            key,
            conflicts,
        )
        edited_ids.update(edited)
    return merged, conflicts, edited_ids


def _quantity_prefix(item: dict[str, Any]) -> str | None:
    bay_type = item.get("type")
    medium = item.get("medium")
    if bay_type == "line":
        if medium not in {"overhead", "cable"}:
            return None
        prefix = f"line-{medium}"
    elif isinstance(bay_type, str) and bay_type:
        prefix = bay_type.replace("_", "-")
    else:
        return None
    if item.get("proposed_status", "in_service") == "future":
        prefix += "-future"
    return prefix


def _override_stubs(
    override: dict[str, Any],
    count: int,
) -> list[dict[str, Any]]:
    prefix = _quantity_prefix(override)
    if prefix is None:
        return []
    bay_type = override["type"]
    status = override.get("proposed_status", "in_service")
    stubs: list[dict[str, Any]] = []
    for ordinal in range(1, count + 1):
        stub = {
            "id": f"{prefix}-bay-{ordinal:03d}",
            "type": bay_type,
            "name": None,
            "voltage_level_id": override["voltage_level_id"],
            "template_id": None,
            "bus_connections": [],
            "accepted": False,
            "source_status": "MANUAL_OVERRIDE",
            "source_rows": [],
            "proposed_status": status,
            "source_scope": {
                "type": bay_type,
                "medium": override.get("medium"),
                "voltage_level_id": override["voltage_level_id"],
                "proposed_status": status,
            },
            "quantity_unconfirmed": True,
            "quantity_override": True,
        }
        if bay_type == "line":
            stub["medium"] = override["medium"]
        stubs.append(stub)
    return stubs


def _same_quantity_group(
    bay: dict[str, Any],
    override: dict[str, Any],
) -> bool:
    if bay.get("voltage_level_id") != override.get("voltage_level_id"):
        return False
    if bay.get("type") != override.get("type"):
        return False
    if bay.get("medium") != override.get("medium"):
        return False
    future_override = override.get("proposed_status") == "future"
    return (bay.get("proposed_status") == "future") == future_override


def _validate_quantity_override(
    override: dict[str, Any],
    index: int,
) -> tuple[int | None, str | None]:
    path = f"review_input.manual_overrides.bay_quantities[{index}]"
    level_id = override.get("voltage_level_id")
    bay_type = override.get("type")
    if not isinstance(level_id, str) or not level_id:
        return None, f"{path}.voltage_level_id: choose a voltage level"
    if not isinstance(bay_type, str) or not bay_type:
        return None, f"{path}.type: choose a bay type"
    if bay_type not in BAY_TYPES:
        return None, f"{path}.type: unknown bay type {bay_type!r}"
    if bay_type == "line" and override.get("medium") not in {"overhead", "cable"}:
        return None, f"{path}.medium: choose overhead or cable for a line"
    if bay_type != "line" and override.get("medium") is not None:
        return None, f"{path}.medium: only valid for a line bay"
    status = override.get("proposed_status", "in_service")
    if status not in {"in_service", "spare", "future"}:
        return None, f"{path}.proposed_status: expected in_service, spare, or future"
    raw_count = override.get("value")
    if isinstance(raw_count, bool):
        count = None
    else:
        parse_int, _ = _planner_quantity_helpers()
        count = parse_int(raw_count)
    if count is None or count > 1000:
        return None, f"{path}.value: accepted override must be an integer from 0 to 1000"
    return count, None


def _apply_bay_quantity_overrides(
    review: dict[str, Any],
    edited_ids: set[tuple[str, str]],
    unresolved: list[dict[str, Any]],
) -> None:
    overrides = review.get("manual_overrides", {}).get("bay_quantities", [])
    if not isinstance(overrides, list):
        unresolved.append(
            {
                "field": "manual_overrides.bay_quantities",
                "issue": "expected an array",
                "blocking": True,
            }
        )
        return
    accepted: dict[tuple[str, str, str | None, bool], tuple[int, dict[str, Any], int]] = {}
    for index, override in enumerate(overrides):
        if not isinstance(override, dict):
            unresolved.append(
                {
                    "field": f"manual_overrides.bay_quantities[{index}]",
                    "issue": "expected an object",
                    "blocking": True,
                }
            )
            continue
        if override.get("accepted") is not True:
            continue
        count, issue = _validate_quantity_override(override, index)
        if issue:
            unresolved.append(
                {
                    "field": f"manual_overrides.bay_quantities[{index}]",
                    "raw_value": override.get("value"),
                    "issue": issue,
                    "blocking": True,
                }
            )
            continue
        key = (
            override["voltage_level_id"],
            override["type"],
            override.get("medium"),
            override.get("proposed_status", "in_service") == "future",
        )
        if key in accepted:
            unresolved.append(
                {
                    "field": f"manual_overrides.bay_quantities[{index}]",
                    "issue": "multiple accepted overrides target the same level, type, and status",
                    "blocking": True,
                }
            )
            continue
        accepted[key] = (count, override, index)

    level_ids = {
        str(level.get("id"))
        for level in review.get("voltage_levels", [])
        if isinstance(level, dict)
    }
    bays = review.get("bays", [])
    for count, override, index in accepted.values():
        if override["voltage_level_id"] not in level_ids:
            unresolved.append(
                {
                    "field": f"manual_overrides.bay_quantities[{index}].voltage_level_id",
                    "issue": "override references an unknown voltage level",
                    "blocking": True,
                }
            )
            continue
        prefix = _quantity_prefix(override)
        if prefix is None:
            unresolved.append(
                {
                    "field": f"manual_overrides.bay_quantities[{index}].type",
                    "issue": "unknown bay type or missing line medium",
                    "blocking": True,
                }
            )
            continue
        group_bays = [
            bay
            for bay in bays
            if isinstance(bay, dict)
            and bay.get("voltage_level_id") == override["voltage_level_id"]
            and (
                _same_quantity_group(bay, override)
                or (
                    isinstance(bay.get("id"), str)
                    and bay["id"].startswith(f"{prefix}-")
                )
            )
        ]
        existing_by_id = {bay.get("id"): bay for bay in group_bays}
        wanted = _override_stubs(override, count)
        result = [
            bay
            for bay in bays
            if not (
                isinstance(bay, dict)
                and bay.get("voltage_level_id") == override["voltage_level_id"]
                and (
                    _same_quantity_group(bay, override)
                    or (
                        isinstance(bay.get("id"), str)
                        and bay["id"].startswith(f"{prefix}-")
                    )
                )
            )
        ]
        wanted_ids = {stub["id"] for stub in wanted}
        for stub in wanted:
            existing = existing_by_id.get(stub["id"])
            if existing is not None:
                stub.update(copy.deepcopy(existing))
                stub["source_status"] = "MANUAL_OVERRIDE"
                stub["quantity_override"] = True
            result.append(stub)
        for existing in group_bays:
            if existing.get("id") in wanted_ids:
                continue
            if (
                ("bays", str(existing.get("id"))) in edited_ids
                or _has_review_edits(existing, "bays")
            ):
                result.append(existing)
                conflict = {
                    "field": f"review_input.bays[{existing.get('id')}]",
                    "issue": (
                        f"accepted quantity override is {count}, but this edited stub "
                        "would be removed; edit or remove it explicitly"
                    ),
                    "blocking": True,
                    "override": {
                        "voltage_level_id": override["voltage_level_id"],
                        "type": override["type"],
                        "medium": override.get("medium"),
                        "proposed_status": override.get("proposed_status", "in_service"),
                        "value": override.get("value"),
                    },
                }
                unresolved.append(conflict)
        bays = result
        override["applied_count"] = count
        for row in review.get("unresolved_quantities", []):
            if (
                isinstance(row, dict)
                and row.get("override_key")
                == {
                    "voltage_level_id": override["voltage_level_id"],
                    "type": override["type"],
                    "medium": override.get("medium"),
                    "proposed_status": override.get("proposed_status", "in_service"),
                }
            ):
                row["blocking"] = False
                row["resolution"] = "accepted manual quantity override"
                row["override"] = {
                    "value": override.get("value"),
                    "accepted": True,
                    "created_stubs": count,
                    "voltage_level_id": override["voltage_level_id"],
                    "type": override["type"],
                    "medium": override.get("medium"),
                    "proposed_status": override.get("proposed_status", "in_service"),
                }
    review["bays"] = bays
    _suggest_template_ids(review)


def _apply_legacy_future_override(
    review: dict[str, Any],
    edited_ids: set[tuple[str, str]],
    unresolved: list[dict[str, Any]],
) -> None:
    manual = review.get("manual_overrides", {})
    override = manual.get("future_bays", {}) if isinstance(manual, dict) else {}
    if not isinstance(override, dict) or override.get("accepted") is not True:
        return
    raw_count = override.get("value")
    if isinstance(raw_count, bool):
        count = None
    else:
        parse_int, _ = _planner_quantity_helpers()
        count = parse_int(raw_count)
    if count is None or count > 200:
        unresolved.append(
            {
                "field": "manual_overrides.future_bays.value",
                "raw_value": raw_count,
                "issue": "accepted legacy future-bay override must be an integer from 0 to 200",
                "blocking": True,
            }
        )
        return
    bays = review.get("bays", [])
    existing = {
        bay.get("id"): bay
        for bay in bays
        if isinstance(bay, dict)
        and isinstance(bay.get("id"), str)
        and bay["id"].startswith("future-bay-")
    }
    wanted = []
    for ordinal in range(1, count + 1):
        item_id = f"future-bay-{ordinal:03d}"
        stub = {
            "id": item_id,
            "type": None,
            "name": None,
            "voltage_level_id": None,
            "template_id": None,
            "bus_connections": [],
            "proposed_status": "future",
            "source_status": "MANUAL_OVERRIDE",
            "source_rows": [],
            "quantity_unconfirmed": True,
            "quantity_override": True,
            "accepted": False,
        }
        if item_id in existing:
            stub.update(copy.deepcopy(existing[item_id]))
            stub["source_status"] = "MANUAL_OVERRIDE"
            stub["quantity_override"] = True
        wanted.append(stub)
    wanted_ids = {item["id"] for item in wanted}
    result = [
        bay
        for bay in bays
        if not (
            isinstance(bay, dict)
            and isinstance(bay.get("id"), str)
            and bay["id"].startswith("future-bay-")
        )
    ]
    for item_id, bay in existing.items():
        if item_id in wanted_ids:
            continue
        if ("bays", str(item_id)) in edited_ids or _has_review_edits(bay, "bays"):
            result.append(bay)
            unresolved.append(
                {
                    "field": f"review_input.bays[{item_id}]",
                    "raw_value": raw_count,
                    "issue": (
                        f"accepted future-bay override is {count}, but this edited stub "
                        "would be removed; edit or remove it explicitly"
                    ),
                    "blocking": True,
                }
            )
    result.extend(wanted)
    review["bays"] = result
    for entry in unresolved:
        if entry.get("field") == "GIS/Bays/Future":
            entry["override"] = {
                "value": raw_count,
                "accepted": True,
                "created_stubs": count,
            }


def _load_review_input(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AdapterError(
            f"{path}:{exc.lineno}:{exc.colno}: invalid review-input JSON: {exc.msg}"
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise AdapterError(f"{path}: could not read review-input JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise AdapterError("$.review_input: expected an object")
    if (
        isinstance(data.get("schema_version"), bool)
        or data.get("schema_version") != REVIEW_SCHEMA_VERSION
    ):
        raise AdapterError("$.review_input.schema_version: expected 1")
    if not isinstance(data.get("source_sha256"), str):
        raise AdapterError("$.review_input.source_sha256: expected extraction SHA-256")
    if not isinstance(data.get("accept_groups"), dict):
        raise AdapterError("$.review_input.accept_groups: expected an object")
    for key in (
        "template_set",
        "voltage_levels",
        "bays",
        "section_links",
        "transformers",
        "transformer_voltage_candidates",
    ):
        if not isinstance(data.get(key), list) and key != "template_set":
            raise AdapterError(f"$.review_input.{key}: expected an array")
    if not isinstance(data.get("template_set"), dict):
        raise AdapterError("$.review_input.template_set: expected an object")
    for key, value in data["accept_groups"].items():
        if not isinstance(value, bool):
            raise AdapterError(f"$.review_input.accept_groups.{key}: expected a boolean")
    manual = data.get("manual_overrides")
    if not isinstance(manual, dict):
        raise AdapterError("$.review_input.manual_overrides: expected an object")
    future = manual.get("future_bays", {})
    if not isinstance(future, dict):
        raise AdapterError("$.review_input.manual_overrides.future_bays: expected an object")
    if "accepted" in future and not isinstance(future["accepted"], bool):
        raise AdapterError(
            "$.review_input.manual_overrides.future_bays.accepted: expected a boolean"
        )
    quantities = manual.get("bay_quantities", [])
    if not isinstance(quantities, list):
        raise AdapterError(
            "$.review_input.manual_overrides.bay_quantities: expected an array"
        )
    for index, override in enumerate(quantities):
        if not isinstance(override, dict):
            raise AdapterError(
                f"$.review_input.manual_overrides.bay_quantities[{index}]: expected an object"
            )
        if "accepted" in override and not isinstance(override["accepted"], bool):
            raise AdapterError(
                f"$.review_input.manual_overrides.bay_quantities[{index}].accepted: "
                "expected a boolean"
            )
    return data


def _accepted(item: dict[str, Any], group_name: str, review: dict[str, Any]) -> bool:
    return item.get("accepted") is True or review.get("accept_groups", {}).get(group_name) is True


def _section_values(value: Any) -> list[Any]:
    if isinstance(value, int) and not isinstance(value, bool):
        return [{"id": f"S{index}"} for index in range(1, max(value, 0) + 1)]
    return value if isinstance(value, list) else []


def _endpoint_value(value: Any) -> Any:
    if isinstance(value, str):
        match = re.fullmatch(r"\s*([^:\s]+)\s*:\s*([^:\s]+)\s*", value)
        if match:
            return {"busbar_id": match.group(1), "section_id": match.group(2)}
    return value


def _connection_values(value: Any) -> list[Any]:
    if not isinstance(value, list):
        return []
    return [_endpoint_value(endpoint) for endpoint in value]


def _model_from_review(
    review: dict[str, Any], project_profile_path: str
) -> tuple[dict[str, Any], list[str]]:
    missing: list[str] = []
    selected_template = review["template_set"]
    template_set = (
        selected_template.get("value")
        if isinstance(selected_template, dict)
        and _accepted(selected_template, "template_set", review)
        else None
    )
    if not isinstance(template_set, str) or not template_set.strip():
        missing.append("$.template_set: explicitly accept a template set")
        template_set = None

    model: dict[str, Any] = {
        "schema_version": STATION_MODEL_SCHEMA_VERSION,
        "template_set": template_set,
        "project_profile": project_profile_path,
        "voltage_levels": [],
        "transformers": [],
    }
    levels: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(review.get("voltage_levels", [])):
        if not isinstance(item, dict):
            missing.append(f"review_input.voltage_levels[{index}]: expected an object")
            continue
        if not _accepted(item, "voltage_levels", review):
            missing.append(
                f"review_input.voltage_levels[{index}].accepted: explicit acceptance required"
            )
            continue
        level = {
            "id": item.get("id"),
            "name": item.get("name"),
            "kv": item.get("kv"),
            "arrangement": item.get("arrangement"),
            "busbars": [
                {
                    "id": busbar.get("id"),
                    "name": busbar.get("name"),
                    "sections": [
                        {
                            "id": section.get("id"),
                            **({"name": section["name"]} if section.get("name") else {}),
                        }
                        for section in _section_values(busbar.get("sections"))
                        if isinstance(section, dict)
                    ],
                }
                for busbar in item.get("busbars", [])
                if isinstance(busbar, dict)
            ],
            "section_links": [],
            "bays": [],
        }
        level_template = item.get("template_set")
        if isinstance(level_template, dict) and isinstance(
            level_template.get("value"), str
        ):
            selected_level_set = level_template["value"]
            if (
                selected_level_set != template_set
                and (
                    level_template.get("accepted") is True
                    or _accepted(item, "voltage_levels", review)
                    or review.get("accept_groups", {}).get("template_set") is True
                )
            ):
                level["template_set"] = selected_level_set
        levels[str(item.get("id"))] = level
        model["voltage_levels"].append(level)

    for index, item in enumerate(review.get("bays", [])):
        if not isinstance(item, dict):
            missing.append(f"review_input.bays[{index}]: expected an object")
            continue
        if not _accepted(item, "bays", review):
            missing.append(f"review_input.bays[{index}].accepted: explicit acceptance required")
            continue
        level_id = item.get("voltage_level_id")
        level = levels.get(str(level_id))
        if level is None:
            missing.append(
                f"review_input.bays[{index}].voltage_level_id: choose an accepted voltage level"
            )
            continue
        bay = {
            "id": item.get("id"),
            "name": item.get("name"),
            "type": item.get("type"),
            "template_id": item.get("template_id"),
            "bus_connections": _connection_values(item.get("bus_connections", [])),
        }
        if item.get("name"):
            bay["name"] = item["name"]
        if item.get("medium") is not None:
            bay["medium"] = item["medium"]
        if item.get("proposed_status") in {"in_service", "spare", "future"}:
            bay["status"] = item["proposed_status"]
        if isinstance(item.get("ratings"), dict):
            bay["ratings"] = item["ratings"]
        level["bays"].append(bay)

    for index, item in enumerate(review.get("section_links", [])):
        if not isinstance(item, dict):
            missing.append(f"review_input.section_links[{index}]: expected an object")
            continue
        if not _accepted(item, "section_links", review):
            missing.append(
                f"review_input.section_links[{index}].accepted: explicit acceptance required"
            )
            continue
        level = levels.get(str(item.get("voltage_level_id")))
        if level is None:
            missing.append(
                f"review_input.section_links[{index}].voltage_level_id: choose an accepted voltage level"
            )
            continue
        link = {
                "id": item.get("id"),
                "name": item.get("name"),
                "type": item.get("type"),
                "template_id": item.get("template_id"),
                "from": _endpoint_value(item.get("from")),
                "to": _endpoint_value(item.get("to")),
            }
        level["section_links"].append(link)

    for index, item in enumerate(review.get("transformers", [])):
        if not isinstance(item, dict):
            missing.append(f"review_input.transformers[{index}]: expected an object")
            continue
        if not _accepted(item, "transformers", review):
            missing.append(
                f"review_input.transformers[{index}].accepted: explicit acceptance required"
            )
            continue
        transformer = {
            "id": item.get("id"),
            "name": item.get("name"),
            "hv": item.get("hv"),
            "lv": item.get("lv"),
        }
        if item.get("rating_mva") is not None:
            transformer["rating_mva"] = item["rating_mva"]
        model["transformers"].append(transformer)

    return model, missing


def _profile_from_review(review: dict[str, Any]) -> dict[str, Any]:
    profile = {"schema_version": 1, "values": {}}
    raw = review.get("project_profile", {})
    if not isinstance(raw, dict):
        raise AdapterError("$.review_input.project_profile: expected an object")
    values = raw.get("values", {})
    if not isinstance(values, dict):
        raise AdapterError("$.review_input.project_profile.values: expected an object")
    group_accepted = (
        raw.get("accepted") is True
        or review.get("accept_groups", {}).get("project_profile") is True
    )
    for set_name, templates in values.items():
        if not isinstance(templates, dict):
            raise AdapterError(
                f"$.review_input.project_profile.values.{set_name}: expected an object"
            )
        for template_id, slots in templates.items():
            if not isinstance(slots, dict):
                raise AdapterError(
                    f"$.review_input.project_profile.values.{set_name}.{template_id}: expected an object"
                )
            for slot_id, record in slots.items():
                if not isinstance(record, dict):
                    raise AdapterError(
                        f"$.review_input.project_profile.values.{set_name}.{template_id}.{slot_id}: expected an object"
                    )
                if not group_accepted and record.get("accepted") is not True:
                    continue
                clean_record = {
                    key: record[key] for key in ("value", "source", "status") if key in record
                }
                profile["values"].setdefault(set_name, {}).setdefault(
                    template_id, {}
                )[slot_id] = clean_record
    return validate_project_profile(profile)


def _validation_missing(model: dict[str, Any]) -> list[str]:
    try:
        validate_station_model(model)
    except StationModelError as exc:
        return list(exc.errors)
    return []


def _review_missing(review: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    station_template = review.get("template_set")
    station_set_value = (
        station_template.get("value")
        if isinstance(station_template, dict)
        else None
    )
    if not isinstance(station_set_value, str) or not station_set_value.strip():
        missing.append("review_input.template_set.value: choose a station template set")
    elif not _accepted(station_template, "template_set", review):
        missing.append("review_input.template_set.accepted: explicit acceptance required")

    levels = review.get("voltage_levels", [])
    if not levels:
        missing.append("review_input.voltage_levels: add a voltage level")
    level_ids = {
        str(level.get("id")): index
        for index, level in enumerate(levels)
        if isinstance(level, dict) and level.get("id") is not None
    }

    def endpoint_ready(value: Any) -> bool:
        endpoint = _endpoint_value(value)
        return (
            isinstance(endpoint, dict)
            and isinstance(endpoint.get("busbar_id"), str)
            and bool(endpoint["busbar_id"])
            and isinstance(endpoint.get("section_id"), str)
            and bool(endpoint["section_id"])
        )

    for index, level in enumerate(levels):
        path = f"review_input.voltage_levels[{index}]"
        if not isinstance(level, dict):
            missing.append(f"{path}: expected an object")
            continue
        level_name = level.get("id", index)
        if not _accepted(level, "voltage_levels", review):
            missing.append(f"{path}.accepted: explicit acceptance required")
        kv = level.get("kv")
        if (
            not isinstance(kv, (int, float))
            or isinstance(kv, bool)
            or not math.isfinite(kv)
            or kv <= 0
        ):
            missing.append(f"{path}.kv: provide a positive nominal/system voltage")
        if not level.get("arrangement"):
            missing.append(f"{path}.arrangement: choose a bus arrangement")
        elif level.get("arrangement") not in {
            "single_busbar",
            "double_busbar",
            "multiple_busbar",
        }:
            missing.append(f"{path}.arrangement: choose a supported bus arrangement")
        level_template = level.get("template_set")
        level_set = (
            level_template.get("value")
            if isinstance(level_template, dict)
            else None
        )
        effective_set = level_set or station_set_value
        if not isinstance(effective_set, str) or not effective_set.strip():
            missing.append(f"{path}.template_set: choose a template set for {level_name}")
        elif (
            isinstance(level_template, dict)
            and level_set
            and level_set != station_set_value
            and not (
                level_template.get("accepted") is True
                or _accepted(level, "voltage_levels", review)
                or review.get("accept_groups", {}).get("template_set") is True
            )
        ):
            missing.append(f"{path}.template_set.accepted: explicit acceptance required")
        busbars = level.get("busbars")
        if not isinstance(busbars, list) or not busbars:
            missing.append(f"{path}.busbars: add at least one busbar")
            missing.append(f"{path}.busbars[*].sections: define sections for each busbar")
            continue
        expected_busbars = {
            "single_busbar": 1,
            "double_busbar": 2,
        }.get(level.get("arrangement"))
        if expected_busbars is not None and len(busbars) != expected_busbars:
            missing.append(
                f"{path}.busbars: {level.get('arrangement')} requires "
                f"{expected_busbars} busbar(s)"
            )
        elif level.get("arrangement") == "multiple_busbar" and len(busbars) < 3:
            missing.append(f"{path}.busbars: multiple_busbar requires at least three")
        for busbar_index, busbar in enumerate(busbars):
            busbar_path = f"{path}.busbars[{busbar_index}]"
            if not isinstance(busbar, dict):
                missing.append(f"{busbar_path}: expected an object")
                continue
            sections = busbar.get("sections")
            if isinstance(sections, int) and not isinstance(sections, bool):
                if sections < 1:
                    missing.append(f"{busbar_path}.sections: provide a positive count")
            elif not isinstance(sections, list) or not sections:
                missing.append(f"{busbar_path}.sections: provide sections or a positive count")
            elif any(
                not isinstance(section, dict)
                or not isinstance(section.get("id"), str)
                or not section["id"]
                for section in sections
            ):
                missing.append(f"{busbar_path}.sections: every section needs an id")

    for index, bay in enumerate(review.get("bays", [])):
        path = f"review_input.bays[{index}]"
        if not isinstance(bay, dict):
            missing.append(f"{path}: expected an object")
            continue
        if not _accepted(bay, "bays", review):
            missing.append(f"{path}.accepted: explicit acceptance required")
        if not bay.get("type"):
            missing.append(f"{path}.type: choose a bay type")
        elif bay.get("type") not in BAY_TYPES:
            missing.append(f"{path}.type: choose a supported bay type")
        if bay.get("type") == "line" and bay.get("medium") not in {
            "overhead",
            "cable",
        }:
            missing.append(f"{path}.medium: choose overhead or cable")
        if not bay.get("template_id"):
            missing.append(f"{path}.template_id: choose a template")
        level_id = bay.get("voltage_level_id")
        if not isinstance(level_id, str) or level_id not in level_ids:
            missing.append(f"{path}.voltage_level_id: choose a voltage level")
        connections = bay.get("bus_connections")
        if not isinstance(connections, list) or not connections:
            missing.append(f"{path}.bus_connections: provide explicit bus connections")
        elif any(not endpoint_ready(endpoint) for endpoint in connections):
            missing.append(f"{path}.bus_connections: use busbar:section or explicit endpoints")
        elif bay.get("type") == "bus_coupler" and len(connections) != 2:
            missing.append(f"{path}.bus_connections: bus_coupler needs two explicit connections")

    for index, link in enumerate(review.get("section_links", [])):
        path = f"review_input.section_links[{index}]"
        if not isinstance(link, dict):
            missing.append(f"{path}: expected an object")
            continue
        if not _accepted(link, "section_links", review):
            missing.append(f"{path}.accepted: explicit acceptance required")
        if not link.get("type"):
            missing.append(f"{path}.type: choose breaker or disconnector")
        elif link.get("type") not in {"breaker", "disconnector"}:
            missing.append(f"{path}.type: choose breaker or disconnector")
        if not link.get("template_id"):
            missing.append(f"{path}.template_id: choose a template")
        if not isinstance(link.get("voltage_level_id"), str) or str(
            link.get("voltage_level_id")
        ) not in level_ids:
            missing.append(f"{path}.voltage_level_id: choose a voltage level")
        if not endpoint_ready(link.get("from")):
            missing.append(f"{path}.from: provide a section endpoint")
        if not endpoint_ready(link.get("to")):
            missing.append(f"{path}.to: provide a section endpoint")

    for index, transformer in enumerate(review.get("transformers", [])):
        path = f"review_input.transformers[{index}]"
        if not isinstance(transformer, dict):
            missing.append(f"{path}: expected an object")
            continue
        if not _accepted(transformer, "transformers", review):
            missing.append(f"{path}.accepted: explicit acceptance required")
        for side in ("hv", "lv"):
            end = transformer.get(side)
            if (
                not isinstance(end, dict)
                or not isinstance(end.get("voltage_level_id"), str)
                or not end.get("voltage_level_id")
                or not isinstance(end.get("bay_id"), str)
                or not end.get("bay_id")
            ):
                missing.append(
                    f"{path}.{side}: provide explicit voltage_level_id and bay_id"
                )
    transformer_end_bays = {
        str(end.get("bay_id"))
        for transformer in review.get("transformers", [])
        if isinstance(transformer, dict)
        for side in ("hv", "lv")
        if isinstance((end := transformer.get(side)), dict) and end.get("bay_id")
    }
    for index, bay in enumerate(review.get("bays", [])):
        if (
            isinstance(bay, dict)
            and bay.get("type") in {"transformer_hv", "transformer_lv"}
            and str(bay.get("id")) not in transformer_end_bays
        ):
            missing.append(
                f"review_input.bays[{index}]: assign this transformer bay to an explicit transformer end"
            )
    return missing


def _missing_groups(
    missing: list[str],
    review: dict[str, Any],
) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    patterns = (
        ("voltage_levels", "Voltage level"),
        ("bays", "Bay"),
        ("section_links", "Section link"),
        ("transformers", "Transformer"),
    )
    for field in missing:
        group_name = "Station / review"
        for key, label in patterns:
            match = re.search(rf"review_input\.{key}\[(\d+)\]", field)
            if match:
                index = int(match.group(1))
                items = review.get(key, [])
                item_id = (
                    items[index].get("id")
                    if index < len(items) and isinstance(items[index], dict)
                    else index
                )
                group_name = f"{label} {item_id}"
                break
        groups.setdefault(group_name, []).append(field)
    return groups


def _write_new(path: Path, value: dict[str, Any]) -> None:
    try:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
    except FileExistsError as exc:
        raise AdapterError(f"Refusing to overwrite existing file: {path}") from exc


def _review_input_text(review: dict[str, Any]) -> str:
    compact_arrays = {
        "voltage_levels",
        "bays",
        "section_links",
        "transformers",
        "transformer_voltage_candidates",
        "unresolved_quantities",
    }
    lines = ["{"]
    entries = list(review.items())
    for index, (key, value) in enumerate(entries):
        comma = "," if index < len(entries) - 1 else ""
        encoded_key = json.dumps(key, ensure_ascii=False)
        if key in compact_arrays and isinstance(value, list):
            lines.append(f"  {encoded_key}: [")
            for item_index, item in enumerate(value):
                item_comma = "," if item_index < len(value) - 1 else ""
                encoded_item = json.dumps(
                    item, ensure_ascii=False, separators=(",", ":")
                )
                lines.append(f"    {encoded_item}{item_comma}")
            lines.append(f"  ]{comma}")
            continue
        value_lines = json.dumps(value, indent=2, ensure_ascii=False).splitlines()
        lines.append(f"  {encoded_key}: {value_lines[0]}")
        lines.extend(f"  {line}" for line in value_lines[1:])
        if comma:
            lines[-1] += comma
    lines.append("}")
    return "\n".join(lines) + "\n"


def _write_review_input(path: Path, value: dict[str, Any]) -> None:
    try:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(_review_input_text(value))
    except FileExistsError as exc:
        raise AdapterError(f"Refusing to overwrite existing file: {path}") from exc


def run_adapter(
    extraction_path: str | Path,
    output_dir: str | Path,
    *,
    review_input_path: str | Path | None = None,
) -> dict[str, Any]:
    source_path = Path(extraction_path)
    output = Path(output_dir)
    if output.exists() and not output.is_dir():
        raise AdapterError(f"{output}: --out must be a directory")
    if output.exists() and any(output.iterdir()):
        raise AdapterError(
            f"{output}: output folder must be new or empty; use a different --out folder"
        )
    data, source_hash = _load_extraction(source_path)
    review_source = Path(review_input_path) if review_input_path is not None else None
    supplied_review = (
        _load_review_input(review_source) if review_source is not None else None
    )
    generated_review, row_report, unresolved_quantities = _make_review_input(
        data,
        source_hash,
    )
    merge_conflicts: list[dict[str, Any]] = []
    edited_ids: set[tuple[str, str]] = set()
    if supplied_review is None:
        review = generated_review
    else:
        review, merge_conflicts, edited_ids = _merge_review_inputs(
            generated_review,
            supplied_review,
        )
    review["unresolved_quantities"] = unresolved_quantities
    unresolved_quantities.extend(merge_conflicts)
    _apply_legacy_future_override(review, edited_ids, unresolved_quantities)
    _apply_bay_quantity_overrides(review, edited_ids, unresolved_quantities)
    _suggest_template_ids(review)
    hash_mismatch = (
        supplied_review is not None
        and supplied_review["source_sha256"] != source_hash
    )
    warnings: list[str] = []
    if hash_mismatch:
        warnings.append(
            "review-input was created from a different extraction file "
            f"(review {supplied_review['source_sha256']}, current {source_hash}); "
            "review values were not overwritten."
        )

    profile = _profile_from_review(review)
    model, acceptance_missing = _model_from_review(review, "project-profile.json")
    missing = (
        _review_missing(review)
        + acceptance_missing
        + _validation_missing(model)
        + [
            (
                f"$.rows[{item['row_index']}].value: {item['field']}: {item['issue']}"
                if "row_index" in item
                else f"$.rows: {item['field']}: {item['issue']}"
            )
            for item in unresolved_quantities
            if item.get("blocking", True)
        ]
    )
    missing = sorted(set(missing))
    for item in unresolved_quantities:
        if not item.get("blocking", True):
            if item.get("resolution"):
                warnings.append(
                    f"{item.get('field')}: {item['resolution']} "
                    f"(override: {item['override']['value']!r}; "
                    f"raw value: {item.get('raw_value')!r})"
                )
            else:
                warnings.append(
                    f"{item.get('field')}: {item.get('issue')} "
                    f"(raw value: {item.get('raw_value')!r})"
                )

    output.mkdir(parents=True, exist_ok=True)
    profile_path = output / "project-profile.json"
    _write_new(profile_path, profile)

    template_errors: list[str] = []
    if not missing:
        try:
            resolve_station_templates(model, output / "station_model.json")
        except BayTemplateError as exc:
            template_errors.append(str(exc))
            missing.append(str(exc))

    incomplete = bool(missing)
    station_name = "station_model.incomplete.json" if incomplete else "station_model.json"
    report = {
        "schema_version": 1,
        "source": {
            "file": source_path.name,
            "sha256": source_hash,
            "schema_version": data["schema_version"],
        },
        "review_input": {
            "file": review_source.name if review_source else "review-input.json",
            "sha256": supplied_review["source_sha256"] if supplied_review else source_hash,
            "hash_matches": not hash_mismatch,
        },
        "status": "incomplete" if incomplete else "ready_for_draft_drawing",
        "station_model_file": station_name,
        "unconfirmed_imports": row_report,
        "unresolved_quantities": unresolved_quantities,
        "mapping_table": list(FIELD_MAPPINGS),
        "missing_fields": sorted(set(missing)),
        "missing_groups": _missing_groups(missing, review),
        "unmatched_extraction_fields": [
            item
            for item in row_report
            if item["mapping_target"] is None
        ],
        "template_errors": template_errors,
        "warnings": warnings,
        "unmatched_model_fields": [
            "$.voltage_levels[*].busbars[*].sections",
            "$.voltage_levels[*].bays[*].bus_connections",
            "$.voltage_levels[*].section_links[*].type/from/to",
            "$.transformers[*].hv/lv",
        ],
        "unmatched_profile_fields": [
            "Per-core CT details cannot be losslessly aggregated into template core_count slots.",
            "Other ratings and options have no unique template-slot mapping in the current extraction schema.",
        ],
        "notes": [
            "Every imported or proposed value is unconfirmed until explicitly accepted.",
            "The review input contains no inferred bay-to-section assignments, section-link types, connections, or transformer pairings.",
            "Incomplete station models are not accepted by the drawing validator.",
        ],
    }

    _write_new(output / station_name, model)
    _write_new(output / "review-report.json", report)
    _write_review_input(output / "review-input.json", review)
    return {
        "incomplete": incomplete,
        "exit_code": 2 if incomplete else 0,
        "station_model": output / station_name,
        "project_profile": profile_path,
        "review_input": output / "review-input.json",
        "review_report": output / "review-report.json",
        "missing_fields": report["missing_fields"],
        "missing_groups": report["missing_groups"],
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Adapt schema-v3 extraction results into reviewable station data."
    )
    parser.add_argument("extraction_results", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--review-input",
        type=Path,
        help="edited review-input.json; write results to a new or empty --out folder",
    )
    args = parser.parse_args(argv)
    try:
        result = run_adapter(
            args.extraction_results,
            args.out,
            review_input_path=args.review_input,
        )
    except (AdapterError, BayTemplateError, OSError, TypeError, ValueError) as exc:
        print(f"Adapter failed: {exc}", file=sys.stderr)
        return 1
    for warning in result["warnings"]:
        print(f"WARNING: {warning}", file=sys.stderr)
    print(f"Station model: {result['station_model']}")
    print(f"Project profile: {result['project_profile']}")
    print(f"Review input: {result['review_input']}")
    print(f"Review report: {result['review_report']}")
    if result["incomplete"]:
        groups = result["missing_groups"]
        print(
            f"INCOMPLETE: {len(result['missing_fields'])} missing requirement(s) "
            f"across {len(groups)} item(s).",
            file=sys.stderr,
        )
        for item, fields in groups.items():
            print(f"{item}:", file=sys.stderr)
            for field in fields:
                print(f"  - {field}", file=sys.stderr)
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
