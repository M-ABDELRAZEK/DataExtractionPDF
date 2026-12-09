"""Create a deterministic, topology-preserving station layout preview."""
from __future__ import annotations

import argparse
from collections import defaultdict
from functools import lru_cache
import heapq
import json
import math
from pathlib import Path
import sys
from typing import Any

import ezdxf
from ezdxf import bbox
from ezdxf.addons import Importer
from ezdxf.addons.drawing import Frontend, RenderContext
from ezdxf.addons.drawing.layout import Page, Units
from ezdxf.addons.drawing.svg import SVGBackend

from cad.bay_templates import (
    BayTemplateError,
    _DeviceLabelPlacementError,
    _add_tap_marker,
    load_transformer_template,
    load_project_profile,
    load_template_set,
    _position_device_labels,
    project_profile_path,
    resolve_station_templates,
)
from cad.station_model import StationModelError, load_station_model
from cad.symbol_library import load_symbol_library
from cad.template_geometry import TemplateGeometry, build_template_geometry

Point = tuple[float, float]
Segment = tuple[Point, Point]
_EPSILON = 1e-7
_SPACING_TARGETS = {
    "bay_column_pitch": 8.0,
    "busbar_gap": 1.3,
    "bay_height": 25.0,
    "level_gap": 55.0,
}
_STANDARD_SCALE_DENOMINATORS = (
    1.0,
    2.0,
    2.5,
    5.0,
    10.0,
    20.0,
    25.0,
    50.0,
    100.0,
    200.0,
    500.0,
    1000.0,
)
_MAX_SCALE_DENOMINATOR = 10.0
_SUPPORTED_SCALE_DENOMINATORS = tuple(
    denominator
    for denominator in _STANDARD_SCALE_DENOMINATORS
    if denominator <= _MAX_SCALE_DENOMINATOR
)
_MIN_BREAKER_PAPER_HEIGHT_MM = 4.0
_DEFAULT_TEXT_PAPER_HEIGHT_MM = 2.0
_MIN_TEXT_PAPER_HEIGHT_MM = 2.0
_DEFAULT_LABEL_MAX_CHARS = 10
_LABEL_OWNER_MAX_DISTANCE_PITCHES = 1.0
_SPACING_TOLERANCE = 0.30
_SPACING_CLEARANCE_RATIO = 0.05
_BAY_WIRE_LENGTH_LIMIT_BREAKER_HEIGHTS = 55.0
_MISALIGNED_WIRE_LENGTH_ALLOWANCE_PER_SPAN = 1.25
_MAX_FOOTPRINT_EMPTY_SPACE_RATIO = 0.85
_DEFAULT_USABLE_AREA_MM = (654.0, 558.0)


@lru_cache(maxsize=8192)
def _label_width(text: str, height_mm: float) -> float:
    doc = ezdxf.new("R2018")
    entity = doc.modelspace().add_text(
        text,
        dxfattribs={"height": height_mm, "insert": (0.0, 0.0)},
    )
    bounds = bbox.extents([entity])
    return max(0.0, float(bounds.extmax.x - bounds.extmin.x))


def _wrap_label_lines(text: str, max_chars: int) -> list[str]:
    if max_chars < 1:
        raise LayoutError("label_max_chars: expected a positive integer")
    remaining = text.strip()
    if not remaining:
        return [""]
    lines = []
    while len(remaining) > max_chars:
        split_at = next(
            (
                index + 1
                for index in range(min(max_chars, len(remaining)) - 1, -1, -1)
                if remaining[index] in "-_ "
            ),
            max_chars,
        )
        lines.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        lines.append(remaining)
    return lines


def _text_entities(space: Any) -> list[Any]:
    return list(space.query("TEXT")) + list(space.query("MTEXT"))


def _text_height(entity: Any) -> float:
    return float(
        entity.dxf.char_height
        if entity.dxftype() == "MTEXT"
        else entity.dxf.height
    )


def _upright_rotation_degrees(rotation: float) -> float:
    angle = rotation % 360.0
    if 90.0 < angle < 270.0:
        angle = (angle + 180.0) % 360.0
    if angle > 180.0:
        angle -= 360.0
    return angle


def _text_orientation(entity: Any, parent_rotation: float = 0.0) -> dict[str, Any]:
    flags = (
        int(entity.dxf.get("text_generation_flag", 0))
        if entity.dxftype() == "TEXT"
        else 0
    )
    return {
        "rotation_degrees": round(
            _upright_rotation_degrees(
                float(entity.dxf.get("rotation", 0.0)) + parent_rotation
            ),
            6,
        ),
        "mirrored": bool(flags & 2),
        "upside_down": bool(flags & 4),
    }


def _keep_geometry_text_upright(
    geometry: TemplateGeometry, parent_rotation: float
) -> None:
    for entity in _text_entities(geometry.document.modelspace()):
        world_rotation = (
            float(entity.dxf.get("rotation", 0.0)) + parent_rotation
        )
        entity.dxf.rotation = (
            _upright_rotation_degrees(world_rotation) - parent_rotation
        )
        if entity.dxftype() == "TEXT":
            flags = int(entity.dxf.get("text_generation_flag", 0))
            entity.dxf.text_generation_flag = flags & ~6


def _text_content(entity: Any) -> str:
    return (
        entity.plain_text()
        if entity.dxftype() == "MTEXT"
        else str(entity.dxf.text)
    )


def _text_render_metadata(entity: Any, insert: Point) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "entity_type": entity.dxftype(),
        "insert": [round(float(insert[0]), 6), round(float(insert[1]), 6)],
        "layer": str(entity.dxf.layer),
        "style": str(entity.dxf.get("style", "Standard")),
        "raw_text": (
            str(entity.text)
            if entity.dxftype() == "MTEXT"
            else str(entity.dxf.text)
        ),
    }
    if entity.dxftype() == "MTEXT":
        metadata.update(
            {
                "width_mm": round(float(entity.dxf.width), 6),
                "attachment_point": int(entity.dxf.attachment_point),
                "line_spacing_factor": round(
                    float(entity.dxf.get("line_spacing_factor", 1.0)), 6
                ),
                "line_spacing_style": int(
                    entity.dxf.get("line_spacing_style", 1)
                ),
            }
        )
    else:
        metadata.update(
            {
                "width_factor": round(
                    float(entity.dxf.get("width", 1.0)), 6
                ),
                "oblique_degrees": round(
                    float(entity.dxf.get("oblique", 0.0)), 6
                ),
                "text_generation_flag": int(
                    entity.dxf.get("text_generation_flag", 0)
                ),
                "halign": int(entity.dxf.get("halign", 0)),
                "valign": int(entity.dxf.get("valign", 0)),
            }
        )
        if entity.dxf.hasattr("align_point"):
            point = entity.dxf.align_point
            metadata["align_point"] = [
                round(float(point.x), 6),
                round(float(point.y), 6),
            ]
    return metadata


def _template_render_entities(
    layout_data: dict[str, Any],
    doc: ezdxf.EzDxf,
) -> list[dict[str, Any]]:
    entities: list[dict[str, Any]] = []
    modelspace = doc.modelspace()
    for placement in layout_data.get("device_placements", []):
        block_name = placement["block_name"]
        blockref = next(
            (
                entity
                for entity in modelspace.query("INSERT")
                if entity.dxf.name == block_name
            ),
            None,
        )
        if blockref is None:
            raise LayoutError(
                f"{placement['id']}: missing rendered template block {block_name!r}"
            )
        for entity in blockref.virtual_entities():
            entity_type = entity.dxftype()
            layer = str(entity.dxf.layer)
            if entity_type in {"INSERT", "TEXT", "MTEXT"}:
                continue
            if entity_type == "LINE" and layer == "SLD_WIRES":
                continue
            if entity_type == "HATCH" and layer == "SLD_TAPS":
                continue
            if entity_type == "POINT" and layer == "SLD_TAPS":
                continue
            record: dict[str, Any] = {
                "owner": placement["id"],
                "type": entity_type,
                "layer": layer,
                "linetype": str(entity.dxf.get("linetype", "BYLAYER")),
                "linetype_scale": round(
                    float(entity.dxf.get("ltscale", 1.0)), 6
                ),
                "color": int(entity.dxf.get("color", 256)),
                "lineweight": int(entity.dxf.get("lineweight", -1)),
            }
            if entity_type == "POINT":
                location = entity.dxf.location
                record["position"] = [
                    round(float(location.x), 6),
                    round(float(location.y), 6),
                ]
            elif entity_type == "LINE":
                record["start"] = [
                    round(float(entity.dxf.start.x), 6),
                    round(float(entity.dxf.start.y), 6),
                ]
                record["end"] = [
                    round(float(entity.dxf.end.x), 6),
                    round(float(entity.dxf.end.y), 6),
                ]
            elif entity_type == "LWPOLYLINE":
                record["vertices"] = [
                    [round(float(value), 6) for value in vertex]
                    for vertex in entity.get_points("xyseb")
                ]
                record["closed"] = bool(entity.closed)
            elif entity_type == "CIRCLE":
                center = entity.dxf.center
                record["center"] = [
                    round(float(center.x), 6),
                    round(float(center.y), 6),
                ]
                record["radius"] = round(float(entity.dxf.radius), 6)
            elif entity_type == "ARC":
                center = entity.dxf.center
                record["center"] = [
                    round(float(center.x), 6),
                    round(float(center.y), 6),
                ]
                record["radius"] = round(float(entity.dxf.radius), 6)
                record["start_angle"] = round(
                    float(entity.dxf.start_angle), 6
                )
                record["end_angle"] = round(float(entity.dxf.end_angle), 6)
            else:
                raise LayoutError(
                    f"{placement['id']}: unsupported template render entity "
                    f"{entity_type!r}"
                )
            entities.append(record)
    return entities


def _wrapped_label_width(text: str, height_mm: float, max_chars: int) -> float:
    return max(
        (_label_width(line, height_mm) for line in _wrap_label_lines(text, max_chars)),
        default=0.0,
    )


def _add_wrapped_text(
    space: Any,
    text: str,
    dxfattribs: dict[str, Any],
    *,
    max_chars: int,
) -> Any:
    lines = _wrap_label_lines(text, max_chars)
    height = float(dxfattribs["height"])
    if len(lines) == 1:
        return space.add_text(text, dxfattribs=dxfattribs)
    longest_line_width = max(_label_width(line, height) for line in lines)
    mtext_attribs = {
        key: value
        for key, value in dxfattribs.items()
        if key in {"layer", "style", "color", "rotation"}
    }
    mtext_attribs.update(
        {
            "insert": dxfattribs["insert"],
            "char_height": height,
            "width": max(longest_line_width, height),
            "attachment_point": 7,
        }
    )
    return space.add_mtext(r"\P".join(lines), dxfattribs=mtext_attribs)


def _set_geometry_text_style(
    geometry: TemplateGeometry,
    height_mm: float,
    max_chars: int,
) -> TemplateGeometry:
    space = geometry.document.modelspace()
    for entity in list(space.query("TEXT")):
        entity.dxf.height = height_mm
    for entity in list(space.query("MTEXT")):
        entity.dxf.char_height = height_mm
    if geometry.resolved.template.get("entity_type") == "section_link":
        for label in space.query("TEXT[layer=='SLD_DEVICE_LABEL']"):
            label.dxf.rotation = -90.0
    external_points = list(space.query("POINT[layer=='SLD_EXTERNAL']"))
    external_labels = list(space.query("TEXT[layer=='SLD_EXTERNAL_LABEL']"))
    if len(external_points) != len(external_labels):
        raise LayoutError(
            f"{geometry.resolved.template_set}."
            f"{geometry.resolved.template['id']}: external marker/label count mismatch"
        )
    bay_type = geometry.resolved.template.get("bay_type")
    if bay_type in {"statcom", "station_service"}:
        _fit_placeholder_boxes(space, height_mm)
    for point, label in zip(external_points, external_labels, strict=True):
        location = point.dxf.location
        label_width = _label_width(str(label.dxf.text), height_mm)
        if bay_type in {"transformer_hv", "transformer_lv"}:
            label_x = float(location.x) - label_width - height_mm
        else:
            label_x = float(location.x) + height_mm
        label.dxf.insert = (
            label_x,
            float(location.y) - height_mm / 2.0,
        )
    bounds = _geometry_bounds(geometry)
    search_step = max(height_mm, 12.0)
    search_steps = max(
        4,
        math.ceil(max(bounds[2] - bounds[0], bounds[3] - bounds[1]) / search_step),
    )
    try:
        _position_device_labels(
            space,
            max_chars=max_chars,
            search_steps=search_steps,
        )
    except _DeviceLabelPlacementError as exc:
        raise _ScaleDependentLayoutError(str(exc)) from exc
    if geometry.resolved.template.get("entity_type") == "section_link":
        label_offset = height_mm + 5.0
        for label in (
            list(space.query("TEXT[layer=='SLD_DEVICE_LABEL']"))
            + list(space.query("MTEXT[layer=='SLD_DEVICE_LABEL']"))
        ):
            insert = label.dxf.insert
            label.dxf.insert = (float(insert.x) + label_offset, float(insert.y))
    return geometry


def _prepare_station_geometry(
    geometry: TemplateGeometry,
    *,
    device_captions: bool,
) -> TemplateGeometry:
    space = geometry.document.modelspace()
    for label in _text_entities(space):
        if label.dxf.layer != "SLD_TBD":
            continue
        if "DETAILS TBD" not in _text_content(label).upper():
            continue
        if label.dxftype() == "MTEXT":
            label.text = "DETAILS TBD"
        else:
            label.dxf.text = "DETAILS TBD"

    if device_captions:
        return geometry

    from cad.bay_templates import ROLE_LABEL_APPID

    labels = [
        label
        for label in _text_entities(space)
        if label.dxf.layer == "SLD_DEVICE_LABEL"
    ]
    for label in labels:
        data = label.get_xdata(ROLE_LABEL_APPID)
        if not data or data[0].code != 1000:
            raise LayoutError(
                "template device caption is missing its device association"
            )
        insert = geometry.document.entitydb.get(str(data[0].value))
        if insert is None or insert.dxftype() != "INSERT":
            raise LayoutError(
                "template device caption references a missing device block"
            )
        role = " ".join(_text_content(label).replace("\\P", " ").split())
        insert.set_xdata(ROLE_LABEL_APPID, [(1000, role)])
        space.delete_entity(label)
    return geometry


def _fit_placeholder_boxes(space: Any, text_height_mm: float) -> None:
    labels = [
        label
        for label in space.query("TEXT[layer=='SLD_TBD']")
        if "DETAILS TBD" in str(label.dxf.text)
    ]
    boxes = list(space.query("LWPOLYLINE[layer=='SLD_TBD']"))
    if len(labels) != len(boxes):
        raise LayoutError(
            "placeholder geometry: each details-TBD label must have one dashed box"
        )
    for label, box in zip(labels, boxes, strict=True):
        box_bounds = _entity_bounds(box)
        center_x = (box_bounds[0] + box_bounds[2]) / 2.0
        center_y = (box_bounds[1] + box_bounds[3]) / 2.0
        width = max(
            box_bounds[2] - box_bounds[0],
            _label_width(str(label.dxf.text), text_height_mm) + 10.0,
        )
        height = max(
            box_bounds[3] - box_bounds[1],
            text_height_mm + 10.0,
        )
        left, right = center_x - width / 2.0, center_x + width / 2.0
        bottom, top = center_y - height / 2.0, center_y + height / 2.0
        box.set_points(
            [
                (left, top),
                (right, top),
                (right, bottom),
                (left, bottom),
                (left, top),
            ],
            format="xy",
        )
        label.dxf.insert = (
            left + 5.0,
            center_y - text_height_mm / 2.0,
        )


class LayoutError(ValueError):
    """Station layout or geometry validation error with a field path."""


class _ScaleDependentLayoutError(LayoutError):
    """A text-placement failure that can change with the drawing scale."""


def _format_scale(denominator: float) -> str:
    return f"1:{denominator:g}"


def _parse_scale(value: str) -> float | None:
    if value == "auto":
        return None
    if not value.startswith("1:"):
        raise LayoutError(
            f"--scale: expected 'auto' or one of "
            f"{', '.join(_format_scale(item) for item in _SUPPORTED_SCALE_DENOMINATORS)}"
        )
    try:
        denominator = float(value[2:])
    except ValueError as exc:
        raise LayoutError(f"--scale: invalid standard scale {value!r}") from exc
    if denominator not in _STANDARD_SCALE_DENOMINATORS:
        raise LayoutError(
            f"--scale: {value!r} is not in the standard scale list "
            f"({', '.join(_format_scale(item) for item in _SUPPORTED_SCALE_DENOMINATORS)})"
        )
    if denominator > _MAX_SCALE_DENOMINATOR:
        raise LayoutError(
            f"--scale: maximum supported reduction is "
            f"1:{_MAX_SCALE_DENOMINATOR:g}"
        )
    return denominator


def _bay_wire_length_class(
    level: dict[str, Any],
    bay: dict[str, Any],
    template: dict[str, Any],
) -> str:
    if template.get("connection_mode") != "selector_bank":
        return "ordinary"
    section_index_by_endpoint = {
        (busbar["id"], section["id"]): index
        for busbar in level["busbars"]
        for index, section in enumerate(busbar["sections"])
    }
    section_indices = {
        section_index_by_endpoint[
            (connection["busbar_id"], connection["section_id"])
        ]
        for connection in bay["bus_connections"]
    }
    if len(section_indices) < 2:
        return "ordinary"
    if max(section_indices) - min(section_indices) > 1:
        return "non_adjacent_selector_bank"
    return "misaligned_selector_bank"


def _rotate(point: Point, angle: float) -> Point:
    radians = math.radians(angle)
    return (
        point[0] * math.cos(radians) - point[1] * math.sin(radians),
        point[0] * math.sin(radians) + point[1] * math.cos(radians),
    )


def _world(point: Point, insert: Point, angle: float = 0.0) -> Point:
    rotated = _rotate(point, angle)
    return insert[0] + rotated[0], insert[1] + rotated[1]


def _inverse(point: Point, angle: float) -> Point:
    return _rotate(point, -angle)


def _close_point(first: Point, second: Point) -> bool:
    return math.isclose(first[0], second[0], abs_tol=_EPSILON) and math.isclose(
        first[1], second[1], abs_tol=_EPSILON
    )


def _endpoint(value: dict[str, Any]) -> tuple[str, str]:
    return value["busbar_id"], value["section_id"]


def _section_gap_errors(level: dict[str, Any], level_index: int) -> list[str]:
    busbars = {
        busbar["id"]: [section["id"] for section in busbar["sections"]]
        for busbar in level["busbars"]
    }
    used: dict[tuple[str, str, str], str] = {}
    errors: list[str] = []
    for link_index, link in enumerate(level.get("section_links", [])):
        start = _endpoint(link["from"])
        end = _endpoint(link["to"])
        sections = busbars[start[0]]
        first, second = sorted((sections.index(start[1]), sections.index(end[1])))
        key = (start[0], sections[first], sections[second])
        path = f"$.voltage_levels[{level_index}].section_links[{link_index}]"
        if key in used:
            errors.append(
                f"{path}: duplicates section gap already assigned to {used[key]!r}"
            )
        else:
            used[key] = link["id"]
    return errors


def _template_for(
    model: dict[str, Any],
    level: dict[str, Any],
    entity: dict[str, Any],
    cache: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    set_name = level.get("template_set") or model.get("template_set")
    if not isinstance(set_name, str) or not set_name.strip():
        raise LayoutError(
            f"$.voltage_levels[{level['id']}].template_set: "
            "a station or level template set is required"
        )
    if set_name not in cache:
        cache[set_name] = load_template_set(set_name)
    template_set = cache[set_name]
    template_id = entity.get("template_id")
    for template in template_set["templates"]:
        if template["id"] == template_id:
            return set_name, template
    raise LayoutError(
        f"$.voltage_levels[{level['id']}].{entity.get('id', '?')}.template_id: "
        f"{template_id!r} is not defined in {set_name!r}"
    )


def _add_layers(doc: ezdxf.EzDxf) -> None:
    doc.header["$INSUNITS"] = 4
    doc.header["$MEASUREMENT"] = 1
    if "SLD_DASHED" not in doc.linetypes:
        doc.linetypes.new(
            "SLD_DASHED",
            dxfattribs={
                "pattern": [6.0, 4.0, -2.0],
                "description": "Draft or future equipment",
            },
        )
    layers = {
        "SLD_DEVICES": 7,
        "SLD_WIRES": 4,
        "SLD_BUSBARS": 4,
        "SLD_TEXT": 7,
        "SLD_TBD": 1,
        "SLD_DEVICE_LABEL": 7,
        "SLD_TAPS": 2,
        "SLD_BUS": 4,
        "SLD_EXTERNAL": 3,
        "SLD_EXTERNAL_LABEL": 3,
        "SLD_JUNCTIONS": 2,
    }
    for name, color in layers.items():
        if name not in doc.layers:
            doc.layers.new(name, dxfattribs={"color": color, "lineweight": 25})


def _add_filled_dot(space: Any, position: Point, layer: str, radius: float) -> None:
    hatch = space.add_hatch(color=2, dxfattribs={"layer": layer})
    hatch.set_solid_fill(color=2)
    hatch.paths.add_edge_path().add_arc(
        position,
        radius=radius,
        start_angle=0.0,
        end_angle=360.0,
    )


def _add_line(
    doc: ezdxf.EzDxf,
    start: Point,
    end: Point,
    *,
    layer: str,
    net_id: str,
    wires: list[dict[str, Any]],
    linetype: str = "BYLAYER",
    owner: str | None = None,
) -> None:
    if _close_point(start, end):
        return
    doc.modelspace().add_line(
        start,
        end,
        dxfattribs={"layer": layer, "linetype": linetype},
    )
    wire = {
        "net_id": net_id,
        "start": [round(start[0], 6), round(start[1], 6)],
        "end": [round(end[0], 6), round(end[1], 6)],
        "layer": layer,
        "linetype": linetype,
    }
    if owner is not None:
        wire["owner"] = owner
    wires.append(wire)


def _route(
    doc: ezdxf.EzDxf,
    start: Point,
    end: Point,
    *,
    net_id: str,
    wires: list[dict[str, Any]],
    layer: str = "SLD_WIRES",
    corridor_x: float | None = None,
    owner: str | None = None,
) -> None:
    if _close_point(start, end):
        return
    if math.isclose(start[0], end[0], abs_tol=_EPSILON) or math.isclose(
        start[1], end[1], abs_tol=_EPSILON
    ):
        _add_line(
            doc, start, end, layer=layer, net_id=net_id, wires=wires, owner=owner
        )
        return
    elbow_x = corridor_x if corridor_x is not None else end[0]
    elbow = (elbow_x, start[1])
    if not _close_point(start, elbow):
        _add_line(
            doc, start, elbow, layer=layer, net_id=net_id, wires=wires, owner=owner
        )
    if not _close_point(elbow, end):
        _add_line(
            doc, elbow, end, layer=layer, net_id=net_id, wires=wires, owner=owner
        )


def _route_to_busbar(
    doc: ezdxf.EzDxf,
    start: Point,
    end: Point,
    *,
    net_id: str,
    wires: list[dict[str, Any]],
    owner: str | None = None,
    linetype: str = "BYLAYER",
    lane_offset: float = 120.0,
    lane_direction: float = 1.0,
) -> None:
    if _close_point(start, end):
        return
    if math.isclose(start[0], end[0], abs_tol=_EPSILON):
        _add_line(
            doc,
            start,
            end,
            layer="SLD_WIRES",
            net_id=net_id,
            wires=wires,
            owner=owner,
            linetype=linetype,
        )
        return
    if math.isclose(start[1], end[1], abs_tol=_EPSILON):
        lane = end[1] + lane_direction * lane_offset
        lift = (start[0], lane)
        across = (end[0], lane)
        for segment_start, segment_end in ((start, lift), (lift, across), (across, end)):
            _add_line(
                doc,
                segment_start,
                segment_end,
                layer="SLD_WIRES",
                net_id=net_id,
                wires=wires,
                owner=owner,
                linetype=linetype,
            )
        return
    elbow = (end[0], start[1])
    _add_line(
        doc,
        start,
        elbow,
        layer="SLD_WIRES",
        net_id=net_id,
        wires=wires,
        owner=owner,
        linetype=linetype,
    )
    _add_line(
        doc,
        elbow,
        end,
        layer="SLD_WIRES",
        net_id=net_id,
        wires=wires,
        owner=owner,
        linetype=linetype,
    )


def _planned_route_segments(
    start: Point,
    end: Point,
    *,
    to_busbar: bool = False,
    lane_offset: float = 120.0,
    lane_direction: float = 1.0,
) -> list[tuple[Point, Point]]:
    if _close_point(start, end):
        return []
    if to_busbar and math.isclose(start[1], end[1], abs_tol=_EPSILON):
        lane = end[1] + lane_direction * lane_offset
        points = (start, (start[0], lane), (end[0], lane), end)
    elif math.isclose(start[0], end[0], abs_tol=_EPSILON) or math.isclose(
        start[1], end[1], abs_tol=_EPSILON
    ):
        points = (start, end)
    else:
        points = (start, (end[0], start[1]), end)
    return [
        (first, second)
        for first, second in zip(points, points[1:])
        if not _close_point(first, second)
    ]


def _route_waypoints(
    doc: ezdxf.EzDxf,
    points: list[Point],
    *,
    net_id: str,
    wires: list[dict[str, Any]],
    owner: str,
    linetype: str = "BYLAYER",
) -> None:
    for start, end in zip(points, points[1:]):
        _add_line(
            doc,
            start,
            end,
            layer="SLD_WIRES",
            net_id=net_id,
            wires=wires,
            owner=owner,
            linetype=linetype,
        )


def _new_instance_block(
    doc: ezdxf.EzDxf,
    geometry: TemplateGeometry,
    name: str,
) -> None:
    block = doc.blocks.new(name)
    importer = Importer(geometry.document, doc)
    importer.import_modelspace(block)
    importer.finalize()


def _source_segments(geometry: TemplateGeometry) -> list[Segment]:
    return [
        (
            (float(entity.dxf.start.x), float(entity.dxf.start.y)),
            (float(entity.dxf.end.x), float(entity.dxf.end.y)),
        )
        for entity in geometry.document.modelspace().query("LINE[layer=='SLD_WIRES']")
    ]


def _selector_branch_spacing(
    libraries: dict[str, ezdxf.EzDxf],
    selector: dict[str, Any],
    breaker_height: float,
    clearance: float,
) -> float:
    symbol_bounds = _symbol_bounds(libraries, str(selector["symbol"]))
    symbol_width = symbol_bounds[2] - symbol_bounds[0]
    return max(1.2 * breaker_height, symbol_width + clearance)


def _remove_selector_horizontal_runs(
    geometry: TemplateGeometry,
    libraries: dict[str, ezdxf.EzDxf],
    selector: dict[str, Any],
) -> None:
    space = geometry.document.modelspace()
    ports = [
        tuple(device["connection_points"][selector["outer_terminal"]])
        for device in _device_points(geometry, libraries, (0.0, 0.0), 0.0)
        if device["role"].startswith("SELECTOR DS")
    ]
    horizontal_lines = [
        entity
        for entity in space.query("LINE[layer=='SLD_WIRES']")
        if math.isclose(
            entity.dxf.start.y, entity.dxf.end.y, abs_tol=_EPSILON
        )
    ]
    runs_to_remove = []
    for port in ports:
        matches = [
            entity
            for entity in horizontal_lines
            if any(
                math.isclose(endpoint[0], port[0], abs_tol=1e-5)
                and math.isclose(endpoint[1], port[1], abs_tol=1e-5)
                for endpoint in (entity.dxf.start, entity.dxf.end)
            )
        ]
        if len(matches) != 1:
            raise LayoutError(
                "selector-bank geometry must have one horizontal run at each "
                "selector output"
            )
        runs_to_remove.append(matches[0])
    for entity in set(runs_to_remove):
        space.delete_entity(entity)


def _selector_branch_offsets(
    connection_count: int,
    breaker_height: float,
    minimum_spacing: float,
) -> list[float]:
    if connection_count <= 1:
        return [0.0] * connection_count
    spacing = max(1.2 * breaker_height, minimum_spacing)
    return [
        (index - (connection_count - 1) / 2.0) * spacing
        for index in range(connection_count)
    ]


def _selector_fork_join_y(
    geometry: TemplateGeometry,
    connection_points: list[Point] | tuple[Point, ...],
) -> float:
    left = min(0.0, *(point[0] for point in connection_points))
    right = max(0.0, *(point[0] for point in connection_points))
    candidates = [
        float(entity.dxf.start.y)
        for entity in geometry.document.modelspace().query(
            "LINE[layer=='SLD_WIRES']"
        )
        if math.isclose(entity.dxf.start.y, entity.dxf.end.y, abs_tol=_EPSILON)
        and math.isclose(min(entity.dxf.start.x, entity.dxf.end.x), left, abs_tol=_EPSILON)
        and math.isclose(max(entity.dxf.start.x, entity.dxf.end.x), right, abs_tol=_EPSILON)
        and entity.dxf.start.y < min(point[1] for point in connection_points)
    ]
    if not candidates:
        raise LayoutError("selector-bank geometry has no horizontal fork segment")
    return max(candidates)


def _ensure_selector_fork_dots(
    geometry: TemplateGeometry,
    connection_points: list[Point] | tuple[Point, ...],
) -> float:
    join_y = _selector_fork_join_y(geometry, connection_points)
    left = min(0.0, *(point[0] for point in connection_points))
    right = max(0.0, *(point[0] for point in connection_points))
    required_x = {0.0}
    required_x.update(
        point[0]
        for point in connection_points
        if left + _EPSILON < point[0] < right - _EPSILON
    )
    existing = [
        (
            (_entity_bounds(entity)[0] + _entity_bounds(entity)[2]) / 2.0,
            (_entity_bounds(entity)[1] + _entity_bounds(entity)[3]) / 2.0,
        )
        for entity in geometry.document.modelspace().query(
            "HATCH[layer=='SLD_TAPS']"
        )
    ]
    for x in sorted(required_x):
        point = (x, join_y)
        if not any(_close_point(point, marker) for marker in existing):
            _add_tap_marker(geometry.document.modelspace(), point)
            existing.append(point)
    return join_y


def _wire_segment_key(start: Point, end: Point) -> tuple[Point, Point]:
    first = (round(start[0], 6), round(start[1], 6))
    second = (round(end[0], 6), round(end[1], 6))
    return (first, second) if first <= second else (second, first)


def _selector_branch_segment_targets(
    geometry: TemplateGeometry,
    connection_points: list[Point] | tuple[Point, ...],
    join_y: float,
    connections: list[dict[str, Any]],
    insert: Point,
    angle: float,
) -> dict[tuple[Point, Point], str]:
    targets: dict[tuple[Point, Point], str] = {}
    source_segments = _source_segments(geometry)
    for index, port in enumerate(connection_points):
        candidates = []
        for start, end in source_segments:
            if not math.isclose(start[0], end[0], abs_tol=_EPSILON):
                continue
            if not (
                math.isclose(start[0], port[0], abs_tol=1e-5)
                and math.isclose(end[0], port[0], abs_tol=1e-5)
            ):
                continue
            other_y = (
                end[1]
                if math.isclose(start[1], join_y, abs_tol=1e-5)
                else start[1]
                if math.isclose(end[1], join_y, abs_tol=1e-5)
                else None
            )
            if other_y is None or other_y <= join_y:
                continue
            candidates.append((abs(other_y - join_y), start, end))
        if not candidates:
            raise LayoutError(
                f"selector connection {index + 1} has no vertical fork branch"
            )
        _, start, end = max(candidates, key=lambda candidate: candidate[0])
        targets[_wire_segment_key(_world(start, insert, angle), _world(end, insert, angle))] = (
            connections[index]["busbar_id"]
        )
    return targets


def _device_points(
    geometry: TemplateGeometry,
    libraries: dict[str, ezdxf.EzDxf],
    insert: Point,
    angle: float,
) -> list[dict[str, Any]]:
    from cad.bay_templates import ROLE_LABEL_APPID
    from cad.symbol_library import connection_points_from_block

    labels = {}
    label_entities = geometry.document.modelspace().query(
        "TEXT[layer=='SLD_DEVICE_LABEL']"
    )
    label_entities.extend(
        geometry.document.modelspace().query("MTEXT[layer=='SLD_DEVICE_LABEL']")
    )
    for label in label_entities:
        data = label.get_xdata(ROLE_LABEL_APPID)
        if data and data[0].code == 1000:
            role = (
                label.plain_text()
                if label.dxftype() == "MTEXT"
                else label.dxf.text
            )
            labels[data[0].value] = " ".join(
                str(role).replace("\\P", " ").split()
            )

    devices: list[dict[str, Any]] = []
    for entity in geometry.document.modelspace().query("INSERT"):
        symbol = entity.dxf.name
        source = next((lib for lib in libraries.values() if symbol in lib.blocks), None)
        if source is None or len(source.blocks[symbol]) == 0:
            raise LayoutError(f"Required symbol block {symbol!r} is missing or empty")
        x, y = float(entity.dxf.insert.x), float(entity.dxf.insert.y)
        local_angle = float(entity.dxf.get("rotation", 0.0))
        points = {}
        for point in connection_points_from_block(source, symbol):
            point_local = _world((point.x_mm, point.y_mm), (x, y), local_angle)
            point_world = _world(point_local, insert, angle)
            points[point.name] = [round(point_world[0], 6), round(point_world[1], 6)]
        world_insert = _world((x, y), insert, angle)
        role = labels.get(entity.dxf.handle, "")
        if not role and entity.has_xdata(ROLE_LABEL_APPID):
            role_data = entity.get_xdata(ROLE_LABEL_APPID)
            if role_data and role_data[0].code == 1000:
                role = str(role_data[0].value)
        devices.append(
            {
                "block": symbol,
                "role": role,
                "position": [round(world_insert[0], 6), round(world_insert[1], 6)],
                "rotation": round((local_angle + angle) % 360.0, 6),
                "connection_points": points,
            }
        )
    return devices


def _entity_bounds(entity: Any) -> tuple[float, float, float, float]:
    extents = bbox.extents([entity])
    return (
        float(extents.extmin.x),
        float(extents.extmin.y),
        float(extents.extmax.x),
        float(extents.extmax.y),
    )


def _horizontal_envelope(entities: list[Any]) -> float:
    if not entities:
        return 0.0
    extents = bbox.extents(entities)
    return float(extents.extmax.x - extents.extmin.x)


def _geometry_bounds(geometry: TemplateGeometry) -> tuple[float, float, float, float]:
    entities = list(geometry.document.modelspace())
    if not entities:
        return (0.0, 0.0, 0.0, 0.0)
    extents = bbox.extents(entities)
    return (
        float(extents.extmin.x),
        float(extents.extmin.y),
        float(extents.extmax.x),
        float(extents.extmax.y),
    )


def _equipment_bounds(geometry: TemplateGeometry) -> tuple[float, float, float, float]:
    space = geometry.document.modelspace()
    entities = (
        list(space.query("INSERT"))
        + _text_entities(space)
        + list(space.query("LINE[layer=='SLD_WIRES']"))
    )
    if not entities:
        return _geometry_bounds(geometry)
    extents = bbox.extents(entities)
    return (
        float(extents.extmin.x),
        float(extents.extmin.y),
        float(extents.extmax.x),
        float(extents.extmax.y),
    )


def _breaker_reference_symbols(template_set: dict[str, Any]) -> set[str]:
    return {
        symbol
        for symbol in _template_symbols(template_set)
        if "breaker" in symbol.lower().replace("_", "-")
    }


def _template_symbols(value: Any) -> set[str]:
    symbols: set[str] = set()

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            symbol = value.get("symbol")
            if isinstance(symbol, str):
                symbols.add(symbol)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(value)
    return symbols


def _symbol_bounds(
    libraries: dict[str, Any],
    symbol: str,
) -> tuple[float, float, float, float]:
    library = next(
        (candidate for candidate in libraries.values() if symbol in candidate.blocks),
        None,
    )
    if library is None:
        raise LayoutError(f"Required symbol {symbol!r} is missing from the loaded libraries")
    extents = bbox.extents(library.blocks[symbol])
    if not extents.has_data:
        raise LayoutError(f"Required symbol {symbol!r} has no measurable geometry")
    return (
        float(extents.extmin.x),
        float(extents.extmin.y),
        float(extents.extmax.x),
        float(extents.extmax.y),
    )


def _breaker_height_mm(
    template_set: dict[str, Any],
    libraries: dict[str, Any],
    field_path: str,
) -> float:
    heights: list[float] = []
    for symbol in sorted(_breaker_reference_symbols(template_set)):
        try:
            bounds = _symbol_bounds(libraries, symbol)
        except LayoutError as exc:
            raise LayoutError(f"{field_path}: {exc}") from exc
        heights.append(bounds[3] - bounds[1])
    if not heights or max(heights) <= _EPSILON:
        raise LayoutError(
            f"{field_path}: the selected templates do not define a measurable "
            "circuit-breaker symbol for spacing"
        )
    return max(heights)


def _maximum_text_height(geometries: list[TemplateGeometry]) -> float:
    return max(
        (
            _text_height(entity)
            for geometry in geometries
            for entity in _text_entities(geometry.document.modelspace())
        ),
        default=0.0,
    )


def _extend_template_remote(
    geometry: TemplateGeometry,
    required_rise_mm: float,
    *,
    field_path: str,
) -> TemplateGeometry:
    bus_y = min(point[1] for point in geometry.connection_ports)
    current_rise = bus_y - geometry.remote_port[1]
    extension = required_rise_mm - current_rise
    if extension <= _EPSILON:
        return geometry
    space = geometry.document.modelspace()
    markers = list(space.query("POINT[layer=='SLD_EXTERNAL']"))
    if not markers:
        return geometry
    external_labels = list(space.query("TEXT[layer=='SLD_EXTERNAL_LABEL']"))
    if not external_labels:
        raise LayoutError(
            f"{field_path}: external endpoint has no label to move with its wire"
        )
    old_remote = geometry.remote_port
    new_remote = (old_remote[0], old_remote[1] - extension)
    space.add_line(
        old_remote,
        new_remote,
        dxfattribs={"layer": "SLD_WIRES"},
    )
    for marker in markers:
        marker.dxf.location = (
            marker.dxf.location.x,
            marker.dxf.location.y - extension,
            marker.dxf.location.z,
        )
    for label in external_labels:
        label.dxf.insert = (
            label.dxf.insert.x,
            label.dxf.insert.y - extension,
            label.dxf.insert.z,
        )
    return TemplateGeometry(
        geometry.document,
        geometry.resolved,
        geometry.connection_ports,
        new_remote,
    )


def _position_template_labels(
    geometry: TemplateGeometry,
    insert: Point,
    angle: float,
    *,
    clearance_mm: float,
    existing_devices: list[dict[str, Any]],
    existing_texts: list[dict[str, Any]],
    existing_wires: list[dict[str, Any]],
    planned_wires: list[tuple[Point, Point]],
    field_path: str,
) -> None:
    space = geometry.document.modelspace()
    devices = list(space.query("INSERT"))
    labels = _text_entities(space)
    own_device_bounds = [
        _world_bounds(_entity_bounds(entity), insert, angle)
        for entity in devices
    ]
    own_wire_segments = [
        (
            _world(
                (float(entity.dxf.start.x), float(entity.dxf.start.y)),
                insert,
                angle,
            ),
            _world(
                (float(entity.dxf.end.x), float(entity.dxf.end.y)),
                insert,
                angle,
            ),
        )
        for entity in space.query("LINE[layer=='SLD_WIRES']")
    ] + planned_wires
    for label in labels:
        original_insert = tuple(label.dxf.insert)[:2]

        def collides() -> bool:
            bounds = _world_bounds(_entity_bounds(label), insert, angle)
            if any(
                _boxes_overlap(bounds, item["bounds"])
                for item in existing_devices + existing_texts
            ) or any(_boxes_overlap(bounds, other) for other in own_device_bounds):
                return True
            if any(
                other is not label
                and _boxes_overlap(
                    bounds,
                    _world_bounds(_entity_bounds(other), insert, angle),
                )
                for other in labels
            ):
                return True
            return any(
                _line_crosses_box(
                    tuple(wire["start"]), tuple(wire["end"]), bounds
                )
                for wire in existing_wires
            ) or any(
                _line_crosses_box(start, end, bounds)
                for start, end in own_wire_segments
            )

        if not collides():
            continue
        step_size = max(clearance_mm, _text_height(label) / 2.0)
        all_bounds = (
            own_device_bounds
            + [item["bounds"] for item in existing_devices + existing_texts]
            + [
                _world_bounds(_entity_bounds(other), insert, angle)
                for other in labels
            ]
        )
        if all_bounds:
            drawing_span = max(
                max(bounds[2] for bounds in all_bounds)
                - min(bounds[0] for bounds in all_bounds),
                max(bounds[3] for bounds in all_bounds)
                - min(bounds[1] for bounds in all_bounds),
            )
        else:
            drawing_span = step_size
        search_limit = max(
            8,
            math.ceil(
                (drawing_span + _text_height(label) + clearance_mm)
                / step_size
            )
            + 2,
        )
        placed = False
        for step in range(1, search_limit + 1):
            offsets = (
                (0.0, step * step_size),
                (0.0, -step * step_size),
                (step * step_size, 0.0),
                (-step * step_size, 0.0),
            )
            for dx, dy in offsets:
                local_shift = _inverse((dx, dy), angle)
                label.dxf.insert = (
                    float(original_insert[0]) + local_shift[0],
                    float(original_insert[1]) + local_shift[1],
                )
                if not collides():
                    placed = True
                    break
            if placed:
                break
        if not placed:
            label.dxf.insert = original_insert
            raise _ScaleDependentLayoutError(
                f"{field_path}: could not place a template label without "
                "overlapping a device, wire, or other label"
            )


def _world_bounds(
    bounds: tuple[float, float, float, float], insert: Point, angle: float
) -> list[float]:
    corners = (
        (bounds[0], bounds[1]),
        (bounds[0], bounds[3]),
        (bounds[2], bounds[1]),
        (bounds[2], bounds[3]),
    )
    transformed = [_world(point, insert, angle) for point in corners]
    return [
        round(min(point[0] for point in transformed), 6),
        round(min(point[1] for point in transformed), 6),
        round(max(point[0] for point in transformed), 6),
        round(max(point[1] for point in transformed), 6),
    ]


def _point_on_segment(point: Point, start: Point, end: Point) -> bool:
    cross = (point[0] - start[0]) * (end[1] - start[1]) - (
        point[1] - start[1]
    ) * (end[0] - start[0])
    if abs(cross) > _EPSILON:
        return False
    return (
        min(start[0], end[0]) - _EPSILON
        <= point[0]
        <= max(start[0], end[0]) + _EPSILON
        and min(start[1], end[1]) - _EPSILON
        <= point[1]
        <= max(start[1], end[1]) + _EPSILON
    )


def _boxes_overlap(
    first: list[float], second: list[float], clearance: float = _EPSILON
) -> bool:
    return (
        first[0] < second[2] - clearance
        and second[0] < first[2] - clearance
        and first[1] < second[3] - clearance
        and second[1] < first[3] - clearance
    )


def _union_bounds(boxes: list[list[float]]) -> list[float] | None:
    if not boxes:
        return None
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _box_distance(first: list[float], second: list[float]) -> float:
    dx = max(first[0] - second[2], second[0] - first[2], 0.0)
    dy = max(first[1] - second[3], second[1] - first[3], 0.0)
    return math.hypot(dx, dy)


def _owner_bounds(layout_data: dict[str, Any], owner: str) -> list[float] | None:
    if owner == "station":
        boxes = [
            item["bounds"] for item in layout_data.get("device_bounds", [])
        ] + [
            item["bounds"]
            for item in layout_data.get("text_bounds", [])
            if item.get("kind") != "layout_label"
        ] + [
            [
                min(wire["start"][0], wire["end"][0]),
                min(wire["start"][1], wire["end"][1]),
                max(wire["start"][0], wire["end"][0]),
                max(wire["start"][1], wire["end"][1]),
            ]
            for wire in layout_data.get("wires", [])
        ]
    else:
        boxes = [
            item["bounds"]
            for item in layout_data.get("device_bounds", [])
            if item["owner"] == owner
        ] + [
            item["bounds"]
            for item in layout_data.get("text_bounds", [])
            if item["owner"] == owner
            and item.get("kind") != "layout_label"
        ]
    return _union_bounds(boxes)


def _label_candidate_positions(
    label: Any,
    owner_bounds: list[float],
    max_distance_mm: float,
    clearance_mm: float,
) -> list[tuple[Point, list[float], float]]:
    current_bounds = list(_entity_bounds(label))
    current_insert = (float(label.dxf.insert.x), float(label.dxf.insert.y))
    width = current_bounds[2] - current_bounds[0]
    height = current_bounds[3] - current_bounds[1]
    candidates: list[tuple[Point, list[float], float, int]] = []
    seen: set[tuple[float, float]] = set()

    def add(left: float, bottom: float) -> None:
        candidate_bounds = [
            left,
            bottom,
            left + width,
            bottom + height,
        ]
        distance = _box_distance(candidate_bounds, owner_bounds)
        if distance > max_distance_mm + _EPSILON:
            return
        insert = (
            current_insert[0] + left - current_bounds[0],
            current_insert[1] + bottom - current_bounds[1],
        )
        key = (round(insert[0], 6), round(insert[1], 6))
        if key in seen:
            return
        seen.add(key)
        candidates.append((insert, candidate_bounds, distance, len(candidates)))

    add(current_bounds[0], current_bounds[1])
    owner_center_x = (owner_bounds[0] + owner_bounds[2]) / 2.0
    owner_center_y = (owner_bounds[1] + owner_bounds[3]) / 2.0
    step = max(clearance_mm, _text_height(label) / 2.0)
    distances = [clearance_mm]
    while distances[-1] < max_distance_mm - _EPSILON:
        distances.append(min(distances[-1] + step, max_distance_mm))
    for distance in distances:
        positions = [
            (owner_bounds[2] + distance, owner_center_y - height / 2.0),
            (owner_bounds[0] - distance - width, owner_center_y - height / 2.0),
            (owner_center_x - width / 2.0, owner_bounds[3] + distance),
            (owner_center_x - width / 2.0, owner_bounds[1] - distance - height),
        ]
        diagonal_gap = distance / math.sqrt(2.0)
        if diagonal_gap >= clearance_mm:
            positions.extend(
                [
                    (owner_bounds[2] + diagonal_gap, owner_bounds[3] + diagonal_gap),
                    (
                        owner_bounds[0] - diagonal_gap - width,
                        owner_bounds[3] + diagonal_gap,
                    ),
                    (
                        owner_bounds[2] + diagonal_gap,
                        owner_bounds[1] - diagonal_gap - height,
                    ),
                    (
                        owner_bounds[0] - diagonal_gap - width,
                        owner_bounds[1] - diagonal_gap - height,
                    ),
                ]
            )
        for left, bottom in positions:
            add(left, bottom)
    candidates.sort(key=lambda item: (item[2], item[3]))
    return [(insert, bounds, distance) for insert, bounds, distance, _ in candidates]


def _line_crosses_box(
    start: Point, end: Point, bounds: list[float]
) -> bool:
    if math.isclose(start[1], end[1], abs_tol=_EPSILON):
        return (
            bounds[1] + _EPSILON < start[1] < bounds[3] - _EPSILON
            and max(min(start[0], end[0]), bounds[0])
            < min(max(start[0], end[0]), bounds[2]) - _EPSILON
        )
    if math.isclose(start[0], end[0], abs_tol=_EPSILON):
        return (
            bounds[0] + _EPSILON < start[0] < bounds[2] - _EPSILON
            and max(min(start[1], end[1]), bounds[1])
            < min(max(start[1], end[1]), bounds[3]) - _EPSILON
        )
    return True


def _add_selector_captions(
    space: Any,
    device_bounds: list[dict[str, Any]],
    text_bounds: list[dict[str, Any]],
    wires: list[dict[str, Any]],
    *,
    text_height_mm: float,
    label_max_chars: int,
) -> None:
    selector_devices = [
        device
        for device in device_bounds
        if str(device.get("role", "")).startswith("SELECTOR DS")
    ]
    for device in selector_devices:
        text = str(device["role"])
        label = _add_wrapped_text(
            space,
            text,
            {
                "layer": "SLD_DEVICE_LABEL",
                "height": text_height_mm,
                "insert": (0.0, 0.0),
            },
            max_chars=label_max_chars,
        )
        label_bounds = _entity_bounds(label)
        label_width = label_bounds[2] - label_bounds[0]
        label_height = label_bounds[3] - label_bounds[1]
        x0, y0, x1, y1 = device["bounds"]
        center_x = (x0 + x1) / 2.0
        center_y = (y0 + y1) / 2.0
        step = max(label_height, 12.0)
        placed = False
        for index in range(9):
            offsets = (0.0,) if index == 0 else (index * step, -index * step)
            for offset in offsets:
                candidates = (
                    (x1 + 5.0, center_y - label_height / 2.0 + offset),
                    (
                        x0 - label_width - 5.0,
                        center_y - label_height / 2.0 + offset,
                    ),
                    (center_x - label_width / 2.0 + offset, y1 + 5.0),
                    (
                        center_x - label_width / 2.0 + offset,
                        y0 - label_height - 5.0,
                    ),
                )
                for candidate in candidates:
                    label.dxf.insert = candidate
                    bounds = list(_entity_bounds(label))
                    if any(
                        other is not device
                        and _boxes_overlap(bounds, other["bounds"])
                        for other in device_bounds
                    ):
                        continue
                    if any(
                        _boxes_overlap(bounds, other["bounds"])
                        for other in text_bounds
                    ):
                        continue
                    if any(
                        _line_crosses_box(
                            tuple(wire["start"]),
                            tuple(wire["end"]),
                            bounds,
                        )
                        for wire in wires
                    ):
                        continue
                    text_bounds.append(
                        {
                            "owner": device["owner"],
                            "text": _text_content(label),
                            "bounds": bounds,
                            "height_mm": _text_height(label),
                            "kind": "selector_caption",
                            "layer": "SLD_DEVICE_LABEL",
                            **_text_orientation(label),
                            **_text_render_metadata(label, candidate),
                        }
                    )
                    placed = True
                    break
                if placed:
                    break
            if placed:
                break
        if not placed:
            space.delete_entity(label)
            raise LayoutError(
                f"could not place selector caption {text!r} without overlap"
            )


def _render_svg(doc: ezdxf.EzDxf, margin_mm: float = 20.0) -> str:
    backend = SVGBackend()
    Frontend(RenderContext(doc), backend).draw_layout(doc.modelspace())
    extents = bbox.extents(doc.modelspace())
    if not extents.has_data:
        width = height = 1.0
    else:
        padding = max(
            20.0,
            margin_mm,
            (extents.extmax.x - extents.extmin.x)
            * 0.01,
            (extents.extmax.y - extents.extmin.y)
            * 0.01,
        )
        width = max(1.0, extents.extmax.x - extents.extmin.x + 2.0 * padding)
        height = max(1.0, extents.extmax.y - extents.extmin.y + 2.0 * padding)
    return backend.get_string(Page(width, height, Units.mm))


def _graph_components(
    wires: list[dict[str, Any]],
    split_points: list[Point] | None = None,
) -> dict[Point, set[Point]]:
    graph: dict[Point, set[Point]] = defaultdict(set)
    segments = [
        (
            (float(wire["start"][0]), float(wire["start"][1])),
            (float(wire["end"][0]), float(wire["end"][1])),
        )
        for wire in wires
    ]
    vertices = {point for segment in segments for point in segment}
    vertices.update(split_points or [])
    for start, end in segments:
        dx, dy = end[0] - start[0], end[1] - start[1]
        length_squared = dx * dx + dy * dy
        on_segment: list[tuple[float, Point]] = []
        for point in vertices:
            cross = (point[0] - start[0]) * dy - (point[1] - start[1]) * dx
            if abs(cross) > _EPSILON:
                continue
            projection = (
                (point[0] - start[0]) * dx + (point[1] - start[1]) * dy
            ) / length_squared
            if -_EPSILON <= projection <= 1.0 + _EPSILON:
                on_segment.append((projection, point))
        on_segment.sort(key=lambda item: item[0])
        for (_, first), (_, second) in zip(on_segment, on_segment[1:]):
            graph[first].add(second)
            graph[second].add(first)
    return graph


def _reachable(graph: dict[Point, set[Point]], start: Point, end: Point) -> bool:
    if _close_point(start, end):
        return True
    queue = [start]
    seen = {start}
    while queue:
        current = queue.pop()
        for neighbor in graph.get(current, set()):
            if _close_point(neighbor, end):
                return True
            if neighbor not in seen:
                seen.add(neighbor)
                queue.append(neighbor)
    return False


def _check_spacing_record(
    errors: list[str],
    name: str,
    record: dict[str, Any],
) -> None:
    if record.get("compact_for_sheet", False):
        clearance_errors = [
            item
            for item in record.get("adjacent_clearance_checks", [])
            if item["actual_mm"] < item["geometric_minimum_mm"] - _EPSILON
        ]
        if clearance_errors:
            item = clearance_errors[0]
            errors.append(
                f"{name}: compact gap between {item['from_bay']} and "
                f"{item['to_bay']} is {item['actual_mm']:.3f} mm, below "
                f"the geometry minimum {item['geometric_minimum_mm']:.3f} mm"
            )
        elif not record.get("adjacent_clearance_checks") and (
            record["actual_mm"] < record["geometric_minimum_mm"] - _EPSILON
        ):
            errors.append(
                f"{name}: compact spacing {record['actual_mm']:.3f} mm is below "
                f"the geometry minimum {record['geometric_minimum_mm']:.3f} mm"
            )
        return
    target_ratio = record["target_ratio"]
    actual_ratio = record["ratio"]
    lower = target_ratio * (1.0 - _SPACING_TOLERANCE)
    upper = target_ratio * (1.0 + _SPACING_TOLERANCE)
    if actual_ratio < lower - _EPSILON:
        errors.append(
            f"{name}: spacing ratio {actual_ratio:.3f} is below target band "
            f"{lower:.3f}..{upper:.3f}"
        )
        return
    target_mm = record["target_mm"]
    fit_required_ratio = (
        record.get("fit_required_mm", 0.0) / (target_mm / target_ratio)
        if target_mm > 0.0
        else 0.0
    )
    if actual_ratio > upper + _EPSILON and fit_required_ratio < actual_ratio - _EPSILON:
        errors.append(
            f"{name}: spacing ratio {actual_ratio:.3f} exceeds target band "
            f"{lower:.3f}..{upper:.3f} without a geometry-fit requirement"
        )


def _sheet_fit_errors(
    layout_data: dict[str, Any],
    metrics: dict[str, Any],
) -> list[str]:
    if metrics["sheet_fits"]:
        return []
    usable_width, usable_height = metrics["usable_area_mm"]
    paper_width, paper_height = metrics["drawing_size_on_paper_mm"]
    scale = metrics["selected_scale"]
    prefix = (
        "sheet is too small for this station"
        if not layout_data.get("scale_explicit", False)
        else f"drawing at explicit scale {scale} does not fit"
    )
    contributors = sorted(
        layout_data.get("positions", {}).get(
            "column_width_contributors", {}
        ).items(),
        key=lambda item: item[1].get("width_mm", 0.0),
        reverse=True,
    )[:3]
    contributor_detail = "; ".join(
        f"{section_id}: {item['width_mm']:.1f} mm driven by "
        f"{item['limiting_element']['type']} "
        f"{item['limiting_element']['owner']}"
        for section_id, item in contributors
    )
    message = (
        f"{prefix} at {scale}: required {paper_width:.1f} × "
        f"{paper_height:.1f} mm; usable area is "
        f"{usable_width:.1f} × {usable_height:.1f} mm"
    )
    if contributor_detail:
        message += f"; largest width contributors (up to 3): {contributor_detail}"
    return [message]


def validate_layout_data(layout_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Rebuild connectivity and geometric checks from serialized coordinates."""
    wires = layout_data.get("wires", [])
    connections = layout_data.get("connections", [])
    busbars = layout_data.get("busbars", [])
    junctions = layout_data.get("junctions", [])
    device_points = [
        (float(point[0]), float(point[1]))
        for point in layout_data.get("device_connection_points", [])
    ]
    external_points = [
        (float(point[0]), float(point[1]))
        for point in layout_data.get("external_endpoints", [])
    ]
    marker_points = [
        (float(point[0]), float(point[1]))
        for point in layout_data.get("marker_points", [])
    ]
    connection_points = [
        (float(connection["bus_point"][0]), float(connection["bus_point"][1]))
        for connection in connections
    ] + [
        (float(connection["device_point"][0]), float(connection["device_point"][1]))
        for connection in connections
    ]
    tap_points = [
        (float(junction["position"][0]), float(junction["position"][1]))
        for junction in junctions
        if junction.get("kind") == "tap"
    ]
    graph = _graph_components(
        wires,
        device_points
        + external_points
        + marker_points
        + connection_points
        + tap_points,
    )
    missing_connections = []
    for connection in connections:
        start = tuple(connection["bus_point"])
        end = tuple(connection["device_point"])
        if not _reachable(graph, start, end):
            missing_connections.append(
                f"{connection['entity_id']} bus connection "
                f"{connection['busbar_id']}:{connection['section_id']} "
                f"does not reach its named device point"
            )

    endpoint_errors = []
    wire_endpoints = [
        (tuple(wire["start"]), tuple(wire["end"]))
        for wire in wires
    ]
    allowed_nodes = (
        device_points
        + external_points
        + marker_points
        + connection_points
        + tap_points
    )
    degree: dict[Point, int] = defaultdict(int)
    for start, end in wire_endpoints:
        degree[(float(start[0]), float(start[1]))] += 1
        degree[(float(end[0]), float(end[1]))] += 1
    for wire in wires:
        for raw_endpoint in (wire["start"], wire["end"]):
            endpoint = (float(raw_endpoint[0]), float(raw_endpoint[1]))
            on_busbar = any(
                _point_on_segment(
                    endpoint,
                    tuple(segment["start"]),
                    tuple(segment["end"]),
                )
                for busbar in busbars
                for segment in busbar["segments"]
            )
            if (
                not on_busbar
                and degree[endpoint] <= 1
                and not any(_close_point(endpoint, allowed) for allowed in allowed_nodes)
            ):
                endpoint_errors.append(f"wire ends at unlabelled point {endpoint!r}")

    unconnected_devices = [
        f"device connection point {point!r} has no wire"
        for point in device_points
        if not any(
            _point_on_segment(point, start, end)
            for start, end in wire_endpoints
        )
    ]
    tap_errors = [
        f"tap at {point!r} has no connected wire"
        for point in tap_points
        if not any(
            _point_on_segment(point, start, end)
            for start, end in wire_endpoints
        )
    ]
    junction_errors = []
    real_junctions = tap_points + connection_points
    for junction in junctions:
        point = (float(junction["position"][0]), float(junction["position"][1]))
        if junction.get("kind") not in {"tap", "bus_connection"}:
            junction_errors.append(
                f"unexpected junction at {point!r} is not a declared connection"
            )
        elif not any(_close_point(point, real) for real in real_junctions):
            junction_errors.append(f"junction at {point!r} is not a real connection")

    device_count_errors = [
        f"{placement['id']}: expected {placement.get('expected_device_count')} "
        f"device insert(s), found {len(placement.get('devices', []))}"
        for placement in layout_data.get("device_placements", [])
        if placement.get("expected_device_count")
        != len(placement.get("devices", []))
    ]
    expected_counts = layout_data.get("model_counts", {})
    actual_counts = {
        "busbars": len(layout_data.get("busbars", [])),
        "bays": sum(
            placement.get("kind") == "bay"
            for placement in layout_data.get("device_placements", [])
        ),
        "section_links": sum(
            placement.get("kind") == "section_link"
            for placement in layout_data.get("device_placements", [])
        ),
        "transformers": len(layout_data.get("transformers", [])),
    }
    model_count_errors = [
        f"{key}: expected {expected_counts.get(key)}, found {actual}"
        for key, actual in actual_counts.items()
        if expected_counts.get(key) != actual
    ]
    quality_metrics = _quality_metrics(
        layout_data,
        tuple(layout_data.get("usable_area_mm", _DEFAULT_USABLE_AREA_MM)),
    )
    wire_crossing_check = _wire_crossing_validation(wires, junctions)
    label_near_owner = _label_near_owner_check(layout_data)
    text_orientation = _text_orientation_errors(layout_data)
    drawing_bounds, drawing_margin = _drawing_bounds_errors(
        layout_data, quality_metrics
    )
    quality_errors = []
    if quality_metrics["smallest_text_paper_height_mm"] < _MIN_TEXT_PAPER_HEIGHT_MM:
        quality_errors.append(
            "smallest text on paper is "
            f"{quality_metrics['smallest_text_paper_height_mm']:.2f} mm; "
            f"minimum is {_MIN_TEXT_PAPER_HEIGHT_MM:.2f} mm"
        )
    if not math.isfinite(quality_metrics["total_wire_length_mm"]):
        quality_errors.append("total wire length is not finite")
    if quality_metrics["total_wire_length_mm"] < 0:
        quality_errors.append("total wire length is negative")
    if any(value > 2 for value in quality_metrics["transformer_connection_bends"].values()):
        quality_errors.append("a transformer connection route has more than two bends")
    for transformer in layout_data.get("transformers", []):
        if not transformer.get("same_section_column"):
            continue
        if any(
            quality_metrics["transformer_connection_bends"].get(
                f"{transformer['id']}:{side}", 0
            )
            != 0
            for side in ("hv", "lv")
        ):
            quality_errors.append(
                f"{transformer['id']}: same-section transformer routes must be straight"
            )
    if not math.isfinite(quality_metrics["max_transformer_bay_horizontal_offset_mm"]):
        quality_errors.append("maximum transformer-to-bay offset is not finite")
    if not 0.0 <= quality_metrics["empty_space_ratio"] <= _MAX_FOOTPRINT_EMPTY_SPACE_RATIO:
        quality_errors.append(
            "footprint-envelope empty-space ratio exceeds "
            f"{_MAX_FOOTPRINT_EMPTY_SPACE_RATIO:.2f}"
        )
    if quality_metrics["wire_crossings"] < 0:
        quality_errors.append("wire crossing count is negative")
    missing_declared_points = quality_metrics["wire_cap_formula"][
        "missing_declared_connection_points"
    ]
    if missing_declared_points:
        quality_errors.append(
            "geometry-based wire cap has no declared connection points for: "
            + ", ".join(missing_declared_points)
        )
    placements_by_id = {
        item["id"]: item
        for item in layout_data.get("device_placements", [])
    }
    for bay_id, length_h in quality_metrics["per_bay_wire_length_H"].items():
        placement = placements_by_id.get(bay_id)
        if placement is None:
            continue
        cap_h = quality_metrics["per_bay_wire_length_cap_H"].get(bay_id)
        if cap_h is None:
            quality_errors.append(
                f"{bay_id}: geometry-based wire cap could not be calculated"
            )
            continue
        if length_h > cap_h + _EPSILON:
            breaker_height = float(
                layout_data.get("positions", {})
                .get("breaker_height_by_level_mm", {})
                .get(placement.get("voltage_level_id"), 0.0)
            )
            horizontal_span_h = (
                quality_metrics[
                    "per_bay_declared_connection_horizontal_span_mm"
                ][bay_id]
                / breaker_height
                if breaker_height > 0.0
                else 0.0
            )
            selector_branch_allowance_h = quality_metrics[
                "per_bay_selector_branch_allowance_H"
            ].get(bay_id, 0.0)
            quality_errors.append(
                f"{bay_id}: wire length {length_h:.3f}H exceeds "
                f"geometry-based cap {cap_h:.3f}H "
                f"(55H + 1.25 x {horizontal_span_h:.3f}H horizontal span "
                f"+ {selector_branch_allowance_h:.3f}H selector fork path)"
            )
    for key, spacing in layout_data.get("positions", {}).get(
        "bay_slot_spacing", {}
    ).items():
        _check_spacing_record(
            quality_errors,
            key,
            spacing,
        )
    for key, spacing in layout_data.get("positions", {}).get(
        "busbar_spacing", {}
    ).items():
        _check_spacing_record(quality_errors, key, spacing)
    for key, spacing in layout_data.get("positions", {}).get(
        "bay_height_spacing", {}
    ).items():
        _check_spacing_record(quality_errors, key, spacing)
    for key, spacing in layout_data.get("positions", {}).get(
        "level_gap_spacing", {}
    ).items():
        _check_spacing_record(quality_errors, key, spacing)
    device_boxes = layout_data.get("device_bounds", [])
    text_boxes = layout_data.get("text_bounds", [])
    device_overlap_errors = []
    for index, first in enumerate(device_boxes):
        for second in device_boxes[index + 1 :]:
            if _boxes_overlap(first["bounds"], second["bounds"]):
                device_overlap_errors.append(
                    f"{first['owner']}:{first['symbol']} overlaps "
                    f"{second['owner']}:{second['symbol']}"
                )
    device_text_errors = [
        f"{device['owner']}:{device['symbol']} overlaps label {text['text']!r}"
        for device in device_boxes
        for text in text_boxes
        if _boxes_overlap(device["bounds"], text["bounds"])
    ]
    wire_device_errors = []
    wire_text_errors = []
    for wire in wires:
        start, end = tuple(wire["start"]), tuple(wire["end"])
        for device in device_boxes:
            reaches_terminal = any(
                _close_point(start, tuple(point))
                or _close_point(end, tuple(point))
                for point in device.get("connection_points", [])
            )
            if reaches_terminal or (
                wire.get("owner") == device["owner"]
                and wire["net_id"].startswith("internal:")
            ):
                continue
            if _line_crosses_box(start, end, device["bounds"]):
                wire_device_errors.append(
                    f"{wire['net_id']} crosses {device['owner']}:{device['symbol']}"
                )
        for text in text_boxes:
            if _line_crosses_box(start, end, text["bounds"]):
                wire_text_errors.append(
                    f"{wire['net_id']} crosses label {text['text']!r}"
                )

    return {
        "connectivity_rebuilt_from_final_coordinates": {
            "expected_connections": len(connections),
            "missing_connections": missing_connections,
            "passed": not missing_connections,
        },
        "wire_endpoints_touch_connections": {
            "errors": endpoint_errors,
            "passed": not endpoint_errors,
        },
        "every_device_is_connected": {
            "errors": unconnected_devices,
            "passed": not unconnected_devices,
        },
        "every_tap_has_a_dot_and_wire": {
            "tap_count": len(tap_points),
            "errors": tap_errors,
            "passed": not tap_errors,
        },
        "device_counts_match_templates": {
            "errors": device_count_errors,
            "passed": not device_count_errors,
        },
        "model_entity_counts_match": {
            "errors": model_count_errors,
            "passed": not model_count_errors,
        },
        "no_unexpected_junction_dots": {
            "errors": junction_errors,
            "passed": not junction_errors,
        },
        "no_unexpected_wire_crossings": wire_crossing_check,
        "no_collinear_wire_overlaps": {
            "errors": _check_collinear_overlaps(wires),
            "passed": not _check_collinear_overlaps(wires),
        },
        "no_device_device_overlaps": {
            "errors": device_overlap_errors,
            "passed": not device_overlap_errors,
        },
        "no_device_text_overlaps": {
            "errors": device_text_errors,
            "passed": not device_text_errors,
        },
        "no_wire_device_overlaps": {
            "errors": wire_device_errors,
            "passed": not wire_device_errors,
        },
        "no_wire_text_overlaps": {
            "errors": wire_text_errors,
            "passed": not wire_text_errors,
        },
        "label_near_owner": label_near_owner,
        "text_orientation": {
            "errors": text_orientation,
            "passed": not text_orientation,
        },
        "drawing_bounds_include_labels": {
            "errors": drawing_bounds,
            "minimum_margin_mm": drawing_margin,
            "required_margin_mm": quality_metrics["drawing_margin_mm"],
            "passed": not drawing_bounds,
        },
        "quality_metrics": {
            "metrics": quality_metrics,
            "errors": quality_errors,
            "passed": not quality_errors,
        },
        "sheet_fit": {
            "errors": _sheet_fit_errors(layout_data, quality_metrics),
            "passed": quality_metrics["sheet_fits"],
        },
    }


def _check_collinear_overlaps(wires: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    for index, first in enumerate(wires):
        ax, ay = first["start"]
        bx, by = first["end"]
        for second in wires[index + 1 :]:
            cx, cy = second["start"]
            dx, dy = second["end"]
            if math.isclose(ay, by, abs_tol=_EPSILON) and math.isclose(
                cy, dy, abs_tol=_EPSILON
            ) and math.isclose(ay, cy, abs_tol=_EPSILON):
                overlap = min(max(ax, bx), max(cx, dx)) - max(min(ax, bx), min(cx, dx))
                if overlap > _EPSILON:
                    errors.append(
                        f"collinear wire overlap between {first['net_id']!r} and "
                        f"{second['net_id']!r}: {first['start']!r}->{first['end']!r} "
                        f"vs {second['start']!r}->{second['end']!r}"
                    )
            elif math.isclose(ax, bx, abs_tol=_EPSILON) and math.isclose(
                cx, dx, abs_tol=_EPSILON
            ) and math.isclose(ax, cx, abs_tol=_EPSILON):
                overlap = min(max(ay, by), max(cy, dy)) - max(min(ay, by), min(cy, dy))
                if overlap > _EPSILON:
                    errors.append(
                        f"collinear wire overlap between {first['net_id']!r} and "
                        f"{second['net_id']!r}: {first['start']!r}->{first['end']!r} "
                        f"vs {second['start']!r}->{second['end']!r}"
                    )
    return errors


def _candidate_collinear_overlap(
    existing_wires: list[dict[str, Any]],
    candidate_wires: list[dict[str, Any]],
) -> bool:
    for candidate in candidate_wires:
        ax, ay = candidate["start"]
        bx, by = candidate["end"]
        for existing in existing_wires:
            cx, cy = existing["start"]
            dx, dy = existing["end"]
            if math.isclose(ay, by, abs_tol=_EPSILON) and math.isclose(
                cy, dy, abs_tol=_EPSILON
            ) and math.isclose(ay, cy, abs_tol=_EPSILON):
                overlap = min(max(ax, bx), max(cx, dx)) - max(
                    min(ax, bx), min(cx, dx)
                )
                if overlap > _EPSILON:
                    return True
            elif math.isclose(ax, bx, abs_tol=_EPSILON) and math.isclose(
                cx, dx, abs_tol=_EPSILON
            ) and math.isclose(ax, cx, abs_tol=_EPSILON):
                overlap = min(max(ay, by), max(cy, dy)) - max(
                    min(ay, by), min(cy, dy)
                )
                if overlap > _EPSILON:
                    return True
    return False


def _wire_crossing_point(
    first: dict[str, Any],
    second: dict[str, Any],
) -> Point | None:
    ax, ay = first["start"]
    bx, by = first["end"]
    cx, cy = second["start"]
    dx, dy = second["end"]
    if math.isclose(ay, by, abs_tol=_EPSILON) and math.isclose(
        cx, dx, abs_tol=_EPSILON
    ):
        if (
            min(ax, bx) + _EPSILON < cx < max(ax, bx) - _EPSILON
            and min(cy, dy) + _EPSILON < ay < max(cy, dy) - _EPSILON
        ):
            return float(cx), float(ay)
    elif math.isclose(ax, bx, abs_tol=_EPSILON) and math.isclose(
        cy, dy, abs_tol=_EPSILON
    ):
        if (
            min(cx, dx) + _EPSILON < ax < max(cx, dx) - _EPSILON
            and min(ay, by) + _EPSILON < cy < max(ay, by) - _EPSILON
        ):
            return float(ax), float(cy)
    return None


def _point_inside_wire(point: Point, wire: dict[str, Any]) -> bool:
    x, y = point
    x1, y1 = wire["start"]
    x2, y2 = wire["end"]
    return (
        math.isclose(y1, y2, abs_tol=_EPSILON)
        and math.isclose(y, y1, abs_tol=_EPSILON)
        and min(x1, x2) + _EPSILON < x < max(x1, x2) - _EPSILON
    ) or (
        math.isclose(x1, x2, abs_tol=_EPSILON)
        and math.isclose(x, x1, abs_tol=_EPSILON)
        and min(y1, y2) + _EPSILON < y < max(y1, y2) - _EPSILON
    )


def _candidate_wire_crosses_existing(
    existing_wires: list[dict[str, Any]],
    candidate_wires: list[dict[str, Any]],
    *,
    allowed_busbar_id: str | None = None,
) -> bool:
    if not candidate_wires:
        return False
    route_start = tuple(candidate_wires[0]["start"])
    route_end = tuple(candidate_wires[-1]["end"])
    for candidate_index, candidate in enumerate(candidate_wires):
        for existing in existing_wires:
            crossing = _wire_crossing_point(candidate, existing)
            candidate_vertical = math.isclose(
                candidate["start"][0],
                candidate["end"][0],
                abs_tol=_EPSILON,
            )
            if (
                crossing is not None
                and allowed_busbar_id is not None
                and candidate_vertical
                and existing.get("kind") == "busbar"
                and existing.get("busbar_id") != allowed_busbar_id
            ):
                continue
            if crossing is not None:
                return True
            for point in (tuple(candidate["start"]), tuple(candidate["end"])):
                if (
                    point not in {route_start, route_end}
                    and _point_inside_wire(point, existing)
                ):
                    adjacent_index = (
                        candidate_index - 1
                        if point == tuple(candidate["start"])
                        else candidate_index + 1
                    )
                    pass_through = (
                        0 <= adjacent_index < len(candidate_wires)
                        and allowed_busbar_id is not None
                        and candidate_vertical
                        and math.isclose(
                            candidate_wires[adjacent_index]["start"][0],
                            candidate_wires[adjacent_index]["end"][0],
                            abs_tol=_EPSILON,
                        )
                        and math.isclose(
                            existing["start"][1],
                            existing["end"][1],
                            abs_tol=_EPSILON,
                        )
                        and existing.get("kind") == "busbar"
                        and existing.get("busbar_id") != allowed_busbar_id
                    )
                    if pass_through:
                        continue
                    return True
    return False


def _choose_selector_route(
    start: Point,
    end: Point,
    *,
    direction: float,
    target_busbar_id: str,
    track_spacing: float,
    blocked_boxes: list[list[float]],
    existing_wires: list[dict[str, Any]],
    reserved_segments: list[tuple[Point, Point]],
    reserved_lane_y: list[float],
    field_path: str,
) -> tuple[float, float, list[tuple[Point, Point]]]:
    if track_spacing <= _EPSILON:
        raise LayoutError(f"{field_path}: selector route track spacing must be positive")

    max_distance = max(
        (
            abs(y - bound)
            for box in blocked_boxes
            for y in (start[1], end[1])
            for bound in (box[1], box[3])
        ),
        default=track_spacing,
    )
    max_offset = max_distance + (len(reserved_lane_y) + 2) * track_spacing
    track_count = math.ceil(max_offset / track_spacing)
    reserved_wires = [
        {"start": list(first), "end": list(second)}
        for first, second in reserved_segments
    ]

    for candidate_direction in (direction, -direction):
        for track_index in range(1, track_count + 1):
            lane_offset = track_index * track_spacing
            lane_y = end[1] + candidate_direction * lane_offset
            if any(
                abs(lane_y - reserved) < track_spacing
                for reserved in reserved_lane_y
            ):
                continue
            candidates = [
                _planned_route_segments(
                    start,
                    end,
                    to_busbar=True,
                    lane_offset=lane_offset,
                    lane_direction=candidate_direction,
                )
            ]
            if math.isclose(start[1], end[1], abs_tol=_EPSILON):
                for departure_direction in (-candidate_direction, candidate_direction):
                    for departure_steps in (1, 2):
                        escape_y = (
                            start[1]
                            + departure_direction * departure_steps * track_spacing
                        )
                        for shift_steps in (-2, -1, 1, 2):
                            escape_x = start[0] + shift_steps * track_spacing
                            points = (
                                start,
                                (start[0], escape_y),
                                (escape_x, escape_y),
                                (escape_x, lane_y),
                                (end[0], lane_y),
                                end,
                            )
                            candidates.append(
                                [
                                    (first, second)
                                    for first, second in zip(
                                        points, points[1:], strict=False
                                    )
                                    if not _close_point(first, second)
                                ]
                            )
            for segments in candidates:
                if any(
                    _line_crosses_box(segment_start, segment_end, bounds)
                    for segment_start, segment_end in segments
                    for bounds in blocked_boxes
                ):
                    continue
                if _candidate_collinear_overlap(
                    existing_wires + reserved_wires,
                    [
                        {"start": list(segment_start), "end": list(segment_end)}
                        for segment_start, segment_end in segments
                    ],
                ):
                    continue
                if _candidate_wire_crosses_existing(
                    existing_wires + reserved_wires,
                    [
                        {"start": list(segment_start), "end": list(segment_end)}
                        for segment_start, segment_end in segments
                    ],
                    allowed_busbar_id=target_busbar_id,
                ):
                    continue
                return lane_offset, candidate_direction, segments

    route_xs = {start[0], end[0]}
    route_ys = {start[1], end[1]}
    clearance = max(track_spacing, _EPSILON * 10.0)
    for left, bottom, right, top in blocked_boxes:
        route_xs.update((left - clearance, right + clearance))
        route_ys.update((bottom - clearance, top + clearance))
    for wire in existing_wires + reserved_wires:
        route_xs.update((float(wire["start"][0]), float(wire["end"][0])))
        route_ys.update((float(wire["start"][1]), float(wire["end"][1])))
    xs = sorted(route_xs)
    ys = sorted(route_ys)
    x_index = {value: index for index, value in enumerate(xs)}
    y_index = {value: index for index, value in enumerate(ys)}
    start_node = (x_index[start[0]], y_index[start[1]])
    end_node = (x_index[end[0]], y_index[end[1]])
    occupied_wires = existing_wires + reserved_wires

    def point_is_blocked(point: Point) -> bool:
        if _close_point(point, start) or _close_point(point, end):
            return False
        x, y = point
        return any(
            left + _EPSILON < x < right - _EPSILON
            and bottom + _EPSILON < y < top - _EPSILON
            for left, bottom, right, top in blocked_boxes
        ) or any(
            _point_inside_wire(point, wire)
            for wire in occupied_wires
        )

    def edge_is_clear(first: Point, second: Point) -> bool:
        candidate = {"start": list(first), "end": list(second)}
        return not any(
            _line_crosses_box(first, second, box)
            for box in blocked_boxes
        ) and not _candidate_collinear_overlap(
            occupied_wires,
            [candidate],
        ) and not _candidate_wire_crosses_existing(
            occupied_wires,
            [candidate],
            allowed_busbar_id=target_busbar_id,
        )

    start_state = (*start_node, 0)
    queue = [(abs(start[0] - end[0]) + abs(start[1] - end[1]), 0.0, start_state)]
    best_cost = {start_state: 0.0}
    previous: dict[tuple[int, int, int], tuple[int, int, int]] = {}
    goal_state = None
    while queue:
        _priority, cost, state = heapq.heappop(queue)
        if cost > best_cost.get(state, math.inf) + _EPSILON:
            continue
        x_pos, y_pos, previous_direction = state
        if (x_pos, y_pos) == end_node:
            goal_state = state
            break
        current = (xs[x_pos], ys[y_pos])
        for next_x, next_y in (
            (x_pos - 1, y_pos),
            (x_pos + 1, y_pos),
            (x_pos, y_pos - 1),
            (x_pos, y_pos + 1),
        ):
            if not (0 <= next_x < len(xs) and 0 <= next_y < len(ys)):
                continue
            neighbor = (xs[next_x], ys[next_y])
            if point_is_blocked(neighbor) or not edge_is_clear(current, neighbor):
                continue
            segment_length = abs(neighbor[0] - current[0]) + abs(
                neighbor[1] - current[1]
            )
            axis = 1 if next_y == y_pos else 2
            bend_cost = (
                track_spacing * 0.25
                if previous_direction not in (0, axis)
                else 0.0
            )
            next_cost = cost + segment_length + bend_cost
            next_state = (next_x, next_y, axis)
            if next_cost >= best_cost.get(next_state, math.inf) - _EPSILON:
                continue
            best_cost[next_state] = next_cost
            previous[next_state] = state
            heuristic = abs(neighbor[0] - end[0]) + abs(
                neighbor[1] - end[1]
            )
            heapq.heappush(
                queue,
                (next_cost + heuristic, next_cost, next_state),
            )
    if goal_state is not None:
        route_nodes = [goal_state]
        while route_nodes[-1] != start_state:
            route_nodes.append(previous[route_nodes[-1]])
        route_nodes.reverse()
        points = [
            (xs[state[0]], ys[state[1]])
            for state in route_nodes
        ]
        compact_points = [points[0]]
        for point in points[1:]:
            if len(compact_points) >= 2:
                first, middle = compact_points[-2:]
                if (
                    math.isclose(first[0], middle[0], abs_tol=_EPSILON)
                    and math.isclose(middle[0], point[0], abs_tol=_EPSILON)
                ) or (
                    math.isclose(first[1], middle[1], abs_tol=_EPSILON)
                    and math.isclose(middle[1], point[1], abs_tol=_EPSILON)
                ):
                    compact_points[-1] = point
                    continue
            compact_points.append(point)
        segments = [
            (first, second)
            for first, second in zip(
                compact_points, compact_points[1:], strict=False
            )
            if not _close_point(first, second)
        ]
        horizontal_lanes = [
            first[1]
            for first, second in segments
            if math.isclose(first[1], second[1], abs_tol=_EPSILON)
        ]
        lane_y = max(horizontal_lanes, key=lambda y: abs(y - end[1]), default=end[1])
        lane_direction = 1.0 if lane_y > end[1] else -1.0
        return abs(lane_y - end[1]), lane_direction, segments

    raise LayoutError(
        f"{field_path}: unsupported selector route; no orthogonal route channel "
        "clears existing devices, labels, and wires"
    )


def _clear_busbar_target(
    target: Point,
    segment: dict[str, Any],
    blocked_bounds: list[list[float]],
    clearance: float,
    field_path: str,
) -> Point:
    start_x = float(segment["start"][0]) + clearance
    end_x = float(segment["end"][0]) - clearance
    if end_x < start_x:
        raise LayoutError(
            f"{field_path}: busbar section is too narrow for a clear connection point"
        )
    y = target[1]
    candidates = {
        min(max(target[0], start_x), end_x),
        start_x,
        end_x,
    }
    for left, bottom, right, top in blocked_bounds:
        if bottom - clearance < y < top + clearance:
            candidates.add(min(max(left - clearance, start_x), end_x))
            candidates.add(min(max(right + clearance, start_x), end_x))
    step = max(clearance, 1.0)
    sample_count = math.ceil((end_x - start_x) / step)
    candidates.update(
        min(start_x + index * step, end_x)
        for index in range(sample_count + 1)
    )

    def is_clear(x: float) -> bool:
        return not any(
            left - clearance + _EPSILON < x < right + clearance - _EPSILON
            and bottom - clearance + _EPSILON < y < top + clearance - _EPSILON
            for left, bottom, right, top in blocked_bounds
        )

    clear_candidates = [x for x in candidates if is_clear(x)]
    if not clear_candidates:
        raise LayoutError(
            f"{field_path}: no clear busbar point remains in the declared section"
        )
    selected_x = min(clear_candidates, key=lambda x: (abs(x - target[0]), x))
    return selected_x, y


def _find_collinear_wire_overlap(
    existing_wires: list[dict[str, Any]],
    candidate_wires: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    for candidate in candidate_wires:
        ax, ay = candidate["start"]
        bx, by = candidate["end"]
        for existing in existing_wires:
            cx, cy = existing["start"]
            dx, dy = existing["end"]
            horizontal = (
                math.isclose(ay, by, abs_tol=_EPSILON)
                and math.isclose(cy, dy, abs_tol=_EPSILON)
                and math.isclose(ay, cy, abs_tol=_EPSILON)
                and min(max(ax, bx), max(cx, dx))
                - max(min(ax, bx), min(cx, dx))
                > _EPSILON
            )
            vertical = (
                math.isclose(ax, bx, abs_tol=_EPSILON)
                and math.isclose(cx, dx, abs_tol=_EPSILON)
                and math.isclose(ax, cx, abs_tol=_EPSILON)
                and min(max(ay, by), max(cy, dy))
                - max(min(ay, by), min(cy, dy))
                > _EPSILON
            )
            if horizontal or vertical:
                return candidate, existing
    return None


def _merge_collinear_wires(wires: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    metadata_fields = (
        "kind",
        "busbar_id",
        "section_id",
        "target_busbar_id",
    )
    for wire in wires:
        x1, y1 = wire["start"]
        x2, y2 = wire["end"]
        metadata = tuple(wire.get(field) for field in metadata_fields)
        if math.isclose(y1, y2, abs_tol=_EPSILON):
            key = (
                wire["net_id"],
                wire["layer"],
                "h",
                round(y1, 6),
                wire.get("linetype", "BYLAYER"),
                metadata,
            )
        else:
            key = (
                wire["net_id"],
                wire["layer"],
                "v",
                round(x1, 6),
                wire.get("linetype", "BYLAYER"),
                metadata,
            )
        groups[key].append(wire)
    merged: list[dict[str, Any]] = []
    for key, group in groups.items():
        horizontal = key[2] == "h"
        intervals = sorted(
            [
                (
                min(wire["start"][0 if horizontal else 1], wire["end"][0 if horizontal else 1]),
                max(wire["start"][0 if horizontal else 1], wire["end"][0 if horizontal else 1]),
                wire.get("owner"),
                )
                for wire in group
            ],
            key=lambda item: (item[0], item[1], str(item[2])),
        )
        current_start: float | None = None
        current_end: float | None = None
        current_owners: set[str | None] = set()
        for start, end, owner in intervals:
            if current_start is None:
                current_start, current_end = start, end
                current_owners = {owner}
            elif start <= current_end + _EPSILON:
                current_end = max(current_end, end)
                current_owners.add(owner)
            else:
                merged.append(
                    _wire_from_interval(key, current_start, current_end, current_owners)
                )
                current_start, current_end = start, end
                current_owners = {owner}
        if current_start is not None and current_end is not None:
            merged.append(
                _wire_from_interval(key, current_start, current_end, current_owners)
            )
    return sorted(
        merged,
        key=lambda wire: (
            wire["net_id"],
            wire["start"][1],
            wire["start"][0],
            wire["end"][1],
            wire["end"][0],
        ),
    )


def _wire_from_interval(
    key: tuple[Any, ...],
    start: float,
    end: float,
    owners: set[str | None],
) -> dict[str, Any]:
    net_id, layer, orientation, coordinate, linetype, metadata = key
    if orientation == "h":
        segment_start, segment_end = [start, coordinate], [end, coordinate]
    else:
        segment_start, segment_end = [coordinate, start], [coordinate, end]
    result = {
        "net_id": net_id,
        "start": [round(value, 6) for value in segment_start],
        "end": [round(value, 6) for value in segment_end],
        "layer": layer,
        "linetype": linetype,
    }
    for field, value in zip(
        ("kind", "busbar_id", "section_id", "target_busbar_id"),
        metadata,
        strict=True,
    ):
        if value is not None:
            result[field] = value
    if len(owners) == 1 and None not in owners:
        result["owner"] = next(iter(owners))
    return result


def _wire_path_points(
    wires: list[dict[str, Any]],
    net_id: str,
    start: Point,
    end: Point,
) -> list[Point]:
    graph = _graph_components(
        [wire for wire in wires if wire["net_id"] == net_id],
        split_points=[start, end],
    )
    parents: dict[Point, Point | None] = {start: None}
    pending = [start]
    while pending and end not in parents:
        current = pending.pop(0)
        for neighbor in sorted(graph.get(current, set())):
            if neighbor not in parents:
                parents[neighbor] = current
                pending.append(neighbor)
    if end not in parents:
        return []
    path = []
    current: Point | None = end
    while current is not None:
        path.append(current)
        current = parents[current]
    return list(reversed(path))


def _bend_count(points: list[Point]) -> int:
    directions = []
    for start, end in zip(points, points[1:]):
        if _close_point(start, end):
            continue
        direction = "h" if math.isclose(start[1], end[1], abs_tol=_EPSILON) else "v"
        if not directions or directions[-1] != direction:
            directions.append(direction)
    return max(0, len(directions) - 1)


def _wire_crossing_count(wires: list[dict[str, Any]]) -> int:
    crossings: set[Point] = set()
    for index, first in enumerate(wires):
        ax, ay = first["start"]
        bx, by = first["end"]
        for second in wires[index + 1 :]:
            cx, cy = second["start"]
            dx, dy = second["end"]
            if math.isclose(ay, by, abs_tol=_EPSILON) and math.isclose(
                cx, dx, abs_tol=_EPSILON
            ):
                if (
                    min(ax, bx) + _EPSILON < cx < max(ax, bx) - _EPSILON
                    and min(cy, dy) + _EPSILON < ay < max(cy, dy) - _EPSILON
                ):
                    crossings.add((round(cx, 6), round(ay, 6)))
            elif math.isclose(ax, bx, abs_tol=_EPSILON) and math.isclose(
                cy, dy, abs_tol=_EPSILON
            ):
                if (
                    min(cx, dx) + _EPSILON < ax < max(cx, dx) - _EPSILON
                    and min(ay, by) + _EPSILON < cy < max(ay, by) - _EPSILON
                ):
                    crossings.add((round(ax, 6), round(cy, 6)))
    return len(crossings)


def _wire_crossing_validation(
    wires: list[dict[str, Any]],
    junctions: list[dict[str, Any]],
) -> dict[str, Any]:
    errors = []
    allowed_selector_crossings = 0
    junction_points = [
        tuple(junction["position"])
        for junction in junctions
        if junction.get("kind") in {"tap", "bus_connection"}
    ]
    for index, first in enumerate(wires):
        ax, ay = first["start"]
        bx, by = first["end"]
        for second in wires[index + 1 :]:
            cx, cy = second["start"]
            dx, dy = second["end"]
            crossing: Point | None = None
            if math.isclose(ay, by, abs_tol=_EPSILON) and math.isclose(
                cx, dx, abs_tol=_EPSILON
            ):
                if (
                    min(ax, bx) + _EPSILON < cx < max(ax, bx) - _EPSILON
                    and min(cy, dy) + _EPSILON < ay < max(cy, dy) - _EPSILON
                ):
                    crossing = (float(cx), float(ay))
            elif math.isclose(ax, bx, abs_tol=_EPSILON) and math.isclose(
                cy, dy, abs_tol=_EPSILON
            ):
                if (
                    min(cx, dx) + _EPSILON < ax < max(cx, dx) - _EPSILON
                    and min(ay, by) + _EPSILON < cy < max(ay, by) - _EPSILON
                ):
                    crossing = (float(ax), float(cy))
            if crossing is None:
                continue

            first_is_busbar = first.get("kind") == "busbar"
            second_is_busbar = second.get("kind") == "busbar"
            if first_is_busbar and second.get("kind") == "selector_branch":
                busbar_wire, branch_wire = first, second
            elif second_is_busbar and first.get("kind") == "selector_branch":
                busbar_wire, branch_wire = second, first
            else:
                busbar_wire = branch_wire = None

            if (
                busbar_wire is not None
                and branch_wire["target_busbar_id"] != busbar_wire["busbar_id"]
                and math.isclose(
                    branch_wire["start"][0],
                    branch_wire["end"][0],
                    abs_tol=_EPSILON,
                )
                and math.isclose(
                    busbar_wire["start"][1],
                    busbar_wire["end"][1],
                    abs_tol=_EPSILON,
                )
            ):
                if any(_close_point(crossing, point) for point in junction_points):
                    errors.append(
                        f"selector branch crossing at {crossing!r} has an unexpected junction dot"
                    )
                else:
                    allowed_selector_crossings += 1
                continue

            errors.append(
                f"unexpected wire crossing at {crossing!r} between "
                f"{first.get('owner', first['net_id'])!r} and "
                f"{second.get('owner', second['net_id'])!r}"
            )
    return {
        "errors": errors,
        "allowed_selector_busbar_crossings": allowed_selector_crossings,
        "passed": not errors,
    }


def _rectangle_union_area(boxes: list[list[float]]) -> float:
    if not boxes:
        return 0.0
    x_coordinates = sorted({coordinate for box in boxes for coordinate in (box[0], box[2])})
    area = 0.0
    for left, right in zip(x_coordinates, x_coordinates[1:]):
        if right <= left:
            continue
        intervals = sorted(
            (box[1], box[3])
            for box in boxes
            if box[0] < right and box[2] > left
        )
        covered = 0.0
        if intervals:
            current_start, current_end = intervals[0]
            for start, end in intervals[1:]:
                if start <= current_end:
                    current_end = max(current_end, end)
                else:
                    covered += current_end - current_start
                    current_start, current_end = start, end
            covered += current_end - current_start
        area += (right - left) * covered
    return area


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (
        position - lower
    )


def _quality_metrics(
    layout_data: dict[str, Any],
    usable_area_mm: tuple[float, float] = _DEFAULT_USABLE_AREA_MM,
) -> dict[str, Any]:
    wires = layout_data.get("wires", [])
    bounds = [
        item["bounds"]
        for item in layout_data.get("device_bounds", [])
        + layout_data.get("text_bounds", [])
        + [
            {"bounds": label["bounds"]}
            for label in layout_data.get("labels", [])
            if "bounds" in label
        ]
    ]
    coordinates = [
        coordinate
        for wire in wires
        for point in (wire["start"], wire["end"])
        for coordinate in point
    ]
    coordinates.extend(
        coordinate for box in bounds for coordinate in box
    )
    if coordinates:
        content_bounds = [
            min(coordinates[0::2]),
            min(coordinates[1::2]),
            max(coordinates[0::2]),
            max(coordinates[1::2]),
        ]
        content_area = max(0.0, content_bounds[2] - content_bounds[0]) * max(
            0.0, content_bounds[3] - content_bounds[1]
        )
    else:
        content_bounds = [0.0, 0.0, 0.0, 0.0]
        content_area = 0.0
    content_width = max(0.0, content_bounds[2] - content_bounds[0])
    content_height = max(0.0, content_bounds[3] - content_bounds[1])
    maximum_text_height = max(
        (
            float(item.get("height_mm", 0.0))
            for item in layout_data.get("text_bounds", [])
        ),
        default=float(layout_data.get("text_height_model_mm", 0.0)),
    )
    drawing_margin_mm = max(
        20.0,
        maximum_text_height * 2.0,
        content_width * 0.01,
        content_height * 0.01,
    )
    drawing_bounds = [
        content_bounds[0] - drawing_margin_mm,
        content_bounds[1] - drawing_margin_mm,
        content_bounds[2] + drawing_margin_mm,
        content_bounds[3] + drawing_margin_mm,
    ]
    footprint_owners = {
        placement["id"]
        for placement in layout_data.get("device_placements", [])
    } | {
        transformer["id"]
        for transformer in layout_data.get("transformers", [])
    }
    footprint_components: dict[str, list[list[float]]] = defaultdict(list)
    for item in (
        layout_data.get("device_bounds", []) + layout_data.get("text_bounds", [])
    ):
        if item["owner"] in footprint_owners:
            footprint_components[item["owner"]].append(item["bounds"])
    for wire in wires:
        owner = wire.get("owner")
        if owner in footprint_owners:
            footprint_components[owner].append(
                [
                    min(wire["start"][0], wire["end"][0]),
                    min(wire["start"][1], wire["end"][1]),
                    max(wire["start"][0], wire["end"][0]),
                    max(wire["start"][1], wire["end"][1]),
                ]
            )
    footprint_bounds = [
        [
            min(component[0] for component in components),
            min(component[1] for component in components),
            max(component[2] for component in components),
            max(component[3] for component in components),
        ]
        for components in footprint_components.values()
        if components
    ]
    footprint_area = _rectangle_union_area(footprint_bounds)
    symbol_text_empty_space_ratio = (
        1.0 - _rectangle_union_area(bounds) / content_area if content_area else 1.0
    )
    drawing_width = (
        max(0.0, drawing_bounds[2] - drawing_bounds[0]) if coordinates else 0.0
    )
    drawing_height = (
        max(0.0, drawing_bounds[3] - drawing_bounds[1]) if coordinates else 0.0
    )
    usable_width, usable_height = usable_area_mm
    scale_denominator = float(layout_data.get("scale_denominator", 1.0))
    if scale_denominator <= 0.0:
        scale_denominator = 1.0
    scale_factor = 1.0 / scale_denominator
    fit_scale_factor = min(
        usable_width / drawing_width if drawing_width else 1.0,
        usable_height / drawing_height if drawing_height else 1.0,
    )
    drawing_size_on_paper = (
        drawing_width * scale_factor,
        drawing_height * scale_factor,
    )
    sheet_fits = (
        drawing_size_on_paper[0] <= usable_width + _EPSILON
        and drawing_size_on_paper[1] <= usable_height + _EPSILON
    )
    text_heights = [
        float(item["height_mm"])
        for item in layout_data.get("text_bounds", [])
        if float(item.get("height_mm", 0.0)) > 0.0
    ]
    smallest_text_height = min(text_heights, default=0.0)
    smallest_text_paper_height = smallest_text_height * scale_factor
    text_height_paper = float(
        layout_data.get(
            "text_height_paper_mm",
            smallest_text_paper_height,
        )
    )
    breaker_heights = layout_data.get("positions", {}).get(
        "breaker_height_by_level_mm", {}
    )
    breaker_paper_heights = {
        level_id: float(height) * scale_factor
        for level_id, height in breaker_heights.items()
    }
    minimum_breaker_paper_height = min(
        breaker_paper_heights.values(),
        default=0.0,
    )
    label_records = layout_data.get("labels", [])
    longest_label = max(
        label_records,
        key=lambda item: len(str(item.get("text", ""))),
        default={},
    )
    longest_label_lines_for_text = longest_label.get(
        "lines",
        _wrap_label_lines(
            str(longest_label.get("text", "")),
            int(layout_data.get("label_max_chars", _DEFAULT_LABEL_MAX_CHARS)),
        ),
    )
    longest_label_after_wrapping = "\n".join(
        str(line) for line in longest_label_lines_for_text
    )
    longest_label_lines = max(
        (
            len(str(line))
            for item in label_records
            for line in item.get(
                "lines",
                _wrap_label_lines(
                    str(item.get("text", "")),
                    int(layout_data.get("label_max_chars", _DEFAULT_LABEL_MAX_CHARS)),
                ),
            )
        ),
        default=0,
    )
    transformer_connections = {
        (
            connection["entity_id"],
            connection["connection"],
        ): connection
        for connection in layout_data.get("connections", [])
        if connection.get("entity_kind") == "transformer"
    }
    bends = {}
    horizontal_offsets = []
    for transformer in layout_data.get("transformers", []):
        transformer_x = float(transformer["position"][0])
        for side in ("hv", "lv"):
            connection = transformer_connections.get((transformer["id"], side))
            if connection is None:
                bends[f"{transformer['id']}:{side}"] = 0
                continue
            start = tuple(float(value) for value in connection["bus_point"])
            end = tuple(float(value) for value in connection["device_point"])
            path = _wire_path_points(
                wires,
                f"transformer:{transformer['id']}:{side}",
                start,
                end,
            )
            bends[f"{transformer['id']}:{side}"] = _bend_count(path)
            horizontal_offsets.append(abs(transformer_x - start[0]))
    per_bay_wire_length: dict[str, float] = {}
    per_bay_wire_length_h: dict[str, float] = {}
    per_bay_horizontal_span_mm: dict[str, float] = {}
    per_bay_selector_branch_allowance_h: dict[str, float] = {}
    per_bay_wire_length_cap_h: dict[str, float] = {}
    per_bay_wire_length_cap_ratio: dict[str, float] = {}
    declared_x_by_bay: dict[str, list[float]] = defaultdict(list)
    bay_placements = {
        placement["id"]: placement
        for placement in layout_data.get("device_placements", [])
        if placement.get("kind") == "bay"
    }
    for connection in layout_data.get("connections", []):
        bay_id = connection.get("entity_id")
        if bay_id in bay_placements:
            declared_x_by_bay[bay_id].append(float(connection["bus_point"][0]))
    selector_fork_y_by_bay = {
        junction["owner"]: float(junction["position"][1])
        for junction in layout_data.get("junctions", [])
        if junction.get("role") == "selector_fork"
    }
    selector_branch_allowance_mm_by_bay: dict[str, float] = defaultdict(float)
    for connection in layout_data.get("connections", []):
        bay_id = connection.get("entity_id")
        if bay_id in selector_fork_y_by_bay:
            selector_branch_allowance_mm_by_bay[bay_id] += abs(
                float(connection["bus_point"][1])
                - selector_fork_y_by_bay[bay_id]
            )
    missing_declared_points = []
    for placement in layout_data.get("device_placements", []):
        if placement.get("kind") != "bay":
            continue
        length_mm = sum(
                math.hypot(
                    wire["end"][0] - wire["start"][0],
                    wire["end"][1] - wire["start"][1],
                )
                for wire in wires
                if wire.get("owner") == placement["id"]
            )
        per_bay_wire_length[placement["id"]] = round(length_mm, 6)
        breaker_height = float(
            breaker_heights.get(placement.get("voltage_level_id"), 0.0)
        )
        per_bay_wire_length_h[placement["id"]] = round(
            length_mm / breaker_height if breaker_height > 0 else 0.0,
            6,
        )
        declared_x = declared_x_by_bay.get(placement["id"], [])
        if not declared_x:
            missing_declared_points.append(placement["id"])
        horizontal_span_mm = max(declared_x) - min(declared_x) if declared_x else 0.0
        horizontal_span_h = (
            horizontal_span_mm / breaker_height if breaker_height > 0.0 else 0.0
        )
        cap_h = (
            _BAY_WIRE_LENGTH_LIMIT_BREAKER_HEIGHTS
            + _MISALIGNED_WIRE_LENGTH_ALLOWANCE_PER_SPAN * horizontal_span_h
        )
        selector_branch_allowance_h = (
            selector_branch_allowance_mm_by_bay[placement["id"]] / breaker_height
            if breaker_height > 0.0
            else 0.0
        )
        cap_h += selector_branch_allowance_h
        cap_ratio = (
            per_bay_wire_length_h[placement["id"]] / cap_h
            if cap_h > 0.0
            else 0.0
        )
        per_bay_horizontal_span_mm[placement["id"]] = round(
            horizontal_span_mm, 6
        )
        per_bay_selector_branch_allowance_h[placement["id"]] = round(
            selector_branch_allowance_h, 6
        )
        per_bay_wire_length_cap_h[placement["id"]] = round(cap_h, 6)
        per_bay_wire_length_cap_ratio[placement["id"]] = round(cap_ratio, 9)
    wire_class_values: dict[str, list[float]] = defaultdict(list)
    for placement in layout_data.get("device_placements", []):
        bay_id = placement.get("id")
        if bay_id in per_bay_wire_length_h:
            wire_class_values[
                placement.get("wire_length_class", "ordinary")
            ].append(per_bay_wire_length_h[bay_id])
    all_wire_lengths_h = list(per_bay_wire_length_h.values())
    longest_wire_bay = max(
        per_bay_wire_length_h,
        key=per_bay_wire_length_h.get,
        default=None,
    )
    return {
        "drawing_bounds_mm": (
            [round(value, 6) for value in drawing_bounds] if coordinates else None
        ),
        "drawing_content_bounds_mm": (
            [round(value, 6) for value in content_bounds] if coordinates else None
        ),
        "drawing_margin_mm": round(drawing_margin_mm, 6),
        "drawing_width_mm": round(drawing_width, 6),
        "drawing_height_mm": round(drawing_height, 6),
        "drawing_size_on_paper_mm": [
            round(drawing_size_on_paper[0], 6),
            round(drawing_size_on_paper[1], 6),
        ],
        "usable_area_mm": [round(usable_width, 6), round(usable_height, 6)],
        "fit_scale_factor": round(fit_scale_factor, 9),
        "selected_scale": layout_data.get(
            "scale", _format_scale(scale_denominator)
        ),
        "scale_denominator": scale_denominator,
        "scale_factor": round(scale_factor, 9),
        "sheet_fits": sheet_fits,
        "section_column_width_breakdown_mm": layout_data.get(
            "positions", {}
        ).get("column_width_breakdown_mm", {}),
        "tagged_device_count": sum(
            bool(device.get("tag"))
            for placement in layout_data.get("device_placements", [])
            for device in placement.get("devices", [])
        )
        + sum(
            bool(transformer.get("tag"))
            for transformer in layout_data.get("transformers", [])
        ),
        "sheet_area_fill_ratio": round(
            drawing_size_on_paper[0]
            * drawing_size_on_paper[1]
            / (usable_width * usable_height),
            9,
        ),
        "text_height_paper_mm": round(text_height_paper, 6),
        "smallest_text_height_mm": round(smallest_text_height, 6),
        "smallest_text_paper_height_mm": round(smallest_text_paper_height, 6),
        "breaker_height_on_paper_mm_by_level": {
            level_id: round(height, 6)
            for level_id, height in breaker_paper_heights.items()
        },
        "minimum_breaker_symbol_height_on_paper_mm": round(
            minimum_breaker_paper_height, 6
        ),
        "breaker_symbol_paper_warning": (
            minimum_breaker_paper_height < _MIN_BREAKER_PAPER_HEIGHT_MM
        ),
        "longest_label_before_wrapping": str(longest_label.get("text", "")),
        "longest_label_before_wrapping_characters": len(
            str(longest_label.get("text", ""))
        ),
        "longest_label_after_wrapping": longest_label_after_wrapping,
        "longest_label_after_wrapping_characters": max(
            (len(str(line)) for line in longest_label_lines_for_text),
            default=0,
        ),
        "longest_wrapped_line_characters": longest_label_lines,
        "total_wire_length_mm": round(
            sum(
                math.hypot(
                    wire["end"][0] - wire["start"][0],
                    wire["end"][1] - wire["start"][1],
                )
                for wire in wires
            ),
            6,
        ),
        "transformer_connection_bends": bends,
        "max_transformer_bay_horizontal_offset_mm": round(
            max(horizontal_offsets, default=0.0), 6
        ),
        "empty_space_ratio": round(
            1.0 - footprint_area / content_area if content_area else 1.0,
            9,
        ),
        "symbol_text_empty_space_ratio": round(
            symbol_text_empty_space_ratio, 9
        ),
        "per_bay_wire_length_mm": per_bay_wire_length,
        "per_bay_wire_length_H": per_bay_wire_length_h,
        "per_bay_declared_connection_horizontal_span_mm": (
            per_bay_horizontal_span_mm
        ),
        "per_bay_selector_branch_allowance_H": (
            per_bay_selector_branch_allowance_h
        ),
        "per_bay_wire_length_cap_H": per_bay_wire_length_cap_h,
        "per_bay_wire_length_cap_ratio": per_bay_wire_length_cap_ratio,
        "wire_cap_formula": {
            "base_H": _BAY_WIRE_LENGTH_LIMIT_BREAKER_HEIGHTS,
            "horizontal_span_multiplier": (
                _MISALIGNED_WIRE_LENGTH_ALLOWANCE_PER_SPAN
            ),
            "selector_branch_allowance_basis": (
                "sum of target bus-point to selector-fork vertical distances"
            ),
            "missing_declared_connection_points": sorted(
                missing_declared_points
            ),
        },
        "wire_length_cap_ratio_distribution": {
            "median": round(_percentile(list(per_bay_wire_length_cap_ratio.values()), 0.5), 9),
            "p90": round(_percentile(list(per_bay_wire_length_cap_ratio.values()), 0.9), 9),
            "max": round(max(per_bay_wire_length_cap_ratio.values(), default=0.0), 9),
            "max_bay": max(
                per_bay_wire_length_cap_ratio,
                key=per_bay_wire_length_cap_ratio.get,
                default=None,
            ),
        },
        "wire_length_distribution_H": {
            "median": round(_percentile(all_wire_lengths_h, 0.5), 6),
            "p90": round(_percentile(all_wire_lengths_h, 0.9), 6),
            "max": round(
                per_bay_wire_length_h.get(longest_wire_bay, 0.0), 6
            ),
            "max_bay": longest_wire_bay,
            "over_50H": sorted(
                (
                    {
                        "bay_id": bay_id,
                        "length_H": length,
                        "horizontal_connection_span_mm": (
                            per_bay_horizontal_span_mm[bay_id]
                        ),
                        "cap_H": per_bay_wire_length_cap_h[bay_id],
                    }
                    for bay_id, length in per_bay_wire_length_h.items()
                    if length > 50.0
                ),
                key=lambda item: (-item["length_H"], item["bay_id"]),
            ),
            "by_class": {
                wire_class: {
                    "median": round(_percentile(values, 0.5), 6),
                    "p90": round(_percentile(values, 0.9), 6),
                    "max": round(max(values, default=0.0), 6),
                }
                for wire_class, values in sorted(wire_class_values.items())
            },
        },
        "wire_crossings": _wire_crossing_count(wires),
    }


def _label_near_owner_check(layout_data: dict[str, Any]) -> dict[str, Any]:
    errors = []
    distances = []
    label_metrics = []
    maximum_allowed = 0.0
    for label in layout_data.get("labels", []):
        owner = str(label.get("owner", ""))
        label_bounds = label.get("bounds")
        owner_bounds = _owner_bounds(layout_data, owner)
        if not isinstance(label_bounds, list) or len(label_bounds) != 4:
            errors.append(f"{owner}: label has no valid bounds")
            continue
        if owner_bounds is None:
            errors.append(f"{owner}: label owner has no bounds")
            continue
        owner_pitch = float(label.get("owner_pitch_mm", 0.0))
        limit = owner_pitch * _LABEL_OWNER_MAX_DISTANCE_PITCHES
        maximum_allowed = max(maximum_allowed, limit)
        distance = _box_distance(label_bounds, owner_bounds)
        distances.append((distance, owner, str(label.get("text", "")), limit))
        label_metrics.append(
            {
                "owner": owner,
                "text": str(label.get("text", "")),
                "distance_mm": round(distance, 6),
                "maximum_distance_mm": round(limit, 6),
            }
        )
        if owner_pitch <= 0.0:
            errors.append(f"{owner}: label owner pitch must be positive")
        elif distance > limit + _EPSILON:
            errors.append(
                f"{owner}: label is {distance:.3f} mm from owner bounds; "
                f"maximum is {limit:.3f} mm "
                f"({_LABEL_OWNER_MAX_DISTANCE_PITCHES:g}x owner-level bay pitch)"
            )
    worst = max(distances, default=(0.0, None, None, 0.0))
    return {
        "errors": errors,
        "max_observed_distance_mm": round(worst[0], 6),
        "max_allowed_distance_mm": round(maximum_allowed, 6),
        "labels": label_metrics,
        "worst_label": {
            "owner": worst[1],
            "text": worst[2],
            "allowed_distance_mm": round(worst[3], 6),
        },
        "passed": not errors,
    }


def _text_orientation_errors(layout_data: dict[str, Any]) -> list[str]:
    errors = []
    for text in layout_data.get("text_bounds", []):
        rotation = float(text.get("rotation_degrees", 0.0))
        owner = text.get("owner", "unknown")
        content = text.get("text", "")
        if text.get("mirrored"):
            errors.append(f"{owner}: text {content!r} is mirrored")
        if text.get("upside_down"):
            errors.append(f"{owner}: text {content!r} is upside down")
        if rotation < -90.0 - _EPSILON or rotation > 90.0 + _EPSILON:
            errors.append(
                f"{owner}: text {content!r} has non-upright rotation "
                f"{rotation:.3f} degrees"
            )
    return errors


def _drawing_bounds_errors(
    layout_data: dict[str, Any], quality_metrics: dict[str, Any]
) -> tuple[list[str], float]:
    drawing_bounds = quality_metrics.get("drawing_bounds_mm")
    content_bounds = quality_metrics.get("drawing_content_bounds_mm")
    if not drawing_bounds or not content_bounds:
        return ["drawing bounds could not be calculated"], 0.0
    errors = []
    for label in layout_data.get("labels", []):
        bounds = label.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            errors.append(
                f"{label.get('owner', 'unknown')}: label is missing bounds"
            )
        elif any(
            bounds[index] < drawing_bounds[index] - _EPSILON
            or bounds[index + 2] > drawing_bounds[index + 2] + _EPSILON
            for index in (0, 1)
        ):
            errors.append(
                f"{label.get('owner', 'unknown')}: label extents exceed drawing bounds"
            )
    for text in layout_data.get("text_bounds", []):
        bounds = text.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            errors.append(
                f"{text.get('owner', 'unknown')}: text is missing bounds"
            )
        elif any(
            bounds[index] < drawing_bounds[index] - _EPSILON
            or bounds[index + 2] > drawing_bounds[index + 2] + _EPSILON
            for index in (0, 1)
        ):
            errors.append(
                f"{text.get('owner', 'unknown')}: text extents exceed drawing bounds"
            )
    margin = min(
        content_bounds[0] - drawing_bounds[0],
        content_bounds[1] - drawing_bounds[1],
        drawing_bounds[2] - content_bounds[2],
        drawing_bounds[3] - content_bounds[3],
    )
    required_margin = float(quality_metrics.get("drawing_margin_mm", 0.0))
    if margin < required_margin - 1e-6 - _EPSILON:
        errors.append(
            f"drawing margin is {margin:.3f} mm; "
            f"required margin is {required_margin:.3f} mm"
        )
    return errors, round(margin, 6)


def _build_layout_at_scale(
    model: dict[str, Any],
    station_model_path: str | Path,
    *,
    usable_area_mm: tuple[float, float] = _DEFAULT_USABLE_AREA_MM,
    scale_denominator: float,
    text_height_paper_mm: float,
    label_max_chars: int,
    device_captions: bool,
    scale_explicit: bool,
    compact_spacing: bool,
) -> tuple[dict[str, Any], ezdxf.EzDxf, dict[str, Any]]:
    """Resolve templates and build geometry, wires, connectivity and checks."""
    if (
        len(usable_area_mm) != 2
        or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0.0
            for value in usable_area_mm
        )
    ):
        raise LayoutError(
            "usable_area_mm: expected positive finite width and height in mm"
        )
    if (
        isinstance(text_height_paper_mm, bool)
        or not isinstance(text_height_paper_mm, (int, float))
        or not math.isfinite(text_height_paper_mm)
        or text_height_paper_mm < _MIN_TEXT_PAPER_HEIGHT_MM
    ):
        raise LayoutError(
            "text_height_paper_mm: expected at least "
            f"{_MIN_TEXT_PAPER_HEIGHT_MM:g} mm"
        )
    if (
        isinstance(label_max_chars, bool)
        or not isinstance(label_max_chars, int)
        or label_max_chars < 1
    ):
        raise LayoutError("label_max_chars: expected a positive integer")
    text_height_model_mm = text_height_paper_mm * scale_denominator
    resolved = resolve_station_templates(model, station_model_path)
    profile = load_project_profile(project_profile_path(model, station_model_path))
    libraries = {
        "legend": load_symbol_library("legend"),
        "draft-switchgear": load_symbol_library("draft-switchgear"),
    }
    levels = sorted(
        enumerate(model["voltage_levels"]),
        key=lambda item: (-float(item[1]["kv"]), item[0]),
    )
    level_order_index = {
        level["id"]: index for index, (_, level) in enumerate(levels)
    }
    _bay_level_id = {
        bay["id"]: level["id"]
        for _, level in levels
        for bay in level["bays"]
    }
    direction_by_level = {
        level["id"]: ("up" if index == 0 else "down")
        for index, (_, level) in enumerate(levels)
    }
    section_link_errors = [
        message
        for original_index, level in enumerate(model["voltage_levels"])
        for message in _section_gap_errors(level, original_index)
    ]
    if section_link_errors:
        raise LayoutError("\n".join(section_link_errors))

    templates: dict[str, dict[str, Any]] = {}
    bay_geometry: dict[str, tuple[TemplateGeometry, str, float]] = {}
    link_geometry: dict[str, tuple[TemplateGeometry, str, float]] = {}
    resolved_index = 0
    set_cache: dict[str, dict[str, Any]] = {}
    breaker_height_by_level: dict[str, float] = {}
    for _, level in levels:
        set_name = level.get("template_set") or model.get("template_set")
        if not isinstance(set_name, str) or not set_name.strip():
            raise LayoutError(
                f"$.voltage_levels[{level['id']}].template_set: "
                "a station or level template set is required"
            )
        if set_name not in set_cache:
            set_cache[set_name] = load_template_set(set_name)
        breaker_height_by_level[level["id"]] = _breaker_height_mm(
            set_cache[set_name],
            libraries,
            f"$.voltage_levels[{level['id']}]",
        )
        for bay in level["bays"]:
            set_name, template = _template_for(model, level, bay, set_cache)
            geometry = _set_geometry_text_style(
                _prepare_station_geometry(
                    build_template_geometry(
                        set_name,
                        template,
                        libraries,
                        profile=profile,
                        preview_annotations=False,
                        connection_count=len(bay["bus_connections"]),
                    ),
                    device_captions=device_captions,
                ),
                text_height_model_mm,
                label_max_chars,
            )
            bay_geometry[bay["id"]] = (geometry, set_name, 0.0)
            templates[bay["id"]] = template
            resolved_index += 1
        for link in level.get("section_links", []):
            set_name, template = _template_for(model, level, link, set_cache)
            geometry = _set_geometry_text_style(
                _prepare_station_geometry(
                    build_template_geometry(
                        set_name,
                        template,
                        libraries,
                        profile=profile,
                        preview_annotations=False,
                    ),
                    device_captions=device_captions,
                ),
                text_height_model_mm,
                label_max_chars,
            )
            link_geometry[link["id"]] = (geometry, set_name, 90.0)
            templates[link["id"]] = template
            resolved_index += 1
    if resolved_index != len(resolved):
        raise LayoutError(
            "Internal template resolution mismatch: resolved templates do not "
            "match model bay and section-link counts"
        )
    transformer_dimensions_by_id: dict[str, tuple[float, float]] = {}
    for transformer in model.get("transformers", []):
        hv_level_id = transformer["hv"]["voltage_level_id"]
        hv_level = next(level for _, level in levels if level["id"] == hv_level_id)
        set_name = hv_level.get("template_set") or model.get("template_set")
        if not isinstance(set_name, str) or not set_name.strip():
            raise LayoutError(
                f"$.transformers[{transformer['id']}].hv.voltage_level_id: "
                "template set is required to resolve transformer geometry"
            )
        transformer_template_id = set_cache[set_name].get(
            "transformer_template_id"
        )
        if not transformer_template_id:
            raise LayoutError(
                f"$.transformers[{transformer['id']}]: no separate transformer "
                f"template is selected by {set_name!r}"
            )
        transformer_template = load_transformer_template(transformer_template_id)
        symbol_bounds = _symbol_bounds(libraries, transformer_template["symbol"])
        transformer_dimensions_by_id[transformer["id"]] = (
            symbol_bounds[2] - symbol_bounds[0],
            symbol_bounds[3] - symbol_bounds[1],
        )
    clearance_by_level: dict[str, float] = {}
    busbar_spacing_by_level: dict[str, float] = {}
    busbar_spacing_records: dict[str, dict[str, float]] = {}
    bay_height_spacing_records: dict[str, dict[str, float]] = {}
    for _, level in levels:
        level_geometries = [
            bay_geometry[bay["id"]][0] for bay in level["bays"]
        ] + [
            link_geometry[link["id"]][0]
            for link in level.get("section_links", [])
        ]
        breaker_height = breaker_height_by_level[level["id"]]
        clearance = max(
            breaker_height * _SPACING_CLEARANCE_RATIO,
            _maximum_text_height(level_geometries) * 0.5,
        )
        clearance_by_level[level["id"]] = clearance
        selector_clearance = 0.0
        set_name = level.get("template_set") or model.get("template_set")
        assert isinstance(set_name, str)
        for symbol in _template_symbols(set_cache[set_name]):
            if "disconnector" not in symbol.lower().replace("_", "-"):
                continue
            symbol_bounds = _symbol_bounds(libraries, symbol)
            selector_clearance = max(
                selector_clearance,
                symbol_bounds[3] - symbol_bounds[1] + clearance,
            )
        section_link_clearance = 0.0
        for link in level.get("section_links", []):
            geometry = link_geometry[link["id"]][0]
            local_bounds = _equipment_bounds(geometry)
            rotated_y = [
                _rotate((x, y), 90.0)[1]
                for x in (local_bounds[0], local_bounds[2])
                for y in (local_bounds[1], local_bounds[3])
            ]
            section_link_clearance = max(
                section_link_clearance,
                max(rotated_y) - min(rotated_y) + clearance,
            )
        coupler_connection_span = max(
            (
                max(point[1] for point in bay_geometry[bay["id"]][0].connection_ports)
                - min(point[1] for point in bay_geometry[bay["id"]][0].connection_ports)
                for bay in level["bays"]
                if bay["type"] == "bus_coupler"
                and bay_geometry[bay["id"]][0].connection_ports
            ),
            default=0.0,
        )
        target_spacing = breaker_height * _SPACING_TARGETS["busbar_gap"]
        actual_spacing = max(
            target_spacing,
            selector_clearance,
            section_link_clearance,
            coupler_connection_span,
        )
        busbar_spacing_by_level[level["id"]] = actual_spacing
        busbar_spacing_records[level["id"]] = {
            "target_mm": target_spacing,
            "fit_required_mm": max(
                selector_clearance,
                section_link_clearance,
                coupler_connection_span,
            ),
            "actual_mm": actual_spacing,
            "target_ratio": _SPACING_TARGETS["busbar_gap"],
            "ratio": actual_spacing / breaker_height,
            "growth_mm": max(0.0, actual_spacing - target_spacing),
        }
        for bay in level["bays"]:
            if bay["type"] not in {
                "line",
                "outgoing",
                "transformer_hv",
                "transformer_lv",
            }:
                continue
            geometry, template_set_name, _ = bay_geometry[bay["id"]]
            geometry = _extend_template_remote(
                geometry,
                breaker_height * _SPACING_TARGETS["bay_height"],
                field_path=(
                    f"$.voltage_levels[{level['id']}].{bay['id']}"
                ),
            )
            bay_geometry[bay["id"]] = (
                geometry,
                template_set_name,
                0.0,
            )
        for bay in level["bays"]:
            template = templates[bay["id"]]
            if template.get("connection_mode") != "selector_bank":
                continue
            busbar_indices = [
                next(
                    index
                    for index, busbar in enumerate(level["busbars"])
                    if busbar["id"] == connection["busbar_id"]
                )
                for connection in bay["bus_connections"]
            ]
            mean_busbar_index = sum(busbar_indices) / len(busbar_indices)
            spacing = busbar_spacing_by_level[level["id"]]
            breaker_height = breaker_height_by_level[level["id"]]
            branch_spacing = _selector_branch_spacing(
                libraries,
                template["selector"],
                breaker_height,
                clearance_by_level[level["id"]],
            )
            connection_offsets = _selector_branch_offsets(
                len(bay["bus_connections"]),
                breaker_height,
                branch_spacing,
            )
            direction = (
                "down"
                if bay["type"] == "transformer_hv"
                else "up"
                if bay["type"] == "transformer_lv"
                else direction_by_level[level["id"]]
            )
            angle = 180.0 if direction == "up" else 0.0
            local_points = tuple(
                _inverse(
                    (
                        connection_offsets[index],
                        (mean_busbar_index - busbar_index) * spacing,
                    ),
                    angle,
                )
                for index, busbar_index in enumerate(busbar_indices)
            )
            selector_join_y = (
                min(point[1] for point in local_points) - breaker_height
                if len(local_points) > 1
                else (
                    mean_busbar_index - (len(level["busbars"]) - 1)
                )
                * spacing
                - clearance_by_level[level["id"]]
            )
            set_name = bay_geometry[bay["id"]][1]
            geometry = build_template_geometry(
                set_name,
                template,
                libraries,
                profile=profile,
                preview_annotations=False,
                connection_points=local_points,
                selector_join_y=selector_join_y,
            )
            if len(local_points) > 1:
                _remove_selector_horizontal_runs(
                    geometry,
                    libraries,
                    template["selector"],
                )
                _ensure_selector_fork_dots(geometry, local_points)
            geometry = _set_geometry_text_style(
                _prepare_station_geometry(
                    geometry,
                    device_captions=device_captions,
                ),
                text_height_model_mm,
                label_max_chars,
            )
            geometry = _extend_template_remote(
                geometry,
                breaker_height_by_level[level["id"]]
                * _SPACING_TARGETS["bay_height"],
                field_path=(
                    f"$.voltage_levels[{level['id']}].{bay['id']}"
                ),
            )
            bay_geometry[bay["id"]] = (geometry, set_name, 0.0)

    for _, level in levels:
        breaker_height = breaker_height_by_level[level["id"]]
        bay_heights = [
            max(
                abs(geometry.remote_port[1] - connection_port[1])
                for connection_port in geometry.connection_ports
            )
            for bay in level["bays"]
            if bay["type"]
            in {"line", "outgoing", "transformer_hv", "transformer_lv"}
            for geometry in (bay_geometry[bay["id"]][0],)
            if geometry.connection_ports
        ]
        target_height = breaker_height * _SPACING_TARGETS["bay_height"]
        actual_height = max(bay_heights, default=target_height)
        bay_height_spacing_records[level["id"]] = {
            "target_mm": target_height,
            "fit_required_mm": actual_height,
            "actual_mm": actual_height,
            "target_ratio": _SPACING_TARGETS["bay_height"],
            "ratio": actual_height / breaker_height,
            "growth_mm": max(0.0, actual_height - target_height),
        }

    doc = ezdxf.new("R2018")
    _add_layers(doc)
    space = doc.modelspace()
    wires: list[dict[str, Any]] = []
    labels: list[dict[str, Any]] = []
    placements: list[dict[str, Any]] = []
    placement_transform_by_id: dict[str, tuple[Point, float]] = {}
    busbar_data: list[dict[str, Any]] = []
    connections: list[dict[str, Any]] = []
    junctions: list[dict[str, Any]] = []
    device_bounds: list[dict[str, Any]] = []
    text_bounds: list[dict[str, Any]] = []
    device_connection_points: list[list[float]] = []
    external_endpoints: list[list[float]] = []
    marker_points: list[list[float]] = []
    seen_bus_junctions: set[Point] = set()
    layout_labels: list[tuple[Any, dict[str, Any], dict[str, Any]]] = []
    points_by_section: dict[tuple[str, str, str], Point] = {}
    section_index_by_endpoint: dict[tuple[str, str, str], int] = {}
    bay_slot_pitches: dict[tuple[str, int], float] = {}
    bay_slot_widths: dict[tuple[str, int], float] = {}
    bay_slot_sources: dict[tuple[str, int], dict[str, str]] = {}
    transformer_track_required_by_anchor: dict[tuple[str, int], bool] = {}
    transformer_track_extra_by_anchor: dict[tuple[str, int], float] = {}
    bay_slot_offsets: dict[str, float] = {}
    bay_pitch_records: dict[tuple[str, int], dict[str, Any]] = {}
    bay_groups_by_anchor: dict[tuple[str, int], list[dict[str, Any]]] = {}
    bay_geometry_bounds = {
        bay["id"]: _equipment_bounds(bay_geometry[bay["id"]][0])
        for _, level in levels
        for bay in level["bays"]
    }
    coupler_offsets: dict[tuple[str, int], float] = {}
    coupler_half_spans: dict[str, float] = {}
    couplers_by_section: dict[tuple[str, str, str], list[tuple[str, int]]] = defaultdict(list)
    bay_label_widths = {
        bay["id"]: _wrapped_label_width(
            bay.get("name") or bay["id"],
            text_height_model_mm,
            label_max_chars,
        )
        for _, level in levels
        for bay in level["bays"]
    }
    bay_width_components = {}
    for _, level in levels:
        for bay in level["bays"]:
            geometry = bay_geometry[bay["id"]][0]
            bay_space = geometry.document.modelspace()
            bay_width_components[bay["id"]] = {
                "symbols": _horizontal_envelope(
                    list(bay_space.query("INSERT"))
                ),
                "selector_branches": (
                    _horizontal_envelope(
                        list(bay_space.query("LINE[layer=='SLD_WIRES']"))
                    )
                    if templates[bay["id"]].get("connection_mode")
                    == "selector_bank"
                    else 0.0
                ),
                "device_role_labels": _horizontal_envelope(
                    [
                        text
                        for text in _text_entities(bay_space)
                        if text.dxf.layer == "SLD_DEVICE_LABEL"
                    ]
                ),
                "bay_labels": bay_label_widths[bay["id"]],
            }
    bay_anchor: dict[str, tuple[str, int]] = {}
    for _, level in levels:
        section_index_by_id = {
            (busbar["id"], section["id"]): index
            for busbar in level["busbars"]
            for index, section in enumerate(busbar["sections"])
        }
        bays_by_anchor: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for bay in level["bays"]:
            if bay["type"] == "bus_coupler" or not bay["bus_connections"]:
                continue
            first_connection = bay["bus_connections"][0]
            anchor_index = section_index_by_id[
                (first_connection["busbar_id"], first_connection["section_id"])
            ]
            bays_by_anchor[anchor_index].append(bay)
            bay_anchor[bay["id"]] = (level["id"], anchor_index)
        for anchor_index, grouped_bays in bays_by_anchor.items():
            bay_groups_by_anchor[(level["id"], anchor_index)] = grouped_bays
        for bay in level["bays"]:
            if bay["type"] != "bus_coupler":
                continue
            bounds = _equipment_bounds(bay_geometry[bay["id"]][0])
            coupler_half_spans[bay["id"]] = max(
                bounds[2] - bounds[0],
                bounds[3] - bounds[1],
            ) / 2.0
            for connection_index, connection in enumerate(bay["bus_connections"]):
                key = (
                    level["id"],
                    connection["busbar_id"],
                    connection["section_id"],
                )
                couplers_by_section[key].append((bay["id"], connection_index))
    aligned_transformers_by_column: dict[
        int, list[tuple[str, tuple[str, int], str, tuple[str, int], str]]
    ] = defaultdict(list)
    for transformer in model.get("transformers", []):
        hv_bay_id = transformer["hv"]["bay_id"]
        lv_bay_id = transformer["lv"]["bay_id"]
        hv_anchor = bay_anchor.get(hv_bay_id)
        lv_anchor = bay_anchor.get(lv_bay_id)
        if (
            hv_anchor is not None
            and lv_anchor is not None
            and hv_anchor[1] == lv_anchor[1]
        ):
            aligned_transformers_by_column[hv_anchor[1]].append(
                (
                    transformer["id"],
                    hv_anchor,
                    hv_bay_id,
                    lv_anchor,
                    lv_bay_id,
                )
            )
    for (level_id, _busbar_id, _section_id), items in couplers_by_section.items():
        clearance = clearance_by_level[level_id]
        for index, (bay_id, connection_index) in enumerate(items):
            half_span = coupler_half_spans[bay_id]
            coupler_offsets[(bay_id, connection_index)] = (
                half_span + clearance + index * (2.0 * half_span + clearance)
            )
    coupler_label_widths = {
        bay_id: _wrapped_label_width(
            bay.get("name") or bay_id,
            text_height_model_mm,
            label_max_chars,
        )
        for _, level in levels
        for bay in level["bays"]
        if bay["type"] == "bus_coupler"
        for bay_id in (bay["id"],)
    }
    section_label_width = max(
        (
            _wrapped_label_width(
                link.get("name") or link["id"],
                text_height_model_mm,
                label_max_chars,
            )
            for _, level in levels
            for link in level.get("section_links", [])
        ),
        default=0.0,
    )
    section_link_span = 0.0
    section_link_connection_span = 0.0
    for _, level in levels:
        for link in level.get("section_links", []):
            geometry = link_geometry[link["id"]][0]
            local_bounds = _equipment_bounds(geometry)
            rotated_x = [
                _rotate((x, y), 90.0)[0]
                for x in (local_bounds[0], local_bounds[2])
                for y in (local_bounds[1], local_bounds[3])
            ]
            section_link_span = max(
                section_link_span, max(rotated_x) - min(rotated_x)
            )
            rotated_ports = [
                _rotate(point, 90.0) for point in geometry.connection_ports
            ]
            if rotated_ports:
                section_link_connection_span = max(
                    section_link_connection_span,
                    max(point[0] for point in rotated_ports)
                    - min(point[0] for point in rotated_ports),
                )
    station_clearance = max(clearance_by_level.values(), default=0.0)
    section_gap = max(
        section_link_span + 2.0 * station_clearance,
        section_link_connection_span + 2.0 * station_clearance,
        section_label_width + 2.0 * station_clearance,
        station_clearance,
    )
    max_section_count = max(
        (len(busbar["sections"]) for _, level in levels for busbar in level["busbars"]),
        default=1,
    )
    bay_order_changes: list[dict[str, Any]] = []
    model_bay_order_by_anchor = {
        anchor: [bay["id"] for bay in grouped_bays]
        for anchor, grouped_bays in bay_groups_by_anchor.items()
    }
    paired_transformer_rank_by_anchor: dict[
        tuple[str, int], dict[str, int]
    ] = defaultdict(dict)
    for transformer_pairs in aligned_transformers_by_column.values():
        for rank, (
            _transformer_id,
            hv_anchor,
            hv_bay,
            lv_anchor,
            lv_bay,
        ) in enumerate(transformer_pairs):
            paired_transformer_rank_by_anchor[hv_anchor][hv_bay] = rank
            paired_transformer_rank_by_anchor[lv_anchor][lv_bay] = rank

    def update_bay_slots() -> None:
        bay_slot_pitches.clear()
        bay_slot_widths.clear()
        bay_slot_sources.clear()
        transformer_track_required_by_anchor.clear()
        transformer_track_extra_by_anchor.clear()
        bay_slot_offsets.clear()
        bay_pitch_records.clear()
        bay_order_changes.clear()
        local_bounds_by_anchor: dict[tuple[str, int], list[tuple[float, float]]] = {}
        for anchor, grouped_bays in bay_groups_by_anchor.items():
            paired_ranks = paired_transformer_rank_by_anchor.get(anchor, {})
            if len(paired_ranks) == 1:
                by_id = {bay["id"]: bay for bay in grouped_bays}
                ordered_ids = [
                    bay_id
                    for bay_id in model_bay_order_by_anchor[anchor]
                    if bay_id not in paired_ranks
                ] + sorted(paired_ranks, key=paired_ranks.__getitem__)
                grouped_bays[:] = [by_id[bay_id] for bay_id in ordered_ids]
            level_id, section_index = anchor
            breaker_height = breaker_height_by_level[level_id]
            clearance = clearance_by_level[level_id]
            local_bounds = []
            for bay in grouped_bays:
                geometry_bounds = bay_geometry_bounds[bay["id"]]
                label_width = bay_label_widths[bay["id"]]
                direction = (
                    "down"
                    if bay.get("type") == "transformer_hv"
                    else "up"
                    if bay.get("type") == "transformer_lv"
                    else direction_by_level[level_id]
                )
                angle = 180.0 if direction == "up" else 0.0
                rotated_bounds = [
                    _rotate((x, y), angle)
                    for x in (geometry_bounds[0], geometry_bounds[2])
                    for y in (geometry_bounds[1], geometry_bounds[3])
                ]
                left = min(
                    min(point[0] for point in rotated_bounds),
                    -clearance,
                )
                right = max(
                    max(point[0] for point in rotated_bounds),
                    clearance + label_width,
                )
                local_bounds.append((left, right))
            local_bounds_by_anchor[anchor] = local_bounds
            fit_required = max(
                max(
                    (right - left + clearance for left, right in local_bounds),
                    default=0.0,
                ),
                max(
                    (
                        first[1] - second[0] + clearance
                        for first, second in zip(
                            local_bounds, local_bounds[1:], strict=False
                        )
                    ),
                    default=0.0,
                ),
            )
            target_pitch = (
                breaker_height * _SPACING_TARGETS["bay_column_pitch"]
            )
            slot_pitch = max(
                0.0 if compact_spacing else target_pitch,
                fit_required,
            )
            bay_slot_pitches[anchor] = slot_pitch
            bay_pitch_records[anchor] = {
                "target_mm": target_pitch,
                "fit_required_mm": fit_required,
                "geometric_minimum_mm": fit_required,
                "actual_mm": slot_pitch,
                "target_ratio": _SPACING_TARGETS["bay_column_pitch"],
                "ratio": slot_pitch / breaker_height,
                "growth_mm": max(0.0, slot_pitch - target_pitch),
                "compact_for_sheet": compact_spacing,
            }

        paired_offsets: dict[tuple[str, int], dict[str, float]] = defaultdict(dict)
        paired_fit_required: dict[tuple[str, int], float] = defaultdict(float)
        for transformer_pairs in aligned_transformers_by_column.values():
            pair_pitch = max(
                max(
                    (
                        breaker_height_by_level[anchor[0]]
                        * _SPACING_TARGETS["bay_column_pitch"]
                        if not compact_spacing
                        else 0.0
                    )
                    for (
                        _transformer_id,
                        hv_anchor,
                        _hv_bay,
                        lv_anchor,
                        _lv_bay,
                    ) in transformer_pairs
                    for anchor in (hv_anchor, lv_anchor)
                ),
                max(
                    transformer_dimensions_by_id[transformer_id][0]
                    + max(
                        clearance_by_level[hv_anchor[0]],
                        clearance_by_level[lv_anchor[0]],
                    )
                    for (
                        transformer_id,
                        hv_anchor,
                        _hv_bay,
                        lv_anchor,
                        _lv_bay,
                    ) in transformer_pairs
                ),
            )
            pair_ranks = {}
            for rank, (
                _transformer_id,
                _hv_anchor,
                hv_bay,
                _lv_anchor,
                lv_bay,
            ) in enumerate(transformer_pairs):
                pair_ranks[hv_bay] = rank
                pair_ranks[lv_bay] = rank
            anchors = {
                anchor
                for (
                    _transformer_id,
                    hv_anchor,
                    _hv_bay,
                    lv_anchor,
                    _lv_bay,
                ) in transformer_pairs
                for anchor in (hv_anchor, lv_anchor)
            }
            for anchor in anchors:
                grouped_bays = bay_groups_by_anchor.get(anchor, [])
                local_bounds = local_bounds_by_anchor.get(anchor, [])
                index_and_rank = sorted(
                    (
                        index,
                        pair_ranks[bay["id"]],
                    )
                    for index, bay in enumerate(grouped_bays)
                    if bay["id"] in pair_ranks
                )
                target_pitch = (
                    breaker_height_by_level[anchor[0]]
                    * _SPACING_TARGETS["bay_column_pitch"]
                )
                minimum_pitch = (
                    0.0
                    if compact_spacing
                    else target_pitch * (1.0 - _SPACING_TOLERANCE)
                )
                clearance = clearance_by_level[anchor[0]]
                for (left_index, left_rank), (right_index, right_rank) in zip(
                    index_and_rank, index_and_rank[1:], strict=False
                ):
                    rank_span = right_rank - left_rank
                    if rank_span <= 0:
                        raise LayoutError(
                            f"$.voltage_levels[{anchor[0]}].sections[{anchor[1]}]: "
                            "paired transformer bays cannot preserve their declared "
                            "model order"
                        )
                    required_span = sum(
                        max(
                            minimum_pitch,
                            local_bounds[index][1]
                            - local_bounds[index + 1][0]
                            + clearance,
                        )
                        for index in range(left_index, right_index)
                    )
                    pair_pitch = max(pair_pitch, required_span / rank_span)
            for rank, (
                _transformer_id,
                hv_anchor,
                hv_bay,
                lv_anchor,
                lv_bay,
            ) in enumerate(
                transformer_pairs
            ):
                offset = (rank - (len(transformer_pairs) - 1) / 2.0) * pair_pitch
                paired_offsets[hv_anchor][hv_bay] = offset
                paired_offsets[lv_anchor][lv_bay] = offset
                paired_fit_required[hv_anchor] = max(
                    paired_fit_required[hv_anchor], pair_pitch
                )
                paired_fit_required[lv_anchor] = max(
                    paired_fit_required[lv_anchor], pair_pitch
                )

        for anchor, grouped_bays in bay_groups_by_anchor.items():
            local_bounds = local_bounds_by_anchor[anchor]
            slot_pitch = bay_slot_pitches[anchor]
            clearance = clearance_by_level[anchor[0]]
            slot_offsets: list[float | None] = [None] * len(grouped_bays)
            for index, bay in enumerate(grouped_bays):
                offset = paired_offsets.get(anchor, {}).get(bay["id"])
                if offset is not None:
                    slot_offsets[index] = offset
            paired_indices = [
                index
                for index, bay in enumerate(grouped_bays)
                if bay["id"] in paired_offsets.get(anchor, {})
            ]
            target_pitch = (
                breaker_height_by_level[anchor[0]]
                * _SPACING_TARGETS["bay_column_pitch"]
            )
            minimum_pitch = (
                0.0
                if compact_spacing
                else target_pitch * (1.0 - _SPACING_TOLERANCE)
            )
            adjacent_gaps = [
                max(
                    minimum_pitch,
                    local_bounds[index][1]
                    - local_bounds[index + 1][0]
                    + clearance,
                )
                for index in range(len(grouped_bays) - 1)
            ]
            if paired_indices:
                if any(
                    slot_offsets[left] >= slot_offsets[right]
                    for left, right in zip(
                        paired_indices, paired_indices[1:], strict=False
                    )
                ):
                    raise LayoutError(
                        f"$.voltage_levels[{anchor[0]}].sections[{anchor[1]}]: "
                        "paired transformer bays cannot preserve their declared "
                        "model order"
                    )
                first_paired, last_paired = paired_indices[0], paired_indices[-1]
                for index in range(first_paired - 1, -1, -1):
                    slot_offsets[index] = (
                        float(slot_offsets[index + 1]) - adjacent_gaps[index]
                    )
                for left_index, right_index in zip(
                    paired_indices, paired_indices[1:], strict=False
                ):
                    required_span = sum(adjacent_gaps[left_index:right_index])
                    available_span = (
                        float(slot_offsets[right_index])
                        - float(slot_offsets[left_index])
                    )
                    if available_span < required_span - _EPSILON:
                        raise LayoutError(
                            f"$.voltage_levels[{anchor[0]}].sections[{anchor[1]}]: "
                            "aligned transformer spacing is insufficient to preserve "
                            "bay order"
                        )
                    extra_per_gap = (available_span - required_span) / (
                        right_index - left_index
                    )
                    for index in range(left_index, right_index):
                        slot_offsets[index + 1] = (
                            float(slot_offsets[index])
                            + adjacent_gaps[index]
                            + extra_per_gap
                        )
                for index in range(last_paired, len(grouped_bays) - 1):
                    slot_offsets[index + 1] = (
                        float(slot_offsets[index]) + adjacent_gaps[index]
                    )
            elif grouped_bays:
                slot_offsets[0] = 0.0
                for index, gap in enumerate(adjacent_gaps):
                    slot_offsets[index + 1] = (
                        float(slot_offsets[index]) + gap
                    )
                provisional = [float(offset) for offset in slot_offsets]
                envelope_left = min(
                    offset + bounds[0]
                    for offset, bounds in zip(
                        provisional, local_bounds, strict=True
                    )
                )
                envelope_right = max(
                    offset + bounds[1]
                    for offset, bounds in zip(
                        provisional, local_bounds, strict=True
                    )
                )
                target_shift = -(envelope_left + envelope_right) / 2.0
                slot_offsets = [
                    offset + target_shift for offset in provisional
                ]
            complete_offsets = [float(offset) for offset in slot_offsets]
            envelope_left = min(
                offset + bounds[0]
                for offset, bounds in zip(
                    complete_offsets, local_bounds, strict=True
                )
            )
            envelope_right = max(
                offset + bounds[1]
                for offset, bounds in zip(
                    complete_offsets, local_bounds, strict=True
                )
            )
            adjacent_pitches = [
                second - first
                for first, second in zip(
                    sorted(complete_offsets),
                    sorted(complete_offsets)[1:],
                    strict=False,
                )
            ]
            actual_pitch = min(adjacent_pitches, default=bay_slot_pitches[anchor])
            bay_slot_pitches[anchor] = actual_pitch
            local_fit_required = bay_pitch_records[anchor]["fit_required_mm"]
            transformer_track_required_by_anchor[anchor] = (
                paired_fit_required[anchor] > local_fit_required + _EPSILON
            )
            transformer_track_extra_by_anchor[anchor] = max(
                0.0, paired_fit_required[anchor] - local_fit_required
            )
            bay_pitch_records[anchor]["fit_required_mm"] = max(
                local_fit_required, paired_fit_required[anchor]
            )
            bay_pitch_records[anchor]["geometric_minimum_mm"] = min(
                local_fit_required, paired_fit_required[anchor]
            )
            bay_pitch_records[anchor]["actual_mm"] = actual_pitch
            bay_pitch_records[anchor]["ratio"] = (
                actual_pitch / breaker_height_by_level[anchor[0]]
            )
            bay_pitch_records[anchor]["growth_mm"] = max(
                0.0,
                actual_pitch - bay_pitch_records[anchor]["target_mm"],
            )
            for bay, offset in zip(
                grouped_bays, complete_offsets, strict=True
            ):
                bay_slot_offsets[bay["id"]] = offset
            placed_order = [
                bay["id"]
                for _, bay in sorted(
                    zip(complete_offsets, grouped_bays, strict=True),
                    key=lambda pair: pair[0],
                )
            ]
            original_order = model_bay_order_by_anchor[anchor]
            if placed_order != original_order:
                bay_order_changes.append(
                    {
                        "voltage_level_id": anchor[0],
                        "section_index": anchor[1],
                        "original_bay_ids": original_order,
                        "placed_bay_ids": placed_order,
                        "reason": "align paired transformer bays across voltage levels",
                    }
                )

        for transformer_pairs in aligned_transformers_by_column.values():
            anchors = {
                anchor
                for (
                    _transformer_id,
                    hv_anchor,
                    _hv_bay,
                    lv_anchor,
                    _lv_bay,
                ) in transformer_pairs
                for anchor in (hv_anchor, lv_anchor)
            }
            group_extents = [
                (
                    bay_slot_offsets[bay["id"]]
                    + local_bounds_by_anchor[anchor][index][0],
                    bay_slot_offsets[bay["id"]]
                    + local_bounds_by_anchor[anchor][index][1],
                )
                for anchor in anchors
                for index, bay in enumerate(bay_groups_by_anchor[anchor])
            ]
            common_shift = -(
                min(left for left, _ in group_extents)
                + max(right for _, right in group_extents)
            ) / 2.0
            for anchor in anchors:
                for bay in bay_groups_by_anchor[anchor]:
                    bay_slot_offsets[bay["id"]] += common_shift

        paired_bay_partner = {
            bay_id: partner_id
            for transformer_pairs in aligned_transformers_by_column.values()
            for (
                _transformer_id,
                _hv_anchor,
                hv_bay_id,
                _lv_anchor,
                lv_bay_id,
            ) in transformer_pairs
            for bay_id, partner_id in (
                (hv_bay_id, lv_bay_id),
                (lv_bay_id, hv_bay_id),
            )
        }
        max_spacing_passes = max(
            1,
            sum(len(group) for group in bay_groups_by_anchor.values()) ** 2,
        )
        for spacing_pass in range(max_spacing_passes):
            moved = False
            for anchor, grouped_bays in bay_groups_by_anchor.items():
                local_bounds_by_bay = {
                    bay["id"]: bounds
                    for bay, bounds in zip(
                        grouped_bays,
                        local_bounds_by_anchor[anchor],
                        strict=True,
                    )
                }
                ordered = sorted(
                    grouped_bays,
                    key=lambda bay: bay_slot_offsets[bay["id"]],
                )
                for index, (first, second) in enumerate(
                    zip(ordered, ordered[1:], strict=False)
                ):
                    required_gap = (
                        local_bounds_by_bay[first["id"]][1]
                        - local_bounds_by_bay[second["id"]][0]
                        + clearance_by_level[anchor[0]]
                    )
                    actual_gap = (
                        bay_slot_offsets[second["id"]]
                        - bay_slot_offsets[first["id"]]
                    )
                    if actual_gap >= required_gap - _EPSILON:
                        continue
                    shift = required_gap - actual_gap
                    shifted_ids = sorted(
                        bay["id"] for bay in ordered[index + 1 :]
                    )
                    for bay_id in shifted_ids:
                        bay_slot_offsets[bay_id] += shift
                    for bay_id in shifted_ids:
                        partner_id = paired_bay_partner.get(bay_id)
                        if partner_id is not None:
                            bay_slot_offsets[partner_id] += shift
                    moved = True
            if not moved:
                break
        else:
            raise LayoutError(
                "$.voltage_levels: cannot place bay labels and wires without "
                "overlap while preserving transformer alignment"
            )

        for anchor, grouped_bays in bay_groups_by_anchor.items():
            local_bounds = local_bounds_by_anchor[anchor]
            envelope_left = min(
                bay_slot_offsets[bay["id"]] + bounds[0]
                for bay, bounds in zip(
                    grouped_bays, local_bounds, strict=True
                )
            )
            envelope_right = max(
                bay_slot_offsets[bay["id"]] + bounds[1]
                for bay, bounds in zip(
                    grouped_bays, local_bounds, strict=True
                )
            )
            bay_slot_widths[anchor] = 2.0 * max(
                abs(envelope_left), abs(envelope_right)
            )
            final_pitches = [
                bay_slot_offsets[second["id"]] - bay_slot_offsets[first["id"]]
                for first, second in zip(
                    sorted(
                        grouped_bays,
                        key=lambda bay: bay_slot_offsets[bay["id"]],
                    ),
                    sorted(
                        grouped_bays,
                        key=lambda bay: bay_slot_offsets[bay["id"]],
                    )[1:],
                    strict=False,
                )
            ]
            actual_pitch = min(final_pitches, default=bay_slot_pitches[anchor])
            bay_slot_pitches[anchor] = actual_pitch
            bay_pitch_records[anchor]["actual_mm"] = actual_pitch
            bay_pitch_records[anchor]["ratio"] = (
                actual_pitch / breaker_height_by_level[anchor[0]]
            )
            bay_pitch_records[anchor]["growth_mm"] = max(
                0.0,
                actual_pitch - bay_pitch_records[anchor]["target_mm"],
            )
            local_bounds_by_bay = {
                bay["id"]: bounds
                for bay, bounds in zip(
                    grouped_bays, local_bounds, strict=True
                )
            }
            adjacent_clearance_checks = []
            ordered_bays = sorted(
                grouped_bays,
                key=lambda bay: bay_slot_offsets[bay["id"]],
            )
            for first, second in zip(
                ordered_bays, ordered_bays[1:], strict=False
            ):
                first_bounds = local_bounds_by_bay[first["id"]]
                second_bounds = local_bounds_by_bay[second["id"]]
                required_gap = (
                    first_bounds[1]
                    - second_bounds[0]
                    + clearance_by_level[anchor[0]]
                )
                actual_gap = (
                    bay_slot_offsets[second["id"]]
                    - bay_slot_offsets[first["id"]]
                )
                adjacent_clearance_checks.append(
                    {
                        "from_bay": first["id"],
                        "to_bay": second["id"],
                        "actual_mm": round(actual_gap, 6),
                        "geometric_minimum_mm": round(required_gap, 6),
                    }
                )
            bay_pitch_records[anchor]["adjacent_clearance_checks"] = (
                adjacent_clearance_checks
            )
            bay_pitch_records[anchor]["geometric_minimum_mm"] = max(
                (
                    item["geometric_minimum_mm"]
                    for item in adjacent_clearance_checks
                ),
                default=actual_pitch,
            )
            furthest_bay = max(
                zip(grouped_bays, local_bounds, strict=True),
                key=lambda pair: max(
                    abs(bay_slot_offsets[pair[0]["id"]] + pair[1][0]),
                    abs(bay_slot_offsets[pair[0]["id"]] + pair[1][1]),
                ),
            )[0]
            bay_slot_sources[anchor] = {
                "type": "bay group envelope",
                "owner": furthest_bay["id"],
            }

    def section_widths() -> tuple[list[float], dict[str, dict[str, Any]]]:
        widths = []
        contributors: dict[str, dict[str, Any]] = {}
        for section_index in range(max_section_count):
            required_widths: list[tuple[float, dict[str, str]]] = []
            for _, level in levels:
                for busbar in level["busbars"]:
                    if section_index >= len(busbar["sections"]):
                        continue
                    section = busbar["sections"][section_index]
                    coupler_key = (level["id"], busbar["id"], section["id"])
                    max_coupler_offset = max(
                        (
                            coupler_offsets[(bay_id, connection_index)]
                            for bay_id, connection_index in couplers_by_section.get(
                                coupler_key, []
                            )
                        ),
                        default=0.0,
                    )
                    max_coupler_label_width = max(
                        (
                            coupler_label_widths[bay_id]
                            for bay_id, _connection_index in couplers_by_section.get(
                                coupler_key, []
                            )
                        ),
                        default=0.0,
                    )
                    linked_couplers = couplers_by_section.get(coupler_key, [])
                    bay_width = bay_slot_widths.get(
                        (level["id"], section_index), 0.0
                    ) + 2.0 * clearance_by_level[level["id"]]
                    required_widths.append(
                        (
                            breaker_height_by_level[level["id"]] * 1.3,
                            {
                                "type": "breaker-height minimum",
                                "owner": level["id"],
                            },
                        )
                    )
                    bay_source = bay_slot_sources.get(
                        (level["id"], section_index),
                        {"type": "symbol", "owner": level["id"]},
                    )
                    required_widths.append((bay_width, bay_source))
                    required_widths.append(
                        (
                            2.0
                            * (
                                max_coupler_offset
                                + max(
                                    (
                                        coupler_half_spans[bay_id]
                                        for bay_id, _ in linked_couplers
                                    ),
                                    default=0.0,
                                )
                                + clearance_by_level[level["id"]]
                            ),
                            {
                                "type": "coupler symbol",
                                "owner": max(
                                    linked_couplers,
                                    key=lambda item: coupler_half_spans[item[0]],
                                    default=(level["id"], 0),
                                )[0],
                            },
                        )
                    )
                    required_widths.append(
                        (
                            2.0
                            * (
                                max_coupler_offset
                                + max_coupler_label_width
                                + clearance_by_level[level["id"]]
                            ),
                            {
                                "type": "label",
                                "owner": max(
                                    linked_couplers,
                                    key=lambda item: coupler_label_widths[item[0]],
                                    default=(level["id"], 0),
                                )[0],
                            },
                        )
                    )
            width, contributor = max(
                required_widths,
                key=lambda item: item[0],
                default=(0.0, {"type": "empty", "owner": "none"}),
            )
            widths.append(width)
            contributors[f"section-index-{section_index + 1}"] = {
                "width_mm": round(width, 6),
                "limiting_element": contributor,
            }
        return widths, contributors

    def section_positions(widths: list[float]) -> list[float]:
        positions = []
        current_x = 0.0
        for width in widths:
            positions.append(current_x + width / 2.0)
            current_x += width + section_gap
        return positions

    update_bay_slots()
    widths, column_width_contributors = section_widths()
    column_width_breakdown_mm = {}
    for section_index, column_width in enumerate(widths):
        anchors = [
            anchor
            for anchor in bay_groups_by_anchor
            if anchor[1] == section_index
        ]
        column_bays = [
            bay
            for anchor in anchors
            for bay in bay_groups_by_anchor[anchor]
        ]
        component_maxima = {}
        component_owners = {}
        for component in (
            "symbols",
            "selector_branches",
            "device_role_labels",
            "bay_labels",
        ):
            owner, value = max(
                (
                    (bay["id"], bay_width_components[bay["id"]][component])
                    for bay in column_bays
                ),
                key=lambda item: item[1],
                default=("", 0.0),
            )
            component_maxima[component] = round(value, 6)
            component_owners[component] = owner if value > 0.0 else None
        transformer_track_width = max(
            (transformer_track_extra_by_anchor.get(anchor, 0.0) for anchor in anchors),
            default=0.0,
        )
        component_maxima["transformer_track"] = round(
            transformer_track_width, 6
        )
        component_owners["transformer_track"] = (
            [
                level_id
                for level_id, section_index_for_level in anchors
                if transformer_track_extra_by_anchor.get(
                    (level_id, section_index_for_level), 0.0
                )
                == transformer_track_width
                and transformer_track_width > 0.0
            ]
            or None
        )
        column_width_breakdown_mm[f"section-index-{section_index + 1}"] = {
            "column_width_mm": round(column_width, 6),
            "bay_count": len(column_bays),
            "bay_count_by_level": {
                level_id: len(bay_groups_by_anchor[(level_id, section_index)])
                for level_id, section_index_for_level in anchors
                if (level_id, section_index_for_level) in bay_groups_by_anchor
            },
            "bay_slot_pitch_mm_by_level": {
                level_id: round(bay_slot_pitches[(level_id, section_index)], 6)
                for level_id, section_index_for_level in anchors
                if (level_id, section_index_for_level) in bay_slot_pitches
            },
            "bay_group_envelope_mm_by_level": {
                level_id: round(bay_slot_widths[(level_id, section_index)], 6)
                for level_id, section_index_for_level in anchors
                if (level_id, section_index_for_level) in bay_slot_widths
            },
            "bay_group_envelope_owner_by_level": {
                level_id: bay_slot_sources[(level_id, section_index)]["owner"]
                for level_id, section_index_for_level in anchors
                if (level_id, section_index_for_level) in bay_slot_sources
            },
            "max_single_bay_component_envelope_mm": component_maxima,
            "component_owners": component_owners,
            "component_widths_are_non_additive": True,
        }
    x_positions = section_positions(widths)
    transformers_by_gap: list[list[tuple[dict[str, Any], float]]] = [
        [] for _ in range(max(0, len(levels) - 1))
    ]
    for transformer in model.get("transformers", []):
        hv_index = level_order_index[transformer["hv"]["voltage_level_id"]]
        lv_index = level_order_index[transformer["lv"]["voltage_level_id"]]
        hv_level = levels[hv_index][1]
        set_name = hv_level.get("template_set") or model.get("template_set")
        if not isinstance(set_name, str):
            raise LayoutError(
                f"$.transformers[{transformer['id']}].hv.voltage_level_id: "
                "template set is required to resolve transformer geometry"
            )
        _transformer_width, transformer_height = transformer_dimensions_by_id[
            transformer["id"]
        ]
        for gap_index in range(hv_index, lv_index):
            transformers_by_gap[gap_index].append(
                (transformer, transformer_height)
            )
    level_gap_records: list[dict[str, float]] = []
    level_clearances = []
    for gap_index, (_, upper_level) in enumerate(levels[:-1]):
        lower_level = levels[gap_index + 1][1]
        breaker_height = max(
            breaker_height_by_level[upper_level["id"]],
            breaker_height_by_level[lower_level["id"]],
        )
        target_gap = breaker_height * _SPACING_TARGETS["level_gap"]
        clearance = max(
            clearance_by_level[upper_level["id"]],
            clearance_by_level[lower_level["id"]],
        )
        transformer_fit = max(
            (
                breaker_height_by_level[
                    _bay_level_id[transformer["hv"]["bay_id"]]
                ]
                * _SPACING_TARGETS["bay_height"]
                + breaker_height_by_level[
                    _bay_level_id[transformer["lv"]["bay_id"]]
                ]
                * _SPACING_TARGETS["bay_height"]
                + height
                + 2.0 * clearance
                + 2.0
                * max(0, len(transformers_by_gap[gap_index]) - 1)
                * clearance
                for transformer, height in transformers_by_gap[gap_index]
            ),
            default=0.0,
        )
        actual_gap = max(target_gap, transformer_fit)
        level_clearances.append(actual_gap)
        level_gap_records.append(
            {
                "target_mm": target_gap,
                "fit_required_mm": transformer_fit,
                "actual_mm": actual_gap,
                "target_ratio": _SPACING_TARGETS["level_gap"],
                "ratio": actual_gap / breaker_height,
                "growth_mm": max(0.0, actual_gap - target_gap),
            }
        )
    global_top = 0.0
    level_y: dict[str, float] = {}
    next_y = global_top
    for level_index, (_, level) in enumerate(levels):
        level_y[level["id"]] = next_y
        vertical_span = max(0, len(level["busbars"]) - 1) * busbar_spacing_by_level[
            level["id"]
        ]
        if level_index < len(level_clearances):
            next_y -= vertical_span + level_clearances[level_index]
    for _, level in levels:
        y_top = level_y[level["id"]]
        busbar_spacing = busbar_spacing_by_level[level["id"]]
        for busbar_index, busbar in enumerate(level["busbars"]):
            y = y_top - busbar_index * busbar_spacing
            segments = []
            for section_index, section in enumerate(busbar["sections"]):
                center_x = x_positions[section_index]
                half_width = widths[section_index] / 2.0
                start, end = (center_x - half_width, y), (center_x + half_width, y)
                _add_line(
                    doc,
                    start,
                    end,
                    layer="SLD_BUSBARS",
                    net_id=f"bus:{level['id']}:{busbar['id']}:{section['id']}",
                    wires=wires,
                    owner=f"busbar:{level['id']}:{busbar['id']}",
                )
                wires[-1].update(
                    kind="busbar",
                    busbar_id=busbar["id"],
                    section_id=section["id"],
                )
                point = (center_x, y)
                points_by_section[(level["id"], busbar["id"], section["id"])] = point
                section_index_by_endpoint[
                    (level["id"], busbar["id"], section["id"])
                ] = section_index
                segments.append(
                    {
                        "section_id": section["id"],
                        "start": [round(start[0], 6), round(start[1], 6)],
                        "end": [round(end[0], 6), round(end[1], 6)],
                        "center": [round(center_x, 6), round(y, 6)],
                    }
                )
            busbar_data.append(
                {
                    "id": busbar["id"],
                    "voltage_level_id": level["id"],
                    "y": round(y, 6),
                    "segments": segments,
                }
            )

    def label_owner_pitch(level_id: str) -> float:
        return max(
            (
                pitch
                for (pitch_level_id, _section_index), pitch in bay_slot_pitches.items()
                if pitch_level_id == level_id
            ),
            default=(
                breaker_height_by_level[level_id]
                * _SPACING_TARGETS["bay_column_pitch"]
            ),
        )

    all_template_instances = [
        (bay["id"], bay, level, bay_geometry[bay["id"]][0], "bay")
        for _, level in levels
        for bay in level["bays"]
    ] + [
        (link["id"], link, level, link_geometry[link["id"]][0], "section_link")
        for _, level in levels
        for link in level.get("section_links", [])
    ]
    def _instance_priority(instance: tuple[Any, ...]) -> int:
        item_id, item, level, _geometry, entity_kind = instance
        if entity_kind == "section_link":
            return 1
        if item.get("type") in {"transformer_hv", "transformer_lv"}:
            return 0
        if templates[item_id].get("connection_mode") != "selector_bank":
            if item["type"] == "bus_coupler":
                return 5
            return 0
        section_index_by_endpoint = {
            (busbar["id"], section["id"]): index
            for busbar in level["busbars"]
            for index, section in enumerate(busbar["sections"])
        }
        section_indices = {
            section_index_by_endpoint[
                (connection["busbar_id"], connection["section_id"])
            ]
            for connection in item["bus_connections"]
        }
        return 2 if len(section_indices) > 1 else 3

    all_template_instances.sort(
        key=lambda instance: (
            level_order_index[instance[2]["id"]],
            _instance_priority(instance),
        )
    )
    selector_route_tracks_by_level: dict[str, list[float]] = {}
    for serial, (item_id, item, level, geometry, entity_kind) in enumerate(
        all_template_instances, start=1
    ):
        is_bay = entity_kind == "bay"
        raw_connections = (
            item["bus_connections"]
            if is_bay
            else [item["from"], item["to"]]
        )
        target_points = [
            points_by_section[
                (level["id"], connection["busbar_id"], connection["section_id"])
            ]
            for connection in raw_connections
        ]
        if is_bay and item["type"] != "bus_coupler":
            slot_offset = bay_slot_offsets.get(item_id, 0.0)
            target_points = [
                (point[0] + slot_offset, point[1]) for point in target_points
            ]
        elif is_bay and item["type"] == "bus_coupler":
            target_points = [
                (
                    point[0] + coupler_offsets[(item_id, connection_index)],
                    point[1],
                )
                for connection_index, point in enumerate(target_points)
            ]
        template = templates[item_id]
        mode = template["connection_mode"]
        if entity_kind == "section_link":
            source_busbar_id = item["from"]["busbar_id"]
            source_busbar = next(
                busbar for busbar in level["busbars"] if busbar["id"] == source_busbar_id
            )
            source_section_ids = [
                section["id"] for section in source_busbar["sections"]
            ]
            from_index = source_section_ids.index(
                item["from"]["section_id"]
            )
            to_index = source_section_ids.index(item["to"]["section_id"])
            from_x = x_positions[from_index] + (
                widths[from_index] / 2.0
                if from_index < to_index
                else -widths[from_index] / 2.0
            )
            to_x = x_positions[to_index] + (
                widths[to_index] / 2.0
                if to_index < from_index
                else -widths[to_index] / 2.0
            )
            target_points = [
                (from_x, target_points[0][1]),
                (to_x, target_points[1][1]),
            ]
            angle = 90.0
            rotated_port = _rotate(geometry.connection_ports[0], angle)
            insert = (
                target_points[0][0] - rotated_port[0],
                target_points[0][1] - rotated_port[1],
            )
        elif mode == "selector_bank":
            direction = (
                "down"
                if item.get("type") == "transformer_hv"
                else "up"
                if item.get("type") == "transformer_lv"
                else direction_by_level[level["id"]]
            )
            angle = 180.0 if direction == "up" else 0.0
            busbar_indices = [
                next(
                    index
                    for index, busbar in enumerate(level["busbars"])
                    if busbar["id"] == connection["busbar_id"]
                )
                for connection in raw_connections
            ]
            mean_busbar_index = sum(busbar_indices) / len(busbar_indices)
            breaker_height = breaker_height_by_level[level["id"]]
            branch_spacing = _selector_branch_spacing(
                libraries,
                template["selector"],
                breaker_height,
                clearance_by_level[level["id"]],
            )
            connection_offsets = _selector_branch_offsets(
                len(target_points),
                breaker_height,
                branch_spacing,
            )
            target_points = [
                (point[0] + connection_offsets[index], point[1])
                for index, point in enumerate(target_points)
            ]
            busbar_segments_by_endpoint = {
                (busbar["voltage_level_id"], busbar["id"], segment["section_id"]): segment
                for busbar in busbar_data
                for segment in busbar["segments"]
            }
            blocked_target_bounds = [
                bound["bounds"] for bound in device_bounds + text_bounds
            ]
            target_points = [
                _clear_busbar_target(
                    point,
                    busbar_segments_by_endpoint[
                        (
                            level["id"],
                            connection["busbar_id"],
                            connection["section_id"],
                        )
                    ],
                    blocked_target_bounds,
                    clearance_by_level[level["id"]],
                    (
                        f"$.voltage_levels[{level['id']}].{item_id}."
                        f"bus_connections[{connection_index}]"
                    ),
                )
                for connection_index, (connection, point) in enumerate(
                    zip(raw_connections, target_points, strict=True)
                )
            ]
            anchor = (
                target_points[0][0] - connection_offsets[0],
                sum(point[1] for point in target_points) / len(target_points),
            )
            local_points = tuple(
                _inverse(
                    (
                        connection_offsets[index],
                        (
                            mean_busbar_index - busbar_indices[index]
                        )
                        * busbar_spacing_by_level[level["id"]],
                    ),
                    angle,
                )
                for index, _point in enumerate(target_points)
            )
            selector_join_y = (
                min(point[1] for point in local_points) - breaker_height
                if len(local_points) > 1
                else (
                    min(
                        point[1]
                        for (level_id, _busbar_id, _section_id), point
                        in points_by_section.items()
                        if level_id == level["id"]
                    )
                    - anchor[1]
                    - clearance_by_level[level["id"]]
                )
            )
            set_name, _ = _template_for(model, level, item, set_cache)
            geometry = build_template_geometry(
                set_name,
                template,
                libraries,
                profile=profile,
                preview_annotations=False,
                connection_points=local_points,
                selector_join_y=selector_join_y,
            )
            if len(local_points) > 1:
                _remove_selector_horizontal_runs(
                    geometry,
                    libraries,
                    template["selector"],
                )
                _ensure_selector_fork_dots(geometry, local_points)
            geometry = _set_geometry_text_style(
                _prepare_station_geometry(
                    geometry,
                    device_captions=device_captions,
                ),
                text_height_model_mm,
                label_max_chars,
            )
            if item.get("type") in {
                "line",
                "outgoing",
                "transformer_hv",
                "transformer_lv",
            }:
                geometry = _extend_template_remote(
                    geometry,
                    breaker_height_by_level[level["id"]]
                    * _SPACING_TARGETS["bay_height"],
                    field_path=(
                        f"$.voltage_levels[{level['id']}].{item_id}"
                    ),
                )
            bay_geometry[item_id] = (geometry, set_name, angle)
            insert = anchor
        elif mode in {"two_bus_connections", "section_endpoints"}:
            angle = 0.0 if mode == "two_bus_connections" else 90.0
            if mode == "two_bus_connections":
                rotated_port = _rotate(geometry.connection_ports[0], angle)
                insert = (
                    target_points[0][0] - rotated_port[0],
                    target_points[0][1] - rotated_port[1],
                )
            else:
                insert = (
                    target_points[0][0] - _rotate(geometry.connection_ports[0], angle)[0],
                    target_points[0][1] - _rotate(geometry.connection_ports[0], angle)[1],
                )
        else:
            direction = (
                "up"
                if item.get("type") == "transformer_lv"
                else "down"
                if item.get("type") == "transformer_hv"
                else direction_by_level[level["id"]]
            )
            angle = 180.0 if direction == "up" else 0.0
            insert = (
                target_points[0][0] - _rotate(geometry.connection_ports[0], angle)[0],
                target_points[0][1] - _rotate(geometry.connection_ports[0], angle)[1],
            )
        if is_bay and item["type"] == "bus_coupler":
            device_entities = list(geometry.document.modelspace().query("INSERT"))
            text_entities = _text_entities(geometry.document.modelspace())
            search_step = max(
                clearance_by_level[level["id"]],
                breaker_height_by_level[level["id"]] * 0.25,
            )
            search_limit = math.ceil(
                (
                    sum(widths)
                    + section_gap * len(widths)
                    + 2.0 * clearance_by_level[level["id"]]
                )
                / search_step
            )
            existing_merged_wires = _merge_collinear_wires(wires)
            selected_insert = None
            for step in range(search_limit + 1):
                offsets = (
                    (0.0,)
                    if step == 0
                    else (-search_step * step, search_step * step)
                )
                for offset in offsets:
                    candidate_insert = (insert[0] + offset, insert[1])
                    candidate_devices = [
                        _world_bounds(
                            _entity_bounds(entity), candidate_insert, angle
                        )
                        for entity in device_entities
                    ]
                    candidate_texts = [
                        _world_bounds(
                            _entity_bounds(entity), candidate_insert, angle
                        )
                        for entity in text_entities
                    ]
                    candidate_ports = [
                        _world(port, candidate_insert, angle)
                        for port in geometry.connection_ports
                    ]
                    target_shift = candidate_insert[0] - insert[0]
                    candidate_targets = [
                        (point[0] + target_shift, point[1])
                        for point in target_points
                    ]
                    candidate_routes = []
                    for port, target in zip(
                        candidate_ports, candidate_targets, strict=False
                    ):
                        elbow = (target[0], port[1])
                        if not _close_point(port, elbow):
                            candidate_routes.append(
                                {
                                    "net_id": "candidate-coupler-route",
                                    "start": list(port),
                                    "end": list(elbow),
                                    "layer": "SLD_WIRES",
                                }
                            )
                        if not _close_point(elbow, target):
                            candidate_routes.append(
                                {
                                    "net_id": "candidate-coupler-route",
                                    "start": list(elbow),
                                    "end": list(target),
                                    "layer": "SLD_WIRES",
                                }
                            )
                    overlaps_existing = any(
                        _boxes_overlap(candidate, existing["bounds"])
                        for candidate in candidate_devices
                        for existing in device_bounds + text_bounds
                    ) or any(
                        _boxes_overlap(candidate, existing["bounds"])
                        for candidate in candidate_texts
                        for existing in device_bounds + text_bounds
                    ) or any(
                        _boxes_overlap(candidate, existing)
                        for candidate in candidate_devices
                        for existing in candidate_texts
                    )
                    crosses_existing_geometry = any(
                        _line_crosses_box(
                            tuple(route["start"]),
                            tuple(route["end"]),
                            existing["bounds"],
                        )
                        for route in candidate_routes
                        for existing in device_bounds + text_bounds
                    ) or any(
                        _line_crosses_box(
                            tuple(route["start"]),
                            tuple(route["end"]),
                            candidate,
                        )
                        for route in candidate_routes
                        for candidate in candidate_devices + candidate_texts
                    )
                    crosses_existing_wire = any(
                        _line_crosses_box(
                            tuple(wire["start"]),
                            tuple(wire["end"]),
                            candidate,
                        )
                        for wire in existing_merged_wires
                        for candidate in candidate_devices + candidate_texts
                    ) or _candidate_collinear_overlap(
                        existing_merged_wires, candidate_routes
                    )
                    if (
                        not overlaps_existing
                        and not crosses_existing_geometry
                        and not crosses_existing_wire
                    ):
                        selected_insert = candidate_insert
                        break
                if selected_insert is not None:
                    break
            if selected_insert is None:
                raise LayoutError(
                    f"$.voltage_levels[{level['id']}].{item_id}: "
                    "could not place bus coupler clear of devices, labels, and wires"
                )
            target_shift = selected_insert[0] - insert[0]
            target_points = [
                (point[0] + target_shift, point[1]) for point in target_points
            ]
            insert = selected_insert
        if mode == "selector_bank":
            geometry, _, _ = bay_geometry[item_id]

        selector_route_segments_by_port: dict[int, list[tuple[Point, Point]]] = {}
        if mode == "selector_bank":
            planned_wires = []
            reserved_lane_y = selector_route_tracks_by_level.setdefault(
                level["id"], []
            )
            track_spacing = max(
                2.0 * clearance_by_level[level["id"]],
                breaker_height_by_level[level["id"]] * 0.5,
            )
            blocked_boxes = [
                bound["bounds"] for bound in device_bounds
            ] + [bound["bounds"] for bound in text_bounds]
            local_space = geometry.document.modelspace()
            blocked_boxes.extend(
                _world_bounds(_entity_bounds(entity), insert, angle)
                for entity in list(local_space.query("INSERT"))
                + _text_entities(local_space)
            )
            current_internal_wires = [
                {
                    "net_id": f"internal:{item_id}",
                    "start": list(_world(start, insert, angle)),
                    "end": list(_world(end, insert, angle)),
                    "owner": item_id,
                }
                for start, end in _source_segments(geometry)
            ]
            for port_index, (port, target) in enumerate(
                zip(
                    (
                        _world(point, insert, angle)
                        for point in geometry.connection_ports
                    ),
                    target_points,
                    strict=False,
                )
            ):
                if _close_point(port, target):
                    selector_route_segments_by_port[port_index] = []
                    continue
                lane_offset, lane_direction, segments = _choose_selector_route(
                    port,
                    target,
                    direction=-1.0 if angle == 180.0 else 1.0,
                    target_busbar_id=raw_connections[port_index]["busbar_id"],
                    track_spacing=track_spacing,
                    blocked_boxes=blocked_boxes,
                    existing_wires=wires + current_internal_wires,
                    reserved_segments=planned_wires,
                    reserved_lane_y=reserved_lane_y,
                    field_path=(
                        f"$.voltage_levels[{level['id']}].{item_id}."
                        f"bus_connections[{port_index}]"
                    ),
                )
                selector_route_segments_by_port[port_index] = segments
                if math.isclose(port[1], target[1], abs_tol=_EPSILON):
                    reserved_lane_y.append(
                        target[1] + lane_direction * lane_offset
                    )
                planned_wires.extend(segments)
        elif entity_kind == "section_link":
            planned_wires = [
                segment
                for port, target in zip(
                    (
                        _world(point, insert, angle)
                        for point in geometry.connection_ports
                    ),
                    target_points,
                    strict=False,
                )
                for segment in _planned_route_segments(port, target)
            ]
        else:
            planned_wires = []
        _keep_geometry_text_upright(geometry, angle)
        _position_template_labels(
            geometry,
            insert,
            angle,
            clearance_mm=clearance_by_level[level["id"]],
            existing_devices=device_bounds,
            existing_texts=text_bounds,
            existing_wires=wires,
            planned_wires=planned_wires,
            field_path=f"$.voltage_levels[{level['id']}].{item_id}",
        )
        block_name = f"LAYOUT_ITEM_{serial:04d}"
        _new_instance_block(doc, geometry, block_name)
        status = item.get("status", "in_service") if is_bay else "in_service"
        space.add_blockref(
            block_name,
            insert,
            dxfattribs={
                "layer": "SLD_TBD" if status in {"spare", "future"} else "SLD_DEVICES",
                "rotation": angle,
            },
        )
        if status in {"spare", "future"}:
            for entity in doc.blocks[block_name]:
                if entity.dxftype() == "INSERT":
                    entity.dxf.layer = "SLD_TBD"
                elif entity.dxftype() in {"LINE", "LWPOLYLINE"} and entity.dxf.layer in {
                    "SLD_WIRES",
                    "SLD_TBD",
                    "SLD_DEVICES",
                }:
                    entity.dxf.linetype = "SLD_DASHED"
        device_records = _device_points(geometry, libraries, insert, angle)
        for device in device_records:
            for point in device["connection_points"].values():
                device_connection_points.append(point)
        for entity, device in zip(
            geometry.document.modelspace().query("INSERT"),
            device_records,
            strict=True,
        ):
            device_bounds.append(
                {
                    "owner": item_id,
                    "symbol": entity.dxf.name,
                    "role": device["role"],
                    "bounds": _world_bounds(
                        _entity_bounds(entity), insert, angle
                    ),
                    "connection_points": list(device["connection_points"].values()),
                }
            )
        for text in _text_entities(geometry.document.modelspace()):
            local_insert = text.dxf.insert
            world_insert = _world(
                (float(local_insert.x), float(local_insert.y)),
                insert,
                angle,
            )
            text_bounds.append(
                {
                    "owner": item_id,
                    "text": _text_content(text),
                    "bounds": _world_bounds(_entity_bounds(text), insert, angle),
                    "height_mm": _text_height(text),
                    "kind": "template",
                    **_text_orientation(text, angle),
                    **_text_render_metadata(text, world_insert),
                }
            )
        for marker in geometry.document.modelspace().query("POINT[layer=='SLD_EXTERNAL']"):
            marker_world = _world(
                (float(marker.dxf.location.x), float(marker.dxf.location.y)),
                insert,
                angle,
            )
            external_endpoints.append(
                [round(marker_world[0], 6), round(marker_world[1], 6)]
            )
        placements.append(
            {
                "id": item_id,
                "block_name": block_name,
                "kind": entity_kind,
                "voltage_level_id": level["id"],
                "template_id": item["template_id"],
                "name": item.get("name") or item_id,
                "position": [round(insert[0], 6), round(insert[1], 6)],
                "rotation": angle,
                "status": status,
                "wire_length_class": (
                    _bay_wire_length_class(level, item, template)
                    if is_bay
                    else None
                ),
                "devices": device_records,
                "expected_device_count": len(device_records),
            }
        )
        placement_transform_by_id[item_id] = (
            (float(insert[0]), float(insert[1])),
            float(angle),
        )
        label_text = item.get("name") or item_id
        layout_label = _add_wrapped_text(
            space,
            label_text,
            {
                "layer": "SLD_TEXT",
                "height": text_height_model_mm,
                "insert": (0.0, 0.0),
            },
            max_chars=label_max_chars,
        )
        raw_label_bounds = _entity_bounds(layout_label)
        owner_devices = [
            bound["bounds"]
            for bound in device_bounds
            if bound["owner"] == item_id
        ]
        owner_texts = [
            bound["bounds"]
            for bound in text_bounds
            if bound["owner"] == item_id
        ]
        label_x = insert[0] + 30.0
        label_y = insert[1] - 25.0
        if entity_kind == "section_link":
            owner_bounds = owner_devices + owner_texts
            center_x = (
                min(bound[0] for bound in owner_devices)
                + max(bound[2] for bound in owner_devices)
            ) / 2.0
            label_x = center_x - (
                raw_label_bounds[2] - raw_label_bounds[0]
            ) / 2.0 - raw_label_bounds[0]
            label_y = (
                min(bound[1] for bound in owner_bounds)
                - clearance_by_level[level["id"]]
                - raw_label_bounds[3]
            )
        elif is_bay and item["type"] == "bus_coupler":
            owner_bounds = owner_devices + owner_texts
            label_x = (
                max(bound[2] for bound in owner_bounds)
                + clearance_by_level[level["id"]]
                - raw_label_bounds[0]
            )
            owner_center_y = (
                min(bound[1] for bound in owner_bounds)
                + max(bound[3] for bound in owner_bounds)
            ) / 2.0
            label_y = owner_center_y - (
                raw_label_bounds[1] + raw_label_bounds[3]
            ) / 2.0
        layout_label.dxf.insert = (label_x, label_y)
        label_record = {
            "text": label_text,
            "lines": _wrap_label_lines(label_text, label_max_chars),
            "position": [round(label_x, 6), round(label_y, 6)],
            "bounds": list(_entity_bounds(layout_label)),
            "layer": "SLD_TEXT",
            "owner": item_id,
            "owner_pitch_mm": round(label_owner_pitch(level["id"]), 6),
            **_text_orientation(layout_label),
        }
        labels.append(label_record)
        label_bounds = _entity_bounds(layout_label)
        text_record = {
            "owner": item_id,
            "text": _text_content(layout_label),
            "bounds": list(label_bounds),
            "height_mm": _text_height(layout_label),
            "clearance_mm": clearance_by_level[level["id"]],
            "kind": "layout_label",
            **_text_orientation(layout_label),
            **_text_render_metadata(
                layout_label,
                (
                    float(layout_label.dxf.insert.x),
                    float(layout_label.dxf.insert.y),
                ),
            ),
        }
        text_bounds.append(text_record)
        layout_labels.append((layout_label, label_record, text_record))
        transformed_ports = [
            _world(port, insert, angle) for port in geometry.connection_ports
        ]
        selector_devices = [
            device for device in device_records if device["role"].startswith("SELECTOR DS")
        ]
        selector_branch_targets: dict[tuple[Point, Point], str] = {}
        selector_fork_world: Point | None = None
        if mode == "selector_bank" and len(selector_devices) > 1:
            selector_fork_y = _selector_fork_join_y(geometry, local_points)
            selector_branch_targets = _selector_branch_segment_targets(
                geometry,
                local_points,
                selector_fork_y,
                raw_connections,
                insert,
                angle,
            )
            selector_fork_world = _world(
                (0.0, selector_fork_y),
                insert,
                angle,
            )
        elif mode == "selector_bank" and selector_devices:
            local_selector_devices = [
                device
                for device in _device_points(
                    geometry, libraries, (0.0, 0.0), 0.0
                )
                if device["role"].startswith("SELECTOR DS")
            ]
            selector_outer = tuple(
                local_selector_devices[0]["connection_points"][
                    template["selector"]["outer_terminal"]
                ]
            )
            adjacent_segments = [
                (start, end)
                for start, end in _source_segments(geometry)
                if math.isclose(start[0], end[0], abs_tol=_EPSILON)
                and (
                    _close_point(start, selector_outer)
                    or _close_point(end, selector_outer)
                )
            ]
            if len(adjacent_segments) != 1:
                raise LayoutError(
                    f"$.voltage_levels[{level['id']}].{item_id}: "
                    "single selector branch must have one adjacent vertical wire"
                )
            start, end = adjacent_segments[0]
            selector_branch_targets[
                _wire_segment_key(
                    _world(start, insert, angle),
                    _world(end, insert, angle),
                )
            ] = raw_connections[0]["busbar_id"]
        path_devices = [
            item_path
            for item_path in template.get("path", [])
            if item_path.get("kind") == "device"
        ]
        for port_index, (port, target) in enumerate(
            zip(transformed_ports, target_points, strict=False)
        ):
            device_point = port
            if mode == "selector_bank":
                selector = template["selector"]
                if port_index >= len(selector_devices):
                    raise LayoutError(
                        f"$.voltage_levels[{level['id']}].{item_id}: "
                        "selector device is missing from generated geometry"
                    )
                device_point = tuple(
                    selector_devices[port_index]["connection_points"][
                        selector["inner_terminal"]
                    ]
                )
            elif path_devices:
                path_item = path_devices[0 if port_index == 0 else -1]
                terminal = (
                    path_item["inner_terminal"]
                    if port_index == 0
                    else path_item.get("outer_terminal", path_item.get("terminal"))
                )
                matching_devices = [
                    device
                    for device in device_records
                    if device["block"] == path_item["symbol"]
                ]
                device = (
                    matching_devices[0]
                    if port_index == 0 and matching_devices
                    else matching_devices[-1]
                    if matching_devices
                    else None
                )
                if device is None or terminal not in device["connection_points"]:
                    raise LayoutError(
                        f"$.voltage_levels[{level['id']}].{item_id}: "
                        f"cannot resolve named terminal {path_item['id']}.{terminal}"
                    )
                device_point = tuple(device["connection_points"][terminal])
            if mode == "selector_bank":
                route_segments = selector_route_segments_by_port.get(
                    port_index, []
                )
                if route_segments:
                    route_points = [route_segments[0][0]] + [
                        segment[1] for segment in route_segments
                    ]
                    first_wire = len(wires)
                    _route_waypoints(
                        doc,
                        route_points,
                        net_id=(
                            f"bus:{level['id']}:"
                            f"{raw_connections[port_index]['busbar_id']}:"
                            f"{raw_connections[port_index]['section_id']}"
                        ),
                        wires=wires,
                        owner=item_id,
                        linetype=(
                            "SLD_DASHED"
                            if status in {"spare", "future"}
                            else "BYLAYER"
                        ),
                    )
                    for wire in wires[first_wire:]:
                        wire.update(
                            kind="selector_branch",
                            target_busbar_id=raw_connections[port_index][
                                "busbar_id"
                            ],
                        )
            elif entity_kind == "section_link":
                _route(
                    doc,
                    port,
                    target,
                    net_id=(
                        f"bus:{level['id']}:"
                        f"{raw_connections[port_index]['busbar_id']}:"
                        f"{raw_connections[port_index]['section_id']}"
                    ),
                    wires=wires,
                    owner=item_id,
                )
            else:
                _route_to_busbar(
                    doc,
                    port,
                    target,
                    net_id=(
                        f"bus:{level['id']}:"
                        f"{raw_connections[port_index]['busbar_id']}:"
                        f"{raw_connections[port_index]['section_id']}"
                    ),
                    wires=wires,
                    owner=item_id,
                    linetype=(
                        "SLD_DASHED" if status in {"spare", "future"} else "BYLAYER"
                    ),
                )
            connections.append(
                {
                    "entity_id": item_id,
                    "entity_kind": entity_kind,
                    "voltage_level_id": level["id"],
                    "busbar_id": raw_connections[port_index]["busbar_id"],
                    "section_id": raw_connections[port_index]["section_id"],
                    "bus_point": [round(target[0], 6), round(target[1], 6)],
                    "template_port": [round(port[0], 6), round(port[1], 6)],
                    "device_point": [
                        round(device_point[0], 6),
                        round(device_point[1], 6),
                    ],
                    "connected": False,
                }
            )
            target_key = (round(target[0], 6), round(target[1], 6))
            if target_key not in seen_bus_junctions:
                seen_bus_junctions.add(target_key)
                _add_filled_dot(space, target, "SLD_JUNCTIONS", 6.0)
                junctions.append(
                    {
                        "owner": item_id,
                        "position": [target_key[0], target_key[1]],
                        "kind": "bus_connection",
                        "filled": True,
                        "radius_mm": 6.0,
                    }
                )
        for (start, end) in _source_segments(geometry):
            world_start = _world(start, insert, angle)
            world_end = _world(end, insert, angle)
            wire = {
                "net_id": f"internal:{item_id}",
                "start": [round(world_start[0], 6), round(world_start[1], 6)],
                "end": [round(world_end[0], 6), round(world_end[1], 6)],
                "layer": "SLD_WIRES",
                "linetype": (
                    "SLD_DASHED"
                    if status in {"spare", "future"}
                    else "BYLAYER"
                ),
                "owner": item_id,
            }
            target_busbar_id = selector_branch_targets.get(
                _wire_segment_key(world_start, world_end)
            )
            if target_busbar_id is not None:
                wire.update(
                    kind="selector_branch",
                    target_busbar_id=target_busbar_id,
                )
            wires.append(wire)
        for marker in geometry.document.modelspace().query("POINT"):
            marker_world = _world(
                (float(marker.dxf.location.x), float(marker.dxf.location.y)),
                insert,
                angle,
            )
            marker_points.append(
                [round(marker_world[0], 6), round(marker_world[1], 6)]
            )
            if marker.dxf.layer != "SLD_TAPS":
                continue
            junctions.append(
                {
                    "owner": item_id,
                    "position": [round(marker_world[0], 6), round(marker_world[1], 6)],
                    "kind": "tap",
                    "filled": True,
                    "radius_mm": 1.8,
                }
            )
        for tap in geometry.document.modelspace().query("HATCH[layer=='SLD_TAPS']"):
            tap_bounds = _entity_bounds(tap)
            tap_world = _world(
                (
                    (tap_bounds[0] + tap_bounds[2]) / 2.0,
                    (tap_bounds[1] + tap_bounds[3]) / 2.0,
                ),
                insert,
                angle,
            )
            tap_key = [round(tap_world[0], 6), round(tap_world[1], 6)]
            marker_points.append(tap_key)
            junction = {
                "owner": item_id,
                "position": tap_key,
                "kind": "tap",
                "filled": True,
                "radius_mm": 1.8,
            }
            if selector_fork_world and _close_point(tap_world, selector_fork_world):
                junction["role"] = "selector_fork"
            junctions.append(junction)

    layout_label_owners = {
        label_record["owner"] for _, label_record, _ in layout_labels
    }

    # Transformer symbols are single shared devices; bay templates only provide ends.
    bay_items = {
        bay["id"]: (bay, level)
        for _, level in levels
        for bay in level["bays"]
    }
    from cad.symbol_library import connection_points_from_block

    transformer_plans: list[dict[str, Any]] = []
    for transformer_index, transformer in enumerate(model.get("transformers", [])):
        hv_bay, hv_level = bay_items[transformer["hv"]["bay_id"]]
        lv_bay, _lv_level = bay_items[transformer["lv"]["bay_id"]]
        hv_remote = _world(
            bay_geometry[hv_bay["id"]][0].remote_port,
            *placement_transform_by_id[hv_bay["id"]],
        )
        lv_remote = _world(
            bay_geometry[lv_bay["id"]][0].remote_port,
            *placement_transform_by_id[lv_bay["id"]],
        )
        template_set_name = hv_level.get("template_set") or model.get("template_set")
        if not template_set_name:
            raise LayoutError(
                f"$.transformers[{transformer_index}].hv.voltage_level_id: "
                "missing template set"
            )
        template_set = set_cache.get(template_set_name) or load_template_set(
            template_set_name
        )
        template_id = template_set.get("transformer_template_id")
        if not template_id:
            raise LayoutError(
                f"$.transformers[{transformer_index}]: no separate transformer "
                f"template is selected by {template_set_name!r}"
            )
        transformer_template = load_transformer_template(template_id)
        symbol = transformer_template["symbol"]
        library = next(
            (lib for lib in libraries.values() if symbol in lib.blocks), None
        )
        if library is None:
            raise LayoutError(
                f"$.transformers[{transformer_index}].symbol: "
                f"required transformer symbol {symbol!r} is missing"
            )
        symbol_points = {
            point.name: point
            for point in connection_points_from_block(library, symbol)
        }
        terminal_map = transformer_template["terminal_map"]
        local_terminals = {
            side: (
                symbol_points[terminal_map[side]].x_mm,
                symbol_points[terminal_map[side]].y_mm,
            )
            for side in ("hv", "lv")
        }
        desired_x = (
            hv_remote[0]
            - local_terminals["hv"][0]
            + lv_remote[0]
            - local_terminals["lv"][0]
        ) / 2.0
        desired_y = (
            hv_remote[1]
            - local_terminals["hv"][1]
            + lv_remote[1]
            - local_terminals["lv"][1]
        ) / 2.0
        width, height = transformer_dimensions_by_id[transformer["id"]]
        symbol_bounds = _symbol_bounds(libraries, symbol)
        hv_anchor = bay_anchor.get(hv_bay["id"])
        lv_anchor = bay_anchor.get(lv_bay["id"])
        transformer_plans.append(
            {
                "index": transformer_index,
                "transformer": transformer,
                "hv_remote": hv_remote,
                "lv_remote": lv_remote,
                "desired_x": desired_x,
                "x": desired_x,
                "y": desired_y,
                "hv_bay_id": hv_bay["id"],
                "lv_bay_id": lv_bay["id"],
                "local_terminals": local_terminals,
                "symbol": symbol,
                "template": transformer_template,
                "width": width,
                "height": height,
                "symbol_bounds": symbol_bounds,
                "must_align": (
                    hv_anchor is not None
                    and lv_anchor is not None
                    and hv_anchor[1] == lv_anchor[1]
                ),
                "clearance": max(
                    clearance_by_level[hv_level["id"]],
                    clearance_by_level[_bay_level_id[lv_bay["id"]]],
                ),
            }
        )

    placed_transformers: list[dict[str, Any]] = []
    for plan in sorted(
        transformer_plans, key=lambda item: (item["desired_x"], item["index"])
    ):
        required_clearance = max(plan["clearance"], plan["height"] * 0.1)
        candidates = [plan["desired_x"]]
        if not plan["must_align"]:
            search_step = required_clearance
            search_distance = sum(
                item["width"] + item["clearance"]
                for item in transformer_plans
            ) + sum(widths) + section_gap * len(widths)
            max_steps = math.ceil(search_distance / search_step)
            mean_placed_lv_remote_x = (
                sum(other["lv_remote"][0] for other in placed_transformers)
                / len(placed_transformers)
                if placed_transformers
                else plan["lv_remote"][0]
            )
            preferred_direction = (
                -1.0
                if plan["lv_remote"][0] < mean_placed_lv_remote_x
                else 1.0
            )
            candidates.extend(
                plan["desired_x"] + preferred_direction * step * search_step
                for step in range(1, max_steps + 1)
            )
            candidates.extend(
                plan["desired_x"] - preferred_direction * step * search_step
                for step in range(1, max_steps + 1)
            )
        selected_x = next(
            (
                candidate
                for candidate in candidates
                if all(
                    abs(candidate - other["x"])
                    >= (plan["width"] + other["width"]) / 2.0
                    + max(required_clearance, other["clearance"])
                    for other in placed_transformers
                )
            ),
            None,
        )
        if selected_x is None:
            raise LayoutError(
                f"$.transformers[{plan['index']}]: no clear transformer column "
                "fits without moving an aligned transformer"
            )
        plan["x"] = selected_x
        placed_transformers.append(plan)

    transformer_records: list[dict[str, Any]] = []
    for plan in sorted(
        transformer_plans,
        key=lambda item: (
            not item["must_align"],
            -item["x"],
            item["index"],
        ),
    ):
        transformer_index = plan["index"] + 1
        transformer = plan["transformer"]
        hv_bay, _hv_level = bay_items[transformer["hv"]["bay_id"]]
        hv_remote = plan["hv_remote"]
        lv_remote = plan["lv_remote"]
        x = plan["x"]
        y = plan["y"]
        transformer_template = plan["template"]
        symbol = plan["symbol"]
        library = next((lib for lib in libraries.values() if symbol in lib.blocks), None)
        if library is None:
            raise LayoutError(f"Required transformer symbol {symbol!r} is missing")
        transformer_block = f"LAYOUT_TRANSFORMER_{transformer_index:04d}"
        if transformer_block not in doc.blocks:
            importer = Importer(library, doc)
            importer.import_block(symbol, rename=False)
            importer.finalize()
        transformer_instance = doc.blocks.new(transformer_block)
        transformer_instance.add_blockref(
            symbol,
            (0.0, 0.0),
            dxfattribs={"layer": "SLD_DEVICES"},
        )
        terminal_map = transformer_template["terminal_map"]
        symbol_points = {
            point.name: point
            for point in connection_points_from_block(library, symbol)
        }
        insert = (x, y)
        angle = 0.0
        world_terminals = {
            side: _world(
                (symbol_points[terminal_map[side]].x_mm, symbol_points[terminal_map[side]].y_mm),
                insert,
                angle,
            )
            for side in ("hv", "lv")
        }
        space.add_blockref(
            transformer_block,
            insert,
            dxfattribs={"layer": "SLD_DEVICES"},
        )
        transformer_symbol_insert = transformer_instance[0]
        device_bounds.append(
            {
                "owner": transformer["id"],
                "symbol": symbol,
                "bounds": _world_bounds(
                    _entity_bounds(transformer_symbol_insert), insert, angle
                ),
                "connection_points": [],
            }
        )
        device_bounds[-1]["connection_points"] = [
            [round(point[0], 6), round(point[1], 6)]
            for point in world_terminals.values()
        ]
        for side in ("hv", "lv"):
            point = world_terminals[side]
            device_connection_points.append(
                [round(point[0], 6), round(point[1], 6)]
            )
            external_endpoints.append([round(point[0], 6), round(point[1], 6)])
        for side, remote in (("hv", hv_remote), ("lv", lv_remote)):
            terminal = world_terminals[side]
            if _close_point(remote, terminal):
                raise LayoutError(
                    f"$.transformers[{transformer_index - 1}].{side}: "
                    "bay endpoint coincides with transformer terminal"
                )
            if math.isclose(remote[0], terminal[0], abs_tol=_EPSILON):
                candidate_paths = [[remote, terminal]]
            else:
                candidate_paths = [
                    [remote, (terminal[0], remote[1]), terminal],
                    [remote, (remote[0], terminal[1]), terminal],
                ]
                route_level_id = _bay_level_id[
                    plan[f"{side}_bay_id"]
                ]
                track_pitch = max(
                    plan["clearance"],
                    breaker_height_by_level[route_level_id] * 0.25,
                )
                max_escape = (
                    sum(widths)
                    + section_gap * len(widths)
                    + sum(item["width"] for item in transformer_plans)
                )
                for step in range(
                    1, math.ceil(max_escape / track_pitch) + 1
                ):
                    for direction in (-1.0, 1.0):
                        escape_x = remote[0] + direction * step * track_pitch
                        candidate_paths.append(
                            [
                                remote,
                                (escape_x, remote[1]),
                                (escape_x, terminal[1]),
                                terminal,
                            ]
                        )
                track_center = (remote[1] + terminal[1]) / 2.0
                for track_index in range(
                    1, max(2 * len(transformer_plans) + 2, 17)
                ):
                    for direction in (1.0, -1.0):
                        track_y = (
                            track_center
                            + direction * track_index * track_pitch
                        )
                        candidate_paths.append(
                            [
                                remote,
                                (remote[0], track_y),
                                (terminal[0], track_y),
                                terminal,
                            ]
                        )
            selected_path = None
            routing_obstacles: set[str] = set()
            for candidate_path in candidate_paths:
                points = [
                    (round(float(point[0]), 6), round(float(point[1]), 6))
                    for index, point in enumerate(candidate_path)
                    if index == 0
                    or not _close_point(point, candidate_path[index - 1])
                ]
                candidate_wires = [
                    {
                        "net_id": f"transformer:{transformer['id']}:{side}",
                        "start": list(start),
                        "end": list(end),
                        "layer": "SLD_WIRES",
                        "owner": transformer["id"],
                    }
                    for start, end in zip(points, points[1:])
                ]
                if not candidate_wires:
                    continue
                overlap = _find_collinear_wire_overlap(
                    wires, candidate_wires
                )
                if overlap is not None:
                    candidate_wire, overlapping_wire = overlap
                    routing_obstacles.add(
                        f"wire {overlapping_wire.get('net_id')} "
                        f"owned by {overlapping_wire.get('owner')}: "
                        f"{overlapping_wire['start']}->{overlapping_wire['end']} "
                        f"overlaps candidate "
                        f"{candidate_wire['start']}->{candidate_wire['end']}"
                    )
                    continue
                if _candidate_wire_crosses_existing(wires, candidate_wires):
                    routing_obstacles.add("an existing orthogonal wire crossing")
                    continue
                blocked = False
                for candidate in candidate_wires:
                    start, end = tuple(candidate["start"]), tuple(candidate["end"])
                    crossed_device = next(
                        (
                            bound
                            for bound in device_bounds
                            if bound["owner"] != transformer["id"]
                            and _line_crosses_box(start, end, bound["bounds"])
                        ),
                        None,
                    )
                    if crossed_device is not None:
                        routing_obstacles.add(
                            f"device {crossed_device['owner']} "
                            f"({crossed_device.get('symbol', 'unknown')})"
                        )
                        blocked = True
                        break
                    crossed_text = next(
                        (
                            bound
                            for bound in text_bounds
                            if not (
                                bound.get("kind") == "layout_label"
                                and bound.get("owner") in layout_label_owners
                            )
                            and _line_crosses_box(start, end, bound["bounds"])
                        ),
                        None,
                    )
                    if crossed_text is not None:
                        routing_obstacles.add(
                            f"text {crossed_text['text']!r} "
                            f"owned by {crossed_text['owner']}"
                        )
                        blocked = True
                        break
                    if any(
                        other["transformer"]["id"] != transformer["id"]
                        and _line_crosses_box(
                            start,
                            end,
                            (
                                other["x"] + other["symbol_bounds"][0],
                                other["y"] + other["symbol_bounds"][1],
                                other["x"] + other["symbol_bounds"][2],
                                other["y"] + other["symbol_bounds"][3],
                            ),
                        )
                        for other in transformer_plans
                    ):
                        blocked = True
                        break
                if not blocked:
                    selected_path = points
                    break
            if selected_path is None:
                message = (
                    f"$.transformers[{transformer_index - 1}].{side}: "
                    "cannot route to the transformer terminal without crossing "
                    "a device, label, or overlapping wire"
                    + (
                        f"; obstacles: {', '.join(sorted(routing_obstacles))}"
                        if routing_obstacles
                        else ""
                    )
                )
                if routing_obstacles and all(
                    obstacle.startswith("text ")
                    for obstacle in routing_obstacles
                ):
                    raise _ScaleDependentLayoutError(message)
                raise LayoutError(message)
            _route_waypoints(
                doc,
                selected_path,
                net_id=f"transformer:{transformer['id']}:{side}",
                wires=wires,
                owner=transformer["id"],
            )
        connections.extend(
            [
                {
                    "entity_id": transformer["id"],
                    "entity_kind": "transformer",
                    "connection": "hv",
                    "bus_point": [round(hv_remote[0], 6), round(hv_remote[1], 6)],
                    "device_point": [
                        round(world_terminals["hv"][0], 6),
                        round(world_terminals["hv"][1], 6),
                    ],
                    "connected": False,
                },
                {
                    "entity_id": transformer["id"],
                    "entity_kind": "transformer",
                    "connection": "lv",
                    "bus_point": [round(lv_remote[0], 6), round(lv_remote[1], 6)],
                    "device_point": [
                        round(world_terminals["lv"][0], 6),
                        round(world_terminals["lv"][1], 6),
                    ],
                    "connected": False,
                },
            ]
        )
        transformer_label_text = transformer.get("name") or transformer["id"]
        transformer_label_height = text_height_model_mm
        clearance = plan["clearance"]
        transformer_bounds = device_bounds[-1]["bounds"]
        transformer_owner_pitch = max(
            label_owner_pitch(transformer["hv"]["voltage_level_id"]),
            label_owner_pitch(transformer["lv"]["voltage_level_id"]),
        )
        max_label_distance = (
            transformer_owner_pitch * _LABEL_OWNER_MAX_DISTANCE_PITCHES
        )
        label_x = transformer_bounds[2] + clearance
        label_y = y - transformer_label_height / 2.0
        transformer_label = _add_wrapped_text(
            space,
            transformer_label_text,
            {
                "layer": "SLD_TEXT",
                "height": transformer_label_height,
                "insert": (label_x, label_y),
            },
            max_chars=label_max_chars,
        )
        selected_label = None
        for candidate_insert, _candidate_bounds, _distance in (
            _label_candidate_positions(
                transformer_label,
                transformer_bounds,
                max_label_distance,
                clearance,
            )
        ):
            transformer_label.dxf.insert = candidate_insert
            current_bounds = _entity_bounds(transformer_label)
            overlaps_device = any(
                bound["owner"] != transformer["id"]
                and _boxes_overlap(current_bounds, bound["bounds"])
                for bound in device_bounds
            )
            overlaps_planned_transformer = any(
                other["transformer"]["id"] != transformer["id"]
                and _boxes_overlap(
                    current_bounds,
                    (
                        other["x"] + other["symbol_bounds"][0],
                        other["y"] + other["symbol_bounds"][1],
                        other["x"] + other["symbol_bounds"][2],
                        other["y"] + other["symbol_bounds"][3],
                    ),
                )
                for other in transformer_plans
            )
            overlaps_text = any(
                not (
                    bound.get("kind") == "layout_label"
                    and bound.get("owner") in layout_label_owners
                )
                and _boxes_overlap(current_bounds, bound["bounds"])
                for bound in text_bounds
            )
            crosses_wire = any(
                _line_crosses_box(
                    tuple(wire["start"]),
                    tuple(wire["end"]),
                    current_bounds,
                )
                for wire in wires
            )
            if not (
                overlaps_device
                or overlaps_planned_transformer
                or overlaps_text
                or crosses_wire
            ):
                selected_label = candidate_insert
                break
        if selected_label is None:
            raise LayoutError(
                f"$.transformers[{transformer_index - 1}].name: "
                "could not place label without overlap within one bay pitch"
            )
        label_x, label_y = selected_label
        transformer_label.dxf.insert = selected_label
        label_bounds = _entity_bounds(transformer_label)
        labels.append(
            {
                "text": transformer_label_text,
                "lines": _wrap_label_lines(
                    transformer_label_text, label_max_chars
                ),
                "position": [round(label_x, 6), round(label_y, 6)],
                "bounds": list(label_bounds),
                "layer": "SLD_TEXT",
                "owner": transformer["id"],
                "owner_pitch_mm": round(transformer_owner_pitch, 6),
                **_text_orientation(transformer_label),
            }
        )
        text_bounds.append(
            {
                "owner": transformer["id"],
                "text": _text_content(transformer_label),
                "bounds": list(label_bounds),
                "height_mm": _text_height(transformer_label),
                "clearance_mm": clearance,
                "kind": "layout_label",
                **_text_orientation(transformer_label),
                **_text_render_metadata(
                    transformer_label,
                    (
                        float(transformer_label.dxf.insert.x),
                        float(transformer_label.dxf.insert.y),
                    ),
                ),
            }
        )
        transformer_records.append(
            {
                "id": transformer["id"],
                "block_name": transformer_block,
                "name": transformer.get("name") or transformer["id"],
                "symbol": symbol,
                "position": [round(x, 6), round(y, 6)],
                "rotation": angle,
                "voltage_levels": {
                    "hv": transformer["hv"]["voltage_level_id"],
                    "lv": transformer["lv"]["voltage_level_id"],
                },
                "connection_points": {
                    side: [round(point[0], 6), round(point[1], 6)]
                    for side, point in world_terminals.items()
                },
                "rating_mva": transformer.get("rating_mva"),
                "same_section_column": plan["must_align"],
            }
        )

    placed_label_bounds: list[list[float]] = []
    static_text_bounds = [
        item["bounds"]
        for item in text_bounds
        if not (
            item.get("kind") == "layout_label"
            and item.get("owner") in layout_label_owners
        )
    ]
    for label, label_record, text_record in layout_labels:
        owner = label_record["owner"]
        owner_bounds = _owner_bounds(
            {
                "device_bounds": device_bounds,
                "text_bounds": text_bounds,
                "wires": wires,
            },
            owner,
        )
        if owner_bounds is None:
            raise LayoutError(
                f"$.labels[{owner}]: owner has no device or template-text bounds"
            )
        max_distance = (
            label_record["owner_pitch_mm"]
            * _LABEL_OWNER_MAX_DISTANCE_PITCHES
        )
        placed = False
        for insert, candidate_bounds, distance in _label_candidate_positions(
            label,
            owner_bounds,
            max_distance,
            text_record["clearance_mm"],
        ):
            label.dxf.insert = insert
            current_bounds = _entity_bounds(label)
            if distance > max_distance + _EPSILON:
                continue
            if any(
                _boxes_overlap(current_bounds, bound["bounds"])
                for bound in device_bounds
            ) or any(
                _boxes_overlap(current_bounds, bounds)
                for bounds in static_text_bounds + placed_label_bounds
            ) or any(
                _line_crosses_box(
                    tuple(wire["start"]),
                    tuple(wire["end"]),
                    [
                        current_bounds[0] - 10.0,
                        current_bounds[1] - 10.0,
                        current_bounds[2] + 10.0,
                        current_bounds[3] + 10.0,
                    ],
                )
                for wire in wires
            ):
                continue
            label_record["position"] = [
                round(float(label.dxf.insert.x), 6),
                round(float(label.dxf.insert.y), 6),
            ]
            label_record["bounds"] = list(current_bounds)
            text_record["bounds"] = list(current_bounds)
            text_record["insert"] = [
                round(float(label.dxf.insert.x), 6),
                round(float(label.dxf.insert.y), 6),
            ]
            placed_label_bounds.append(list(current_bounds))
            placed = True
            break
        if not placed:
            raise _ScaleDependentLayoutError(
                f"$.labels[{owner}]: no collision-free position exists within "
                f"{max_distance:.3f} mm (one owner-level bay pitch)"
            )

    current_geometry_x = [
        coordinate
        for wire in wires
        for point in (wire["start"], wire["end"])
        for coordinate in (point[0],)
    ] + [bound["bounds"][0] for bound in device_bounds + text_bounds]
    current_geometry_top = [
        coordinate
        for wire in wires
        for point in (wire["start"], wire["end"])
        for coordinate in (point[1],)
    ] + [bound["bounds"][3] for bound in device_bounds + text_bounds]
    draft_height = text_height_model_mm
    draft_insert = (
        min(current_geometry_x, default=0.0),
        max(current_geometry_top, default=global_top)
        + max(clearance_by_level.values(), default=0.0),
    )
    draft_text = space.add_text(
        "DRAFT",
        dxfattribs={
            "layer": "SLD_TBD",
            "height": draft_height,
            "insert": draft_insert,
        },
    )
    station_owner_pitch = max(
        (
            pitch
            for pitch in bay_slot_pitches.values()
        ),
        default=max(
            (
                height * _SPACING_TARGETS["bay_column_pitch"]
                for height in breaker_height_by_level.values()
            ),
            default=0.0,
        ),
    )
    draft_bounds = list(_entity_bounds(draft_text))
    labels.append(
        {
            "text": "DRAFT",
            "position": [round(draft_insert[0], 6), round(draft_insert[1], 6)],
            "bounds": draft_bounds,
            "layer": "SLD_TBD",
            "owner": "station",
            "owner_pitch_mm": round(station_owner_pitch, 6),
            **_text_orientation(draft_text),
        }
    )
    text_bounds.append(
        {
            "owner": "station",
            "text": "DRAFT",
            "bounds": draft_bounds,
            "height_mm": _text_height(draft_text),
            "kind": "layout_label",
            **_text_orientation(draft_text),
            **_text_render_metadata(draft_text, draft_insert),
        }
    )

    wires = _merge_collinear_wires(wires)
    if not device_captions:
        _add_selector_captions(
            space,
            device_bounds,
            text_bounds,
            wires,
            text_height_mm=text_height_model_mm,
            label_max_chars=label_max_chars,
        )
    layout_data = {
        "schema_version": 2,
        "units": "mm",
        "station_name": model.get("name") or "DRAFT",
        "scale": _format_scale(scale_denominator),
        "scale_denominator": scale_denominator,
        "scale_explicit": scale_explicit,
        "compact_spacing": compact_spacing,
        "text_height_paper_mm": round(float(text_height_paper_mm), 6),
        "text_height_model_mm": round(text_height_model_mm, 6),
        "label_max_chars": label_max_chars,
        "device_captions": device_captions,
        "usable_area_mm": [
            round(float(usable_area_mm[0]), 6),
            round(float(usable_area_mm[1]), 6),
        ],
        "voltage_level_order": [level["id"] for _, level in levels],
        "level_directions": direction_by_level,
        "reordering": {
            "changed": bool(bay_order_changes),
            "items": bay_order_changes,
        },
        "positions": {
            "voltage_levels": {
                level["id"]: {"top_y": round(level_y[level["id"]], 6)}
                for _, level in levels
            },
            "sections": {
                f"{level['id']}:{busbar['id']}:{section['id']}": [
                    round(points_by_section[(level["id"], busbar["id"], section["id"])][0], 6),
                    round(points_by_section[(level["id"], busbar["id"], section["id"])][1], 6),
                ]
                for _, level in levels
                for busbar in level["busbars"]
                for section in busbar["sections"]
            },
            "bay_slot_spacing_mm": {
                f"{level_id}:section-index-{section_index + 1}": round(pitch, 6)
                for (level_id, section_index), pitch in bay_slot_pitches.items()
            },
            "bay_slot_offsets_mm": {
                bay_id: round(offset, 6)
                for bay_id, offset in bay_slot_offsets.items()
            },
            "bay_slot_spacing": {
                f"{level_id}:section-index-{section_index + 1}": bay_pitch_records[
                    (level_id, section_index)
                ]
                for (level_id, section_index) in bay_slot_pitches
            },
            "column_width_contributors": column_width_contributors,
            "column_width_breakdown_mm": column_width_breakdown_mm,
            "breaker_height_by_level_mm": {
                level_id: round(height, 6)
                for level_id, height in breaker_height_by_level.items()
            },
            "busbar_spacing": busbar_spacing_records,
            "bay_height_spacing": bay_height_spacing_records,
            "level_gap_spacing": {
                f"{levels[index][1]['id']}:{levels[index + 1][1]['id']}": record
                for index, record in enumerate(level_gap_records)
            },
            "section_gap_mm": round(section_gap, 6),
            "section_gap_fit_required_mm": round(
                max(section_link_span, section_link_connection_span)
                + 2.0 * station_clearance,
                6,
            ),
        },
        "busbars": busbar_data,
        "device_placements": placements,
        "transformers": transformer_records,
        "wires": wires,
        "connections": connections,
        "junctions": junctions,
        "labels": labels,
        "device_connection_points": device_connection_points,
        "external_endpoints": external_endpoints,
        "marker_points": marker_points,
        "device_bounds": device_bounds,
        "text_bounds": text_bounds,
        "template_entities": _template_render_entities(
            {
                "device_placements": placements,
            },
            doc,
        ),
        "model_counts": {
            "voltage_levels": len(model["voltage_levels"]),
            "busbars": sum(len(level["busbars"]) for level in model["voltage_levels"]),
            "bays": sum(len(level["bays"]) for level in model["voltage_levels"]),
            "section_links": sum(
                len(level.get("section_links", [])) for level in model["voltage_levels"]
            ),
            "transformers": len(model.get("transformers", [])),
        },
    }
    split_points = [
        tuple(point)
        for point in device_connection_points + external_endpoints + marker_points
    ] + [
        tuple(connection[key])
        for connection in connections
        for key in ("bus_point", "device_point")
    ]
    final_graph = _graph_components(wires, split_points)
    for connection in connections:
        connection["connected"] = _reachable(
            final_graph,
            tuple(connection["bus_point"]),
            tuple(connection["device_point"]),
        )
    checks = validate_layout_data(layout_data)
    layout_data["checks"] = {
        key: value["passed"] for key, value in checks.items()
    }
    quality_result = checks["quality_metrics"]["metrics"]
    for key in (
        "drawing_bounds_mm",
        "drawing_content_bounds_mm",
        "drawing_margin_mm",
    ):
        if key in quality_result:
            layout_data[key] = quality_result[key]
    report_errors = [
        f"{check_name}: {error}"
        for check_name, result in checks.items()
        for error in result.get("errors", [])
    ]
    report_warnings = []
    if checks["quality_metrics"]["metrics"].get(
        "breaker_symbol_paper_warning", False
    ):
        report_warnings.append(
            "explicit scale prints a circuit-breaker symbol below 4.0 mm on paper"
        )
    report = {
        "schema_version": 1,
        "status": "passed" if all(item["passed"] for item in checks.values()) else "failed",
        "checks": checks,
        "errors": report_errors,
        "warnings": report_warnings,
        "quality_metrics": checks["quality_metrics"]["metrics"],
        "summary": {
            "voltage_levels": len(model["voltage_levels"]),
            "busbars": len(busbar_data),
            "bays": sum(len(level["bays"]) for level in model["voltage_levels"]),
            "section_links": sum(
                len(level.get("section_links", [])) for level in model["voltage_levels"]
            ),
            "transformers": len(transformer_records),
            "device_inserts": sum(len(item["devices"]) for item in placements)
            + len(transformer_records),
            "wires": len(wires),
            "model_connections": len(connections),
        },
        "level_directions": direction_by_level,
        "reordering": layout_data["reordering"],
    }
    return layout_data, doc, report


def build_layout(
    model: dict[str, Any],
    station_model_path: str | Path,
    *,
    usable_area_mm: tuple[float, float] = _DEFAULT_USABLE_AREA_MM,
    scale: str = "auto",
    sheet_fit: str = "enforce",
    text_height_paper_mm: float = _DEFAULT_TEXT_PAPER_HEIGHT_MM,
    label_max_chars: int = _DEFAULT_LABEL_MAX_CHARS,
    device_captions: bool = False,
) -> tuple[dict[str, Any], ezdxf.EzDxf, dict[str, Any]]:
    """Build at the largest fitting standard scale, or at an explicit scale."""
    if not isinstance(scale, str):
        raise LayoutError("--scale: expected 'auto' or a standard 1:n scale")
    if not isinstance(sheet_fit, str) or sheet_fit not in {"enforce", "report"}:
        raise LayoutError("--sheet-fit: expected 'enforce' or 'report'")
    if not isinstance(device_captions, bool):
        raise LayoutError("--device-captions: expected a boolean value")
    explicit_denominator = _parse_scale(scale)
    candidates = (
        [explicit_denominator]
        if explicit_denominator is not None
        else list(_SUPPORTED_SCALE_DENOMINATORS)
    )
    last_result = None
    first_sheet_fit_result = None
    last_layout_error: LayoutError | None = None
    for denominator in candidates:
        try:
            layout_data, doc, report = _build_layout_at_scale(
                model,
                station_model_path,
                usable_area_mm=usable_area_mm,
                scale_denominator=denominator,
                text_height_paper_mm=text_height_paper_mm,
                label_max_chars=label_max_chars,
                device_captions=device_captions,
                scale_explicit=explicit_denominator is not None,
                compact_spacing=False,
            )
        except _ScaleDependentLayoutError as exc:
            if explicit_denominator is not None:
                raise
            last_layout_error = exc
            continue
        if not report["checks"].get("sheet_fit", {}).get("passed", False):
            try:
                layout_data, doc, report = _build_layout_at_scale(
                    model,
                    station_model_path,
                    usable_area_mm=usable_area_mm,
                    scale_denominator=denominator,
                    text_height_paper_mm=text_height_paper_mm,
                    label_max_chars=label_max_chars,
                    device_captions=device_captions,
                    scale_explicit=explicit_denominator is not None,
                    compact_spacing=True,
                )
            except _ScaleDependentLayoutError as exc:
                if explicit_denominator is not None:
                    raise
                last_layout_error = exc
                continue
        last_result = layout_data, doc, report
        checks = report["checks"]
        if explicit_denominator is not None:
            return _apply_sheet_fit_mode(*last_result, sheet_fit)
        if (
            first_sheet_fit_result is None
            and checks.get("sheet_fit", {}).get("passed", False)
        ):
            first_sheet_fit_result = last_result
        if all(result["passed"] for result in checks.values()):
            return _apply_sheet_fit_mode(*last_result, sheet_fit)
    if last_result is None:
        detail = f": {last_layout_error}" if last_layout_error else ""
        raise LayoutError(
            "sheet is too small for this station at every supported standard scale"
            f"{detail}"
        )
    assert last_result is not None
    return _apply_sheet_fit_mode(
        *(first_sheet_fit_result or last_result),
        sheet_fit,
    )


def _apply_sheet_fit_mode(
    layout_data: dict[str, Any],
    _doc: ezdxf.EzDxf,
    report: dict[str, Any],
    mode: str,
) -> tuple[dict[str, Any], ezdxf.EzDxf, dict[str, Any]]:
    report["sheet_fit_mode"] = mode
    if mode == "enforce":
        return layout_data, _doc, report

    metrics = report["quality_metrics"]
    required_width, required_height = metrics["drawing_size_on_paper_mm"]
    usable_width, usable_height = metrics["usable_area_mm"]
    shortfall = [
        round(max(0.0, required_width - usable_width), 6),
        round(max(0.0, required_height - usable_height), 6),
    ]
    sheet_fit = report["checks"]["sheet_fit"]
    sheet_fit.update(
        {
            "required_size_on_paper_mm": metrics["drawing_size_on_paper_mm"],
            "usable_area_mm": metrics["usable_area_mm"],
            "shortfall_mm": shortfall,
            "selected_scale": metrics["selected_scale"],
        }
    )
    if not metrics["sheet_fits"]:
        fit_errors = list(sheet_fit["errors"])
        warning = (
            f"{fit_errors[0]}; shortfall is "
            f"{shortfall[0]:.1f} × {shortfall[1]:.1f} mm"
            if fit_errors
            else (
                f"drawing does not fit at {metrics['selected_scale']}; "
                f"shortfall is {shortfall[0]:.1f} × {shortfall[1]:.1f} mm"
            )
        )
        sheet_fit["errors"] = []
        sheet_fit["warnings"] = [warning]
        sheet_fit["passed"] = True
        report["warnings"].append(warning)
        report["errors"] = [
            f"{check_name}: {error}"
            for check_name, result in report["checks"].items()
            for error in result.get("errors", [])
        ]
        report["status"] = (
            "passed"
            if all(result["passed"] for result in report["checks"].values())
            else "failed"
        )
        layout_data["checks"]["sheet_fit"] = True
    return layout_data, _doc, report


def generate_layout(
    station_model_path: str | Path,
    output_dir: str | Path,
    *,
    debug_draw: bool = False,
    usable_area_mm: tuple[float, float] = _DEFAULT_USABLE_AREA_MM,
    scale: str = "auto",
    sheet_fit: str = "enforce",
    text_height_paper_mm: float = _DEFAULT_TEXT_PAPER_HEIGHT_MM,
    label_max_chars: int = _DEFAULT_LABEL_MAX_CHARS,
    device_captions: bool = False,
) -> tuple[Path, Path, Path]:
    """Write deterministic layout JSON, SVG, and validation report."""
    model_path = Path(station_model_path)
    model = load_station_model(model_path)
    layout_data, doc, report = build_layout(
        model,
        model_path,
        usable_area_mm=usable_area_mm,
        scale=scale,
        sheet_fit=sheet_fit,
        text_height_paper_mm=text_height_paper_mm,
        label_max_chars=label_max_chars,
        device_captions=device_captions,
    )
    if debug_draw:
        report["debug_draw"] = True
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    json_path = output / "layout.json"
    svg_path = output / "layout-preview.svg"
    report_path = output / "layout-report.json"
    json_path.write_text(
        json.dumps(layout_data, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )
    svg_path.write_text(
        _render_svg(
            doc,
            report["quality_metrics"].get("drawing_margin_mm", 20.0),
        ),
        encoding="utf-8",
    )
    report_path.write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )
    if report["status"] != "passed":
        raise LayoutError(
            f"Layout validation failed; see {report_path}:\n"
            + "\n".join(report["errors"])
        )
    return json_path, svg_path, report_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build deterministic layout.json and SVG from a station model."
    )
    parser.add_argument("station_model", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--debug-draw",
        action="store_true",
        help="retain the drawing, SVG, and report when validation checks fail",
    )
    parser.add_argument(
        "--usable-width-mm",
        type=float,
        default=_DEFAULT_USABLE_AREA_MM[0],
        help="usable sheet width in mm (default: 654)",
    )
    parser.add_argument(
        "--usable-height-mm",
        type=float,
        default=_DEFAULT_USABLE_AREA_MM[1],
        help="usable sheet height in mm (default: 558)",
    )
    parser.add_argument(
        "--scale",
        default="auto",
        help="auto or a standard scale up to 1:10 (default: auto)",
    )
    parser.add_argument(
        "--sheet-fit",
        choices=("enforce", "report"),
        default="enforce",
        help="fail when the drawing does not fit, or report the shortfall",
    )
    parser.add_argument(
        "--text-height-paper-mm",
        type=float,
        default=_DEFAULT_TEXT_PAPER_HEIGHT_MM,
    help="text height on paper in mm (default: 2.0)",
    )
    parser.add_argument(
        "--label-max-chars",
        type=int,
        default=_DEFAULT_LABEL_MAX_CHARS,
        help="maximum characters per wrapped label line (default: 10)",
    )
    parser.add_argument(
        "--device-captions",
        action="store_true",
        help="draw device role captions alongside bay labels",
    )
    args = parser.parse_args(argv)
    try:
        json_path, svg_path, report_path = generate_layout(
            args.station_model,
            args.out,
            debug_draw=args.debug_draw,
            usable_area_mm=(args.usable_width_mm, args.usable_height_mm),
            scale=args.scale,
            sheet_fit=args.sheet_fit,
            text_height_paper_mm=args.text_height_paper_mm,
            label_max_chars=args.label_max_chars,
            device_captions=args.device_captions,
        )
    except (StationModelError, BayTemplateError, LayoutError, OSError, ezdxf.DXFError) as exc:
        print(f"Layout failed: {exc}", file=sys.stderr)
        return 1
    print(f"Layout JSON: {json_path}")
    print(f"Preview SVG: {svg_path}")
    print(f"Layout report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
