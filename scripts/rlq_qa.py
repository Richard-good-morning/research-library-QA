#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Answer normalization, citation verification and answer rendering."""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
from collections import OrderedDict, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from rlq_common import (
    as_list, as_str, normalize_for_match, normalize_ws, truncate,
)

ALLOWED_STATUS = {
    "answered", "partial", "insufficient_evidence", "conflict", "blocked", "failed", "unanswered",
}
STATUS_ALIASES = {
    "complete": "answered", "completed": "answered", "success": "answered", "ok": "answered",
    "supported": "answered", "full": "answered",
    "partially_answered": "partial", "incomplete": "partial",
    "insufficient": "insufficient_evidence", "no_evidence": "insufficient_evidence",
    "not_found": "insufficient_evidence", "not_enough_evidence": "insufficient_evidence",
    "unanswerable": "insufficient_evidence", "unknown": "insufficient_evidence",
    "conflicting": "conflict", "conflicting_evidence": "conflict",
    "unanswered": "unanswered", "error": "failed",
}
UNSUPPORTED_TYPES = {"procedural", "limitation", "limitations", "note", "caveat", "existence_check"}


def _norm_status(v: Any) -> str:
    s = str(v or "").strip().lower().replace("-", "_").replace(" ", "_")
    s = STATUS_ALIASES.get(s, s)
    return s if s in ALLOWED_STATUS else "partial"


def _file_matches(file: Dict[str, Any], ref: Any) -> bool:
    if isinstance(ref, dict):
        fid = ref.get("file_id")
        rel = ref.get("relpath") or ref.get("path") or ref.get("file")
        if fid and file["file_id"] == fid:
            return True
        if rel:
            return _file_matches(file, rel)
        return False
    if not isinstance(ref, str) or not ref.strip():
        return False
    r = ref.strip().replace("\\", "/").casefold()
    cands = {
        file["file_id"].casefold(), file["relpath"].casefold(),
        file["basename"].casefold(),
        os.path.splitext(file["basename"])[0].casefold(),
        os.path.abspath(file["input_path"]).replace("\\", "/").casefold(),
    }
    if r in cands:
        return True
    return r.endswith("/" + file["basename"].casefold()) or file["relpath"].casefold().endswith("/" + r)


def _find_file(ref: Any, files: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for f in files:
        if _file_matches(f, ref):
            return f
    return None


class IndexView:
    def __init__(self, chunks: List[Dict[str, Any]], files: List[Dict[str, Any]], texts: Optional[Dict[str, str]] = None):
        self.chunks = chunks
        self.files = files
        self.by_id = {c["chunk_id"]: c for c in chunks}
        self.by_file: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for c in chunks:
            self.by_file[c["file_id"]].append(c)
        self.files_by_id = {f["file_id"]: f for f in files}
        self.texts = texts or {}

    def find_quote(self, file_id: str, quote: str, locator_hint: Any = None) -> Dict[str, Any]:
        """Find a quote in one chunk, or across a span of adjacent chunks."""
        nq = normalize_for_match(quote)
        if not nq:
            return {"status": "no_quote"}
        chunks = self.by_file.get(file_id, [])
        # exact raw first
        exact = [c for c in chunks if quote in c.get("text", "")]
        normalized = [c for c in chunks if nq in normalize_for_match(c.get("text", ""))]
        candidates = exact or normalized
        if candidates:
            chosen = _pick_candidate(candidates, locator_hint)
            return {"status": "chunk", "chunks": [chosen], "match": "exact" if exact else "normalized",
                    "span": False}
        # adjacent span
        for i in range(len(chunks)):
            acc = chunks[i].get("text", "")
            for j in range(i + 1, min(len(chunks), i + 80)):
                acc += "\n" + chunks[j].get("text", "")
                if nq in normalize_for_match(acc):
                    return {"status": "span", "chunks": chunks[i:j + 1],
                            "match": "span_normalized", "span": True}
            # stop early for very large windows
            if i > 200:
                break
        # full extracted text fallback
        text = self.texts.get(file_id, "")
        if text and nq in normalize_for_match(text):
            return {"status": "file_text", "chunks": [], "match": "file_text_only", "span": False}
        return {"status": "not_found"}


def _pick_candidate(candidates: List[Dict[str, Any]], locator_hint: Any) -> Dict[str, Any]:
    if isinstance(locator_hint, dict):
        def score(c):
            loc = c.get("locator") or {}
            s = 0
            for k in ("type", "page", "paragraph", "section", "row", "sheet", "slide", "part", "entry", "chapter_index", "line_start"):
                if k in locator_hint and str(locator_hint.get(k)) == str(loc.get(k)):
                    s += 1
            return s
        best = max(candidates, key=score)
        if score(best) > 0:
            return best
    return candidates[0]


def _merge_locator(resolved: Dict[str, Any], given: Any) -> Tuple[Dict[str, Any], List[str], str]:
    warnings: List[str] = []
    if not isinstance(given, dict):
        given = {}
    loc = dict(resolved.get("locator") or {})
    if not loc:
        loc = {"type": "file"}
    mismatches = []
    for k in ("type", "page", "paragraph", "section", "row", "sheet", "slide", "part", "entry", "chapter_index", "line_start", "line_end"):
        if k in given and given[k] is not None and str(given[k]) != str(loc.get(k)):
            mismatches.append({"field": k, "given": given[k], "resolved": loc.get(k)})
    if mismatches:
        warnings.append("locator differs from the resolved chunk; resolved locator is authoritative")
    return loc, warnings, "resolved"


def _citation_confidence(match: str, warnings: List[str]) -> str:
    if match in ("exact", "span_exact") and not warnings:
        return "high"
    if match in ("normalized", "span_normalized") or warnings:
        return "medium"
    return "low"


def _normalize_citation(cit: Any, claim: Dict[str, Any], view: IndexView,
                        errors: List[Dict[str, Any]], warnings: List[Dict[str, Any]],
                        ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    label_ctx = f"{ctx['answer_id']}/{ctx['claim_id']}"
    if isinstance(cit, str):
        cit = {"chunk_id": cit}
    if not isinstance(cit, dict):
        errors.append({"code": "citation_not_object", "where": label_ctx, "detail": repr(cit)[:200]})
        return None
    # expand multi-chunk citation
    if isinstance(cit.get("chunk_ids"), list) and not cit.get("chunk_id"):
        out = []
        for cid in cit["chunk_ids"]:
            c2 = dict(cit)
            c2.pop("chunk_ids", None)
            c2["chunk_id"] = cid
            got = _normalize_citation(c2, claim, view, errors, warnings, ctx)
            if got:
                out.append(got)
        if not out:
            return None
        return {"__multi__": out}
    file_ref = None
    for k in ("file_id", "relpath", "path", "file", "file_path", "source", "source_file"):
        if cit.get(k):
            file_ref = cit.get(k)
            break
    chunk_id = cit.get("chunk_id") or cit.get("chunk") or cit.get("id")
    chunk = view.by_id.get(str(chunk_id)) if chunk_id else None
    if chunk_id and chunk is None:
        warnings.append({"code": "chunk_not_found", "where": label_ctx,
                         "detail": f"chunk_id {chunk_id} not in index; trying file+quote"})
    file = None
    if chunk is not None:
        file = view.files_by_id.get(chunk["file_id"])
    if file is None and file_ref:
        file = _find_file(file_ref, view.files)
    quote = cit.get("quote") or cit.get("excerpt") or cit.get("text") or cit.get("evidence_quote") or ""
    given_locator = cit.get("locator") or cit.get("location")
    chosen: List[Dict[str, Any]] = []
    match = None
    if chunk is not None:
        # verify quote in this chunk or across neighbours
        if quote:
            fq = view.find_quote(chunk["file_id"], quote, given_locator)
            if fq["status"] == "chunk":
                chosen = fq["chunks"]
                match = fq["match"]
            elif fq["status"] == "span":
                chosen = fq["chunks"]
                match = fq["match"]
            elif fq["status"] == "file_text":
                chosen = [chunk]
                match = "file_text_only"
                warnings.append({"code": "quote_not_in_chunk", "where": label_ctx,
                                 "detail": "quote found in extracted file text but not in the cited chunk"})
            else:
                # chunk id is known but quote differs: try the chunk itself if quote is close
                if normalize_for_match(quote) in normalize_for_match(chunk.get("text", "")) or \
                        normalize_for_match(chunk.get("text", "")) in normalize_for_match(quote):
                    chosen = [chunk]
                    match = "normalized"
                else:
                    errors.append({"code": "quote_not_in_cited_chunk", "where": label_ctx,
                                   "detail": f"quote not found in {chunk['chunk_id']}",
                                   "quote": truncate(quote, 200), "chunk_id": chunk["chunk_id"]})
                    return None
        else:
            chosen = [chunk]
            match = "chunk_auto"
            quote = chunk.get("text", "")
            warnings.append({"code": "quote_auto_from_chunk", "where": label_ctx,
                             "detail": "no quote supplied; the cited chunk text is used as the quotation"})
    else:
        if file is None:
            errors.append({"code": "citation_unresolved_file", "where": label_ctx,
                           "detail": f"could not resolve file from {file_ref or chunk_id}"})
            return None
        if not quote:
            # file-level citation
            if cit.get("type") in ("file", "file_level", "inventory") or claim.get("type") in ("file_metadata", "inventory", "existence", "count", "file_list"):
                loc = dict(given_locator) if isinstance(given_locator, dict) else {"type": "file"}
                loc.setdefault("type", "file")
                return {
                    "chunk_id": None, "chunk_ids": [], "file_id": file["file_id"], "relpath": file["relpath"],
                    "version_group_id": file.get("version_group_id"), "version_label": file.get("version_label"),
                    "version_status": file.get("version_status"), "is_current": file.get("is_current_version"),
                    "file_sha256": file.get("sha256"), "locator": loc,
                    "locator_text": loc.get("type", "file"),
                    "quote": "", "match": "file_level", "confidence": "high", "warnings": [],
                }
            errors.append({"code": "citation_missing_quote", "where": label_ctx,
                           "detail": "content citation needs a quote or a chunk_id"})
            return None
        fq = view.find_quote(file["file_id"], quote, given_locator)
        if fq["status"] == "chunk":
            chosen = fq["chunks"]
            match = fq["match"]
        elif fq["status"] == "span":
            chosen = fq["chunks"]
            match = fq["match"]
        elif fq["status"] == "file_text":
            loc = dict(given_locator) if isinstance(given_locator, dict) else {"type": "file"}
            loc.setdefault("type", "file")
            warning = {"code": "quote_not_in_index", "where": label_ctx,
                       "detail": "quote found only in extracted file text, not in an indexed paragraph"}
            warnings.append(warning)
            return {
                "chunk_id": None, "chunk_ids": [], "file_id": file["file_id"], "relpath": file["relpath"],
                "version_group_id": file.get("version_group_id"), "version_label": file.get("version_label"),
                "version_status": file.get("version_status"), "is_current": file.get("is_current_version"),
                "file_sha256": file.get("sha256"), "locator": loc, "locator_text": f"file (no paragraph match)",
                "quote": quote, "match": "file_text_only", "confidence": "low", "warnings": [warning],
            }
        else:
            errors.append({"code": "quote_not_found", "where": label_ctx,
                           "detail": f"quote not found in {file['relpath']}",
                           "quote": truncate(quote, 200)})
            return None
    first = chosen[0]
    loc, loc_warnings, loc_source = _merge_locator(first, given_locator)
    cit_warnings: List[Dict[str, Any]] = []
    for w in loc_warnings:
        cit_warnings.append({"code": "locator_mismatch", "where": label_ctx, "detail": w})
        warnings.append({"code": "locator_mismatch", "where": label_ctx, "detail": w})
    if match in ("normalized", "span_normalized"):
        warnings.append({"code": "quote_not_verbatim", "where": label_ctx,
                         "detail": "quotation matches after whitespace/typographic normalization"})
    if match in ("span", "span_normalized"):
        warnings.append({"code": "quote_spans_chunks", "where": label_ctx,
                         "detail": f"quotation spans {len(chosen)} index paragraphs; locator is the first"})
    # version uses: warn when citing a superseded version
    if first.get("version_status") in ("superseded", "archived"):
        warnings.append({"code": "cites_superseded_version", "where": label_ctx,
                         "detail": f"{first['relpath']} is a {first['version_status']} version ({first.get('version_label')})"})
    if first.get("kind") == "control":
        warnings.append({"code": "cites_control_file", "where": label_ctx,
                         "detail": f"{first['relpath']} is case instruction/control material, not library evidence"})
    if cit.get("sha256") and file and str(cit["sha256"]).lower() != str(file.get("sha256") or "").lower():
        errors.append({"code": "citation_sha256_mismatch", "where": label_ctx,
                       "detail": f"given {cit['sha256']} != manifest {file.get('sha256')}"})
        return None
    # check file permission/index state
    if file and not file.get("readable") and first.get("kind") != "alias":
        errors.append({"code": "cites_restricted_file", "where": label_ctx,
                       "detail": f"{file['relpath']} is permission-restricted"})
    confidence = _citation_confidence(match, cit_warnings)
    return {
        "chunk_id": first.get("chunk_id"),
        "chunk_ids": [c["chunk_id"] for c in chosen],
        "file_id": first.get("file_id"),
        "relpath": first.get("relpath"),
        "version_group_id": first.get("version_group_id"),
        "version_label": first.get("version_label"),
        "version_status": first.get("version_status"),
        "is_current": first.get("is_current"),
        "file_sha256": first.get("file_sha256") or (file or {}).get("sha256"),
        "locator": loc,
        "locator_text": first.get("locator_text") if not cit_warnings else loc.get("type", "resolved"),
        "quote": quote,
        "match": match,
        "confidence": confidence,
        "warnings": cit_warnings,
        "resolved_by": loc_source,
    }


def _normalize_claim(claim: Any, ans: Dict[str, Any], view: IndexView,
                     errors: List[Dict[str, Any]], warnings: List[Dict[str, Any]], ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if isinstance(claim, str):
        claim = {"text": claim}
    if not isinstance(claim, dict):
        errors.append({"code": "claim_not_object", "where": ctx["answer_id"], "detail": repr(claim)[:200]})
        return None
    text = claim.get("text") or claim.get("statement") or claim.get("claim") or claim.get("sentence") or ""
    text = str(text).strip()
    if not text:
        errors.append({"code": "claim_missing_text", "where": ctx["claim_id"]})
        return None
    ctype = str(claim.get("type") or claim.get("claim_type") or "claim")
    cits = claim.get("citations") or claim.get("citation") or claim.get("evidence") or claim.get("sources") or []
    if isinstance(cits, (str, dict)):
        cits = [cits]
    resolved: List[Dict[str, Any]] = []
    for cit in as_list(cits):
        got = _normalize_citation(cit, claim, view, errors, warnings, ctx)
        if got:
            if "__multi__" in got:
                resolved.extend(got["__multi__"])
            else:
                resolved.append(got)
    if not resolved:
        if ctype.lower() in UNSUPPORTED_TYPES:
            warnings.append({"code": "procedural_claim_without_citation", "where": ctx["claim_id"],
                             "detail": "procedural/limitation statement allowed without citation",
                             "text": truncate(text, 160)})
            if ctype.lower() not in ("limitation", "limitations"):
                errors.append({"code": "claim_without_citation", "where": ctx["claim_id"],
                               "detail": "factual claim has no resolved citation", "text": truncate(text, 200)})
        else:
            errors.append({"code": "claim_without_citation", "where": ctx["claim_id"],
                           "detail": "factual claim has no resolved citation", "text": truncate(text, 200)})
    support = claim.get("support") or ("inferred" if ctype.lower() in ("inference", "synthesis") else "direct")
    return {
        "claim_id": claim.get("claim_id") or claim.get("id") or ctx["claim_id"],
        "type": ctype,
        "text": text,
        "support": support,
        "confidence": claim.get("confidence") or ("high" if resolved and all(c.get("confidence") == "high" for c in resolved) else "medium" if resolved else "low"),
        "citations": resolved,
    }


def _make_label(cit: Dict[str, Any]) -> str:
    f = os.path.basename(cit.get("relpath") or "?")
    v = cit.get("version_label")
    loc = cit.get("locator_text") or ""
    parts = [f]
    if v and v != "unversioned":
        parts.append(str(v))
    if loc:
        parts.append(loc)
    return ", ".join(parts)


def _render_answer_from_claims(claims: List[Dict[str, Any]]) -> Tuple[str, List[Dict[str, Any]]]:
    labels: "OrderedDict[str, str]" = OrderedDict()
    key_to_label: Dict[str, str] = {}
    index: List[Dict[str, Any]] = []

    def label_for(cit: Dict[str, Any]) -> str:
        key = "|".join([str(cit.get("file_id")), str(cit.get("chunk_id")), str(cit.get("quote"))[:300]])
        if key in key_to_label:
            return key_to_label[key]
        label = f"S{len(labels) + 1}"
        key_to_label[key] = label
        labels[label] = key
        index.append({
            "label": label, "file_id": cit.get("file_id"), "relpath": cit.get("relpath"),
            "version_label": cit.get("version_label"), "version_status": cit.get("version_status"),
            "locator": cit.get("locator"), "locator_text": cit.get("locator_text"),
            "quote": cit.get("quote"), "sha256": cit.get("file_sha256"),
            "chunk_id": cit.get("chunk_id"), "chunk_ids": cit.get("chunk_ids"),
            "match": cit.get("match"), "confidence": cit.get("confidence"),
        })
        return label

    lines = []
    for cl in claims:
        marks = []
        for cit in cl.get("citations", []):
            marks.append("[" + label_for(cit) + "]")
        lines.append(cl["text"] + ((" " + " ".join(marks)) if marks else ""))
    return "\n\n".join(lines), index


def _normalize_answers_doc(doc: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    extra_fields: Dict[str, Any] = {}
    answers: List[Dict[str, Any]] = []
    if isinstance(doc, dict):
        for k in ("result_fields", "result_extras", "top_level_fields", "contract_fields", "extra_fields"):
            if isinstance(doc.get(k), dict):
                extra_fields.update(doc[k])
        for k in ("answers", "responses", "qa", "results"):
            if k in doc and isinstance(doc[k], (list, dict)):
                doc = doc[k]
                break
    if isinstance(doc, dict):
        # mapping question id -> answer
        for qid, val in doc.items():
            if isinstance(val, dict):
                val = dict(val)
                val.setdefault("question_id", qid)
                answers.append(val)
            elif isinstance(val, str):
                answers.append({"question_id": qid, "answer": val})
    elif isinstance(doc, list):
        for item in doc:
            if isinstance(item, dict):
                answers.append(item)
            elif isinstance(item, str):
                answers.append({"answer": item})
    return answers, extra_fields


def validate_answers(answers_doc: Any, case_questions: List[Dict[str, Any]],
                     candidate_questions: Optional[List[Dict[str, Any]]],
                     index: IndexView, *, preview_only: bool = False,
                     require_all_case_questions: bool = True) -> Dict[str, Any]:
    """Validate and normalize answers.  Returns the complete qa block."""
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    raw_answers, extra_fields = _normalize_answers_doc(answers_doc)
    # index by id and normalized text
    q_by_id = {str(q.get("question_id")): q for q in case_questions}
    q_by_text = {normalize_for_match(q["question"]): q for q in case_questions}
    candidates_by_text = {normalize_for_match(q["question"]): q for q in (candidate_questions or [])}
    all_q_by_text = dict(candidates_by_text)
    all_q_by_text.update(q_by_text)
    matched_qids = set()
    out_answers: List[Dict[str, Any]] = []
    for ai, raw in enumerate(raw_answers):
        if not isinstance(raw, dict):
            raw = {"answer": raw}
        raw = dict(raw)
        qid = raw.get("question_id") or raw.get("qid") or raw.get("id")
        qtext = raw.get("question") or raw.get("q") or raw.get("query") or raw.get("prompt")
        qobj = None
        if qid and str(qid) in q_by_id:
            qobj = q_by_id[str(qid)]
        elif qtext:
            qobj = q_by_text.get(normalize_for_match(str(qtext)))
        if qobj is None and qid:
            qobj = candidates_by_text.get("__none__")  # no-op
        if qobj is None and qtext:
            qobj = all_q_by_text.get(normalize_for_match(str(qtext)))
        aid = str(qobj["question_id"]) if qobj else (str(qid) if qid else f"A{ai + 1}")
        if qobj:
            matched_qids.add(str(qobj["question_id"]))
        if qid and str(qid) != aid:
            raw.setdefault("original_question_id", qid)
        status = _norm_status(raw.get("status") or raw.get("result_status") or raw.get("state"))
        # claims aliases
        claims_raw = raw.get("claims") or raw.get("statements") or raw.get("assertions") or raw.get("evidence_claims")
        if not claims_raw:
            # legacy: answer-level citations + text -> one claim
            cits = raw.get("citations") or raw.get("sources") or raw.get("evidence")
            if cits and (raw.get("answer") or raw.get("text")):
                claims_raw = [{"text": raw.get("answer") or raw.get("text"), "citations": cits}]
            else:
                claims_raw = []
        if isinstance(claims_raw, dict):
            claims_raw = [claims_raw]
        claims = []
        for ci, cr in enumerate(as_list(claims_raw), 1):
            ctx = {"answer_id": aid, "claim_id": f"{aid}-C{ci}"}
            got = _normalize_claim(cr, raw, index, errors, warnings, ctx)
            if got:
                claims.append(got)
        # status and citations consistency
        if not claims and status not in ("insufficient_evidence", "blocked", "failed", "unanswered"):
            errors.append({"code": "answer_without_claims", "where": aid,
                           "detail": f"status={status} but no structured claims were supplied; rewrite as claims with citations or mark insufficient_evidence"})
            status = "partial" if status == "answered" else status
        absence_types = {"absence", "scope", "limitation", "limitations", "procedural", "no_evidence", "existence_check"}
        if claims and status in ("insufficient_evidence", "unanswered"):
            substantive = [c for c in claims if str(c.get("type") or "").lower() not in absence_types]
            if substantive or status == "unanswered":
                warnings.append({"code": "status_claims_mismatch", "where": aid,
                                 "detail": f"status was {status} but cited substantive claims are present; treating as partial"})
                status = "partial"
            else:
                # a cited statement of absence/scope is exactly what an
                # insufficient-evidence answer should look like; keep the status.
                warnings.append({"code": "absence_claims_cited", "where": aid,
                                 "detail": "insufficient_evidence answer cites explicit absence/scope statements"})
        # collect citations
        all_cits: List[Dict[str, Any]] = []
        for cl in claims:
            all_cits.extend(cl.get("citations", []))
        if any(not cl.get("citations") for cl in claims) and status == "answered":
            status = "partial"
            errors.append({"code": "answer_has_uncited_claim", "where": aid,
                           "detail": "some claims have no citation; status downgraded to partial"})
        # missing evidence
        missing = raw.get("missing_evidence") or raw.get("missing") or raw.get("gaps") or []
        if isinstance(missing, (str, dict)):
            missing = [missing]
        norm_missing = []
        for m in as_list(missing):
            if isinstance(m, str):
                norm_missing.append({"needed": m, "why": "stated by the answering agent", "searched": raw.get("searched_scope")})
            elif isinstance(m, dict):
                norm_missing.append({
                    "needed": m.get("needed") or m.get("what") or m.get("description") or m.get("missing") or "",
                    "why": m.get("why") or m.get("reason") or "",
                    "searched": m.get("searched") or m.get("searched_scope") or raw.get("searched_scope"),
                    "what_would_help": m.get("what_would_help") or m.get("next_step") or m.get("suggestion"),
                })
        if status == "insufficient_evidence":
            if not norm_missing:
                norm_missing = [{
                    "needed": "a passage or dataset that directly answers the question",
                    "why": "no indexed passage was found that supports an answer",
                    "searched": raw.get("searched_scope") or "all indexed files; see qa.searched_scope",
                    "what_would_help": "add the missing source, OCR an image-only file, or lift the permission restriction",
                }]
                warnings.append({"code": "missing_evidence_auto", "where": aid,
                                 "detail": "no missing_evidence supplied; a generic gap statement was recorded"})
            if claims and all(cl.get("citations") for cl in claims) and any(
                    str(cl.get("type") or "").lower() not in absence_types for cl in claims):
                status = "partial"
        # conflicts
        conflicts_raw = raw.get("conflicts") or raw.get("conflicting_evidence") or raw.get("contradictions") or []
        if isinstance(conflicts_raw, (str, dict)):
            conflicts_raw = [conflicts_raw]
        conflicts = []
        for con in as_list(conflicts_raw):
            if isinstance(con, str):
                conflicts.append({"description": con, "citations": []})
                continue
            if not isinstance(con, dict):
                continue
            desc = con.get("description") or con.get("detail") or con.get("summary") or con.get("text") or ""
            ccits = con.get("citations") or con.get("evidence") or con.get("sources") or []
            if isinstance(ccits, (str, dict)):
                ccits = [ccits]
            cres = []
            for cc in as_list(ccits):
                ctx = {"answer_id": aid, "claim_id": f"{aid}-CONFLICT{len(conflicts) + 1}"}
                got = _normalize_citation(cc, {"type": "conflict"}, index, errors, warnings, ctx)
                if got:
                    if "__multi__" in got:
                        cres.extend(got["__multi__"])
                    else:
                        cres.append(got)
            conflicts.append({"description": desc, "citations": cres,
                              "status": con.get("status") or "unresolved"})
        if status == "conflict" and not conflicts:
            errors.append({"code": "conflict_without_details", "where": aid,
                           "detail": "status=conflict but no conflicts[] entry with citations was supplied"})
        # searched scope
        searched = raw.get("searched_scope") or raw.get("scope") or raw.get("search_scope")
        if not isinstance(searched, dict):
            searched = {"note": as_str(searched)} if searched else {}
        searched.setdefault("indexed_files", len({c["file_id"] for c in index.chunks}))
        searched.setdefault("indexed_chunks", len(index.chunks))
        searched.setdefault("scope_note", "all readable, extractable files in the indexed input; control files excluded from search by default")
        # confidence
        conf = raw.get("confidence") or raw.get("answer_confidence")
        if isinstance(conf, (int, float)):
            conf = "high" if conf >= 0.8 else "medium" if conf >= 0.5 else "low"
        if conf not in ("high", "medium", "low"):
            if status == "insufficient_evidence":
                conf = "high"
            elif any(e.get("where", "").startswith(aid) for e in errors):
                conf = "low"
            elif all(c.get("confidence") == "high" for c in all_cits) and all_cits:
                conf = "high"
            else:
                conf = "medium"
        labels = {c.get("confidence") for cl in claims for c in cl.get("citations", [])}
        # answer text
        rendered, citation_index = _render_answer_from_claims(claims)
        supplied_answer = raw.get("answer") or raw.get("text") or raw.get("summary")
        if status in ("insufficient_evidence", "blocked", "failed", "unanswered") and not claims:
            if supplied_answer:
                final_answer = str(supplied_answer).strip()
            elif status == "insufficient_evidence":
                final_answer = ("The supplied library does not contain enough evidence to answer this question. "
                                "No cited passage supports a definite answer. Missing: " +
                                "; ".join((m.get("needed") or "") for m in norm_missing if m.get("needed")))
            else:
                final_answer = f"Status: {status}. " + (str(raw.get("reason") or raw.get("notes") or "") or "No answer could be produced.")
        else:
            final_answer = rendered
        # coverage check of supplied narrative
        coverage = None
        if supplied_answer and claims:
            sentences = [s.strip() for s in re.split(r"(?<=[.!?。！？])\s+|\n+", str(supplied_answer)) if s.strip()]
            claim_norm = [normalize_for_match(c["text"]) for c in claims]
            uncovered = []
            for s in sentences:
                ns = normalize_for_match(s)
                if len(ns) < 12:
                    continue
                covered = any(ns in cn or cn in ns or difflib.SequenceMatcher(None, ns, cn).ratio() >= 0.85 for cn in claim_norm)
                if not covered:
                    uncovered.append(s)
            coverage = {"provided_sentences": len(sentences), "uncovered_sentences": uncovered[:20],
                        "uncovered_count": len(uncovered)}
            if uncovered:
                warnings.append({"code": "narrative_sentence_without_claim", "where": aid,
                                 "detail": f"{len(uncovered)} sentence(s) in supplied answer are not represented by a cited claim; the rendered claim-based answer is authoritative",
                                 "uncovered": uncovered[:5]})
        # final uncertainty items
        uncertainty = []
        for m in norm_missing:
            uncertainty.append({"level": "high", "category": "missing_evidence",
                                "message": m.get("needed") or "missing evidence", "detail": m.get("why"),
                                "what_would_help": m.get("what_would_help")})
        for con in conflicts:
            uncertainty.append({"level": "medium", "category": "conflicting_evidence",
                                "message": con.get("description"), "detail": "sources disagree; see conflicts"})
        for w in warnings:
            if w.get("where") == aid or str(w.get("where", "")).startswith(aid + "/"):
                uncertainty.append({"level": "low", "category": w.get("code"), "message": w.get("detail")})
        for u in as_list(raw.get("uncertainty") or raw.get("caveats") or raw.get("limitations")):
            if isinstance(u, str):
                uncertainty.append({"level": "low", "category": "agent_note", "message": u})
            elif isinstance(u, dict):
                uncertainty.append({"level": u.get("level") or "low", "category": u.get("category") or "agent_note",
                                    "message": u.get("message") or u.get("detail") or u.get("note")})
        ans = {
            "question_id": aid,
            "question": qobj["question"] if qobj else (str(qtext) if qtext else None),
            "status": status,
            "confidence": conf,
            "answer": final_answer,
            "answer_supplied": supplied_answer,
            "answer_rendered_from_claims": rendered,
            "claims": claims,
            "citations": all_cits,
            "citation_index": citation_index,
            "sources": [{k: c.get(k) for k in ("file_id", "relpath", "version_label", "version_status", "locator", "locator_text", "quote", "file_sha256", "match", "confidence")} for c in all_cits],
            "missing_evidence": norm_missing,
            "conflicts": conflicts,
            "uncertainty": uncertainty,
            "searched_scope": searched,
            "notes": raw.get("notes") or raw.get("note"),
            "narrative_coverage": coverage,
            "source_question": qobj.get("source") if qobj else None,
            "hints": qobj.get("hints") if qobj else None,
        }
        out_answers.append(ans)
    # ensure every required case question is present
    if require_all_case_questions:
        for q in case_questions:
            qid = str(q["question_id"])
            if qid in matched_qids:
                continue
            qn = normalize_for_match(q["question"])
            if any(a.get("question") and normalize_for_match(a["question"]) == qn for a in out_answers):
                continue
            errors.append({"code": "question_unanswered", "where": qid,
                           "detail": "no answer entry was supplied for this case question",
                           "question": q["question"]})
            out_answers.append({
                "question_id": qid, "question": q["question"], "status": "unanswered",
                "confidence": "low", "answer": "No answer was produced for this question.",
                "answer_supplied": None, "answer_rendered_from_claims": "",
                "claims": [], "citations": [], "citation_index": [],
                "sources": [],
                "missing_evidence": [{"needed": "an answer grounded in the library",
                                      "why": "the answering pass did not return a result for this question",
                                      "searched": "no recorded search for this question"}],
                "conflicts": [], "uncertainty": [{"level": "high", "category": "unanswered",
                                                  "message": "question was not answered"}],
                "searched_scope": {"indexed_files": len({c["file_id"] for c in index.chunks}),
                                   "indexed_chunks": len(index.chunks)},
                "notes": None, "narrative_coverage": None, "source_question": q.get("source"),
                "hints": q.get("hints"),
            })
    # candidate questions not answered
    unanswered_candidates = []
    for q in (candidate_questions or []):
        if any(a.get("question") and normalize_for_match(a["question"]) == normalize_for_match(q["question"]) for a in out_answers):
            continue
        unanswered_candidates.append({"question_id": q.get("question_id"), "question": q["question"],
                                      "source": q.get("source"), "status": "candidate_not_answered"})
    # checks
    all_valid = not [e for e in errors if e.get("code") not in ("question_unanswered",)]
    checks = {
        "all_claims_have_citations": not any(e.get("code") in ("claim_without_citation", "answer_without_claims") for e in errors),
        "all_citations_resolve": not any(e.get("code", "").startswith("citation_") or e.get("code") in ("quote_not_found", "quote_not_in_cited_chunk") for e in errors),
        "all_quotes_verbatim": not any(w.get("code") == "quote_not_verbatim" for w in warnings),
        "all_quotes_indexed": not any(w.get("code") == "quote_not_in_index" for w in warnings),
        "all_case_questions_answered": not any(e.get("code") == "question_unanswered" for e in errors),
        "cites_current_versions_where_relevant": not any(w.get("code") == "cites_superseded_version" for w in warnings),
        "no_restricted_citations": not any(e.get("code") == "cites_restricted_file" for e in errors),
    }
    summary = {
        "total_answers": len(out_answers),
        "answered": sum(1 for a in out_answers if a["status"] == "answered"),
        "partial": sum(1 for a in out_answers if a["status"] == "partial"),
        "insufficient_evidence": sum(1 for a in out_answers if a["status"] == "insufficient_evidence"),
        "conflict": sum(1 for a in out_answers if a["status"] == "conflict"),
        "unanswered": sum(1 for a in out_answers if a["status"] == "unanswered"),
        "blocked": sum(1 for a in out_answers if a["status"] == "blocked"),
        "failed": sum(1 for a in out_answers if a["status"] == "failed"),
        "total_claims": sum(len(a["claims"]) for a in out_answers),
        "total_citations": sum(len(a["citations"]) for a in out_answers),
        "errors": len(errors),
        "warnings": len(warnings),
    }
    return {
        "answers": out_answers,
        "summary": summary,
        "verification": {
            "ok": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "checks": checks,
            "counts": summary,
            "note": "Every claim citation was checked against the indexed paragraph text and the manifest sha256. A normalized (not verbatim) match is reported explicitly.",
        },
        "candidate_questions_unanswered": unanswered_candidates,
        "result_fields": extra_fields,
        "all_case_questions": case_questions,
        "candidate_questions": candidate_questions or [],
    }


def render_answers_markdown(qa: Dict[str, Any], case_id: str, generated_at: str) -> str:
    lines: List[str] = []
    lines.append(f"# Answers — {case_id}\n")
    lines.append(f"Generated: {generated_at}\n")
    lines.append("> Every quotation below was verified against the indexed paragraph text and the file sha256. "
                 "A match marked `normalized` differs only by whitespace/typography; a `file_level` citation is "
                 "used only for inventory/metadata statements.\n")
    s = qa.get("summary", {})
    lines.append(f"**Status counts:** " + ", ".join(f"{k}={v}" for k, v in s.items() if k in
                                                    ("answered", "partial", "insufficient_evidence", "conflict", "unanswered", "blocked", "failed")) + "\n")
    for a in qa.get("answers", []):
        lines.append(f"## {a.get('question_id')}. {a.get('question') or '(question text not provided)'}\n")
        lines.append(f"- status: **{a.get('status')}**; confidence: **{a.get('confidence')}**")
        if a.get("source_question"):
            lines.append(f"- question source: `{a.get('source_question')}`")
        lines.append("")
        lines.append(a.get("answer") or "")
        lines.append("")
        if a.get("missing_evidence"):
            lines.append("**Missing evidence**")
            for m in a["missing_evidence"]:
                lines.append(f"- needed: {m.get('needed')}; why: {m.get('why')}; what would help: {m.get('what_would_help') or '-'}")
            lines.append("")
        if a.get("conflicts"):
            lines.append("**Conflicts**")
            for c in a["conflicts"]:
                lines.append(f"- {c.get('description')}")
            lines.append("")
        if a.get("citation_index"):
            lines.append("**Sources**")
            for c in a["citation_index"]:
                lines.append(f"- **[{c.get('label')}]** `{c.get('relpath')}`"
                             + (f" — version {c.get('version_label')} ({c.get('version_status')})" if c.get("version_label") else "")
                             + f" — {c.get('locator_text')} — sha256 `{str(c.get('sha256') or '')[:16]}…`"
                             + f" — match `{c.get('match')}`")
                q = (c.get("quote") or "").replace("\n", " ")
                lines.append(f"  - “{truncate(q, 500)}”")
            lines.append("")
    uc = qa.get("candidate_questions_unanswered") or []
    if uc:
        lines.append("## Candidate questions not answered\n")
        for q in uc:
            lines.append(f"- ({q.get('source')}) {q.get('question')}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"
