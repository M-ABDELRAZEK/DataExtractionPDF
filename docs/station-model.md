# Station model format

`station_model.json` is the hand-editable, extraction-independent input to the
SLD drawing pipeline. The current schema version is `2`; schema v1 remains
accepted. All dimensions used by the eventual drawing are in millimetres. This
model records project topology and explicit template selection, while device
chains remain in the separate DRAFT template assets.

## Structure

- `schema_version`: required integer, currently `2` (`1` is accepted for
  compatibility).
- `name`: optional station title. An omitted or empty display name is reported
  as `TBD`; it is never filled from a filename or inferred.
- `template_set`: optional default named bay-template set. It is required for
  drawing; a voltage-level `template_set` may override it.
- `project_profile`: optional path to the project profile JSON, relative to
  `station_model.json`. It is required for drawing.
- `voltage_levels`: required array. Every item has a unique `id`, a positive
  `kv`, explicit `busbars` and `bays`. `arrangement` is optional while
  validating partial models, but required for drawing; it must match the
  explicit busbar count (`single_busbar` = 1, `double_busbar` = 2,
  `multiple_busbar` = 3 or more). It is never inferred. `section_links` is
  optional; when omitted, it means no section links are declared.
- `busbars`: each busbar has an `id` and one or more explicitly identified
  `sections`. A section is addressed by its containing busbar and its `id`.
- `section_links`: each entry has a `type` of `breaker` or `disconnector` and
  explicit `from` and `to` busbar/section endpoints. It must join adjacent,
  distinct sections of the same busbar, in the order listed in `sections`;
  skipping a section is invalid. An optional `template_id` selects its device
  chain and is required for drawing.
- `bays`: each bay has an `id`, a model-supported `type`, and explicit
  `bus_connections`. All non-coupler bays require one or more endpoints, with
  each endpoint on a different busbar. This allows line and feeder bays to
  select from double or triple busbars while preserving only the connections
  actually written in the model. A `bus_coupler` requires exactly two
  endpoints on different busbars. `template_id` selects the bay's data
  template and is required for drawing; `overrides` optionally supplies
  project-specific slot values.
- `status`: optional bay field: `in_service`, `spare`, or `future`. Omission
  means `in_service`.
- `medium`: optional line-bay field: `overhead` or `cable`. If omitted or
  explicitly `null`, it remains unresolved and is reported as `TBD`.
- `transformers`: optional array; omission means no transformers are declared.
  Each transformer names one
  HV and one LV end using a voltage-level ID and a bay ID. Each referenced bay
  must have the matching transformer bay type; HV must be at a higher voltage
  than LV.
- `ratings`: optional mappings on levels, bays, and transformers. A rating
  value can be numeric, text, or `null`. Missing or `null` values remain
  unresolved and are reported as `TBD`; they do not block model validation.

IDs are references, not human-readable labels. Optional `name` fields are
display labels; missing names are reported as `TBD`. Missing bus-section
assignments, invalid endpoint references, or missing transformer ends are
blocking validation errors. The validator does not create assignments,
section links, or transformer connections.

The model accepts `line`, `transformer_hv`, `transformer_lv`, `bus_coupler`,
`outgoing`, `statcom`, `station_service`, and `bus_vt`. `statcom` and
`station_service` currently have no approved template and fail clearly when
selected for drawing. Unknown model types fail with their JSON field path.
Template definitions are under [docs/bay-templates.md](bay-templates.md) and
remain separate engineering data; they are not inferred from the reference
project.

## Examples

- [`examples/station-small.json`](../examples/station-small.json): one 33 kV
  busbar section and two bays.
- [`examples/station-multilevel.json`](../examples/station-multilevel.json):
  two voltage levels, multiple busbars and sections, explicit section links,
  multiple bus couplers, two transformers, and outgoing bays.
- [`examples/station-double-bus.json`](../examples/station-double-bus.json):
  double busbars with explicit feeder connections to both bars, adjacent
  section links of both supported types, two couplers, and spare/future bays.

All examples are synthetic and marked DRAFT. Their ratings are intentionally
unresolved; no topology in them should be treated as a project fact.

## Validation from Python

```python
from cad.station_model import load_station_model, unresolved_fields

model = load_station_model("examples/station-small.json")
for item in unresolved_fields(model):
    print(item)
```

`load_station_model` raises `StationModelError` with field paths for invalid
JSON structures or topology. The returned in-memory model applies the
`transformers`, `section_links`, and bay `status` defaults; omitted line
`medium` is represented as `TBD`. The source JSON file is not modified.

Validate a file directly from the repository root:

```powershell
python -m cad.station_model examples/station-double-bus.json
```

The command prints `VALID` and unresolved `TBD` fields on success. Invalid JSON
or topology prints the field-path errors without a traceback and exits nonzero.

## Layout and routing

Run the standalone layout stage without extraction or an API:

```powershell
python -m cad.layout examples/station-multilevel.json --out output/layout
```

It writes versioned `layout.json`, `layout-preview.svg`, and
`layout-report.json`. The layout stage sorts voltage levels by nominal kV,
preserves declared busbar/section and bay order, uses only explicit
`bus_connections`, and supports bays whose connections are on non-aligned
sections across busbars. It places each transformer once and routes both
explicit ends. Duplicate section links across the same adjacent-section gap
are rejected by the layout stage; the station-model validator by itself only
checks each link's endpoint validity.

See [docs/layout.md](layout.md) for the layout rules, output fields, built-in
geometry checks, and supported scope. Tests use synthetic stations including
multiple couplers, two transformers, three voltage levels, misaligned
sections, and 40 or more bays.
