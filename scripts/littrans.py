#!/usr/bin/env python3
"""paper2cn-evidence: deterministic extraction, scoped audit, and result building.

Standard library only; PDF extraction additionally requires
Poppler's pdftotext and pdftohtml. Translation and semantic judgement remain the Agent's job.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import math
import re
import shutil
import sys
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from jats import extract_jats, inventory_containers
from pdf_layout import extract_pdf

VERSION = "1.4.2"
LONG_RECORD_CHARS = 600
AUTO_RETAINED_ROLES = {"reference", "metadata", "running_header"}

# P0-1: fail fast at import time if this file was double-encoded (UTF-8 bytes
# read back as Latin-1 and re-saved). Such a file carries UTF-8 encodings of the
# C1 controls U+0080–U+009F, which never occur in a correctly encoded source.
if re.search(rb"\xc2[\x80-\x9f]", Path(__file__).read_bytes()) is not None:
    raise SystemExit("littrans.py appears double-encoded (mojibake detected); re-save it as UTF-8")
INLINE_TAG_NAMES = "inline-formula|tex-math|code|span|sub|sup|xref|sc|i|b|u"
INLINE_TAG_RE = re.compile(rf"</?(?:{INLINE_TAG_NAMES})(?=\s|/?>)(?:\s+[^>]*)?>", re.I)
URL_RE = re.compile(r"(?:https?://|doi:|www\.)\S+", re.I)
MONTHS = {name: idx for idx, name in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)}
MONTH_PATTERN = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
CJK_RE = re.compile(r"[\u3400-\u9fff]")
LATIN_RE = re.compile(r"[A-Za-z]")


def read_json(path: str | Path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path: str | Path, data) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_jsonl(path: str | Path) -> list[dict]:
    records: list[dict] = []
    seen: dict[str, int] = {}
    text = Path(path).read_text(encoding="utf-8")
    if text.lstrip().startswith("["):
        raise ValueError(f"{path}: expected JSONL objects, not a JSON array; write one translation object per line")
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no}: invalid JSON: {exc}") from exc
        if not isinstance(record, dict):
            raise ValueError(f"{path}:{line_no}: each JSONL line must be an object with sentence_id")
        sentence_id = record.get("sentence_id")
        if not sentence_id:
            raise ValueError(f"{path}:{line_no}: missing sentence_id")
        if sentence_id in seen:
            raise ValueError(f"{path}: line {line_no}: duplicate sentence_id {sentence_id!r}; first seen on line {seen[sentence_id]}; keep one record per ID")
        seen[sentence_id] = line_no
        records.append(record)
    return records


def write_jsonl(path: str | Path, records: list[dict]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extraction_fingerprint(source: dict) -> str:
    rows = [[r.get("id"), r.get("locator"), r.get("source_text")] for r in source.get("sentences", [])]
    return sha256_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")))


def container_unit_key(block: dict) -> tuple[str, str] | None:
    """Canonical (xml_id, unit) key for comparing extraction with inventory."""
    xml_id = block.get("xml_id")
    if not xml_id:
        return None
    locator = block.get("locator", "")
    match = re.search(r"/(caption/p\[\d+\]|caption/title|label)$", locator)
    if match:
        return xml_id, match.group(1)
    if locator.endswith("/caption"):
        return xml_id, "caption"
    return None


def plain_text(text: str) -> str:
    # Strip only recognized inline markup. Literal mathematical comparisons such
    # as "1 < 2 > 0" are text, not disposable tags. JATS text nodes are escaped.
    text = INLINE_TAG_RE.sub("", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def protect_inline(text: str) -> tuple[str, dict[str, str]]:
    saved: dict[str, str] = {}

    def save(match: re.Match) -> str:
        key = f"⟪{len(saved)}⟫"
        saved[key] = match.group(0)
        return key

    # Protect only recognized inline XML before URLs; literal math comparisons
    # must remain visible to sentence and number processing.
    text = INLINE_TAG_RE.sub(save, text)
    text = URL_RE.sub(save, text)
    text = re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", save, text)
    return text, saved


def restore_inline(text: str, saved: dict[str, str]) -> str:
    for key, value in saved.items():
        text = text.replace(key, value)
    return text


def markup_scripts(text: str) -> str:
    """Mark explicit math sub/superscripts without damaging URLs or snake_case."""
    sub_map = str.maketrans("₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₙₘ", "0123456789+-=()aeoxnm")
    sup_map = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ", "0123456789+-=()n")
    text = re.sub(r"([₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₙₘ]+)",
                  lambda m: "<sub>" + m.group(1).translate(sub_map) + "</sub>", text)
    text = re.sub(r"([⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ]+)",
                  lambda m: "<sup>" + m.group(1).translate(sup_map) + "</sup>", text)
    protected, saved = protect_inline(text)
    # Handle a chained _sub^sup before either single-script pattern. Only a
    # single letter/digit on the left is a math base; snake_case stays intact.
    protected = re.sub(r"(?<![A-Za-z0-9])([A-Za-z0-9])_([A-Za-z0-9+\-]{1,12})\^([A-Za-z0-9+\-]{1,12})(?![A-Za-z0-9_])",
                       r"\1<sub>\2</sub><sup>\3</sup>", protected)
    protected = re.sub(r"(?<![A-Za-z0-9])([A-Za-z0-9])_([A-Za-z0-9+\-]{1,12})(?![A-Za-z0-9_])",
                       r"\1<sub>\2</sub>", protected)
    protected = re.sub(r"(?<![A-Za-z0-9])([A-Za-z0-9])\^([A-Za-z0-9+\-]{1,12})(?![A-Za-z0-9_])",
                       r"\1<sup>\2</sup>", protected)
    return restore_inline(protected, saved)


INLINE_TOKEN_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]*)([^>]*)>")


def rebalance_inline_pieces(pieces: list[str]) -> list[str]:
    """Make every sliced sentence carry balanced inline tags.

    A bold/italic span can cover several sentences. Splitting the paragraph
    leaves the first sentence with an unclosed <b> and the next with a stray
    </b>. Close the still-open tag at each sentence end and reopen it at the
    next sentence start, so styling survives while every sentence stays valid.
    """
    stack: list[tuple[str, str]] = []  # (tag name, original opening tag)
    result: list[str] = []
    for piece in pieces:
        events: list[tuple[str, str, str]] = []
        position = 0
        for match in INLINE_TOKEN_RE.finditer(piece):
            events.append(("text", "", piece[position:match.start()]))
            closing, name, rest = match.group(1) == "/", match.group(2).lower(), match.group(3)
            if closing:
                events.append(("close", name, match.group(0)))
            elif rest.rstrip().endswith("/"):
                events.append(("text", "", match.group(0)))
            else:
                events.append(("open", name, match.group(0)))
            position = match.end()
        events.append(("text", "", piece[position:]))
        out = [opening for _, opening in stack]
        for kind, name, payload in events:
            if kind == "text":
                out.append(payload)
            elif kind == "open":
                stack.append((name, payload))
                out.append(payload)
            elif any(name == open_name for open_name, _ in stack):
                while stack and stack[-1][0] != name:
                    open_name, _ = stack.pop()
                    out.append(f"</{open_name}>")
                stack.pop()
                out.append(f"</{name}>")
            # A closer with no opener even after carry-over is dropped.
        for open_name, _ in reversed(stack):
            out.append(f"</{open_name}>")
        result.append(re.sub(r"<(b|i|u|sc|code)>\s*</\1>", "", "".join(out)))
    return result


def sentence_spans(text: str) -> list[str]:
    """Split English, Chinese, and mixed prose without breaking common abbreviations."""
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    protected, saved = protect_inline(text)
    abbreviations = [
        r"\bFig\.", r"\bFigs\.", r"\bEq\.", r"\bEqs\.", r"\bSec\.", r"\bDr\.",
        r"\bProf\.", r"\bMr\.", r"\bMs\.", r"\bNo\.", r"\bVol\.", r"\bpp\.",
        r"\bca\.", r"\bcf\.", r"\be\.g\.", r"\bi\.e\.", r"\bvs\.", r"\bet al\.",
    ]
    for pattern in abbreviations:
        protected = re.sub(pattern, lambda m: m.group(0).replace(".", "∯"), protected, flags=re.I)
    protected = re.sub(r"\b([A-Z])\.", r"\1∯", protected)
    protected = re.sub(r"(?<=\d)\.(?=\d)", "∯", protected)
    protected = protected.replace("...", "∯∯∯").replace("……", "∯∯")
    pieces: list[str] = []
    start = 0
    index = 0
    closing = "\"'’”〉》】』」)]}"
    while index < len(protected):
        char = protected[index]
        if char not in ".!?。！？":
            index += 1
            continue
        end = index + 1
        while end < len(protected) and protected[end] in ".!?。！？":
            end += 1
        while end < len(protected) and protected[end] in closing:
            end += 1
        # A period followed immediately by an ordinary letter is not a boundary.
        if char == "." and end < len(protected) and re.match(r"[A-Za-z0-9]", protected[end]):
            index = end
            continue
        piece = protected[start:end].strip()
        if piece:
            pieces.append(piece)
        start = end
        while start < len(protected) and protected[start].isspace():
            start += 1
        index = start
    tail = protected[start:].strip()
    if tail:
        pieces.append(tail)
    raw_pieces = [restore_inline(piece.replace("∯", "."), saved) for piece in pieces]
    balanced = [piece.strip() for piece in rebalance_inline_pieces(raw_pieces)]
    return [piece for piece in balanced if plain_text(piece)]


def split_long_text(text: str, limit: int = LONG_RECORD_CHARS) -> list[tuple[str, bool]]:
    """Split overlong units at explicit boundaries; mark forced fragments honestly."""
    if len(text) <= limit:
        return [(text, False)]
    # Numbered references and semicolon-delimited captions are safe secondary units.
    candidates = re.split(r"(?=\[\d+\]\s*)|(?<=[;；])\s+", text)
    candidates = [c.strip() for c in candidates if c.strip()]
    if len(candidates) == 1:
        candidates = [c.strip() for c in re.split(r"(?<=\))\s+(?=[A-Z][A-Za-z-]+,\s+[A-Z]\.)", text) if c.strip()]
    units: list[tuple[str, bool]] = []
    buffer = ""
    for candidate in candidates:
        if buffer and len(buffer) + len(candidate) + 1 > limit:
            units.append((buffer, False))
            buffer = candidate
        else:
            buffer = (buffer + " " + candidate).strip()
        while len(buffer) > limit:
            cut = buffer.rfind(" ", 0, limit)
            if cut < limit // 2:
                units.append((buffer, True))
                buffer = ""
                break
            units.append((buffer[:cut].strip(), True))
            buffer = buffer[cut:].strip()
    if buffer:
        units.append((buffer, False))
    return units


def classify_block(text: str, section: str = "", bbox: list[float] | None = None,
                   page_height: float | None = None) -> str:
    stripped = plain_text(text).strip()
    lower = stripped.lower()
    # P1 4.1: journal front-matter fields are metadata, not translatable body.
    if re.match(r"^(?:citation|editor|received|accepted|published|copyright|funding|data\s*availability|competing\s*interests)\s*[:：]", stripped, re.I) \
            or re.fullmatch(r"open access", stripped, re.I):
        return "metadata"
    # P1 4.1: a bare journal citation string (volume/issue/article-id) is metadata.
    if re.match(r"^[A-Za-z][A-Za-z ]*\d+\s*\(\d+\)\s*:\s*e\d+\.?$", stripped, re.I) \
            or re.fullmatch(r"doi:\s*\S+", stripped, re.I):
        return "metadata"
    section_key = re.sub(r"[\s.]+", "", section).lower()
    heading_key = re.sub(r"[\s.]+", "", stripped).lower()
    # Detect headings before inheriting the References role. Otherwise an
    # appendix heading after the bibliography would incorrectly keep the whole
    # appendix in reference mode. Optional dots support "1. Introduction" and
    # "3.2. Method"; compact keys support small-caps text such as R EFERENCES.
    numbered_heading = bool(
        re.match(r"^\d+(?:\.\d+)*\.?\s+[A-Z][^.!?]{1,120}$", stripped)
        or re.match(r"^[IVXLCDM]+\.\s+[A-Z][^.!?]{1,120}$", stripped)
        or re.match(r"^[A-Z]\.\s+[A-Z][^.!?]{1,120}$", stripped)
        or re.match(r"^[A-Z]\.\d+\s+[A-Z][^.!?]{1,120}$", stripped)
        or re.match(r"^[A-Z]\s+[A-Z][^.!?]{1,120}$", stripped))
    all_caps_heading = bool(" " in stripped and re.fullmatch(r"[A-Z][A-Z0-9 .&:/-]{2,90}", stripped))
    post_reference_heading = bool(
        section_key.startswith(("reference", "bibliograph")) and 1 < len(stripped.split()) <= 12
        and len(stripped) <= 120 and not re.search(r"[,;@.!?]|\b(?:19|20)\d{2}\b|doi|https?://", stripped, re.I)
        and stripped[:1].isupper())
    known_heading = heading_key in {
        "abstract", "references", "bibliography", "acknowledgments", "acknowledgements",
        "introduction", "relatedwork", "methods", "results", "discussion", "conclusion", "conclusions"}
    appendix_heading = bool(re.fullmatch(
        r"Appendix(?:\s+[A-Z0-9]+)?(?:\s*[:.—-]\s*[^.!?]{0,100})?", stripped, re.I))
    if (numbered_heading or known_heading or appendix_heading or all_caps_heading
            or post_reference_heading) and len(stripped) <= 140:
        return "section_title"
    if section_key.startswith("reference") or section_key.startswith("bibliograph"):
        # Fail toward translation, not silent retention, for long prose after a
        # bibliography. Real bibliography entries normally carry a year/DOI/URL.
        author_list = re.match(r"^(?:[A-Z][A-Za-z'’-]+\s+){1,3}[A-Z][A-Za-z'’-]+,", stripped)
        citation_evidence = re.search(r"\b(?:19|20)\d{2}\b|doi|https?://|arxiv:", stripped, re.I) or author_list
        if (len(stripped) > 60 and re.search(r"[.!?。！？]$", stripped) and not citation_evidence
                and not re.match(r"^\[\d+\]", stripped)):
            return "body"
        return "reference"
    if re.match(r"^(?:\[\d+\]|\d+\.\s+)?[A-Z][A-Za-z'’-]+,\s+[A-Z]\.", stripped) and (
            "doi" in lower or re.search(r"\b(?:19|20)\d{2}\b", stripped)):
        return "reference"
    # Strong preprint/license markers are metadata only outside references.
    # An ordinary email in body prose is not sufficient evidence for retention.
    if ("arxiv:" in lower or "permission to make digital or hard copies" in lower
            or "provided proper attribution" in lower or "hereby grants permission" in lower):
        return "metadata"
    if re.match(r"^(?:figure|fig\.|table)\s*[\divxlcdm]+", stripped, re.I):
        return "caption"
    if bbox and page_height and bbox[1] > 0.90 * page_height and len(stripped) < 800:
        return "footnote"
    if re.match(r"^(?:copyright|©|this material is based|funded by|acknowledg)", stripped, re.I):
        return "footnote"
    letters = sum(c.isalpha() for c in stripped)
    symbols = sum(c in "=∑∫√±×÷≤≥≈Φθλμ" for c in stripped)
    if len(stripped) < 180 and symbols >= 2 and symbols > letters / 8:
        return "formula"
    return "body"


def merge_continuations(blocks: list[dict]) -> list[dict]:
    """Join explicit typesetting continuations across blocks/columns/pages."""
    merged: list[dict] = []
    for block in blocks:
        if merged:
            previous = merged[-1]
            prev_text = plain_text(previous["text"]).rstrip()
            next_text = plain_text(block["text"]).lstrip()
            lowercase_continuation = bool(re.match(r"^[a-z]", next_text))
            proper_name_continuation = bool(re.match(r"^[A-Z]", next_text)) and bool(re.search(r"[.!?。！？]", prev_text))
            can_join = (previous.get("role") == block.get("role") == "body"
                        and len(prev_text) >= 80
                        and not re.search(r"[.!?。！？][\]})>'’”]*$", prev_text)
                        and (lowercase_continuation or proper_name_continuation))
            if can_join:
                joiner = " "
                if prev_text.endswith("-") and re.match(r"^[a-z]", next_text):
                    # Keep lexical hyphens such as well-known and English-to-German.
                    # A wrap-only hyphen is retained too when no dictionary proves otherwise.
                    joiner = ""
                previous["text"] = previous["text"].rstrip() + joiner + block["text"].lstrip()
                previous["locator"] += "+" + block["locator"].split("/")[-1]
                previous["block_locator"] = previous["locator"]
                previous["page_end"] = block.get("page_end", block.get("page_start"))
                previous["merged_continuation"] = True
                continue
        merged.append(dict(block))
    return merged


def bbox_overlap(a: list[float] | None, b: list[float] | None) -> float:
    if not a or not b:
        return 0.0
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    intersection = ix * iy
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denominator = min(area_a, area_b)
    return intersection / denominator if denominator > 0 else 0.0


def pdf_blocks(data: dict) -> tuple[list[dict], list[dict]]:
    blocks: list[dict] = []
    notes: list[dict] = []
    excluded: list[dict] = []
    occurrences: dict[str, list[dict]] = {}
    for page in data["pages"]:
        for raw in page["blocks"]:
            normalized = re.sub(r"\s+", " ", plain_text(raw["text"])).strip().lower()
            if len(normalized) <= 120:
                occurrences.setdefault(normalized, []).append(raw)
    abstract_y: float | None = None
    if data.get("pages"):
        first_page = data["pages"][0]
        abstract_candidates = [b for b in first_page.get("blocks", [])
                               if re.match(r"^Abstract(?:\s|[:：—–-]|$)", plain_text(b.get("text", "")), re.I)]
        if abstract_candidates:
            abstract_y = min(b["bbox"][1] for b in abstract_candidates)
    section = ""
    seen_references = False
    in_references = False
    seen_on_page: dict[tuple[int, str], list[dict]] = {}
    for page in data["pages"]:
        for raw in page["blocks"]:
            text = markup_scripts(raw["text"])
            normalized = re.sub(r"\s+", " ", plain_text(text)).strip().lower()
            recurrent = occurrences.get(normalized, [])
            recurrent_pages = {r["page"] for r in recurrent}
            positional_header_footer = bool(recurrent) and all(
                r["bbox"][1] < 0.12 * r["page_height"] or r["bbox"][1] > 0.88 * r["page_height"]
                for r in recurrent)
            if len(normalized) <= 120 and len(recurrent_pages) >= 3 and positional_header_footer:
                excluded.append({**raw, "reason": "recurrent_positional_running_header_or_footer",
                                 "pages": sorted(recurrent_pages)})
                continue
            # P1 4.2: page-number and manuscript-watermark noise is not content.
            if re.fullmatch(r"\d+\s*/\s*\d+", normalized):
                excluded.append({**raw, "reason": "running_page_number"})
                continue
            tokens = normalized.split()
            if tokens and all(re.fullmatch(r"[a-z]\d{6,}", t, re.I) for t in tokens):
                excluded.append({**raw, "reason": "manuscript_watermark"})
                continue
            key = (page["page"], normalized)
            duplicate = next((old for old in seen_on_page.get(key, [])
                              if bbox_overlap(old.get("bbox"), raw.get("bbox")) >= 0.5), None)
            if duplicate is not None:
                excluded.append({**raw, "reason": "geometrically_overlapping_duplicate_block",
                                 "duplicate_of": duplicate["locator"]})
                continue
            seen_on_page.setdefault(key, []).append(raw)
            is_front_matter = bool(page["page"] == 1 and abstract_y is not None
                                   and raw.get("bbox") and raw["bbox"][3] <= abstract_y + 1.0
                                   and not re.match(r"^Abstract(?:\s|[:：—–-]|$)", plain_text(text), re.I))
            role = "metadata" if is_front_matter else classify_block(
                text, section, raw.get("bbox"), raw.get("page_height"))
            if role == "section_title":
                section = plain_text(text)
                section_key = re.sub(r"[\s.]+", "", section).lower()
                if section_key.startswith(("reference", "bibliograph")):
                    seen_references = True
                    in_references = True
                elif seen_references:
                    # P0-2: only a new section heading ends bibliography mode.
                    in_references = False
            elif in_references:
                # P0-2: once the References heading is seen, every following
                # non-heading block is bibliography (one-way partition). A body-
                # looking citation must not silently end reference mode.
                role = "reference"
            content_region = "bibliography" if in_references else ("post_reference" if seen_references else "main")
            target_blocks = notes if role == "footnote" else blocks
            target_blocks.append({
                "locator": raw["locator"], "role": role, "section": section,
                "text": text, "printed_page": None, "xml_id": None,
                "page_start": page["page"], "page_end": page["page"],
                "bbox": raw.get("bbox"), "content_region": content_region,
            })
    blocks = merge_continuations(blocks)
    for note in notes:
        note["relocated_to_end"] = True
    blocks.extend(notes)
    return blocks, excluded


def plain_blocks(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig")
    chunks = re.split(r"\n\s*\n", text)
    blocks: list[dict] = []
    section = ""
    seen_references = False
    in_references = False
    for idx, chunk in enumerate(chunks, 1):
        chunk = markup_scripts(re.sub(r"\s+", " ", chunk).strip())
        if not chunk:
            continue
        role = classify_block(chunk, section)
        if role == "section_title":
            section = plain_text(chunk)
            section_key = re.sub(r"[\s.]+", "", section).lower()
            if section_key.startswith(("reference", "bibliograph")):
                seen_references = True
                in_references = True
            elif seen_references:
                in_references = False
        elif in_references:
            # P0-2: keep every non-heading block after References in bibliography.
            role = "reference"
        content_region = "bibliography" if in_references else ("post_reference" if seen_references else "main")
        blocks.append({"locator": f"text:paragraph[{idx}]", "role": role,
                       "section": section, "text": chunk, "printed_page": None,
                       "xml_id": None, "page_start": None, "page_end": None,
                       "content_region": content_region})
    return blocks


def merge_reference_entry_labels(blocks: list[dict]) -> list[dict]:
    """Attach a standalone numeric bibliography label to its citation block."""
    merged: list[dict] = []
    index = 0
    while index < len(blocks):
        block = dict(blocks[index])
        following = blocks[index + 1] if index + 1 < len(blocks) else None
        if (block.get("role") == "reference" and following is not None
                and following.get("role") == "reference"
                and re.fullmatch(r"\d+\.", plain_text(block.get("text", "")).strip())):
            block["text"] = block["text"].rstrip() + " " + following["text"].lstrip()
            block["locator"] += "+" + following["locator"].split("/")[-1]
            block["block_locator"] = block["locator"]
            block["page_end"] = following.get("page_end", following.get("page_start"))
            block["merged_reference_label"] = True
            index += 1
        merged.append(block)
        index += 1
    return merged


def expand_blocks(blocks: list[dict], preserve_retained_blocks: bool = True) -> list[dict]:
    records: list[dict] = []
    paragraph_counter = sentence_counter = 0
    for block in merge_reference_entry_labels(blocks):
        text = block["text"].strip()
        if not text:
            continue
        paragraph_counter += 1
        # Separate an attached Abstract heading without guessing arbitrary titles.
        abstract_match = re.match(r"^(?:<i>)?Abstract(?:</i>)?(?:\s*[:：—–-]\s*|\s+)", text, re.I)
        if abstract_match:
            heading = dict(block, text="Abstract", role="section_title", locator=block["locator"] + "/heading")
            sentences = [heading]
            text = text[abstract_match.end():]
        else:
            sentences = []
        role = block.get("role", "body")
        keep_whole = role in {"metadata", "running_header"} or (preserve_retained_blocks and role == "reference")
        if role == "reference" and preserve_retained_blocks:
            # P0-2: split a multi-entry bibliography run into numbered entries so
            # each citation keeps its own locator instead of one opaque blob.
            entry_spans = list(re.finditer(r"(?m)^\s*\d+\.\s*", text))
            if len(entry_spans) >= 2:
                pieces = []
                for i, m in enumerate(entry_spans):
                    end = entry_spans[i + 1].start() if i + 1 < len(entry_spans) else len(text)
                    piece = text[m.start():end].strip()
                    if piece:
                        pieces.append(piece)
            else:
                pieces = [text]
        else:
            pieces = [text] if keep_whole else (sentence_spans(text) or [text])
        for piece in pieces:
            fragments = [(piece, False)] if keep_whole else split_long_text(piece)
            for fragment, forced in fragments:
                sentence_counter += 1
                locator = block["locator"]
                if len(pieces) > 1 or forced or len(fragment) != len(piece):
                    locator += f"/unit[{len([r for r in records if r.get('block_locator') == block['locator']]) + 1}]"
                record = {
                    "id": f"S{sentence_counter:06d}",
                    "paragraph_id": f"P{paragraph_counter:05d}",
                    "sentence_id": f"S{sentence_counter:06d}",
                    "block_locator": block["locator"],
                    "locator": locator,
                    "xml_locator": locator if not locator.startswith("pdf:") else None,
                    "page_start": block.get("page_start"),
                    "page_end": block.get("page_end"),
                    "printed_page": block.get("printed_page"),
                    "section": block.get("section", ""),
                    "role": block.get("role", "body"),
                    "content_region": block.get("content_region"),
                    "source_text": fragment,
                    "xml_id": block.get("xml_id"),
                    "requires_manual_segmentation": forced or (len(fragment) > LONG_RECORD_CHARS and not keep_whole),
                    "subsentence_count": 1 if keep_whole else (len(sentence_spans(fragment)) if len(fragment) > LONG_RECORD_CHARS else 1),
                }
                records.append(record)
        for heading in sentences:
            sentence_counter += 1
            records.insert(len(records) - sum(1 for r in records if r.get("block_locator") == block["locator"]), {
                "id": f"S{sentence_counter:06d}", "paragraph_id": f"P{paragraph_counter:05d}",
                "sentence_id": f"S{sentence_counter:06d}", "block_locator": heading["locator"],
                "locator": heading["locator"], "xml_locator": heading["locator"],
                "page_start": heading.get("page_start"), "page_end": heading.get("page_end"),
                "printed_page": None, "section": "Abstract", "role": "section_title",
                "content_region": block.get("content_region"),
                "source_text": "Abstract", "xml_id": None,
                "requires_manual_segmentation": False, "subsentence_count": 1,
            })
    # Re-number after any inserted heading so IDs always follow reading order.
    for idx, record in enumerate(records, 1):
        record["id"] = record["sentence_id"] = f"S{idx:06d}"
        if record.get("requires_manual_segmentation"):
            record["subsentence_units"] = source_units(record)
            record["subsentence_count"] = len(record["subsentence_units"])
    return records


def source_units(record: dict) -> list[dict]:
    """Return stable, source-derived unit IDs for long-record coverage checks."""
    if record.get("subsentence_units"):
        return record["subsentence_units"]
    text = record.get("source_text", "")
    pieces = sentence_spans(text) if (record.get("requires_manual_segmentation") or len(text) > LONG_RECORD_CHARS) else [text]
    pieces = pieces or [text]
    return [{"unit_id": f"{record['id']}:U{idx:02d}", "source_text": piece}
            for idx, piece in enumerate(pieces, 1)]


def scope_data(argument: str | None, case: dict | None = None) -> dict | None:
    candidate = argument
    if candidate is None and case:
        contract = case.get("output_contract") or {}
        for obj in (case, contract, case.get("input") or {}):
            if isinstance(obj, dict):
                for key in ("scope", "translation_scope", "selectors", "requested_scope"):
                    if obj.get(key) not in (None, "", [], {}):
                        candidate = obj[key]
                        break
                if candidate is not None:
                    break
    if candidate in (None, "", [], {}):
        return None
    data: dict = {"selectors": [], "expected_sentence_ids": [],
                  "coverage_basis": "resolved_structural_selectors_not_independent_sentence_oracle",
                  "source": "cli"}
    if isinstance(candidate, dict):
        selectors = candidate.get("selectors") or candidate.get("scope") or candidate.get("locators") or []
        if isinstance(selectors, str):
            selectors = [selectors]
        data.update(candidate)
        data["selectors"] = list(selectors)
        data["expected_sentence_ids"] = list(candidate.get("expected_sentence_ids") or candidate.get("sentence_ids") or [])
        if data["expected_sentence_ids"] and not candidate.get("coverage_basis"):
            data["coverage_basis"] = "external_expected_sentence_ids"
        return data
    if isinstance(candidate, list):
        data["selectors"] = [str(x) for x in candidate]
        return data
    candidate = str(candidate)
    possible = Path(candidate)
    if possible.exists() and possible.is_file():
        if possible.suffix.lower() == ".json":
            loaded = read_json(possible)
            result = scope_data(loaded)
            result["source"] = str(possible)
            return result
        lines = [line.strip() for line in possible.read_text(encoding="utf-8-sig").splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
        data["selectors"] = lines
        data["source"] = str(possible)
        return data
    tokens = [t.strip() for t in candidate.split(",") if t.strip()]
    selectors: list[str] = []
    for token in tokens:
        if token.startswith(("fig:", "table:", "table-wrap:")) and re.search(r"[,]", token):
            selectors.append(token)
        else:
            selectors.append(token)
    # fig:g001,g002 naturally arrives as three tokens; merge continuation IDs.
    merged: list[str] = []
    for token in selectors:
        if merged and re.match(r"^[A-Za-z0-9_.-]+$", token) and merged[-1].startswith(("fig:", "table:", "table-wrap:")) and not token.startswith(("fig:", "table:", "locator:", "role:", "id:", "page:")):
            merged[-1] += "," + token
        else:
            merged.append(token)
    data["selectors"] = merged
    return data


def fig_suffix(value: str | None) -> str:
    if not value:
        return ""
    hyphen = re.search(r"-((?:g|t|fig|table)\d+)$", value, re.I)
    if hyphen:
        return hyphen.group(1).lower()
    return value.rsplit(".", 1)[-1].lower()


def matches_scope(record: dict, selector: str) -> bool:
    selector = selector.strip()
    if not selector:
        return False
    locator = record.get("locator") or ""
    block_locator = record.get("block_locator") or ""
    if selector.startswith(("fig:", "table:", "table-wrap:")):
        prefix, ids = selector.split(":", 1)
        normalized_prefix = "table-wrap" if prefix == "table" else prefix
        wanted = {x.strip().lower() for x in ids.split(",") if x.strip()}
        actual = (record.get("xml_id") or "").lower()
        locator_id = locator.split("/", 1)[0].split(":", 1)[-1].lower() if ":" in locator.split("/", 1)[0] else ""
        return locator.startswith(normalized_prefix + ":") and (actual in wanted or locator_id in wanted)
    if selector.startswith("locator:"):
        wanted = selector.split(":", 1)[1]
        return locator == wanted or locator.startswith(wanted.rstrip("/") + "/") or block_locator == wanted
    if selector.startswith("id:"):
        return record["id"] in {x.strip() for x in selector[3:].split(",")}
    if selector.startswith("role:"):
        wanted = selector[5:].lower()
        actual_role = record.get("role", "").lower()
        return actual_role in {"caption", "caption_title"} if wanted == "caption" else actual_role == wanted
    if selector.startswith("page:"):
        wanted = selector[5:]
        if "-" in wanted:
            start, end = map(int, wanted.split("-", 1))
            return record.get("page_start") is not None and start <= record["page_start"] <= end
        return record.get("page_start") == int(wanted)
    if selector.startswith("section:"):
        return selector[8:].lower() in record.get("section", "").lower()
    if "/" in selector:
        return locator == selector or locator.startswith(selector.rstrip("/") + "/")
    return (record.get("xml_id") or "").lower() == selector.lower()


def resolve_scope_aliases(records: list[dict], selectors: list[str]) -> list[str]:
    """Resolve short figure/table aliases only when unique in the whole document."""
    xml_ids = sorted({r.get("xml_id") for r in records if r.get("xml_id")})
    resolved: list[str] = []
    for selector in selectors:
        if selector.startswith(("fig:", "table:", "table-wrap:")):
            prefix, raw_ids = selector.split(":", 1)
            for wanted in (x.strip() for x in raw_ids.split(",")):
                if not wanted:
                    continue
                exact = [x for x in xml_ids if x.lower() == wanted.lower()]
                candidates = exact or [x for x in xml_ids if fig_suffix(x) == fig_suffix(wanted)]
                if len(candidates) != 1:
                    raise ValueError(f"scope alias {selector!r} is ambiguous or unknown; candidates={candidates}")
                resolved.append(f"{prefix}:{candidates[0]}")
        elif ":" not in selector and "/" not in selector and re.fullmatch(r"[A-Za-z0-9_.-]+", selector):
            exact = [x for x in xml_ids if x.lower() == selector.lower()]
            candidates = exact or [x for x in xml_ids if fig_suffix(x) == fig_suffix(selector)]
            if len(candidates) > 1:
                raise ValueError(f"scope alias {selector!r} is ambiguous; candidates={candidates}")
            if candidates:
                match = next(r for r in records if r.get("xml_id") == candidates[0])
                prefix = (match.get("locator") or "").split(":", 1)[0]
                if prefix not in {"fig", "table-wrap"}:
                    prefix = "table-wrap" if fig_suffix(candidates[0]).startswith("t") else "fig"
                resolved.append(f"{prefix}:{candidates[0]}")
            else:
                resolved.append(selector)
        else:
            resolved.append(selector)
    return resolved


def select_scope(records: list[dict], scope: dict | None) -> tuple[list[dict], list[dict], dict | None]:
    if not scope:
        return records, [], None
    expected_external = list(scope.get("expected_sentence_ids") or [])
    if len(expected_external) != len(set(expected_external)):
        raise ValueError("scope expected_sentence_ids must be unique")
    selectors = resolve_scope_aliases(records, list(scope.get("selectors") or []))
    if expected_external and not selectors:
        chosen = [r for r in records if r["id"] in set(expected_external)]
    else:
        chosen = [r for r in records if any(matches_scope(r, s) for s in selectors)]
        if expected_external:
            chosen = [r for r in chosen if r["id"] in set(expected_external)]
    chosen_ids = {r["id"] for r in chosen}
    excluded = [r["id"] for r in records if r["id"] not in chosen_ids]
    manifest = dict(scope)
    manifest.update({
        "requested_selectors": list(scope.get("selectors") or []),
        "resolved_selectors": selectors,
        "resolved_sentence_ids": [r["id"] for r in chosen],
        "expected_sentence_ids": expected_external or [r["id"] for r in chosen],
        "resolved_locators": sorted({r["locator"] for r in chosen}),
        "out_of_scope_sentence_ids": excluded,
        "total_extracted_sentence_count": len(records),
        "in_scope_sentence_count": len(chosen),
        "coverage_is_independent_contract": scope.get("coverage_basis") == "external_expected_sentence_ids",
    })
    return chosen, excluded, manifest


def resolve_audit_scope(source: dict, argument: str | None) -> dict | None:
    if not argument:
        return source.get("scope_manifest")
    raw = read_json(argument) if Path(argument).exists() and str(argument).lower().endswith(".json") else scope_data(argument)
    if not isinstance(raw, dict):
        raise ValueError("audit scope must be a selector string or JSON scope object")
    _, _, manifest = select_scope(source["sentences"], raw)
    return manifest


def read_glossary(path: str | Path) -> dict:
    source = Path(path)
    terms: list[dict] = []
    if source.suffix.lower() == ".json":
        data = read_json(source)
        raw_terms = data.get("terms", data) if isinstance(data, dict) else data
        if isinstance(raw_terms, dict):
            raw_terms = [{"source": k, "target": v} for k, v in raw_terms.items()]
        for index, raw in enumerate(raw_terms, 1):
            term = normalize_term(raw)
            if not term["source"] or not term["target"]:
                raise ValueError(f"glossary JSON entry {index} is missing source or target")
            terms.append(term)
    else:
        with open(source, encoding="utf-8-sig", newline="") as handle:
            for row_number, raw in enumerate(csv.DictReader(handle), 2):
                lower = {str(k).strip().lower(): (v or "").strip() for k, v in raw.items() if k}
                aliases = re.split(r"[|;]", lower.get("aliases", "")) if lower.get("aliases") else []
                term = normalize_term({
                    "source": lower.get("source") or lower.get("english") or lower.get("term"),
                    "target": lower.get("target") or lower.get("chinese") or lower.get("translation"),
                    "aliases": aliases,
                    "forbidden_target": re.split(r"[|;]", lower.get("forbidden_target", "")) if lower.get("forbidden_target") else [],
                })
                if not term["source"] or not term["target"]:
                    raise ValueError(f"glossary CSV row {row_number} is missing source or target")
                terms.append(term)
    if not terms:
        raise ValueError(f"glossary contains no usable source/target rows: {source}")
    return {"version": 1, "status": "locked", "origin": "external_glossary",
            "glossary_source": str(source), "glossary_sha256": sha256_file(source), "terms": terms}


def normalize_term(raw: dict) -> dict:
    aliases = raw.get("aliases") or []
    if isinstance(aliases, str):
        aliases = re.split(r"[|;]", aliases)
    forbidden = raw.get("forbidden_target") or raw.get("forbidden_targets") or []
    if isinstance(forbidden, str):
        forbidden = re.split(r"[|;]", forbidden)
    return {"source": (raw.get("source") or raw.get("english") or "").strip(),
            "target": (raw.get("target") or raw.get("chinese") or "").strip(),
            "aliases": [a.strip() for a in aliases if a and a.strip()],
            "forbidden_target": [a.strip() for a in forbidden if a and a.strip()],
            "source_evidence": raw.get("source_evidence") or [],
            "note": raw.get("note") or raw.get("rationale") or ""}


def load_terminology(path: str | Path) -> dict:
    data = read_json(path)
    if data.get("status") != "locked":
        raise ValueError("terminology.json is not locked; set status='locked' only after reviewing every entry")
    terms = data.get("terms")
    if not isinstance(terms, list):
        raise ValueError("terminology.json terms must be a list")
    if not terms and data.get("allow_empty") is not True:
        raise ValueError("terminology.json is empty; add reviewed terms or explicitly set allow_empty=true when the document genuinely needs none")
    data["terms"] = [normalize_term(t) for t in terms]
    return data


def term_pattern(phrase: str) -> re.Pattern:
    words = phrase.strip().split()
    if not words:
        return re.compile(r"(?!x)x")
    parts = [re.escape(w) for w in words]
    last = words[-1]
    if re.search(r"[A-Za-z]$", last):
        if re.search(r"[^aeiou]y$", last, re.I):
            parts[-1] = re.escape(last[:-1]) + "(?:y|ies)"
        elif re.search(r"(?:s|x|z|ch|sh)$", last, re.I):
            parts[-1] = re.escape(last) + "(?:es)?"
        else:
            parts[-1] = re.escape(last) + "(?:s)?"
    body = r"[\s-]+".join(parts)
    return re.compile(r"(?<![A-Za-z])" + body + r"(?![A-Za-z])", re.I)


def batch_plan(records: list[dict], work: Path, max_chars: int,
               budget: int, deadline: int, throughput_threshold: float = 30.0) -> list[dict]:
    batches: list[dict] = []
    current: list[dict] = []
    chars = 0
    for record in records:
        source_chars = len(record["source_text"])
        if current and chars + source_chars > max_chars:
            batches.append(current)
            current, chars = [], 0
        current.append(record)
        chars += source_chars
    if current:
        batches.append(current)
    plans = []
    for idx, rows in enumerate(batches, 1):
        batch_id = f"B{idx:04d}"
        plan = {"batch_id": batch_id, "sentence_ids": [r["id"] for r in rows],
                "sentence_count": len(rows), "source_chars": sum(len(r["source_text"]) for r in rows),
                "status": "pending"}
        plans.append(plan)
        write_json(work / "batches" / f"{batch_id}.json",
                   {"batch_id": batch_id, "sentences": rows, "instructions": {
                       "required": "Return exactly these sentence_ids; preserve sub/sup/xref and review every record.",
                       "status_values": ["translated", "uncertain", "untranslated", "retained_source"],
                       "uncertainty_rule": "uncertain/untranslated require a nonempty uncertainty object.",
                       "long_record_rule": "requires_manual_segmentation=true requires exact source_unit_id/target_unit entries for every subsentence_units item; unknown or duplicate IDs fail."}})
    estimated_requests = 2 * len(plans) + 8
    source_chars = sum(len(r["source_text"]) for r in records)
    estimated_chinese_chars = math.ceil(source_chars * 0.65)
    required_chars_per_second = round(estimated_chinese_chars / deadline, 2) if deadline else None
    request_budget_warning = estimated_requests > budget
    throughput_budget_warning = bool(required_chars_per_second is not None
                                     and required_chars_per_second > throughput_threshold)
    write_json(work / "batch_plan.json", {
        "version": VERSION, "batches": plans, "batch_count": len(plans),
        "max_source_chars_per_batch": max_chars,
        "estimated_min_model_requests": estimated_requests,
        "model_request_budget": budget, "deadline_seconds": deadline,
        "estimated_chinese_output_chars": estimated_chinese_chars,
        "estimated_required_chinese_chars_per_second": required_chars_per_second,
        "throughput_threshold_chars_per_second": throughput_threshold,
        "request_budget_warning": request_budget_warning,
        "throughput_budget_warning": throughput_budget_warning,
        "budget_warning": request_budget_warning or throughput_budget_warning,
        "budget_reasons": ([name for name, active in (("model_requests", request_budget_warning),
                                                       ("chinese_output_throughput", throughput_budget_warning)) if active]),
        "estimate_note": "Planning estimates only, not measured runtime. If over budget, use the task's scope; never silently drop required sentences.",
        "state_file": "translator_state.json"})
    write_json(work / "translator_state.json", {"version": VERSION, "status": "in_progress",
               "completed_batch_ids": [], "pending_batch_ids": [p["batch_id"] for p in plans],
               "updated_at": datetime.now(timezone.utc).isoformat()})
    return plans


def output_contract_from_case(case: dict | None) -> tuple[dict, list[str]]:
    if not case:
        return {}, []
    contract = case.get("output_contract")
    if isinstance(contract, dict):
        is_schema = any(key in contract for key in ("$schema", "type", "properties", "required"))
        if is_schema:
            # JSON Schema's default is no required properties. An explicit empty
            # required list must not be mistaken for a shorthand exemplar.
            required = list(contract.get("required") or [])
        else:
            required = [k for k in contract if not k.startswith("$") and k not in {"description", "title"}]
        return contract, required
    if isinstance(contract, list):
        return {"required_fields": contract}, list(contract)
    if isinstance(contract, str):
        return {"contract_text": contract}, []
    return {}, []


def source_hash_entries(source: dict) -> list[dict]:
    entries = []
    if source.get("source_file"):
        entries.append({"role": "source_document", "path": source["source_file"],
                        "sha256": source.get("source_sha256")})
    return entries


def build_result(source: dict, translations: list[dict], terminology: dict,
                 review: dict | None, case: dict | None, audit: dict | None,
                 scope: dict | None, overrides: dict | None = None) -> tuple[dict, list[str]]:
    contract, required = output_contract_from_case(case)
    by_id = {r["id"]: r for r in source["sentences"]}
    expected = list((scope or {}).get("expected_sentence_ids") or by_id)
    translation_rows = []
    for sid in expected:
        if sid not in by_id:
            continue
        src = by_id[sid]
        tr = next((r for r in translations if r["sentence_id"] == sid), {})
        row = {
            "sentence_id": sid, "paragraph_id": src.get("paragraph_id"),
            "locator": src.get("locator"), "section": src.get("section"),
            "source_text": src.get("source_text"),
            "target_text": (tr.get("target_text") or (src.get("source_text") if tr.get("status") == "retained_source" else "")),
            "status": tr.get("status", "untranslated"),
        }
        for key in ("xml_locator", "page_start", "page_end", "printed_page"):
            if src.get(key) is not None:
                row[key] = src[key]
        if tr.get("uncertainty") is not None:
            row["uncertainty"] = tr["uncertainty"]
        translation_rows.append(row)
    ready = bool(audit and audit.get("summary", {}).get("ready_to_finalize"))
    uncertainty_rows = [{"kind": "sentence", "sentence_id": r["sentence_id"],
                         "uncertainty": r.get("uncertainty")}
                        for r in translations if r.get("status") in {"uncertain", "untranslated"}]
    # Resolving an image-table warning permits finalization; it does not turn
    # image pixels into verified cell text. Keep the disclosure and its evidence
    # in the formal result instead of leaving only an aggregate warning count.
    for item in (audit or {}).get("issues", []):
        if item.get("code") != "table_body_is_image":
            continue
        disclosure = {"kind": "table_disclosure", "sentence_id": None,
                      "code": item["code"], "issue_id": item["issue_id"],
                      "status": item["status"], "detail": item["detail"]}
        if item.get("resolution"):
            disclosure["resolution"] = item["resolution"]
        uncertainty_rows.append(disclosure)
    values = {
        "case_id": (case or {}).get("case_id") or (case or {}).get("id"),
        "status": "complete" if ready else "partial",
        "scope": scope or {"coverage_basis": "self_extracted_not_contractual"},
        "translations": translation_rows,
        "terminology": terminology,
        "uncertainties": uncertainty_rows,
        "human_review": review or {},
        "sources": source_hash_entries(source),
        "audit_summary": (audit or {}).get("summary", {}),
        "result_path": "bilingual.md",
        "paper_title": source.get("article_metadata", {}).get("title"),
        "source_document": source.get("source_file"),
        "source_sha256": source.get("source_sha256"),
        "coverage": (audit or {}).get("summary", {}).get("in_scope_coverage"),
    }
    # Compatibility aliases are emitted only when the actual output contract
    # explicitly requires them. Default results contain one copy of each large
    # object instead of translation/sentences and audit/audit_summary duplicates.
    legacy = {
        "translation": translation_rows, "sentences": translation_rows,
        "glossary": terminology, "review": review or {},
        "audit": (audit or {}).get("summary", {}),
        "statistics": (audit or {}).get("summary", {}),
        "bilingual_path": "bilingual.md", "translation_file": "bilingual.md",
        "bilingual_file": "bilingual.md",
        "title": source.get("article_metadata", {}).get("title"),
    }
    if overrides:
        reserved = sorted((set(values) | set(legacy)).intersection(overrides))
        if reserved:
            raise ValueError(f"--values may supply only unknown contract-specific fields; generated fields are reserved: {reserved}")
        values.update(overrides)
    available = {**legacy, **values}
    unresolved = [key for key in required if key not in available or available[key] is None]
    result = dict(values)
    # JSON-schema output contracts retain their original property names. Unknown
    # required properties remain null and are reported; they are never fabricated.
    for key in required:
        if key not in result:
            result[key] = available.get(key)
    result["unresolved_contract_fields"] = unresolved
    result["output_contract_fields_retained"] = required
    result["generator"] = {"name": "paper2cn-evidence/littrans.py", "version": VERSION}
    return result, unresolved


def extract_dates(text: str) -> tuple[list[tuple[int, int, int]], str]:
    dates: list[tuple[int, int, int]] = []
    patterns = [
        (re.compile(rf"\b({MONTH_PATTERN})\s+(\d{{1,2}})(?:,)?\s+((?:19|20)\d{{2}})\b", re.I), "mdy"),
        (re.compile(rf"\b(\d{{1,2}})\s+({MONTH_PATTERN})(?:,)?\s+((?:19|20)\d{{2}})\b", re.I), "dmy"),
        (re.compile(r"\b((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})\b"), "iso"),
        (re.compile(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?"), "iso"),
    ]
    for pattern, kind in patterns:
        def replace(match: re.Match) -> str:
            groups = match.groups()
            try:
                if kind == "mdy":
                    month_name, day, year = groups
                    month_key = month_name.rstrip(".").lower()
                    month = next((num for name, num in MONTHS.items() if name.startswith(month_key)), None)
                    if month is None:
                        return match.group(0)
                elif kind == "dmy":
                    day, month_name, year = groups
                    month_key = month_name.rstrip(".").lower()
                    month = next((num for name, num in MONTHS.items() if name.startswith(month_key)), None)
                    if month is None:
                        return match.group(0)
                else:
                    year, month, day = groups
                dates.append((int(year), int(month), int(day)))
            except (KeyError, ValueError):
                return match.group(0)
            return " ⟪DATE⟫ "
        text = pattern.sub(replace, text)
    return dates, text


NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])([+\-−]?)"
    r"(\d{1,3}(?:,\d{3})+|\d{1,3}(?: \d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?"
    r"(st|nd|rd|th)?([kK])?(?![A-Za-z0-9_]|\.\d)", re.I)
SCALE_UNITS = {"billion": Decimal("1000000000"), "million": Decimal("1000000"),
               "thousand": Decimal("1000"), "亿": Decimal("100000000"),
               "万": Decimal("10000"), "千": Decimal("1000")}
WORD_VALUES = {name: Decimal(value) for name, value in {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}.items()}
ORDINAL_VALUES = {name: Decimal(value) for name, value in {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
    "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14,
    "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
    "nineteenth": 19, "twentieth": 20, "thirtieth": 30, "fortieth": 40,
    "fiftieth": 50, "sixtieth": 60, "seventieth": 70, "eightieth": 80,
    "ninetieth": 90, "hundredth": 100, "thousandth": 1000,
}.items()}
WORD_TOKEN = r"(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|billion|and|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|thirteenth|fourteenth|fifteenth|sixteenth|seventeenth|eighteenth|nineteenth|twentieth|thirtieth|fortieth|fiftieth|sixtieth|seventieth|eightieth|ninetieth|hundredth|thousandth)"
NUMBER_WORD_RE = re.compile(r"(?<![A-Za-z])([+\-−]?)\b(" + WORD_TOKEN + r")(?:[\s-]+(" + WORD_TOKEN + r"))*\b", re.I)
CHINESE_NUMBER_RE = re.compile(r"(第)?([零〇一二两三四五六七八九十百千万亿]+)")
CHINESE_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
                  "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
CHINESE_SMALL_UNITS = {"十": 10, "百": 100, "千": 1000}


def parse_english_number(match: re.Match) -> tuple[Decimal, bool] | None:
    tokens = re.findall(WORD_TOKEN, match.group(0), re.I)
    if not tokens:
        return None
    # Hyphenated compounds such as one-per-read are not quantities. Genuine
    # compounds such as twenty-one are consumed as part of the same match.
    if "-" in match.group(0) and any(t.lower() in ORDINAL_VALUES for t in tokens[1:]):
        return None
    total = Decimal(0)
    current = Decimal(0)
    seen = False
    ordinal = False
    cardinal_positions = [index for index, token in enumerate(tokens) if token.lower() in WORD_VALUES]
    for index, token in enumerate(tokens):
        word = token.lower()
        if word == "and":
            continue
        if word in WORD_VALUES:
            current += WORD_VALUES[word]
            seen = True
        elif word in ORDINAL_VALUES:
            # "the first two layers" means two layers, not three. An ordinal
            # followed by a cardinal is a determiner, not a rank.
            if any(position > index for position in cardinal_positions):
                seen = True
                continue
            current += ORDINAL_VALUES[word]
            ordinal = True
            seen = True
        elif word == "hundred":
            current = (current or Decimal(1)) * 100
            seen = True
        elif word in {"thousand", "million", "billion"}:
            total += (current or Decimal(1)) * SCALE_UNITS[word]
            current = Decimal(0)
            seen = True
    if not seen:
        return None
    if match.group(1) in {"-", "−"}:
        total, current = -total, -current
    return total + current, ordinal


def parse_chinese_number(raw: str) -> Decimal | None:
    total = Decimal(0)
    section = Decimal(0)
    number: Decimal | None = None
    seen = False
    for char in raw:
        if char in CHINESE_DIGITS:
            number = Decimal(CHINESE_DIGITS[char])
            seen = True
        elif char in CHINESE_SMALL_UNITS:
            section += (number if number is not None else Decimal(1)) * CHINESE_SMALL_UNITS[char]
            number = None
            seen = True
        elif char in {"万", "亿"}:
            section += number or Decimal(0)
            total += (section or Decimal(1)) * SCALE_UNITS[char]
            section = Decimal(0)
            number = None
            seen = True
    return total + section + (number or Decimal(0)) if seen else None


def unit_and_marker(tail: str) -> tuple[str, str]:
    marker = ""
    marker_match = re.match(r"\s*-?\s*(×|x|%|％|倍|fold)(?![A-Za-z])", tail, re.I)
    if marker_match:
        marker = marker_match.group(1).lower()
        if marker in {"x", "倍", "fold"}:
            marker = "×"
        if marker == "％":
            marker = "%"
        tail = tail[marker_match.end():]
    if marker:
        return marker, marker
    tail = re.sub(r"^\s*个\s*", "", tail)
    patterns = [
        (r"(?:°\s*C|℃|degrees?\s+Celsius|摄氏度)", "degC"),
        (r"m\s*(?:\^?\s*2|²)(?![A-Za-z0-9])", "m2"),
        (r"(?:块|张|个)?\s*GPUs?\b", "gpu"),
        (r"(?:days?|天)(?![A-Za-z])", "day"),
        (r"(?:hours?|小时)(?![A-Za-z])", "hour"),
        (r"(?:minutes?|分钟)(?![A-Za-z])", "minute"),
        (r"(?:seconds?|秒)(?![A-Za-z])", "second"),
        (r"(?:steps?|步)(?![A-Za-z])", "step"),
        (r"(?:rounds?|轮)(?![A-Za-z])", "round"),
        (r"(?:tokens?|词元)(?![A-Za-z])", "token"),
        (r"(?:layers?|层)(?![A-Za-z])", "layer"),
        (r"(?:parameters?|参数)(?![A-Za-z])", "parameter"),
        (r"(?:samples?|样本)(?![A-Za-z])", "sample"),
        (r"BLEU\b", "bleu"),
        (r"([KMGT]?B)\b", "byte"),
        (r"(?:km|cm|mm|m)\b", "length"),
    ]
    for pattern, canonical in patterns:
        match = re.match(r"\s*" + pattern, tail, re.I)
        if match:
            if canonical == "byte":
                return match.group(1).upper(), ""
            if canonical == "length":
                return match.group(0).strip().lower(), ""
            return canonical, ""
    # Permit one or two descriptive words between a quantity and its unit, as
    # in "three consecutive rounds". Numeric tokens cannot occur in this gap,
    # so a later unrelated measurement is not captured across another number.
    for pattern, canonical in patterns:
        match = re.match(r"\s+(?:[A-Za-z-]+\s+){1,2}" + pattern, tail, re.I)
        if match:
            if canonical == "byte":
                return match.group(1).upper(), ""
            if canonical == "length":
                return match.group(0).strip().split()[-1].lower(), ""
            return canonical, ""
    return "", ""


def extract_numbers(text: str) -> tuple[list[dict], list[tuple[int, int, int]]]:
    dates, text = extract_dates(text)
    text = URL_RE.sub(" ", text)
    text = re.sub(r"(?<=\d)\s*[-–—]\s*(?=\d)", " to ", text)
    # Do not interpret Chinese fraction components as independent integers.
    text = re.sub(r"[零〇一二两三四五六七八九十百千万亿]+分之[零〇一二两三四五六七八九十百千万亿]+", " ", text)
    rows: list[dict] = []
    occupied: list[tuple[int, int]] = []

    def append_row(value: Decimal, raw: str, position: int, tail: str,
                   ordinal: bool = False, scale: Decimal = Decimal(1), scale_name: str = "") -> None:
        scale_match = re.match(r"\s*(billion|million|thousand|亿|万|千)(?![A-Za-z])", tail, re.I)
        if scale_match:
            scale_name = scale_match.group(1).lower()
            scale = SCALE_UNITS[scale_name]
            tail = tail[scale_match.end():]
        unit, marker = unit_and_marker(tail[:32])
        rows.append({"value": value * scale, "raw": raw, "scale": scale_name,
                     "marker": marker, "unit": unit, "ordinal": ordinal,
                     "position": position})

    for match in NUMBER_RE.finditer(text):
        raw_number = match.group(0)[len(match.group(1)):]
        if match.group(3):
            raw_number = raw_number[:-len(match.group(3))]
        if match.group(4):
            raw_number = raw_number[:-1]
        try:
            value = Decimal(raw_number.replace(",", "").replace(" ", ""))
            if match.group(1) in {"-", "−"}:
                value = -value
            if match.group(4):
                value *= 1000
        except InvalidOperation:
            continue
        append_row(value, match.group(0), match.start(), text[match.end():match.end() + 48],
                   bool(match.group(3)) or bool(re.search(r"第\s*$", text[:match.start()])))
        occupied.append(match.span())
    for match in NUMBER_WORD_RE.finditer(text):
        if any(not (match.end() <= start or match.start() >= end) for start, end in occupied):
            continue
        if re.search(r"\d(?:\.\d+)?\s+$", text[max(0, match.start() - 20):match.start()]):
            continue  # scale word already consumed with the preceding Arabic number
        parsed = parse_english_number(match)
        if parsed is None:
            continue
        # A number word directly before a nonnumeric hyphen compound is usually
        # a modifier (one-per-read), not a countable quantity.
        following = text[match.end():]
        if following.startswith("-") and not re.match(r"-" + WORD_TOKEN + r"\b", following, re.I):
            continue
        value, ordinal = parsed
        eligibility_tail = following
        scale_prefix = re.match(r"\s*(?:billion|million|thousand)(?![A-Za-z])", eligibility_tail, re.I)
        if scale_prefix:
            eligibility_tail = eligibility_tail[scale_prefix.end():]
        unit, marker = unit_and_marker(eligibility_tail[:32])
        tokens = re.findall(WORD_TOKEN, match.group(0), re.I)
        if len(tokens) == 1 and not ordinal and not unit and not marker:
            continue  # bare "one/two" is often an article-like discourse cue
        if len(tokens) == 1 and ordinal:
            # Discourse/adverbial ordinals ("First, ...", "are first
            # constrained") are not counts. Keep a bare ordinal only when a
            # determiner introduces it ("the first round").
            before = text[max(0, match.start() - 48):match.start()]
            if not re.search(
                    r"\b(?:the|a|an|this|that|these|those|its|their|our|my|his|her|each|every|another)"
                    r"\s+(?:(?:very|quite|rather|also|only|just)\s+)?$", before, re.I):
                continue
        append_row(value, match.group(0), match.start(), text[match.end():match.end() + 48], ordinal)
        occupied.append(match.span())
    for match in CHINESE_NUMBER_RE.finditer(text):
        if any(not (match.end() <= start or match.start() >= end) for start, end in occupied):
            continue
        if re.search(r"\d(?:\.\d+)?\s*$", text[max(0, match.start() - 20):match.start()]):
            continue  # 亿/万/千 already consumed with the preceding Arabic number
        raw = match.group(2)
        before = text[match.start() - 1] if match.start() else ""
        # A scale character inside the numeral (十分, 成千上万) is not a count.
        # Only an ordinal prefix or a following measure word makes it one, which
        # mirrors the treatment of bare English number words.
        following = text[match.end():match.end() + 48]
        unit, marker = unit_and_marker(following[:32])
        if not (match.group(1) or unit or marker):
            continue
        if before in {"每", "各", "进"} or (raw == "一" and before in {"下", "上", "同", "这", "那"}):
            continue
        # P0-3: "第一阶段/第二类/第三步" is an ordinal label, not a counted
        # quantity; a bare "一" with no Arabic digit anywhere in the sentence is
        # a discourse measure word (一分钟), not a checkable numeral.
        if match.group(1) and raw in {"一", "二", "三", "四", "五", "六", "七", "八", "九", "十"} \
                and re.match(r"[阶部层类种步]", following[:1]):
            continue
        if raw == "一" and not marker and not re.search(r"\d", text):
            continue
        value = parse_chinese_number(raw)
        if value is not None:
            append_row(value, match.group(0), match.start(), text[match.end():match.end() + 48],
                       bool(match.group(1)))
    rows.sort(key=lambda row: row["position"])
    return rows, dates


def number_issue(source: str, target: str) -> dict | None:
    src, src_dates = extract_numbers(plain_text(source))
    tgt, tgt_dates = extract_numbers(plain_text(target))
    if Counter(src_dates) != Counter(tgt_dates):
        return {"code": "date_delta", "severity": "error",
                "detail": f"source_dates={src_dates}; target_dates={tgt_dates}"}
    # P0-3: with no source-side number at all, a target-side number is almost
    # always a discourse ordinal or measure word (第一阶段, 一分钟), not an
    # inserted quantity, so a hard block would punish correct translations.
    if not src and not src_dates:
        return None
    src_values = [(r["value"], r["ordinal"]) for r in src]
    tgt_values = [(r["value"], r["ordinal"]) for r in tgt]
    if Counter(src_values) != Counter(tgt_values):
        # Hard-error only on Arabic digits, which are an unambiguous quantity.
        # English/Chinese number words (ordinals, measure words) are too noisy
        # for a hard block; their mismatch becomes a waivable warning instead.
        src_arabic = [(r["value"], r["ordinal"]) for r in src if re.search(r"\d", r["raw"])]
        tgt_arabic = [(r["value"], r["ordinal"]) for r in tgt if re.search(r"\d", r["raw"])]
        if Counter(src_arabic) != Counter(tgt_arabic):
            return {"code": "number_delta", "severity": "error",
                    "detail": f"source={src_values}; target={tgt_values}"}
        return {"code": "number_word_delta", "severity": "warning",
                "detail": f"number words differ; source={src_values}; target={tgt_values}; Arabic digits match"}
    if Counter(r["marker"] for r in src) != Counter(r["marker"] for r in tgt):
        return {"code": "number_marker_delta", "severity": "error",
                "detail": f"source markers={[r['marker'] for r in src]}; target markers={[r['marker'] for r in tgt]}"}
    # Natural Chinese syntax routinely moves conditions and years. Compare
    # value-unit bindings as multisets, not sequence order. This accepts valid
    # reordering while detecting 120 °C/300 m² swaps even when the bare numeric
    # sequence happens to remain unchanged.
    src_bindings = Counter((r["value"], r["unit"]) for r in src if r["unit"])
    tgt_bindings = Counter((r["value"], r["unit"]) for r in tgt if r["unit"])
    src_marked = [(r["value"], r["marker"]) for r in src if r["marker"]]
    tgt_marked = [(r["value"], r["marker"]) for r in tgt if r["marker"]]
    if src_marked != tgt_marked:
        return {"code": "number_binding_delta", "severity": "error",
                "detail": f"marker-bearing values changed referents: source={src_marked}; target={tgt_marked}"}
    if src_bindings != tgt_bindings:
        return {"code": "number_binding_delta", "severity": "error",
                "detail": f"source={[(str(r['value']), r['unit']) for r in src if r['unit']]}; target={[(str(r['value']), r['unit']) for r in tgt if r['unit']]}"}
    return None


def citation_numbers(text: str) -> list[str]:
    numbers: list[str] = []
    for group in re.findall(r"[\[［]([^\]］]*\d[^\]］]*)[\]］]", text):
        if re.fullmatch(r"[\d\s,;，；\-–—]+", group):
            numbers.extend(re.findall(r"\d+", group))
    return numbers


def author_year_citations(text: str) -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2)) for m in re.finditer(
        r"\b([A-Z][A-Za-z'’\-]+)(?:\s+(?:et\s+al\.|等(?:人)?))?\s*[,，]\s*((?:19|20)\d{2}[a-z]?)", text)]


def localized_crossrefs(text: str) -> list[tuple[str, str]]:
    pattern = re.compile(r"\b(Figure|Fig\.?|Table|Eq\.?|Equation)\s*[\(（]?\s*([0-9]+(?:[.-][0-9]+)?)\s*[\)）]?", re.I)
    kind_map = {"figure": "fig", "fig": "fig", "fig.": "fig", "table": "table",
                "eq": "eq", "eq.": "eq", "equation": "eq"}
    return [(kind_map[m.group(1).lower()], m.group(2)) for m in pattern.finditer(text)]


def target_crossrefs(text: str) -> list[tuple[str, str]]:
    rows = localized_crossrefs(text)
    for match in re.finditer(r"(图|表|式|公式)\s*[\(（]?\s*([0-9]+(?:[.-][0-9]+)?)\s*[\)）]?", text):
        kind = {"图": "fig", "表": "table", "式": "eq", "公式": "eq"}[match.group(1)]
        rows.append((kind, match.group(2)))
    return rows


NEGATION_EN_RE = re.compile(
    r"\b(?:not|never|no|without|cannot|can't|n't|doesn't|don't|isn't|wasn't|aren't|weren't|"
    r"won't|wouldn't|shouldn't|couldn't|hasn't|haven't|hadn't)\b", re.I)
NEGATION_ZH_RE = re.compile(
    r"(?:不会|不能|不再|不应|并非|未曾|从未|未能|并未|尚未|无需|无法|无关|无变化|无改变|无差异|无影响|没有|不存在|禁止|避免|防止|"
    r"未(?:能|曾|有|被|见|予|知|满足|达到|发现|考虑|报告|观察|使用|出现|显示|检测|支持|包含|发生|改变|增加|减少)|"
    r"不(?!仅|但|可或缺)(?:含|增加|提高|改变|依赖|需要|包含|具有|产生|使用|影响|降低|减少|支持|允许|存在|"
    r"参与|引入|牺牲|损失|是|会|能|可))")
NEGATION_CLAUSE_SPLIT_RE = re.compile(
    r"[，,；;。.!?！？]|(?<!不)(?:但是|但)|\b(?:but|however|whereas)\b", re.I)


def negation_signature(text: str) -> tuple[bool, ...]:
    """Clause-level negation pattern, robust to cross-lingual rewording."""
    clauses = [part for part in NEGATION_CLAUSE_SPLIT_RE.split(text or "") if part.strip()]
    return tuple(bool(NEGATION_EN_RE.search(part) or NEGATION_ZH_RE.search(part)) for part in clauses)


def strip_number_abbreviation(text: str) -> str:
    """``No. HR00112490488`` is a document number, not a negation."""
    return re.sub(r"\b(?:No|Nos)\.\s*(?=[A-Z0-9])", " ", text)


def negation_issue(source: str, target: str) -> dict | None:
    src = plain_text(source)
    src_lower = src.lower()
    tgt = plain_text(target)
    # "not only ... but also" is additive, not a negated assertion.
    src_for_neg = strip_number_abbreviation(re.sub(r"\bnot only\b", " ", src, flags=re.I))
    tgt_for_neg = strip_number_abbreviation(tgt)
    has_source_neg = bool(NEGATION_EN_RE.search(src_for_neg) or NEGATION_ZH_RE.search(src_for_neg))
    target_neg = bool(NEGATION_ZH_RE.search(tgt_for_neg) or NEGATION_EN_RE.search(tgt_for_neg))
    idiomatic_independence = re.search(r"\b(?:without\s+regard\s+to|regardless\s+of)\b", src, re.I)
    target_independence = re.search(r"任意|任何|不论|无论|不受|独立于", tgt)
    if has_source_neg and not target_neg and not (idiomatic_independence and target_independence):
        return {"code": "negation_missing", "severity": "error", "detail": "source negation has no target negation cue"}
    if not has_source_neg and re.search(r"不会|不再|不能|没有|并非|不存在|从未|无需|不可|未能|无关", tgt):
        return {"code": "negation_added", "severity": "warning", "detail": "strong target negation without source negation cue"}
    if re.search(r"\bonly\b", src_lower) and not re.search(r"仅|只|唯一", tgt):
        return {"code": "only_qualifier_missing", "severity": "error", "detail": "only/仅限定词未对应"}
    if re.search(r"\bexcept(?:ion)?\b", src_lower) and not re.search(r"除|例外", tgt):
        return {"code": "exception_missing", "severity": "error", "detail": "except/例外未对应"}
    if re.search(r"\b(?:may|might|could)\b", src_lower) and not re.search(r"可能|或许|也许|可|能", tgt):
        return {"code": "hedge_missing", "severity": "warning", "detail": "epistemic hedge may/might/could not visible"}
    # Count-only checks pass when a negation is moved to another clause, e.g.
    # "不增加 A、但减少 B" -> "增加 A、但不减少 B". Compare the clause-level
    # pattern when both sides use the same number of clauses.
    if (has_source_neg and target_neg
            and not re.search(r"\bnot only\b", src_lower) and not re.search(r"不仅|不但", tgt)):
        src_pattern = negation_signature(src)
        tgt_pattern = negation_signature(tgt)
        if src_pattern and tgt_pattern and len(src_pattern) == len(tgt_pattern) and src_pattern != tgt_pattern:
            return {"code": "negation_scope_delta", "severity": "warning",
                    "detail": f"negation clause pattern source={src_pattern}; target={tgt_pattern}"}
    return None


def technical_language_residual(source_text: str, target_text: str) -> str:
    """Remove source-preserved URLs/code/technical compounds before ratio audit."""
    patterns = [URL_RE, re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b"),
                re.compile(r"\b[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)+\b"),
                re.compile(r"\b(?:[A-Z]{2,}[A-Za-z0-9]*|[A-Za-z]*[a-z][A-Z][A-Za-z0-9]*|[A-Z][A-Za-z0-9]*)\b")]
    spans: set[str] = set()
    for pattern in patterns:
        spans.update(match.group(0) for match in pattern.finditer(source_text))
    residual = target_text
    for span in sorted(spans, key=len, reverse=True):
        residual = residual.replace(span, " ")
    return residual


def language_issue(source: dict, target: str) -> dict | None:
    role = source.get("role")
    src_plain = plain_text(source["source_text"])
    tgt_plain = plain_text(target)
    if role in {"reference", "metadata", "running_header", "formula", "code"}:
        return None
    if role == "table_cell":
        # P0-4: skip only the language-ratio heuristic, not the equality check.
        # A table cell left as an untouched English run must still fail.
        if (re.sub(r"\W+", "", src_plain).casefold() == re.sub(r"\W+", "", tgt_plain).casefold()
                and len(re.findall(r"[A-Za-z]{3,}", src_plain)) >= 2):
            return {"code": "table_cell_untranslated", "severity": "error",
                    "detail": "table cell left untranslated (target equals source)"}
        return None
    if re.sub(r"\W+", "", src_plain).casefold() == re.sub(r"\W+", "", tgt_plain).casefold() and len(src_plain) > 12:
        # P1 4.1: DOI/URL/volume-issue citation strings are legitimately kept
        # as-is; report them as a waivable warning, not a hard error.
        citation_like = bool(
            re.search(r"\b(?:doi|https?://|www\.)", src_plain, re.I)
            or re.match(r"^[A-Za-z][A-Za-z ]*\d+\s*\(\d+\)\s*:\s*e\d+", src_plain, re.I)
            or len(re.findall(r"[A-Za-z]{3,}", src_plain)) < 3)
        if citation_like:
            return {"code": "untranslated_suspect", "severity": "warning", "waivable": True,
                    "detail": "citation/DOI/volume-issue string kept as-is"}
        return {"code": "untranslated_suspect", "severity": "error", "detail": "target equals source"}
    if len(LATIN_RE.findall(src_plain)) < 30:
        return None
    cjk = len(CJK_RE.findall(tgt_plain))
    latin = len(LATIN_RE.findall(tgt_plain))
    residual = technical_language_residual(src_plain, tgt_plain)
    if cjk >= 2 and not LATIN_RE.search(residual):
        return None
    ratio = cjk / (cjk + latin) if cjk + latin else 0
    # Dense English model/dataset names are legitimate in Chinese scientific
    # prose. Block only strongly English-dominant output with very little CJK;
    # do not impose a 30% CJK quota on otherwise valid technical translations.
    if cjk < 10 and latin > 3 * max(cjk, 1):
        return {"code": "language_ratio", "severity": "error",
                "detail": f"CJK={cjk}, Latin={latin}, CJK ratio={ratio:.3f}; strongly English-dominant target"}
    return None


def issue(code: str, sentence_id: str | None, severity: str, detail: str,
          waivable: bool = False) -> dict:
    raw = f"{code}|{sentence_id}|{detail}"
    return {"issue_id": code + ":" + (sentence_id or "GLOBAL") + ":" + sha256_text(raw)[:10],
            "code": code, "sentence_id": sentence_id, "severity": severity,
            "detail": detail, "waivable": waivable, "status": "open"}


def load_review(path: str | Path | None) -> dict:
    if not path:
        return {}
    if not Path(path).exists():
        return {}
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError("review.json must be an object")
    return data


def apply_resolutions(issues: list[dict], review: dict) -> None:
    resolutions = review.get("resolutions") or []
    by_id = {r.get("issue_id"): r for r in resolutions if isinstance(r, dict)}
    for item in issues:
        resolution = by_id.get(item["issue_id"])
        if not resolution:
            continue
        text = str(resolution.get("resolution") or "").strip()
        evidence = resolution.get("evidence")
        reviewed_by = str(resolution.get("reviewed_by") or "").strip()
        if (item["waivable"] and item["severity"] == "warning" and len(text) >= 20
                and evidence not in (None, "", [], {}) and reviewed_by):
            item["status"] = "resolved"
            item["resolution"] = resolution
        else:
            item["invalid_resolution"] = "Only warnings marked waivable can be resolved; require issue_id, >=20-character resolution, evidence, and reviewed_by."


def semantic_review_status(expected_ids: list[str], review: dict, source_by_id: dict,
                           source: dict) -> tuple[bool, list[str], str]:
    required = [sid for sid in expected_ids if source_by_id.get(sid, {}).get("role") not in AUTO_RETAINED_ROLES]
    fingerprint = source.get("extraction_sha256") or extraction_fingerprint(source)
    if review.get("extraction_sha256") != fingerprint:
        return False, required, "review.extraction_sha256 is missing or does not match the current source IDs, locators, and source text"
    rows = review.get("sentence_reviews") or []
    reviewed = {r.get("sentence_id") for r in rows
                if r.get("back_checked") is True and r.get("semantic_roles_checked") is True}
    missing = [sid for sid in required if sid not in reviewed]
    return not missing, missing, ""


INLINE_PARSE_RE = re.compile(rf"<(/?)({INLINE_TAG_NAMES})(?=\s|/?>)([^>]*)>", re.I)


def inline_structure(text: str) -> tuple[list[tuple[str, str, int]], list[dict], list[str]]:
    """Return tag/attribute/depth sequence, node contents, and nesting errors."""
    sequence: list[tuple[str, str, int]] = []
    nodes: list[dict] = []
    stack: list[dict] = []
    errors: list[str] = []
    for match in INLINE_PARSE_RE.finditer(text or ""):
        closing, tag, raw_attrs = bool(match.group(1)), match.group(2).lower(), match.group(3)
        attrs = re.sub(r"\s+", " ", raw_attrs.strip())
        attrs = re.sub(r"=(['\"])(.*?)\1", lambda m: '="' + m.group(2) + '"', attrs)
        if not closing:
            node = {"tag": tag, "attrs": attrs, "depth": len(stack),
                    "start": match.end(), "end": match.end(), "inner": ""}
            sequence.append((tag, attrs, len(stack)))
            nodes.append(node)
            stack.append(node)
        else:
            if raw_attrs.strip():
                errors.append(f"closing </{tag}> must not have attributes")
            if not stack or stack[-1]["tag"] != tag:
                errors.append(f"unexpected closing </{tag}>")
                continue
            node = stack.pop()
            node["end"] = match.start()
            node["inner"] = text[node["start"]:node["end"]]
    for node in stack:
        errors.append(f"unclosed <{node['tag']}>")
    return sequence, nodes, errors


def inline_anchor_issue(source_text: str, target_text: str) -> str | None:
    """Catch a preserved Latin anchor moved outside its original i/b tag."""
    _, source_nodes, _ = inline_structure(source_text)
    _, target_nodes, _ = inline_structure(target_text)
    target_plain = plain_text(target_text)
    for node in source_nodes:
        if node["tag"] not in {"i", "b"}:
            continue
        anchor = plain_text(node["inner"])
        outside_source = plain_text(source_text[:node["start"]] + source_text[node["end"]:])
        if (not anchor or len(anchor) > 80 or not LATIN_RE.search(anchor)
                or anchor in outside_source or anchor not in target_plain):
            continue
        same_tag_contents = [plain_text(n["inner"]) for n in target_nodes if n["tag"] == node["tag"]]
        if not any(anchor in content for content in same_tag_contents):
            return f"<{node['tag']}> anchor {anchor!r} occurs in target but outside the corresponding tag"
    return None


PANEL_LABEL_RE = re.compile(r"[（(]\s*([A-Z])\s*(\d{0,3})\s*[）)]")


def panel_labels(text: str) -> Counter:
    """Parenthesized panel identifiers such as (A), (A2), or （B1）."""
    return Counter(f"{match.group(1)}{match.group(2)}"
                   for match in PANEL_LABEL_RE.finditer(plain_text(text)))


def panel_label_issue(source_text: str, target_text: str) -> dict | None:
    """Panel labels must stay with the sentence they annotate.

    Losing (A2) lets a reader map a translated caption to the wrong subfigure,
    so caption roles treat this as a hard error; other roles get a warning.
    """
    source = panel_labels(source_text)
    if not source:
        return None
    target = panel_labels(target_text)
    target_plain = plain_text(target_text)
    missing: list[str] = []
    for label, needed in source.items():
        if target.get(label, 0) >= needed:
            continue
        # A translated sentence may drop the parentheses while retaining the
        # identifier as a bare token ("A2 面板"). Accept that only as a fallback.
        bare = len(re.findall(rf"(?<![A-Za-z0-9]){re.escape(label)}(?![A-Za-z0-9])", target_plain))
        if bare < needed:
            missing.append(label)
    # A label moved into a neighbouring sentence shows up here as an extra.
    extra = [label for label, found in target.items() if found > source.get(label, 0)]
    if not missing and not extra:
        return None
    return {"code": "panel_label_delta", "severity": "error",
            "detail": f"source panel labels={dict(source)}; target={dict(target)}; "
                      f"missing={missing}; extra={extra}"}


def cmd_audit(args) -> int:
    source = read_json(args.source)
    translations = read_jsonl(args.translations)
    terminology = load_terminology(args.terminology)
    review = load_review(args.review)
    scope = resolve_audit_scope(source, args.scope)
    source_by_id = {r["id"]: r for r in source["sentences"]}
    expected_ids = list((scope or {}).get("expected_sentence_ids") or source_by_id)
    if len(expected_ids) != len(set(expected_ids)):
        raise ValueError("audit scope expected_sentence_ids must be unique")
    expected_set = set(expected_ids)
    trans_by_id = {r["sentence_id"]: r for r in translations}
    issues: list[dict] = []
    if source.get("excluded_blocks"):
        issues.append(issue("extraction_exclusions_present", None, "warning", f"{len(source['excluded_blocks'])} header/footer or geometric duplicate blocks were excluded; inspect source.excluded_blocks and confirm no required content was removed", True))
    selected_pages = {source_by_id[sid].get("page_start") for sid in expected_ids if sid in source_by_id and source_by_id[sid].get("page_start") is not None}
    affected_low_pages = [p for p in source.get("low_text_pages", []) if not selected_pages or p in selected_pages]
    if affected_low_pages:
        issues.append(issue("low_text_pages_unreviewed", None, "warning", f"low-text pages in current scope require visual/OCR review: {affected_low_pages}", True))
    unsupported = source.get("extraction_stats", {}).get("unsupported_containers", [])
    resolved_locators = list((scope or {}).get("resolved_locators") or [])
    def _container_in_scope(container_locator: str) -> bool:
        if not resolved_locators:
            return True  # full document: everything is in scope
        return any(rl.startswith(container_locator) or container_locator.startswith(rl)
                   for rl in resolved_locators)
    in_scope_unsupported = [u for u in unsupported if _container_in_scope(u.get("locator", ""))]
    out_of_scope_unsupported = [u for u in unsupported if not _container_in_scope(u.get("locator", ""))]
    if in_scope_unsupported:
        # P0-6: only unsupported containers inside the declared scope may block;
        # out-of-scope formulas/tables/appendix are counted, not gating.
        severity = "warning" if scope else "error"
        issues.append(issue("unsupported_jats_containers", None, severity,
                            f"{len(in_scope_unsupported)} unsupported JATS containers recorded in scope; extend parsing or explicitly justify exclusion", bool(scope)))
    image_tables = source.get("extraction_stats", {}).get("image_tables", [])
    for img in image_tables:
        # P0-5: an image-only table body is not silently complete; it must be
        # disclosed so the reviewer sees the cells were not machine-readable.
        issues.append(issue("table_body_is_image", None, "warning",
                            f"table-wrap {img.get('locator')} has graphic {img.get('graphic')} and {img.get('rows', 0)} rows; cell text cannot be read from XML — transcribe visually or record an evidenced scope limitation", True))
    missing_container_units = list(source.get("extraction_stats", {}).get("container_missing_units") or [])
    if missing_container_units:
        # Scoped runs still surface extraction gaps as a reviewable warning;
        # full-document runs cannot claim complete coverage with missing units.
        severity = "warning" if scope else "error"
        issues.append(issue("container_missing", None, severity,
                            f"{len(missing_container_units)} caption/label/title units in the XML inventory were not extracted; "
                            f"sample={missing_container_units[:8]}", severity == "warning"))
    post_reference_retained = [sid for sid in source.get("retention_policy", {}).get("post_reference_retained_sentence_ids", [])
                               if sid in expected_set]
    if post_reference_retained:
        chars = sum(len(source_by_id[sid]["source_text"]) for sid in post_reference_retained if sid in source_by_id)
        issues.append(issue("post_reference_auto_retention", None, "error",
                            f"{len(post_reference_retained)} post-reference records ({chars} chars) would be silently retained; fix appendix/section classification before finalizing"))
    if (source.get("extraction_format") == "pdf-bbox-layout"
            and source.get("pdf_span_backend_status") is not None
            and source.get("pdf_span_backend_status") != "poppler_pdftohtml_spans"):
        issues.append(issue("pdf_span_backend_fallback", None, "warning",
                            source.get("pdf_span_backend_warning") or "PDF span/font backend unavailable; intra-word visual scripts are not guaranteed", True))
    if not expected_ids:
        issues.append(issue("empty_scope", None, "error", "scope has zero expected sentence IDs"))
    missing_source = [sid for sid in expected_ids if sid not in source_by_id]
    for sid in missing_source:
        issues.append(issue("scope_id_not_extracted", sid, "error", "contract/scope ID is absent from source.json; inspect extraction instead of claiming coverage"))
    complete_ids: list[str] = []
    uncertain_ids: list[str] = []
    verified_units = 0
    total_units = 0
    for sid in expected_ids:
        if sid not in source_by_id:
            continue
        src = source_by_id[sid]
        tr = trans_by_id.get(sid)
        if not tr:
            issues.append(issue("missing_translation", sid, "error", "no translation record for in-scope sentence"))
            total_units += len(source_units(src))
            continue
        status = tr.get("status")
        if not status:
            issues.append(issue("missing_status", sid, "error", "translation record must explicitly declare translated, uncertain, untranslated, or retained_source"))
            total_units += len(source_units(src))
            continue
        target = tr.get("target_text") or ""
        uncertainty = tr.get("uncertainty")
        if status in {"uncertain", "untranslated"}:
            uncertain_ids.append(sid)
            if not isinstance(uncertainty, dict) or not str(uncertainty.get("reason") or "").strip() or not str(uncertainty.get("source_locator") or src.get("locator") or "").strip():
                issues.append(issue("uncertainty_reason_missing", sid, "error", "uncertain/untranslated requires uncertainty.reason and source_locator"))
            total_units += len(source_units(src))
            continue
        if status == "retained_source":
            if src.get("role") not in AUTO_RETAINED_ROLES:
                issues.append(issue("invalid_retained_source", sid, "error", "retained_source is allowed only for reference/metadata/running_header roles"))
            else:
                if target.strip() and target != src["source_text"]:
                    issues.append(issue("retained_source_delta", sid, "error", "retained_source target must be empty (use source fallback) or exactly equal to source_text"))
                complete_ids.append(sid)
                retained_units = len(source_units(src))
                verified_units += retained_units
                total_units += retained_units
            continue
        if status != "translated":
            issues.append(issue("invalid_status", sid, "error", f"unsupported status {status!r}"))
            continue
        if not target.strip():
            issues.append(issue("empty_translation", sid, "error", "translated status requires nonempty target_text"))
            continue
        complete_ids.append(sid)
        for tag in ("sub", "sup"):
            src_values = re.findall(fr"<{tag}>(.*?)</{tag}>", src["source_text"], re.S)
            tgt_values = re.findall(fr"<{tag}>(.*?)</{tag}>", target, re.S)
            if Counter(html.unescape(value.strip()) for value in src_values) != Counter(html.unescape(value.strip()) for value in tgt_values):
                issues.append(issue(f"{tag}_delta", sid, "error", f"source {src_values}; target {tgt_values}"))
        src_structure, _, src_markup_errors = inline_structure(src["source_text"])
        tgt_structure, _, tgt_markup_errors = inline_structure(target)
        if tgt_markup_errors:
            issues.append(issue("inline_markup_malformed", sid, "error", "; ".join(tgt_markup_errors)))
        if src_structure != tgt_structure or src_markup_errors:
            issues.append(issue("inline_markup_delta", sid, "error",
                                f"tag/attribute/depth source={src_structure}; target={tgt_structure}; source_errors={src_markup_errors}"))
        anchor_delta = inline_anchor_issue(src["source_text"], target)
        if anchor_delta:
            issues.append(issue("inline_markup_anchor_delta", sid, "warning", anchor_delta, True))
        panel_delta = panel_label_issue(src["source_text"], target)
        if panel_delta:
            caption_role = src.get("role") in {"caption", "caption_title", "figure_label", "table_label"}
            panel_delta["severity"] = "error" if caption_role else "warning"
            issues.append(issue(panel_delta["code"], sid, panel_delta["severity"],
                                panel_delta["detail"], panel_delta["severity"] == "warning"))
        src_xrefs = re.findall(r"<xref\s+rid=\"([^\"]*)\"", src["source_text"])
        tgt_xrefs = re.findall(r"<xref\s+rid=\"([^\"]*)\"", target)
        if Counter(src_xrefs) != Counter(tgt_xrefs):
            issues.append(issue("xref_delta", sid, "error", f"source rids={src_xrefs}; target rids={tgt_xrefs}"))
        src_cites = citation_numbers(src["source_text"])
        tgt_cites = citation_numbers(target)
        if Counter(src_cites) != Counter(tgt_cites):
            issues.append(issue("citation_delta", sid, "error", f"source citations={src_cites}; target={tgt_cites}"))
        src_author = author_year_citations(plain_text(src["source_text"]))
        tgt_author = author_year_citations(plain_text(target))
        if Counter(src_author) != Counter(tgt_author):
            issues.append(issue("author_year_citation_delta", sid, "error", f"source={src_author}; target={tgt_author}"))
        src_refs = localized_crossrefs(plain_text(src["source_text"]))
        tgt_refs = target_crossrefs(plain_text(target))
        if Counter(src_refs) != Counter(tgt_refs):
            issues.append(issue("cross_reference_delta", sid, "error", f"source={src_refs}; target={tgt_refs}"))
        numeric = number_issue(src["source_text"], target)
        if numeric:
            issues.append(issue(numeric["code"], sid, numeric["severity"], numeric["detail"], numeric["severity"] == "warning"))
        negation = negation_issue(src["source_text"], target)
        if negation:
            issues.append(issue(negation["code"], sid, negation["severity"], negation["detail"], negation["severity"] == "warning"))
        lang = language_issue(src, target)
        if lang:
            issues.append(issue(lang["code"], sid, lang["severity"], lang["detail"],
                                lang.get("waivable", lang["severity"] == "warning")))
        if re.search(r"[\ufffd\ue000-\uf8ff]", src["source_text"]):
            issues.append(issue("source_glyph_suspect", sid, "warning", "source contains a replacement/private-use glyph; inspect the original PDF visually", True))
        src_chars = len(plain_text(src["source_text"]))
        tgt_chars = len(plain_text(target))
        if src_chars > 200 and tgt_chars / src_chars < 0.12:
            issues.append(issue("length_ratio_suspect", sid, "warning", f"target/source plain character ratio={tgt_chars/src_chars:.3f}", True))
        units_list = source_units(src)
        units = len(units_list)
        total_units += units
        if src.get("requires_manual_segmentation") or len(src["source_text"]) > LONG_RECORD_CHARS:
            mapping = tr.get("subsentence_map") or []
            expected_unit_ids = [u["unit_id"] for u in units_list]
            mapped_ids = [m.get("source_unit_id") for m in mapping if str(m.get("target_unit") or "").strip()]
            mapped_set = set(mapped_ids)
            unknown = sorted(mapped_set - set(expected_unit_ids))
            duplicates = len(mapped_ids) != len(mapped_set)
            missing_units = [u for u in expected_unit_ids if u not in mapped_set]
            if unknown or duplicates or missing_units:
                issues.append(issue("subsentence_coverage_unverified", sid, "error", f"missing={missing_units}; unknown={unknown}; duplicate_entries={duplicates}; exact source_unit_id mapping required"))
            verified_units += len(mapped_set.intersection(expected_unit_ids))
        else:
            verified_units += 1
    for sid in sorted(set(trans_by_id) - expected_set):
        # Additional translations are retained but never used to inflate scope coverage.
        pass
    source_evidence_ids = set(source_by_id)
    for term in terminology["terms"]:
        for evidence_id in term["source_evidence"]:
            if evidence_id not in source_evidence_ids and terminology.get("origin") != "external_glossary":
                issues.append(issue("term_evidence_missing", None, "error", f"term {term['source']!r} cites unknown evidence ID {evidence_id}"))
    for sid in expected_ids:
        if sid not in complete_ids or sid not in source_by_id:
            continue
        src = source_by_id[sid]
        if src.get("role") in AUTO_RETAINED_ROLES:
            continue
        target = trans_by_id[sid].get("target_text", "")
        target_plain = plain_text(target)
        for term in terminology["terms"]:
            variants = [term["source"]] + term["aliases"]
            src_plain_n = plain_text(src["source_text"])
            matched_variant = next((v for v in variants
                                    if term_pattern(v).search(src_plain_n) and term_pattern(v).pattern != r"(?!x)x"), None)
            if matched_variant is None:
                continue
            # Normalize both sides with the same rule. Otherwise locked targets
            # such as "LU 分解" never match after target whitespace is removed.
            # Aliases are matched against the original target as well, so an
            # explicitly retained multi-word English alias keeps its spaces.
            tgt_norm = re.sub(r"[的地之、\s]", "", target_plain)
            locked_target = re.sub(r"[的地之、\s]", "", term["target"])
            alias_retained = (matched_variant in term["aliases"]
                              and (term_pattern(matched_variant).search(target_plain)
                                   or re.sub(r"[的地之、\s]", "", matched_variant) in tgt_norm))
            required_target_missing = locked_target not in tgt_norm and not alias_retained
            if required_target_missing:
                issues.append(issue("term_inconsistent", sid, "warning",
                                    f"locked source term {term['source']!r} (matched {matched_variant!r}) requires target {term['target']!r}", True))
            for forbidden in term["forbidden_target"]:
                # A sentence may legitimately contain both credible/可信区间 and
                # confidence/置信区间. A forbidden alternative is incriminating
                # when it replaces the locked target, not merely when it occurs
                # elsewhere in the same sentence for another source term.
                if forbidden and forbidden in target_plain and required_target_missing:
                    issues.append(issue("forbidden_term_target", sid, "warning",
                                        f"{term['source']!r} must not replace {term['target']!r} with {forbidden!r}", True))
    # Bind sentence-level issues to both exact source and target text. Reusing a
    # sentence ID after replacing either side must not carry an old resolution
    # onto unreviewed content, even when code and detail remain identical.
    for item in issues:
        sid = item.get("sentence_id")
        if sid and sid in source_by_id:
            source_digest = sha256_text(str(source_by_id[sid].get("source_text") or ""))
            item["source_sha256"] = source_digest
            item["issue_id"] += ":s" + source_digest[:12]
        if sid and sid in trans_by_id:
            target_digest = sha256_text(str(trans_by_id[sid].get("target_text") or ""))
            item["target_sha256"] = target_digest
            item["issue_id"] += ":t" + target_digest[:12]
    apply_resolutions(issues, review)
    current_issue_ids = {i["issue_id"] for i in issues}
    stale_resolutions = [{"issue_id": r["issue_id"]}
                         for r in (review.get("resolutions") or [])
                         if isinstance(r, dict) and r.get("issue_id")
                         and r["issue_id"] not in current_issue_ids]
    open_errors = [i for i in issues if i["severity"] == "error" and i["status"] == "open"]
    open_warnings = [i for i in issues if i["severity"] == "warning" and i["status"] == "open"]
    resolved = [i for i in issues if i["status"] == "resolved"]
    expected_chars = sum(len(source_by_id[sid]["source_text"]) for sid in expected_ids if sid in source_by_id)
    complete_chars = sum(len(source_by_id[sid]["source_text"]) for sid in complete_ids if sid in source_by_id)
    coverage = len(set(complete_ids) & expected_set) / len(expected_ids) if expected_ids else 0
    char_ratio = complete_chars / expected_chars if expected_chars else 0
    unit_coverage = verified_units / total_units if total_units else 0
    semantic_complete, semantic_missing, semantic_binding_error = semantic_review_status(expected_ids, review, source_by_id, source)
    mechanical = not open_errors and not open_warnings
    summary = {
        "scope_expected_count": len(expected_ids),
        "translated_or_retained_count": len(set(complete_ids) & expected_set),
        "out_of_scope_translation_count": len(set(trans_by_id) - expected_set),
        "excluded_block_count": len(source.get("excluded_blocks") or []),
        "low_text_page_count": len(affected_low_pages),
        "unsupported_container_count": len(in_scope_unsupported),
        "out_of_scope_container_count": len(out_of_scope_unsupported),
        "container_coverage": source.get("extraction_stats", {}).get("container_coverage"),
        "container_missing_count": len(source.get("extraction_stats", {}).get("container_missing_units") or []),
        "table_body_is_image_count": len(image_tables),
        "post_reference_auto_retained_count": len(post_reference_retained),
        "post_reference_auto_retained_chars": sum(len(source_by_id[sid]["source_text"]) for sid in post_reference_retained if sid in source_by_id),
        "coverage": round(coverage, 6),
        "in_scope_coverage": round(coverage, 6),
        "translated_char_ratio": round(char_ratio, 6),
        "uncertain_ratio": round(len(set(uncertain_ids)) / len(expected_ids), 6) if expected_ids else 0,
        "subsentence_coverage": round(unit_coverage, 6),
        "coverage_basis": (scope or {}).get("coverage_basis", "self_extracted_source_json_not_contractual"),
        "coverage_is_independent_contract": bool((scope or {}).get("coverage_is_independent_contract")),
        "open_error_count": len(open_errors), "open_warning_count": len(open_warnings),
        "resolved_warning_count": len(resolved),
        "stale_resolution_count": len(stale_resolutions),
        "stale_resolution_ids": [r["issue_id"] for r in stale_resolutions[:10]],
        "stale_resolution_ids_omitted": max(0, len(stale_resolutions) - 10),
        "mechanical_checks_passed": mechanical,
        "clean_pass_without_resolutions": mechanical and not resolved,
        "semantic_review_complete": semantic_complete,
        "semantic_review_binding_error": semantic_binding_error,
        "semantic_review_missing_ids": semantic_missing,
        "ready_to_finalize": mechanical and semantic_complete and coverage == 1.0 and unit_coverage == 1.0,
        "interpretation": "Mechanical checks and attested semantic review are separate. Passing either does not prove translation accuracy.",
    }
    result = {"version": VERSION, "summary": summary, "issues": issues,
              "stale_resolutions": stale_resolutions,
              "scope": scope, "review_file": str(args.review) if args.review else None,
              "input_bindings": {
                  "source_sha256": sha256_file(args.source),
                  "translations_sha256": sha256_file(args.translations),
                  "terminology_sha256": sha256_file(args.terminology),
                  "review_sha256": sha256_file(args.review) if args.review and Path(args.review).exists() else None,
                  "expected_sentence_ids_sha256": sha256_text("\n".join(expected_ids)),
                  "extraction_sha256": source.get("extraction_sha256") or extraction_fingerprint(source),
              }}
    write_json(args.out, result)
    # Keep review mandatory without making the reviewer reconstruct stable issue
    # IDs by hand. The draft is not an attestation: blank fields must be filled
    # and merged into review.json before the next audit.
    draft_path = Path(args.out).with_name("resolutions.draft.json")
    write_json(draft_path, {
        "version": VERSION,
        "instructions": "Fill resolution, evidence, and reviewed_by after actual review; merge the entries into review.json. Empty fields never resolve a warning.",
        "resolutions": [{"issue_id": i["issue_id"], "code": i["code"],
                         "sentence_id": i["sentence_id"], "resolution": "",
                         "evidence": None, "reviewed_by": ""}
                        for i in open_warnings if i["waivable"]],
    })
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["ready_to_finalize"]:
        return 0
    if mechanical:
        return 3  # mechanically clean, but coverage or semantic attestation is incomplete
    return 2


def cmd_prepare(args) -> int:
    source_path = Path(args.input)
    if not source_path.exists():
        raise ValueError(f"input does not exist: {source_path}")
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    # Regenerating source invalidates prior translations/audits. Preserve them as
    # timestamped backups rather than allowing a stale green result to survive.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    for name in ("translations.jsonl", "audit.json", "resolutions.draft.json", "finalize-scope.json", "review.json"):
        stale = work / name
        if stale.exists():
            shutil.move(str(stale), str(work / f"{name}.stale-{stamp}"))
    case = read_json(args.case) if args.case else None
    scope = scope_data(args.scope, case)
    suffix = source_path.suffix.lower()
    extracted: dict = {"extraction_stats": {}}
    if suffix in {".xml", ".jats", ".nxml"} or source_path.read_bytes()[:200].lstrip().startswith(b"<?xml"):
        extracted = extract_jats(source_path)
        blocks = extracted["blocks"]
        metadata = extracted["article_metadata"]
        for b in blocks:
            b["text"] = markup_scripts(b["text"])
            b["page_start"] = b["page_end"] = None
        excluded_blocks = []
        low_text_pages = []
        extraction_format = "jats"
        # Independent denominator for captions/labels/titles: inventory is
        # built by a separate XML walk, not by the extraction traversal.
        expected_units = {(item["xml_id"], unit)
                          for item in inventory_containers(source_path)
                          for unit in item["units"]}
        actual_units = {key for key in map(container_unit_key, blocks) if key}
        missing_units = sorted(expected_units - actual_units)
        stats = extracted.setdefault("extraction_stats", {})
        stats["container_inventory_units"] = len(expected_units)
        stats["container_extracted_units"] = len(expected_units & actual_units)
        stats["container_missing_units"] = [f"{xml_id}:{unit}" for xml_id, unit in missing_units]
        stats["container_coverage"] = (round(len(expected_units & actual_units) / len(expected_units), 6)
                                       if expected_units else 1.0)
        stats["container_inventory_basis"] = "independent_xml_walk_not_extractor_output"
    elif suffix == ".pdf":
        extracted = extract_pdf(source_path)
        blocks, excluded_blocks = pdf_blocks(extracted)
        metadata = {}
        low_text_pages = extracted["low_text_pages"]
        extraction_format = extracted["format"]
    else:
        blocks = plain_blocks(source_path)
        metadata = {}
        excluded_blocks = []
        low_text_pages = []
        extraction_format = "plain-text"
    all_records = expand_blocks(blocks, preserve_retained_blocks=not getattr(args, "translate_references", False))
    records, out_scope, manifest = select_scope(all_records, scope)
    if not records:
        if suffix == ".pdf" and extracted.get("text_layer_status") == "no_text_layer":
            raise ValueError("PDF contains no extractable text layer; run OCR to create a searchable PDF, then retry. No text was fabricated")
        raise ValueError("no translatable sentences selected; check input and scope selectors")
    retained_roles = set(AUTO_RETAINED_ROLES)
    if getattr(args, "translate_references", False):
        retained_roles.discard("reference")
    retained_records = [r for r in records if r.get("role") in retained_roles]
    translation_records = [r for r in records if r.get("role") not in retained_roles]
    post_reference_records = [r for r in records if r.get("content_region") == "post_reference"]
    post_reference_retained = [r for r in post_reference_records if r in retained_records]
    bibliography_retained = [r for r in retained_records if r.get("role") == "reference"
                             and r.get("content_region") in {None, "bibliography"}]
    auto_translations = [{"sentence_id": r["id"], "target_text": "", "status": "retained_source",
                          "retention_reason": f"default_{r.get('role')}_retention"} for r in retained_records]
    source = {"version": VERSION, "source_file": str(source_path.resolve()),
              "source_sha256": sha256_file(source_path), "extraction_format": extraction_format,
              "article_metadata": metadata, "extraction_stats": extracted.get("extraction_stats", {}), "sentence_count": len(records),
              "total_extracted_sentence_count": len(all_records),
              "out_of_scope_sentence_count": len(out_scope), "sentences": records,
              "excluded_blocks": excluded_blocks, "low_text_pages": low_text_pages,
              "scope_manifest": manifest,
              "retention_policy": {"auto_retained_roles": sorted(retained_roles),
                                   "auto_retained_sentence_ids": [r["id"] for r in retained_records],
                                   "translation_batch_sentence_ids": [r["id"] for r in translation_records],
                                   "bibliography_retained_sentence_ids": [r["id"] for r in bibliography_retained],
                                   "post_reference_sentence_ids": [r["id"] for r in post_reference_records],
                                   "post_reference_translation_batch_sentence_ids": [r["id"] for r in post_reference_records if r not in retained_records],
                                   "post_reference_retained_sentence_ids": [r["id"] for r in post_reference_retained],
                                   "translate_references": bool(getattr(args, "translate_references", False)),
                                   "note": "Retained records remain in source/result with source fallback; only model-translation batches exclude them."},
              "text_layer_status": extracted.get("text_layer_status"),
              "pdf_span_backend_status": extracted.get("span_backend_status"),
              "pdf_span_backend_warning": extracted.get("span_backend_warning"),
              "coverage_caveat": "Without external expected_sentence_ids, coverage measures extraction/scope completeness, not independent contract correctness."}
    source["extraction_sha256"] = extraction_fingerprint(source)
    write_json(work / "source.json", source)
    write_jsonl(work / "sentences.jsonl", records)
    write_jsonl(work / "translations.jsonl", auto_translations)
    if manifest:
        write_json(work / "scope.json", manifest)
    if args.glossary:
        write_json(work / "terminology.json", read_glossary(args.glossary))
    plans = batch_plan(translation_records, work, args.max_chars, args.budget, args.deadline,
                       getattr(args, "throughput_threshold", 30.0))
    plan_summary = read_json(work / "batch_plan.json")
    output = (Path(args.output) if args.output else work / "output").resolve()
    output.mkdir(parents=True, exist_ok=True)
    terminology = load_terminology(work / "terminology.json") if (work / "terminology.json").exists() else {"status": "draft", "terms": []}
    skeleton, unresolved = build_result(source, auto_translations, terminology, {}, case, None, manifest)
    write_json(output / "result.json", skeleton)
    summary = {"version": VERSION, "format": extraction_format, "sentences": len(records),
               "total_extracted": len(all_records), "out_of_scope": len(out_scope),
               "translation_batch_sentences": len(translation_records),
               "auto_retained_sentences": len(retained_records),
               "bibliography_retained_sentences": len(bibliography_retained),
               "post_reference_sentences": len(post_reference_records),
               "post_reference_translation_batch_sentences": len(post_reference_records) - len(post_reference_retained),
               "post_reference_auto_retained_sentences": len(post_reference_retained),
               "auto_retained_roles": sorted(retained_roles),
               "batches": len(plans), "max_record_chars": max(len(r["source_text"]) for r in records),
               "manual_segmentation_records": sum(r["requires_manual_segmentation"] for r in records),
               "excluded_block_count": len(excluded_blocks),
               "sub_tags": sum(r["source_text"].count("<sub>") for r in records),
               "sup_tags": sum(r["source_text"].count("<sup>") for r in records),
               "scope_selectors": (manifest or {}).get("requested_selectors", []),
               "coverage_basis": (manifest or {}).get("coverage_basis", "self_extracted_source_json_not_contractual"),
               "container_coverage": extracted.get("extraction_stats", {}).get("container_coverage"),
               "container_missing_count": len(extracted.get("extraction_stats", {}).get("container_missing_units") or []),
               "container_inventory_basis": extracted.get("extraction_stats", {}).get("container_inventory_basis"),
               "deadline_seconds": plan_summary.get("deadline_seconds"),
               "estimated_required_chinese_chars_per_second": plan_summary.get("estimated_required_chinese_chars_per_second"),
               "throughput_budget_warning": plan_summary.get("throughput_budget_warning"),
               "request_budget_warning": plan_summary.get("request_budget_warning"),
               "budget_warning": plan_summary.get("budget_warning"),
               "result_skeleton": str(output / "result.json"),
               "case_file": str(Path(args.case).resolve()) if args.case else None,
               "unresolved_contract_fields": unresolved,
               "low_text_pages": low_text_pages,
               "pdf_span_backend_status": extracted.get("span_backend_status"),
               "pdf_span_backend_warning": extracted.get("span_backend_warning")}
    write_json(work / "prepare_summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def preview_ids(values: list[str], limit: int = 10) -> str:
    """Keep batch mismatch errors bounded while preserving exact total counts."""
    preview = repr(values[:limit])
    return preview if len(values) <= limit else f"{preview} ... and {len(values) - limit} more"


def cmd_record(args) -> int:
    work = Path(args.work)
    source = read_json(work / "source.json")
    batch_id = args.batch
    if not batch_id.endswith(".json"):
        batch_file = work / "batches" / f"{batch_id}.json"
        batch_id = Path(batch_id).stem
    else:
        batch_file = Path(args.batch)
        batch_id = batch_file.stem
    batch = read_json(batch_file)
    incoming = read_jsonl(args.translations)
    expected = [r["id"] for r in batch["sentences"]]
    received = [r["sentence_id"] for r in incoming]
    missing = [sid for sid in expected if sid not in set(received)]
    extra = [sid for sid in received if sid not in set(expected)]
    if extra or (missing and not args.allow_partial):
        raise ValueError(f"batch {batch_id}: missing={preview_ids(missing)}, extra={preview_ids(extra)}; use --allow-partial only for an explicitly partial checkpoint")
    output_path = work / "translations.jsonl"
    existing = read_jsonl(output_path) if output_path.exists() else []
    merged = {r["sentence_id"]: r for r in existing}
    merged.update({r["sentence_id"]: r for r in incoming})
    ordered = [merged[r["id"]] for r in source["sentences"] if r["id"] in merged]
    write_jsonl(output_path, ordered)
    state_path = work / "translator_state.json"
    state = read_json(state_path)
    if not missing and batch_id not in state["completed_batch_ids"]:
        state["completed_batch_ids"].append(batch_id)
    state["pending_batch_ids"] = [b for b in state["pending_batch_ids"] if b not in state["completed_batch_ids"]]
    state["last_record"] = {"batch_id": batch_id, "received": len(received), "missing": missing,
                            "partial": bool(missing), "at": datetime.now(timezone.utc).isoformat()}
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    write_json(state_path, state)
    # Refresh the formal deliverable after every successful merge. This path is
    # intentionally incremental (no semantic/audit claim): a timeout before
    # finalize still leaves the latest translated rows instead of an empty shell.
    prepare_summary = read_json(work / "prepare_summary.json") if (work / "prepare_summary.json").exists() else {}
    case_path = prepare_summary.get("case_file")
    case = read_json(case_path) if case_path and Path(case_path).exists() else None
    requested_output = getattr(args, "output", None)
    if requested_output:
        result_path = Path(requested_output)
        if result_path.suffix.lower() != ".json":
            result_path = result_path / "result.json"
    else:
        result_path = Path(prepare_summary.get("result_skeleton") or (work / "output" / "result.json"))
    terminology_path = work / "terminology.json"
    terminology = read_json(terminology_path) if terminology_path.exists() else {"status": "draft", "terms": []}
    review = load_review(work / "review.json")
    incremental, unresolved = build_result(source, ordered, terminology, review, case, None,
                                            source.get("scope_manifest"))
    incremental["incremental_refresh"] = {"last_batch_id": batch_id, "stored_records": len(ordered),
                                          "audit_status": "not_recomputed_until_build_or_finalize"}
    write_json(result_path, incremental)
    print(json.dumps({"batch_id": batch_id, "stored_records": len(ordered),
                      "completed_batches": len(state["completed_batch_ids"]),
                      "pending_batches": state["pending_batch_ids"],
                      "result_refreshed": str(result_path),
                      "result_status": incremental["status"],
                      "unresolved_contract_fields": unresolved}, ensure_ascii=False, indent=2))
    return 0


def result_paths(args) -> tuple[Path, Path]:
    source_path = Path(args.source)
    work = source_path.parent
    out = Path(args.out) if args.out else work / "output" / "result.json"
    return work, out


def cmd_build(args, strict: bool) -> int:
    work, out = result_paths(args)
    source = read_json(args.source)
    translations_path = Path(args.translations) if args.translations else work / "translations.jsonl"
    translations = read_jsonl(translations_path) if translations_path.exists() else []
    terms_path = Path(args.terminology) if args.terminology else work / "terminology.json"
    if not terms_path.exists():
        raise ValueError("locked terminology.json is required; use prepare --glossary or create and review it")
    terminology = load_terminology(terms_path)
    review_path = Path(args.review) if args.review else work / "review.json"
    review = load_review(review_path)
    case = read_json(args.case) if args.case else None
    audit_path = Path(args.audit) if args.audit else work / "audit.json"
    scope = resolve_audit_scope(source, args.scope)
    # Never reuse a green audit from different inputs. Both incremental build and
    # strict finalize recompute the audit from the current source, translations,
    # terminology, review, and resolved scope before assigning status.
    if not translations_path.exists():
        write_jsonl(translations_path, [])
    scope_path = work / "finalize-scope.json"
    if scope is not None:
        write_json(scope_path, scope)
    audit_args = argparse.Namespace(source=str(args.source), translations=str(translations_path),
                                    terminology=str(terms_path),
                                    review=str(review_path) if review_path.exists() else None,
                                    scope=str(scope_path) if scope is not None else None,
                                    out=str(audit_path))
    cmd_audit(audit_args)
    audit = read_json(audit_path)
    overrides = read_json(args.values) if args.values else None
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError("--values must point to a JSON object of contract-specific values")
    result, unresolved = build_result(source, translations, terminology, review, case, audit, scope, overrides)
    if unresolved:
        result["status"] = "partial"
    if strict and (result["status"] != "complete" or unresolved) and not args.allow_partial:
        write_json(out, result)
        print(json.dumps({"status": "partial", "unresolved_contract_fields": unresolved,
                          "audit_ready": bool(audit and audit.get("summary", {}).get("ready_to_finalize")),
                          "result": str(out)}, ensure_ascii=False, indent=2))
        return 2
    write_json(out, result)
    print(json.dumps({"status": result["status"], "result": str(out),
                      "translations": len(result["translations"]),
                      "unresolved_contract_fields": unresolved}, ensure_ascii=False, indent=2))
    return 0


def cmd_assemble(args) -> int:
    source = read_json(args.source)
    translations = read_jsonl(args.translations)
    by_id = {r["sentence_id"]: r for r in translations}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# 中英文对照", "",
             f"> Skill version: {VERSION}；source SHA-256: `{source.get('source_sha256')}`", ""]
    missing = 0
    for src in source["sentences"]:
        sid = src["id"]
        tr = by_id.get(sid, {})
        status = tr.get("status", "untranslated")
        if status == "retained_source":
            target = tr.get("target_text") or src["source_text"]
        elif status == "translated" and (tr.get("target_text") or "").strip():
            target = tr["target_text"]
        else:
            target = "〔未译〕"
            missing += 1
        locator = src.get("locator") or sid
        page = src.get("page_start")
        evidence = locator + (f"；p. {page}" if page is not None else "")
        status = tr.get("status", "untranslated")
        lines += [f"## {sid}", "", f"**证据**：{evidence}；section={src.get('section') or 'N/A'}；status={status}", "",
                  f"**原文**：{src['source_text']}", "", f"**译文**：{target}", ""]
        if tr.get("uncertainty"):
            lines += [f"**不确定性**：{json.dumps(tr['uncertainty'], ensure_ascii=False)}", ""]
    header_status = "partial" if missing else "assembled"
    lines.insert(2, f"> status: **{header_status}**；missing={missing}")
    out.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"output": str(out), "status": header_status, "missing": missing}, ensure_ascii=False))
    if missing and not args.allow_partial:
        return 2
    return 0


def cmd_inspect(args) -> int:
    input_dir = Path(args.input_dir)
    case_path = Path(args.case) if args.case else input_dir / "case.json"
    task_path = Path(args.task) if args.task else input_dir / "task.md"
    case = read_json(case_path)
    task = task_path.read_text(encoding="utf-8") if task_path.exists() else ""
    files = [{"name": p.name, "bytes": p.stat().st_size, "sha256": sha256_file(p)}
             for p in sorted(input_dir.iterdir()) if p.is_file()]
    contract, required = output_contract_from_case(case)
    scope = scope_data(args.scope, case)
    data = {"version": VERSION, "case_id": case.get("case_id") or case.get("id"),
            "case_keys": sorted(case), "output_contract": contract,
            "required_output_fields": required, "scope_candidate": scope,
            "task_sha256": sha256_text(task) if task else None,
            "task_excerpt": task[:4000], "input_files": files,
            "instruction": "Read the complete task.md and source documents; this excerpt is only an inspection aid."}
    if args.out:
        write_json(args.out, data)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="command", required=True)
    inspect_p = sub.add_parser("inspect", help="inspect case.json, task.md, scope and input hashes")
    inspect_p.add_argument("--input-dir", default="/input")
    inspect_p.add_argument("--case")
    inspect_p.add_argument("--task")
    inspect_p.add_argument("--scope")
    inspect_p.add_argument("--out")
    inspect_p.set_defaults(func=cmd_inspect)
    prep = sub.add_parser("prepare", help="extract PDF/JATS/text, apply scope, batch, and write result skeleton")
    prep.add_argument("input")
    prep.add_argument("--work", required=True)
    prep.add_argument("--case")
    prep.add_argument("--scope", help="selector string or JSON/TXT scope manifest")
    prep.add_argument("--glossary", help="external CSV/JSON glossary")
    prep.add_argument("--output", help="formal output directory for early result.json skeleton")
    prep.add_argument("--max-chars", type=int, default=3500)
    prep.add_argument("--budget", type=int, default=64)
    prep.add_argument("--deadline", type=int, default=900)
    prep.add_argument("--throughput-threshold", type=float, default=30.0,
                      help="planning warning threshold in estimated Chinese output chars/second")
    prep.add_argument("--translate-references", action="store_true",
                      help="translate references instead of retaining whole reference blocks outside model batches")
    prep.set_defaults(func=cmd_prepare)
    record = sub.add_parser("record", help="validate and merge one translation batch; update resume state")
    record.add_argument("--work", required=True)
    record.add_argument("--batch", required=True, help="B0001 or batch JSON path")
    record.add_argument("--translations", required=True)
    record.add_argument("--allow-partial", action="store_true")
    record.add_argument("--output", help="optional result.json path or output directory; defaults to the prepare skeleton")
    record.set_defaults(func=cmd_record)
    for name in ("audit",):
        aud = sub.add_parser(name, help="audit scoped coverage, structure, terminology and semantic risk cues")
        aud.add_argument("--source", required=True)
        aud.add_argument("--translations", required=True)
        aud.add_argument("--terminology", required=True)
        aud.add_argument("--scope")
        aud.add_argument("--review")
        aud.add_argument("--out", required=True)
        aud.set_defaults(func=cmd_audit)
    for name, strict in (("build", False), ("finalize", True)):
        build = sub.add_parser(name, help="build or strictly finalize contract-shaped result.json")
        build.add_argument("--source", required=True)
        build.add_argument("--translations")
        build.add_argument("--terminology")
        build.add_argument("--review")
        build.add_argument("--case")
        build.add_argument("--audit")
        build.add_argument("--scope")
        build.add_argument("--out")
        build.add_argument("--values", help="JSON object supplying task-specific contract fields not known to the generator")
        build.add_argument("--allow-partial", action="store_true")
        build.set_defaults(func=lambda a, strict=strict: cmd_build(a, strict))
    assembly = sub.add_parser("assemble", help="write evidence-linked bilingual Markdown; partial output returns nonzero")
    assembly.add_argument("--source", required=True)
    assembly.add_argument("--translations", required=True)
    assembly.add_argument("--out", required=True)
    assembly.add_argument("--allow-partial", action="store_true")
    assembly.set_defaults(func=cmd_assemble)
    return p


def main() -> int:
    args = parser().parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
