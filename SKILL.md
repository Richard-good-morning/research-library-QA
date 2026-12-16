---
name: weekly-skill
description: >-
  Source-linked question answering and non-destructive repair for a research
  library: inventory files and permissions, extract text from PDF/DOCX/XLSX/PPTX/
  Markdown/CSV/HTML/images, hash and deduplicate, resolve aliases and version
  relationships, build a paragraph index, and answer research questions with
  file/version/page-or-paragraph citations. Use when a task supplies a multi-file
  research library (possibly with duplicate copies, old versions, metadata, or
  restricted/OCR-needed files) and asks for version-aware answers, evidence
  back-links, conflict reporting, "no evidence" answers, an organized manifest,
  or a rebuilt search index. Produces result.json with inventory, versions,
  duplicates, aliases, permissions, provenance, index, claims + verified
  citations, uncertainty, failures, recovery, change log, verification and
  output-contract conformance.
---

# weekly-skill — version- and paragraph-aware research library QA

This Skill is a runnable workflow plus a deterministic helper. It is designed for
tasks where the correct answer depends on **which file, which version, and which
paragraph** a statement comes from. It never fabricates a value and never treats
an unreadable file as if it had been read.

Runtime install path: `/skills/weekly-skill` (use the directory containing this
`SKILL.md` if it was installed elsewhere). Work in `/app/work`; write final
artifacts to `/app/output`; never modify `/input`.

## When to use

Use this Skill when the task involves any of:

- a research library / document collection with several files, formats, directories,
  duplicate copies, **aliases**, old/current **versions**, or administrative
  version notes;
- questions that must be answered with **source citations** and **evidence
  back-links** to a file, version and paragraph/page/row/slide;
- questions whose answer may be **absent**, **conflicting**, or blocked by
  permissions/OCR/format conversion;
- a request to inventory, organize, repair metadata, deduplicate, record aliases,
  rebuild a search/index, or produce a handoff manifest.

Do **not** use it as an external fact checker or web search. It answers only from
the supplied library. It does not modify or delete the originals.

## Inputs and required output

At execution time the platform supplies:

- `/input/case.json` — case id, question list, file declarations, optional
  `output_contract`, optional operations;
- `/input/task.md` — the case instruction (may contain additional questions);
- the material files under `/input` (formats are discovered, not assumed);
- optionally `/input/environment/resources.yaml` and tool manifests.

Your required output is `/app/output/result.json`. It must contain the case id,
the question answers, evidence/citations, run status, uncertainty, failures and
recovery records. The Skill's finalizer does this while preserving every
`output_contract` field it can identify. See
[`references/output-contract.md`](references/output-contract.md).

## Quick start (copy these commands)

Resolve the Skill directory first:

```bash
SKILL_DIR=/skills/weekly-skill   # or the directory that contains this SKILL.md
PY=python3                       # use the environment's python if that is not on PATH
```

1. Check the runtime (optional but useful):

```bash
$PY "$SKILL_DIR/scripts/rlq.py" doctor --input /input --work /app/work --output /app/output
```

2. Run the full pipeline:

```bash
$PY "$SKILL_DIR/scripts/rlq.py" run --input /input --work /app/work --output /app/output
```

This writes `work/qa_todo.md`, `work/context_pack.md`,
`work/answers.template.json`, an initial `work/answers.json` template, and the
first `output/result.json`. It also publishes the verified working-copy library
to `/app/output/organized/` and recovered text to `/app/output/recovered/`
(subject to `--publish-max-bytes`). It never writes to `/input`.

3. Read the task and the generated todos, then investigate:

```bash
sed -n '1,220p' /app/work/qa_todo.md
sed -n '1,160p' /app/work/context_pack.md
$PY "$SKILL_DIR/scripts/rlq.py" search --work /app/work --output /app/output --query "your terms" --top 8
$PY "$SKILL_DIR/scripts/rlq.py" show --work /app/work --output /app/output --chunk-id <chunk_id>
```

4. Answer every question in `/app/work/answers.json`. Use the exact question ids
from `case.json`/`qa_todo.md`. The schema is in
[`references/answer-schema.md`](references/answer-schema.md) and a live template
is `work/answers.template.json`. Cite paragraph chunks with exact quotations.
If a field in `case.json`'s `output_contract` is not auto-filled, put it in
`result_fields`; see `work/result_base.json -> contract_conformance`.

5. Validate, then finalize:

```bash
$PY "$SKILL_DIR/scripts/rlq.py" validate --work /app/work --output /app/output --answers /app/work/answers.json
$PY "$SKILL_DIR/scripts/rlq.py" finalize  --work /app/work --output /app/output --answers /app/work/answers.json
```

`validate` exits non-zero when there are citation/claim errors. `finalize`
writes the final `result.json`, `ANSWERS.md`, `verification.json`, the manifest
and the other views. Fix every entry in `qa.verification.errors` and re-run
`finalize`. Warnings are not errors; for example, citing a superseded version is
correct for a historical question and is reported as a warning with context.

6. Before reporting, read:

```bash
sed -n '1,120p' /app/output/README.md
# result.json -> status, summary, qa.verification, verification.overall_ok,
#               contract_conformance, failures, recovery, uncertainty
```

Never claim an official benchmark score; the platform runs the fixed official
cases and the comparison. Report only what this run actually produced.

## The answer model (essential)

`answers.json` contains an `answers` array. Each answer has:

- `question_id`, `question` (optional; copied from the case when matched);
- `status`: `answered`, `partial`, `insufficient_evidence`, `conflict`,
  `blocked`, `failed` or `unanswered`;
- `confidence`: `high`, `medium` or `low`;
- `claims`: a list of claim objects. **Every factual claim needs at least one
  citation.** Each citation may be `{"chunk_id": "..."}` (the finalizer fills
  file/version/locator) or include `quote`/`file`/`locator` explicitly;
- `missing_evidence`: for `insufficient_evidence`/`partial`, say what is missing,
  why, what was searched, and what would help;
- `conflicts`: for `conflict`, list each disagreement with citations to **both**
  sides;
- `searched_scope`: queries/files considered (the finalizer fills index totals
  if omitted);
- `notes`.

Answer status policy:

- **answered** — evidence directly supports the answer. Use the **current**
  version for current values; mark historical values as historical.
- **partial** — some parts are supported and some are not.
- **insufficient_evidence** — the library does not contain the answer. Do not
  invent a number. If a source explicitly says the property was not measured,
  cite that statement with claim type `absence`/`scope` and keep the
  `missing_evidence` list. This is an honest answer, not a failure.
- **conflict** — sources disagree. Cite both values, both sources, and add a
  `conflicts[]` entry. Do not silently pick one.
- **blocked** — a required file is permission-restricted or inaccessible.
- **failed** — the pipeline/runtime failed for this question; explain the error.

Citation granularity:

- Content claims: cite a **paragraph-level chunk** (PDF page + paragraph, DOCX
  paragraph, XLSX sheet + row, PPTX slide + paragraph, text line range, etc.).
- Inventory/metadata/existence/hash claims: a **file-level** citation is allowed
  when the claim type is `inventory`, `file_metadata`, `existence`, `count` or
  `file_list`. The finalizer records the file sha256.
- Quotations must be copied from the chunk. If you only provide a `chunk_id`
  without a quote, the whole chunk becomes the quotation. A quote spanning
  adjacent paragraphs is allowed; the finalizer records the chunk span and the
  first locator.
- Do not cite `case.json`/`task.md` as library evidence. The search index
  excludes control files by default; they may be used to understand the task,
  not to answer factual library questions.
- Byte-identical duplicate copies are hidden from `search` by default (the
  canonical file is shown instead); use `--include-duplicates` if you need to
  inspect/cite a copy. Duplicates, aliases and their hashes are always present in
  `result.json -> duplicates/aliases` and in `search --file ...`/`show --file`.

Exact schema and examples: [`references/answer-schema.md`](references/answer-schema.md).
Verification details: [`references/citation-rules.md`](references/citation-rules.md).

## Version, alias, duplicate, and metadata policy

The pipeline records what it can verify, with evidence and confidence:

- **Identical bytes** (sha256) are exact duplicates. The canonical file is the
  current/non-copy one; the others get `duplicate_of` and are not version members.
- **Aliases** are explicit declarations/metadata mappings, symlinks/shortcuts,
  copy-like names with identical bytes, or strong prose statements. Prose
  inference is low confidence unless the statement is explicit.
- **Versions** are grouped by shared declared group id, matching title/base name,
  explicit supersedes/superseded-by notes, and text similarity. Order follows
  explicit edges first, then version tokens/date/status. Low-confidence groups
  are labelled and listed in uncertainty.
- **Current** means the latest non-archived member, or an explicit
  `is_current`/`current` flag. Multiple explicit current flags are a recorded
  conflict.
- **Metadata** comes from embedded document properties, case declarations,
  sidecar catalogs (CSV/JSON/YAML/BibTeX/RIS), filenames and conservative
  text-derived fields. Conflicting values are all kept as alternatives; the
  selected value and its source are explicit.
- **Permissions** are checked from mode bits and effective identity. A file with
  no read bit is treated as restricted even if the process is root; its content
  is not indexed.
- **Recovery** uses a separately readable duplicate/alias/version for
  image-only, unreadable, restricted or legacy files. The recovered text is a
  marked derived artifact with provenance; it is partial when it comes from a
  different version.

More: [`references/versions-aliases-metadata.md`](references/versions-aliases-metadata.md).

## Failures, gaps, and recovery

The run records, per file:

- restricted/unreadable files (`failures.category = permission` / `unreadable`);
- image-only or no-text files (`ocr_needed`, with OCR attempt status);
- legacy formats needing conversion (`format_conversion_needed`);
- empty, too-large, or unsupported files;
- extraction warnings;
- missing files declared by `case.json`;
- unlinked sidecar records;
- failed copy/recovery operations.

Recovery records are in `result.json -> recovery`; backups are under
`work/backups/input_snapshot`; every copy is sha256-verified; originals are
re-hashed after the run and must be unchanged. A file that was not successfully
processed is **not** reported as completed. The overall `status` becomes
`partial` when there are text gaps, unanswered required questions, missing
required files, or failed operations. That is intentional: `partial` is honest.
Never edit `/input` to make a gap disappear.

More: [`references/failure-and-recovery.md`](references/failure-and-recovery.md).

## Output contract handling

`case.json` may define `output_contract` with required result fields and files.
The finalizer:

- ensures every known required field is present (aliases it to the corresponding
  verified section when needed);
- preserves an unknown field as `null` and lists it in
  `contract_conformance.unknown_fields`; you may fill it through
  `result_fields` in `answers.json`;
- generates known required files (`manifest.json`, `versions.json`, etc.) and
  simple `.md`/`.txt`/`.json` fallbacks for other required names;
- refuses to let `result_fields` overwrite reserved verified sections.

Check `work/result_base.json -> contract_conformance` (or `qa_todo.md` when it
mentions contract fields) before finalizing. See
[`references/output-contract.md`](references/output-contract.md).

## Boundaries and non-goals

- Answers are grounded only in supplied files; no external truth, no web, no
  invented benchmark score or gold answer.
- OCR/legacy conversion depends on the runtime tools; when unavailable the Skill
  records the gap instead of guessing. If the environment provides an OCR or
  office conversion tool, use it and re-run; the output records the new text and
  its provenance.
- The Skill copies and indexes; it does **not** delete, move, or rewrite the
  originals. The organized library is a working copy.
- Page numbers are available for PDFs; Office/text formats use paragraph, sheet
  row, slide, chapter or line locators because page layout is not reliably
  available. PDF locators are page + paragraph, not bounding boxes.
- It is not a semantic judge of scientific truth. It reports what the documents
  say, where they say it, whether the version is current, and where evidence is
  absent or contradictory.

## Minimal illustrative example

[`examples/sample_case/`](examples/sample_case) is a tiny hand-written library
(two versions, an exact copy, an alias note, a conflicting notebook). It is an
**example, not an official case**. The commands and an illustrative output are
in [`examples/EXAMPLE_OUTPUT.md`](examples/EXAMPLE_OUTPUT.md); the sample
answers are [`examples/example_answers.json`](examples/example_answers.json).
The output is explicitly marked “EXAMPLE ONLY” and is not a formal case result.

## File map

- `SKILL.md` — this workflow.
- `scripts/rlq_common.py` — hashing, normalization, tokenization, small helpers.
- `scripts/rlq_extract.py` — text/metadata extraction for PDF, DOCX/XLSX/PPTX,
  ODF, EPUB, HTML, email, CSV/TSV, RTF, text, LaTeX, images, archives, shortcuts.
- `scripts/rlq_library.py` — inventory, permissions, metadata linking, version/
  alias/duplicate graph, chunking, search.
- `scripts/rlq_organize.py` — verified copies, backups, recovery, index build.
- `scripts/rlq_qa.py` — claim/citation validation and answer rendering.
- `scripts/rlq.py` — CLI (`run`, `search`, `show`, `validate`, `finalize`,
  `questions`, `doctor`).
- `references/` — method and schema details.
- `examples/` — minimal illustrative case and outputs.
- `README.md` — usage, installation, outputs, maintenance.
