# Citation rules and verification

Every factual claim in an answer must resolve to real text in a real file. The
finalizer is deliberately strict: it rejects unsupported claims instead of
quietly polishing them. Warnings are kept in the record for the reviewer.

## Resolution order

For each citation the finalizer:

1. Resolves the file from `file_id`/`relpath`/`path`/`file`, or from the
   `chunk_id` found in the index.
2. If a `chunk_id` is supplied, verifies the quote is in that chunk (or in an
   adjacent span of chunks of the same file).
3. If only a file + quote is supplied, searches every chunk of that file, then
   adjacent chunk spans, then the extracted full text. A quote found only in full
   text (not in any indexed paragraph) is reported as a low-confidence warning.
4. Fills the file version group, version label/status, locator, `locator_text`,
   `file_sha256`, `chunk_ids`, `match` and a confidence.
5. Checks an explicitly supplied `sha256` and any supplied locator against the
   resolved data.

The resolved data is authoritative. A mismatched supplied locator produces a
`locator_mismatch` warning and is replaced by the resolved locator.

## Match modes

| `match` | meaning |
|---|---|
| `exact` | quote is an exact substring of one chunk |
| `normalized` | matches after whitespace/typography normalization (curly quotes, NBSP, line wrapping); reported as `quote_not_verbatim` warning |
| `span` / `span_normalized` | quote spans adjacent chunks; the first chunk's locator is recorded and all chunk ids are kept |
| `chunk_auto` | no quote supplied; the whole cited chunk is used as the quotation |
| `file_level` | inventory/metadata statement; no quote, locator type `file`, file sha256 recorded |
| `file_text_only` | found in extracted file text but not in an indexed paragraph; low confidence, warning |

Typographic or whitespace normalization is not a license to paraphrase. A
paraphrase that changes words, numbers, or negation will fail. If you need an
exact-verbatim check, copy the quote from `show`/`index.jsonl` with its original
line breaks; the validator will report `exact`.

## What count as errors

These make `qa.verification.ok` false and the run `partial`:

- answer claims a factual status (`answered`/`partial`/`conflict`) with no
  structured claims;
- a factual claim has no citation;
- a citation cannot be resolved to a file or chunk;
- a quote is not found in the cited chunk/file (including a fabricated quote or a
  quote attributed to the wrong version);
- a content citation has no quote and no chunk id;
- a restricted/unreadable file is cited;
- a supplied sha256 does not match the manifest;
- a conflict answer has no `conflicts[]` detail with citations;
- a required case question has no answer;
- status/claim mismatch that leaves substantive claims unsupported.

## What count as warnings (not failures)

- citing a superseded version (proper for historical questions; still flagged);
- a quote that matches only after normalization;
- a quote spanning chunks;
- citing a control file (`case.json`/`task.md`) as evidence;
- a locator that differs from the resolved chunk;
- a missing `missing_evidence` list on an insufficient answer (a generic gap is
  recorded);
- an insufficient answer that cites explicit absence statements (this is good;
  the notice is informational);
- a supplied narrative sentence not represented by a claim (rendered claims are
  authoritative);
- a procedural/limitation claim without a quotation.

`all_quotes_verbatim` in `verification.checks` is false when a quote needed
normalization. That is a quality signal, not an error; prefer exact quotes when
you can.

## Version-aware citation discipline

- For a question about the current value, cite the **current** version. If the
  current file's status comes from metadata or version notes, cite that evidence
  too when the question asks which version is current.
- For a historical question, cite the old version and make the historical framing
  explicit. Do not present an old value as current.
- If sources conflict, use `status: "conflict"` and cite both sides. Do not
  average values or select one without saying why.
- If a file is superseded but is the only source for a fact, it may still be
  cited with a clear historical/limited-use statement. The validator will flag
  it, and the reviewer can see the rationale.
- `cites_current_versions_where_relevant` is an informational check. Historical
  questions will legitimately make it false.

## Building citations from chunks

`search` returns the most relevant chunks. `show --chunk-id` returns the full
chunk with its locator and text. The chunk text is the paragraph or natural
block. For a quote that spans two paragraphs, either:

- use a `chunk_ids` array and the combined quote, or
- provide `{"file": "...", "quote": "..."}` and let the finalizer find the span.

Don't cite a long chunk as the quote unless you need the whole paragraph. Long
quotes are accepted but make the answer harder to audit.

## File-level citations

Use only for claims about the inventory/manifest/hash/absence of a file, for
example:

```json
{
  "type": "inventory",
  "text": "The copy is byte-identical to the current version (same sha256).",
  "citations": [
    {"file": "docs/paper_v2.pdf", "type": "file_level"},
    {"file": "docs/paper_copy.pdf", "type": "file_level"}
  ]
}
```

The citation records each file's sha256 from the manifest. Do not use a
file-level citation to support a content claim (for example, a numeric result);
the missing quote will be an error.

## Auditing citations

`result.json -> qa.answers[].citations[]` contains the resolved citation. Each
answer also has `citation_index` (the `[S#]` labels) and `sources` (a flat list).
Every citation has `file_id`, `relpath`, `version_label`, `version_status`,
`locator`, `locator_text`, `quote`, `chunk_id`/`chunk_ids`, `file_sha256`,
`match` and `confidence`. A reviewer can follow a citation back to:

1. the original file under the input root (path and sha256);
2. the version group and status in `versions`;
3. the exact paragraph/row/slide/line locator in `index.jsonl`;
4. the verbatim or normalized quotation.

If a quotation cannot be located, the citation is not accepted. Never fix an
error by changing the answer to claim a quote is right; fix the citation or
change the answer to reflect the real evidence.
