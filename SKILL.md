---
name: paper2cn-evidence
description: 将 PDF、JATS/出版商 XML 或纯文本论文按指定范围翻译为带证据定位的中英文对照，适用于需要锁定术语、保留上下标/交叉引用、分批续译、审计不确定性并生成 result.json 的科研文献翻译；若只做摘要、观点概括或非文献的一般改写，不使用。
---

# paper2cn-evidence

**版本：1.4.2（以 `scripts/littrans.py --version` 为准）**

## 1. 职责与证据边界

确定性脚本负责提取、句级 ID、scope、分批、状态合并、机械审计、文档组装和结果生成；Agent 负责阅读、术语决策、真实翻译、视觉核对与语义复核。

- 不调用外部翻译 API，不使用正式案例答案，不编造无法辨认的文字。无文字层 PDF 必须报错并提示 OCR。
- `coverage` 只表示指定分母的流程覆盖，不表示翻译正确率。机械审计、语义复核记录和双盲质量评价互不等同。
- `fig:`、`role:` 等结构选择器解析出的 ID 不是独立合约清单。只有任务外部提供的 `expected_sentence_ids` 才能令 `coverage_is_independent_contract=true`。
- `build` 与 `finalize` 均按当前 source、translations、terminology、review、scope 重新审计；旧 `--audit` 只指定输出路径，不是可信缓存。

## 2. 环境与按需资源

运行时路径以实际安装位置替换 `<SKILL>`，不要假定当前工作目录固定。

- Python 3.10+，仅标准库；JATS/XML 与纯文本无外部依赖。
- PDF 需要 Poppler `pdftotext -bbox-layout` 和 `pdftohtml -xml`。后者缺失时回退到词级 bbox，并警告词内上下标不保证；无需安装 PyMuPDF、OCR 库或翻译 SDK。
- `scripts/littrans.py` 为 CLI；`jats.py`、`pdf_layout.py` 分别处理 XML locator 与 PDF 坐标/栏序/span；`selftest.py` 提供可复跑的合成对抗回归，不读取正式案例。
- 编写或修复 source、scope、review、result 时读 `references/formats.md`；逐句语义复核时读 `references/review-checklist.md`。`assets/` 仅为未完成的结构模板。

## 3. 命令与退出码

```bash
python3 <SKILL>/scripts/littrans.py inspect --input-dir /input --out /app/work/inspection.json
python3 <SKILL>/scripts/littrans.py prepare INPUT --work WORK [--case case.json] [--scope SCOPE] [--glossary GLOSSARY] [--output OUTPUT]
python3 <SKILL>/scripts/littrans.py record --work WORK --batch B0001 --translations B0001.out.jsonl
python3 <SKILL>/scripts/littrans.py audit --source WORK/source.json --translations WORK/translations.jsonl --terminology WORK/terminology.json --review WORK/review.json --out WORK/audit.json
python3 <SKILL>/scripts/littrans.py assemble --source WORK/source.json --translations WORK/translations.jsonl --out OUTPUT/bilingual.md
python3 <SKILL>/scripts/littrans.py build --source WORK/source.json --case case.json --out WORK/result.json
python3 <SKILL>/scripts/littrans.py finalize --source WORK/source.json --case case.json --out OUTPUT/result.json
python3 <SKILL>/scripts/selftest.py
```

`audit` 退出码：`0` 表示覆盖、机械检查和绑定后的语义复核均满足 finalize；`2` 表示仍有开放的机械错误或警告；`3` 表示机械检查通过，但覆盖或语义复核未完成。

## 4. 执行流程

### 4.1 读取任务与表达 scope

先读真实 `/input/case.json`、完整 `task.md`、论文和给定术语表，确认输入类型、指定范围、输出字段和人工确认要求。`inspect.task_excerpt` 不能替代完整任务。

scope 可用选择器字符串或 JSON/TXT 文件：

```text
fig:g001,g002    table-wrap:t001    locator:body/sec[2]
role:caption     page:1-4           section:Abstract    id:S000001
```

`role:caption` 同时选择 caption 与 caption_title。短 XML ID 按点号/连字符后缀解析并区分元素类型；不存在或有歧义时失败，不扩大范围。外部 ID 清单必须唯一，格式见 `references/formats.md`。

### 4.2 `prepare`：提取并落盘

```bash
python3 <SKILL>/scripts/littrans.py prepare /input/paper.pdf \
  --case /input/case.json --work /app/work --output /app/output \
  --budget 64 --deadline 900 --throughput-threshold 30
```

主要产物为 `source.json`、`sentences.jsonl`、`batches/B*.json`、`batch_plan.json`、`translator_state.json`、按需生成的 `scope.json/terminology.json`，以及立即写入的 `OUTPUT/result.json` 骨架（`status=partial`）。骨架使用绝对路径，后续 `record` 增量回写同一位置。

`reference`、`metadata`、`running_header` 默认写为 `retained_source`，不占模型批次；参考文献按条目保留，孤立编号与条目正文合并。任务要求翻译参考文献时使用 `--translate-references`。参考文献后的附录必须进入批次，post-reference 自动保留会产生硬错误。

重新 `prepare` 会把旧译文、审计、豁免草稿和复核移为带时间戳的备份；不得复用失效证据。批次请求数与中文速度均为规划估算，不是实测性能。

### 4.3 翻译前检查提取异常

- `low_text_pages` 需视觉/OCR 核对；`excluded_blocks` 只含可审查的重复页眉页脚或几何重叠块。
- 全文中的不支持 JATS 容器为硬错误；局部 scope 只处理范围内容器，范围外数量单独披露。
- 图片型表体产生可豁免的 `table_body_is_image` 警告。必须视觉转录，或记录有证据的范围限制；披露、处置状态与证据保留在 `result.json.uncertainties`，类型为 `kind=table_disclosure`、`sentence_id=null`。
- PDF 使用 span 字号、基线和字体标记上下标/粗斜体，字符不一致时回退。复杂公式、表格、堆叠分式和私用区字符仍需回看原文。
- PDF 栏序同时处理宽跨栏块与双栏底部同高条带；后者连同上方 24pt 内窄标题延后到正文之后。References 后章节、附录及 `content_region` 必须抽查。
- JATS caption title、内联标签、TeX 首选分支和实体保真规则见 `references/formats.md`。长记录须用 `subsentence_map` 逐项映射真实 `source_unit_id`。

### 4.4 锁定术语

外部 CSV 列为 `source,target,aliases,forbidden_target`，多项以 `|` 分隔；也支持 JSON。缺 source/target 的行带行号失败。无外部词表时，Agent 根据真实原文编写 `terminology.json`，提供 `status=locked`、terms 的 source/target/aliases/source_evidence；确实无需术语时显式 `allow_empty=true`。

脚本处理复数、连字符和大小写。锁定 target 与译文采用相同的空白及“的/地/之/、”归一化，`LU 分解` 等术语不会因中英混排空格误报；源文使用的英文别名可原样保留。错误替换仍报警。

### 4.5 分批翻译与 `record`

每个批次给出精确 ID、原文和约束。JSONL 每行一句：

```json
{"sentence_id":"S000001","status":"translated","target_text":"实际中文译文"}
```

`status` 必填：`translated`；`uncertain/untranslated`（须填 `uncertainty.reason`、`source_locator`，不计完成）；`retained_source`（仅限自动保留角色，非空目标必须逐字等于原文）。

缺句默认拒绝，只有显式部分检查点才用 `--allow-partial`。缺句/多余 ID 只预览前 10 个并给出剩余总数。每次成功 `record` 更新断点并增量回写正式 `result.json`，但保持 `partial`，不能代替审计和 finalize。

硬时限下先翻译并逐批入盘，再写复核、审计和 finalize。不得通过跳句、删句或改变分母掩盖预算不足。

### 4.6 语义复核与警告处置

`review.json` 必须含当前 `source.json.extraction_sha256`；该指纹绑定句 ID、locator 和原文。每个需翻译句记录：

```json
{"sentence_id":"S000001","back_checked":true,"semantic_roles_checked":true,"issues":[]}
```

回译核对否定、限定、比较关系、数字与单位归属、术语、引文、上下标、交叉引用和不确定性，执行 `references/review-checklist.md`。

只有 `waivable=true` 的 warning 可豁免，且需精确 `issue_id`、至少 20 字符说明、非空证据和 `reviewed_by`。句级 issue ID 同时绑定原文与译文 SHA-256；任一侧改变都会生成新 ID，旧豁免自动失效。`audit_summary` 报告 `stale_resolution_count` 和前 10 个失效 ID，完整列表在 `audit.json.stale_resolutions`。全局图片表披露不随无关句译文变化。

`audit` 在 `audit.json` 同级生成 `resolutions.draft.json`，预填当前开放、可豁免警告的 ID；空白说明、证据和署名必须实际填写并合并入 `review.json`，草稿本身不构成豁免。

### 4.7 审计、组装与 finalize

`audit.json` 报告 in-scope/字符/unit 覆盖、覆盖口径、机械检查、语义复核、开放与已解决警告、输入哈希和提取指纹。机械审计通过不等于语义正确。

`assemble` 对缺句、空译文、uncertain、untranslated 和非法状态返回部分结果并非零退出。`finalize` 仅在当前重新审计 ready 且合约字段全部解决时写 `status=complete`。

生成器保留原始 `output_contract` 必填字段；未知字段用真实值补充：

```bash
python3 <SKILL>/scripts/littrans.py finalize \
  --source /app/work/source.json --case /input/case.json \
  --values /app/work/contract-values.json --out /app/output/result.json
```

`--values` 不得覆盖 status、translations、audit、coverage 等生成字段；无法确定的字段保持 null 并列入 `unresolved_contract_fields`。默认不重复输出 translations/audit 的大对象别名。

## 5. 最小示例

```bash
python3 <SKILL>/scripts/littrans.py prepare \
  <SKILL>/examples/minimal/input.txt --work /tmp/paper2cn-minimal \
  --glossary <SKILL>/examples/minimal/glossary.txt
```

读取生成的批次，实际翻译、锁术语、复核并执行审计。模板中的 draft/false 状态不能直接通过审计。

## 6. 常见失败与限制

| 情况 | 处理 |
|---|---|
| 缺 Poppler、无文字层、XML 非单篇 JATS | 明确失败或按文档回退；不伪作提取，视觉/OCR 后再处理。 |
| scope 为空、ID 重复/歧义、词表缺字段、JSONL 重复 ID | 修正输入；不扩大分母，不静默丢行。 |
| 批次缺句、旧复核指纹或旧豁免不匹配 | 重新补齐或复核；不得沿用旧绿色状态。 |
| 图片表、长记录、未解决合约字段 | 视觉转录或有证据豁免；逐 unit 映射；提供真实 values。 |

PDF 栏序、续接、上下标与断词均为启发式，不是完整版面或公式语义理解。否定、限定、数字绑定、术语和语言检查只是风险规则，不能证明语义等价或翻译准确率。语义复核记录也不是独立双盲评分。
