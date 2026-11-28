"""Namespace-agnostic JATS extraction using only Python's standard library.

The module returns structural blocks; sentence segmentation is intentionally left
to littrans.py so PDF and XML share one segmentation and audit implementation.
"""
from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].replace("_", "-")


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _render_inline(elem: ET.Element) -> str:
    """Recursive mixed-content renderer; only the outer call strips edges."""
    parts: list[str] = []
    if elem.text:
        parts.append(escape(elem.text))
    for child in list(elem):
        tag = local(child.tag)
        if tag == "alternatives":
            choices = list(child)
            preferred = next((e for e in choices if local(e.tag) == "tex-math"), None)
            if preferred is None:
                preferred = next((e for e in choices if local(e.tag) == "math"), None)
            if preferred is None and choices:
                preferred = choices[0]
            if preferred is not None:
                selected = _render_inline(preferred)
                if local(preferred.tag) == "tex-math":
                    selected = f"<tex-math>{selected}</tex-math>"
                parts.append(selected)
            else:
                parts.append(escape(child.text or ""))
            if child.tail:
                parts.append(escape(child.tail))
            continue
        content = _render_inline(child)
        if tag in {"sub", "sup"}:
            parts.append(f"<{tag}>{content}</{tag}>")
        elif tag == "italic":
            parts.append(f"<i>{content}</i>")
        elif tag in {"bold", "strong"}:
            parts.append(f"<b>{content}</b>")
        elif tag == "monospace":
            parts.append(f"<code>{content}</code>")
        elif tag == "underline":
            parts.append(f"<u>{content}</u>")
        elif tag == "sc":
            parts.append(f"<sc>{content}</sc>")
        elif tag == "named-content":
            content_type = child.attrib.get("content-type", "")
            parts.append(f"<span data-type={quoteattr(content_type)}>{content}</span>")
        elif tag in {"inline-formula", "tex-math"}:
            parts.append(f"<{tag}>{content}</{tag}>")
        elif tag == "xref":
            rid = child.attrib.get("rid", "")
            parts.append(f"<xref rid={quoteattr(rid)}>{content}</xref>")
        elif tag == "ext-link":
            uri = child.attrib.get("{http://www.w3.org/1999/xlink}href", child.attrib.get("href", ""))
            # Visible text is authoritative; retain the URI only when it is absent.
            parts.append(content or uri)
        elif tag in {"break", "hr"}:
            parts.append(" ")
        else:
            parts.append(content)
        if child.tail:
            parts.append(escape(child.tail))
    return re.sub(r"\s+", " ", "".join(parts))


def render_inline(elem: ET.Element) -> str:
    """Render JATS inline semantics without losing tag-edge spaces."""
    return clean_text(_render_inline(elem))


def direct_text(elem: ET.Element | None) -> str:
    return render_inline(elem) if elem is not None else ""


def first_desc(root: ET.Element, name: str) -> ET.Element | None:
    return next((e for e in root.iter() if local(e.tag) == name), None)


def children(elem: ET.Element, name: str) -> list[ET.Element]:
    return [e for e in list(elem) if local(e.tag) == name]


def descendant_blocks(elem: ET.Element, name: str) -> list[ET.Element]:
    return [e for e in elem.iter() if local(e.tag) == name]


def block(locator: str, role: str, section: str, text: str,
          xml_id: str | None = None) -> dict:
    return {
        "locator": locator,
        "role": role,
        "section": section,
        "text": clean_text(text),
        "printed_page": None,
        "xml_id": xml_id,
    }


def _caption(parent: ET.Element, locator: str, section: str,
             xml_id: str | None, label_role: str = "table_label") -> list[dict]:
    out: list[dict] = []
    label = next((e for e in list(parent) if local(e.tag) == "label"), None)
    if label is not None and direct_text(label):
        out.append(block(f"{locator}/label", label_role, section,
                         direct_text(label), xml_id))
    caption = next((e for e in list(parent) if local(e.tag) == "caption"), None)
    if caption is None:
        return out
    title = next((e for e in list(caption) if local(e.tag) == "title"), None)
    title_text = direct_text(title)
    if title_text:
        out.append(block(f"{locator}/caption/title", "caption_title", section,
                         title_text, xml_id))
    paragraphs = descendant_blocks(caption, "p")
    if paragraphs:
        for idx, para in enumerate(paragraphs, 1):
            text = direct_text(para)
            if text:
                out.append(block(f"{locator}/caption/p[{idx}]", "caption",
                                 section, text, xml_id))
    else:
        caption_text = direct_text(caption)
        if title_text and caption_text.startswith(title_text):
            caption_text = caption_text[len(title_text):].strip()
        if caption_text:
            out.append(block(f"{locator}/caption", "caption", section,
                             caption_text, xml_id))
    return out


def extract_jats(path: str | Path) -> dict:
    """Extract structural, addressable blocks from a JATS article.

    Unsupported/non-JATS XML fails explicitly rather than degrading to one long
    plain-text record. No network access or DTD retrieval is performed.
    """
    source_path = Path(path)
    try:
        root = ET.parse(source_path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"XML parse failed: {exc}") from exc
    if local(root.tag) not in {"article", "article-set"}:
        raise ValueError(f"unsupported XML root <{local(root.tag)}>; expected JATS article")

    if local(root.tag) == "article-set":
        articles = [e for e in root.iter() if local(e.tag) == "article"]
        if len(articles) != 1:
            raise ValueError(f"article-set contains {len(articles)} articles; process one article at a time to avoid silent omission")
        article = articles[0]
    else:
        article = root
    meta = first_desc(article, "article-meta")
    title_elem = first_desc(meta, "article-title") if meta is not None else None
    doi = ""
    journal = ""
    if meta is not None:
        doi_elem = next((e for e in meta.iter()
                         if local(e.tag) == "article-id" and e.attrib.get("pub-id-type") == "doi"), None)
        doi = direct_text(doi_elem)
    journal_meta = first_desc(article, "journal-meta")
    if journal_meta is not None:
        journal_title = first_desc(journal_meta, "journal-title")
        journal = direct_text(journal_title)

    blocks: list[dict] = []
    if title_elem is not None and direct_text(title_elem):
        blocks.append(block("front/article-meta/title-group/article-title", "title", "",
                            direct_text(title_elem)))
    if meta is not None:
        for aidx, abstract in enumerate([e for e in list(meta) if local(e.tag) == "abstract"], 1):
            base = f"front/article-meta/abstract[{aidx}]"
            section = direct_text(next((e for e in list(abstract) if local(e.tag) == "title"), None))
            paras = descendant_blocks(abstract, "p")
            if paras:
                for pidx, para in enumerate(paras, 1):
                    if direct_text(para):
                        blocks.append(block(f"{base}/p[{pidx}]", "abstract", section or "Abstract",
                                            direct_text(para)))
            elif direct_text(abstract):
                blocks.append(block(base, "abstract", section or "Abstract", direct_text(abstract)))

    processed_floats: set[int] = set()
    unsupported_containers: list[dict] = []
    image_tables: list[dict] = []
    unnamed_fig_counter = 0
    unnamed_table_counter = 0
    unnamed_supplementary_counter = 0

    def supplementary_id(elem: ET.Element) -> str:
        nonlocal unnamed_supplementary_counter
        xml_id = elem.attrib.get("id")
        if not xml_id:
            unnamed_supplementary_counter += 1
            xml_id = f"unnamed-supplementary-material-{unnamed_supplementary_counter}"
        return xml_id

    def emit_fig(child: ET.Element, section: str, fallback_idx: int) -> None:
        nonlocal unnamed_fig_counter
        xml_id = child.attrib.get("id")
        if not xml_id:
            unnamed_fig_counter += 1
            xml_id = f"unnamed-fig-{unnamed_fig_counter}"
        fig_loc = f"fig:{xml_id}"
        blocks.extend(_caption(child, fig_loc, section, xml_id, "figure_label"))
        for fnidx, fn in enumerate(descendant_blocks(child, "fn"), 1):
            if direct_text(fn):
                blocks.append(block(f"{fig_loc}/fn[{fnidx}]", "note", section,
                                    direct_text(fn), xml_id))
        processed_floats.add(id(child))

    def emit_table(child: ET.Element, section: str, fallback_idx: int) -> None:
        nonlocal unnamed_table_counter
        xml_id = child.attrib.get("id")
        if not xml_id:
            unnamed_table_counter += 1
            xml_id = f"unnamed-table-{unnamed_table_counter}"
        table_loc = f"table-wrap:{xml_id}"
        blocks.extend(_caption(child, table_loc, section, xml_id))
        table = first_desc(child, "table")
        row_count = 0
        if table is not None:
            for ridx, row in enumerate(descendant_blocks(table, "tr"), 1):
                row_count += 1
                cells = [e for e in list(row) if local(e.tag) in {"td", "th"}]
                for cidx, cell in enumerate(cells, 1):
                    if direct_text(cell):
                        blocks.append(block(f"{table_loc}/table/row[{ridx}]/cell[{cidx}]",
                                            "table_cell", section, direct_text(cell), xml_id))
        # P0-5: an image-only table (graphic, zero rows) cannot be read from XML;
        # record it explicitly so coverage never silently claims the cells.
        graphic = first_desc(child, "graphic")
        if graphic is not None and row_count == 0:
            href = graphic.attrib.get("{http://www.w3.org/1999/xlink}href", graphic.attrib.get("href", ""))
            image_tables.append({"tag": "table_body_is_image", "locator": table_loc,
                                 "graphic": href, "rows": row_count})
        for fidx, foot in enumerate(descendant_blocks(child, "table-wrap-foot"), 1):
            for pidx, para in enumerate(descendant_blocks(foot, "p"), 1):
                if direct_text(para):
                    blocks.append(block(f"{table_loc}/table-wrap-foot[{fidx}]/p[{pidx}]",
                                        "note", section, direct_text(para), xml_id))
        processed_floats.add(id(child))

    def process_container(container: ET.Element, base: str, section: str) -> None:
        counts: dict[str, int] = {}
        for child in list(container):
            tag = local(child.tag)
            if tag == "p":
                counts[tag] = counts.get(tag, 0) + 1
                if direct_text(child):
                    blocks.append(block(f"{base}/p[{counts[tag]}]", "body", section,
                                        direct_text(child)))
            elif tag == "sec":
                counts[tag] = counts.get(tag, 0) + 1
                sec_base = f"{base}/sec[{counts[tag]}]"
                title = next((e for e in list(child) if local(e.tag) == "title"), None)
                sec_title = direct_text(title) or section
                if title is not None and direct_text(title):
                    blocks.append(block(f"{sec_base}/title", "section_title", section,
                                        direct_text(title)))
                process_container(child, sec_base, sec_title)
            elif tag == "fig":
                counts[tag] = counts.get(tag, 0) + 1
                emit_fig(child, section, counts[tag])
            elif tag == "table-wrap":
                counts[tag] = counts.get(tag, 0) + 1
                emit_table(child, section, counts[tag])
            elif tag in {"list", "list-item", "floats-group", "statement", "boxed-text",
                         "disp-quote", "def-list", "app", "speech", "verse-group"}:
                counts[tag] = counts.get(tag, 0) + 1
                process_container(child, f"{base}/{tag}[{counts[tag]}]", section)
            elif tag == "fn":
                counts[tag] = counts.get(tag, 0) + 1
                if direct_text(child):
                    blocks.append(block(f"{base}/fn[{counts[tag]}]", "note", section,
                                        direct_text(child)))
            elif tag == "supplementary-material":
                counts[tag] = counts.get(tag, 0) + 1
                supplement_locator = f"{base}/supplementary-material[{counts[tag]}]"
                xml_id = supplementary_id(child)
                supplement = _caption(child, supplement_locator, section,
                                      xml_id, "note")
                for item in supplement:
                    item["role"] = "note"
                blocks.extend(supplement)
                if not supplement and direct_text(child):
                    blocks.append(block(supplement_locator, "note", section,
                                        direct_text(child), xml_id))
            elif tag not in {"title", "label", "caption", "table", "graphic", "inline-graphic"} and direct_text(child):
                unsupported_containers.append({"tag": tag, "locator": base,
                                               "characters": len(direct_text(child))})

    body = next((e for e in list(article) if local(e.tag) == "body"), None)
    if body is not None:
        process_container(body, "body", "")

    # Floats occasionally occur outside body; process only nodes not visited above.
    for idx, fig in enumerate(descendant_blocks(article, "fig"), 1):
        if id(fig) not in processed_floats:
            emit_fig(fig, "", idx)
    for idx, table in enumerate(descendant_blocks(article, "table-wrap"), 1):
        if id(table) not in processed_floats:
            emit_table(table, "", idx)

    back = next((e for e in list(article) if local(e.tag) == "back"), None)
    if back is not None:
        for container in list(back):
            tag = local(container.tag)
            if tag in {"ack", "notes", "app-group"}:
                for pidx, para in enumerate(descendant_blocks(container, "p"), 1):
                    if direct_text(para):
                        blocks.append(block(f"back/{tag}/p[{pidx}]", "note", tag,
                                            direct_text(para)))
            elif tag == "ref-list":
                for ridx, ref in enumerate(children(container, "ref"), 1):
                    xml_id = ref.attrib.get("id")
                    citation = next((e for e in list(ref)
                                     if local(e.tag) in {"mixed-citation", "element-citation", "nlm-citation"}), None)
                    text = direct_text(citation if citation is not None else ref)
                    if text:
                        kind = local(citation.tag) if citation is not None else "citation"
                        blocks.append(block(f"back/ref-list/ref[{ridx}]/{kind}", "reference",
                                            "References", text, xml_id))
            elif tag == "supplementary-material":
                # Publisher XML sometimes places supplementary captions directly
                # under <back>; an unvisited container would silently vanish.
                index = list(back).index(container) + 1
                supplement_locator = f"back/supplementary-material[{index}]"
                xml_id = supplementary_id(container)
                supplement = _caption(container, supplement_locator, tag,
                                      xml_id, "note")
                for item in supplement:
                    item["role"] = "note"
                blocks.extend(supplement)
                if not supplement and direct_text(container):
                    blocks.append(block(supplement_locator, "note", tag,
                                        direct_text(container), xml_id))
            elif tag == "floats-group":
                index = list(back).index(container) + 1
                process_container(container, f"back/floats-group[{index}]", tag)
    if not blocks:
        raise ValueError("JATS parsed successfully but no translatable blocks were found")
    seen_locators: set[str] = set()
    duplicate_locators: set[str] = set()
    for item in blocks:
        if item["locator"] in seen_locators:
            duplicate_locators.add(item["locator"])
        seen_locators.add(item["locator"])
    if duplicate_locators:
        raise ValueError(f"duplicate JATS locators would make evidence ambiguous: {sorted(duplicate_locators)}")
    all_text = "\n".join(b["text"] for b in blocks)
    source_xref_count = sum(1 for e in article.iter() if local(e.tag) == "xref")
    source_italic_count = sum(1 for e in article.iter() if local(e.tag) == "italic")
    extraction_stats = {
        "source_xref_count": source_xref_count,
        "extracted_xref_count": all_text.count("<xref "),
        "source_italic_count": source_italic_count,
        "extracted_italic_count": all_text.count("<i>"),
        "unsupported_containers": unsupported_containers,
        "image_tables": image_tables,
        "default_exclusion": "Author/contribution and journal metadata are not emitted as translation blocks; their inline elements account for the source-versus-extracted difference. No body/caption/reference xref is intentionally excluded.",
    }
    return {
        "format": "jats",
        "article_metadata": {"title": direct_text(title_elem), "doi": doi, "journal": journal},
        "blocks": blocks,
        "extraction_stats": extraction_stats,
    }


def inventory_containers(path: str | Path) -> list[dict]:
    """Independently list translatable units inside fig/table/supplement floats.

    This walk does not reuse the extraction traversal, so a container that the
    extractor skips still appears in the denominator.
    """
    root = ET.parse(Path(path)).getroot()
    article = root
    if local(root.tag) == "article-set":
        articles = [e for e in root.iter() if local(e.tag) == "article"]
        if len(articles) != 1:
            raise ValueError("article-set must contain exactly one article for inventory")
        article = articles[0]
    inventory: list[dict] = []
    # Match the extractor's per-kind anonymous IDs (unnamed-fig-N /
    # unnamed-table-N) so independent inventory keys stay comparable.
    unnamed: dict[str, int] = {"fig": 0, "table-wrap": 0, "supplementary-material": 0}
    for elem in article.iter():
        tag = local(elem.tag)
        if tag not in unnamed:
            continue
        xml_id = elem.attrib.get("id")
        if not xml_id:
            unnamed[tag] += 1
            prefix = "fig" if tag == "fig" else "table" if tag == "table-wrap" else "supplementary-material"
            xml_id = f"unnamed-{prefix}-{unnamed[tag]}"
        units: list[str] = []
        label = next((e for e in list(elem) if local(e.tag) == "label"), None)
        if label is not None and direct_text(label):
            units.append("label")
        caption = next((e for e in list(elem) if local(e.tag) == "caption"), None)
        if caption is not None:
            title = next((e for e in list(caption) if local(e.tag) == "title"), None)
            title_text = direct_text(title)
            if title_text:
                units.append("caption/title")
            paragraphs = descendant_blocks(caption, "p")
            if paragraphs:
                for idx, para in enumerate(paragraphs, 1):
                    if direct_text(para):
                        units.append(f"caption/p[{idx}]")
            else:
                # Mirror _caption: a caption whose only text is its <title> is
                # already counted as caption/title, not as a second unit.
                remainder = direct_text(caption)
                if title_text and remainder.startswith(title_text):
                    remainder = remainder[len(title_text):].strip()
                if remainder:
                    units.append("caption")
        if units:
            inventory.append({"xml_id": xml_id, "kind": tag, "units": units})
    return inventory


def _main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python jats.py article.xml")
    data = extract_jats(sys.argv[1])
    figs = sorted({b["xml_id"] for b in data["blocks"] if b["xml_id"] and b["locator"].startswith("fig:")})
    print(f"title={data['article_metadata']['title']}")
    print(f"doi={data['article_metadata']['doi']}")
    print(f"blocks={len(data['blocks'])} figures={len(figs)} max_block_chars={max(map(lambda b: len(b['text']), data['blocks']))}")
    for fig in figs:
        selected = [b for b in data["blocks"] if b["xml_id"] == fig and b["locator"].startswith("fig:")]
        print(f"{fig}: {len(selected)} blocks; " + ", ".join(b["locator"] for b in selected))


if __name__ == "__main__":
    _main()
