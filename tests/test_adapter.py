import json
import subprocess
import sys
from pathlib import Path

import pytest

from cad.adapter import AdapterError, main, run_adapter
from cad.bay_templates import resolve_station_templates
from cad.station_model import load_station_model


ROOT = Path(__file__).resolve().parents[1]


def _row(
    row_id,
    section,
    component,
    parameter,
    value,
    *,
    status="EVIDENCE_QUOTE_MATCHED_REVIEW_REQUIRED",
    evidence="Synthetic quoted evidence.",
):
    return {
        "id": row_id,
        "section": section,
        "component": component,
        "parameter": parameter,
        "value": value,
        "pages": [2],
        "reference": "SYNTHETIC",
        "evidence": evidence,
        "status": status,
    }


def _write_extraction(path, rows):
    path.write_text(
        json.dumps({"schema_version": 3, "rows": rows}),
        encoding="utf-8",
    )
    return path


def _basic_rows():
    return [
        _row("a1", "GIS", "Type", "Arrangement", "Single Busbar"),
        _row(
            "a2",
            "GIS",
            "Nominal Voltage",
            "System",
            "123.4 kV",
            evidence="Nominal system voltage is 123.4 kV.",
        ),
        _row(
            "a3",
            "GIS",
            "Bays",
            "OHL Feeder",
            "1",
            status="MANUAL_IMPORT_REVIEW_REQUIRED",
            evidence="Hand-entered from a non-verbatim review.",
        ),
    ]


def test_partial_results_create_review_stubs_without_inventing_topology(tmp_path):
    rows = _basic_rows() + [
        _row(
            "a4",
            "GIS",
            "System Rating",
            "Rating",
            "145 kV",
            evidence=(
                "Synthetic GIS equipment rated voltage is 145 kV; "
                "nominal system voltage is 123.4 kV."
            ),
        ),
        _row(
            "a5",
            "GIS",
            "Bays",
            "Cable Feeder",
            "2 + 1 intertie + spare",
        ),
        _row("a6", "GIS", "Bays", "Spare Equipped", "1"),
        _row("a7", "GIS", "Bays", "Bus Section", "2 + 1 intertie + spare"),
        _row("a8", "GIS", "Bays", "Bus Coupler", "2"),
        _row("a9", "GIS", "Bays", "Future", "3"),
        _row("a10", "Power Transformer", "Rating", "Voltage", "123.4/47 kV"),
        _row("a11", "Power Transformer", "No.", "Main", "1"),
    ]
    source = _write_extraction(tmp_path / "synthetic.json", rows)
    output = tmp_path / "first-output"
    result = run_adapter(source, output)

    assert result["exit_code"] == 2
    assert result["station_model"].name == "station_model.incomplete.json"
    assert not (output / "station_model.json").exists()
    assert "$.voltage_levels" in " ".join(result["missing_fields"])

    review = json.loads((output / "review-input.json").read_text(encoding="utf-8"))
    gis_level = next(level for level in review["voltage_levels"] if level["id"] == "vl-gis")
    assert gis_level["kv"] == pytest.approx(123.4)
    assert gis_level["arrangement"] == "single_busbar"
    assert len(gis_level["busbars"]) == 1
    assert all(not busbar["sections"] for busbar in gis_level["busbars"])
    assert len(review["transformer_voltage_candidates"]) == 1
    assert review["transformer_voltage_candidates"][0]["high_kv"] == pytest.approx(123.4)
    assert review["transformer_voltage_candidates"][0]["low_kv"] == pytest.approx(47)
    assert len(review["voltage_levels"]) == 1

    line = next(bay for bay in review["bays"] if bay["type"] == "line")
    assert line["medium"] == "overhead"
    assert line["accepted"] is False
    assert line["bus_connections"] == []
    assert line["voltage_level_id"] == "vl-gis"
    assert len([bay for bay in review["bays"] if bay["type"] == "bus_coupler"]) == 2
    assert not [bay for bay in review["bays"] if bay.get("medium") == "cable"]
    assert review["section_links"] == []
    assert review["transformers"][0]["hv"] is None
    assert review["transformers"][0]["lv"] is None
    assert not [bay for bay in review["bays"] if bay["id"].startswith("future-")]

    report = json.loads((output / "review-report.json").read_text(encoding="utf-8"))
    manual = next(item for item in report["unconfirmed_imports"] if item["row_id"] == "a3")
    evidence = next(item for item in report["unconfirmed_imports"] if item["row_id"] == "a1")
    assert manual["source_status"] == "MANUAL_IMPORT_REVIEW_REQUIRED"
    assert manual["import_status"] == "unconfirmed"
    assert evidence["source_status"] == "EVIDENCE_QUOTE_MATCHED_REVIEW_REQUIRED"
    assert evidence["import_status"] == "unconfirmed"
    assert any("ambiguous quantity" in item["issue"] for item in report["unresolved_quantities"])
    assert any(item["row_id"] == "a4" and item["mapping_target"] is None for item in report["unconfirmed_imports"])
    bay_lines = [
        line_text
        for line_text in (output / "review-input.json").read_text(encoding="utf-8").splitlines()
        if '"id":"line-overhead-bay-' in line_text
    ]
    assert len(bay_lines) == 1


def test_accepted_review_input_produces_valid_model_and_resolves_templates(tmp_path):
    source = _write_extraction(tmp_path / "synthetic.json", _basic_rows())
    initial = tmp_path / "initial"
    assert run_adapter(source, initial)["exit_code"] == 2
    review_path = initial / "review-input.json"
    review = json.loads(review_path.read_text(encoding="utf-8"))

    review["template_set"] = {
        "value": "gis-double-bus-draft",
        "accepted": True,
    }
    level = review["voltage_levels"][0]
    level["accepted"] = True
    level["name"] = "Synthetic GIS"
    level["busbars"][0]["name"] = "Main bus"
    level["busbars"][0]["sections"] = 1
    bay = review["bays"][0]
    bay.update(
        {
            "name": "Synthetic line",
            "template_id": "line.overhead",
            "bus_connections": [f"{level['busbars'][0]['id']}:S1"],
            "accepted": True,
        }
    )
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")

    final = tmp_path / "accepted-output"
    result = run_adapter(source, final, review_input_path=review_path)
    assert result["exit_code"] == 0
    assert result["station_model"].name == "station_model.json"

    model = load_station_model(result["station_model"])
    resolved = resolve_station_templates(model, result["station_model"])
    assert model["voltage_levels"][0]["kv"] == pytest.approx(123.4)
    assert model["voltage_levels"][0]["busbars"][0]["sections"][0]["id"] == "S1"
    assert model["voltage_levels"][0]["busbars"][0]["name"] == "Main bus"
    assert model["voltage_levels"][0]["bays"][0]["name"] == "Synthetic line"
    assert len(resolved) == 1
    assert resolved[0].template["id"] == "line.overhead"


def test_manual_future_override_is_explicit_and_does_not_use_extracted_future_count(tmp_path):
    rows = _basic_rows() + [
        _row("a4", "GIS", "Bays", "Future", "8"),
    ]
    source = _write_extraction(tmp_path / "synthetic.json", rows)
    initial = tmp_path / "initial"
    run_adapter(source, initial)
    review_path = initial / "review-input.json"
    review = json.loads(review_path.read_text(encoding="utf-8"))
    assert not [bay for bay in review["bays"] if bay["id"].startswith("future-")]
    review["manual_overrides"]["future_bays"] = {
        "value": 2,
        "accepted": True,
        "source": "manual",
    }
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")

    rerun = tmp_path / "rerun"
    result = run_adapter(source, rerun, review_input_path=review_path)
    assert result["exit_code"] == 2
    future = [bay for bay in json.loads(result["review_input"].read_text())["bays"] if bay["id"].startswith("future-")]
    assert [bay["id"] for bay in future] == ["future-bay-001", "future-bay-002"]
    assert all(bay["type"] is None and bay["accepted"] is False for bay in future)


def test_stale_review_hash_warns_and_existing_output_is_never_overwritten(tmp_path):
    source = _write_extraction(tmp_path / "synthetic.json", _basic_rows())
    initial = tmp_path / "initial"
    run_adapter(source, initial)
    review_path = initial / "review-input.json"
    review = json.loads(review_path.read_text(encoding="utf-8"))
    review["source_sha256"] = "0" * 64
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")
    edited_bytes = review_path.read_bytes()

    output = tmp_path / "new-output"
    result = run_adapter(source, output, review_input_path=review_path)
    assert any("different extraction file" in warning for warning in result["warnings"])
    assert review_path.read_bytes() == edited_bytes
    assert json.loads((output / "review-report.json").read_text())["review_input"]["hash_matches"] is False

    with pytest.raises(AdapterError, match="new or empty"):
        run_adapter(source, output, review_input_path=review_path)
    assert review_path.read_bytes() == edited_bytes


def test_adapter_quantity_helpers_fall_back_without_openpyxl():
    code = r'''
import builtins
original = builtins.__import__
def blocked(name, *args, **kwargs):
    if name == "openpyxl" or name.startswith("openpyxl."):
        raise ModuleNotFoundError("blocked for adapter test", name="openpyxl")
    return original(name, *args, **kwargs)
builtins.__import__ = blocked
from cad.adapter import _planner_quantity_helpers
parse_int, interpreted = _planner_quantity_helpers()
assert parse_int("4 bays") == 4
assert interpreted("2 Main + 1 Spare Equipped") == (3, True)
'''
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_template_set_proposals_are_unaccepted_and_gis_requires_double_busbar(tmp_path):
    double_source = _write_extraction(
        tmp_path / "double.json",
        [_row("arr", "GIS", "Type", "Arrangement", "Double Busbar")],
    )
    double_output = tmp_path / "double-output"
    run_adapter(double_source, double_output)
    double_review = json.loads((double_output / "review-input.json").read_text())
    assert double_review["template_set"] == {
        "value": "gis-double-bus-draft",
        "accepted": False,
    }
    gis = double_review["voltage_levels"][0]
    assert gis["template_set"] == {
        "value": "gis-double-bus-draft",
        "accepted": False,
    }

    single_source = _write_extraction(
        tmp_path / "single.json",
        [_row("arr", "GIS", "Type", "Arrangement", "Single Busbar")],
    )
    single_output = tmp_path / "single-output"
    run_adapter(single_source, single_output)
    single_review = json.loads((single_output / "review-input.json").read_text())
    assert single_review["template_set"]["value"] is None
    assert single_review["voltage_levels"][0]["template_set"]["value"] is None


def test_unique_transformer_ratio_proposes_existing_levels_without_creating_levels(tmp_path):
    source = _write_extraction(
        tmp_path / "ratio.json",
        [
            _row("gis-arr", "GIS", "Type", "Arrangement", "Double Busbar"),
            _row("gis-bus", "GIS", "Bus", "No.", "2"),
            _row("swgr-bus", "SWGR", "Bus", "No.", "1"),
            _row(
                "ratio",
                "Power Transformer",
                "Rating",
                "Voltage",
                "230/33 kV",
            ),
        ],
    )
    output = tmp_path / "ratio-output"
    run_adapter(source, output)
    review = json.loads((output / "review-input.json").read_text())
    assert [level["id"] for level in review["voltage_levels"]] == [
        "vl-gis",
        "vl-outgoing",
    ]
    gis = next(level for level in review["voltage_levels"] if level["id"] == "vl-gis")
    outgoing = next(
        level for level in review["voltage_levels"] if level["id"] == "vl-outgoing"
    )
    assert gis["kv"] == pytest.approx(230)
    assert outgoing["kv"] == pytest.approx(33)
    assert gis["kv_proposal"]["source_rows"] == ["ratio"]
    assert outgoing["kv_proposal"]["source_rows"] == ["ratio"]
    assert review["transformer_voltage_candidates"] == []


def test_two_pass_quantity_override_adds_stubs_preserves_edits_and_reports_conflict(
    tmp_path,
):
    source = _write_extraction(
        tmp_path / "override.json",
        [
            _row("arr", "GIS", "Type", "Arrangement", "Double Busbar"),
            _row("line-count", "GIS", "Bays", "OHL Feeder", "2"),
        ],
    )
    first = tmp_path / "first"
    run_adapter(source, first)
    review_path = first / "review-input.json"
    review = json.loads(review_path.read_text())
    review["manual_overrides"]["bay_quantities"] = [
        {
            "voltage_level_id": "vl-gis",
            "type": "line",
            "medium": "overhead",
            "value": 3,
            "proposed_status": "in_service",
            "source": "manual",
            "accepted": True,
        }
    ]
    review["bays"][0]["name"] = "Preserve this edit"
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")

    second = tmp_path / "second"
    second_result = run_adapter(source, second, review_input_path=review_path)
    second_review = json.loads(second_result["review_input"].read_text())
    lines = [
        bay for bay in second_review["bays"]
        if bay.get("type") == "line" and bay.get("medium") == "overhead"
    ]
    assert [bay["id"] for bay in lines] == [
        "line-overhead-bay-001",
        "line-overhead-bay-002",
        "line-overhead-bay-003",
    ]
    assert lines[0]["name"] == "Preserve this edit"
    assert all(not bay["accepted"] for bay in lines)
    assert all(not bay["bus_connections"] for bay in lines)

    second_review["bays"][2]["name"] = "Edited third stub"
    second_review["bays"][2]["bus_connections"] = ["bb-gis-01:S1"]
    second_review["manual_overrides"]["bay_quantities"][0]["value"] = 1
    second_review_path = second / "review-input.json"
    second_review_path.write_text(json.dumps(second_review, indent=2), encoding="utf-8")

    third = tmp_path / "third"
    third_result = run_adapter(source, third, review_input_path=second_review_path)
    third_review = json.loads(third_result["review_input"].read_text())
    remaining = [bay["id"] for bay in third_review["bays"]]
    assert "line-overhead-bay-001" in remaining
    assert "line-overhead-bay-002" not in remaining
    assert "line-overhead-bay-003" in remaining
    assert any("edited stub would be removed" in item["issue"] for item in
               json.loads(third_result["review_report"].read_text())["unresolved_quantities"])


def test_cli_review_cycle_resolves_ambiguous_cable_quantity_and_writes_valid_model(
    tmp_path, capsys
):
    source = _write_extraction(
        tmp_path / "ambiguous-cable.json",
        [
            _row("arrangement", "GIS", "Type", "Arrangement", "Double Busbar"),
            _row(
                "nominal-kv",
                "GIS",
                "Nominal Voltage",
                "System",
                "230 kV",
                evidence="Nominal system voltage is 230 kV.",
            ),
            _row(
                "cable-count",
                "GIS",
                "Bays",
                "Cable Feeder",
                "2 + 1 intertie + spare",
            ),
        ],
    )
    initial = tmp_path / "initial"
    assert main([str(source), "--out", str(initial)]) == 2
    capsys.readouterr()

    review_path = initial / "review-input.json"
    review = json.loads(review_path.read_text(encoding="utf-8"))
    review["template_set"] = {
        "value": "gis-double-bus-draft",
        "accepted": True,
    }
    level = next(
        item for item in review["voltage_levels"] if item["id"] == "vl-gis"
    )
    level["accepted"] = True
    for busbar in level["busbars"]:
        busbar["sections"] = 1
    override = {
        "voltage_level_id": "vl-gis",
        "type": "line",
        "medium": "cable",
        "value": 2,
        "proposed_status": "in_service",
        "source": "manual",
        "accepted": True,
    }
    review["manual_overrides"]["bay_quantities"] = [override]
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")

    generated_stubs = tmp_path / "generated-stubs"
    assert main(
        [
            str(source),
            "--out",
            str(generated_stubs),
            "--review-input",
            str(review_path),
        ]
    ) == 2
    capsys.readouterr()

    stubs_path = generated_stubs / "review-input.json"
    stubs_review = json.loads(stubs_path.read_text(encoding="utf-8"))
    assert [bay["id"] for bay in stubs_review["bays"]] == [
        "line-cable-bay-001",
        "line-cable-bay-002",
    ]
    stubs_report = json.loads(
        (generated_stubs / "review-report.json").read_text(encoding="utf-8")
    )
    ambiguous = next(
        item
        for item in stubs_report["unresolved_quantities"]
        if item["field"] == "GIS/Bays/Cable Feeder"
    )
    assert ambiguous["raw_value"] == "2 + 1 intertie + spare"
    assert ambiguous["blocking"] is False
    assert ambiguous["override"]["value"] == 2
    assert ambiguous["override"]["created_stubs"] == 2
    assert not any(
        "GIS/Bays/Cable Feeder" in field
        for field in stubs_report["missing_fields"]
    )
    stubs_review["template_set"]["accepted"] = True
    level = next(
        item for item in stubs_review["voltage_levels"] if item["id"] == "vl-gis"
    )
    level["accepted"] = True
    for busbar in level["busbars"]:
        busbar["sections"] = 1
    for bay in stubs_review["bays"]:
        bay["template_id"] = "line.cable"
        bay["bus_connections"] = ["bb-gis-01:S1"]
        bay["accepted"] = True
    stubs_path.write_text(json.dumps(stubs_review, indent=2), encoding="utf-8")

    accepted_output = tmp_path / "accepted"
    assert main(
        [
            str(source),
            "--out",
            str(accepted_output),
            "--review-input",
            str(stubs_path),
        ]
    ) == 0
    capsys.readouterr()

    report = json.loads(
        (accepted_output / "review-report.json").read_text(encoding="utf-8")
    )
    unresolved = next(
        item
        for item in report["unresolved_quantities"]
        if item["field"] == "GIS/Bays/Cable Feeder"
    )
    assert unresolved["raw_value"] == "2 + 1 intertie + spare"
    assert unresolved["blocking"] is False
    assert unresolved["override"]["value"] == 2
    assert unresolved["override"]["accepted"] is True
    assert unresolved["override"]["created_stubs"] == 2
    assert unresolved["resolution"] == "accepted manual quantity override"

    model_path = accepted_output / "station_model.json"
    model = load_station_model(model_path)
    assert len(model["voltage_levels"][0]["bays"]) == 2
    assert {bay["template_id"] for bay in model["voltage_levels"][0]["bays"]} == {
        "line.cable"
    }
    assert len(resolve_station_templates(model, model_path)) == 2


@pytest.mark.parametrize(
    ("accepted", "medium", "value", "should_resolve"),
    [
        (True, "cable", 0, True),
        (False, "cable", 2, False),
        (True, "overhead", 2, False),
    ],
)
def test_ambiguous_quantity_override_resolution_requires_matching_acceptance(
    tmp_path, accepted, medium, value, should_resolve
):
    source = _write_extraction(
        tmp_path / "ambiguous-cable.json",
        [
            _row("arrangement", "GIS", "Type", "Arrangement", "Double Busbar"),
            _row("cable-count", "GIS", "Bays", "Cable Feeder", "2 + 1 intertie + spare"),
        ],
    )
    initial = tmp_path / "initial"
    run_adapter(source, initial)
    review_path = initial / "review-input.json"
    review = json.loads(review_path.read_text(encoding="utf-8"))
    review["manual_overrides"]["bay_quantities"] = [
        {
            "voltage_level_id": "vl-gis",
            "type": "line",
            "medium": medium,
            "value": value,
            "proposed_status": "in_service",
            "source": "manual",
            "accepted": accepted,
        }
    ]
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")

    second = tmp_path / "second"
    result = run_adapter(source, second, review_input_path=review_path)
    report = json.loads(result["review_report"].read_text(encoding="utf-8"))
    unresolved = next(
        item
        for item in report["unresolved_quantities"]
        if item["field"] == "GIS/Bays/Cable Feeder"
    )
    assert unresolved["raw_value"] == "2 + 1 intertie + spare"
    assert unresolved["blocking"] is (not should_resolve)
    assert ("override" in unresolved) is should_resolve


def test_hand_added_busbar_is_preserved_without_extraction_stub_warning(
    tmp_path, capsys
):
    source = _write_extraction(
        tmp_path / "manual-busbar.json",
        [
            _row(
                "nominal-kv",
                "GIS",
                "Nominal Voltage",
                "System",
                "230 kV",
                evidence="Nominal system voltage is 230 kV.",
            )
        ],
    )
    initial = tmp_path / "initial"
    assert main([str(source), "--out", str(initial)]) == 2
    capsys.readouterr()

    review_path = initial / "review-input.json"
    review = json.loads(review_path.read_text(encoding="utf-8"))
    review["template_set"] = {
        "value": "gis-double-bus-draft",
        "accepted": True,
    }
    level = next(
        item for item in review["voltage_levels"] if item["id"] == "vl-gis"
    )
    level.update(
        {
            "arrangement": "single_busbar",
            "accepted": True,
            "template_set": {
                "value": "gis-double-bus-draft",
                "accepted": True,
            },
            "busbars": [
                {
                    "id": "bb-gis-manual",
                    "name": "Manual busbar",
                    "sections": 1,
                    "accepted": True,
                }
            ],
        }
    )
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")

    accepted_output = tmp_path / "accepted"
    assert main(
        [
            str(source),
            "--out",
            str(accepted_output),
            "--review-input",
            str(review_path),
        ]
    ) == 0
    capsys.readouterr()
    report = json.loads(
        (accepted_output / "review-report.json").read_text(encoding="utf-8")
    )
    assert not any(
        "edited item no longer matches an extraction stub" in warning
        for warning in report["warnings"]
    )
    model = load_station_model(accepted_output / "station_model.json")
    assert model["voltage_levels"][0]["busbars"][0]["name"] == "Manual busbar"


def test_swgr_future_feeder_requires_override_and_reports_raw_value_and_control(
    tmp_path,
):
    source = _write_extraction(
        tmp_path / "future.json",
        [
            _row("bus-count", "SWGR", "Bus", "No.", "1"),
            _row("future", "SWGR", "Future Feeder", "No.", "4"),
        ],
    )
    first = tmp_path / "first"
    run_adapter(source, first)
    review_path = first / "review-input.json"
    review = json.loads(review_path.read_text())
    assert not [
        bay for bay in review["bays"]
        if bay.get("proposed_status") == "future"
    ]
    unresolved = next(
        item for item in review["unresolved_quantities"]
        if item["field"] == "SWGR/Future Feeder"
    )
    assert unresolved["raw_value"] == "4"
    assert "override_key" in unresolved

    review["manual_overrides"]["bay_quantities"] = [
        {
            "voltage_level_id": "vl-outgoing",
            "type": "outgoing",
            "value": 2,
            "proposed_status": "future",
            "source": "manual",
            "accepted": True,
        }
    ]
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")
    second = tmp_path / "second"
    result = run_adapter(source, second, review_input_path=review_path)
    second_review = json.loads(result["review_input"].read_text())
    future = [
        bay for bay in second_review["bays"]
        if bay.get("proposed_status") == "future"
    ]
    assert [bay["id"] for bay in future] == [
        "outgoing-future-bay-001",
        "outgoing-future-bay-002",
    ]
    unresolved = next(
        item for item in second_review["unresolved_quantities"]
        if item["field"] == "SWGR/Future Feeder"
    )
    assert unresolved["raw_value"] == "4"
    assert unresolved["override"]["value"] == 2
    assert unresolved["override"]["created_stubs"] == 2
    assert all(not bay["accepted"] for bay in future)


def test_all_missing_review_values_are_reported_before_items_are_accepted(
    tmp_path,
    capsys,
):
    source = _write_extraction(
        tmp_path / "missing.json",
        [
            _row("arr", "GIS", "Type", "Arrangement", "UNRESOLVED"),
            _row("bus", "GIS", "Bus", "No.", "1"),
            _row("line", "GIS", "Bays", "OHL Feeder", "1"),
            _row("link", "GIS", "Bays", "Bus Section", "1"),
            _row("transformer", "Power Transformer", "No.", "Main", "1"),
        ],
    )
    initial = tmp_path / "initial"
    run_adapter(source, initial)
    review_path = initial / "review-input.json"
    review = json.loads(review_path.read_text())
    level = review["voltage_levels"][0]
    level["arrangement"] = "single_busbar"
    level["busbars"][0]["sections"] = []
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")

    output = tmp_path / "checked"
    exit_code = main(
        [
            str(source),
            "--review-input",
            str(review_path),
            "--out",
            str(output),
        ]
    )
    captured = capsys.readouterr()
    report = json.loads((output / "review-report.json").read_text())
    missing = "\n".join(report["missing_fields"])
    assert exit_code == 2
    assert "review_input.template_set.value" in missing
    assert "review_input.voltage_levels[0].kv" in missing
    assert "review_input.voltage_levels[0].busbars[0].sections" in missing
    assert "review_input.bays[0].bus_connections" in missing
    assert "review_input.section_links[0].type" in missing
    assert "review_input.section_links[0].from" in missing
    assert "review_input.section_links[0].to" in missing
    assert "review_input.transformers[0].hv" in missing
    assert "review_input.transformers[0].lv" in missing
    assert "INCOMPLETE:" in captured.err
    assert "Voltage level vl-gis:" in captured.err
    assert "Transformer transformer-main-001:" in captured.err


def test_unresolved_spare_and_future_rows_are_warnings_not_missing_fields(tmp_path):
    source = _write_extraction(
        tmp_path / "optional-quantities.json",
        [
            _row("gis-arr", "GIS", "Type", "Arrangement", "Double Busbar"),
            _row("gis-bus", "GIS", "Bus", "No.", "2"),
            _row(
                "gis-kv",
                "GIS",
                "Nominal Voltage",
                "System",
                "230 kV",
                evidence="Nominal system voltage is 230 kV.",
            ),
            _row("cable", "GIS", "Bays", "Cable Feeder", "1"),
            _row(
                "spare",
                "GIS",
                "Bays",
                "Spare Equipped",
                "UNRESOLVED",
                status="UNRESOLVED",
            ),
            _row("swgr-bus", "SWGR", "Bus", "No.", "1"),
            _row(
                "swgr-kv",
                "SWGR",
                "Nominal Voltage",
                "System",
                "33 kV",
                evidence="Nominal system voltage is 33 kV.",
            ),
            _row("future", "SWGR", "Future Feeder", "No.", "NA"),
        ],
    )
    output = tmp_path / "output"
    result = run_adapter(source, output)
    report = json.loads(result["review_report"].read_text())
    unresolved = report["unresolved_quantities"]
    assert any(item.get("field") == "GIS/Bays/Spare Equipped" for item in unresolved)
    assert any(
        item.get("field") == "SWGR/Future Feeder"
        and item.get("raw_value") == "NA"
        and item.get("blocking") is False
        for item in unresolved
    )
    missing = "\n".join(report["missing_fields"])
    assert "Spare Equipped" not in missing
    assert "SWGR/Future Feeder" not in missing


def test_mixed_template_sets_and_placeholder_bays_end_to_end(tmp_path):
    source = _write_extraction(
        tmp_path / "mixed.json",
        [
            _row("gis-arr", "GIS", "Type", "Arrangement", "Double Busbar"),
            _row(
                "gis-kv",
                "GIS",
                "Nominal Voltage",
                "System",
                "230 kV",
                evidence="Nominal system voltage is 230 kV.",
            ),
            _row("gis-line", "GIS", "Bays", "OHL Feeder", "1"),
            _row("swgr-bus", "SWGR", "Bus", "No.", "1"),
            _row(
                "swgr-kv",
                "SWGR",
                "Nominal Voltage",
                "System",
                "33 kV",
                evidence="Nominal system voltage is 33 kV.",
            ),
            _row("statcom", "SWGR", "STATCOM Feeder", "No.", "1"),
            _row("station-service", "SWGR", "Aux Transformer Feeder", "No.", "1"),
        ],
    )
    initial = tmp_path / "initial"
    run_adapter(source, initial)
    review_path = initial / "review-input.json"
    review = json.loads(review_path.read_text())
    assert review["template_set"]["value"] == "gis-double-bus-draft"
    assert all(not level["accepted"] for level in review["voltage_levels"])
    outgoing = next(
        level for level in review["voltage_levels"] if level["id"] == "vl-outgoing"
    )
    assert outgoing["template_set"]["value"] == "outgoing-switchgear-draft"
    assert all(not bay["accepted"] for bay in review["bays"])
    assert {bay["type"] for bay in review["bays"]} == {
        "line",
        "statcom",
        "station_service",
    }

    review["template_set"]["accepted"] = True
    for level in review["voltage_levels"]:
        level["accepted"] = True
        for busbar in level["busbars"]:
            busbar["sections"] = 1
    for bay in review["bays"]:
        bay["accepted"] = True
        busbar = next(
            item
            for item in next(
                level for level in review["voltage_levels"]
                if level["id"] == bay["voltage_level_id"]
            )["busbars"]
        )
        bay["bus_connections"] = [f"{busbar['id']}:S1"]
    review_path.write_text(json.dumps(review, indent=2), encoding="utf-8")

    output = tmp_path / "accepted"
    result = run_adapter(source, output, review_input_path=review_path)
    assert result["exit_code"] == 0, result["missing_fields"]
    model = load_station_model(result["station_model"])
    assert model["template_set"] == "gis-double-bus-draft"
    outgoing_model = next(
        level for level in model["voltage_levels"] if level["id"] == "vl-outgoing"
    )
    assert outgoing_model["template_set"] == "outgoing-switchgear-draft"
    resolved = resolve_station_templates(model, result["station_model"])
    assert {item.template["bay_type"] for item in resolved} == {
        "line",
        "statcom",
        "station_service",
    }
