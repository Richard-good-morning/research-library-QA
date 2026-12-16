# Failures, gaps, permissions and recovery

The Skill never turns an extraction failure into a silent empty answer. Every
gap is recorded with a category, impact, evidence and a recovery hint. The final
`status` is `partial` when a required question is unanswered, a citation check
fails, an output-contract field is unresolved, or a file has restricted/reduced
text extraction. `completed` means the requested work is actually done.

## Categories in `failures`

| category | meaning | typical cause | what to do |
|---|---|---|---|
| `permission` | file or directory is not readable under effective permissions | mode 000, no read bit for the effective user, directory without read/execute | do not attempt to read; record the restriction; use a separately readable duplicate/version, or ask for access |
| `restricted_directory` | a directory could not be listed/traversed | no read or execute permission | record; contents are unknown; do not invent files |
| `ocr_needed` | little/no extractable text, likely image-only | scanned PDF/image, OCR tools absent | run an OCR tool; save text as a sidecar and re-run (see below) |
| `format_conversion_needed` | legacy/unsupported format | `.doc`, `.xls`, `.ppt`, `.djvu`, `.pages`, etc. without converter | convert with the office/PDF tool and re-run with a text sidecar |
| `unreadable` | parser failed | corrupt/encrypted/truncated file | inspect; recover from a readable duplicate/version; report limits |
| `unsupported` | no extractor and not plain text | proprietary binary | convert, or report as unusable |
| `too_large` | exceeds extraction budget | huge file | adjust `--max-extract-bytes` if appropriate, or report limit |
| `empty` | zero-byte file | placeholder/truncated upload | report; do not treat as evidence |
| `no_text` | archive/other with no indexed text | binary-only archive or no usable members | inspect entries; extract if needed |
| `extract_warning` | partial extraction | missing embedded metadata, unreadable page, OCR issue | cite only what exists; record warning |
| `declared_file_missing` | `case.json` names a file not present | broken input/manifest | report; do not invent the file |
| `unlinked_metadata_records` | sidecar records could not be attached | path/title mismatch | inspect `metadata.unlinked_records`; link manually if the case rules allow |
| `operation_failed` | copy/backup/recovery operation failed | I/O, permissions, verification mismatch | see `operations`; partial copies are never reported as success |

`failures` is a flat JSON list; `skipped` separately lists ignored OS metadata,
VCS/build directories and non-regular entries.

## Permission semantics

- POSIX: the Skill computes the effective read/write/execute bits from the
  process euid/egid and supplementary groups. A file with no read bits for any
  class is treated as restricted **even when the process is root**. The Skill
  does not read it, does not hash its content, and does not index it.
- Directories: read + execute are required for listing/traversal. A restricted
  directory is recorded and not traversed; its contents remain unknown.
- Windows: `os.access` is used; ACL inspection/modification is out of scope.
- Symlinks: the link is recorded as an alias; broken links are recorded. Target
  content is indexed only when the target itself is a readable file under the
  input root.
- Declared metadata cannot override a permission restriction: content is not
  read just because a catalog says it exists.

A restricted file can still be part of the inventory (path, mode, size, reason).
If a **separately readable** duplicate/alias/version exists, the recovery step
may use that file's text, but the recovery record explicitly says the original
remains restricted and where the content came from. The restricted original is
never cited as if it had been read.

## Derived OCR/conversion text (text overrides)

If the runtime provides an OCR or office-conversion tool that the Skill's
built-in extractor cannot invoke, use that tool and then give the Skill the text:

1. Read the file id and its failure record in `result.json` (for example
   `F0011`, `needs_ocr`).
2. Use the environment OCR/office tool. Save the resulting plain text to
   `/app/work/text_overrides/<file_id>.txt` (UTF-8; one paragraph per blank-line
   block). Do **not** replace the original file under `/input`.
3. Re-run:

```bash
python scripts/rlq.py run --input /input --work /app/work --output /app/output \
  --text-overrides /app/work/text_overrides
```

4. The file's `extraction.method` becomes `text_override`, its `text_status`
   becomes `ok`, and the original extraction status is preserved in
   `extraction.original_text_status`. A provenance entry and warning record the
   sidecar path. This is derived text; it is not presented as the original
   binary's extraction. If the original was restricted, the override is **not**
   applied (the permission check runs first).
5. The chunk locators for an override are line ranges (the sidecar is plain
   text), not PDF page numbers. Cite those line ranges. If page-level locators
   are required, use the environment's PDF rendering/OCR tool to produce
   page-aware text and cite the original pages as appropriate.

The same mechanism works for a legacy format converted by an office tool. Do not
fabricate an override: base it on the real tool output and record the tool/command
in your trace. The final report should not claim OCR was done if it was not.

## Recovery from duplicates/versions

`recover_files` tries, in order:

1. an exact duplicate with the same sha256 and readable text;
2. the target of an alias;
3. a same-version-group member with readable text (prefer current; otherwise
   nearest by version order).

It writes the recovered text to `/app/work/recovered/<file_id>__<name>.txt` and
records:

- `status`: `recovered` (exact/alias source) or
  `partial_recovery_from_version` (different version, may differ);
- `recovered_from`: source file id, relpath, sha256;
- `method`: `exact_duplicate`, `exact_duplicate_by_sha`, `alias_target`,
  `version_group_member`;
- `recovered_path`, `recovered_text_sha256`, character count;
- warnings about version difference and/or a restricted original;
- `recovery_unavailable` with `what_would_help` when no source exists.

Recovered text is a **derived artifact**. Do not cite it as though it were the
original; cite the readable source file/version and mention the provenance. A
recovered value from a different version is not automatically the value of the
unavailable version.

## Backups, change log and restore

- `work/backups/input_snapshot/` holds byte copies of every readable regular
  input file (bounded by a size budget). Each backup is sha256-checked.
- `work/organized/` is a verified copy layout. Each copy is compared with the
  source sha256 before being accepted (`operations` type `copy_organize`).
- Originals under `/input` are re-hashed after the run. Any mismatch would be
  listed in `verification.filesystem.originals_mismatches` and make
  `verification.overall_ok` false.
- The input root is never written by the Skill. Organization is a working copy;
  rename/move operations are represented by `target_relpath` in the plan.
- `change_log` / `operations` record backup, copy/organize, recover, replace,
  failure and reindex entries with timestamps, hashes, status and reason.
- To restore: copy the desired file from the backup or the original path; both
  hashes are recorded. For generated metadata/index files, re-run `run` (it
  rebuilds from the input and writes fresh artifacts). The original input is the
  ultimate source of truth.

## Answering around gaps

- If a needed file is restricted/unreadable, use `status: "blocked"` for a
  question that depends on it, cite any readable alternative, and say what is
  missing. Do not claim "no evidence" if a file exists that you simply could not
  read; those are different gaps.
- If a file is image-only and OCR was not available, say so in
  `missing_evidence`/`notes`; do not say the content is absent.
- If a conflicting source is unreadable, report the readable side and the access
  gap; mark the conflict unresolved only if the readable evidence actually
  conflicts.
- `status: "insufficient_evidence"` is for a searched library with no supporting
  text; `blocked` is for an access/processing barrier; `partial` is for mixed
  supported/unsupported parts; `failed` is for a runtime failure.
