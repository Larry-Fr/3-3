"""Coordinate-aware PDF extraction using Poppler bbox and pdftohtml spans.

No Python PDF dependency is required. bbox-layout supplies block order and
locators; pdftohtml -xml supplements intra-word font size, baseline and bold/
italic runs. Vertical pseudo-lines are clustered conservatively, and a span
render falls back whenever its character multiset differs from bbox text.
"""
from __future__ import annotations

import html
import re
import shutil
import statistics
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def number(elem: ET.Element, name: str) -> float:
    return float(elem.attrib[name])


LIGATURES = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi",
                           "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st"})
# Conservative wrap-only hyphen repair. Unknown compounds keep their hyphen.
WRAP_WORDS = {"classification", "classifier", "refinement", "architecture", "information",
              "computation", "representation", "parameter", "performance", "inference",
              "attention", "transformer", "adaptation", "optimization", "regularization",
              "engineering", "learning", "improvement", "improvements", "implementation",
              "evaluation", "accelerating", "various", "pattern", "measurements",
              "enables", "outlined", "applicable"}


LEADING_TAG_RE = re.compile(r"^(?:</?[A-Za-z][A-Za-z0-9-]*[^>]*>)+")
# A line-final hyphen is provisionally marked; it is resolved once the whole
# document vocabulary is known (a wrap hyphen joins a word that occurs
# unhyphenated elsewhere, a lexical compound keeps its hyphen).
WRAP_MARK = "\ue000"
WRAP_MARK_RE = re.compile(r"([A-Za-z]+)\ue000((?:</?[A-Za-z][A-Za-z0-9-]*>)*)([a-z]+)")
CLOSING_TAGS_TAIL_RE = re.compile(r"-(?:</[A-Za-z][A-Za-z0-9-]*>)*$")


def visible_text(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text)


def join_visual_lines(lines: list[str], defer_hyphens: bool = False) -> str:
    """Join visual lines without guessing whether a hyphen is lexical."""
    text = ""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if not text:
            text = line
            continue
        joiner = " "
        left_plain = visible_text(text)
        right_plain = LEADING_TAG_RE.sub("", line)
        if left_plain.endswith("-") and re.match(r"^[a-z]", right_plain):
            left = re.search(r"([A-Za-z]+)-$", left_plain)
            right = re.match(r"([a-z]+)", right_plain)
            candidate = ((left.group(1) if left else "") + (right.group(1) if right else "")).lower()
            # Remove the hyphen while preserving any closing inline tags.
            replacement = "" if candidate in WRAP_WORDS else WRAP_MARK
            text = CLOSING_TAGS_TAIL_RE.sub(replacement, text)
            # Otherwise a provisional marker is resolved against the document
            # vocabulary after all pages are read.
            joiner = ""
        text = text + joiner + line
    joined = collapse_adjacent_styles(text)
    return joined if defer_hyphens else resolve_wrap_markers(joined, set())


def document_vocabulary(pages: list[dict]) -> set[str]:
    vocabulary: set[str] = set()
    for page in pages:
        for block in page["blocks"]:
            for token in re.findall(r"[A-Za-z]+", visible_text(block["text"])):
                if len(token) >= 3:
                    vocabulary.add(token.lower())
    return vocabulary


def resolve_wrap_markers(text: str, vocabulary: set[str]) -> str:
    def resolve(match: re.Match) -> str:
        joined = (match.group(1) + match.group(3)).lower()
        separator = "" if joined in vocabulary or joined in WRAP_WORDS else "-"
        return match.group(1) + separator + match.group(2) + match.group(3)
    return WRAP_MARK_RE.sub(resolve, text)


def clean_prose(text: str) -> str:
    text = text.translate(LIGATURES)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+([,.;:!?%)\]}])", r"\1", text)
    text = re.sub(r"([(\[{])\s+", r"\1", text)
    text = re.sub(r"\s+(</(?:sub|sup)>)", r"\1", text)
    text = re.sub(r"(<(?:sub|sup)>)\s+", r"\1", text)
    text = re.sub(r"</(sub|sup)><\1>", "", text)
    return text.strip()


def render_line(line: ET.Element, detect_scripts: bool = True) -> str:
    words = [e for e in list(line) if local(e.tag) == "word"]
    if not words:
        return ""
    heights = [number(w, "yMax") - number(w, "yMin") for w in words]
    centers = [(number(w, "yMax") + number(w, "yMin")) / 2 for w in words]
    base_height = statistics.median(heights)
    base_center = statistics.median(centers)
    out = ""
    previous: ET.Element | None = None
    for word, height, center in zip(words, heights, centers):
        raw = "".join(word.itertext()).strip()
        if not raw:
            continue
        is_candidate = bool(re.fullmatch(r"[\w+\-*/=<>]+", raw, re.UNICODE)) and len(raw) <= 16
        small = height < 0.82 * base_height and base_height > 2
        shifted = abs(center - base_center) > 0.10 * base_height
        script = ""
        if detect_scripts and is_candidate and small and shifted:
            script = "sub" if center > base_center else "sup"
        token = f"<{script}>{raw}</{script}>" if script else raw
        if not out:
            out = token
        else:
            gap = number(word, "xMin") - number(previous, "xMax")
            no_space = bool(script or re.match(r"^[,.;:!?%)\]}]", raw)
                            or raw.startswith("</") or gap < -0.05 * base_height)
            out += ("" if no_space else " ") + token
        previous = word
    return out


def _mixed_pdf_text(elem: ET.Element) -> str:
    """Keep pdftohtml's inline bold/italic while flattening links."""
    parts = [elem.text or ""]
    for child in list(elem):
        tag = local(child.tag)
        content = _mixed_pdf_text(child)
        parts.append(f"<{tag}>{content}</{tag}>" if tag in {"i", "b"} else content)
        parts.append(child.tail or "")
    return "".join(parts)


def _weighted_median(values: list[float], weights: list[int]) -> float:
    pairs = sorted(zip(values, weights), key=lambda pair: pair[0])
    total = sum(max(1, weight) for _, weight in pairs)
    cumulative = 0
    for value, weight in pairs:
        cumulative += max(1, weight)
        if cumulative * 2 > total:
            return value
    return pairs[-1][0] if pairs else 0.0


def _span_runs(source: Path, first_page: int | None, last_page: int | None) -> dict[int, dict]:
    """Extract font/run geometry; coordinates are normalized to bbox points."""
    if shutil.which("pdftohtml") is None:
        raise RuntimeError("pdftohtml is not installed")
    cmd = ["pdftohtml", "-xml", "-i", "-stdout"]
    if first_page is not None:
        cmd += ["-f", str(first_page)]
    if last_page is not None:
        cmd += ["-l", str(last_page)]
    cmd.append(str(source))
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode or not proc.stdout.strip():
        raise RuntimeError((proc.stderr or "empty pdftohtml XML output").strip()[:300])
    xml_text = re.sub("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "\ufffd", proc.stdout)
    root = ET.fromstring(xml_text)
    pages: dict[int, dict] = {}
    for page in (e for e in root.iter() if local(e.tag) == "page"):
        fonts = {e.attrib.get("id", ""): e.attrib for e in list(page) if local(e.tag) == "fontspec"}
        runs = []
        for elem in (e for e in list(page) if local(e.tag) == "text"):
            raw_with_space = _mixed_pdf_text(elem)
            raw = raw_with_space.strip()
            plain = re.sub(r"</?(?:i|b)>", "", raw)
            if not plain:
                continue
            font = fonts.get(elem.attrib.get("font", ""), {})
            if font.get("color", "").lower() in {"#fff", "#ffffff"}:
                continue
            left, top = float(elem.attrib["left"]), float(elem.attrib["top"])
            width, height = float(elem.attrib["width"]), float(elem.attrib["height"])
            runs.append({"raw": raw, "plain": plain, "bbox": [left, top, left + width, top + height],
                         "size": float(font.get("size", height)), "family": font.get("family", ""),
                         "leading_space": raw_with_space[:1].isspace(),
                         "trailing_space": raw_with_space[-1:].isspace()})
        pages[int(page.attrib["number"])] = {"width": float(page.attrib["width"]),
                                             "height": float(page.attrib["height"]), "runs": runs}
    return pages


STYLE_TAGS = {"b", "i", "u", "sc", "code"}


def collapse_adjacent_styles(text: str) -> str:
    """Merge per-word spans that share one style into a single styled run.

    pdftohtml emits one <text> per word for many PDFs, so an italic sentence
    otherwise becomes <i>word</i> <i>word</i> ... and an honest translation
    cannot reproduce the tag count. Merge only when the same style is already
    open, so an unbalanced input never turns into a dangling closer.
    """
    tokens = [token for token in re.findall(r"<[^>]+>|[^<]+", text) if token]
    stack: list[str] = []
    out: list[str] = []
    pending_space = ""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.isspace():
            pending_space += token
            index += 1
            continue
        match = re.fullmatch(r"<(/?)([A-Za-z][A-Za-z0-9-]*)([^>]*)>", token)
        if match is None:
            if pending_space:
                out.append(" " if pending_space.strip() == "" else pending_space)
                pending_space = ""
            out.append(token)
            index += 1
            continue
        closing, name = match.group(1) == "/", match.group(2).lower()
        if closing:
            if name in STYLE_TAGS and name not in stack:
                # The opening half lived on a line already processed as plain
                # text; a lone closer at the fragment boundary carries no style.
                index += 1
                continue
            # A closing tag immediately followed by the same opening tag is one
            # logical span split by the line/word extractor: keep it open.
            look = index + 1
            gap = ""
            while look < len(tokens) and tokens[look].isspace():
                gap += tokens[look]
                look += 1
            next_match = (re.fullmatch(r"<(/?)([A-Za-z][A-Za-z0-9-]*)([^>]*)>", tokens[look])
                          if look < len(tokens) else None)
            if (name in STYLE_TAGS and name in stack and next_match is not None
                    and not next_match.group(1) and next_match.group(2).lower() == name
                    and not next_match.group(3).rstrip().endswith("/")):
                if pending_space:
                    out.append(" ")
                    pending_space = ""
                if gap.strip() or gap:
                    out.append(" ")
                index = look + 1
                continue
            if pending_space:
                out.append(" " if pending_space.strip() == "" else pending_space)
                pending_space = ""
            out.append(token)
            if stack and stack[-1] == name:
                stack.pop()
            elif name in stack:
                while stack and stack[-1] != name:
                    closed = stack.pop()
                    out.append(f"</{closed}>")
                if stack:
                    stack.pop()
            index += 1
            continue
        if name in STYLE_TAGS and stack and stack[-1] == name and not pending_space:
            # The opener is duplicated because the previous line left it open.
            index += 1
            continue
        if pending_space:
            out.append(" " if pending_space.strip() == "" else pending_space)
            pending_space = ""
        out.append(token)
        if not match.group(3).rstrip().endswith("/"):
            stack.append(name)
        index += 1
    if pending_space:
        out.append(" " if pending_space.strip() == "" else pending_space)
    while stack:
        out.append(f"</{stack.pop()}>")
    return "".join(out)


def _render_span_line(line: ET.Element, runs: list[dict]) -> str:
    if not runs:
        return render_line(line)
    runs = sorted(runs, key=lambda run: (run["bbox"][0], run["bbox"][1]))
    sizes = [run["size"] for run in runs]
    weights = [max(1, len(run["plain"])) for run in runs]
    base_size = _weighted_median(sizes, weights)
    dominant = [run for run in runs if run["size"] >= 0.90 * base_size] or runs
    base_center = _weighted_median([(r["bbox"][1] + r["bbox"][3]) / 2 for r in dominant],
                                   [max(1, len(r["plain"])) for r in dominant])
    base_height = _weighted_median([r["bbox"][3] - r["bbox"][1] for r in dominant],
                                   [max(1, len(r["plain"])) for r in dominant])
    for run in runs:
        run["script"] = ""
        center = (run["bbox"][1] + run["bbox"][3]) / 2
        candidate = bool(run.get("allow_script", True) and re.fullmatch(r"[\w+\-*/=<>Α-Ωα-ω]+", run["plain"], re.UNICODE)) and len(run["plain"]) <= 16
        small = run["size"] < 0.82 * base_size and base_size > 2
        shifted = abs(center - base_center) > 0.08 * base_height
        if candidate and small and shifted:
            run["script"] = "sub" if center > base_center else "sup"
        # Month names in arXiv/date stamps are not mathematical superscripts.
        if re.fullmatch(r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*", run["plain"], re.I):
            if any(re.fullmatch(r"(?:19|20)?\d{2}", other["plain"]) for other in runs):
                run["script"] = ""
    # A stacked pair after a prose word is commonly a fraction, not chained
    # sub/superscripts. Single-letter mathematical bases remain eligible.
    for sup in [r for r in runs if r["script"] == "sup"]:
        for sub in [r for r in runs if r["script"] == "sub"]:
            overlap = max(0.0, min(sup["bbox"][2], sub["bbox"][2]) - max(sup["bbox"][0], sub["bbox"][0]))
            min_width = max(0.1, min(sup["bbox"][2] - sup["bbox"][0], sub["bbox"][2] - sub["bbox"][0]))
            if overlap / min_width < 0.4:
                continue
            left = min(sup["bbox"][0], sub["bbox"][0])
            preceding = [r["plain"] for r in dominant if r["bbox"][0] < left - 0.05 * base_height]
            last_word = re.findall(r"[A-Za-z]+", " ".join(preceding))
            if last_word and len(last_word[-1]) >= 2:
                sup["script"] = sub["script"] = ""
                sup["fraction"] = sub["fraction"] = True
                sup["fraction_role"] = "numerator"
                sub["fraction_role"] = "denominator"
                sub["fraction_separator"] = True
    # Horizontal centers may differ for a wide numerator and denominator. Once
    # a stacked pair is identified, semantic vertical order overrides x order.
    for idx in range(len(runs) - 1):
        if (runs[idx].get("fraction_role") == "denominator"
                and runs[idx + 1].get("fraction_role") == "numerator"):
            runs[idx], runs[idx + 1] = runs[idx + 1], runs[idx]
    out = ""
    previous: dict | None = None
    for run in runs:
        raw, script = run["raw"], run["script"]
        # Suppress common plot-label false positives such as "3×3," + "64".
        if script and re.fullmatch(r"[+-]?\d+", run["plain"]) and previous:
            if re.search(r"[,;×xX]\s*$", previous["plain"]):
                script = ""
        family = run["family"].lower()
        if "<i>" not in raw and ("ital" in family or "oblique" in family):
            raw = f"<i>{raw}</i>"
        if "<b>" not in raw and ("bold" in family or "-bd" in family):
            raw = f"<b>{raw}</b>"
        token = f"<{script}>{raw}</{script}>" if script else raw
        if not out:
            out = token
        else:
            gap = run["bbox"][0] - previous["bbox"][2]
            if run.get("fraction") and previous.get("fraction"):
                out += "/" + token
                run["script"] = script
                previous = run
                continue
            no_space = bool(script or previous.get("script") or re.match(r"^[,.;:!?%)\]}]", run["plain"])
                            or gap < 0.12 * base_height)
            if run.get("leading_space") or previous.get("trailing_space") or (
                    run.get("fraction") and not previous.get("fraction")):
                no_space = False
            out += ("" if no_space else " ") + token
        run["script"] = script
        previous = run
    return collapse_adjacent_styles(out)


def _word_runs(line: ET.Element) -> list[dict]:
    runs = []
    for word in (e for e in list(line) if local(e.tag) == "word"):
        raw = "".join(word.itertext()).strip()
        if not raw:
            continue
        box = [number(word, key) for key in ("xMin", "yMin", "xMax", "yMax")]
        runs.append({"raw": raw, "plain": raw, "bbox": box, "size": box[3] - box[1],
                     "family": "", "leading_space": False, "trailing_space": False,
                     "allow_script": False})
    return runs


def _line_clusters(lines: list[ET.Element]) -> list[list[ET.Element]]:
    """Join only vertically overlapping pseudo-lines (scripts/fractions)."""
    clusters: list[list[ET.Element]] = []
    boxes: list[list[float]] = []
    for line in lines:
        box = [number(line, key) for key in ("xMin", "yMin", "xMax", "yMax")]
        if clusters:
            other = boxes[-1]
            overlap = max(0.0, min(box[3], other[3]) - max(box[1], other[1]))
            min_height = max(0.1, min(box[3] - box[1], other[3] - other[1]))
            if overlap / min_height >= 0.35:
                clusters[-1].append(line)
                boxes[-1] = [min(box[0], other[0]), min(box[1], other[1]),
                             max(box[2], other[2]), max(box[3], other[3])]
                continue
        clusters.append([line])
        boxes.append(box)
    return clusters


def span_character_match(bbox_text: str, rendered: str, runs: list[dict]) -> bool:
    """Allow only reordering and explicitly marked fraction separators."""
    span_plain = re.sub(r"<[^>]+>", "", rendered)
    bbox_chars = Counter(re.sub(r"\s+", "", bbox_text))
    inserted_slashes = sum(bool(run.get("fraction_separator")) for run in runs)
    expected = bbox_chars + Counter({"/": inserted_slashes})
    return expected == Counter(re.sub(r"\s+", "", span_plain))


def reading_order(blocks: list[dict], width: float, height: float) -> list[dict]:
    """Order two-column pages without interleaving columns.

    Full-width blocks form horizontal bands. Within each band the complete left
    column precedes the complete right column. A bottom band present at the same
    vertical position in both columns is deferred until after the main columns,
    including a narrow heading immediately above it. Single-column pages retain
    Poppler's order. Original block IDs remain unchanged for evidence locators.
    """
    if len(blocks) < 4:
        return blocks

    def is_narrow(block: dict) -> bool:
        x0, y0, x1, y1 = block["bbox"]
        return (x1 - x0) < 0.48 * width and y0 < 0.92 * height

    narrow = [b for b in blocks if is_narrow(b)]
    left = [b for b in narrow if (b["bbox"][0] + b["bbox"][2]) / 2 < width / 2]
    right = [b for b in narrow if (b["bbox"][0] + b["bbox"][2]) / 2 >= width / 2]
    if len(left) < 2 or len(right) < 2:
        return blocks
    left_span = (min(b["bbox"][1] for b in left), max(b["bbox"][3] for b in left))
    right_span = (min(b["bbox"][1] for b in right), max(b["bbox"][3] for b in right))
    overlap = max(0.0, min(left_span[1], right_span[1]) - max(left_span[0], right_span[0]))
    if overlap < 0.12 * min(left_span[1] - left_span[0], right_span[1] - right_span[0]):
        return blocks

    def column_order(items: list[dict]) -> list[dict]:
        l = sorted((b for b in items if (b["bbox"][0] + b["bbox"][2]) / 2 < width / 2),
                   key=lambda b: (b["bbox"][1], b["bbox"][0], b["block"]))
        r = sorted((b for b in items if (b["bbox"][0] + b["bbox"][2]) / 2 >= width / 2),
                   key=lambda b: (b["bbox"][1], b["bbox"][0], b["block"]))
        return l + r

    # Detect a bibliography/notes strip spanning the bottom of both columns.
    # The heading itself may be narrow and up to one text line above the strip,
    # so requiring aligned y0 across *all* bottom blocks would miss it. Pairing
    # left/right blocks avoids that failure and excludes the footer region.
    bottom_pairs = [
        (min(l["bbox"][1], r["bbox"][1]), l["block"], r["block"])
        for l in left for r in right
        if min(l["bbox"][1], r["bbox"][1]) >= 0.80 * height
        and max(l["bbox"][1], r["bbox"][1]) < 0.92 * height
        and abs(l["bbox"][1] - r["bbox"][1]) < 8.0
    ]
    bottom_y = min((pair[0] for pair in bottom_pairs), default=None)
    deferred: list[dict] = []
    if bottom_y is not None:
        cutoff = bottom_y - 24.0
        deferred = [b for b in narrow if b["bbox"][1] >= cutoff]

    full = sorted((b for b in blocks if b not in narrow and b["bbox"][1] < 0.92 * height),
                  key=lambda b: (b["bbox"][1], b["block"]))
    footers = sorted((b for b in blocks if b["bbox"][1] >= 0.92 * height),
                     key=lambda b: (b["bbox"][1], b["block"]))
    remaining = [b for b in narrow if b not in deferred]
    ordered: list[dict] = []
    for band in full:
        band_width = band["bbox"][2] - band["bbox"][0]
        if band_width >= 0.60 * width:
            # A page-spanning heading such as References belongs after all column
            # blocks that start above it, even when a long right-column paragraph
            # extends below its top. Center-based comparison previously moved that
            # paragraph after the heading and silently classified it as a citation.
            before = [b for b in remaining if b["bbox"][1] < band["bbox"][1]]
        else:
            before = [b for b in remaining if (b["bbox"][1] + b["bbox"][3]) / 2 < band["bbox"][1]]
        if before:
            ordered.extend(column_order(before))
            remaining = [b for b in remaining if b not in before]
        ordered.append(band)
    ordered.extend(column_order(remaining))
    ordered.extend(column_order(deferred))
    ordered.extend(footers)
    return ordered


def extract_pdf(path: str | Path, first_page: int | None = None,
                last_page: int | None = None) -> dict:
    if shutil.which("pdftotext") is None:
        raise RuntimeError("pdftotext is required for PDF extraction; XML input needs no external program")
    source = Path(path)
    with tempfile.TemporaryDirectory(prefix="paper2cn-bbox-") as tmp:
        target = Path(tmp) / "layout.html"
        cmd = ["pdftotext", "-bbox-layout"]
        if first_page is not None:
            cmd += ["-f", str(first_page)]
        if last_page is not None:
            cmd += ["-l", str(last_page)]
        cmd += [str(source), str(target)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode or not target.exists():
            detail = (proc.stderr or proc.stdout or "no bbox output").strip()
            raise RuntimeError(f"pdftotext -bbox-layout failed: {detail}")
        try:
            # Poppler faithfully emits some PDF control glyphs (for example 0x01
            # around math operators), which are not legal XML 1.0 characters.
            # Remove only those controls before parsing; ordinary Unicode and PUA
            # glyphs remain visible for later extraction warnings.
            xml_text = target.read_text(encoding="utf-8", errors="replace")
            xml_text = re.sub(
                "[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]",
                "\ufffd", xml_text)
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            raise RuntimeError(f"could not parse pdftotext bbox output: {exc}") from exc

    span_pages: dict[int, dict] = {}
    span_backend_status = "bbox_word_fallback"
    span_backend_warning = ""
    try:
        span_pages = _span_runs(source, first_page, last_page)
        if span_pages:
            span_backend_status = "poppler_pdftohtml_spans"
    except (RuntimeError, ET.ParseError, KeyError, ValueError) as exc:
        span_backend_warning = f"span extraction unavailable; conservative word-level fallback used: {exc}"

    pages: list[dict] = []
    for page_index, page in enumerate((e for e in root.iter() if local(e.tag) == "page"),
                                      start=first_page or 1):
        page_lines = [line for line in page.iter() if local(line.tag) == "line"]
        assignments: dict[int, list[dict]] = {}
        span_page = span_pages.get(page_index)
        if span_page and span_page["width"] > 0:
            scale = number(page, "width") / span_page["width"]
            for original in span_page["runs"]:
                run = dict(original)
                run["bbox"] = [value * scale for value in original["bbox"]]
                run["size"] = original["size"] * scale
                best_line, best_overlap = None, 0.0
                run_height = max(0.1, run["bbox"][3] - run["bbox"][1])
                for line in page_lines:
                    line_box = [number(line, key) for key in ("xMin", "yMin", "xMax", "yMax")]
                    horizontal = max(0.0, min(run["bbox"][2], line_box[2]) - max(run["bbox"][0], line_box[0]))
                    vertical_text_run = original["bbox"][2] - original["bbox"][0] <= 0.1
                    vertical_bbox_line = line_box[3] - line_box[1] > 3 * max(1.0, line_box[2] - line_box[0])
                    if horizontal <= 0 and not (vertical_text_run and vertical_bbox_line
                                                and line_box[0] - 2 <= run["bbox"][0] <= line_box[2] + 2):
                        continue
                    vertical = max(0.0, min(run["bbox"][3], line_box[3]) - max(run["bbox"][1], line_box[1]))
                    overlap = vertical / run_height
                    if overlap > best_overlap:
                        best_line, best_overlap = line, overlap
                if best_line is not None and best_overlap >= 0.20:
                    assignments.setdefault(id(best_line), []).append(run)
        blocks: list[dict] = []
        # Poppler emits blocks in reading order, including detected columns. Keep
        # that order rather than sorting by y, which would interleave two columns.
        for block_index, block in enumerate((e for e in page.iter() if local(e.tag) == "block"), 1):
            source_lines = [line for line in list(block) if local(line.tag) == "line"]
            if not span_page:
                visual_lines = [render_line(line) for line in source_lines]
            else:
                visual_lines = []
                for cluster in _line_clusters(source_lines):
                    bbox_fallback = join_visual_lines([render_line(line, detect_scripts=False) for line in cluster],
                                                       defer_hyphens=True)
                    cluster_runs = []
                    for line in cluster:
                        cluster_runs.extend(assignments.get(id(line)) or _word_runs(line))
                    rendered = _render_span_line(cluster[0], cluster_runs)
                    visual_lines.append(rendered if span_character_match(bbox_fallback, rendered, cluster_runs)
                                        else bbox_fallback)
            text = clean_prose(join_visual_lines([line for line in visual_lines if line], defer_hyphens=True))
            if not text:
                continue
            blocks.append({
                "page": page_index,
                "block": block_index,
                "locator": f"pdf:page[{page_index}]/block[{block_index}]",
                "text": text,
                "bbox": [number(block, key) for key in ("xMin", "yMin", "xMax", "yMax")],
                "page_width": number(page, "width"),
                "page_height": number(page, "height"),
            })
        blocks = reading_order(blocks, number(page, "width"), number(page, "height"))
        combined: list[dict] = []
        pending_heading: dict | None = None
        for block in blocks:
            if re.fullmatch(r"(?:\d{1,2}(?:\.\d{1,2}){0,3}|[A-Z](?:\.\d+)?)", block["text"]):
                if pending_heading is not None:
                    combined.append(pending_heading)
                pending_heading = block
                continue
            if pending_heading is not None:
                title_candidate = (len(block["text"]) <= 140 and not re.search(r"[.!?。！？]", block["text"])
                                   and re.search(r"[A-Za-z\u3400-\u9fff]", block["text"]))
                letter_prefix = bool(re.match(r"^[A-Z](?:\.\d+)?$", pending_heading["text"]))
                if letter_prefix:
                    letters = re.sub(r"[^A-Za-z]", "", block["text"])
                    title_candidate = title_candidate and bool(letters) and letters.isupper()
                if title_candidate:
                    number_box = pending_heading["bbox"]
                    title_box = block["bbox"]
                    same_line = abs(number_box[1] - title_box[1]) < 4.0 and min(number_box[3], title_box[3]) > max(number_box[1], title_box[1])
                    adjacent = -5.0 <= title_box[0] - number_box[2] < 45.0
                    title_candidate = same_line and adjacent
                if title_candidate:
                    block = dict(block)
                    block["text"] = pending_heading["text"] + " " + block["text"]
                    block["locator"] = pending_heading["locator"] + "+" + block["locator"].split("/")[-1]
                    combined.append(block)
                    pending_heading = None
                    continue
                combined.append(pending_heading)
                pending_heading = None
            combined.append(block)
        if pending_heading is not None:
            combined.append(pending_heading)
        blocks = combined
        pages.append({"page": page_index, "width": number(page, "width"),
                      "height": number(page, "height"), "blocks": blocks})
    vocabulary = document_vocabulary(pages)
    for page in pages:
        for block in page["blocks"]:
            if WRAP_MARK in block["text"]:
                block["text"] = resolve_wrap_markers(block["text"], vocabulary)
    page_chars = [sum(len(b["text"]) for b in p["blocks"]) for p in pages]
    substantive = [n for n in page_chars if n >= 20]
    low_text_pages = [p["page"] for p, n in zip(pages, page_chars)
                      if substantive and n < 80 and n < 0.15 * statistics.median(substantive)]
    no_text = bool(pages) and sum(page_chars) == 0
    if no_text:
        low_text_pages = [p["page"] for p in pages]
    return {"format": "pdf-bbox-layout", "pages": pages,
            "page_chars": page_chars, "low_text_pages": low_text_pages,
            "span_backend_status": span_backend_status,
            "span_backend_warning": span_backend_warning,
            "text_layer_status": "no_text_layer" if no_text else ("partial" if low_text_pages else "present")}


def _main() -> None:
    import json
    import sys
    if len(sys.argv) != 2:
        raise SystemExit("usage: python pdf_layout.py paper.pdf")
    data = extract_pdf(sys.argv[1])
    blocks = [b for p in data["pages"] for b in p["blocks"]]
    print(json.dumps({"pages": len(data["pages"]), "blocks": len(blocks),
                      "low_text_pages": data["low_text_pages"],
                      "sub_tags": sum(b["text"].count("<sub>") for b in blocks),
                      "sup_tags": sum(b["text"].count("<sup>") for b in blocks),
                      "max_block_chars": max((len(b["text"]) for b in blocks), default=0)},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main()
