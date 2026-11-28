#!/usr/bin/env python3
"""Deterministic adversarial regression tests for paper2cn-evidence.

All linguistic fixtures are synthetic regression inputs, not official cases or
translation-quality benchmarks. Run: python scripts/selftest.py
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path

import littrans as lt
import pdf_layout as pl


FAILURES: list[str] = []
TESTS = 0


def check(condition: bool, name: str, detail: str = "") -> None:
    global TESTS
    TESTS += 1
    if not condition:
        FAILURES.append(name + ((": " + detail) if detail else ""))


def sentence(sid: str, text: str, **kwargs) -> dict:
    return {"id": sid, "sentence_id": sid, "paragraph_id": "P00001",
            "locator": kwargs.pop("locator", "test:p[1]"),
            "xml_locator": kwargs.pop("xml_locator", "test:p[1]"),
            "page_start": 1, "page_end": 1, "printed_page": None,
            "section": "Test", "role": "body", "source_text": text,
            "requires_manual_segmentation": False, "subsentence_count": 1, **kwargs}


def translation(sid: str, target: str, status: str = "translated", **kwargs) -> dict:
    return {"sentence_id": sid, "target_text": target, "status": status, **kwargs}


def run_audit(tmp: Path, sentences: list[dict], translations: list[dict],
              terms: list[dict], scope_ids: list[str] | None = None,
              review_rows: list[dict] | None = None,
              resolutions: list[dict] | None = None,
              source_extra: dict | None = None) -> dict:
    source = {"sentences": sentences, "scope_manifest": None, **(source_extra or {})}
    if scope_ids is not None:
        source["scope_manifest"] = {"expected_sentence_ids": scope_ids,
                                    "coverage_basis": "external_expected_sentence_ids",
                                    "coverage_is_independent_contract": True}
    source["extraction_sha256"] = lt.extraction_fingerprint(source)
    lt.write_json(tmp / "source.json", source)
    lt.write_jsonl(tmp / "translations.jsonl", translations)
    lt.write_json(tmp / "terms.json", {"status": "locked", "allow_empty": not terms, "terms": terms})
    if review_rows is None:
        review_rows = [{"sentence_id": s["id"], "back_checked": True,
                        "semantic_roles_checked": True} for s in sentences]
    lt.write_json(tmp / "review.json", {"extraction_sha256": source["extraction_sha256"],
                                       "sentence_reviews": review_rows, "resolutions": resolutions or []})
    args = argparse.Namespace(source=str(tmp / "source.json"),
                              translations=str(tmp / "translations.jsonl"),
                              terminology=str(tmp / "terms.json"), scope=None,
                              review=str(tmp / "review.json"), out=str(tmp / "audit.json"))
    with contextlib.redirect_stdout(io.StringIO()):
        lt.cmd_audit(args)
    return lt.read_json(tmp / "audit.json")


def main() -> int:
    pieces = lt.sentence_spans(
        "Figure 1: This is one. See https://example.org/a_b for details. "
        "Next sentence! 中文一句。中文二句？")
    check(len(pieces) == 5, "mixed sentence segmentation", repr(pieces))
    marked = lt.markup_scripts("https://example.org/foo_bar learning_rate file_name d_model x_i")
    check("foo_bar" in marked and "learning_rate" in marked and "file_name" in marked,
          "URL and snake_case preservation", marked)
    check("d<sub>model</sub>" in marked and "x<sub>i</sub>" in marked,
          "explicit math subscript markup", marked)
    chained = lt.markup_scripts("E_a^1")
    check("E<sub>a</sub><sup>1</sup>" in chained, "chained subscript and superscript", chained)
    check(pl.clean_prose(pl.join_visual_lines(["English-", "to-German"])) == "English-to-German",
          "compound hyphen preserved without added space")
    check(pl.clean_prose(pl.join_visual_lines(["state-of-the-", "art"])) == "state-of-the-art",
          "multi-part compound hyphen preserved")
    check(pl.clean_prose(pl.join_visual_lines(["neural-", "network"])) == "neural-network"
          and pl.clean_prose(pl.join_visual_lines(["well-", "known"])) == "well-known",
          "line-end lexical hyphens preserved conservatively")
    check(pl.clean_prose("ﬁne ﬀort ﬂow ﬃx") == "fine ffort flow ffix",
          "PDF ligatures normalized")
    check(pl.join_visual_lines(["classi-", "fication"]) == "classification"
          and pl.join_visual_lines(["re-", "finement"]) == "refinement"
          and pl.join_visual_lines(["well-", "known"]) == "well-known",
          "whitelist-only wrap hyphen repair preserves unknown compounds")

    def span_run(text, left, top, width, height, size):
        return {"raw": text, "plain": text, "bbox": [left, top, left + width, top + height],
                "size": size, "family": "", "leading_space": False, "trailing_space": False}
    chemical = pl._render_span_line(None, [span_run("H", 0, 0, 10, 12, 12),
                                            span_run("2", 10, 4, 5, 9, 8),
                                            span_run("O", 15, 0, 10, 12, 12)])
    check(chemical == "H<sub>2</sub>O", "span-level intra-word subscript", chemical)
    energy = pl._render_span_line(None, [span_run("mc", 0, 0, 20, 12, 12),
                                          span_run("2", 20, -4, 5, 9, 8)])
    check(energy == "mc<sup>2</sup>", "span-level intra-word superscript", energy)
    flat_date = pl._render_span_line(None, [span_run("10", 0, 0, 15, 12, 12),
                                             span_run("Dec", 18, 0, 20, 12, 12),
                                             span_run("2015", 41, 0, 25, 12, 12)])
    check(flat_date == "10 Dec 2015", "same-size date is not a superscript", flat_date)
    fraction = pl._render_span_line(None, [span_run("by", 0, 0, 20, 12, 12),
                                            span_run("α", 22, -4, 5, 9, 8),
                                            span_run("r", 22, 6, 5, 9, 8)])
    check(fraction == "by α/r", "stacked fraction is not flattened to sub/sup", fraction)
    asymmetric = pl._render_span_line(None, [span_run("by", 0, 0, 20, 12, 12),
                                              span_run("r", 22, 6, 10, 9, 8),
                                              span_run("α", 24, -4, 5, 9, 8)])
    check(asymmetric == "by α/r", "wide left-shifted denominator retains vertical fraction order", asymmetric)
    fraction_runs = [{"fraction_separator": True}]
    check(pl.span_character_match("prefix αr", "prefix α/r", fraction_runs)
          and not pl.span_character_match("prefix αr", "prefix α/r/", fraction_runs),
          "fraction fallback permits only the explicitly inserted slash")

    conversion = lt.number_issue(
        "The model has 19.6 billion parameters and 3.6 billion operations.",
        "该模型有196亿个参数和36亿次操作。")
    check(conversion is None, "billion to 亿 conversion", repr(conversion))
    swap = lt.number_issue("A is 2.3× and B is 3×.", "A 是 3×，B 是 2.3×。")
    check(swap and swap["code"] == "number_binding_delta" and swap["severity"] == "error",
          "same-unit number swap detection", repr(swap))
    sign = lt.number_issue("The change is -5%.", "变化为 5%。")
    check(sign and sign["code"] == "number_delta", "numeric sign flip detection", repr(sign))
    unicode_word_sign = lt.number_issue("The change was −five %.", "变化为 5%。")
    check(unicode_word_sign and unicode_word_sign["code"] == "number_delta",
          "Unicode minus on English number word", repr(unicode_word_sign))
    marker = lt.number_issue("The increase is 5%.", "增幅为 5 倍。")
    check(marker and marker["code"] == "number_marker_delta", "numeric marker flip detection", repr(marker))
    range_ok = lt.number_issue("The range is 2-3.", "范围是 2 至 3。")
    check(range_ok is None, "numeric range normalization", repr(range_ok))
    terminal_delta = lt.number_issue("The value is 5.", "数值为 6。")
    check(terminal_delta and terminal_delta["code"] == "number_delta", "sentence-terminal number checked", repr(terminal_delta))
    date = lt.number_issue("The date is 21 Aug 2026.", "日期是2026年8月21日。")
    check(date is None, "English/Chinese date normalization", repr(date))
    reordered = lt.number_issue("At 300 °C, the material has area 120 m² [2].",
                                "在 300 °C 下，该材料的面积为 120 m² [2]。")
    check(reordered is None, "natural numeric reordering accepted", repr(reordered))
    number_words = lt.number_issue("The model uses eight GPUs for three rounds.",
                                   "模型使用 8 块 GPU 进行三轮。")
    check(number_words is None, "English and Chinese unit-bearing number words", repr(number_words))
    consecutive = lt.number_issue("Polishing uses three consecutive rounds.", "抛光使用连续三轮。")
    check(consecutive is None, "adjective between number word and unit", repr(consecutive))
    next_round = lt.number_issue("The tool is used in another round.", "该工具用于下一轮。")
    check(next_round is None, "下一轮 is ordinal discourse, not an added quantity", repr(next_round))
    for source_digits in ("300,000", "300 000", "300k"):
        thousands = lt.number_issue(f"Training uses {source_digits} steps.", "训练使用 30 万步。")
        check(thousands is None, f"thousands normalization: {source_digits}", repr(thousands))
    binding_swap = lt.number_issue("The area is 120 m² at 300 °C.",
                                   "在 120 °C 下，面积为 300 m²。")
    check(binding_swap and binding_swap["code"] == "number_binding_delta",
          "same-sequence value-unit swap detected", repr(binding_swap))
    discourse_numbers = lt.number_issue("We propose a simple architecture.",
                                        "我们提出一种新的简单架构。")
    check(discourse_numbers is None, "Chinese indefinite 一种 is not a hard numeric mismatch", repr(discourse_numbers))
    ordinal = lt.number_issue("This is the first result.", "这是第 1 个结果。")
    check(ordinal is None, "English/Chinese ordinal normalization", repr(ordinal))
    check(lt.localized_crossrefs("See Eq. (2).") == lt.target_crossrefs("见式（2）。"),
          "full-width equation cross-reference accepted")
    check(lt.author_year_citations("Smith et al., 2020") == lt.author_year_citations("Smith 等，2020"),
          "Chinese et al. author-year citation accepted")
    dense_terms = lt.language_issue(
        sentence("S000009", "This is a sufficiently long English source sentence comparing language models on standard benchmarks."),
        "我们在 GLUE 和 SQuAD 上系统比较了 BERT、RoBERTa 与 XLNet 的性能表现。")
    check(dense_terms is None, "Chinese prose with dense English model names accepted", repr(dense_terms))
    technical_terms = lt.language_issue(
        sentence("S000010", "English-to-German uses https://example.org/a_b and the well-known method."),
        "English-to-German 与 https://example.org/a_b 以及 well-known。")
    check(technical_terms is None, "short Chinese sentence with preserved URL and compounds accepted", repr(technical_terms))
    neg = lt.negation_issue("QST does not increase inference latency.", "QST 会增加推理延迟。")
    check(neg and neg["code"] == "negation_missing", "negation flip detection", repr(neg))
    neg_ok = lt.negation_issue("QST does not increase inference latency.", "QST 不会增加推理延迟。")
    check(neg_ok is None, "correct negation accepted", repr(neg_ok))
    neg_no = lt.negation_issue("Supported under Agreement No. HR00112490488.",
                               "在协议编号 HR00112490488 下获得支持。")
    check(neg_no is None, "document number abbreviation is not negation", repr(neg_no))
    no_change = lt.negation_issue("Decreases are blue, increases are red and no change is grey.",
                                  "下降用蓝色表示，上升用红色表示，无变化用灰色表示。")
    check(no_change is None, "无变化 is an explicit target negation cue", repr(no_change))
    without_regard = lt.negation_issue(
        "Attention mechanisms have become an integral part of sequence modeling, allowing dependencies without regard to their distance in the input sequence.",
        "注意力机制已成为序列建模不可或缺的一部分，它能够建模输入序列中任意距离的依赖关系。")
    check(without_regard is None, "without regard to accepts an explicit arbitrary-distance rendering", repr(without_regard))
    check(lt.term_pattern("credible interval").search("Credible intervals differ") is not None,
          "plural term matching")
    lang = lt.language_issue(sentence("S000001", "This is a sufficiently long English sentence used to test whether a translation actually contains Chinese."),
                             "This is a sufficiently long English sentence used to test whether a translation actually contains Chinese. 的")
    check(lang and lang["code"] == "language_ratio", "English-plus-one-CJK detection", repr(lang))

    sentences = [
        sentence("S000001", "Credible intervals differ from confidence intervals and do not increase cost by 2.3×."),
        sentence("S000002", "Figure 3 shows H<sub>2</sub>O."),
    ]
    good = [
        translation("S000001", "可信区间不同于置信区间，并且不会使成本增加至 2.3×。"),
        translation("S000002", "图 3 显示了 H<sub>2</sub>O。"),
    ]
    terms = [
        {"source": "credible interval", "target": "可信区间", "aliases": ["credible intervals"], "forbidden_target": ["置信区间"]},
        {"source": "confidence interval", "target": "置信区间", "aliases": [], "forbidden_target": ["可信区间"]},
    ]
    with tempfile.TemporaryDirectory(prefix="paper2cn-selftest-") as directory:
        tmp = Path(directory)
        good_audit = run_audit(tmp / "good", sentences, good, terms)
        summary = good_audit["summary"]
        check(summary["mechanical_checks_passed"] and summary["semantic_review_complete"],
              "correct fixture passes mechanical and semantic attestation", json.dumps(summary, ensure_ascii=False))
        check(summary["coverage"] == 1.0 and summary["ready_to_finalize"],
              "complete fixture ready to finalize", json.dumps(summary, ensure_ascii=False))
        check(not any(i["code"] == "cross_reference_delta" for i in good_audit["issues"]),
              "localized Figure/图 cross-reference accepted")

        bad = [
            translation("S000001", "置信区间不同于置信区间，并且会使成本增加至 3×。"),
            translation("S000002", "显示了 H2O。"),
        ]
        bad_audit = run_audit(tmp / "bad", sentences, bad, terms)
        codes = {i["code"] for i in bad_audit["issues"]}
        for expected in ("negation_missing", "number_delta", "term_inconsistent",
                         "forbidden_term_target", "sub_delta", "cross_reference_delta"):
            check(expected in codes, f"adversarial audit catches {expected}", repr(sorted(codes)))
        check(not bad_audit["summary"]["mechanical_checks_passed"], "bad fixture not mechanically green")

        panel_sentences = [sentence("S000001", "Panel (<b>A2</b>) shows the fit.", role="caption", locator="fig:g001/caption/p[1]"),
                           sentence("S000002", "Panel (B1) shows the residual.", role="caption", locator="fig:g001/caption/p[1]")]
        panel_drop = run_audit(tmp / "panel-drop", panel_sentences,
                               [translation("S000001", "面板 (A2) 显示拟合结果。"),
                                translation("S000002", "面板显示残差。")], terms)
        panel_moved = run_audit(tmp / "panel-moved", panel_sentences,
                                [translation("S000001", "面板 (A2) 显示拟合结果。"),
                                 translation("S000002", "面板 (A2)(B1) 显示残差。")], terms)
        check("panel_label_delta" in {i["code"] for i in panel_drop["issues"]},
              "dropped caption panel label is a hard error")
        check(any(i["code"] == "panel_label_delta" and "extra=['A2']" in i["detail"]
                  for i in panel_moved["issues"]),
              "panel label moved into a neighbouring caption is detected")

        scope_sentence = [sentence("S000001", "The method does not increase cost but reduces latency.")]
        swapped = run_audit(tmp / "negation-scope", scope_sentence,
                            [translation("S000001", "该方法增加成本，但不减少延迟。")], terms)
        check("negation_scope_delta" in {i["code"] for i in swapped["issues"]},
              "negation scope swap is detected cross-lingually")
        waivers = [{"issue_id": i["issue_id"], "resolution": "Attempted narrative waiver with enough characters.",
                    "evidence": {"fixture": "adversarial"}, "reviewed_by": "selftest"} for i in bad_audit["issues"]]
        waived_bad = run_audit(tmp / "bad-waived", sentences, bad, terms, resolutions=waivers)
        check(not waived_bad["summary"]["mechanical_checks_passed"]
              and all(i["status"] == "open" for i in waived_bad["issues"] if i["severity"] == "error"),
              "hard terminology/semantic errors cannot be waived")

        uncertain = run_audit(tmp / "uncertain", sentences[:1],
                              [translation("S000001", "", status="uncertain", uncertainty=None)], terms)
        check("uncertainty_reason_missing" in {i["code"] for i in uncertain["issues"]},
              "uncertain without reason rejected")
        check(uncertain["summary"]["coverage"] == 0, "uncertain does not inflate coverage")

        scoped = run_audit(tmp / "scope", sentences + [sentence("S000003", "Out of scope.")],
                           good, terms, scope_ids=["S000001", "S000002"])
        check(scoped["summary"]["scope_expected_count"] == 2 and scoped["summary"]["coverage"] == 1.0,
              "external scope denominator", json.dumps(scoped["summary"], ensure_ascii=False))
        partial = run_audit(tmp / "partial", sentences + [sentence("S000003", "Out of scope.")],
                            good[:1], terms, scope_ids=["S000001", "S000002"])
        check(partial["summary"]["coverage"] == 0.5 and "missing_translation" in {i["code"] for i in partial["issues"]},
              "partial scope coverage is honest")

        no_review = run_audit(tmp / "no-review", sentences, good, terms, review_rows=[])
        check(no_review["summary"]["mechanical_checks_passed"] and not no_review["summary"]["semantic_review_complete"]
              and not no_review["summary"]["ready_to_finalize"],
              "mechanical pass does not replace semantic review")
        stale_semantic = run_audit(tmp / "stale-semantic", sentences, good, terms)
        stale_review_path = tmp / "stale-semantic" / "review.json"
        stale_review = lt.read_json(stale_review_path)
        stale_review["extraction_sha256"] = "stale-review-from-another-source"
        lt.write_json(stale_review_path, stale_review)
        # Reuse the API directly with the deliberately mismatched review.
        bound, missing_bound, binding_error = lt.semantic_review_status(
            ["S000001", "S000002"], stale_review, {s["id"]: s for s in sentences},
            lt.read_json(tmp / "stale-semantic" / "source.json"))
        check(not bound and binding_error and len(missing_bound) == 2,
              "semantic review from another extraction is rejected")
        signals = run_audit(tmp / "signals", sentences, good, terms,
                            source_extra={"low_text_pages": [1],
                                          "extraction_stats": {"unsupported_containers": [{"tag": "speech", "locator": "body", "characters": 40}]}})
        signal_codes = {i["code"] for i in signals["issues"]}
        check("low_text_pages_unreviewed" in signal_codes and "unsupported_jats_containers" in signal_codes,
              "known extraction-loss signals reach audit")
        missing_status_record = {"sentence_id": "S000001", "target_text": "可信区间不同于置信区间，并且不会使成本增加至 2.3×。"}
        missing_status = run_audit(tmp / "missing-status", sentences[:1], [missing_status_record], terms)
        check("missing_status" in {i["code"] for i in missing_status["issues"]},
              "missing translation status is not inferred inconsistently")
        array_path = tmp / "array.jsonl"
        array_path.write_text('[{"sentence_id":"S000001"}]', encoding="utf-8")
        duplicate_path = tmp / "duplicate.jsonl"
        duplicate_path.write_text('{"sentence_id":"S000001"}\n{"sentence_id":"S000001"}\n', encoding="utf-8")
        friendly_errors = []
        for bad_path in (array_path, duplicate_path):
            try:
                lt.read_jsonl(bad_path)
            except ValueError as exc:
                friendly_errors.append(str(exc))
        check(any("JSONL objects, not a JSON array" in message for message in friendly_errors)
              and any("line 2" in message and "line 1" in message for message in friendly_errors),
              "JSON array and duplicate IDs produce actionable errors", repr(friendly_errors))
        empty_terms_path = tmp / "empty-terms.json"
        lt.write_json(empty_terms_path, {"status": "locked", "terms": []})
        try:
            lt.load_terminology(empty_terms_path)
            empty_rejected = False
        except ValueError:
            empty_rejected = True
        lt.write_json(empty_terms_path, {"status": "locked", "allow_empty": True, "terms": []})
        check(empty_rejected and lt.load_terminology(empty_terms_path)["terms"] == [],
              "empty glossary requires explicit allow_empty")

        inline_source = sentence("S000001", "<i>Transformer</i> uses <i>beta <sub>2</sub></i> and <b>bold text</b>.")
        inline_good = "<i>Transformer</i> 使用 <i>β <sub>2</sub></i> 和 <b>粗体文本</b>。"
        inline_ok = run_audit(tmp / "inline-ok", [inline_source], [translation("S000001", inline_good)], [])
        check(not any(i["code"].startswith("inline_markup") for i in inline_ok["issues"]),
              "translated bold/italic content with preserved structure passes", repr(inline_ok["issues"]))
        moved = run_audit(tmp / "inline-moved", [inline_source], [translation(
            "S000001", "Transformer<i>模型</i> 使用 <i>β <sub>2</sub></i> 和 <b>粗体文本</b>。")], [])
        check("inline_markup_anchor_delta" in {i["code"] for i in moved["issues"]},
              "preserved italic anchor moved outside its tag is rejected")
        flattened = run_audit(tmp / "inline-flattened", [inline_source], [translation(
            "S000001", "<i>Transformer</i> 使用 <i>β</i> <sub>2</sub> 和 <b>粗体文本</b>。")], [])
        check("inline_markup_delta" in {i["code"] for i in flattened["issues"]},
              "flattened inline nesting is rejected")
        unclosed = run_audit(tmp / "inline-unclosed", [inline_source], [translation(
            "S000001", "<i>Transformer</i> 使用 <i>β <sub>2</sub></i> 和 <b>粗体文本。")], [])
        check("inline_markup_malformed" in {i["code"] for i in unclosed["issues"]},
              "unclosed inline tag is rejected")
        check(lt.inline_anchor_issue("The <i>method</i> is named method.", "该<i>方法</i>的代码标识为 method。") is None,
              "translated italic occurrence is not confused with a separate source identifier")
        formula_structure, _, formula_errors = lt.inline_structure(
            "<inline-formula><tex-math>E = mc^2</tex-math></inline-formula>")
        check([item[0] for item in formula_structure] == ["inline-formula", "tex-math"] and not formula_errors,
              "inline-formula tag name is not parsed as italic", repr(formula_structure))
        _, _, closing_errors = lt.inline_structure("<i>x</i garbage>")
        check(closing_errors, "attributes on closing inline tags are rejected")
        post_source = sentence("S000001", "Appendix prose that must be translated.", role="reference",
                               content_region="post_reference")
        post_audit = run_audit(tmp / "post-reference", [post_source],
                               [translation("S000001", "", status="retained_source")], [],
                               source_extra={"retention_policy": {"post_reference_retained_sentence_ids": ["S000001"]}})
        check("post_reference_auto_retention" in {i["code"] for i in post_audit["issues"]}
              and not post_audit["summary"]["ready_to_finalize"],
              "post-reference automatic retention is a hard delivery error")

        long_text = ("First " + "word " * 70 + "end. ") + ("Second " + "word " * 70 + "end.")
        long_source = sentence("S000001", long_text, requires_manual_segmentation=True)
        long_audit = run_audit(tmp / "long", [long_source], [translation("S000001", "词语 " * 160)], [])
        check("subsentence_coverage_unverified" in {i["code"] for i in long_audit["issues"]},
              "long record requires subsentence map")
        actual_units = lt.source_units(long_source)
        exact_map = [{"source_unit_id": u["unit_id"], "target_unit": "对应中文分句。"} for u in actual_units]
        exact_audit = run_audit(tmp / "long-exact", [long_source],
                                [translation("S000001", "词语 " * 160, subsentence_map=exact_map)], [])
        check("subsentence_coverage_unverified" not in {i["code"] for i in exact_audit["issues"]},
              "exact long-record unit map accepted")
        fake_map = [{"source_unit_id": actual_units[0]["unit_id"], "target_unit": "伪造映射。"},
                    {"source_unit_id": "S000001:U99", "target_unit": "伪造映射。"}]
        fake_audit = run_audit(tmp / "long-fake", [long_source],
                               [translation("S000001", "词语 " * 160, subsentence_map=fake_map)], [])
        check("subsentence_coverage_unverified" in {i["code"] for i in fake_audit["issues"]},
              "fabricated long-record unit IDs rejected")

        case = {"case_id": "synthetic-case", "output_contract": {
            "required": ["case_id", "translations", "sources", "custom_field"]}}
        ready_result, unresolved = lt.build_result(
            {"sentences": sentences, "source_file": "synthetic.txt", "source_sha256": "abc", "article_metadata": {}},
            good, {"status": "locked", "terms": terms}, {"sentence_reviews": []}, case,
            good_audit, None, {"custom_field": "task-supplied-value"})
        check(not unresolved and ready_result["custom_field"] == "task-supplied-value"
              and ready_result["status"] == "complete" and ready_result["case_id"] == "synthetic-case",
              "contract fields and custom values retained", repr(unresolved))
        check(all(key not in ready_result for key in ("translation", "sentences", "glossary", "review", "audit")),
              "default result omits duplicate large-object aliases")
        alias_case = {"output_contract": {"required": ["translation", "audit"]}}
        alias_result, alias_unresolved = lt.build_result(
            {"sentences": sentences, "article_metadata": {}}, good,
            {"status": "locked", "terms": terms}, {}, alias_case, good_audit, None)
        check(not alias_unresolved and "translation" in alias_result
              and "issues" not in alias_result["audit"],
              "contract-only aliases retained with summary-only audit")
        try:
            lt.build_result({"sentences": sentences, "article_metadata": {}}, good,
                            {"status": "locked", "terms": terms}, {}, case, good_audit, None,
                            {"status": "complete"})
            override_rejected = False
        except ValueError:
            override_rejected = True
        check(override_rejected, "generated status cannot be overridden")
        _, optional_required = lt.output_contract_from_case({"output_contract": {
            "type": "object", "properties": {"optional_note": {"type": "string"}}, "required": []}})
        check(optional_required == [], "explicit empty JSON Schema required list honored")

        stale_work = tmp / "stale-finalize"
        stale_work.mkdir(parents=True)
        stale_source = {"sentences": sentences, "source_file": "synthetic.txt", "source_sha256": "abc",
                        "article_metadata": {}, "scope_manifest": None}
        lt.write_json(stale_work / "source.json", stale_source)
        lt.write_jsonl(stale_work / "translations.jsonl", [])
        lt.write_json(stale_work / "terminology.json", {"status": "locked", "terms": terms})
        lt.write_json(stale_work / "review.json", {"sentence_reviews": []})
        lt.write_json(stale_work / "audit.json", {"summary": {"ready_to_finalize": True}})
        stale_case_path = stale_work / "case.json"
        lt.write_json(stale_case_path, {"case_id": "stale-case", "output_contract": {"required": ["case_id", "translations"]}})
        stale_args = argparse.Namespace(source=str(stale_work / "source.json"), translations=None,
                                        terminology=None, review=None, case=str(stale_case_path),
                                        audit=None, scope=None, out=None, values=None, allow_partial=False)
        with contextlib.redirect_stdout(io.StringIO()):
            stale_rc = lt.cmd_build(stale_args, strict=True)
        stale_result = lt.read_json(stale_work / "output" / "result.json")
        check(stale_rc == 2 and stale_result["status"] == "partial"
              and lt.read_json(stale_work / "audit.json")["summary"]["coverage"] == 0,
              "stale green audit cannot finalize empty translations")

        uncertain_path = stale_work / "uncertain.md"
        uncertain_args = argparse.Namespace(source=str(stale_work / "source.json"),
                                            translations=str(stale_work / "uncertain.jsonl"),
                                            out=str(uncertain_path), allow_partial=False)
        lt.write_jsonl(stale_work / "uncertain.jsonl",
                       [translation("S000001", "非空但不确定。", status="uncertain",
                                    uncertainty={"reason": "test", "source_locator": "test:p[1]"}),
                        translation("S000002", "图 3 显示了 H<sub>2</sub>O。")])
        with contextlib.redirect_stdout(io.StringIO()):
            uncertain_rc = lt.cmd_assemble(uncertain_args)
        check(uncertain_rc == 2 and "〔未译〕" in uncertain_path.read_text(encoding="utf-8"),
              "nonempty uncertain record is incomplete in assembly")

    jats_xml = """<?xml version='1.0'?><article><front><article-meta><title-group><article-title>Test</article-title></title-group><article-id pub-id-type='doi'>10.0000/test</article-id></article-meta></front><body><fig id='journal.test.g001'><label>Figure 1</label><caption><p>First sentence with <italic>markup</italic>. Second sentence uses x<sub>i</sub> and <xref rid='journal.test.g001'>Figure 1</xref>.</p></caption></fig></body></article>"""
    with tempfile.TemporaryDirectory(prefix="paper2cn-jats-") as directory:
        path = Path(directory) / "synthetic.xml"
        path.write_text(jats_xml, encoding="utf-8")
        extracted = lt.extract_jats(path)
        records = lt.expand_blocks(extracted["blocks"])
        selected, _, manifest = lt.select_scope(records, {"selectors": ["fig:g001"]})
        check(len(selected) == 3, "JATS label and caption sentence units", repr([r["source_text"] for r in selected]))
        check(all(r["locator"].startswith("fig:journal.test.g001/") for r in selected),
              "JATS structural locators")
        check(any("<sub>i</sub>" in r["source_text"] and "<xref rid=" in r["source_text"] for r in selected),
              "JATS inline semantics retained")
        check(manifest["in_scope_sentence_count"] == 3, "JATS scope manifest")
        _, _, reloaded_manifest = lt.select_scope(records, manifest)
        check(not reloaded_manifest["coverage_is_independent_contract"],
              "resolved structural scope is not promoted to independent contract on reload")
        nested_xml = """<article><body><list><list-item><p>List item sentence.</p></list-item></list><speech><p>Essential spoken statement.</p></speech><floats-group><table-wrap id='t1'><caption><p>Table caption.</p></caption><table><tr><td>Cell text.</td></tr></table></table-wrap></floats-group></body></article>"""
        nested_path = Path(directory) / "nested.xml"
        nested_path.write_text(nested_xml, encoding="utf-8")
        nested_blocks = lt.extract_jats(nested_path)["blocks"]
        check(any(b["role"] == "body" and b["text"] == "List item sentence." for b in nested_blocks),
              "nested JATS list paragraph retained")
        check(any(b["role"] == "table_cell" and b["text"] == "Cell text." for b in nested_blocks),
              "nested JATS floated table cell retained")
        check(any(b["text"] == "Essential spoken statement." for b in nested_blocks),
              "JATS speech paragraph retained")
        unnamed_path = Path(directory) / "unnamed.xml"
        unnamed_path.write_text("<article><body><sec><fig><caption><p>One.</p></caption></fig></sec><sec><fig><caption><p>Two.</p></caption></fig></sec></body></article>", encoding="utf-8")
        unnamed_blocks = lt.extract_jats(unnamed_path)["blocks"]
        unnamed_locators = [b["locator"] for b in unnamed_blocks]
        check(len(unnamed_locators) == len(set(unnamed_locators)) and "fig:unnamed-fig-2/caption/p[1]" in unnamed_locators,
              "unnamed JATS float locators are document-unique")
        title_path = Path(directory) / "caption-title.xml"
        title_path.write_text("<article><body><fig id='journal.g001'><label>Figure 1</label><caption><title>Caption heading.</title><p>Caption body.</p></caption></fig></body></article>", encoding="utf-8")
        title_blocks = lt.extract_jats(title_path)["blocks"]
        check(any(b["role"] == "caption_title" and b["locator"].endswith("/caption/title")
                  and b["text"] == "Caption heading." for b in title_blocks)
              and any(b["text"] == "Caption body." for b in title_blocks),
              "caption title and body are separate retained blocks")
        title_records = lt.expand_blocks(title_blocks)
        caption_selected, _, _ = lt.select_scope(title_records, {"selectors": ["role:caption"]})
        check(len(caption_selected) == 2 and {r["role"] for r in caption_selected} == {"caption", "caption_title"},
              "role:caption includes caption title and body")
        inline_path = Path(directory) / "inline-edges.xml"
        inline_path.write_text("<article><body><p><bold>alpha </bold>gamma <monospace>model_name</monospace> <underline>u</underline> <sc>small</sc> <named-content content-type='gene'>TP53</named-content> <inline-formula><tex-math>E = mc^2</tex-math></inline-formula></p></body></article>", encoding="utf-8")
        inline_text = lt.extract_jats(inline_path)["blocks"][0]["text"]
        check(all(piece in inline_text for piece in ("<b>alpha </b>gamma", "<code>model_name</code>",
                   "<u>u</u>", "<sc>small</sc>", '<span data-type="gene">TP53</span>',
                   "<inline-formula><tex-math>E = mc^2</tex-math></inline-formula>")),
              "JATS edge tags and tag-edge spaces retained", inline_text)
        escaped_path = Path(directory) / "escaped-text.xml"
        escaped_path.write_text("<article><body><p>The test expression is 1 &lt; 2 &gt; 0. Literal &lt;i&gt;tag&lt;/i&gt; text.</p></body></article>", encoding="utf-8")
        escaped_text = lt.extract_jats(escaped_path)["blocks"][0]["text"]
        check("1 &lt; 2 &gt; 0" in escaped_text and "&lt;i&gt;tag&lt;/i&gt;" in escaped_text
              and "1 < 2 > 0" in lt.plain_text(escaped_text)
              and lt.number_issue(escaped_text, "测试表达式为 1 和 0。") is not None,
              "escaped JATS operators remain visible to plain text and numeric audit", escaped_text)
        alternatives_path = Path(directory) / "formula-alternatives.xml"
        alternatives_path.write_text("<article><body><p><inline-formula><alternatives><tex-math>x^2</tex-math><math><mi>x</mi><mn>2</mn></math></alternatives></inline-formula></p></body></article>", encoding="utf-8")
        alternatives_text = lt.extract_jats(alternatives_path)["blocks"][0]["text"]
        check(alternatives_text == "<inline-formula><tex-math>x^2</tex-math></inline-formula>",
              "JATS formula alternatives select TeX without duplicate MathML", alternatives_text)
        table_record = sentence("S000001", "Table 1", locator="table-wrap:pmed-0020124-t001/label",
                                xml_id="pmed-0020124-t001", role="table_label")
        table_selected, _, _ = lt.select_scope([table_record], {"selectors": ["table-wrap:t001"]})
        check(len(table_selected) == 1, "hyphenated JATS table suffix alias")
        bare_table, _, _ = lt.select_scope([table_record], {"selectors": ["t001"]})
        check(len(bare_table) == 1, "bare table alias resolves from actual locator")
        set_path = Path(directory) / "set.xml"
        set_path.write_text("<article-set><article><body><p>One.</p></body></article><article><body><p>Two.</p></body></article></article-set>", encoding="utf-8")
        try:
            lt.extract_jats(set_path)
            set_rejected = False
        except ValueError:
            set_rejected = True
        check(set_rejected, "multi-article article-set rejected explicitly")
        malformed = Path(directory) / "bad-glossary.csv"
        malformed.write_text("source,target\nonlysource,\n", encoding="utf-8")
        try:
            lt.read_glossary(malformed)
            glossary_rejected = False
        except ValueError:
            glossary_rejected = True
        check(glossary_rejected, "malformed glossary row rejected")
        try:
            lt.select_scope(records, {"expected_sentence_ids": [records[0]["id"], records[0]["id"]]})
            duplicates_rejected = False
        except ValueError:
            duplicates_rejected = True
        check(duplicates_rejected, "duplicate external scope IDs rejected")
        ambiguous = [sentence("S000001", "One.", locator="fig:other.g001/label", xml_id="other.g001"),
                     sentence("S000002", "Two.", locator="fig:journal.g001/label", xml_id="journal.g001")]
        try:
            lt.select_scope(ambiguous, {"selectors": ["fig:g001"]})
            alias_rejected = False
        except ValueError:
            alias_rejected = True
        check(alias_rejected, "ambiguous figure suffix alias rejected")

    with tempfile.TemporaryDirectory(prefix="paper2cn-plain-") as directory:
        plain_path = Path(directory) / "input.txt"
        plain_path.write_text("First plain-text sentence. 第二句。", encoding="utf-8")
        plain_args = argparse.Namespace(input=str(plain_path), work=str(Path(directory) / "work"),
                                        case=None, scope=None, glossary=None, output=None,
                                        max_chars=3500, budget=64, deadline=900)
        with contextlib.redirect_stdout(io.StringIO()):
            plain_rc = lt.cmd_prepare(plain_args)
        plain_work = Path(directory) / "work"
        check(plain_rc == 0 and lt.read_json(plain_work / "source.json")["sentence_count"] == 2,
              "plain-text prepare path executes")
        translated_path = Path(directory) / "batch.jsonl"
        lt.write_jsonl(translated_path, [translation("S000001", "第一句。"), translation("S000002", "第二句。")])
        record_args = argparse.Namespace(work=str(plain_work), batch="B0001",
                                         translations=str(translated_path), allow_partial=False, output=None)
        with contextlib.redirect_stdout(io.StringIO()):
            record_rc = lt.cmd_record(record_args)
        refreshed = lt.read_json(plain_work / "output" / "result.json")
        check(record_rc == 0 and [r["target_text"] for r in refreshed["translations"]] == ["第一句。", "第二句。"]
              and refreshed["status"] == "partial", "record refreshes formal result without claiming completion")
        check("translation" not in refreshed and "sentences" not in refreshed,
              "incremental result remains free of duplicate aliases")
        relative_work = Path(directory) / "relative-work"
        relative_args = argparse.Namespace(input=str(plain_path), work=str(relative_work),
                                           case=None, scope=None, glossary=None, output="formal",
                                           max_chars=3500, budget=64, deadline=900,
                                           throughput_threshold=30.0, translate_references=False)
        previous_cwd = os.getcwd()
        try:
            os.chdir(directory)
            with contextlib.redirect_stdout(io.StringIO()):
                lt.cmd_prepare(relative_args)
            relative_result_path = Path(lt.read_json(relative_work / "prepare_summary.json")["result_skeleton"])
            os.chdir("/")
            relative_record_args = argparse.Namespace(work=str(relative_work), batch="B0001",
                                                      translations=str(translated_path), allow_partial=False, output=None)
            with contextlib.redirect_stdout(io.StringIO()):
                lt.cmd_record(relative_record_args)
        finally:
            os.chdir(previous_cwd)
        relative_result = lt.read_json(relative_result_path)
        check(relative_result_path.is_absolute() and relative_result_path == Path(directory) / "formal" / "result.json"
              and relative_result["translations"][0]["target_text"] == "第一句。",
              "record refreshes absolute prepare output across working directories")

    with tempfile.TemporaryDirectory(prefix="paper2cn-retain-") as directory:
        retain_path = Path(directory) / "references.txt"
        retain_path.write_text("First sentence to translate.\n\nReferences\n\nSmith, A. (2020). One title. Another sentence in the same reference block.",
                               encoding="utf-8")
        retain_work = Path(directory) / "work"
        retain_args = argparse.Namespace(input=str(retain_path), work=str(retain_work), case=None,
                                         scope=None, glossary=None, output=None, max_chars=3500,
                                         budget=64, deadline=900, throughput_threshold=30.0,
                                         translate_references=False)
        with contextlib.redirect_stdout(io.StringIO()):
            lt.cmd_prepare(retain_args)
        retain_source = lt.read_json(retain_work / "source.json")
        retain_plan = lt.read_json(retain_work / "batch_plan.json")
        reference_rows = [r for r in retain_source["sentences"] if r["role"] == "reference"]
        batch_ids = {sid for b in retain_plan["batches"] for sid in b["sentence_ids"]}
        retained_result = lt.read_json(retain_work / "output" / "result.json")
        retained_row = next(r for r in retained_result["translations"] if r["sentence_id"] == reference_rows[0]["id"])
        check(len(reference_rows) == 1 and reference_rows[0]["id"] not in batch_ids
              and retained_row["status"] == "retained_source"
              and retained_row["target_text"] == reference_rows[0]["source_text"],
              "whole references auto-retained outside model batches")
        throughput_args = argparse.Namespace(input=str(retain_path), work=str(Path(directory) / "throughput"),
                                             case=None, scope=None, glossary=None, output=None,
                                             max_chars=3500, budget=64, deadline=1,
                                             throughput_threshold=0.01, translate_references=False)
        with contextlib.redirect_stdout(io.StringIO()):
            lt.cmd_prepare(throughput_args)
        throughput_plan = lt.read_json(Path(directory) / "throughput" / "batch_plan.json")
        check(throughput_plan["throughput_budget_warning"] and throughput_plan["budget_warning"],
              "throughput threshold participates in budget warning")
        fake_pdf = Path(directory) / "scan.pdf"
        fake_pdf.write_bytes(b"%PDF-synthetic-no-text")
        original_extract_pdf = lt.extract_pdf
        lt.extract_pdf = lambda _: {"format": "pdf-bbox-layout", "pages": [], "page_chars": [0],
                                    "low_text_pages": [1], "text_layer_status": "no_text_layer"}
        scan_args = argparse.Namespace(input=str(fake_pdf), work=str(Path(directory) / "scan-work"),
                                       case=None, scope=None, glossary=None, output=None,
                                       max_chars=3500, budget=64, deadline=900,
                                       throughput_threshold=30.0, translate_references=False)
        try:
            lt.cmd_prepare(scan_args)
            scan_message = ""
        except ValueError as exc:
            scan_message = str(exc)
        finally:
            lt.extract_pdf = original_extract_pdf
        check("OCR" in scan_message and "No text was fabricated" in scan_message,
              "no-text PDF gives explicit OCR guidance", scan_message)

    def raw_block(page, index, text, bbox):
        return {"page": page, "block": index, "locator": f"pdf:page[{page}]/block[{index}]",
                "text": text, "bbox": bbox, "page_width": 600.0, "page_height": 800.0}
    front_data = {"pages": [{"page": 1, "blocks": [
        raw_block(1, 1, "Deep Residual Learning for Image Recognition", [50, 30, 400, 50]),
        raw_block(1, 2, "Author Name author@example.org", [50, 55, 400, 70]),
        raw_block(1, 3, "Abstract We propose a residual learning framework.", [50, 90, 500, 120]),
        raw_block(1, 4, "1. Introduction", [50, 140, 300, 160]),
        raw_block(1, 5, "Deep networks have improved recognition.", [50, 180, 500, 210]),
    ]}]}
    front_blocks, _ = lt.pdf_blocks(front_data)
    check([b["role"] for b in front_blocks[:2]] == ["metadata", "metadata"],
          "page-one title and author metadata excluded from body role")
    check(any(b["role"] == "section_title" and b["text"] == "1. Introduction" for b in front_blocks)
          and front_blocks[-1]["section"] == "1. Introduction",
          "numbered PDF heading updates section without splitting failure")
    check(lt.classify_block("A. ImageNet Localization", "References") == "section_title"
          and lt.classify_block("Appendix", "References") == "section_title"
          and lt.classify_block("Appendix A. Additional Proofs", "References") == "section_title"
          and lt.classify_block("A L ARGE L ANGUAGE M ODELS", "R EFERENCES") == "section_title"
          and lt.classify_block("F.1 R O BERT A", "References") == "section_title"
          and lt.classify_block("Attention Visualizations", "References") == "section_title"
          and lt.classify_block("Supplementary methods", "References") == "section_title"
          and lt.classify_block("Jacob Devlin, Ming-Wei Chang, Kenton Lee, and Kristina Toutanova.", "References") == "reference",
          "appendix headings exit references without misclassifying author-list continuations")
    uppercase_front = {"pages": [{"page": 1, "blocks": [
        raw_block(1, 1, "LORA: LOW-RANK ADAPTATION", [50, 30, 400, 50]),
        raw_block(1, 2, "Author Name", [50, 55, 400, 70]),
        raw_block(1, 3, "ABSTRACT—We propose a method.", [50, 90, 500, 120]),
    ]}]}
    uppercase_blocks, _ = lt.pdf_blocks(uppercase_front)
    uppercase_records = lt.expand_blocks(uppercase_blocks)
    check([b["role"] for b in uppercase_blocks[:2]] == ["metadata", "metadata"]
          and any(r["role"] == "section_title" and r["source_text"] == "Abstract" for r in uppercase_records),
          "uppercase Abstract with emdash anchors metadata and heading split")
    check(lt.classify_block("Contact alice@example.org for details. The method reduces error by 50%.") == "body",
          "ordinary body email is not auto-retained metadata")
    appendix_data = {"pages": [{"page": 1, "blocks": [
        raw_block(1, 1, "References", [50, 30, 400, 50]),
        raw_block(1, 2, "Smith, A. (2020). A paper.", [50, 60, 500, 80]),
        raw_block(1, 3, "Supplementary methods", [50, 100, 400, 120]),
        raw_block(1, 4, "This appendix paragraph must enter translation batches.", [50, 130, 500, 160]),
    ]}]}
    appendix_blocks, _ = lt.pdf_blocks(appendix_data)
    check(appendix_blocks[-1]["role"] == "body"
          and appendix_blocks[-1]["content_region"] == "post_reference"
          and appendix_blocks[1]["content_region"] == "bibliography"
          and appendix_blocks[-2]["role"] == "section_title",
          "sentence-case appendix heading separates bibliography and post-reference regions")
    with tempfile.TemporaryDirectory(prefix="paper2cn-appendix-text-") as appendix_dir:
        appendix_path = Path(appendix_dir) / "appendix.txt"
        appendix_path.write_text("References\n\nSmith, A. (2020). A paper.\n\nSupplementary methods\n\nWe describe the additional control experiment and its limitations.", encoding="utf-8")
        plain_appendix = lt.plain_blocks(appendix_path)
    check(plain_appendix[-1]["role"] == "body"
          and plain_appendix[-1]["content_region"] == "post_reference",
          "plain-text post-reference prose cannot silently inherit bibliography retention")

    pages = []
    for page in (1, 2, 3):
        blocks = [raw_block(page, 1, "Repeated Header", [50, 20, 200, 35]),
                  raw_block(page, 2, "Identical body text appears in the middle of the page. " * 2, [50, 300, 500, 350])]
        if page == 1:
            blocks += [raw_block(page, 3, "Yes", [50, 500, 80, 515]),
                       raw_block(page, 4, "Yes", [300, 500, 330, 515])]
        pages.append({"page": page, "blocks": blocks})
    dedup_blocks, exclusions = lt.pdf_blocks({"pages": pages})
    body_texts = [b["text"] for b in dedup_blocks]
    check(sum(t.startswith("Repeated Header") for t in body_texts) == 0
          and len(exclusions) == 3, "positional running headers excluded")
    check(sum(t.startswith("Identical body text") for t in body_texts) == 3,
          "identical mid-page body paragraphs retained")
    check(body_texts.count("Yes") == 2, "nonoverlapping identical table cells retained")

    joined = pl.join_visual_lines(["prompt <b>en-", "gineering with LLaMA</b>"])
    check(joined == "prompt <b>engineering with LLaMA</b>",
          "wrap hyphen repaired through inline tags")
    paired = pl.join_visual_lines(["<b>line one.</b>", "<b>line two.</b>"])
    check(paired == "<b>line one. line two.</b>",
          "adjacent same-style runs merged across a line break")
    balanced = lt.sentence_spans("<b>One bold span. It covers two sentences.</b> Next.")
    check(balanced == ["<b>One bold span.</b>", "<b>It covers two sentences.</b>", "Next."],
          "sentence slicing rebalances a straddling inline span", repr(balanced))

    # P0-3: Chinese ordinals and measure words must not hard-block correct prose.
    check(lt.number_issue("First stage: A sliding spectral analysis.", "第一阶段：滑动频谱分析。") is None,
          "第一阶段 is not treated as an inserted number")
    one_minute = lt.number_issue("Data averaged across 171 one-minute EEG signals.",
                                 "数据为 171 份一分钟脑电信号。")
    check(one_minute is None or one_minute["severity"] == "warning",
          "一+量词 is a waivable warning, not a hard number error", repr(one_minute))
    check(lt.number_issue("The dose was 200 mg.", "剂量为 20 毫克。") is not None
          and lt.number_issue("The dose was 200 mg.", "剂量为 20 毫克。")["code"] == "number_delta",
          "Arabic digit mismatch stays a hard number_delta error")

    # P0-4: a table cell left in English must fail, a translated cell must pass.
    table_cell = {"role": "table_cell", "source_text": "Mean lateral position (m)"}
    cell_bad = lt.language_issue(table_cell, "Mean lateral position (m)")
    check(cell_bad is not None and cell_bad["code"] == "table_cell_untranslated",
          "untranslated table cell is rejected", repr(cell_bad))
    check(lt.language_issue(table_cell, "平均横向位置（米）") is None,
          "translated table cell passes language check")

    # P1 4.1: journal front-matter fields are metadata, not body.
    check(lt.classify_block("Citation: Konishi K, et al. (2018)") == "metadata"
          and lt.classify_block("Data Availability: All data are available.") == "metadata"
          and lt.classify_block("OPEN ACCESS") == "metadata",
          "PLOS front-matter fields are classified as metadata")

    # P0-2: after the References heading, even a long year-less citation stays in
    # bibliography instead of silently ending reference mode.
    refs_no_year = {"pages": [{"page": 1, "blocks": [
        raw_block(1, 1, "References", [50, 30, 400, 50]),
        raw_block(1, 2, "1. Lopez-Garcia P, Moreira D Tracking microbial species through the evolutionary history of a deep sea ecosystem and its environmental context over long geological timescales.", [50, 60, 500, 90]),
        raw_block(1, 3, "2. Second EF. Another title without a year.", [50, 100, 500, 120]),
    ]}]}
    refs_no_year_blocks, _ = lt.pdf_blocks(refs_no_year)
    check(all(b["role"] == "reference" for b in refs_no_year_blocks[1:]),
          "year-less citations stay in bibliography after the References heading",
          repr([(b["role"], b["content_region"]) for b in refs_no_year_blocks]))

    # P1 4.3: an alias is accepted, and 的地 normalization accepts natural Chinese.
    with tempfile.TemporaryDirectory(prefix="paper2cn-term-alias-") as term_dir:
        term_src = [sentence("S000001", "The SP of the signal is shown.")]
        term_trs = [translation("S000001", "信号的 SP 如图所示。")]
        term_audit = run_audit(Path(term_dir), term_src, term_trs,
                               [{"source": "spectral pattern", "target": "频谱模式",
                                 "aliases": ["SP"], "forbidden_target": [], "source_evidence": []}])
        check(not any(i["code"] == "term_inconsistent" for i in term_audit["issues"]),
              "alias SP accepted when source uses the alias", repr([i["code"] for i in term_audit["issues"]]))
    with tempfile.TemporaryDirectory(prefix="paper2cn-term-de-") as term_dir2:
        term_src2 = [sentence("S000001", "The standard deviation of the lateral position was measured.")]
        term_trs2 = [translation("S000001", "测量了横向位置的标准差。")]
        term_audit2 = run_audit(Path(term_dir2), term_src2, term_trs2,
                                [{"source": "standard deviation of the lateral position",
                                  "target": "横向位置标准差", "aliases": [], "forbidden_target": [], "source_evidence": []}])
        check(not any(i["code"] == "term_inconsistent" for i in term_audit2["issues"]),
              "target 的地 normalization accepts 横向位置的标准差",
              repr([i["code"] for i in term_audit2["issues"]]))

    # Locked targets and translations use the same normalization; resolutions
    # are bound to the exact target text and expire when that text changes.
    with tempfile.TemporaryDirectory(prefix="paper2cn-term-space-") as spaced_dir:
        spaced_src = [sentence("S000001", "The LU factorization is used.")]
        spaced_terms = [{"source": "LU factorization", "target": "LU 分解",
                         "aliases": [], "forbidden_target": [], "source_evidence": []}]
        spaced_ok = run_audit(Path(spaced_dir), spaced_src,
                              [translation("S000001", "本文以 LU 分解作为示例。")], spaced_terms)
        check(not any(i["code"] == "term_inconsistent" for i in spaced_ok["issues"]),
              "locked target with spaces accepts the same correctly spaced translation",
              repr([i["code"] for i in spaced_ok["issues"]]))
        spaced_wrong = [translation("S000001", "本文以 LU 矩阵分解作为示例。")]
        spaced_bad = run_audit(Path(spaced_dir), spaced_src, spaced_wrong, spaced_terms)
        spaced_issue = next(i for i in spaced_bad["issues"] if i["code"] == "term_inconsistent")
        check(spaced_issue["status"] == "open" and spaced_issue.get("target_sha256"),
              "wrong spaced-term translation is bound to its target hash", repr(spaced_issue))
        spaced_resolution = [{"issue_id": spaced_issue["issue_id"],
                              "resolution": "已复核当前译文及术语语境；此豁免仅用于测试同一译文的处置流程。",
                              "evidence": {"source": "synthetic term regression"},
                              "reviewed_by": "selftest"}]
        spaced_resolved = run_audit(Path(spaced_dir), spaced_src, spaced_wrong, spaced_terms,
                                    resolutions=spaced_resolution)
        check(spaced_resolved["summary"]["ready_to_finalize"]
              and spaced_resolved["summary"]["resolved_warning_count"] == 1,
              "unchanged target accepts its exact reviewed resolution")
        spaced_changed = run_audit(
            Path(spaced_dir), spaced_src,
            [translation("S000001", "本文以矩阵分解作为示例。")], spaced_terms,
            resolutions=spaced_resolution)
        changed_issue = next(i for i in spaced_changed["issues"] if i["code"] == "term_inconsistent")
        check(changed_issue["status"] == "open"
              and changed_issue["issue_id"] != spaced_issue["issue_id"]
              and not spaced_changed["summary"]["ready_to_finalize"],
              "editing the target invalidates the old resolution automatically",
              repr(changed_issue))
        alias_terms = [{"source": "LU decomposition", "target": "LU 分解",
                        "aliases": ["LU factorization"], "forbidden_target": [], "source_evidence": []}]
        spaced_alias = run_audit(
            Path(spaced_dir), spaced_src,
            [translation("S000001", "这里使用 LU factorization 作为示例。")], alias_terms)
        check(not any(i["code"] == "term_inconsistent" for i in spaced_alias["issues"]),
              "retained multi-word English alias is matched before whitespace normalization",
              repr([i["code"] for i in spaced_alias["issues"]]))

    # Replacing the source while retaining sentence ID and target must also
    # invalidate resolutions; stale IDs are disclosed instead of disappearing.
    with tempfile.TemporaryDirectory(prefix="paper2cn-source-binding-") as binding_dir:
        source_a = [sentence("S000001", "The credible interval was computed from bootstrap samples.")]
        unchanged_target = [translation("S000001", "本研究采用置信区间完成估计，并使用自助样本。")]
        binding_terms = [{"source": "credible interval", "target": "可信区间",
                          "aliases": [], "forbidden_target": ["置信区间"], "source_evidence": []}]
        binding_a = run_audit(Path(binding_dir), source_a, unchanged_target, binding_terms)
        binding_warnings = [i for i in binding_a["issues"]
                            if i["severity"] == "warning" and i["waivable"]]
        check(len(binding_warnings) == 2 and all(i.get("source_sha256") for i in binding_warnings),
              "sentence issues carry source hashes as well as target hashes",
              repr(binding_a["issues"]))
        binding_resolutions = [{"issue_id": i["issue_id"],
                                "resolution": "已复核当前原文、译文和术语语境；此条目仅用于合成绑定回归测试。",
                                "evidence": {"source": "synthetic source-binding regression"},
                                "reviewed_by": "selftest"} for i in binding_warnings]
        binding_same = run_audit(Path(binding_dir), source_a, unchanged_target, binding_terms,
                                 resolutions=binding_resolutions)
        check(binding_same["summary"]["ready_to_finalize"]
              and binding_same["summary"]["resolved_warning_count"] == 2,
              "unchanged source and target retain their reviewed resolutions")
        source_b = [sentence("S000001", "The credible interval is conceptually controversial.")]
        binding_changed = run_audit(Path(binding_dir), source_b, unchanged_target, binding_terms,
                                    resolutions=binding_resolutions)
        changed_ids = {i["issue_id"] for i in binding_changed["issues"] if i["waivable"]}
        check(binding_changed["summary"]["open_warning_count"] == 2
              and not binding_changed["summary"]["ready_to_finalize"]
              and not changed_ids.intersection(i["issue_id"] for i in binding_warnings),
              "source replacement invalidates old resolutions even with unchanged target",
              repr(binding_changed["summary"]))
        check(binding_changed["summary"]["stale_resolution_count"] == 2
              and len(binding_changed["stale_resolutions"]) == 2
              and {r["issue_id"] for r in binding_changed["stale_resolutions"]}
                  == {i["issue_id"] for i in binding_warnings},
              "stale resolution count and complete ID list are reported",
              repr(binding_changed["stale_resolutions"]))

    # P0-5: an image-only table body is recorded explicitly.
    with tempfile.TemporaryDirectory(prefix="paper2cn-img-table-") as img_dir:
        img_path = Path(img_dir) / "img.xml"
        img_path.write_text(
            '<article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta>'
            '<title-group><article-title>T</article-title></title-group></article-meta></front>'
            '<body><table-wrap id="t001"><label>Table 1</label><caption><title>Results</title></caption>'
            '<graphic xlink:href="t001.jpg"/></table-wrap></body></article>', encoding="utf-8")
        img_ext = lt.extract_jats(img_path)
        check(bool(img_ext["extraction_stats"].get("image_tables")),
              "image-only table body is recorded explicitly", repr(img_ext["extraction_stats"]))

    # Image-table disclosure is reviewable rather than a permanent partial trap.
    with tempfile.TemporaryDirectory(prefix="paper2cn-img-waive-") as img_audit_dir:
        img_sentences = [sentence("S000001", "The caption describes a table.")]
        img_translations = [translation("S000001", "该图注描述了一个表格。")]
        img_extra = {"extraction_stats": {"image_tables": [
            {"tag": "table_body_is_image", "locator": "table-wrap:t001",
             "graphic": "t001.jpg", "rows": 0}]}}
        img_audit = run_audit(Path(img_audit_dir), img_sentences, img_translations, [],
                              source_extra=img_extra)
        img_issue = next(i for i in img_audit["issues"] if i["code"] == "table_body_is_image")
        check(img_issue["severity"] == "warning" and img_issue["waivable"],
              "image-table disclosure is a waivable warning", repr(img_issue))
        img_draft = lt.read_json(Path(img_audit_dir) / "resolutions.draft.json")
        check(len(img_draft["resolutions"]) == 1
              and img_draft["resolutions"][0]["issue_id"] == img_issue["issue_id"]
              and img_draft["resolutions"][0]["resolution"] == ""
              and img_draft["resolutions"][0]["evidence"] is None,
              "audit pre-fills reviewable issue IDs without fabricating a resolution",
              repr(img_draft))
        img_resolved = run_audit(
            Path(img_audit_dir), img_sentences, img_translations, [], source_extra=img_extra,
            resolutions=[{"issue_id": img_issue["issue_id"],
                          "resolution": "表格图片已经人工查看；本范围只交付表题与图注，未声称读取图片单元格。",
                          "evidence": {"locator": "table-wrap:t001", "visual_review": True},
                          "reviewed_by": "selftest"}])
        check(img_resolved["summary"]["resolved_warning_count"] == 1
              and img_resolved["summary"]["ready_to_finalize"],
              "evidenced image-table limitation resolves without blocking finalize",
              repr(img_resolved["summary"]))
        img_result, _ = lt.build_result(
            source=lt.read_json(Path(img_audit_dir) / "source.json"),
            translations=img_translations,
            terminology={"status": "locked", "allow_empty": True, "terms": []},
            review=lt.read_json(Path(img_audit_dir) / "review.json"), case=None,
            audit=img_resolved, scope=None)
        img_disclosures = [u for u in img_result["uncertainties"]
                           if u.get("code") == "table_body_is_image"]
        check(img_result["status"] == "complete" and len(img_disclosures) == 1
              and img_disclosures[0]["kind"] == "table_disclosure"
              and img_disclosures[0]["sentence_id"] is None
              and img_disclosures[0]["status"] == "resolved"
              and img_disclosures[0]["resolution"]["evidence"]["visual_review"] is True,
              "image-table disclosure and resolution evidence survive in result.json",
              repr(img_result["uncertainties"]))

    # A spanning References heading follows column blocks that start above it;
    # references below it remain bibliography, not post-reference body text.
    spanning_raw = [
        raw_block(1, 1, "Left column body ends here.", [40, 80, 260, 160]),
        raw_block(1, 2, "1. Lopez-Garcia P, Moreira D. A year-less reference entry.", [40, 380, 260, 460]),
        raw_block(1, 3, "This right-column method paragraph starts above the spanning References heading but extends well below it, so its center must not move it after the bibliography boundary.", [320, 100, 560, 520]),
        raw_block(1, 4, "References", [40, 300, 560, 320]),
        raw_block(1, 5, "2. Second EF. Another reference entry without a year.", [320, 380, 560, 460]),
    ]
    spanning_ordered = pl.reading_order(spanning_raw, 600.0, 800.0)
    spanning_texts = [b["text"] for b in spanning_ordered]
    check(spanning_texts.index("This right-column method paragraph starts above the spanning References heading but extends well below it, so its center must not move it after the bibliography boundary.")
          < spanning_texts.index("References") < spanning_texts.index("1. Lopez-Garcia P, Moreira D. A year-less reference entry."),
          "spanning References heading uses block tops for column membership", repr(spanning_texts))
    spanning_blocks, _ = lt.pdf_blocks({"pages": [{"page": 1, "blocks": spanning_ordered}]})
    method_block = next(b for b in spanning_blocks if b["text"].startswith("This right-column method"))
    check(method_block["role"] == "body" and method_block["content_region"] == "main",
          "right-column method text is not silently retained as a reference",
          repr([(b["role"], b["content_region"], b["text"][:25]) for b in spanning_blocks]))
    check(all(b["role"] == "reference" and b["content_region"] == "bibliography"
              for b in spanning_blocks if b["text"].startswith(("1. Lopez", "2. Second"))),
          "reference entries on both columns remain bibliography after ordering fix")

    # Mora 2011 page 7 geometry: a narrow left-column References heading and an
    # aligned two-column bibliography strip near the page bottom.
    mora_raw = [
        raw_block(1, 2, "Strictly independent across hierarchically organized taxa, we also used models based on Generalized Least Squares to account for phylogenetic non-independence.", [315, 61, 554, 184]),
        raw_block(1, 3, "Researchers and funding agencies require reproducible methods.", [58, 61, 297, 90]),
        raw_block(1, 9, "Statistical Analysis", [58, 322, 135, 331]),
        raw_block(1, 11, "The statistical analysis paragraph occupies the left column above the bibliography.", [58, 333, 297, 645]),
        raw_block(1, 23, "References", [58, 670, 110, 679]),
        raw_block(1, 24, "1. 2. 3. 4.", [62, 686, 67, 717]),
        raw_block(1, 25, "1. May R (2010) A reference in the left column.", [62, 686, 297, 733]),
        raw_block(1, 27, "2. Smith A (2011) A reference in the right column.", [319, 686, 554, 733]),
    ]
    mora_ordered = pl.reading_order(mora_raw, 612.0, 792.0)
    mora_texts = [b["text"] for b in mora_ordered]
    check(mora_texts.index("Strictly independent across hierarchically organized taxa, we also used models based on Generalized Least Squares to account for phylogenetic non-independence.")
          < mora_texts.index("References") < mora_texts.index("1. May R (2010) A reference in the left column.")
          and mora_texts.index("References") < mora_texts.index("2. Smith A (2011) A reference in the right column."),
          "narrow References and aligned bottom strip follow both main columns", repr(mora_texts))
    mora_pages = [{"page": 1, "blocks": mora_ordered}, {"page": 2, "blocks": [
        raw_block(2, 28, "28. Lopez-Garcia P. A reference continued on the next page.", [58, 61, 297, 90])
    ]}]
    mora_blocks, _ = lt.pdf_blocks({"pages": mora_pages})
    mora_method = next(b for b in mora_blocks if b["text"].startswith("Strictly independent"))
    check(mora_method["role"] == "body" and mora_method["content_region"] == "main",
          "Mora-like right-column method text remains translatable body",
          repr([(b["role"], b["content_region"], b["text"][:24]) for b in mora_blocks]))
    check(all(b["role"] == "reference" and b["content_region"] == "bibliography"
              for b in mora_blocks if b["text"].startswith(("1. May R", "2. Smith A", "28. Lopez-Garcia"))),
          "bottom-strip and next-page references remain bibliography")

    # A detached bibliography label shares one record and locator with its entry.
    label_records = lt.expand_blocks([
        {"locator": "pdf:page[8]/block[1]", "role": "reference", "section": "References",
         "text": "26.", "page_start": 8, "page_end": 8, "content_region": "bibliography"},
        {"locator": "pdf:page[8]/block[2]", "role": "reference", "section": "References",
         "text": "Lopez-Garcia P, Moreira D. Tracking species.", "page_start": 8,
         "page_end": 8, "content_region": "bibliography"},
    ])
    check(len(label_records) == 1
          and label_records[0]["source_text"].startswith("26. Lopez-Garcia")
          and "block[1]+block[2]" in label_records[0]["locator"],
          "detached reference number is merged with its citation", repr(label_records))

    preview = lt.preview_ids([f"S{i:06d}" for i in range(200)])
    check(len(preview) < 200 and "190 more" in preview,
          "record mismatch previews are bounded", preview)

    report = {"skill_version": lt.VERSION, "tests_run": TESTS, "failures": FAILURES,
              "passed": not FAILURES, "note": "Synthetic adversarial regression only; not a translation accuracy score."}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    raise SystemExit(main())
