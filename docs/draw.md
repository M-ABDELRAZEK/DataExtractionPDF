# DXF drawing writer

`cad.draw` runs the existing layout stage and writes a deterministic, model-space
DXF on an A1 template. It uses `ezdxf` only; it does not start AutoCAD, use
COM, or create a DWG.

```powershell
python -m cad.draw .\examples\station-multilevel.json --out .\out\drawing `
  --template-dxf ..\test-data\template-export.dxf `
  --project-title "Substation project" --scale auto --sheet-fit enforce
```

`--template-dxf` is optional and defaults to `..\test-data\template-export.dxf`
relative to the repository. The template is read-only. The writer preserves its
DXF version, paper layouts, and original entities, including the three
`OLE2FRAME` entities. It changes only the existing `PROJECT_TITLE` attribute;
it also adds the required layers, text style, linetype, model-space drawing
content, a custom paper-space viewport, and (when needed) status text. The
template export is AC1032 (AutoCAD 2018); lower DXF versions are rejected.

The viewport is centered in the A1 free area with a 5 mm inset on every side
(644 x 548 mm for the supplied template). Its view center is the center of the
complete drawing bounds, and its display is locked. The visible model bounds
are sized to contain the full drawing, including labels. If the requested
layout scale does not fit, the writer selects the smallest fitting denominator
from 1:10, 1:12.5, 1:15, 1:20, 1:25, and 1:50. This is marked as a preview and
`NOT FOR ISSUE`; it does not change model-space geometry or symbol/text sizes.
The report includes the viewport dimensions, visible model bounds, chosen
scale, and text height on paper. Text below 2.0 mm is a warning, not a failure.

`--project-title` replaces the template's `Project Title here` text and fills
the `PROJECT_TITLE` attribute. If omitted, the template title remains unchanged
and `project_title_filled` is `false`. Long titles are wrapped or horizontally
shrunk to fit the title cell; a paper-space static title is preferred over a
duplicate visible attribute. `--scale` accepts the layout stage's `auto` or
supported standard scales. The layout stage chooses the viewport scale in
normal fit mode. If `--sheet-fit report` allows a non-fitting layout, the model
remains full size and the viewport uses the smallest standard scale that fits
the drawing bounds and layout margin. The viewport and report flag that scale
as a preview. The drawing status is placed on separate lines in the title cell
and `draw-report.json` records its measured cell width and per-line width
estimates. All layout checks other than sheet fit remain strict.

If layout checks fail, no DXF is written by default. `--debug-draw` writes a
diagnostic DXF marked `DIAGNOSTIC DRAWING - NOT FOR ISSUE`; it still exits with
a failure status. After every write, the DXF is reopened and audited. A
validation failure is recorded in the report and returns a non-zero exit code.

The output folder contains:

- `layout\layout.json` and `layout\layout-report.json` from the existing layout
  stage.
- `drawing.dxf` when a drawing was written.
- `draw-report.json`, including layout and viewport scales, paper size and
  shortfall, unused title-block fields (by attribute tag and prompt), layer
  styles, template entity counts, validation counts, and manual verification
  steps.

The automated DXF tests generate a small synthetic A1 template. They do not
depend on or modify the external template export.

## Layers, colours, and line types

Only layers used by the output are added. Layer colours use AutoCAD indexed
colours (ACI); every `SLD_*` layer is ACI 7 (black on a white sheet and when
plotted). All model-space entities use BYLAYER color and linetype. Imported
symbol-block entities are normalized to BYBLOCK where needed so they inherit
the black SLD insertion color; template layers, colors, and logos are unchanged.
Lineweights are millimetres. Busbars are heavier than wires.

| Layer | ACI colour | Lineweight | Linetype |
| --- | ---: | ---: | --- |
| `SLD_BUSBARS` | 7 | 0.50 mm | Continuous |
| `SLD_WIRES` | 7 | 0.25 mm | Continuous |
| `SLD_TBD_DASHED_WIRES` | 7 | 0.25 mm | `SLD_DASHED` |
| `SLD_DEVICES` | 7 | 0.25 mm | Continuous |
| `SLD_TEXT` | 7 | 0.18 mm | Continuous |
| `SLD_TBD` | 7 | 0.25 mm | Continuous |
| `SLD_TBD_DASHED` | 7 | 0.25 mm | `SLD_DASHED` |
| `SLD_JUNCTIONS` | 7 | 0.25 mm | Continuous |
| `SLD_TAPS` | 7 | 0.25 mm | Continuous |
| `SLD_BUS` | 7 | 0.25 mm | Continuous |
| `SLD_EXTERNAL` | 7 | 0.25 mm | Continuous |
| `SLD_EXTERNAL_LABEL` | 7 | 0.18 mm | Continuous |
| `SLD_DEVICE_LABEL` | 7 | 0.18 mm | Continuous |
| `SLD_VIEWPORT` | 7 | 0.00 mm | Continuous, non-plotting |

Spare/future devices and their wires use the `SLD_DASHED` layer linetype, a
4 mm dash / 2 mm gap pattern. Entities remain BYLAYER. The DXF sets `LTSCALE=1`
and `PSLTSCALE=1`. `MSLTSCALE` is an AutoCAD system variable rather than a
supported DXF header variable, so the file does not override it; verify it is
`1` in AutoCAD before plotting.

## Verify in AutoCAD

1. Open `drawing.dxf` in AutoCAD and confirm it opens without errors.
2. Run `AUDIT`, accept the repair prompt if shown, and confirm zero errors.
3. Run `ZOOM`, then `E` (Extents), and inspect the complete drawing.
4. Confirm all three template logos are visible and unchanged.
5. Inspect the title block and confirm `PROJECT_TITLE` and any status marking.
   The report lists any other unfilled title-block fields by tag and prompt.
6. Confirm `MSLTSCALE` is `1`. Open Plot Preview with the A1 landscape page
   setup and check text readability, spare/future dash appearance, and that
   nothing is clipped. For a report-mode sheet-fit warning, confirm the
   displayed preview scale and `NOT FOR ISSUE` marking.
