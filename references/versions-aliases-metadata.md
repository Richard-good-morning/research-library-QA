# Versions, aliases, duplicates and metadata

The Skill's goal is not to guess a version history; it is to make the evidence
for its conclusions inspectable. Every relation carries a type, confidence and
evidence. Where evidence is weak, it is labelled as a candidate and listed in
`uncertainty`.

## File kinds

- `document` — content documents: PDF, DOCX, XLSX, PPTX, ODF, EPUB, Markdown,
  text, LaTeX, RTF, images, etc.
- `metadata` — catalogs, manifests, indexes, alias/version notes, CSV/JSON/YAML/
  BibTeX/RIS metadata, README notes.
- `control` — `case.json`, `task.md`, `environment/resources.yaml` and similar
  instruction files; searchable only with `--include-control` and not library
  evidence.
- `alias` — symlinks, `.lnk`/`.url`/`.webfolink` shortcuts, `.desktop` entries.
- `archive`, `image`, `unknown` — as detected.

Control and metadata files are inventoried and indexed, but only `document` and
`image` files participate in version grouping. A metadata file may still be
cited as evidence for an alias mapping, a version note or a metadata value.

## Exact duplicates

Files with the same non-empty sha256 are exact duplicates. The canonical file is
chosen by:

1. explicit current flag (`is_current`, `status` current/latest);
2. not a copy-like name (`copy`, `(1)`, `副本`, `alias`, `shortcut`, ...);
3. no alias/duplicate hint pointing away;
4. shorter path, then lexical path.

Every other member gets `duplicate_of` (and `duplicate_of_file_id`). Byte-identical
copies are not separate version members; they inherit the canonical version's
group and are given status `duplicate` by the finalizer. All hashes, including
the canonical sha256, are in `duplicates.json` and the manifest. Zero-byte files
are not treated as meaningful duplicates.

## Aliases

Aliases are relations, not content. A file can have multiple evidence sources for
the same target; the Skill keeps one main alias entry per alias file and stores
the other evidence in `evidence_alternatives`. If the evidence names different
targets, it records `conflicting_targets` and lowers confidence.

Inference sources, strongest first:

1. **Case declarations** (`alias_of`/`aliases` in `case.json`) and structured
   sidecar mappings (`alias` → `target`, `duplicate_of`, `copy_of`) — high.
2. **Filesystem links**: symlinks (target existence checked) and shortcut files
   whose URL/target resolves to a file — high/medium; broken links are recorded.
3. **Copy-named exact duplicates**: `paper (1).pdf`, `paper_copy.pdf`, `副本.pdf`
   with the same sha256 as another file — medium.
4. **Prose notes**: explicit statements such as “`paper_copy.pdf` is an alias of
   `paper_v2.pdf`” or “`paper_v2.pdf` 是 `paper_copy.pdf` 的别名” — low, with the
   source line as evidence. Generic mentions of the word “alias” are ignored.

Aliases do not become version members. A symlink/shortcut is inventoried and
points to its target; it does not carry a separate content hash. Broken links are
kept as unresolvable aliases (`broken=true`) rather than dropped.

## Version groups

Documents are grouped when any of these hold:

- the same declared group/document id (high);
- explicit `supersedes` / `superseded_by` / `previous` / `next` / `replaces`
  relations in `case.json` or metadata (high/medium);
- matching normalized title (medium);
- matching base filename after removing version/date/copy tokens (medium, if
  content similarity is non-trivial or bytes are identical);
- high text similarity (content shingles; high at ≥ 0.82; medium in the
  0.60–0.82 range only with a matching title/base name);
- strong prose statements such as “A supersedes B”, “A replaces B”, “A 取代 B”,
  or “B is the previous version” with two resolvable file names (low/medium).

Weak statements such as “current version” alone do not create an edge; they are
kept as candidate notes. Exact duplicates are excluded from version grouping
(they are duplicates/aliases), so they cannot distort the version order.

### Ordering and current/superseded

Ordering inside a group prefers explicit supersedes edges (older → newer),
topologically sorted when acyclic. Otherwise it uses version tokens in the
filename (v1 < v2 < v10), metadata `version` values, dates and status words
(draft < accepted < final < published < latest/current). A cycle in explicit
edges is recorded as a `version_cycle` conflict and ordering falls back to tokens
and dates.

`current` is:

1. the unique explicit current flag, if any;
2. otherwise, the latest non-archived member in the order.

Multiple explicit current flags produce `current_conflict`. All members are
retained; the group's current file id is still recorded for convenience.

Each member has `version_label` (from metadata/filename, or inferred `vN`),
`label_source`, `status` (`current`, `superseded`, `current_conflict`),
`is_current`, and `order`. The group has `confidence`, `evidence`, `conflicts`
and `diffs`.

### Diffs

Consecutive versions are compared at paragraph level. Diffs record:

- `counts` (old/new paragraphs; added/removed/changed);
- `paragraph_similarity` and full-text `similarity`;
- sample added/removed/changed text (short, for orientation);
- `note` that reflow may inflate raw counts and similarity is the robust signal.

Use the diff to understand what changed, but cite the actual paragraph text for
any claim. The diff record is evidence of change, not by itself a quotation of
the new value.

### Interpreting weak groups

A weak group (`confidence: low`) or a `candidate` relation is not a fact. Treat
it as a hypothesis. In answers:

- cite the actual files and paragraphs;
- use the task's explicit rule/notes if they settle the question;
- if the evidence remains ambiguous, mark the answer `partial` or `conflict` and
  explain the ambiguity in `uncertainty`/`notes`;
- never silently suppress an alternative version.

## Metadata

Metadata is merged from:

1. embedded properties (PDF Info, OOXML core/app properties, ODF meta, image
   EXIF, email headers);
2. case declarations;
3. sidecar catalogs (CSV/TSV, JSON/JSONL, YAML, BibTeX, RIS, XML);
4. filenames (version/date/type hints, low confidence);
5. conservative text-derived fields (first heading/title, DOI, year, low/medium).

Each canonical field stores `value`, `source`, `confidence`, `priority`,
`evidence` and `alternatives`. `evidence` for sidecar fields is
`{source_file, locator, quote}`; for declared fields it points at the case entry.
`source` strings look like `embedded:pdf`, `sidecar:admin/metadata.csv`,
`declared:case.json`, `filename`, or `derived:text`.

Sidecar records are linked to files by exact path, path suffix, basename,
normalized stem, identifier/citekey, or a high title similarity. Ambiguous
records are attached defensively to all equally good matches; unresolved records
are kept in `metadata.unlinked_records` and reported as a failure category.
Structured alias/version mapping rows are consumed as relations rather than
reported as unlinked.

### Conflicts

If two sources give different values for the same field, the Skill keeps the
higher-priority value as `value` and stores the others in `alternatives`. The
conflict is recorded in `metadata.conflicts` and in the top-level `conflicts`
list. A reconciled citation or a human review can override the selection, but
the alternatives remain visible.

Metadata is not truth about the content. For example, a sidecar `year` may come
from a catalog import and disagree with the PDF's CreationDate. Report the
conflict rather than hiding one value.

## The six library dimensions in the result

The result explicitly covers:

1. **File types** — `inventory.counts.by_format` / `by_kind`, per-file `format`,
   `mime`, `extraction.method`, and failures for unsupported formats.
2. **Metadata fields** — `metadata.per_file` (all canonical fields, sources,
   evidence, alternatives), `metadata.csv`, and `metadata.conflicts`.
3. **Directory hierarchy** — `tree.before`, `tree.after_organized`,
   `organization.plan`, and the original relative paths everywhere.
4. **Duplicate files** — `duplicates.exact` (sha256 groups, canonical, members,
   reasons) and `duplicates.near` (content similarity candidates).
5. **Version differences** — `versions.groups`, relationships, member status/order,
   confidence/evidence, and paragraph diffs.
6. **Permissions and provenance** — `permissions` (readable/restricted/symlinks,
   directory errors), per-file `provenance`, sidecar links, extraction method,
   declared/derived sources, backups and operation log.
