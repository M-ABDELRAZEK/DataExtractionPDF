import json
import subprocess
import sys
from pathlib import Path

import pytest

from cad.adapter import AdapterError, run_adapter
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
    level["busbars"][0]["sections"] = [{"id": "section-1", "name": "Section 1"}]
    bay = review["bays"][0]
    bay.update(
        {
            "template_id": "line.overhead",
            "bus_connections": [
                {"busbar_id": level["busbars"][0]["id"], "section_id": "section-1"}
            ],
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
