# Symbol library

The drawing stage uses named symbol sets under `assets/symbols/`. The source
JSON is the single source of truth; neither the compiler nor the drawing-stage
loader reads symbols from `reference/`.

## Files and units

Each set has this layout:

```text
assets/symbols/<set-name>/
  source/                 # one JSON file per symbol
  symbol-library.dxf      # generated block definitions
```

The default set is `legend`. One SVG user unit is exactly **1 mm** in DXF
(`$INSUNITS=4`). The proposed layout snap grid is **1 mm**. Block-local
geometry and connection points are never rounded; any later snapping applies
only to the block insertion origin, keeping geometry and connection points
together.

## Generate and review

From the repository root, run:

```powershell
python -m cad.symbol_library
```

This compiles `assets/symbols/legend/source/` into
`assets/symbols/legend/symbol-library.dxf` and regenerates that generated
library in place. The command also writes a visual catalogue under
`output/symbol-library/`; catalogue filenames are versioned, never overwritten,
and printed by the command. Open the catalogue in AutoCAD to inspect the symbol
names and marked, named connection points.

Select another installed set by name:

```powershell
python -m cad.symbol_library --symbol-set vendor-a
```

The set must exist under `assets/symbols/vendor-a/`. The generated library is
the only existing file the command may replace. Catalogue files and user
drawings are never overwritten.

The drawing code loads a set with
`cad.symbol_library.load_symbol_library("legend")`; the companion
`connection_points_from_block()` reads the named millimetre points from the
block XDATA. This keeps block geometry and its connection-point metadata
together in the asset DXF.

## Add or edit a symbol set

1. Create `assets/symbols/<set-name>/source/`, using a name made of letters,
   digits, underscores, or hyphens.
2. Add one JSON file per symbol. Each file needs a unique DXF-safe `id`, a
   display `name`, a four-number `viewBox`, SVG markup, and one or more
   uniquely named `terminals` with finite `x` and `y` values. Terminal
   coordinates are authored in root SVG coordinates after group transforms.
3. Use SVG `line`, `path` (`M`, `L`, `A`, `Z`), `circle`, transformed `g`, and
   `text` elements. Unsupported elements, path commands, attributes,
   transforms, colors, or fonts fail with an explicit error. Compound filled
   paths are rejected rather than approximated incorrectly.
4. Generate the set with `python -m cad.symbol_library --symbol-set <set-name>`.
   Review its catalogue in AutoCAD and keep the JSON as the editable source.

The set loader reads the compiled DXF and validates its named connection
points against that set's source JSON. If the DXF is stale, regenerate it
before drawing.

The legend also contains three original, clearly marked DRAFT symbols added
for the bay-template previews: `legend-withdrawable-circuit-breaker`,
`legend-fuse`, and `legend-isolating-link`. They are separate from the ordinary
circuit breaker and disconnector symbols and are not engineer-approved.

## DXF styling

All block entities, including named connection-point `POINT`s, use layer `0`,
ByBlock color, and ByBlock lineweight so they follow the inserted reference's
layer and appearance. Layer `0` has a thin **0.25 mm** default lineweight.
Source dash patterns remain named DXF linetypes. Catalogue labels and point
markers use separate layers with layer-defined colors and lineweights.

SVG text uses native DXF `TEXT`. The font size is converted to cap height with
an Arial ratio of **0.72**; the source baseline, horizontal anchor, and group
rotation are preserved so centered labels remain centered.
