import json
import math
from pathlib import Path

import ezdxf
import pytest

import cad.symbol_library as symbol_library
from cad.symbol_library import (
    BLOCK_ENTITY_LAYER,
    CONNECTION_APPID,
    SymbolLibraryError,
    build_catalogue,
    build_symbol_library,
    connection_points_from_block,
    compile_symbol_set,
    load_symbol_library,
    load_symbol_set,
    main,
)


ROOT = Path(__file__).resolve().parents[1]
LEGEND = ROOT / "assets" / "symbols" / "legend" / "source"
DRAFT_SWITCHGEAR = ROOT / "assets" / "symbols" / "draft-switchgear" / "source"


def _write_symbol(
    directory: Path,
    svg: str,
    *,
    terminals: list[dict] | None = None,
    symbol_id: str = "test-symbol",
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / f"{symbol_id}.json"
    source.write_text(
        json.dumps(
            {
                "id": symbol_id,
                "name": "Test symbol",
                "viewBox": "-10 -10 20 20",
                "svg": svg,
                "terminals": terminals
                if terminals is not None
                else [{"id": "t1", "x": 0.125, "y": -2.25, "orientation": "n"}],
            }
        ),
        encoding="utf-8",
    )
    return source


def test_all_legend_symbols_compile_with_named_exact_connection_points():
    doc, symbols = build_symbol_library(LEGEND)
    assert len(symbols) == 40
    assert doc.header["$INSUNITS"] == 4
    assert doc.layers.get("0").dxf.lineweight == 25
    assert not doc.audit().errors
    for symbol in symbols:
        block = doc.blocks[symbol.block_name]
        points = [entity for entity in block if entity.dxftype() == "POINT"]
        assert len(points) == len(symbol.connection_points)
        assert all(entity.dxf.layer == BLOCK_ENTITY_LAYER for entity in block)
        assert all(entity.dxf.color == 0 for entity in block)
        assert all(entity.dxf.lineweight == -2 for entity in block)
        for entity, connection in zip(points, symbol.connection_points, strict=True):
            assert tuple(entity.dxf.location)[:2] == pytest.approx(
                (connection.x, -connection.y)
            )
            tags = entity.get_xdata(CONNECTION_APPID)
            assert [tag.value for tag in tags if tag.code == 1000] == [
                connection.name,
                connection.orientation,
            ]


def test_draft_switchgear_symbols_are_separate_from_approved_legend_set():
    legend_doc, legend_symbols = build_symbol_library(LEGEND)
    draft_doc, symbols = build_symbol_library(DRAFT_SWITCHGEAR)
    draft_ids = {
        "draft-withdrawable-circuit-breaker",
        "draft-fuse",
        "draft-isolating-link",
    }
    assert draft_ids <= {symbol.block_name for symbol in symbols}
    assert not draft_ids & {symbol.block_name for symbol in legend_symbols}
    assert all(symbol_id not in legend_doc.blocks for symbol_id in draft_ids)
    for symbol_id in draft_ids:
        points = connection_points_from_block(draft_doc, symbol_id)
        assert {point.name for point in points} == {"t1", "t2"}


def test_draft_fuse_and_withdrawable_breaker_have_original_review_geometry():
    doc, _ = build_symbol_library(DRAFT_SWITCHGEAR)
    fuse_lines = list(
        doc.blocks["draft-fuse"].query("LINE")
    )
    assert any(
        math.isclose(line.dxf.start.x, 0)
        and math.isclose(line.dxf.end.x, 0)
        and {line.dxf.start.y, line.dxf.end.y} == {-20, 20}
        for line in fuse_lines
    )

    def has_segment(lines, first: tuple[float, float], second: tuple[float, float]) -> bool:
        return any(
            (
                (line.dxf.start.x, line.dxf.start.y) == pytest.approx(first)
                and (line.dxf.end.x, line.dxf.end.y) == pytest.approx(second)
            )
            or (
                (line.dxf.start.x, line.dxf.start.y) == pytest.approx(second)
                and (line.dxf.end.x, line.dxf.end.y) == pytest.approx(first)
            )
            for line in lines
        )

    rectangle_segments = [
        ((-5, -5), (5, -5)),
        ((5, -5), (5, 5)),
        ((5, 5), (-5, 5)),
        ((-5, 5), (-5, -5)),
    ]
    assert all(
        has_segment(fuse_lines, first, second)
        for first, second in rectangle_segments
    )

    breaker_lines = list(
        doc.blocks["draft-withdrawable-circuit-breaker"].query("LINE")
    )
    chevron_segments = [
        ((-11, 4), (-15, 0)),
        ((-15, 0), (-11, -4)),
        ((11, 4), (15, 0)),
        ((15, 0), (11, -4)),
    ]
    assert all(
        has_segment(breaker_lines, first, second)
        for first, second in chevron_segments
    )


def test_catalogue_contains_each_block_and_marks_every_connection_point():
    doc, symbols = build_catalogue(LEGEND)
    space = doc.modelspace()
    assert len(space.query("INSERT")) == len(symbols)
    assert len(space.query("CIRCLE[layer=='SLD_CATALOGUE_POINTS']")) == sum(
        len(symbol.connection_points) for symbol in symbols
    )
    assert len(space.query("TEXT[layer=='SLD_CATALOGUE']")) == len(symbols)
    assert all(symbol.block_name in doc.blocks for symbol in symbols)
    assert not doc.audit().errors
    labels = list(space.query("TEXT[layer=='SLD_CATALOGUE']"))
    boxes = []
    for label in labels:
        x, y = label.dxf.insert.x, label.dxf.insert.y
        height = label.dxf.height
        width = len(label.dxf.text) * height
        boxes.append((x, y, x + width, y + height))
    for index, first in enumerate(boxes):
        for second in boxes[index + 1 :]:
            assert (
                first[2] <= second[0]
                or second[2] <= first[0]
                or first[3] <= second[1]
                or second[3] <= first[1]
            )
    point_labels = list(space.query("TEXT[layer=='SLD_CATALOGUE_POINTS']"))
    point_boxes = [
        (
            label.dxf.insert.x,
            label.dxf.insert.y,
            label.dxf.insert.x + len(label.dxf.text) * label.dxf.height,
            label.dxf.insert.y + label.dxf.height,
        )
        for label in point_labels
    ]
    for first in boxes:
        for second in point_boxes:
            assert (
                first[2] <= second[0]
                or second[2] <= first[0]
                or first[3] <= second[1]
                or second[3] <= first[1]
            )


def test_group_transforms_apply_to_native_geometry_and_text(tmp_path):
    svg = (
        '<g transform="translate(5 2) rotate(90) scale(2)">'
        '<line x1="1" y1="2" x2="3" y2="2" stroke="black" fill="none"/>'
        '<circle cx="1" cy="3" r="1" stroke="black" fill="none"/>'
        '<text x="1" y="4" font-family="Arial" font-size="4" '
        'text-anchor="middle" fill="black">M</text></g>'
    )
    _write_symbol(tmp_path / "symbols", svg)
    doc, _ = build_symbol_library(tmp_path / "symbols")
    block = doc.blocks["test-symbol"]
    line = next(entity for entity in block if entity.dxftype() == "LINE")
    assert tuple(line.dxf.start)[:2] == pytest.approx((1.0, -4.0))
    assert tuple(line.dxf.end)[:2] == pytest.approx((1.0, -8.0))
    circle = next(entity for entity in block if entity.dxftype() == "CIRCLE")
    assert tuple(circle.dxf.center)[:2] == pytest.approx((-1.0, -4.0))
    assert circle.dxf.radius == pytest.approx(2.0)
    text = next(entity for entity in block if entity.dxftype() == "TEXT")
    assert text.dxf.text == "M"
    assert text.dxf.height == pytest.approx(5.76)
    assert text.dxf.rotation == pytest.approx(-90.0)
    assert text.dxf.halign == 1


@pytest.mark.parametrize("sweep", [0, 1])
def test_svg_arc_is_flipped_to_correct_dxf_half_circle(tmp_path, sweep):
    svg = (
        f'<path d="M 0 0 A 5 5 0 0 {sweep} 10 0" '
        'fill="none" stroke="black"/>'
    )
    _write_symbol(tmp_path / "symbols", svg)
    doc, _ = build_symbol_library(tmp_path / "symbols")
    arc = next(entity for entity in doc.blocks["test-symbol"] if entity.dxftype() == "ARC")
    assert tuple(arc.dxf.center)[:2] == pytest.approx((5.0, 0.0))
    assert arc.dxf.radius == pytest.approx(5.0)
    start = math.radians(arc.dxf.start_angle)
    end = math.radians(arc.dxf.end_angle)
    midpoint = (start + ((end - start) % math.tau) / 2.0) % math.tau
    assert math.sin(midpoint) == pytest.approx(1.0 if sweep else -1.0, abs=1e-8)


def test_affine_transform_turns_circular_arc_into_ellipse(tmp_path):
    svg = (
        '<g transform="scale(2 1)">'
        '<path d="M 0 0 A 5 5 0 0 1 10 0" fill="none" stroke="black"/>'
        "</g>"
    )
    _write_symbol(tmp_path / "symbols", svg)
    doc, _ = build_symbol_library(tmp_path / "symbols")
    ellipse = next(
        entity for entity in doc.blocks["test-symbol"] if entity.dxftype() == "ELLIPSE"
    )
    assert tuple(ellipse.dxf.center)[:2] == pytest.approx((10.0, 0.0))
    assert math.hypot(ellipse.dxf.major_axis.x, ellipse.dxf.major_axis.y) == pytest.approx(
        10.0
    )
    assert ellipse.dxf.ratio == pytest.approx(0.5)


@pytest.mark.parametrize(
    ("svg", "message"),
    [
        ('<rect x="0" y="0" width="1" height="1"/>', "unsupported SVG element"),
        ('<path d="M0 0 Q1 1 2 0"/>', "unsupported SVG path command"),
        ('<g transform="translateX(1)"><line x1="0" y1="0" x2="1" y2="0"/></g>',
         "unsupported SVG transform"),
        (
            '<path d="M0 0 L1 0 L0 1 Z M2 2 L3 2 L2 3 Z" fill="black"/>',
            "compound filled paths are unsupported",
        ),
    ],
)
def test_unsupported_svg_constructs_fail_loudly(tmp_path, svg, message):
    _write_symbol(tmp_path / "symbols", svg)
    with pytest.raises(SymbolLibraryError, match=message):
        build_symbol_library(tmp_path / "symbols")


def test_symbols_without_named_connection_points_are_rejected(tmp_path):
    _write_symbol(tmp_path / "symbols", '<line x1="0" y1="0" x2="1" y2="1"/>', terminals=[])
    with pytest.raises(SymbolLibraryError, match="at least one named connection point"):
        load_symbol_set(tmp_path / "symbols")


def test_compile_writes_library_and_catalogue_without_overwriting(tmp_path):
    _write_symbol(tmp_path / "symbols", '<line x1="0" y1="0" x2="1" y2="1"/>')
    library = tmp_path / "output" / "library.dxf"
    catalogue = tmp_path / "output" / "catalogue.dxf"
    outputs = compile_symbol_set(tmp_path / "symbols", library, catalogue)
    assert outputs == (library, catalogue, 1)
    library_doc = ezdxf.readfile(library)
    catalogue_doc = ezdxf.readfile(catalogue)
    assert library_doc.header["$INSUNITS"] == 4
    assert len(catalogue_doc.modelspace().query("INSERT")) == 1
    assert not library_doc.audit().errors
    assert not catalogue_doc.audit().errors
    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        compile_symbol_set(tmp_path / "symbols", library, catalogue)


def test_saved_dxf_dash_patterns_include_total_length_and_signed_elements(tmp_path):
    svg = (
        '<line x1="0" y1="0" x2="10" y2="0" stroke="black" '
        'stroke-dasharray="3.7 2.7"/>'
        '<line x1="0" y1="1" x2="10" y2="1" stroke="black" '
        'stroke-dasharray="2 3 4"/>'
    )
    source = tmp_path / "symbols"
    _write_symbol(source, svg)
    library_path = tmp_path / "output" / "library.dxf"
    catalogue_path = tmp_path / "output" / "catalogue.dxf"
    compile_symbol_set(source, library_path, catalogue_path)

    saved = ezdxf.readfile(library_path)
    expected = {
        "SVG_DASH_3_7_2_7": [3.7, -2.7],
        "SVG_DASH_2_3_4_2_3_4": [2.0, -3.0, 4.0, -2.0, 3.0, -4.0],
    }
    found = {}
    for linetype in saved.linetypes:
        name = linetype.dxf.name
        if not name.startswith("SVG_DASH_"):
            continue
        tags = linetype.pattern_tags.tags
        element_count = next(tag.value for tag in tags if tag.code == 73)
        total_length = next(tag.value for tag in tags if tag.code == 40)
        elements = [tag.value for tag in tags if tag.code == 49]
        assert element_count == len(elements)
        assert elements == pytest.approx(expected[name])
        assert total_length == pytest.approx(sum(abs(value) for value in elements))
        found[name] = elements

    assert found == expected


def test_block_geometry_is_on_the_named_geometry_layer():
    doc, _ = build_symbol_library(LEGEND)
    geometry = [
        entity
        for entity in doc.blocks["legend-transformer"]
        if entity.dxftype() != "POINT"
    ]
    assert geometry
    assert all(entity.dxf.layer == BLOCK_ENTITY_LAYER for entity in geometry)


def test_named_asset_loader_reads_blocks_and_connection_points(tmp_path, monkeypatch, capsys):
    symbols_root = tmp_path / "assets" / "symbols"
    monkeypatch.setattr(symbol_library, "SYMBOL_SETS_DIR", symbols_root)
    source = symbols_root / "mini" / "source"
    _write_symbol(source, '<line x1="0" y1="0" x2="10" y2="0"/>')
    catalogue_dir = tmp_path / "catalogues"

    assert main(["--symbol-set", "mini", "--catalogue-dir", str(catalogue_dir)]) == 0
    first_output = capsys.readouterr().out
    assert str(symbols_root / "mini" / "symbol-library.dxf") in first_output
    library = load_symbol_library("mini")
    points = connection_points_from_block(library, "test-symbol")
    assert [(point.name, point.x_mm, point.y_mm, point.orientation) for point in points] == [
        ("t1", 0.125, 2.25, "n")
    ]
    assert (catalogue_dir / "mini-catalogue.dxf").is_file()

    library_path = symbols_root / "mini" / "symbol-library.dxf"
    library_path.write_bytes(b"stale generated library")
    assert main(["--symbol-set", "mini", "--catalogue-dir", str(catalogue_dir)]) == 0
    assert (catalogue_dir / "mini-catalogue_v2.dxf").is_file()
    assert "test-symbol" in load_symbol_library("mini").blocks


def test_unchanged_sources_generate_byte_identical_dxfs(tmp_path, monkeypatch):
    symbols_root = tmp_path / "assets" / "symbols"
    monkeypatch.setattr(symbol_library, "SYMBOL_SETS_DIR", symbols_root)
    source = symbols_root / "mini" / "source"
    _write_symbol(source, '<line x1="0" y1="0" x2="10" y2="0"/>')
    catalogue_dir = tmp_path / "catalogues"

    assert main(["--symbol-set", "mini", "--catalogue-dir", str(catalogue_dir)]) == 0
    first_library = (symbols_root / "mini" / "symbol-library.dxf").read_bytes()
    first_catalogue = (catalogue_dir / "mini-catalogue.dxf").read_bytes()

    assert main(["--symbol-set", "mini", "--catalogue-dir", str(catalogue_dir)]) == 0
    second_library = (symbols_root / "mini" / "symbol-library.dxf").read_bytes()
    second_catalogue = (catalogue_dir / "mini-catalogue_v2.dxf").read_bytes()

    assert second_library == first_library
    assert second_catalogue == first_catalogue


def test_only_asset_symbol_libraries_can_be_replaced(tmp_path):
    source = tmp_path / "source"
    library = tmp_path / "user-drawing.dxf"
    catalogue = tmp_path / "catalogue.dxf"
    _write_symbol(source, '<line x1="0" y1="0" x2="1" y2="1"/>')
    library.write_text("keep this drawing", encoding="utf-8")
    with pytest.raises(SymbolLibraryError, match="Only symbol-library.dxf files inside assets"):
        compile_symbol_set(
            source,
            library,
            catalogue,
            replace_generated_library=True,
        )
    assert library.read_text(encoding="utf-8") == "keep this drawing"


def test_symbol_set_names_are_safe_and_resolved_under_assets(monkeypatch, tmp_path):
    monkeypatch.setattr(symbol_library, "SYMBOL_SETS_DIR", tmp_path / "assets" / "symbols")
    source, library = symbol_library.symbol_set_paths("legend")
    assert source == tmp_path / "assets" / "symbols" / "legend" / "source"
    assert library == tmp_path / "assets" / "symbols" / "legend" / "symbol-library.dxf"
    with pytest.raises(SymbolLibraryError, match="Invalid symbol-set name"):
        symbol_library.symbol_set_paths("..\\reference")
