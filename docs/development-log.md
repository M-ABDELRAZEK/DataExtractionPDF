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

---

## 2026-12-13 — Entry 02: GitHub Sync Verification, Baseline Test Run, and Python 3.12 Migration

### Problem & Objective
1. Verify collaborator push access on branch `feature/cad-work` without touching `master`.
2. Establish a clean baseline of the existing automated test suite (`tests/`) prior to any edits.
3. Resolve Python 3.15 wheel incompatibilities blocking IBM Docling and ONNX-based OCR libraries.

### Design Decisions & Trade-offs
- **Single sandbox worktree (`D:\Codes\DataExtractionPDF-work`)**: Kept all virtual environment rebuilds and branch work inside one worktree rather than creating additional temporary folders to prevent folder sprawl.
- **Side-by-side Python 3.12.10 (`winget`)**: Dry-run checks on Python 3.15.3 failed (`scipy 1.18.0` lacked a `cp315-win_amd64` wheel and `onnxruntime` had no Python 3.15 distribution). Installing Python 3.12.10 alongside Python 3.15 enabled prebuilt wheels for all `requirements.txt` packages plus `docling 2.158.0` and `rapidocr-onnxruntime 1.4.4`.
- **Lightweight CPU PyTorch (`120.9 MB`) first**: Installed standard CPU PyTorch + CPU ONNXRuntime for fast initial accuracy benchmarking (avoiding a ~20-minute ~2.5 GB CUDA download before validating OCR accuracy); GPU (`GTX 1660 SUPER`, `6144 MiB`, driver `617.42`) CUDA PyTorch (`cu126`) remains a one-command drop-in swap inside `venv/` when ready for bulk runs.

### Implementation & Files Changed
- Pushed `feature/cad-work` (`1a2f118`) to `origin` (`https://github.com/M-ABDELRAZEK/DataExtractionPDF.git`).
- Installed Python 3.12.10 via `winget` and rebuilt gitignored `D:\Codes\DataExtractionPDF-work\venv`.
- Installed `requirements.txt`, `pytest 9.2.0`, `pywin32 312`, `docling 2.158.0`, and `rapidocr-onnxruntime 1.4.4`.
- Zero application source files or test files modified.

### Verification
- **GitHub push**: `git push -u origin feature/cad-work` exited `0`; `D:\Codes\DataExtractionPDF` remained clean on `master` (`534de5e`).
- **Baseline test suite (`pytest tests/ -v --tb=short`, pre-existing code at `534de5e`)**:
  - Result: **177 passed, 5 failed, 1 skipped, 4 xfailed** (187 collected items, 8m 21s).
  - Fully passing suites: `test_adapter.py` (17/17), `test_station_model.py` (38/38), `test_symbol_library.py` (20/20).
  - Pre-existing baseline failures:
    1. `tests/test_bay_templates.py::test_preview_entities_match_the_pre_refactor_geometry_signature` — outdated hardcoded `PREVIEW_GEOMETRY_SHA256` snapshot (functional preview checks passed).
    2. `tests/test_draw.py::test_wide_station_chooses_smallest_fitting_preview_scale` (`fits-at-12.5`, `fits-at-15`, `fits-at-25`) — current layout fits tighter than legacy test expectations (`<= 1:10` at 18 bays, `12.5` vs `15.0` at 22 bays, `20.0` vs `25.0` at 40 bays).
    3. `tests/test_layout.py::test_svg_page_uses_drawing_bounds_not_a4` — `699.80279 <= 699.8` (`0.00279 mm` SVG 1-decimal rounding mismatch).
  - `1 skipped`: `test_real_station_viewport_contains_full_drawing` (external `template-export.dxf` absent).
  - `4 xfailed`: documented layout edge cases in `test_layout.py`.
  - Coverage gap: `tests/` covers `cad/` only; `core/` and `gui/` currently have no unit tests.
- **Python 3.12 environment verification**: Verified clean imports for `docling`, `rapidocr_onnxruntime`, `pymupdf` (`2.2`), `ezdxf` (`1.4.5`), `openpyxl` (`3.1.5`), and `customtkinter` (`6.0.0`).

---

## 2026-12-13 — Entry 03: Watania PTS Scan Audit & Docling OCR Accuracy Benchmarks

### Problem & Objective
Evaluate whether vanilla IBM Docling (or enhanced local OCR) achieves zero-silent-error accuracy suitable for substation Single Line Diagram (SLD) and General Layout (GLO) engineering data on the real El-Watania 220/66/22 kV GIS PTS contract (`Watania CONTRACT SECTIONS.zip`), before modifying any extraction code.

### Document & Visual Audit (`D:\Codes\Watania CONTRACT SECTIONS.zip`)
- **100% scanned images**: All **20 PDFs (894 total pages)** contain `0` extractable digital text characters (`avg_chars=0`, `empty == pages`). Sample spec pages are `612 × 792 pt` tiled horizontal JPEG strips at `1184 px` width (~139 DPI); drawing pages (`Sec 17`) are PNG strips (`3520 px` width).
- **Existing OCR gap**: `core/pdf_processor.py` uses `page.get_textpage_ocr()` (Tesseract), which is not installed on this PC and loses table structure even when installed.
- **Document role findings (verified by visual PNG inspection)**:
  - `Sec 2 Specification schedule.pdf` (`2S-2..2S-4`, `2S-6 Particulars And Guarantee`): Contains the actual filled 3-voltage technical tables (`220 kV | 66 kV | 22 kV`), including `√3`, `≤`, `≥`, `5P30,CLX`, merged spanning cells, and a slightly faded right-hand `22 kV` column.
  - `Sec 16 technical guarantee schedule.pdf` (268 pages): Mostly blank tender bidder forms, scanned **rotated 90° counter-clockwise** inside `rotation=0` portrait PDF pages.
  - `Sec 17 Drawings.pdf` (20 pages): Scanned conceptual drawings (including General Layout proposal on p.7 and SLD proposal); standard text OCR cannot reliably extract schematic bay topology from raster drawings.
  - Double-sided blank divider sheets (`Sec 2` pp. 2, 4; `Sec 16` p. 6) contain spiral-binding punch strips along page margins that OCR occasionally misreads as `1 1 1 1`.

### Benchmark Experiments & Measured Accuracy
All tests ran read-only in scratch/memory on CPU (`AcceleratorOptions(num_threads=6, device="cpu")`, `TableFormerMode.ACCURATE`) without modifying repo code:

1. **Orientation handling on rotated landscape schedules (`Sec 16` pp. 7 & 10)**:
   - Vanilla Docling (`rotation=0` as stored in PDF): scrambled rows and columns sideways.
   - With `0/90/270` RapidOCR horizontal-text orientation pre-check: detected `90°` on both pages and produced clean upright Markdown tables (`4.14s/page` warm Docling; `3.62s/page` orientation probe).
2. **Cell-by-cell accuracy audit on dense 3-voltage tables (`Sec 2` pp. 10, 12, 14) vs. visual ground truth**:

| Ground-Truth Cell | `small @ 2x` (`20.91s/p`) | `medium @ 3x raw` (`47.78s/p`) | `medium @ 3x + autocontrast` (`18.34s/p`) |
|---|---|---|---|
| p.10 `1.5` Short-circuit duration (`1 \| 1 \| 3` sec) | `1 \| 1 \| (blank)` | `(blank) \| (blank) \| (blank)` | `(blank) \| 1 \| 3` |
| p.10 `1.9` Aux insulation (`2 \| 2 \| 2` kV) | `2 \| t \| 2` | `2 \| 2 \| 2` | `2 \| 2 \| 2` |
| p.12 `3.14` Rated break time (`≤50 \| ≤50 \| ≤70` ms) | `≤50 \| ≤50 \| ≤70` | `≤50 \| ≤50 \| ≤70` | `≤50 \| K50 \| ≤70` |
| p.12 `3.14 i.` Arcing time (`≤20 \| ≤20 \| ≤20` ms) | `(blank) \| 320 \| ≤20` | `20 \| 20 \| 520` | `≤20 \| 20 \| ≤20` |
| p.12 `3.17` Closing coils (`1/phase \| 1 \| 1`) | `1/phase Hydraulic \| 1 \| 1` | `1/phase Hydraulic \| (blank) \| (blank)` | `1/phase Hydraulic \| 1 \| (blank)` |
| p.14 `8.1` VT poles (`3 \| 3 \| 3`) | `3 \| 3 \| (blank)` | `3 \| 3 \| (blank)` | `3 \| 3 \| (blank)` |
| p.14 `8.3` VT primary (`220/√3 \| 66/√3 \| 22/√3` kV) | `220/√3 \| 66/√3 \| 213` | `220/√3 \| 66/√3 \| 22/13` | `220/√3 \| 66/√3 \| 22/13` |
| p.14 `8.5` VT secondary (`100/√3` V across 7 cells) | 5/7 (`100/3` ×2) | 7/7 exact | 7/7 exact |

- **Note on `RapidOcrOptions`**: Valid `model_size` values in `docling 2.158.0` are `'tiny'`, `'small'`, and `'medium'` (`'large'` raises a Pydantic validation error).

### Engineering Verdict & Design Implications
- **Current build & standalone local OCR are NOT yet safe for unreviewed GLO/SLD engineering sign-off**:
  - Even with `medium @ 3x + autocontrast`, single-digit table cells (`1`, `3`) still occasionally drop blank, radical fractions on faded ~140 DPI scans misread silently (`22/√3` → `22/13` or `213`), and inequality symbols misread (`≤20` → `320`/`520`, `≤50` → `K50`).
  - GPU acceleration (`cu126`) accelerates throughput on large documents, but does not change OCR model accuracy—accuracy requires verification/guardrail layers.
  - Existing `core/pipeline.py` can truncate wide Markdown tables mid-table without repeating column headers (`220 kV | 66 kV | 22 kV`), and `core/groq_extractor.py::_subject_matches` currently only enforces device proximity for Surge Arrester and GIS Bays.
- **Recommended 3-layer zero-silent-error architecture (awaiting user approval before code edits)**:
  1. **Layer 1 (Local Docling + Preprocessing)**: Digital fast-path (`PyMuPDF`), blank-divider filtering, margin-punch cropping, automatic `0/90/270` upright rotation, page-chunked Docling (`page_range`), optional CUDA GPU swap, and exact `<!-- PDF_PAGE: N -->` + multi-PDF filename provenance.
  2. **Layer 2 (Targeted Verification on ~10–30 SLD Candidate Pages)**: Cross-check only the candidate schedule pages that feed SLD/GLO rows using either a Vision LLM table verifier (comparing OCR vs. Vision and flagging every discrepancy) or dual-pass OCR + cropped table image snippets saved alongside each Excel/JSON row.
  3. **Layer 3 (Engineering Guardrails & Review Gate)**: Automated domain sanity rules (flagging impossible values like `22/13`, `213`, `100/3`, `320`/`520` ms arcing time, missing single-digit cells, non-ASCII/stray glyphs in numeric cells), table-header-preserving context chunking in `core/pipeline.py`, expanded `_subject_matches`, and mandatory human confirmation before data flows into GLO/SLD/CAD.

### Next Steps
- Present the GPU explanation, measured accuracy table, and exact code-change / dry-run blueprint to the user.
- Obtain user confirmation on Layer 2 preference (Vision AI cross-check vs. 100% local dual-check + snippet review) and optional CUDA PyTorch install before editing any `.py` source code.
