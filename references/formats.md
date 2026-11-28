# 数据格式（v1.4.2）

## 1. `source.json`

由 `prepare` 生成。关键字段：

- `source_file`、`source_sha256`、`extraction_format`。
- `extraction_sha256`：按 `[id, locator, source_text]` 计算，绑定当前提取；语义复核必须匹配。
- `sentence_count`、`total_extracted_sentence_count`、`out_of_scope_sentence_count`。
- `scope_manifest`：有 scope 时保存其解析结果。
- `excluded_blocks`、`low_text_pages`、`text_layer_status`、`extraction_stats.unsupported_containers`。
- `pdf_span_backend_status`、`pdf_span_backend_warning`：Poppler span/font 后端状态及降级原因。
- `retention_policy`：自动保留角色、保留 ID、进入模型批次的 ID、`bibliography_retained_sentence_ids`、`post_reference_sentence_ids`、`post_reference_translation_batch_sentence_ids`、`post_reference_retained_sentence_ids` 与 `--translate-references` 状态。
- `sentences[]`：
  - `id` / `sentence_id`：`S000001`，按阅读顺序稳定编号。
  - `paragraph_id`、`block_locator`、`locator`、`xml_locator`。
  - `page_start`、`page_end`、`printed_page`、`section`、`role`、`xml_id`、`content_region`（main/bibliography/post_reference，PDF）。
  - `source_text`：包含保留的 `<sub>`、`<sup>`、`<i>`、`<b>`、`<xref rid="…">`、`<code>`、`<u>`、`<sc>`、`<span data-type="…">`、`<inline-formula>`、`<tex-math>`。JATS 文本节点的 `& < >` 分别写作 `&amp; &lt; &gt;`，`plain_text` 审计时反转义；公式 alternatives 仅保留首选 TeX 分支。
  - `requires_manual_segmentation`、`subsentence_count`、`subsentence_units`。

JATS locator 示例：

```text
fig:journal.g001/label
fig:journal.g001/caption/title
fig:journal.g001/caption/p[1]/unit[2]
body/sec[1]/p[2]
table-wrap:t001/table/row[2]/cell[1]
back/ref-list/ref[1]/mixed-citation
```

PDF locator 示例：`pdf:page[4]/block[16]+block[3]/unit[1]`。`+` 表示明确的排版续接；`page_end` 可跨页。

## 2. `scope.json`

结构选择器：

```json
{
  "selectors": ["fig:g001,g002"],
  "coverage_basis": "resolved_structural_selectors_not_independent_sentence_oracle",
  "source": "case.json/output_contract"
}
```

独立句 ID 清单：

```json
{
  "selectors": ["fig:g001,g002"],
  "expected_sentence_ids": ["S000037", "S000038"],
  "coverage_basis": "external_expected_sentence_ids",
  "source": "case.json/output_contract"
}
```

生成的 manifest 还包含 `resolved_sentence_ids`、`resolved_locators`、`out_of_scope_sentence_ids` 和 `coverage_is_independent_contract`。重新加载结构 manifest 不会把它“升级”为独立合约覆盖。

## 3. `terminology.json`

```json
{
  "version": 1,
  "status": "locked",
  "terms": [
    {
      "source": "credible interval",
      "target": "可信区间",
      "aliases": ["credible intervals"],
      "forbidden_target": ["置信区间"],
      "source_evidence": ["S000001"],
      "note": "与 confidence interval 区分"
    }
  ]
}
```

外部 glossary 自动生成 `origin=external_glossary` 和词表哈希。自建词表的 evidence 必须存在于 `source.json`。`status` 不是 `locked` 时审计拒绝运行；空词表还需显式 `allow_empty=true`。

## 4. `translations.jsonl`

每行一句，`sentence_id` 不得重复：

```json
{
  "sentence_id": "S000001",
  "status": "translated",
  "target_text": "实际中文译文"
}
```

`status` 必填：

- `translated`：非空实际译文。
- `uncertain` / `untranslated`：

```json
{
  "sentence_id": "S000002",
  "status": "uncertain",
  "target_text": "",
  "uncertainty": {
    "reason": "原 PDF 该符号无可靠文字层",
    "source_locator": "pdf:page[3]/block[4]",
    "suggested_action": "视觉核对后补译"
  }
}
```

- `retained_source`：仅限 reference/metadata/running_header；目标为空则回退原文，非空必须与原文完全一致。`prepare` 默认写入这些记录，参考文献整段保留且不进入模型批次；`--translate-references` 可显式覆盖参考文献策略。

长记录增加：

```json
{
  "subsentence_map": [
    {"source_unit_id": "S000123:U01", "target_unit": "第一源单元的完整中文"},
    {"source_unit_id": "S000123:U02", "target_unit": "第二源单元的完整中文"}
  ]
}
```

映射必须恰好覆盖该句 `subsentence_units`，不得含未知或重复 ID。

## 5. `review.json`

```json
{
  "extraction_sha256": "与当前 source.json 完全一致",
  "sentence_reviews": [
    {
      "sentence_id": "S000001",
      "back_checked": true,
      "semantic_roles_checked": true,
      "issues": []
    }
  ],
  "resolutions": [
    {
      "issue_id": "审计给出的完整 issue_id",
      "resolution": "说明为什么该可豁免警告在本文语境中不影响结果",
      "evidence": {"source": "原 PDF 第 3 页视觉核对"},
      "reviewed_by": "复核者或 Agent 标识"
    }
  ]
}
```

指纹缺失或不匹配时，所有必要句都视为未完成语义复核。硬错误不可豁免。句级 issue 带有 `source_sha256` 与 `target_sha256`，两者短哈希均进入 `issue_id`；原文或译文改变都会生成新 ID，旧 resolution 不再匹配。失效项完整列于 `audit.json.stale_resolutions`；summary 提供 `stale_resolution_count`、前 10 个 `stale_resolution_ids` 和省略数量，不单独阻断已修正内容的交付。`audit` 另生成 `resolutions.draft.json`，为当前开放且可豁免的 warning 预填 `issue_id`、`code` 与 `sentence_id`；`resolution`、`evidence`、`reviewed_by` 保持空白，必须实际复核后填写并合并入本文件。

## 6. `audit.json`

`summary` 中：

- `in_scope_coverage`：完成 ID 数 / scope 外部或解析 ID 数。
- `translated_char_ratio`：完成 ID 对应原文字符 / scope 原文字符。
- `subsentence_coverage`：已验证源 unit / scope 源 unit。
- `uncertain_ratio`、`out_of_scope_translation_count`。
- `mechanical_checks_passed`、`semantic_review_complete`、`ready_to_finalize`。
- `resolved_warning_count`、`clean_pass_without_resolutions`。
- `unsupported_container_count`、`out_of_scope_container_count`：后者只披露范围外数量，不阻断局部交付。
- `table_body_is_image_count`：图片型表格体数量；对应警告可凭视觉核对或范围限制证据豁免。
- `post_reference_auto_retained_count/chars`：非零时产生硬错误。
- `coverage_basis` 与 `coverage_is_independent_contract`。

`input_bindings` 保存 source、translations、terminology、review、expected IDs 与提取指纹的哈希。`build/finalize` 始终重新计算，不信任旧审计。内联结构错误使用 `inline_markup_malformed`、`inline_markup_delta`、`inline_markup_anchor_delta`；i/b 的正常跨语言内容改写不作字符串相等断言。

## 7. `result.json`

标准字段包括 `case_id`、`status`、`scope`、`translations[]`、`terminology`、`uncertainties`、`human_review`、`sources`、`audit_summary`。

每个译文行包含 `sentence_id`、段落、locator、页码、章节、原文、译文与状态；空定位、空页码和空不确定性字段省略。原始 `output_contract` 的必填字段全部保留；未知字段由真实 `--values` 提供，否则为 `null` 并列入 `unresolved_contract_fields`。默认不输出 `translation/sentences/glossary/review/audit` 等重复别名，只有合约明确必填时才添加；`audit` 别名同样只含 summary。

`status=complete` 仅在当前重新审计满足 ready 且没有未解决合约字段时生成。`uncertainties` 的句子级条目使用 `kind=sentence`；图片型表格披露使用 `kind=table_disclosure`、`sentence_id=null`。即使 `table_body_is_image` 警告已凭证据豁免，仍保留 issue ID、处置状态、resolution 与证据，不把豁免等同于已读取图片单元格。

## 8. 批次与断点

- `batches/B0001.json`：该批精确句记录与状态约束。
- `translations.jsonl`：prepare 写入自动保留记录，`record` 合并当前译文。
- `translator_state.json`：`completed_batch_ids`、`pending_batch_ids`、`last_record`。
- `batch_plan.json`：批次数、估算最小请求数、估算中文字符/秒、`request_budget_warning`、`throughput_budget_warning` 与总预算提示。估算不是实测。
- `prepare_summary.json.result_skeleton`：绝对输出路径。每次 `record` 增量回写该 `result.json`，并记录 `incremental_refresh`；状态保持 `partial`，直到重新审计和 finalize。
