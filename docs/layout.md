# Station layout and routing

`python -m cad.layout` is the extraction-independent Phase 4 layout stage. It
reads a validated `station_model.json`, resolves its selected bay templates and
project profile, then creates a deterministic, orthogonal layout. It does not
read PDFs, call an API, write DXF/DWG, or integrate with the GUI.

All coordinates and dimensions are millimetres. `layout.json` uses schema
version `1`; the generated SVG is a visual preview, and `layout-report.json`
records the geometry checks performed on every run. Example:

```powershell
python -m cad.layout examples/station-multilevel.json --out output/layout
```

The output directory contains:

- `layout.json`: voltage-level and section positions, busbars, device placements
  with block names and named connection points, transformer placements,
  orthogonal wire segments, junctions, labels, and model counts.
- `layout-preview.svg`: rendered drawing preview.
- `layout-report.json`: pass/fail status, summary, errors, check results, and
  any layout reordering, plus quality metrics.

The CLI validates the input model and resolves every template before layout.
Missing or unsupported template data is reported with the relevant model field;
it is never replaced with an inferred topology. If geometry validation fails,
the command exits nonzero and includes the report path and failed checks.

## Layout rules

- Voltage levels are ordered by nominal `kv`, highest first. Busbars follow
  their model order; sections are placed left to right in their declared order
  and aligned across busbars where possible.
- Bays stay in model order within their anchored section. The current layout
  does not reorder bays; the report records this as unchanged.
- Bay slot spacing is computed from the actual generated template extents plus
  drawing clearance; the chosen spacing is recorded in
  `positions.bay_slot_spacing_mm`. Section widths reserve enough room for those
  slots rather than assuming a fixed bay pitch.
- Each bay uses only its declared `bus_connections`. Selector-bank templates
  create one selector for each declared connection. Bays connected to
  differently indexed sections on different busbars retain those connections;
  section alignment does not create or remove a connection.
- Transformer bays face toward their paired voltage level. Other feeder bays
  face away from the adjacent level. Each transformer is inserted once, using
  the separate transformer template and explicit HV/LV terminal mapping. Its
  two sides are connected to the remote ends of the corresponding bays. Each
  transformer uses a separate column offset from its bay conductors; its HV
  and LV routes use distinct tracks in the inter-level gap. The gap grows with
  the number of transformers, and route channels leave the bay zone only where
  both the channel and its departure are clear of devices and labels.
- Bus couplers and section links occupy the busbar zone. A second section link
  assigned to the same adjacent-section gap is rejected. Their labels reserve
  space outside the link geometry. Couplers are placed clear of existing
  symbols, labels, and conductors; each bus connection gets its own clear
  orthogonal route track.
- Wires are orthogonal. Crossings without a junction remain separate;
  connection dots are emitted only for declared bus connections and template
  tap points. Collinear overlapping wires are rejected.
- Spare and future bays keep their model-derived slots and use dashed device
  geometry and wires. TBD template details remain on the `SLD_TBD` layer.
- Labels use `name`, falling back to the model `id`. Every layout is marked
  `DRAFT`.

The layout engine consumes the existing template sets and shared
`cad.template_geometry` builder. Template previews and station layouts
therefore use the same device geometry; station-specific arrangements do not
belong in the Python layout code.

## Geometry checks

`layout-report.json` includes checks for:

- Every declared bay, section-link, and transformer connection reaching its
  exact named device terminal after final coordinates are assigned.
- Every wire endpoint touching a device terminal, tap, bus, or labelled
  external end.
- Every device terminal and tap having a connected wire, and every tap having
  a filled-dot marker.
- Device counts matching the resolved templates and model entity counts.
- No unexpected junctions, collinear wire overlaps, device/device overlaps,
  device/text overlaps, wire/device overlaps, or wire/text overlaps.
- The report includes total wire length, bends for each HV/LV transformer
  connection, maximum horizontal transformer-to-bay offset, empty-space ratio,
  and unique orthogonal wire crossings. Length is the sum of segment lengths;
  empty space is one minus the union area of device and text bounding boxes
  divided by the full drawing-bounds area; crossings count intersections in
  the interiors of perpendicular wire segments.
- Quality checks require finite, non-negative wire length and transformer
  offsets, an empty-space ratio in `[0, 1]`, non-negative crossing counts, and
  no more than three bends on any transformer connection route.

For wire/device checks, routed segments are tested against every device, even
when the route belongs to the same bay. A declared connection may reach a
device only at its named terminal. Inline conductor segments generated as part
of the template geometry are identified separately from routed segments; these
are the electrical conductor drawn through inline symbols such as CTs.

The SVG page is sized from the rendered drawing bounds, not a fixed A4 sheet.
The SVG and JSON are deterministic for the same model, profile, template data,
and symbol assets. Synthetic scenarios for one busbar, multi-section double
busbars with multiple couplers, misaligned section indices, two and three
voltage levels, no transformers, and at least 40 bays are covered by
`tests/test_layout.py`.

If a geometry check fails, the command still writes `layout.json`,
`layout-preview.svg`, and `layout-report.json`, then exits nonzero. Use
`--debug-draw` to explicitly mark the report as a diagnostic drawing; it also
retains all three files and preserves the nonzero exit status.

## Scope and limitations

This phase stops at layout JSON and SVG. DXF writing, DWG conversion, title
blocks, and GUI integration are separate phases. Single, double, and multiple
busbar arrangements are supported when their topology is explicitly represented
in the station model. Unsupported arrangements such as 1.5-breaker, ring,
mesh, and transfer-bus must not be approximated; model validation or template
resolution will fail rather than inventing connections.

Transformer routing also covers two, three, and four transformers, reversed
bay order, shared sections, and 200 fixed-seed synthetic stations in
`tests/test_layout.py`.

Template sets are DRAFT engineering data, not approved defaults. The drawing
stage does not determine bay-to-section assignments, section-link types,
transformer pairing, ratings, or connections; these must already be present in
the model.
