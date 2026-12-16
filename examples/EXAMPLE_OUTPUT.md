# Example output — EXAMPLE ONLY

> **This is an illustrative example, not an official Playground case and not a benchmark result.**  
> It was produced by running the Skill on the tiny hand-written `examples/sample_case` (two versions of a report, an exact copy, an alias note, a conflicting lab notebook).

## Commands

```bash
python3 scripts/rlq.py run --input examples/sample_case --work /tmp/rlq-work --output /tmp/rlq-out
python3 scripts/rlq.py finalize --work /tmp/rlq-work --output /tmp/rlq-out --answers examples/example_answers.json
```

## Summary

```json
{
  "case_id": "example-catalyst-x",
  "status": "completed",
  "files_total": 8,
  "chunks": 25,
  "version_groups": 2,
  "aliases": 1,
  "answers": {
    "total_answers": 5,
    "answered": 3,
    "partial": 0,
    "insufficient_evidence": 1,
    "conflict": 1,
    "unanswered": 0,
    "blocked": 0,
    "failed": 0,
    "total_claims": 9,
    "total_citations": 13,
    "errors": 0,
    "warnings": 4
  },
  "verification_ok": true
}
```

## Relations (excerpt)

```json
{
  "version_groups": [
    {
      "group_id": "vg_462cf51ad4",
      "title": "Catalyst X Study",
      "current": "F0006",
      "confidence": "medium",
      "members": [
        {
          "relpath": "library/catalyst_report_v1.md",
          "version_label": "v1",
          "status": "superseded",
          "is_current": false
        },
        {
          "relpath": "library/catalyst_report_v2.md",
          "version_label": "v2",
          "status": "current",
          "is_current": true
        }
      ],
      "diffs": [
        {
          "from": "F0005",
          "to": "F0006",
          "status": "computed",
          "counts": {
            "old_paragraphs": 1,
            "new_paragraphs": 1,
            "added": 0,
            "removed": 0,
            "changed": 1
          },
          "similarity": 0.349
        }
      ]
    }
  ],
  "aliases": [
    {
      "alias": "library/catalyst_report_copy.md",
      "target": "library/catalyst_report_v2.md",
      "type": "declared_alias",
      "confidence": "medium"
    }
  ],
  "duplicates": [
    {
      "canonical": "library/catalyst_report_v2.md",
      "members": [
        "library/catalyst_report_copy.md",
        "library/catalyst_report_v2.md"
      ],
      "sha256": "6123e047ac9ccf5bb0077873e064e34c18273a9033712b2b453eb1a5873deb14"
    }
  ]
}
```

## Answers and verified source cards

# Answers — example-catalyst-x

Generated: 2026-12-15T14:39:44Z

> Every quotation below was verified against the indexed paragraph text and the file sha256. A match marked `normalized` differs only by whitespace/typography; a `file_level` citation is used only for inventory/metadata statements.

**Status counts:** answered=3, partial=0, insufficient_evidence=1, conflict=1, unanswered=0, blocked=0, failed=0

## Q1. What yield does the current version of the Catalyst X study report, and where is it stated?

- status: **answered**; confidence: **high**
- question source: `$.questions[0]`

The current (v2) report states that the batch yield of catalyst X was 78 percent, with a standard deviation of 0.9 percentage points. [S1] [S2]

**Sources**
- **[S1]** `library/catalyst_report_v2.md` — version v2 (current) — lines 8-9 — sha256 `6123e047ac9ccf5b…` — match `exact`
  - “The batch yield of catalyst X was 78 percent”
- **[S2]** `library/catalyst_report_v2.md` — version v2 (current) — lines 5-6 — sha256 `6123e047ac9ccf5b…` — match `exact`
  - “The measured yield of catalyst X was 78 percent in batch mode.”

## Q2. What yield did the earlier version of the Catalyst X study report?

- status: **answered**; confidence: **high**
- question source: `$.questions[1]`

The earlier (v1) report states that the batch yield of catalyst X was 71 percent, with a standard deviation of 1.2 percentage points. [S1] [S2]

The version notes say that catalyst_report_v2.md supersedes catalyst_report_v1.md, so the 71 percent value is historical. [S3]

**Sources**
- **[S1]** `library/catalyst_report_v1.md` — version v1 (superseded) — lines 8-9 — sha256 `e274e7888e6259eb…` — match `exact`
  - “The batch yield of catalyst X was 71 percent”
- **[S2]** `library/catalyst_report_v1.md` — version v1 (superseded) — lines 5-6 — sha256 `e274e7888e6259eb…` — match `exact`
  - “The measured yield of catalyst X was 71 percent in batch mode.”
- **[S3]** `admin/version_notes.md` — lines 3-5 — sha256 `a6304328857ee5e8…` — match `exact`
  - “`catalyst_report_v2.md` supersedes `catalyst_report_v1.md`; v2 is the current version.”

## Q3. What is the boiling point of compound Z at 10 MPa?

- status: **insufficient_evidence**; confidence: **high**
- question source: `$.questions[2]`

The library does not report a boiling point for compound Z; the current report explicitly says it was not measured. [S1]

**Missing evidence**
- needed: A measurement or property table giving the boiling point of compound Z at 10 MPa; why: The only relevant report says the property was not measured, and no other example file reports a value.; what would help: Add the experimental record or a property database, or supply a readable source that reports the value.

**Sources**
- **[S1]** `library/catalyst_report_v2.md` — version v2 (current) — lines 8-9 — sha256 `6123e047ac9ccf5b…` — match `exact`
  - “no boiling point of compound Z was measured.”

## Q4. Do the library sources agree on the yield of catalyst X? If not, cite both values.

- status: **conflict**; confidence: **medium**
- question source: `$.questions[3]`

The current v2 report gives a yield of 78 percent. [S1]

The lab notebook reports a different yield of 72 percent and says it disagrees with the manuscript value. [S2]

The earlier v1 report gives 71 percent, but the version notes identify it as the previous version. [S3] [S4]

**Missing evidence**
- needed: Raw HPLC calibration records or an adjudicated correction; why: The v2 report (78%) and the lab notebook (72%) disagree; the notebook proposes HPLC calibration as the cause but the library does not resolve it.; what would help: Add the HPLC calibration trace or a correction note.

**Conflicts**
- Current v2 report says 78% yield; the lab notebook says 72% and notes a disagreement attributed to HPLC calibration.

**Sources**
- **[S1]** `library/catalyst_report_v2.md` — version v2 (current) — lines 8-9 — sha256 `6123e047ac9ccf5b…` — match `exact`
  - “The batch yield of catalyst X was 78 percent”
- **[S2]** `library/lab_notebook.md` — version v1 (current) — line 4 — sha256 `6edf51de35a05cd6…` — match `exact`
  - “Catalyst X batch yield was 72 percent in our internal run. This disagrees with the manuscript value; the difference was attributed to HPLC calibration.”
- **[S3]** `library/catalyst_report_v1.md` — version v1 (superseded) — lines 8-9 — sha256 `e274e7888e6259eb…` — match `exact`
  - “The batch yield of catalyst X was 71 percent”
- **[S4]** `admin/version_notes.md` — lines 3-5 — sha256 `a6304328857ee5e8…` — match `exact`
  - “`catalyst_report_v1.md` is the previous version and must be cited only for historical values.”

## Q5. What aliases or duplicate copies exist for the current Catalyst X version?

- status: **answered**; confidence: **high**
- question source: `$.questions[4]`

The version notes state that catalyst_report_copy.md is an alias of catalyst_report_v2.md. [S1]

The copy is byte-identical to the current v2 report: both have sha256 6123e047ac9ccf5bb0077873e064e34c18273a9033712b2b453eb1a5873deb14. [S2] [S3]

**Sources**
- **[S1]** `admin/version_notes.md` — lines 3-5 — sha256 `a6304328857ee5e8…` — match `exact`
  - “`catalyst_report_copy.md` is an alias of `catalyst_report_v2.md`.”
- **[S2]** `library/catalyst_report_v2.md` — version v2 (current) — file — sha256 `6123e047ac9ccf5b…` — match `file_level`
  - “”
- **[S3]** `library/catalyst_report_copy.md` — version v2 (duplicate) — file — sha256 `6123e047ac9ccf5b…` — match `file_level`
  - “”

## Candidate questions not answered

- (task.md:7) What yield does the current version report, and where is it stated?
- (task.md:8) What yield did the earlier version report?
- (task.md:10) Do the library sources agree on the yield? Cite both values if not.
- (task.md:11) What aliases or duplicate copies exist for the current version?

## Verification

```json
{
  "qa": {
    "ok": true,
    "summary": {
      "total_answers": 5,
      "answered": 3,
      "partial": 0,
      "insufficient_evidence": 1,
      "conflict": 1,
      "unanswered": 0,
      "blocked": 0,
      "failed": 0,
      "total_claims": 9,
      "total_citations": 13,
      "errors": 0,
      "warnings": 4
    },
    "errors": [],
    "warnings": [
      "cites_superseded_version",
      "cites_superseded_version",
      "absence_claims_cited",
      "cites_superseded_version"
    ]
  },
  "overall_ok": true,
  "contract_satisfied": true,
  "originals_preserved": true,
  "backups_ok": true,
  "status_reasons": []
}
```

_End of illustrative example. The official fixed cases, their materials and the baseline/skill comparison are supplied and scored by the platform._
