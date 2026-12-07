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
  preserves model order except where paired transformer alignment requires a
  different slot order; any such reordering and its reason are reported.
- Bay slot spacing is computed from the actual generated template extents plus
  drawing clearance. The target bay pitch is 8 breaker heights, with a ±30%
  band. Double-busbar spacing targets 1.3 breaker heights, bay height targets
  25 breaker heights, and the voltage-level gap targets 55 breaker heights.
  Each target is derived from the real breaker symbol bounds. A target is
  increased only when device, label, connection, or routing bounds require it;
  actual spacing, fit-required spacing, and growth are recorded in
  `positions.bay_slot_spacing`, `positions.busbar_spacing`, and
  `positions.bay_height_spacing` and `positions.level_gap_spacing`. Bay height
  measures from a declared bus connection to the remote end of the bay
  conductor. Section widths reserve the full occupied extent around the
  section center, including when transformer alignment makes a bay group
  asymmetric.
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
  and unique orthogonal wire crossings. Length is the sum of segment lengths.
  The enforced footprint-envelope empty-space ratio is one minus the union
  area of each device/bay's complete footprint (symbols, labels, and owned
  wires) divided by the full drawing-bounds area. A separate
  `symbol_text_empty_space_ratio` reports the symbol-and-text-only diagnostic.
  Crossings count intersections in the interiors of perpendicular wire
  segments.
- Quality checks enforce no more than two bends per transformer connection,
  zero bends when paired HV/LV bays occupy the same section column, and a
  footprint-envelope empty-space ratio of at most 0.85. Each bay's total
  owned wire length is capped at 100 breaker heights. This generous ceiling
  accommodates selector banks and connections across misaligned busbar
  sections, while rejecting long accidental detours; it is a layout sanity
  bound, not an electrical design limit. The checks also enforce the
  ±30% spacing bands unless the report documents a larger geometry-fit
  requirement.
- The report includes drawing bounds, the fit factor into a usable sheet area,
  the nearest standard scale that fits, and the smallest text's resulting
  paper height. Defaults are 654 × 558 mm; override them with
  `--usable-width-mm` and `--usable-height-mm`. A warning is emitted when the
  smallest text would be below 2.0 mm on paper. Geometry remains at full size
  in millimetres; applying the paper scale is deferred to the DXF writer.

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
bay order, shared sections, the dense double-busbar regression topology with
one, two, and three couplers, and 200 fixed-seed synthetic stations in
`tests/test_layout.py`. Every corpus model must pass geometry and the same
quality limits; unsupported geometry must report a field-specific error.

Template sets are DRAFT engineering data, not approved defaults. The drawing
stage does not determine bay-to-section assignments, section-link types,
transformer pairing, ratings, or connections; these must already be present in
the model.
