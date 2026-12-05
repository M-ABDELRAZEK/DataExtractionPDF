"""Convert partial v3 extraction results into reviewable station-model inputs."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

from cad.bay_templates import (
    BayTemplateError,
    resolve_station_templates,
    validate_project_profile,
)
from cad.station_model import (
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
        "extraction_field": "Power Transformer/No./Main, Future, Spare",
        "target": "review-input.transformers[] (pairing TBD)",
    },
    {
        "extraction_field": "Power Transformer/Rating/Voltage",
        "target": "review-input.voltage_levels[] proposals from explicit X/Y kV only",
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
            "voltage_level_id": level_id,
            "template_id": None,
            "bus_connections": [],
            "accepted": False,
            "source_status": source_status,
            "source_rows": [source_id],
            "proposed_status": "spare" if is_spare else status,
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
            "future_bays": {"value": None, "accepted": False, "source": "manual"}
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
            unresolved_quantities.append(
                {"field": f"{section}/{component}/{parameter}", "issue": duplicate}
            )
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
                if count is not None:
                    level["busbars"] = [
                        {
                            "id": f"bb-{role}-{ordinal:02d}",
                            "sections": [],
                            "accepted": False,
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
                        "sections": [],
                        "accepted": False,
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

    review["voltage_levels"].extend(level_specs.values())

    # A transformer voltage ratio is only a voltage-level proposal. It never
    # pairs transformer bays or assigns either endpoint.
    for index, row in enumerate(rows):
        section, component, parameter = _row_key(row)
        if "transformer" not in f"{section} {component}" or "voltage" not in parameter:
            continue
        ratio = _ratio_values(row)
        if ratio is None:
            continue
        high, low = ratio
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
                "note": "Ratio values are proposals only; assign them to voltage levels manually.",
            }
        )
        for side, kv in (("hv", high), ("lv", low)):
            review["voltage_levels"].append(
                {
                    "id": f"vl-ratio-{slug}-{side}",
                    "voltage_level_role": side,
                    "name": None,
                    "kv": kv,
                    "arrangement": None,
                    "busbars": [],
                    "accepted": False,
                    "source_rows": [source_id],
                    "status": "unconfirmed",
                    "proposal": "transformer_ratio",
                }
            )
        report(row, index, f"review-input.transformer_voltage_candidates[ratio-{slug}]")

    level_ids = {role: spec["id"] for role, spec in level_specs.items()}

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
                        quantity, issue = None, (
                            "cable spare quantity is not established; "
                            f"{spare_issue}"
                        )
                    else:
                        assert spare is not None
                        spare_count = spare
                        quantity += spare
        if quantity is None or issue:
            unresolved_quantities.append(
                {
                    "field": f"{section}/{component}/{parameter}",
                    "row_index": index,
                    "raw_value": row.get("value"),
                    "source_status": row.get("status"),
                    "issue": issue or "quantity unresolved",
                }
            )
            report(row, index, None, issue or "quantity unresolved; no stubs created")
            return
        if quantity > 1000:
            unresolved_quantities.append(
                {
                    "field": f"{section}/{component}/{parameter}",
                    "row_index": index,
                    "raw_value": row.get("value"),
                    "issue": "quantity exceeds supported maximum 1000",
                }
            )
            report(row, index, None, "quantity exceeds supported maximum 1000")
            return
        level_id = level_ids.get(role) if role else None
        if target.startswith("section_link"):
            for ordinal in range(1, quantity + 1):
                review["section_links"].append(
                    {
                        "id": f"{target.replace('.', '-')}-{ordinal:03d}",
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
            }
        )
        report(
            future_row,
            row_indexes[id(future_row)],
            None,
            "future quantity requires an explicit manual override",
        )

    # Keep every extraction row visible, including fields with no safe mapping.
    reported_ids = {item["row_id"] for item in report_rows}
    for index, row in enumerate(rows):
        if _row_id(row, index) not in reported_ids:
            report(row, index, None, "no unambiguous station-model or template-slot mapping")

    # Arrange list members one per bay in generated JSON for straightforward
    # manual review. A user-supplied review file is retained byte-for-byte.
    review["unresolved_quantities"] = unresolved_quantities
    return review, report_rows, unresolved_quantities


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
    return data


def _accepted(item: dict[str, Any], group_name: str, review: dict[str, Any]) -> bool:
    return item.get("accepted") is True or review.get("accept_groups", {}).get(group_name) is True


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
            "kv": item.get("kv"),
            "arrangement": item.get("arrangement"),
            "busbars": [
                {
                    "id": busbar.get("id"),
                    **({"name": busbar["name"]} if busbar.get("name") else {}),
                    "sections": [
                        {
                            "id": section.get("id"),
                            **({"name": section["name"]} if section.get("name") else {}),
                        }
                        for section in busbar.get("sections", [])
                    ],
                }
                for busbar in item.get("busbars", [])
            ],
            "section_links": [],
            "bays": [],
        }
        if item.get("name"):
            level["name"] = item["name"]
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
            "type": item.get("type"),
            "template_id": item.get("template_id"),
            "bus_connections": item.get("bus_connections", []),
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
        level["section_links"].append(
            {
                "id": item.get("id"),
                "type": item.get("type"),
                "template_id": item.get("template_id"),
                "from": item.get("from"),
                "to": item.get("to"),
            }
        )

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
            "hv": item.get("hv"),
            "lv": item.get("lv"),
        }
        if item.get("name"):
            transformer["name"] = item["name"]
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
    review = supplied_review if supplied_review is not None else generated_review
    if supplied_review is not None:
        manual_future = review.get("manual_overrides", {}).get("future_bays", {})
        if isinstance(manual_future, dict) and manual_future.get("accepted") is True:
            parse_int, _ = _planner_quantity_helpers()
            raw_future_count = manual_future.get("value")
            future_count = (
                None
                if isinstance(raw_future_count, bool)
                else parse_int(raw_future_count)
            )
            if future_count is None or future_count > 200:
                unresolved_quantities.append(
                    {
                        "field": "manual_overrides.future_bays.value",
                        "raw_value": manual_future.get("value"),
                        "issue": "accepted manual future-bay override must be an integer from 0 to 200",
                    }
                )
            else:
                unresolved_quantities = [
                    item
                    for item in unresolved_quantities
                    if item.get("field") != "GIS/Bays/Future"
                ]
                for item in row_report:
                    if (
                        item["field"].get("section") == "GIS"
                        and item["field"].get("component") == "Bays"
                        and item["field"].get("parameter") == "Future"
                    ):
                        item["note"] = "extraction future quantity replaced by accepted manual override"
                existing_ids = {item.get("id") for item in review.get("bays", [])}
                for ordinal in range(1, future_count + 1):
                    item_id = f"future-bay-{ordinal:03d}"
                    if item_id in existing_ids:
                        continue
                    review["bays"].append(
                        {
                            "id": item_id,
                            "type": None,
                            "voltage_level_id": None,
                            "template_id": None,
                            "bus_connections": [],
                            "proposed_status": "future",
                            "source_status": "MANUAL_OVERRIDE",
                            "source_rows": [],
                            "quantity_unconfirmed": True,
                            "accepted": False,
                        }
                    )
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
    missing = acceptance_missing + _validation_missing(model)
    missing.extend(
        (
            f"$.rows[{item['row_index']}].value: {item['field']}: {item['issue']}"
            if "row_index" in item
            else f"$.rows: {item['field']}: {item['issue']}"
        )
        for item in unresolved_quantities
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
            "$.template_set",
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
    review_to_write = generated_review if supplied_review is None else supplied_review
    _write_review_input(output / "review-input.json", review_to_write)
    return {
        "incomplete": incomplete,
        "exit_code": 2 if incomplete else 0,
        "station_model": output / station_name,
        "project_profile": profile_path,
        "review_input": output / "review-input.json",
        "review_report": output / "review-report.json",
        "missing_fields": report["missing_fields"],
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
        print("INCOMPLETE: fill and explicitly accept all required review-input fields.", file=sys.stderr)
        for field in result["missing_fields"]:
            print(f"- {field}", file=sys.stderr)
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
