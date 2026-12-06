import copy
import json
from pathlib import Path

import pytest

from cad.bay_templates import resolve_station_templates
from cad.layout import LayoutError, build_layout, generate_layout, validate_layout_data
from cad.station_model import load_station_model, validate_station_model


ROOT = Path(__file__).resolve().parents[1]
MULTILEVEL_MODEL = ROOT / "examples" / "station-multilevel.json"


def _write_station(tmp_path: Path, model: dict) -> Path:
    model["project_profile"] = "profile.json"
    model_path = tmp_path / "station.json"
    model_path.write_text(json.dumps(model, indent=2), encoding="utf-8")
    (tmp_path / "profile.json").write_text(
        json.dumps({"schema_version": 1, "values": {}}, indent=2),
        encoding="utf-8",
    )
    return model_path


def _single_outgoing_model(bay_count: int = 1) -> dict:
    return {
        "schema_version": 2,
        "name": "Synthetic outgoing station",
        "template_set": "outgoing-switchgear-draft",
        "project_profile": "profile.json",
        "voltage_levels": [
            {
                "id": "vl-x",
                "name": "Synthetic level",
                "kv": 17,
                "arrangement": "single_busbar",
                "template_set": "outgoing-switchgear-draft",
                "busbars": [
                    {
                        "id": "bb-x",
                        "name": "Synthetic bus",
                        "sections": [{"id": "s1", "name": "S1"}],
                    }
                ],
                "section_links": [],
                "bays": [
                    {
                        "id": f"feeder-{index + 1}",
                        "type": "outgoing",
                        "template_id": "outgoing",
                        "bus_connections": [
                            {"busbar_id": "bb-x", "section_id": "s1"}
                        ],
                    }
                    for index in range(bay_count)
                ],
            }
        ],
        "transformers": [],
    }


def _build(model: dict, model_path: Path):
    validate_station_model(model)
    resolve_station_templates(model, model_path)
    layout, doc, report = build_layout(model, model_path)
    assert report["status"] == "passed", report["errors"]
    assert all(report["checks"][name]["passed"] for name in report["checks"])
    return layout, doc, report


def _crossing(wires: list[dict]) -> list[float]:
    for index, first in enumerate(wires):
        ax, ay = first["start"]
        bx, by = first["end"]
        for second in wires[index + 1 :]:
            cx, cy = second["start"]
            dx, dy = second["end"]
            if ay == by and cx == dx:
                point = [cx, ay]
                if min(ax, bx) < cx < max(ax, bx) and min(cy, dy) < ay < max(cy, dy):
                    return point
            elif ax == bx and cy == dy:
                point = [ax, cy]
                if min(cx, dx) < ax < max(cx, dx) and min(ay, by) < cy < max(ay, by):
                    return point
    raise AssertionError("Synthetic layout must contain a wire crossing")


def _assert_devices_exist(layout: dict, doc, expected_bays: int) -> None:
    placements = layout["device_placements"]
    assert len(placements) == expected_bays + layout["model_counts"]["section_links"]
    assert all(item["devices"] for item in placements)
    inserts = list(doc.modelspace().query("INSERT"))
    assert len(inserts) == len(placements) + len(layout["transformers"])
    for item in placements:
        block = doc.blocks[item["block_name"]]
        assert len(block) > 0
        assert len(list(block.query("INSERT"))) == item["expected_device_count"]
        assert item["expected_device_count"] == len(item["devices"])
        expected_taps = sum(
            junction["owner"] == item["id"] and junction["kind"] == "tap"
            for junction in layout["junctions"]
        )
        assert len(list(block.query("HATCH[layer=='SLD_TAPS']"))) == expected_taps
    for transformer in layout["transformers"]:
        assert len(doc.blocks[transformer["block_name"]]) > 0
    expected_bus_dots = sum(
        junction["kind"] == "bus_connection" for junction in layout["junctions"]
    )
    assert len(list(doc.modelspace().query("HATCH[layer=='SLD_JUNCTIONS']"))) == expected_bus_dots
    device_points = {tuple(point) for point in layout["device_connection_points"]}
    assert all(
        tuple(connection["device_point"]) in device_points
        and connection["connected"]
        for connection in layout["connections"]
    )


def test_single_busbar_layout_has_real_devices_and_no_transformers(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    layout, doc, report = _build(model, model_path)

    assert layout["model_counts"]["busbars"] == 1
    assert layout["model_counts"]["transformers"] == 0
    assert report["summary"]["device_inserts"] > 0
    _assert_devices_exist(layout, doc, expected_bays=1)


def test_double_busbar_multisection_multiple_couplers_and_two_transformers():
    model = load_station_model(MULTILEVEL_MODEL)
    layout, doc, report = _build(model, MULTILEVEL_MODEL)

    assert layout["model_counts"]["busbars"] == 3
    assert layout["model_counts"]["section_links"] == 5
    assert layout["model_counts"]["transformers"] == 2
    assert report["summary"]["device_inserts"] == sum(
        len(item["devices"]) for item in layout["device_placements"]
    ) + 2
    _assert_devices_exist(layout, doc, expected_bays=9)


def test_misaligned_busbar_sections_keep_declared_connections(tmp_path):
    model = load_station_model(MULTILEVEL_MODEL)
    line = model["voltage_levels"][0]["bays"][0]
    line["bus_connections"].append(
        {"busbar_id": "bb-b", "section_id": "b2"}
    )
    model_path = _write_station(tmp_path, model)

    layout, doc, _ = _build(model, model_path)
    line_placement = next(
        item for item in layout["device_placements"] if item["id"] == line["id"]
    )
    assert len(line_placement["devices"]) > 0
    assert len(
        [
            connection
            for connection in layout["connections"]
            if connection["entity_id"] == line["id"]
        ]
    ) == 2
    _assert_devices_exist(layout, doc, expected_bays=9)


def test_three_voltage_levels_keep_kv_order_and_draw_each_device_once(tmp_path):
    model = load_station_model(MULTILEVEL_MODEL)
    third_level = copy.deepcopy(model["voltage_levels"][1])
    third_level["id"] = "vl-33"
    third_level["name"] = "Synthetic 33 kV"
    third_level["kv"] = 33
    third_level["busbars"][0]["id"] = "bb-33"
    third_level["busbars"][0]["sections"] = [{"id": "s1", "name": "S1"}]
    third_level["section_links"] = []
    third_level["bays"] = [
        {
            "id": "out-33-1",
            "type": "outgoing",
            "template_id": "outgoing",
            "bus_connections": [{"busbar_id": "bb-33", "section_id": "s1"}],
        }
    ]
    model["voltage_levels"].append(third_level)
    model_path = _write_station(tmp_path, model)

    layout, doc, report = _build(model, model_path)
    assert layout["voltage_level_order"] == ["vl-220", "vl-66", "vl-33"]
    assert report["summary"]["voltage_levels"] == 3
    assert report["summary"]["transformers"] == 2
    _assert_devices_exist(layout, doc, expected_bays=10)


def test_layout_supports_at_least_forty_bays(tmp_path):
    model = _single_outgoing_model(bay_count=40)
    model_path = _write_station(tmp_path, model)

    layout, doc, report = _build(model, model_path)
    assert report["summary"]["bays"] == 40
    assert report["summary"]["device_inserts"] >= 40
    _assert_devices_exist(layout, doc, expected_bays=40)


def test_future_bay_devices_and_wires_are_dashed_and_keep_their_slot(tmp_path):
    model = _single_outgoing_model()
    model["voltage_levels"][0]["bays"][0]["status"] = "future"
    model_path = _write_station(tmp_path, model)

    layout, doc, _ = _build(model, model_path)
    placement = layout["device_placements"][0]
    block = doc.blocks[placement["block_name"]]
    assert placement["status"] == "future"
    assert any(
        entity.dxf.get("linetype") == "SLD_DASHED"
        for entity in block
        if entity.dxftype() == "LINE"
    )
    assert all(
        wire["linetype"] == "SLD_DASHED"
        for wire in layout["wires"]
        if wire.get("owner") == placement["id"]
    )


def test_saved_layout_preview_contains_model_devices_and_is_deterministic(tmp_path):
    model = _single_outgoing_model(bay_count=3)
    model_path = _write_station(tmp_path, model)
    first = generate_layout(model_path, tmp_path / "first")
    second = generate_layout(model_path, tmp_path / "second")

    first_json = json.loads(first[0].read_text(encoding="utf-8"))
    first_report = json.loads(first[2].read_text(encoding="utf-8"))
    assert len(first_json["device_placements"]) == 3
    assert all(item["expected_device_count"] > 0 for item in first_json["device_placements"])
    assert first_report["status"] == "passed"
    assert first[1].read_text(encoding="utf-8").count("<path") > 0
    assert [path.read_bytes() for path in first] == [
        path.read_bytes() for path in second
    ]


def test_validation_detects_missing_connection_wires_and_missing_devices(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    layout, _, _ = _build(model, model_path)

    missing_wire = copy.deepcopy(layout)
    bus_point = tuple(missing_wire["connections"][0]["bus_point"])
    device_point = tuple(missing_wire["connections"][0]["device_point"])
    missing_wire["wires"] = [
        wire
        for wire in missing_wire["wires"]
        if not (
            wire.get("owner") == "feeder-1"
            and tuple(wire["start"]) == bus_point
            and tuple(wire["end"]) == device_point
        )
    ]
    missing_checks = validate_layout_data(missing_wire)
    assert not missing_checks["connectivity_rebuilt_from_final_coordinates"]["passed"]
    assert not missing_checks["every_device_is_connected"]["passed"]

    missing_device = copy.deepcopy(layout)
    missing_device["device_placements"][0]["devices"].clear()
    device_checks = validate_layout_data(missing_device)
    assert not device_checks["device_counts_match_templates"]["passed"]


def test_validation_rejects_an_extra_junction_at_an_unconnected_wire_crossing():
    model = load_station_model(MULTILEVEL_MODEL)
    layout, _, _ = _build(model, MULTILEVEL_MODEL)
    invalid = copy.deepcopy(layout)
    crossing = _crossing(invalid["wires"])
    assert crossing not in [
        junction["position"] for junction in invalid["junctions"]
    ]
    invalid["junctions"].append(
        {"kind": "junction", "position": crossing}
    )

    checks = validate_layout_data(invalid)
    assert not checks["no_unexpected_junction_dots"]["passed"]


def test_validation_rejects_collinear_overlap_between_different_nets():
    model = load_station_model(MULTILEVEL_MODEL)
    layout, _, _ = _build(model, MULTILEVEL_MODEL)
    invalid = copy.deepcopy(layout)
    wire = copy.deepcopy(invalid["wires"][0])
    wire["net_id"] = "unexpected-net"
    invalid["wires"].append(wire)

    checks = validate_layout_data(invalid)
    assert not checks["no_collinear_wire_overlaps"]["passed"]


def test_validation_rejects_duplicate_collinear_wires_on_the_same_net():
    model = load_station_model(MULTILEVEL_MODEL)
    layout, _, _ = _build(model, MULTILEVEL_MODEL)
    invalid = copy.deepcopy(layout)
    invalid["wires"].append(copy.deepcopy(invalid["wires"][0]))

    checks = validate_layout_data(invalid)
    assert not checks["no_collinear_wire_overlaps"]["passed"]


def test_validation_rejects_a_routed_wire_through_a_device(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    layout, _, _ = _build(model, model_path)
    invalid = copy.deepcopy(layout)
    device = invalid["device_bounds"][0]
    x1, y1, x2, y2 = device["bounds"]
    invalid["wires"].append(
        {
            "net_id": f"route:{device['owner']}",
            "start": [x1 - 10.0, (y1 + y2) / 2.0],
            "end": [x2 + 10.0, (y1 + y2) / 2.0],
            "layer": "SLD_WIRES",
            "linetype": "BYLAYER",
            "owner": device["owner"],
        }
    )

    checks = validate_layout_data(invalid)
    assert not checks["no_wire_device_overlaps"]["passed"]


def test_validation_rejects_device_and_text_overlaps(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    layout, _, _ = _build(model, model_path)

    overlapping_devices = copy.deepcopy(layout)
    overlapping_devices["device_bounds"].append(
        {**copy.deepcopy(layout["device_bounds"][0]), "owner": "duplicate"}
    )
    checks = validate_layout_data(overlapping_devices)
    assert not checks["no_device_device_overlaps"]["passed"]

    overlapping_text = copy.deepcopy(layout)
    overlapping_text["text_bounds"].append(
        {
            "owner": "added-label",
            "text": "overlap",
            "bounds": layout["device_bounds"][0]["bounds"],
        }
    )
    checks = validate_layout_data(overlapping_text)
    assert not checks["no_device_text_overlaps"]["passed"]

    wire = layout["wires"][0]
    middle_x = (wire["start"][0] + wire["end"][0]) / 2.0
    middle_y = (wire["start"][1] + wire["end"][1]) / 2.0
    overlapping_wire_text = copy.deepcopy(layout)
    overlapping_wire_text["text_bounds"].append(
        {
            "owner": "added-label",
            "text": "overlap",
            "bounds": [
                middle_x - 1.0,
                middle_y - 1.0,
                middle_x + 1.0,
                middle_y + 1.0,
            ],
        }
    )
    checks = validate_layout_data(overlapping_wire_text)
    assert not checks["no_wire_text_overlaps"]["passed"]


def test_layout_rejects_two_section_links_assigned_to_the_same_gap():
    model = load_station_model(MULTILEVEL_MODEL)
    duplicate = copy.deepcopy(model["voltage_levels"][0]["section_links"][0])
    duplicate["id"] = "duplicate-link"
    model["voltage_levels"][0]["section_links"].append(duplicate)

    with pytest.raises(LayoutError, match="duplicates section gap"):
        build_layout(model, MULTILEVEL_MODEL)
