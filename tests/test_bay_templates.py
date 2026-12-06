import copy
import hashlib
import json
import math
from pathlib import Path

import ezdxf
from ezdxf import bbox
import pytest

from cad.bay_templates import (
    BayTemplateError,
    generate_template_previews,
    load_project_profile,
    load_template_set,
    load_transformer_template,
    render_template_preview,
    render_transformer_preview,
    resolve_station_templates,
    resolve_template,
)
from cad.station_model import load_station_model, validate_station_model, StationModelError
from cad.symbol_library import connection_points_from_block, load_symbol_library
from cad.template_geometry import build_template_geometry


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
PROFILE_PATH = EXAMPLES / "project-profile-empty.json"

PREVIEW_GEOMETRY_SHA256 = {
    "gis-double-bus-draft--bus_coupler": "f0dc4f2c31fc5992cd40cd12dae70ccbcf7ef065d2404f550c6eb2381644b28b",
    "gis-double-bus-draft--bus_vt": "922f25e879ce82a0d8c1ee632d960ad588a7104b01095027f0a7d0be1aab9047",
    "gis-double-bus-draft--line.cable": "75b3301525621409cf6c25f827e842cf0c2a5e5e4a6530303b5b7e32aa953055",
    "gis-double-bus-draft--line.overhead": "50efc0ce50cf71da62c4cfdd61ce8f9b2029902b0850b2eebc052f2ed5a820e4",
    "gis-double-bus-draft--section_link.breaker": "e93f310fb67bcbab6966f89151de2e8325b2e702e443e70532d73f8fca70b3f0",
    "gis-double-bus-draft--section_link.disconnector": "3cacd0b54152bd1867bd10a06b64c988c80dbc3afb94d1b95ffd4e23caa222cb",
    "gis-double-bus-draft--transformer_hv": "821e98b9fb55043fb5797afe18610502f826f498d45f755aca0714b912d3eea2",
    "outgoing-switchgear-draft--bus_vt": "00af08698aced63bc1b558564fd4a07b63c4bb3f655fa5ff966169a2f490c031",
    "outgoing-switchgear-draft--outgoing": "0ebbc6093766fc39b4e120d712fae8c6e849ae7e3d82f721989162603255cfe6",
    "outgoing-switchgear-draft--section_link.breaker": "173e98b5d26a15253324930c536f88d503fd787d350ad242812555c8dedde118",
    "outgoing-switchgear-draft--statcom": "1dd119c6894b90951dec42408223efc048bff404e7b81da43adbda73e25720d8",
    "outgoing-switchgear-draft--station_service": "01caa9d4084c86ee9d7f92eec078d9e5f3f98f99362bd706654b005496136ced",
    "outgoing-switchgear-draft--transformer_lv": "49467df714aa39522cf392fd5fe9d910f51f825b9342a482836b270492c6a588",
    "transformer.two_winding": "a7e4badc39a43036c5fe0002a961048d5e89b4abb0eb35c2fa83f665828134c8",
}


def _template(template_set: str, template_id: str) -> dict:
    data = load_template_set(template_set)
    return next(template for template in data["templates"] if template["id"] == template_id)


def _record(value, *, kind="manual", status="confirmed"):
    source = {"kind": kind}
    if kind == "pts":
        source.update({"page": 7, "quoted_text": "Synthetic quoted evidence"})
    return {"value": value, "source": source, "status": status}


def _preview_entity_signature(doc) -> str:
    def normalize(value):
        if hasattr(value, "x") and hasattr(value, "y"):
            return [
                round(float(value.x), 6),
                round(float(value.y), 6),
                round(float(getattr(value, "z", 0.0)), 6),
            ]
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in sorted(value.items())}
        if isinstance(value, (tuple, list)):
            return [normalize(item) for item in value]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return round(float(value), 6)
        if isinstance(value, (str, bool)) or value is None:
            return value
        return repr(value)

    entities = []
    for entity in doc.modelspace():
        attributes = {
            key: normalize(value)
            for key, value in sorted(entity.dxfattribs().items())
            if key not in {"handle", "owner"}
        }
        if entity.dxftype() == "TEXT" and attributes.get("text") in {
            "NO TBD ITEMS",
            "TBD ITEMS",
        }:
            attributes["text"] = "<TBD SUMMARY>"
        signature = {"type": entity.dxftype(), "attrs": attributes}
        if entity.dxftype() == "LWPOLYLINE":
            signature["vertices"] = normalize(entity.get_points("xyb"))
        elif entity.dxftype() == "HATCH":
            signature["paths"] = [
                {
                    "flags": path.path_type_flags,
                    "edges": [
                        {
                            key: normalize(value)
                            for key, value in sorted(vars(edge).items())
                        }
                        for edge in path.edges
                    ],
                }
                for path in entity.paths
            ]
        entities.append(signature)
    encoded = json.dumps(
        entities,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def test_examples_declare_bus_arrangements_and_multilevel_template_selection():
    model = load_station_model(EXAMPLES / "station-multilevel.json")
    assert model["voltage_levels"][0]["arrangement"] == "double_busbar"
    assert model["voltage_levels"][1]["arrangement"] == "single_busbar"
    assert len(resolve_station_templates(model, EXAMPLES / "station-multilevel.json")) == 14


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("gis-double-bus-draft", {"line.overhead", "line.cable", "transformer_hv", "bus_coupler", "section_link.breaker", "section_link.disconnector", "bus_vt"}),
        ("outgoing-switchgear-draft", {"transformer_lv", "outgoing", "section_link.breaker", "bus_vt", "statcom", "station_service"}),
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


def test_transformer_hv_vt_branch_has_an_isolating_link_before_the_vt():
    template = _template("gis-double-bus-draft", "transformer_hv")
    vt_tap = next(item for item in template["path"] if item.get("id") == "vt_tap")
    assert [
        (device["id"], device["symbol"])
        for device in vt_tap["branches"][0]["devices"]
    ] == [
        ("transformer_hv_vt_isolating_link", "draft-isolating-link"),
        ("transformer_hv_vt", "legend-voltage-transformer"),
    ]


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
        "draft-fuse",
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


def test_shared_geometry_expands_selector_bank_to_each_explicit_bus_connection():
    template = _template("gis-double-bus-draft", "line.overhead")
    libraries = {
        "legend": load_symbol_library("legend"),
        "draft-switchgear": load_symbol_library("draft-switchgear"),
    }

    geometry = build_template_geometry(
        "gis-double-bus-draft",
        template,
        libraries,
        connection_count=2,
        preview_annotations=False,
    )
    space = geometry.document.modelspace()
    bus_points = {
        (round(point.dxf.location.x, 6), round(point.dxf.location.y, 6))
        for point in space.query("POINT[layer=='SLD_BUS']")
    }
    selector_refs = [
        insert
        for insert in space.query("INSERT")
        if insert.dxf.name == "legend-disconnector"
    ]

    assert len(geometry.connection_ports) == 2
    assert set(geometry.connection_ports) == bus_points
    assert len(selector_refs) == 3
    assert any(
        math.isclose(line.dxf.start.y, 90.0, abs_tol=1e-8)
        and math.isclose(line.dxf.end.y, 90.0, abs_tol=1e-8)
        and math.isclose(
            abs(line.dxf.end.x - line.dxf.start.x), 250.0, abs_tol=1e-8
        )
        for line in space.query("LINE[layer=='SLD_WIRES']")
    )


def test_shared_geometry_places_selector_inputs_at_explicit_coordinates():
    template = _template("gis-double-bus-draft", "line.overhead")
    libraries = {
        "legend": load_symbol_library("legend"),
        "draft-switchgear": load_symbol_library("draft-switchgear"),
    }
    ports = ((-80.0, 400.0), (135.0, 50.0))

    geometry = build_template_geometry(
        "gis-double-bus-draft",
        template,
        libraries,
        preview_annotations=False,
        connection_points=ports,
    )
    saved_ports = {
        (round(point.dxf.location.x, 6), round(point.dxf.location.y, 6))
        for point in geometry.document.modelspace().query("POINT[layer=='SLD_BUS']")
    }
    selector_refs = [
        insert
        for insert in geometry.document.modelspace().query("INSERT")
        if insert.dxf.name == "legend-disconnector"
    ]

    assert geometry.connection_ports == ports
    assert saved_ports == set(ports)
    assert len(selector_refs) == 3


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
        "gis-double-bus-draft",
        template,
        {
            "legend": load_symbol_library("legend"),
            "draft-switchgear": load_symbol_library("draft-switchgear"),
        },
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
def test_missing_placeholder_template_fails_with_catalog_lookup_error(bay_type):
    model = load_station_model(EXAMPLES / "station-multilevel.json")
    model["voltage_levels"][0]["bays"][0]["type"] = bay_type
    model["voltage_levels"][0]["bays"][0]["template_id"] = bay_type
    model["voltage_levels"][0]["bays"][0].pop("medium", None)
    with pytest.raises(
        BayTemplateError,
        match=f"Template '{bay_type}' is not defined in template set 'gis-double-bus-draft'",
    ):
        resolve_station_templates(model, EXAMPLES / "station-multilevel.json")


@pytest.mark.parametrize("bay_type", ["statcom", "station_service"])
def test_outgoing_placeholder_is_draft_box_without_device_blocks(bay_type):
    template = _template("outgoing-switchgear-draft", bay_type)
    libraries = {
        "legend": load_symbol_library("legend"),
        "draft-switchgear": load_symbol_library("draft-switchgear"),
    }
    doc = render_template_preview(
        "outgoing-switchgear-draft",
        template,
        libraries,
    )
    space = doc.modelspace()
    boxes = list(space.query("LWPOLYLINE[layer=='SLD_TBD']"))
    assert boxes
    assert all(box.dxf.linetype == "SLD_DASHED" for box in boxes)
    assert not space.query("INSERT")
    assert space.query("LINE[layer=='SLD_WIRES']")
    assert any(
        bay_type.replace("_", " ").upper() in text.dxf.text
        for text in space.query("TEXT[layer=='SLD_TBD']")
    )


def test_preview_entities_match_the_pre_refactor_geometry_signature():
    libraries = {
        "legend": load_symbol_library("legend"),
        "draft-switchgear": load_symbol_library("draft-switchgear"),
    }
    signatures = {}
    for template_set_name in (
        "gis-double-bus-draft",
        "outgoing-switchgear-draft",
    ):
        for template in load_template_set(template_set_name)["templates"]:
            key = f"{template_set_name}--{template['id']}"
            doc = render_template_preview(
                template_set_name,
                template,
                libraries,
            )
            signatures[key] = _preview_entity_signature(doc)
            if template["id"] in {"statcom", "station_service"}:
                texts = {
                    item.dxf.text
                    for item in doc.modelspace().query("TEXT[layer=='SLD_TBD']")
                }
                assert "DETAILS TBD" in " ".join(texts)
                assert "TBD ITEMS" in texts
                assert "NO TBD ITEMS" not in texts

    transformer = load_transformer_template("transformer.two_winding")
    signatures["transformer.two_winding"] = _preview_entity_signature(
        render_transformer_preview(transformer, libraries)
    )
    assert signatures == PREVIEW_GEOMETRY_SHA256


def test_preview_generation_writes_reopenable_draft_dxfs(tmp_path):
    paths = generate_template_previews(tmp_path)
    assert len(paths) == 14
    for path in paths:
        doc = ezdxf.readfile(path)
        assert doc.header["$INSUNITS"] == 4
        assert not doc.audit().errors
        assert doc.modelspace().query("TEXT[layer=='SLD_TBD']")
        assert doc.layers.has_entry("SLD_TBD")
        assert doc.layers.get("SLD_TBD").dxf.color == 1
        _assert_block_connection_points_touch_wires_or_adjacent_symbols(doc)
        if "line-overhead" in path.name or "line-cable" in path.name:
            labels = [
                text.dxf.text
                for text in doc.modelspace().query("TEXT[layer=='SLD_DEVICE_LABEL']")
            ]
            expected_ct_labels = 3 if "line-overhead" in path.name else 2
            assert (
                sum("CORES: TBD" in label.upper() for label in labels)
                == expected_ct_labels
            )


def test_preview_generation_is_byte_deterministic(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first_paths = generate_template_previews(first)
    second_paths = generate_template_previews(second)
    assert {path.name for path in first_paths} == {path.name for path in second_paths}
    for path in first_paths:
        assert path.read_bytes() == (second / path.name).read_bytes(), path.name


def test_missing_or_empty_symbol_blocks_raise_clear_errors():
    template = _template("outgoing-switchgear-draft", "outgoing")
    library = load_symbol_library("legend")
    with pytest.raises(BayTemplateError, match="missing from the selected symbol sets"):
        render_template_preview(
            "outgoing-switchgear-draft",
            template,
            {"legend": library},
        )

    empty_library = ezdxf.new()
    empty_library.blocks.new("draft-fuse")
    with pytest.raises(BayTemplateError, match="exists but is empty"):
        render_template_preview(
            "outgoing-switchgear-draft",
            _template("outgoing-switchgear-draft", "bus_vt"),
            {
                "legend": library,
                "empty": empty_library,
            },
        )


EXPECTED_PREVIEW_BLOCKS = {
    "gis-double-bus-draft--line-overhead.dxf": [
        "legend-disconnector",
        "legend-current-transformer",
        "legend-circuit-breaker",
        "legend-current-transformer",
        "legend-earthing-switch",
        "legend-disconnector",
        "legend-high-speed-earthing-switch",
        "draft-isolating-link",
        "legend-voltage-transformer",
        "legend-sf6-air-bushing",
        "legend-current-transformer",
        "legend-surge-arrester",
        "legend-ohl-feeder",
    ],
    "gis-double-bus-draft--line-cable.dxf": [
        "legend-disconnector",
        "legend-current-transformer",
        "legend-circuit-breaker",
        "legend-current-transformer",
        "legend-earthing-switch",
        "legend-disconnector",
        "legend-high-speed-earthing-switch",
        "draft-isolating-link",
        "legend-voltage-transformer",
        "legend-sf6-cable-compartment",
        "legend-cable-sealing-end",
    ],
    "gis-double-bus-draft--transformer_hv.dxf": [
        "legend-disconnector",
        "legend-current-transformer",
        "legend-circuit-breaker",
        "legend-current-transformer",
        "legend-earthing-switch",
        "draft-isolating-link",
        "legend-voltage-transformer",
        "legend-sf6-air-bushing",
        "legend-surge-arrester",
    ],
    "gis-double-bus-draft--bus_coupler.dxf": [
        "legend-disconnector",
        "legend-earthing-switch",
        "legend-current-transformer",
        "legend-circuit-breaker",
        "legend-current-transformer",
        "legend-earthing-switch",
        "legend-disconnector",
    ],
    "gis-double-bus-draft--section_link-breaker.dxf": [
        "legend-disconnector",
        "legend-earthing-switch",
        "legend-current-transformer",
        "legend-circuit-breaker",
        "legend-current-transformer",
        "legend-earthing-switch",
        "legend-disconnector",
    ],
    "gis-double-bus-draft--section_link-disconnector.dxf": [
        "legend-disconnector",
        "legend-disconnector",
    ],
    "gis-double-bus-draft--bus_vt.dxf": [
        "draft-isolating-link",
        "legend-voltage-transformer",
        "legend-earthing-switch",
    ],
    "outgoing-switchgear-draft--transformer_lv.dxf": [
        "legend-current-transformer",
        "draft-withdrawable-circuit-breaker",
        "legend-current-transformer",
        "legend-earthing-switch",
        "draft-fuse",
        "legend-voltage-transformer",
    ],
    "outgoing-switchgear-draft--outgoing.dxf": [
        "legend-current-transformer",
        "draft-withdrawable-circuit-breaker",
        "legend-current-transformer",
        "legend-earthing-switch",
        "legend-cable-sealing-end",
    ],
    "outgoing-switchgear-draft--section_link-breaker.dxf": [
        "legend-current-transformer",
        "draft-withdrawable-circuit-breaker",
        "legend-current-transformer",
    ],
    "outgoing-switchgear-draft--bus_vt.dxf": [
        "draft-fuse",
        "legend-voltage-transformer",
        "legend-earthing-switch",
    ],
    "outgoing-switchgear-draft--statcom.dxf": [],
    "outgoing-switchgear-draft--station_service.dxf": [],
    "transformer-two-winding-draft.dxf": ["legend-transformer"],
}

EXPECTED_PREVIEW_TAP_COUNTS = {
    "gis-double-bus-draft--line-overhead.dxf": 5,
    "gis-double-bus-draft--line-cable.dxf": 4,
    "gis-double-bus-draft--transformer_hv.dxf": 4,
    "gis-double-bus-draft--bus_coupler.dxf": 2,
    "gis-double-bus-draft--section_link-breaker.dxf": 2,
    "gis-double-bus-draft--section_link-disconnector.dxf": 2,
    "gis-double-bus-draft--bus_vt.dxf": 1,
    "outgoing-switchgear-draft--transformer_lv.dxf": 2,
    "outgoing-switchgear-draft--outgoing.dxf": 1,
    "outgoing-switchgear-draft--section_link-breaker.dxf": 0,
    "outgoing-switchgear-draft--bus_vt.dxf": 1,
    "outgoing-switchgear-draft--statcom.dxf": 0,
    "outgoing-switchgear-draft--station_service.dxf": 0,
    "transformer-two-winding-draft.dxf": 0,
}


def test_each_saved_preview_has_expected_blocks_connections_and_tap_dots(tmp_path):
    paths = generate_template_previews(tmp_path)
    assert {path.name for path in paths} == set(EXPECTED_PREVIEW_BLOCKS)
    for path in paths:
        doc = ezdxf.readfile(path)
        inserts = list(doc.modelspace().query("INSERT"))
        actual_names = sorted(insert.dxf.name for insert in inserts)
        assert actual_names == sorted(EXPECTED_PREVIEW_BLOCKS[path.name]), path.name
        assert len(doc.modelspace().query("TEXT[layer=='SLD_DEVICE_LABEL']")) == len(
            inserts
        ), path.name
        role_labels = list(doc.modelspace().query("TEXT[layer=='SLD_DEVICE_LABEL']"))
        label_matches: dict[int, int] = {}

        def find_label_match(insert_index: int, seen: set[int]) -> bool:
            insert = inserts[insert_index]
            for label_index, label in enumerate(role_labels):
                if label_index in seen or math.dist(
                    (label.dxf.insert.x, label.dxf.insert.y),
                    (insert.dxf.insert.x, insert.dxf.insert.y),
                ) >= 120:
                    continue
                seen.add(label_index)
                if label_index not in label_matches or find_label_match(
                    label_matches[label_index], seen
                ):
                    label_matches[label_index] = insert_index
                    return True
            return False

        assert all(
            find_label_match(index, set()) for index in range(len(inserts))
        ), path.name
        tap_hatches = list(doc.modelspace().query("HATCH[layer=='SLD_TAPS']"))
        assert len(tap_hatches) == EXPECTED_PREVIEW_TAP_COUNTS[path.name], path.name
        assert not doc.modelspace().query("CIRCLE[layer=='SLD_TAPS']"), path.name
        for hatch in tap_hatches:
            assert hatch.has_solid_fill, path.name
            assert len(hatch.paths) == 1
            assert len(hatch.paths[0].edges) == 1
            assert hatch.paths[0].edges[0].type == 2
        for insert in inserts:
            assert insert.dxf.name in doc.blocks, (path.name, insert.dxf.name)
            assert len(doc.blocks[insert.dxf.name]) > 0, (path.name, insert.dxf.name)
        _assert_saved_preview_connections(doc)
        _assert_no_preview_overlaps(doc)


def _assert_saved_preview_connections(doc):
    space = doc.modelspace()
    wire_ends = []
    for line in space.query("LINE[layer=='SLD_WIRES']"):
        wire_ends.extend(
            [
                (line.dxf.start.x, line.dxf.start.y),
                (line.dxf.end.x, line.dxf.end.y),
            ]
        )
    connection_points = []
    for insert in space.query("INSERT"):
        assert insert.dxf.name in doc.blocks and len(doc.blocks[insert.dxf.name]) > 0
        for point in connection_points_from_block(doc, insert.dxf.name):
            angle = math.radians(insert.dxf.rotation)
            x = point.x_mm * math.cos(angle) - point.y_mm * math.sin(angle)
            y = point.x_mm * math.sin(angle) + point.y_mm * math.cos(angle)
            connection_points.append(
                (insert.dxf.insert.x + x, insert.dxf.insert.y + y)
            )
    tap_points = [
        (edge.center.x, edge.center.y)
        for hatch in space.query("HATCH[layer=='SLD_TAPS']")
        for path in hatch.paths
        for edge in path.edges
        if edge.type == 2
    ]
    bus_points = [
        (point.dxf.location.x, point.dxf.location.y)
        for point in space.query("POINT[layer=='SLD_BUS']")
    ]
    tbd_points = [
        (point.dxf.location.x, point.dxf.location.y)
        for point in space.query("POINT[layer=='SLD_TBD']")
    ]
    external_points = {
        (point.dxf.location.x, point.dxf.location.y)
        for point in space.query("POINT[layer=='SLD_EXTERNAL']")
    }
    external_labels = [
        (text.dxf.insert.x, text.dxf.insert.y)
        for text in space.query("TEXT[layer=='SLD_EXTERNAL_LABEL']")
    ]
    assert all(
        any(math.dist(point, label) < 15 for label in external_labels)
        for point in external_points
    )
    valid_points = (
        connection_points
        + tap_points
        + bus_points
        + tbd_points
        + list(external_points)
    )
    for endpoint in wire_ends:
        assert any(math.dist(endpoint, point) < 1e-7 for point in valid_points), (
            f"wire endpoint {endpoint} is not on a device connection, tap, bus, "
            "or labelled external end"
        )
    for index, point in enumerate(connection_points):
        assert any(
            math.dist(point, endpoint) < 1e-7 for endpoint in wire_ends
        ) or any(
            other_index != index and math.dist(point, other) < 1e-7
            for other_index, other in enumerate(connection_points)
        ), (
            f"unconnected device connection point: {point}"
        )


EXPECTED_PREVIEW_END_LABELS = {
    "gis-double-bus-draft--line-overhead.dxf": "LINE",
    "gis-double-bus-draft--line-cable.dxf": "LINE",
    "gis-double-bus-draft--transformer_hv.dxf": "TRANSFORMER",
    "gis-double-bus-draft--bus_coupler.dxf": "BUS B",
    "gis-double-bus-draft--section_link-breaker.dxf": "SECTION TO",
    "gis-double-bus-draft--section_link-disconnector.dxf": "SECTION TO",
    "outgoing-switchgear-draft--transformer_lv.dxf": "TRANSFORMER",
    "outgoing-switchgear-draft--outgoing.dxf": "CABLE",
    "outgoing-switchgear-draft--section_link-breaker.dxf": "SECTION TO",
}


def test_preview_connection_labels_match_each_template(tmp_path):
    for path in generate_template_previews(tmp_path):
        if path.name == "transformer-two-winding-draft.dxf":
            continue
        doc = ezdxf.readfile(path)
        start_labels = {
            text.dxf.text
            for text in doc.modelspace().query("TEXT[layer=='SLD_TEXT']")
        }
        expected_start = (
            "SECTION FROM"
            if "section_link" in path.name
            else "BUS A"
            if "bus_coupler" in path.name
            else "BUS CONNECTION"
        )
        assert expected_start in start_labels, path.name
        external_labels = {
            text.dxf.text
            for text in doc.modelspace().query("TEXT[layer=='SLD_EXTERNAL_LABEL']")
        }
        if path.name in EXPECTED_PREVIEW_END_LABELS:
            assert external_labels == {EXPECTED_PREVIEW_END_LABELS[path.name]}, path.name
        elif "bus_vt" in path.name:
            assert not external_labels, path.name


def _entity_bounds(entity):
    extents = bbox.extents([entity])
    return (
        extents.extmin.x,
        extents.extmin.y,
        extents.extmax.x,
        extents.extmax.y,
    )


def _bounds_overlap(first, second, clearance=0.0):
    return (
        first[0] < second[2] - clearance
        and second[0] < first[2] - clearance
        and first[1] < second[3] - clearance
        and second[1] < first[3] - clearance
    )


def _line_crosses_bounds(line, bounds, clearance=0.05):
    start, end = line.dxf.start, line.dxf.end
    if math.isclose(start.y, end.y, abs_tol=1e-8):
        return (
            bounds[1] + clearance < start.y < bounds[3] - clearance
            and max(min(start.x, end.x), bounds[0])
            < min(max(start.x, end.x), bounds[2]) - clearance
        )
    if math.isclose(start.x, end.x, abs_tol=1e-8):
        return (
            bounds[0] + clearance < start.x < bounds[2] - clearance
            and max(min(start.y, end.y), bounds[1])
            < min(max(start.y, end.y), bounds[3]) - clearance
        )
    pytest.fail("preview contains a non-orthogonal wire")


def _assert_no_preview_overlaps(doc):
    space = doc.modelspace()
    symbols = list(space.query("INSERT"))
    labels = list(space.query("TEXT"))
    wires = list(space.query("LINE[layer=='SLD_WIRES']"))
    symbol_bounds = [_entity_bounds(symbol) for symbol in symbols]
    label_bounds = [_entity_bounds(label) for label in labels]

    for index, first in enumerate(symbol_bounds):
        for second in symbol_bounds[index + 1 :]:
            assert not _bounds_overlap(first, second), "symbol bounding boxes overlap"
        for label_box in label_bounds:
            assert not _bounds_overlap(first, label_box), "symbol overlaps a label"

    for index, first in enumerate(label_bounds):
        for second in label_bounds[index + 1 :]:
            assert not _bounds_overlap(first, second), "label bounding boxes overlap"

    for wire in wires:
        for symbol_box in symbol_bounds:
            assert not _line_crosses_bounds(wire, symbol_box), (
                "wire crosses a symbol bounding box"
            )
        for label_box in label_bounds:
            assert not _line_crosses_bounds(wire, label_box), "wire crosses a label"

    for index, first in enumerate(wires):
        for second in wires[index + 1 :]:
            assert not _wire_segments_overlap(first, second), "wire segments overlap"


def _wire_segments_overlap(first, second):
    a, b = first.dxf.start, first.dxf.end
    c, d = second.dxf.start, second.dxf.end
    eps = 1e-6
    first_horizontal = math.isclose(a.y, b.y, abs_tol=eps)
    second_horizontal = math.isclose(c.y, d.y, abs_tol=eps)
    if first_horizontal == second_horizontal:
        same_axis = (
            math.isclose(a.y, c.y, abs_tol=eps)
            if first_horizontal
            else math.isclose(a.x, c.x, abs_tol=eps)
        )
        if not same_axis:
            return False
        first_range = sorted((a.x, b.x) if first_horizontal else (a.y, b.y))
        second_range = sorted((c.x, d.x) if second_horizontal else (c.y, d.y))
        return min(first_range[1], second_range[1]) - max(
            first_range[0], second_range[0]
        ) > eps

    horizontal, vertical = (
        (first, second) if first_horizontal else (second, first)
    )
    h0, h1 = horizontal.dxf.start, horizontal.dxf.end
    v0, v1 = vertical.dxf.start, vertical.dxf.end
    point = (v0.x, h0.y)
    in_horizontal = (
        min(h0.x, h1.x) - eps <= point[0] <= max(h0.x, h1.x) + eps
    )
    in_vertical = (
        min(v0.y, v1.y) - eps <= point[1] <= max(v0.y, v1.y) + eps
    )
    if not (in_horizontal and in_vertical):
        return False
    first_endpoints = {(a.x, a.y), (b.x, b.y)}
    second_endpoints = {(c.x, c.y), (d.x, d.y)}
    return not (
        any(math.dist(point, endpoint) <= eps for endpoint in first_endpoints)
        and any(math.dist(point, endpoint) <= eps for endpoint in second_endpoints)
    )


def _assert_block_connection_points_touch_wires_or_adjacent_symbols(doc):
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
        for point in connection_points_from_block(doc, insert.dxf.name):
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
