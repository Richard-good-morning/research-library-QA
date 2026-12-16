#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Inventory, metadata linking, version/alias reasoning, chunking and search."""
from __future__ import annotations

import csv
import difflib
import hashlib
import io
import json
import math
import os
import re
import stat as statmod
import unicodedata
import urllib.parse
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from xml.etree import ElementTree as ET

from rlq_common import (
    ARCHIVE_EXTS, DOCUMENT_EXTS, IMAGE_EXTS, IGNORED_DIRS, IGNORED_FILES,
    METADATA_NAME_RE, OPERATION_KEYS, OUTPUT_CONTRACT_KEYS, QUESTION_KEYS,
    TEXT_EXTS, as_list, as_str, clean_text_for_index, content_ngrams,
    decode_bytes, deep_find, ext_of, file_kind, flatten_to_strings, guess_mime,
    hash_text, human_size, is_potential_text, jaccard, json_default, normalize_for_match,
    normalize_ws, path_is_inside, read_jsonl, read_text_file, relpath_posix, safe_join,
    safe_name, sha256_bytes, sha256_file, stat_time, tokenize, truncate, word_tokens,
    write_json, write_jsonl,
)
from rlq_extract import (
    extract_file, tool_availability, _segments_from_plain, _mark_headings,
)

# ---------------------------------------------------------------------------
# permissions and inventory
# ---------------------------------------------------------------------------

def _posix_perm(path: str, st: os.stat_result) -> Dict[str, Any]:
    euid = os.geteuid()
    egid = os.getegid()
    try:
        groups = set(os.getgroups()) | {egid}
    except Exception:
        groups = {egid}
    owner = st.st_uid == euid
    group = st.st_gid in groups
    def bit(mask_owner, mask_group, mask_other):
        return bool(st.st_mode & (mask_owner if owner else mask_group if group else mask_other))
    def has(bits):
        if euid == 0 and not (st.st_mode & (statmod.S_IRUSR | statmod.S_IRGRP | statmod.S_IROTH)):
            return False
        return bool(bits)
    read_bits = has(bit(statmod.S_IRUSR, statmod.S_IRGRP, statmod.S_IROTH))
    write_bits = has(bit(statmod.S_IWUSR, statmod.S_IWGRP, statmod.S_IWOTH))
    exec_bits = has(bit(statmod.S_IXUSR, statmod.S_IXGRP, statmod.S_IXOTH))
    note = None
    if euid == 0:
        note = "process euid is root; files with no read bits for any class are still treated as restricted"
    return {
        "readable": bool(read_bits and os.access(path, os.R_OK)),
        "writable": bool(write_bits and os.access(path, os.W_OK)),
        "executable": bool(exec_bits and os.access(path, os.X_OK)),
        "permission_note": note,
        "owner_read": owner,
        "group_read": group,
        "euid": euid,
    }


def _perm_flags(path: str, st: os.stat_result) -> Dict[str, Any]:
    if os.name == "nt":
        return {
            "readable": bool(os.access(path, os.R_OK)),
            "writable": bool(os.access(path, os.W_OK)),
            "executable": bool(os.access(path, os.X_OK)),
            "permission_note": "Windows ACL semantics; os.access used",
        }
    return _posix_perm(path, st)


def _dir_can_list(path: str, st: os.stat_result) -> bool:
    if os.name == "nt":
        return bool(os.access(path, os.R_OK) and os.access(path, os.X_OK))
    flags = _posix_perm(path, st)
    # need read + execute for the effective user; re-check mode bits
    euid = os.geteuid()
    egid = os.getegid()
    try:
        groups = set(os.getgroups()) | {egid}
    except Exception:
        groups = {egid}
    owner = st.st_uid == euid
    group = st.st_gid in groups
    if euid == 0 and not (st.st_mode & (statmod.S_IRUSR | statmod.S_IRGRP | statmod.S_IROTH)):
        return False
    r = bool(st.st_mode & (statmod.S_IRUSR if owner else statmod.S_IRGRP if group else statmod.S_IROTH))
    x = bool(st.st_mode & (statmod.S_IXUSR if owner else statmod.S_IXGRP if group else statmod.S_IXOTH))
    return bool(r and x and os.access(path, os.R_OK) and os.access(path, os.X_OK))


def _base_file_record(input_root: str, path: str, st: os.stat_result, rel: str, kind: str, case_names: Sequence[str] = ()) -> Dict[str, Any]:
    flags = _perm_flags(path, st)
    return {
        "file_id": None,
        "input_path": os.path.abspath(path),
        "relpath": rel,
        "basename": os.path.basename(path),
        "ext": ext_of(path),
        "format": ext_of(path).lstrip(".") or "unknown",
        "mime": guess_mime(path),
        "kind": kind,
        "size": int(st.st_size),
        "size_human": human_size(int(st.st_size)),
        "sha256": None,
        "is_symlink": False,
        "symlink_target": None,
        "is_dir": False,
        "mtime": stat_time(st, "st_mtime"),
        "ctime": stat_time(st, "st_ctime"),
        "mode": oct(statmod.S_IMODE(st.st_mode)),
        "mode_octal": format(statmod.S_IMODE(st.st_mode), "04o"),
        "readable": flags["readable"],
        "writable": flags["writable"],
        "executable": flags["executable"],
        "permission_status": "readable" if flags["readable"] else "restricted",
        "permission_note": flags.get("permission_note"),
        "owner_uid": getattr(st, "st_uid", None),
        "owner_gid": getattr(st, "st_gid", None),
        "declared": None,
        "text_status": "not_extracted",
        "text_chars": 0,
        "extraction": {"method": None, "warnings": []},
        "page_count": None,
        "metadata_fields": {},
        "metadata_links": [],
        "version_hints": [],
        "provenance": [],
        "chunk_count": 0,
        "parse_errors": [],
        "role": None,
    }


def build_inventory(input_root: str, case_names: Sequence[str], skip_dirs: Optional[set] = None) -> Dict[str, Any]:
    skip_dirs = set(skip_dirs or set()) | IGNORED_DIRS
    files: List[Dict[str, Any]] = []
    dirs: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    def walk(directory: str, depth: int = 0):
        if depth > 40:
            errors.append({"type": "max_depth", "path": directory, "detail": "directory nesting exceeds 40"})
            return
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name.lower())
        except Exception as exc:
            errors.append({"type": "list_error", "path": directory,
                           "detail": f"{type(exc).__name__}: {exc}"})
            return
        for entry in entries:
            try:
                lst = entry.stat(follow_symlinks=False)
            except Exception as exc:
                errors.append({"type": "stat_error", "path": entry.path,
                               "detail": f"{type(exc).__name__}: {exc}"})
                continue
            rel = relpath_posix(entry.path, input_root)
            if entry.name in IGNORED_FILES:
                skipped.append({"path": rel, "reason": "ignored_os_metadata_file"})
                continue
            if entry.is_symlink():
                target = None
                try:
                    target = os.readlink(entry.path)
                except Exception:
                    pass
                target_abs = os.path.abspath(os.path.join(os.path.dirname(entry.path), target)) if target and not os.path.isabs(target) else target
                rec = _base_file_record(input_root, entry.path, lst, rel, "alias", case_names)
                rec.update({
                    "is_symlink": True,
                    "symlink_target": target,
                    "symlink_target_abs": target_abs,
                    "symlink_target_rel": relpath_posix(target_abs, input_root) if target_abs else None,
                    "symlink_target_inside_root": bool(target_abs and path_is_inside(target_abs, input_root)),
                    "symlink_target_exists": bool(target_abs and os.path.exists(target_abs)),
                    "sha256": None,
                    "readable": False,
                })
                files.append(rec)
                continue
            if entry.is_dir(follow_symlinks=False):
                flags = _perm_flags(entry.path, lst)
                can_list = _dir_can_list(entry.path, lst)
                drec = {
                    "relpath": rel, "input_path": os.path.abspath(entry.path),
                    "mode": oct(statmod.S_IMODE(lst.st_mode)),
                    "mode_octal": format(statmod.S_IMODE(lst.st_mode), "04o"),
                    "readable": flags["readable"], "executable": flags["executable"],
                    "listable": can_list,
                    "mtime": stat_time(lst, "st_mtime"),
                }
                dirs.append(drec)
                if entry.name in skip_dirs:
                    skipped.append({"path": rel, "reason": "ignored_build_or_vcs_directory"})
                    continue
                if not can_list:
                    errors.append({"type": "restricted_directory", "path": rel,
                                   "detail": "directory lacks read/execute permission; contents not listed"})
                    continue
                walk(entry.path, depth + 1)
                continue
            if not entry.is_file(follow_symlinks=False):
                skipped.append({"path": rel, "reason": "not_a_regular_file"})
                continue
            kind = file_kind(rel, ext_of(entry.name), case_names)
            rec = _base_file_record(input_root, entry.path, lst, rel, kind)
            if rec["readable"]:
                sha, size, err = sha256_file(entry.path)
                if err:
                    rec["parse_errors"].append({"type": "hash_error", "detail": err})
                else:
                    rec["sha256"] = sha
            else:
                rec["permission_status"] = "restricted"
            files.append(rec)

    walk(input_root)
    files.sort(key=lambda r: r["relpath"])
    dirs.sort(key=lambda r: r["relpath"])
    for i, rec in enumerate(files, 1):
        rec["file_id"] = f"F{i:04d}"
    tree = render_tree(input_root, dirs, files, skipped)
    return {
        "root": os.path.abspath(input_root),
        "files": files,
        "dirs": dirs,
        "skipped": skipped,
        "errors": errors,
        "tree": tree,
        "counts": {
            "files": len(files),
            "dirs": len(dirs),
            "readable": sum(1 for f in files if f["readable"]),
            "restricted": sum(1 for f in files if not f["readable"] and not f["is_symlink"]),
            "symlinks": sum(1 for f in files if f["is_symlink"]),
            "by_kind": dict(sorted((k, sum(1 for f in files if f["kind"] == k)) for k in {f["kind"] for f in files})),
            "by_format": dict(sorted((k, sum(1 for f in files if f["format"] == k)) for k in {f["format"] for f in files})),
        },
    }


def render_tree(root: str, dirs: List[Dict[str, Any]], files: List[Dict[str, Any]], skipped: List[Dict[str, Any]], max_lines: int = 2500) -> str:
    tree: Dict[str, Dict[str, Any]] = {}
    for d in dirs:
        parts = d["relpath"].split("/") if d["relpath"] != "." else []
        node = tree
        for p in parts:
            node = node.setdefault(p, {"_dir": True, "_children": {}})["_children"]
        if d["relpath"] == ".":
            node["_restricted"] = not d.get("listable", True)
    for f in files:
        parts = f["relpath"].split("/")
        node = tree
        for p in parts[:-1]:
            node = node.setdefault(p, {"_dir": True, "_children": {}})["_children"]
        node[parts[-1]] = {"_file": f}

    lines: List[str] = [f"{os.path.basename(root) or root}/"]
    counts = {"n": 0}

    def emit(node: Dict[str, Any], prefix: str):
        if counts["n"] >= max_lines:
            return
        # directories first, then files, natural-ish sort
        items = sorted(node.items(), key=lambda kv: (0 if "_dir" in kv[1] else 1, kv[0].lower()))
        for name, child in items:
            if name.startswith("_"):
                continue
            if counts["n"] >= max_lines:
                return
            if "_dir" in child:
                marker = " [restricted: contents not listed]" if child.get("_restricted") else ""
                lines.append(f"{prefix}{name}/{marker}")
                counts["n"] += 1
                emit(child.get("_children", {}), prefix + "  ")
            elif "_file" in child:
                f = child["_file"]
                if f.get("is_symlink"):
                    detail = f" -> {f.get('symlink_target') or '?'}"
                    if not f.get("symlink_target_exists"):
                        detail += " (broken)"
                else:
                    detail = f" [{f['format']}, {f['size_human']}, {f['text_status']}, sha:{str(f.get('sha256') or '-')[:10]}]"
                    if not f["readable"]:
                        detail += " [restricted]"
                lines.append(f"{prefix}{name}{detail}")
                counts["n"] += 1
    emit(tree, "  ")
    if counts["n"] >= max_lines:
        lines.append(f"... tree truncated at {max_lines} entries")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# case file parsing
# ---------------------------------------------------------------------------

CONTRACT_META_KEYS = {
    "description", "desc", "type", "required", "properties", "items", "schema",
    "example", "examples", "format", "path", "file", "files", "required_files",
    "outputs", "artifacts", "note", "notes", "title", "spec", "contract", "fields",
    "required_fields", "result_fields", "output_fields", "result", "json", "markdown",
    "columns", "default", "enum", "minimum", "maximum", "pattern",
}


def parse_case_document(case_path: Optional[str], input_root: str, task_md_path: Optional[str] = None) -> Dict[str, Any]:
    data: Any = {}
    errors: List[str] = []
    if case_path and os.path.isfile(case_path):
        try:
            raw, derr = read_text_file(case_path)
            if derr:
                errors.append(derr)
            data = json.loads(raw)
            if not isinstance(data, dict):
                data = {"value": data}
        except Exception as exc:
            errors.append(f"case JSON parse failed: {type(exc).__name__}: {exc}")
            data = {}
    else:
        errors.append("case.json not found")
    if not isinstance(data, dict):
        data = {}
    case_id = ""
    for key in ("case_id", "caseId", "id", "task_id", "taskId", "name"):
        v = data.get(key)
        if isinstance(v, (str, int, float)) and str(v).strip():
            case_id = str(v).strip()
            break
    case_id = case_id or os.path.basename(os.path.abspath(input_root.rstrip("/\\"))) or "case"
    # task.md
    if not task_md_path or not os.path.isfile(task_md_path):
        candidates = []
        for name in ("task.md", "instruction.md", "INSTRUCTION.md", "TASK.md"):
            cand = os.path.join(input_root, name)
            if os.path.isfile(cand):
                candidates.append(cand)
        task_md_path = candidates[0] if candidates else None
    task_md_text = ""
    if task_md_path and os.path.isfile(task_md_path):
        task_md_text, _ = read_text_file(task_md_path, limit=4 * 1024 * 1024)
    # output contract
    contract_raw = None
    contract_key = None
    for key in OUTPUT_CONTRACT_KEYS:
        if key in data and data.get(key) not in (None, "", [], {}):
            contract_raw = data.get(key)
            contract_key = key
            break
    if contract_raw is None:
        nested = deep_find(data, OUTPUT_CONTRACT_KEYS)
        if nested:
            contract_key, contract_raw = nested[0]
    req_fields, req_files = collect_contract_requirements(contract_raw)
    # declarations / questions / operations
    declarations = collect_declarations(data)
    questions = collect_case_questions(data)
    operations = collect_case_operations(data)
    # roots declared by the case
    roots: List[str] = []
    for key in ("input_root", "library_root", "materials_root", "files_root", "data_root", "source_dir", "workspace"):
        v = data.get(key)
        if isinstance(v, str) and v.strip():
            p = v if os.path.isabs(v) else os.path.abspath(os.path.join(os.path.dirname(case_path or input_root), v))
            if os.path.exists(p):
                roots.append(p)
    return {
        "case_json_path": os.path.abspath(case_path) if case_path else None,
        "task_md_path": os.path.abspath(task_md_path) if task_md_path else None,
        "task_md_text": task_md_text,
        "case_id": case_id,
        "data": data,
        "output_contract_key": contract_key,
        "output_contract_raw": contract_raw,
        "contract_required_fields": req_fields,
        "contract_required_files": req_files,
        "declarations": declarations,
        "questions": questions,
        "operations": operations,
        "declared_roots": roots,
        "errors": errors,
    }


def collect_contract_requirements(contract: Any) -> Tuple[List[str], List[str]]:
    fields: List[str] = []
    files: List[str] = []

    def add_field(name: Any):
        if isinstance(name, str):
            n = name.strip()
            if n and re.match(r"^[A-Za-z_][A-Za-z0-9_.\-]*$", n) and n not in fields:
                fields.append(n)

    def add_file(name: Any):
        if isinstance(name, str):
            n = name.strip()
            if n and n not in files:
                files.append(n)

    def walk(node: Any, key_hint: str = "", depth: int = 0):
        if depth > 10:
            return
        if isinstance(node, str):
            if key_hint in ("files", "required_files", "outputs", "artifacts", "result_files", "required_outputs"):
                if re.search(r"\.(json|jsonl|md|csv|tsv|txt|yaml|yml|xlsx|docx|pdf)$", node, re.I):
                    add_file(node)
            return
        if isinstance(node, list):
            for item in node:
                if key_hint in ("required", "required_fields", "fields", "result_fields", "output_fields", "top_level_fields"):
                    if isinstance(item, str):
                        add_field(item)
                    elif isinstance(item, dict):
                        for k in ("name", "field", "key"):
                            if item.get(k):
                                add_field(item[k])
                        walk(item, key_hint, depth + 1)
                elif key_hint in ("files", "required_files", "outputs", "artifacts", "result_files"):
                    if isinstance(item, str):
                        add_file(item)
                    elif isinstance(item, dict):
                        for k in ("path", "file", "filename", "name"):
                            if item.get(k):
                                add_file(item[k])
                        walk(item, key_hint, depth + 1)
                else:
                    walk(item, key_hint, depth + 1)
            return
        if isinstance(node, dict):
            # explicit lists
            for k, v in node.items():
                lk = str(k).lower()
                if lk in ("required", "required_fields", "fields", "result_fields", "output_fields", "top_level_fields", "expected_fields"):
                    walk(v, "required_fields", depth + 1)
                elif lk in ("files", "required_files", "outputs", "artifacts", "result_files", "required_outputs"):
                    walk(v, "files", depth + 1)
                elif lk in ("properties",):
                    if isinstance(v, dict):
                        for pk in v.keys():
                            add_field(pk)
                    walk(v, "properties", depth + 1)
                elif lk in ("schema",):
                    if isinstance(v, dict):
                        if isinstance(v.get("properties"), dict):
                            for pk in v.get("properties", {}).keys():
                                add_field(pk)
                        for rk in as_list(v.get("required")):
                            add_field(rk)
                    walk(v, "schema", depth + 1)
                elif lk in CONTRACT_META_KEYS:
                    walk(v, lk, depth + 1)
                else:
                    # a top-level or nested key can itself be a field name
                    if key_hint not in ("properties", "schema", "required_fields"):
                        if re.match(r"^[A-Za-z_][A-Za-z0-9_.\-]*$", str(k)):
                            add_field(str(k))
                    # if the key names an output file, record it
                    if re.search(r"\.(json|jsonl|md|csv|tsv|txt|yaml|yml)$", str(k), re.I):
                        add_file(str(k))
                    walk(v, str(k), depth + 1)
            return

    walk(contract)
    return fields, files


def _looks_like_path_value(v: Any) -> bool:
    if not isinstance(v, str) or not v.strip():
        return False
    s = v.strip()
    if len(s) > 400:
        return False
    if re.search(r"\.(pdf|docx?|xlsx?|pptx?|txt|md|csv|tsv|json|yaml|yml|tex|bib|ris|png|jpe?g|tiff?|zip)$", s, re.I):
        return True
    if "/" in s or "\\" in s:
        return True
    return False


PATH_KEYS = ("path", "file", "filename", "file_name", "relpath", "relative_path", "local_path",
             "attachment", "attachments", "filepath", "file_path", "location", "url", "uri",
             "文件", "路径", "附件", "文件名")


def collect_declarations(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    declarations: List[Dict[str, Any]] = []
    seen: set = set()

    def add_entry(entry: Any, source: str, item_id: Any = None):
        if isinstance(entry, str):
            if _looks_like_path_value(entry):
                key = (source, entry)
                if key not in seen:
                    seen.add(key)
                    declarations.append({"source": source, "declared_id": item_id, "path": entry, "declared": {"path": entry}})
            return
        if not isinstance(entry, dict):
            return
        path_val = None
        for k in PATH_KEYS:
            v = entry.get(k)
            if isinstance(v, str) and v.strip():
                path_val = v.strip()
                break
            if isinstance(v, list) and v:
                for item in v:
                    if isinstance(item, str) and item.strip():
                        path_val = item.strip()
                        break
                if path_val:
                    break
        if not path_val:
            # an id that maps to a file elsewhere
            for k in ("name", "title", "id"):
                v = entry.get(k)
                if isinstance(v, str) and _looks_like_path_value(v):
                    path_val = v
                    break
        if path_val and (_looks_like_path_value(path_val) or ext_of(path_val)):
            key = (source, path_val)
            if key not in seen:
                seen.add(key)
                declarations.append({
                    "source": source,
                    "declared_id": item_id or entry.get("id") or entry.get("item_id"),
                    "path": path_val,
                    "declared": entry,
                })
        # nested file entries
        for k in ("files", "documents", "materials", "attachments", "items", "entries", "children"):
            v = entry.get(k)
            if isinstance(v, list):
                for i, item in enumerate(v):
                    add_entry(item, source + "." + k, item.get("id") if isinstance(item, dict) else i)

    # explicit top-level file collections
    top_keys = ("files", "file_list", "documents", "document_list", "materials", "items",
                "entries", "library_files", "attachments", "assets", "corpus", "docs",
                "inputs", "library", "records", "documents_library", "materials_list")
    for key in top_keys:
        if key not in data:
            continue
        v = data[key]
        if isinstance(v, list):
            for i, item in enumerate(v):
                add_entry(item, key, i + 1)
        elif isinstance(v, dict):
            # mapping id -> entry
            for k, item in v.items():
                if isinstance(item, dict):
                    item = dict(item)
                    item.setdefault("id", k)
                    add_entry(item, key + "." + str(k), k)
                elif isinstance(item, str):
                    add_entry({"path": item, "id": k}, key + "." + str(k), k)
        elif isinstance(v, str):
            add_entry(v, key)
    # case may include a single "file" dict
    for key in ("file", "document", "material", "attachment"):
        if key in data and isinstance(data[key], (dict, str)):
            add_entry(data[key], key)
    # fallback: recursive dicts with path-like values, skipping question/contract containers
    if not declarations:
        def walk(node: Any, path: str, depth: int):
            if depth > 8:
                return
            if isinstance(node, dict):
                for k, v in node.items():
                    lk = str(k).lower()
                    if lk in QUESTION_KEYS or lk in OUTPUT_CONTRACT_KEYS or lk in ("questions", "queries", "answers", "output_contract"):
                        continue
                    if lk in PATH_KEYS and isinstance(v, str) and _looks_like_path_value(v):
                        add_entry(node, path, node.get("id"))
                        return
                    walk(v, path + "." + str(k), depth + 1)
            elif isinstance(node, list):
                for i, item in enumerate(node):
                    walk(item, f"{path}[{i}]", depth + 1)
        walk(data, "$", 0)
    return declarations


GENERIC_QID_KEYS = {
    "questions", "question", "queries", "query", "searches", "search_requests", "qa", "qas",
    "asks", "ask", "requests", "user_questions", "question_list", "research_questions",
    "prompts", "检索问题", "问题", "问答", "提问", "items", "search", "task_questions",
}


def _question_item(item: Any, source: str, hints: Dict[str, Any], qid: Any = None) -> Optional[Dict[str, Any]]:
    if isinstance(item, str):
        q = item.strip()
        if not q:
            return None
        stable_qid = None if (qid is None or str(qid).lower() in GENERIC_QID_KEYS) else str(qid)
        return {"question_id": stable_qid, "question": q,
                "source": source, "hints": hints, "raw": item}
    if isinstance(item, dict):
        q = None
        for k in ("question", "query", "text", "prompt", "ask", "title", "问题", "检索"):
            v = item.get(k)
            if isinstance(v, str) and v.strip():
                q = v.strip()
                break
        if q is None:
            # a dict mapping query ids to strings was already handled by caller
            return None
        item_hints = dict(hints)
        for k in ("filters", "filter", "scope", "expected_sources", "expected_answer", "answer_type",
                  "limit", "top_k", "k", "file", "files", "concepts", "keywords", "difficulty",
                  "source", "targets", "type", "language", "date", "version", "must_include",
                  "must_not_include", "id"):
            if k in item:
                item_hints[k] = item[k]
        item_qid = item.get("id") or item.get("qid") or item.get("question_id") or item.get("query_id")
        if item_qid is None and qid is not None and str(qid).lower() not in GENERIC_QID_KEYS:
            item_qid = qid
        return {"question_id": str(item_qid) if item_qid is not None else None, "question": q,
                "source": source, "hints": item_hints, "raw": item}
    return None


def collect_case_questions(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []

    def add(v: Any, source: str, hints: Dict[str, Any], qid: Any = None):
        if isinstance(v, dict):
            # mapping id -> question, or nested container
            if any(k in v for k in ("question", "query", "text", "prompt", "ask")):
                item = _question_item(v, source, hints, qid)
                if item:
                    found.append(item)
                return
            for k, sub in v.items():
                if str(k).lower() in QUESTION_KEYS:
                    add(sub, source + "." + str(k), hints.get("hints", {}), k)
                elif isinstance(sub, (list, dict, str)):
                    add(sub, source + "." + str(k), hints, k)
            return
        if isinstance(v, list):
            for i, item in enumerate(v):
                add(item, f"{source}[{i}]", hints, qid)
            return
        if isinstance(v, str):
            text = v.strip()
            if not text:
                return
            # split a numbered list into individual questions when it clearly is one
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if len(lines) > 1 and all(re.match(r"^(\d+[.)]|[-*•]|Q\d+[:.)]?)\s*", ln) for ln in lines):
                for j, ln in enumerate(lines):
                    q = re.sub(r"^(\d+[.)]|[-*•]|Q\d+[:.)]?)\s*", "", ln).strip()
                    if q:
                        found.append({"question_id": None, "question": q, "source": f"{source}[line{j+1}]",
                                      "hints": dict(hints), "raw": ln})
                return
            found.append({"question_id": None, "question": text, "source": source,
                          "hints": dict(hints), "raw": v})
            return

    def walk(node: Any, path: str, depth: int):
        if depth > 8:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                lk = str(k).lower()
                if lk in QUESTION_KEYS:
                    add(v, path + "." + str(k), {"container_key": k}, k)
                elif lk in OUTPUT_CONTRACT_KEYS or lk in ("output_contract", "expected_output", "expected_outputs", "result_contract"):
                    continue
                elif lk in ("operations", "actions", "tasks", "workorder", "work_order"):
                    # question-like tasks can live inside operations
                    if isinstance(v, list):
                        for i, item in enumerate(v):
                            if isinstance(item, dict) and any(x in item for x in ("question", "query", "prompt")):
                                q = _question_item(item, f"{path}.{k}[{i}]", {"operation_item": True})
                                if q:
                                    found.append(q)
                            else:
                                walk(item, f"{path}.{k}[{i}]", depth + 1)
                    else:
                        walk(v, path + "." + str(k), depth + 1)
                else:
                    walk(v, path + "." + str(k), depth + 1)
        elif isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, f"{path}[{i}]", depth + 1)

    walk(data, "$", 0)
    # deduplicate, preserving order
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for q in found:
        norm = normalize_ws(q["question"]).casefold()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        out.append(q)
    # assign ids
    used = set()
    auto = 0
    for q in out:
        qid = q.get("question_id")
        if not qid:
            auto += 1
            qid = f"Q{auto}"
        qid = str(qid)
        if qid in used:
            auto += 1
            qid = f"{qid}_{auto}"
        used.add(qid)
        q["question_id"] = qid
    return out


def collect_case_operations(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    ops: List[Dict[str, Any]] = []
    def add(v: Any, source: str):
        if isinstance(v, list):
            for i, item in enumerate(v):
                if isinstance(item, dict):
                    ops.append({"source": f"{source}[{i}]", "operation": item})
                elif isinstance(item, str):
                    ops.append({"source": f"{source}[{i}]", "operation": {"description": item}})
        elif isinstance(v, dict):
            ops.append({"source": source, "operation": v})
        elif isinstance(v, str):
            ops.append({"source": source, "operation": {"description": v}})
    for key in OPERATION_KEYS:
        if key in data:
            add(data[key], "$." + key)
    return ops


def extract_questions_from_task_md(text: str, existing: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not text:
        return []
    existing_norm = {normalize_ws(q["question"]).casefold() for q in existing}
    lines = text.splitlines()
    out: List[Dict[str, Any]] = []
    in_code = False
    heading_re = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")
    questionish_head = re.compile(r"(question|query|search|qa|retriev|ask|问题|检索|问答|查询|提问)", re.I)
    current_section = None
    section_active = False
    seen = set()
    for i, line in enumerate(lines, 1):
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        hm = heading_re.match(line)
        if hm:
            current_section = hm.group(1).strip()
            section_active = bool(questionish_head.search(current_section or ""))
            continue
        stripped = line.strip()
        if not stripped:
            continue
        candidates = []
        if section_active and re.match(r"^(\d+[.)]|[-*•]|Q\d+[:.)]?)\s+", stripped):
            candidates.append(re.sub(r"^(\d+[.)]|[-*•]|Q\d+[:.)]?)\s+", "", stripped).strip())
        elif section_active and stripped.endswith(("?", "？")):
            candidates.append(stripped)
        elif not section_active and stripped.endswith(("?", "？")) and len(stripped) < 400:
            candidates.append(stripped)
        for c in candidates:
            if not c or "playground " in c.lower() or c.startswith(("http://", "https://")):
                continue
            norm = normalize_ws(c).casefold()
            if norm in existing_norm or norm in seen:
                continue
            # Skip pure rhetorical/instructional prompts
            if len(c) < 6:
                continue
            seen.add(norm)
            out.append({
                "question_id": None,
                "question": c,
                "source": f"task.md:{i}",
                "hints": {"source_section": current_section, "question_section": bool(section_active),
                          "confidence": "candidate", "origin": "task.md"},
                "raw": stripped,
            })
    for j, q in enumerate(out, 1):
        q["question_id"] = f"TQ{j}"
    return out


# ---------------------------------------------------------------------------
# extraction pipeline
# ---------------------------------------------------------------------------

def extract_inventory(inv: Dict[str, Any], args: Any) -> Dict[str, Any]:
    tools = tool_availability()
    max_extract_size = int(getattr(args, "max_extract_bytes", 80 * 1024 * 1024) or 80 * 1024 * 1024)
    for f in inv["files"]:
        f.setdefault("_segments", [])
        f.setdefault("_text", "")
        if f["is_symlink"]:
            f["text_status"] = "link"
            f["extraction"] = {"method": "symlink", "warnings": ["alias link; target is indexed separately"]}
            continue
        if not f["readable"]:
            f["text_status"] = "restricted"
            f["extraction"] = {"method": "none", "warnings": ["permission denied; content not read"]}
            continue
        if f["size"] > max_extract_size:
            f["text_status"] = "too_large"
            f["extraction"] = {"method": "none", "warnings": [f"file exceeds extraction limit {human_size(max_extract_size)}"]}
            continue
        if f["size"] == 0:
            f["text_status"] = "empty"
            f["extraction"] = {"method": "none", "warnings": ["zero-byte file"]}
            continue
        res = extract_file(f["input_path"], f["ext"], args)
        # Optional text override supplied by the answering agent after using an
        # environment OCR / office tool.  It is applied only to readable files
        # and is recorded as a derived extraction; the permission rule above is
        # never bypassed.
        override_dir = getattr(args, "text_overrides", None)
        override_path = os.path.join(override_dir, f["file_id"] + ".txt") if override_dir else None
        override_used = False
        if override_path and os.path.isfile(override_path):
            raw_override, oerr = read_text_file(override_path, limit=20 * 1024 * 1024)
            override_text = clean_text_for_index(raw_override)
            if override_text.strip():
                override_used = True
                f["_segments"] = _segments_from_plain(override_text)
                _mark_headings(f["_segments"])
                f["_text"] = override_text
                f["_pages"] = []
                f["text_status"] = "ok"
                f["text_chars"] = len(override_text.strip())
                warnings = list(res.get("warnings", []))
                warnings.append(
                    "text override used from " + override_path +
                    "; original extraction status was " + str(res.get("text_status")) +
                    " (derived text, not the original binary)")
                if oerr:
                    warnings.append("override read warning: " + str(oerr))
                f["extraction"] = {
                    "method": "text_override",
                    "warnings": warnings,
                    "embedded_metadata": res.get("embedded_metadata", {}),
                    "needs_ocr": False,
                    "ocr": res.get("ocr", {"attempted": False}),
                    "page_count": res.get("page_count"),
                    "sheet_info": res.get("sheets"),
                    "override_path": override_path,
                    "original_text_status": res.get("text_status"),
                }
                f["page_count"] = res.get("page_count")
                add_file_provenance(f, "text_override", override_path)
                f["parse_errors"].append({"type": "text_override", "detail": "text supplied from " + override_path})
        if not override_used:
            f["_segments"] = res.get("segments", [])
            f["_text"] = clean_text_for_index(res.get("text", ""))
            f["_pages"] = res.get("pages", [])
            f["text_status"] = res.get("text_status", "unknown")
            f["text_chars"] = int(res.get("text_chars") or len(f["_text"]))
            f["extraction"] = {
                "method": res.get("method"),
                "warnings": res.get("warnings", []),
                "embedded_metadata": res.get("embedded_metadata", {}),
                "needs_ocr": bool(res.get("needs_ocr")),
                "ocr": res.get("ocr", {"attempted": False}),
                "page_count": res.get("page_count"),
                "sheet_info": res.get("sheets"),
            }
            f["page_count"] = res.get("page_count")
            f["parse_errors"].extend({"type": "extract_warning", "detail": w} for w in res.get("warnings", [])[:50])
    inv["extraction_tools"] = tools
    return inv


# ---------------------------------------------------------------------------
# metadata fields
# ---------------------------------------------------------------------------

METADATA_KEY_MAP = {
    "title": "title", "标题": "title", "dc:title": "title", "dc.title": "title",
    "author": "authors", "authors": "authors", "creator": "authors", "creators": "authors",
    "作者": "authors", "initial-creator": "authors", "lastmodifiedby": "last_modified_by",
    "year": "year", "年份": "year", "publication_year": "year", "pub_year": "year",
    "date": "date", "issued": "date", "created": "created", "modified": "modified",
    "journal": "venue", "venue": "venue", "publication": "venue", "publicationtitle": "venue",
    "container_title": "venue", "journaltitle": "venue", "booktitle": "venue", "期刊": "venue",
    "doi": "doi", "DOI": "doi", "keywords": "keywords", "keyword": "keywords",
    "tags": "keywords", "关键词": "keywords", "subject": "keywords",
    "language": "language", "lang": "language", "语言": "language",
    "version": "version", "edition": "version", "revision": "version", "版本": "version",
    "status": "status", "state": "status", "状态": "status",
    "source": "source", "provenance": "source", "origin": "source", "来源": "source",
    "url": "url", "uri": "url", "link": "url", "附件": "attachment", "attachment": "attachment",
    "document_type": "document_type", "item_type": "document_type", "type": "document_type",
    "genre": "document_type", "类型": "document_type",
    "id": "identifier", "identifier": "identifier", "item_key": "identifier", "citekey": "identifier",
    "abstract": "abstract", "summary": "abstract", "摘要": "abstract",
    "notes": "notes", "note": "notes", "comment": "notes", "备注": "notes",
    "isbn": "isbn", "issn": "issn", "pages": "pages", "volume": "volume", "issue": "issue",
    "publisher": "publisher", "pages_count": "page_count", "page_count": "page_count",
    "alias": "alias", "aliases": "aliases", "alias_of": "alias_of", "aliasof": "alias_of",
    "duplicate_of": "duplicate_of", "copy_of": "copy_of", "same_as": "duplicate_of",
    "supersedes": "supersedes", "replaces": "supersedes", "superseded_by": "superseded_by",
    "replaced_by": "superseded_by", "previous": "previous", "previous_version": "previous",
    "next": "next", "next_version": "next", "latest": "latest", "current": "is_current",
    "is_current": "is_current", "iscurrent": "is_current", "archived": "archived",
    "deprecated": "deprecated", "superseded": "superseded", "canonical": "canonical",
    "is_canonical": "canonical", "document_id": "document_id", "group": "document_id",
    "group_id": "document_id", "version_group": "document_id", "version_of": "version_of",
    "series": "document_id", "item_id": "document_id", "work_id": "document_id",
    "aliases_list": "aliases", "file": "attachment", "filepath": "attachment",
    "local_path": "attachment", "filename": "attachment", "path": "attachment",
}


def canonical_metadata_key(key: str) -> Optional[str]:
    if not key:
        return None
    k = str(key).strip()
    if k in METADATA_KEY_MAP:
        return METADATA_KEY_MAP[k]
    lk = k.lower().replace("-", "_").replace(" ", "_")
    if lk in METADATA_KEY_MAP:
        return METADATA_KEY_MAP[lk]
    # normalize common prefixes
    for prefix in ("dc.", "dc:", "prism.", "prism:", "dcterms.", "dcterms:", "bibo."):
        if lk.startswith(prefix):
            lk2 = lk[len(prefix):]
            if lk2 in METADATA_KEY_MAP:
                return METADATA_KEY_MAP[lk2]
    return None


def _join_authors(v: Any) -> Any:
    if isinstance(v, list):
        vals = []
        for item in v:
            if isinstance(item, dict):
                name = item.get("name") or item.get("literal") or item.get("family")
                if item.get("given") and item.get("family"):
                    name = item.get("given") + " " + item.get("family")
                if name:
                    vals.append(str(name))
            elif item is not None:
                vals.append(str(item))
        return "; ".join(vals) if vals else None
    if isinstance(v, dict):
        name = v.get("name") or v.get("literal")
        if not name and v.get("given") or v.get("family"):
            name = " ".join(x for x in (v.get("given"), v.get("family")) if x)
        return str(name) if name else None
    return v


def _year_from(value: Any) -> Optional[str]:
    m = re.search(r"(1[5-9]\d{2}|20\d{2}|21\d{2})", str(value or ""))
    return m.group(1) if m else None


def _metadata_priority(source: str) -> int:
    s = source or ""
    if s.startswith("declared"):
        return 50
    if s.startswith("sidecar"):
        return 40
    if s.startswith("embedded"):
        return 35
    if s.startswith("filename"):
        return 20
    if s.startswith("derived"):
        return 15
    return 10


def add_metadata_field(file: Dict[str, Any], name: str, value: Any, source: str, confidence: str = "medium",
                       evidence: Any = None, priority: Optional[int] = None) -> None:
    if value is None:
        return
    if isinstance(value, str) and not value.strip():
        return
    if isinstance(value, (list, dict)) and not value:
        return
    if name == "authors":
        value = _join_authors(value)
    fields = file.setdefault("metadata_fields", {})
    pr = priority if priority is not None else _metadata_priority(source)
    entry = {
        "value": value,
        "source": source,
        "confidence": confidence,
        "priority": pr,
        "evidence": evidence,
        "alternatives": [],
    }
    def _norm_field_value(field_name: str, val: Any) -> str:
        s = normalize_for_match(as_str(val))
        if field_name == "version":
            s = re.sub(r"^(v|ver|version|edition|rev|revision|第)\s*[.:_\-]?\s*", "", s)
            s = re.sub(r"\s*版$", "", s)
        elif field_name == "status":
            if s in ("current", "latest", "current version", "当前", "最新"):
                s = "current"
            elif s in ("superseded", "archived", "deprecated", "old", "已废弃", "已取代", "归档", "旧版"):
                s = "superseded"
        elif field_name == "year":
            m = re.search(r"(1[5-9]\d{2}|20\d{2}|21\d{2})", s)
            if m:
                s = m.group(1)
        return s

    if name not in fields:
        fields[name] = entry
    else:
        old = fields[name]
        old_norm = _norm_field_value(name, old.get("value"))
        new_norm = _norm_field_value(name, value)
        if old_norm == new_norm:
            alts = old.setdefault("alternative_sources", [])
            if source not in alts:
                alts.append(source)
            return
        entry["alternatives"] = list(old.get("alternatives", [])) + [{
            "value": old.get("value"), "source": old.get("source"),
            "confidence": old.get("confidence"), "evidence": old.get("evidence"),
        }]
        if pr > int(old.get("priority") or 0):
            fields[name] = entry
        else:
            old.setdefault("alternatives", []).append({
                "value": value, "source": source, "confidence": confidence, "evidence": evidence,
            })


def _embedded_field_candidates(embedded: Dict[str, Any]) -> List[Tuple[str, Any]]:
    out: List[Tuple[str, Any]] = []
    if not embedded:
        return out
    for k, v in embedded.items():
        canon = canonical_metadata_key(k)
        if canon and canon not in ("attachment",):
            out.append((canon, v))
    # common PDF keys
    if not any(k == "title" for k, _ in out):
        for k in ("Title", "title"):
            if embedded.get(k):
                out.append(("title", embedded[k]))
    return out


def apply_embedded_metadata(file: Dict[str, Any]) -> None:
    # Only content-bearing files get derived bibliographic fields.  Control and
    # metadata files are evidence containers, not research documents; deriving a
    # "title" from their first CSV row or JSON brace would pollute the catalog.
    if file.get("kind") not in ("document", "image", "unknown"):
        return
    embedded = file.get("extraction", {}).get("embedded_metadata") or {}
    for k, v in _embedded_field_candidates(embedded):
        add_metadata_field(file, k, v, "embedded:" + file["format"], "high" if k in ("title", "authors", "doi", "year") else "medium")
    # dates -> year
    if not file["metadata_fields"].get("year"):
        for k in ("created", "modified", "date", "creationdate", "moddate", "datetimeoriginal"):
            y = _year_from(embedded.get(k))
            if y:
                add_metadata_field(file, "year", y, f"embedded:{k}", "medium")
                break
    # pages
    if not file["metadata_fields"].get("page_count"):
        for k in ("pages", "page_count", "pagecount"):
            if embedded.get(k):
                add_metadata_field(file, "page_count", embedded[k], "embedded", "high")
                break
    # derived from text: DOI, arXiv
    text = file.get("_text", "")
    if text and not file["metadata_fields"].get("doi"):
        m = re.search(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", text[:100000])
        if m:
            add_metadata_field(file, "doi", m.group(1).rstrip(".,;)"), "derived:text", "medium")
    if text and not file["metadata_fields"].get("title"):
        # first markdown heading / first short line
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        for ln in lines[:8]:
            if re.match(r"^#{1,3}\s+\S", ln):
                add_metadata_field(file, "title", re.sub(r"^#{1,3}\s+", "", ln), "derived:first_heading", "medium")
                break
        if not file["metadata_fields"].get("title") and lines and len(lines[0]) <= 180 and not lines[0].endswith((".", ";", ":")):
            add_metadata_field(file, "title", lines[0], "derived:first_line", "low")
    if text and not file["metadata_fields"].get("year"):
        y = None
        m = re.search(r"(?:year|published|date)\s*[:：]\s*(19\d{2}|20\d{2}|21\d{2})", text[:5000], re.I)
        if m:
            y = m.group(1)
        if y:
            add_metadata_field(file, "year", y, "derived:text", "low")
    # filename hints
    stem = os.path.splitext(file["basename"])[0]
    add_metadata_field(file, "filename_stem", stem, "filename", "high")
    base_low = stem.lower()
    for dt in ("article", "paper", "preprint", "manuscript", "dataset", "data", "report",
               "protocol", "thesis", "dissertation", "slides", "poster", "notes", "supplement",
               "supplementary", "review", "chapter", "book", "equation", "figure", "table"):
        if re.search(r"(^|[_\-\s.])" + re.escape(dt) + r"($|[_\-\s.\d])", base_low):
            add_metadata_field(file, "document_type", dt, "filename", "low")
            break
    m = re.search(r"(19\d{2}|20\d{2}|21\d{2})", stem)
    if m and not file["metadata_fields"].get("year"):
        add_metadata_field(file, "year", m.group(1), "filename", "low")
    m = version_token(stem)
    if m:
        add_metadata_field(file, "version", m["label"], "filename", "medium")


VERSION_RE = re.compile(
    r"(?:^|[_\-\s.(（\[])(?:v|ver|version|rev|revision|edition|ed|第)\s*[.:_\-]?\s*(\d+(?:\.\d+)*)(?:\s*版)?",
    re.I,
)


def version_token(name: str) -> Optional[Dict[str, Any]]:
    stem = os.path.splitext(name)[0]
    m = VERSION_RE.search(stem)
    if not m:
        return None
    raw = m.group(1)
    try:
        key = tuple(int(x) for x in raw.split("."))
    except Exception:
        key = (0,)
    label = "v" + raw
    return {"label": label, "key": key, "raw": m.group(0).strip(" _-.("), "pos": m.start()}


STATUS_WORDS = {
    "draft": -4, "preprint": -3, "submitted": -2, "review": -1, "accepted": 1,
    "final": 2, "published": 3, "camera_ready": 3, "camera-ready": 3, "latest": 5,
    "current": 5, "new": 4, "old": -5, "outdated": -5, "archived": -5, "archive": -5,
    "superseded": -6, "deprecated": -6, "obsolete": -6, "previous": -4, "backup": -6,
    "草稿": -4, "预印本": -3, "终稿": 2, "最终版": 2, "已发表": 3, "最新": 5, "当前": 5,
    "旧版": -5, "已废弃": -6, "归档": -5, "已取代": -6, "替代": -6,
}


def status_hint(text: str) -> Optional[int]:
    low = (text or "").lower()
    best = None
    for w, rank in STATUS_WORDS.items():
        if w in low:
            if best is None or rank > best:
                best = rank
    return best


def date_token(name: str) -> Optional[str]:
    m = re.search(r"(20\d{2}|19\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])", name)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.search(r"(20\d{2}|19\d{2})[-_.]?(0[1-9]|1[0-2])", name)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return None


def strip_version_tokens(stem: str) -> str:
    s = stem
    s = VERSION_RE.sub(" ", s)
    # Treat underscore as a separator too: \b does not fire inside "paper_copy".
    s = re.sub(r"(?i)(?<![a-z0-9])(v|ver|version|rev|revision|edition|ed|final|draft|old|new|latest|current|copy|duplicate|alias|archived|superseded|corrected|updated)(?![a-z0-9])", " ", s)
    s = re.sub(r"(?i)(最终版|终稿|草稿|旧版|副本|最新|当前|归档|已废弃)", " ", s)
    s = re.sub(r"\(\s*\d+\s*\)", " ", s)
    s = re.sub(r"(20\d{2}|19\d{2})[-_.]?(0[1-9]|1[0-2])?([-_.]?(0[1-9]|[12]\d|3[01]))?", " ", s)
    s = re.sub(r"[_\-.\s]+", " ", s).strip().lower()
    return s


def apply_declared_and_sidecar(file: Dict[str, Any], case: Dict[str, Any], records: List[Dict[str, Any]],
                               directives: List[Dict[str, Any]]) -> None:
    # declared metadata and relations from case.json
    declared = file.get("declared")
    if isinstance(declared, dict):
        add_file_provenance(file, "declared:case.json", case.get("case_json_path"))
        for k, v in declared.items():
            canon = canonical_metadata_key(k)
            if canon and canon not in ("attachment", "alias", "aliases", "alias_of", "duplicate_of",
                                      "copy_of", "supersedes", "superseded_by", "previous", "next",
                                      "is_current", "archived", "deprecated", "superseded", "canonical",
                                      "document_id", "version_of", "latest"):
                add_metadata_field(file, canon, v, "declared:case.json", "high",
                                   evidence={"source_file": case.get("case_json_path"),
                                             "locator": {"type": "case_entry",
                                                         "declared_id": declared.get("id"),
                                                         "path": declared.get("path")},
                                             "quote": None})
            if canon in ("attachment",):
                continue
            hint = extract_version_hint_from_raw(k, v, "declared:case.json", {"type": "case_entry", "declared_id": file["declared"].get("id") if isinstance(file.get("declared"), dict) else None, "path": file["declared"].get("path") if isinstance(file.get("declared"), dict) else None})
            if hint:
                file["version_hints"].append(hint)
        if isinstance(declared.get("metadata"), dict):
            for k, v in declared["metadata"].items():
                canon = canonical_metadata_key(k)
                if canon:
                    add_metadata_field(file, canon, v, "declared:case.json.metadata", "high")
    # sidecar records already matched to this file by add_metadata_links
    for link in file.get("metadata_links", []):
        rec = link.get("data") or {}
        for k, v in rec.items():
            canon = canonical_metadata_key(k)
            if canon and canon not in ("attachment", "alias", "aliases", "alias_of", "duplicate_of",
                                      "copy_of", "supersedes", "superseded_by", "previous", "next",
                                      "is_current", "archived", "deprecated", "superseded", "canonical",
                                      "document_id", "version_of", "latest"):
                add_metadata_field(file, canon, v, link.get("source", "sidecar"), link.get("confidence", "medium"),
                                   evidence={"source_file": link.get("source_file"),
                                             "locator": link.get("locator"),
                                             "quote": link.get("evidence")})
        hint = extract_version_hint_from_raw(None, rec, link.get("source", "sidecar"), {
            "type": "sidecar_record", "source": link.get("source"),
            "locator": link.get("locator"), "evidence": link.get("evidence"),
        })
        if hint:
            file["version_hints"].append(hint)
    # Prose directives are resolved against the inventory in build_relations; they
    # must not be attached to the notes file that merely mentions the names.


def add_file_provenance(file: Dict[str, Any], source: str, detail: Any = None) -> None:
    prov = file.setdefault("provenance", [])
    for p in prov:
        if p.get("source") == source and p.get("detail") == detail:
            return
    prov.append({"source": source, "detail": detail})


def extract_version_hint_from_raw(key: Any, value: Any, source: str, evidence: Any) -> Optional[Dict[str, Any]]:
    """Interpret relation keys in a raw mapping.  key=None means whole record."""
    hints: List[Dict[str, Any]] = []
    if key is None and isinstance(value, dict):
        for k, v in value.items():
            h = extract_version_hint_from_raw(k, v, source, evidence)
            if h:
                hints.append(h)
        if not hints:
            return None
        # merge into one hint, keeping lists
        merged: Dict[str, Any] = {"source": source, "evidence": evidence, "confidence": "medium"}
        for h in hints:
            for k, v in h.items():
                if k in ("source", "evidence", "confidence"):
                    continue
                if v is not None:
                    merged[k] = v
        return merged
    canon = canonical_metadata_key(str(key or "")) if key is not None else None
    if canon not in ("alias", "aliases", "alias_of", "duplicate_of", "copy_of", "supersedes",
                     "superseded_by", "previous", "next", "is_current", "archived", "deprecated",
                     "superseded", "canonical", "document_id", "version_of", "latest", "status",
                     "version"):
        return None
    if key is not None and str(key).lower() in ("version",) or canon == "version":
        return {"source": source, "evidence": evidence, "confidence": "medium", "version": value}
    if canon in ("alias", "aliases"):
        return {"source": source, "evidence": evidence, "confidence": "medium", "alias_list": value}
    if canon in ("alias_of", "duplicate_of", "copy_of"):
        return {"source": source, "evidence": evidence, "confidence": "medium", "alias_of": value}
    if canon == "supersedes":
        return {"source": source, "evidence": evidence, "confidence": "medium", "supersedes": value}
    if canon == "superseded_by":
        return {"source": source, "evidence": evidence, "confidence": "medium", "superseded_by": value}
    if canon in ("previous", "version_of"):
        return {"source": source, "evidence": evidence, "confidence": "medium", "previous": value}
    if canon == "next":
        return {"source": source, "evidence": evidence, "confidence": "medium", "next": value}
    if canon in ("is_current", "latest"):
        return {"source": source, "evidence": evidence, "confidence": "medium", "is_current": bool(value) if not isinstance(value, str) else value.lower() in ("1", "true", "yes", "y", "是", "当前")}
    if canon in ("archived", "deprecated", "superseded"):
        val = bool(value) if not isinstance(value, str) else value.lower() in ("1", "true", "yes", "y", "是")
        return {"source": source, "evidence": evidence, "confidence": "medium", "archived": val, "superseded_flag": val}
    if canon == "canonical":
        val = bool(value) if not isinstance(value, str) else value.lower() in ("1", "true", "yes", "y", "是")
        return {"source": source, "evidence": evidence, "confidence": "medium", "canonical": val}
    if canon == "document_id":
        return {"source": source, "evidence": evidence, "confidence": "medium", "document_id": value}
    if canon == "status":
        return {"source": source, "evidence": evidence, "confidence": "medium", "status": value}
    return None


# ---------------------------------------------------------------------------
# sidecar parsing and linking
# ---------------------------------------------------------------------------

def _read_raw_for_parse(file: Dict[str, Any], limit: int = 25 * 1024 * 1024) -> Optional[str]:
    if not file.get("readable"):
        return None
    if file.get("size", 0) > limit:
        return None
    try:
        with open(file["input_path"], "rb") as fh:
            return decode_bytes(fh.read())[0]
    except Exception:
        return None


def _record_from_mapping(data: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten nested record values into a plain dict for canonical field lookup."""
    out: Dict[str, Any] = {}
    for k, v in data.items():
        if v is None:
            continue
        if isinstance(v, (str, int, float, bool)):
            out[k] = v
        elif isinstance(v, list) and all(isinstance(x, (str, int, float, bool)) for x in v):
            out[k] = v
        elif isinstance(v, dict):
            # nested metadata / custom dict: expose its keys too
            for k2, v2 in v.items():
                if isinstance(v2, (str, int, float, bool)) and k2 not in out:
                    out[k2] = v2
            if k not in out:
                out[k] = v
        else:
            out[k] = v
    return out


def parse_sidecar_file(file: Dict[str, Any]) -> List[Dict[str, Any]]:
    ext = file["ext"]
    raw = _read_raw_for_parse(file)
    if raw is None:
        return []
    records: List[Dict[str, Any]] = []
    src = "sidecar:" + file["relpath"]

    def push(data: Any, locator: Any, evidence: Any = None):
        if isinstance(data, dict):
            d = _record_from_mapping(data)
        elif isinstance(data, (str, int, float, bool)):
            d = {"value": data}
        else:
            return
        records.append({"source": src, "data": data, "fields": d, "locator": locator, "evidence": evidence,
                        "source_file_id": file["file_id"]})

    if ext in (".csv", ".tsv"):
        try:
            rows = list(csv.reader(io.StringIO(raw), delimiter="\t" if ext == ".tsv" else ","))
        except Exception:
            return []
        if not rows:
            return []
        header = [h.strip() for h in rows[0]]
        for i, row in enumerate(rows[1:], 2):
            obj = {}
            for j, h in enumerate(header):
                obj[h or f"col{j+1}"] = row[j].strip() if j < len(row) else ""
            if any(str(v).strip() for v in obj.values()):
                push(obj, {"type": "csv", "row": i, "header_row": 1, "header": header},
                     " | ".join(f"{k}={v}" for k, v in obj.items() if str(v).strip()))
    elif ext in (".json",):
        try:
            data = json.loads(raw)
        except Exception:
            return []
        base_locator = {"type": "json", "path": "$"}
        if isinstance(data, list):
            for i, item in enumerate(data):
                push(item, {"type": "json", "path": f"$[{i}]"}, json.dumps(item, ensure_ascii=False)[:500])
        elif isinstance(data, dict):
            # common containers
            containers = []
            for k in ("files", "items", "records", "documents", "entries", "data", "results", "library"):
                if isinstance(data.get(k), list):
                    containers.append((k, data[k]))
            if containers:
                for k, arr in containers:
                    for i, item in enumerate(arr):
                        push(item, {"type": "json", "path": f"$.{k}[{i}]"}, json.dumps(item, ensure_ascii=False)[:500])
            else:
                # mapping id -> record?
                mapped = [(k, v) for k, v in data.items() if isinstance(v, dict)]
                if mapped and len(mapped) >= 1 and all(
                    any(isinstance(vv, (str, int, float, bool)) for vv in v.values()) for _, v in mapped
                ):
                    for k, v in mapped:
                        vv = dict(v)
                        vv.setdefault("id", k)
                        push(vv, {"type": "json", "path": f"$.{k}"}, json.dumps(v, ensure_ascii=False)[:500])
                else:
                    push(data, base_locator, json.dumps(data, ensure_ascii=False)[:500])
    elif ext in (".jsonl", ".ndjson"):
        for i, line in enumerate(raw.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception:
                continue
            push(item, {"type": "jsonl", "line": i}, line[:500])
    elif ext in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
            data = yaml.safe_load(raw)
            if isinstance(data, list):
                for i, item in enumerate(data):
                    push(item, {"type": "yaml", "path": f"$[{i}]"}, json.dumps(item, ensure_ascii=False, default=str)[:500])
            elif isinstance(data, dict):
                for k in ("files", "items", "records", "documents", "entries", "library"):
                    if isinstance(data.get(k), list):
                        for i, item in enumerate(data[k]):
                            push(item, {"type": "yaml", "path": f"$.{k}[{i}]"}, json.dumps(item, ensure_ascii=False, default=str)[:500])
                        break
                else:
                    push(data, {"type": "yaml", "path": "$"}, raw[:500])
        except Exception:
            # minimal YAML subset parser
            for bi, block in enumerate(re.split(r"(?m)^\s*-\s+(?=\w+\s*:)", raw)):
                obj = {}
                for line in block.splitlines():
                    m = re.match(r"^\s*-\s*([\w\- ]+):\s*(.*)$", line) or re.match(r"^\s*([\w\- ]+):\s*(.*)$", line)
                    if m:
                        k, v = m.group(1).strip(), m.group(2).strip().strip('"\'')
                        obj[k] = v
                if obj:
                    push(obj, {"type": "yaml", "block": bi + 1}, "\n".join(block.splitlines())[:500])
    elif ext == ".bib":
        for entry in parse_bibtex(raw):
            push(entry["data"], {"type": "bibtex", "entry": entry["key"]}, entry["raw"][:500])
    elif ext == ".ris":
        for entry in parse_ris(raw):
            push(entry["data"], {"type": "ris", "record": entry.get("record")}, entry.get("raw", "")[:500])
    elif ext in (".xml",):
        try:
            root = ET.fromstring(raw)
        except Exception:
            return []
        # generic: each direct child is a record
        for i, child in enumerate(list(root)):
            data = {}
            for elem in child.iter():
                tag = elem.tag.rsplit("}", 1)[-1]
                if elem.text and elem.text.strip() and tag not in ("item", "record"):
                    data.setdefault(tag, elem.text.strip())
            if data:
                push(data, {"type": "xml", "element": child.tag, "index": i}, ET.tostring(child, encoding="unicode")[:500])
    return records


def parse_bibtex(raw: str) -> List[Dict[str, Any]]:
    out = []
    for m in re.finditer(r"@(\w+)\s*\{\s*([^,\s]+)\s*,", raw):
        entry_type = m.group(1).lower()
        key = m.group(2)
        start = m.end()
        depth = 1
        i = m.start()
        # find matching closing brace from the opening brace
        open_idx = raw.find("{", m.start())
        i = open_idx + 1
        while i < len(raw) and depth > 0:
            if raw[i] == "{":
                depth += 1
            elif raw[i] == "}":
                depth -= 1
            i += 1
        body = raw[open_idx + 1:i - 1]
        fields = {}
        for fm in re.finditer(r"(\w[\w\-]*)\s*=\s*(\{(?:[^{}]|\{[^{}]*\})*\}|\"[^\"]*\"|[^,\s]+)", body):
            fname = fm.group(1).lower()
            val = fm.group(2).strip()
            if val.startswith("{") and val.endswith("}"):
                val = val[1:-1]
            elif val.startswith('"') and val.endswith('"'):
                val = val[1:-1]
            fields[fname] = re.sub(r"\s+", " ", val)
        fields["entry_type"] = entry_type
        fields["citekey"] = key
        if entry_type == "article" and fields.get("journal"):
            fields.setdefault("venue", fields["journal"])
        if entry_type in ("inproceedings", "incollection") and fields.get("booktitle"):
            fields.setdefault("venue", fields["booktitle"])
        out.append({"key": key, "data": fields, "raw": raw[m.start():i]})
    return out


def parse_ris(raw: str) -> List[Dict[str, Any]]:
    out = []
    cur: Dict[str, Any] = {}
    raw_lines: List[str] = []
    record = 0
    for line in raw.splitlines():
        m = re.match(r"^([A-Z0-9]{2})\s{1,2}-\s?(.*)$", line)
        if not m:
            continue
        tag, val = m.group(1), m.group(2).strip()
        if tag == "TY":
            cur = {"type": val}
            raw_lines = [line]
            continue
        if tag == "ER":
            if cur:
                data = dict(cur)
                # title, authors etc. remain under standard names; add convenient aliases
                if "TI" in cur or "T1" in cur:
                    data["title"] = cur.get("TI") or cur.get("T1")
                if "AU" in cur or "A1" in cur:
                    data["authors"] = cur.get("AU") or cur.get("A1")
                if "PY" in cur or "Y1" in cur:
                    data["year"] = cur.get("PY") or cur.get("Y1")
                if "JO" in cur or "JF" in cur or "T2" in cur:
                    data["venue"] = cur.get("JO") or cur.get("JF") or cur.get("T2")
                if "DO" in cur:
                    data["doi"] = cur["DO"]
                if "KW" in cur:
                    data["keywords"] = cur["KW"]
                if "AB" in cur:
                    data["abstract"] = cur["AB"]
                if "UR" in cur:
                    data["url"] = cur["UR"]
                if "L1" in cur or "L2" in cur:
                    data["file"] = cur.get("L1") or cur.get("L2")
                if "ID" in cur:
                    data["id"] = cur["ID"]
                out.append({"data": data, "raw": "\n".join(raw_lines), "record": record})
                record += 1
            cur = {}
            raw_lines = []
            continue
        raw_lines.append(line)
        if tag in cur:
            if not isinstance(cur[tag], list):
                cur[tag] = [cur[tag]]
            cur[tag].append(val)
        else:
            cur[tag] = val
    return out


def _identifier_candidates(file: Dict[str, Any]) -> List[str]:
    base = file["basename"]
    stem = os.path.splitext(base)[0]
    rel = file["relpath"]
    vals = {
        rel, rel.replace("/", "\\"), base, stem,
        os.path.abspath(file["input_path"]),
        os.path.splitext(os.path.basename(rel))[0],
        strip_version_tokens(stem),
    }
    declared = file.get("declared")
    if isinstance(declared, dict):
        for k in ("id", "declared_id", "item_id", "key", "citekey", "identifier"):
            v = declared.get(k)
            if isinstance(v, (str, int)):
                vals.add(str(v))
        if isinstance(declared.get("metadata"), dict):
            for k in ("id", "identifier", "citekey"):
                v = declared["metadata"].get(k)
                if isinstance(v, (str, int)):
                    vals.add(str(v))
    for link in file.get("metadata_links", []):
        for k in ("id", "identifier", "citekey", "item_key"):
            v = (link.get("data") or {}).get(k)
            if isinstance(v, (str, int)):
                vals.add(str(v))
    return [v for v in vals if isinstance(v, str) and v.strip()]


def score_record_to_file(record: Dict[str, Any], file: Dict[str, Any]) -> Tuple[float, str]:
    fields = record.get("fields", {})
    path_val = None
    for k in ("file", "path", "filename", "file_name", "relpath", "relative_path", "local_path",
              "attachment", "filepath", "file_path", "location", "url", "uri", "name", "title"):
        v = fields.get(k) if k in fields else (record.get("data") or {}).get(k)
        if isinstance(v, str) and v.strip():
            if k in ("name", "title") and not _looks_like_path_value(v):
                continue
            path_val = v.strip()
            break
    candidates = [c.casefold() for c in _identifier_candidates(file)]
    best = (0.0, "")
    if path_val:
        pv = path_val.strip()
        # strip file:// and anchor parts
        if pv.startswith("file://"):
            pv = urllib.parse.unquote(urllib.parse.urlparse(pv).path)
        pv = pv.replace("\\", "/")
        pvl = pv.casefold()
        base = file["basename"].casefold()
        stem = os.path.splitext(file["basename"])[0].casefold()
        if pvl == file["relpath"].casefold() or pvl == os.path.abspath(file["input_path"]).replace("\\", "/").casefold():
            return 1.0, "exact_path"
        if pvl.endswith("/" + base) or pvl.endswith("/" + file["relpath"].casefold()):
            return 0.98, "path_suffix"
        if pvl == base or pvl == stem:
            return 0.95, "basename"
        if pvl.endswith("/" + base):
            return 0.95, "basename_path"
        pstem = os.path.splitext(os.path.basename(pvl))[0]
        n_base_stem = strip_version_tokens(stem)
        n_pstem = strip_version_tokens(pstem)
        if n_base_stem and n_base_stem == n_pstem:
            return 0.9, "normalized_stem"
        # no separators: maybe a URI or Zotero attachment path with encoded characters
        if base in pvl or stem in pvl:
            # require reasonable length to avoid "data" matching everything
            if len(stem) >= 4 and (pvl.endswith(".pdf") or pvl.endswith(".docx") or pvl.endswith(".xlsx") or pvl.endswith(".txt") or pvl.endswith(".md") or "/" in pvl or "\\" in pvl):
                return 0.78, "substring"
            if len(stem) >= 8:
                return 0.72, "substring_short"
    # identifiers from record (id/key)
    for key in ("id", "identifier", "citekey", "item_key", "key"):
        v = fields.get(key) if key in fields else (record.get("data") or {}).get(key)
        if isinstance(v, str) and v.strip():
            vl = v.strip().casefold()
            if vl in candidates:
                return 0.86, "identifier"
    # title fallback
    title = fields.get("title") or (record.get("data") or {}).get("title")
    if isinstance(title, str) and title.strip():
        file_title = (file.get("metadata_fields", {}).get("title", {}) or {}).get("value")
        if isinstance(file_title, str) and file_title.strip():
            a = normalize_for_match(title)
            b = normalize_for_match(file_title)
            if a and b:
                if a == b:
                    return 0.8, "title"
                ratio = difflib.SequenceMatcher(None, a, b).ratio()
                if ratio >= 0.9:
                    return 0.7 * ratio, "title_similarity"
    return best


def link_sidecar_records(inv: Dict[str, Any]) -> Dict[str, Any]:
    files = inv["files"]
    all_records: List[Dict[str, Any]] = []
    for f in files:
        if f["kind"] != "metadata" or f.get("is_symlink") or not f.get("readable"):
            continue
        recs = parse_sidecar_file(f)
        for rec in recs:
            rec["source_file"] = f["relpath"]
            all_records.append(rec)
    unlinked = []
    linked_counts = defaultdict(int)
    for rec in all_records:
        scored = []
        for f in files:
            if f["kind"] == "control" or f.get("is_symlink"):
                continue
            # don't link metadata records to control/instruction files or to themselves
            score, how = score_record_to_file(rec, f)
            if score >= 0.72:
                scored.append((score, how, f))
        scored.sort(key=lambda x: (-x[0], x[2]["file_id"]))
        if not scored:
            unlinked.append(rec)
            continue
        # Keep ties: if same basename appears in multiple directories, attach defensively.
        top_score = scored[0][0]
        top = [s for s in scored if s[0] >= top_score - 0.001] if top_score >= 0.9 else [scored[0]]
        if top_score < 0.8:
            top = [scored[0]]
        for score, how, f in top:
            link = {
                "source": rec["source"], "source_file": rec["source_file"],
                "source_file_id": rec["source_file_id"], "locator": rec.get("locator"),
                "match": how, "score": round(score, 3),
                "confidence": "high" if score >= 0.95 else "medium" if score >= 0.85 else "low",
                "data": rec.get("data"), "fields": rec.get("fields"), "evidence": rec.get("evidence"),
            }
            f.setdefault("metadata_links", []).append(link)
            linked_counts[f["file_id"]] += 1
    inv["sidecar_records"] = all_records
    inv["unlinked_records"] = unlinked
    inv["sidecar_record_count"] = len(all_records)
    return {"records": all_records, "unlinked": unlinked, "linked": sum(linked_counts.values())}


def parse_relation_directives(inv: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Heuristically turn prose in metadata/control notes into relation candidates."""
    known = []
    for f in inv["files"]:
        known.extend(_identifier_candidates(f))
    known = sorted(set(k for k in known if k), key=len, reverse=True)
    known_base = {os.path.basename(k).casefold(): k for k in known}
    directives: List[Dict[str, Any]] = []
    directives_seen = set()
    for f in inv["files"]:
        if f["kind"] not in ("metadata", "control") or f.get("is_symlink") or not f.get("readable"):
            continue
        # Only human-readable prose notes are scanned for relation statements.
        # CSV/JSON/YAML/XML mappings are parsed structurally below, and scanning
        # raw JSON/CSV lines for the word "alias" produces false relations.
        if f["ext"] not in (".md", ".markdown", ".txt", ".rst", ".org", ".log", ".adoc"):
            continue
        text = f.get("_text", "")
        if not text:
            continue
        for li, line in enumerate(text.splitlines(), 1):
            s = line.strip()
            if not s or len(s) > 1200:
                continue
            low = s.lower()
            alias_strong = bool(re.search(
                r"(?i)(is\s+an?\s+alias\s+of|is\s+alias\s+for|alias\s+of|别名(?:是|为|：|:)|的别名|copy\s+of|副本(?:是|为|：|:)|shortcut\s+(?:for|to|of))",
                s))
            version_strong = any(k in low for k in (
                "supersed", "replace", "取代", "替代", "previous version", "旧版本", "旧版"))
            if not alias_strong and not version_strong:
                continue
            # find known basenames / relative paths mentioned in the line
            mentioned = []
            for kb, orig in known_base.items():
                if not kb:
                    continue
                # Require a token boundary so "data.csv" is not found inside
                # "metadata.csv".  Underscore is a normal filename separator.
                if re.search(r"(?<![A-Za-z0-9_])" + re.escape(kb) + r"(?![A-Za-z0-9_])", low):
                    mentioned.append(orig)
            # also extract explicit file-like tokens not in known list
            for m in re.finditer(r"([A-Za-z0-9_\-./\u4e00-\u9fff()\[\] ]{1,120}\.(?:pdf|docx?|xlsx?|pptx?|txt|md|csv|tsv|tex|bib|ris))", s, re.I):
                tok = m.group(1).strip()
                if tok not in mentioned:
                    mentioned.append(tok)
            if not mentioned:
                continue
            # dedupe preserving order
            mentioned = list(dict.fromkeys(mentioned))
            kind = None
            newer = older = alias = None
            conf = "low"
            if alias_strong:
                kind = "alias"
                if len(mentioned) >= 2:
                    alias, target = mentioned[0], mentioned[1]
                    # phrase "A is an alias of B" / "B 的别名是 A"
                    m1 = re.search(r"([^,;]+?)\s+(?:is\s+an?\s+alias\s+of|is\s+alias\s+for|别名(?:为|是)?|的副本|copy of)\s+([^,;]+)", s, re.I)
                    if m1:
                        pass
                    if any(k in low for k in ("别名是", "alias of", "alias for", "copy of", "的副本")):
                        alias, target = mentioned[0], mentioned[1]
                    if re.search(r"的别名(?:是|为)", s) and len(mentioned) >= 2:
                        alias, target = mentioned[1], mentioned[0]
                    elif "alias" in low and "->" in low:
                        alias, target = mentioned[0], mentioned[1]
                    # if line is "B is an alias of A" and mentions [B, A] this is right
                    # if "A is the target of alias B" reversed would be rare
                    from_aliases = None
                    # try to parse "A = B" style
                    directives.append({
                        "kind": "alias", "alias": alias, "canonical": target,
                        "source": "prose:" + f["relpath"], "file_id": f["file_id"],
                        "target_file_id": f["file_id"], "target_relpath": f["relpath"],
                        "locator": {"type": "line", "line": li, "file": f["relpath"]},
                        "quote": s[:500], "confidence": conf,
                        "resolve_names": {"alias": alias, "canonical": target},
                    })
                    directives_seen.add((f["file_id"], li, "alias"))
                    continue
            if version_strong:
                if ("superseded by" in low or "被" in s and "取代" in s) and len(mentioned) >= 2:
                    older, newer = mentioned[0], mentioned[1]
                elif any(k in low for k in ("supersedes", "replaces", "取代", "替代")) and len(mentioned) >= 2:
                    newer, older = mentioned[0], mentioned[1]
                elif any(k in low for k in ("previous version", "旧版本", "旧版", "previous")) and len(mentioned) >= 1:
                    older = mentioned[0]
                    newer = mentioned[1] if len(mentioned) > 1 else None
                elif any(k in low for k in ("current version", "latest version", "最新版本", "当前版本", "latest")) and len(mentioned) >= 1:
                    newer = mentioned[0]
                    older = mentioned[1] if len(mentioned) > 1 else None
                else:
                    newer = mentioned[0]
                    older = mentioned[1] if len(mentioned) > 1 else None
                if newer and older:
                    strong = True
                    directives.append({
                        "kind": "version",
                        "newer": newer, "older": older,
                        "strong": strong,
                        "source": "prose:" + f["relpath"], "file_id": f["file_id"],
                        "target_file_id": f["file_id"], "target_relpath": f["relpath"],
                        "locator": {"type": "line", "line": li, "file": f["relpath"]},
                        "quote": s[:500], "confidence": conf,
                        "resolve_names": {"newer": newer, "older": older},
                        "raw_mentioned": mentioned,
                    })
                    directives_seen.add((f["file_id"], li, "version"))
    return directives


def _first_field(fields: Dict[str, Any], keys: Sequence[str]) -> Any:
    for k in keys:
        v = fields.get(k)
        if v not in (None, "", [], {}):
            return v
    return None


def _as_values(v: Any) -> List[str]:
    if v is None:
        return []
    if isinstance(v, str):
        parts = [v]
        if ";" in v:
            parts = [x.strip() for x in v.split(";")]
        return [x.strip() for x in parts if x.strip()]
    if isinstance(v, list):
        out: List[str] = []
        for item in v:
            out.extend(_as_values(item))
        return out
    return [str(v).strip()] if str(v).strip() else []


def parse_structured_relation_directives(inv: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Turn mapping-style metadata records into alias/version directives.

    Example rows: ``{"alias": "copy.pdf", "target": "paper_v2.pdf"}`` or
    ``{"file": "paper_v2.pdf", "supersedes": "paper_v1.pdf"}``.  These mappings
    are explicit, so they get high confidence and do not depend on prose parsing.
    """
    out: List[Dict[str, Any]] = []
    seen = set()
    for rec in (inv.get("sidecar_records") or []):
        fields = rec.get("fields") or {}
        if not isinstance(fields, dict):
            continue
        evidence = {"source": rec.get("source"), "locator": rec.get("locator"),
                    "quote": rec.get("evidence")}
        alias_vals: List[str] = []
        for k in ("alias", "aliases", "alias_file", "source_alias", "from_alias"):
            alias_vals.extend(_as_values(fields.get(k)))
        target = _first_field(fields, ("target", "canonical", "alias_of", "target_file",
                                       "target_path", "original", "original_file"))
        if alias_vals and target:
            for a in alias_vals:
                if a.casefold() == str(target).casefold():
                    continue
                key = ("alias", a, str(target))
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "kind": "alias", "alias": a, "canonical": str(target),
                    "source": "structured:" + str(rec.get("source")),
                    "locator": rec.get("locator"), "quote": rec.get("evidence"),
                    "confidence": "high",
                    "resolve_names": {"alias": a, "canonical": str(target)},
                })
        subject = _first_field(fields, ("file", "path", "filename", "file_name", "relpath",
                                        "local_path", "attachment", "source_file"))
        if subject:
            for field in ("supersedes", "replaces", "previous", "previous_version", "prior"):
                for old in _as_values(fields.get(field)):
                    key = ("version", str(subject), old)
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append({
                        "kind": "version", "newer": str(subject), "older": old, "strong": True,
                        "source": "structured:" + str(rec.get("source")),
                        "locator": rec.get("locator"), "quote": rec.get("evidence"),
                        "confidence": "high",
                        "resolve_names": {"newer": str(subject), "older": old},
                    })
            for field in ("superseded_by", "replaced_by", "next", "next_version"):
                for new in _as_values(fields.get(field)):
                    key = ("version", new, str(subject))
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append({
                        "kind": "version", "newer": new, "older": str(subject), "strong": True,
                        "source": "structured:" + str(rec.get("source")),
                        "locator": rec.get("locator"), "quote": rec.get("evidence"),
                        "confidence": "high",
                        "resolve_names": {"newer": new, "older": str(subject)},
                    })
    # Alias-mapping rows are consumed as relations, not "unlinked metadata".
    alias_keys = {"alias", "aliases", "alias_file", "source_alias", "from_alias"}
    target_keys = {"target", "canonical", "alias_of", "target_file", "target_path", "original", "original_file"}
    inv["unlinked_records"] = [
        r for r in (inv.get("unlinked_records") or [])
        if not (
            set((r.get("fields") or {}).keys()) & alias_keys
            and set((r.get("fields") or {}).keys()) & target_keys
        )
    ]
    return out


# ---------------------------------------------------------------------------
# document identity helpers and relation graph
# ---------------------------------------------------------------------------

def _doc_title(file: Dict[str, Any]) -> str:
    v = (file.get("metadata_fields", {}).get("title") or {}).get("value")
    if isinstance(v, str) and v.strip():
        return v.strip()
    return ""


def _base_identity(file: Dict[str, Any]) -> str:
    stem = os.path.splitext(file["basename"])[0]
    norm = strip_version_tokens(stem)
    return norm if norm else stem.casefold()


def _doc_type(file: Dict[str, Any]) -> str:
    v = (file.get("metadata_fields", {}).get("document_type") or {}).get("value")
    if isinstance(v, str) and v.strip():
        return v.lower()
    return file["format"]


class UnionFind:
    def __init__(self, n: int):
        self.p = list(range(n))
        self.r = [0] * n

    def find(self, x: int) -> int:
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if self.r[ra] < self.r[rb]:
            ra, rb = rb, ra
        self.p[rb] = ra
        if self.r[ra] == self.r[rb]:
            self.r[ra] += 1
        return True


def _resolve_name_to_files(name: Any, files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if name is None:
        return []
    if isinstance(name, list):
        res = []
        for n in name:
            res.extend(_resolve_name_to_files(n, files))
        return res
    s = str(name).strip()
    if not s:
        return []
    s_low = s.replace("\\", "/").casefold()
    out = []
    for f in files:
        if f.get("is_symlink"):
            continue
        cands = [c.casefold().replace("\\", "/") for c in _identifier_candidates(f)]
        if s_low in cands or s_low == f["basename"].casefold() or s_low == os.path.splitext(f["basename"])[0].casefold():
            out.append(f)
        elif s_low.endswith("/" + f["basename"].casefold()):
            out.append(f)
    # unique by file_id
    seen = set()
    uniq = []
    for f in out:
        if f["file_id"] not in seen:
            seen.add(f["file_id"])
            uniq.append(f)
    return uniq


def compute_text_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    na, nb = normalize_for_match(a[:250000]), normalize_for_match(b[:250000])
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    # If one is nearly contained in the other, use a high score.
    if len(na) > 100 and len(nb) > 100:
        short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
        if short[:5000] and short[:5000] in long_[:200000]:
            return 0.93
    a1, b1 = content_ngrams(na, 4), content_ngrams(nb, 4)
    j = jaccard(a1, b1)
    # blend with a character-level ratio for short texts
    if min(len(na), len(nb)) < 2000:
        j = max(j, difflib.SequenceMatcher(None, na, nb).ratio())
    return round(j, 4)


def build_chunks(inv: Dict[str, Any], rel: Dict[str, Any]) -> List[Dict[str, Any]]:
    chunks: List[Dict[str, Any]] = []
    file_by_id = {f["file_id"]: f for f in inv["files"]}
    for f in inv["files"]:
        if f.get("is_symlink") or not f.get("readable"):
            continue
        if f.get("text_status") not in ("ok", "needs_ocr", "no_text", "needs_conversion"):
            continue
        if not f.get("_segments"):
            continue
        vinfo = rel.get("file_version", {}).get(f["file_id"], {})
        section = None
        n_chunks_file = 0
        for seg in f.get("_segments", []):
            text = seg.get("text", "")
            if not isinstance(text, str) or not text.strip():
                continue
            is_heading = bool(seg.get("is_heading"))
            if is_heading:
                section = truncate(normalize_ws(text), 160)
            locator: Dict[str, Any] = {}
            ltype = seg.get("locator_type", "text")
            if ltype == "pdf":
                locator = {"type": "pdf", "page": seg.get("page"), "paragraph": seg.get("paragraph")}
            elif ltype in ("docx",):
                locator = {"type": "docx", "paragraph": seg.get("paragraph")}
                if seg.get("table"):
                    locator["table"] = True
                    locator["row"] = seg.get("row")
            elif ltype == "docx_table":
                locator = {"type": "docx_table", "paragraph": seg.get("paragraph"), "row": seg.get("row")}
            elif ltype == "docx_header":
                locator = {"type": "docx_header", "paragraph": seg.get("paragraph")}
            elif ltype == "xlsx":
                locator = {"type": "xlsx", "sheet": seg.get("sheet"), "row": seg.get("row"),
                           "header_row": seg.get("header_row")}
            elif ltype == "pptx":
                locator = {"type": "pptx", "slide": seg.get("slide"), "paragraph": seg.get("paragraph")}
            elif ltype == "pptx_notes":
                locator = {"type": "pptx_notes", "slide": seg.get("slide"), "paragraph": seg.get("paragraph")}
            elif ltype == "csv":
                locator = {"type": "csv", "row": seg.get("row")}
            elif ltype == "archive":
                locator = {"type": "archive", "entry": seg.get("archive_entry"), "paragraph": seg.get("paragraph")}
            elif ltype == "epub":
                locator = {"type": "epub", "chapter": seg.get("chapter"), "chapter_index": seg.get("chapter_index"),
                           "paragraph": seg.get("paragraph")}
            elif ltype == "odf":
                locator = {"type": "odf", "paragraph": seg.get("paragraph")}
            elif ltype == "odf_table":
                locator = {"type": "odf_table", "paragraph": seg.get("paragraph"), "row": seg.get("row")}
            else:
                locator = {"type": ltype, "paragraph": seg.get("paragraph"), "line_start": seg.get("line_start"),
                           "line_end": seg.get("line_end")}
            # section & title labels
            eff_section = section or (seg.get("sheet") if ltype == "xlsx" else None) or sel_heading(f, seg) or None
            if ltype == "xlsx":
                eff_section = seg.get("sheet") or section
            # split very long paragraph blocks, preserving a part locator
            parts = split_long_segment(text)
            for pi, (part, pstart, pend) in enumerate(parts):
                loc = dict(locator)
                if len(parts) > 1:
                    loc["part"] = pi + 1
                    loc["parts_total"] = len(parts)
                loc["section"] = eff_section
                norm = normalize_ws(part)
                if not norm:
                    continue
                cid = "c_" + hashlib.sha256(
                    f"{f.get('sha256') or ''}|{f.get('relpath')}|{json.dumps(loc, ensure_ascii=False, sort_keys=True)}|{norm}".encode("utf-8")
                ).hexdigest()[:16]
                chunk = {
                    "chunk_id": cid,
                    "file_id": f["file_id"],
                    "relpath": f["relpath"],
                    "input_path": f["input_path"],
                    "kind": f.get("kind"),
                    "file_sha256": f.get("sha256"),
                    "format": f.get("format"),
                    "locator": loc,
                    "locator_text": format_locator(loc),
                    "section": eff_section,
                    "is_heading": is_heading,
                    "text": part,
                    "text_norm_sha": hash_text(norm),
                    "char_start": pstart,
                    "char_end": pend,
                    "version_group_id": vinfo.get("group_id"),
                    "version_label": vinfo.get("label"),
                    "version_status": vinfo.get("status"),
                    "is_current": vinfo.get("is_current"),
                    "document_title": vinfo.get("title") or _doc_title(f) or None,
                }
                chunks.append(chunk)
                n_chunks_file += 1
        f["chunk_count"] = n_chunks_file
    return chunks


def sel_heading(file: Dict[str, Any], seg: Dict[str, Any]) -> Optional[str]:
    # for formats where the slide/row title is the first paragraph, a caller may
    # supply the current heading through the segment itself.
    h = seg.get("section")
    if isinstance(h, str) and h.strip():
        return h.strip()
    return None


def split_long_segment(text: str, max_chars: int = 1800) -> List[Tuple[str, int, int]]:
    if len(text) <= max_chars:
        return [(text, 0, len(text))]
    parts: List[Tuple[str, int, int]] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(n, start + max_chars)
        if end < n:
            # try to cut at sentence boundary in the last 40% of the window
            window = text[start:end]
            cut = -1
            for m in re.finditer(r"[.!?。！？;；]\s+|(?:\n\s*\n)", window):
                if m.end() > len(window) * 0.35:
                    cut = m.end()
            if cut <= 0:
                # fall back to whitespace
                sp = window.rfind(" ")
                if sp > len(window) * 0.5:
                    cut = sp + 1
            if cut > 0:
                end = start + cut
        parts.append((text[start:end].strip(), start, end))
        start = end
        while start < n and text[start] in " \t\r\n":
            start += 1
    return [p for p in parts if p[0].strip()]


def format_locator(loc: Dict[str, Any]) -> str:
    t = loc.get("type")
    if t == "pdf":
        return f"p.{loc.get('page')} ¶{loc.get('paragraph')}" + (f" part {loc.get('part')}" if loc.get("part") else "")
    if t in ("docx", "docx_table", "docx_header"):
        base = f"paragraph {loc.get('paragraph')}" if t == "docx" else f"table row {loc.get('row')} (paragraph {loc.get('paragraph')})" if t == "docx_table" else f"header/footer paragraph {loc.get('paragraph')}"
        return base + (f" part {loc.get('part')}" if loc.get("part") else "")
    if t == "xlsx":
        return f"sheet {loc.get('sheet')} row {loc.get('row')}" + (f" part {loc.get('part')}" if loc.get("part") else "")
    if t in ("pptx", "pptx_notes"):
        return f"slide {loc.get('slide')} ¶{loc.get('paragraph')}" + (" notes" if t == "pptx_notes" else "") + (f" part {loc.get('part')}" if loc.get("part") else "")
    if t == "csv":
        return f"row {loc.get('row')}" + (f" part {loc.get('part')}" if loc.get("part") else "")
    if t == "archive":
        return f"entry {loc.get('entry')} ¶{loc.get('paragraph')}" + (f" part {loc.get('part')}" if loc.get("part") else "")
    if t == "epub":
        return f"chapter {loc.get('chapter_index')} ({os.path.basename(str(loc.get('chapter')))}) ¶{loc.get('paragraph')}" + (f" part {loc.get('part')}" if loc.get("part") else "")
    if t == "odf":
        return f"paragraph {loc.get('paragraph')}" + (f" part {loc.get('part')}" if loc.get("part") else "")
    if t == "odf_table":
        return f"table row {loc.get('row')} (paragraph {loc.get('paragraph')})"
    ls, le = loc.get("line_start"), loc.get("line_end")
    base = f"lines {ls}-{le}" if ls and le and ls != le else f"line {ls}" if ls else f"paragraph {loc.get('paragraph')}"
    if loc.get("part"):
        base += f" part {loc.get('part')}"
    return base


# ---------------------------------------------------------------------------
# relation graph (versions, duplicates, aliases)
# ---------------------------------------------------------------------------

def build_relations(inv: Dict[str, Any], case: Dict[str, Any]) -> Dict[str, Any]:
    files = inv["files"]
    file_by_id = {f["file_id"]: f for f in files}
    # declare links first
    decls = case.get("declarations", [])
    for d in decls:
        target = _resolve_declared_to_file(d.get("path"), files, inv["root"])
        if target:
            target["declared"] = d.get("declared")
            if d.get("declared_id") is not None:
                target["declared_id"] = d.get("declared_id")
    # link records and apply metadata
    sidecar_info = link_sidecar_records(inv)
    for f in files:
        apply_sidecar_metadata_links(f)
    # directives from prose and structured mapping rows
    directives = parse_relation_directives(inv) + parse_structured_relation_directives(inv)
    inv["relation_directives"] = directives
    # structured alias-mapping rows were consumed above; do not report them as unlinked
    sidecar_info["unlinked"] = inv.get("unlinked_records", [])
    # apply declared and sidecar metadata
    for f in files:
        apply_declared_and_sidecar(f, case, [], directives)
        apply_embedded_metadata(f)
    # versions
    all_docs = [f for f in files if f["kind"] in ("document", "image", "unknown")
                and not f.get("is_symlink")
                and not (f.get("text_status") in ("empty", "unsupported")
                         and not f.get("version_hints") and not f.get("declared"))]
    # Exact content duplicates are duplicates/aliases, not separate version members.
    # Identify them before grouping so a byte-identical copy does not create its
    # own singleton version group or distort the version order.
    by_sha_all: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for f in all_docs:
        if f.get("sha256"):
            by_sha_all[f["sha256"]].append(f)
    pre_canonical_by_sha: Dict[str, str] = {}
    for sha, same in by_sha_all.items():
        if len(same) > 1:
            canonical = sorted(same, key=_pre_canonical_key)[0]
            pre_canonical_by_sha[sha] = canonical["file_id"]
            for m in same:
                if m is not canonical:
                    m["_duplicate_of_pre"] = canonical["file_id"]
    docs = [f for f in all_docs if not f.get("_duplicate_of_pre")]
    n = len(docs)
    uf = UnionFind(n)
    pair_evidence: Dict[Tuple[int, int], List[Dict[str, Any]]] = defaultdict(list)
    identity_keys = []
    for f in docs:
        keys = set()
        h = _base_identity(f)
        if h:
            keys.add("base:" + h)
        t = normalize_for_match(_doc_title(f))
        if t and len(t) >= 3:
            keys.add("title:" + t)
        for hint in f.get("version_hints", []):
            gid = hint.get("document_id")
            if isinstance(gid, str) and gid.strip():
                keys.add("declared:" + gid.strip().casefold())
        # document_id metadata field
        md = f["metadata_fields"].get("document_id")
        if md and isinstance(md.get("value"), (str, int)):
            keys.add("declared:" + str(md["value"]).strip().casefold())
        identity_keys.append(keys)
    key_to_idx: Dict[str, List[int]] = defaultdict(list)
    for i, keys in enumerate(identity_keys):
        for k in keys:
            key_to_idx[k].append(i)

    # explicit version hints edges
    explicit_edges: List[Dict[str, Any]] = []
    for i, f in enumerate(docs):
        for hint in f.get("version_hints", []):
            for relkind, target_field in (("supersedes", "supersedes"), ("superseded_by", "superseded_by"),
                                          ("previous", "previous"), ("next", "next")):
                vals = hint.get(target_field)
                if vals:
                    for tgt in _resolve_name_to_docs(vals, docs):
                        if tgt is f:
                            continue
                        j = docs.index(tgt)
                        if relkind == "supersedes":
                            uf.union(i, j)
                            explicit_edges.append({"from": f["file_id"], "to": tgt["file_id"], "type": "supersedes",
                                                   "confidence": hint.get("confidence", "medium"),
                                                   "evidence": {"source": hint.get("source"), "locator": hint.get("locator"),
                                                                "quote": hint.get("evidence")}})
                        elif relkind == "previous":
                            uf.union(i, j)
                            explicit_edges.append({"from": f["file_id"], "to": tgt["file_id"], "type": "previous",
                                                   "confidence": hint.get("confidence", "medium"),
                                                   "evidence": {"source": hint.get("source"), "locator": hint.get("locator"),
                                                                "quote": hint.get("evidence")}})
                        elif relkind == "superseded_by":
                            uf.union(i, j)
                            explicit_edges.append({"from": tgt["file_id"], "to": f["file_id"], "type": "supersedes",
                                                   "confidence": hint.get("confidence", "medium"),
                                                   "evidence": {"source": hint.get("source"), "locator": hint.get("locator"),
                                                                "quote": hint.get("evidence")}})
                        elif relkind == "next":
                            uf.union(i, j)
                            explicit_edges.append({"from": tgt["file_id"], "to": f["file_id"], "type": "next",
                                                   "confidence": hint.get("confidence", "medium"),
                                                   "evidence": {"source": hint.get("source"), "locator": hint.get("locator"),
                                                                "quote": hint.get("evidence")}})
    # prose directives resolved to files
    prose_edges: List[Dict[str, Any]] = []
    for d in directives:
        names = d.get("resolve_names") or {}
        if d.get("kind") == "alias":
            continue
        if not d.get("strong"):
            # "version" / "current version" wording is too weak to assert a
            # supersedes edge by itself; keep it as a candidate note only.
            continue
        newer_files = _resolve_name_to_files(names.get("newer"), files) if names.get("newer") else []
        older_files = _resolve_name_to_files(names.get("older"), files) if names.get("older") else []
        if newer_files and older_files:
            for nf in newer_files[:1]:
                for of in older_files[:1]:
                    if nf.get("is_symlink") or of.get("is_symlink"):
                        continue
                    if nf not in docs or of not in docs:
                        continue
                    i, j = docs.index(nf), docs.index(of)
                    uf.union(i, j)
                    ev = {"source": d.get("source"), "locator": d.get("locator"), "quote": d.get("quote")}
                    prose_edges.append({"from": nf["file_id"], "to": of["file_id"], "type": "supersedes",
                                        "confidence": d.get("confidence", "low"), "evidence": ev})
    # content/title grouping
    candidate_pairs = set()
    for idxs in key_to_idx.values():
        if len(idxs) > 1:
            for a_i in range(len(idxs)):
                for b_i in range(a_i + 1, len(idxs)):
                    candidate_pairs.add((idxs[a_i], idxs[b_i]))
    # For small libraries compare all pairs to catch renamed versions; for large, only keyed pairs.
    if n <= 40:
        for i in range(n):
            for j in range(i + 1, n):
                candidate_pairs.add((i, j))
    sim_cache: Dict[Tuple[int, int], float] = {}
    for i, j in sorted(candidate_pairs):
        a, b = docs[i], docs[j]
        if a.get("_text") and b.get("_text"):
            sim = compute_text_similarity(a["_text"], b["_text"])
        else:
            sim = 0.0
        sim_cache[(i, j)] = sim
        a_title, b_title = normalize_for_match(_doc_title(a)), normalize_for_match(_doc_title(b))
        a_base, b_base = _base_identity(a), _base_identity(b)
        same_type = a["format"] == b["format"]
        title_same = bool(a_title and b_title and (a_title == b_title or difflib.SequenceMatcher(None, a_title, b_title).ratio() >= 0.92))
        base_same = bool(a_base and b_base and a_base == b_base)
        declared_same = bool(identity_keys[i] & identity_keys[j] & {k for k in identity_keys[i] if k.startswith("declared:")})
        evidence = []
        union = False
        confidence = "low"
        if declared_same:
            union, confidence = True, "high"
            evidence.append({"type": "declared_group", "detail": "shared identifier in case.json or metadata"})
        elif title_same and (same_type or sim >= 0.5):
            union, confidence = True, "medium"
            evidence.append({"type": "title_match", "detail": f"titles match; text similarity {sim}"})
        if base_same and (sim >= 0.35 or (a.get("sha256") and a.get("sha256") == b.get("sha256"))) and (same_type or sim >= 0.5):
            union, confidence = True, max(confidence, "medium")
            evidence.append({"type": "filename_base_match", "detail": f"base name '{a_base}' matches; similarity {sim}"})
        if sim >= 0.82:
            union, confidence = True, max(confidence, "high")
            evidence.append({"type": "content_similarity", "detail": f"text shingle similarity {sim}"})
        elif sim >= 0.6 and (title_same or base_same) and same_type:
            union, confidence = True, max(confidence, "medium")
            evidence.append({"type": "content_similarity", "detail": f"similar text {sim} within same-title/base candidates"})
        if union:
            uf.union(i, j)
            pair_evidence[(i, j)].extend(evidence)

    # build groups
    groups_map: Dict[int, List[int]] = defaultdict(list)
    for i in range(n):
        groups_map[uf.find(i)].append(i)
    # Add aliases/duplicates as members if exact duplicates of a group member?
    # Alias files are not nodes in docs (symlinks) but regular shortcut files are kind alias.
    # Build alias info later.
    # Order nodes inside groups
    version_groups: List[Dict[str, Any]] = []
    file_version: Dict[str, Dict[str, Any]] = {}
    relationships: List[Dict[str, Any]] = []
    for root_idx, idxs in groups_map.items():
        members = [docs[i] for i in idxs]
        # If group is a single node and no declared version hints, still create a group? Yes, a singleton group.
        # Order comparator
        explicit_pairs = []
        for e in explicit_edges:
            if e["from"] in {m["file_id"] for m in members} and e["to"] in {m["file_id"] for m in members}:
                explicit_pairs.append(e)
        # supersedes graph: edge B -> A means B newer than A
        newer_than = defaultdict(set)
        for e in explicit_pairs:
            newer_than[e["from"]].add(e["to"])
        for d in prose_edges:
            if d["from"] in {m["file_id"] for m in members} and d["to"] in {m["file_id"] for m in members}:
                newer_than[d["from"]].add(d["to"])
                explicit_pairs.append(d)
        # topo sort; if cycle, fallback
        ids = [m["file_id"] for m in members]
        indeg = {i: 0 for i in ids}
        for a, bs in newer_than.items():
            for b in bs:
                if a in indeg and b in indeg:
                    indeg[b] += 1
        # We want oldest -> newest: edges newer -> older, so process nodes with no incoming? 
        # Topological where newer before older; reverse for chronological.
        indeg2 = {i: 0 for i in ids}
        for a, bs in newer_than.items():
            for b in bs:
                indeg2[a] += 1  # a has a successor (older), so indeg counts number of newer predecessors? no
        # Build a list: nodes with no incoming edge from newer? Let's use a simple stable approach:
        # assign rank by longest path from older to newer using edge newer->older.
        # Topological on (older -> newer) graph:
        older_to_newer = defaultdict(set)
        for a, bs in newer_than.items():
            for b in bs:
                older_to_newer[b].add(a)
        indeg_new = {i: 0 for i in ids}
        for older, news in older_to_newer.items():
            for nn in news:
                indeg_new[nn] += 1
        queue = [i for i in ids if indeg_new[i] == 0]
        topo: List[str] = []
        while queue:
            queue.sort(key=lambda fid: _order_sort_key(file_by_id[fid]))
            cur = queue.pop(0)
            topo.append(cur)
            for nn in sorted(older_to_newer.get(cur, []), key=lambda fid: _order_sort_key(file_by_id[fid])):
                indeg_new[nn] -= 1
                if indeg_new[nn] == 0:
                    queue.append(nn)
        cycle = len(topo) != len(ids)
        if cycle:
            topo = sorted(ids, key=lambda fid: _order_sort_key(file_by_id[fid]))
        # For groups with no edges, sort by version key/date/status
        version_groups_members = [file_by_id[fid] for fid in topo]
        # canonical/current
        explicit_current = []
        for m in version_groups_members:
            for hint in m.get("version_hints", []):
                if hint.get("is_current") is True:
                    explicit_current.append(m["file_id"])
                if hint.get("status") and status_hint(str(hint.get("status"))) is not None:
                    if status_hint(str(hint.get("status"))) >= 5:
                        explicit_current.append(m["file_id"])
                if hint.get("archived") is True or hint.get("superseded_flag") is True:
                    m.setdefault("_archived_hint", True)
                if hint.get("status"):
                    sr = status_hint(str(hint.get("status")))
                    if sr is not None and sr <= -5:
                        m.setdefault("_archived_hint", True)
        # metadata status can also indicate an archived/superseded single file
        for m in version_groups_members:
            sv = m.get("metadata_fields", {}).get("status", {}).get("value")
            if isinstance(sv, str):
                sr = status_hint(sv)
                if sr is not None and sr <= -5:
                    m.setdefault("_archived_hint", True)
        archived_all = all(m.get("_archived_hint") for m in version_groups_members) and not explicit_current
        current_ids = [fid for fid in topo if not file_by_id[fid].get("_archived_hint")]
        current_file_id = None
        current_conflict = False
        if explicit_current:
            ec = [x for x in explicit_current if x in ids]
            if len(set(ec)) == 1:
                current_file_id = ec[0]
            elif len(set(ec)) > 1:
                current_conflict = True
                current_file_id = topo[-1]
            else:
                current_file_id = topo[-1]
        else:
            current_file_id = current_ids[-1] if current_ids else None
        if archived_all:
            current_file_id = None
        # mark statuses
        is_duplicate = len({m.get("sha256") for m in members if m.get("sha256")}) < len([m for m in members if m.get("sha256")]) and len(members) > 1
        group_id = "vg_" + hashlib.sha256("|".join(sorted(m["relpath"] for m in members)).encode("utf-8")).hexdigest()[:10]
        title = next((_doc_title(m) for m in members if _doc_title(m)), "") or os.path.splitext(members[0]["basename"])[0]
        # labels
        for order, m in enumerate(version_groups_members):
            label = None
            lsource = None
            mdv = m["metadata_fields"].get("version")
            if mdv and isinstance(mdv.get("value"), (str, int, float)):
                label = str(mdv["value"]).strip()
                if re.fullmatch(r"\d+(?:\.\d+)*", label):
                    label = "v" + label
                lsource = mdv.get("source")
            if not label:
                vt = version_token(m["basename"])
                if vt:
                    label, lsource = vt["label"], "filename"
            if not label and len(members) > 1:
                label, lsource = f"v{order + 1}", "inferred_order"
            if not label:
                label, lsource = "unversioned", "inferred"
            status = "current" if m["file_id"] == current_file_id else "superseded"
            if current_conflict and m["file_id"] in explicit_current:
                status = "current_conflict"
            if len(members) == 1 and current_file_id is not None:
                status = "current"
            if current_file_id is None:
                status = "superseded"
            m["_group_id"] = group_id
            m["_version_label"] = label
            m["_version_label_source"] = lsource
            m["_version_status"] = status
            m["_version_order"] = order
            m["_is_current"] = (status == "current")
            file_version[m["file_id"]] = {
                "group_id": group_id, "title": title, "label": label, "label_source": lsource,
                "status": status, "is_current": status == "current", "order": order,
                "order_basis": "supersedes_edges" if explicit_pairs else "version_key/date/status",
                "group_size": len(members),
            }
        # add edges / relationships
        for e in explicit_pairs:
            relationships.append(e)
        # content duplicates and alias-likes are handled in separate alias block; mark duplicate_of
        sha_groups_in_group = defaultdict(list)
        for m in members:
            if m.get("sha256"):
                sha_groups_in_group[m["sha256"]].append(m)
        for sha, same in sha_groups_in_group.items():
            if len(same) > 1:
                canonical = sorted(same, key=lambda m: (_duplicate_canonical_key(m)))[0]
                for m in same:
                    if m is not canonical:
                        m["_duplicate_of"] = canonical["file_id"]
        # diffs between consecutive versions
        diffs = []
        for prev, nxt in zip(version_groups_members, version_groups_members[1:]):
            if not prev.get("_text") or not nxt.get("_text"):
                diffs.append({"from": prev["file_id"], "to": nxt["file_id"], "status": "not_comparable",
                              "reason": "missing extracted text", "similarity": sim_cache.get((docs.index(prev), docs.index(nxt))) if prev in docs and nxt in docs else None})
                continue
            diffs.append(diff_documents(prev, nxt))
        group = {
            "group_id": group_id,
            "title": title,
            "document_type": _doc_type(members[0]),
            "members": [
                {
                    "file_id": m["file_id"], "relpath": m["relpath"],
                    "version_label": m["_version_label"], "label_source": m["_version_label_source"],
                    "status": m["_version_status"], "is_current": m["_is_current"],
                    "order": m["_version_order"], "sha256": m.get("sha256"),
                    "size": m.get("size"), "format": m.get("format"),
                    "mtime": m.get("mtime"), "text_status": m.get("text_status"),
                    "alias_of": m.get("_alias_of"), "duplicate_of": m.get("_duplicate_of"),
                    "metadata_sources": {k: v.get("source") for k, v in m.get("metadata_fields", {}).items()
                                         if k in ("version", "title", "status")},
                    "reasons": collect_member_reasons(m, pair_evidence, docs, explicit_edges, prose_edges, identity_keys, docs.index(m)),
                }
                for m in version_groups_members
            ],
            "current": current_file_id,
            "current_conflict": current_conflict,
            "order": [m["file_id"] for m in version_groups_members],
            "confidence": _group_confidence(members, pair_evidence, docs, explicit_edges, prose_edges, identity_keys),
            "evidence": collect_group_evidence(members, pair_evidence, docs, explicit_edges, prose_edges),
            "conflicts": [],
            "aliases": [],
            "diffs": diffs,
            "notes": None,
        }
        # metadata conflicts within group titles
        titles = {}
        for m in members:
            tv = m["metadata_fields"].get("title", {}).get("value")
            if tv:
                titles.setdefault(str(tv), []).append(m["file_id"])
        if len(titles) > 1:
            group["conflicts"].append({"type": "title_conflict", "values": [{"title": k, "files": v} for k, v in titles.items()]})
        if current_conflict:
            group["conflicts"].append({"type": "multiple_current_versions", "files": explicit_current})
        if cycle:
            group["conflicts"].append({"type": "version_cycle", "detail": "supersedes edges form a cycle; ordering fell back to version tokens/dates"})
        version_groups.append(group)

    # exact duplicates (across all readable regular files, including those not in doc groups)
    by_sha = defaultdict(list)
    for f in files:
        if f.get("sha256") and not f.get("is_symlink") and f.get("readable") and f.get("size", 0) > 0:
            by_sha[f["sha256"]].append(f)
    exact_dups = []
    for sha, same in by_sha.items():
        if len(same) < 2:
            continue
        canonical = file_by_id.get(pre_canonical_by_sha.get(sha) or "")
        if canonical is None:
            canonical = sorted(same, key=_duplicate_canonical_key)[0]
        for m in same:
            if m is not canonical:
                m.setdefault("_duplicate_of", canonical["file_id"])
        exact_dups.append({
            "sha256": sha, "size": same[0].get("size"), "count": len(same),
            "canonical": canonical["file_id"], "canonical_relpath": canonical["relpath"],
            "members": [{"file_id": m["file_id"], "relpath": m["relpath"], "version_status": m.get("_version_status")} for m in same],
            "evidence": {"type": "sha256", "value": sha},
        })

    # near duplicates: content similarity >= 0.9 but different hashes and not same group handled as versions
    near = []
    for (i, j), sim in sim_cache.items():
        if sim >= 0.9 and docs[i].get("sha256") != docs[j].get("sha256"):
            near.append({"a": docs[i]["file_id"], "b": docs[j]["file_id"],
                         "a_relpath": docs[i]["relpath"], "b_relpath": docs[j]["relpath"],
                         "similarity": sim, "note": "high text similarity; check whether alias/copy or version"})
    near.sort(key=lambda x: -x["similarity"])
    near = near[:50]

    # aliases: symlinks, shortcuts, declared alias fields, prose/structured alias directives, copy-named duplicates
    aliases: List[Dict[str, Any]] = []
    alias_seen = set()

    def add_alias(alias_file: Dict[str, Any], target_file: Optional[Dict[str, Any]], kind: str,
                  confidence: str, evidence: Any, canonical_name: Any = None, broken: bool = False):
        if target_file is not None and target_file is alias_file:
            return
        key = (alias_file["file_id"], target_file["file_id"] if target_file else None, kind)
        if key in alias_seen:
            return
        alias_seen.add(key)
        aliases.append({
            "alias": alias_file["relpath"], "alias_file_id": alias_file["file_id"],
            "target": target_file["relpath"] if target_file else None,
            "target_file_id": target_file["file_id"] if target_file else None,
            "type": kind, "confidence": confidence, "evidence": evidence,
            "broken": broken, "canonical_name": canonical_name,
            "resolved": bool(target_file),
        })
        alias_file.setdefault("_alias_refs", []).append(target_file["file_id"] if target_file else None)
        if target_file is not None:
            if not alias_file.get("_alias_of"):
                alias_file["_alias_of"] = target_file["file_id"]
            for g in version_groups:
                if target_file["file_id"] in [m["file_id"] for m in g["members"]]:
                    g["aliases"].append({"alias": alias_file["relpath"], "target": target_file["relpath"], "type": kind})
                    for m in g["members"]:
                        if m["file_id"] == target_file["file_id"]:
                            m.setdefault("aliases", []).append(alias_file["relpath"])

    for f in files:
        if f.get("is_symlink"):
            target = None
            if f.get("symlink_target_abs") and os.path.exists(f["symlink_target_abs"]):
                target = _resolve_existing_path(f["symlink_target_abs"], files)
            add_alias(f, target, "symlink", "high",
                      {"type": "symlink", "target": f.get("symlink_target"), "exists": f.get("symlink_target_exists")},
                      broken=not bool(f.get("symlink_target_exists")))
        elif f["kind"] == "alias":
            # shortcuts: use target candidates/metadata target
            target = None
            meta = f.get("extraction", {}).get("embedded_metadata") or {}
            target_val = meta.get("target")
            candidates = list(meta.get("target_candidates") or [])
            if target_val:
                candidates.insert(0, target_val)
            for c in candidates:
                target = _resolve_name_to_files(c, files) or _resolve_name_to_files(os.path.basename(str(c).replace("\\", "/")), files)
                if target:
                    target = target[0]
                    break
            add_alias(f, target, "shortcut", "medium" if target else "low",
                      {"type": "shortcut", "target": target_val or (candidates[0] if candidates else None)},
                      broken=target is None)
    # structured/prose alias hints on regular files
    for f in files:
        for hint in f.get("version_hints", []):
            alias_of = hint.get("alias_of")
            if alias_of:
                targets = _resolve_name_to_files(alias_of, files)
                if targets and targets[0] is not f:
                    # this file is an alias/copy of the target
                    add_alias(f, targets[0], "declared_alias", hint.get("confidence", "medium"),
                              {"source": hint.get("source"), "locator": hint.get("locator"), "quote": hint.get("evidence")})
            alias_list = hint.get("alias_list")
            if alias_list:
                for name in ([alias_list] if not isinstance(alias_list, list) else alias_list):
                    for af in _resolve_name_to_files(name, files):
                        if af is not f:
                            # this file is the canonical target and 'name' is its alias
                            add_alias(af, f, "declared_alias", hint.get("confidence", "medium"),
                                      {"source": hint.get("source"), "locator": hint.get("locator"), "quote": hint.get("evidence")})
    for d in directives:
        if d.get("kind") != "alias":
            continue
        alias_files = _resolve_name_to_files(d.get("alias"), files)
        target_files = _resolve_name_to_files(d.get("canonical"), files)
        for af in alias_files[:1]:
            add_alias(af, target_files[0] if target_files else None, "prose_alias", d.get("confidence", "low"),
                      {"source": d.get("source"), "locator": d.get("locator"), "quote": d.get("quote")},
                      broken=not bool(target_files))
    # copy-named duplicates
    copy_re = re.compile(r"(\(\s*\d+\s*\)|[-_ ]copy(?:\b|\d)|副本|(?<![a-z])alias\b|shortcut|快捷方式|duplicate|复制|拷贝)", re.I)
    for dup in exact_dups:
        canonical = file_by_id.get(dup["canonical"])
        for m in dup["members"]:
            mf = file_by_id.get(m["file_id"])
            if not mf or mf is canonical:
                continue
            if copy_re.search(mf["basename"]):
                add_alias(mf, canonical, "filename_copy", "medium",
                          {"type": "filename_and_hash", "sha256": dup["sha256"], "pattern": "copy/alias-like name"})
    # near duplicates with copy names could be aliases? do not assert alias without hash; record candidate.
    for nd in near:
        a, b = file_by_id[nd["a"]], file_by_id[nd["b"]]
        for x, y in ((a, b), (b, a)):
            if copy_re.search(x["basename"]) and not x.get("_alias_of"):
                # candidate only
                nd["note"] += f"; '{x['relpath']}' has copy-like name but content differs (similarity {nd['similarity']})"

    # Collapse repeated evidence for the same alias file.  One alias file has one
    # canonical target; conflicting targets are kept as alternatives and flagged.
    conf_rank = {"high": 3, "medium": 2, "low": 1}
    alias_by_file: Dict[str, Dict[str, Any]] = {}
    merged_aliases: List[Dict[str, Any]] = []
    for a in aliases:
        key = a["alias_file_id"]
        if key not in alias_by_file:
            a["evidence_alternatives"] = [{"type": a.get("type"), "confidence": a.get("confidence"),
                                           "evidence": a.get("evidence")}]
            alias_by_file[key] = a
            merged_aliases.append(a)
            continue
        existing = alias_by_file[key]
        existing.setdefault("evidence_alternatives", []).append({
            "type": a.get("type"), "confidence": a.get("confidence"), "evidence": a.get("evidence")})
        new_rank = conf_rank.get(str(a.get("confidence")), 0)
        old_rank = conf_rank.get(str(existing.get("confidence")), 0)
        prefer_new = new_rank > old_rank or (not existing.get("resolved") and a.get("resolved"))
        if prefer_new:
            existing.update({
                "target": a.get("target"), "target_file_id": a.get("target_file_id"),
                "type": a.get("type"), "confidence": a.get("confidence"),
                "resolved": a.get("resolved"), "broken": a.get("broken"),
                "canonical_name": a.get("canonical_name"),
            })
        if existing.get("target_file_id") and a.get("target_file_id") and \
                existing["target_file_id"] != a["target_file_id"]:
            existing["conflicting_targets"] = list(dict.fromkeys(
                [existing.get("target"), a.get("target")]))
            existing["confidence"] = "low"
    aliases = merged_aliases
    for g in version_groups:
        seen_a = set()
        g["aliases"] = [x for x in g.get("aliases", [])
                        if not (x.get("alias") in seen_a or seen_a.add(x.get("alias")))]

    # record transitions in files
    for f in files:
        if f.get("_alias_of"):
            tgt = file_by_id.get(f["_alias_of"])
            f["alias_of"] = tgt["relpath"] if tgt else None
            f["alias_of_file_id"] = tgt["file_id"] if tgt else None
        if f.get("_duplicate_of"):
            tgt = file_by_id.get(f["_duplicate_of"])
            f["duplicate_of"] = tgt["relpath"] if tgt else None
            f["duplicate_of_file_id"] = tgt["file_id"] if tgt else None
            # Duplicates are not version members, but they inherit the canonical's
            # group label/status so citations can show that they are duplicates.
            if f["file_id"] not in file_version and tgt and tgt["file_id"] in file_version:
                fv0 = dict(file_version[tgt["file_id"]])
                fv0["status"] = "duplicate"
                fv0["is_current"] = False
                fv0["label_source"] = "same_as_canonical"
                fv0["order"] = file_version[tgt["file_id"]].get("order")
                file_version[f["file_id"]] = fv0
        # attach version info to all files
        fv = file_version.get(f["file_id"])
        if fv:
            f["version_group_id"] = fv["group_id"]
            f["version_label"] = fv["label"]
            f["version_status"] = fv["status"]
            f["is_current_version"] = fv["is_current"]
            f["version_order"] = fv["order"]
            f["document_title"] = fv.get("title")
        elif f["kind"] in ("metadata", "control"):
            f["version_status"] = None

    # Refresh duplicate members with the version status assigned during transitions.
    for dup in exact_dups:
        for m in dup["members"]:
            f = file_by_id.get(m["file_id"])
            if f:
                m["version_status"] = f.get("version_status") or m.get("version_status")
                m["version_label"] = f.get("version_label")
                m["alias_of"] = f.get("alias_of")

    # relationships for duplicates/aliases too
    for a in aliases:
        relationships.append({
            "from": a["alias"], "to": a["target"], "type": "alias",
            "alias_type": a["type"], "confidence": a["confidence"], "evidence": a["evidence"],
            "resolved": a["resolved"], "broken": a["broken"],
        })
    for dup in exact_dups:
        for m in dup["members"]:
            if m["file_id"] != dup["canonical"]:
                relationships.append({
                    "from": m["file_id"], "to": dup["canonical"], "type": "duplicate",
                    "confidence": "high", "evidence": {"type": "sha256", "value": dup["sha256"]},
                })

    return {
        "version_groups": version_groups,
        "file_version": file_version,
        "relationships": relationships,
        "explicit_edges": explicit_edges,
        "prose_edges": prose_edges,
        "duplicates": {"exact": exact_dups, "near": near},
        "aliases": aliases,
        "directives": directives,
        "sidecar": sidecar_info,
    }


def apply_sidecar_metadata_links(file: Dict[str, Any]) -> None:
    """Currently a placeholder: metadata is applied later in apply_declared_and_sidecar."""
    return


def _resolve_declared_to_file(path: Any, files: List[Dict[str, Any]], input_root: str) -> Optional[Dict[str, Any]]:
    if not isinstance(path, str) or not path.strip():
        return None
    p = path.strip().replace("\\", "/")
    # direct relpath/basename match
    cands = []
    for f in files:
        if f.get("is_symlink"):
            continue
        rel = f["relpath"].casefold()
        base = f["basename"].casefold()
        if p.casefold() == rel or p.casefold() == base or p.casefold().endswith("/" + rel):
            cands.append(f)
    if cands:
        # exact relpath first
        for f in cands:
            if p.casefold() == f["relpath"].casefold():
                return f
        return cands[0]
    # resolve absolute relative to input root
    if not os.path.isabs(p):
        ap = os.path.abspath(os.path.join(input_root, p))
    else:
        ap = os.path.abspath(p)
    for f in files:
        if os.path.abspath(f["input_path"]) == ap:
            return f
    # fuzzy basename
    base = os.path.basename(p).casefold()
    for f in files:
        if f["basename"].casefold() == base:
            return f
    return None


def _resolve_existing_path(abs_path: str, files: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    ap = os.path.abspath(abs_path)
    for f in files:
        if os.path.abspath(f["input_path"]) == ap:
            return f
    return None


def _resolve_name_to_docs(name: Any, docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return _resolve_name_to_files(name, docs)


def _order_sort_key(f: Dict[str, Any]) -> Tuple:
    mdv = (f.get("metadata_fields", {}).get("version") or {}).get("value")
    key = ()
    if mdv is not None:
        nums = re.findall(r"\d+", str(mdv))
        if nums:
            key = tuple(int(x) for x in nums)
    if not key:
        vt = version_token(f["basename"])
        if vt:
            key = vt["key"]
    date = date_token(f["basename"]) or (f.get("metadata_fields", {}).get("year") or {}).get("value") or ""
    status_rank = 0
    for hint in f.get("version_hints", []):
        if hint.get("status"):
            status_rank = status_hint(str(hint["status"])) or status_rank
        if hint.get("is_current") is True:
            status_rank = max(status_rank, 10)
    if not status_rank:
        status_rank = status_hint(f["basename"]) or 0
    return (key, str(date), status_rank, f.get("mtime") or "", f["relpath"].casefold())


def _duplicate_canonical_key(f: Dict[str, Any]) -> Tuple:
    # current version first, then non-copy name, then shorter path
    status = 0 if f.get("_version_status") == "current" else 1
    copy = 1 if COPY_NAME_RE.search(f["basename"]) else 0
    return (f.get("is_symlink", False), copy, status, len(f["relpath"]), f["relpath"].casefold())


COPY_NAME_RE = re.compile(
    r"(\(\s*\d+\s*\)|[-_ ]copy(?:\b|\d)|副本|(?<![a-z])alias\b|shortcut|快捷方式|duplicate|复制|拷贝)",
    re.I,
)


def _explicit_current_hint(f: Dict[str, Any]) -> bool:
    for hint in f.get("version_hints", []):
        if hint.get("is_current") is True:
            return True
        if hint.get("status"):
            r = status_hint(str(hint.get("status")))
            if r is not None and r >= 5:
                return True
        if hint.get("is_current") is False:
            pass
    st = f.get("metadata_fields", {}).get("status")
    if st and isinstance(st.get("value"), str):
        r = status_hint(st["value"])
        if r is not None and r >= 5:
            return True
    return False


def _pre_canonical_key(f: Dict[str, Any]) -> Tuple:
    current = 0 if _explicit_current_hint(f) else 1
    copy_like = 1 if COPY_NAME_RE.search(f["basename"]) else 0
    alias_hint = 0
    for hint in f.get("version_hints", []):
        if hint.get("alias_of") or hint.get("alias_list"):
            alias_hint = 1
    return (current, copy_like, alias_hint, len(f["relpath"]), f["relpath"].casefold())


def collect_member_reasons(m: Dict[str, Any], pair_evidence, docs, explicit_edges, prose_edges, identity_keys, idx) -> List[Dict[str, Any]]:
    reasons = []
    for (i, j), evs in pair_evidence.items():
        if i == idx or j == idx:
            other = docs[j if i == idx else i]
            for e in evs:
                reasons.append({"with": other["relpath"], **e})
    for e in explicit_edges:
        if e["from"] == m["file_id"]:
            reasons.append({"with": _fid_to_rel(e["to"], docs), "type": "supersedes", "confidence": e.get("confidence"),
                            "evidence": e.get("evidence")})
        if e["to"] == m["file_id"]:
            reasons.append({"with": _fid_to_rel(e["from"], docs), "type": "superseded_by", "confidence": e.get("confidence"),
                            "evidence": e.get("evidence")})
    for e in prose_edges:
        if e["from"] == m["file_id"]:
            reasons.append({"with": _fid_to_rel(e["to"], docs), "type": "prose_supersedes", "confidence": e.get("confidence"),
                            "evidence": e.get("evidence")})
        if e["to"] == m["file_id"]:
            reasons.append({"with": _fid_to_rel(e["from"], docs), "type": "prose_superseded_by", "confidence": e.get("confidence"),
                            "evidence": e.get("evidence")})
    # dedupe
    seen = set()
    out = []
    for r in reasons:
        key = json.dumps(r, ensure_ascii=False, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _fid_to_rel(fid: str, docs: List[Dict[str, Any]]) -> str:
    for d in docs:
        if d["file_id"] == fid:
            return d["relpath"]
    return fid


def collect_group_evidence(members, pair_evidence, docs, explicit_edges, prose_edges) -> List[Dict[str, Any]]:
    ev = []
    ids = {m["file_id"] for m in members}
    for (i, j), evs in pair_evidence.items():
        if docs[i]["file_id"] in ids and docs[j]["file_id"] in ids:
            ev.extend(evs)
    for e in explicit_edges:
        if e["from"] in ids and e["to"] in ids:
            ev.append({"type": "explicit_" + e["type"], "detail": e, "confidence": e.get("confidence")})
    for e in prose_edges:
        if e["from"] in ids and e["to"] in ids:
            ev.append({"type": "prose_" + e["type"], "detail": e, "confidence": e.get("confidence")})
    seen = set()
    out = []
    for e in ev:
        k = json.dumps(e, ensure_ascii=False, sort_keys=True, default=str)
        if k not in seen:
            seen.add(k)
            out.append(e)
    return out


def _group_confidence(members, pair_evidence, docs, explicit_edges, prose_edges, identity_keys) -> str:
    if len(members) == 1:
        return "high"
    ids = {m["file_id"] for m in members}
    scores = set()
    for e in explicit_edges:
        if e["from"] in ids and e["to"] in ids:
            scores.add(2 if e.get("confidence") == "high" else 1)
    for (i, j), evs in pair_evidence.items():
        if docs[i]["file_id"] in ids and docs[j]["file_id"] in ids:
            for e in evs:
                if e["type"] in ("declared_group", "content_similarity"):
                    scores.add(2 if e["detail"].startswith("text shingle") and "0.8" in e["detail"] else 1)
                else:
                    scores.add(1)
    return "high" if scores and max(scores) >= 2 else "medium" if scores else "low"


def diff_documents(old: Dict[str, Any], new: Dict[str, Any], max_samples: int = 4) -> Dict[str, Any]:
    old_paras = [s["text"] for s in old.get("_segments", []) if s.get("text", "").strip() and not s.get("is_heading")]
    new_paras = [s["text"] for s in new.get("_segments", []) if s.get("text", "").strip() and not s.get("is_heading")]
    old_keys = [normalize_for_match(p) for p in old_paras]
    new_keys = [normalize_for_match(p) for p in new_paras]
    sm = difflib.SequenceMatcher(None, old_keys, new_keys, autojunk=False)
    added = removed = changed = 0
    added_samples: List[str] = []
    removed_samples: List[str] = []
    changed_samples: List[Dict[str, str]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "insert":
            added += j2 - j1
            added_samples.extend(new_paras[j1:j2][:max_samples])
        elif tag == "delete":
            removed += i2 - i1
            removed_samples.extend(old_paras[i1:i2][:max_samples])
        elif tag == "replace":
            changed += max(i2 - i1, j2 - j1)
            if len(changed_samples) < max_samples:
                changed_samples.append({
                    "old": truncate(old_paras[i1] if i1 < len(old_paras) else "", 300),
                    "new": truncate(new_paras[j1] if j1 < len(new_paras) else "", 300),
                })
    sim = 1 - (added + removed + changed) / max(1, len(old_paras) + len(new_paras))
    return {
        "from": old["file_id"], "to": new["file_id"],
        "from_relpath": old["relpath"], "to_relpath": new["relpath"],
        "status": "computed",
        "counts": {"old_paragraphs": len(old_paras), "new_paragraphs": len(new_paras),
                   "added": added, "removed": removed, "changed": changed},
        "paragraph_similarity": round(max(0.0, sim), 3),
        "similarity": round(compute_text_similarity(old.get("_text", ""), new.get("_text", "")), 3),
        "sample_added": [truncate(t, 300) for t in added_samples[:max_samples]],
        "sample_removed": [truncate(t, 300) for t in removed_samples[:max_samples]],
        "sample_changed": changed_samples[:max_samples],
        "note": "paragraph-level diff; reflow may inflate raw counts, similarity is the robust signal",
    }


def recompute_metadata_after_links(inv: Dict[str, Any], case: Dict[str, Any]) -> None:
    """Apply embedded metadata before grouping.  Called after linking."""
    for f in inv["files"]:
        apply_embedded_metadata(f)


# ---------------------------------------------------------------------------
# searching
# ---------------------------------------------------------------------------

STOPWORDS = {
    "the", "a", "an", "of", "and", "or", "to", "in", "on", "for", "with", "is", "are",
    "was", "were", "be", "been", "by", "as", "at", "from", "that", "this", "these", "those",
    "it", "its", "which", "what", "who", "whom", "whose", "when", "where", "why", "how",
    "does", "do", "did", "can", "could", "would", "should", "may", "might", "about", "into",
    "than", "then", "there", "their", "them", "they", "has", "have", "had", "not", "no",
    "please", "tell", "me", "find", "give", "show", "according", "based", "paper", "article",
    "根据", "什么", "哪些", "如何", "怎么", "是否", "请问", "一下", "有关", "关于", "这个", "哪个",
    "文中", "文章", "论文", "作者", "多少", "为什么", "能否", "可以", "找出", "列出", "说明",
}


def parse_query(query: str) -> Tuple[List[str], List[str]]:
    phrases = []
    def repl(m):
        phrases.append(normalize_for_match(m.group(1)))
        return " "
    q = re.sub(r'["“”]([^"“”]{2,200})["“”]', repl, query or "")
    q = q.replace("?", " ").replace("？", " ")
    toks = []
    for t in tokenize(q):
        tl = t.lower()
        if tl in STOPWORDS:
            continue
        if len(tl) == 1 and not tl.isdigit():
            continue
        if tl not in toks:
            toks.append(tl)
    phrases = [p for p in phrases if p]
    return toks, phrases


def search_chunks(chunks: List[Dict[str, Any]], query: str, top: int = 8, *,
                  current_only: bool = False, include_control: bool = False,
                  include_metadata: bool = True, include_duplicates: bool = False,
                  type_filter: Optional[Sequence[str]] = None,
                  file_filter: Optional[Sequence[str]] = None,
                  version_group: Optional[str] = None,
                  metadata_by_file: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    terms, phrases = parse_query(query)
    if not terms and not phrases:
        return []
    # filter corpus
    corpus = []
    for c in chunks:
        if c.get("kind") == "control" and not include_control:
            continue
        if c.get("kind") == "metadata" and not include_metadata:
            continue
        if current_only and c.get("is_current") is False:
            continue
        if not include_duplicates and c.get("version_status") == "duplicate":
            # byte-identical copies are represented by the canonical file; they
            # are available with --include-duplicates but should not crowd the
            # evidence list or be cited as independent support.
            continue
        if type_filter and str(c.get("format") or "").lower() not in {str(x).lower() for x in type_filter}:
            continue
        if file_filter:
            ff = {str(x).casefold() for x in file_filter}
            if not (c["relpath"].casefold() in ff or c["file_id"].casefold() in ff or c["chunk_id"].casefold() in ff):
                continue
        if version_group and c.get("version_group_id") != version_group:
            continue
        corpus.append(c)
    if not corpus:
        return []
    N = len(corpus)
    df = defaultdict(int)
    for c in corpus:
        toks = set(tokenize(c.get("text", "") + " " + str(c.get("section") or "")))
        for t in terms:
            if t in toks:
                df[t] += 1
    for p in phrases:
        cnt = sum(1 for c in corpus if p in normalize_for_match(c.get("text", "")))
        df["phrase:" + p] = cnt
    # precompute tokens per chunk (small corpora)
    token_cache = {}
    len_sum = 0
    for idx, c in enumerate(corpus):
        toks = tokenize(c.get("text", "") + " " + str(c.get("section") or ""))
        token_cache[idx] = toks
        len_sum += len(toks)
    avg_len = len_sum / max(1, N)
    k1, b = 1.2, 0.75
    results = []
    for idx, c in enumerate(corpus):
        toks = token_cache[idx]
        tf = defaultdict(int)
        for t in toks:
            if t in terms:
                tf[t] += 1
        if not tf and not any(p in normalize_for_match(c.get("text", "")) for p in phrases):
            continue
        text_lower = c.get("text", "").casefold()
        score = 0.0
        for t in terms:
            if tf.get(t):
                idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
                denom = tf[t] + k1 * (1 - b + b * len(toks) / max(1, avg_len))
                score += idf * tf[t] * (k1 + 1) / max(0.0001, denom)
        for p in phrases:
            if p and p in normalize_for_match(c.get("text", "")):
                score += 3.0
        # metadata boosts
        if metadata_by_file:
            md = metadata_by_file.get(c.get("file_id"), {})
            md_text = " ".join(as_str((md.get(k) or {}).get("value")) for k in ("title", "keywords", "authors", "venue", "year", "document_type")).casefold()
            for t in terms:
                if t in md_text:
                    score += 0.8
        if c.get("is_heading"):
            score *= 1.05
        if c.get("is_current") is True:
            score += 0.15
        elif c.get("version_status") in ("superseded", "archived"):
            score -= 0.1
        if score <= 0:
            continue
        results.append((score, c))
    results.sort(key=lambda x: (-x[0], x[1]["relpath"], x[1]["chunk_id"]))
    out = []
    for score, c in results[:max(1, top)]:
        out.append({
            "score": round(score, 4),
            "chunk_id": c["chunk_id"],
            "file_id": c["file_id"],
            "relpath": c["relpath"],
            "locator": c.get("locator"),
            "locator_text": c.get("locator_text"),
            "section": c.get("section"),
            "version_group_id": c.get("version_group_id"),
            "version_label": c.get("version_label"),
            "version_status": c.get("version_status"),
            "is_current": c.get("is_current"),
            "text": c.get("text"),
            "snippet": make_snippet(c.get("text", ""), terms, phrases),
            "kind": c.get("kind"),
            "format": c.get("format"),
        })
    return out


def make_snippet(text: str, terms: Sequence[str], phrases: Sequence[str], width: int = 420) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    if len(t) <= width:
        return t
    low = t.casefold()
    positions = []
    for term in terms:
        p = low.find(term.casefold())
        if p >= 0:
            positions.append(p)
    for p in phrases:
        q = low.find(p)
        if q >= 0:
            positions.append(q)
    if positions:
        center = min(positions)
        start = max(0, center - width // 3)
        end = min(len(t), start + width)
        start = max(0, end - width)
        return ("..." if start > 0 else "") + t[start:end] + ("..." if end < len(t) else "")
    return t[:width] + "..."


def build_file_metadata_map(inv: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {f["file_id"]: f.get("metadata_fields", {}) for f in inv["files"]}
