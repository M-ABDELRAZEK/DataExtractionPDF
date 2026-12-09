# Station layout and routing

`python -m cad.layout` is the extraction-independent Phase 4 layout stage. It
reads a validated `station_model.json`, resolves its selected bay templates and
project profile, then creates a deterministic, orthogonal layout. It does not
read PDFs, call an API, write DXF/DWG, or integrate with the GUI.

All coordinates and dimensions are millimetres. `layout.json` uses schema
version `2`; the generated SVG is a visual preview, and `layout-report.json`
records the geometry checks performed on every run. Example:

```powershell
python -m cad.layout examples/station-multilevel.json --out output/layout
python -m cad.layout examples/station-multilevel.json --out output/layout --scale auto
python -m cad.layout examples/station-multilevel.json --out output/layout --sheet-fit report
```

`--scale` accepts `auto` (the default) or a standard `1:n` scale through 1:10.
Auto selects the largest fitting scale, but never reduces beyond 1:10. If the
drawing does not fit at 1:10, layout fails with
`sheet is too small for this station`; explicit scales beyond 1:10 are rejected.
`--text-height-paper-mm` sets paper text height (default 2.0 mm; minimum 2.0 mm),
and `--label-max-chars` sets the wrap width (default 10). Auto fails with
`sheet is too small for this station` if no supported scale fits. Explicit
scales are also limited to the supported list through 1:10 and fail if the
drawing does not fit at the requested scale. The breaker size is reported, with
a warning below 4 mm; text below 2 mm remains a hard failure. Symbols remain
at full model size.

`--sheet-fit enforce|report` controls only the sheet-fit check and defaults to
`enforce`, preserving the existing behavior. In `report` mode a sheet-fit
failure is a warning; all other layout checks remain strict. The report
includes the required paper size, usable area, shortfall in mm, and selected
layout scale. Layout scale selection and geometry are unchanged by this option.

The output directory contains:

- `layout.json`: voltage-level and section positions, busbars, device placements
  with block names and named connection points, transformer placements,
  orthogonal wire segments, junctions, labels, and model counts.
- `layout-preview.svg`: rendered drawing preview.
- `layout-report.json`: pass/fail status, summary, errors, check results, and
  any layout reordering, plus quality metrics.

Schema version 2 is additive: it retains all version 1 fields and does not
change layout geometry. `text_bounds` now includes DXF render metadata (entity
type, insertion point, layer, style, raw text, and applicable text formatting),
`junctions` includes each filled dot's radius, transformer records include their
rotation, and `template_entities` contains the template-only marker and outline
primitives not otherwise represented by device, wire, junction, or text
records. The JSON remains deterministic for identical inputs.

The CLI validates the input model and resolves every template before layout.
Missing or unsupported template data is reported with the relevant model field;
it is never replaced with an inferred topology. If geometry validation fails,
the command exits nonzero and includes the report path and failed checks.

## Layout rules

- Voltage levels are ordered by nominal `kv`, highest first. Busbars follow
  their model order; sections are placed left to right in their declared order
  and aligned across busbars where possible.
- Bays stay in model order within their anchored section except where paired
  transformer alignment requires a different slot order. If a section has one
  paired transformer bay, that bay is placed after the unpaired bays on both
  voltage levels; the unpaired bays retain their relative order. Any such
  reordering and its reason are reported. Sections with multiple paired
  transformer bays keep their existing order.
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
  section alignment does not create or remove a connection. With multiple
  busbar connections, the selector outputs form a compact fork: one vertical
  stem reaches a fork junction, and each selector branch has a short jog at
  that junction. The obsolete horizontal runs at selector outputs are removed;
  selector-to-busbar connectivity is rebuilt from the final coordinates.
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
  space outside the link geometry. Selector-bank feeder conductors are routed
  before couplers are placed, so coupler labels reserve clearance from those
  conductors as well as existing symbols and labels. Each bus connection gets
  its own clear orthogonal route track.
- Wires are orthogonal. Crossings without a junction remain separate;
  connection dots are emitted only for declared bus connections and template
  tap points. The sole un-dotted crossing exception is a vertical selector
  branch crossing a non-target busbar at 90 degrees; a dot at that crossing or
  any other wire crossing fails validation. Collinear overlapping wires are
  rejected.
- Spare and future bays keep their model-derived slots and use dashed device
  geometry and wires. TBD template details remain on the `SLD_TBD` layer.
- Station layouts show the wrapped bay `name`, falling back to its model `id`,
  and do not invent device tags from IDs or roles. `tagged_device_count` in
  the report records explicit tag fields present in resolved device records.
  Device-role captions are omitted by default except selector captions, which
  remain visible to identify each busbar branch; pass `--device-captions` to
  restore all device captions. Template previews keep their captions.
  Placeholder labels are shortened to `DETAILS TBD` in station layouts while
  their dashed TBD boxes remain.
- Every layout is marked `DRAFT`. Text heights are in paper millimetres and become model height by
  multiplying by the selected scale denominator. Label wrapping is applied
  before spacing is calculated, so a long model ID does not force an
  unnecessarily wide bay column. `positions.column_width_contributors` records
  the limiting symbol, selector branch, transformer track, coupler, or label
  for each section column.
  `positions.column_width_breakdown_mm` and the matching report metric give the
  total section-column width, bay count per voltage level, actual bay-slot pitch,
  and the largest single-bay horizontal envelope for symbols, selector-branch
  wires, device-role labels, and bay labels. Transformer-track width is the
  additional slot pitch required to preserve paired transformer alignment.
  Component envelopes are non-additive: they can occupy the same horizontal
  space, so they are not presented as a stacked sum of the column width.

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
  wires) divided by the unpadded content-bounds area. A separate
  `symbol_text_empty_space_ratio` reports the symbol-and-text-only diagnostic.
  Crossings count intersections in the interiors of perpendicular wire
  segments.
- Quality checks enforce no more than two bends per transformer connection,
  zero bends when paired HV/LV bays occupy the same section column, and a
  footprint-envelope empty-space ratio of at most 0.85. The report provides
  per-bay wire-length median, p90, and maximum in breaker-height units (`H`),
  both overall and by routing class. Every bay uses the geometry-based cap
  `55H + 1.25 × horizontal connection span in H`, plus the selector-fork path
  allowance where applicable. That allowance is the sum of vertical distances
  from declared bus points to the fork junction. The 55H ordinary budget
  retains about 15% margin over the supplied 47H real-model observation, while
  the added span term accounts for the required lateral run between declared
  bus connection points. This avoids fixed, section-width-dependent allowances
  for misaligned bays. The report includes each bay's span, fork allowance,
  cap, and actual/cap ratio. A deliberate detour beyond its calculated cap
  fails the quality check. Wire length includes the template conductor and
  routed bus/transformer connection, so these are layout-geometry limits, not
  electrical cable lengths.
  Across all 200 fixed-seed synthetic stations, every layout passed. Across
  903 bay routes, actual length had median 11.61H, p90 46.99H, and maximum
  115.31H. Ordinary routes had median 11.61H, p90 and maximum 46.99H; adjacent
  misaligned routes had median 80.03H, p90 88.50H, and maximum 95.18H; routes
  spanning non-adjacent sections had median 92.00H, p90 and maximum 115.31H.
  The overall actual/cap ratio had median 0.2111, p90 0.8544, and maximum
  0.8701. The ordinary and selector-bank class maxima were 0.8544, 0.8701, and
  0.8499 respectively. The 39 routes above 50H were selector-bank line bays:
  15 adjacent overhead, 15 adjacent cable, 2 non-adjacent overhead, and 7
  non-adjacent cable routes. Their extra length preserves declared connections
  to different section indices; the dynamic span term bounds those routes
  without altering topology or column order. No seed was unsupported.
  The same corpus had no field-specific unsupported selector routes after
  busbar connection targets were moved to clear points within their declared
  sections. The checks also enforce the
  ±30% spacing bands unless the report documents a larger geometry-fit
  requirement.
- `label_near_owner` measures the shortest gap between each label's bounds and
  its owner's geometry. The maximum permitted gap is one bay pitch for that
  owner level; the report lists each distance and the maximum observed value.
  Labels are placed in available positions around their owner rather than
  being shifted an unbounded distance to clear other text.
- `text_orientation` rejects mirrored text and text whose effective rotation
  is upside down; serialized text rotations are normalized to the readable
  range from -90° through 90°. This also keeps template text upright when its
  containing bay is rotated 180°.
- `drawing_bounds_include_labels` checks every station label and template-text
  extent against the drawing bounds and requires a margin on all four sides.
  The margin is the largest of 20 mm, twice the tallest model-space text, and
  1% of the content width or height. The SVG uses these same padded bounds, so
  rightmost labels are not clipped at the page edge.
- The report includes drawing bounds, selected scale, text and breaker symbol
heights on paper, drawing dimensions on paper, and longest-label text before
and after wrapping. Defaults are 654 × 558 mm;
  override them with `--usable-width-mm` and `--usable-height-mm`. If no scale
  fits, the layout fails and identifies up to three largest width contributors
  (or all columns when fewer than three exist), including their
  width-driving elements. Geometry and symbols remain at full size in
  millimetres; applying the paper scale is deferred to the DXF writer.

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
