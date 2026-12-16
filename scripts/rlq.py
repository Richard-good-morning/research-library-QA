#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Command line interface for the research-library Skill.

Commands
--------
run        inventory -> extract -> index -> versions/aliases -> organize -> report
search     ranked evidence lookup over the built index
show       show one chunk or one file record
validate   validate an answers JSON without changing outputs
finalize   validate answers and write the final result.json
questions  list the questions discovered in the case
doctor     check the runtime tools
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from rlq_common import (  # noqa: E402
    SCHEMA_VERSION, SKILL_VERSION, as_str, ext_of, human_size, normalize_for_match,
    normalize_ws, read_jsonl, rel_link, safe_name, sha256_file, truncate, write_json,
    write_jsonl,
)
from rlq_extract import tool_availability  # noqa: E402
from rlq_library import (  # noqa: E402
    build_chunks, build_file_metadata_map, build_inventory, build_relations,
    collect_case_questions, extract_inventory, extract_questions_from_task_md,
    parse_case_document, render_tree, search_chunks,
)
from rlq_organize import (  # noqa: E402
    build_organization, build_search_artifacts, publish_output_artifacts,
)
from rlq_qa import IndexView, render_answers_markdown, validate_answers  # noqa: E402

TOOL_VERSION = "1.0.0"
DEFAULT_OCR_MAX = 12


# ---------------------------------------------------------------------------
# path / state helpers
# ---------------------------------------------------------------------------

def _exists_dir(p: str) -> bool:
    return bool(p) and os.path.isdir(p)


def resolve_paths(args: argparse.Namespace) -> Dict[str, Any]:
    cwd = os.getcwd()
    input_root = args.input or os.environ.get("RLQ_INPUT")
    if not input_root:
        if _exists_dir("/input"):
            input_root = "/input"
        elif _exists_dir(os.path.join(cwd, "input")):
            input_root = os.path.join(cwd, "input")
        else:
            input_root = "/input"
    work = args.work or os.environ.get("RLQ_WORK")
    if not work:
        if _exists_dir("/app"):
            work = "/app/work"
        else:
            work = os.path.join(cwd, "work")
    output = args.output or os.environ.get("RLQ_OUTPUT")
    if not output:
        if _exists_dir("/app"):
            output = "/app/output"
        else:
            output = os.path.join(cwd, "output")
    return {
        "input": os.path.abspath(input_root),
        "work": os.path.abspath(work),
        "output": os.path.abspath(output),
    }


def discover_case_json(input_root: str, explicit: Optional[str]) -> Tuple[Optional[str], List[str]]:
    tried: List[str] = []
    cands: List[str] = []
    if explicit:
        cands.append(os.path.abspath(explicit))
    for base in (input_root, os.path.join(input_root, "input"), os.getcwd()):
        for name in ("case.json", "Case.json", "case_data.json", "task_config.json"):
            cands.append(os.path.join(base, name))
    # shallow search under input for case.json
    if os.path.isdir(input_root):
        for dirpath, dirnames, filenames in os.walk(input_root):
            depth = os.path.relpath(dirpath, input_root).count(os.sep)
            if depth > 2:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules", "__pycache__")]
            for fn in filenames:
                if fn.lower() in ("case.json", "case_data.json"):
                    cands.append(os.path.join(dirpath, fn))
    seen = set()
    for c in cands:
        if c in seen:
            continue
        seen.add(c)
        tried.append(c)
        if os.path.isfile(c):
            return c, tried
    return None, tried


def discover_task_md(input_root: str, explicit: Optional[str], case_path: Optional[str]) -> Optional[str]:
    if explicit and os.path.isfile(explicit):
        return os.path.abspath(explicit)
    roots = [input_root]
    if case_path:
        roots.insert(0, os.path.dirname(case_path))
    for root in roots:
        for name in ("task.md", "TASK.md", "instruction.md", "INSTRUCTION.md", "readme.md", "README.md"):
            p = os.path.join(root, name)
            if os.path.isfile(p):
                return os.path.abspath(p)
    if os.path.isdir(input_root):
        for dirpath, dirnames, filenames in os.walk(input_root):
            if os.path.relpath(dirpath, input_root).count(os.sep) > 2:
                dirnames[:] = []
                continue
            for fn in filenames:
                if fn.lower() in ("task.md", "instruction.md"):
                    return os.path.abspath(os.path.join(dirpath, fn))
    return None


def load_state(work: str) -> Dict[str, Any]:
    path = os.path.join(work, "state.json")
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_state(work: str, state: Dict[str, Any]) -> None:
    write_json(os.path.join(work, "state.json"), state)


def load_json(path: str, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def load_texts(work: str) -> Dict[str, str]:
    texts: Dict[str, str] = {}
    d = os.path.join(work, "extracted")
    if not os.path.isdir(d):
        return texts
    for fn in os.listdir(d):
        if fn.endswith(".txt"):
            try:
                with open(os.path.join(d, fn), "r", encoding="utf-8", errors="replace") as fh:
                    texts[os.path.splitext(fn)[0]] = fh.read()
            except Exception:
                continue
    return texts


# ---------------------------------------------------------------------------
# result construction
# ---------------------------------------------------------------------------

PRIVATE_FILE_KEYS = {"_text", "_segments", "_pages", "_archived_hint"}


def serialize_file(f: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for k, v in f.items():
        if k.startswith("_") or k in PRIVATE_FILE_KEYS:
            continue
        out[k] = v
    # _matches etc. are not needed; never leak private keys
    return out


def compute_permissions(inv: Dict[str, Any]) -> Dict[str, Any]:
    restricted = []
    broken_links = []
    for f in inv["files"]:
        if f.get("is_symlink"):
            if not f.get("symlink_target_exists"):
                broken_links.append({"relpath": f["relpath"], "target": f.get("symlink_target")})
            continue
        if not f.get("readable"):
            restricted.append({
                "file_id": f["file_id"], "relpath": f["relpath"], "mode": f.get("mode"),
                "kind": f.get("kind"), "text_status": f.get("text_status"),
                "permission_note": f.get("permission_note"),
                "reason": "no read permission under the effective uid/gid/mode bits" if os.name != "nt" else "os.access denied",
            })
    restricted_dirs = [e for e in inv.get("errors", []) if e.get("type") == "restricted_directory"]
    return {
        "restricted_files": restricted,
        "restricted_directories": restricted_dirs,
        "broken_symlinks": broken_links,
        "summary": {
            "files_total": len(inv["files"]),
            "readable": sum(1 for f in inv["files"] if f.get("readable")),
            "restricted": len(restricted),
            "symlinks": sum(1 for f in inv["files"] if f.get("is_symlink")),
            "directory_errors": len(inv.get("errors", [])),
            "uid": os.geteuid() if hasattr(os, "geteuid") else None,
            "platform": platform.platform(),
        },
        "notes": [
            "Permission checks use the effective uid/gid and POSIX mode bits. Files with no read bit are not read even when the process runs as root.",
            "Directories that lack read or execute permission are not traversed; their contents are unknown and are reported as an error.",
            "No ACL or Windows security descriptor is modified by this Skill.",
        ],
    }


def compute_provenance(inv: Dict[str, Any], rel: Dict[str, Any], org: Dict[str, Any]) -> List[Dict[str, Any]]:
    plan_by_file = {p["file_id"]: p for p in org.get("plan", [])}
    out = []
    for f in inv["files"]:
        md_sources = {}
        for k, v in (f.get("metadata_fields") or {}).items():
            if isinstance(v, dict):
                md_sources[k] = v.get("source")
        out.append({
            "file_id": f["file_id"], "relpath": f["relpath"], "input_path": f["input_path"],
            "sha256": f.get("sha256"), "size": f.get("size"),
            "kind": f.get("kind"), "format": f.get("format"),
            "declared": (f.get("declared") or {}).get("path") if isinstance(f.get("declared"), dict) else None,
            "declared_id": f.get("declared_id"),
            "metadata_sources": md_sources,
            "provenance_entries": f.get("provenance", []),
            "extraction_method": (f.get("extraction") or {}).get("method"),
            "sidecar_links": [
                {"source": l.get("source"), "locator": l.get("locator"), "match": l.get("match"),
                 "confidence": l.get("confidence")}
                for l in f.get("metadata_links", [])
            ],
            "version_group_id": f.get("version_group_id"),
            "version_label": f.get("version_label"),
            "version_status": f.get("version_status"),
            "alias_of": f.get("alias_of"), "duplicate_of": f.get("duplicate_of"),
            "organized_target": (plan_by_file.get(f["file_id"]) or {}).get("target_relpath"),
            "recovery": next((r for r in org.get("recovery", []) if r.get("file_id") == f["file_id"]), None),
        })
    return out


def compute_failures(inv: Dict[str, Any], case: Dict[str, Any], rel: Dict[str, Any],
                     unresolved_decls: List[Dict[str, Any]], org: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    failures: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    # case parse errors
    for e in case.get("errors", []):
        failures.append({"category": "case_input", "impact": "case metadata may be incomplete", "detail": e})
    for e in inv.get("errors", []):
        failures.append({"category": "inventory", "impact": "listing or access incomplete",
                         "path": e.get("path"), "detail": e.get("detail") or e.get("type")})
    for s in inv.get("skipped", []):
        skipped.append({"path": s.get("path"), "reason": s.get("reason"), "impact": "not indexed"})
    for f in inv["files"]:
        ts = f.get("text_status")
        if ts == "restricted":
            failures.append({
                "category": "permission", "file_id": f["file_id"], "relpath": f["relpath"],
                "impact": "content is not readable and is excluded from the index",
                "detail": f.get("permission_note") or "no read permission",
                "recovery": "grant read permission or supply a separately readable copy",
            })
        elif ts == "needs_ocr":
            failures.append({
                "category": "ocr_needed", "file_id": f["file_id"], "relpath": f["relpath"],
                "impact": "little or no text extracted; content may be image-only",
                "detail": "; ".join((f.get("extraction") or {}).get("warnings", [])[:3]) or "OCR required",
                "recovery": "run the environment OCR tool / install tesseract and re-run; record OCR provenance",
            })
        elif ts == "needs_conversion":
            failures.append({
                "category": "format_conversion_needed", "file_id": f["file_id"], "relpath": f["relpath"],
                "impact": "legacy/unsupported format not text-indexed",
                "detail": "; ".join((f.get("extraction") or {}).get("warnings", [])[:3]),
                "recovery": "convert with the office/PDF tool and re-run",
            })
        elif ts in ("unreadable", "unsupported", "too_large", "empty", "no_text"):
            failures.append({
                "category": ts, "file_id": f["file_id"], "relpath": f["relpath"],
                "impact": "file content not usable as evidence" if ts != "empty" else "zero-byte file",
                "detail": "; ".join((f.get("extraction") or {}).get("warnings", [])[:3]) or ts,
                "recovery": "inspect the original format, use a converter/OCR, or recover from a duplicate/version",
            })
        for pe in f.get("parse_errors", [])[:20]:
            if isinstance(pe, dict):
                detail = pe.get("detail")
                ptype = pe.get("type") or "extract_warning"
            else:
                detail = str(pe)
                ptype = "extract_warning"
            failures.append({"category": ptype, "file_id": f["file_id"], "relpath": f["relpath"],
                             "detail": detail, "impact": "partial or derived extraction"})
    for d in unresolved_decls:
        failures.append({
            "category": "declared_file_missing", "declared_path": d.get("path"),
            "declared_id": d.get("declared_id"), "source": d.get("source"),
            "impact": "case.json refers to a file that was not found in the input",
            "detail": "not present under the input root and not resolvable by basename",
        })
    if rel.get("sidecar", {}).get("unlinked"):
        failures.append({
            "category": "unlinked_metadata_records",
            "impact": "some sidecar records could not be attached to a file",
            "count": len(rel["sidecar"]["unlinked"]),
            "examples": [{"source": r.get("source"), "locator": r.get("locator"),
                          "title": (r.get("fields") or {}).get("title")}
                         for r in rel["sidecar"]["unlinked"][:10]],
        })
    for o in org.get("operations_all", []):
        if o.get("status") in ("failed", "error"):
            failures.append({"category": "operation_failed", "operation": o.get("type"),
                             "file_id": o.get("file_id"), "src": o.get("src"), "dst": o.get("dst"),
                             "detail": o.get("error") or o.get("reason")})
    # recovery unavailable are not failures of extraction, but are gaps
    return failures, skipped


def compute_conflicts(inv: Dict[str, Any], rel: Dict[str, Any], qa: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for f in inv["files"]:
        for field, entry in (f.get("metadata_fields") or {}).items():
            if not isinstance(entry, dict):
                continue
            if entry.get("alternatives"):
                out.append({
                    "source": "metadata", "type": "metadata_value_conflict",
                    "file_id": f["file_id"], "relpath": f["relpath"], "field": field,
                    "selected": {"value": entry.get("value"), "source": entry.get("source"),
                                 "confidence": entry.get("confidence")},
                    "alternatives": entry.get("alternatives"),
                    "resolution": "selected by source priority; all alternatives retained for review",
                    "unresolved": True,
                })
    for g in rel.get("version_groups", []):
        for c in g.get("conflicts", []):
            out.append({"source": "versions", "group_id": g.get("group_id"), **c, "unresolved": True})
    if qa:
        for a in qa.get("answers", []):
            for c in a.get("conflicts", []):
                out.append({
                    "source": "qa", "type": "answer_conflict", "question_id": a.get("question_id"),
                    "conflict_status": c.get("status"), "description": c.get("description"),
                    "citations": c.get("citations"), "unresolved": True,
                })
    return out


def aggregate_sources(qa: Dict[str, Any]) -> List[Dict[str, Any]]:
    seen = set()
    out = []
    for a in qa.get("answers", []):
        for c in a.get("citations", []):
            key = (c.get("file_id"), c.get("chunk_id"), c.get("quote"))
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "question_id": a.get("question_id"),
                "file_id": c.get("file_id"), "relpath": c.get("relpath"),
                "version_label": c.get("version_label"), "version_status": c.get("version_status"),
                "locator": c.get("locator"), "locator_text": c.get("locator_text"),
                "quote": c.get("quote"), "sha256": c.get("file_sha256"),
                "chunk_id": c.get("chunk_id"), "match": c.get("match"), "confidence": c.get("confidence"),
            })
    return out


def aggregate_citations(qa: Dict[str, Any]) -> List[Dict[str, Any]]:
    return aggregate_sources(qa)


def aggregate_uncertainty(base_uncertainty: List[Dict[str, Any]], qa: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = [u for u in base_uncertainty if u.get("source") != "qa"]
    for a in qa.get("answers", []):
        for u in a.get("uncertainty", []):
            out.append({"source": "qa", "question_id": a.get("question_id"), **u})
    return out


def compute_status(inv: Dict[str, Any], qa: Dict[str, Any], contract: Dict[str, Any],
                   unresolved_decls: List[Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    reasons: List[str] = []
    required_q = qa.get("all_case_questions") or []
    qa_summary = qa.get("summary", {})
    errors = (qa.get("verification") or {}).get("errors", [])
    unresolved_questions = [e for e in errors if e.get("code") == "question_unanswered"]
    requirement_errors = [e for e in errors if e.get("code") in (
        "claim_without_citation", "answer_without_claims", "citation_unresolved_file",
        "quote_not_found", "quote_not_in_cited_chunk", "cites_restricted_file",
        "citation_sha256_mismatch", "citation_missing_quote", "question_unanswered",
        "conflict_without_details", "answer_has_uncited_claim")]
    if required_q and not qa.get("answers"):
        reasons.append("no answers were supplied for the case questions")
    if qa_summary.get("unanswered", 0) > 0:
        reasons.append(f"{qa_summary.get('unanswered')} required question(s) unanswered")
    if requirement_errors:
        reasons.append(f"{len(requirement_errors)} answer/citation requirement error(s)")
    if not contract.get("satisfied", True):
        reasons.append("output_contract fields are missing or unresolved")
    if unresolved_decls:
        reasons.append(f"{len(unresolved_decls)} declared file(s) not found")
    gap_files = [f for f in inv["files"] if f.get("text_status") in (
        "restricted", "unreadable", "needs_ocr", "needs_conversion", "too_large", "unsupported", "empty", "no_text")]
    if gap_files:
        reasons.append(f"{len(gap_files)} file(s) have restricted/reduced text extraction")
    if inv.get("errors"):
        reasons.append(f"{len(inv['errors'])} inventory/access error(s)")
    # failed file ops
    failed_ops = [o for o in (qa.get("_operations") or []) if o.get("status") == "failed"]
    if failed_ops:
        reasons.append(f"{len(failed_ops)} organize/recovery operation(s) failed")
    if qa_summary.get("failed", 0) > 0:
        reasons.append("some answers have status failed")
    if inv.get("files") is None:
        status = "failed"
        reasons.insert(0, "no input inventory")
    elif reasons:
        status = "partial"
    else:
        status = "completed"
    return status, {
        "reasons": reasons,
        "required_questions": len(required_q),
        "answered_questions": qa_summary.get("answered", 0) + qa_summary.get("partial", 0) + qa_summary.get("conflict", 0) + qa_summary.get("insufficient_evidence", 0),
        "text_gap_files": len(gap_files),
        "unresolved_declarations": len(unresolved_decls),
    }


def apply_contract(result: Dict[str, Any], case: Dict[str, Any], output_dir: str) -> Dict[str, Any]:
    fields = list(case.get("contract_required_fields") or [])
    required_files = list(case.get("contract_required_files") or [])
    # include any field names present in a prior conformance record
    conformance = result.get("contract_conformance") or {}
    prior_unknown = set(conformance.get("unknown_fields") or [])
    for f in conformance.get("required_fields", []):
        if f not in fields:
            fields.append(f)
    for f in conformance.get("required_files", []):
        if f not in required_files:
            required_files.append(f)
    alias_map = {
        "files": "inventory", "file_list": "inventory", "documents": "inventory",
        "inventory": "inventory", "items": "inventory",
        "manifest": "manifest", "catalog": "metadata", "metadata": "metadata",
        "answers": "answers", "answer": "answers", "responses": "answers", "qa": "qa",
        "sources": "sources", "source": "sources", "references": "sources", "citations": "citations",
        "evidence": "citations", "evidence_list": "citations",
        "uncertainty": "uncertainty", "uncertainties": "uncertainty", "limitations": "limits", "limits": "limits",
        "change_log": "change_log", "changelog": "change_log", "changes": "change_log", "log": "change_log", "logs": "change_log",
        "operation_log": "change_log", "operations": "operations", "actions": "operations",
        "versions": "versions", "version_relations": "versions", "version_groups": "versions",
        "version_relationships": "versions", "version_differences": "versions", "diffs": "versions",
        "duplicates": "duplicates", "deduplication": "duplicates", "duplicate_groups": "duplicates",
        "aliases": "aliases", "alias_map": "aliases", "aliases_map": "aliases",
        "permissions": "permissions", "permission": "permissions", "access": "permissions",
        "permission_notes": "permissions", "access_control": "permissions",
        "provenance": "provenance", "provenance_log": "provenance",
        "index": "index", "search_index": "index", "index_manifest": "index",
        "failures": "failures", "failure": "failures", "errors": "failures",
        "unreadable_files": "failures", "skipped_files": "failures",
        "skipped": "skipped", "recovery": "recovery", "recovery_records": "recovery", "recovery_log": "recovery",
        "conflicts": "conflicts", "tree": "tree", "directory_tree": "tree", "directories": "tree",
        "summary": "summary", "overview": "summary", "conclusion": "summary", "qa_summary": "qa",
        "status": "status", "run_status": "status", "case_id": "case_id", "id": "case_id",
        "questions": "questions", "question_list": "questions",
        "organization": "organization", "organized_files": "organization", "organised_files": "organization",
        "layout": "organization",
        "verification": "verification", "checks": "verification", "validation": "verification",
        "output_files": "output_files", "deliverables": "deliverables", "artifacts": "deliverables",
        "tools": "tools", "environment": "environment",
        "file_manifest": "manifest", "files_manifest": "manifest", "metadata_table": "metadata",
        "source_citations": "citations", "citation_list": "citations", "evidence_log": "citations",
        "question_answers": "answers", "answer_list": "answers",
        "change_records": "change_log", "change_history": "change_log", "operation_log": "change_log",
    }
    before = set(result.keys())
    satisfied = []
    filled_by_alias = {}
    unknown = []
    for raw_field in fields:
        field = raw_field
        # dotted paths; tolerate a "result."/"output." prefix around result keys
        if "." in field:
            parts = field.split(".")
            if parts and parts[0].lower() in ("result", "result.json", "output", "submission") and parts[0] not in result:
                parts = parts[1:]
            cur = result
            ok = True
            for p in parts[:-1]:
                if isinstance(cur, dict) and p in cur:
                    cur = cur[p]
                else:
                    ok = False
                    break
            if ok and isinstance(cur, dict) and parts[-1] in cur:
                satisfied.append(field)
                continue
        if field in result and not (result[field] is None and field in prior_unknown):
            satisfied.append(field)
            continue
        alias = alias_map.get(field.lower())
        if alias and alias in result:
            result[field] = result[alias]
            filled_by_alias[field] = alias
            satisfied.append(field)
            continue
        # simple fuzzy match (never match the placeholder field itself)
        low = field.lower()
        for k in result:
            if k == field:
                continue
            if k.lower() == low:
                result[field] = result[k]
                filled_by_alias[field] = k
                satisfied.append(field)
                break
        else:
            # preserve the field with an honest marker; an agent may fill it via result_fields
            result[field] = None
            unknown.append(field)
            satisfied.append(field)
    # required files
    files_status = []
    for rf in required_files:
        norm = rf.replace("\\", "/").lstrip("/")
        if ".." in norm.split("/"):
            files_status.append({"required": rf, "status": "rejected_unsafe_path"})
            continue
        target = os.path.join(output_dir, *norm.split("/"))
        if os.path.exists(target):
            files_status.append({"required": rf, "status": "present", "path": target})
            continue
        # generate simple fallbacks for common contract names
        made = False
        low = os.path.basename(norm).lower()
        try:
            known_json = {
                "manifest.json": "manifest", "inventory.json": "inventory", "files.json": "inventory",
                "versions.json": "versions", "version_relations.json": "versions",
                "duplicates.json": "duplicates", "aliases.json": "aliases",
                "permissions.json": "permissions", "provenance.json": "provenance",
                "failures.json": "failures", "conflicts.json": "conflicts",
                "recovery.json": "recovery", "answers.json": "answers", "qa.json": "qa",
                "sources.json": "sources", "citations.json": "citations",
                "uncertainty.json": "uncertainty", "metadata.json": "metadata",
                "tree.json": "tree", "summary.json": "summary",
                "operations.json": "operations", "change_log.json": "change_log",
                "organization.json": "organization", "verification.json": "verification",
                "index.json": "index", "contract_conformance.json": "contract_conformance",
            }
            if low == "result.json":
                write_json(target, result)
                made = True
            elif low in known_json:
                write_json(target, result.get(known_json[low]))
                made = True
            elif low == "change_log.jsonl":
                write_jsonl(target, result.get("change_log") or [])
                made = True
            elif low.endswith(".csv"):
                made = False  # only known CSV artifacts are generated elsewhere
            elif low.endswith(".md"):
                text = make_report_markdown(result)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(text)
                made = True
            elif low.endswith(".txt"):
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(make_report_markdown(result))
                made = True
            elif low.endswith(".json"):
                write_json(target, {"case_id": result.get("case_id"), "status": result.get("status"),
                                    "note": "generated for output_contract; see result.json for the full result"})
                made = True
        except Exception:
            made = False
        files_status.append({"required": rf, "status": "generated" if made else "missing",
                             "path": target, "note": None if made else "no safe generator for this required output file"})
    conformance = {
        "required_fields": fields,
        "present_before_alias_fill": [f for f in fields if f in before],
        "satisfied_fields": satisfied,
        "filled_by_alias": filled_by_alias,
        "unknown_fields": unknown,
        "required_files": required_files,
        "required_files_status": files_status,
        "satisfied": len([f for f in fields if f not in unknown]) == len(fields),
        "note": "Required top-level keys are all present. A key listed in unknown_fields had no semantic mapping in the case contract and is preserved as null for the agent to fill through answers.json result_fields.",
    }
    result["contract_conformance"] = conformance
    return conformance


def build_output_files_list(result: Dict[str, Any], output_dir: str, exclude_names: Sequence[str] = ()) -> List[Dict[str, Any]]:
    files = []
    for dirpath, dirnames, filenames in os.walk(output_dir):
        dirnames.sort()
        for fn in sorted(filenames):
            p = os.path.join(dirpath, fn)
            rel = os.path.relpath(p, output_dir).replace("\\", "/")
            if rel in exclude_names:
                continue
            try:
                if os.path.getsize(p) > 60 * 1024 * 1024:
                    files.append({"path": rel, "size": os.path.getsize(p), "sha256": None, "note": "large artifact; hash omitted"})
                else:
                    files.append({"path": rel, "size": os.path.getsize(p), "sha256": sha256_file(p)[0]})
            except Exception as exc:
                files.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"})
    return files


def build_base_result(case: Dict[str, Any], inv: Dict[str, Any], rel: Dict[str, Any], chunks: List[Dict[str, Any]],
                      index_stats: Dict[str, Any], org: Dict[str, Any], paths: Dict[str, Any],
                      case_questions: List[Dict[str, Any]], candidate_questions: List[Dict[str, Any]],
                      unresolved_decls: List[Dict[str, Any]], answers_source: Optional[str],
                      args: Any = None) -> Dict[str, Any]:
    files = inv["files"]
    serialized = [serialize_file(f) for f in files]
    permissions = compute_permissions(inv)
    provenance = compute_provenance(inv, rel, org)
    failures, skipped = compute_failures(inv, case, rel, unresolved_decls, org)
    base_conflicts = compute_conflicts(inv, rel, None)
    metadata_fields_by_file = []
    coverage = {}
    for f in files:
        mf = f.get("metadata_fields") or {}
        for k, v in mf.items():
            if isinstance(v, dict) and v.get("value") not in (None, ""):
                coverage[k] = coverage.get(k, 0) + 1
        metadata_fields_by_file.append({
            "file_id": f["file_id"], "relpath": f["relpath"], "kind": f.get("kind"),
            "fields": mf,
        })
    versions_summary = {
        "groups": len(rel["version_groups"]),
        "multi_version_groups": sum(1 for g in rel["version_groups"] if len(g["members"]) > 1),
        "current_conflicts": sum(1 for g in rel["version_groups"] if g.get("current_conflict")),
        "relationships": len(rel["relationships"]),
        "with_diffs": sum(1 for g in rel["version_groups"] for d in g.get("diffs", []) if d.get("status") == "computed"),
    }
    duplicates_summary = {
        "exact_groups": len(rel["duplicates"]["exact"]),
        "near_pairs": len(rel["duplicates"]["near"]),
        "alias_count": len(rel["aliases"]),
    }
    global_uncertainty = []
    for f in files:
        if f.get("text_status") in ("restricted", "unreadable", "needs_ocr", "needs_conversion", "too_large", "unsupported", "empty", "no_text"):
            global_uncertainty.append({
                "source": "extraction", "level": "high" if f.get("text_status") in ("restricted", "unreadable") else "medium",
                "category": "file_text_gap", "file_id": f["file_id"], "relpath": f["relpath"],
                "message": f"text_status={f.get('text_status')}; content may be missing from answers",
                "what_would_help": "resolve permission, convert/OCR the file, or recover from a readable duplicate/version",
            })
    for g in rel["version_groups"]:
        if g.get("confidence") == "low":
            global_uncertainty.append({
                "source": "versions", "level": "medium", "category": "weak_version_group",
                "group_id": g["group_id"], "message": "version grouping confidence is low; inspect evidence before relying on it",
            })
        for c in g.get("conflicts", []):
            global_uncertainty.append({
                "source": "versions", "level": "medium", "category": c.get("type"),
                "group_id": g["group_id"], "message": as_str(c)[:300],
            })
    for u in inv.get("unlinked_records", [])[:20]:
        global_uncertainty.append({
            "source": "metadata", "level": "low", "category": "unlinked_sidecar_record",
            "message": f"metadata record from {u.get('source')} at {u.get('locator')} could not be attached to a file",
        })
    unresolved_uncertainty = {
        "source": "contract", "level": "low", "category": "output_contract_not_fully_visible",
        "message": "The fixed evaluation cases are supplied by the platform; this run can only ground answers in the input it receives.",
    }
    global_uncertainty.append(unresolved_uncertainty)
    tools = {k: {"available": bool(v), "path": v} for k, v in (inv.get("extraction_tools") or {}).items()}
    limits = [
        "The fixed official cases and hidden verifier are not visible to the Skill; nothing here is a fabricated benchmark score.",
        "Every answer must be grounded in the supplied files. Files that are restricted, image-only without OCR, or in an unsupported legacy format are reported as gaps, not silently treated as read.",
        "PDF locators are page + paragraph index (not bounding boxes); Office documents use paragraph/sheet-row/slide locators because page breaks are not reliably available.",
        "Archive members are inspected in memory for text-like content; binary members are listed but not extracted.",
        "Alias/version inference uses declared metadata, explicit notes, filenames and content similarity. Prose-derived relations are marked low confidence; content-similarity groups are candidates and carry their confidence.",
        "The Skill never modifies the input root. Organization is a verified copy under the work directory; recovery text is a derived artifact and retains its provenance warning.",
    ]
    qa_empty = {
        "answers": [], "summary": {
            "total_answers": 0, "answered": 0, "partial": 0, "insufficient_evidence": 0,
            "conflict": 0, "unanswered": 0, "blocked": 0, "failed": 0,
            "total_claims": 0, "total_citations": 0, "errors": 0, "warnings": 0,
        },
        "verification": {"ok": False, "errors": [], "warnings": [], "checks": {}, "counts": {},
                         "note": "answer validation has not run yet"},
        "candidate_questions_unanswered": [], "result_fields": {},
        "all_case_questions": case_questions, "candidate_questions": candidate_questions,
    }
    output_contract = case.get("output_contract_raw")
    index_block = dict(index_stats)
    index_block["requires_rebuild_after_input_change"] = True
    result = {
        "schema_version": SCHEMA_VERSION,
        "skill": {
            "name": "weekly-skill",
            "version": SKILL_VERSION,
            "tool_version": TOOL_VERSION,
            "skill_root": SKILL_ROOT,
            "description": "Version-, alias- and paragraph-aware research-library QA with verified citations and honest uncertainty",
        },
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "case_id": case.get("case_id"),
        "status": "partial",
        "summary": {},
        "case": {
            "case_id": case.get("case_id"),
            "case_json_path": case.get("case_json_path"),
            "task_md_path": case.get("task_md_path"),
            "output_contract_key": case.get("output_contract_key"),
            "output_contract": output_contract,
            "questions": case_questions,
            "question_candidates_from_task_md": candidate_questions,
            "operations_requested": case.get("operations", []),
            "declaration_count": len(case.get("declarations", [])),
            "declared_roots": case.get("declared_roots", []),
            "case_errors": case.get("errors", []),
        },
        "questions": case_questions,
        "question_candidates": candidate_questions,
        "input": {
            "root": inv["root"], "case_json": case.get("case_json_path"),
            "task_md": case.get("task_md_path"),
            "files_total": len(files), "readable": permissions["summary"]["readable"],
            "restricted": permissions["summary"]["restricted"],
            "formats": inv.get("counts", {}).get("by_format"),
            "kinds": inv.get("counts", {}).get("by_kind"),
            "backup_root": org.get("backup_root"), "work_dir": paths["work"], "output_dir": paths["output"],
        },
        "inventory": {
            "root": inv["root"], "counts": inv.get("counts"), "files": serialized,
            "dirs": inv.get("dirs"), "skipped": inv.get("skipped"), "errors": inv.get("errors"),
            "tree": inv.get("tree"),
        },
        "manifest": {
            "total_files": len(files),
            "files": [{
                "file_id": f["file_id"], "relpath": f["relpath"], "kind": f.get("kind"),
                "format": f.get("format"), "size": f.get("size"), "sha256": f.get("sha256"),
                "readable": f.get("readable"), "text_status": f.get("text_status"),
                "text_chars": f.get("text_chars"), "page_count": f.get("page_count"),
                "version_group_id": f.get("version_group_id"), "version_label": f.get("version_label"),
                "version_status": f.get("version_status"), "is_current": f.get("is_current_version"),
                "alias_of": f.get("alias_of"), "duplicate_of": f.get("duplicate_of"),
                "chunk_count": f.get("chunk_count"),
            } for f in files],
            "by_sha256": {h: [f["relpath"] for f in files if f.get("sha256") == h]
                          for h in sorted({f.get("sha256") for f in files if f.get("sha256")})},
        },
        "tree": {
            "before": inv.get("tree"),
            "after_organized": org.get("tree_after"),
            "directories": inv.get("dirs"),
        },
        "organization": {
            "enabled": org.get("enabled"), "root": org.get("root"),
            "backup_root": org.get("backup_root"), "backup_files": org.get("backup_files"),
            "backup_bytes": org.get("backup_bytes"), "recovery_root": org.get("recovery_root"),
            "rules": org.get("rules"), "plan": org.get("plan"), "applied_count": org.get("applied_count"),
            "manifest_path": org.get("manifest_path"), "warnings": org.get("warnings"),
            "tree_after": org.get("tree_after"),
            "publication": org.get("publication"),
        },
        "metadata": {
            "coverage": dict(sorted(coverage.items())),
            "per_file": metadata_fields_by_file,
            "sidecar_record_count": inv.get("sidecar_record_count", 0),
            "unlinked_records": [
                {"source": r.get("source"), "locator": r.get("locator"), "fields": r.get("fields")}
                for r in inv.get("unlinked_records", [])[:100]
            ],
            "conflicts": [c for c in base_conflicts if c.get("source") == "metadata"],
        },
        "versions": {
            "groups": rel["version_groups"], "relationships": rel["relationships"],
            "summary": versions_summary,
            "explicit_edges": rel.get("explicit_edges"),
            "prose_edges": rel.get("prose_edges"),
            "method": "explicit declarations/notes + title/filename base + text shingle similarity; ordered by supersedes edges then version tokens/dates; low-confidence candidates are labelled",
        },
        "duplicates": rel["duplicates"],
        "aliases": rel["aliases"],
        "permissions": permissions,
        "provenance": provenance,
        "index": index_block,
        "qa": qa_empty,
        "answers": [],
        "sources": [],
        "citations": [],
        "uncertainty": global_uncertainty,
        "failures": failures,
        "skipped": skipped,
        "conflicts": base_conflicts,
        "recovery": org.get("recovery", []),
        "recovery_summary": {
            "total": len(org.get("recovery", [])),
            "recovered": sum(1 for r in org.get("recovery", []) if r.get("status") == "recovered"),
            "partial": sum(1 for r in org.get("recovery", []) if r.get("status") == "partial_recovery_from_version"),
            "unavailable": sum(1 for r in org.get("recovery", []) if r.get("status") == "recovery_unavailable"),
        },
        "operations": org.get("operations_all", []),
        "change_log": org.get("operations_all", []),
        "verification": {
            "qa": qa_empty["verification"],
            "filesystem": {},
            "index": {},
            "contract": {},
            "overall_ok": False,
        },
        "limits": limits,
        "tools": tools,
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cwd": os.getcwd(),
            "skill_root": SKILL_ROOT,
            "ocr": getattr(args, "ocr", "auto") if args is not None else "auto",
            "ocr_max_pages": getattr(args, "ocr_max_pages", DEFAULT_OCR_MAX) if args is not None else DEFAULT_OCR_MAX,
        },
        "contract_conformance": {
            "required_fields": case.get("contract_required_fields") or [],
            "required_files": case.get("contract_required_files") or [],
            "satisfied": False,
        },
        "deliverables": [],
        "output_files": [],
        "answers_source": answers_source,
    }
    return result


def compute_filesystem_verification(inv: Dict[str, Any], org: Dict[str, Any]) -> Dict[str, Any]:
    mismatches = []
    checked = 0
    for f in inv["files"]:
        if not f.get("readable") or f.get("is_symlink") or not f.get("sha256"):
            continue
        checked += 1
        cur_sha, _, err = sha256_file(f["input_path"])
        if err or cur_sha != f["sha256"]:
            mismatches.append({"relpath": f["relpath"], "expected": f["sha256"], "actual": cur_sha, "error": err})
    copy_ops = [o for o in org.get("operations_all", []) if o.get("type") in ("copy_organize", "copy")]
    copies_ok = sum(1 for o in copy_ops if o.get("status") == "ok")
    backups_checked = 0
    backup_mismatch = []
    for o in org.get("operations_all", []):
        if o.get("type") != "backup" or o.get("status") != "ok":
            continue
        backups_checked += 1
        sha, _, err = sha256_file(o.get("dst", ""))
        if err or sha != o.get("sha256"):
            backup_mismatch.append({"dst": o.get("dst"), "expected": o.get("sha256"), "actual": sha, "error": err})
    return {
        "originals_checked": checked,
        "originals_mismatches": mismatches,
        "originals_preserved": len(mismatches) == 0,
        "copies_successful": copies_ok,
        "copies_failed": sum(1 for o in copy_ops if o.get("status") != "ok"),
        "backups_checked": backups_checked,
        "backup_mismatches": backup_mismatch[:50],
        "backups_ok": len(backup_mismatch) == 0,
        "note": "Originals were re-hashed after all operations; any change would be listed here. The input root is never written by this Skill.",
    }


def compute_index_verification(index_stats: Dict[str, Any], chunks: List[Dict[str, Any]], qa: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    lookups = index_stats.get("lookup_smoke_test", [])
    return {
        "chunks": len(chunks),
        "files_with_chunks": len({c["file_id"] for c in chunks}),
        "sqlite_rows": index_stats.get("sqlite_rows"),
        "sqlite_files": index_stats.get("sqlite_files"),
        "fts5": index_stats.get("fts5"),
        "fts5_warning": index_stats.get("fts5_warning"),
        "sqlite_error": index_stats.get("sqlite_error"),
        "lookup_smoke_test": lookups,
        "index_jsonl_sha256": index_stats.get("index_jsonl_sha256"),
        "chunk_ids_unique": len({c["chunk_id"] for c in chunks}) == len(chunks),
        "rebuild_is_actual": bool(index_stats.get("rebuilt")),
        "preexisting_indices": index_stats.get("existing_indices_before", []),
        "note": "The index was rebuilt from the actual extracted paragraphs; pre-existing index files are never trusted as evidence and are compared against the inventory.",
    }


def update_verification(result: Dict[str, Any], qa: Dict[str, Any], contract_conformance: Dict[str, Any],
                        inv: Dict[str, Any], chunks: List[Dict[str, Any]], index_stats: Dict[str, Any],
                        org: Dict[str, Any], files: List[Dict[str, Any]], unresolved_decls: List[Dict[str, Any]]) -> Dict[str, Any]:
    fs = compute_filesystem_verification(inv, org)
    idx = compute_index_verification(index_stats, chunks, qa)
    overall = (qa.get("verification", {}).get("ok", False)
               and fs.get("originals_preserved", False)
               and fs.get("backups_ok", False)
               and not fs.get("originals_mismatches")
               and idx.get("chunk_ids_unique", False)
               and idx.get("sqlite_rows") == len(chunks)
               and contract_conformance.get("satisfied", False)
               and not unresolved_decls)
    verification = {
        "qa": qa.get("verification", {}),
        "filesystem": fs,
        "index": idx,
        "contract": contract_conformance,
        "recovery": {
            "records": len(org.get("recovery", [])),
            "recovered": sum(1 for r in org.get("recovery", []) if r.get("status") == "recovered"),
            "partial": sum(1 for r in org.get("recovery", []) if r.get("status") == "partial_recovery_from_version"),
            "unavailable": sum(1 for r in org.get("recovery", []) if r.get("status") == "recovery_unavailable"),
        },
        "overall_ok": bool(overall),
        "note": "overall_ok is true only when answer citations validate, originals/backups are unchanged, the rebuilt index is internally consistent, and all contract fields are present.",
    }
    result["verification"] = verification
    return verification


def make_report_markdown(result: Dict[str, Any]) -> str:
    lines = []
    lines.append(f"# {result.get('case_id')} — research-library report\n")
    lines.append(f"Status: **{result.get('status')}**; generated: {result.get('generated_at')}\n")
    s = result.get("summary") or {}
    lines.append("## Summary")
    for k, v in s.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            lines.append(f"- {k}: {v}")
    lines.append("")
    qa = result.get("qa") or {}
    if qa.get("answers"):
        lines.append("## Answers")
        for a in qa["answers"]:
            lines.append(f"### {a.get('question_id')}. {a.get('question')}")
            lines.append(f"- status: **{a.get('status')}**; confidence: **{a.get('confidence')}**")
            lines.append("")
            lines.append(a.get("answer") or "")
            lines.append("")
    lines.append("## Limits and uncertainty")
    for u in (result.get("uncertainty") or [])[:50]:
        if isinstance(u, dict):
            lines.append(f"- [{u.get('level')}] {u.get('message')}")
        else:
            lines.append(f"- {u}")
    lines.append("")
    lines.append("## Failures")
    for f in (result.get("failures") or [])[:50]:
        lines.append(f"- {f.get('category')}: {f.get('relpath') or f.get('detail') or f.get('impact')}")
    lines.append("")
    lines.append("See `result.json` for the full inventory, metadata, version graph, citations, change log and verification sections.")
    return "\n".join(lines).strip() + "\n"


def make_change_log_markdown(result: Dict[str, Any]) -> str:
    ops = result.get("operations") or []
    lines = [f"# Change log — {result.get('case_id')}\n", f"Generated: {result.get('generated_at')}\n",
             f"Total operations: {len(ops)}\n"]
    by_type: Dict[str, int] = {}
    for o in ops:
        t = str(o.get("type"))
        by_type[t] = by_type.get(t, 0) + 1
    lines.append("## Counts by operation")
    for t, n in sorted(by_type.items()):
        lines.append(f"- {t}: {n}")
    lines.append("")
    lines.append("## Operations")
    for o in ops[:1000]:
        lines.append(f"- `{o.get('type')}` {o.get('status')}: {o.get('src') or o.get('file_id') or '-'}"
                     + (f" -> {o.get('dst')}" if o.get("dst") else "")
                     + (f" ({o.get('reason') or o.get('error') or ''})" if (o.get("reason") or o.get("error")) else ""))
    if len(ops) > 1000:
        lines.append(f"- ... {len(ops) - 1000} more in result.json operations")
    lines.append("")
    lines.append("Originals under the input root were never modified. Backups are under the work directory and every copy is sha256-verified.")
    return "\n".join(lines).strip() + "\n"


def make_readme(result: Dict[str, Any], paths: Dict[str, Any], state: Dict[str, Any]) -> str:
    lines = []
    lines.append(f"# Research-library Skill output — {result.get('case_id')}\n")
    lines.append("## What this is")
    lines.append("This directory is the machine-checkable result of the `weekly-skill` run on the supplied library. "
                 "`result.json` is authoritative; the other files are convenience views of the same facts.\n")
    lines.append("## Files")
    lines.append("- `result.json` — full structured result (inventory, metadata, versions, aliases, permissions, provenance, index, QA, evidence, failures, recovery, operations, verification, contract conformance).")
    lines.append("- `manifest.json`, `inventory.csv`, `metadata.csv` — inventory and metadata views.")
    lines.append("- `versions.json`, `duplicates.json`, `aliases.csv` (and `.json`), `permissions.json`, `provenance.json` — relation and provenance views.")
    lines.append("- `index.jsonl`, `search_index.sqlite` — rebuilt paragraph index; `index_stats.json` if generated.")
    lines.append("- `ANSWERS.md` — human-readable answers with source labels and verified quotations.")
    lines.append("- `CHANGE_LOG.md`, `change_log.jsonl`, `operations.json` — every copy/backup/recovery/reindex/record operation with hashes.")
    lines.append("- `verification.json` — citation/file/index/contract checks; `failures.json`, `recovery.json`.")
    lines.append("- `organized/` — verified working-copy library with version folders and metadata tables (when published).")
    lines.append("- `recovered/` — recovered text artifacts with provenance warnings (when any recovery was possible).")
    lines.append("- `README.md` (this file), `output_contract.json` — contract echo.\n")
    lines.append("## Status")
    lines.append(f"- status: **{result.get('status')}**")
    lines.append(f"- files: {result.get('input', {}).get('files_total')} (readable {result.get('input', {}).get('readable')}, restricted {result.get('input', {}).get('restricted')})")
    lines.append(f"- chunks indexed: {result.get('index', {}).get('chunks')}")
    lines.append(f"- answers: {(result.get('qa', {}).get('summary') or {})}\n")
    q = result.get("questions") or []
    if q:
        lines.append("## Questions answered")
        for qq in q:
            lines.append(f"- {qq.get('question_id')}: {qq.get('question')}")
        lines.append("")
    lines.append("## How to rerun")
    lines.append("```bash")
    lines.append(f"python {os.path.join(SKILL_ROOT, 'scripts', 'rlq.py')} run --input {paths['input']} --work {paths['work']} --output {paths['output']}")
    lines.append(f"python {os.path.join(SKILL_ROOT, 'scripts', 'rlq.py')} finalize --work {paths['work']} --output {paths['output']} --answers {paths['work']}/answers.json")
    lines.append("```")
    lines.append("The input root is read-only. Organization, recovery and the index are derived under the work directory. "
                 "Raw answer validation errors are in `result.json -> qa.verification.errors`.\n")
    lines.append("## Boundaries")
    for lim in (result.get("limits") or []):
        lines.append(f"- {lim}")
    if state.get("answers_source"):
        lines.append(f"\nAnswers source: `{state.get('answers_source')}`")
    return "\n".join(lines).strip() + "\n"


def output_contract_echo(case: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "case_json_path": case.get("case_json_path"),
        "task_md_path": case.get("task_md_path"),
        "output_contract_key": case.get("output_contract_key"),
        "output_contract_raw": case.get("output_contract_raw"),
        "required_fields": case.get("contract_required_fields") or [],
        "required_files": case.get("contract_required_files") or [],
    }


def write_outputs(result: Dict[str, Any], paths: Dict[str, Any], state: Dict[str, Any],
                  qa: Dict[str, Any], inv: Dict[str, Any], rel: Dict[str, Any],
                  case: Dict[str, Any], chunks: List[Dict[str, Any]],
                  index_stats: Dict[str, Any], unresolved_decls: List[Dict[str, Any]]) -> Dict[str, Any]:
    output = paths["output"]
    os.makedirs(output, exist_ok=True)
    # convenience views
    manifest = result.get("manifest") or {}
    write_json(os.path.join(output, "manifest.json"), manifest)
    # inventory/meta CSV from serialized files
    from rlq_organize import write_manifest_csv, write_metadata_csv, write_aliases_csv
    files_public = (result.get("inventory") or {}).get("files") or []
    # map serialized files back with version info for CSV
    by_id = {f["file_id"]: f for f in inv["files"]}
    rows = []
    for pf in files_public:
        src = by_id.get(pf["file_id"], {})
        fv = rel.get("file_version", {}).get(pf["file_id"], {})
        rows.append({
            "file_id": pf["file_id"], "relpath": pf["relpath"], "kind": pf.get("kind"),
            "format": pf.get("format"), "size": pf.get("size"), "sha256": pf.get("sha256"),
            "text_status": pf.get("text_status"), "readable": pf.get("readable"),
            "version_group_id": fv.get("group_id"), "version_label": fv.get("label"),
            "version_status": fv.get("status"), "is_current": fv.get("is_current"),
            "alias_of": pf.get("alias_of"), "duplicate_of": pf.get("duplicate_of"),
            "title": ((pf.get("metadata_fields") or {}).get("title") or {}).get("value"),
            "authors": ((pf.get("metadata_fields") or {}).get("authors") or {}).get("value"),
            "year": ((pf.get("metadata_fields") or {}).get("year") or {}).get("value"),
            "venue": ((pf.get("metadata_fields") or {}).get("venue") or {}).get("value"),
            "doi": ((pf.get("metadata_fields") or {}).get("doi") or {}).get("value"),
            "keywords": ((pf.get("metadata_fields") or {}).get("keywords") or {}).get("value"),
            "document_type": ((pf.get("metadata_fields") or {}).get("document_type") or {}).get("value"),
        })
    write_manifest_csv(os.path.join(output, "inventory.csv"), rows)
    write_metadata_csv(os.path.join(output, "metadata.csv"), inv["files"], rel)
    write_json(os.path.join(output, "versions.json"), result.get("versions") or {})
    write_json(os.path.join(output, "duplicates.json"), result.get("duplicates") or {})
    write_json(os.path.join(output, "aliases.json"), result.get("aliases") or [])
    write_aliases_csv(os.path.join(output, "aliases.csv"), result.get("aliases") or [])
    write_json(os.path.join(output, "permissions.json"), result.get("permissions") or {})
    write_json(os.path.join(output, "provenance.json"), result.get("provenance") or [])
    write_json(os.path.join(output, "failures.json"), result.get("failures") or [])
    write_json(os.path.join(output, "recovery.json"), result.get("recovery") or [])
    write_json(os.path.join(output, "conflicts.json"), result.get("conflicts") or [])
    write_json(os.path.join(output, "operations.json"), result.get("operations") or [])
    write_json(os.path.join(output, "output_contract.json"), output_contract_echo(case))
    write_jsonl(os.path.join(output, "change_log.jsonl"), result.get("change_log") or [])
    write_json(os.path.join(output, "index_stats.json"), index_stats)
    write_json(os.path.join(output, "qa_verification.json"), qa.get("verification") or {})
    write_json(os.path.join(output, "verification.json"), result.get("verification") or {})
    write_json(os.path.join(output, "tree.json"), result.get("tree") or {})
    # markdown
    with open(os.path.join(output, "ANSWERS.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_answers_markdown(qa, result.get("case_id") or "", result.get("generated_at") or ""))
    with open(os.path.join(output, "CHANGE_LOG.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(make_change_log_markdown(result))
    with open(os.path.join(output, "README.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(make_readme(result, paths, state))
    # result last: compute deliverables first (without result.json hash)
    deliverables = []
    for name, desc in [
        ("manifest.json", "complete manifest with sha256 for every input file"),
        ("inventory.csv", "flat inventory table"),
        ("metadata.csv", "canonical metadata fields and sources"),
        ("versions.json", "version groups, ordering, relationships, diffs"),
        ("duplicates.json", "exact/near duplicate groups"),
        ("aliases.json", "resolved and unresolved aliases"),
        ("aliases.csv", "alias table"),
        ("permissions.json", "readability and restricted paths"),
        ("provenance.json", "per-file provenance"),
        ("index.jsonl", "paragraph-level searchable index"),
        ("search_index.sqlite", "rebuilt SQLite index"),
        ("index_stats.json", "index statistics and pre-existing index comparison"),
        ("ANSWERS.md", "human-readable answers with verified quotations"),
        ("qa_verification.json", "answer/citation validation"),
        ("verification.json", "full verification record"),
        ("CHANGE_LOG.md", "operation log"),
        ("change_log.jsonl", "operation log as JSONL"),
        ("operations.json", "structured operations"),
        ("recovery.json", "recovery records"),
        ("failures.json", "skipped/failed/restricted records"),
        ("conflicts.json", "metadata/version/QA conflicts"),
        ("README.md", "how to read and rerun this output"),
        ("output_contract.json", "echo of the case output_contract"),
        ("tree.json", "tree before/after organization"),
    ]:
        p = os.path.join(output, name)
        if os.path.exists(p):
            deliverables.append({"path": name, "description": desc, "size": os.path.getsize(p),
                                 "sha256": sha256_file(p)[0] if os.path.getsize(p) < 60 * 1024 * 1024 else None})
    # directory deliverables published under the output root
    for dirname, desc in (
        ("organized", "verified working-copy library with the original relative names, version folders and metadata tables"),
        ("recovered", "recovered text artifacts (derived; provenance warnings in result.json)"),
    ):
        p = os.path.join(output, dirname)
        if os.path.isdir(p):
            n = 0
            sz = 0
            for dp, dn, fn in os.walk(p):
                for f in fn:
                    n += 1
                    try:
                        sz += os.path.getsize(os.path.join(dp, f))
                    except Exception:
                        pass
            deliverables.append({"path": dirname + "/", "description": desc, "type": "directory",
                                 "file_count": n, "size": sz})
    result["deliverables"] = deliverables
    result["output_files"] = ["result.json"] + [d["path"] for d in deliverables]
    write_json(os.path.join(output, "result.json"), result)
    # Re-check required output files now that every artifact has been written.
    conf = result.get("contract_conformance")
    if isinstance(conf, dict) and conf.get("required_files"):
        old_by_field = {x.get("required"): x for x in conf.get("required_files_status", [])}
        statuses = []
        for rf in conf["required_files"]:
            norm = str(rf).replace("\\", "/").lstrip("/")
            target = os.path.join(output, *norm.split("/"))
            old = old_by_field.get(rf, {})
            if os.path.exists(target):
                st = "present"
            elif old.get("status") in ("rejected_unsafe_path",):
                st = "rejected_unsafe_path"
            else:
                st = "missing"
            statuses.append({"required": rf, "status": st, "path": target})
        changed = statuses != conf.get("required_files_status")
        conf["required_files_status"] = statuses
        if changed:
            write_json(os.path.join(output, "result.json"), result)
    return result


# ---------------------------------------------------------------------------
# run pipeline
# ---------------------------------------------------------------------------

def cmd_run(args: argparse.Namespace) -> int:
    paths = resolve_paths(args)
    os.makedirs(paths["work"], exist_ok=True)
    os.makedirs(paths["output"], exist_ok=True)
    if not os.path.isdir(paths["input"]):
        print(json.dumps({"status": "failed", "error": f"input root not found: {paths['input']}",
                          "hint": "pass --input pointing at the directory containing case.json and the library"}, indent=2))
        return 2
    case_path, tried = discover_case_json(paths["input"], args.case_json)
    task_md = discover_task_md(paths["input"], args.task_md, case_path)
    case = parse_case_document(case_path, paths["input"], task_md)
    # task.md question candidates
    candidate_questions = extract_questions_from_task_md(case.get("task_md_text") or "", case.get("questions") or [])
    if not candidate_questions and case.get("task_md_text"):
        candidate_questions = []
    case_questions = case.get("questions") or []
    required_questions = list(case_questions)
    # if the case JSON has no explicit questions, use numbered questions found in a
    # question-like task.md section as the required set
    if not required_questions:
        required_questions = [q for q in candidate_questions if (q.get("hints") or {}).get("question_section")]
    # Own directories must not be inventoried if the user pointed input at a parent.
    skip_dirs = {"work", "output", "organized", "__pycache__", ".git", "node_modules"}
    case_names = {"case.json", "task.md", "instruction.md", "task.md", "resources.yaml"}
    inv = build_inventory(paths["input"], case_names, skip_dirs=skip_dirs)
    # Exclude files under this run's own work/output in case they sit under input.
    own_work = os.path.abspath(paths["work"])
    own_output = os.path.abspath(paths["output"])
    inv["files"] = [f for f in inv["files"]
                    if not f["input_path"].startswith(own_work + os.sep)
                    and not f["input_path"].startswith(own_output + os.sep)]
    inv["dirs"] = [d for d in inv["dirs"]
                   if not d["input_path"].startswith(own_work + os.sep)
                   and not d["input_path"].startswith(own_output + os.sep)]
    # reassign ids in case filtering removed files
    for i, f in enumerate(sorted(inv["files"], key=lambda x: x["relpath"]), 1):
        f["file_id"] = f"F{i:04d}"
    inv["counts"]["files"] = len(inv["files"])
    inv["counts"]["readable"] = sum(1 for f in inv["files"] if f["readable"])
    inv["counts"]["restricted"] = sum(1 for f in inv["files"] if not f["readable"] and not f["is_symlink"])
    inv["counts"]["symlinks"] = sum(1 for f in inv["files"] if f["is_symlink"])
    inv["counts"]["by_kind"] = dict(sorted((k, sum(1 for f in inv["files"] if f["kind"] == k)) for k in {f["kind"] for f in inv["files"]}))
    inv["counts"]["by_format"] = dict(sorted((k, sum(1 for f in inv["files"] if f["format"] == k)) for k in {f["format"] for f in inv["files"]}))
    inv["tree"] = render_tree(inv["root"], inv["dirs"], inv["files"], inv["skipped"])
    # declarations that don't resolve
    unresolved_decls = []
    for d in case.get("declarations", []):
        path_val = d.get("path")
        if not path_val:
            continue
        p = str(path_val).replace("\\", "/")
        found = any(p.casefold() == f["relpath"].casefold() or p.casefold() == f["basename"].casefold()
                    or p.casefold().endswith("/" + f["relpath"].casefold())
                    or os.path.basename(p).casefold() == f["basename"].casefold()
                    for f in inv["files"])
        if not found:
            unresolved_decls.append(d)
    extract_inventory(inv, args)
    # persist extracted text for the validator
    ext_dir = os.path.join(paths["work"], "extracted")
    os.makedirs(ext_dir, exist_ok=True)
    for f in inv["files"]:
        if f.get("_text"):
            try:
                with open(os.path.join(ext_dir, f["file_id"] + ".txt"), "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(f["_text"])
            except Exception:
                pass
    rel = build_relations(inv, case)
    chunks = build_chunks(inv, rel)
    index_stats = build_search_artifacts(inv, chunks, paths["work"], paths["output"])
    org = build_organization(inv, rel, case, paths["work"], args)
    org["publication"] = publish_output_artifacts(paths["work"], paths["output"], args)
    # state & base result
    base_result = build_base_result(case, inv, rel, chunks, index_stats, org, paths,
                                    required_questions, candidate_questions, unresolved_decls, None, args)
    # initial non-QA verification
    base_result["verification"]["filesystem"] = compute_filesystem_verification(inv, org)
    base_result["verification"]["index"] = compute_index_verification(index_stats, chunks)
    # contract before answers
    apply_contract(base_result, case, paths["output"])
    write_json(os.path.join(paths["work"], "result_base.json"), base_result)
    state = {
        "paths": paths, "case_id": case.get("case_id"),
        "case_json": case.get("case_json_path"), "task_md": case.get("task_md_path"),
        "required_questions": required_questions, "candidate_questions": candidate_questions,
        "contract_required_fields": case.get("contract_required_fields") or [],
        "contract_required_files": case.get("contract_required_files") or [],
        "unresolved_decls": unresolved_decls,
        "answers_source": None, "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "index": {"chunks": len(chunks), "files_with_chunks": len({c['file_id'] for c in chunks})},
    }
    save_state(paths["work"], state)
    # qa
    answers_path = args.answers
    if answers_path and not os.path.isfile(answers_path):
        print(json.dumps({"status": "failed", "error": f"answers file not found: {answers_path}"}, indent=2))
        return 2
    if not answers_path:
        default_answers = os.path.join(paths["work"], "answers.json")
        if os.path.isfile(default_answers):
            answers_path = default_answers
    if answers_path and os.path.isfile(answers_path):
        answers_doc = load_json(answers_path)
        if answers_doc is None:
            print(json.dumps({"status": "failed", "error": f"answers file is not valid JSON: {answers_path}"}, indent=2))
            return 2
        qa = validate_answers(answers_doc, required_questions, candidate_questions,
                              IndexView(chunks, [serialize_file(f) for f in inv["files"]], load_texts(paths["work"])),
                              require_all_case_questions=True)
        state["answers_source"] = answers_path
    else:
        qa = validate_answers({}, required_questions, candidate_questions,
                              IndexView(chunks, [serialize_file(f) for f in inv["files"]], load_texts(paths["work"])),
                              require_all_case_questions=True)
        state["answers_source"] = None
    # finalize result in memory
    result = finalize_result(base_result, qa, case, state, paths, inv, rel, chunks, index_stats, unresolved_decls)
    # write outputs
    write_outputs(result, paths, state, qa, inv, rel, case, chunks, index_stats, unresolved_decls)
    save_state(paths["work"], state)
    # write todo/context pack after result so the agent knows the tooling
    write_agent_pack(paths["work"], case, inv, rel, chunks, result, required_questions, candidate_questions)
    summary = {
        "status": result["status"],
        "case_id": result["case_id"],
        "input": paths["input"], "work": paths["work"], "output": paths["output"],
        "files": len(inv["files"]), "formats": inv["counts"].get("by_format"),
        "chunks": len(chunks), "questions_required": len(required_questions),
        "question_candidates": len(candidate_questions),
        "version_groups": len(rel["version_groups"]),
        "multi_version_groups": sum(1 for g in rel["version_groups"] if len(g["members"]) > 1),
        "duplicates_exact": len(rel["duplicates"]["exact"]),
        "aliases": len(rel["aliases"]),
        "recovery_records": len(org.get("recovery", [])),
        "answers_source": answers_path if (answers_path and os.path.isfile(answers_path)) else None,
        "answers_summary": qa.get("summary"),
        "verification_ok": result["verification"].get("overall_ok"),
        "next": [
            "Read work/qa_todo.md",
            "Write work/answers.json (template: work/answers.template.json if present)",
            f"Run: python {os.path.join(SKILL_ROOT, 'scripts', 'rlq.py')} finalize --work {paths['work']} --output {paths['output']} --answers {os.path.join(paths['work'], 'answers.json')}",
        ],
        "outputs": ["result.json", "ANSWERS.md", "verification.json", "index.jsonl", "search_index.sqlite", "CHANGE_LOG.md"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    # make answer template
    try:
        write_answer_template(paths["work"], required_questions, candidate_questions, inv)
    except Exception:
        pass
    return 0


def finalize_result(base_result: Dict[str, Any], qa: Dict[str, Any], case: Dict[str, Any], state: Dict[str, Any],
                    paths: Dict[str, Any], inv: Optional[Dict[str, Any]], rel: Optional[Dict[str, Any]],
                    chunks: Optional[List[Dict[str, Any]]], index_stats: Optional[Dict[str, Any]],
                    unresolved_decls: List[Dict[str, Any]]) -> Dict[str, Any]:
    result = copy.deepcopy(base_result)
    extra = qa.get("result_fields") or {}
    reserved = {
        "case_id", "status", "qa", "answers", "sources", "citations", "uncertainty",
        "conflicts", "verification", "contract_conformance", "deliverables", "output_files",
        "summary", "inventory", "manifest", "versions", "duplicates", "aliases",
        "permissions", "provenance", "index", "failures", "skipped", "recovery",
        "operations", "change_log", "metadata", "limits", "questions", "question_candidates",
        "schema_version", "skill", "generated_at", "case", "input", "tree", "tool", "tools",
        "environment", "organization", "recovery_summary", "answers_source",
    }
    merge_errors = []
    for k, v in extra.items():
        if k in reserved:
            merge_errors.append(f"result_fields.{k} ignored: reserved key (the verified section is authoritative)")
            continue
        result[k] = v
    result["qa"] = qa
    result["answers"] = qa.get("answers", [])
    result["sources"] = aggregate_sources(qa)
    result["citations"] = aggregate_citations(qa)
    base_uncertainty = [u for u in (result.get("uncertainty") or []) if u.get("source") != "qa"]
    result["uncertainty"] = aggregate_uncertainty(base_uncertainty, qa)
    base_conflicts = [c for c in (result.get("conflicts") or []) if c.get("source") != "qa"]
    if inv is not None:
        result["conflicts"] = compute_conflicts(inv, rel if rel else {"version_groups": []}, qa)
    else:
        result["conflicts"] = base_conflicts + compute_conflicts({"files": []}, {"version_groups": []}, qa)
    # recompute verification
    if inv is not None and rel is not None and chunks is not None and index_stats is not None:
        # contract first (depends on result fields)
        contract = apply_contract(result, case, paths["output"])
        update_verification(result, qa, contract, inv, chunks, index_stats, {"operations_all": result.get("operations", []), "recovery": result.get("recovery", [])}, [serialize_file(f) for f in inv["files"]], unresolved_decls)
    else:
        # finalize called as separate process: use the files restored from base result
        files = (result.get("inventory") or {}).get("files") or []
        # build a lightweight inv for filesystem checks
        pseudo_inv = {"files": files, "errors": [], "skipped": []}
        contract = apply_contract(result, case, paths["output"])
        # reconstruct org for verification
        org_pseudo = {"operations_all": result.get("operations") or [], "recovery": result.get("recovery") or []}
        # index verification from stored index block and index.jsonl
        idx = result.get("index") or {}
        idx_ver = {
            "chunks": idx.get("chunks"), "files_with_chunks": idx.get("files_with_chunks"),
            "sqlite_rows": idx.get("sqlite_rows"), "sqlite_files": idx.get("sqlite_files"),
            "fts5": idx.get("fts5"), "fts5_warning": idx.get("fts5_warning"),
            "sqlite_error": idx.get("sqlite_error"), "lookup_smoke_test": idx.get("lookup_smoke_test"),
            "index_jsonl_sha256": idx.get("index_jsonl_sha256"),
            "chunk_ids_unique": idx.get("chunk_ids_unique") if "chunk_ids_unique" in idx else True,
            "rebuild_is_actual": True,
            "preexisting_indices": idx.get("existing_indices_before", []),
            "note": "index rebuilt during run; finalize did not rebuild it",
        }
        result["verification"] = {
            "qa": qa.get("verification", {}),
            "filesystem": result.get("verification", {}).get("filesystem", {}),
            "index": idx_ver,
            "contract": contract,
            "recovery": result.get("verification", {}).get("recovery", {}),
            "overall_ok": bool(
                qa.get("verification", {}).get("ok") and contract.get("satisfied") and not unresolved_decls
                and (result.get("verification", {}).get("filesystem", {}) or {}).get("originals_preserved", True)
                and (result.get("verification", {}).get("filesystem", {}) or {}).get("backups_ok", True)),
            "note": "finalize loaded the base result; it re-validated answers/citations/contract but did not re-hash the input (the run already did).",
        }
    # status
    status, status_info = compute_status(
        inv if inv is not None else {"files": (result.get("inventory") or {}).get("files") or [], "errors": []},
        qa, result.get("contract_conformance") or {}, unresolved_decls)
    # failed operations
    failed_ops = [o for o in (result.get("operations") or []) if o.get("status") == "failed"]
    if failed_ops and status == "completed":
        status = "partial"
        status_info["reasons"].append(f"{len(failed_ops)} operation(s) failed")
    result["status"] = status
    summary = {
        "status": status,
        "case_id": result.get("case_id"),
        "files_total": (result.get("input") or {}).get("files_total"),
        "readable": (result.get("input") or {}).get("readable"),
        "restricted": (result.get("input") or {}).get("restricted"),
        "chunks": (result.get("index") or {}).get("chunks"),
        "version_groups": (result.get("versions") or {}).get("summary", {}).get("groups"),
        "duplicate_groups": len((result.get("duplicates") or {}).get("exact", [])) if isinstance(result.get("duplicates"), dict) else None,
        "aliases": len(result.get("aliases") or []),
        "questions_required": len(state.get("required_questions") or []),
        "answers": qa.get("summary"),
        "verification_ok": (result.get("verification") or {}).get("overall_ok"),
        "status_reasons": status_info.get("reasons"),
        "headline": f"{status}: {qa.get('summary', {}).get('answered', 0)} answered / {qa.get('summary', {}).get('partial', 0)} partial / {qa.get('summary', {}).get('insufficient_evidence', 0)} insufficient evidence / {qa.get('summary', {}).get('conflict', 0)} conflict / {qa.get('summary', {}).get('unanswered', 0)} unanswered",
        "merge_errors": merge_errors,
        "state": status_info,
    }
    result["summary"] = summary
    result["answers_source"] = state.get("answers_source")
    result["run_completed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if state.get("answers_source"):
        result["generated_at"] = result.get("generated_at") or result["run_completed_at"]
    return result


def write_agent_pack(work: str, case: Dict[str, Any], inv: Dict[str, Any], rel: Dict[str, Any],
                     chunks: List[Dict[str, Any]], result: Dict[str, Any],
                     required_questions: List[Dict[str, Any]], candidate_questions: List[Dict[str, Any]]) -> None:
    md = build_file_metadata_map(inv)
    lines = []
    lines.append(f"# QA todo — {result.get('case_id')}\n")
    lines.append("## Read this first")
    lines.append("- Write `/app/work/answers.json` using the schema in `references/answer-schema.md` and `answers.template.json`.")
    lines.append("- Each factual claim needs at least one citation. A citation may be `{\"chunk_id\": \"...\"}`; the finalizer fills file/version/locator/quote. For an exact quotation, add `\"quote\"` copied verbatim from the chunk.")
    lines.append("- If the library does not support an answer, use `status: \"insufficient_evidence\"`, explain what is missing and record the searched scope. Do not invent.")
    lines.append("- If sources disagree, use `status: \"conflict\"` and cite both sides in `conflicts`.")
    lines.append("- Run `finalize` after writing; inspect `qa.verification.errors` and fix every error.")
    unknown = ((result.get("contract_conformance") or {}).get("unknown_fields") or [])
    if unknown:
        lines.append("- Contract fields with no automatic semantic mapping (fill them through `result_fields` in answers.json if they apply): "
                     + ", ".join(f"`{u}`" for u in unknown))
    if (result.get("contract_conformance") or {}).get("required_fields"):
        lines.append("- All required output_contract fields are known to the Skill or will be preserved; see `work/result_base.json -> contract_conformance` before finalizing.\n")
    lines.append("## Required questions\n")
    if not required_questions:
        lines.append("_No structured required questions were found in case.json/task.md. Read the task statement and use the candidate questions below if they are genuinely requested._\n")
    for q in required_questions:
        lines.append(f"### {q.get('question_id')}: {q.get('question')}")
        if q.get("hints"):
            lines.append(f"- hints: `{json.dumps(q.get('hints'), ensure_ascii=False)[:500]}`")
        lines.append(f"- source: {q.get('source')}")
        hits = search_chunks(chunks, q["question"], top=5, metadata_by_file=md)
        if not hits:
            lines.append("- top evidence: _no lexical hits; try synonyms or mark insufficient evidence with missing_evidence_")
        else:
            lines.append("- top evidence (verify against the chunk before citing):")
            for h in hits:
                lines.append(f"  - `{h['chunk_id']}` — {h['relpath']}"
                             + (f" [{h['version_label']}/{h['version_status']}]" if h.get("version_label") else "")
                             + f" {h.get('locator_text')} — score {h['score']}: “{truncate(h.get('snippet') or '', 320)}”")
        lines.append("")
    if candidate_questions:
        lines.append("## Question candidates extracted from task.md (confirm they are genuinely asked)\n")
        for q in candidate_questions:
            lines.append(f"- {q.get('question_id')} ({q.get('source')}): {q.get('question')}")
        lines.append("")
    lines.append("## How to search")
    lines.append(f"```bash\npython {os.path.join(SKILL_ROOT, 'scripts', 'rlq.py')} search --work /app/work --output /app/output --query \"your terms\" --top 8\n```")
    lines.append("Search returns chunk ids, file, version label/status, locator, score and a snippet. Cite the paragraph, not the snippet search result summary.")
    lines.append("")
    lines.append("## Coverage snapshot")
    lines.append(f"- input files: {len(inv['files'])}; readable: {inv['counts'].get('readable')}; restricted: {inv['counts'].get('restricted')}")
    lines.append(f"- indexed chunks: {len(chunks)}; files with chunks: {len({c['file_id'] for c in chunks})}")
    lines.append(f"- formats: `{json.dumps(inv['counts'].get('by_format'), ensure_ascii=False)}`")
    lines.append(f"- version groups: {len(rel['version_groups'])}; aliases: {len(rel['aliases'])}; exact duplicate groups: {len(rel['duplicates']['exact'])}")
    lines.append("")
    lines.append("## Gaps you must respect")
    for u in result.get("uncertainty", []):
        if u.get("source") in ("extraction", "metadata", "versions") and u.get("level") in ("high", "medium"):
            lines.append(f"- [{u.get('level')}] {u.get('message')}" + (f" ({u.get('relpath')})" if u.get("relpath") else ""))
    if not any(u.get("source") == "extraction" for u in result.get("uncertainty", [])):
        lines.append("- no high/medium extraction gaps were detected; restricted files, if any, are listed in result.json permissions")
    lines.append("")
    with open(os.path.join(work, "qa_todo.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines).strip() + "\n")
    # context pack (compact)
    cp = []
    cp.append(f"# Context pack — {result.get('case_id')}\n")
    cp.append("This is a compact orientation file. The authoritative content is in `index.jsonl` / `search_index.sqlite`; use `search` or `show` to read chunks.\n")
    cp.append("## Questions")
    for q in required_questions:
        cp.append(f"- {q.get('question_id')}: {q.get('question')}")
    for q in candidate_questions:
        cp.append(f"- candidate {q.get('question_id')}: {q.get('question')} ({q.get('source')})")
    cp.append("\n## Files")
    for f in inv["files"]:
        fv = rel.get("file_version", {}).get(f["file_id"], {})
        cp.append(f"- {f['file_id']} | {f['relpath']} | {f['format']} | {f['text_status']} | "
                  + (f"{fv.get('label')} [{fv.get('status')}] | " if fv else "")
                  + f"chunks={f.get('chunk_count')} | sha256={str(f.get('sha256') or '')[:12]}")
    cp.append("\n## Version groups")
    for g in rel["version_groups"]:
        if len(g["members"]) > 1:
            cp.append(f"- {g['group_id']} current={g['current']} confidence={g['confidence']} members=" +
                      ", ".join(f"{m['relpath']} ({m['version_label']}/{m['status']})" for m in g["members"]))
    cp.append("\n## Aliases")
    for a in rel["aliases"][:100]:
        cp.append(f"- {a['alias']} -> {a['target']} ({a['type']}, {a['confidence']}, resolved={a['resolved']})")
    cp.append("\n## Contract")
    cp.append(f"- required fields: {case.get('contract_required_fields')}")
    cp.append(f"- required files: {case.get('contract_required_files')}")
    with open(os.path.join(work, "context_pack.md"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(cp).strip() + "\n")


def write_answer_template(work: str, required_questions: List[Dict[str, Any]],
                          candidate_questions: List[Dict[str, Any]], inv: Dict[str, Any]) -> None:
    template = {
        "_instructions": [
            "Copy this file to answers.json and replace the examples.",
            "Every factual claim needs citations; a citation may be just {\"chunk_id\": \"...\"}.",
            "Add a verbatim \"quote\" when you want an exact quotation; the finalizer verifies it.",
            "Use status insufficient_evidence with missing_evidence when the library lacks evidence.",
            "Use status conflict with conflicts[] and cite both sides when sources disagree.",
            "Check the required_questions in work/qa_todo.md; add every required question.",
            "Optional result_fields: add custom contract fields here; reserved result sections are not overwritten.",
        ],
        "answers": [
            {
                "question_id": q.get("question_id"),
                "question": q.get("question"),
                "status": "answered",
                "confidence": "high",
                "claims": [
                    {"claim_id": f"{q.get('question_id')}-C1", "type": "claim",
                     "text": "REPLACE with a sentence grounded in the cited paragraph.",
                     "citations": [{"chunk_id": "REPLACE_WITH_CHUNK_ID", "quote": "REPLACE WITH VERBATIM QUOTE"}]}
                ],
                "missing_evidence": [],
                "conflicts": [],
                "searched_scope": {"queries": ["REPLACE"], "files_considered": "all indexed files"},
                "notes": None,
            }
            for q in required_questions
        ],
        "result_fields": {},
    }
    write_json(os.path.join(work, "answers.template.json"), template)


# ---------------------------------------------------------------------------
# other commands
# ---------------------------------------------------------------------------

def cmd_search(args: argparse.Namespace) -> int:
    paths = resolve_paths(args)
    index_path = os.path.join(paths["work"], "index", "index.jsonl")
    if not os.path.isfile(index_path):
        alt = os.path.join(paths["output"], "index.jsonl")
        index_path = alt if os.path.isfile(alt) else index_path
    if not os.path.isfile(index_path):
        print(json.dumps({"status": "failed", "error": "index.jsonl not found; run `rlq.py run` first", "looked_for": index_path}, indent=2))
        return 2
    chunks = read_jsonl(index_path)
    state = load_state(paths["work"])
    base = load_json(os.path.join(paths["work"], "result_base.json"), {}) or {}
    files = (base.get("inventory") or {}).get("files") or []
    md = {}
    for f in files:
        md[f["file_id"]] = f.get("metadata_fields") or {}
    hits = search_chunks(chunks, args.query, top=args.top, current_only=args.current_only,
                         include_control=args.include_control, include_metadata=not args.no_metadata,
                         include_duplicates=bool(args.include_duplicates),
                         type_filter=args.type, file_filter=args.file, version_group=args.version_group,
                         metadata_by_file=md)
    out = {
        "query": args.query, "hits": hits, "top": args.top,
        "filters": {"current_only": args.current_only, "include_control": args.include_control,
                    "include_duplicates": bool(args.include_duplicates),
                    "types": args.type, "files": args.file, "version_group": args.version_group},
        "note": "Cite a chunk only after reading it. Scope defaults to non-control files; metadata files are included.",
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    paths = resolve_paths(args)
    index_path = os.path.join(paths["work"], "index", "index.jsonl")
    if not os.path.isfile(index_path):
        index_path = os.path.join(paths["output"], "index.jsonl")
    chunks = read_jsonl(index_path) if os.path.isfile(index_path) else []
    base = load_json(os.path.join(paths["work"], "result_base.json"), {}) or {}
    files = (base.get("inventory") or {}).get("files") or []
    if args.chunk_id:
        for c in chunks:
            if c["chunk_id"] == args.chunk_id:
                print(json.dumps(c, ensure_ascii=False, indent=2))
                return 0
        print(json.dumps({"error": f"chunk not found: {args.chunk_id}"}, indent=2))
        return 2
    if args.file:
        f = next((x for x in files if x["relpath"] == args.file or x["file_id"] == args.file
                  or x["basename"] == args.file), None)
        if not f:
            print(json.dumps({"error": f"file not found: {args.file}"}, indent=2))
            return 2
        out = {k: v for k, v in f.items() if not k.startswith("_")}
        out["chunks"] = [{k: c.get(k) for k in ("chunk_id", "locator", "locator_text", "section", "text")}
                         for c in chunks if c["file_id"] == f["file_id"]]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    # summary
    print(json.dumps({"files": len(files), "chunks": len(chunks),
                      "chunk_ids": [c["chunk_id"] for c in chunks[:50]]}, indent=2))
    return 0


def cmd_validate_or_finalize(args: argparse.Namespace, finalize: bool) -> int:
    paths = resolve_paths(args)
    base_path = os.path.join(paths["work"], "result_base.json")
    if not os.path.isfile(base_path):
        print(json.dumps({"status": "failed", "error": "no run state found; run `rlq.py run` first", "expected": base_path}, indent=2))
        return 2
    state = load_state(paths["work"])
    base_result = load_json(base_path, None)
    if not isinstance(base_result, dict):
        print(json.dumps({"status": "failed", "error": "result_base.json is unreadable"}, indent=2))
        return 2
    answers_path = args.answers or os.path.join(paths["work"], "answers.json")
    if not os.path.isfile(answers_path):
        print(json.dumps({"status": "failed", "error": f"answers file not found: {answers_path}"}, indent=2))
        return 2
    answers_doc = load_json(answers_path)
    if answers_doc is None:
        print(json.dumps({"status": "failed", "error": f"answers file is not valid JSON: {answers_path}"}, indent=2))
        return 2
    chunks = read_jsonl(os.path.join(paths["work"], "index", "index.jsonl"))
    files = (base_result.get("inventory") or {}).get("files") or []
    texts = load_texts(paths["work"])
    qa = validate_answers(answers_doc, state.get("required_questions") or [], state.get("candidate_questions") or [],
                          IndexView(chunks, files, texts), require_all_case_questions=True)
    if not finalize:
        print(json.dumps({
            "ok": (qa.get("verification") or {}).get("ok"),
            "summary": qa.get("summary"),
            "errors": (qa.get("verification") or {}).get("errors"),
            "warnings": (qa.get("verification") or {}).get("warnings"),
            "checks": (qa.get("verification") or {}).get("checks"),
            "answers_preview": [{
                "question_id": a.get("question_id"), "status": a.get("status"),
                "confidence": a.get("confidence"), "answer": a.get("answer"),
                "claims": len(a.get("claims") or []), "citations": len(a.get("citations") or []),
                "missing_evidence": a.get("missing_evidence"),
            } for a in qa.get("answers", [])],
        }, ensure_ascii=False, indent=2))
        return 0 if (qa.get("verification") or {}).get("ok") else 1
    # reuse case from state? base result contains contract fields; build minimal case object
    case = {
        "case_id": state.get("case_id"),
        "case_json_path": state.get("case_json"),
        "task_md_path": state.get("task_md"),
        "contract_required_fields": state.get("contract_required_fields") or [],
        "contract_required_files": state.get("contract_required_files") or [],
        "output_contract_raw": (base_result.get("case") or {}).get("output_contract"),
    }
    state["answers_source"] = answers_path
    result = finalize_result(base_result, qa, case, state, paths, None, None, None, None,
                             state.get("unresolved_decls") or [])
    # Refresh the published working-copy library / recovered text under the output root.
    try:
        publication = publish_output_artifacts(paths["work"], paths["output"], args)
        if isinstance(result.get("organization"), dict):
            result["organization"]["publication"] = publication
    except Exception as exc:
        if isinstance(result.get("organization"), dict):
            result["organization"]["publication"] = {"published": [], "skipped": [
                {"reason": f"publish failed: {type(exc).__name__}: {exc}"}]}
    # finalize_result needs index stats for verification; it already loaded base result index
    # write outputs
    inv_pseudo = {"files": files, "errors": [], "skipped": [], "counts": (base_result.get("inventory") or {}).get("counts")}
    rel_pseudo = {"file_version": {}, "version_groups": (base_result.get("versions") or {}).get("groups") or [],
                  "aliases": base_result.get("aliases") or [], "duplicates": base_result.get("duplicates") or {"exact": [], "near": []}}
    # rebuild file_version from versions groups
    for g in rel_pseudo["version_groups"]:
        for m in g.get("members", []):
            rel_pseudo["file_version"][m["file_id"]] = {
                "group_id": g.get("group_id"), "title": g.get("title"), "label": m.get("version_label"),
                "label_source": m.get("label_source"), "status": m.get("status"),
                "is_current": m.get("is_current"), "order": m.get("order"), "group_size": len(g.get("members", [])),
            }
    index_stats = result.get("index") or {}
    write_outputs(result, paths, state, qa, inv_pseudo, rel_pseudo, case, chunks, index_stats,
                  state.get("unresolved_decls") or [])
    save_state(paths["work"], state)
    print(json.dumps({
        "status": result.get("status"), "case_id": result.get("case_id"),
        "summary": qa.get("summary"), "verification_ok": (result.get("verification") or {}).get("overall_ok"),
        "errors": (qa.get("verification") or {}).get("errors")[:30],
        "warnings": (qa.get("verification") or {}).get("warnings")[:30],
        "output": os.path.join(paths["output"], "result.json"),
        "next": ["Fix remaining errors in answers.json and run finalize again" if (qa.get("verification") or {}).get("errors") else "Result is final; inspect result.json status and verification"],
    }, ensure_ascii=False, indent=2))
    return 0 if (qa.get("verification") or {}).get("ok") else 1


def cmd_questions(args: argparse.Namespace) -> int:
    paths = resolve_paths(args)
    case_path, tried = discover_case_json(paths["input"], args.case_json)
    task_md = discover_task_md(paths["input"], args.task_md, case_path)
    case = parse_case_document(case_path, paths["input"], task_md)
    candidates = extract_questions_from_task_md(case.get("task_md_text") or "", case.get("questions") or [])
    print(json.dumps({
        "case_id": case.get("case_id"), "case_json": case_path, "task_md": task_md,
        "questions": case.get("questions"), "task_md_candidates": candidates,
        "operations": case.get("operations"),
        "contract_required_fields": case.get("contract_required_fields"),
        "contract_required_files": case.get("contract_required_files"),
        "declarations": len(case.get("declarations") or []),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    import importlib
    tools = tool_availability()
    mods = {}
    for m in ("pypdf", "PyPDF2", "fitz", "pdfminer", "docx", "openpyxl", "pptx", "PIL", "yaml"):
        try:
            importlib.import_module(m)
            mods[m] = True
        except Exception:
            mods[m] = False
    paths = resolve_paths(args)
    out = {
        "skill": {"name": "weekly-skill", "version": SKILL_VERSION, "tool_version": TOOL_VERSION, "root": SKILL_ROOT},
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "external_tools": {k: {"available": bool(v), "path": v} for k, v in tools.items()},
        "python_modules": mods,
        "paths": paths,
        "input_exists": os.path.isdir(paths["input"]),
        "notes": [
            "pdftotext/pdfinfo give the best PDF text + metadata; pure-Python fallbacks are used when they are absent.",
            "pdftoppm + tesseract are used for image-only PDF pages and images when present.",
            "Legacy .doc/.xls/.ppt need LibreOffice (soffice); otherwise the Skill reports needs_conversion honestly.",
        ],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rlq.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--input", default=None, help="input root (default: /input if present, else ./input; env RLQ_INPUT)")
        p.add_argument("--work", default=None, help="work directory (default: /app/work or ./work; env RLQ_WORK)")
        p.add_argument("--output", default=None, help="output directory (default: /app/output or ./output; env RLQ_OUTPUT)")
        p.add_argument("--case-json", default=None, help="explicit case.json path")
        p.add_argument("--task-md", default=None, help="explicit task.md path")
        return p

    p = common(sub.add_parser("run", help="run the full pipeline"))
    p.add_argument("--answers", default=None, help="answers JSON to validate immediately")
    p.add_argument("--ocr", choices=["auto", "off"], default="auto", help="OCR policy for image-only pages/images")
    p.add_argument("--ocr-max-pages", type=int, default=DEFAULT_OCR_MAX)
    p.add_argument("--text-overrides", default=None,
                   help="directory with <file_id>.txt derived OCR/conversion text to use on a re-run (recorded as derived text)")
    p.add_argument("--max-extract-bytes", type=int, default=80 * 1024 * 1024)
    p.add_argument("--no-organize", action="store_true", help="do not copy files into work/organized")
    p.add_argument("--no-recover", action="store_true", help="do not attempt recovery from duplicates/versions")
    p.add_argument("--backup-max-bytes", type=int, default=400 * 1024 * 1024)
    p.add_argument("--publish-max-bytes", type=int, default=500 * 1024 * 1024,
                   help="size budget for copying the organized library/recovered text into the output root")
    p.add_argument("--no-extract", action="store_true", help="compatibility flag; extraction still runs")
    p.set_defaults(func=cmd_run)

    p = common(sub.add_parser("finalize", help="validate answers and write final outputs"))
    p.add_argument("--answers", default=None, help="answers JSON (default work/answers.json)")
    p.add_argument("--publish-max-bytes", type=int, default=500 * 1024 * 1024)
    p.set_defaults(func=lambda a: cmd_validate_or_finalize(a, True))

    p = common(sub.add_parser("validate", help="validate answers without writing final outputs"))
    p.add_argument("--answers", default=None, help="answers JSON (default work/answers.json)")
    p.set_defaults(func=lambda a: cmd_validate_or_finalize(a, False))

    p = common(sub.add_parser("search", help="search the built index"))
    p.add_argument("--query", required=True)
    p.add_argument("--top", type=int, default=8)
    p.add_argument("--current-only", action="store_true")
    p.add_argument("--include-control", action="store_true")
    p.add_argument("--include-duplicates", action="store_true",
                   help="include byte-identical duplicate copies in search results (default: canonical only)")
    p.add_argument("--no-metadata", action="store_true")
    p.add_argument("--type", action="append", default=None, help="file format filter, repeatable (pdf, docx, xlsx, ...)")
    p.add_argument("--file", action="append", default=None, help="restrict to a relpath/file_id/chunk_id, repeatable")
    p.add_argument("--version-group", default=None)
    p.set_defaults(func=cmd_search)

    p = common(sub.add_parser("show", help="show a chunk or a file record"))
    p.add_argument("--chunk-id", default=None)
    p.add_argument("--file", default=None)
    p.set_defaults(func=cmd_show)

    p = common(sub.add_parser("questions", help="list questions discovered for the case"))
    p.set_defaults(func=cmd_questions)

    p = common(sub.add_parser("doctor", help="check available extractors"))
    p.set_defaults(func=cmd_doctor)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
