#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Text and metadata extraction for the research-library Skill.

All extractors are read-only.  Optional external tools (pdftotext, pdfinfo,
pdftoppm+tesseract, libreoffice) are used when present; otherwise pure-Python
fallbacks and honest "unsupported / needs OCR" statuses are produced.
"""
from __future__ import annotations

import csv
import email
import email.policy
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import zipfile
from xml.etree import ElementTree as ET

from rlq_common import (
    ARCHIVE_EXTS, DOCUMENT_EXTS, IMAGE_EXTS, TEXT_EXTS, clean_text_for_index,
    decode_bytes, ext_of, html_to_text, looks_binary, normalize_ws, parse_json_maybe,
    read_text_file, strip_latex, strip_rtf, strip_xml_to_text, truncate,
    which_all, word_tokens,
)

# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _run(cmd, timeout=120, cwd=None):
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, cwd=cwd,
        )
        return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")
    except FileNotFoundError:
        return 127, "", "not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except Exception as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"


def _local(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _inner_text(elem):
    if elem is None:
        return ""
    return "".join(elem.itertext())


def _paragraphs(text):
    """Split text into paragraphs with 1-based line ranges.

    Returns [{"text", "line_start", "line_end"}].
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = []
    cur = []
    start = 0
    for i, line in enumerate(lines, 1):
        if line.strip():
            if not cur:
                start = i
            cur.append(line)
        else:
            if cur:
                out.append({"text": "\n".join(cur).strip(), "line_start": start, "line_end": i - 1})
                cur = []
    if cur:
        out.append({"text": "\n".join(cur).strip(), "line_start": start, "line_end": len(lines)})
    return [p for p in out if p["text"]]


def _segments_from_plain(text, page=None, base_paragraph=1):
    segs = []
    for i, p in enumerate(_paragraphs(text)):
        seg = {
            "text": p["text"],
            "line_start": p["line_start"],
            "line_end": p["line_end"],
            "paragraph": base_paragraph + i,
        }
        if page is not None:
            seg["page"] = page
        seg["locator_type"] = "text" if page is None else "pdf"
        segs.append(seg)
    return segs


def _pages_from_fulltext(text):
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    return pages


def _guess_heading(text):
    t = normalize_ws(text)
    if not t or len(t) > 120:
        return False
    if re.match(r"^(#{1,6})\s+", text.strip()):
        return True
    if re.match(r"^(\d+(\.\d+)*)[.)]?\s+\S", t) and len(t) < 100 and not t.endswith((".", ";", ":")):
        return True
    if re.match(r"^(abstract|introduction|background|methods?|materials and methods|results?|discussion|conclusions?|references|acknowledg(e)?ments?|appendix|supplementary|摘要|引言|方法|结果|讨论|结论|参考文献)\b", t, re.I):
        return True
    if t.endswith(":") and len(t) < 60:
        return True
    return False


def _mark_headings(segs):
    for s in segs:
        if s.get("is_heading") is None:
            s["is_heading"] = _guess_heading(s.get("text", ""))
    return segs


# ---------------------------------------------------------------------------
# metadata helpers
# ---------------------------------------------------------------------------

def _pdfinfo_metadata(path):
    meta = {}
    rc, out, err = _run(["pdfinfo", path], timeout=60)
    if out and any(":" in ln for ln in out.splitlines()):
        for line in out.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                key = k.strip().lower().replace(" ", "_")
                v = v.strip()
                if v:
                    meta[key] = v
        return meta, (None if rc == 0 else f"pdfinfo exited {rc} but metadata was parsed")
    return {}, err.strip() or None


def _merge_meta(dst, src):
    for k, v in (src or {}).items():
        if v not in (None, "", [], {}):
            dst[k] = v
    return dst


def _core_props(zf, prefix="docProps/"):
    meta = {}
    try:
        core = zf.read(prefix + "core.xml")
        root = ET.fromstring(core)
        for elem in root.iter():
            tag = _local(elem.tag)
            txt = (elem.text or "").strip()
            if not txt:
                continue
            key = {
                "title": "title", "creator": "creator", "subject": "subject",
                "description": "description", "keywords": "keywords",
                "category": "category", "lastModifiedBy": "last_modified_by",
                "revision": "revision", "created": "created", "modified": "modified",
                "lastPrinted": "last_printed", "contentStatus": "content_status",
                "language": "language", "identifier": "identifier",
            }.get(tag)
            if key:
                meta[key] = txt
    except Exception:
        pass
    try:
        app = zf.read(prefix + "app.xml")
        root = ET.fromstring(app)
        for elem in root.iter():
            tag = _local(elem.tag)
            if tag in ("Pages", "Words", "Characters", "Application", "Company", "AppVersion", "TotalTime", "Lines", "Paragraphs"):
                txt = (elem.text or "").strip()
                if txt:
                    meta[tag.lower()] = txt
    except Exception:
        pass
    try:
        custom = zf.read(prefix + "custom.xml")
        root = ET.fromstring(custom)
        props = {}
        for p in root.iter():
            if _local(p.tag) == "property":
                name = p.attrib.get("name")
                if name:
                    props[name] = _inner_text(p).strip()
        if props:
            meta["custom"] = props
    except Exception:
        pass
    return meta


def _pdf_pypdf_meta(path):
    meta = {}
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception:
        try:
            from PyPDF2 import PdfReader  # type: ignore
        except Exception:
            return meta
    try:
        r = PdfReader(path)
        m = r.metadata or {}
        for k, v in dict(m).items():
            meta[str(k).lower()] = str(v)
        meta["pages"] = len(r.pages)
        try:
            meta["encrypted"] = bool(r.is_encrypted)
        except Exception:
            pass
    except Exception:
        pass
    return meta


def _image_exif_meta(path):
    meta = {}
    try:
        from PIL import Image  # type: ignore
        from PIL.ExifTags import TAGS  # type: ignore
    except Exception:
        return meta
    try:
        with Image.open(path) as im:
            meta["width"], meta["height"] = im.size
            meta["image_mode"] = im.mode
            exif = im.getexif()
            for k, v in exif.items():
                name = TAGS.get(k, str(k))
                if isinstance(v, bytes):
                    v = v.decode("utf-8", "replace")
                meta[str(name)] = str(v)
    except Exception as exc:
        meta["exif_error"] = f"{type(exc).__name__}: {exc}"
    return meta


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

def _pdf_ocr_pages(path, page_numbers, max_pages, lang="eng+chi_sim"):
    tools = which_all(["pdftoppm", "tesseract"])
    out = {}
    warnings = []
    if not tools.get("pdftoppm") or not tools.get("tesseract"):
        warnings.append("OCR tools unavailable (need pdftoppm and tesseract)")
        return out, warnings
    # Try requested language set, then English, then Chinese-only installs.
    langs = []
    for cand in (lang, "eng", "chi_sim"):
        if cand and cand not in langs:
            langs.append(cand)
    for page in page_numbers[:max_pages]:
        got = ""
        with tempfile.TemporaryDirectory(prefix="rlq-ocr-") as td:
            prefix = os.path.join(td, "page")
            rc, so, se = _run(["pdftoppm", "-f", str(page), "-l", str(page), "-r", "150", "-png", "-singlefile", path, prefix], timeout=180)
            img = prefix + ".png"
            if rc != 0 or not os.path.exists(img):
                warnings.append(f"page {page}: pdftoppm failed ({se.strip()[:120]})")
                continue
            for attempt_lang in langs:
                rc, so, se = _run(["tesseract", img, "stdout", "-l", attempt_lang], timeout=180)
                if rc == 0 and so.strip():
                    got = so
                    break
                if "Failed loading language" in se or "Error opening data" in se:
                    continue
            if got:
                out[page] = got
            else:
                warnings.append(f"page {page}: OCR produced no text")
    return out, warnings


def extract_pdf(path, args):
    warnings = []
    do_ocr = getattr(args, "ocr", "auto") != "off"
    embedded = {}
    info, info_err = _pdfinfo_metadata(path)
    if info:
        embedded.update(info)
    if info_err:
        warnings.append(f"pdfinfo: {info_err[:150]}")

    text = None
    method = None
    rc, out, err = _run(["pdftotext", "-layout", "-enc", "UTF-8", path, "-"], timeout=240)
    if out.strip() and len(out.strip()) >= 20:
        # Some pdftotext builds (notably MiKTeX wrappers) return a non-zero exit
        # code after writing usable text.  Text output is the product we need;
        # accept it and keep the exit status as a warning.
        text = out
        method = "pdftotext -layout"
        if rc != 0:
            warnings.append(f"pdftotext exited {rc} but produced {len(out.strip())} chars; text accepted")
            if err.strip():
                warnings.append(f"pdftotext stderr: {err.strip()[:200]}")
    else:
        if err.strip():
            warnings.append(f"pdftotext: {err.strip()[:200]}")
        # pypdf
        try:
            from pypdf import PdfReader  # type: ignore
        except Exception:
            try:
                from PyPDF2 import PdfReader  # type: ignore
            except Exception:
                PdfReader = None  # type: ignore
        if PdfReader is not None:
            try:
                reader = PdfReader(path)
                pages = []
                for pg in reader.pages:
                    try:
                        pages.append(pg.extract_text() or "")
                    except Exception:
                        pages.append("")
                t = "\f".join(pages)
                if t.strip():
                    text = t
                    method = "pypdf"
                    if not embedded:
                        embedded.update(_pdf_pypdf_meta(path))
                    if reader.is_encrypted:
                        embedded["encrypted"] = True
            except Exception as exc:
                warnings.append(f"pypdf: {type(exc).__name__}: {exc}")
        if text is None:
            # PyMuPDF
            try:
                import fitz  # type: ignore
                doc = fitz.open(path)
                pages = [pg.get_text("text") or "" for pg in doc]
                t = "\f".join(pages)
                if t.strip():
                    text = t
                    method = "PyMuPDF"
                if not embedded:
                    embedded.update(doc.metadata or {})
                embedded["pages"] = doc.page_count
                embedded["encrypted"] = bool(doc.is_encrypted)
                doc.close()
            except Exception as exc:
                warnings.append(f"PyMuPDF: {type(exc).__name__}: {exc}")

    if text is None:
        text = ""
    pages = _pages_from_fulltext(text)
    total_chars = sum(len(p.strip()) for p in pages)
    ocr_info = {"attempted": False, "pages": [], "engine": None}
    page_count = None
    try:
        if pages:
            page_count = len(pages)
        elif info.get("pages"):
            page_count = int(re.sub(r"\D", "", info["pages"]) or 0)
        elif embedded.get("pages"):
            page_count = int(embedded["pages"])
    except Exception:
        pass

    # If pdftotext produced nothing, use extraction metadata pages count and
    # create empty page slots so OCR can run.
    if not pages and page_count:
        pages = [""] * page_count

    if do_ocr:
        empty_pages = [i + 1 for i, p in enumerate(pages) if len(p.strip()) < 20]
        need_ocr_pages = []
        if total_chars < 40:
            need_ocr_pages = list(range(1, (page_count or len(pages)) + 1))
        else:
            need_ocr_pages = empty_pages
        # Only OCR when it can plausibly help and is not a huge document.
        max_ocr_pages = int(getattr(args, "ocr_max_pages", 12) or 12)
        if need_ocr_pages and len(need_ocr_pages) <= max_ocr_pages:
            ocr_info["attempted"] = True
            ocr_pages, ocr_warn = _pdf_ocr_pages(path, need_ocr_pages, max_ocr_pages)
            warnings.extend(ocr_warn)
            if ocr_pages:
                ocr_info["engine"] = "pdftoppm+tesseract"
                ocr_info["pages"] = sorted(ocr_pages)
                if not pages:
                    pages = [""] * max(ocr_pages)
                for pg, t in ocr_pages.items():
                    if 1 <= pg <= len(pages):
                        pages[pg - 1] = t
                    else:
                        while len(pages) < pg:
                            pages.append("")
                        pages[pg - 1] = t
                text = "\f".join(pages)
                method = (method + "+OCR") if method else "OCR"
        elif need_ocr_pages and len(need_ocr_pages) > max_ocr_pages:
            warnings.append(f"{len(need_ocr_pages)} pages look image-only; OCR skipped (limit {max_ocr_pages}); run with --ocr-max-pages higher if needed")

    total_chars = sum(len(p.strip()) for p in pages)
    encrypted_flag = str(embedded.get("encrypted") or info.get("encrypted") or "").strip().lower()
    encrypted = encrypted_flag in ("yes", "true", "1")
    segs = []
    for pi, ptext in enumerate(pages, 1):
        if not ptext.strip():
            continue
        segs.extend(_segments_from_plain(ptext, page=pi, base_paragraph=1))
    _mark_headings(segs)
    if total_chars >= 40:
        status = "ok"
    elif encrypted:
        status = "unreadable"
        warnings.append("PDF is encrypted and no text could be extracted; provide the password/decrypted copy")
    else:
        status = "needs_ocr" if pages else "empty"
    if status == "needs_ocr":
        warnings.append("PDF has little or no extractable text; OCR is required")
    return {
        "segments": segs, "text": text, "pages": [{"page": i + 1, "text": p} for i, p in enumerate(pages)],
        "embedded_metadata": embedded, "method": method or "none",
        "warnings": warnings, "text_status": status, "text_chars": total_chars,
        "needs_ocr": status == "needs_ocr", "ocr": ocr_info, "page_count": page_count,
    }


# ---------------------------------------------------------------------------
# OOXML (docx, xlsx, pptx)
# ---------------------------------------------------------------------------

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_paragraph_text(p):
    parts = []
    for node in p.iter():
        tag = _local(node.tag)
        if tag == "t" and node.text:
            parts.append(node.text)
        elif tag == "tab":
            parts.append("\t")
        elif tag in ("br", "cr"):
            parts.append("\n")
    return "".join(parts)


def _docx_paragraph_style(p):
    ppr = p.find(W + "pPr")
    if ppr is None:
        return ""
    pstyle = ppr.find(W + "pStyle")
    if pstyle is not None:
        return pstyle.attrib.get(W + "val", "")
    return ""


def extract_docx(path, args):
    warnings = []
    embedded = {}
    segments = []
    try:
        zf = zipfile.ZipFile(path)
    except Exception as exc:
        return {"segments": [], "text": "", "pages": [], "embedded_metadata": {}, "method": "docx",
                "warnings": [f"zip open failed: {exc}"], "text_status": "unreadable", "text_chars": 0,
                "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None}
    with zf:
        embedded.update(_core_props(zf))
        try:
            raw = zf.read("word/document.xml")
        except KeyError:
            return {"segments": [], "text": "", "pages": [], "embedded_metadata": embedded, "method": "docx",
                    "warnings": ["word/document.xml missing"], "text_status": "unreadable", "text_chars": 0,
                    "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None}
        try:
            root = ET.fromstring(raw)
        except Exception as exc:
            return {"segments": [], "text": "", "pages": [], "embedded_metadata": embedded, "method": "docx",
                    "warnings": [f"document.xml parse failed: {exc}"], "text_status": "unreadable",
                    "text_chars": 0, "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None}
        body = root.find(W + "body")
        para_idx = 0
        if body is not None:
            for child in list(body):
                tag = _local(child.tag)
                if tag == "p":
                    txt = _docx_paragraph_text(child).strip()
                    style = _docx_paragraph_style(child)
                    para_idx += 1
                    if txt:
                        segments.append({
                            "text": txt, "paragraph": para_idx, "locator_type": "docx",
                            "is_heading": bool(re.search(r"heading|title", style, re.I)),
                            "style": style or None,
                        })
                elif tag == "tbl":
                    for ri, row in enumerate(child.findall(W + "tr"), 1):
                        cells = []
                        for cell in row.findall(W + "tc"):
                            ct = " ".join(
                                _docx_paragraph_text(p).strip()
                                for p in cell.iter(W + "p")
                                if _docx_paragraph_text(p).strip()
                            )
                            cells.append(ct)
                        if any(c.strip() for c in cells):
                            para_idx += 1
                            segments.append({
                                "text": " | ".join(cells), "paragraph": para_idx,
                                "table": True, "row": ri, "locator_type": "docx_table",
                                "is_heading": False,
                            })
        # headers / footers
        try:
            names = [n for n in zf.namelist() if re.match(r"word/(header|footer)\d*\.xml$", n)]
            extra = []
            for name in sorted(names):
                try:
                    hroot = ET.fromstring(zf.read(name))
                except Exception:
                    continue
                for p in hroot.iter(W + "p"):
                    t = _docx_paragraph_text(p).strip()
                    if t:
                        extra.append(t)
            for t in extra[:50]:
                para_idx += 1
                segments.append({"text": t, "paragraph": para_idx, "locator_type": "docx_header",
                                 "is_heading": False})
        except Exception:
            pass
    full = "\n\n".join(s["text"] for s in segments)
    if not segments:
        warnings.append("no paragraph text extracted from docx")
    return {
        "segments": segments, "text": full, "pages": [], "embedded_metadata": embedded,
        "method": "docx-ooxml", "warnings": warnings,
        "text_status": "ok" if full.strip() else "empty", "text_chars": len(full.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


def _xlsx_shared_strings(zf):
    shared = []
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except Exception:
        return shared
    for si in root:
        if _local(si.tag) != "si":
            continue
        parts = []
        for node in si.iter():
            if _local(node.tag) == "t" and node.text:
                parts.append(node.text)
        shared.append("".join(parts))
    return shared


def _xlsx_sheet_rels(zf):
    rels = {}
    try:
        root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in root:
            rid = rel.attrib.get("Id")
            target = rel.attrib.get("Target", "")
            if rid:
                rels[rid] = target
    except Exception:
        pass
    return rels


def _xlsx_sheets(zf):
    """Return [(name, zip_path)] in workbook order."""
    try:
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
    except Exception:
        return []
    rels = _xlsx_sheet_rels(zf)
    sheets = []
    for node in wb.iter():
        if _local(node.tag) != "sheet":
            continue
        name = node.attrib.get("name", "Sheet")
        rid = None
        for k, v in node.attrib.items():
            if _local(k) == "id":
                rid = v
        target = rels.get(rid or "", "")
        if not target:
            continue
        if target.startswith("/"):
            path = target.lstrip("/")
        elif target.startswith("xl/"):
            path = target
        else:
            path = "xl/" + target
        if path not in zf.namelist():
            for alt in (path, "xl/" + target, "xl/worksheets/" + os.path.basename(target)):
                if alt in zf.namelist():
                    path = alt
                    break
        sheets.append((name, path, node.attrib.get("state", "visible")))
    return sheets


def _xlsx_cell_ref(ref):
    m = re.match(r"([A-Z]+)(\d+)", ref or "")
    if m:
        return m.group(1), int(m.group(2))
    return "", 0


def extract_xlsx(path, args):
    warnings = []
    embedded = {}
    segments = []
    try:
        zf = zipfile.ZipFile(path)
    except Exception as exc:
        return {"segments": [], "text": "", "pages": [], "embedded_metadata": {}, "method": "xlsx",
                "warnings": [f"zip open failed: {exc}"], "text_status": "unreadable", "text_chars": 0,
                "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None}
    with zf:
        embedded.update(_core_props(zf))
        shared = _xlsx_shared_strings(zf)
        sheets = _xlsx_sheets(zf)
        if not sheets:
            # glob fallback
            names = sorted(n for n in zf.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
            sheets = [(os.path.basename(n), n, "visible") for n in names]
        sheet_info = []
        for sheet_name, sheet_path, state in sheets:
            try:
                root = ET.fromstring(zf.read(sheet_path))
            except Exception as exc:
                warnings.append(f"{sheet_name}: {exc}")
                continue
            rows = []
            for row in root.iter():
                if _local(row.tag) != "row":
                    continue
                rnum = row.attrib.get("r")
                cells = []
                for c in row:
                    if _local(c.tag) != "c":
                        continue
                    ref = c.attrib.get("r", "")
                    ctype = c.attrib.get("t", "")
                    val = ""
                    for node in c:
                        if _local(node.tag) == "v" and node.text is not None:
                            val = node.text
                        elif _local(node.tag) == "is":
                            val = "".join(x.text or "" for x in node.iter() if _local(x.tag) == "t")
                        elif _local(node.tag) == "f" and node.text and not val:
                            val = "=" + node.text
                    if ctype == "s":
                        try:
                            val = shared[int(val)]
                        except Exception:
                            pass
                    elif ctype == "b":
                        val = "TRUE" if val in ("1", "true", "TRUE") else "FALSE"
                    cells.append((ref, val))
                if any(str(v).strip() for _, v in cells):
                    try:
                        rnum_i = int(rnum) if rnum else (max(_xlsx_cell_ref(r)[1] for r, _ in cells) if cells else 0)
                    except Exception:
                        rnum_i = 0
                    rows.append((rnum_i, cells))
            sheet_info.append({"name": sheet_name, "rows": len(rows), "state": state})
            # header detection: first non-empty row whose cells are mostly non-numeric
            header = {}
            header_row = None
            for rnum, cells in rows:
                vals = {_xlsx_cell_ref(ref)[0] or f"C{i+1}": str(v).strip() for i, (ref, v) in enumerate(cells)}
                numeric = sum(1 for v in vals.values() if re.match(r"^-?\d+(\.\d+)?$", v))
                if len(vals) >= 1 and numeric <= max(0, len(vals) // 3):
                    header = vals
                    header_row = rnum
                    break
            for rnum, cells in rows:
                vals = []
                for i, (ref, v) in enumerate(cells):
                    col, _ = _xlsx_cell_ref(ref)
                    col = col or f"C{i+1}"
                    v = str(v).strip()
                    if not v:
                        continue
                    if header and rnum != header_row and col in header:
                        vals.append(f"{header[col]}: {v}")
                    else:
                        vals.append(f"{col}: {v}")
                if not vals:
                    continue
                text = f"Row {rnum} | " + " | ".join(vals)
                segments.append({
                    "text": text, "sheet": sheet_name, "row": rnum, "cells": [
                        (col, str(v)) for col, v in cells
                    ], "locator_type": "xlsx", "is_heading": False,
                    "header_row": header_row,
                })
    full = "\n".join(f"[{s['sheet']}] {s['text']}" for s in segments)
    if not segments:
        warnings.append("no non-empty spreadsheet rows extracted")
    return {
        "segments": segments, "text": full, "pages": [], "embedded_metadata": embedded,
        "method": "xlsx-ooxml", "warnings": warnings,
        "text_status": "ok" if full.strip() else "empty", "text_chars": len(full),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
        "sheets": sheet_info,
    }


A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _pptx_slide_number(path):
    m = re.search(r"slide(\d+)\.xml$", path)
    return int(m.group(1)) if m else 0


def extract_pptx(path, args):
    warnings = []
    embedded = {}
    segments = []
    try:
        zf = zipfile.ZipFile(path)
    except Exception as exc:
        return {"segments": [], "text": "", "pages": [], "embedded_metadata": {}, "method": "pptx",
                "warnings": [f"zip open failed: {exc}"], "text_status": "unreadable", "text_chars": 0,
                "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None}
    with zf:
        embedded.update(_core_props(zf))
        slide_names = sorted(
            [n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)],
            key=_pptx_slide_number,
        )
        notes_names = sorted(
            [n for n in zf.namelist() if re.match(r"ppt/notesSlides/notesSlide\d+\.xml$", n)],
            key=_pptx_slide_number,
        )
        notes_by_num = {}
        for n in notes_names:
            try:
                nroot = ET.fromstring(zf.read(n))
            except Exception:
                continue
            paras = []
            for p in nroot.iter(A + "p"):
                txt = " ".join(t.text or "" for t in p.iter(A + "t")).strip()
                if txt:
                    paras.append(txt)
            notes_by_num[_pptx_slide_number(n)] = paras
        for slide_name in slide_names:
            snum = _pptx_slide_number(slide_name)
            try:
                root = ET.fromstring(zf.read(slide_name))
            except Exception as exc:
                warnings.append(f"slide {snum}: {exc}")
                continue
            paras = []
            for p in root.iter(A + "p"):
                txt = " ".join(t.text or "" for t in p.iter(A + "t")).strip()
                if txt:
                    paras.append(txt)
            for i, txt in enumerate(paras, 1):
                segments.append({
                    "text": txt, "slide": snum, "paragraph": i, "locator_type": "pptx",
                    "is_heading": i == 1 and len(txt) < 120 and len(paras) > 1,
                })
            for i, txt in enumerate(notes_by_num.get(snum, []), 1):
                segments.append({
                    "text": txt, "slide": snum, "paragraph": i, "notes": True,
                    "locator_type": "pptx_notes", "is_heading": False,
                })
        embedded["slide_count"] = len(slide_names)
    full = "\n\n".join(s["text"] for s in segments)
    if not segments:
        warnings.append("no text found in pptx slides")
    return {
        "segments": segments, "text": full, "pages": [], "embedded_metadata": embedded,
        "method": "pptx-ooxml", "warnings": warnings,
        "text_status": "ok" if full.strip() else "empty", "text_chars": len(full.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


# ---------------------------------------------------------------------------
# ODF / EPUB / RTF / HTML / email / plain text
# ---------------------------------------------------------------------------

def extract_odf(path, args):
    warnings = []
    embedded = {}
    segments = []
    try:
        zf = zipfile.ZipFile(path)
    except Exception as exc:
        return {"segments": [], "text": "", "pages": [], "embedded_metadata": {}, "method": "odf",
                "warnings": [f"zip open failed: {exc}"], "text_status": "unreadable", "text_chars": 0,
                "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None}
    with zf:
        try:
            meta = ET.fromstring(zf.read("meta.xml"))
            for elem in meta.iter():
                tag = _local(elem.tag)
                txt = (elem.text or "").strip()
                if tag in ("title", "creator", "subject", "description", "keyword", "initial-creator",
                           "creation-date", "date", "generator", "editing-cycles", "document-statistic"):
                    if tag == "document-statistic":
                        embedded.update({k: v for k, v in elem.attrib.items()})
                    elif txt:
                        embedded[tag] = txt
        except Exception:
            pass
        try:
            root = ET.fromstring(zf.read("content.xml"))
        except Exception as exc:
            return {"segments": [], "text": "", "pages": [], "embedded_metadata": embedded, "method": "odf",
                    "warnings": [f"content.xml: {exc}"], "text_status": "unreadable", "text_chars": 0,
                    "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None}
        para_idx = 0

        def walk(node, in_table_row=None):
            nonlocal para_idx
            tag = _local(node.tag)
            if tag in ("p", "h"):
                txt = "".join(node.itertext()).strip()
                if txt:
                    para_idx += 1
                    segments.append({
                        "text": txt, "paragraph": para_idx, "locator_type": "odf",
                        "is_heading": tag == "h",
                    })
                return
            if tag == "table-row":
                cells = []
                for cell in node:
                    if _local(cell.tag) == "table-cell":
                        ct = " ".join(
                            "".join(p.itertext()).strip() for p in cell.iter()
                            if _local(p.tag) in ("p", "h")
                        )
                        cells.append(ct.strip())
                if any(c.strip() for c in cells):
                    para_idx += 1
                    segments.append({
                        "text": " | ".join(cells), "paragraph": para_idx, "locator_type": "odf_table",
                        "is_heading": False, "table": True,
                    })
                return
            for child in node:
                walk(child, in_table_row)

        walk(root)
    full = "\n\n".join(s["text"] for s in segments)
    return {
        "segments": segments, "text": full, "pages": [], "embedded_metadata": embedded,
        "method": "odf", "warnings": warnings,
        "text_status": "ok" if full.strip() else "empty", "text_chars": len(full.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


def extract_epub(path, args):
    warnings = []
    segments = []
    try:
        zf = zipfile.ZipFile(path)
    except Exception as exc:
        return {"segments": [], "text": "", "pages": [], "embedded_metadata": {}, "method": "epub",
                "warnings": [f"zip open failed: {exc}"], "text_status": "unreadable", "text_chars": 0,
                "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None}
    with zf:
        names = [n for n in zf.namelist() if n.lower().endswith((".xhtml", ".html", ".htm"))]
        # drop nav/toc noise by reading opf spine if easy
        order = []
        try:
            opf_names = [n for n in zf.namelist() if n.lower().endswith(".opf")]
            if opf_names:
                opf = ET.fromstring(zf.read(opf_names[0]))
                manifest = {}
                spine = []
                for node in opf.iter():
                    tag = _local(node.tag)
                    if tag == "item" and node.attrib.get("id"):
                        manifest[node.attrib["id"]] = node.attrib.get("href", "")
                    elif tag == "itemref" and node.attrib.get("idref"):
                        spine.append(node.attrib["idref"])
                base = os.path.dirname(opf_names[0]).replace("\\", "/")
                for idref in spine:
                    href = manifest.get(idref)
                    if not href:
                        continue
                    cand = (base + "/" + href) if base else href
                    cand = cand.replace("//", "/").lstrip("/")
                    if cand in zf.namelist():
                        order.append(cand)
        except Exception as exc:
            warnings.append(f"opf parse: {exc}")
        if not order:
            order = names
        for ci, name in enumerate(order, 1):
            if name not in zf.namelist():
                continue
            raw, _ = decode_bytes(zf.read(name))
            txt = html_to_text(raw)
            for pi, para in enumerate(_paragraphs(txt), 1):
                segments.append({
                    "text": para["text"], "chapter": name, "chapter_index": ci,
                    "paragraph": pi, "locator_type": "epub", "is_heading": False,
                })
    full = "\n\n".join(s["text"] for s in segments)
    return {
        "segments": segments, "text": full, "pages": [], "embedded_metadata": {},
        "method": "epub", "warnings": warnings,
        "text_status": "ok" if full.strip() else "empty", "text_chars": len(full.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


def extract_html(path, args):
    raw, err = read_text_file(path)
    text = html_to_text(raw)
    segs = _segments_from_plain(text)
    _mark_headings(segs)
    return {
        "segments": segs, "text": text, "pages": [], "embedded_metadata": {},
        "method": "html-stdlib", "warnings": [err] if err else [],
        "text_status": "ok" if text.strip() else "empty", "text_chars": len(text.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


def extract_email(path, args):
    warnings = []
    embedded = {}
    try:
        with open(path, "rb") as fh:
            msg = email.message_from_bytes(fh.read(), policy=email.policy.default)
        for header in ("Subject", "From", "To", "Cc", "Date", "Message-ID", "In-Reply-To", "References"):
            val = msg.get(header)
            if val:
                embedded[header.lower().replace("-", "_")] = str(val)
        body = ""
        attachments = []
        if msg.is_multipart():
            for part in msg.walk():
                ctype = part.get_content_type()
                disp = str(part.get("Content-Disposition") or "")
                if part.get_content_maintype() == "multipart":
                    continue
                if "attachment" in disp.lower() or part.get_filename():
                    attachments.append(part.get_filename() or ctype)
                    continue
                if ctype == "text/plain":
                    try:
                        body += part.get_content()
                    except Exception:
                        body += part.get_payload(decode=True).decode("utf-8", "replace")
                elif ctype == "text/html" and not body:
                    try:
                        body += html_to_text(part.get_content())
                    except Exception:
                        pass
        else:
            payload = msg.get_payload(decode=True)
            body = payload.decode("utf-8", "replace") if payload else str(msg.get_payload())
        if attachments:
            warnings.append(f"{len(attachments)} attachment(s) not indexed: {attachments[:10]}")
            embedded["attachments"] = attachments
        header_text = "\n".join(f"{k}: {v}" for k, v in embedded.items() if k not in ("attachments",))
        text = (header_text + "\n\n" + body).strip()
    except Exception as exc:
        return {"segments": [], "text": "", "pages": [], "embedded_metadata": {}, "method": "email",
                "warnings": [f"{type(exc).__name__}: {exc}"], "text_status": "unreadable", "text_chars": 0,
                "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None}
    segs = _segments_from_plain(text)
    _mark_headings(segs)
    return {
        "segments": segs, "text": text, "pages": [], "embedded_metadata": embedded,
        "method": "email-stdlib", "warnings": warnings,
        "text_status": "ok" if text.strip() else "empty", "text_chars": len(text.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


def extract_plain(path, ext, args):
    raw, err = read_text_file(path)
    text = clean_text_for_index(raw)
    if ext in (".html", ".htm", ".xhtml"):
        text = html_to_text(text)
    elif ext == ".rtf":
        text = strip_rtf(text)
    elif ext in (".tex", ".latex"):
        text = strip_latex(text)
    elif ext in (".xml", ".xhtml", ".svg"):
        text = strip_xml_to_text(text)
    elif ext in (".json", ".jsonl", ".ndjson"):
        # Keep the real text once.  Pretty-printing here would duplicate every
        # JSON record and create two citation targets for the same content.
        pass
    segs = _segments_from_plain(text)
    _mark_headings(segs)
    return {
        "segments": segs, "text": text, "pages": [], "embedded_metadata": {},
        "method": "text", "warnings": [err] if err else [],
        "text_status": "ok" if text.strip() else "empty", "text_chars": len(text.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


def extract_csv(path, ext, args):
    raw, err = read_text_file(path)
    delim = "\t" if ext == ".tsv" else ","
    rows = []
    try:
        reader = csv.reader(io.StringIO(raw), delimiter=delim)
        rows = list(reader)
    except Exception:
        rows = [[ln] for ln in raw.splitlines()]
    segments = []
    header = rows[0] if rows else []
    for i, row in enumerate(rows, 1):
        vals = [str(v).strip() for v in row]
        if not any(vals):
            continue
        if i > 1 and header:
            pairs = []
            for j, v in enumerate(vals):
                if not v:
                    continue
                h = header[j].strip() if j < len(header) and header[j].strip() else f"col{j+1}"
                pairs.append(f"{h}: {v}")
            text = f"Row {i} | " + " | ".join(pairs)
        else:
            text = f"Row {i} | " + " | ".join(vals)
        segments.append({
            "text": text, "row": i, "cells": vals, "locator_type": "csv",
            "is_heading": i == 1,
        })
    full = "\n".join(s["text"] for s in segments)
    return {
        "segments": segments, "text": full, "pages": [], "embedded_metadata": {},
        "method": "csv" if delim == "," else "tsv", "warnings": [err] if err else [],
        "text_status": "ok" if full.strip() else "empty", "text_chars": len(full),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


# ---------------------------------------------------------------------------
# images / archives / legacy / shortcuts
# ---------------------------------------------------------------------------

def extract_image(path, ext, args):
    embedded = _image_exif_meta(path)
    warnings = []
    text = ""
    status = "needs_ocr"
    ocr_info = {"attempted": False, "pages": [], "engine": None}
    if getattr(args, "ocr", "auto") != "off" and shutil.which("tesseract"):
        langs = "eng+chi_sim"
        for lang in (langs, "eng", "chi_sim"):
            rc, so, se = _run(["tesseract", path, "stdout", "-l", lang], timeout=180)
            if rc == 0 and so.strip():
                text = so
                status = "ok"
                ocr_info = {"attempted": True, "pages": [1], "engine": "tesseract", "lang": lang}
                break
            if "Failed loading language" in se:
                continue
            warnings.append(f"tesseract: {se.strip()[:160]}")
            break
    if not shutil.which("tesseract") and getattr(args, "ocr", "auto") != "off":
        warnings.append("tesseract unavailable; image text needs the environment OCR tool")
    segs = _segments_from_plain(text, page=1) if text.strip() else []
    return {
        "segments": segs, "text": text, "pages": [{"page": 1, "text": text}] if text else [],
        "embedded_metadata": embedded, "method": "tesseract" if text else "none",
        "warnings": warnings, "text_status": status, "text_chars": len(text.strip()),
        "needs_ocr": status == "needs_ocr", "ocr": ocr_info, "page_count": 1,
    }


def extract_archive(path, ext, args):
    warnings = []
    segments = []
    entries = []
    max_entries = 500
    max_member_bytes = 2 * 1024 * 1024
    total_bytes = 0
    try:
        if ext == ".zip":
            with zipfile.ZipFile(path) as zf:
                infos = zf.infolist()[:max_entries]
                if len(zf.infolist()) > max_entries:
                    warnings.append(f"archive has {len(zf.infolist())} entries; only first {max_entries} inspected")
                for info in infos:
                    name = info.filename
                    entries.append({"name": name, "size": info.file_size, "compressed_size": info.compress_size})
                    if info.is_dir():
                        continue
                    if info.file_size > max_member_bytes:
                        warnings.append(f"{name}: larger than {max_member_bytes} bytes, not indexed")
                        continue
                    m_ext = ext_of(name)
                    if m_ext not in TEXT_EXTS and m_ext not in {".csv", ".tsv", ".json", ".md", ".txt"}:
                        warnings.append(f"{name}: binary member not indexed")
                        continue
                    try:
                        raw = zf.read(info)
                    except Exception as exc:
                        warnings.append(f"{name}: read failed ({exc})")
                        continue
                    if len(raw) > max_member_bytes:
                        continue
                    total_bytes += len(raw)
                    txt, derr = decode_bytes(raw)
                    if derr:
                        warnings.append(f"{name}: {derr}")
                    for pi, para in enumerate(_paragraphs(clean_text_for_index(txt)), 1):
                        segments.append({
                            "text": para["text"], "archive_entry": name, "paragraph": pi,
                            "line_start": para["line_start"], "line_end": para["line_end"],
                            "locator_type": "archive", "is_heading": False,
                        })
        elif ext in (".tar", ".tgz", ".gz", ".bz2", ".xz"):
            with tarfile.open(path, "r:*") as tf:
                members = tf.getmembers()[:max_entries]
                for m in members:
                    entries.append({"name": m.name, "size": m.size})
                    if not m.isfile() or m.size > max_member_bytes:
                        continue
                    m_ext = ext_of(m.name)
                    if m_ext not in TEXT_EXTS and m_ext not in {".csv", ".tsv", ".json", ".md", ".txt"}:
                        continue
                    f = tf.extractfile(m)
                    if f is None:
                        continue
                    raw = f.read(max_member_bytes + 1)
                    if len(raw) > max_member_bytes:
                        warnings.append(f"{m.name}: too large")
                        continue
                    total_bytes += len(raw)
                    txt, _ = decode_bytes(raw)
                    for pi, para in enumerate(_paragraphs(clean_text_for_index(txt)), 1):
                        segments.append({
                            "text": para["text"], "archive_entry": m.name, "paragraph": pi,
                            "line_start": para["line_start"], "line_end": para["line_end"],
                            "locator_type": "archive", "is_heading": False,
                        })
        else:
            warnings.append(f"archive format {ext} is not unpacked; only file metadata recorded")
    except Exception as exc:
        warnings.append(f"archive read failed: {type(exc).__name__}: {exc}")
    full = "\n\n".join(s["text"] for s in segments)
    return {
        "segments": segments, "text": full, "pages": [], "embedded_metadata": {"archive_entries": entries[:500]},
        "method": "archive-inspection", "warnings": warnings,
        "text_status": "ok" if full.strip() else "no_text", "text_chars": len(full.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


def _libreoffice_convert(path, target, args):
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        return None, []
    with tempfile.TemporaryDirectory(prefix="rlq-lo-") as td:
        rc, so, se = _run([exe, "--headless", "--convert-to", target, "--outdir", td, path], timeout=240)
        if rc != 0:
            return None, [f"libreoffice: {se.strip()[:200]}"]
        outs = os.listdir(td)
        if not outs:
            return None, ["libreoffice produced no file"]
        try:
            raw, err = read_text_file(os.path.join(td, outs[0]))
            return raw, ([err] if err else [])
        except Exception as exc:
            return None, [f"libreoffice output read failed: {exc}"]


def extract_office_legacy(path, ext, args):
    target = {".doc": "txt", ".xls": "csv", ".ppt": "txt", ".rtf": "txt"}.get(ext, "txt")
    text, warnings = _libreoffice_convert(path, target, args)
    if text is None:
        return {
            "segments": [], "text": "", "pages": [], "embedded_metadata": {},
            "method": "libreoffice" if shutil.which("soffice") or shutil.which("libreoffice") else "none",
            "warnings": warnings + [f"no extractor for {ext}; needs conversion via office tool"],
            "text_status": "needs_conversion", "text_chars": 0, "needs_ocr": False,
            "ocr": {"attempted": False}, "page_count": None,
        }
    if ext == ".rtf":
        text = strip_rtf(text)
    segs = _segments_from_plain(clean_text_for_index(text))
    _mark_headings(segs)
    return {
        "segments": segs, "text": text, "pages": [], "embedded_metadata": {},
        "method": "libreoffice", "warnings": warnings,
        "text_status": "ok" if text.strip() else "empty", "text_chars": len(text.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


def extract_shortcut(path, ext, args):
    warnings = []
    meta = {}
    text = ""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(1024 * 1024)
        if ext == ".url":
            txt, _ = decode_bytes(raw)
            text = txt
            for line in txt.splitlines():
                if line.lower().startswith("url="):
                    meta["target"] = line.split("=", 1)[1].strip()
        elif ext == ".desktop":
            txt, _ = decode_bytes(raw)
            text = txt
            for line in txt.splitlines():
                if line.startswith(("URL=", "Exec=")):
                    meta.setdefault("target", line.split("=", 1)[1].strip())
        else:
            # .lnk / .alias / binary shortcut: collect readable ASCII and UTF-16LE strings
            ascii_strings = re.findall(rb"[\x20-\x7e]{4,}", raw)
            for s in ascii_strings:
                sv = s.decode("ascii", "ignore")
                if any(k in sv.lower() for k in (".pdf", ".doc", ".xlsx", ".pptx", ".txt", "\\", "/")):
                    meta.setdefault("target_candidates", []).append(sv[:300])
            utf16 = re.findall(rb"(?:[\x20-\x7e]\x00){4,}", raw)
            for s in utf16:
                sv = s.decode("utf-16le", "ignore")
                if any(k in sv.lower() for k in (".pdf", ".doc", ".xlsx", ".pptx", ".txt", "\\", "/")):
                    meta.setdefault("target_candidates", []).append(sv[:300])
            text = "Shortcut/link target candidates: " + "; ".join(dict.fromkeys(meta.get("target_candidates", [])))
    except Exception as exc:
        warnings.append(f"{type(exc).__name__}: {exc}")
    segs = _segments_from_plain(text) if text.strip() else []
    return {
        "segments": segs, "text": text, "pages": [], "embedded_metadata": meta,
        "method": "shortcut-strings", "warnings": warnings,
        "text_status": "ok" if text.strip() else "no_text", "text_chars": len(text.strip()),
        "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
    }


def extract_djvu(path, ext, args):
    if shutil.which("djvutxt"):
        rc, out, err = _run(["djvutxt", path], timeout=180)
        if rc == 0 and out.strip():
            segs = _segments_from_plain(clean_text_for_index(out))
            _mark_headings(segs)
            return {"segments": segs, "text": out, "pages": [], "embedded_metadata": {},
                    "method": "djvutxt", "warnings": [], "text_status": "ok",
                    "text_chars": len(out.strip()), "needs_ocr": False,
                    "ocr": {"attempted": False}, "page_count": None}
    return {"segments": [], "text": "", "pages": [], "embedded_metadata": {},
            "method": "none", "warnings": ["djvu text extractor unavailable"],
            "text_status": "needs_conversion", "text_chars": 0, "needs_ocr": False,
            "ocr": {"attempted": False}, "page_count": None}


# ---------------------------------------------------------------------------
# dispatcher
# ---------------------------------------------------------------------------

def extract_file(path, ext, args):
    """Extract a single file.  Never raises for a document-level failure."""
    try:
        if ext == ".pdf":
            return extract_pdf(path, args)
        if ext == ".docx":
            return extract_docx(path, args)
        if ext in (".xlsx", ".xlsm"):
            return extract_xlsx(path, args)
        if ext == ".pptx":
            return extract_pptx(path, args)
        if ext in (".odt", ".ods", ".odp"):
            return extract_odf(path, args)
        if ext == ".epub":
            return extract_epub(path, args)
        if ext in (".html", ".htm", ".xhtml"):
            return extract_html(path, args)
        if ext == ".eml":
            return extract_email(path, args)
        if ext in (".csv", ".tsv"):
            return extract_csv(path, ext, args)
        if ext in IMAGE_EXTS:
            return extract_image(path, ext, args)
        if ext in ARCHIVE_EXTS:
            return extract_archive(path, ext, args)
        if ext in (".doc", ".xls", ".ppt", ".rtf"):
            return extract_office_legacy(path, ext, args)
        if ext in {".lnk", ".url", ".webloc", ".alias", ".desktop"}:
            return extract_shortcut(path, ext, args)
        if ext == ".djvu":
            return extract_djvu(path, ext, args)
        if ext in TEXT_EXTS:
            return extract_plain(path, ext, args)
        # unknown suffix: if it decodes as text, index it; else record unsupported
        raw, err = read_text_file(path, limit=2 * 1024 * 1024)
        if not err and raw.strip() and not looks_binary(raw.encode("utf-8", "replace")):
            res = extract_plain(path, ext, args)
            res["method"] = "text-fallback"
            res["warnings"].append("unknown extension treated as plain text")
            return res
        return {
            "segments": [], "text": "", "pages": [], "embedded_metadata": {},
            "method": "none", "warnings": ["unsupported binary format"], "text_status": "unsupported",
            "text_chars": 0, "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
        }
    except Exception as exc:
        return {
            "segments": [], "text": "", "pages": [], "embedded_metadata": {},
            "method": "error", "warnings": [f"{type(exc).__name__}: {exc}"], "text_status": "unreadable",
            "text_chars": 0, "needs_ocr": False, "ocr": {"attempted": False}, "page_count": None,
        }


def tool_availability():
    return which_all([
        "pdftotext", "pdfinfo", "pdftoppm", "tesseract", "soffice", "libreoffice",
        "antiword", "catdoc", "djvutxt", "zstd",
    ])
