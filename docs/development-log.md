# Engineering Development Log (Graduation Book Source)

This log records technical milestones, architecture decisions, trade-offs, implementation changes, and verification results during ongoing development of the **PTS to SLD Data Extractor** and its **CAD SLD generation pipeline**. Each entry is structured to map directly into the project's graduation book chapter.

## Entry Template

- **Problem & Objective**: What engineering problem or gap was addressed.
- **Design Decisions & Trade-offs**: Alternatives considered, chosen approach, and constraints.
- **Implementation & Files Changed**: Modules, data schemas, CLI/GUI changes.
- **Verification**: Exact commands run, outputs/test counts, and manual checks (e.g., AutoCAD).
- **Limitations & Next Steps**: Remaining gaps or follow-up tasks.

---

## 2026-12-13 — Entry 01: Baseline Audit & Isolated Collaboration Workflow

### Problem & Objective
Before modifying the codebase or continuing CAD development across two collaborators (`M-ABDELRAZEK/DataExtractionPDF` and `MoAli-sec`), we needed to:
1. Establish an accurate baseline of the existing PTS extraction and CAD subsystems.
2. Isolate experimental work from the clean `master` working copy (`D:\Codes\DataExtractionPDF`) so unverified changes never affect the main folder or branch.
3. Introduce a versioned, team-visible engineering log in `docs/`.

### Baseline Architecture Observed (Commit `534de5e`)
The repository currently contains two primary subsystems:

1. **PTS PDF → Markdown → Groq AI → Excel Pipeline (`core/`, `gui/`, `utils/`)**
   - `gui/main_window.py` & `gui/settings_panel.py`: `customtkinter` desktop application orchestrating extraction and legacy CAD draft assembly.
   - `core/pdf_processor.py` & `core/markdown_sections.py`: PyMuPDF-first extraction (`pdfplumber` fallback, optional local Tesseract OCR) converting PDFs into section-oriented Markdown tagged with physical PDF page numbers (`<!-- PDF_PAGE: N -->`).
   - `core/template_contract.py` & `core/sld_template_extractor.py`: Fixed 174-row SLD Excel contract (`assets/Extracted Sheet Tempelate.xlsx`) and page-authority classifier (`MAIN_SOW` > `PROJECT_APPENDIX` > `DATA_SCHEDULE` > `GENERIC_SPEC`).
   - `core/remote_ends.py`: Parses `Source Substation (Remote Ends)` headings (`B.1`, `B.2`, ...) for names and order without inferring bay quantities.
   - `core/pipeline.py`, `core/groq_extractor.py`, & `core/groq_windows_transport.ps1`: Batched Groq Cloud extraction with strict anti-hallucination validation (allowed physical pages, verbatim quote substring check, component-proximity check), atomic checkpoints, SHA-256 request caching, rate-limit backoff, and PowerShell HTTPS fallback on corporate proxies.

2. **CAD SLD Subsystem (`cad/`) — Two Coexisting Tracks**
   - **Track 1 (Legacy, GUI-wired)**: `cad/gis_planner.py`, `cad/bay_layout.py`, `cad/geometry.py`, and `cad/autocad_backend.py` map GIS bay counts from `extraction_results.json` to pre-drawn `HYUNDAI` `.dwg` blocks (`assets/cad/VERTICES.xlsx`) and insert an unconnected symbol draft into AutoCAD via `pywin32` COM (`SLD Drawing Template 0.1.dwt`).
   - **Track 2 (New 6-Stage Data-Driven DXF Pipeline, CLI-only)**:
     - Stage 1 — `cad/station_model.py`: Schema v2 `station_model.json` topology validator.
     - Stage 2 — `cad/symbol_library.py`: Compiles SVG+JSON symbol sets (`assets/symbols/legend`, `draft-switchgear`) in `1:1 mm` into `symbol-library.dxf` with XDATA connection ports (`SLD_CONNECTION`).
     - Stage 3 — `cad/bay_templates.py` & `cad/template_geometry.py`: Data-driven JSON device chains (`assets/bay_templates/`) and `project-profile.json` slot provenance (`SLD_TBD` placeholders).
     - Stage 4 — `cad/layout.py`: Deterministic orthogonal layout and routing engine outputting `layout.json` (v2), `layout-preview.svg`, and `layout-report.json` with strict geometric/quality checks.
     - Stage 5 — `cad/draw.py`: `ezdxf`-based A1 DXF writer applying standardized `SLD_*` layers, `SLD_DASHED` for spare/future bays, locked paper-space viewport, and `PROJECT_TITLE` updates.
     - Stage 6 — `cad/adapter.py`: Iterative human-in-the-loop converter from `extraction_results.json` (v3) to `review-input.json`, `project-profile.json`, and `station_model.json`.

### Identified Baseline Gaps & Open Development Scope
- **GUI integration gap**: `gui/main_window.py` still triggers only Track 1 (`cad.gis_planner` / `cad.autocad_backend`), leaving the Track 2 pipeline (`cad.adapter`, `cad.layout`, `cad.draw`) CLI-only.
- **Missing default DXF template path**: `cad/draw.py` defaults `--template-dxf` to `../test-data/template-export.dxf`, which is absent in the workspace (while `assets/cad/SLD Drawing Template 0.1.dwt` is present).
- **Incomplete engineering scope in Track 2**: `statcom` and `station_service` render as `SLD_TBD` placeholder boxes; three-winding transformers, transformer neutral/NER connections, direct transformer surge arresters, and non-busbar arrangements (`1.5-breaker`, `ring`, `mesh`, `transfer-bus`) are not yet modeled.
- **Adapter & DWG conversion gaps**: `cad/adapter.py` does not yet map per-bay ratings, per-core CT specifications, or `Other Typical SLD Components` rows into profile slots; Option A's final AutoCAD COM `drawing.dxf` → `.dwg` conversion (`docs/template-placement.md`) is not yet implemented.
- **Documentation drift & module size**: `README.md` still references `core/pipeline_v3.py` (actual: `core/pipeline.py`), omits `ezdxf` from its package list (present in `requirements.txt`), and describes DXF drawing as future work; `cad/layout.py` (~7,032 lines) and `cad/adapter.py` (~2,391 lines) are large single-file modules.
- **Environment readiness**: Active global Python (`3.15.3`) lacks `requirements.txt` packages and `pytest`; a dedicated local `venv/` is needed before running the test suite.

### Design Decisions & Trade-offs
- **Isolated `git worktree` vs. manual temp folder copies**: Created a sibling worktree at `D:\Codes\DataExtractionPDF-work` on branch `feature/cad-work` from `master` (`534de5e`). Unlike manual folder copies, `git worktree` shares Git history cleanly, preserves relative sibling path resolution (`..`), keeps `D:\Codes\DataExtractionPDF` untouched on `master`, and merges cleanly once changes are validated.
- **Log placement in `docs/` vs. `memory/`**: `.gitignore` excludes `memory/`, whereas `docs/` is version-controlled. Placing this log at `docs/development-log.md` ensures technical documentation stays synchronized across collaborators and Git history.

### Implementation & Files Changed
- Created branch `feature/cad-work` at commit `534de5e` via `git worktree add -b feature/cad-work D:\Codes\DataExtractionPDF-work master`.
- Added `docs/development-log.md`.

### Verification
- Verified `origin` (`https://github.com/M-ABDELRAZEK/DataExtractionPDF.git`) is in sync with local `master` (`0` behind / `0` ahead at `534de5e` via `git fetch origin --prune`).
- Verified `D:\Codes\DataExtractionPDF-work` reports clean `feature/cad-work` worktree status.
- Python dependency installation and `pytest` execution are pending in the next step.

### Next Steps
1. Commit and push `feature/cad-work` to `origin` to verify GitHub write permissions and credential flow.
2. Create a local Python `venv/` (gitignored by `venv/`), install `requirements.txt` + `pytest`, and run baseline tests across `tests/`.
