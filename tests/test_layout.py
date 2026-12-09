from collections import Counter
import copy
import json
import math
import random
import re
import statistics
from pathlib import Path

import pytest

import cad.layout as layout_module
from cad.bay_templates import resolve_station_templates
from cad.layout import (
    LayoutError,
    build_layout,
    generate_layout,
    main,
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
            for line_index in range(rng.randint(1, 2)):
                medium = rng.choice(("overhead", "cable"))
                line_connections = [
                    endpoint(busbar_id, section_index)
                    for busbar_id in ("hv-bus-a", "hv-bus-b")
                ]
                if rng.random() < 0.1:
                    alternate_sections = [
                        index
                        for index in range(section_count)
                        if index != section_index
                    ]
                    if alternate_sections:
                        line_connections[1] = endpoint(
                            "hv-bus-b", rng.choice(alternate_sections)
                        )
                hv_bays.append(
                    {
                        "id": (
                            f"synthetic-line-{section['id']}-"
                            f"{line_index + 1}"
                        ),
                        "type": "line",
                        "medium": medium,
                        "template_id": f"line.{medium}",
                        "bus_connections": line_connections,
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


def _random_dense_gis_station(rng: random.Random) -> dict:
    section_ids = [f"S{index + 1}" for index in range(rng.randint(2, 3))]

    def endpoint(busbar_id: str, section_id: str) -> dict:
        return {"busbar_id": busbar_id, "section_id": section_id}

    busbar_ids = ("hv-bus-a", "hv-bus-b")
    busbars = [
        {
            "id": busbar_id,
            "sections": [{"id": section_id} for section_id in section_ids],
        }
        for busbar_id in busbar_ids
    ]
    section_links = [
        {
            "id": f"synthetic-link-{busbar_id}-{section_ids[index]}",
            "type": "breaker",
            "template_id": "section_link.breaker",
            "from": endpoint(busbar_id, section_ids[index]),
            "to": endpoint(busbar_id, section_ids[index + 1]),
        }
        for busbar_id in busbar_ids
        for index in range(len(section_ids) - 1)
    ]
    first_section = rng.choice(section_ids)
    second_section = first_section
    if len(section_ids) > 1 and rng.random() < 0.15:
        second_section = rng.choice(
            [section_id for section_id in section_ids if section_id != first_section]
        )
    line_sections = (first_section, second_section)
    medium = rng.choice(("overhead", "cable"))
    bays = [
        {
            "id": "synthetic-line-primary",
            "type": "line",
            "medium": medium,
            "template_id": f"line.{medium}",
            "bus_connections": [
                endpoint(busbar_ids[0], line_sections[0]),
                endpoint(busbar_ids[1], line_sections[1]),
            ],
        }
    ]
    bays.extend(
        {
            "id": f"synthetic-vt-{busbar_id}-{section_id}",
            "type": "bus_vt",
            "template_id": "bus_vt",
            "bus_connections": [endpoint(busbar_id, section_id)],
        }
        for busbar_id, section_id in zip(busbar_ids, line_sections, strict=True)
    )
    if rng.random() < 0.3:
        bays.append(
            {
                "id": "synthetic-line-secondary",
                "type": "line",
                "medium": medium,
                "template_id": f"line.{medium}",
                "bus_connections": [
                    endpoint(busbar_id, section_id)
                    for busbar_id, section_id in zip(
                        busbar_ids, line_sections, strict=True
                    )
                ],
            }
        )
    for coupler_index in range(1 + int(rng.random() < 0.2)):
        section_id = rng.choice(section_ids)
        bays.append(
            {
                "id": f"synthetic-coupler-{coupler_index + 1}",
                "type": "bus_coupler",
                "template_id": "bus_coupler",
                "bus_connections": [
                    endpoint(busbar_id, section_id)
                    for busbar_id in busbar_ids
                ],
            }
        )

    return {
        "schema_version": 2,
        "name": "Synthetic randomized double-bus station",
        "template_set": "gis-double-bus-draft",
        "project_profile": "profile.json",
        "voltage_levels": [
            {
                "id": "vl-gis",
                "kv": rng.choice((33, 66, 110, 220)),
                "arrangement": "double_busbar",
                "busbars": busbars,
                "section_links": section_links,
                "bays": bays,
            }
        ],
        "transformers": [],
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


def _has_dense_double_bus_interactions(model: dict) -> bool:
    for level in model["voltage_levels"]:
        busbar_ids = {busbar["id"] for busbar in level["busbars"]}
        if len(busbar_ids) < 2:
            continue
        endpoints = {
            (busbar["id"], section["id"])
            for busbar in level["busbars"]
            for section in busbar["sections"]
        }
        if len({section_id for _, section_id in endpoints}) < 2:
            continue
        linked_busbars = {
            link["from"]["busbar_id"]
            for link in level.get("section_links", [])
            if link["from"]["busbar_id"] == link["to"]["busbar_id"]
        }
        if len(linked_busbars) < 2:
            continue
        voltage_transformer_busbars = {
            (connection["busbar_id"], connection["section_id"])
            for bay in level["bays"]
            if bay["type"] == "bus_vt"
            for connection in bay["bus_connections"]
        }
        if not busbar_ids.issubset(
            {busbar_id for busbar_id, _ in voltage_transformer_busbars}
        ):
            continue
        has_multi_bay_section = any(
            sum(
                (connection["busbar_id"], connection["section_id"]) == endpoint
                for bay in level["bays"]
                for connection in bay["bus_connections"]
            )
            > 1
            for endpoint in endpoints
        )
        has_coupler = any(
            bay["type"] == "bus_coupler"
            and len(
                {
                    connection["busbar_id"]
                    for connection in bay["bus_connections"]
                }
            )
            > 1
            for bay in level["bays"]
        )
        if has_multi_bay_section and has_coupler:
            return True
    return False


def _build(model: dict, model_path: Path, **layout_options):
    validate_station_model(model)
    resolve_station_templates(model, model_path)
    layout, doc, report = build_layout(
        model,
        model_path,
        usable_area_mm=(10_000.0, 10_000.0),
        scale="1:10",
        **layout_options,
    )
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
    for bay_id, length_h in metrics["per_bay_wire_length_H"].items():
        assert length_h <= metrics["per_bay_wire_length_cap_H"][bay_id] + 1e-6
    assert metrics["text_height_paper_mm"] == pytest.approx(2.0)
    assert metrics["smallest_text_paper_height_mm"] >= 2.0
    assert metrics["selected_scale"].startswith("1:")
    assert metrics["wire_length_distribution_H"]["median"] >= 0
    assert metrics["wire_length_distribution_H"]["p90"] >= 0
    assert metrics["wire_length_distribution_H"]["max"] >= 0
    assert report["checks"]["text_orientation"]["passed"]
    assert report["checks"]["label_near_owner"]["passed"]


def test_transformer_template_text_is_upright_and_unmirrored(tmp_path):
    model = _transformer_station()
    model_path = _write_station(tmp_path, model)
    layout_path, _, report_path = generate_layout(model_path, tmp_path / "layout")
    layout = json.loads(layout_path.read_text(encoding="utf-8"))
    report = json.loads(report_path.read_text(encoding="utf-8"))

    text_records = layout["text_bounds"]
    assert report["checks"]["text_orientation"]["passed"]
    assert text_records
    assert all(-90.0 <= item["rotation_degrees"] <= 90.0 for item in text_records)
    assert all(not item["mirrored"] for item in text_records)
    assert all(not item["upside_down"] for item in text_records)
    transformer_texts = [
        item for item in text_records if item["text"] == "TRANSFORMER"
    ]
    assert transformer_texts
    assert any("lv" in item["owner"] for item in transformer_texts)
    assert all(item["rotation_degrees"] == pytest.approx(0.0) for item in transformer_texts)


def test_dense_station_labels_stay_within_one_bay_pitch_of_owner(tmp_path):
    model = _dense_double_bus_station()
    model_path = _write_station(tmp_path, model)
    layout, _, report = _build(model, model_path)

    check = report["checks"]["label_near_owner"]
    assert check["passed"], check["errors"]
    assert check["max_observed_distance_mm"] <= check["max_allowed_distance_mm"]
    outgoing_labels = [
        item
        for item in check["labels"]
        if item["owner"] == "synthetic-outgoing-SS1-1"
    ]
    assert outgoing_labels
    assert all(
        item["distance_mm"] <= item["maximum_distance_mm"]
        for item in outgoing_labels
    )
    assert all(layout["checks"].values())


def test_drawing_bounds_enclose_text_with_a_clear_margin(tmp_path):
    model_path = _write_station(tmp_path, _dense_double_bus_station())
    layout, _, report = _build(
        load_station_model(model_path),
        model_path,
    )
    metrics = report["quality_metrics"]
    drawing_bounds = layout["drawing_bounds_mm"]
    content_bounds = layout["drawing_content_bounds_mm"]
    margin = layout["drawing_margin_mm"]

    assert report["checks"]["drawing_bounds_include_labels"]["passed"]
    assert metrics["drawing_bounds_mm"] == drawing_bounds
    assert metrics["drawing_margin_mm"] == margin
    assert margin > 0.0
    for text in layout["text_bounds"]:
        bounds = text["bounds"]
        assert bounds[0] - drawing_bounds[0] >= margin - 1e-6
        assert bounds[1] - drawing_bounds[1] >= margin - 1e-6
        assert drawing_bounds[2] - bounds[2] >= margin - 1e-6
        assert drawing_bounds[3] - bounds[3] >= margin - 1e-6
    assert content_bounds[0] > drawing_bounds[0]
    assert content_bounds[2] < drawing_bounds[2]


def test_auto_scale_fits_at_largest_standard_scale_and_keeps_text_readable(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    layout, _, report = build_layout(model, model_path, usable_area_mm=(300.0, 200.0))
    metrics = report["quality_metrics"]
    denominator = metrics["scale_denominator"]

    assert report["status"] == "passed"
    assert all(layout["checks"].values())
    assert metrics["sheet_fits"]
    assert metrics["text_height_paper_mm"] == pytest.approx(2.0)
    assert metrics["smallest_text_paper_height_mm"] >= 2.0
    assert layout["text_height_model_mm"] == pytest.approx(2.0 * denominator)
    earlier_scales = [1.0, 2.0, 2.5, 5.0, 10.0]
    for candidate in earlier_scales:
        if candidate >= denominator:
            continue
        _, _, candidate_report = build_layout(
            model, model_path, usable_area_mm=(300.0, 200.0),
            scale=f"1:{candidate:g}",
        )
        assert not candidate_report["quality_metrics"]["sheet_fits"]


def test_auto_scale_stops_at_one_to_ten_when_sheet_is_too_small(tmp_path):
    model = _single_outgoing_model(bay_count=8)
    model_path = _write_station(tmp_path, model)
    _, _, report = build_layout(
        model, model_path, usable_area_mm=(100.0, 100.0)
    )

    metrics = report["quality_metrics"]
    assert report["status"] == "failed"
    assert not metrics["sheet_fits"]
    assert metrics["selected_scale"] == "1:10"
    assert metrics["text_height_paper_mm"] == pytest.approx(2.0)
    assert any(
        "sheet is too small for this station" in error
        for error in report["errors"]
    )


def test_dense_station_fits_without_unneeded_compact_spacing(tmp_path):
    model = _dense_double_bus_station()
    model_path = _write_station(tmp_path, model)

    layout, _, report = build_layout(
        model, model_path, usable_area_mm=(662.5, 500.0)
    )

    assert report["status"] == "passed"
    assert not layout["compact_spacing"]
    assert report["quality_metrics"]["sheet_fits"]
    assert report["checks"]["label_near_owner"]["passed"]
    assert all(layout["checks"].values())
    for record in layout["positions"]["bay_slot_spacing"].values():
        assert record["ratio"] >= record["target_ratio"] * 0.7 - 1e-6
        for pair in record["adjacent_clearance_checks"]:
            assert pair["actual_mm"] >= pair["geometric_minimum_mm"] - 1e-6


def test_explicit_scale_cannot_exceed_one_to_ten(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)

    with pytest.raises(LayoutError, match="maximum supported reduction is 1:10"):
        build_layout(model, model_path, scale="1:20")


def test_auto_scale_reports_when_the_sheet_is_too_small(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    _, _, report = build_layout(
        model, model_path, usable_area_mm=(10.0, 10.0)
    )

    assert report["status"] == "failed"
    assert not report["checks"]["sheet_fit"]["passed"]
    assert any(
        "sheet is too small for this station" in error
        for error in report["checks"]["sheet_fit"]["errors"]
    )
    assert any(
        "largest width contributors (up to 3)" in error
        for error in report["checks"]["sheet_fit"]["errors"]
    )


def test_sheet_fit_report_mode_warns_with_size_and_shortfall(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)

    layout, _, report = build_layout(
        model,
        model_path,
        usable_area_mm=(10.0, 10.0),
        scale="1:10",
        sheet_fit="report",
    )

    check = report["checks"]["sheet_fit"]
    metrics = report["quality_metrics"]
    assert report["status"] == "passed"
    assert check["passed"]
    assert check["errors"] == []
    assert check["selected_scale"] == "1:10"
    assert check["required_size_on_paper_mm"] == metrics["drawing_size_on_paper_mm"]
    assert check["usable_area_mm"] == [10.0, 10.0]
    assert check["shortfall_mm"] == pytest.approx(
        [
            max(0.0, metrics["drawing_size_on_paper_mm"][0] - 10.0),
            max(0.0, metrics["drawing_size_on_paper_mm"][1] - 10.0),
        ]
    )
    assert check["warnings"]
    assert layout["checks"]["sheet_fit"]


def test_sheet_fit_report_mode_keeps_other_checks_strict(tmp_path, monkeypatch):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    original_validate = layout_module.validate_layout_data

    def fail_an_unrelated_check(layout_data):
        checks = original_validate(layout_data)
        checks["synthetic_failure"] = {
            "errors": ["synthetic non-sheet-fit failure"],
            "passed": False,
        }
        return checks

    monkeypatch.setattr(
        layout_module, "validate_layout_data", fail_an_unrelated_check
    )
    _, _, report = build_layout(
        model,
        model_path,
        usable_area_mm=(10.0, 10.0),
        scale="1:10",
        sheet_fit="report",
    )

    assert report["checks"]["sheet_fit"]["passed"]
    assert not report["checks"]["synthetic_failure"]["passed"]
    assert report["status"] == "failed"
    assert any("synthetic non-sheet-fit failure" in error for error in report["errors"])


def test_quality_cap_rejects_a_deliberately_long_bay_detour(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    layout, _, _ = _build(model, model_path)
    invalid = copy.deepcopy(layout)
    point = tuple(invalid["connections"][0]["bus_point"])
    x, y = point
    detour = [
        (point, (x - 20_000.0, y)),
        ((x - 20_000.0, y), (x - 20_000.0, y - 500.0)),
        ((x - 20_000.0, y - 500.0), (x - 10_000.0, y - 500.0)),
        ((x - 10_000.0, y - 500.0), (x - 10_000.0, y - 100.0)),
        ((x - 10_000.0, y - 100.0), (x, y - 100.0)),
        ((x, y - 100.0), point),
    ]
    invalid["wires"].extend(
        {
            "net_id": "deliberate-long-detour",
            "start": list(start),
            "end": list(end),
            "layer": "SLD_WIRES",
            "linetype": "BYLAYER",
            "owner": "feeder-1",
        }
        for start, end in detour
    )

    checks = validate_layout_data(invalid)

    assert not checks["quality_metrics"]["passed"]
    assert any(
        "exceeds geometry-based cap" in error
        for error in checks["quality_metrics"]["errors"]
    )


def test_bay_slot_spacing_comes_from_template_bounds_not_a_fixed_pitch(
    tmp_path
):
    model = _single_outgoing_model(bay_count=3)
    model_path = _write_station(tmp_path / "short-labels", model)
    short_layout, _, _ = _build(model, model_path)

    long_model = copy.deepcopy(model)
    for bay in long_model["voltage_levels"][0]["bays"]:
        bay["name"] = "W" * 40
    long_path = _write_station(tmp_path / "long-labels", long_model)
    long_layout, _, _ = _build(
        long_model,
        long_path,
        label_max_chars=40,
    )

    key = "vl-x:section-index-1"
    assert (
        long_layout["positions"]["bay_slot_spacing_mm"][key]
        > short_layout["positions"]["bay_slot_spacing_mm"][key]
    )
    contributor = long_layout["positions"]["column_width_contributors"][
        "section-index-1"
    ]["limiting_element"]
    assert contributor["type"] in {
        "label",
        "selector branch",
        "symbol",
        "transformer track",
        "coupler symbol",
        "bay group envelope",
    }


def test_report_breaks_section_width_into_measured_component_envelopes(tmp_path):
    model = _single_outgoing_model(bay_count=3)
    model_path = _write_station(tmp_path, model)

    layout, _, report = _build(model, model_path)

    key = "section-index-1"
    breakdown = layout["positions"]["column_width_breakdown_mm"][key]
    assert breakdown["bay_count"] == 3
    assert breakdown["bay_count_by_level"] == {"vl-x": 3}
    assert breakdown["column_width_mm"] > 0
    assert breakdown["bay_slot_pitch_mm_by_level"]["vl-x"] > 0
    assert breakdown["component_widths_are_non_additive"] is True
    assert set(breakdown["max_single_bay_component_envelope_mm"]) == {
        "symbols",
        "selector_branches",
        "device_role_labels",
        "bay_labels",
        "transformer_track",
    }
    assert (
        report["quality_metrics"]["section_column_width_breakdown_mm"][key]
        == breakdown
    )
    assert breakdown["max_single_bay_component_envelope_mm"]["symbols"] > 0
    assert breakdown["max_single_bay_component_envelope_mm"]["bay_labels"] > 0


def test_station_layout_omits_role_captions_and_does_not_invent_device_tags(
    tmp_path,
):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)

    layout, doc, report = _build(model, model_path)

    placement = layout["device_placements"][0]
    block = doc.blocks[placement["block_name"]]
    assert not list(block.query("TEXT[layer=='SLD_DEVICE_LABEL']"))
    assert not list(block.query("MTEXT[layer=='SLD_DEVICE_LABEL']"))
    assert all(device["role"] for device in placement["devices"])
    assert all(not device.get("tag") for device in placement["devices"])
    assert layout["device_captions"] is False
    assert report["quality_metrics"]["tagged_device_count"] == 0


def test_device_captions_can_be_restored_and_cli_flag_is_forwarded(
    tmp_path, capsys
):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path / "direct", model)

    layout, doc, _ = _build(model, model_path, device_captions=True)
    block = doc.blocks[layout["device_placements"][0]["block_name"]]
    assert list(block.query("TEXT[layer=='SLD_DEVICE_LABEL']")) or list(
        block.query("MTEXT[layer=='SLD_DEVICE_LABEL']")
    )

    output = tmp_path / "cli-output"
    result = main(
        [
            str(model_path),
            "--out",
            str(output),
            "--scale",
            "1:10",
            "--sheet-fit",
            "report",
            "--usable-width-mm",
            "10000",
            "--usable-height-mm",
            "10000",
            "--device-captions",
        ]
    )
    assert result == 0, capsys.readouterr().err
    cli_layout = json.loads((output / "layout.json").read_text(encoding="utf-8"))
    cli_report = json.loads(
        (output / "layout-report.json").read_text(encoding="utf-8")
    )
    assert cli_layout["device_captions"] is True
    assert cli_report["sheet_fit_mode"] == "report"
    assert (output / "layout-preview.svg").stat().st_size > 0


def test_station_layout_keeps_placeholder_marked_with_short_tbd_text(tmp_path):
    model = _single_outgoing_model()
    bay = model["voltage_levels"][0]["bays"][0]
    bay["type"] = "statcom"
    bay["template_id"] = "statcom"
    model_path = _write_station(tmp_path, model)

    layout, doc, _ = _build(model, model_path)

    block = doc.blocks[layout["device_placements"][0]["block_name"]]
    tbd_text = [
        entity.dxf.text
        for entity in block.query("TEXT[layer=='SLD_TBD']")
        if "TBD" in entity.dxf.text
    ]
    assert "DETAILS TBD" in tbd_text
    assert "STATCOM DETAILS TBD" not in tbd_text


def test_report_records_longest_label_before_and_after_wrapping(tmp_path):
    model = _single_outgoing_model()
    model["voltage_levels"][0]["bays"][0]["name"] = "station-service-bay-001"
    model_path = _write_station(tmp_path, model)

    _, _, report = _build(model, model_path)

    metrics = report["quality_metrics"]
    assert metrics["longest_label_before_wrapping"] == "station-service-bay-001"
    assert metrics["longest_label_before_wrapping_characters"] == 23
    assert metrics["longest_label_after_wrapping"] == (
        "station-\nservice-\nbay-001"
    )
    assert metrics["longest_label_after_wrapping_characters"] == 8


def test_svg_page_uses_drawing_bounds_not_a4(tmp_path):
    model_path = _write_station(tmp_path, _single_outgoing_model(bay_count=3))
    _, svg_path, _ = generate_layout(model_path, tmp_path / "layout")
    svg = svg_path.read_text(encoding="utf-8")
    width = float(re.search(r'width="([\d.]+)mm"', svg).group(1))
    height = float(re.search(r'height="([\d.]+)mm"', svg).group(1))
    layout = json.loads(
        (tmp_path / "layout" / "layout.json").read_text(encoding="utf-8")
    )
    report = json.loads(
        (tmp_path / "layout" / "layout-report.json").read_text(encoding="utf-8")
    )

    assert width > 297.0
    assert height > 210.0
    drawing_width = report["quality_metrics"]["drawing_width_mm"]
    drawing_height = report["quality_metrics"]["drawing_height_mm"]
    assert drawing_width <= width <= drawing_width * 1.01
    assert drawing_height <= height <= drawing_height * 1.01
    assert layout["drawing_margin_mm"] > 0.0


def test_usable_area_parameter_controls_paper_fit_metrics(tmp_path):
    model = _single_outgoing_model()
    model_path = _write_station(tmp_path, model)
    layout, _, report = build_layout(
        model, model_path, usable_area_mm=(300.0, 200.0)
    )
    metrics = report["quality_metrics"]

    assert metrics["usable_area_mm"] == [300.0, 200.0]
    assert metrics["fit_scale_factor"] == pytest.approx(
        min(
            300.0 / metrics["drawing_width_mm"],
            200.0 / metrics["drawing_height_mm"],
        )
    )
    assert metrics["sheet_fits"]
    assert metrics["drawing_size_on_paper_mm"][0] <= 300.0
    assert metrics["drawing_size_on_paper_mm"][1] <= 200.0
    assert metrics["text_height_paper_mm"] == pytest.approx(2.0)
    assert metrics["smallest_text_paper_height_mm"] >= 2.0
    assert layout["text_height_model_mm"] == pytest.approx(
        2.0 * metrics["scale_denominator"]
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
    assert metrics["sheet_fits"]
    assert metrics["smallest_text_paper_height_mm"] == pytest.approx(
        metrics["text_height_paper_mm"]
    )
    for placement in layout["device_placements"]:
        if placement["kind"] != "bay":
            continue
        bay_id = placement["id"]
        assert metrics["per_bay_wire_length_H"][bay_id] <= (
            metrics["per_bay_wire_length_cap_H"][bay_id] + 1e-6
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


def test_coupler_labels_are_placed_after_selector_bank_routes(tmp_path):
    model = _random_dense_gis_station(random.Random(6))
    model_path = _write_station(tmp_path, model)

    layout, _, report = build_layout(model, model_path)

    assert report["status"] == "passed"
    assert layout["checks"]["no_wire_text_overlaps"]
    assert report["quality_metrics"]["scale_denominator"] > 1.0
    assert report["quality_metrics"]["text_height_paper_mm"] == pytest.approx(2.0)


def _selector_connection_station(connection_count: int) -> dict:
    model = _random_dense_gis_station(random.Random(6))
    level = model["voltage_levels"][0]
    bay = next(bay for bay in level["bays"] if bay["id"] == "synthetic-line-primary")
    section_id = bay["bus_connections"][0]["section_id"]
    bay["bus_connections"] = [
        {"busbar_id": "hv-bus-a", "section_id": section_id},
        {"busbar_id": "hv-bus-b", "section_id": section_id},
    ][:connection_count]
    if connection_count == 3:
        level["arrangement"] = "multiple_busbar"
        level["busbars"].append(
            {
                "id": "hv-bus-c",
                "sections": copy.deepcopy(level["busbars"][0]["sections"]),
            }
        )
        bay["bus_connections"].append(
            {"busbar_id": "hv-bus-c", "section_id": section_id}
        )
    validate_station_model(model)
    return model


@pytest.mark.parametrize("connection_count", [1, 2, 3])
def test_selector_bank_fork_topology_matches_declared_bus_connections(
    tmp_path,
    connection_count,
):
    model = _selector_connection_station(connection_count)
    model_path = _write_station(tmp_path, model)
    layout, _, report = build_layout(
        model,
        model_path,
        usable_area_mm=(10_000.0, 10_000.0),
        scale="1:10",
    )

    bay_id = "synthetic-line-primary"
    placement = next(
        item for item in layout["device_placements"] if item["id"] == bay_id
    )
    selectors = [
        device
        for device in placement["devices"]
        if device["role"].startswith("SELECTOR DS")
    ]
    branch_wires = [
        wire
        for wire in layout["wires"]
        if wire.get("owner") == bay_id and wire.get("kind") == "selector_branch"
    ]
    selector_labels = [
        text
        for text in layout["text_bounds"]
        if text.get("owner") == bay_id
        and " ".join(text.get("text", "").split()).startswith("SELECTOR DS")
    ]
    forks = [
        junction
        for junction in layout["junctions"]
        if junction.get("owner") == bay_id
        and junction.get("role") == "selector_fork"
    ]

    assert report["status"] == "passed"
    assert len(selectors) == connection_count
    assert len(selector_labels) == connection_count
    assert layout["checks"]["no_unexpected_wire_crossings"]
    if connection_count == 1:
        assert len(branch_wires) == 1
        assert not forks
    else:
        assert len(branch_wires) == connection_count
        assert len(forks) == 1
        assert report["checks"]["no_unexpected_wire_crossings"][
            "allowed_selector_busbar_crossings"
        ] >= (1 if connection_count == 2 else 3)


def test_selector_busbar_crossing_exception_requires_non_target_busbar_and_no_dot(
    tmp_path,
):
    model = _selector_connection_station(2)
    model_path = _write_station(tmp_path, model)
    layout, _, report = build_layout(
        model,
        model_path,
        usable_area_mm=(10_000.0, 10_000.0),
        scale="1:10",
    )
    branch = crossing_busbar = None
    crossing = None
    for candidate in layout["wires"]:
        if candidate.get("kind") != "selector_branch":
            continue
        for busbar in layout["wires"]:
            if (
                busbar.get("kind") == "busbar"
                and busbar.get("busbar_id") != candidate["target_busbar_id"]
                and math.isclose(
                    busbar["start"][1], busbar["end"][1], abs_tol=1e-7
                )
                and min(busbar["start"][0], busbar["end"][0])
                < candidate["start"][0]
                < max(busbar["start"][0], busbar["end"][0])
                and min(candidate["start"][1], candidate["end"][1])
                < busbar["start"][1]
                < max(candidate["start"][1], candidate["end"][1])
            ):
                branch = candidate
                crossing_busbar = busbar
                crossing = [
                    candidate["start"][0],
                    busbar["start"][1],
                ]
                break
        if branch is not None:
            break
    assert branch is not None and crossing_busbar is not None and crossing is not None

    invalid_target = copy.deepcopy(layout)
    invalid_branch = next(
        wire
        for wire in invalid_target["wires"]
        if wire.get("kind") == "selector_branch"
        and wire.get("owner") == branch["owner"]
        and wire.get("target_busbar_id") == branch["target_busbar_id"]
    )
    invalid_branch["target_busbar_id"] = crossing_busbar["busbar_id"]
    assert not validate_layout_data(invalid_target)[
        "no_unexpected_wire_crossings"
    ]["passed"]

    invalid_dot = copy.deepcopy(layout)
    invalid_dot["junctions"].append(
        {"owner": branch["owner"], "kind": "tap", "position": crossing}
    )
    assert not validate_layout_data(invalid_dot)[
        "no_unexpected_wire_crossings"
    ]["passed"]
    assert report["checks"]["no_unexpected_wire_crossings"][
        "allowed_selector_busbar_crossings"
    ] >= 1


@pytest.mark.parametrize(
    ("name", "options", "expected_transformers"),
    [
        ("three-transformers", {"transformer_count": 3}, 3),
        ("four-transformers", {"transformer_count": 4}, 4),
        pytest.param(
            "reversed-level-order",
            {"reversed_lv_order": True},
            2,
            marks=pytest.mark.xfail(
                strict=True,
                reason="deferred transformer route geometry regression",
            ),
        ),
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


def test_fixed_seed_random_double_bus_stations_pass_or_report_unsupported(tmp_path):
    max_empty_space_ratio = 0.0
    has_dense_interaction_case = False
    supported_count = 0
    unsupported_count = 0
    wire_lengths_by_class = {}
    cap_ratios_by_class = {}
    all_cap_ratios = []
    bays_over_50h = []
    unsupported_seeds = []
    for seed in range(200):
        rng = random.Random(seed)
        model = _random_dense_gis_station(rng)
        has_dense_interaction_case |= _has_dense_double_bus_interactions(model)
        model_path = _write_station(tmp_path / f"seed-{seed}", model)
        validate_station_model(model)
        try:
            layout, _, report = build_layout(
                model,
                model_path,
                usable_area_mm=(10_000.0, 10_000.0),
                scale="1:10",
            )
        except LayoutError as exc:
            message = str(exc)
            assert message.startswith("$.voltage_levels[") and "unsupported" in message, (
                f"seed {seed}: unsupported layout was not field-specific: {message}"
            )
            unsupported_count += 1
            unsupported_seeds.append({"seed": seed, "reason": message})
            continue
        assert report["status"] == "passed", (
            f"seed {seed}: {report['errors']}"
        )
        supported_count += 1
        assert all(layout["checks"].values()), f"seed {seed}: {layout['checks']}"
        assert report["checks"]["label_near_owner"]["passed"], (
            f"seed {seed}: {report['checks']['label_near_owner']['errors']}"
        )
        assert report["checks"]["text_orientation"]["passed"], (
            f"seed {seed}: {report['checks']['text_orientation']['errors']}"
        )
        assert report["checks"]["drawing_bounds_include_labels"]["passed"], (
            f"seed {seed}: "
            f"{report['checks']['drawing_bounds_include_labels']['errors']}"
        )
        assert all(
            not text["mirrored"]
            and not text["upside_down"]
            and -90.0 <= text["rotation_degrees"] <= 90.0
            for text in layout["text_bounds"]
        ), f"seed {seed}: a text entity is not upright"
        metrics = report["quality_metrics"]
        assert metrics["text_height_paper_mm"] == pytest.approx(2.0)
        assert metrics["smallest_text_paper_height_mm"] >= 2.0
        max_empty_space_ratio = max(
            max_empty_space_ratio,
            metrics["empty_space_ratio"],
        )
        placements = {
            item["id"]: item
            for item in layout["device_placements"]
            if item["kind"] == "bay"
        }
        for bay_id, length_h in metrics["per_bay_wire_length_H"].items():
            wire_class = placements[bay_id].get("wire_length_class", "ordinary")
            wire_lengths_by_class.setdefault(wire_class, []).append(length_h)
            cap_ratio = metrics["per_bay_wire_length_cap_ratio"][bay_id]
            cap_ratios_by_class.setdefault(wire_class, []).append(cap_ratio)
            all_cap_ratios.append(cap_ratio)
            assert cap_ratio <= 1.0 + 1e-6, (
                f"seed {seed}, bay {bay_id}: actual/cap={cap_ratio:.6f}"
            )
            if length_h > 50.0:
                horizontal_span_mm = metrics[
                    "per_bay_declared_connection_horizontal_span_mm"
                ][bay_id]
                breaker_height = layout["positions"][
                    "breaker_height_by_level_mm"
                ][placements[bay_id]["voltage_level_id"]]
                bays_over_50h.append(
                    {
                        "seed": seed,
                        "bay_id": bay_id,
                        "wire_class": wire_class,
                        "template_id": placements[bay_id].get(
                            "template_id", "unknown"
                        ),
                        "length_H": length_h,
                        "horizontal_span_H": round(
                            horizontal_span_mm / breaker_height, 6
                        ),
                        "cap_H": metrics["per_bay_wire_length_cap_H"][bay_id],
                    }
                )

    def distribution(values):
        ordered = sorted(values)
        return {
            "median": round(statistics.median(ordered), 6),
            "p90": round(ordered[math.ceil(0.9 * len(ordered)) - 1], 6),
            "max": round(ordered[-1], 6),
        }

    overall_wire_lengths = [
        length
        for values in wire_lengths_by_class.values()
        for length in values
    ]
    over_50h_by_class_template = Counter(
        f"{bay['wire_class']}:{bay['template_id']}" for bay in bays_over_50h
    )
    assert max_empty_space_ratio <= 0.85
    assert has_dense_interaction_case
    assert supported_count + unsupported_count == 200
    assert supported_count > 0
    print(
        "WIRE_CORPUS_SUMMARY="
        + json.dumps(
            {
                "layouts": supported_count,
                "unsupported": unsupported_count,
                "overall": distribution(overall_wire_lengths),
                "by_class": {
                    wire_class: distribution(lengths)
                    for wire_class, lengths in sorted(wire_lengths_by_class.items())
                },
                "actual_to_cap_ratio_distribution": distribution(all_cap_ratios),
                "actual_to_cap_ratio_by_class": {
                    wire_class: distribution(values)
                    for wire_class, values in sorted(cap_ratios_by_class.items())
                },
                "bays_over_50H_count": len(bays_over_50h),
                "unsupported_seeds": unsupported_seeds,
                "bays_over_50H_by_class_template": dict(
                    sorted(over_50h_by_class_template.items())
                ),
                "top_5_over_50H": sorted(
                    bays_over_50h,
                    key=lambda bay: bay["length_H"],
                    reverse=True,
                )[:5],
            },
            sort_keys=True,
        )
    )


@pytest.mark.xfail(
    strict=True,
    reason="deferred transformer route geometry regression",
)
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
    line_route = report["quality_metrics"]["per_bay_wire_length_H"][
        "synthetic-line-S1-1"
    ]
    line_placement = next(
        item
        for item in layout["device_placements"]
        if item["id"] == "synthetic-line-S1-1"
    )
    assert line_placement["wire_length_class"] == "misaligned_selector_bank"
    assert line_route == pytest.approx(104.926796)
    assert line_route <= report["quality_metrics"]["per_bay_wire_length_cap_H"][
        "synthetic-line-S1-1"
    ]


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


@pytest.mark.xfail(
    strict=True,
    reason="deferred transformer placement regression",
)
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
    non_adjacent_routes = [
        report["quality_metrics"]["per_bay_wire_length_H"][placement["id"]]
        for placement in layout["device_placements"]
        if placement["kind"] == "bay"
        and placement["wire_length_class"] == "non_adjacent_selector_bank"
    ]
    assert non_adjacent_routes
    assert max(non_adjacent_routes) == pytest.approx(156.966321)
    cap_by_bay = report["quality_metrics"]["per_bay_wire_length_cap_H"]
    assert all(
        report["quality_metrics"]["per_bay_wire_length_H"][placement["id"]]
        <= cap_by_bay[placement["id"]]
        for placement in layout["device_placements"]
        if placement["kind"] == "bay"
        and placement["wire_length_class"] == "non_adjacent_selector_bank"
    )


@pytest.mark.parametrize("seed", [2, 4])
def test_seed_selector_endpoints_clear_section_link_breakers(tmp_path, seed):
    model = _random_dense_gis_station(random.Random(seed))
    model_path = _write_station(tmp_path / f"selector-clearance-{seed}", model)

    layout, _, report = build_layout(
        model,
        model_path,
        usable_area_mm=(10_000.0, 10_000.0),
        scale="1:10",
    )

    assert report["status"] == "passed", f"seed {seed}: {report['errors']}"
    assert all(layout["checks"].values()), f"seed {seed}: {layout['checks']}"


@pytest.mark.xfail(
    strict=True,
    reason="deferred misaligned busbar transformer route regression",
)
def test_misaligned_busbar_sections_keep_declared_connections(tmp_path):
    model = load_station_model(MULTILEVEL_MODEL)
    line = model["voltage_levels"][0]["bays"][0]
    line["bus_connections"].append(
        {"busbar_id": "bb-b", "section_id": "b2"}
    )
    model_path = _write_station(tmp_path, model)

    layout, doc, report = _build(model, model_path)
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
    assert line_placement["wire_length_class"] == "misaligned_selector_bank"
    line_length_h = report["quality_metrics"]["per_bay_wire_length_H"][line["id"]]
    assert 50.0 < line_length_h
    assert line_length_h <= report["quality_metrics"]["per_bay_wire_length_cap_H"][
        line["id"]
    ]
    assert report["quality_metrics"]["wire_length_distribution_H"]["over_50H"]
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


def test_layout_v2_contains_additive_dxf_render_metadata(tmp_path):
    model = _single_outgoing_model()
    model["voltage_levels"][0]["bays"][0]["status"] = "future"
    model_path = _write_station(tmp_path, model)

    layout, _, report = _build(model, model_path)

    assert layout["schema_version"] == 2
    assert report["status"] == "passed"
    assert all(
        all(
            key in text
            for key in (
                "entity_type",
                "insert",
                "layer",
                "raw_text",
                "style",
            )
        )
        for text in layout["text_bounds"]
    )
    assert all(
        junction["radius_mm"] > 0.0
        for junction in layout["junctions"]
    )
    assert any(
        entity["type"] == "POINT" for entity in layout["template_entities"]
    )
    assert all(
        entity["type"] in {"POINT", "LWPOLYLINE", "LINE", "CIRCLE", "ARC"}
        for entity in layout["template_entities"]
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
