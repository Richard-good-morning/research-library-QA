# weekly-skill — research library QA with version and paragraph citations

**Version 1.0.0** · Skill for the Agentic Science Playground challenge
“带版本和段落引用的科研知识库问答 Skill” (challenge-80dd5ddc).

A self-contained, runnable Skill that inventories a messy research library,
extracts text across formats, hashes and deduplicates files, resolves aliases and
version relationships, rebuilds a search index, and answers questions with
verified citations back to a file, version and paragraph/page/row/slide. It
records confidence, conflicts, missing evidence, permission restrictions, OCR and
conversion gaps, recovery operations and a restore-friendly change log.

## 中文速览

本 Skill 面向“带版本和段落引用的科研知识库问答”：先盘点输入文件与权限，抽取
PDF/DOCX/XLSX/PPTX/文本/图片等内容，计算 sha256、识别重复、别名与版本关系，重建
可检索的段落索引，再要求 Agent 用“逐条论断 + 引用原文片段”的方式作答，最后由
校验器逐条核对引用的文件哈希、版本状态、段落定位与原文是否一致。对证据不足、
证据冲突、扫描件无 OCR、权限受限、旧格式无法转换等情况如实记录，不编造答案。

## What it delivers

- `/app/output/result.json` — inventory, metadata, versions, duplicates, aliases,
  permissions, provenance, index, questions/answers with claims and citations,
  uncertainty, failures, recovery, operations/change log, verification, contract
  conformance.
- `manifest.json`, `inventory.csv`, `metadata.csv`, `versions.json`,
  `duplicates.json`, `aliases.json`/`aliases.csv`, `permissions.json`,
  `provenance.json`, `failures.json`, `recovery.json`, `conflicts.json`.
- `index.jsonl` + `search_index.sqlite` + `index_stats.json` — rebuilt paragraph
  index (SQLite FTS5 when available).
- `ANSWERS.md` — human-readable answers with `[S#]` source cards and quotations.
- `CHANGE_LOG.md`, `change_log.jsonl`, `operations.json` — every backup, copy,
  recover, replace and reindex operation with hashes and status.
- `verification.json`, `qa_verification.json`, `README.md`,
  `output_contract.json`.
- `organized/` — the verified working-copy library (organized layout, original
  relative names, version folders, metadata tables) is published under the
  output root; `recovered/` holds recovered text artifacts, when any. The input
  root is never modified.

## Requirements

- Python 3.8+ (tested on 3.12). **No third-party Python package is required** for
  the core pipeline: DOCX/XLSX/PPTX/ODF/EPUB are parsed from their ZIP/XML
  structure, CSV/JSON/YAML/BibTeX/RIS use the standard library.
- Optional external tools, used when found on `PATH`:
  - `pdftotext` / `pdfinfo` (best PDF text + metadata);
  - `pdftoppm` + `tesseract` (OCR for image-only PDF pages and images);
  - `soffice` / `libreoffice` (legacy `.doc`/`.xls`/`.ppt` conversion);
  - `djvutxt` (DJVU text), `antiword`/`catdoc` (not required);
  - `zstd` is not required by the Skill.
- Optional Python modules if present: `pypdf`/`PyPDF2`, `PyMuPDF` (`fitz`),
  `pdfminer`, `Pillow`, `PyYAML`. The pipeline falls back gracefully and reports
  gaps instead of crashing.

## Install / layout

Copy this whole directory to the Skill root expected by the runtime, normally:

```
/skills/weekly-skill/
  SKILL.md
  README.md
  scripts/...
  references/...
  examples/...
```

No build step or pip install is needed. Keep the directory structure intact.
The scripts locate modules relative to themselves, and use `/input`, `/app/work`,
`/app/output` by default when those directories exist. Override with
`--input/--work/--output` or `RLQ_INPUT/RLQ_WORK/RLQ_OUTPUT`.

File permissions: the Skill only reads `/input`; it writes under the given work
and output directories. It never deletes or rewrites input files.

## Quick start

```bash
SKILL_DIR=/skills/weekly-skill
PY=python3

# optional runtime check
$PY "$SKILL_DIR/scripts/rlq.py" doctor --input /input --work /app/work --output /app/output

# inventory -> extract -> index -> relations -> organize -> initial result
$PY "$SKILL_DIR/scripts/rlq.py" run --input /input --work /app/work --output /app/output

# read work/qa_todo.md and work/answers.template.json, then write answers.json

$PY "$SKILL_DIR/scripts/rlq.py" validate --work /app/work --output /app/output \
  --answers /app/work/answers.json
$PY "$SKILL_DIR/scripts/rlq.py" finalize --work /app/work --output /app/output \
  --answers /app/work/answers.json
```

Available commands:

| command | purpose |
|---|---|
| `run` | full pipeline; optional `--answers` for immediate finalization |
| `search` | ranked evidence over the built index (filters: current-only, type, file, version group, metadata/control) |
| `show` | full chunk or file record |
| `validate` | validate answers and print errors/warnings without writing final outputs |
| `finalize` | validate and write final `result.json` + views |
| `questions` | list structured questions and task.md candidates |
| `doctor` | Python/extractor/tool availability and resolved paths |

## Workflow in detail

1. **Inventory & permissions** — recursive walk with effective POSIX mode bits;
   restricted files are never read (even as root); symlinks are recorded as
   aliases; restricted directories are not traversed. Files get stable ids
   `F0001...`, sha256, sizes, modes, timestamps and formats.
2. **Extraction** — PDF (pdftotext/pdfinfo, pypdf/fitz fallbacks, OCR), OOXML
   (DOCX paragraphs/tables/headers, XLSX shared strings/rows/headers, PPTX
   slides/notes), ODF, EPUB, HTML, email, CSV/TSV, RTF, LaTeX, text, images
   (EXIF + optional OCR), archives (text members inspected in memory), shortcuts.
   Chunking is paragraph/row/slide based, not fixed windows; long blocks are split
   at sentence boundaries with a `part` locator. Chunk ids are content- and
   locator-derived.
3. **Metadata** — embedded properties, `case.json` declarations, sidecar
   catalogs (CSV/JSON/YAML/BibTeX/RIS/XML), filename hints and conservative
   text-derived fields. Every field has a source, confidence, evidence and
   alternatives; conflicts are kept and reported.
4. **Relations** — exact duplicates (sha256), aliases (declared/sidecar/symlink/
   shortcut/copy-name/prose), version groups (explicit notes, shared ids/title/
   base name, text similarity), current/superseded ordering, version diffs and
   edge cycles/conflicts. Weak groups are labelled.
5. **Index** — `index.jsonl` + SQLite (`search_index.sqlite`, FTS5 if available),
   lookup smoke tests, and comparison with any pre-existing index/manifest files
   found in the input (rebuilt, never trusted as evidence).
6. **Organization (working copy)** — verified copies into `_docs/current/...`,
   `_docs/versions/<group>/...`, `_docs/duplicates/<group>/...`, `_metadata/`,
   `_control/`, `_aliases/`, `_archives/`, `_images/`, plus manifest/metadata/
   version/alias README files. Originals are untouched.
7. **Backup & recovery** — bounded snapshot backups, sha256-verified copies,
   recovery from readable duplicates/aliases/versions, and restore paths in the
   change log.
8. **Answers** — Agent writes claims/citations; finalizer resolves versions,
   locators, quotes and sha256, rejects unsupported claims, renders `[S#]`
   citations, and records per-answer uncertainty and conflict details.
9. **Contract conformance** — maps required fields, fills known names, preserves
   unknown ones as null, generates required files when possible and reports status.
10. **Status & verification** — original files re-hashed, backups checked, index
    checked, citations checked, contract checked; `status` is `completed` only
    when the work is actually complete.

## Configuration

`run` options:

| option | default | meaning |
|---|---|---|
| `--input DIR` | `/input` or `./input`; `RLQ_INPUT` | input root containing `case.json`/library |
| `--work DIR` | `/app/work` or `./work`; `RLQ_WORK` | working state, extracted text, index, organized copy, backups, recoveries |
| `--output DIR` | `/app/output` or `./output`; `RLQ_OUTPUT` | final artifacts |
| `--case-json PATH` | auto-discovered | explicit case file |
| `--task-md PATH` | auto-discovered | explicit task/instruct file |
| `--answers PATH` | `work/answers.json` if present | validate/finalize immediately |
| `--ocr auto|off` | `auto` | OCR attempt policy for image-only pages/images |
| `--ocr-max-pages N` | 12 | cap on OCR pages per PDF/image |
| `--text-overrides DIR` | none | `<file_id>.txt` derived OCR/conversion text to use on re-run |
| `--max-extract-bytes N` | 80 MB | extraction size cap per file |
| `--backup-max-bytes N` | 400 MB | backup size budget |
| `--publish-max-bytes N` | 500 MB | size budget for publishing `organized/` and `recovered/` under the output root |
| `--no-organize` | off | skip the working-copy layout |
| `--no-recover` | off | skip recovery attempts |

`search` options: `--query`, `--top`, `--current-only`, `--include-control`,
`--include-duplicates` (byte-identical copies are hidden by default; the canonical
file is shown instead), `--no-metadata`, `--type FORMAT` (repeatable),
`--file PATH/FILE_ID` (repeatable), `--version-group GROUP_ID`. `show` accepts
`--chunk-id` or `--file`.

## Contract and output

See [`references/output-contract.md`](references/output-contract.md) for the full
section list and contract mapping. In short: the finalizer guarantees all standard
sections plus known required fields, preserves unknown required fields as null and
lists them for the agent. Custom contract fields should be supplied through
`answers.json -> result_fields`; reserved verified sections are never overwritten.

## Citation verification

See [`references/citation-rules.md`](references/citation-rules.md). A factual
claim with no citation, a fabricated/incorrect quote, a quote attributed to the
wrong file or version, an unresolved file, a restricted-file citation, or a sha256
mismatch is an error. Historical citations of superseded versions are allowed and
warned; normalized (whitespace/typography-only) matches are warned and marked.
File-level citations are only accepted for inventory/metadata/existence claims.

## Failure policy

See [`references/failure-and-recovery.md`](references/failure-and-recovery.md).
The Skill reports what it could not do: restricted files, image-only OCR gaps,
unsupported legacy formats, empty/large files, missing declared files, unlinked
metadata and failed operations. `partial` is the honest status when the run has
such gaps. Recovery text from a version different from the unavailable file is a
`partial_recovery_from_version` with provenance, not a silent replacement.

## Minimal example

`examples/sample_case` is a tiny text-only library (two versions, an exact copy,
an alias note, a conflicting notebook). Run it with:

```bash
python3 scripts/rlq.py run --input examples/sample_case --work /tmp/rlq-work --output /tmp/rlq-out
python3 scripts/rlq.py finalize --work /tmp/rlq-work --output /tmp/rlq-out --answers examples/example_answers.json
```

`examples/EXAMPLE_OUTPUT.md` is the illustrative generated output, clearly marked
**EXAMPLE ONLY**. It is not an official case and has no official score.

## Local self-test (not an official benchmark)

A larger synthetic library (17 files: PDF, DOCX, XLSX, PPTX, PNG, Markdown, CSV,
URL shortcut, duplicate copy, v1/v2 PDFs, lab-notebook conflict, empty and
unsupported files) was used to exercise all paths. The final run had 54 chunks,
7 version groups, 1 exact duplicate group, 2 aliases, 5 answers, 12 claims and 21
verified citations; citation validation produced **0 errors** and the expected
warnings (historical/superseded citation, normalized whitespace quote, explicit
absence). Negative tests confirmed that a fabricated quote and a quote attributed
to the wrong version are rejected. The run's status was `partial` because three
files genuinely had reduced extraction (a PNG requiring OCR, an empty file and an
unrecognized binary), which is recorded rather than hidden. These are local test
observations only; the fixed official cases and baseline/skill comparison are run
by the platform.

## Boundaries

- Only the supplied library is evidence; no external truth, web lookup or
  semantic gold answer is fabricated.
- PDF locators are page + paragraph, not bounding boxes. Office/text formats use
  paragraph/sheet-row/slide/chapter/line locators because page layout is not
  reliably available.
- OCR and legacy conversion rely on runtime tools; when absent, gaps are reported
  and can be filled by a real tool plus a text override (recorded as derived).
- Version/alias inference is evidence-based, not a guarantee of a semantic
  relationship. Weak candidates are labelled `low`/`candidate` and kept in
  uncertainty.
- The Skill does not modify, move or delete input files. The organized tree is a
  verified working copy.
- No official score, benchmark run or gold answer is claimed by this repository.

## Reuse and maintenance

- Tests/self-checks: `scripts/rlq.py doctor`; the `validate` command on the
  example; the failure/negative tests described above can be reproduced by editing
  a copy of `examples/example_answers.json`.
- When updating extraction, keep `scripts/rlq_common.py` backward compatible; the
  result schema is versioned by `SCHEMA_VERSION` (`rlq.result/v1`) and the Skill
  version is in `scripts/rlq_common.py` (`SKILL_VERSION`) and the result.
- Keep the Skill directory text-only (the platform limit: at most 50 UTF-8 text
  files, ≤500 KB each and ≤2 MB total, no symlinks). Operating-system outputs such
  as `__pycache__` must not be included in a submission.
- Licenses: code and docs are released for reuse under the MIT License; see
  `LICENSE`. The example content is synthetic.
