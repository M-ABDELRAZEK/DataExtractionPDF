"""Create a deterministic, topology-preserving station layout preview."""
from __future__ import annotations

import argparse
from collections import defaultdict
from functools import lru_cache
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
    load_transformer_template,
    load_project_profile,
    load_template_set,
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
_SPACING_TOLERANCE = 0.30
_SPACING_CLEARANCE_RATIO = 0.05
_BAY_WIRE_LENGTH_LIMIT_BREAKER_HEIGHTS = 100.0
_MAX_FOOTPRINT_EMPTY_SPACE_RATIO = 0.85
_DEFAULT_USABLE_AREA_MM = (654.0, 558.0)


@lru_cache(maxsize=4096)
def _label_width(text: str) -> float:
    doc = ezdxf.new("R2018")
    entity = doc.modelspace().add_text(
        text,
        dxfattribs={"height": 6.0, "insert": (0.0, 0.0)},
    )
    bounds = bbox.extents([entity])
    return max(0.0, float(bounds.extmax.x - bounds.extmin.x))


class LayoutError(ValueError):
    """Station layout or geometry validation error with a field path."""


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
        lane = end[1] + 120.0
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


def _route_waypoints(
    doc: ezdxf.EzDxf,
    points: list[Point],
    *,
    net_id: str,
    wires: list[dict[str, Any]],
    owner: str,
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


def _device_points(
    geometry: TemplateGeometry,
    libraries: dict[str, ezdxf.EzDxf],
    insert: Point,
    angle: float,
) -> list[dict[str, Any]]:
    from cad.bay_templates import ROLE_LABEL_APPID
    from cad.symbol_library import connection_points_from_block

    labels = {}
    for label in geometry.document.modelspace().query("TEXT[layer=='SLD_DEVICE_LABEL']"):
        data = label.get_xdata(ROLE_LABEL_APPID)
        if data and data[0].code == 1000:
            labels[data[0].value] = label.dxf.text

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
        devices.append(
            {
                "block": symbol,
                "role": labels.get(entity.dxf.handle, ""),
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
    entities = list(space.query("INSERT")) + list(space.query("TEXT"))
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
            float(entity.dxf.height)
            for geometry in geometries
            for entity in geometry.document.modelspace().query("TEXT")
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
    field_path: str,
) -> None:
    space = geometry.document.modelspace()
    devices = list(space.query("INSERT"))
    labels = list(space.query("TEXT"))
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
    ]
    for label in labels:
        for _attempt in range(
            len(existing_devices)
            + len(existing_texts)
            + len(existing_wires)
            + len(own_device_bounds)
            + len(labels)
            + 1
        ):
            bounds = _world_bounds(_entity_bounds(label), insert, angle)
            other_texts = [
                _world_bounds(_entity_bounds(other), insert, angle)
                for other in labels
                if other is not label
            ]
            collisions = [
                item["bounds"] for item in existing_devices
            ] + own_device_bounds + [
                item["bounds"] for item in existing_texts
            ] + other_texts
            collisions = [
                other for other in collisions if _boxes_overlap(bounds, other)
            ]
            for wire in existing_wires:
                if _line_crosses_box(
                    tuple(wire["start"]), tuple(wire["end"]), bounds
                ):
                    collisions.append(
                        [
                            min(wire["start"][0], wire["end"][0]) - 10.0,
                            min(wire["start"][1], wire["end"][1]) - 10.0,
                            max(wire["start"][0], wire["end"][0]) + 10.0,
                            max(wire["start"][1], wire["end"][1]) + 10.0,
                        ]
                    )
            for start, end in own_wire_segments:
                if _line_crosses_box(start, end, bounds):
                    collisions.append(
                        [
                            min(start[0], end[0]) - 10.0,
                            min(start[1], end[1]) - 10.0,
                            max(start[0], end[0]) + 10.0,
                            max(start[1], end[1]) + 10.0,
                        ]
                    )
            if not collisions:
                break
            world_shift = max(
                other[2] - bounds[0] + clearance_mm
                for other in collisions
            )
            local_shift = _inverse((world_shift, 0.0), angle)
            label.dxf.insert = (
                label.dxf.insert.x + local_shift[0],
                label.dxf.insert.y + local_shift[1],
            )
        else:
            raise LayoutError(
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


def _render_svg(doc: ezdxf.EzDxf) -> str:
    backend = SVGBackend()
    Frontend(RenderContext(doc), backend).draw_layout(doc.modelspace())
    extents = bbox.extents(doc.modelspace())
    if not extents.has_data:
        width = height = 1.0
    else:
        padding = max(
            20.0,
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
    record: dict[str, float],
) -> None:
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
    quality_errors = []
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
    for bay_id, length in quality_metrics["per_bay_wire_length_mm"].items():
        placement = next(
            (
                item
                for item in layout_data.get("device_placements", [])
                if item["id"] == bay_id
            ),
            None,
        )
        if placement is None:
            continue
        breaker_height = layout_data["positions"]["breaker_height_by_level_mm"][
            placement["voltage_level_id"]
        ]
        if length > breaker_height * _BAY_WIRE_LENGTH_LIMIT_BREAKER_HEIGHTS:
            quality_errors.append(
                f"{bay_id}: wire length {length:.3f} mm exceeds "
                f"{_BAY_WIRE_LENGTH_LIMIT_BREAKER_HEIGHTS:g} breaker heights"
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
        "quality_metrics": {
            "metrics": quality_metrics,
            "errors": quality_errors,
            "passed": not quality_errors,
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


def _merge_collinear_wires(wires: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for wire in wires:
        x1, y1 = wire["start"]
        x2, y2 = wire["end"]
        if math.isclose(y1, y2, abs_tol=_EPSILON):
            key = (
                wire["net_id"],
                wire["layer"],
                "h",
                round(y1, 6),
                wire.get("linetype", "BYLAYER"),
            )
        else:
            key = (
                wire["net_id"],
                wire["layer"],
                "v",
                round(x1, 6),
                wire.get("linetype", "BYLAYER"),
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
    net_id, layer, orientation, coordinate, linetype = key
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


def _quality_metrics(
    layout_data: dict[str, Any],
    usable_area_mm: tuple[float, float] = _DEFAULT_USABLE_AREA_MM,
) -> dict[str, Any]:
    wires = layout_data.get("wires", [])
    bounds = [
        item["bounds"]
        for item in layout_data.get("device_bounds", [])
        + layout_data.get("text_bounds", [])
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
        drawing_bounds = [
            min(coordinates[0::2]),
            min(coordinates[1::2]),
            max(coordinates[0::2]),
            max(coordinates[1::2]),
        ]
        drawing_area = max(0.0, drawing_bounds[2] - drawing_bounds[0]) * max(
            0.0, drawing_bounds[3] - drawing_bounds[1]
        )
    else:
        drawing_area = 0.0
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
        1.0 - _rectangle_union_area(bounds) / drawing_area if drawing_area else 1.0
    )
    drawing_width = (
        max(0.0, drawing_bounds[2] - drawing_bounds[0]) if coordinates else 0.0
    )
    drawing_height = (
        max(0.0, drawing_bounds[3] - drawing_bounds[1]) if coordinates else 0.0
    )
    usable_width, usable_height = usable_area_mm
    fit_scale_factor = min(
        usable_width / drawing_width if drawing_width else 1.0,
        usable_height / drawing_height if drawing_height else 1.0,
    )
    standard_denominators = (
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
    fitting_denominator = next(
        (
            denominator
            for denominator in standard_denominators
            if 1.0 / denominator <= fit_scale_factor + _EPSILON
        ),
        standard_denominators[-1],
    )
    text_heights = [
        float(item["height_mm"])
        for item in layout_data.get("text_bounds", [])
        if float(item.get("height_mm", 0.0)) > 0.0
    ]
    smallest_text_height = min(text_heights, default=0.0)
    smallest_text_paper_height = smallest_text_height / fitting_denominator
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
    for placement in layout_data.get("device_placements", []):
        if placement.get("kind") != "bay":
            continue
        per_bay_wire_length[placement["id"]] = round(
            sum(
                math.hypot(
                    wire["end"][0] - wire["start"][0],
                    wire["end"][1] - wire["start"][1],
                )
                for wire in wires
                if wire.get("owner") == placement["id"]
            ),
            6,
        )
    return {
        "drawing_bounds_mm": (
            [round(value, 6) for value in drawing_bounds] if coordinates else None
        ),
        "drawing_width_mm": round(drawing_width, 6),
        "drawing_height_mm": round(drawing_height, 6),
        "usable_area_mm": [round(usable_width, 6), round(usable_height, 6)],
        "fit_scale_factor": round(fit_scale_factor, 9),
        "nearest_standard_scale": f"1:{fitting_denominator:g}",
        "nearest_standard_scale_factor": round(1.0 / fitting_denominator, 9),
        "smallest_text_height_mm": round(smallest_text_height, 6),
        "smallest_text_paper_height_mm": round(smallest_text_paper_height, 6),
        "paper_text_warning": smallest_text_paper_height < 2.0,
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
            1.0 - footprint_area / drawing_area if drawing_area else 1.0,
            9,
        ),
        "symbol_text_empty_space_ratio": round(
            symbol_text_empty_space_ratio, 9
        ),
        "per_bay_wire_length_mm": per_bay_wire_length,
        "wire_crossings": _wire_crossing_count(wires),
    }


def build_layout(
    model: dict[str, Any],
    station_model_path: str | Path,
    *,
    usable_area_mm: tuple[float, float] = _DEFAULT_USABLE_AREA_MM,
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
            geometry = build_template_geometry(
                set_name,
                template,
                libraries,
                profile=profile,
                preview_annotations=False,
                connection_count=len(bay["bus_connections"]),
            )
            bay_geometry[bay["id"]] = (geometry, set_name, 0.0)
            templates[bay["id"]] = template
            resolved_index += 1
        for link in level.get("section_links", []):
            set_name, template = _template_for(model, level, link, set_cache)
            geometry = build_template_geometry(
                set_name,
                template,
                libraries,
                profile=profile,
                preview_annotations=False,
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
            section_indices = [
                next(
                    index
                    for index, section in enumerate(
                        next(
                            busbar
                            for busbar in level["busbars"]
                            if busbar["id"] == connection["busbar_id"]
                        )["sections"]
                    )
                    if section["id"] == connection["section_id"]
                )
                for connection in bay["bus_connections"]
            ]
            if len(set(section_indices)) != 1:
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
            local_points = [
                (
                    0.0,
                    (mean_busbar_index - busbar_index) * spacing,
                )
                for busbar_index in busbar_indices
            ]
            set_name = bay_geometry[bay["id"]][1]
            geometry = build_template_geometry(
                set_name,
                template,
                libraries,
                profile=profile,
                preview_annotations=False,
                connection_points=local_points,
                selector_join_y=(
                    (
                        mean_busbar_index - (len(level["busbars"]) - 1)
                    )
                    * spacing
                    - clearance_by_level[level["id"]]
                ),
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
        bay["id"]: _label_width(bay.get("name") or bay["id"])
        for _, level in levels
        for bay in level["bays"]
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
        bay_id: _label_width(bay.get("name") or bay_id)
        for _, level in levels
        for bay in level["bays"]
        if bay["type"] == "bus_coupler"
        for bay_id in (bay["id"],)
    }
    section_label_width = max(
        (
            _label_width(link.get("name") or link["id"])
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

    def update_bay_slots() -> None:
        bay_slot_pitches.clear()
        bay_slot_widths.clear()
        bay_slot_offsets.clear()
        bay_pitch_records.clear()
        bay_order_changes.clear()
        local_bounds_by_anchor: dict[tuple[str, int], list[tuple[float, float]]] = {}
        for anchor, grouped_bays in bay_groups_by_anchor.items():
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
            slot_pitch = max(target_pitch, fit_required)
            bay_slot_pitches[anchor] = slot_pitch
            bay_pitch_records[anchor] = {
                "target_mm": target_pitch,
                "fit_required_mm": fit_required,
                "actual_mm": slot_pitch,
                "target_ratio": _SPACING_TARGETS["bay_column_pitch"],
                "ratio": slot_pitch / breaker_height,
                "growth_mm": max(0.0, slot_pitch - target_pitch),
            }

        paired_offsets: dict[tuple[str, int], dict[str, float]] = defaultdict(dict)
        paired_fit_required: dict[tuple[str, int], float] = defaultdict(float)
        for transformer_pairs in aligned_transformers_by_column.values():
            pair_pitch = max(
                max(
                    breaker_height_by_level[anchor[0]]
                    * _SPACING_TARGETS["bay_column_pitch"]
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
                minimum_pitch = target_pitch * (1.0 - _SPACING_TOLERANCE)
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
            minimum_pitch = target_pitch * (1.0 - _SPACING_TOLERANCE)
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
            bay_pitch_records[anchor]["fit_required_mm"] = max(
                bay_pitch_records[anchor]["fit_required_mm"],
                paired_fit_required[anchor],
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
            original_order = [bay["id"] for bay in grouped_bays]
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

    def section_widths() -> list[float]:
        widths = []
        for section_index in range(max_section_count):
            required_widths = []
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
                    required_widths.append(
                        max(
                            breaker_height_by_level[level["id"]] * 1.3,
                            bay_slot_widths.get(
                                (level["id"], section_index), 0.0
                            )
                            + 2.0 * clearance_by_level[level["id"]],
                            2.0
                            * (
                                max_coupler_offset
                                + max(
                                    (
                                        coupler_half_spans[bay_id]
                                        for bay_id, _ in couplers_by_section.get(
                                            coupler_key, []
                                        )
                                    ),
                                    default=0.0,
                                )
                                + clearance_by_level[level["id"]]
                            ),
                            2.0
                            * (
                                max_coupler_offset
                                + max_coupler_label_width
                                + clearance_by_level[level["id"]]
                            ),
                        )
                    )
            widths.append(
                max(
                    required_widths,
                    default=max(
                        (
                            breaker_height_by_level[level["id"]] * 1.3
                            for _, level in levels
                        ),
                        default=0.0,
                    ),
                )
            )
        return widths

    def section_positions(widths: list[float]) -> list[float]:
        positions = []
        current_x = 0.0
        for width in widths:
            positions.append(current_x + width / 2.0)
            current_x += width + section_gap
        return positions

    update_bay_slots()
    widths = section_widths()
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

    all_template_instances = [
        (bay["id"], bay, level, bay_geometry[bay["id"]][0], "bay")
        for _, level in levels
        for bay in level["bays"]
    ] + [
        (link["id"], link, level, link_geometry[link["id"]][0], "section_link")
        for _, level in levels
        for link in level.get("section_links", [])
    ]
    all_template_instances.sort(
        key=lambda instance: (
            level_order_index[instance[2]["id"]],
            2
            if instance[4] == "bay"
            and instance[1]["type"] == "bus_coupler"
            else 1
            if instance[4] == "section_link"
            else 0,
        )
    )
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
            anchor = (
                sum(point[0] for point in target_points) / len(target_points),
                sum(point[1] for point in target_points) / len(target_points),
            )
            local_points = tuple(
                _inverse((point[0] - anchor[0], point[1] - anchor[1]), angle)
                for point in target_points
            )
            set_name, _ = _template_for(model, level, item, set_cache)
            geometry = build_template_geometry(
                set_name,
                template,
                libraries,
                profile=profile,
                preview_annotations=False,
                connection_points=local_points,
                selector_join_y=(
                    min(
                        point[1]
                        for (level_id, _busbar_id, _section_id), point
                        in points_by_section.items()
                        if level_id == level["id"]
                    )
                    - anchor[1]
                    - clearance_by_level[level["id"]]
                ),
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
            text_entities = list(geometry.document.modelspace().query("TEXT"))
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

        _position_template_labels(
            geometry,
            insert,
            angle,
            clearance_mm=clearance_by_level[level["id"]],
            existing_devices=device_bounds,
            existing_texts=text_bounds,
            existing_wires=wires,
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
                    "bounds": _world_bounds(
                        _entity_bounds(entity), insert, angle
                    ),
                    "connection_points": list(device["connection_points"].values()),
                }
            )
        for text in geometry.document.modelspace().query("TEXT"):
            text_bounds.append(
                {
                    "owner": item_id,
                    "text": text.dxf.text,
                    "bounds": _world_bounds(_entity_bounds(text), insert, angle),
                    "height_mm": float(text.dxf.height),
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
                "devices": device_records,
                "expected_device_count": len(device_records),
            }
        )
        label_text = item.get("name") or item_id
        layout_label = space.add_text(
            label_text,
            dxfattribs={
                "layer": "SLD_TEXT",
                "height": 6.0,
                "insert": (0.0, 0.0),
            },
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
            "position": [round(label_x, 6), round(label_y, 6)],
            "layer": "SLD_TEXT",
            "owner": item_id,
        }
        labels.append(label_record)
        label_bounds = _entity_bounds(layout_label)
        text_record = {
            "owner": item_id,
            "text": label_text,
            "bounds": list(label_bounds),
            "height_mm": float(layout_label.dxf.height),
            "clearance_mm": clearance_by_level[level["id"]],
        }
        text_bounds.append(text_record)
        layout_labels.append((layout_label, label_record, text_record))
        transformed_ports = [
            _world(port, insert, angle) for port in geometry.connection_ports
        ]
        selector_devices = [
            device for device in device_records if device["role"].startswith("SELECTOR DS")
        ]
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
                if not _close_point(port, target):
                    raise LayoutError(
                        f"$.voltage_levels[{level['id']}].{item_id}.bus_connections"
                        f"[{port_index}]: selector input does not match its bus-section "
                        "coordinate"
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
                    }
                )
        for (start, end) in _source_segments(geometry):
            world_start = _world(start, insert, angle)
            world_end = _world(end, insert, angle)
            wires.append(
                {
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
            )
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
            junctions.append(
                {
                    "owner": item_id,
                    "position": tap_key,
                    "kind": "tap",
                    "filled": True,
                }
            )

    for label, label_record, text_record in layout_labels:
        x, y = label.dxf.insert.x, label.dxf.insert.y
        for _ in range(len(device_bounds) + len(text_bounds) + 1):
            label.dxf.insert = (x, y)
            current_bounds = _entity_bounds(label)
            collisions = [
                bound["bounds"]
                for bound in device_bounds
                if _boxes_overlap(current_bounds, bound["bounds"])
            ] + [
                bound["bounds"]
                for bound in text_bounds
                if bound is not text_record
                and _boxes_overlap(current_bounds, bound["bounds"])
            ] + [
                [
                    min(wire["start"][0], wire["end"][0]) - 10.0,
                    min(wire["start"][1], wire["end"][1]) - 10.0,
                    max(wire["start"][0], wire["end"][0]) + 10.0,
                    max(wire["start"][1], wire["end"][1]) + 10.0,
                ]
                for wire in wires
                if _line_crosses_box(
                    tuple(wire["start"]),
                    tuple(wire["end"]),
                    current_bounds,
                )
            ]
            if not collisions:
                text_record["bounds"] = list(current_bounds)
                label_record["position"] = [round(x, 6), round(y, 6)]
                break
            x += max(
                bounds[2]
                - current_bounds[0]
                + text_record["clearance_mm"]
                for bounds in collisions
            )
        else:
            raise LayoutError(
                f"$.labels[{label_record['owner']}]: could not place the label "
                "without overlapping a device or another label"
            )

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
        hv_placement = next(item for item in placements if item["id"] == hv_bay["id"])
        lv_placement = next(item for item in placements if item["id"] == lv_bay["id"])
        hv_remote = _world(
            bay_geometry[hv_bay["id"]][0].remote_port,
            tuple(hv_placement["position"]),
            hv_placement["rotation"],
        )
        lv_remote = _world(
            bay_geometry[lv_bay["id"]][0].remote_port,
            tuple(lv_placement["position"]),
            lv_placement["rotation"],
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
            candidates.extend(
                candidate
                for step in range(1, max_steps + 1)
                for candidate in (
                    plan["desired_x"] - step * search_step,
                    plan["desired_x"] + step * search_step,
                )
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
    for transformer_index, transformer in enumerate(model.get("transformers", []), start=1):
        plan = transformer_plans[transformer_index - 1]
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
                track_center = (remote[1] + terminal[1]) / 2.0
                for track_index in range(1, 2 * len(transformer_plans) + 2):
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
            for candidate_path in candidate_paths:
                points = [
                    point
                    for index, point in enumerate(candidate_path)
                    if index == 0 or not _close_point(point, candidate_path[index - 1])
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
                if not candidate_wires or _candidate_collinear_overlap(
                    wires, candidate_wires
                ):
                    continue
                blocked = False
                for candidate in candidate_wires:
                    start, end = tuple(candidate["start"]), tuple(candidate["end"])
                    if any(
                        bound["owner"] != transformer["id"]
                        and _line_crosses_box(start, end, bound["bounds"])
                        for bound in device_bounds
                    ):
                        blocked = True
                        break
                    if any(
                        _line_crosses_box(start, end, bound["bounds"])
                        for bound in text_bounds
                    ):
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
                raise LayoutError(
                    f"$.transformers[{transformer_index - 1}].{side}: "
                    "cannot route to the transformer terminal without crossing "
                    "a device, label, or overlapping wire"
                )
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
        transformer_label_height = 6.0
        clearance = plan["clearance"]
        transformer_bounds = device_bounds[-1]["bounds"]
        label_x = transformer_bounds[2] + clearance
        label_y = y - transformer_label_height / 2.0
        transformer_label = space.add_text(
            transformer_label_text,
            dxfattribs={
                "layer": "SLD_TEXT",
                "height": transformer_label_height,
                "insert": (label_x, label_y),
            },
        )
        for _ in range(len(device_bounds) + len(text_bounds) + 1):
            label_bounds = _entity_bounds(transformer_label)
            collisions = [
                bound["bounds"]
                for bound in device_bounds
                if bound["owner"] != transformer["id"]
                and _boxes_overlap(label_bounds, bound["bounds"])
            ] + [
                [
                    other["x"] + other["symbol_bounds"][0],
                    other["y"] + other["symbol_bounds"][1],
                    other["x"] + other["symbol_bounds"][2],
                    other["y"] + other["symbol_bounds"][3],
                ]
                for other in transformer_plans
                if other["transformer"]["id"] != transformer["id"]
                and _boxes_overlap(
                    label_bounds,
                    (
                        other["x"] + other["symbol_bounds"][0],
                        other["y"] + other["symbol_bounds"][1],
                        other["x"] + other["symbol_bounds"][2],
                        other["y"] + other["symbol_bounds"][3],
                    ),
                )
            ] + [
                bound["bounds"]
                for bound in text_bounds
                if _boxes_overlap(label_bounds, bound["bounds"])
            ] + [
                [
                    min(wire["start"][0], wire["end"][0]),
                    min(wire["start"][1], wire["end"][1]),
                    max(wire["start"][0], wire["end"][0]),
                    max(wire["start"][1], wire["end"][1]),
                ]
                for wire in wires
                if _line_crosses_box(
                    tuple(wire["start"]),
                    tuple(wire["end"]),
                    label_bounds,
                )
            ]
            if not collisions:
                break
            label_x = max(
                bounds[2] - label_bounds[0] + label_x + clearance
                for bounds in collisions
            )
            transformer_label.dxf.insert = (label_x, label_y)
        else:
            raise LayoutError(
                f"$.transformers[{transformer_index - 1}].name: "
                "could not place the label without overlap"
            )
        label_bounds = _entity_bounds(transformer_label)
        labels.append(
            {
                "text": transformer_label_text,
                "position": [round(label_x, 6), round(label_y, 6)],
                "layer": "SLD_TEXT",
                "owner": transformer["id"],
            }
        )
        text_bounds.append(
            {
                "owner": transformer["id"],
                "text": transformer_label_text,
                "bounds": list(label_bounds),
                "height_mm": transformer_label_height,
                "clearance_mm": clearance,
            }
        )
        transformer_records.append(
            {
                "id": transformer["id"],
                "block_name": transformer_block,
                "name": transformer.get("name") or transformer["id"],
                "symbol": symbol,
                "position": [round(x, 6), round(y, 6)],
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
    draft_height = max(
        12.0,
        max(breaker_height_by_level.values(), default=0.0) * 0.3,
    )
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
    labels.append(
        {
            "text": "DRAFT",
            "position": [round(draft_insert[0], 6), round(draft_insert[1], 6)],
            "layer": "SLD_TBD",
            "owner": "station",
        }
    )
    text_bounds.append(
        {
            "owner": "station",
            "text": "DRAFT",
            "bounds": list(_entity_bounds(draft_text)),
            "height_mm": float(draft_text.dxf.height),
        }
    )

    wires = _merge_collinear_wires(wires)
    layout_data = {
        "schema_version": 1,
        "units": "mm",
        "station_name": model.get("name") or "DRAFT",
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
    report_errors = [
        f"{check_name}: {error}"
        for check_name, result in checks.items()
        for error in result.get("errors", [])
    ]
    report_warnings = []
    if checks["quality_metrics"]["metrics"].get("paper_text_warning", False):
        report_warnings.append(
            "smallest text is below 2.0 mm at the selected standard paper scale"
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


def generate_layout(
    station_model_path: str | Path,
    output_dir: str | Path,
    *,
    debug_draw: bool = False,
    usable_area_mm: tuple[float, float] = _DEFAULT_USABLE_AREA_MM,
) -> tuple[Path, Path, Path]:
    """Write deterministic layout JSON, SVG, and validation report."""
    model_path = Path(station_model_path)
    model = load_station_model(model_path)
    layout_data, doc, report = build_layout(
        model, model_path, usable_area_mm=usable_area_mm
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
    svg_path.write_text(_render_svg(doc), encoding="utf-8")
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
    args = parser.parse_args(argv)
    try:
        json_path, svg_path, report_path = generate_layout(
            args.station_model,
            args.out,
            debug_draw=args.debug_draw,
            usable_area_mm=(args.usable_width_mm, args.usable_height_mm),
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
