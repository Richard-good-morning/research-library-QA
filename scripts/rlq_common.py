#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared utilities for the research-library Skill.

This module is deliberately stdlib-only so the Skill keeps working in a bare
Python container.  Optional third-party parsers are imported lazily by
rlq_extract.py.
"""
from __future__ import annotations

import hashlib
import html
import io
import json
import mimetypes
import os
import posixpath
import re
import stat as statmod
import sys
import time
import unicodedata
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

SKILL_VERSION = "1.0.0"
SCHEMA_VERSION = "rlq.result/v1"

TEXT_EXTS = {
    ".txt", ".text", ".md", ".markdown", ".mdown", ".rst", ".adoc", ".org",
    ".tex", ".latex", ".bib", ".ris", ".csl", ".json", ".jsonl", ".ndjson",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".csv", ".tsv",
    ".xml", ".html", ".htm", ".xhtml", ".log", ".py", ".r", ".jl", ".sh",
    ".sql", ".js", ".ts", ".css", ".eml", ".mbox", ".nfo", ".list", ".srt",
    ".vtt", ".textile", ".wiki", ".properties", ".env", ".gitignore",
}

DOCUMENT_EXTS = {
    ".pdf", ".docx", ".doc", ".xlsx", ".xls", ".xlsm", ".pptx", ".ppt",
    ".odt", ".ods", ".odp", ".rtf", ".epub", ".djvu", ".pages", ".key",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".gif", ".jp2"}

ARCHIVE_EXTS = {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar"}

METADATA_NAME_RE = re.compile(
    r"(metadata|meta[-_]?data|catalog|manifest|inventory|index|alias(es)?|"
    r"version(s)?|version[-_]?notes?|changelog|change[-_]?log|readme|"
    r"zotero|bibliograph|references?|citations?|sources?|provenance|license|"
    r"项目|元数据|目录|别名|版本|说明|记录|清单|索引)",
    re.IGNORECASE,
)

IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".idea", ".vscode"}
IGNORED_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}

# Keys that commonly carry questions in a case file.
QUESTION_KEYS = {
    "questions", "question", "queries", "query", "searches", "search_requests",
    "qa", "qas", "asks", "ask", "requests", "user_questions", "question_list",
    "research_questions", "prompts", "检索问题", "问题", "问答", "提问",
}
OPERATION_KEYS = {
    "operations", "actions", "workorder", "work_order", "tasks", "todo",
    "instructions", "repair_plan", "operations_requested", "操作", "任务",
    "工作单",
}
OUTPUT_CONTRACT_KEYS = [
    "output_contract", "output_spec", "output_schema", "required_output",
    "required_outputs", "expected_output", "expected_outputs", "deliverables",
    "result_contract", "contract",
]
RESERVED_RESULT_KEYS = {
    "schema_version", "skill", "generated_at", "case_id", "status", "summary",
    "case", "input", "inventory", "manifest", "tree", "organization",
    "metadata", "versions", "duplicates", "aliases", "permissions",
    "provenance", "index", "qa", "answers", "sources", "citations",
    "uncertainty", "failures", "skipped", "conflicts", "recovery",
    "operations", "change_log", "verification", "limits", "contract_conformance",
    "deliverables", "output_files", "checks", "integrity", "repair",
}


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_to_iso(value: Any) -> Optional[str]:
    try:
        if value is None:
            return None
        if isinstance(value, str):
            # Already ISO-like? Keep if parseable as year/date but normalise Z.
            v = value.strip()
            if re.match(r"^\d{4}-\d{2}-\d{2}", v):
                return v[:32]
            try:
                value = float(v)
            except ValueError:
                return v[:64] if v else None
        if isinstance(value, (int, float)):
            # Some PDF dates look like 20230101120000 or D:20230101120000+00'00'
            if value > 1e14:
                value = value / 1000.0
            return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return str(value)[:64] if value is not None else None
    return None


def stat_time(st: os.stat_result, field: str) -> str:
    try:
        return datetime.fromtimestamp(getattr(st, field), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str, limit: Optional[int] = None) -> Tuple[str, int, Optional[str]]:
    """Return (sha256, bytes_read, error)."""
    h = hashlib.sha256()
    total = 0
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
                total += len(chunk)
                if limit is not None and total >= limit:
                    break
    except Exception as exc:  # permission, disappearing file, ...
        return "", total, f"{type(exc).__name__}: {exc}"
    return h.hexdigest(), total, None


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u00ad", "")).strip()


def _map_punct(text: str) -> str:
    trans = str.maketrans({
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
        "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u00a0": " ",
        "\u2022": " ", "\u00b7": " ", "\u3000": " ",
    })
    return text.translate(trans)


def normalize_for_match(text: str) -> str:
    """Aggressive normalisation used only to verify a quotation.

    The raw form is always kept in the result; this form lets us accept
    typographic differences (curly quotes, NBSP, line wrapping) while still
    refusing a paraphrase that is absent from the source.
    """
    t = unicodedata.normalize("NFKC", text or "")
    t = _map_punct(t)
    t = t.replace("\u00ad", "").replace("\u200b", "")
    t = re.sub(r"\s+", " ", t).strip()
    return t.casefold()


def word_tokens(text: str) -> List[str]:
    return [t.lower() for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9_\-']*", text or "")]


def cjk_chars(text: str) -> List[str]:
    return re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", text or "")


def tokenize(text: str) -> List[str]:
    """Mixed Latin/CJK tokenizer: words, CJK unigrams and bigrams."""
    toks = word_tokens(text)
    cjk = cjk_chars(text)
    toks.extend(cjk)
    if len(cjk) > 1:
        toks.extend([cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)])
    return toks


def content_ngrams(text: str, size: int = 3) -> set:
    toks = tokenize(text)
    if not toks:
        return set()
    if len(toks) <= size:
        return {" ".join(toks)}
    return {" ".join(toks[i:i + size]) for i in range(0, len(toks) - size + 1, max(1, size // 2))}


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    inter = len(a & b)
    return inter / float(len(a) + len(b) - inter)


def safe_json(obj: Any, indent: int = 2) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=indent, default=json_default)


def json_default(obj: Any) -> Any:
    if isinstance(obj, set):
        return sorted(obj)
    if isinstance(obj, bytes):
        return obj.decode("utf-8", "replace")
    if isinstance(obj, (datetime,)):
        return obj.isoformat()
    return str(obj)


def write_json(path: str, obj: Any, indent: int = 2) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(safe_json(obj, indent=indent))
        fh.write("\n")


def write_jsonl(path: str, rows: Iterable[Any]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, default=json_default))
            fh.write("\n")


def read_jsonl(path: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def read_text_file(path: str, limit: Optional[int] = None) -> Tuple[str, Optional[str]]:
    """Best-effort decode. Returns (text, error)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read() if limit is None else fh.read(limit)
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"
    return decode_bytes(data)


def decode_bytes(data: bytes) -> Tuple[str, Optional[str]]:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        try:
            return data.decode("utf-16"), None
        except Exception:
            pass
    for enc in ("utf-8", "gb18030", "big5", "latin-1"):
        try:
            text = data.decode(enc)
            # Reject decodings that replace almost every non-ASCII byte with controls.
            if enc == "utf-8" or sum(1 for c in text[:2000] if ord(c) < 32 and c not in "\n\r\t") < 10:
                return text, None
        except Exception:
            continue
    return data.decode("utf-8", "replace"), "decode_fallback"


def looks_binary(data: bytes) -> bool:
    if not data:
        return False
    if data.startswith((b"PK\x03\x04", b"%PDF-", b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"\xd0\xcf\x11\xe0")):
        return True
    sample = data[:4096]
    if b"\x00" in sample:
        return True
    printable = sum(1 for b in sample if b in (9, 10, 13) or 32 <= b < 127 or b >= 128)
    return printable / max(1, len(sample)) < 0.75


def ext_of(name: str) -> str:
    return os.path.splitext(name)[1].lower()


def relpath_posix(path: str, root: str) -> str:
    try:
        rel = os.path.relpath(path, root)
    except Exception:
        rel = path
    if rel.startswith(".."):
        return os.path.abspath(path).replace("\\", "/")
    return rel.replace("\\", "/")


def guess_mime(path: str) -> str:
    mime, _ = mimetypes.guess_type(path)
    if mime:
        return mime
    ext = ext_of(path)
    return {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pdf": "application/pdf",
        ".md": "text/markdown", ".bib": "text/x-bibtex", ".ris": "application/x-research-info-systems",
    }.get(ext, "application/octet-stream")


def file_kind(relpath: str, ext: str, case_names: Sequence[str] = ()) -> str:
    base = os.path.basename(relpath)
    low = relpath.lower()
    if base in case_names or low.endswith(("case.json", "task.md", "instruction.md")) or low.endswith("environment/resources.yaml") or low.endswith("environment/resources.yml"):
        return "control"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in DOCUMENT_EXTS:
        return "document"
    if ext in ARCHIVE_EXTS:
        return "archive"
    if ext in {".lnk", ".url", ".webloc", ".alias", ".desktop"}:
        return "alias"
    if ext in TEXT_EXTS:
        if METADATA_NAME_RE.search(base) or ext in {".bib", ".ris", ".csl", ".csv", ".tsv", ".json", ".yaml", ".yml", ".xml", ".toml", ".ini"}:
            return "metadata"
        return "document"
    return "unknown"


def is_potential_text(ext: str) -> bool:
    return ext in TEXT_EXTS


def clean_text_for_index(text: str) -> str:
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    t = t.replace("\x00", "")
    # Strip C0 controls except tab/newline.
    t = "".join(ch for ch in t if ch in "\n\t" or ord(ch) >= 32)
    return t


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.skip = 0
        self.block_tags = {
            "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
            "section", "article", "header", "footer", "table", "ul", "ol", "pre",
            "blockquote", "title",
        }

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "template"):
            self.skip += 1
            return
        if tag in self.block_tags:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "template"):
            self.skip = max(0, self.skip - 1)
            return
        if tag in self.block_tags:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        self.parts.append(data)


def html_to_text(raw: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(raw)
    except Exception:
        return raw
    text = "".join(parser.parts)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def strip_rtf(raw: str) -> str:
    t = re.sub(r"\\'([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), raw)
    t = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) % 65536), t)
    t = re.sub(r"\\(par|line|tab)\b", "\n", t)
    t = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", t)
    t = t.replace("{", "").replace("}", "")
    return t.strip()


def strip_latex(raw: str) -> str:
    t = raw
    t = re.sub(r"(?m)^\s*%.*$", "", t)
    t = re.sub(r"\\(cite|ref|label|eqref|autoref)\{[^}]*\}", " ", t)
    t = re.sub(r"\\(begin|end)\{[^}]*\}", "\n", t)
    t = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?(?:\{[^{}]*\})?", " ", t)
    t = t.replace("~", " ").replace("\\", " ")
    return re.sub(r"\n{3,}", "\n\n", t)


def strip_xml_to_text(raw: str) -> str:
    t = re.sub(r"<\?xml[^>]*\?>", "", raw, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<!DOCTYPE[^>]*>", "", t, flags=re.IGNORECASE)
    t = re.sub(r"<(script|style)\b.*?</\1>", " ", t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<[^>]+>", " ", t)
    t = html.unescape(t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n\n", t)
    return t.strip()


def parse_json_maybe(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return None


def as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    return safe_json(value, indent=None)


def deep_find(obj: Any, keys: Iterable[str], max_depth: int = 8) -> List[Tuple[str, Any]]:
    """Return (key, value) for every matching dict key, recursively."""
    wanted = {k.lower() for k in keys}
    found: List[Tuple[str, Any]] = []

    def walk(node: Any, depth: int) -> None:
        if depth > max_depth:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k).lower() in wanted:
                    found.append((str(k), v))
                walk(v, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

    walk(obj, 0)
    return found


def deep_find_first(obj: Any, keys: Sequence[str]) -> Any:
    items = deep_find(obj, keys)
    return items[0][1] if items else None


def flatten_to_strings(obj: Any, max_items: int = 5000) -> List[str]:
    out: List[str] = []

    def walk(node: Any) -> None:
        if len(out) >= max_items:
            return
        if isinstance(node, str):
            if node.strip():
                out.append(node.strip())
        elif isinstance(node, (int, float)):
            out.append(str(node))
        elif isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(obj)
    return out


def path_is_inside(path: str, root: str) -> bool:
    try:
        rp = os.path.realpath(path)
        rr = os.path.realpath(root)
        return rp == rr or rp.startswith(rr + os.sep)
    except Exception:
        return False


def safe_join(root: str, rel: str) -> Optional[str]:
    rel = (rel or "").replace("\\", "/")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    norm = posixpath.normpath(rel)
    if norm == "." or norm.startswith("../") or norm == ".." or "/../" in ("/" + norm + "/"):
        return None
    dest = os.path.join(root, *norm.split("/"))
    if not path_is_inside(dest, root):
        return None
    return dest


def human_size(num: int) -> str:
    n = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def safe_name(name: str, max_len: int = 120) -> str:
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", name).strip(" .")
    name = re.sub(r"\s+", " ", name)
    return (name or "file")[:max_len]


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def rel_link(path: str) -> str:
    return path.replace("\\", "/")


class Timer:
    def __init__(self) -> None:
        self.t0 = time.time()

    def elapsed(self) -> float:
        return round(time.time() - self.t0, 2)


def which_all(names: Sequence[str]) -> Dict[str, Optional[str]]:
    import shutil
    return {n: shutil.which(n) for n in names}


def get_client_timezone() -> str:
    try:
        return time.tzname[0] or "local"
    except Exception:
        return "local"
