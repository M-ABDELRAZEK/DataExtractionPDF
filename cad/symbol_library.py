"""Compile SVG-based symbol sets into editable DXF blocks and a catalogue."""
from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from typing import Any
import xml.etree.ElementTree as ET

import ezdxf
from ezdxf import bbox


SVG_TO_MM = 1.0
SNAP_GRID_MM = 1.0
SVG_FONT_CAP_HEIGHT_RATIO = 0.72
DEFAULT_LINEWEIGHT = 25
BLOCK_ENTITY_LAYER = "0"
CONNECTION_APPID = "SLD_CONNECTION"
CATALOGUE_LAYER = "SLD_CATALOGUE"
CATALOGUE_MARKER_LAYER = "SLD_CATALOGUE_POINTS"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SYMBOL_SETS_DIR = PROJECT_ROOT / "assets" / "symbols"
DEFAULT_SYMBOL_SET = "legend"
DEFAULT_CATALOGUE_DIR = PROJECT_ROOT / "output" / "symbol-library"
_DXF_METADATA_LOCK = threading.Lock()

_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_NUMBER_RE = re.compile(_NUMBER)
_PATH_TOKEN_RE = re.compile(rf"[A-Za-z]|{_NUMBER}")
_TRANSFORM_RE = re.compile(rf"([A-Za-z]+)\s*\(([^)]*)\)")
_BLOCK_NAME_RE = re.compile(r"^[A-Za-z0-9_$-]+$")
_SVG_STYLE_KEYS = {"fill", "stroke", "stroke-width", "stroke-dasharray"}


class SymbolLibraryError(ValueError):
    """Invalid source symbol or unsupported SVG construct."""


@dataclass(frozen=True)
class ConnectionPoint:
    name: str
    x: float
    y: float
    orientation: str


@dataclass(frozen=True)
class BlockConnectionPoint:
    name: str
    x_mm: float
    y_mm: float
    orientation: str


@dataclass(frozen=True)
class SymbolDefinition:
    block_name: str
    name: str
    view_box: tuple[float, float, float, float]
    svg: str
    connection_points: tuple[ConnectionPoint, ...]
    source: Path


@dataclass(frozen=True)
class CataloguePlacement:
    symbol: SymbolDefinition
    insert: tuple[float, float]
    label: str
    label_insert: tuple[float, float]


@dataclass(frozen=True)
class Affine:
    a: float = 1.0
    b: float = 0.0
    c: float = 0.0
    d: float = 1.0
    e: float = 0.0
    f: float = 0.0

    def __matmul__(self, other: Affine) -> Affine:
        return Affine(
            self.a * other.a + self.c * other.b,
            self.b * other.a + self.d * other.b,
            self.a * other.c + self.c * other.d,
            self.b * other.c + self.d * other.d,
            self.a * other.e + self.c * other.f + self.e,
            self.b * other.e + self.d * other.f + self.f,
        )

    def point(self, x: float, y: float) -> tuple[float, float]:
        return (
            SVG_TO_MM * (self.a * x + self.c * y + self.e),
            -SVG_TO_MM * (self.b * x + self.d * y + self.f),
        )

    def vector(self, x: float, y: float) -> tuple[float, float]:
        return (
            SVG_TO_MM * (self.a * x + self.c * y),
            -SVG_TO_MM * (self.b * x + self.d * y),
        )


@dataclass(frozen=True)
class PathSegment:
    kind: str
    start: tuple[float, float]
    end: tuple[float, float]
    arc: tuple[float, ...] | None = None


@dataclass
class PathSubpath:
    start: tuple[float, float]
    segments: list[PathSegment]


def _finite_number(value: Any, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SymbolLibraryError(f"{context}: expected a number")
    number = float(value)
    if not math.isfinite(number):
        raise SymbolLibraryError(f"{context}: expected a finite number")
    return number


def _svg_number(value: str, context: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise SymbolLibraryError(f"{context}: expected a number, got {value!r}") from exc
    if not math.isfinite(number):
        raise SymbolLibraryError(f"{context}: expected a finite number")
    return number


def _parse_view_box(value: Any, context: str) -> tuple[float, float, float, float]:
    if not isinstance(value, str):
        raise SymbolLibraryError(f"{context}.viewBox: expected four numbers")
    parts = re.split(r"[\s,]+", value.strip())
    if len(parts) != 4:
        raise SymbolLibraryError(f"{context}.viewBox: expected four numbers")
    try:
        values = tuple(float(part) for part in parts)
    except ValueError as exc:
        raise SymbolLibraryError(f"{context}.viewBox: contains an invalid number") from exc
    if not all(math.isfinite(part) for part in values):
        raise SymbolLibraryError(f"{context}.viewBox: values must be finite")
    if values[2] <= 0 or values[3] <= 0:
        raise SymbolLibraryError(f"{context}.viewBox: width and height must be positive")
    return values[0], values[1], values[2], values[3]


def _parse_connection_points(value: Any, context: str) -> tuple[ConnectionPoint, ...]:
    if not isinstance(value, list) or not value:
        raise SymbolLibraryError(f"{context}.terminals: at least one named connection point is required")
    points: list[ConnectionPoint] = []
    seen: set[str] = set()
    for index, raw in enumerate(value):
        item_context = f"{context}.terminals[{index}]"
        if not isinstance(raw, dict):
            raise SymbolLibraryError(f"{item_context}: expected an object")
        name = raw.get("id")
        if not isinstance(name, str) or not name.strip():
            raise SymbolLibraryError(f"{item_context}.id: expected a non-empty name")
        if name in seen:
            raise SymbolLibraryError(f"{item_context}.id: duplicate connection point {name!r}")
        seen.add(name)
        orientation = raw.get("orientation", "")
        if not isinstance(orientation, str):
            raise SymbolLibraryError(f"{item_context}.orientation: expected a string")
        points.append(
            ConnectionPoint(
                name,
                _finite_number(raw.get("x"), f"{item_context}.x"),
                _finite_number(raw.get("y"), f"{item_context}.y"),
                orientation,
            )
        )
    return tuple(points)


def load_symbol_set(source_dir: str | Path) -> tuple[SymbolDefinition, ...]:
    """Load and validate every JSON symbol in a swappable source directory."""
    directory = Path(source_dir)
    if not directory.is_dir():
        raise SymbolLibraryError(f"Symbol source directory does not exist: {directory}")
    files = sorted(directory.glob("*.json"))
    if not files:
        raise SymbolLibraryError(f"No symbol JSON files found in: {directory}")
    symbols: list[SymbolDefinition] = []
    seen_names: set[str] = set()
    for source in files:
        context = str(source)
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SymbolLibraryError(
                f"{context}:{exc.lineno}:{exc.colno}: invalid JSON: {exc.msg}"
            ) from exc
        except UnicodeError as exc:
            raise SymbolLibraryError(f"{context}: invalid UTF-8 JSON text: {exc}") from exc
        except OSError as exc:
            raise SymbolLibraryError(f"{context}: could not read symbol: {exc}") from exc
        if not isinstance(data, dict):
            raise SymbolLibraryError(f"{context}: expected a JSON object")
        block_name = data.get("id")
        if not isinstance(block_name, str) or not _BLOCK_NAME_RE.fullmatch(block_name):
            raise SymbolLibraryError(
                f"{context}.id: expected a DXF-safe block identifier "
                "(letters, digits, underscore, dollar, or hyphen)"
            )
        normalized_block_name = block_name.casefold()
        if normalized_block_name in seen_names:
            raise SymbolLibraryError(f"{context}.id: duplicate block identifier {block_name!r}")
        seen_names.add(normalized_block_name)
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise SymbolLibraryError(f"{context}.name: expected a non-empty display name")
        svg = data.get("svg")
        if not isinstance(svg, str) or not svg.strip():
            raise SymbolLibraryError(f"{context}.svg: expected non-empty SVG markup")
        symbols.append(
            SymbolDefinition(
                block_name=block_name,
                name=name,
                view_box=_parse_view_box(data.get("viewBox"), context),
                svg=svg,
                connection_points=_parse_connection_points(data.get("terminals"), context),
                source=source,
            )
        )
    return tuple(symbols)


def symbol_set_paths(symbol_set: str = DEFAULT_SYMBOL_SET) -> tuple[Path, Path]:
    """Return the source and compiled-library paths for a named asset symbol set."""
    if not isinstance(symbol_set, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", symbol_set):
        raise SymbolLibraryError(f"Invalid symbol-set name: {symbol_set!r}")
    set_dir = SYMBOL_SETS_DIR / symbol_set
    return set_dir / "source", set_dir / "symbol-library.dxf"


def connection_points_from_block(
    library: ezdxf.EzDxf, block_name: str
) -> tuple[BlockConnectionPoint, ...]:
    """Read named millimetre connection points from a compiled block's XDATA."""
    try:
        block = library.blocks[block_name]
    except KeyError as exc:
        raise SymbolLibraryError(f"Symbol block {block_name!r} is missing from the library") from exc
    points: list[BlockConnectionPoint] = []
    seen: set[str] = set()
    for entity in block:
        if entity.dxftype() != "POINT" or not entity.has_xdata(CONNECTION_APPID):
            continue
        values = [
            tag.value for tag in entity.get_xdata(CONNECTION_APPID) if tag.code == 1000
        ]
        if len(values) != 2 or not all(isinstance(value, str) for value in values):
            raise SymbolLibraryError(
                f"Block {block_name!r} has malformed connection-point XDATA"
            )
        name, orientation = values
        if name in seen:
            raise SymbolLibraryError(
                f"Block {block_name!r} has duplicate connection point {name!r}"
            )
        seen.add(name)
        location = entity.dxf.location
        points.append(
            BlockConnectionPoint(name, float(location.x), float(location.y), orientation)
        )
    return tuple(points)


def load_symbol_library(symbol_set: str = DEFAULT_SYMBOL_SET) -> ezdxf.EzDxf:
    """Load a compiled symbol set from assets and validate it against its source JSON."""
    source_dir, library_path = symbol_set_paths(symbol_set)
    if not library_path.is_file():
        raise SymbolLibraryError(
            f"Compiled symbol library is missing: {library_path}; "
            "run python -m cad.symbol_library to generate it"
        )
    try:
        library = ezdxf.readfile(library_path)
    except (OSError, ezdxf.DXFError) as exc:
        raise SymbolLibraryError(f"Could not read symbol library {library_path}: {exc}") from exc
    if library.header.get("$INSUNITS") != 4:
        raise SymbolLibraryError(f"{library_path}: expected a millimetre DXF library")
    for symbol in load_symbol_set(source_dir):
        points = connection_points_from_block(library, symbol.block_name)
        expected = {
            point.name: (point.x * SVG_TO_MM, -point.y * SVG_TO_MM, point.orientation)
            for point in symbol.connection_points
        }
        actual = {
            point.name: (point.x_mm, point.y_mm, point.orientation) for point in points
        }
        if set(actual) != set(expected) or any(
            not (
                math.isclose(actual[name][0], expected[name][0], abs_tol=1e-8)
                and math.isclose(actual[name][1], expected[name][1], abs_tol=1e-8)
                and actual[name][2] == expected[name][2]
            )
            for name in expected.keys() & actual.keys()
        ):
            raise SymbolLibraryError(
                f"{library_path}: block {symbol.block_name!r} has stale or invalid "
                "connection points; regenerate the library"
            )
    return library


def _numbers(value: str, context: str) -> list[float]:
    tokens = _NUMBER_RE.findall(value)
    remainder = _NUMBER_RE.sub("", value)
    if remainder.strip(" ,\t\r\n"):
        raise SymbolLibraryError(f"{context}: unsupported numeric syntax {value!r}")
    values = [float(token) for token in tokens]
    if not all(math.isfinite(number) for number in values):
        raise SymbolLibraryError(f"{context}: values must be finite")
    return values


def _parse_transform(value: str, context: str) -> Affine:
    result = Affine()
    position = 0
    for match in _TRANSFORM_RE.finditer(value):
        if value[position:match.start()].strip(" ,\t\r\n"):
            raise SymbolLibraryError(f"{context}: invalid transform syntax {value!r}")
        name = match.group(1)
        args = _numbers(match.group(2), context)
        if name == "matrix" and len(args) == 6:
            local = Affine(*args)
        elif name == "translate" and len(args) in (1, 2):
            local = Affine(e=args[0], f=args[1] if len(args) == 2 else 0.0)
        elif name == "scale" and len(args) in (1, 2):
            local = Affine(a=args[0], d=args[1] if len(args) == 2 else args[0])
        elif name == "rotate" and len(args) in (1, 3):
            angle = math.radians(args[0])
            rotation = Affine(
                a=math.cos(angle),
                b=math.sin(angle),
                c=-math.sin(angle),
                d=math.cos(angle),
            )
            if len(args) == 3:
                cx, cy = args[1], args[2]
                local = Affine(e=cx, f=cy) @ rotation @ Affine(e=-cx, f=-cy)
            else:
                local = rotation
        elif name == "skewX" and len(args) == 1:
            local = Affine(c=math.tan(math.radians(args[0])))
        elif name == "skewY" and len(args) == 1:
            local = Affine(b=math.tan(math.radians(args[0])))
        else:
            raise SymbolLibraryError(f"{context}: unsupported SVG transform {name}({match.group(2)})")
        result = result @ local
        position = match.end()
    if not _TRANSFORM_RE.search(value) or value[position:].strip(" ,\t\r\n"):
        raise SymbolLibraryError(f"{context}: invalid transform syntax {value!r}")
    return result


def _style(parent: dict[str, str], node: ET.Element) -> dict[str, str]:
    style = dict(parent)
    for key in _SVG_STYLE_KEYS:
        if key in node.attrib:
            style[key] = node.attrib[key]
    return style


def _check_attributes(node: ET.Element, allowed: set[str], context: str) -> None:
    unsupported = set(node.attrib) - allowed
    if unsupported:
        name = sorted(unsupported)[0]
        raise SymbolLibraryError(f"{context}: unsupported SVG attribute {name!r}")


def _color(value: str, context: str) -> int | None:
    normalized = value.strip().lower()
    if normalized == "none":
        return None
    if normalized in {"black", "#000", "#000000"}:
        return 7
    raise SymbolLibraryError(f"{context}: unsupported SVG color {value!r}")


def _linetype(doc: ezdxf.EzDxf, dasharray: str) -> str:
    if dasharray.strip().lower() in {"", "none"}:
        return "CONTINUOUS"
    values = _numbers(dasharray, "stroke-dasharray")
    if not values or any(value <= 0 for value in values):
        raise SymbolLibraryError("stroke-dasharray values must be positive")
    if len(values) % 2:
        values *= 2
    name = "SVG_DASH_" + "_".join(f"{value:g}".replace(".", "_") for value in values)
    if not doc.linetypes.has_entry(name):
        elements = [
            value if index % 2 == 0 else -value
            for index, value in enumerate(values)
        ]
        pattern = [sum(values), *elements]
        doc.linetypes.new(
            name,
            dxfattribs={"description": f"SVG dash pattern {dasharray}", "pattern": pattern},
        )
    return name


def _stroke_attributes(
    doc: ezdxf.EzDxf, style: dict[str, str], context: str
) -> dict[str, Any] | None:
    color = _color(style.get("stroke", "none"), context)
    if color is None:
        return None
    width_values = _numbers(style.get("stroke-width", "1"), context)
    if len(width_values) != 1 or width_values[0] < 0:
        raise SymbolLibraryError(f"{context}: stroke-width must be one non-negative number")
    return {
        "layer": BLOCK_ENTITY_LAYER,
        "color": 0,
        "lineweight": -2,
        "linetype": _linetype(doc, style.get("stroke-dasharray", "")),
    }


def _ellipse_axes(
    u: tuple[float, float],
    v: tuple[float, float],
) -> tuple[tuple[float, float], float, float]:
    s11 = u[0] * u[0] + v[0] * v[0]
    s22 = u[1] * u[1] + v[1] * v[1]
    s12 = u[0] * u[1] + v[0] * v[1]
    angle = 0.5 * math.atan2(2.0 * s12, s11 - s22)
    major_length = math.sqrt(max(0.0, 0.5 * (s11 + s22 + math.hypot(s11 - s22, 2.0 * s12))))
    minor_length = math.sqrt(max(0.0, 0.5 * (s11 + s22 - math.hypot(s11 - s22, 2.0 * s12))))
    if major_length <= 1e-12 or minor_length <= 1e-12:
        raise SymbolLibraryError("SVG transform collapsed an arc/circle to a line")
    return (
        (math.cos(angle) * major_length, math.sin(angle) * major_length),
        minor_length / major_length,
        angle,
    )


def _ellipse_parameter(
    angle: float,
    u: tuple[float, float],
    v: tuple[float, float],
    major_axis: tuple[float, float],
    ratio: float,
) -> float:
    major_length = math.hypot(*major_axis)
    ex = major_axis[0] / major_length
    ey = major_axis[1] / major_length
    px = u[0] * math.cos(angle) + v[0] * math.sin(angle)
    py = u[1] * math.cos(angle) + v[1] * math.sin(angle)
    first = (px * ex + py * ey) / major_length
    second = (-px * ey + py * ex) / (major_length * ratio)
    return math.atan2(second, first) % (2.0 * math.pi)


def _add_ellipse_or_arc(
    space: Any,
    center: tuple[float, float],
    u: tuple[float, float],
    v: tuple[float, float],
    stroke: dict[str, Any] | None,
    *,
    start_angle: float | None = None,
    sweep_angle: float | None = None,
) -> None:
    if stroke is None:
        return
    u_len, v_len = math.hypot(*u), math.hypot(*v)
    dot = u[0] * v[0] + u[1] * v[1]
    circular = (
        math.isclose(u_len, v_len, rel_tol=1e-9, abs_tol=1e-9)
        and abs(dot) <= 1e-9 * u_len * v_len
    )
    if start_angle is None or sweep_angle is None:
        if circular:
            space.add_circle(center, u_len, dxfattribs=stroke)
        else:
            major_axis, ratio, _ = _ellipse_axes(u, v)
            space.add_ellipse(
                center,
                major_axis,
                ratio,
                start_param=0.0,
                end_param=2.0 * math.pi,
                dxfattribs=stroke,
            )
        return

    determinant = u[0] * v[1] - u[1] * v[0]
    if abs(determinant) <= 1e-12:
        raise SymbolLibraryError("SVG transform collapsed an arc/circle to a line")
    if circular:
        start = (
            center[0] + u[0] * math.cos(start_angle) + v[0] * math.sin(start_angle),
            center[1] + u[1] * math.cos(start_angle) + v[1] * math.sin(start_angle),
        )
        end_angle = start_angle + sweep_angle
        end = (
            center[0] + u[0] * math.cos(end_angle) + v[0] * math.sin(end_angle),
            center[1] + u[1] * math.cos(end_angle) + v[1] * math.sin(end_angle),
        )
        first_angle = math.degrees(math.atan2(start[1] - center[1], start[0] - center[0])) % 360.0
        last_angle = math.degrees(math.atan2(end[1] - center[1], end[0] - center[0])) % 360.0
        positive = determinant * sweep_angle > 0
        if positive:
            arc_start, arc_end = first_angle, last_angle
        else:
            arc_start, arc_end = last_angle, first_angle
        space.add_arc(
            center,
            u_len,
            arc_start,
            arc_end,
            dxfattribs=stroke,
        )
        return

    major_axis, ratio, _ = _ellipse_axes(u, v)
    first_param = _ellipse_parameter(start_angle, u, v, major_axis, ratio)
    last_param = _ellipse_parameter(start_angle + sweep_angle, u, v, major_axis, ratio)
    positive = determinant * sweep_angle > 0
    if positive:
        ellipse_start, ellipse_end = first_param, first_param + abs(sweep_angle)
    else:
        ellipse_start, ellipse_end = last_param, last_param + abs(sweep_angle)
    space.add_ellipse(
        center,
        major_axis,
        ratio,
        start_param=ellipse_start,
        end_param=ellipse_end,
        dxfattribs=stroke,
    )


def _svg_arc(
    start: tuple[float, float],
    end: tuple[float, float],
    rx: float,
    ry: float,
    rotation: float,
    large_arc: int,
    sweep: int,
) -> tuple[tuple[float, float], tuple[float, float], float, float, float]:
    if rx < 0 or ry < 0:
        raise SymbolLibraryError("SVG arc radii must be non-negative")
    if rx == 0 or ry == 0:
        raise SymbolLibraryError("SVG arc with a zero radius must be emitted as a line")
    if start == end:
        raise SymbolLibraryError("SVG arc with identical endpoints has no drawable segment")
    phi = math.radians(rotation % 360.0)
    cos_phi, sin_phi = math.cos(phi), math.sin(phi)
    dx, dy = (start[0] - end[0]) / 2.0, (start[1] - end[1]) / 2.0
    x_prime = cos_phi * dx + sin_phi * dy
    y_prime = -sin_phi * dx + cos_phi * dy
    radii_scale = x_prime * x_prime / (rx * rx) + y_prime * y_prime / (ry * ry)
    if radii_scale > 1:
        scale = math.sqrt(radii_scale)
        rx *= scale
        ry *= scale
    numerator = max(
        0.0,
        rx * rx * ry * ry - rx * rx * y_prime * y_prime - ry * ry * x_prime * x_prime,
    )
    denominator = rx * rx * y_prime * y_prime + ry * ry * x_prime * x_prime
    factor = 0.0 if denominator == 0 else math.sqrt(numerator / denominator)
    if large_arc == sweep:
        factor = -factor
    cx_prime = factor * rx * y_prime / ry
    cy_prime = -factor * ry * x_prime / rx
    center = (
        cos_phi * cx_prime - sin_phi * cy_prime + (start[0] + end[0]) / 2.0,
        sin_phi * cx_prime + cos_phi * cy_prime + (start[1] + end[1]) / 2.0,
    )
    u = ((x_prime - cx_prime) / rx, (y_prime - cy_prime) / ry)
    v = ((-x_prime - cx_prime) / rx, (-y_prime - cy_prime) / ry)
    theta = math.atan2(u[1], u[0])
    delta = math.atan2(u[0] * v[1] - u[1] * v[0], u[0] * v[0] + u[1] * v[1])
    if sweep == 0 and delta > 0:
        delta -= 2.0 * math.pi
    elif sweep == 1 and delta < 0:
        delta += 2.0 * math.pi
    return center, (rx, ry), phi, theta, delta


def _parse_path(data: str, context: str) -> list[PathSubpath]:
    tokens = _PATH_TOKEN_RE.findall(data)
    remainder = _PATH_TOKEN_RE.sub("", data)
    if remainder.strip(" ,\t\r\n"):
        raise SymbolLibraryError(f"{context}: invalid SVG path syntax near {remainder.strip()!r}")
    if not tokens:
        raise SymbolLibraryError(f"{context}: empty SVG path")
    subpaths: list[PathSubpath] = []
    current: tuple[float, float] | None = None
    active: PathSubpath | None = None
    command: str | None = None
    index = 0

    def read_number() -> float:
        nonlocal index
        if index >= len(tokens) or tokens[index].isalpha():
            raise SymbolLibraryError(f"{context}: incomplete SVG path command")
        value = float(tokens[index])
        index += 1
        return value

    while index < len(tokens):
        if tokens[index].isalpha():
            command = tokens[index]
            index += 1
        elif command is None:
            raise SymbolLibraryError(f"{context}: path must begin with M or m")
        if command in {"Z", "z"}:
            if active is None or current is None:
                raise SymbolLibraryError(f"{context}: close-path command without an open subpath")
            if current != active.start:
                active.segments.append(PathSegment("L", current, active.start))
            current = active.start
            command = None
            continue
        if command not in {"M", "m", "L", "l", "A", "a"}:
            raise SymbolLibraryError(f"{context}: unsupported SVG path command {command!r}")
        if index >= len(tokens) or tokens[index].isalpha():
            raise SymbolLibraryError(f"{context}: SVG path command {command!r} has no parameters")
        relative = command.islower()
        upper = command.upper()
        while index < len(tokens) and not tokens[index].isalpha():
            if upper in {"M", "L"}:
                x, y = read_number(), read_number()
                if relative and current is not None:
                    x += current[0]
                    y += current[1]
                point = (x, y)
                if upper == "M":
                    active = PathSubpath(point, [])
                    subpaths.append(active)
                    current = point
                    upper = "L"
                    command = "l" if relative else "L"
                else:
                    if active is None or current is None:
                        raise SymbolLibraryError(f"{context}: line command before move-to")
                    active.segments.append(PathSegment("L", current, point))
                    current = point
            else:
                rx, ry, angle = read_number(), read_number(), read_number()
                large, sweep = read_number(), read_number()
                x, y = read_number(), read_number()
                if large not in (0, 1) or sweep not in (0, 1):
                    raise SymbolLibraryError(f"{context}: SVG arc flags must be 0 or 1")
                if relative and current is not None:
                    x += current[0]
                    y += current[1]
                endpoint = (x, y)
                if current is None or active is None:
                    raise SymbolLibraryError(f"{context}: arc command before move-to")
                if rx == 0 or ry == 0:
                    active.segments.append(PathSegment("L", current, endpoint))
                elif current != endpoint:
                    center, radii, phi, theta, delta = _svg_arc(
                        current, endpoint, rx, ry, angle, int(large), int(sweep)
                    )
                    active.segments.append(
                        PathSegment("A", current, endpoint, (*center, *radii, phi, theta, delta))
                    )
                current = endpoint
        if index < len(tokens) and not tokens[index].isalpha():
            raise SymbolLibraryError(f"{context}: unexpected SVG path parameters")
    return subpaths


def _arc_point(
    arc: tuple[float, ...], theta: float
) -> tuple[float, float]:
    cx, cy, rx, ry, phi, _, _ = arc
    return (
        cx + rx * math.cos(phi) * math.cos(theta) - ry * math.sin(phi) * math.sin(theta),
        cy + rx * math.sin(phi) * math.cos(theta) + ry * math.cos(phi) * math.sin(theta),
    )


def _add_fill(space: Any, points: list[tuple[float, float]]) -> None:
    if len(points) < 3:
        return
    hatch = space.add_hatch(
        color=0,
        dxfattribs={"layer": BLOCK_ENTITY_LAYER, "color": 0, "lineweight": -2},
    )
    hatch.set_solid_fill(color=0)
    hatch.paths.add_polyline_path(points, is_closed=True)


def _draw_path(
    space: Any,
    doc: ezdxf.EzDxf,
    data: str,
    transform: Affine,
    style: dict[str, str],
    context: str,
) -> None:
    subpaths = _parse_path(data, context)
    stroke = _stroke_attributes(doc, style, context)
    fill = _color(style.get("fill", "black"), context)
    if fill is not None and len(subpaths) > 1:
        raise SymbolLibraryError(f"{context}: compound filled paths are unsupported")
    for subpath in subpaths:
        fill_points = [transform.point(*subpath.start)]
        for segment in subpath.segments:
            if segment.kind == "L":
                start = transform.point(*segment.start)
                end = transform.point(*segment.end)
                if stroke is not None:
                    space.add_line(start, end, dxfattribs=stroke)
                fill_points.append(end)
            else:
                arc = segment.arc
                if arc is None:
                    raise SymbolLibraryError(f"{context}: internal error: parsed arc has no parameters")
                cx, cy, rx, ry, phi, theta, delta = arc
                center = transform.point(cx, cy)
                u = transform.vector(rx * math.cos(phi), rx * math.sin(phi))
                v = transform.vector(-ry * math.sin(phi), ry * math.cos(phi))
                _add_ellipse_or_arc(
                    space,
                    center,
                    u,
                    v,
                    stroke,
                    start_angle=theta,
                    sweep_angle=delta,
                )
                steps = max(2, math.ceil(abs(delta) / math.radians(10)))
                fill_points.extend(
                    transform.point(*_arc_point(arc, theta + delta * step / steps))
                    for step in range(1, steps + 1)
                )
        if fill is not None:
            if fill != 7:
                raise SymbolLibraryError(f"{context}: unsupported path fill")
            if len(fill_points) > 2:
                if fill_points[-1] != fill_points[0]:
                    fill_points.append(fill_points[0])
                _add_fill(space, fill_points[:-1])


def _text_style(doc: ezdxf.EzDxf, font_family: str, context: str) -> str:
    first_family = font_family.split(",", maxsplit=1)[0].strip().strip("\"'").lower()
    if first_family in {"arial", "liberation sans", "sans-serif"}:
        style_name = "SLD_SYMBOL_TEXT"
        if not doc.styles.has_entry(style_name):
            doc.styles.new(style_name, dxfattribs={"font": "Arial.ttf"})
        return style_name
    raise SymbolLibraryError(f"{context}: unsupported SVG font-family {font_family!r}")


def _draw_text(
    space: Any,
    doc: ezdxf.EzDxf,
    node: ET.Element,
    transform: Affine,
    style: dict[str, str],
    context: str,
) -> None:
    if len(node):
        raise SymbolLibraryError(f"{context}: nested SVG elements inside text are unsupported")
    content = "".join(node.itertext())
    x = _svg_number(node.attrib.get("x", "0"), f"{context}.x")
    y = _svg_number(node.attrib.get("y", "0"), f"{context}.y")
    font_size = _svg_number(node.attrib.get("font-size", "16"), f"{context}.font-size")
    font_family = node.attrib.get("font-family", "Arial")
    if font_size <= 0:
        raise SymbolLibraryError(f"{context}.font-size: must be positive")
    color = _color(style.get("fill", "black"), context)
    if color is None:
        return
    stroke = _stroke_attributes(doc, style, context)
    if stroke is not None:
        raise SymbolLibraryError(f"{context}: stroked SVG text is unsupported")
    horizontal = node.attrib.get("text-anchor", "start")
    alignments = {"start": 0, "middle": 1, "end": 2}
    if horizontal not in alignments:
        raise SymbolLibraryError(f"{context}: unsupported text-anchor {horizontal!r}")
    scale_x = math.hypot(transform.a, transform.b)
    scale_y = math.hypot(transform.c, transform.d)
    dot = transform.a * transform.c + transform.b * transform.d
    if (
        not math.isclose(scale_x, scale_y, rel_tol=1e-9, abs_tol=1e-9)
        or abs(dot) > 1e-9 * scale_x * scale_y
        or transform.a * transform.d - transform.b * transform.c <= 0
    ):
        raise SymbolLibraryError(f"{context}: text requires a non-reflecting uniform SVG transform")
    point = transform.point(x, y)
    angle = math.degrees(math.atan2(-transform.b, transform.a))
    text = space.add_text(
        content,
        dxfattribs={
            "insert": point,
            "height": (
                font_size * SVG_FONT_CAP_HEIGHT_RATIO * scale_x * SVG_TO_MM
            ),
            "rotation": angle,
            "color": 0,
            "lineweight": -2,
            "layer": BLOCK_ENTITY_LAYER,
            "style": _text_style(doc, font_family, context),
        },
    )
    text.dxf.halign = alignments[horizontal]
    if horizontal != "start":
        text.dxf.align_point = point


def _draw_element(
    space: Any,
    doc: ezdxf.EzDxf,
    node: ET.Element,
    transform: Affine,
    inherited_style: dict[str, str],
    symbol_context: str,
) -> None:
    tag = node.tag.rsplit("}", 1)[-1]
    context = f"{symbol_context}.svg<{tag}>"
    style = _style(inherited_style, node)
    if tag == "g":
        _check_attributes(node, _SVG_STYLE_KEYS | {"transform"}, context)
        if node.text and node.text.strip():
            raise SymbolLibraryError(f"{context}: text outside an SVG element is unsupported")
        local = (
            _parse_transform(node.attrib["transform"], context)
            if "transform" in node.attrib
            else Affine()
        )
        nested_transform = transform @ local
        for child in node:
            if child.tail and child.tail.strip():
                raise SymbolLibraryError(f"{context}: text outside an SVG element is unsupported")
            _draw_element(space, doc, child, nested_transform, style, symbol_context)
        return
    if tag == "line":
        allowed = _SVG_STYLE_KEYS | {"x1", "y1", "x2", "y2"}
        _check_attributes(node, allowed, context)
        try:
            start = transform.point(
                _svg_number(node.attrib["x1"], f"{context}.x1"),
                _svg_number(node.attrib["y1"], f"{context}.y1"),
            )
            end = transform.point(
                _svg_number(node.attrib["x2"], f"{context}.x2"),
                _svg_number(node.attrib["y2"], f"{context}.y2"),
            )
        except KeyError as exc:
            raise SymbolLibraryError(f"{context}: missing required coordinate {exc.args[0]!r}") from exc
        stroke = _stroke_attributes(doc, style, context)
        if stroke is not None:
            space.add_line(start, end, dxfattribs=stroke)
        return
    if tag == "path":
        _check_attributes(node, _SVG_STYLE_KEYS | {"d"}, context)
        if "d" not in node.attrib:
            raise SymbolLibraryError(f"{context}: missing required path data 'd'")
        _draw_path(space, doc, node.attrib["d"], transform, style, context)
        return
    if tag == "circle":
        _check_attributes(node, _SVG_STYLE_KEYS | {"cx", "cy", "r"}, context)
        try:
            cx = _svg_number(node.attrib.get("cx", "0"), f"{context}.cx")
            cy = _svg_number(node.attrib.get("cy", "0"), f"{context}.cy")
            radius = _svg_number(node.attrib["r"], f"{context}.r")
        except KeyError as exc:
            raise SymbolLibraryError(f"{context}: missing required radius 'r'") from exc
        if radius <= 0:
            raise SymbolLibraryError(f"{context}.r: must be positive")
        center = transform.point(cx, cy)
        u = transform.vector(radius, 0.0)
        v = transform.vector(0.0, radius)
        stroke = _stroke_attributes(doc, style, context)
        _add_ellipse_or_arc(space, center, u, v, stroke)
        fill = _color(style.get("fill", "black"), context)
        if fill is not None:
            samples = [
                transform.point(cx + radius * math.cos(i * math.tau / 64),
                                cy + radius * math.sin(i * math.tau / 64))
                for i in range(64)
            ]
            _add_fill(space, samples)
        return
    if tag == "text":
        _check_attributes(
            node,
            _SVG_STYLE_KEYS
            | {"x", "y", "font-family", "font-size", "text-anchor"},
            context,
        )
        _draw_text(space, doc, node, transform, style, context)
        return
    raise SymbolLibraryError(f"{context}: unsupported SVG element")


@contextmanager
def _fixed_dxf_metadata() -> Iterator[None]:
    with _DXF_METADATA_LOCK:
        fixed_metadata = ezdxf.options.write_fixed_meta_data_for_testing
        ezdxf.options.write_fixed_meta_data_for_testing = True
        try:
            yield
        finally:
            ezdxf.options.write_fixed_meta_data_for_testing = fixed_metadata


def _new_document() -> ezdxf.EzDxf:
    with _fixed_dxf_metadata():
        doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    doc.header["$MEASUREMENT"] = 1
    doc.header["$LUNITS"] = 2
    doc.header["$LUPREC"] = 4
    doc.layers.get(BLOCK_ENTITY_LAYER).dxf.lineweight = DEFAULT_LINEWEIGHT
    doc.layers.new(
        CATALOGUE_LAYER,
        dxfattribs={"color": 7, "lineweight": DEFAULT_LINEWEIGHT},
    )
    doc.layers.new(
        CATALOGUE_MARKER_LAYER,
        dxfattribs={"color": 1, "lineweight": DEFAULT_LINEWEIGHT},
    )
    doc.appids.add(CONNECTION_APPID)
    return doc


def _save_deterministic(doc: ezdxf.EzDxf, path: str | Path) -> None:
    with _fixed_dxf_metadata():
        doc.saveas(path)


def _build_blocks(doc: ezdxf.EzDxf, symbols: tuple[SymbolDefinition, ...]) -> None:
    for symbol in symbols:
        context = f"{symbol.source} ({symbol.block_name})"
        try:
            root = ET.fromstring(f"<root>{symbol.svg}</root>")
        except ET.ParseError as exc:
            raise SymbolLibraryError(f"{context}.svg: invalid XML: {exc}") from exc
        if root.text and root.text.strip():
            raise SymbolLibraryError(f"{context}.svg: text outside an SVG element is unsupported")
        block = doc.blocks.new(symbol.block_name, base_point=(0.0, 0.0, 0.0))
        svg_to_dxf = Affine()
        for element in root:
            if element.tail and element.tail.strip():
                raise SymbolLibraryError(f"{context}.svg: text outside an SVG element is unsupported")
            _draw_element(block, doc, element, svg_to_dxf, {}, context)
        for point in symbol.connection_points:
            entity = block.add_point(
                (point.x * SVG_TO_MM, -point.y * SVG_TO_MM),
                dxfattribs={
                    "layer": BLOCK_ENTITY_LAYER,
                    "color": 0,
                    "lineweight": -2,
                },
            )
            entity.set_xdata(
                CONNECTION_APPID,
                [(1000, point.name), (1000, point.orientation)],
            )


def build_symbol_library(source_dir: str | Path) -> tuple[ezdxf.EzDxf, tuple[SymbolDefinition, ...]]:
    """Build a millimetre DXF containing one editable BLOCK per source symbol."""
    symbols = load_symbol_set(source_dir)
    doc = _new_document()
    _build_blocks(doc, symbols)
    return doc, symbols


def _snap_origin(value: float) -> float:
    return round(value / SNAP_GRID_MM) * SNAP_GRID_MM


def _catalogue_label_width(text: str, height: float) -> float:
    return len(text) * height


def _catalogue_layout(
    doc: ezdxf.EzDxf,
    symbols: tuple[SymbolDefinition, ...],
    columns: int = 4,
) -> tuple[CataloguePlacement, ...]:
    label_height = 3.0
    labels = [f"{symbol.name} [{symbol.block_name}]" for symbol in symbols]
    extents: list[tuple[float, float, float, float]] = []
    for symbol in symbols:
        view_x, view_y, view_width, view_height = symbol.view_box
        view_bounds = (
            view_x,
            -(view_y + view_height),
            view_x + view_width,
            -view_y,
        )
        bounds = bbox.extents(doc.blocks[symbol.block_name])
        if bounds.has_data:
            symbol_bounds = [
                min(view_bounds[0], bounds.extmin.x),
                min(view_bounds[1], bounds.extmin.y),
                max(view_bounds[2], bounds.extmax.x),
                max(view_bounds[3], bounds.extmax.y),
            ]
        else:
            symbol_bounds = list(view_bounds)
        for point in symbol.connection_points:
            point_x, point_y = point.x * SVG_TO_MM, -point.y * SVG_TO_MM
            symbol_bounds[0] = min(symbol_bounds[0], point_x - 1.8)
            symbol_bounds[1] = min(symbol_bounds[1], point_y - 1.8)
            symbol_bounds[2] = max(
                symbol_bounds[2],
                point_x + 2.0 + _catalogue_label_width(point.name, 2.5),
            )
            symbol_bounds[3] = max(symbol_bounds[3], point_y + 4.5)
        extents.append(tuple(symbol_bounds))
    tile_widths = [
        max(
            bounds[2] - bounds[0] + 20.0,
            _catalogue_label_width(label, label_height) + 20.0,
            80.0,
        )
        for bounds, label in zip(extents, labels, strict=True)
    ]
    tile_heights = [
        max(bounds[3] - bounds[1] + label_height + 25.0, 70.0)
        for bounds in extents
    ]
    column_widths = [
        max(tile_widths[index::columns], default=80.0) for index in range(columns)
    ]
    row_count = math.ceil(len(symbols) / columns)
    row_heights = [
        max(tile_heights[row * columns : (row + 1) * columns], default=70.0)
        for row in range(row_count)
    ]
    x_positions = [10.0]
    for width in column_widths[:-1]:
        x_positions.append(x_positions[-1] + width + 10.0)
    row_tops: list[float] = []
    top = 10.0
    for height in row_heights:
        row_tops.append(top)
        top += height + 10.0

    placements: list[CataloguePlacement] = []
    for index, (symbol, label, bounds) in enumerate(
        zip(symbols, labels, extents, strict=True)
    ):
        row, column = divmod(index, columns)
        tile_bottom = -row_tops[row] - row_heights[row]
        symbol_bottom = tile_bottom + 10.0
        symbol_height = bounds[3] - bounds[1]
        insert = (
            _snap_origin(x_positions[column] + 10.0 - bounds[0]),
            _snap_origin(symbol_bottom - bounds[1]),
        )
        label_insert = (
            x_positions[column] + 10.0,
            symbol_bottom + symbol_height + 5.0,
        )
        placements.append(CataloguePlacement(symbol, insert, label, label_insert))
    return tuple(placements)


def _add_catalogue(doc: ezdxf.EzDxf, symbols: tuple[SymbolDefinition, ...]) -> None:
    space = doc.modelspace()
    for placement in _catalogue_layout(doc, symbols):
        symbol = placement.symbol
        insert = placement.insert
        block_ref = space.add_blockref(symbol.block_name, insert)
        block_ref.dxf.layer = CATALOGUE_LAYER
        space.add_text(
            placement.label,
            dxfattribs={
                "insert": placement.label_insert,
                "height": 3.0,
                "layer": CATALOGUE_LAYER,
            },
        )
        for point in symbol.connection_points:
            point_x = insert[0] + point.x * SVG_TO_MM
            point_y = insert[1] - point.y * SVG_TO_MM
            space.add_circle(
                (point_x, point_y),
                1.2,
                dxfattribs={"layer": CATALOGUE_MARKER_LAYER},
            )
            space.add_line(
                (point_x - 1.8, point_y),
                (point_x + 1.8, point_y),
                dxfattribs={"layer": CATALOGUE_MARKER_LAYER},
            )
            space.add_line(
                (point_x, point_y - 1.8),
                (point_x, point_y + 1.8),
                dxfattribs={"layer": CATALOGUE_MARKER_LAYER},
            )
            space.add_text(
                point.name,
                dxfattribs={
                    "insert": (point_x + 2.0, point_y + 2.0),
                    "height": 2.5,
                    "layer": CATALOGUE_MARKER_LAYER,
                },
            )


def build_catalogue(source_dir: str | Path) -> tuple[ezdxf.EzDxf, tuple[SymbolDefinition, ...]]:
    """Build a catalogue DXF with every symbol, its name, and marked terminals."""
    symbols = load_symbol_set(source_dir)
    doc = _new_document()
    _build_blocks(doc, symbols)
    _add_catalogue(doc, symbols)
    return doc, symbols


def _write_new(doc: ezdxf.EzDxf, path: str | Path) -> Path:
    output = Path(path)
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite existing DXF: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    _save_deterministic(doc, output)
    return output


def _write_generated_library(doc: ezdxf.EzDxf, path: Path) -> Path:
    output = path
    root = SYMBOL_SETS_DIR.resolve()
    if not output.resolve().is_relative_to(root) or output.name != "symbol-library.dxf":
        raise SymbolLibraryError(
            "Only symbol-library.dxf files inside assets/symbols may be replaced"
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".symbol-library-", suffix=".dxf", dir=output.parent
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        _save_deterministic(doc, temporary_path)
        os.replace(temporary_path, output)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
    return output


def compile_symbol_set(
    source_dir: str | Path,
    library_path: str | Path,
    catalogue_path: str | Path,
    *,
    replace_generated_library: bool = False,
) -> tuple[Path, Path, int]:
    """Write a block library and a no-overwrite visual catalogue."""
    library_output, catalogue_output = Path(library_path), Path(catalogue_path)
    if library_output.resolve() == catalogue_output.resolve():
        raise SymbolLibraryError("Library and catalogue must use different output paths")
    if library_output.exists() and not replace_generated_library:
        raise FileExistsError(f"Refusing to overwrite existing DXF: {library_output}")
    if catalogue_output.exists():
        raise FileExistsError(f"Refusing to overwrite existing DXF: {catalogue_output}")
    if replace_generated_library:
        root = SYMBOL_SETS_DIR.resolve()
        if (
            not library_output.resolve().is_relative_to(root)
            or library_output.name != "symbol-library.dxf"
        ):
            raise SymbolLibraryError(
                "Only symbol-library.dxf files inside assets/symbols may be replaced"
            )
    symbols = load_symbol_set(source_dir)
    library_doc = _new_document()
    _build_blocks(library_doc, symbols)
    catalogue_doc = _new_document()
    _build_blocks(catalogue_doc, symbols)
    _add_catalogue(catalogue_doc, symbols)
    if replace_generated_library:
        _write_generated_library(library_doc, library_output)
    else:
        _write_new(library_doc, library_output)
    _write_new(catalogue_doc, catalogue_output)
    return library_output, catalogue_output, len(symbols)


def _versioned_catalogue_path(output_dir: Path, symbol_set: str) -> Path:
    version = 1
    stem = "symbol-catalogue" if symbol_set == DEFAULT_SYMBOL_SET else f"{symbol_set}-catalogue"
    while True:
        suffix = "" if version == 1 else f"_v{version}"
        catalogue = output_dir / f"{stem}{suffix}.dxf"
        if not catalogue.exists():
            return catalogue
        version += 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compile a named asset symbol set into editable DXF blocks."
    )
    parser.add_argument(
        "--symbol-set",
        default=DEFAULT_SYMBOL_SET,
        help="name under assets/symbols (default: legend)",
    )
    parser.add_argument(
        "--catalogue-dir",
        type=Path,
        default=DEFAULT_CATALOGUE_DIR,
        help="directory for the no-overwrite visual catalogue",
    )
    args = parser.parse_args(argv)
    try:
        source_dir, library_path = symbol_set_paths(args.symbol_set)
        catalogue_path = _versioned_catalogue_path(args.catalogue_dir, args.symbol_set)
        library_path, catalogue_path, count = compile_symbol_set(
            source_dir,
            library_path,
            catalogue_path,
            replace_generated_library=True,
        )
    except (SymbolLibraryError, OSError, ezdxf.DXFError) as exc:
        print(f"Symbol library generation failed: {exc}", file=sys.stderr)
        return 1
    print(f"Compiled {count} symbol blocks.")
    print(f"Block library: {library_path}")
    print(f"Catalogue: {catalogue_path}")
    print(f"Units: millimetres; scale: {SVG_TO_MM:g} SVG unit = 1 mm; snap grid: {SNAP_GRID_MM:g} mm")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
