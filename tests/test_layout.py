import copy
import json
import math
import random
import re
from pathlib import Path

import pytest

from cad.bay_templates import resolve_station_templates
from cad.layout import (
    LayoutError,
    build_layout,
    generate_layout,
    validate_layout_data,
)
from cad.station_model import load_station_model, validate_station_model


ROOT = Path(__file__).resolve().parents[1]
MULTILEVEL_MODEL = ROOT / "examples" / "station-multilevel.json"


def _write_station(tmp_path: Path, model: dict) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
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


def _transformer_station(
    *,
    transformer_count: int = 2,
    reversed_lv_order: bool = False,
    same_section: bool = False,
    section_count: int = 2,
    rng: random.Random | None = None,
) -> dict:
    sections = [
        {"id": f"S{index + 1}", "name": f"S{index + 1}"}
        for index in range(section_count)
    ]

    def endpoint(busbar_id: str, section_index: int) -> dict:
        return {
            "busbar_id": busbar_id,
            "section_id": sections[section_index]["id"],
        }

    def transformer_section(index: int, *, outgoing: bool) -> int:
        if same_section:
            return 0
        if rng is not None:
            return rng.randrange(section_count)
        section_index = index % section_count
        if outgoing and reversed_lv_order:
            return section_count - section_index - 1
        return section_index

    hv_bays = []
    lv_bays = []
    transformers = []
    for index in range(transformer_count):
        hv_id = f"synthetic-hv-bay-{index + 1}"
        lv_id = f"synthetic-lv-bay-{index + 1}"
        hv_bays.append(
            {
                "id": hv_id,
                "type": "transformer_hv",
                "template_id": "transformer_hv",
                "bus_connections": [
                    endpoint("hv-bus-a", transformer_section(index, outgoing=False))
                ],
            }
        )
        lv_bays.append(
            {
                "id": lv_id,
                "type": "transformer_lv",
                "template_id": "transformer_lv",
                "bus_connections": [
                    endpoint("lv-bus", transformer_section(index, outgoing=True))
                ],
            }
        )
        transformers.append(
            {
                "id": f"synthetic-transformer-{index + 1}",
                "hv": {"voltage_level_id": "vl-hv", "bay_id": hv_id},
                "lv": {"voltage_level_id": "vl-lv", "bay_id": lv_id},
            }
        )

    hv_bars = [
        {
            "id": "hv-bus-a",
            "name": "HV Bus A",
            "sections": copy.deepcopy(sections),
        },
        {
            "id": "hv-bus-b",
            "name": "HV Bus B",
            "sections": copy.deepcopy(sections),
        },
    ]
    lv_bars = [
        {"id": "lv-bus", "name": "LV Bus", "sections": copy.deepcopy(sections)}
    ]
    hv_links = []
    lv_links = []
    for section_index in range(section_count - 1):
        for busbar_id, links in (
            ("hv-bus-a", hv_links),
            ("hv-bus-b", hv_links),
            ("lv-bus", lv_links),
        ):
            link_id = f"synthetic-link-{busbar_id}-{section_index + 1}"
            links.append(
                {
                    "id": link_id,
                    "type": "breaker",
                    "template_id": "section_link.breaker",
                    "from": endpoint(busbar_id, section_index),
                    "to": endpoint(busbar_id, section_index + 1),
                }
            )

    if rng is not None:
        for section_index, section in enumerate(sections):
            for line_index in range(rng.randint(2, 3)):
                medium = rng.choice(("overhead", "cable"))
                hv_bays.append(
                    {
                        "id": (
                            f"synthetic-line-{section['id']}-"
                            f"{line_index + 1}"
                        ),
                        "type": "line",
                        "medium": medium,
                        "template_id": f"line.{medium}",
                        "bus_connections": [
                            endpoint(busbar_id, section_index)
                            for busbar_id in ("hv-bus-a", "hv-bus-b")
                        ],
                    }
                )
            for busbar_id in ("hv-bus-a", "hv-bus-b"):
                hv_bays.append(
                    {
                        "id": f"synthetic-vt-{busbar_id}-{section['id']}",
                        "type": "bus_vt",
                        "template_id": "bus_vt",
                        "bus_connections": [endpoint(busbar_id, section_index)],
                    }
                )
        for index in range(rng.randint(1, 3)):
            section_index = rng.randrange(section_count)
            hv_bays.append(
                {
                    "id": f"synthetic-coupler-{index + 1}",
                    "type": "bus_coupler",
                    "template_id": "bus_coupler",
                    "bus_connections": [
                        endpoint("hv-bus-a", section_index),
                        endpoint("hv-bus-b", section_index),
                    ],
                }
            )

    return {
        "schema_version": 2,
        "name": "Synthetic transformer routing station",
        "template_set": "gis-double-bus-draft",
        "project_profile": "profile.json",
        "voltage_levels": [
            {
                "id": "vl-hv",
                "name": "Synthetic high voltage",
                "kv": 110,
                "arrangement": "double_busbar",
                "busbars": hv_bars,
                "section_links": hv_links,
                "bays": hv_bays,
            },
            {
                "id": "vl-lv",
                "name": "Synthetic outgoing side",
                "kv": 13.8,
                "arrangement": "single_busbar",
                "template_set": "outgoing-switchgear-draft",
                "busbars": lv_bars,
                "section_links": lv_links,
                "bays": lv_bays,
            },
        ],
        "transformers": transformers,
    }


def _dense_double_bus_station(coupler_count: int = 2) -> dict:
    section_ids = ("S1", "S2")

    def endpoint(busbar_id: str, section_id: str) -> dict:
        return {"busbar_id": busbar_id, "section_id": section_id}

    hv_bays = []
    for section_id in section_ids:
        for line_index in range(2):
            hv_bays.append(
                {
                    "id": f"synthetic-overhead-{section_id}-{line_index + 1}",
                    "type": "line",
                    "medium": "overhead",
                    "template_id": "line.overhead",
                    "bus_connections": [
                        endpoint(busbar_id, section_id)
                        for busbar_id in ("hv-bus-a", "hv-bus-b")
                    ],
                }
            )
    for section_id in section_ids:
        hv_bays.append(
            {
                "id": f"synthetic-transformer-hv-{section_id}",
                "type": "transformer_hv",
                "template_id": "transformer_hv",
                "bus_connections": [
                    endpoint(busbar_id, section_id)
                    for busbar_id in ("hv-bus-a", "hv-bus-b")
                ],
            }
        )
    coupler_sections = ("S1", "S2", "S1")
    for index, section_id in enumerate(coupler_sections[:coupler_count]):
        hv_bays.append(
            {
                "id": f"synthetic-coupler-{index + 1}",
                "type": "bus_coupler",
                "template_id": "bus_coupler",
                "bus_connections": [
                    endpoint("hv-bus-a", section_id),
                    endpoint("hv-bus-b", section_id),
                ],
            }
        )
    for busbar_id in ("hv-bus-a", "hv-bus-b"):
        for section_id in section_ids:
            hv_bays.append(
                {
                    "id": f"synthetic-vt-{busbar_id}-{section_id}",
                    "type": "bus_vt",
                    "template_id": "bus_vt",
                    "bus_connections": [endpoint(busbar_id, section_id)],
                }
            )
    for line_index in range(2):
        hv_bays.append(
            {
                "id": f"synthetic-cable-S1-{line_index + 1}",
                "type": "line",
                "medium": "cable",
                "template_id": "line.cable",
                "bus_connections": [
                    endpoint(busbar_id, "S1")
                    for busbar_id in ("hv-bus-a", "hv-bus-b")
                ],
            }
        )

    hv_section_links = [
        {
            "id": f"synthetic-hv-link-{busbar_id}",
            "type": "breaker",
            "template_id": "section_link.breaker",
            "from": endpoint(busbar_id, "S1"),
            "to": endpoint(busbar_id, "S2"),
        }
        for busbar_id in ("hv-bus-a", "hv-bus-b")
    ]
    hv_level = {
        "id": "synthetic-hv",
        "kv": 110,
        "arrangement": "double_busbar",
        "busbars": [
            {
                "id": busbar_id,
                "sections": [{"id": section_id} for section_id in section_ids],
            }
            for busbar_id in ("hv-bus-a", "hv-bus-b")
        ],
        "section_links": hv_section_links,
        "bays": hv_bays,
    }

    lv_bays = [
        {
            "id": f"synthetic-transformer-lv-S{index + 1}",
            "type": "transformer_lv",
            "template_id": "transformer_lv",
            "bus_connections": [endpoint("outgoing-bus", f"S{index + 1}")],
        }
        for index in range(2)
    ]
    lv_bays.extend(
        {
            "id": f"synthetic-outgoing-S{section_id}-{index + 1}",
            "type": "outgoing",
            "template_id": "outgoing",
            "bus_connections": [endpoint("outgoing-bus", section_id)],
        }
        for section_id in section_ids
        for index in range(2)
    )
    lv_bays.extend(
        {
            "id": f"synthetic-{bay_type}-S{section_id}",
            "type": bay_type,
            "template_id": bay_type,
            "bus_connections": [endpoint("outgoing-bus", section_id)],
        }
        for bay_type in ("statcom", "station_service")
        for section_id in section_ids
    )
    lv_level = {
        "id": "synthetic-outgoing",
        "kv": 13.8,
        "arrangement": "single_busbar",
        "template_set": "outgoing-switchgear-draft",
        "busbars": [
            {
                "id": "outgoing-bus",
                "sections": [{"id": section_id} for section_id in section_ids],
            }
        ],
        "section_links": [
            {
                "id": "synthetic-outgoing-link",
                "type": "breaker",
                "template_id": "section_link.breaker",
                "from": endpoint("outgoing-bus", "S1"),
                "to": endpoint("outgoing-bus", "S2"),
            }
        ],
        "bays": lv_bays,
    }
    transformers = [
        {
            "id": f"synthetic-transformer-{index + 1}",
            "hv": {
                "voltage_level_id": hv_level["id"],
                "bay_id": f"synthetic-transformer-hv-{section_id}",
            },
            "lv": {
                "voltage_level_id": lv_level["id"],
                "bay_id": f"synthetic-transformer-lv-{section_id}",
            },
        }
        for index, section_id in enumerate(section_ids)
    ]
    return {
        "schema_version": 2,
        "name": "Synthetic dense double-bus station",
        "template_set": "gis-double-bus-draft",
        "voltage_levels": [hv_level, lv_level],
        "transformers": transformers,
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


def _interior_wire_crossings(wires: list[dict]) -> int:
    points = set()
    for index, first in enumerate(wires):
        ax, ay = first["start"]
        bx, by = first["end"]
        for second in wires[index + 1 :]:
            cx, cy = second["start"]
            dx, dy = second["end"]
            if ay == by and cx == dx:
                if min(ax, bx) < cx < max(ax, bx) and min(cy, dy) < ay < max(cy, dy):
                    points.add((round(cx, 6), round(ay, 6)))
            elif ax == bx and cy == dy:
                if min(cx, dx) < ax < max(cx, dx) and min(ay, by) < cy < max(ay, by):
                    points.add((round(ax, 6), round(cy, 6)))
    return len(points)


def _union_area(boxes: list[list[float]]) -> float:
    x_values = sorted({x for box in boxes for x in (box[0], box[2])})
    area = 0.0
    for left, right in zip(x_values, x_values[1:]):
        intervals = sorted(
            (box[1], box[3])
            for box in boxes
            if box[0] < right and box[2] > left
        )
        current = []
        for low, high in intervals:
            if current and low <= current[-1][1]:
                current[-1][1] = max(current[-1][1], high)
            else:
                current.append([low, high])
        area += (right - left) * sum(high - low for low, high in current)
    return area


def _assert_devices_exist(layout: dict, doc, expected_bays: int) -> None:
    placements = layout["device_placements"]
    assert len(placements) == expected_bays + layout["model_counts"]["section_links"]
    assert any(item["devices"] for item in placements)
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
    device_points = {
        tuple(point)
        for point in (
            layout["device_connection_points"]
            + layout["external_endpoints"]
            + [connection["bus_point"] for connection in layout["connections"]]
        )
    }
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


def test_reported_two_level_two_transformer_topology_is_clear(tmp_path):
    model = _transformer_station()
    model_path = _write_station(tmp_path, model)
    layout, doc, report = _build(model, model_path)

    assert layout["model_counts"]["section_links"] == 3
    assert layout["model_counts"]["transformers"] == 2
    assert report["status"] == "passed"
    _assert_devices_exist(layout, doc, expected_bays=4)


def test_quality_metrics_are_present_and_enforce_the_required_limits(tmp_path):
    model = _transformer_station()
    model_path = _write_station(tmp_path, model)
    layout, _, report = _build(model, model_path)
    metrics = report["quality_metrics"]

    expected_wire_length = sum(
        math.hypot(
            wire["end"][0] - wire["start"][0],
            wire["end"][1] - wire["start"][1],
        )
        for wire in layout["wires"]
    )
    expected_offsets = [
        abs(
            transformer["position"][0] - connection["bus_point"][0]
        )
        for transformer in layout["transformers"]
        for connection in layout["connections"]
        if connection["entity_kind"] == "transformer"
        and connection["entity_id"] == transformer["id"]
    ]

    assert metrics["total_wire_length_mm"] == pytest.approx(expected_wire_length)
    assert set(metrics["transformer_connection_bends"]) == {
        f"{transformer['id']}:{side}"
        for transformer in layout["transformers"]
        for side in ("hv", "lv")
    }
    assert set(metrics["transformer_connection_bends"].values()) == {0}
    assert metrics["max_transformer_bay_horizontal_offset_mm"] == pytest.approx(
        max(expected_offsets)
    )
    assert metrics["max_transformer_bay_horizontal_offset_mm"] < 1000.0
    boxes = [
        item["bounds"] for item in layout["device_bounds"] + layout["text_bounds"]
    ]
    points = [
        coordinate
        for wire in layout["wires"]
        for endpoint in (wire["start"], wire["end"])
        for coordinate in endpoint
    ] + [coordinate for box in boxes for coordinate in box]
    drawing_area = (max(points[0::2]) - min(points[0::2])) * (
        max(points[1::2]) - min(points[1::2])
    )
    assert metrics["symbol_text_empty_space_ratio"] == pytest.approx(
        1.0 - _union_area(boxes) / drawing_area
    )
    assert metrics["wire_crossings"] == _interior_wire_crossings(layout["wires"])
    assert report["checks"]["quality_metrics"]["passed"]
    assert metrics["empty_space_ratio"] <= 0.85
    assert max(metrics["transformer_connection_bends"].values(), default=0) <= 2
    for bay_id, length in metrics["per_bay_wire_length_mm"].items():
        placement = next(
            item for item in layout["device_placements"] if item["id"] == bay_id
        )
        breaker_height = layout["positions"]["breaker_height_by_level_mm"][
            placement["voltage_level_id"]
        ]
        assert length <= 100 * breaker_height


def test_bay_slot_spacing_comes_from_template_bounds_not_a_fixed_pitch(
    tmp_path
):
    model = _single_outgoing_model(bay_count=3)
    model_path = _write_station(tmp_path / "short-labels", model)
    short_layout, _, _ = _build(model, model_path)

    long_model = copy.deepcopy(model)
    for bay in long_model["voltage_levels"][0]["bays"]:
        bay["name"] = f"{bay['id']} with an intentionally long label"
    long_path = _write_station(tmp_path / "long-labels", long_model)
    long_layout, _, _ = _build(long_model, long_path)

    key = "vl-x:section-index-1"
    assert (
        long_layout["positions"]["bay_slot_spacing_mm"][key]
        > short_layout["positions"]["bay_slot_spacing_mm"][key]
    )


def test_svg_page_uses_drawing_bounds_not_a4(tmp_path):
    model_path = _write_station(tmp_path, _single_outgoing_model(bay_count=3))
    _, svg_path, _ = generate_layout(model_path, tmp_path / "layout")
    svg = svg_path.read_text(encoding="utf-8")
    width = float(re.search(r'width="([\d.]+)mm"', svg).group(1))
    height = float(re.search(r'height="([\d.]+)mm"', svg).group(1))

    assert width > 297.0
    assert height > 210.0


def test_usable_area_parameter_controls_paper_fit_metrics(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    _, _, report = build_layout(model, model_path, usable_area_mm=(300.0, 200.0))
    metrics = report["quality_metrics"]

    assert metrics["usable_area_mm"] == [300.0, 200.0]
    assert metrics["fit_scale_factor"] == pytest.approx(
        min(
            300.0 / metrics["drawing_width_mm"],
            200.0 / metrics["drawing_height_mm"],
        )
    )
    assert metrics["nearest_standard_scale_factor"] <= metrics["fit_scale_factor"]
    assert metrics["paper_text_warning"] == (
        metrics["smallest_text_paper_height_mm"] < 2.0
    )


@pytest.mark.parametrize("coupler_count", [1, 2, 3])
def test_dense_double_bus_station_with_bus_vts_and_couplers(tmp_path, coupler_count):
    model = _dense_double_bus_station(coupler_count)
    model_path = _write_station(tmp_path / f"couplers-{coupler_count}", model)

    layout, doc, report = _build(model, model_path)

    assert report["status"] == "passed"
    assert layout["model_counts"]["bays"] == 22 + coupler_count
    assert layout["model_counts"]["section_links"] == 3
    assert sum(
        bay["type"] == "bus_coupler"
        for level in model["voltage_levels"]
        for bay in level["bays"]
    ) == coupler_count
    _assert_devices_exist(layout, doc, expected_bays=22 + coupler_count)
    metrics = report["quality_metrics"]
    assert metrics["empty_space_ratio"] <= 0.85
    assert max(metrics["transformer_connection_bends"].values()) <= 2
    assert metrics["max_transformer_bay_horizontal_offset_mm"] == pytest.approx(0.0)
    assert metrics["drawing_bounds_mm"][2] > metrics["drawing_bounds_mm"][0]
    assert metrics["drawing_bounds_mm"][3] > metrics["drawing_bounds_mm"][1]
    assert metrics["nearest_standard_scale_factor"] <= metrics["fit_scale_factor"]
    assert metrics["smallest_text_paper_height_mm"] == pytest.approx(
        metrics["smallest_text_height_mm"]
        * metrics["nearest_standard_scale_factor"]
    )
    for placement in layout["device_placements"]:
        if placement["kind"] != "bay":
            continue
        breaker_height = layout["positions"]["breaker_height_by_level_mm"][
            placement["voltage_level_id"]
        ]
        assert (
            metrics["per_bay_wire_length_mm"][placement["id"]]
            <= 100 * breaker_height
        )
    for record in (
        list(layout["positions"]["bay_slot_spacing"].values())
        + list(layout["positions"]["busbar_spacing"].values())
        + list(layout["positions"]["bay_height_spacing"].values())
        + list(layout["positions"]["level_gap_spacing"].values())
    ):
        lower = record["target_ratio"] * 0.7
        upper = record["target_ratio"] * 1.3
        assert record["ratio"] >= lower
        if record["ratio"] > upper:
            assert record["fit_required_mm"] >= record["actual_mm"] - 1e-6


@pytest.mark.parametrize(
    ("name", "options", "expected_transformers"),
    [
        ("three-transformers", {"transformer_count": 3}, 3),
        ("four-transformers", {"transformer_count": 4}, 4),
        ("reversed-level-order", {"reversed_lv_order": True}, 2),
        ("shared-section", {"same_section": True}, 2),
    ],
)
def test_transformer_routing_variants(
    tmp_path, name, options, expected_transformers
):
    model = _transformer_station(**options)
    model_path = _write_station(tmp_path / name, model)
    layout, doc, report = _build(model, model_path)

    assert report["summary"]["transformers"] == expected_transformers
    _assert_devices_exist(layout, doc, expected_bays=expected_transformers * 2)


def test_fixed_seed_random_transformer_stations_all_pass(tmp_path):
    max_transformer_offset = 0.0
    max_empty_space_ratio = 0.0
    for seed in range(200):
        rng = random.Random(seed)
        model = _transformer_station(
            transformer_count=rng.randint(1, 4),
            section_count=rng.randint(3, 4),
            same_section=rng.random() < 0.2,
            rng=rng,
        )
        model_path = _write_station(tmp_path / f"seed-{seed}", model)
        validate_station_model(model)
        layout, _, report = build_layout(model, model_path)
        assert report["status"] == "passed", (
            f"seed {seed}: {report['errors']}"
        )
        assert all(layout["checks"].values()), f"seed {seed}: {layout['checks']}"
        max_transformer_offset = max(
            max_transformer_offset,
            report["quality_metrics"][
                "max_transformer_bay_horizontal_offset_mm"
            ],
        )
        max_empty_space_ratio = max(
            max_empty_space_ratio,
            report["quality_metrics"]["empty_space_ratio"],
        )
    assert max_transformer_offset < 10000.0, (
        f"transformer-to-bay horizontal offset reached {max_transformer_offset} mm"
    )
    assert max_empty_space_ratio <= 0.85


def test_seed_one_bay_groups_fit_their_sections_after_paired_transformer_alignment(
    tmp_path,
):
    rng = random.Random(1)
    model = _transformer_station(
        transformer_count=rng.randint(1, 4),
        section_count=rng.randint(3, 4),
        same_section=rng.random() < 0.2,
        rng=rng,
    )
    model_path = _write_station(tmp_path, model)
    layout, _, report = _build(model, model_path)

    assert report["status"] == "passed"
    assert all(layout["checks"].values())


def test_seed_five_transformer_routes_get_distinct_clear_tracks(tmp_path):
    rng = random.Random(5)
    model = _transformer_station(
        transformer_count=rng.randint(1, 4),
        section_count=rng.randint(3, 4),
        same_section=rng.random() < 0.2,
        rng=rng,
    )
    model_path = _write_station(tmp_path, model)
    layout, _, report = _build(model, model_path)

    assert report["status"] == "passed"
    assert all(layout["checks"].values())
    assert max(
        report["quality_metrics"]["transformer_connection_bends"].values()
    ) <= 2


def test_seed_eleven_transformer_labels_avoid_later_transformer_symbols(tmp_path):
    rng = random.Random(11)
    model = _transformer_station(
        transformer_count=rng.randint(1, 4),
        section_count=rng.randint(3, 4),
        same_section=rng.random() < 0.2,
        rng=rng,
    )
    model_path = _write_station(tmp_path, model)
    layout, _, report = _build(model, model_path)

    assert report["status"] == "passed"
    assert all(layout["checks"].values())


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


@pytest.mark.parametrize("debug_draw", [False, True])
def test_failed_checks_still_write_layout_svg_and_report(
    tmp_path, monkeypatch, debug_draw
):
    import cad.layout as layout_module

    model_path = _write_station(tmp_path, _single_outgoing_model())
    monkeypatch.setattr(
        layout_module,
        "validate_layout_data",
        lambda _layout: {
            "forced_failure": {
                "passed": False,
                "errors": ["synthetic validation failure"],
            },
            "quality_metrics": {
                "passed": True,
                "errors": [],
                "metrics": {},
            },
        },
    )
    output = tmp_path / "failed-output"

    args = [str(model_path), "--out", str(output)]
    if debug_draw:
        args.append("--debug-draw")
    assert layout_module.main(args) == 1

    assert (output / "layout.json").is_file()
    assert (output / "layout-preview.svg").is_file()
    report = json.loads((output / "layout-report.json").read_text(encoding="utf-8"))
    assert report["status"] == "failed"
    assert report.get("debug_draw", False) is debug_draw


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


def test_validation_rejects_bay_height_outside_target_band(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    layout, _, _ = _build(model, model_path)
    invalid = copy.deepcopy(layout)
    spacing = invalid["positions"]["bay_height_spacing"]["vl-x"]
    spacing["ratio"] = spacing["target_ratio"] * 0.69

    checks = validate_layout_data(invalid)

    assert not checks["quality_metrics"]["passed"]
    assert any(
        "below target band" in error
        for error in checks["quality_metrics"]["errors"]
    )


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
