# Extraction results adapter

The adapter consumes an existing `extraction_results.json` with
`schema_version: 3`. It does not start, import, or modify the extraction
pipeline. Partial row sets are supported:

```powershell
python -m cad.adapter path\to\extraction_results.json --out path\to\adapter-output
```

`--out` must be a new or empty directory. The adapter never overwrites files.
For each review pass, use the prior `review-input.json` and a different output
directory:

```powershell
python -m cad.adapter path\to\extraction_results.json `
  --review-input path\to\adapter-output\review-input.json `
  --out path\to\reviewed-output
```

The output contains `project-profile.json`, `review-input.json`,
`review-report.json`, and either:

- `station_model.json` when review values are accepted, the model validates,
  and every selected template resolves; or
- `station_model.incomplete.json` while required fields or review conflicts
  remain. The drawing validator does not accept this incomplete file.

Exit code `0` means ready for draft drawing, `2` means review is incomplete,
and `1` reports invalid input or output setup. Console diagnostics group
missing fields by voltage level, bay, section link, and transformer and include
a short count summary. The JSON report has the same grouped diagnostics plus
`unresolved_quantities` and warnings. `NA`/`UNRESOLVED` spare and future rows
are warnings, not required-field failures.

## Review input and acceptance

All generated values and stubs start unaccepted. Set an item's `accepted` to
`true`, or use the matching `accept_groups` entry, only after review. Group
keys include `template_set`, `voltage_levels`, `bays`, `section_links`,
`transformers`, and `project_profile`. A populated proposal is not an accepted
value.

The station has one default `template_set`; a voltage level may override it.
The adapter proposes `gis-double-bus-draft` only for a GIS level explicitly
identified as `double_busbar`. An unambiguous SWGR/outgoing level can propose
`outgoing-switchgear-draft`. If both are clear, the GIS set is the station
default and the outgoing level carries its own override. GIS levels with any
other or unknown arrangement keep their template set TBD. Both the station
selection and any level override remain unaccepted.

Template IDs are proposed only when exactly one template in the selected or
proposed set matches the bay type and medium. Section-link templates are
proposed only after a link type is supplied. These suggestions do not accept
the item or infer its connections.

Bay, transformer, and busbar names may be `null` or a reviewer-supplied string.
Busbar `sections` can be edited as a positive count; the adapter expands a
count of `3` to section IDs `S1`, `S2`, and `S3`. A section-link quantity is
not a section count, and the adapter never fills section counts from links.
Connections may use the compact form `"bb-gis-01:S1"` or the explicit object
form `{"busbar_id":"bb-gis-01","section_id":"S1"}`. Both are explicit user
input; the adapter does not assign a bay to a section.

Example review edits:

```json
{
  "template_set": {"value":"gis-double-bus-draft","accepted":true},
  "voltage_levels": [
    {
      "id":"vl-gis",
      "kv":230,
      "arrangement":"double_busbar",
      "busbars":[
        {"id":"bb-gis-01","name":"Main A","sections":2},
        {"id":"bb-gis-02","name":"Main B","sections":2}
      ],
      "accepted":true
    }
  ],
  "bays": [
    {
      "id":"line-overhead-bay-001",
      "name":"Line A",
      "type":"line",
      "medium":"overhead",
      "voltage_level_id":"vl-gis",
      "template_id":"line.overhead",
      "bus_connections":["bb-gis-01:S1"],
      "accepted":true
    }
  ]
}
```

## Quantity overrides and round-tripping

Unambiguous extracted active quantities create unaccepted stubs with stable
IDs. Ambiguous quantities remain unresolved. Manual quantity overrides are
entries in `manual_overrides.bay_quantities`, scoped by voltage level, bay type,
and (for line bays) medium. An accepted override replaces that extracted
quantity on that level; it does not add a second set of stubs. New stubs are
included in the next output `review-input.json` so their names, connections,
templates, and acceptance can be reviewed in a following pass.

For example, this is a manual proposal and does not create stubs until
`accepted` is changed to `true`:

```json
{
  "manual_overrides": {
    "bay_quantities": [
      {
        "voltage_level_id":"vl-gis",
        "type":"line",
        "medium":"cable",
        "value":3,
        "proposed_status":"in_service",
        "source":"manual",
        "accepted":false
      }
    ]
  }
}
```

Future outgoing feeders use the same structure with `type: "outgoing"` and
`proposed_status: "future"`. A SWGR `Future Feeder` extraction row is kept in
`unresolved_quantities` with its raw value and, when accepted, the override
that created the stubs. The extracted future value never creates stubs by
itself. Legacy `manual_overrides.future_bays` remains supported for generic
future-bay stubs that still need a user-selected type and topology.

When a later override would remove a stub that was edited or accepted, the
adapter keeps that stub and reports a blocking conflict. It never silently
deletes a reviewed stub. To resolve the conflict, explicitly remove the
unwanted item from the review input or revise the override, then run into a
new output directory. Review edits and IDs are preserved across passes. If
the extraction hash changed, the adapter warns and preserves the supplied
review file's edits.

The adapter reuses `cad.gis_planner.py` quantity parsing and equipped-spare
logic. An unknown spare value does not create spare stubs; it is reported as a
warning. Ambiguous strings such as `2 + 1 intertie + spare` remain unresolved
unless a matching level/type/medium quantity override is explicitly accepted.
When it resolves an ambiguous row, the report retains the extraction's raw
value and records the accepted override as non-blocking; unaccepted or
non-matching overrides do not clear it.

## Voltage and transformer review

Nominal `kv` is populated only from an explicitly labelled nominal/system
voltage whose extracted value agrees with the evidence quote. Equipment-rated
voltage is never used as nominal `kv`.

A transformer ratio does not create voltage levels. Only when exactly one
ratio is present and the review has exactly one GIS/HV and one outgoing/LV
level are the high and low values proposed on those existing levels. The
`kv_proposal` records the source row and unconfirmed status. Otherwise the
ratio is kept only in `transformer_voltage_candidates`. Neither case pairs
transformer bays.

Transformer `hv` and `lv` ends use an explicit `voltage_level_id` plus the ID
of the corresponding `transformer_hv` or `transformer_lv` bay. For example,
this is a synthetic review shape; the IDs must identify actual reviewed bays:

```json
{
  "transformers": [
    {
      "id":"T1",
      "name":"Synthetic transformer",
      "hv":{
        "voltage_level_id":"vl-gis",
        "bay_id":"transformer-hv-bay-001"
      },
      "lv":{
        "voltage_level_id":"vl-outgoing",
        "bay_id":"transformer-lv-bay-001"
      },
      "accepted":false
    }
  ]
}
```

The adapter never chooses section-link type/endpoints, bay connections, or
transformer ends. The report lists each missing requirement even while its
item is unaccepted.

## DRAFT placeholder bays

The outgoing template set contains generic DRAFT placeholders for `statcom`
and `station_service`. Each has a bus-connected wire stub and a labelled
dashed box on `SLD_TBD`; neither template draws switching, measuring, or
protection devices. The box is explicitly marked as details TBD. A template
set without the requested bay template fails with a catalog lookup error
rather than silently substituting another symbol or template.

Generate or regenerate all editable template preview DXFs with:

```powershell
python -m cad.bay_templates
```

The previews are written under `assets\bay_templates\previews\` by default.
They are generated/ignored files; the source of truth is the JSON template
set. The statcom and station-service previews contain the connected stubs and
dashed TBD boxes for visual review.

## Current field mapping

Matching uses extraction row `section`, `component`, and `parameter`.
`EVIDENCE_QUOTE_MATCHED_REVIEW_REQUIRED` and
`MANUAL_IMPORT_REVIEW_REQUIRED` are importable; their distinct source status
and evidence provenance remain visible in the report. Imported values are
unconfirmed.

| Extraction field | Review/model destination |
|---|---|
| `GIS / Type / Arrangement` | GIS arrangement and unaccepted busbar proposals |
| Explicit GIS nominal/system voltage | GIS level `kv` |
| Explicit SWGR nominal/system voltage | outgoing level `kv` |
| `GIS / Bays / OHL Feeder` | `line` / `overhead` stubs |
| `GIS / Bays / Cable Feeder` | `line` / `cable` stubs; equipped-spare handling |
| `GIS / Bays / Transformer Feeder` | `transformer_hv` stubs |
| `GIS / Bays / Bus Coupler` | `bus_coupler` stubs |
| GIS/SWGR bus-section quantity | section-link stubs only; type and endpoints TBD |
| `GIS / Bays / Bus VT Module` | `bus_vt` stubs |
| `SWGR / Transformer Incomer / No.` | `transformer_lv` stubs |
| `SWGR / Outgoing Feeder / No.` | outgoing cable stubs |
| `SWGR / Future Feeder` | unresolved raw quantity; future stubs require a manual override |
| `SWGR / STATCOM Feeder / No.` | `statcom` placeholder stubs |
| `SWGR / Aux Transformer Feeder / No.` | `station_service` placeholder stubs |
| `Power Transformer / No. / Main`, `Future`, `Spare` | transformer stubs; HV/LV ends remain TBD |
| `Power Transformer / Rating / Voltage` | existing level proposals only for a unique ratio and unique GIS/outgoing levels; otherwise candidates |

Other fields remain unmatched rather than being assigned without a unique
mapping. Per-core CT specifications are not aggregated into template
`core_count` slots, and equipment ratings are not assigned to individual
bays. No project-specific station names or real station data are included.
