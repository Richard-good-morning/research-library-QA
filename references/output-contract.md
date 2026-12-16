# Output contract and result structure

## What the finalizer guarantees

`/app/output/result.json` always contains:

- `case_id` from `case.json` (or the input directory name if absent);
- all standard sections below;
- `qa.answers` with normalized claims/citations and a per-answer status;
- every required field from `case.json`'s `output_contract` that the Skill can
  identify or that the answering agent put in `answers.json -> result_fields`;
- `contract_conformance` explaining how each required field was satisfied or why
  it is still unknown;
- `status` and `verification` computed from the actual run.

It never invents a benchmark score. `verification.overall_ok` means technical
checks passed; `status` can still be `partial` because of honest text gaps or
missing evidence.

## Standard result sections

| section | content |
|---|---|
| `skill` | Skill name/version, tool version, skill root, short description |
| `generated_at`, `case_id`, `status` | run metadata |
| `summary` | headline status, counts, QA summary, status reasons, merge errors |
| `case` | case json/task.md paths, echoed output_contract, questions, candidates, requested operations, case errors |
| `questions`, `question_candidates` | structured questions from case.json and candidates extracted from task.md |
| `input` | input root, paths, file counts, formats/kinds, backup/work/output dirs |
| `inventory` | full file records (path, kind, format, size, hashes, permissions, text status, metadata fields, links, version hints, provenance, chunk count), dirs, skipped, errors, tree before |
| `manifest` | compact per-file manifest + sha256 grouping |
| `tree` | tree before, organized tree after, directory records |
| `organization` | plan, applied count, rules, backup root, organized root, recovery root, warnings |
| `metadata` | field coverage, per-file fields with sources/evidence/alternatives, sidecar stats, unlinked records, conflicts |
| `versions` | groups (members, labels, status, order, confidence, evidence, conflicts, diffs), relationships, explicit/prose edges, summary |
| `duplicates` | exact sha256 groups and near-duplicate candidates |
| `aliases` | alias entries with type, confidence, target, evidence alternatives, broken/conflict flags |
| `permissions` | restricted files/dirs, broken symlinks, summary, notes |
| `provenance` | per-file declared/embedded/sidecar/derived sources, extraction, alias/duplicate, organized target, recovery |
| `index` | chunk count, files with chunks, formats/kinds, sqlite stats, FTS5 status, sha, existing-index comparison, lookup smoke tests |
| `qa` | answers, summary, verification (errors/warnings/checks/counts), result_fields, question lists |
| `answers` | same normalized answers as a convenience |
| `sources`, `citations` | flattened evidence from all answers |
| `uncertainty` | global + per-answer uncertainty items with level/category/message/what_would_help |
| `failures` | flat list of failures/gaps with category/impact/evidence/recovery hint |
| `skipped` | ignored/unsupported entries that were not processed |
| `conflicts` | metadata, version, and answer conflicts with evidence |
| `recovery` | recovery records; `recovery_summary` counts |
| `operations`, `change_log` | backup/copy/recover/replace/reindex operations with hashes, status, reason |
| `verification` | qa, filesystem, index, contract, recovery checks; `overall_ok` |
| `limits` | explicit boundaries of this run |
| `tools`, `environment` | extractor availability, Python/platform, OCR settings, skill root |
| `contract_conformance` | required fields/files, presence, alias filling, unknown fields, required-file status |
| `deliverables`, `output_files` | generated output files with sizes/sha256 (result.json itself excluded from the recursive hash) |
| `answers_source`, `run_completed_at` | where answers came from and when finalization finished |

## Contract requirements

`case.json` may use one of: `output_contract`, `output_spec`, `output_schema`,
`required_output`, `required_outputs`, `expected_output`, `expected_outputs`,
`deliverables`, `result_contract`, `contract` (or a nested occurrence).

The parser collects:

- field names from `required`/`required_fields`/`fields`/`result_fields`/
  `output_fields`/`top_level_fields`/`expected_fields` arrays;
- property names under `properties` or a JSON-schema `schema.properties`;
- top-level keys of a field→spec mapping;
- required file names from `files`/`required_files`/`outputs`/`artifacts`/
  `result_files`/`required_outputs` arrays or a mapping whose keys end in a
  file extension.

### Filling fields

For each required field the finalizer:

1. keeps the field if already present with a non-null value (or if it was not a
   previously known unknown placeholder);
2. otherwise maps common names:

| contract name | verified source |
|---|---|
| files, file_list, documents | `inventory` |
| manifest | `manifest` |
| catalog, metadata | `metadata` |
| answers, answer, responses, qa | `answers` / `qa` |
| sources, references | `sources` |
| citations, evidence | `citations` |
| uncertainty, uncertainties | `uncertainty` |
| limits, limitations | `limits` |
| change_log, changelog, changes, log | `change_log` |
| operations, actions | `operations` |
| versions, version_relations, version_groups | `versions` |
| duplicates, deduplication | `duplicates` |
| aliases, alias_map | `aliases` |
| permissions, permission, access | `permissions` |
| provenance | `provenance` |
| index, search_index | `index` |
| failures, failure, errors | `failures` |
| skipped | `skipped` |
| recovery, recovery_records | `recovery` |
| conflicts | `conflicts` |
| tree, directory_tree, directories | `tree` |
| summary, overview, conclusion | `summary` |
| status, run_status | `status` |
| case_id, id | `case_id` |
| questions, question_list | `questions` |
| organization, organized_files, layout | `organization` |
| verification, checks, validation | `verification` |
| output_files, deliverables, artifacts | `deliverables` / `output_files` |
| tools, environment | `tools` / `environment` |

3. Otherwise it preserves the field as `null`, adds it to
   `contract_conformance.unknown_fields`, and marks `satisfied: false`. Fill such
   a field through `answers.json -> result_fields` if it applies. The finalizer
   refuses to let `result_fields` overwrite reserved sections; non-reserved
   fields are merged before contract filling.

The finalizer never silently drops an unknown required field. `unknown_fields`
is the authoritative list of things the agent may still need to fill (also
reported in `work/qa_todo.md` on a run without answers).

### Required files

Known names are generated or already written: `result.json`, `manifest.json`,
`inventory.json`/`files.json`, `versions.json`, `version_relations.json`,
`duplicates.json`, `aliases.json`/`aliases.csv`, `permissions.json`,
`provenance.json`, `failures.json`, `conflicts.json`, `recovery.json`,
`index.jsonl`, `search_index.sqlite`, `metadata.csv`, `inventory.csv`,
`ANSWERS.md`, `verification.json`. For an unknown required `.md`/`.txt`, a report
is generated; for an unknown `.json`, a small honest wrapper with `case_id`,
`status` and a pointer to `result.json` is generated; an unsafe path is rejected.
`contract_conformance.required_files_status` records `present`, `generated`,
`missing` or `rejected_unsafe_path`.

## Output files

The finalizer writes (when data exists):

- `result.json` — authoritative full result;
- `manifest.json`, `inventory.csv`, `metadata.csv` — inventory/metadata views;
- `versions.json`, `duplicates.json`, `aliases.json`/`aliases.csv`,
  `permissions.json`, `provenance.json`, `conflicts.json`, `recovery.json`,
  `failures.json`;
- `index.jsonl`, `search_index.sqlite`, `index_stats.json` — rebuilt index;
- `ANSWERS.md` — readable answers with verified source cards;
- `CHANGE_LOG.md`, `change_log.jsonl`, `operations.json` — operations;
- `verification.json`, `qa_verification.json` — checks;
- `tree.json`, `output_contract.json`, `README.md`;
- `organized/` — the verified working-copy library (organized layout, metadata
  tables, version folders), when publication is enabled and within budget;
- `recovered/` — recovered text artifacts, marked as derived with provenance.

All paths are relative to `/app/output`. The input root is never written. A
`README.md` inside the output explains how to rerun and what was not completed.

## Status semantics

- `completed` — all required questions have an acceptable status, citation checks
  pass, all contract fields are satisfied, originals/backups/index checks pass,
  and no file has restricted/reduced text extraction.
- `partial` — any of: unanswered required questions, citation/claim errors,
  unresolved contract field, missing declared file, restricted/unreadable/OCR/
  conversion/empty/unsupported text gap, inventory error, failed operation, or
  answer status `failed`.
- `failed` — no usable input inventory.
- `blocked` is an answer-level status, not a run-level status.

`status` is not a quality score. The official verifier and comparator run the
fixed cases and the baseline/skill comparison externally; this result records
only what this run can prove.
