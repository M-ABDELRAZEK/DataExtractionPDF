"""Write a deterministic, model-space DXF using an A1 template export."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import textwrap
from typing import Any, Iterator

import ezdxf
from ezdxf import bbox
from ezdxf.addons import Importer
from ezdxf.math import Vec3

from cad.bay_templates import BayTemplateError
from cad.layout import LayoutError, _upright_rotation_degrees, generate_layout
from cad.station_model import StationModelError
from cad.symbol_library import load_symbol_library

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TEMPLATE_DXF = ROOT.parent / "test-data" / "template-export.dxf"
_FREE_AREA_MM = (9.9, 9.9, 663.9, 567.9)
_VIEWPORT_MARGIN_MM = 5.0
_MIN_DXF_VERSION = "AC1032"
_PREVIEW_SCALE_DENOMINATORS = (
    10.0,
    12.5,
    15.0,
    20.0,
    25.0,
    50.0,
)
_VIEWPORT_LOCK_FLAG = 16384
_DEFAULT_PROJECT_TITLE = "Project Title here"
_TEXT_ADVANCE_FACTOR = 0.6
_LAYER_STYLES = {
    "SLD_BUSBARS": (7, 50),
    "SLD_WIRES": (7, 25),
    "SLD_DEVICES": (7, 25),
    "SLD_TEXT": (7, 18),
    "SLD_TBD": (7, 25),
    "SLD_TBD_DASHED": (7, 25),
    "SLD_TBD_DASHED_WIRES": (7, 25),
    "SLD_JUNCTIONS": (7, 25),
    "SLD_TAPS": (7, 25),
    "SLD_BUS": (7, 25),
    "SLD_EXTERNAL": (7, 25),
    "SLD_EXTERNAL_LABEL": (7, 18),
    "SLD_DEVICE_LABEL": (7, 18),
    "SLD_VIEWPORT": (7, 0),
}
_LAYER_LINETYPES = {
    "SLD_TBD_DASHED": "SLD_DASHED",
    "SLD_TBD_DASHED_WIRES": "SLD_DASHED",
}
_MANUAL_VERIFICATION = [
    "Open the DXF in AutoCAD without errors.",
    "Run AUDIT and confirm zero errors.",
    "Run ZOOM E and inspect the full drawing.",
    "Confirm all three template logos are visible.",
    "Confirm the title block and PROJECT_TITLE are correct.",
    "Confirm MSLTSCALE is 1; inspect spare/future dash patterns and text "
    "in Plot Preview.",
]


class DrawingError(ValueError):
    """DXF writer input or output validation error."""


def _scale_label(denominator: float) -> str:
    return f"1:{denominator:g}"


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )


@contextmanager
def _fixed_dxf_metadata() -> Iterator[None]:
    previous = ezdxf.options.write_fixed_meta_data_for_testing
    ezdxf.options.write_fixed_meta_data_for_testing = True
    try:
        yield
    finally:
        ezdxf.options.write_fixed_meta_data_for_testing = previous


def _snapshot_template(doc: ezdxf.EzDxf) -> dict[str, Any]:
    handles: dict[str, str] = {}
    counts: Counter[str] = Counter()

    def remember(entity: Any) -> None:
        handle = entity.dxf.get("handle")
        if not handle or handle in handles:
            return
        entity_type = entity.dxftype()
        handles[str(handle)] = entity_type
        counts[entity_type] += 1

    for layout in doc.layouts:
        for entity in layout:
            remember(entity)
            if entity.dxftype() == "INSERT":
                for attrib in entity.attribs:
                    remember(attrib)
    for block in doc.blocks:
        for entity in block:
            remember(entity)
    return {
        "handles": dict(sorted(handles.items())),
        "counts_by_type": dict(sorted(counts.items())),
    }


def _verify_template_snapshot(
    doc: ezdxf.EzDxf,
    snapshot: dict[str, Any],
) -> tuple[dict[str, int], list[str]]:
    preserved: Counter[str] = Counter()
    errors = []
    for handle, entity_type in snapshot["handles"].items():
        entity = doc.entitydb.get(handle)
        if entity is None or entity.dxftype() != entity_type:
            errors.append(
                f"template entity {handle} ({entity_type}) was not preserved"
            )
        else:
            preserved[entity_type] += 1
    return dict(sorted(preserved.items())), errors


def _paper_layout(doc: ezdxf.EzDxf) -> Any:
    titleblock_layouts = [
        layout
        for layout in doc.layouts
        if layout.name.casefold() != "model"
        and any(
            entity.dxftype() == "INSERT"
            and entity.dxf.name == "TITLEBLOCK_A1"
            for entity in layout
        )
    ]
    if len(titleblock_layouts) != 1:
        raise DrawingError(
            "template must contain exactly one paper-space TITLEBLOCK_A1 insert"
        )
    return titleblock_layouts[0]


def _titleblock_insert(layout: Any, doc: ezdxf.EzDxf) -> Any:
    inserts = [
        entity
        for entity in layout.query("INSERT")
        if entity.dxf.name == "TITLEBLOCK_A1"
    ]
    if len(inserts) != 1:
        raise DrawingError("TITLEBLOCK_A1 must have exactly one insert")
    if "TITLEBLOCK_A1" not in doc.blocks:
        raise DrawingError("template block TITLEBLOCK_A1 is missing")
    definitions = [
        entity
        for entity in doc.blocks["TITLEBLOCK_A1"].query("ATTDEF")
        if entity.dxf.tag.casefold() == "project_title"
    ]
    if len(definitions) != 1:
        raise DrawingError(
            "TITLEBLOCK_A1 must define exactly one PROJECT_TITLE attribute"
        )
    attributes = [
        entity
        for entity in inserts[0].attribs
        if entity.dxf.tag.casefold() == "project_title"
    ]
    if len(attributes) != 1:
        raise DrawingError(
            "TITLEBLOCK_A1 insert must contain one PROJECT_TITLE attribute"
        )
    return inserts[0]


def _entity_text(entity: Any) -> str:
    if entity.dxftype() == "MTEXT":
        return str(entity.plain_text(fast=False))
    if entity.dxftype() in {"TEXT", "ATTDEF", "ATTRIB"}:
        return str(entity.dxf.text)
    return ""


def _set_entity_text(entity: Any, value: str) -> None:
    if entity.dxftype() == "MTEXT":
        entity.text = value
    else:
        entity.dxf.text = value


def _escape_mtext_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def _wrapped_mtext_text(text: str, width: float, height: float) -> str:
    max_chars = max(1, int(width / (height * _TEXT_ADVANCE_FACTOR)))
    return "\\P".join(
        _escape_mtext_text(line)
        for line in textwrap.wrap(
            text,
            width=max_chars,
            break_long_words=True,
            break_on_hyphens=False,
        )
    )


def _set_embedded_mtext_title(
    entity: Any,
    title: str,
    cell_width: float,
) -> bool:
    if not getattr(entity, "has_embedded_mtext_entity", False):
        return False
    embedded = entity.virtual_mtext_entity()
    height = float(embedded.dxf.char_height)
    original_width = float(embedded.dxf.width)
    width = min(original_width, cell_width) if original_width > 0 else cell_width
    embedded.dxf.width = width
    embedded.text = _wrapped_mtext_text(title, width, height)
    entity.set_mtext(embedded, graphic_properties=False)
    entity.dxf.text = title
    return True


def _title_cell_bounds(
    doc: ezdxf.EzDxf,
    titleblock: Any,
    point: Any,
    *,
    point_in_block: bool = False,
) -> tuple[float, float, float, float]:
    block_point = Vec3(point)
    if not point_in_block:
        transform = titleblock.matrix44()
        transform.inverse()
        block_point = transform.transform(block_point)

    block = doc.blocks["TITLEBLOCK_A1"]
    below = []
    above = []
    for entity in block:
        if entity.dxftype() not in {"LINE", "LWPOLYLINE", "POLYLINE", "SOLID"}:
            continue
        bounds = bbox.extents([entity])
        if not bounds.has_data:
            continue
        left, bottom = float(bounds.extmin.x), float(bounds.extmin.y)
        right, top = float(bounds.extmax.x), float(bounds.extmax.y)
        if right - left < 20.0 or top - bottom > 2.0:
            continue
        if not left - 1e-6 <= block_point.x <= right + 1e-6:
            continue
        if top <= block_point.y + 1e-6:
            below.append((top, left, right, bottom))
        if bottom >= block_point.y - 1e-6:
            above.append((bottom, left, right, top))
    if not below or not above:
        raise DrawingError(
            "could not find title-cell horizontal boundaries in TITLEBLOCK_A1"
        )

    lower = max(below, key=lambda item: item[0])
    upper = min(above, key=lambda item: item[0])
    left = max(lower[1], upper[1])
    right = min(lower[2], upper[2])
    if right <= left:
        raise DrawingError("title-cell geometry has no usable text width")
    return left, lower[0], right, upper[3]


def _estimate_text_width(text: str, height: float, width_factor: float = 1.0) -> float:
    return len(text) * height * _TEXT_ADVANCE_FACTOR * width_factor


def _fit_text_entity(entity: Any, text: str, cell_width: float) -> None:
    if entity.dxftype() == "MTEXT":
        height = float(entity.dxf.char_height)
        entity.text = _wrapped_mtext_text(text, cell_width, height)
        entity.dxf.width = cell_width
        return

    height = float(entity.dxf.height)
    width_factor = float(entity.dxf.get("width", 1.0))
    estimated = _estimate_text_width(text, height, width_factor)
    if estimated > cell_width:
        entity.dxf.width = width_factor * cell_width / estimated


def _replace_project_title(
    doc: ezdxf.EzDxf,
    layout: Any,
    titleblock: Any,
    title: str | None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    if title is None:
        return [], []

    title_entities: list[tuple[Any, bool]] = []
    seen_handles: set[str] = set()

    def remember(entity: Any, *, point_in_block: bool) -> None:
        if _entity_text(entity).strip().casefold() != _DEFAULT_PROJECT_TITLE.casefold():
            return
        handle = str(entity.dxf.get("handle", ""))
        if handle and handle in seen_handles:
            return
        if handle:
            seen_handles.add(handle)
        title_entities.append((entity, point_in_block))

    for paper_layout in doc.layouts:
        if paper_layout.name.casefold() == "model":
            continue
        for entity in paper_layout.query("TEXT MTEXT"):
            remember(entity, point_in_block=False)
    for block in doc.blocks:
        for entity in block.query("TEXT MTEXT ATTDEF"):
            remember(entity, point_in_block=block.name == "TITLEBLOCK_A1")

    records = []
    updated_places: list[dict[str, Any]] = []
    static_paper_title = False
    for entity, point_in_block in title_entities:
        _set_entity_text(entity, title)
        cell = _title_cell_bounds(
            doc,
            titleblock,
            entity.dxf.insert,
            point_in_block=point_in_block,
        )
        _fit_text_entity(entity, title, cell[2] - cell[0])
        records.append(
            {
                "type": entity.dxftype(),
                "handle": str(entity.dxf.handle),
            }
        )
        updated_places.append(
            {
                "place": (
                    "TITLEBLOCK_A1.ATTDEF"
                    if entity.dxftype() == "ATTDEF"
                    else "paper_space_entity"
                    if not point_in_block
                    else "TITLEBLOCK_A1"
                ),
                "type": entity.dxftype(),
                "handle": str(entity.dxf.handle),
                "embedded_mtext_updated": _set_embedded_mtext_title(
                    entity,
                    title,
                    cell[2] - cell[0],
                ),
            }
        )
        if not point_in_block or entity.dxftype() in {"TEXT", "MTEXT"}:
            static_paper_title = True

    title_attributes = [
        attrib
        for attrib in titleblock.attribs
        if attrib.dxf.tag.casefold() == "project_title"
    ]
    for attribute in title_attributes:
        attribute.dxf.text = title
        if static_paper_title:
            attribute.dxf.flags = int(attribute.dxf.get("flags", 0)) | 1
        else:
            attribute.dxf.flags = int(attribute.dxf.get("flags", 0)) & ~1
        cell = _title_cell_bounds(doc, titleblock, attribute.dxf.insert)
        if not _set_embedded_mtext_title(
            attribute,
            title,
            cell[2] - cell[0],
        ):
            _fit_text_entity(attribute, title, cell[2] - cell[0])
        updated_places.append(
            {
                "place": "TITLEBLOCK_A1.ATTRIB:PROJECT_TITLE",
                "type": attribute.dxftype(),
                "handle": str(attribute.dxf.handle),
                "embedded_mtext_updated": bool(
                    attribute.has_embedded_mtext_entity
                ),
            }
        )
    return records, updated_places


def _unfilled_titleblock_fields(
    titleblock: Any,
    doc: ezdxf.EzDxf,
) -> list[dict[str, str]]:
    attributes = {
        entity.dxf.tag.casefold(): entity
        for entity in titleblock.attribs
    }
    unfilled = []
    for definition in doc.blocks["TITLEBLOCK_A1"].query("ATTDEF"):
        tag = str(definition.dxf.tag)
        if tag.casefold() == "project_title":
            continue
        attribute = attributes.get(tag.casefold())
        if attribute is None or not str(attribute.dxf.text).strip():
            unfilled.append(
                {
                    "tag": tag,
                    "label": str(definition.dxf.get("prompt", "")),
                }
            )
    return sorted(unfilled, key=lambda field: (field["tag"], field["label"]))


def _raw_embedded_mtext_texts(raw_dxf_text: str) -> list[str]:
    lines = raw_dxf_text.splitlines()
    pairs = [
        (lines[index].strip(), lines[index + 1])
        for index in range(0, len(lines) - 1, 2)
    ]
    embedded_texts = []
    for index, (code, value) in enumerate(pairs):
        if code != "101" or value.strip() != "Embedded Object":
            continue
        chunks = []
        for embedded_code, embedded_value in pairs[index + 1 :]:
            if embedded_code == "0":
                break
            if embedded_code in {"1", "3"}:
                chunks.append(embedded_value.rstrip())
        embedded_texts.append("".join(chunks))
    return embedded_texts


def _plain_embedded_mtext(entity: Any) -> str:
    if not getattr(entity, "has_embedded_mtext_entity", False):
        return ""
    return " ".join(entity.plain_mtext(fast=False).split())


def _needed_scale(layout_data: dict[str, Any]) -> tuple[float, bool]:
    metrics = layout_data["quality_metrics"]
    layout_denominator = float(metrics["scale_denominator"])
    bounds = layout_data["drawing_bounds_mm"]
    drawing_width = float(bounds[2]) - float(bounds[0])
    drawing_height = float(bounds[3]) - float(bounds[1])
    paper_width, paper_height = _viewport_paper_size()
    required = max(
        drawing_width / paper_width,
        drawing_height / paper_height,
    )
    if metrics["sheet_fits"] and layout_denominator + 1e-9 >= required:
        return layout_denominator, False
    denominator = next(
        (
            candidate
            for candidate in _PREVIEW_SCALE_DENOMINATORS
            if candidate + 1e-9 >= max(required, 10.0)
        ),
        None,
    )
    if denominator is None:
        raise DrawingError(
            "drawing does not fit the A1 viewport at the largest preview scale "
            f"1:50 (required denominator {required:.3f})"
        )
    return denominator, True


def _viewport_paper_size() -> tuple[float, float]:
    left, bottom, right, top = _FREE_AREA_MM
    width = right - left - 2.0 * _VIEWPORT_MARGIN_MM
    height = top - bottom - 2.0 * _VIEWPORT_MARGIN_MM
    if width <= 0.0 or height <= 0.0:
        raise DrawingError("viewport margin leaves no usable A1 paper area")
    return width, height


def _render_layer(record: dict[str, Any]) -> str:
    if record.get("linetype") == "SLD_DASHED":
        return "SLD_TBD_DASHED"
    return str(record.get("layer", "SLD_WIRES"))


def _wire_layer(record: dict[str, Any]) -> str:
    if record.get("linetype") == "SLD_DASHED":
        return "SLD_TBD_DASHED_WIRES"
    return str(record.get("layer", "SLD_WIRES"))


def _used_layers(layout_data: dict[str, Any]) -> set[str]:
    layers = {"SLD_VIEWPORT"}
    layers.update(_wire_layer(wire) for wire in layout_data["wires"])
    layers.update(str(text["layer"]) for text in layout_data["text_bounds"])
    layers.update(
        _render_layer(entity) for entity in layout_data["template_entities"]
    )
    if layout_data["junctions"]:
        layers.add("SLD_JUNCTIONS")
    for placement in layout_data["device_placements"]:
        layers.add(
            "SLD_TBD_DASHED"
            if placement.get("status") in {"spare", "future"}
            else "SLD_DEVICES"
        )
    if layout_data["transformers"]:
        layers.add("SLD_DEVICES")
    return layers


def _ensure_layers(doc: ezdxf.EzDxf, used_layers: set[str]) -> None:
    for name in sorted(used_layers):
        style = _LAYER_STYLES.get(name)
        if style is None:
            raise DrawingError(
                f"no explicit colour/lineweight is defined for used layer {name!r}"
            )
        color, lineweight = style
        if name in doc.layers:
            layer = doc.layers.get(name)
            layer.dxf.color = color
            layer.dxf.lineweight = lineweight
        else:
            layer = doc.layers.new(
                name,
                dxfattribs={"color": color, "lineweight": lineweight},
            )
        if name in _LAYER_LINETYPES:
            layer.dxf.linetype = _LAYER_LINETYPES[name]
        if name == "SLD_VIEWPORT":
            layer.dxf.plot = 0


def _ensure_sld_layer_colors(doc: ezdxf.EzDxf) -> None:
    for layer in doc.layers:
        if layer.dxf.name.startswith("SLD_"):
            layer.dxf.color = 7


def _ensure_dashed_linetype(doc: ezdxf.EzDxf, layout_data: dict[str, Any]) -> None:
    dashed = any(
        wire.get("linetype") == "SLD_DASHED"
        for wire in layout_data["wires"]
    ) or any(
        entity.get("linetype") == "SLD_DASHED"
        for entity in layout_data["template_entities"]
    ) or any(
        placement.get("status") in {"spare", "future"}
        for placement in layout_data["device_placements"]
    )
    if not dashed:
        return
    if "SLD_DASHED" not in doc.linetypes:
        doc.linetypes.new(
            "SLD_DASHED",
            dxfattribs={
                "pattern": [6.0, 4.0, -2.0],
                "description": "Draft or future equipment",
            },
        )


def _rotation_key(rotation: float) -> float:
    return round(float(rotation) % 360.0, 6)


def _normalize_imported_block_colors(
    doc: ezdxf.EzDxf,
    block_names: set[str],
) -> None:
    for block_name in sorted(block_names):
        for entity in doc.blocks[block_name]:
            if entity.dxf.hasattr("true_color"):
                del entity.dxf.true_color
            if int(entity.dxf.get("color", 256)) not in {0, 256}:
                entity.dxf.color = 0


def _add_symbol_blocks(
    doc: ezdxf.EzDxf,
    symbol_rotations: set[tuple[str, float]],
) -> dict[tuple[str, float], str]:
    libraries = {
        symbol_set: load_symbol_library(symbol_set)
        for symbol_set in ("draft-switchgear", "legend")
    }
    template_blocks = {block.name for block in doc.blocks}
    imported_names: dict[tuple[str, float], str] = {}
    rotations_by_symbol: dict[str, list[float]] = {}
    for symbol, rotation in symbol_rotations:
        rotations_by_symbol.setdefault(symbol, []).append(rotation)
    for symbol in sorted(rotations_by_symbol):
        if symbol in template_blocks:
            raise DrawingError(
                f"template already defines symbol block {symbol!r}; refusing to "
                "replace template content"
            )
        matching_libraries = [
            library
            for library in libraries.values()
            if symbol in library.blocks
        ]
        if not matching_libraries:
            raise DrawingError(
                f"symbol block {symbol!r} is missing from the symbol libraries"
            )
        if len(matching_libraries) > 1:
            raise DrawingError(
                f"symbol block {symbol!r} is ambiguous across symbol libraries"
            )
        rotations = sorted(set(rotations_by_symbol[symbol]))
        for index, rotation in enumerate(rotations):
            existing_blocks = {block.name for block in doc.blocks}
            importer = Importer(matching_libraries[0], doc)
            imported_name = importer.import_block(symbol, rename=True)
            importer.finalize()
            imported_blocks = {block.name for block in doc.blocks} - existing_blocks
            _normalize_imported_block_colors(doc, imported_blocks)
            imported_block = doc.blocks[imported_name]
            texts = list(imported_block.query("TEXT MTEXT"))
            if index == 0 and not texts:
                for item_rotation in rotations:
                    imported_names[(symbol, item_rotation)] = imported_name
                break
            for text in texts:
                text.dxf.rotation = (
                    _upright_rotation_degrees(
                        float(text.dxf.get("rotation", 0.0)) + rotation
                    )
                    - rotation
                )
                if text.dxftype() == "TEXT":
                    flags = int(text.dxf.get("text_generation_flag", 0))
                    text.dxf.text_generation_flag = flags & ~6
            imported_names[(symbol, rotation)] = imported_name
    return imported_names


def _text_style(doc: ezdxf.EzDxf) -> str:
    base = "SLD_TEXT_STYLE"
    name = base
    suffix = 1
    while name in doc.styles:
        name = f"{base}_{suffix}"
        suffix += 1
    doc.styles.new(
        name,
        dxfattribs={"font": "txt.shx", "height": 0.0, "width": 1.0},
    )
    return name


def _entity_attribs(
    record: dict[str, Any],
    *,
    layer: str | None = None,
) -> dict[str, Any]:
    return {
        "layer": layer or _render_layer(record),
        "linetype": "BYLAYER",
        "ltscale": float(record.get("linetype_scale", 1.0)),
        "color": 256,
        "lineweight": int(record.get("lineweight", -1)),
    }


def _add_modelspace_entities(
    doc: ezdxf.EzDxf,
    layout_data: dict[str, Any],
    text_style: str,
) -> None:
    space = doc.modelspace()
    symbol_rotations: set[tuple[str, float]] = set()
    for placement in layout_data["device_placements"]:
        for device in placement["devices"]:
            symbol_rotations.add(
                (str(device["block"]), _rotation_key(device["rotation"]))
            )
    for transformer in layout_data["transformers"]:
        symbol_rotations.add(
            (
                str(transformer["symbol"]),
                _rotation_key(transformer.get("rotation", 0.0)),
            )
        )
    imported_names = _add_symbol_blocks(doc, symbol_rotations)

    for placement in layout_data["device_placements"]:
        layer = (
            "SLD_TBD_DASHED"
            if placement.get("status") in {"spare", "future"}
            else "SLD_DEVICES"
        )
        for device in placement["devices"]:
            space.add_blockref(
                imported_names[
                    (str(device["block"]), _rotation_key(device["rotation"]))
                ],
                tuple(device["position"]),
                dxfattribs={
                    "layer": layer,
                    "rotation": float(device["rotation"]),
                    "linetype": "BYLAYER",
                    "color": 256,
                },
            )
    for transformer in layout_data["transformers"]:
        space.add_blockref(
            imported_names[
                (
                    str(transformer["symbol"]),
                    _rotation_key(transformer.get("rotation", 0.0)),
                )
            ],
            tuple(transformer["position"]),
            dxfattribs={
                "layer": "SLD_DEVICES",
                "rotation": float(transformer.get("rotation", 0.0)),
                "linetype": "BYLAYER",
                "color": 256,
            },
        )
    for wire in layout_data["wires"]:
        space.add_line(
            tuple(wire["start"]),
            tuple(wire["end"]),
            dxfattribs={
                "layer": _wire_layer(wire),
                "linetype": "BYLAYER",
                "color": 256,
            },
        )
    for junction in layout_data["junctions"]:
        if not junction.get("filled", False):
            continue
        hatch = space.add_hatch(
            color=256,
            dxfattribs={
                "layer": "SLD_JUNCTIONS",
                "linetype": "BYLAYER",
                "color": 256,
            },
        )
        hatch.set_solid_fill(color=256)
        hatch.paths.add_edge_path().add_arc(
            tuple(junction["position"]),
            radius=float(junction["radius_mm"]),
            start_angle=0.0,
            end_angle=360.0,
        )

    for record in layout_data["template_entities"]:
        attribs = _entity_attribs(record, layer=_render_layer(record))
        entity_type = record["type"]
        if entity_type == "POINT":
            space.add_point(tuple(record["position"]), dxfattribs=attribs)
        elif entity_type == "LINE":
            space.add_line(
                tuple(record["start"]),
                tuple(record["end"]),
                dxfattribs=attribs,
            )
        elif entity_type == "LWPOLYLINE":
            space.add_lwpolyline(
                record["vertices"],
                format="xyseb",
                close=bool(record["closed"]),
                dxfattribs=attribs,
            )
        elif entity_type == "CIRCLE":
            space.add_circle(
                tuple(record["center"]),
                float(record["radius"]),
                dxfattribs=attribs,
            )
        elif entity_type == "ARC":
            space.add_arc(
                tuple(record["center"]),
                float(record["radius"]),
                float(record["start_angle"]),
                float(record["end_angle"]),
                dxfattribs=attribs,
            )
        else:
            raise DrawingError(
                f"unsupported template render entity type {entity_type!r}"
            )

    for record in layout_data["text_bounds"]:
        attributes: dict[str, Any] = {
            "layer": str(record["layer"]),
            "style": text_style,
            "rotation": float(record["rotation_degrees"]),
            "linetype": "BYLAYER",
            "color": 256,
        }
        position = tuple(record["insert"])
        if record["entity_type"] == "MTEXT":
            attributes.update(
                {
                    "char_height": float(record["height_mm"]),
                    "width": float(record["width_mm"]),
                    "attachment_point": int(record["attachment_point"]),
                    "line_spacing_factor": float(
                        record["line_spacing_factor"]
                    ),
                    "line_spacing_style": int(record["line_spacing_style"]),
                }
            )
            space.add_mtext(
                str(record["raw_text"]),
                dxfattribs={"insert": position, **attributes},
            )
        elif record["entity_type"] == "TEXT":
            attributes.update(
                {
                    "height": float(record["height_mm"]),
                    "width": float(record["width_factor"]),
                    "oblique": float(record["oblique_degrees"]),
                    "text_generation_flag": int(
                        record["text_generation_flag"]
                    )
                    & ~6,
                    "halign": int(record["halign"]),
                    "valign": int(record["valign"]),
                }
            )
            text = space.add_text(
                str(record["raw_text"]),
                dxfattribs={"insert": position, **attributes},
            )
            if "align_point" in record:
                text.dxf.align_point = tuple(record["align_point"])
        else:
            raise DrawingError(
                f"unsupported text entity type {record['entity_type']!r}"
            )


def _add_viewport(
    doc: ezdxf.EzDxf,
    layout: Any,
    bounds: list[float],
    denominator: float,
) -> Any:
    left, bottom, right, top = _FREE_AREA_MM
    center_x = (left + right) / 2.0
    center_y = (bottom + top) / 2.0
    paper_width, paper_height = _viewport_paper_size()
    model_width = float(bounds[2]) - float(bounds[0])
    model_height = float(bounds[3]) - float(bounds[1])
    if model_width <= 0.0 or model_height <= 0.0:
        raise DrawingError("layout drawing bounds must have positive width and height")
    view_width = paper_width * denominator
    view_height = paper_height * denominator
    if model_width > view_width + 1e-6 or model_height > view_height + 1e-6:
        raise DrawingError(
            f"drawing bounds do not fit the A1 viewport at 1:{denominator:g}"
        )
    viewport = layout.add_viewport(
        center=(center_x, center_y),
        size=(paper_width, paper_height),
        view_center_point=(
            (float(bounds[0]) + float(bounds[2])) / 2.0,
            (float(bounds[1]) + float(bounds[3])) / 2.0,
        ),
        view_height=view_height,
        dxfattribs={"layer": "SLD_VIEWPORT"},
    )
    viewport.dxf.flags = int(viewport.dxf.get("flags", 0)) | _VIEWPORT_LOCK_FLAG
    return viewport


def _add_title_status(
    doc: ezdxf.EzDxf,
    layout: Any,
    titleblock: Any,
    *,
    project_title_position: tuple[float, float],
    not_fitting: bool,
    diagnostic: bool,
    preview_scale: str | None,
    text_style: str,
) -> dict[str, Any] | None:
    if not not_fitting and not diagnostic:
        return None
    labels: list[str] = []
    if not_fitting:
        labels.append("NOT FITTING THE SHEET")
        if preview_scale:
            labels.append(f"PREVIEW SCALE {preview_scale}")
    labels.append(
        "DIAGNOSTIC DRAWING - NOT FOR ISSUE"
        if diagnostic
        else "NOT FOR ISSUE"
    )
    cell = _title_cell_bounds(
        doc,
        titleblock,
        project_title_position,
    )
    cell_width = cell[2] - cell[0]
    max_chars = max(1, int(cell_width / (3.0 * _TEXT_ADVANCE_FACTOR)))
    lines = [
        wrapped
        for label in labels
        for wrapped in textwrap.wrap(
            label,
            width=max_chars,
            break_long_words=True,
            break_on_hyphens=False,
        )
    ]
    layout.add_mtext(
        "\\P".join(lines),
        dxfattribs={
            "insert": (
                project_title_position[0],
                project_title_position[1] - 5.0,
            ),
            "char_height": 3.0,
            "width": cell_width,
            "style": text_style,
            "layer": "SLD_TBD",
            "linetype": "BYLAYER",
            "color": 256,
        },
    )
    return {
        "cell_width_mm": round(cell_width, 6),
        "text_height_mm": 3.0,
        "lines": lines,
        "estimated_widths_mm": [
            round(_estimate_text_width(line, 3.0), 6)
            for line in lines
        ],
    }


def _validate_document(
    doc: ezdxf.EzDxf,
    layout_data: dict[str, Any],
    viewport_handle: str,
    template_snapshot: dict[str, Any],
    project_title: str | None,
    template_title_entities: list[dict[str, str]] | None = None,
    project_title_updated_places: list[dict[str, Any]] | None = None,
    raw_dxf_text: str | None = None,
) -> dict[str, Any]:
    errors: list[str] = []
    audit = doc.audit()
    if audit.errors:
        errors.extend(
            f"ezdxf audit: {error}"
            for error in audit.errors
        )

    modelspace = doc.modelspace()
    inserts = list(modelspace.query("INSERT"))
    lines = [
        entity
        for entity in modelspace.query("LINE")
        if entity.dxf.layer
        in {"SLD_WIRES", "SLD_BUSBARS", "SLD_TBD_DASHED_WIRES"}
    ]
    texts = list(modelspace.query("TEXT MTEXT"))
    junctions = list(modelspace.query("HATCH[layer=='SLD_JUNCTIONS']"))
    expected_inserts = sum(
        len(placement["devices"])
        for placement in layout_data["device_placements"]
    ) + len(layout_data["transformers"])
    expected_counts = {
        "inserts": expected_inserts,
        "wires": len(layout_data["wires"]),
        "texts": len(layout_data["text_bounds"]),
        "junctions": len(layout_data["junctions"]),
    }
    actual_counts = {
        "inserts": len(inserts),
        "wires": len(lines),
        "texts": len(texts),
        "junctions": len(junctions),
    }
    for name, expected in expected_counts.items():
        actual = actual_counts[name]
        if actual != expected:
            errors.append(f"{name} count: expected {expected}, found {actual}")

    referenced_blocks = sorted(
        {
            entity.dxf.name
            for entity in doc.entitydb.values()
            if entity.dxftype() == "INSERT"
        }
    )
    for block_name in referenced_blocks:
        if block_name not in doc.blocks:
            errors.append(f"referenced block {block_name!r} is missing")

    used_layers = {
        entity.dxf.layer
        for entity in doc.entitydb.values()
        if entity.dxftype() in {
            "INSERT",
            "LINE",
            "TEXT",
            "MTEXT",
            "HATCH",
            "POINT",
            "LWPOLYLINE",
            "CIRCLE",
            "ARC",
            "OLE2FRAME",
        }
    }
    undefined_layers = sorted(name for name in used_layers if name not in doc.layers)
    if undefined_layers:
        errors.append(f"used layers are undefined: {', '.join(undefined_layers)}")

    for entity in modelspace:
        if entity.dxftype() not in {"LINE", "HATCH", "TEXT", "MTEXT", "INSERT"}:
            continue
        if entity.dxf.hasattr("true_color"):
            errors.append(
                f"model-space {entity.dxftype()} has an explicit true_color"
            )
        if int(entity.dxf.get("color", 256)) != 256:
            errors.append(
                f"model-space {entity.dxftype()} color is not BYLAYER"
            )
        if str(entity.dxf.get("linetype", "BYLAYER")).upper() != "BYLAYER":
            errors.append(
                f"model-space {entity.dxftype()} linetype is not BYLAYER"
            )

    sld_layer_colors = {}
    for layer in doc.layers:
        name = str(layer.dxf.name)
        if not name.startswith("SLD_"):
            continue
        color = int(layer.dxf.color)
        sld_layer_colors[name] = color
        if color != 7:
            errors.append(f"SLD layer {name!r} color is {color}, expected 7")

    symbol_blocks = sorted(
        name
        for name in (block.name for block in doc.blocks)
        if name.startswith(("legend-", "draft-"))
    )
    for block_name in symbol_blocks:
        for entity in doc.blocks[block_name]:
            if entity.dxf.hasattr("true_color"):
                errors.append(
                    f"symbol block {block_name!r} contains explicit true_color"
                )
            color = int(entity.dxf.get("color", 256))
            if color not in {0, 256}:
                errors.append(
                    f"symbol block {block_name!r} has fixed ACI color {color}"
                )

    for text in texts:
        rotation = float(text.dxf.get("rotation", 0.0)) % 360.0
        if rotation > 180.0:
            rotation -= 360.0
        if text.dxftype() == "TEXT":
            flags = int(text.dxf.get("text_generation_flag", 0))
            if flags & 2:
                errors.append(f"mirrored model-space text {text.dxf.text!r}")
            if flags & 4:
                errors.append(f"upside-down model-space text {text.dxf.text!r}")
        if rotation < -90.0 - 1e-6 or rotation > 90.0 + 1e-6:
            errors.append(
                f"non-upright model-space text rotation {rotation:.3f} degrees"
            )
    for insert in inserts:
        for text in insert.virtual_entities():
            if text.dxftype() not in {"TEXT", "MTEXT"}:
                continue
            rotation = float(text.dxf.get("rotation", 0.0)) % 360.0
            if rotation > 180.0:
                rotation -= 360.0
            if text.dxftype() == "TEXT":
                flags = int(text.dxf.get("text_generation_flag", 0))
                if flags & 2:
                    errors.append(f"mirrored block text {text.dxf.text!r}")
                if flags & 4:
                    errors.append(f"upside-down block text {text.dxf.text!r}")
            if rotation < -90.0 - 1e-6 or rotation > 90.0 + 1e-6:
                errors.append(
                    f"non-upright block text rotation {rotation:.3f} degrees"
                )

    viewport = doc.entitydb.get(viewport_handle)
    visible_bounds = None
    paper_bounds = None
    paper_center_mm = None
    view_center_mm = None
    viewport_locked = False
    if viewport is None or viewport.dxftype() != "VIEWPORT":
        errors.append("the drawing viewport is missing")
    else:
        paper_center = viewport.dxf.center
        paper_center_mm = [float(paper_center.x), float(paper_center.y)]
        paper_width = float(viewport.dxf.width)
        paper_height = float(viewport.dxf.height)
        paper_bounds = [
            float(paper_center.x) - paper_width / 2.0,
            float(paper_center.y) - paper_height / 2.0,
            float(paper_center.x) + paper_width / 2.0,
            float(paper_center.y) + paper_height / 2.0,
        ]
        left, bottom, right, top = _FREE_AREA_MM
        if (
            paper_bounds[0] < left - 1e-6
            or paper_bounds[1] < bottom - 1e-6
            or paper_bounds[2] > right + 1e-6
            or paper_bounds[3] > top + 1e-6
        ):
            errors.append("the paper-space viewport lies outside the A1 free area")
        flags = int(viewport.dxf.get("flags", 0))
        viewport_locked = bool(flags & _VIEWPORT_LOCK_FLAG)
        if not viewport_locked:
            errors.append("the paper-space viewport display is not locked")
        center = viewport.dxf.view_center_point
        view_center_mm = [float(center.x), float(center.y)]
        view_height = float(viewport.dxf.view_height)
        view_width = view_height * float(viewport.dxf.width) / float(
            viewport.dxf.height
        )
        visible_bounds = [
            float(center.x) - view_width / 2.0,
            float(center.y) - view_height / 2.0,
            float(center.x) + view_width / 2.0,
            float(center.y) + view_height / 2.0,
        ]
        drawing_bounds = layout_data.get("drawing_bounds_mm")
        if drawing_bounds is None:
            drawing_bounds = layout_data.get("quality_metrics", {}).get(
                "drawing_bounds_mm"
            )
        if drawing_bounds:
            expected_center = (
                (float(drawing_bounds[0]) + float(drawing_bounds[2])) / 2.0,
                (float(drawing_bounds[1]) + float(drawing_bounds[3])) / 2.0,
            )
            if (
                abs(float(center.x) - expected_center[0]) > 1e-5
                or abs(float(center.y) - expected_center[1]) > 1e-5
            ):
                errors.append(
                    "the viewport view center is not centered on the drawing bounds"
                )
        if drawing_bounds and (
            drawing_bounds[0] < visible_bounds[0] - 1e-5
            or drawing_bounds[1] < visible_bounds[1] - 1e-5
            or drawing_bounds[2] > visible_bounds[2] + 1e-5
            or drawing_bounds[3] > visible_bounds[3] + 1e-5
        ):
            errors.append(
                "the viewport visible bounds do not contain the layout drawing bounds"
            )
        extents = bbox.extents(modelspace, fast=False)
        if not extents.has_data:
            errors.append("model space has no measurable drawing extents")
        else:
            actual_bounds = [
                float(extents.extmin.x),
                float(extents.extmin.y),
                float(extents.extmax.x),
                float(extents.extmax.y),
            ]
            if (
                actual_bounds[0] < visible_bounds[0] - 1e-5
                or actual_bounds[1] < visible_bounds[1] - 1e-5
                or actual_bounds[2] > visible_bounds[2] + 1e-5
                or actual_bounds[3] > visible_bounds[3] + 1e-5
            ):
                errors.append(
                    "a model-space entity lies outside the viewport visible area"
                )

    preserved_counts, preservation_errors = _verify_template_snapshot(
        doc, template_snapshot
    )
    errors.extend(preservation_errors)
    if preserved_counts != template_snapshot["counts_by_type"]:
        errors.append("template entity counts by type changed")

    title_values = [
        attrib.dxf.text
        for layout in doc.layouts
        if layout.name.casefold() != "model"
        for insert in layout.query("INSERT")
        if insert.dxf.name == "TITLEBLOCK_A1"
        for attrib in insert.attribs
        if attrib.dxf.tag.casefold() == "project_title"
    ]
    title_definitions = [
        definition
        for definition in doc.blocks["TITLEBLOCK_A1"].query("ATTDEF")
        if definition.dxf.tag.casefold() == "project_title"
    ]
    project_title_filled = False
    title_entity_count = 0
    placeholder_count = 0
    embedded_mtext_values: list[dict[str, str]] = []
    raw_embedded_mtext_values: list[str] = []
    if project_title is not None:
        expected_title = " ".join(project_title.split())
        visible_titles = []
        for layout in doc.layouts:
            if layout.name.casefold() == "model":
                continue
            for entity in layout.query("TEXT MTEXT"):
                if " ".join(_entity_text(entity).split()) == expected_title:
                    visible_titles.append(entity)
            for insert in layout.query("INSERT"):
                for attrib in insert.attribs:
                    if attrib.dxf.tag.casefold() != "project_title":
                        continue
                    embedded_text = _plain_embedded_mtext(attrib)
                    if embedded_text:
                        embedded_mtext_values.append(
                            {
                                "place": "TITLEBLOCK_A1.ATTRIB:PROJECT_TITLE",
                                "text": embedded_text,
                            }
                        )
                        if embedded_text != expected_title:
                            errors.append(
                                "PROJECT_TITLE ATTRIB embedded MTEXT does not "
                                "match the requested title"
                            )
                    if (
                        int(attrib.dxf.get("flags", 0)) & 1 == 0
                        and " ".join(attrib.dxf.text.split())
                        == expected_title
                    ):
                        visible_titles.append(attrib)
        title_entity_count = len(visible_titles)
        if title_values != [project_title]:
            errors.append("PROJECT_TITLE attribute was not filled with the requested title")
        if [
            str(definition.dxf.text)
            for definition in title_definitions
        ] != [project_title]:
            errors.append("PROJECT_TITLE ATTDEF was not filled with the requested title")
        for definition in title_definitions:
            embedded_text = _plain_embedded_mtext(definition)
            if embedded_text:
                embedded_mtext_values.append(
                    {
                        "place": "TITLEBLOCK_A1.ATTDEF:PROJECT_TITLE",
                        "text": embedded_text,
                    }
                )
                if embedded_text != expected_title:
                    errors.append(
                        "PROJECT_TITLE ATTDEF embedded MTEXT does not match "
                        "the requested title"
                    )
        if title_entity_count != 1:
            errors.append(
                "expected exactly one visible project title in paper space, "
                f"found {title_entity_count}"
            )

        for layout in doc.layouts:
            if layout.name.casefold() == "model":
                continue
            placeholder_count += sum(
                _entity_text(entity).strip().casefold()
                == _DEFAULT_PROJECT_TITLE.casefold()
                for entity in layout.query("TEXT MTEXT")
            )
            placeholder_count += sum(
                str(attrib.dxf.text).strip().casefold()
                == _DEFAULT_PROJECT_TITLE.casefold()
                for insert in layout.query("INSERT")
                for attrib in insert.attribs
            )
        for block in doc.blocks:
            placeholder_count += sum(
                _entity_text(entity).strip().casefold()
                == _DEFAULT_PROJECT_TITLE.casefold()
                for entity in block.query("TEXT MTEXT ATTDEF")
            )
            placeholder_count += sum(
                _plain_embedded_mtext(entity).casefold()
                == _DEFAULT_PROJECT_TITLE.casefold()
                for entity in block.query("ATTDEF")
                if entity.has_embedded_mtext_entity
            )
        for layout in doc.layouts:
            if layout.name.casefold() == "model":
                continue
            placeholder_count += sum(
                _plain_embedded_mtext(attrib).casefold()
                == _DEFAULT_PROJECT_TITLE.casefold()
                for insert in layout.query("INSERT")
                for attrib in insert.attribs
                if attrib.dxf.tag.casefold() == "project_title"
                and attrib.has_embedded_mtext_entity
            )
        if placeholder_count:
            errors.append(
                "template default project title remains in paper space or blocks"
            )
        if raw_dxf_text is not None:
            raw_embedded_mtext_values = _raw_embedded_mtext_texts(raw_dxf_text)
            expected_raw_values = [
                entity.virtual_mtext_entity().text
                for entity in title_definitions
                if entity.has_embedded_mtext_entity
            ]
            expected_raw_values.extend(
                attrib.virtual_mtext_entity().text
                for layout in doc.layouts
                if layout.name.casefold() != "model"
                for insert in layout.query("INSERT")
                if insert.dxf.name == "TITLEBLOCK_A1"
                for attrib in insert.attribs
                if attrib.dxf.tag.casefold() == "project_title"
                and attrib.has_embedded_mtext_entity
            )
            remaining_raw_values = list(raw_embedded_mtext_values)
            for expected_raw_value in expected_raw_values:
                try:
                    remaining_raw_values.remove(expected_raw_value)
                except ValueError:
                    errors.append(
                        "raw DXF embedded MTEXT does not contain the updated "
                        "PROJECT_TITLE content"
                    )
            if any(
                _DEFAULT_PROJECT_TITLE.casefold() in value.casefold()
                for value in raw_embedded_mtext_values
            ):
                errors.append(
                    "raw DXF embedded MTEXT still contains the template "
                    "PROJECT_TITLE default"
                )
        project_title_filled = (
            title_values == [project_title]
            and [str(definition.dxf.text) for definition in title_definitions]
            == [project_title]
            and all(item["text"] == expected_title for item in embedded_mtext_values)
            and not any(
                _DEFAULT_PROJECT_TITLE.casefold() in value.casefold()
                for value in raw_embedded_mtext_values
            )
            and title_entity_count == 1
            and placeholder_count == 0
        )

    return {
        "passed": not errors,
        "errors": errors,
        "audit_errors": len(audit.errors),
        "expected_counts": expected_counts,
        "actual_counts": actual_counts,
        "referenced_blocks": referenced_blocks,
        "used_layers": sorted(used_layers),
        "sld_layer_colors": dict(sorted(sld_layer_colors.items())),
        "symbol_blocks": symbol_blocks,
        "viewport_paper_center_mm": paper_center_mm,
        "viewport_view_center_mm": view_center_mm,
        "viewport_paper_bounds_mm": paper_bounds,
        "viewport_display_locked": viewport_locked,
        "viewport_visible_bounds_mm": visible_bounds,
        "project_title_filled": project_title_filled,
        "project_title_updated_places": project_title_updated_places or [],
        "visible_project_title_count": title_entity_count,
        "project_title_embedded_mtext_values": embedded_mtext_values,
        "raw_embedded_mtext_values": raw_embedded_mtext_values,
        "template_title_entity": template_title_entities or [],
        "template_default_title_count": placeholder_count,
        "template_entity_counts_by_type": template_snapshot["counts_by_type"],
        "template_preserved_entity_counts_by_type": preserved_counts,
    }


def _write_report(
    output_dir: Path,
    *,
    layout_report: dict[str, Any],
    template_path: Path,
    project_title: str | None,
    viewport_scale: float | None = None,
    is_preview: bool = False,
    text_heights: dict[str, float] | None = None,
    validation: dict[str, Any] | None = None,
    diagnostic_draw: bool = False,
    drawing_written: bool = False,
    unfilled_fields: list[dict[str, str]] | None = None,
    template_title_entities: list[dict[str, str]] | None = None,
    project_title_updated_places: list[dict[str, Any]] | None = None,
    title_status_layout: dict[str, Any] | None = None,
    dxf_version: str | None = None,
) -> dict[str, Any]:
    metrics = layout_report.get("quality_metrics", {})
    report: dict[str, Any] = {
        "schema_version": 1,
        "status": "failed",
        "drawing_written": drawing_written,
        "diagnostic_draw": diagnostic_draw,
        "not_for_issue": bool(diagnostic_draw or is_preview),
        "layout_status": layout_report.get("status", "failed"),
        "sheet_fit_mode": layout_report.get("sheet_fit_mode", "enforce"),
        "layout_errors": layout_report.get("errors", []),
        "layout_warnings": layout_report.get("warnings", []),
        "warnings": [],
        "drawing_markings": (
            (["NOT FITTING THE SHEET"] if metrics.get("sheet_fits") is False else [])
            + (["DIAGNOSTIC DRAWING"] if diagnostic_draw else [])
        ),
        "layout_scale": metrics.get("selected_scale"),
        "template_dxf": str(template_path),
        "dxf_version": dxf_version,
        "project_title": project_title,
        "project_title_filled": False,
        "template_title_entity": template_title_entities or [],
        "project_title_updated_places": project_title_updated_places or [],
        "title_status_layout": title_status_layout,
        "unfilled_titleblock_fields": unfilled_fields or [],
        "viewport_scale": (
            {
                "scale": _scale_label(viewport_scale),
                "denominator": viewport_scale,
                "is_preview": is_preview,
            }
            if viewport_scale is not None
            else None
        ),
        "required_size_on_paper_mm": metrics.get("drawing_size_on_paper_mm"),
        "usable_area_mm": metrics.get("usable_area_mm"),
        "shortfall_mm": None,
        "text_height_on_paper_mm": text_heights,
        "validation": validation,
        "manual_verification": _MANUAL_VERIFICATION,
        "linetype_scale_settings": {
            "LTSCALE": 1.0,
            "PSLTSCALE": 1,
            "MSLTSCALE": 1,
            "reason": (
                "Use the existing 4 mm dash / 2 mm gap pattern in model units; "
                "LTSCALE and PSLTSCALE are stored in the DXF. MSLTSCALE is an "
                "AutoCAD system variable, not a supported DXF header variable, "
                "so confirm it is 1 in AutoCAD."
            ),
        },
        "layer_styles": {
            name: {
                "aci_color": color,
                "lineweight_mm": lineweight / 100.0,
                "plot": name != "SLD_VIEWPORT",
                "linetype": _LAYER_LINETYPES.get(name, "CONTINUOUS"),
            }
            for name, (color, lineweight) in sorted(_LAYER_STYLES.items())
        },
    }
    sheet_fit = layout_report.get("checks", {}).get("sheet_fit", {})
    if sheet_fit.get("shortfall_mm") is not None:
        report["shortfall_mm"] = sheet_fit["shortfall_mm"]
    elif metrics.get("drawing_size_on_paper_mm") and metrics.get("usable_area_mm"):
        required_width, required_height = metrics["drawing_size_on_paper_mm"]
        usable_width, usable_height = metrics["usable_area_mm"]
        report["shortfall_mm"] = [
            round(max(0.0, required_width - usable_width), 6),
            round(max(0.0, required_height - usable_height), 6),
        ]
    return report


def generate_drawing(
    station_model_path: str | Path,
    output_dir: str | Path,
    *,
    template_dxf: str | Path | None = None,
    project_title: str | None = None,
    scale: str = "auto",
    sheet_fit: str = "enforce",
    debug_draw: bool = False,
) -> tuple[Path | None, Path, dict[str, Any]]:
    model_path = Path(station_model_path)
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    layout_output = output / "layout"
    layout_files = {
        "json": layout_output / "layout.json",
        "report": layout_output / "layout-report.json",
    }
    try:
        generate_layout(
            model_path,
            layout_output,
            debug_draw=debug_draw,
            scale=scale,
            sheet_fit=sheet_fit,
        )
    except LayoutError:
        if not all(path.exists() for path in layout_files.values()):
            raise

    if not all(path.exists() for path in layout_files.values()):
        raise DrawingError("layout stage did not produce layout.json and its report")
    layout_data = json.loads(layout_files["json"].read_text(encoding="utf-8"))
    layout_report = json.loads(layout_files["report"].read_text(encoding="utf-8"))
    layout_data["quality_metrics"] = layout_report.get("quality_metrics", {})
    title = project_title.strip() if project_title is not None else None
    if project_title is not None and not title:
        raise DrawingError("--project-title must not be empty")
    template_path = Path(template_dxf) if template_dxf else DEFAULT_TEMPLATE_DXF
    report_path = output / "draw-report.json"
    drawing_path = output / "drawing.dxf"

    layout_failed = layout_report.get("status") != "passed"
    if layout_failed and not debug_draw:
        report = _write_report(
            output,
            layout_report=layout_report,
            template_path=template_path,
            project_title=title,
        )
        _write_json(report_path, report)
        return None, report_path, report

    if not template_path.is_file():
        raise DrawingError(
            f"template DXF does not exist: {template_path}; pass --template-dxf"
        )
    doc = ezdxf.readfile(template_path)
    source_version = doc.dxfversion
    if source_version < _MIN_DXF_VERSION:
        raise DrawingError(
            "template DXF must be AutoCAD 2018 (AC1032) or newer; "
            f"found {source_version}"
        )
    layout = _paper_layout(doc)
    titleblock = _titleblock_insert(layout, doc)
    template_snapshot = _snapshot_template(doc)
    unfilled_fields = _unfilled_titleblock_fields(titleblock, doc)
    template_title_entities, project_title_updated_places = _replace_project_title(
        doc,
        layout,
        titleblock,
        title,
    )
    title_attribute = next(
        attrib
        for attrib in titleblock.attribs
        if attrib.dxf.tag.casefold() == "project_title"
    )

    viewport_scale, is_preview = _needed_scale(layout_data)
    drawing_bounds = layout_data.get(
        "drawing_bounds_mm",
        layout_data["quality_metrics"].get("drawing_bounds_mm"),
    )
    if not isinstance(drawing_bounds, list) or len(drawing_bounds) != 4:
        raise DrawingError("layout.json does not contain valid drawing bounds")

    used_layers = _used_layers(layout_data)
    if is_preview or layout_failed:
        used_layers.add("SLD_TBD")
    _ensure_dashed_linetype(doc, layout_data)
    _ensure_layers(doc, used_layers)
    text_style = _text_style(doc)
    _add_modelspace_entities(doc, layout_data, text_style)
    _ensure_sld_layer_colors(doc)
    viewport = _add_viewport(doc, layout, drawing_bounds, viewport_scale)
    preview_label = _scale_label(viewport_scale) if is_preview else None
    title_status_layout = _add_title_status(
        doc,
        layout,
        titleblock,
        project_title_position=(
            float(title_attribute.dxf.insert.x),
            float(title_attribute.dxf.insert.y),
        ),
        not_fitting=not layout_data["quality_metrics"]["sheet_fits"],
        diagnostic=layout_failed,
        preview_scale=preview_label,
        text_style=text_style,
    )

    doc.header["$INSUNITS"] = 4
    doc.header["$MEASUREMENT"] = 1
    doc.header["$LTSCALE"] = 1.0
    doc.header["$PSLTSCALE"] = 1
    doc.header["$FILLMODE"] = 1
    with _fixed_dxf_metadata():
        doc.saveas(drawing_path)
    reopened = ezdxf.readfile(drawing_path)
    if reopened.dxfversion != source_version:
        raise DrawingError(
            f"DXF version changed from {source_version} to {reopened.dxfversion}"
        )
    validation = _validate_document(
        reopened,
        layout_data,
        viewport.dxf.handle,
        template_snapshot,
        title,
        template_title_entities,
        project_title_updated_places,
        drawing_path.read_text(encoding="utf-8", errors="replace"),
    )
    metrics = layout_data["quality_metrics"]
    actual_text_height = float(layout_data["text_height_model_mm"]) / viewport_scale
    smallest_text_height = (
        float(metrics["smallest_text_height_mm"]) / viewport_scale
    )
    text_heights = {
        "nominal_mm": round(actual_text_height, 6),
        "smallest_mm": round(smallest_text_height, 6),
        "layout_nominal_mm": float(metrics["text_height_paper_mm"]),
    }
    report = _write_report(
        output,
        layout_report=layout_report,
        template_path=template_path,
        project_title=title,
        viewport_scale=viewport_scale,
        is_preview=is_preview,
        text_heights=text_heights,
        validation=validation,
        diagnostic_draw=layout_failed,
        drawing_written=True,
        unfilled_fields=unfilled_fields,
        template_title_entities=template_title_entities,
        project_title_updated_places=project_title_updated_places,
        title_status_layout=title_status_layout,
        dxf_version=source_version,
    )
    report["status"] = (
        "passed"
        if validation["passed"] and not layout_failed
        else "failed"
    )
    report["project_title_filled"] = validation["project_title_filled"]
    report["layer_styles"] = {
        name: {
            "aci_color": color,
            "lineweight_mm": (
                float(reopened.layers.get(name).dxf.lineweight) / 100.0
            ),
            "plot": bool(reopened.layers.get(name).dxf.plot),
            "linetype": str(reopened.layers.get(name).dxf.linetype),
        }
        for name, color in validation["sld_layer_colors"].items()
    }
    report["not_for_issue"] = bool(
        is_preview or layout_failed or actual_text_height < 2.0
    )
    if smallest_text_height < 2.0:
        report["warnings"].append(
            "smallest text height on paper is "
            f"{smallest_text_height:.3f} mm at {_scale_label(viewport_scale)}, "
            "below 2.0 mm"
        )
    report["viewport"] = {
        "paper_center_mm": validation["viewport_paper_center_mm"],
        "view_center_model_mm": validation["viewport_view_center_mm"],
        "paper_size_mm": [
            round(float(viewport.dxf.width), 6),
            round(float(viewport.dxf.height), 6),
        ],
        "visible_model_bounds_mm": validation["viewport_visible_bounds_mm"],
        "paper_bounds_mm": validation["viewport_paper_bounds_mm"],
        "border_layer": "SLD_VIEWPORT",
        "border_plotted": False,
        "display_locked": validation["viewport_display_locked"],
    }
    report["dxf_entity_counts"] = validation["actual_counts"]
    report["dxf_version"] = reopened.dxfversion
    report["manual_verification"] = _MANUAL_VERIFICATION
    _write_json(report_path, report)
    return drawing_path, report_path, report


def _print_manual_verification(items: list[str]) -> None:
    print("Manual verification in AutoCAD:")
    for item in items:
        print(f"- {item}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a deterministic model-space DXF from a station model."
    )
    parser.add_argument("station_model", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--template-dxf", type=Path, default=DEFAULT_TEMPLATE_DXF)
    parser.add_argument("--project-title")
    parser.add_argument("--scale", default="auto")
    parser.add_argument(
        "--sheet-fit",
        choices=("enforce", "report"),
        default="enforce",
    )
    parser.add_argument(
        "--debug-draw",
        action="store_true",
        help="write a clearly marked diagnostic DXF when layout checks fail",
    )
    args = parser.parse_args(argv)
    try:
        drawing_path, report_path, report = generate_drawing(
            args.station_model,
            args.out,
            template_dxf=args.template_dxf,
            project_title=args.project_title,
            scale=args.scale,
            sheet_fit=args.sheet_fit,
            debug_draw=args.debug_draw,
        )
    except (
        StationModelError,
        BayTemplateError,
        LayoutError,
        DrawingError,
        OSError,
        ezdxf.DXFError,
    ) as exc:
        print(f"DXF drawing failed: {exc}", file=sys.stderr)
        return 1
    if drawing_path is not None:
        print(f"DXF: {drawing_path}")
    print(f"Draw report: {report_path}")
    _print_manual_verification(report["manual_verification"])
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
