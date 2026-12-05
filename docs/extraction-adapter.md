# Extraction results adapter

The adapter consumes an existing `extraction_results.json` with
`schema_version: 3`. It does not import, start, or modify the extraction
pipeline. Partial row sets are supported:

```powershell
python -m cad.adapter path\to\extraction_results.json --out path\to\adapter-output
```

`--out` must be a new or empty directory. The adapter never overwrites files.
To apply edits, pass the previous run's review file and select a different
empty output directory:

```powershell
python -m cad.adapter path\to\extraction_results.json `
  --review-input path\to\adapter-output\review-input.json `
  --out path\to\reviewed-output
```

The adapter writes:

- `station_model.json` only when the accepted review data validates and all
  selected bay templates resolve.
- `station_model.incomplete.json` otherwise. It is intentionally not accepted
  by the drawing validator.
- `project-profile.json`, `review-input.json`, and `review-report.json`.

Exit code `0` means the model is ready for draft drawing; `2` means required
fields remain incomplete; `1` reports invalid input or output configuration.
The report lists each missing field by path. If an edited review file's stored
SHA-256 differs from the current extraction file, the adapter warns and records
the mismatch; it preserves the supplied review file unchanged.

## Review input

The JSON has short top-level groups and one compact object per bay/link/
transformer, so common edits are one line per item. Set an item's `accepted`
to `true`, or accept every item in a group through `accept_groups`. Keep
unresolved values as `null`/`"TBD"`; do not accept guesses. The group acceptance
keys are `template_set`, `voltage_levels`, `bays`, `section_links`,
`transformers`, and `project_profile`.

For example, after checking the synthetic values below, the user can fill the
bus section and connection, choose a template set/template, and explicitly
accept them:

```json
{
  "template_set": {"value":"gis-double-bus-draft","accepted":true},
  "voltage_levels": [
    {"id":"vl-gis","kv":123.4,"arrangement":"single_busbar","busbars":[{"id":"bb-gis-01","sections":[{"id":"section-1"}]}],"accepted":true}
  ],
  "bays": [
    {"id":"line-overhead-bay-001","type":"line","medium":"overhead","voltage_level_id":"vl-gis","template_id":"line.overhead","bus_connections":[{"busbar_id":"bb-gis-01","section_id":"section-1"}],"accepted":true}
  ]
}
```

Bay stubs are generated only from unambiguous quantities. IDs are stable by
category and ordinal. Stubs and imported values begin unconfirmed. A reviewer
must choose the voltage level and template, provide bus-section endpoints, and
accept the relevant item or group. Section-link stubs have no type or
endpoints; transformer stubs have no HV/LV pairing. The adapter never fills
these fields. Remove rejected stubs from the editable file.

The `manual_overrides.future_bays` value is the manual future-bay override. It
is ignored until its `accepted` flag is true, must be an integer from 0 to 200,
and creates future bay stubs whose type and topology still need review.
Extraction-supplied future quantities are reported but are not used as drawing
counts. Ambiguous values such as `2 + 1 intertie + spare` produce no stubs and
remain in `unresolved_quantities`.

Transformer voltage ratios such as `123.4/47 kV` create separate unconfirmed
HV/LV voltage-level candidates. They do not pair transformer bays. Nominal
`kv` is populated only from an explicitly labelled nominal/system-voltage
value whose extracted number agrees with its evidence quote. Equipment rated
voltage (for example a GIS class rating) is never treated as nominal voltage.
The `SWGR` section is associated with the outgoing-side voltage level, but it
does not determine its voltage or topology.

To supply a project-profile slot, add it under `project_profile.values` in the
review file. Each value uses the profile format and also needs an `accepted`
flag in the review input:

```json
{
  "project_profile": {
    "values": {
      "gis-double-bus-draft": {
        "line.overhead": {
          "ct_inner.core_count": {
            "value": 4,
            "source": {"kind":"manual"},
            "status":"unconfirmed",
            "accepted":true
          }
        }
      }
    }
  }
}
```

`EVIDENCE_QUOTE_MATCHED_REVIEW_REQUIRED` and
`MANUAL_IMPORT_REVIEW_REQUIRED` are both importable. Their original status is
preserved in the report: evidence-matched data retains its quote provenance,
while hand-imported data is identified as manual and is not described as a
verbatim quote. Every imported value remains unconfirmed unless the reviewer
confirms it in the project profile.

## Current field mapping

Matching uses the extraction row's section, component, and parameter. Values
with other statuses, `NA`, `UNRESOLVED`, or missing values remain TBD.

| Extraction field | Review/model destination |
|---|---|
| `GIS / Type / Arrangement` | GIS voltage-level arrangement and exact busbar stubs for single/double arrangements |
| Explicit `GIS / ... / Nominal Voltage` or `System Voltage` | GIS voltage-level `kv` |
| Explicit `SWGR / ... / Nominal Voltage` or `System Voltage` | Outgoing-side voltage-level `kv` |
| `GIS / Bays / OHL Feeder` | `line` / `overhead` bay stubs |
| `GIS / Bays / Cable Feeder` | `line` / `cable` bay stubs; uses the planner's equipped-spare rule |
| `GIS / Bays / Transformer Feeder` | `transformer_hv` bay stubs |
| `GIS / Bays / Bus Coupler` | `bus_coupler` bay stubs |
| `GIS / Bays / Bus Section`, `SWGR / Bus Section / No.` | Section-link stubs; type and endpoints remain TBD |
| `GIS / Bays / Bus VT Module` | `bus_vt` bay stubs |
| `SWGR / Transformer Incomer / No.` | `transformer_lv` bay stubs |
| `SWGR / Outgoing Feeder / No.` | `outgoing` bay stubs |
| `SWGR / STATCOM Feeder / No.`, `SWGR / Aux Transformer Feeder / No.` | `statcom` and `station_service` stubs; no approved template is implied |
| `Power Transformer / No. / Main`, `Future`, `Spare` | Transformer stubs; no HV/LV pairing |
| `Power Transformer / Rating / Voltage` | Separate unconfirmed voltage candidates only when it is an explicit `X/Y kV` ratio |

Other fields are listed as unmatched in the report rather than assigned to a
bay or profile slot without a unique correspondence. In particular, per-core
CT specifications are not converted into aggregate template `core_count`
values, and equipment ratings are not assigned to individual bays. Current
template slots without a lossless extraction-field match can be entered in the
editable project-profile group.

## Deliberately unresolved information

The current extraction contract does not establish exact voltage-level
associations for every row, busbar section counts, bay-to-section assignments,
section-link type/endpoints, or transformer HV/LV pairings. It also does not
provide a universal template set selection or unique per-bay equipment ratings.
These are explicit review fields, not adapter defaults. No station names or
project-specific examples are stored in the repository.
