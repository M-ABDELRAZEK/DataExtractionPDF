import copy
import json
from collections import Counter
from pathlib import Path

import ezdxf
from ezdxf.entities import factory
import pytest

from cad.draw import (
    DrawingError,
    _entity_text,
    _snapshot_template,
    _validate_document,
    generate_drawing,
    main,
)
from test_layout import (
    _dense_double_bus_station,
    _single_outgoing_model,
    _transformer_station,
    _write_station,
)

_REAL_STATION_MODEL = (
    Path(__file__).resolve().parents[2]
    / "test-data"
    / "station_model.json"
)
_FREE_AREA_MM = (9.9, 9.9, 663.9, 567.9)
_PREVIEW_SCALES = (10.0, 12.5, 15.0, 20.0, 25.0, 50.0)


def _synthetic_template(path: Path, version: str = "R2018") -> Path:
    doc = ezdxf.new(version)
    doc.header["$INSUNITS"] = 4
    layout = doc.layouts.get("Layout1")
    layout.page_setup(size=(841.0, 594.0), units="mm")
    layout.add_lwpolyline(
        [(0.0, 0.0), (841.0, 0.0), (841.0, 594.0), (0.0, 594.0)],
        close=True,
    )
    titleblock = doc.blocks.new("TITLEBLOCK_A1")
    titleblock.add_lwpolyline(
        [(9.9, 9.9), (663.9, 9.9), (663.9, 567.9), (9.9, 567.9)],
        close=True,
    )
    titleblock.add_line((665.0, 185.0), (810.0, 185.0))
    titleblock.add_line((665.0, 210.0), (810.0, 210.0))
    title_definition = titleblock.add_attdef(
        "PROJECT_TITLE",
        insert=(670.0, 200.0),
        text="Project Title here",
        height=3.5,
        dxfattribs={"prompt": "Project title"},
    )
    definition_mtext = titleblock.add_mtext(
        "Project Title here",
        dxfattribs={
            "insert": (670.0, 200.0),
            "char_height": 3.5,
            "width": 143.0,
            "layer": "0",
        },
    )
    title_definition.embed_mtext(definition_mtext, graphic_properties=False)
    title_definition.dxf.text = "Project Title here"
    titleblock.add_attdef(
        "DRAWING_NO",
        insert=(670.0, 190.0),
        text="",
        height=3.0,
        dxfattribs={"prompt": "Drawing number"},
    )
    title_insert = layout.add_blockref("TITLEBLOCK_A1", (0.0, 0.0))
    title_attribute = title_insert.add_attrib(
        "PROJECT_TITLE",
        "Project Title here",
        insert=(670.0, 200.0),
        dxfattribs={"height": 3.5},
    )
    attribute_mtext = layout.add_mtext(
        "Project Title here",
        dxfattribs={
            "insert": (670.0, 200.0),
            "char_height": 3.5,
            "width": 143.0,
            "layer": "0",
        },
    )
    title_attribute.embed_mtext(attribute_mtext, graphic_properties=False)
    title_attribute.dxf.text = "Project Title here"
    title_insert.add_attrib(
        "DRAWING_NO",
        "",
        insert=(670.0, 190.0),
        dxfattribs={"height": 3.0},
    )
    layout.add_text(
        "Project Title here",
        dxfattribs={
            "insert": (670.0, 200.0),
            "height": 3.0,
            "layer": "0",
        },
    )
    for _ in range(3):
        layout.add_entity(factory.new("OLE2FRAME", {"layer": "0"}))
    doc.saveas(path)
    return path


def _three_level_station() -> dict:
    levels = []
    for index in range(3):
        level = copy.deepcopy(_single_outgoing_model()["voltage_levels"][0])
        level_id = f"vl-{index + 1}"
        busbar_id = f"bb-{index + 1}"
        level["id"] = level_id
        level["name"] = f"Synthetic level {index + 1}"
        level["busbars"][0]["id"] = busbar_id
        level["bays"][0]["id"] = f"feeder-{index + 1}"
        level["bays"][0]["bus_connections"][0]["busbar_id"] = busbar_id
        levels.append(level)
    return {
        "schema_version": 2,
        "name": "Synthetic three-level station",
        "template_set": "outgoing-switchgear-draft",
        "project_profile": "profile.json",
        "voltage_levels": levels,
        "transformers": [],
    }


@pytest.fixture
def template_dxf(tmp_path):
    return _synthetic_template(tmp_path / "synthetic-template.dxf")


def _draw(tmp_path: Path, template_dxf: Path, model: dict, **options):
    model_path = _write_station(tmp_path / "model", model)
    return generate_drawing(
        model_path,
        tmp_path / "out",
        template_dxf=template_dxf,
        **options,
    )


def _assert_viewport_contains_drawing(report: dict, layout_data: dict) -> None:
    viewport = report["viewport"]
    paper_bounds = viewport["paper_bounds_mm"]
    visible_bounds = viewport["visible_model_bounds_mm"]
    drawing_bounds = layout_data["drawing_bounds_mm"]
    left, bottom, right, top = _FREE_AREA_MM

    assert paper_bounds[0] >= left
    assert paper_bounds[1] >= bottom
    assert paper_bounds[2] <= right
    assert paper_bounds[3] <= top
    assert viewport["paper_size_mm"] == pytest.approx([644.0, 548.0])
    assert visible_bounds[0] <= drawing_bounds[0]
    assert visible_bounds[1] <= drawing_bounds[1]
    assert visible_bounds[2] >= drawing_bounds[2]
    assert visible_bounds[3] >= drawing_bounds[3]
    assert viewport["view_center_model_mm"] == pytest.approx(
        [
            (drawing_bounds[0] + drawing_bounds[2]) / 2.0,
            (drawing_bounds[1] + drawing_bounds[3]) / 2.0,
        ]
    )
    assert viewport["display_locked"] is True
    assert report["validation"]["viewport_display_locked"] is True


def _assert_sld_output_is_bylayer_black(doc, report: dict) -> None:
    sld_layers = [layer for layer in doc.layers if layer.dxf.name.startswith("SLD_")]
    assert sld_layers
    assert all(layer.dxf.color == 7 for layer in sld_layers)
    assert all(
        value["aci_color"] == 7
        for value in report["layer_styles"].values()
    )
    for entity in doc.modelspace():
        if entity.dxftype() not in {"LINE", "HATCH", "TEXT", "MTEXT", "INSERT"}:
            continue
        assert not entity.dxf.hasattr("true_color")
        assert entity.dxf.get("color", 256) == 256
        assert entity.dxf.get("linetype", "BYLAYER") == "BYLAYER"
    for block_name in report["validation"]["symbol_blocks"]:
        for entity in doc.blocks[block_name]:
            assert not entity.dxf.hasattr("true_color")
            assert entity.dxf.get("color", 256) in {0, 256}


def _template_title_cell_width(template_dxf: Path) -> float:
    doc = ezdxf.readfile(template_dxf)
    horizontal_lines = []
    for line in doc.blocks["TITLEBLOCK_A1"].query("LINE"):
        start = line.dxf.start
        end = line.dxf.end
        if abs(start.y - end.y) < 1e-6 and min(start.x, end.x) <= 670.0 <= max(
            start.x, end.x
        ):
            horizontal_lines.append(
                (float(start.y), min(start.x, end.x), max(start.x, end.x))
            )
    below = max(line for line in horizontal_lines if line[0] < 200.0)
    above = min(line for line in horizontal_lines if line[0] > 200.0)
    return min(below[2], above[2]) - max(below[1], above[1])


def _paper_project_title_entities(doc, title: str):
    entities = []
    for layout in doc.layouts:
        if layout.name.casefold() == "model":
            continue
        entities.extend(
            entity
            for entity in layout.query("TEXT")
            if entity.dxf.text == title
        )
        entities.extend(
            entity for entity in layout.query("MTEXT") if entity.text == title
        )
        entities.extend(
            attrib
            for insert in layout.query("INSERT")
            for attrib in insert.attribs
            if attrib.dxf.text == title and not (int(attrib.dxf.flags) & 1)
        )
    return entities


@pytest.mark.parametrize(
    ("model", "scale", "sheet_fit"),
    [
        (_single_outgoing_model(), "1:10", "enforce"),
        (_dense_double_bus_station(), "1:10", "enforce"),
        (_transformer_station(), "1:10", "enforce"),
        (_three_level_station(), "1:10", "report"),
    ],
    ids=("single-busbar", "double-busbar", "two-levels", "three-levels"),
)
def test_writes_valid_dxf_for_station_topologies(
    tmp_path,
    template_dxf,
    model,
    scale,
    sheet_fit,
):
    drawing_path, report_path, report = _draw(
        tmp_path,
        template_dxf,
        copy.deepcopy(model),
        scale=scale,
        sheet_fit=sheet_fit,
    )

    assert drawing_path is not None
    assert drawing_path.is_file()
    assert report_path.is_file()
    assert report["status"] == "passed"
    assert report["validation"]["audit_errors"] == 0
    assert report["validation"]["template_entity_counts_by_type"]["OLE2FRAME"] == 3
    assert report["project_title"] is None
    assert report["project_title_filled"] is False
    assert report["unfilled_titleblock_fields"] == [
        {"tag": "DRAWING_NO", "label": "Drawing number"}
    ]
    reopened = ezdxf.readfile(drawing_path)
    assert any(
        entity.dxf.text == "Project Title here"
        for entity in reopened.layouts.get("Layout1").query("TEXT")
    )
    assert reopened.dxfversion == "AC1032"
    layout_data = json.loads(
        (report_path.parent / "layout" / "layout.json").read_text(
            encoding="utf-8"
        )
    )
    _assert_viewport_contains_drawing(report, layout_data)
    _assert_sld_output_is_bylayer_black(reopened, report)


def test_sld_entities_stay_in_modelspace_and_paperspace_keeps_template_status_viewport(
    tmp_path,
    template_dxf,
):
    source = ezdxf.readfile(template_dxf)
    source_layout = source.layouts.get("Layout1")
    source_entity_counts = Counter(
        entity.dxftype() for entity in source_layout
    )
    drawing_path, _, report = _draw(
        tmp_path,
        template_dxf,
        _single_outgoing_model(),
        scale="1:1",
        sheet_fit="report",
    )
    drawing = ezdxf.readfile(drawing_path)
    paper = drawing.layouts.get("Layout1")
    status_text = [
        entity
        for entity in paper.query("MTEXT")
        if "NOT FOR ISSUE" in entity.text
    ]
    viewports = list(paper.query("VIEWPORT"))
    generated_viewports = [
        entity for entity in viewports if entity.dxf.layer == "SLD_VIEWPORT"
    ]
    paper_template_counts = Counter(
        entity.dxftype()
        for entity in paper
        if entity not in status_text and entity not in generated_viewports
    )
    paper_sld_entities = [
        entity for entity in paper if entity.dxf.layer.startswith("SLD_")
    ]
    model_sld_entities = [
        entity
        for entity in drawing.modelspace()
        if entity.dxf.layer.startswith("SLD_")
    ]

    assert report["status"] == "passed"
    assert len(status_text) == 1
    assert len(generated_viewports) == 1
    assert len(viewports) == source_entity_counts["VIEWPORT"] + 1
    assert paper_template_counts == source_entity_counts
    assert model_sld_entities
    assert {entity.dxf.handle for entity in paper_sld_entities} == {
        status_text[0].dxf.handle,
        generated_viewports[0].dxf.handle,
    }


@pytest.mark.parametrize(
    ("status", "bay_type", "template_id"),
    [
        ("spare", "outgoing", "outgoing"),
        ("future", "outgoing", "outgoing"),
        ("in_service", "statcom", "statcom"),
    ],
    ids=("spare", "future", "tbd"),
)
def test_marks_spare_future_and_tbd_content(
    tmp_path,
    template_dxf,
    status,
    bay_type,
    template_id,
):
    model = _single_outgoing_model()
    bay = model["voltage_levels"][0]["bays"][0]
    bay["status"] = status
    bay["type"] = bay_type
    bay["template_id"] = template_id
    _, _, report = _draw(tmp_path, template_dxf, model, scale="1:10")

    assert report["status"] == "passed"
    assert report["validation"]["passed"] is True
    assert "SLD_TBD" in report["validation"]["used_layers"]
    if status in {"spare", "future"}:
        drawing = ezdxf.readfile(tmp_path / "out" / "drawing.dxf")
        marked_inserts = list(
            drawing.modelspace().query("INSERT[layer=='SLD_TBD_DASHED']")
        )
        assert marked_inserts
        assert all(entity.dxf.linetype == "BYLAYER" for entity in marked_inserts)
        assert drawing.layers.get("SLD_TBD_DASHED").dxf.linetype == "SLD_DASHED"
        dashed_wires = drawing.modelspace().query(
            "LINE[layer=='SLD_TBD_DASHED_WIRES']"
        )
        assert dashed_wires
        assert all(entity.dxf.linetype == "BYLAYER" for entity in dashed_wires)
        assert (
            drawing.layers.get("SLD_TBD_DASHED_WIRES").dxf.linetype
            == "SLD_DASHED"
        )
    elif bay_type == "statcom":
        drawing = ezdxf.readfile(tmp_path / "out" / "drawing.dxf")
        assert any(
            "DETAILS TBD" in entity.dxf.text
            for entity in drawing.modelspace().query("TEXT[layer=='SLD_TBD']")
        )


def test_writes_station_with_spare_future_and_tbd_bays(tmp_path, template_dxf):
    model = _single_outgoing_model(bay_count=3)
    bays = model["voltage_levels"][0]["bays"]
    bays[0]["status"] = "spare"
    bays[1]["status"] = "future"
    bays[2]["type"] = "statcom"
    bays[2]["template_id"] = "statcom"

    drawing_path, _, report = _draw(tmp_path, template_dxf, model, scale="1:10")

    assert report["status"] == "passed"
    drawing = ezdxf.readfile(drawing_path)
    dashed_wires = drawing.modelspace().query(
        "LINE[layer=='SLD_TBD_DASHED_WIRES']"
    )
    assert dashed_wires
    assert all(entity.dxf.linetype == "BYLAYER" for entity in dashed_wires)
    assert any(
        "DETAILS TBD" in entity.dxf.text
        for entity in drawing.modelspace().query("TEXT[layer=='SLD_TBD']")
    )
    assert len(
        drawing.modelspace().query("INSERT[layer=='SLD_TBD_DASHED']")
    ) > 0


def test_dxf_output_is_deterministic(tmp_path, template_dxf):
    model = _single_outgoing_model()
    first, _, _ = _draw(
        tmp_path / "first",
        template_dxf,
        copy.deepcopy(model),
        scale="1:10",
    )
    second, _, _ = _draw(
        tmp_path / "second",
        template_dxf,
        copy.deepcopy(model),
        scale="1:10",
    )

    assert first.read_bytes() == second.read_bytes()


def test_failed_layout_does_not_write_dxf(tmp_path, template_dxf):
    _, report_path, report = _draw(
        tmp_path,
        template_dxf,
        _single_outgoing_model(),
        scale="1:1",
    )

    assert report["status"] == "failed"
    assert report["drawing_written"] is False
    assert not (tmp_path / "out" / "drawing.dxf").exists()
    assert report_path.is_file()


def test_debug_draw_marks_failed_layout(tmp_path, template_dxf):
    drawing_path, _, report = _draw(
        tmp_path,
        template_dxf,
        _single_outgoing_model(),
        scale="1:1",
        debug_draw=True,
    )

    assert drawing_path is not None
    assert report["diagnostic_draw"] is True
    assert report["not_for_issue"] is True
    reopened = ezdxf.readfile(drawing_path)
    assert any(
        "DIAGNOSTIC DRAWING" in entity.text
        for entity in reopened.layouts.get("Layout1").query("MTEXT")
    )


def test_report_mode_uses_preview_scale_for_nonfitting_sheet(tmp_path, template_dxf):
    drawing_path, _, report = _draw(
        tmp_path,
        template_dxf,
        _single_outgoing_model(),
        scale="1:1",
        sheet_fit="report",
    )

    assert report["status"] == "passed"
    assert report["layout_status"] == "passed"
    assert report["not_for_issue"] is True
    assert "NOT FITTING THE SHEET" in report["drawing_markings"]
    assert report["shortfall_mm"] != [0.0, 0.0]
    assert report["viewport_scale"]["is_preview"] is True
    assert report["viewport_scale"]["denominator"] > 1
    layout_data = json.loads(
        (tmp_path / "out" / "layout" / "layout.json").read_text(
            encoding="utf-8"
        )
    )
    _assert_viewport_contains_drawing(report, layout_data)
    title_text = [
        entity.text
        for entity in ezdxf.readfile(drawing_path)
        .layouts.get("Layout1")
        .query("MTEXT")
    ]
    assert any(
        f"PREVIEW SCALE {report['viewport_scale']['scale']}" in text
        for text in title_text
    )
    paper_text_height = report["text_height_on_paper_mm"]["smallest_mm"]
    if paper_text_height < 2.0:
        assert any("below 2.0 mm" in warning for warning in report["warnings"])
        assert report["status"] == "passed"
    else:
        assert not report["warnings"]
    saved_report = json.loads(
        (tmp_path / "out" / "draw-report.json").read_text(encoding="utf-8")
    )
    assert "NOT FITTING THE SHEET" in saved_report["drawing_markings"]
    assert saved_report["viewport"]["paper_size_mm"] == pytest.approx(
        [644.0, 548.0]
    )
    status_text = next(
        entity
        for entity in ezdxf.readfile(drawing_path)
        .layouts.get("Layout1")
        .query("MTEXT[layer=='SLD_TBD']")
        if "NOT FITTING THE SHEET" in entity.text
    )
    cell_width = _template_title_cell_width(template_dxf)
    status_lines = status_text.text.split("\\P")
    assert 2 <= len(status_lines) <= 3
    assert all(
        len(line) * status_text.dxf.char_height * 0.6 <= cell_width
        for line in status_lines
    )
    assert report["title_status_layout"]["cell_width_mm"] == pytest.approx(
        cell_width
    )


def test_replaces_project_title_without_duplicate_or_overflow(
    tmp_path,
    template_dxf,
):
    title = (
        "SHOAIBA SUBSTATION EXTENSION PHASE THREE NORTH SWITCHYARD "
        "REPLACEMENT PROJECT"
    )
    source = ezdxf.readfile(template_dxf)
    original = next(
        entity
        for entity in source.layouts.get("Layout1").query("TEXT")
        if entity.dxf.text == "Project Title here"
    )
    original_attributes = original.dxf.all_existing_dxf_attribs()

    drawing_path, _, report = _draw(
        tmp_path,
        template_dxf,
        _single_outgoing_model(),
        scale="1:10",
        project_title=title,
    )
    drawing = ezdxf.readfile(drawing_path)
    cell_width = _template_title_cell_width(template_dxf)
    visible_titles = _paper_project_title_entities(drawing, title)
    static_title = next(
        entity
        for entity in drawing.layouts.get("Layout1").query("TEXT")
        if entity.dxf.handle == original.dxf.handle
    )
    title_attribute = next(
        attrib
        for insert in drawing.layouts.get("Layout1").query("INSERT")
        if insert.dxf.name == "TITLEBLOCK_A1"
        for attrib in insert.attribs
        if attrib.dxf.tag == "PROJECT_TITLE"
    )
    title_definition = next(
        definition
        for definition in drawing.blocks["TITLEBLOCK_A1"].query("ATTDEF")
        if definition.dxf.tag == "PROJECT_TITLE"
    )

    assert len(visible_titles) == 1
    assert static_title.dxf.text == title
    assert title_attribute.dxf.text == title
    assert title_attribute.has_embedded_mtext_entity
    assert title_definition.dxf.text == title
    assert title_definition.has_embedded_mtext_entity
    assert " ".join(title_attribute.plain_mtext(fast=False).split()) == title
    assert " ".join(title_definition.plain_mtext(fast=False).split()) == title
    assert "\\P" in title_attribute.virtual_mtext_entity().text
    title_mtext = title_attribute.virtual_mtext_entity()
    assert title_mtext.dxf.width <= cell_width
    assert all(
        len(line) * title_mtext.dxf.char_height * 0.6 <= title_mtext.dxf.width
        for line in title_attribute.plain_mtext(fast=False).splitlines()
    )
    assert int(title_attribute.dxf.flags) & 1
    for key in ("insert", "height", "layer", "style", "halign", "valign"):
        if key in original_attributes:
            assert static_title.dxf.get(key) == original_attributes[key]
    assert (
        len(title) * static_title.dxf.height * 0.6 * static_title.dxf.width
        <= cell_width
    )
    assert all(
        "Project Title here" not in _entity_text(entity)
        for layout in drawing.layouts
        if layout.name.casefold() != "model"
        for entity in layout.query("TEXT MTEXT")
    )
    assert all(
        "Project Title here" not in _entity_text(entity)
        for block in drawing.blocks
        for entity in block.query("TEXT MTEXT ATTDEF")
    )
    assert report["project_title_filled"] is True
    assert report["validation"]["visible_project_title_count"] == 1
    assert report["validation"]["template_default_title_count"] == 0
    assert report["validation"]["raw_embedded_mtext_values"]
    assert {
        "place": "TITLEBLOCK_A1.ATTRIB:PROJECT_TITLE",
        "type": "ATTRIB",
        "handle": title_attribute.dxf.handle,
        "embedded_mtext_updated": True,
    } in report["project_title_updated_places"]
    assert any(
        place["place"] == "TITLEBLOCK_A1.ATTDEF"
        and place["embedded_mtext_updated"]
        for place in report["project_title_updated_places"]
    )
    assert {
        "type": "TEXT",
        "handle": original.dxf.handle,
    } in report["template_title_entity"]


def test_omitting_project_title_preserves_template_default(
    tmp_path,
    template_dxf,
):
    drawing_path, _, report = _draw(
        tmp_path,
        template_dxf,
        _single_outgoing_model(),
        scale="1:10",
    )
    drawing = ezdxf.readfile(drawing_path)
    assert any(
        entity.dxf.text == "Project Title here"
        for entity in drawing.layouts.get("Layout1").query("TEXT")
    )
    assert report["project_title"] is None
    assert report["project_title_filled"] is False
    assert report["validation"]["project_title_filled"] is False
    title_attribute = next(
        attrib
        for insert in drawing.layouts.get("Layout1").query("INSERT")
        if insert.dxf.name == "TITLEBLOCK_A1"
        for attrib in insert.attribs
        if attrib.dxf.tag == "PROJECT_TITLE"
    )
    title_definition = next(
        definition
        for definition in drawing.blocks["TITLEBLOCK_A1"].query("ATTDEF")
        if definition.dxf.tag == "PROJECT_TITLE"
    )
    assert title_attribute.dxf.text == "Project Title here"
    assert title_attribute.plain_mtext(fast=False) == "Project Title here"
    assert title_definition.dxf.text == "Project Title here"
    assert title_definition.plain_mtext(fast=False) == "Project Title here"


@pytest.mark.parametrize(
    "title",
    [
        "North Switchyard Project",
        r"North \P East {Phase 2}",
    ],
)
def test_multiline_project_title_updates_plain_and_embedded_text(
    tmp_path,
    template_dxf,
    title,
):
    drawing_path, _, report = _draw(
        tmp_path,
        template_dxf,
        _single_outgoing_model(),
        scale="1:10",
        project_title=title,
    )
    drawing = ezdxf.readfile(drawing_path)
    title_attribute = next(
        attrib
        for insert in drawing.layouts.get("Layout1").query("INSERT")
        if insert.dxf.name == "TITLEBLOCK_A1"
        for attrib in insert.attribs
        if attrib.dxf.tag == "PROJECT_TITLE"
    )
    title_definition = next(
        definition
        for definition in drawing.blocks["TITLEBLOCK_A1"].query("ATTDEF")
        if definition.dxf.tag == "PROJECT_TITLE"
    )

    assert title_attribute.dxf.text == title
    assert title_definition.dxf.text == title
    assert " ".join(title_attribute.plain_mtext(fast=False).split()) == title
    assert " ".join(title_definition.plain_mtext(fast=False).split()) == title
    assert report["project_title_filled"] is True
    assert report["validation"]["passed"] is True


@pytest.mark.skipif(
    not _REAL_STATION_MODEL.is_file(),
    reason="external real-station model is not available",
)
def test_real_station_viewport_contains_full_drawing(tmp_path, template_dxf):
    drawing_path, _, report = generate_drawing(
        _REAL_STATION_MODEL,
        tmp_path / "real-station",
        template_dxf=template_dxf,
        scale="auto",
        sheet_fit="report",
    )

    assert drawing_path is not None
    assert report["viewport_scale"] == {
        "denominator": 10.0,
        "is_preview": False,
        "scale": "1:10",
    }
    layout_data = json.loads(
        (tmp_path / "real-station" / "layout" / "layout.json").read_text(
            encoding="utf-8"
        )
    )
    _assert_viewport_contains_drawing(report, layout_data)


@pytest.mark.parametrize(
    ("bay_count", "expected_scale"),
    [(18, 12.5), (22, 15.0), (40, 25.0)],
    ids=("fits-at-12.5", "fits-at-15", "fits-at-25"),
)
def test_wide_station_chooses_smallest_fitting_preview_scale(
    tmp_path,
    template_dxf,
    bay_count,
    expected_scale,
):
    _, _, report = _draw(
        tmp_path,
        template_dxf,
        _single_outgoing_model(bay_count=bay_count),
        scale="auto",
        sheet_fit="report",
    )
    layout_data = json.loads(
        (tmp_path / "out" / "layout" / "layout.json").read_text(
            encoding="utf-8"
        )
    )
    _assert_viewport_contains_drawing(report, layout_data)
    bounds = layout_data["drawing_bounds_mm"]
    paper_width, paper_height = report["viewport"]["paper_size_mm"]
    required = max(
        (bounds[2] - bounds[0]) / paper_width,
        (bounds[3] - bounds[1]) / paper_height,
    )
    smallest_fitting_scale = next(
        scale for scale in _PREVIEW_SCALES if scale + 1e-9 >= required
    )

    assert report["viewport_scale"]["is_preview"] is True
    assert expected_scale == smallest_fitting_scale
    assert report["viewport_scale"]["denominator"] == smallest_fitting_scale


def test_cli_accepts_writer_options(tmp_path, template_dxf, capsys):
    model_path = _write_station(tmp_path / "model", _single_outgoing_model())
    output = tmp_path / "cli-out"

    result = main(
        [
            str(model_path),
            "--out",
            str(output),
            "--template-dxf",
            str(template_dxf),
            "--project-title",
            "CLI title",
            "--scale",
            "1:10",
            "--sheet-fit",
            "enforce",
        ]
    )

    assert result == 0
    assert "Manual verification in AutoCAD:" in capsys.readouterr().out
    report = json.loads((output / "draw-report.json").read_text(encoding="utf-8"))
    assert report["project_title"] == "CLI title"


def test_rejects_templates_older_than_autocad_2018(tmp_path):
    template = _synthetic_template(tmp_path / "legacy-template.dxf", "R2013")
    model_path = _write_station(tmp_path / "model", _single_outgoing_model())

    with pytest.raises(DrawingError, match="AutoCAD 2018"):
        generate_drawing(
            model_path,
            tmp_path / "out",
            template_dxf=template,
            scale="1:10",
        )


@pytest.mark.parametrize(
    "damage",
    [
        "missing-insert",
        "outside-viewport",
        "missing-block",
        "project-title-embedded",
    ],
)
def test_validation_rejects_damaged_drawing(tmp_path, template_dxf, damage):
    drawing_path, _, _ = _draw(
        tmp_path,
        template_dxf,
        _single_outgoing_model(),
        scale="1:10",
    )
    doc = ezdxf.readfile(drawing_path)
    layout_data = json.loads(
        (tmp_path / "out" / "layout" / "layout.json").read_text(encoding="utf-8")
    )
    snapshot = _snapshot_template(doc)
    viewport = next(
        entity
        for entity in doc.layouts.get("Layout1").query("VIEWPORT")
        if entity.dxf.layer == "SLD_VIEWPORT"
    )
    title = next(
        attrib.dxf.text
        for insert in doc.layouts.get("Layout1").query("INSERT")
        if insert.dxf.name == "TITLEBLOCK_A1"
        for attrib in insert.attribs
        if attrib.dxf.tag == "PROJECT_TITLE"
    ) or None
    if damage == "missing-insert":
        doc.modelspace().query("INSERT")[0].destroy()
    elif damage == "outside-viewport":
        doc.modelspace().add_line((100000.0, 100000.0), (100001.0, 100001.0))
    elif damage == "project-title-embedded":
        attrib = next(
            attrib
            for insert in doc.layouts.get("Layout1").query("INSERT")
            if insert.dxf.name == "TITLEBLOCK_A1"
            for attrib in insert.attribs
            if attrib.dxf.tag == "PROJECT_TITLE"
        )
        embedded = attrib.virtual_mtext_entity()
        embedded.text = "Stale title"
        attrib.set_mtext(embedded, graphic_properties=False)
        attrib.dxf.text = title or ""
    else:
        block_name = doc.modelspace().query("INSERT")[0].dxf.name
        doc.blocks.delete_block(block_name, safe=False)

    result = _validate_document(
        doc,
        layout_data,
        viewport.dxf.handle,
        snapshot,
        title,
    )

    assert result["passed"] is False
    assert result["errors"]


def test_validation_detects_upside_down_text_inside_rotated_symbol(
    tmp_path,
    template_dxf,
):
    drawing_path, _, _ = _draw(
        tmp_path,
        template_dxf,
        _transformer_station(),
        scale="1:10",
    )
    doc = ezdxf.readfile(drawing_path)
    insert = next(
        entity
        for entity in doc.modelspace().query("INSERT")
        if entity.dxf.name.startswith("legend-earthing-switch")
        and entity.dxf.rotation == 180.0
    )
    doc.blocks[insert.dxf.name].query("TEXT")[0].dxf.rotation = 0.0
    layout_data = json.loads(
        (tmp_path / "out" / "layout" / "layout.json").read_text(encoding="utf-8")
    )
    snapshot = _snapshot_template(doc)
    viewport = next(
        entity
        for entity in doc.layouts.get("Layout1").query("VIEWPORT")
        if entity.dxf.layer == "SLD_VIEWPORT"
    )
    title = next(
        attrib.dxf.text
        for layout in doc.layouts
        if layout.name.casefold() != "model"
        for titleblock in layout.query("INSERT")
        if titleblock.dxf.name == "TITLEBLOCK_A1"
        for attrib in titleblock.attribs
        if attrib.dxf.tag == "PROJECT_TITLE"
    ) or None

    result = _validate_document(
        doc,
        layout_data,
        viewport.dxf.handle,
        snapshot,
        title,
    )

    assert result["passed"] is False
    assert any("non-upright block text rotation" in error for error in result["errors"])
