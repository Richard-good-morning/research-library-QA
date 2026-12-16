#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Non-destructive organization, recovery and search-index building."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat as statmod
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from rlq_common import (
    as_str, clean_text_for_index, ext_of, hash_text, human_size, normalize_ws,
    path_is_inside, safe_join, safe_name, sha256_file, truncate, write_json, write_jsonl,
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _meta_value(file: Dict[str, Any], key: str) -> str:
    v = (file.get("metadata_fields", {}).get(key) or {}).get("value")
    if isinstance(v, list):
        return "; ".join(str(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return "" if v is None else str(v)


def _compact_label(label: str) -> str:
    s = safe_name(str(label or "")).strip()
    if not s:
        return ""
    if re.fullmatch(r"\d+(?:\.\d+)*", s):
        return "v" + s
    if re.fullmatch(r"(?i)v\d+(?:\.\d+)*", s):
        return s.lower()
    s = re.sub(r"[^\w.\-]+", "_", s, flags=re.UNICODE).strip("_.-")
    return s[:40]


def _category_for(file: Dict[str, Any], rel: Dict[str, Any]) -> Tuple[str, str]:
    kind = file.get("kind")
    if kind == "control":
        return "_control", "control material (case definition / task instruction)"
    if kind == "metadata":
        return "_metadata", "metadata, catalog, index or administrative note"
    if kind == "alias":
        return "_aliases", "alias / shortcut / link record"
    if kind == "archive":
        return "_archives", "archive containing other material"
    if not file.get("readable"):
        return "_restricted", "content not readable under the effective permissions"
    if file.get("is_symlink"):
        return "_aliases", "symbolic link"
    fv = rel.get("file_version", {}).get(file["file_id"])
    if fv:
        doctype = safe_name(str(_doc_type(file)), 40).strip().lower() or "unspecified"
        if fv.get("status") == "duplicate":
            return f"_docs/duplicates/{fv['group_id']}", "byte-identical duplicate of the canonical version"
        if fv.get("group_size", 1) > 1 or fv.get("status") not in ("current", None):
            if fv.get("status") == "current":
                return f"_docs/current/{doctype}", "current version in a version group"
            return f"_docs/versions/{fv['group_id']}", "superseded / archived version"
        return f"_docs/current/{doctype}", "single-version document"
    if kind == "image":
        return "_images", "image material"
    return "_other", "other readable material"


def _doc_type(file: Dict[str, Any]) -> str:
    v = (file.get("metadata_fields", {}).get("document_type") or {}).get("value")
    if isinstance(v, str) and v.strip():
        return v.strip().lower()
    ext = file.get("format") or "file"
    return ext


def _target_name(file: Dict[str, Any], rel: Dict[str, Any], target_dir: str, used: set) -> str:
    stem, ext = os.path.splitext(file["basename"])
    stem = safe_name(stem, 100)
    fv = rel.get("file_version", {}).get(file["file_id"])
    label = ""
    if fv and fv.get("group_size", 1) > 1:
        label = _compact_label(fv.get("label"))
        if label and label.lower() not in stem.lower():
            stem = f"{stem}__{label}"
    name = (stem + ext)[:180]
    base_name = name
    n = 2
    key = (target_dir, name.casefold())
    while key in used:
        name = f"{os.path.splitext(base_name)[0]}__{file['file_id']}{os.path.splitext(base_name)[1]}"
        if n > 2:
            name = f"{os.path.splitext(base_name)[0]}__{file['file_id']}_{n}{os.path.splitext(base_name)[1]}"
        n += 1
        key = (target_dir, name.casefold())
    used.add(key)
    return name


def build_organization(inv: Dict[str, Any], rel: Dict[str, Any], case: Dict[str, Any],
                       work_dir: str, args: Any) -> Dict[str, Any]:
    org_root = os.path.join(work_dir, "organized")
    backup_root = os.path.join(work_dir, "backups", "input_snapshot")
    recovery_root = os.path.join(work_dir, "recovered")
    os.makedirs(org_root, exist_ok=True)
    os.makedirs(backup_root, exist_ok=True)
    os.makedirs(recovery_root, exist_ok=True)
    file_by_id = {f["file_id"]: f for f in inv["files"]}
    operations: List[Dict[str, Any]] = []
    warnings: List[str] = []
    disabled = bool(getattr(args, "no_organize", False))

    # ---- physical backup (bounded) ----
    backup_total = 0
    backup_limit = int(getattr(args, "backup_max_bytes", 400 * 1024 * 1024) or 400 * 1024 * 1024)
    backup_ok = not disabled
    backup_count = 0
    if backup_ok:
        for f in inv["files"]:
            if f.get("is_symlink") or not f.get("readable") or not f.get("sha256"):
                continue
            if backup_total + f.get("size", 0) > backup_limit:
                warnings.append("backup truncated: size budget reached")
                break
            dest = os.path.join(backup_root, *f["relpath"].split("/"))
            try:
                if not os.path.exists(dest):
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.copyfile(f["input_path"], dest)
                    shutil.copystat(f["input_path"], dest, follow_symlinks=False)
                backup_total += f.get("size", 0)
                backup_count += 1
                operations.append({
                    "op_id": f"op_{len(operations)+1:04d}", "ts": _now(), "type": "backup",
                    "file_id": f["file_id"], "src": f["input_path"],
                    "dst": dest, "status": "ok", "sha256": f.get("sha256"),
                    "reason": "immutable snapshot for recovery and independent verification",
                })
            except Exception as exc:
                operations.append({
                    "op_id": f"op_{len(operations)+1:04d}", "ts": _now(), "type": "backup",
                    "file_id": f["file_id"], "src": f["input_path"], "dst": dest,
                    "status": "failed", "error": f"{type(exc).__name__}: {exc}",
                    "reason": "backup failed",
                })
                warnings.append(f"backup failed for {f['relpath']}: {exc}")

    # ---- plan ----
    plan: List[Dict[str, Any]] = []
    used: set = set()
    for f in inv["files"]:
        category, reason = _category_for(f, rel)
        target_dir = category
        if f.get("is_symlink"):
            plan.append({
                "file_id": f["file_id"], "src_relpath": f["relpath"], "target_relpath": None,
                "category": category, "action": "record_alias", "reason": reason,
                "details": {"symlink_target": f.get("symlink_target"),
                            "broken": not bool(f.get("symlink_target_exists"))},
            })
            continue
        if not f.get("readable") or not f.get("sha256"):
            plan.append({
                "file_id": f["file_id"], "src_relpath": f["relpath"], "target_relpath": None,
                "category": category, "action": "skip", "reason": reason,
                "details": {"permission_status": f.get("permission_status")},
            })
            continue
        target_name = _target_name(f, rel, target_dir, used)
        plan.append({
            "file_id": f["file_id"], "src_relpath": f["relpath"],
            "target_relpath": target_dir + "/" + target_name,
            "category": category, "action": "copy",
            "reason": reason,
            "details": {
                "version_group_id": (rel.get("file_version", {}).get(f["file_id"]) or {}).get("group_id"),
                "version_label": (rel.get("file_version", {}).get(f["file_id"]) or {}).get("label"),
                "version_status": (rel.get("file_version", {}).get(f["file_id"]) or {}).get("status"),
                "sha256": f.get("sha256"), "size": f.get("size"),
            },
        })

    # ---- apply ----
    applied = 0
    if not disabled:
        for p in plan:
            fid = p["file_id"]
            f = file_by_id[fid]
            if p["action"] != "copy":
                continue
            src = f["input_path"]
            dest = os.path.join(org_root, *p["target_relpath"].split("/"))
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                before_sha = None
                if os.path.exists(dest):
                    before_sha, _, _ = sha256_file(dest)
                tmp = dest + ".rlq_tmp"
                shutil.copyfile(src, tmp)
                shutil.copystat(src, tmp, follow_symlinks=False)
                after_sha, _, err = sha256_file(tmp)
                if err or after_sha != f.get("sha256"):
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass
                    raise RuntimeError(f"copy verification failed (source {f.get('sha256')}, copy {after_sha}, err {err})")
                os.replace(tmp, dest)
                if before_sha and before_sha != after_sha:
                    operations.append({
                        "op_id": f"op_{len(operations)+1:04d}", "ts": _now(), "type": "replace_in_work_copy",
                        "file_id": fid, "src": src, "dst": dest, "status": "ok",
                        "before_sha256": before_sha, "after_sha256": after_sha,
                        "reason": "rebuild of previous work-copy artifact",
                    })
                operations.append({
                    "op_id": f"op_{len(operations)+1:04d}", "ts": _now(),
                    "type": "copy_organize" if os.path.dirname(dest) else "copy",
                    "file_id": fid, "src": src, "dst": dest, "status": "ok",
                    "before_sha256": None, "after_sha256": after_sha,
                    "reason": p["reason"], "target_relpath": p["target_relpath"],
                    "restore_from": src,
                })
                applied += 1
            except Exception as exc:
                operations.append({
                    "op_id": f"op_{len(operations)+1:04d}", "ts": _now(), "type": "copy_organize",
                    "file_id": fid, "src": src, "dst": dest, "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}", "reason": p["reason"],
                })
                warnings.append(f"copy failed for {f['relpath']}: {exc}")
                p["action"] = "failed"

    # ---- recovery ----
    recovery_records = recover_files(inv, rel, work_dir, operations, args)
    # ---- metadata artifacts ----
    manifest_rows = []
    for f in inv["files"]:
        fv = rel.get("file_version", {}).get(f["file_id"], {})
        manifest_rows.append({
            "file_id": f["file_id"], "relpath": f["relpath"], "input_path": f["input_path"],
            "kind": f["kind"], "format": f["format"], "size": f.get("size"),
            "sha256": f.get("sha256"), "text_status": f.get("text_status"),
            "text_chars": f.get("text_chars"), "readable": f.get("readable"),
            "version_group_id": fv.get("group_id"), "version_label": fv.get("label"),
            "version_status": fv.get("status"), "is_current": fv.get("is_current"),
            "alias_of": f.get("alias_of"), "duplicate_of": f.get("duplicate_of"),
            "title": _meta_value(f, "title"), "authors": _meta_value(f, "authors"),
            "year": _meta_value(f, "year"), "venue": _meta_value(f, "venue"),
            "doi": _meta_value(f, "doi"), "keywords": _meta_value(f, "keywords"),
            "document_type": _meta_value(f, "document_type"),
            "language": _meta_value(f, "language"),
            "source": _meta_value(f, "source"),
            "declared_id": f.get("declared_id") if not isinstance(f.get("declared"), dict) else (f.get("declared") or {}).get("id"),
        })
    # plan with applied result
    for p in plan:
        if p["action"] == "copy":
            p["applied"] = any(o for o in operations if o.get("type") == "copy_organize"
                               and o.get("file_id") == p["file_id"] and o.get("status") == "ok")
            if not p["applied"] and not disabled:
                p["applied"] = False
        else:
            p["applied"] = p["action"] == "record_alias"
    result = {
        "enabled": not disabled,
        "root": org_root,
        "backup_root": backup_root,
        "backup_files": backup_count,
        "backup_bytes": backup_total,
        "recovery_root": recovery_root,
        "rules": {
            "current": "_docs/current/<document_type>/ for current or single-version documents",
            "versions": "_docs/versions/<version_group_id>/ for superseded/archived versions",
            "metadata": "_metadata/ for metadata/catalog/index/admin files",
            "control": "_control/ for case.json/task.md/resources.yaml",
            "restricted": "not copied; recorded in manifest and permissions",
            "nondestructive": "originals under the input root are never modified; all copies verified by sha256",
        },
        "plan": plan,
        "applied_count": applied,
        "manifest_path": os.path.join(org_root, "_MANIFEST.csv"),
        "warnings": warnings,
        "operations": [o for o in operations if o.get("type") in ("copy_organize", "record_alias", "skip", "backup")][:2000],
    }
    # write artifacts
    if not disabled:
        org_meta = os.path.join(org_root, "_metadata")
        os.makedirs(org_meta, exist_ok=True)
        write_manifest_csv(os.path.join(org_meta, "MANIFEST.csv"), manifest_rows)
        write_metadata_csv(os.path.join(org_meta, "METADATA.csv"), inv["files"], rel)
        write_json(os.path.join(org_meta, "VERSIONS.json"), {
            "groups": rel["version_groups"], "relationships": rel["relationships"],
        })
        write_aliases_csv(os.path.join(org_meta, "ALIASES.csv"), rel["aliases"])
        write_original_manifest_json(os.path.join(org_meta, "ORIGINAL_MANIFEST.json"), inv)
        write_json(os.path.join(org_meta, "ORGANIZATION_PLAN.json"), plan)
        # README
        readme = []
        readme.append("# Organized research library (working copy)\n")
        readme.append(f"- generated: {_now()}")
        readme.append(f"- source root: `{inv['root']}` (read-only; never modified)")
        readme.append(f"- files in manifest: {len(inv['files'])}; copied: {applied}")
        readme.append(f"- current documents: `_docs/current/<document_type>/`")
        readme.append(f"- superseded versions: `_docs/versions/<version_group_id>/`")
        readme.append(f"- metadata and catalogs: `_metadata/`")
        readme.append(f"- control inputs: `_control/`")
        readme.append("\nEvery copy was verified against the source sha256. The CSV/JSON files in `_metadata/` are authoritative; reconstruct the layout from them if a copy is lost.")
        readme.append("\nUse `ORIGINAL_MANIFEST.json` for the complete inventory and hashes. `VERSIONS.json` preserves the version graph and diffs; `ALIASES.csv` resolves alias links.")
        with open(os.path.join(org_meta, "README.md"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(readme) + "\n")
    result["tree_after"] = render_organized_tree(org_root)
    result["recovery"] = recovery_records
    result["operations_all"] = operations
    inv["organization"] = result
    inv["recovery"] = recovery_records
    return result


def write_manifest_csv(path: str, rows: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cols = ["file_id", "relpath", "kind", "format", "size", "sha256", "text_status", "readable",
            "version_group_id", "version_label", "version_status", "is_current", "alias_of",
            "duplicate_of", "title", "authors", "year", "venue", "doi", "keywords", "document_type"]
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def write_metadata_csv(path: str, files: List[Dict[str, Any]], rel: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cols = ["file_id", "relpath", "format", "version_group_id", "version_label", "version_status",
            "title", "authors", "year", "venue", "doi", "keywords", "language", "document_type",
            "source", "alias_of", "duplicate_of", "metadata_sources"]
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for f in files:
            fv = rel.get("file_version", {}).get(f["file_id"], {})
            row = {
                "file_id": f["file_id"], "relpath": f["relpath"], "format": f["format"],
                "version_group_id": fv.get("group_id"), "version_label": fv.get("label"),
                "version_status": fv.get("status"),
                "alias_of": f.get("alias_of"), "duplicate_of": f.get("duplicate_of"),
                "metadata_sources": "; ".join(
                    f"{k}<-{(v or {}).get('source')}"
                    for k, v in (f.get("metadata_fields") or {}).items()
                    if isinstance(v, dict)
                )[:1000],
            }
            for k in ("title", "authors", "year", "venue", "doi", "keywords", "language", "document_type", "source"):
                row[k] = _meta_value(f, k)
            w.writerow(row)


def write_aliases_csv(path: str, aliases: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cols = ["alias", "target", "type", "confidence", "resolved", "broken", "canonical_name"]
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for a in aliases:
            w.writerow(a)


def write_original_manifest_json(path: str, inv: Dict[str, Any]) -> None:
    out = {
        "root": inv["root"], "generated_at": _now(), "counts": inv.get("counts"),
        "files": [{k: v for k, v in f.items() if not k.startswith("_") and k not in ("metadata_links", "version_hints", "provenance")}
                  for f in inv["files"]],
        "dirs": inv["dirs"], "skipped": inv["skipped"], "errors": inv["errors"],
        "tree": inv["tree"],
    }
    write_json(path, out)


def render_organized_tree(root: str, max_lines: int = 1000) -> str:
    if not os.path.isdir(root):
        return "(organized directory not created)"
    lines = [os.path.basename(root.rstrip("/\\")) + "/"]
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort(key=lambda x: x.lower())
        filenames.sort(key=lambda x: x.lower())
        rel = os.path.relpath(dirpath, root).replace("\\", "/")
        depth = 0 if rel == "." else rel.count("/") + 1
        if rel != ".":
            lines.append("  " * depth + os.path.basename(dirpath) + "/")
            count += 1
        for fn in filenames:
            lines.append("  " * (depth + 1) + fn)
            count += 1
        if count > max_lines:
            lines.append(f"... truncated at {max_lines}")
            break
    return "\n".join(lines)


def recover_files(inv: Dict[str, Any], rel: Dict[str, Any], work_dir: str,
                  operations: List[Dict[str, Any]], args: Any) -> List[Dict[str, Any]]:
    """Recover text for unreadable / image-only files from duplicates or versions.

    This never bypasses a permission restriction by itself: it only uses a
    separately readable file, and records that fact explicitly.
    """
    recovery_root = os.path.join(work_dir, "recovered")
    os.makedirs(recovery_root, exist_ok=True)
    file_by_id = {f["file_id"]: f for f in inv["files"]}
    recovery: List[Dict[str, Any]] = []
    if getattr(args, "no_recover", False):
        return recovery
    for f in inv["files"]:
        if f.get("kind") not in ("document", "image", "unknown") or f.get("is_symlink"):
            continue
        status = f.get("text_status")
        if status in ("ok",):
            continue
        if status not in ("restricted", "unreadable", "needs_ocr", "needs_conversion", "too_large", "no_text"):
            continue
        # candidates: exact duplicates, alias targets, same-version-group members
        candidates: List[Tuple[int, Dict[str, Any], str, str]] = []
        # exact source via target file id
        if f.get("_duplicate_of") and f["_duplicate_of"] in file_by_id:
            candidates.append((0, file_by_id[f["_duplicate_of"]], "exact_duplicate", "high"))
        if f.get("_alias_of") and f["_alias_of"] in file_by_id:
            candidates.append((1, file_by_id[f["_alias_of"]], "alias_target", "high"))
        # same sha duplicates
        if f.get("sha256"):
            for g in inv["files"]:
                if g is not f and g.get("sha256") == f["sha256"] and g.get("readable") and g.get("_text"):
                    candidates.append((0, g, "exact_duplicate_by_sha", "high"))
        # version group members
        fv = rel.get("file_version", {}).get(f["file_id"])
        if fv:
            for g in inv["files"]:
                gv = rel.get("file_version", {}).get(g["file_id"])
                if g is not f and gv and gv.get("group_id") == fv.get("group_id") and g.get("readable") and g.get("_text"):
                    rank = 2 if gv.get("is_current") else 3
                    candidates.append((rank, g, "version_group_member", "medium"))
        # prefer readable text and current versions
        candidates = [c for c in candidates if c[1].get("_text") and len(c[1].get("_text", "").strip()) > 0]
        candidates.sort(key=lambda c: (c[0], 0 if c[1].get("is_current") else 1, -len(c[1].get("_text", ""))))
        if not candidates:
            recovery.append({
                "file_id": f["file_id"], "relpath": f["relpath"], "status": "recovery_unavailable",
                "original_text_status": status, "reason": "no readable duplicate, alias target or version with extracted text",
                "what_would_help": "grant read permission, OCR the image-only content, or supply a readable copy/version",
            })
            operations.append({
                "op_id": f"op_{len(operations)+1:04d}", "ts": _now(), "type": "recover",
                "file_id": f["file_id"], "src": f["input_path"], "dst": None,
                "status": "unavailable", "reason": "no readable recovery source",
            })
            continue
        rank, src, how, confidence = candidates[0]
        text = src.get("_text", "")
        stem = safe_name(os.path.splitext(f["basename"])[0], 100)
        dest = os.path.join(recovery_root, f"{f['file_id']}__{stem}.txt")
        try:
            with open(dest, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            recovered_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            partial = rank >= 2
            rec = {
                "file_id": f["file_id"], "relpath": f["relpath"], "status": "partial_recovery_from_version" if partial else "recovered",
                "original_text_status": status, "recovered_from": {
                    "file_id": src["file_id"], "relpath": src["relpath"], "sha256": src.get("sha256"),
                },
                "method": how, "confidence": confidence,
                "recovered_path": dest, "recovered_text_sha256": recovered_sha,
                "recovered_text_chars": len(text),
                "warnings": ([
                    "recovered text comes from a different version; content may differ from the unavailable original",
                ] if partial else []) + ([
                    "the original file is permission-restricted; recovered content came from a separately readable file",
                ] if not f.get("readable") else []),
                "note": "Recovered text is a derived artifact. It is evidence of recoverability, not a substitute for the original unless the recoverer accepts the provenance.",
            }
            recovery.append(rec)
            operations.append({
                "op_id": f"op_{len(operations)+1:04d}", "ts": _now(), "type": "recover",
                "file_id": f["file_id"], "src": src["input_path"], "dst": dest,
                "status": rec["status"], "method": how, "source_file_id": src["file_id"],
                "recovered_sha256": recovered_sha,
                "reason": f"original text_status={status}; recovered from readable {how}",
            })
        except Exception as exc:
            recovery.append({
                "file_id": f["file_id"], "relpath": f["relpath"], "status": "recovery_failed",
                "original_text_status": status, "reason": f"{type(exc).__name__}: {exc}",
            })
            operations.append({
                "op_id": f"op_{len(operations)+1:04d}", "ts": _now(), "type": "recover",
                "file_id": f["file_id"], "src": f["input_path"], "dst": dest,
                "status": "failed", "error": f"{type(exc).__name__}: {exc}",
            })
    return recovery


# ---------------------------------------------------------------------------
# index artifacts
# ---------------------------------------------------------------------------

def publish_output_artifacts(work_dir: str, output_dir: str, args: Any = None) -> Dict[str, Any]:
    """Publish the verified organized copy and recovered text under /app/output.

    The input root is never modified.  This makes the final output self-contained
    for the runtime contract ("final actual results and editable artifacts belong
    under /app/output") while keeping the backup index/state under /app/work.
    """
    max_bytes = int(getattr(args, "publish_max_bytes", 500 * 1024 * 1024) or 500 * 1024 * 1024)
    result = {"published": [], "skipped": [], "bytes": 0, "files": 0}
    pairs = [
        (os.path.join(work_dir, "organized"), os.path.join(output_dir, "organized"),
         "verified working-copy library (organized layout)"),
        (os.path.join(work_dir, "recovered"), os.path.join(output_dir, "recovered"),
         "recovered text artifacts (derived; provenance in result.json)"),
    ]
    for src, dst, label in pairs:
        if not os.path.isdir(src):
            continue
        total = 0
        count = 0
        for dp, dn, fn in os.walk(src):
            for f in fn:
                try:
                    total += os.path.getsize(os.path.join(dp, f))
                    count += 1
                except Exception:
                    pass
        if total > max_bytes:
            result["skipped"].append({"src": src, "reason": f"size {total} exceeds publish budget {max_bytes}", "bytes": total, "files": count})
            continue
        try:
            if os.path.isdir(dst):
                # Safety: only clear a destination that is inside output_dir and is
                # not a symlink (the paths are generated by this Skill).
                if not path_is_inside(dst, output_dir):
                    result["skipped"].append({"src": src, "reason": "destination escapes output root"})
                    continue
                shutil.rmtree(dst)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copytree(src, dst, symlinks=False)
            # verify every published file against the work copy
            mismatches = 0
            for dp, dn, fn in os.walk(src):
                for f in fn:
                    a = os.path.join(dp, f)
                    rel = os.path.relpath(a, src)
                    b = os.path.join(dst, rel)
                    try:
                        if sha256_file(a)[0] != sha256_file(b)[0]:
                            mismatches += 1
                    except Exception:
                        mismatches += 1
            result["published"].append({"path": os.path.relpath(dst, output_dir).replace("\\", "/"),
                                        "label": label, "files": count, "bytes": total,
                                        "verified": mismatches == 0, "mismatches": mismatches})
            result["bytes"] += total
            result["files"] += count
        except Exception as exc:
            result["skipped"].append({"src": src, "reason": f"publish failed: {type(exc).__name__}: {exc}"})
    return result


def analyze_existing_indices(inv: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Find index/manifest files already present in the input and check them."""
    out = []
    for f in inv["files"]:
        if f.get("kind") not in ("metadata", "control") or not f.get("readable") or f.get("is_symlink"):
            continue
        name = f["basename"].lower()
        if not re.search(r"(index|manifest|inventory|catalog|sqlite|\.db$)", name):
            continue
        if f["ext"] not in (".json", ".jsonl", ".ndjson", ".csv", ".tsv", ".sqlite", ".db", ".txt"):
            continue
        entry = {
            "file_id": f["file_id"], "relpath": f["relpath"], "format": f["format"],
            "entries": 0, "listed_paths": [], "stale_entries": [], "unindexed_files": [],
            "parse_error": None, "state": "unknown",
        }
        listed: List[str] = []
        try:
            if f["ext"] in (".sqlite", ".db"):
                listed = _sqlite_listed_paths(f["input_path"])
                entry["entries"] = len(listed)
            elif f["ext"] in (".json",):
                raw = open(f["input_path"], "r", encoding="utf-8", errors="replace").read()
                data = json.loads(raw)
                listed = _extract_listed_paths(data)
                entry["entries"] = len(listed)
            elif f["ext"] in (".jsonl", ".ndjson"):
                parent = os.path.dirname(f["input_path"])
                # use file (not parent) directly
                with open(f["input_path"], "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            listed.extend(_extract_listed_paths(json.loads(line)))
                        except Exception:
                            continue
                listed = list(dict.fromkeys(listed))
                entry["entries"] = len(listed)
            elif f["ext"] in (".csv", ".tsv"):
                with open(f["input_path"], "r", encoding="utf-8-sig", errors="replace", newline="") as fh:
                    rows = list(csv.reader(fh, delimiter="\t" if f["ext"] == ".tsv" else ","))
                if rows:
                    header = [h.strip().lower() for h in rows[0]]
                    path_cols = [i for i, h in enumerate(header) if re.search(r"(path|file|relpath|name|uri|url)", h)]
                    for row in rows[1:]:
                        for i in path_cols:
                            if i < len(row) and row[i].strip():
                                listed.append(row[i].strip())
                listed = list(dict.fromkeys(listed))
                entry["entries"] = len(listed)
            else:
                continue
        except Exception as exc:
            entry["parse_error"] = f"{type(exc).__name__}: {exc}"
        entry["listed_paths"] = listed[:5000]
        actual_by_rel = {x["relpath"].casefold(): x for x in inv["files"]}
        actual_by_base = defaultdict(list)
        for x in inv["files"]:
            actual_by_base[x["basename"].casefold()].append(x)
        missing = []
        for p in listed:
            norm = p.replace("\\", "/").strip()
            base = os.path.basename(norm).casefold()
            if norm.casefold() in actual_by_rel or base in actual_by_base or norm.strip("/").casefold() in actual_by_rel:
                continue
            missing.append(p)
        entry["stale_entries"] = missing[:500]
        # only count readable content files that are not themselves index/manifest/control
        actual_content = [x for x in inv["files"] if x.get("kind") in ("document", "image", "unknown") and x.get("readable")]
        listed_norm = {os.path.basename(p.replace("\\", "/")).casefold() for p in listed} | {p.replace("\\", "/").casefold() for p in listed}
        unindexed = [x["relpath"] for x in actual_content
                     if x["relpath"].casefold() not in listed_norm and x["basename"].casefold() not in listed_norm]
        entry["unindexed_files"] = unindexed[:500]
        entry["state"] = "stale" if (missing or unindexed) else "consistent" if listed else "unknown"
        out.append(entry)
    return out


def _sqlite_listed_paths(path: str) -> List[str]:
    listed: List[str] = []
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except Exception:
        return listed
    try:
        cur = con.cursor()
        tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        for t in tables:
            if t.startswith("sqlite") or t.endswith("_fts") or "_fts_" in t:
                continue
            try:
                cols = [r[1] for r in cur.execute(f'PRAGMA table_info("{t}")').fetchall()]
            except Exception:
                continue
            path_cols = [c for c in cols if re.search(r"(path|file|name|relpath|uri|url)", c.lower())]
            if not path_cols:
                continue
            for col in path_cols:
                try:
                    for (v,) in cur.execute(f'SELECT "{col}" FROM "{t}"').fetchall():
                        if isinstance(v, str) and v.strip() and (("/" in v) or ("\\" in v) or re.search(r"\.[A-Za-z0-9]{1,6}$", v)):
                            listed.append(v)
                except Exception:
                    continue
    except Exception:
        pass
    finally:
        try:
            con.close()
        except Exception:
            pass
    return list(dict.fromkeys(listed))


def _extract_listed_paths(data: Any) -> List[str]:
    out: List[str] = []

    def walk(node: Any, depth: int):
        if depth > 8:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                lk = str(k).lower()
                if lk in ("path", "file", "filename", "relpath", "filepath", "local_path", "attachment", "name", "url") and isinstance(v, str):
                    if "/" in v or "\\" in v or re.search(r"\.[A-Za-z0-9]{1,6}$", v):
                        out.append(v)
                else:
                    walk(v, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
    walk(data, 0)
    return list(dict.fromkeys(out))


def build_search_artifacts(inv: Dict[str, Any], chunks: List[Dict[str, Any]],
                           work_dir: str, output_dir: str) -> Dict[str, Any]:
    index_dir = os.path.join(work_dir, "index")
    os.makedirs(index_dir, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)
    index_path = os.path.join(index_dir, "index.jsonl")
    write_jsonl(index_path, chunks)
    stats = {
        "generated_at": _now(),
        "chunks": len(chunks),
        "files_with_chunks": len({c["file_id"] for c in chunks}),
        "total_text_chars": sum(len(c.get("text", "")) for c in chunks),
        "formats": dict(sorted((k, sum(1 for c in chunks if c.get("format") == k)) for k in {c.get("format") for c in chunks})),
        "kinds": dict(sorted((k, sum(1 for c in chunks if c.get("kind") == k)) for k in {c.get("kind") for c in chunks})),
        "index_jsonl_sha256": sha256_file(index_path)[0] if os.path.exists(index_path) else None,
        "index_jsonl": index_path,
        "index_sqlite": os.path.join(index_dir, "search_index.sqlite"),
        "existing_indices_before": analyze_existing_indices(inv),
        "rebuilt": True,
    }
    # SQLite
    db_path = stats["index_sqlite"]
    try:
        if os.path.exists(db_path):
            os.remove(db_path)
        con = sqlite3.connect(db_path)
        cur = con.cursor()
        cur.execute("CREATE TABLE files (file_id TEXT PRIMARY KEY, relpath TEXT, kind TEXT, format TEXT, sha256 TEXT, version_group_id TEXT, version_label TEXT, version_status TEXT, is_current INTEGER, text_status TEXT)")
        cur.execute("CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY, file_id TEXT, relpath TEXT, kind TEXT, format TEXT, locator_json TEXT, locator_text TEXT, section TEXT, text TEXT, version_label TEXT, version_status TEXT, is_current INTEGER, file_sha256 TEXT)")
        cur.execute("CREATE INDEX idx_chunks_file ON chunks(file_id)")
        cur.execute("CREATE INDEX idx_chunks_relpath ON chunks(relpath)")
        for f in inv["files"]:
            cur.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?)", (
                f["file_id"], f["relpath"], f.get("kind"), f.get("format"), f.get("sha256"),
                f.get("version_group_id"), f.get("version_label"), f.get("version_status"),
                1 if f.get("is_current_version") else 0, f.get("text_status"),
            ))
        for c in chunks:
            cur.execute("INSERT OR REPLACE INTO chunks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                c["chunk_id"], c["file_id"], c["relpath"], c.get("kind"), c.get("format"),
                json.dumps(c.get("locator"), ensure_ascii=False), c.get("locator_text"), c.get("section"),
                c.get("text"), c.get("version_label"), c.get("version_status"),
                1 if c.get("is_current") else 0, c.get("file_sha256"),
            ))
        fts = False
        try:
            cur.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(chunk_id UNINDEXED, file_id UNINDEXED, relpath UNINDEXED, text)")
            cur.execute("INSERT INTO chunks_fts (chunk_id, file_id, relpath, text) SELECT chunk_id, file_id, relpath, text FROM chunks")
            fts = True
        except Exception as exc:
            stats["fts5_warning"] = f"{type(exc).__name__}: {exc}"
        con.commit()
        stats["sqlite_rows"] = int(cur.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        stats["sqlite_files"] = int(cur.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        stats["fts5"] = fts
        con.close()
    except Exception as exc:
        stats["sqlite_error"] = f"{type(exc).__name__}: {exc}"
        try:
            con.close()
        except Exception:
            pass
    # output copies
    for src, name in ((index_path, "index.jsonl"), (db_path, "search_index.sqlite")):
        try:
            if os.path.exists(src):
                dst = os.path.join(output_dir, name)
                shutil.copyfile(src, dst)
        except Exception as exc:
            stats.setdefault("copy_errors", []).append(f"{name}: {exc}")
    # lookup verification for a few representative terms
    queries = ["version", "method", "data", "result"]
    lookups = []
    for q in queries:
        hits = 0
        for c in chunks:
            if q in c.get("text", "").casefold():
                hits += 1
        lookups.append({"query": q, "posting_hits": hits})
    stats["lookup_smoke_test"] = lookups
    stats["index_jsonl_sha256"] = sha256_file(index_path)[0] if os.path.exists(index_path) else None
    write_json(os.path.join(index_dir, "index_stats.json"), stats)
    return stats
