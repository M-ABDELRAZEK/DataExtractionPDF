# Template placement options for the future DXF writer

The layout engine should remain independent of AutoCAD. The drawing template
`assets/cad/SLD Drawing Template 0.1.dwt` is A1 landscape in millimetres and
has a free area of about 654 × 558 mm; its right-hand column is reserved for
the title block and legend.

## Option A: edit a DXF export with ezdxf, then convert with AutoCAD

Export the DWT to DXF in AutoCAD. Use ezdxf to load that DXF, add the model
content, create a paper-space viewport at the selected standard scale, and
fill the `PROJECT_TITLE` attribute. AutoCAD COM then only opens the completed
DXF and saves it as DWG.

This keeps model geometry, layout generation, scaling, and title-block
population in the deterministic DXF stage, leaving COM responsible only for
format conversion. The principal risk is preservation of template-specific
entities and behavior. The template contains three `OLE2FRAME` entities; an
AutoCAD-exported DXF was read, saved, and reopened with ezdxf and retained all
three entities. That confirms entity-count round-trip, not that every embedded
OLE payload or its rendered appearance survives. Verify the OLE frames and
title-block attribute in AutoCAD before adopting this path.

The source DWT has no model-space viewport. A paper-space viewport must
therefore be created explicitly; it must not be assumed to exist in the
exported template.

## Option B: instantiate the DWT through COM and insert the generated content

Use COM to create a drawing from the DWT, then transfer the generated model
content into that drawing, set up its paper-space viewport and standard scale,
and fill the title-block attribute. This may preserve AutoCAD's native
template content and OLE frames more faithfully.

The trade-off is that COM must perform substantially more than conversion:
opening the template, transferring entities or a generated block, reconciling
layers and units, creating the viewport, and setting attributes. Those steps
are more dependent on AutoCAD state and harder to test without AutoCAD; they
also require extra care not to affect drawings or sessions the user already
has open. The missing model-space viewport remains a gap to address in this
option as well.

## Recommendation and implementation status

Phase 5 implements the DXF-only portion of Option A: ezdxf loads the exported
template, writes the drawing and paper-space viewport, and fills
`PROJECT_TITLE`. The DXF round-trip preserves all three OLE frame entities by
count; their rendered appearance still needs manual verification in AutoCAD.

AutoCAD/COM conversion to DWG is not part of this phase. If the OLE payload or
another template feature is demonstrably damaged when opened in AutoCAD, revisit
Option B in a separate phase.
