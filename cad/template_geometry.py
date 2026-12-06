"""Build reusable local geometry for resolved bay and transformer templates."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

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
        if preview_annotations:
            space.add_text(
                "ONE SELECTOR SHOWN; REPEAT PER DECLARED BUS CONNECTION",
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
    if bus_port is None:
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
