"""Validation and loading for the hand-authored station model JSON."""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import math
import sys
from typing import Any


SCHEMA_VERSION = 2
SUPPORTED_SCHEMA_VERSIONS = frozenset({1, SCHEMA_VERSION})
BAY_TYPES = frozenset(
    {
        "line",
        "transformer_hv",
        "transformer_lv",
        "bus_coupler",
        "outgoing",
        "statcom",
        "station_service",
        "bus_vt",
    }
)
SECTION_LINK_TYPES = frozenset({"breaker", "disconnector"})
STATUSES = frozenset({"in_service", "spare", "future"})
ARRANGEMENTS = frozenset({"single_busbar", "double_busbar", "multiple_busbar"})


class StationModelError(ValueError):
    """Station model validation error with actionable JSON field paths."""

    def __init__(self, errors: list[str]):
        self.errors = tuple(errors)
        super().__init__("Invalid station model:\n" + "\n".join(f"- {e}" for e in errors))


def _finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and (not isinstance(value, float) or math.isfinite(value))
    )


def _object(value: Any, path: str, errors: list[str]) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        errors.append(f"{path}: expected an object")
        return None
    return value


def _array(value: Any, path: str, errors: list[str]) -> list[Any] | None:
    if not isinstance(value, list):
        errors.append(f"{path}: expected an array")
        return None
    return value


def _required_string(obj: dict[str, Any], key: str, path: str, errors: list[str]) -> str | None:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{path}.{key}: expected a non-empty string")
        return None
    if value != value.strip():
        errors.append(f"{path}.{key}: leading or trailing whitespace is not allowed")
    return value.strip()


def _optional_name(obj: dict[str, Any], path: str, errors: list[str]) -> None:
    value = obj.get("name")
    if value is not None and not isinstance(value, str):
        errors.append(f"{path}.name: expected a string or null")


def _unknown_keys(
    obj: dict[str, Any], allowed: set[str], path: str, errors: list[str]
) -> None:
    for key in obj.keys() - allowed:
        errors.append(f"{path}.{key}: unknown field")


def _unique_id(value: str | None, path: str, seen: set[str], errors: list[str]) -> None:
    if value is None:
        return
    if value in seen:
        errors.append(f"{path}: duplicate id {value!r}")
    else:
        seen.add(value)


def _validate_ratings(obj: dict[str, Any], path: str, errors: list[str]) -> None:
    if "ratings" not in obj:
        return
    ratings = _object(obj["ratings"], f"{path}.ratings", errors)
    if ratings is None:
        return
    for name, value in ratings.items():
        rating_path = f"{path}.ratings.{name}"
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{rating_path}: rating name must be a non-empty string")
        elif value is not None and not isinstance(value, (str, int, float)):
            errors.append(f"{rating_path}: expected a number, string, or null (TBD)")
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            if isinstance(value, float) and not math.isfinite(value):
                errors.append(f"{rating_path}: value must be finite")
        elif isinstance(value, bool):
            errors.append(f"{rating_path}: boolean is not a valid rating")


def _validate_profile_value(value: Any, path: str, errors: list[str]) -> None:
    record = _object(value, path, errors)
    if record is None:
        return
    _unknown_keys(record, {"value", "source", "status"}, path, errors)
    if "value" not in record:
        errors.append(f"{path}.value: required field is missing")
    elif record["value"] is not None and not isinstance(
        record["value"], (str, int, float, bool)
    ):
        errors.append(f"{path}.value: expected a scalar value or null (TBD)")
    elif isinstance(record["value"], float) and not math.isfinite(record["value"]):
        errors.append(f"{path}.value: expected a finite number")
    status = record.get("status")
    if not isinstance(status, str) or status not in {"confirmed", "unconfirmed"}:
        errors.append(f"{path}.status: expected 'confirmed' or 'unconfirmed'")
    if record.get("value") is None or (
        isinstance(record.get("value"), str)
        and record["value"].strip().casefold() == "tbd"
    ):
        if status == "confirmed":
            errors.append(f"{path}.status: a TBD value cannot be confirmed")

    source = _object(record.get("source"), f"{path}.source", errors)
    if source is None:
        return
    kind = source.get("kind")
    if kind == "manual":
        _unknown_keys(source, {"kind"}, f"{path}.source", errors)
    elif kind == "pts":
        _unknown_keys(source, {"kind", "page", "quoted_text"}, f"{path}.source", errors)
        page = source.get("page")
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            errors.append(f"{path}.source.page: expected a positive page number")
        quote = source.get("quoted_text")
        if not isinstance(quote, str) or not quote.strip():
            errors.append(f"{path}.source.quoted_text: expected quoted source text")
    else:
        errors.append(f"{path}.source.kind: expected 'manual' or 'pts'")


def _validate_overrides(value: Any, path: str, errors: list[str]) -> None:
    overrides = _object(value, path, errors)
    if overrides is None:
        return
    for slot, record in overrides.items():
        if not isinstance(slot, str) or not slot.strip():
            errors.append(f"{path}: override keys must be non-empty slot names")
            continue
        _validate_profile_value(record, f"{path}.{slot}", errors)


def _validate_endpoint(
    value: Any,
    path: str,
    busbars: dict[str, list[str]],
    errors: list[str],
) -> tuple[str, str] | None:
    endpoint = _object(value, path, errors)
    if endpoint is None:
        return None
    _unknown_keys(endpoint, {"busbar_id", "section_id"}, path, errors)
    busbar_id = _required_string(endpoint, "busbar_id", path, errors)
    section_id = _required_string(endpoint, "section_id", path, errors)
    if busbar_id is None or section_id is None:
        return None
    if busbar_id not in busbars:
        errors.append(f"{path}.busbar_id: unknown busbar {busbar_id!r}")
    elif section_id not in busbars[busbar_id]:
        errors.append(
            f"{path}.section_id: section {section_id!r} does not belong to busbar "
            f"{busbar_id!r}"
        )
    return busbar_id, section_id


def validate_station_model(data: Any) -> None:
    """Validate a parsed station model, raising errors with JSON field paths."""
    errors: list[str] = []
    root = _object(data, "$", errors)
    if root is None:
        raise StationModelError(errors)
    _unknown_keys(
        root,
        {"schema_version", "name", "template_set", "project_profile", "voltage_levels", "transformers"},
        "$",
        errors,
    )
    if (
        isinstance(root.get("schema_version"), bool)
        or not isinstance(root.get("schema_version"), int)
        or root.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS
    ):
        errors.append(
            "$.schema_version: expected one of "
            + ", ".join(str(version) for version in sorted(SUPPORTED_SCHEMA_VERSIONS))
        )
    _optional_name(root, "$", errors)
    for key in ("template_set", "project_profile"):
        value = root.get(key)
        if value is not None and (
            not isinstance(value, str) or not value.strip() or value != value.strip()
        ):
            errors.append(f"$.{key}: expected a non-empty string or null")

    levels_value = _array(root.get("voltage_levels"), "$.voltage_levels", errors)
    levels: dict[str, dict[str, Any]] = {}
    bays: dict[str, tuple[str, str]] = {}
    seen_level_ids: set[str] = set()
    seen_bay_ids: set[str] = set()
    if levels_value is not None:
        if not levels_value:
            errors.append("$.voltage_levels: at least one voltage level is required")
        for i, raw_level in enumerate(levels_value):
            path = f"$.voltage_levels[{i}]"
            level = _object(raw_level, path, errors)
            if level is None:
                continue
            _unknown_keys(
                level,
                {"id", "name", "kv", "arrangement", "template_set", "busbars", "section_links", "bays"},
                path,
                errors,
            )
            level_id = _required_string(level, "id", path, errors)
            _unique_id(level_id, f"{path}.id", seen_level_ids, errors)
            _optional_name(level, path, errors)
            arrangement = level.get("arrangement")
            if arrangement is not None and (
                not isinstance(arrangement, str) or arrangement not in ARRANGEMENTS
            ):
                errors.append(
                    f"{path}.arrangement: unsupported arrangement {arrangement!r}; "
                    f"expected one of {', '.join(sorted(ARRANGEMENTS))}"
                )
            level_template_set = level.get("template_set")
            if level_template_set is not None and (
                not isinstance(level_template_set, str)
                or not level_template_set.strip()
                or level_template_set != level_template_set.strip()
            ):
                errors.append(f"{path}.template_set: expected a non-empty string or null")
            kv = level.get("kv")
            if not _finite_number(kv) or kv <= 0:
                errors.append(f"{path}.kv: expected a finite voltage greater than zero")
            _validate_ratings(level, path, errors)

            busbars_value = _array(level.get("busbars"), f"{path}.busbars", errors)
            busbars: dict[str, list[str]] = {}
            if busbars_value is not None:
                if not busbars_value:
                    errors.append(f"{path}.busbars: at least one busbar is required")
                for j, raw_busbar in enumerate(busbars_value):
                    busbar_path = f"{path}.busbars[{j}]"
                    busbar = _object(raw_busbar, busbar_path, errors)
                    if busbar is None:
                        continue
                    _unknown_keys(busbar, {"id", "name", "sections"}, busbar_path, errors)
                    busbar_id = _required_string(busbar, "id", busbar_path, errors)
                    _optional_name(busbar, busbar_path, errors)
                    if busbar_id is None:
                        continue
                    if busbar_id in busbars:
                        errors.append(f"{busbar_path}.id: duplicate busbar id {busbar_id!r}")
                    sections_value = _array(
                        busbar.get("sections"), f"{busbar_path}.sections", errors
                    )
                    section_ids: list[str] = []
                    seen_sections: set[str] = set()
                    if sections_value is not None:
                        if not sections_value:
                            errors.append(f"{busbar_path}.sections: at least one section is required")
                        for k, raw_section in enumerate(sections_value):
                            section_path = f"{busbar_path}.sections[{k}]"
                            section = _object(raw_section, section_path, errors)
                            if section is None:
                                continue
                            _unknown_keys(section, {"id", "name"}, section_path, errors)
                            section_id = _required_string(section, "id", section_path, errors)
                            _optional_name(section, section_path, errors)
                            if section_id is not None:
                                _unique_id(
                                    section_id, f"{section_path}.id", seen_sections, errors
                                )
                                section_ids.append(section_id)
                    busbars[busbar_id] = section_ids

            if arrangement in ARRANGEMENTS and busbars_value is not None:
                busbar_count = len(busbars_value)
                expected_count = {
                    "single_busbar": 1,
                    "double_busbar": 2,
                }.get(arrangement)
                if expected_count is not None and busbar_count != expected_count:
                    errors.append(
                        f"{path}.arrangement: {arrangement} requires exactly "
                        f"{expected_count} busbar(s), found {busbar_count}"
                    )
                elif arrangement == "multiple_busbar" and busbar_count < 3:
                    errors.append(
                        f"{path}.arrangement: multiple_busbar requires at least three "
                        f"busbars, found {busbar_count}"
                    )

            link_value = _array(
                level.get("section_links", []), f"{path}.section_links", errors
            )
            if link_value is not None:
                seen_links: set[str] = set()
                for j, raw_link in enumerate(link_value):
                    link_path = f"{path}.section_links[{j}]"
                    link = _object(raw_link, link_path, errors)
                    if link is None:
                        continue
                    _unknown_keys(
                        link,
                        {"id", "name", "type", "template_id", "from", "to"},
                        link_path,
                        errors,
                    )
                    link_id = _required_string(link, "id", link_path, errors)
                    _unique_id(link_id, f"{link_path}.id", seen_links, errors)
                    _optional_name(link, link_path, errors)
                    template_id = link.get("template_id")
                    if template_id is not None and (
                        not isinstance(template_id, str)
                        or not template_id.strip()
                        or template_id != template_id.strip()
                    ):
                        errors.append(
                            f"{link_path}.template_id: expected a non-empty string or null"
                        )
                    link_type = _required_string(link, "type", link_path, errors)
                    if link_type is not None and link_type not in SECTION_LINK_TYPES:
                        errors.append(
                            f"{link_path}.type: expected one of "
                            f"{', '.join(sorted(SECTION_LINK_TYPES))}"
                        )
                    start = _validate_endpoint(link.get("from"), f"{link_path}.from", busbars, errors)
                    end = _validate_endpoint(link.get("to"), f"{link_path}.to", busbars, errors)
                    if start and end:
                        if start == end:
                            errors.append(f"{link_path}: section link endpoints must be different")
                        elif start[0] != end[0]:
                            errors.append(
                                f"{link_path}: section links must join sections on the same busbar"
                            )
                        elif (
                            start[0] in busbars
                            and start[1] in busbars[start[0]]
                            and end[1] in busbars[start[0]]
                            and abs(
                                busbars[start[0]].index(start[1])
                                - busbars[start[0]].index(end[1])
                            )
                            != 1
                        ):
                            errors.append(
                                f"{link_path}: section link must join adjacent sections "
                                "in their listed order; it cannot skip a section"
                            )

            bay_value = _array(level.get("bays"), f"{path}.bays", errors)
            level_bays: dict[str, tuple[str, list[tuple[str, str]]]] = {}
            if bay_value is not None:
                for j, raw_bay in enumerate(bay_value):
                    bay_path = f"{path}.bays[{j}]"
                    bay = _object(raw_bay, bay_path, errors)
                    if bay is None:
                        continue
                    _unknown_keys(
                        bay,
                        {
                            "id",
                            "name",
                            "type",
                            "template_id",
                            "overrides",
                            "bus_connections",
                            "ratings",
                            "status",
                            "medium",
                        },
                        bay_path,
                        errors,
                    )
                    bay_id = _required_string(bay, "id", bay_path, errors)
                    _unique_id(bay_id, f"{bay_path}.id", seen_bay_ids, errors)
                    _optional_name(bay, bay_path, errors)
                    template_id = bay.get("template_id")
                    if template_id is not None and (
                        not isinstance(template_id, str)
                        or not template_id.strip()
                        or template_id != template_id.strip()
                    ):
                        errors.append(
                            f"{bay_path}.template_id: expected a non-empty string or null"
                        )
                    if "overrides" in bay:
                        _validate_overrides(
                            bay["overrides"], f"{bay_path}.overrides", errors
                        )
                    bay_type = _required_string(bay, "type", bay_path, errors)
                    if bay_type is not None and bay_type not in BAY_TYPES:
                        errors.append(
                            f"{bay_path}.type: unknown bay type {bay_type!r}; supported types: "
                            f"{', '.join(sorted(BAY_TYPES))}"
                        )
                    status = bay.get("status", "in_service")
                    if not isinstance(status, str) or status not in STATUSES:
                        errors.append(
                            f"{bay_path}.status: expected one of {', '.join(sorted(STATUSES))}"
                        )
                    if "medium" in bay:
                        medium = bay["medium"]
                        if bay_type != "line":
                            errors.append(f"{bay_path}.medium: only valid for a line bay")
                        elif medium is not None and (
                            not isinstance(medium, str)
                            or (
                                medium.strip().casefold() != "tbd"
                                and medium not in {"overhead", "cable"}
                            )
                        ):
                            errors.append(
                                f"{bay_path}.medium: expected 'overhead', 'cable', or null (TBD)"
                            )
                    _validate_ratings(bay, bay_path, errors)
                    connections_value = _array(
                        bay.get("bus_connections"), f"{bay_path}.bus_connections", errors
                    )
                    connections: list[tuple[str, str]] = []
                    if connections_value is not None:
                        for k, raw_connection in enumerate(connections_value):
                            endpoint = _validate_endpoint(
                                raw_connection,
                                f"{bay_path}.bus_connections[{k}]",
                                busbars,
                                errors,
                            )
                            if endpoint is not None:
                                connections.append(endpoint)
                    if bay_type in BAY_TYPES:
                        if bay_type == "bus_coupler" and len(connections) != 2:
                            errors.append(
                                f"{bay_path}.bus_connections: bus_coupler requires exactly "
                                "two explicit bus-section connections"
                            )
                        elif bay_type != "bus_coupler" and not connections:
                            errors.append(
                                f"{bay_path}.bus_connections: {bay_type} requires at least "
                                "one explicit bus-section connection"
                            )
                    if len(set(connections)) != len(connections):
                        errors.append(f"{bay_path}.bus_connections: duplicate connection endpoint")
                    connected_busbars = [connection[0] for connection in connections]
                    if len(set(connected_busbars)) != len(connected_busbars):
                        errors.append(
                            f"{bay_path}.bus_connections: each connection must use a "
                            "different busbar"
                        )
                    if bay_type == "bus_coupler" and len(connections) == 2:
                        if connections[0][0] == connections[1][0]:
                            errors.append(
                                f"{bay_path}.bus_connections: a bus coupler must join two "
                                "different busbars; use a section link for sections of one busbar"
                            )
                    if bay_id is not None and bay_type is not None:
                        level_bays[bay_id] = (bay_type, connections)
                        bays[bay_id] = (level_id or "", bay_type)
            if level_id is not None:
                levels[level_id] = {"kv": kv, "busbars": busbars, "bays": level_bays}

    transformers_value = _array(root.get("transformers", []), "$.transformers", errors)
    if transformers_value is not None:
        seen_transformers: set[str] = set()
        assigned_bays: set[str] = set()
        for i, raw_transformer in enumerate(transformers_value):
            path = f"$.transformers[{i}]"
            transformer = _object(raw_transformer, path, errors)
            if transformer is None:
                continue
            _unknown_keys(
                transformer, {"id", "name", "hv", "lv", "rating_mva", "ratings"}, path, errors
            )
            transformer_id = _required_string(transformer, "id", path, errors)
            _unique_id(transformer_id, f"{path}.id", seen_transformers, errors)
            _optional_name(transformer, path, errors)
            if "rating_mva" in transformer:
                rating = transformer["rating_mva"]
                if rating is not None and (
                    not _finite_number(rating)
                    or rating <= 0
                ):
                    errors.append(f"{path}.rating_mva: expected a positive finite number or null (TBD)")
            _validate_ratings(transformer, path, errors)
            endpoints: dict[str, tuple[str, str] | None] = {}
            for side in ("hv", "lv"):
                end_path = f"{path}.{side}"
                raw_end = _object(transformer.get(side), end_path, errors)
                if raw_end is None:
                    endpoints[side] = None
                    continue
                _unknown_keys(raw_end, {"voltage_level_id", "bay_id"}, end_path, errors)
                level_id = _required_string(raw_end, "voltage_level_id", end_path, errors)
                bay_id = _required_string(raw_end, "bay_id", end_path, errors)
                endpoints[side] = (level_id, bay_id) if level_id and bay_id else None
                if not level_id or not bay_id:
                    continue
                level = levels.get(level_id)
                if level is None:
                    errors.append(f"{end_path}.voltage_level_id: unknown voltage level {level_id!r}")
                    continue
                bay = level["bays"].get(bay_id)
                expected_type = f"transformer_{side}"
                if bay is None:
                    known_bay = bays.get(bay_id)
                    if known_bay is not None and known_bay[0] != level_id:
                        errors.append(
                            f"{end_path}.bay_id: bay {bay_id!r} belongs to voltage level "
                            f"{known_bay[0]!r}, not {level_id!r}; expected a {expected_type} bay"
                        )
                    elif known_bay is not None:
                        errors.append(
                            f"{end_path}.bay_id: expected a {expected_type} bay, "
                            f"found {known_bay[1]!r}"
                        )
                    else:
                        errors.append(
                            f"{end_path}.bay_id: bay {bay_id!r} is not in voltage level {level_id!r}"
                        )
                elif bay[0] != expected_type:
                    errors.append(
                        f"{end_path}.bay_id: expected a {expected_type} bay, found {bay[0]!r}"
                    )
                if bay_id in assigned_bays:
                    errors.append(f"{end_path}.bay_id: transformer bay {bay_id!r} is assigned more than once")
                assigned_bays.add(bay_id)
            if endpoints["hv"] and endpoints["lv"]:
                hv_level_id, hv_bay_id = endpoints["hv"]
                lv_level_id, lv_bay_id = endpoints["lv"]
                if hv_level_id == lv_level_id:
                    errors.append(f"{path}: transformer HV and LV ends must use different voltage levels")
                hv_level = levels.get(hv_level_id)
                lv_level = levels.get(lv_level_id)
                if hv_level and lv_level:
                    hv_kv, lv_kv = hv_level["kv"], lv_level["kv"]
                    if (
                        _finite_number(hv_kv)
                        and _finite_number(lv_kv)
                        and hv_kv <= lv_kv
                    ):
                        errors.append(f"{path}.hv: HV voltage level must exceed the LV voltage level")
        for bay_id, (_level_id, bay_type) in bays.items():
            if bay_type in {"transformer_hv", "transformer_lv"} and bay_id not in assigned_bays:
                errors.append(
                    f"$.voltage_levels: transformer bay {bay_id!r} has no explicit transformer end"
                )

    if errors:
        raise StationModelError(errors)


def load_station_model(path: str | Path) -> dict[str, Any]:
    """Read and validate a UTF-8 station model JSON document."""
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StationModelError(
            [f"{source}:{exc.lineno}:{exc.colno}: invalid JSON: {exc.msg}"]
        ) from exc
    except UnicodeError as exc:
        raise StationModelError([f"{source}: invalid UTF-8 JSON text: {exc}"]) from exc
    except OSError as exc:
        raise StationModelError([f"{source}: could not read file: {exc}"]) from exc
    validate_station_model(data)
    data.setdefault("transformers", [])
    for level in data["voltage_levels"]:
        level.setdefault("section_links", [])
        for bay in level["bays"]:
            bay.setdefault("status", "in_service")
            if bay["type"] == "line":
                bay.setdefault("medium", "TBD")
    return data


def unresolved_fields(data: dict[str, Any]) -> list[str]:
    """List omitted names and explicit TBD ratings without supplying replacements."""
    pending: list[str] = []

    def inspect_item(item: dict[str, Any], path: str, *, has_ratings: bool = False) -> None:
        name = item.get("name")
        if name is None or not str(name).strip():
            pending.append(f"{path}.name: TBD")
        if not has_ratings:
            return
        ratings = item.get("ratings")
        if not ratings:
            pending.append(f"{path}.ratings: TBD")
        elif isinstance(ratings, dict):
            for key, value in ratings.items():
                if value is None or (isinstance(value, str) and value.strip().casefold() == "tbd"):
                    pending.append(f"{path}.ratings.{key}: TBD")

    inspect_item(data, "$")
    if not data.get("template_set"):
        pending.append("$.template_set: TBD")
    if not data.get("project_profile"):
        pending.append("$.project_profile: TBD")
    for i, level in enumerate(data.get("voltage_levels", [])):
        level_path = f"$.voltage_levels[{i}]"
        inspect_item(level, level_path, has_ratings=True)
        if not level.get("arrangement"):
            pending.append(f"{level_path}.arrangement: TBD")
        if not level.get("template_set") and not data.get("template_set"):
            pending.append(f"{level_path}.template_set: inherited from station")
        for j, bay in enumerate(level.get("bays", [])):
            bay_path = f"{level_path}.bays[{j}]"
            inspect_item(bay, bay_path, has_ratings=True)
            if not bay.get("template_id"):
                pending.append(f"{bay_path}.template_id: TBD")
            if bay.get("type") == "line" and (
                bay.get("medium") is None
                or (
                    isinstance(bay.get("medium"), str)
                    and bay["medium"].strip().casefold() == "tbd"
                )
            ):
                pending.append(f"{bay_path}.medium: TBD")
        for j, busbar in enumerate(level.get("busbars", [])):
            inspect_item(busbar, f"{level_path}.busbars[{j}]")
            for k, section in enumerate(busbar.get("sections", [])):
                inspect_item(section, f"{level_path}.busbars[{j}].sections[{k}]")
        for j, link in enumerate(level.get("section_links", [])):
            inspect_item(link, f"{level_path}.section_links[{j}]")
            if not link.get("template_id"):
                pending.append(f"{level_path}.section_links[{j}].template_id: TBD")
    for i, transformer in enumerate(data.get("transformers", [])):
        path = f"$.transformers[{i}]"
        inspect_item(transformer, path, has_ratings=True)
        if transformer.get("rating_mva") is None:
            pending.append(f"{path}.rating_mva: TBD")
    return pending


def main(argv: list[str] | None = None) -> int:
    """Validate a station model from the command line."""
    parser = argparse.ArgumentParser(description="Validate a hand-authored station model JSON file.")
    parser.add_argument("file", type=Path, help="station model JSON file")
    args = parser.parse_args(argv)
    try:
        model = load_station_model(args.file)
    except StationModelError as exc:
        print(str(exc), file=sys.stderr)
        print("TBD: unavailable because the model is invalid.", file=sys.stderr)
        return 1

    print("VALID")
    pending = unresolved_fields(model)
    print("TBD:")
    if pending:
        for item in pending:
            print(f"- {item}")
    else:
        print("- none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
