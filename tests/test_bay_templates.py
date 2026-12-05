import copy
import math
from pathlib import Path

import ezdxf
import pytest

from cad.bay_templates import (
    BayTemplateError,
    generate_template_previews,
    load_project_profile,
    load_template_set,
    load_transformer_template,
    render_template_preview,
    resolve_station_templates,
    resolve_template,
)
from cad.station_model import load_station_model, validate_station_model, StationModelError
from cad.symbol_library import connection_points_from_block, load_symbol_library


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
PROFILE_PATH = EXAMPLES / "project-profile-empty.json"


def _template(template_set: str, template_id: str) -> dict:
    data = load_template_set(template_set)
    return next(template for template in data["templates"] if template["id"] == template_id)


def _record(value, *, kind="manual", status="confirmed"):
    source = {"kind": kind}
    if kind == "pts":
        source.update({"page": 7, "quoted_text": "Synthetic quoted evidence"})
    return {"value": value, "source": source, "status": status}


def test_examples_declare_bus_arrangements_and_multilevel_template_selection():
    model = load_station_model(EXAMPLES / "station-multilevel.json")
    assert model["voltage_levels"][0]["arrangement"] == "double_busbar"
    assert model["voltage_levels"][1]["arrangement"] == "single_busbar"
    assert len(resolve_station_templates(model, EXAMPLES / "station-multilevel.json")) == 14


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("gis-double-bus-draft", {"line.overhead", "line.cable", "transformer_hv", "bus_coupler", "section_link.breaker", "section_link.disconnector", "bus_vt"}),
        ("outgoing-switchgear-draft", {"transformer_lv", "outgoing", "section_link.breaker", "bus_vt"}),
    ],
)
def test_template_sets_are_station_independent_data_files(name, expected):
    template_set = load_template_set(name)
    assert {template["id"] for template in template_set["templates"]} == expected
    assert template_set["status"] == "draft"


def test_line_template_path_and_branch_anchors_match_the_approved_draft_order():
    template = _template("gis-double-bus-draft", "line.overhead")
    chain = [
        (item["kind"], item.get("id"), tuple(b["id"] for b in item.get("branches", [])))
        for item in template["path"]
    ]
    assert chain == [
        ("device", "ct_inner", ()),
        ("device", "circuit_breaker", ()),
        ("device", "ct_outer", ()),
        ("tap", "es_line_tap", ("line_es",)),
        ("device", "line_disconnector", ()),
        ("tap", "hses_tap", ("line_hses",)),
        ("tap", "vt_tap", ("line_vt",)),
        ("device", "sf6_air_bushing", ()),
        ("device", "external_ct", ()),
        ("tap", "surge_arrester_tap", ("line_sa",)),
        ("device", "line_end", ()),
    ]
    assert template["selector"]["earthing_branch"]["id"] == "selector_es"
    assert template["selector"]["earthing_branch"]["at"] == (
        "selector_outer[{connection_index}]"
    )
    assert template["selector"]["earthing_branch"]["slot"] == "selector_es.presence"
    assert template["selector"]["join_node"] == "selector_join"


def test_cable_transformer_and_outgoing_sequences_keep_separate_transformer_and_taps():
    cable = _template("gis-double-bus-draft", "line.cable")
    assert [item["id"] for item in cable["path"] if item["kind"] == "device"] == [
        "ct_inner",
        "circuit_breaker",
        "ct_outer",
        "line_disconnector",
        "sf6_cable_compartment",
        "cable_end",
    ]
    assert all(item["id"] != "external_ct" for item in cable["path"])
    assert all(
        branch["id"] != "line_sa"
        for item in cable["path"]
        for branch in item.get("branches", [])
    )

    transformer_lv = _template("outgoing-switchgear-draft", "transformer_lv")
    assert [item["id"] for item in transformer_lv["path"]] == [
        "ct_inner",
        "withdrawable_cb",
        "ct_outer",
        "es_tap",
        "fused_vt_tap",
    ]
    fused_vt = transformer_lv["path"][-1]["branches"][0]
    assert [device["symbol"] for device in fused_vt["devices"]] == [
        "legend-fuse",
        "legend-voltage-transformer",
    ]
    assert all(
        item.get("symbol") != "legend-transformer" for item in transformer_lv["path"]
    )


def test_selector_bank_uses_only_all_explicit_connections():
    model = load_station_model(EXAMPLES / "station-multilevel.json")
    level = model["voltage_levels"][0]
    level["arrangement"] = "multiple_busbar"
    level["busbars"].append(
        {"id": "bb-c", "sections": [{"id": "c1"}, {"id": "c2"}]}
    )
    line = next(bay for bay in level["bays"] if bay["type"] == "line")
    line["bus_connections"].append({"busbar_id": "bb-b", "section_id": "b1"})
    line["bus_connections"].append({"busbar_id": "bb-c", "section_id": "c1"})
    resolved = resolve_station_templates(model, EXAMPLES / "station-multilevel.json")
    assert len(resolved) == 14
    assert len(line["bus_connections"]) == 3


def test_transformer_is_separate_and_has_explicit_winding_terminal_mapping():
    hv = _template("gis-double-bus-draft", "transformer_hv")
    lv = _template("outgoing-switchgear-draft", "transformer_lv")
    assert all(item.get("symbol") != "legend-transformer" for item in hv["path"] + lv["path"])
    transformer = load_transformer_template("transformer.two_winding")
    assert transformer["terminal_map"] == {"hv": "t1", "lv": "t2"}
    assert "neutral_earthing_resistor" in transformer["optional_slots_deferred"]


def test_profile_values_require_source_and_status_and_override_precedence_is_bay_profile_template():
    template = _template("gis-double-bus-draft", "line.overhead")
    profile = {
        "schema_version": 1,
        "values": {
            "gis-double-bus-draft": {
                "line.overhead": {
                    "ct_inner.core_count": _record(4, kind="pts"),
                    "ct_outer.core_count": _record(3, status="unconfirmed"),
                }
            }
        },
    }
    bay_overrides = {"ct_inner.core_count": _record(5)}
    resolved = resolve_template(
        "gis-double-bus-draft",
        template,
        profile,
        bay_overrides=bay_overrides,
    )
    assert resolved.values["ct_inner.core_count"]["value"] == 5
    assert resolved.values["ct_inner.core_count"]["origin"] == "bay_override"
    assert resolved.values["ct_outer.core_count"]["value"] == 3
    assert resolved.values["ct_outer.core_count"]["origin"] == "project_profile"
    assert resolved.draft
    assert resolved.values["ct_inner.core_count"]["source"] == {"kind": "manual"}


def test_required_tbd_blocks_and_optional_tbd_is_reported():
    template = {
        "id": "test.required",
        "status": "draft",
        "slots": {
            "required_rating": {"kind": "parameter", "default": "TBD", "required": True}
        },
    }
    with pytest.raises(BayTemplateError, match="required value is TBD"):
        resolve_template("synthetic-set", template, {"schema_version": 1, "values": {}})

    optional = copy.deepcopy(template)
    optional["slots"]["required_rating"]["required"] = False
    resolved = resolve_template("synthetic-set", optional, {"schema_version": 1, "values": {}})
    assert resolved.tbd_items == ("required_rating",)
    assert resolved.draft


def test_optional_absent_devices_are_omitted_and_tbd_devices_are_not_counted_as_blocks():
    template = _template("gis-double-bus-draft", "section_link.disconnector")
    library = load_symbol_library("legend")
    unknown_doc = render_template_preview(
        "gis-double-bus-draft", template, library
    )
    unknown_space = unknown_doc.modelspace()
    assert len(unknown_space.query("LWPOLYLINE[layer=='SLD_TBD']")) == 4
    assert len(unknown_space.query("INSERT[name=='legend-current-transformer']")) == 0
    assert len(unknown_space.query("LINE[layer=='SLD_WIRES']")) > 0
    assert any(entity.dxf.text == "TBD" for entity in unknown_space.query("TEXT[layer=='SLD_TBD']"))

    profile = {
        "schema_version": 1,
        "values": {
            "gis-double-bus-draft": {
                "section_link.disconnector": {
                    key: _record("absent")
                    for key in (
                        "ct_inner.presence",
                        "ct_outer.presence",
                        "es_inner.presence",
                        "es_outer.presence",
                    )
                }
            }
        },
    }
    absent_doc = render_template_preview(
        "gis-double-bus-draft", template, library, profile=profile
    )
    assert len(absent_doc.modelspace().query("LWPOLYLINE[layer=='SLD_TBD']")) == 0
    assert len(absent_doc.modelspace().query("INSERT[name=='legend-current-transformer']")) == 0


def test_unknown_parameter_is_listed_without_becoming_a_presence_placeholder():
    template = _template("gis-double-bus-draft", "line.overhead")
    doc = render_template_preview(
        "gis-double-bus-draft", template, load_symbol_library("legend")
    )
    space = doc.modelspace()
    assert len(space.query("LWPOLYLINE[layer=='SLD_TBD']")) == 1
    labels = [text.dxf.text for text in space.query("TEXT[layer=='SLD_TBD']")]
    assert any("ct_inner.core_count" in label for label in labels)
    assert any("ct_outer.core_count" in label for label in labels)


def test_unconfirmed_pts_value_and_invalid_profile_source():
    profile = load_project_profile(PROFILE_PATH)
    assert profile["schema_version"] == 1
    invalid = {
        "schema_version": 1,
        "values": {
            "gis-double-bus-draft": {
                "line.overhead": {
                    "ct_inner.core_count": {
                        "value": 2,
                        "source": {"kind": "pts", "page": 3},
                        "status": "confirmed",
                    }
                }
            }
        },
    }
    with pytest.raises(BayTemplateError, match="quoted_text"):
        resolve_template("gis-double-bus-draft", _template("gis-double-bus-draft", "line.overhead"), invalid)

    invalid["values"]["gis-double-bus-draft"]["line.overhead"][
        "ct_inner.core_count"
    ]["status"] = []
    with pytest.raises(BayTemplateError, match="status: expected confirmed or unconfirmed"):
        resolve_template(
            "gis-double-bus-draft",
            _template("gis-double-bus-draft", "line.overhead"),
            invalid,
        )


@pytest.mark.parametrize("bay_type", ["statcom", "station_service"])
def test_unapproved_bay_types_fail_with_clear_no_template_error(bay_type):
    model = load_station_model(EXAMPLES / "station-multilevel.json")
    model["voltage_levels"][0]["bays"][0]["type"] = bay_type
    model["voltage_levels"][0]["bays"][0]["template_id"] = bay_type
    model["voltage_levels"][0]["bays"][0].pop("medium", None)
    with pytest.raises(BayTemplateError, match=f"no approved template for '{bay_type}'"):
        resolve_station_templates(model, EXAMPLES / "station-multilevel.json")


def test_preview_generation_writes_reopenable_draft_dxfs(tmp_path):
    paths = generate_template_previews(tmp_path)
    assert len(paths) == 12
    library = load_symbol_library("legend")
    for path in paths:
        doc = ezdxf.readfile(path)
        assert doc.header["$INSUNITS"] == 4
        assert not doc.audit().errors
        assert doc.modelspace().query("TEXT[layer=='SLD_TBD']")
        assert doc.layers.has_entry("SLD_TBD")
        assert doc.layers.get("SLD_TBD").dxf.color == 1
        _assert_block_connection_points_touch_wires_or_adjacent_symbols(doc, library)


def _assert_block_connection_points_touch_wires_or_adjacent_symbols(doc, library):
    space = doc.modelspace()
    wire_ends = []
    for line in space.query("LINE[layer=='SLD_WIRES']"):
        wire_ends.extend(
            [
                (line.dxf.start.x, line.dxf.start.y),
                (line.dxf.end.x, line.dxf.end.y),
            ]
        )
    block_points = []
    for insert in space.query("INSERT"):
        angle = math.radians(insert.dxf.rotation)
        for point in connection_points_from_block(library, insert.dxf.name):
            x = point.x_mm * math.cos(angle) - point.y_mm * math.sin(angle)
            y = point.x_mm * math.sin(angle) + point.y_mm * math.cos(angle)
            block_points.append((insert.dxf.insert.x + x, insert.dxf.insert.y + y))
    for index, point in enumerate(block_points):
        on_wire = any(math.dist(point, end) < 1e-7 for end in wire_ends)
        touches_symbol = any(
            other_index != index and math.dist(point, other) < 1e-7
            for other_index, other in enumerate(block_points)
        )
        assert on_wire or touches_symbol, f"unconnected block connection point: {point}"


def test_model_requires_explicit_supported_arrangement_for_drawing():
    model = load_station_model(EXAMPLES / "station-multilevel.json")
    del model["voltage_levels"][0]["arrangement"]
    validate_station_model(model)
    with pytest.raises(BayTemplateError, match="arrangement: TBD"):
        resolve_station_templates(model, EXAMPLES / "station-multilevel.json")

    model["voltage_levels"][0]["arrangement"] = "ring"
    with pytest.raises(StationModelError, match="unsupported arrangement"):
        validate_station_model(model)


def test_line_template_requires_explicit_matching_medium():
    model = load_station_model(EXAMPLES / "station-multilevel.json")
    line = next(
        bay for bay in model["voltage_levels"][0]["bays"] if bay["type"] == "line"
    )
    line["medium"] = "TBD"
    with pytest.raises(BayTemplateError, match=r"\.medium: TBD"):
        resolve_station_templates(model, EXAMPLES / "station-multilevel.json")

    line["medium"] = "cable"
    with pytest.raises(BayTemplateError, match=r"\.medium: 'cable' conflicts"):
        resolve_station_templates(model, EXAMPLES / "station-multilevel.json")
