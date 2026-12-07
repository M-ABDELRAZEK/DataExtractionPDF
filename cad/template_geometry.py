"""Build reusable local geometry for resolved bay and transformer templates."""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from typing import Any, Sequence

import ezdxf

from cad.bay_templates import (
    BayTemplateError,
    ResolvedTemplate,
    _add_bus_marker,
    _add_external_marker,
    _add_tap_marker,
    _add_template_layers,
    _add_wire,
    _draw_branch,
    _draw_path_device,
    _draw_tbd_placeholder,
    _new_preview_document,
    _place_series_block,
    _position_device_labels,
    _slot_value,
    _TAP_SPACING,
    resolve_template,
)

Point = tuple[float, float]


@dataclass(frozen=True)
class TemplateGeometry:
    document: ezdxf.EzDxf
    resolved: ResolvedTemplate
    connection_ports: tuple[Point, ...]
    remote_port: Point


def build_template_geometry(
    template_set_name: str,
    template: dict[str, Any],
    libraries: Any,
    *,
    profile: dict[str, Any] | None = None,
    preview_annotations: bool = True,
    connection_count: int = 1,
    connection_points: Sequence[Point] | None = None,
    selector_join_y: float | None = None,
) -> TemplateGeometry:
    """Build local DXF-backed geometry and its exact model-connection ports."""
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
    if isinstance(connection_count, bool) or not isinstance(connection_count, int) or connection_count < 1:
        raise BayTemplateError(
            f"{template_set_name}.{template['id']}.connection_count: "
            "expected a positive integer"
        )
    custom_connection_points: list[Point] | None = None
    if connection_points is not None:
        custom_connection_points = []
        for index, point in enumerate(connection_points):
            if (
                not isinstance(point, (tuple, list))
                or len(point) != 2
                or any(
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    for value in point
                )
            ):
                raise BayTemplateError(
                    f"{template_set_name}.{template['id']}.connection_points"
                    f"[{index}]: expected a finite x/y pair"
                )
            custom_connection_points.append((float(point[0]), float(point[1])))
        if not custom_connection_points:
            raise BayTemplateError(
                f"{template_set_name}.{template['id']}.connection_points: "
                "expected at least one point"
            )
    if selector_join_y is not None and (
        isinstance(selector_join_y, bool)
        or not isinstance(selector_join_y, (int, float))
        or not math.isfinite(selector_join_y)
    ):
        raise BayTemplateError(
            f"{template_set_name}.{template['id']}.selector_join_y: "
            "expected a finite y coordinate"
        )
    if connection_mode == "selector_bank" and selector is None:
        raise BayTemplateError(
            f"{template_set_name}.{template['id']}.selector: required for selector_bank"
        )
    selector_inputs: list[Point] = []
    if selector and custom_connection_points is not None:
        if connection_mode != "selector_bank":
            raise BayTemplateError(
                f"{template_set_name}.{template['id']}.connection_points: "
                "custom points are only supported by selector-bank templates"
            )
        selector_inputs = custom_connection_points
        selector_outputs: list[Point] = []
        for index, port in enumerate(selector_inputs, start=1):
            inner = (port[0], port[1] - 25.0)
            _add_wire(space, port, inner, "SLD_WIRES")
            _add_bus_marker(space, port)
            selector_current = _place_series_block(
                space,
                libraries,
                selector["symbol"],
                selector["inner_terminal"],
                selector["outer_terminal"],
                inner,
                role=f"selector DS {index}",
            )
            selector_outputs.append(selector_current)
            _add_tap_marker(space, selector_current)
            branch = copy.deepcopy(selector["earthing_branch"])
            branch["id"] = f"{branch['id']}_{index}"
            _draw_branch(
                space,
                libraries,
                branch,
                selector_current,
                resolved,
                tbd_markers,
            )
        join_y = min(point[1] for point in selector_outputs) - 60.0
        if selector_join_y is not None:
            join_y = min(join_y, float(selector_join_y))
        for output in selector_outputs:
            _add_wire(space, output, (output[0], join_y), "SLD_WIRES")
        _add_wire(
            space,
            (min(0.0, *(point[0] for point in selector_outputs)), join_y),
            (max(0.0, *(point[0] for point in selector_outputs)), join_y),
            "SLD_WIRES",
        )
        if not any(math.isclose(point[0], 0.0, abs_tol=1e-8) for point in selector_outputs):
            _add_tap_marker(space, (0.0, join_y))
        current = (0.0, join_y)
    elif selector:
        selector_count = connection_count if connection_mode == "selector_bank" else 1
        spacing = 250.0
        offsets = [
            (index - (selector_count - 1) / 2.0) * spacing
            for index in range(selector_count)
        ]
        selector_outputs: list[Point] = []
        for index, offset in enumerate(offsets, start=1):
            inner = (offset, current[1])
            selector_inputs.append((offset, 155.0))
            selector_current = _place_series_block(
                space,
                libraries,
                selector["symbol"],
                selector["inner_terminal"],
                selector["outer_terminal"],
                inner,
                role="selector DS" if selector_count == 1 else f"selector DS {index}",
            )
            selector_outputs.append(selector_current)
            _add_tap_marker(space, selector_current)
            branch = selector["earthing_branch"]
            if selector_count > 1:
                branch = copy.deepcopy(branch)
                branch["id"] = f"{branch['id']}_{index}"
            _draw_branch(
                space,
                libraries,
                branch,
                selector_current,
                resolved,
                tbd_markers,
            )
        current = (0.0, selector_outputs[0][1])
        if selector_count > 1:
            left = min(point[0] for point in selector_outputs)
            right = max(point[0] for point in selector_outputs)
            _add_wire(space, (left, current[1]), (right, current[1]), "SLD_WIRES")
            if not any(
                abs(point[0] - current[0]) < 1e-8 for point in selector_outputs
            ):
                _add_tap_marker(space, current)
        if preview_annotations:
            space.add_text(
                (
                    "ONE SELECTOR SHOWN; REPEAT PER DECLARED BUS CONNECTION"
                    if selector_count == 1
                    else f"{selector_count} SELECTORS SHOWN"
                ),
                dxfattribs={
                    "layer": "SLD_TEXT",
                    "height": 4.0,
                    "insert": (70.0, 165.0),
                },
            )

    connection_modes = {
        "selector_bank",
        "single_bus_connection",
        "two_bus_connections",
        "section_endpoints",
    }
    bus_port: Point | None = None
    if connection_mode in connection_modes:
        if selector_inputs:
            if custom_connection_points is None:
                for port in selector_inputs:
                    _add_wire(space, port, (port[0], 130.0), "SLD_WIRES")
                    _add_bus_marker(space, port)
            bus_port = selector_inputs[0]
        else:
            bus_port = (0.0, 155.0)
            _add_wire(space, bus_port, (0.0, 130.0), "SLD_WIRES")
            _add_bus_marker(space, bus_port)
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
    if preview_annotations:
        space.add_text(
            start_label,
            dxfattribs={
                "layer": "SLD_TEXT",
                "height": 5.0,
                "insert": (12.0, 154.0),
            },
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

    remote_port = current
    if not terminal_end:
        remote_port = (current[0], current[1] - 35.0)
        _add_wire(space, current, remote_port, "SLD_WIRES")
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
        _add_external_marker(space, remote_port, end_label)

    if preview_annotations:
        if template.get("bay_type") == "transformer_hv":
            space.add_text(
                "TRANSFORMER SHOWN SEPARATELY",
                dxfattribs={
                    "layer": "SLD_TEXT",
                    "height": 4.0,
                    "insert": (45.0, current[1] - 15.0),
                },
            )
        space.add_text(
            f"DRAFT TEMPLATE PREVIEW: {template_set_name} / {template['id']}",
            dxfattribs={
                "layer": "SLD_TBD",
                "height": 7.0,
                "insert": (-90.0, 185.0),
            },
        )
        has_tbd_placeholder = any(
            item.get("kind") == "placeholder" for item in template.get("path", [])
        )
        summary = (
            "TBD ITEMS"
            if resolved.tbd_items or has_tbd_placeholder
            else "NO TBD ITEMS"
        )
        space.add_text(
            summary,
            dxfattribs={
                "layer": "SLD_TBD",
                "height": 5.0,
                "insert": (145.0, 150.0),
            },
        )
        tbd_y = 150.0
        for slot_id in resolved.tbd_items:
            tbd_y -= 10.0
            space.add_text(
                f"TBD: {slot_id}",
                dxfattribs={
                    "layer": "SLD_TBD",
                    "height": 4.0,
                    "insert": (145.0, tbd_y),
                },
            )
    _position_device_labels(space)
    doc.audit()
    if selector_inputs:
        connection_ports = tuple(selector_inputs)
    elif bus_port is None:
        connection_ports: tuple[Point, ...] = ()
    elif connection_mode in {"two_bus_connections", "section_endpoints"}:
        connection_ports = (bus_port, remote_port)
    else:
        connection_ports = (bus_port,)
    return TemplateGeometry(
        doc,
        resolved,
        connection_ports,
        remote_port,
    )
