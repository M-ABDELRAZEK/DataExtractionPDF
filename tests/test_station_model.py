import copy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from cad.station_model import (
    StationModelError,
    load_station_model,
    unresolved_fields,
    validate_station_model,
)


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "filename",
    ["station-small.json", "station-multilevel.json", "station-double-bus.json"],
)
def test_examples_validate_and_load(filename):
    model = load_station_model(ROOT / "examples" / filename)
    validate_station_model(model)


def test_multiple_sections_and_couplers_are_explicit_in_large_example():
    model = load_station_model(ROOT / "examples" / "station-multilevel.json")
    hv = model["voltage_levels"][0]
    assert len(hv["busbars"]) == 2
    assert all(len(busbar["sections"]) == 3 for busbar in hv["busbars"])
    assert sum(bay["type"] == "bus_coupler" for bay in hv["bays"]) == 2
    assert len(hv["section_links"]) == 4


def test_unknown_bay_type_has_field_path():
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["bays"][0]["type"] = "made_up_type"
    with pytest.raises(StationModelError, match=r"voltage_levels\[0\]\.bays\[0\]\.type.*unknown bay type"):
        validate_station_model(model)


@pytest.mark.parametrize("bay_type", ["statcom", "station_service", "bus_vt"])
def test_additional_bay_types_are_model_valid_without_template_claims(bay_type):
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["bays"][0]["type"] = bay_type
    validate_station_model(model)


def test_missing_bus_assignment_is_a_blocking_error():
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["bays"][0]["bus_connections"] = []
    with pytest.raises(StationModelError, match=r"bays\[0\]\.bus_connections.*at least one"):
        validate_station_model(model)


def test_missing_transformer_end_is_a_blocking_error():
    model = json.loads((ROOT / "examples" / "station-multilevel.json").read_text(encoding="utf-8"))
    model["transformers"][0]["hv"].pop("bay_id")
    with pytest.raises(StationModelError, match=r"transformers\[0\]\.hv\.bay_id"):
        validate_station_model(model)


def test_transformer_ends_must_reference_matching_hv_and_lv_bays():
    model = json.loads((ROOT / "examples" / "station-multilevel.json").read_text(encoding="utf-8"))
    model["transformers"][0]["hv"]["bay_id"] = "transformer-lv-1"
    with pytest.raises(StationModelError, match=r"transformers\[0\]\.hv\.bay_id.*expected a transformer_hv"):
        validate_station_model(model)


def test_voltage_levels_are_not_limited_to_a_fixed_set_of_values():
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["kv"] = 765
    validate_station_model(model)


def test_arrangement_is_optional_for_validation_but_checked_when_declared():
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    level = model["voltage_levels"][0]
    level.pop("arrangement")
    validate_station_model(model)

    level["arrangement"] = "double_busbar"
    with pytest.raises(StationModelError, match=r"arrangement: double_busbar requires exactly 2"):
        validate_station_model(model)


def test_legacy_schema_v1_remains_loadable():
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["schema_version"] = 1
    validate_station_model(model)


def test_bay_overrides_require_profile_value_provenance():
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["bays"][0]["overrides"] = {
        "ct_inner.core_count": {"value": 4, "status": "confirmed"}
    }
    with pytest.raises(StationModelError, match=r"overrides\.ct_inner\.core_count\.source"):
        validate_station_model(model)


def test_feeder_bay_can_connect_to_multiple_distinct_busbars_without_inference():
    model = load_station_model(ROOT / "examples" / "station-double-bus.json")
    bays = model["voltage_levels"][0]["bays"]
    feeders = [bay for bay in bays if bay["type"] in {"line", "outgoing"}]
    assert len(feeders) == 3
    assert all(len(bay["bus_connections"]) == 2 for bay in feeders)
    assert all(
        len({connection["busbar_id"] for connection in bay["bus_connections"]}) == 2
        for bay in feeders
    )
    assert all(len(bay["bus_connections"]) == 2 for bay in bays if bay["type"] == "bus_coupler")


def test_triple_busbar_feeder_connections_are_valid_when_explicit():
    model = json.loads((ROOT / "examples" / "station-double-bus.json").read_text(encoding="utf-8"))
    level = model["voltage_levels"][0]
    level["busbars"].append(
        {"id": "bb-c", "sections": [{"id": "c1"}, {"id": "c2"}]}
    )
    level["arrangement"] = "multiple_busbar"
    line = level["bays"][0]
    line["bus_connections"].append({"busbar_id": "bb-c", "section_id": "c1"})
    validate_station_model(model)
    assert len(line["bus_connections"]) == 3


def test_regular_bay_cannot_repeat_a_busbar_even_for_another_section():
    model = json.loads((ROOT / "examples" / "station-double-bus.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["bays"][0]["bus_connections"][1] = {
        "busbar_id": "bb-a",
        "section_id": "a2",
    }
    with pytest.raises(StationModelError, match=r"bus_connections: each connection must use a different busbar"):
        validate_station_model(model)


def test_bus_coupler_requires_two_different_busbars():
    model = json.loads((ROOT / "examples" / "station-double-bus.json").read_text(encoding="utf-8"))
    coupler = next(
        bay for bay in model["voltage_levels"][0]["bays"] if bay["type"] == "bus_coupler"
    )
    coupler["bus_connections"][1]["busbar_id"] = "bb-a"
    coupler["bus_connections"][1]["section_id"] = "a2"
    with pytest.raises(StationModelError, match=r"bus coupler.*different busbars"):
        validate_station_model(model)


def test_optional_transformers_and_section_links_default_to_empty(tmp_path):
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model.pop("transformers")
    model["voltage_levels"][0].pop("section_links")
    bay = model["voltage_levels"][0]["bays"][0]
    bay.pop("status", None)
    bay.pop("medium", None)
    temp_data_path = tmp_path / "station-model.json"
    temp_data_path.write_text(json.dumps(model), encoding="utf-8")
    loaded = load_station_model(temp_data_path)
    assert loaded["transformers"] == []
    assert loaded["voltage_levels"][0]["section_links"] == []
    assert loaded["voltage_levels"][0]["bays"][0]["status"] == "in_service"
    assert loaded["voltage_levels"][0]["bays"][0]["medium"] == "TBD"


@pytest.mark.parametrize(
    ("section_link_type", "should_validate"),
    [("breaker", True), ("disconnector", True), ("switch", False)],
)
def test_section_link_types_are_limited_to_supported_values(section_link_type, should_validate):
    model = json.loads((ROOT / "examples" / "station-double-bus.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["section_links"][0]["type"] = section_link_type
    if should_validate:
        validate_station_model(model)
    else:
        with pytest.raises(StationModelError, match=r"section_links\[0\]\.type"):
            validate_station_model(model)


def test_section_link_cannot_skip_a_section():
    model = json.loads((ROOT / "examples" / "station-multilevel.json").read_text(encoding="utf-8"))
    link = model["voltage_levels"][0]["section_links"][0]
    link["to"]["section_id"] = "a3"
    with pytest.raises(StationModelError, match=r"section_links\[0\].*cannot skip a section"):
        validate_station_model(model)


@pytest.mark.parametrize("status", ["in_service", "spare", "future"])
def test_bay_status_values_are_accepted(status):
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["bays"][0]["status"] = status
    validate_station_model(model)


def test_invalid_bay_status_is_rejected():
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["bays"][0]["status"] = "planned"
    with pytest.raises(StationModelError, match=r"bays\[0\]\.status"):
        validate_station_model(model)


@pytest.mark.parametrize("medium", ["overhead", "cable", None])
def test_line_medium_values_are_accepted_and_unknown_medium_is_tbd(medium):
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    line = model["voltage_levels"][0]["bays"][0]
    line["medium"] = medium
    validate_station_model(model)
    if medium is None:
        assert "$.voltage_levels[0].bays[0].medium: TBD" in unresolved_fields(model)


def test_invalid_line_medium_and_non_line_medium_are_rejected():
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    line = model["voltage_levels"][0]["bays"][0]
    line["medium"] = "underground"
    with pytest.raises(StationModelError, match=r"bays\[0\]\.medium"):
        validate_station_model(model)

    line.pop("medium")
    model["voltage_levels"][0]["bays"][1]["medium"] = "cable"
    with pytest.raises(StationModelError, match=r"bays\[1\]\.medium.*only valid for a line"):
        validate_station_model(model)


def test_tbd_ratings_and_missing_labels_are_non_blocking_and_reported():
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["bays"][0]["name"] = None
    model["voltage_levels"][0]["bays"][0]["ratings"]["In"] = None
    validate_station_model(model)
    pending = unresolved_fields(model)
    assert "$.voltage_levels[0].bays[0].name: TBD" in pending
    assert "$.voltage_levels[0].bays[0].ratings.In: TBD" in pending
    assert "$.voltage_levels[0].bays[0].medium: TBD" in pending


def test_section_link_cannot_cross_busbars_or_target_unknown_section():
    model = json.loads((ROOT / "examples" / "station-multilevel.json").read_text(encoding="utf-8"))
    link = model["voltage_levels"][0]["section_links"][0]
    link["to"]["busbar_id"] = "bb-b"
    with pytest.raises(StationModelError, match=r"section_links\[0\].*same busbar"):
        validate_station_model(model)


def test_unresolved_fields_does_not_change_model_data():
    model = load_station_model(ROOT / "examples" / "station-small.json")
    before = copy.deepcopy(model)
    unresolved_fields(model)
    assert model == before


def test_station_model_cli_prints_valid_and_tbd_without_traceback():
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "cad.station_model",
            str(ROOT / "examples" / "station-double-bus.json"),
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.startswith("VALID\nTBD:\n")
    assert "medium: TBD" in result.stdout
    assert "Traceback" not in result.stderr


def test_station_model_cli_reports_errors_and_returns_nonzero_without_traceback(tmp_path):
    model = json.loads((ROOT / "examples" / "station-small.json").read_text(encoding="utf-8"))
    model["voltage_levels"][0]["bays"][0]["bus_connections"] = []
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(model), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "cad.station_model", str(path)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode != 0
    assert "$.voltage_levels[0].bays[0].bus_connections" in result.stderr
    assert "TBD: unavailable" in result.stderr
    assert "Traceback" not in result.stderr


def test_station_model_cli_handles_invalid_utf8_without_traceback(tmp_path):
    path = tmp_path / "invalid-encoding.json"
    path.write_bytes(b"\xff")
    result = subprocess.run(
        [sys.executable, "-m", "cad.station_model", str(path)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode != 0
    assert "invalid UTF-8" in result.stderr
    assert "Traceback" not in result.stderr
