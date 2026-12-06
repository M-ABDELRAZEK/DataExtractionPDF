"""Load, resolve, and preview data-driven draft bay templates."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sys
import threading
from typing import Any

import ezdxf
from ezdxf import bbox
from ezdxf.addons import Importer

from cad.station_model import StationModelError, validate_station_model
from cad.symbol_library import (
    BlockConnectionPoint,
    CONNECTION_APPID,
    connection_points_from_block,
    load_symbol_library,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_SETS_DIR = PROJECT_ROOT / "assets" / "bay_templates" / "sets"
TRANSFORMER_TEMPLATES_DIR = PROJECT_ROOT / "assets" / "bay_templates" / "transformers"
PREVIEW_DIR = PROJECT_ROOT / "assets" / "bay_templates" / "previews"
TEMPLATE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
PRESENCE_VALUES = frozenset({"present", "absent", "TBD"})
ROLE_LABEL_APPID = "SLD_ROLE_LABEL"
_EPSILON = 1e-8
_TAP_SPACING = 60.0
_BRANCH_OFFSET = 100.0
_PREVIEW_METADATA_LOCK = threading.Lock()

SymbolLibraries = Any


class BayTemplateError(ValueError):
    """Template, profile, or drawing-readiness error with a field path."""


@dataclass(frozen=True)
class ResolvedTemplate:
    template_set: str
    template: dict[str, Any]
    values: dict[str, dict[str, Any]]
    draft: bool
    tbd_items: tuple[str, ...]
    tbd_presence_items: tuple[str, ...]


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BayTemplateError(
            f"{path}:{exc.lineno}:{exc.colno}: invalid {label} JSON: {exc.msg}"
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise BayTemplateError(f"{path}: could not read {label}: {exc}") from exc
    if not isinstance(value, dict):
        raise BayTemplateError(f"{path}: expected a {label} JSON object")
    return value


def load_template_set(name: str) -> dict[str, Any]:
    """Load a named, editable template set from the assets directory."""
    if not isinstance(name, str) or not TEMPLATE_NAME_RE.fullmatch(name):
        raise BayTemplateError(f"Invalid template-set name: {name!r}")
    path = TEMPLATE_SETS_DIR / f"{name}.json"
    data = _read_json(path, "template set")
    if isinstance(data.get("schema_version"), bool) or data.get("schema_version") != 1:
        raise BayTemplateError(f"{path}.schema_version: expected 1")
    if data.get("template_set") != name:
        raise BayTemplateError(
            f"{path}.template_set: expected the file name {name!r}"
        )
    if data.get("status") != "draft":
        raise BayTemplateError(f"{path}.status: draft template sets must be marked 'draft'")
    templates = data.get("templates")
    if not isinstance(templates, list) or not templates:
        raise BayTemplateError(f"{path}.templates: expected a non-empty array")
    seen: set[str] = set()
    for index, template in enumerate(templates):
        template_path = f"{path}.templates[{index}]"
        if not isinstance(template, dict):
            raise BayTemplateError(f"{template_path}: expected an object")
        template_id = template.get("id")
        if not isinstance(template_id, str) or not TEMPLATE_NAME_RE.fullmatch(template_id):
            raise BayTemplateError(f"{template_path}.id: invalid template ID")
        if template_id in seen:
            raise BayTemplateError(f"{template_path}.id: duplicate template ID {template_id!r}")
        seen.add(template_id)
        if template.get("entity_type") not in {"bay", "section_link"}:
            raise BayTemplateError(
                f"{template_path}.entity_type: expected 'bay' or 'section_link'"
            )
        if not isinstance(template.get("path"), list) or not template["path"]:
            raise BayTemplateError(f"{template_path}.path: expected a non-empty array")
        if not isinstance(template.get("slots", {}), dict):
            raise BayTemplateError(f"{template_path}.slots: expected an object")
        for slot_id, slot in template.get("slots", {}).items():
            if not isinstance(slot_id, str) or not slot_id.strip():
                raise BayTemplateError(f"{template_path}.slots: slot names must be non-empty")
            if not isinstance(slot, dict) or slot.get("kind") not in {
                "presence",
                "parameter",
            }:
                raise BayTemplateError(
                    f"{template_path}.slots.{slot_id}: expected presence or parameter slot"
                )
            if not isinstance(slot.get("required"), bool):
                raise BayTemplateError(
                    f"{template_path}.slots.{slot_id}.required: expected a boolean"
                )
            if "default" not in slot:
                raise BayTemplateError(
                    f"{template_path}.slots.{slot_id}.default: required field is missing"
                )
            if slot["kind"] == "presence" and (
                not isinstance(slot["default"], str)
                or slot["default"] not in PRESENCE_VALUES
            ):
                raise BayTemplateError(
                    f"{template_path}.slots.{slot_id}.default: expected present, absent, or TBD"
                )
    return data


def load_transformer_template(template_id: str) -> dict[str, Any]:
    """Load a separate transformer template, not a transformer-bay template."""
    if not isinstance(template_id, str) or not TEMPLATE_NAME_RE.fullmatch(template_id):
        raise BayTemplateError(f"Invalid transformer template ID: {template_id!r}")
    stem = template_id.rsplit(".", 1)[-1]
    path = TRANSFORMER_TEMPLATES_DIR / f"{stem.replace('_', '-')}-draft.json"
    data = _read_json(path, "transformer template")
    if data.get("template_id") != template_id or data.get("entity_type") != "transformer":
        raise BayTemplateError(f"{path}: template ID or entity type does not match")
    terminal_map = data.get("terminal_map")
    if not isinstance(terminal_map, dict) or set(terminal_map) != {"hv", "lv"}:
        raise BayTemplateError(f"{path}.terminal_map: explicit hv and lv mappings are required")
    return data


def _validate_profile_record(record: Any, path: str) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise BayTemplateError(f"{path}: expected a value record")
    if set(record) != {"value", "source", "status"}:
        raise BayTemplateError(f"{path}: expected exactly value, source, and status")
    value = record["value"]
    if value is not None and not isinstance(value, (str, int, float, bool)):
        raise BayTemplateError(f"{path}.value: expected a scalar value or null (TBD)")
    if isinstance(value, float) and not math.isfinite(value):
        raise BayTemplateError(f"{path}.value: expected a finite number")
    status = record["status"]
    if not isinstance(status, str) or status not in {"confirmed", "unconfirmed"}:
        raise BayTemplateError(f"{path}.status: expected confirmed or unconfirmed")
    source = record["source"]
    if not isinstance(source, dict):
        raise BayTemplateError(f"{path}.source: expected an object")
    if source.get("kind") == "manual" and set(source) == {"kind"}:
        pass
    elif (
        source.get("kind") == "pts"
        and set(source) == {"kind", "page", "quoted_text"}
        and isinstance(source.get("page"), int)
        and not isinstance(source.get("page"), bool)
        and source["page"] > 0
        and isinstance(source.get("quoted_text"), str)
        and source["quoted_text"].strip()
    ):
        pass
    else:
        raise BayTemplateError(
            f"{path}.source: expected {{kind: manual}} or "
            "{kind: pts, page: positive integer, quoted_text: non-empty text}"
        )
    if (
        status == "confirmed"
        and (value is None or (isinstance(value, str) and value.strip().casefold() == "tbd"))
    ):
        raise BayTemplateError(f"{path}.status: a TBD value cannot be confirmed")
    return record


def validate_project_profile(profile: Any) -> dict[str, Any]:
    """Validate the project profile and its evidence/status envelopes."""
    if not isinstance(profile, dict):
        raise BayTemplateError("$.profile: expected an object")
    if isinstance(profile.get("schema_version"), bool) or profile.get("schema_version") != 1:
        raise BayTemplateError("$.profile.schema_version: expected 1")
    if set(profile) - {"schema_version", "name", "values"}:
        extra = sorted(set(profile) - {"schema_version", "name", "values"})
        raise BayTemplateError(f"$.profile.{extra[0]}: unknown field")
    name = profile.get("name")
    if name is not None and not isinstance(name, str):
        raise BayTemplateError("$.profile.name: expected a string or null")
    values = profile.get("values", {})
    if not isinstance(values, dict):
        raise BayTemplateError("$.profile.values: expected an object")
    for set_name, template_map in values.items():
        if not isinstance(set_name, str) or not TEMPLATE_NAME_RE.fullmatch(set_name):
            raise BayTemplateError("$.profile.values: invalid template-set key")
        if not isinstance(template_map, dict):
            raise BayTemplateError(f"$.profile.values.{set_name}: expected an object")
        for template_id, slots in template_map.items():
            if not isinstance(template_id, str) or not TEMPLATE_NAME_RE.fullmatch(template_id):
                raise BayTemplateError(
                    f"$.profile.values.{set_name}: invalid template ID key"
                )
            if not isinstance(slots, dict):
                raise BayTemplateError(
                    f"$.profile.values.{set_name}.{template_id}: expected an object"
                )
            for slot_id, record in slots.items():
                if not isinstance(slot_id, str) or not slot_id.strip():
                    raise BayTemplateError(
                        f"$.profile.values.{set_name}.{template_id}: invalid slot key"
                    )
                _validate_profile_record(
                    record, f"$.profile.values.{set_name}.{template_id}.{slot_id}"
                )
    return profile


def load_project_profile(path: str | Path) -> dict[str, Any]:
    """Read a project profile JSON file."""
    profile_path = Path(path)
    return validate_project_profile(_read_json(profile_path, "project profile"))


def project_profile_path(model: dict[str, Any], station_model_path: str | Path) -> Path:
    """Resolve the model's profile path relative to the station JSON."""
    relative = model.get("project_profile")
    if not isinstance(relative, str) or not relative.strip():
        raise BayTemplateError("$.project_profile: required for drawing; value is TBD")
    path = Path(relative)
    if path.is_absolute():
        raise BayTemplateError("$.project_profile: expected a path relative to station_model.json")
    return Path(station_model_path).resolve().parent / path


def _profile_slots(
    profile: dict[str, Any], template_set: str, template_id: str
) -> dict[str, Any]:
    values = profile.get("values", {})
    sets = values.get(template_set, {})
    if not isinstance(sets, dict):
        raise BayTemplateError(f"$.profile.values.{template_set}: expected an object")
    slots = sets.get(template_id, {})
    if not isinstance(slots, dict):
        raise BayTemplateError(
            f"$.profile.values.{template_set}.{template_id}: expected an object"
        )
    return slots


def resolve_template(
    template_set_name: str,
    template: dict[str, Any],
    profile: dict[str, Any],
    *,
    bay_overrides: dict[str, Any] | None = None,
    allow_required_tbd: bool = False,
) -> ResolvedTemplate:
    """Resolve slot values with bay override > profile > template default."""
    validate_project_profile(profile)
    template_id = template["id"]
    overrides = bay_overrides or {}
    if not isinstance(overrides, dict):
        raise BayTemplateError(f"{template_id}.overrides: expected an object")
    slots = template.get("slots", {})
    unknown_overrides = overrides.keys() - slots.keys()
    if unknown_overrides:
        slot = sorted(unknown_overrides)[0]
        raise BayTemplateError(f"{template_id}.overrides.{slot}: unknown template slot")
    profile_slots = _profile_slots(profile, template_set_name, template_id)
    unknown_profile = profile_slots.keys() - slots.keys()
    if unknown_profile:
        slot = sorted(unknown_profile)[0]
        raise BayTemplateError(
            f"$.profile.values.{template_set_name}.{template_id}.{slot}: unknown template slot"
        )

    resolved: dict[str, dict[str, Any]] = {}
    tbd_items: list[str] = []
    tbd_presence_items: list[str] = []
    draft = template.get("status", "draft") != "approved"
    for slot_id, definition in slots.items():
        if slot_id in overrides:
            value_record = _validate_profile_record(
                overrides[slot_id], f"{template_id}.overrides.{slot_id}"
            )
            origin = "bay_override"
        elif slot_id in profile_slots:
            value_record = _validate_profile_record(
                profile_slots[slot_id],
                f"$.profile.values.{template_set_name}.{template_id}.{slot_id}",
            )
            origin = "project_profile"
        else:
            default_value = definition["default"]
            value_record = {
                "value": default_value,
                "source": {"kind": "template_default"},
                "status": "unconfirmed" if default_value == "TBD" else "confirmed",
            }
            origin = "template_default"
        value = value_record["value"]
        if definition["kind"] == "presence" and (
            not isinstance(value, str) or value not in PRESENCE_VALUES
        ):
            raise BayTemplateError(
                f"{template_id}.{slot_id}: presence value must be present, absent, or TBD"
            )
        is_tbd = value is None or (
            isinstance(value, str) and value.strip().casefold() == "tbd"
        )
        if is_tbd:
            tbd_items.append(slot_id)
            if definition["kind"] == "presence":
                tbd_presence_items.append(slot_id)
            if definition["required"] and not allow_required_tbd:
                raise BayTemplateError(
                    f"{template_id}.{slot_id}: required value is TBD; drawing is blocked"
                )
        if value_record["status"] == "unconfirmed":
            draft = True
        resolved[slot_id] = {
            "value": value,
            "source": value_record["source"],
            "status": value_record["status"],
            "origin": origin,
        }
    return ResolvedTemplate(
        template_set_name,
        template,
        resolved,
        draft or bool(tbd_items),
        tuple(tbd_items),
        tuple(tbd_presence_items),
    )


def _selected_template_set(model: dict[str, Any], level: dict[str, Any]) -> str:
    selected = level.get("template_set") or model.get("template_set")
    if not isinstance(selected, str) or not selected.strip():
        level_id = level.get("id", "?")
        raise BayTemplateError(
            f"$.voltage_levels[{level_id}].template_set: TBD; set a station or "
            "voltage-level template_set before drawing"
        )
    return selected


def _check_arrangement(level: dict[str, Any]) -> None:
    arrangement = level.get("arrangement")
    level_id = level.get("id", "?")
    if arrangement is None:
        raise BayTemplateError(
            f"$.voltage_levels[{level_id}].arrangement: TBD; drawing requires an "
            "explicit single_busbar, double_busbar, or multiple_busbar value"
        )
    if arrangement not in {"single_busbar", "double_busbar", "multiple_busbar"}:
        raise BayTemplateError(
            f"$.voltage_levels[{level_id}].arrangement: unsupported arrangement "
            f"{arrangement!r}"
        )
    count = len(level.get("busbars", []))
    expected = {"single_busbar": 1, "double_busbar": 2}.get(arrangement)
    if expected is not None and count != expected:
        raise BayTemplateError(
            f"$.voltage_levels[{level_id}].arrangement: {arrangement} requires "
            f"{expected} busbar(s), found {count}"
        )
    if arrangement == "multiple_busbar" and count < 3:
        raise BayTemplateError(
            f"$.voltage_levels[{level_id}].arrangement: multiple_busbar requires "
            f"at least three busbars, found {count}"
        )


def _find_template(template_set: dict[str, Any], template_id: str) -> dict[str, Any]:
    for template in template_set["templates"]:
        if template["id"] == template_id:
            return template
    raise BayTemplateError(
        f"Template {template_id!r} is not defined in template set "
        f"{template_set['template_set']!r}"
    )


def _check_connection_mode(template: dict[str, Any], count: int, path: str) -> None:
    mode = template["connection_mode"]
    expected = {
        "single_bus_connection": 1,
        "two_bus_connections": 2,
        "section_endpoints": 2,
    }.get(mode)
    if mode == "selector_bank":
        if count < 1:
            raise BayTemplateError(f"{path}.bus_connections: selector bank requires an explicit connection")
    elif expected is not None and count != expected:
        raise BayTemplateError(
            f"{path}: template {template['id']!r} requires {expected} connection(s), "
            f"found {count}"
        )
    elif mode not in {
        "selector_bank",
        "single_bus_connection",
        "two_bus_connections",
        "section_endpoints",
    }:
        raise BayTemplateError(f"{path}: unsupported connection mode {mode!r}")


def resolve_station_templates(
    model: dict[str, Any],
    station_model_path: str | Path,
) -> list[ResolvedTemplate]:
    """Validate drawing selections and resolve every selected bay/link template."""
    try:
        validate_station_model(model)
    except StationModelError as exc:
        raise BayTemplateError(str(exc)) from exc
    if not model.get("template_set"):
        raise BayTemplateError("$.template_set: TBD; required for drawing")
    profile = load_project_profile(project_profile_path(model, station_model_path))
    results: list[ResolvedTemplate] = []
    set_cache: dict[str, dict[str, Any]] = {}
    for level_index, level in enumerate(model.get("voltage_levels", [])):
        _check_arrangement(level)
        set_name = _selected_template_set(model, level)
        if set_name not in set_cache:
            set_cache[set_name] = load_template_set(set_name)
        template_set = set_cache[set_name]
        for bay_index, bay in enumerate(level.get("bays", [])):
            path = f"$.voltage_levels[{level_index}].bays[{bay_index}]"
            bay_type = bay.get("type")
            template_id = bay.get("template_id")
            if not isinstance(template_id, str) or not template_id.strip():
                raise BayTemplateError(f"{path}.template_id: TBD; required for drawing")
            template = _find_template(template_set, template_id)
            if template.get("entity_type") != "bay" or template.get("bay_type") != bay_type:
                raise BayTemplateError(
                    f"{path}.template_id: {template_id!r} does not match bay type {bay_type!r}"
                )
            medium = bay.get("medium")
            expected_medium = template.get("medium")
            if expected_medium is not None:
                if medium in {"TBD", None}:
                    raise BayTemplateError(
                        f"{path}.medium: TBD; confirm {expected_medium!r} or select "
                        "the matching line template"
                    )
                if medium != expected_medium:
                    raise BayTemplateError(
                        f"{path}.medium: {medium!r} conflicts with template "
                        f"{template_id!r} ({expected_medium!r})"
                    )
            _check_connection_mode(template, len(bay.get("bus_connections", [])), path)
            results.append(
                resolve_template(
                    set_name,
                    template,
                    profile,
                    bay_overrides=bay.get("overrides"),
                )
            )
        for link_index, link in enumerate(level.get("section_links", [])):
            path = f"$.voltage_levels[{level_index}].section_links[{link_index}]"
            template_id = link.get("template_id")
            if not isinstance(template_id, str) or not template_id.strip():
                raise BayTemplateError(f"{path}.template_id: TBD; required for drawing")
            template = _find_template(template_set, template_id)
            if (
                template.get("entity_type") != "section_link"
                or template.get("section_link_type") != link.get("type")
            ):
                raise BayTemplateError(
                    f"{path}.template_id: {template_id!r} does not match section-link "
                    f"type {link.get('type')!r}"
                )
            _check_connection_mode(template, 2, path)
            results.append(resolve_template(set_name, template, profile))

    levels_by_id = {level["id"]: level for level in model.get("voltage_levels", [])}
    for transformer_index, transformer in enumerate(model.get("transformers", [])):
        path = f"$.transformers[{transformer_index}]"
        hv_level = levels_by_id[transformer["hv"]["voltage_level_id"]]
        lv_level = levels_by_id[transformer["lv"]["voltage_level_id"]]
        hv_set_name = _selected_template_set(model, hv_level)
        lv_set_name = _selected_template_set(model, lv_level)
        for selected_set in (hv_set_name, lv_set_name):
            if selected_set not in set_cache:
                set_cache[selected_set] = load_template_set(selected_set)
        hv_template_id = set_cache[hv_set_name].get("transformer_template_id")
        lv_template_id = set_cache[lv_set_name].get("transformer_template_id")
        if not hv_template_id or hv_template_id != lv_template_id:
            raise BayTemplateError(
                f"{path}: HV and outgoing voltage-level template sets must select "
                "the same separate transformer template"
            )
        load_transformer_template(hv_template_id)
    return results


def _library_for_symbol(
    libraries: SymbolLibraries, symbol: str
) -> ezdxf.EzDxf:
    candidates = tuple(libraries.values()) if isinstance(libraries, Mapping) else (libraries,)
    for library in candidates:
        if symbol in library.blocks:
            block = library.blocks[symbol]
            if len(block) == 0:
                raise BayTemplateError(
                    f"Symbol block {symbol!r} exists but is empty in its source library"
                )
            return library
    raise BayTemplateError(
        f"Required symbol block {symbol!r} is missing from the selected symbol sets"
    )


def _connection_map(
    libraries: SymbolLibraries, symbol: str
) -> dict[str, BlockConnectionPoint]:
    source = _library_for_symbol(libraries, symbol)
    points = connection_points_from_block(source, symbol)
    return {point.name: point for point in points}


def _ensure_preview_block(
    target: ezdxf.EzDxf, libraries: SymbolLibraries, symbol: str
) -> None:
    source = _library_for_symbol(libraries, symbol)
    if symbol not in target.blocks:
        try:
            importer = Importer(source, target)
            importer.import_block(symbol, rename=False)
            importer.finalize()
        except (ValueError, ezdxf.DXFError) as exc:
            raise BayTemplateError(
                f"Could not import required symbol block {symbol!r}: {exc}"
            ) from exc
    if symbol not in target.blocks or len(target.blocks[symbol]) == 0:
        raise BayTemplateError(
            f"Symbol block {symbol!r} could not be copied into the preview DXF"
        )
    if not target.appids.has_entry(CONNECTION_APPID):
        target.appids.add(CONNECTION_APPID)
    source_points = [
        entity
        for entity in source.blocks[symbol]
        if entity.dxftype() == "POINT" and entity.has_xdata(CONNECTION_APPID)
    ]
    target_points = [
        entity for entity in target.blocks[symbol] if entity.dxftype() == "POINT"
    ]
    if not source_points:
        raise BayTemplateError(
            f"Symbol block {symbol!r} has no named connection-point metadata"
        )
    for source_point in source_points:
        source_location = source_point.dxf.location
        matches = [
            point
            for point in target_points
            if math.isclose(
                point.dxf.location.x, source_location.x, abs_tol=_EPSILON
            )
            and math.isclose(
                point.dxf.location.y, source_location.y, abs_tol=_EPSILON
            )
        ]
        if len(matches) != 1:
            raise BayTemplateError(
                f"Imported block {symbol!r} does not preserve a unique named "
                "connection-point marker"
            )
        matches[0].set_xdata(
            CONNECTION_APPID,
            list(source_point.get_xdata(CONNECTION_APPID)),
        )
    if len(connection_points_from_block(target, symbol)) != len(source_points):
        raise BayTemplateError(
            f"Imported block {symbol!r} lost named connection-point metadata"
        )


def _device_label(
    space: Any,
    role: str,
    insert: tuple[float, float],
    rotation: float,
    *,
    detail: str | None = None,
    location: tuple[float, float] | None = None,
) -> Any:
    label = role.replace("_", " ").upper()
    if detail:
        label = f"{label} | {detail}"
    if location is None:
        if abs(rotation) % 180 == 90:
            location = (insert[0] + 8.0, insert[1] + 14.0)
        else:
            location = (insert[0] + 19.0, insert[1] - 2.0)
    return space.add_text(
        label,
        dxfattribs={
            "layer": "SLD_DEVICE_LABEL",
            "height": 4.0,
            "insert": location,
        },
    )


def _add_preview_blockref(
    space: Any,
    libraries: SymbolLibraries,
    symbol: str,
    insert: tuple[float, float],
    *,
    rotation: float,
    layer: str,
    role: str,
    detail: str | None = None,
    label_location: tuple[float, float] | None = None,
) -> None:
    _ensure_preview_block(space.doc, libraries, symbol)
    blockref = space.add_blockref(
        symbol,
        insert,
        dxfattribs={"layer": layer, "rotation": rotation},
    )
    if not space.doc.appids.has_entry(ROLE_LABEL_APPID):
        space.doc.appids.add(ROLE_LABEL_APPID)
    label = _device_label(
        space, role, insert, rotation, detail=detail, location=label_location
    )
    label.set_xdata(ROLE_LABEL_APPID, [(1000, blockref.dxf.handle)])


def _entity_bounds(entity: Any) -> tuple[float, float, float, float]:
    extents = bbox.extents([entity])
    return (
        extents.extmin.x,
        extents.extmin.y,
        extents.extmax.x,
        extents.extmax.y,
    )


def _bounds_overlap(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> bool:
    return (
        first[0] < second[2] - _EPSILON
        and second[0] < first[2] - _EPSILON
        and first[1] < second[3] - _EPSILON
        and second[1] < first[3] - _EPSILON
    )


def _line_crosses_bounds(
    line: Any, bounds: tuple[float, float, float, float]
) -> bool:
    clearance = 0.05
    start = line.dxf.start
    end = line.dxf.end
    if math.isclose(start.y, end.y, abs_tol=_EPSILON):
        return (
            bounds[1] + clearance < start.y < bounds[3] - clearance
            and max(min(start.x, end.x), bounds[0])
            < min(max(start.x, end.x), bounds[2]) - clearance
        )
    if math.isclose(start.x, end.x, abs_tol=_EPSILON):
        return (
            bounds[0] + clearance < start.x < bounds[2] - clearance
            and max(min(start.y, end.y), bounds[1])
            < min(max(start.y, end.y), bounds[3]) - clearance
        )
    raise BayTemplateError("Preview wire routing must remain orthogonal")


def _position_device_labels(space: Any) -> None:
    """Place device labels after all symbols and wires are present."""
    inserts = {
        insert.dxf.handle: insert for insert in space.query("INSERT")
    }
    labels = list(space.query("TEXT[layer=='SLD_DEVICE_LABEL']"))
    fixed_texts = [
        text
        for text in space.query("TEXT")
        if text.dxf.layer != "SLD_DEVICE_LABEL"
    ]
    wires = list(space.query("LINE[layer=='SLD_WIRES']"))
    symbol_bounds = {
        handle: _entity_bounds(insert) for handle, insert in inserts.items()
    }
    all_symbol_bounds = list(symbol_bounds.items())
    placed_labels: list[Any] = []

    for label in labels:
        xdata = label.get_xdata(ROLE_LABEL_APPID)
        if not xdata or xdata[0].code != 1000 or xdata[0].value not in inserts:
            raise BayTemplateError(
                f"Device label {label.dxf.text!r} has no associated block reference"
            )
        owner_handle = xdata[0].value
        owner_bounds = symbol_bounds[owner_handle]
        width_bounds = _entity_bounds(label)
        label_width = width_bounds[2] - width_bounds[0]
        label_height = width_bounds[3] - width_bounds[1]
        center_x = (owner_bounds[0] + owner_bounds[2]) / 2.0
        center_y = (owner_bounds[1] + owner_bounds[3]) / 2.0
        offsets = (0.0, 12.0, -12.0, 24.0, -24.0, 36.0, -36.0, 48.0, -48.0)
        candidates = []
        for offset in offsets:
            candidates.extend(
                [
                    (owner_bounds[2] + 5.0, center_y - label_height / 2 + offset),
                    (
                        owner_bounds[0] - label_width - 5.0,
                        center_y - label_height / 2 + offset,
                    ),
                    (
                        center_x - label_width / 2 + offset,
                        owner_bounds[3] + 5.0,
                    ),
                    (
                        center_x - label_width / 2 + offset,
                        owner_bounds[1] - label_height - 5.0,
                    ),
                ]
            )
        placed = False
        for candidate in candidates:
            label.dxf.insert = candidate
            label_bounds = _entity_bounds(label)
            if any(
                other_handle != owner_handle
                and _bounds_overlap(label_bounds, other_bounds)
                for other_handle, other_bounds in all_symbol_bounds
            ):
                continue
            if any(
                _bounds_overlap(label_bounds, _entity_bounds(text))
                for text in fixed_texts + placed_labels
            ):
                continue
            if any(_line_crosses_bounds(wire, label_bounds) for wire in wires):
                continue
            placed_labels.append(label)
            placed = True
            break
        if not placed:
            raise BayTemplateError(
                f"Could not place device label {label.dxf.text!r} without overlap"
            )


def _rotated(point: BlockConnectionPoint, rotation: float) -> tuple[float, float]:
    angle = math.radians(rotation)
    return (
        point.x_mm * math.cos(angle) - point.y_mm * math.sin(angle),
        point.x_mm * math.sin(angle) + point.y_mm * math.cos(angle),
    )


def _world_point(
    insert: tuple[float, float], point: BlockConnectionPoint, rotation: float
) -> tuple[float, float]:
    x, y = _rotated(point, rotation)
    return insert[0] + x, insert[1] + y


def _add_wire(
    space: Any,
    start: tuple[float, float],
    end: tuple[float, float],
    layer: str,
) -> None:
    if math.dist(start, end) > _EPSILON:
        space.add_line(start, end, dxfattribs={"layer": layer})


def _place_series_block(
    space: Any,
    libraries: SymbolLibraries,
    symbol: str,
    inner_terminal: str,
    outer_terminal: str,
    current: tuple[float, float],
    *,
    rotation: float = 0.0,
    layer: str = "SLD_DEVICES",
    role: str,
    detail: str | None = None,
    label_after: tuple[float, float] | None = None,
) -> tuple[float, float]:
    points = _connection_map(libraries, symbol)
    for terminal in (inner_terminal, outer_terminal):
        if terminal not in points:
            raise BayTemplateError(
                f"Symbol {symbol!r} is missing named connection point {terminal!r}"
            )
    inner = _rotated(points[inner_terminal], rotation)
    insert = (current[0] - inner[0], current[1] - inner[1])
    inner_world = _world_point(insert, points[inner_terminal], rotation)
    outer_world = _world_point(insert, points[outer_terminal], rotation)
    _add_wire(space, current, inner_world, "SLD_WIRES")
    _add_preview_blockref(
        space,
        libraries,
        symbol,
        insert,
        layer=layer,
        rotation=rotation,
        role=role,
        detail=detail,
        label_location=(
            (outer_world[0] + label_after[0] * 42.0, outer_world[1] - 2.0)
            if label_after is not None
            else None
        ),
    )
    return outer_world


def _place_single_terminal_block(
    space: Any,
    libraries: SymbolLibraries,
    symbol: str,
    terminal: str,
    current: tuple[float, float],
    direction: tuple[float, float],
    *,
    rotation: float = 0.0,
    role: str,
    detail: str | None = None,
    lead_distance: float = 35.0,
) -> tuple[float, float]:
    points = _connection_map(libraries, symbol)
    if terminal not in points:
        raise BayTemplateError(
            f"Symbol {symbol!r} is missing named connection point {terminal!r}"
        )
    endpoint = (
        current[0] + direction[0] * lead_distance,
        current[1] + direction[1] * lead_distance,
    )
    insert = (
        endpoint[0] - _rotated(points[terminal], rotation)[0],
        endpoint[1] - _rotated(points[terminal], rotation)[1],
    )
    _add_wire(space, current, endpoint, "SLD_WIRES")
    _add_preview_blockref(
        space,
        libraries,
        symbol,
        insert,
        layer="SLD_DEVICES",
        rotation=rotation,
        role=role,
        detail=detail,
        label_location=(
            (endpoint[0] + direction[0] * 42.0, endpoint[1] - 2.0)
            if direction[0]
            else None
        ),
    )
    return endpoint


def _add_tbd_marker(
    space: Any,
    anchor: tuple[float, float],
    *,
    side: float = 1.0,
    distance: float = 125.0,
    leader: bool = True,
    width: float = 28.0,
    height: float = 18.0,
) -> None:
    x = anchor[0] + side * distance
    y = anchor[1]
    center = (x, y)
    wire_end = (x - side * width / 2.0, y)
    if leader:
        _add_wire(space, anchor, wire_end, "SLD_WIRES")
        space.add_point(wire_end, dxfattribs={"layer": "SLD_TBD"})
    space.add_lwpolyline(
        [
            (x - width / 2, y - height / 2),
            (x + width / 2, y - height / 2),
            (x + width / 2, y + height / 2),
            (x - width / 2, y + height / 2),
            (x - width / 2, y - height / 2),
        ],
        dxfattribs={"layer": "SLD_TBD"},
    )
    space.add_text(
        "TBD",
        dxfattribs={
            "layer": "SLD_TBD",
            "height": 5.0,
            "insert": (x + side * (width / 2 + 3), y - 2),
        },
    )


def _draw_tbd_placeholder(
    space: Any,
    item: dict[str, Any],
    current: tuple[float, float],
) -> tuple[float, float]:
    width = 120.0
    height = 36.0
    top = (current[0], current[1] - 32.0)
    bottom = (current[0], top[1] - height)
    _add_wire(space, current, top, "SLD_WIRES")
    space.add_point(current, dxfattribs={"layer": "SLD_TBD"})
    space.add_point(top, dxfattribs={"layer": "SLD_TBD"})
    space.add_lwpolyline(
        [
            (current[0] - width / 2, top[1]),
            (current[0] + width / 2, top[1]),
            (current[0] + width / 2, bottom[1]),
            (current[0] - width / 2, bottom[1]),
            (current[0] - width / 2, top[1]),
        ],
        dxfattribs={"layer": "SLD_TBD", "linetype": "SLD_DASHED"},
    )
    label = item.get("label")
    if not isinstance(label, str) or not label.strip():
        raise BayTemplateError(
            f"placeholder {item.get('id', '?')!r}: a non-empty label is required"
        )
    space.add_text(
        label,
        dxfattribs={
            "layer": "SLD_TBD",
            "height": 5.0,
            "insert": (current[0] - width / 2 + 5.0, bottom[1] + height / 2 - 2.5),
        },
    )
    return bottom


def _add_tap_marker(space: Any, position: tuple[float, float]) -> None:
    hatch = space.add_hatch(color=2, dxfattribs={"layer": "SLD_TAPS"})
    hatch.set_solid_fill(color=2)
    hatch.paths.add_edge_path().add_arc(
        position,
        radius=1.8,
        start_angle=0.0,
        end_angle=360.0,
    )


def _add_bus_marker(space: Any, position: tuple[float, float]) -> None:
    space.add_point(position, dxfattribs={"layer": "SLD_BUS"})


def _add_external_marker(space: Any, position: tuple[float, float], label: str) -> None:
    space.add_point(position, dxfattribs={"layer": "SLD_EXTERNAL"})
    space.add_text(
        label,
        dxfattribs={
            "layer": "SLD_EXTERNAL_LABEL",
            "height": 5.0,
            "insert": (position[0] + 8.0, position[1] - 2.0),
        },
    )


def _slot_value(resolved: ResolvedTemplate, slot_id: str | None) -> str:
    if slot_id is None:
        return "present"
    slot = resolved.values.get(slot_id)
    if slot is None:
        raise BayTemplateError(
            f"{resolved.template['id']}.{slot_id}: referenced slot is not declared"
        )
    value = slot["value"]
    return "TBD" if value is None else str(value)


def _slot_kind(resolved: ResolvedTemplate, slot_id: str | None) -> str | None:
    if slot_id is None:
        return None
    definition = resolved.template.get("slots", {}).get(slot_id)
    if definition is None:
        raise BayTemplateError(
            f"{resolved.template['id']}.{slot_id}: referenced slot is not declared"
        )
    return definition["kind"]


def _draw_branch(
    space: Any,
    libraries: SymbolLibraries,
    branch: dict[str, Any],
    node: tuple[float, float],
    resolved: ResolvedTemplate,
    tbd_markers: list[str],
) -> None:
    state = _slot_value(resolved, branch.get("slot"))
    if branch.get("slot") is not None and _slot_kind(
        resolved, branch.get("slot")
    ) != "presence":
        raise BayTemplateError(
            f"{resolved.template['id']}.{branch['slot']}: branch slot must be a presence slot"
        )
    if state == "absent":
        return
    side = branch.get("side", "right")
    sign = -1.0 if side == "left" else 1.0
    if state == "TBD":
        _add_tbd_marker(space, node, side=sign)
        tbd_markers.append(branch["id"])
        return
    devices = branch.get("devices")
    if devices is None:
        _place_single_terminal_block(
            space,
            libraries,
            branch["symbol"],
            branch["terminal"],
            node,
            (sign, 0.0),
            rotation=90.0 if sign > 0 else -90.0,
            role=branch["id"],
            lead_distance=_BRANCH_OFFSET + 35.0,
        )
        return
    current = node
    for index, device in enumerate(devices):
        rotation = 90.0 if sign > 0 else -90.0
        if "terminal" in device:
            endpoint = _place_single_terminal_block(
                space,
                libraries,
                device["symbol"],
                device["terminal"],
                current,
                (sign, 0.0),
                rotation=rotation,
                role=device["id"],
                lead_distance=(
                    _BRANCH_OFFSET + 35.0 if index == 0 else 35.0
                ),
            )
            if index < len(devices) - 1:
                raise BayTemplateError(
                    f"{resolved.template['id']}.{branch['id']}: one-terminal branch device "
                    "must be last"
                )
            current = endpoint
        else:
            distance = _BRANCH_OFFSET + 30.0 if index == 0 else 30.0
            desired_input = (current[0] + sign * distance, current[1])
            current = _place_series_block(
                space,
                libraries,
                device["symbol"],
                device["inner_terminal"],
                device["outer_terminal"],
                desired_input,
                rotation=rotation,
                role=device["id"],
            )
            if index == 0:
                _add_wire(space, node, desired_input, "SLD_WIRES")


def _draw_path_device(
    space: Any,
    libraries: SymbolLibraries,
    item: dict[str, Any],
    current: tuple[float, float],
    resolved: ResolvedTemplate,
    tbd_markers: list[str],
    *,
    lead_distance: float = 35.0,
) -> tuple[float, float]:
    if "slot" in item:
        state = _slot_value(resolved, item["slot"])
        if _slot_kind(resolved, item["slot"]) != "presence":
            raise BayTemplateError(
                f"{resolved.template['id']}.{item['slot']}: device slot must be a presence slot"
            )
        if state == "absent":
            return current
        if state == "TBD":
            endpoint = (current[0], current[1] - 34.0)
            _add_wire(space, current, endpoint, "SLD_WIRES")
            space.add_point(current, dxfattribs={"layer": "SLD_TBD"})
            space.add_point(endpoint, dxfattribs={"layer": "SLD_TBD"})
            _add_tbd_marker(
                space,
                (current[0], (current[1] + endpoint[1]) / 2),
                leader=False,
            )
            tbd_markers.append(item["id"])
            return endpoint
    if "terminal" in item:
        return _place_single_terminal_block(
            space,
            libraries,
            item["symbol"],
            item["terminal"],
            current,
            (0.0, -1.0),
            role=item["id"],
            lead_distance=lead_distance,
        )
    detail = None
    if item["symbol"] == "legend-current-transformer":
        slot = resolved.values.get(f"{item['id']}.core_count")
        if slot is not None:
            value = slot["value"]
            detail = "cores: TBD" if value is None or value == "TBD" else f"cores: {value}"
    return _place_series_block(
        space,
        libraries,
        item["symbol"],
        item["inner_terminal"],
        item["outer_terminal"],
        current,
        role=item["id"],
        detail=detail,
    )


def _add_template_layers(doc: ezdxf.EzDxf) -> None:
    doc.header["$INSUNITS"] = 4
    if "SLD_DASHED" not in doc.linetypes:
        doc.linetypes.new(
            "SLD_DASHED",
            dxfattribs={
                "pattern": [6.0, 4.0, -2.0],
                "description": "Draft TBD placeholder outline",
            },
        )
    for name, color in (
        ("SLD_DEVICES", 7),
        ("SLD_WIRES", 4),
        ("SLD_TEXT", 7),
        ("SLD_TBD", 1),
        ("SLD_DEVICE_LABEL", 7),
        ("SLD_TAPS", 2),
        ("SLD_BUS", 4),
        ("SLD_EXTERNAL", 3),
        ("SLD_EXTERNAL_LABEL", 3),
    ):
        if name not in doc.layers:
            doc.layers.new(name, dxfattribs={"color": color, "lineweight": 25})


@contextmanager
def _fixed_preview_metadata():
    with _PREVIEW_METADATA_LOCK:
        previous = ezdxf.options.write_fixed_meta_data_for_testing
        ezdxf.options.write_fixed_meta_data_for_testing = True
        try:
            yield
        finally:
            ezdxf.options.write_fixed_meta_data_for_testing = previous


def _new_preview_document() -> ezdxf.EzDxf:
    with _fixed_preview_metadata():
        return ezdxf.new("R2018")


def _save_preview_document(doc: ezdxf.EzDxf, path: str | Path) -> None:
    with _fixed_preview_metadata():
        doc.saveas(path)


def render_template_preview(
    template_set_name: str,
    template: dict[str, Any],
    libraries: SymbolLibraries,
    *,
    profile: dict[str, Any] | None = None,
) -> ezdxf.EzDxf:
    """Render one illustrative template with connected symbol blocks and wires."""
    resolved = resolve_template(
        template_set_name,
        template,
        profile or {"schema_version": 1, "values": {}},
        allow_required_tbd=True,
    )
    doc = _new_preview_document()
    _add_template_layers(doc)
    space = doc.modelspace()
    tbd_markers: list[str] = []
    current = (0.0, 130.0)
    connection_mode = template.get("connection_mode")
    selector = template.get("selector")
    bus_connection = current
    if selector:
        selector_current = _place_series_block(
            space,
            libraries,
            selector["symbol"],
            selector["inner_terminal"],
            selector["outer_terminal"],
            current,
            role="selector DS",
        )
        _add_tap_marker(space, selector_current)
        _draw_branch(
            space,
            libraries,
            selector["earthing_branch"],
            selector_current,
            resolved,
            tbd_markers,
        )
        current = selector_current
        space.add_text(
            "ONE SELECTOR SHOWN; REPEAT PER DECLARED BUS CONNECTION",
            dxfattribs={"layer": "SLD_TEXT", "height": 4.0, "insert": (70.0, 165.0)},
        )

    if connection_mode == "selector_bank" or connection_mode in {
        "single_bus_connection",
        "two_bus_connections",
        "section_endpoints",
    }:
        _add_wire(space, (0.0, 155.0), bus_connection, "SLD_WIRES")
        _add_bus_marker(space, (0.0, 155.0))
        start_label = (
            "SECTION FROM"
            if connection_mode == "section_endpoints"
            else "BUS A"
            if connection_mode == "two_bus_connections"
            else "BUS CONNECTION"
        )
    else:
        start_label = "CONNECTION"
    if template.get("busbar_branches"):
        for branch in template["busbar_branches"]:
            _add_tap_marker(space, current)
            _draw_branch(space, libraries, branch, current, resolved, tbd_markers)
    space.add_text(
        start_label,
        dxfattribs={"layer": "SLD_TEXT", "height": 5.0, "insert": (12.0, 154.0)},
    )

    terminal_end = False
    previous_physical_device = bool(selector)
    for item in template["path"]:
        if item.get("kind") == "tap":
            tap_node = (current[0], current[1] - _TAP_SPACING)
            _add_wire(space, current, tap_node, "SLD_WIRES")
            current = tap_node
            _add_tap_marker(space, current)
            for branch in item.get("branches", []):
                _draw_branch(space, libraries, branch, current, resolved, tbd_markers)
            previous_physical_device = False
        elif item.get("kind") == "placeholder":
            current = _draw_tbd_placeholder(space, item, current)
            terminal_end = True
            previous_physical_device = False
        elif item.get("kind") == "device":
            state = _slot_value(resolved, item.get("slot"))
            is_absent = state == "absent"
            is_placeholder = state == "TBD"
            lead_distance = 35.0
            if previous_physical_device and not is_placeholder and not is_absent:
                if "terminal" in item:
                    lead_distance += 5.0
                else:
                    next_device_start = (current[0], current[1] - 5.0)
                    _add_wire(space, current, next_device_start, "SLD_WIRES")
                    current = next_device_start
            if not is_absent and not is_placeholder:
                previous_physical_device = True
            elif is_placeholder:
                previous_physical_device = False
            current = _draw_path_device(
                space,
                libraries,
                item,
                current,
                resolved,
                tbd_markers,
                lead_distance=lead_distance,
            )
            if "terminal" in item:
                terminal_end = True
        else:
            raise BayTemplateError(
                f"{template_set_name}.{template['id']}: unsupported path item "
                f"{item.get('kind')!r}"
            )

    if not terminal_end:
        end_point = (current[0], current[1] - 35.0)
        _add_wire(space, current, end_point, "SLD_WIRES")
        bay_type = template.get("bay_type")
        end_label = {
            "line": "LINE",
            "outgoing": "CABLE",
            "bus_coupler": "BUS B",
            "transformer_hv": "TRANSFORMER",
            "transformer_lv": "TRANSFORMER",
            "bus_vt": "VOLTAGE TRANSFORMER",
        }.get(
            bay_type,
            "SECTION TO"
            if connection_mode == "section_endpoints"
            else "CONNECTION",
        )
        _add_external_marker(space, end_point, end_label)

    transformer_note = (
        "TRANSFORMER SHOWN SEPARATELY"
        if template.get("bay_type") == "transformer_hv"
        else None
    )
    if transformer_note:
        space.add_text(
            transformer_note,
            dxfattribs={"layer": "SLD_TEXT", "height": 4.0, "insert": (45.0, current[1] - 15.0)},
        )
    space.add_text(
        f"DRAFT TEMPLATE PREVIEW: {template_set_name} / {template['id']}",
        dxfattribs={"layer": "SLD_TBD", "height": 7.0, "insert": (-90.0, 185.0)},
    )
    tbd_x = 145.0
    tbd_y = 150.0
    has_tbd_placeholder = any(
        item.get("kind") == "placeholder" for item in template.get("path", [])
    )
    space.add_text(
        "TBD ITEMS" if resolved.tbd_items or has_tbd_placeholder else "NO TBD ITEMS",
        dxfattribs={"layer": "SLD_TBD", "height": 5.0, "insert": (tbd_x, tbd_y)},
    )
    for slot_id in resolved.tbd_items:
        tbd_y -= 10.0
        space.add_text(
            f"TBD: {slot_id}",
            dxfattribs={"layer": "SLD_TBD", "height": 4.0, "insert": (tbd_x, tbd_y)},
        )
    _position_device_labels(space)
    doc.audit()
    return doc


def render_transformer_preview(
    transformer_template: dict[str, Any],
    libraries: SymbolLibraries,
) -> ezdxf.EzDxf:
    """Render the shared transformer once with an explicit HV/LV terminal map."""
    doc = _new_preview_document()
    _add_template_layers(doc)
    space = doc.modelspace()
    symbol = transformer_template["symbol"]
    points = _connection_map(libraries, symbol)
    terminal_map = transformer_template["terminal_map"]
    for side in ("hv", "lv"):
        if terminal_map[side] not in points:
            raise BayTemplateError(
                f"{transformer_template['template_id']}.terminal_map.{side}: "
                f"symbol {symbol!r} has no point {terminal_map[side]!r}"
            )
    _add_preview_blockref(
        space,
        libraries,
        symbol,
        (0.0, 0.0),
        layer="SLD_DEVICES",
        rotation=0.0,
        role="shared two-winding transformer",
    )
    hv = points[terminal_map["hv"]]
    lv = points[terminal_map["lv"]]
    hv_world = (hv.x_mm, hv.y_mm)
    lv_world = (lv.x_mm, lv.y_mm)
    hv_end = (hv_world[0], hv_world[1] + 35.0)
    lv_end = (lv_world[0], lv_world[1] - 35.0)
    _add_wire(space, hv_world, hv_end, "SLD_WIRES")
    _add_wire(space, lv_world, lv_end, "SLD_WIRES")
    _add_external_marker(space, hv_end, "HV CONNECTION")
    _add_external_marker(space, lv_end, "OUTGOING / LV CONNECTION")
    space.add_text(
        f"DRAFT TRANSFORMER TEMPLATE: {transformer_template['template_id']}",
        dxfattribs={"layer": "SLD_TBD", "height": 7.0, "insert": (-80.0, 85.0)},
    )
    space.add_text(
        "Optional SA / neutral equipment is not drawn until attachment nodes are approved.",
        dxfattribs={"layer": "SLD_TBD", "height": 4.0, "insert": (35.0, 65.0)},
    )
    _position_device_labels(space)
    doc.audit()
    return doc


def generate_template_previews(
    output_dir: str | Path = PREVIEW_DIR,
    *,
    symbol_set: str = "legend",
) -> list[Path]:
    """Generate an editable DRAFT preview DXF for each template in the assets."""
    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    libraries: dict[str, ezdxf.EzDxf] = {}
    if symbol_set != "legend":
        libraries[symbol_set] = load_symbol_library(symbol_set)
    libraries.setdefault("legend", load_symbol_library("legend"))
    libraries.setdefault("draft-switchgear", load_symbol_library("draft-switchgear"))
    outputs: list[Path] = []
    transformer_template_ids: set[str] = set()
    for path in sorted(TEMPLATE_SETS_DIR.glob("*.json")):
        template_set = load_template_set(path.stem)
        transformer_template_id = template_set.get("transformer_template_id")
        if isinstance(transformer_template_id, str):
            transformer_template_ids.add(transformer_template_id)
        for template in template_set["templates"]:
            document = render_template_preview(
                template_set["template_set"], template, libraries
            )
            filename = f"{template_set['template_set']}--{template['id'].replace('.', '-')}.dxf"
            output = target_dir / filename
            _save_preview_document(document, output)
            outputs.append(output)
    for template_id in sorted(transformer_template_ids):
        transformer = load_transformer_template(template_id)
        transformer_doc = render_transformer_preview(transformer, libraries)
        filename = f"{template_id.replace('.', '-').replace('_', '-')}-draft.dxf"
        transformer_output = target_dir / filename
        _save_preview_document(transformer_doc, transformer_output)
        outputs.append(transformer_output)
    return outputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate editable DRAFT DXF previews for data-driven bay templates."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=PREVIEW_DIR,
        help="preview directory (default: assets/bay_templates/previews)",
    )
    parser.add_argument(
        "--symbol-set",
        default="legend",
        help="named symbol set under assets/symbols (default: legend)",
    )
    args = parser.parse_args(argv)
    try:
        outputs = generate_template_previews(args.output_dir, symbol_set=args.symbol_set)
    except (BayTemplateError, OSError, ezdxf.DXFError) as exc:
        print(f"Template preview generation failed: {exc}", file=sys.stderr)
        return 1
    for path in outputs:
        print(path)
    print(f"Generated {len(outputs)} DRAFT template preview(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
