# Answer schema

`answers.json` is read by `scripts/rlq.py validate` and `finalize`. It has two
top-level keys:

```json
{
  "answers": [ ... ],
  "result_fields": { ... }
}
```

`result_fields` is optional. It carries custom top-level result fields required by
`case.json`'s `output_contract` that the Skill did not map automatically. It can
also carry a `curation_notes` field for human-review notes. It cannot overwrite
reserved, verified sections (`qa`, `sources`, `verification`, `versions`,
`inventory`, `status`, `case_id`, ...); such keys are ignored and reported in
`summary.merge_errors`.

## Answer object

```json
{
  "question_id": "Q1",
  "question": "What yield does the current report state?",
  "status": "answered",
  "confidence": "high",
  "claims": [
    {
      "claim_id": "Q1-C1",
      "type": "claim",
      "text": "The current version reports a 78 percent yield.",
      "support": "direct",
      "citations": [
        {
          "chunk_id": "c_fa41946c2f80bc6e",
          "quote": "The batch yield of catalyst X was 78 percent"
        }
      ]
    }
  ],
  "missing_evidence": [],
  "conflicts": [],
  "searched_scope": {
    "queries": ["current version yield"],
    "files_considered": "all indexed files"
  },
  "notes": "The v2 report is the current version."
}
```

Fields:

| field | required | notes |
|---|---|---|
| `question_id` | recommended | Use the id from `case.json` / `qa_todo.md`; if omitted, the finalizer matches by question text or assigns `A1...`. |
| `question` | recommended | Copied from the case when matched. |
| `status` | yes | One of `answered`, `partial`, `insufficient_evidence`, `conflict`, `blocked`, `failed`, `unanswered`. Aliases such as `complete`, `no_evidence`, `conflicting` are normalized. |
| `confidence` | recommended | `high` / `medium` / `low`. If omitted, inferred from citation confidence and errors. |
| `claims` | yes for factual answers | Every factual claim needs at least one resolved citation. |
| `missing_evidence` | for gaps | List of `{needed, why, searched, what_would_help}`. Strings are accepted and expanded. |
| `conflicts` | for conflicts | List of `{description, citations[], status}`. The finalizer validates the citations. |
| `searched_scope` | recommended | Queries/files considered. The finalizer adds index totals. |
| `notes` | optional | Analyst notes; not used as evidence. |
| `citations` / `sources` | legacy fallback | If `claims` is absent and the answer has text plus answer-level citations, the finalizer treats that as one claim. Prefer explicit `claims`. |

## Claim object

```json
{
  "claim_id": "Q1-C1",
  "type": "claim",
  "text": "A sentence making one verifiable point.",
  "support": "direct",
  "confidence": "high",
  "citations": [ ... ]
}
```

`type` defaults to `claim`. Useful values:

- `claim` — ordinary factual statement; needs a cited paragraph.
- `absence` / `scope` — a cited statement that the library does not contain the
  requested value or did not measure it. This is how an
  `insufficient_evidence` answer can still cite real text.
- `limitation` / `procedural` — a limitation or procedural note. No citation is
  required for `limitation`; `procedural` still requires a citation unless it is
  purely about how the answer was produced.
- `inference` / `synthesis` — derived statement. It should still cite its
  premises; mark it clearly so readers know it is not a direct quotation.
- `inventory` / `file_metadata` / `existence` / `count` / `file_list` — a
  statement about files (hash equality, presence, counts, paths). A file-level
  citation (no quote) is allowed for these types.

`support` is informational: `direct`, `inferred`, `background`.

## Citation forms

1. Chunk only — the finalizer fills the file, version, locator and uses the whole
   chunk as the quotation:

```json
{"chunk_id": "c_dc36c64faac0d3d6"}
```

2. Chunk + verbatim quote (preferred):

```json
{"chunk_id": "c_dc36c64faac0d3d6", "quote": "The batch yield of catalyst X was 78 percent"}
```

3. File + quote, no chunk id — the finalizer locates the paragraph, or an
   adjacent paragraph span, containing the quote:

```json
{"file": "docs/paper_v2.pdf", "quote": "The batch yield ... was 78 percent"}
```

4. Multiple chunk ids (for a quote spanning paragraphs):

```json
{"chunk_ids": ["c_abc...", "c_def..."]}
```

5. A full citation (file, version, locator, sha256) is accepted, but the resolved
   chunk is authoritative; locator mismatches are reported as warnings.

6. File-level citation for inventory/metadata claims:

```json
{"file": "docs/paper_v2.pdf", "type": "file_level"}
```

File-level citations are accepted only when the claim type is one of
`inventory`, `file_metadata`, `existence`, `count`, `file_list` (or the citation
itself is marked `type: "file"`). Content claims must reference text.

Supported citation keys: `chunk_id`, `chunk_ids`, `file`, `file_id`, `relpath`,
`path`, `sha256`, `quote`/`excerpt`/`text`, `locator`, `type`.

## Status examples

### Insufficient evidence with a cited absence statement

```json
{
  "question_id": "Q3",
  "status": "insufficient_evidence",
  "confidence": "high",
  "claims": [
    {
      "type": "absence",
      "text": "The report says the boiling point of compound Z was not measured, so the library gives no value.",
      "citations": [
        {"chunk_id": "c_fa41946c2f80bc6e", "quote": "no boiling point of compound Z was measured."}
      ]
    }
  ],
  "missing_evidence": [
    {
      "needed": "A measurement of the boiling point of compound Z at 10 MPa",
      "why": "Every relevant passage says it was not measured; no numerical value is reported.",
      "searched": "all indexed files; queries for compound Z, boiling point, 10 MPa",
      "what_would_help": "Add the experimental record or a property database."
    }
  ],
  "searched_scope": {"queries": ["boiling point compound Z 10 MPa"], "files_considered": "all indexed files"}
}
```

### Conflict

```json
{
  "question_id": "Q4",
  "status": "conflict",
  "confidence": "medium",
  "claims": [
    {"text": "The current report gives 78%.", "citations": [{"chunk_id": "c_...", "quote": "78 percent"}]},
    {"text": "The lab notebook gives 72%.", "citations": [{"chunk_id": "c_...", "quote": "72 percent"}]}
  ],
  "conflicts": [
    {
      "description": "The current report and the lab notebook disagree on the catalyst X yield.",
      "status": "unresolved",
      "citations": [
        {"chunk_id": "c_...", "quote": "78 percent"},
        {"chunk_id": "c_...", "quote": "72 percent"}
      ]
    }
  ],
  "missing_evidence": [
    {"needed": "HPLC calibration records", "why": "They would explain the discrepancy.", "searched": "all indexed files"}
  ]
}
```

### Historical value

A historical question may legitimately cite a superseded version. Write the claim
as historical and cite it; the validator records a `cites_superseded_version`
warning for the reader, not an error. Example:

```json
{
  "type": "claim",
  "text": "The earlier (v1) report stated a 71 percent yield.",
  "citations": [{"chunk_id": "c_...", "quote": "The batch yield of catalyst X was 71 percent"}]
}
```

Do not use a superseded value as the current answer. Cite the version notes or
the metadata table that establish current/superseded status where the question
hinges on it.

## How the answer is rendered

`finalize` creates per-answer `citation_index` labels `[S1]`, `[S2]`, ... from
the resolved citations and renders the final `answer` from the claims:

```
The current (v2) report states that ... [S1] [S2]

The administrative notes ... [S3]
```

Each label maps to a source entry with file, version label/status, locator,
quotation, sha256, chunk id and match mode. If an answer supplies an `answer`
text, it is preserved as `answer_supplied`; a sentence-coverage check warns about
narrative sentences not represented by a claim. The claim-based rendering is
authoritative for citation verification.

## How to get chunk ids

```bash
python scripts/rlq.py search --work /app/work --output /app/output --query "the yield" --top 8
python scripts/rlq.py show   --work /app/work --output /app/output --chunk-id c_...
```

Search returns chunk ids, file, version label/status, locator, score, and a
snippet. Always read the full chunk with `show` before quoting it. The full index
is `work/index/index.jsonl`; you may grep/read it if search misses a term.
Byte-identical duplicate copies are hidden by default; pass
`--include-duplicates` or use `show --file` if you must inspect a copy, but cite
the canonical file for content unless the question is specifically about the
copy.
