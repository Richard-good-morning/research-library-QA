# Minimal walkthrough (EXAMPLE ONLY)

This walkthrough uses the tiny hand-written case in `examples/sample_case`. It is
**not** an official Playground case and the numbers/answers are **not** benchmark
results. The official fixed cases are supplied by the platform and run with the
official comparator.

The sample has two versions of a report (`v1` and `v2`), an exact duplicate copy,
an alias note, a metadata table, and a lab notebook that conflicts with the
current report.

## 1. Run the pipeline

From a checkout of the Skill:

```bash
PY=python3
$PY scripts/rlq.py run \
  --input examples/sample_case \
  --work /tmp/rlq-example-work \
  --output /tmp/rlq-example-output
```

(On the platform the paths are `/input`, `/app/work`, `/app/output`.)

The summary reports the case id, files, chunks, version groups, required
questions and the answer summary. In this example there are 8 files, 1
multi-version group, 1 exact-duplicate group, and 5 questions.

The pipeline has already written:

- `/tmp/rlq-example-work/qa_todo.md`
- `/tmp/rlq-example-work/context_pack.md`
- `/tmp/rlq-example-work/answers.template.json`
- `/tmp/rlq-example-output/result.json` (with unanswered placeholders)

## 2. Read evidence and answer

```bash
$PY scripts/rlq.py search --work /tmp/rlq-example-work --output /tmp/rlq-example-output \
  --query "current version yield" --top 6
$PY scripts/rlq.py show --work /tmp/rlq-example-work --output /tmp/rlq-example-output \
  --chunk-id c_fa41946c2f80bc6e
```

The example answers are in `examples/example_answers.json`. They show:

- `answered` with a claim citing the v2 paragraph and a version-status claim;
- a historical `answered` claim citing v1 (the validator warns that v1 is
  superseded; that is expected for a historical question);
- `insufficient_evidence` with an `absence` claim and `missing_evidence`;
- `conflict` with claims for both sides and a `conflicts[]` entry;
- `answered` for aliases/duplicates, including an `inventory` claim with
  file-level sha256 citations.

## 3. Validate and finalize

```bash
$PY scripts/rlq.py validate \
  --work /tmp/rlq-example-work --output /tmp/rlq-example-output \
  --answers examples/example_answers.json

$PY scripts/rlq.py finalize \
  --work /tmp/rlq-example-work --output /tmp/rlq-example-output \
  --answers examples/example_answers.json
```

Illustrative result for this sample (EXAMPLE ONLY):

```json
{
  "case_id": "example-catalyst-x",
  "status": "completed",
  "summary": {
    "answers": {
      "total_answers": 5,
      "answered": 3,
      "insufficient_evidence": 1,
      "conflict": 1,
      "unanswered": 0,
      "errors": 0
    },
    "verification_ok": true
  },
  "versions": {
    "groups": [
      {
        "members": [
          {"relpath": "library/catalyst_report_v1.md", "version_label": "v1", "status": "superseded"},
          {"relpath": "library/catalyst_report_v2.md", "version_label": "v2", "status": "current"}
        ],
        "current": "F0006"
      }
    ]
  },
  "duplicates": {
    "exact": [
      {
        "canonical_relpath": "library/catalyst_report_v2.md",
        "members": [
          {"relpath": "library/catalyst_report_copy.md"},
          {"relpath": "library/catalyst_report_v2.md"}
        ]
      }
    ]
  },
  "aliases": [
    {"alias": "library/catalyst_report_copy.md", "target": "library/catalyst_report_v2.md"}
  ]
}
```

The complete illustrative output is `examples/EXAMPLE_OUTPUT.md`; it is marked
“EXAMPLE ONLY” at the top. The example's actual validation result is **0 errors**
and a small number of informational warnings (historical citation, explicit
absence, and an informational absence notice). The sample run is `completed`
because all files are readable text and every required question has a valid
answer (including the honest insufficient-evidence and conflict answers).

## What to copy for a real case

Use the same commands with the platform paths. Do not copy the example answers:
the official cases have different files and questions. The Skill's value is the
workflow and the validator, not any canned answer.
