# 文献翻译复核清单（v1.4.2）

## 一、提取与范围

- 已阅读完整任务，确认 PDF/JATS/纯文本、指定范围、术语表与输出合约。
- scope 来自任务，而非为了凑满覆盖率自行选择。
- 结构选择器得到的覆盖未标成独立合约覆盖；外部句 ID 唯一且均能找到。
- 低文字页、替换字符、私用区字符已回看原 PDF；无文字层时未编造。
- `excluded_blocks` 仅为位置带页眉页脚或几何重叠块，没有删除相同正文、表格单元格或图轴标签。
- 未支持 XML 容器已解析或有范围内排除依据；列表、补充材料、表格和图注未静默遗漏。
- 双栏顺序、跨栏/跨页续接、脚注位置、摘要与章节标题已抽查；宽跨栏 References 与左栏窄标题加双栏底部条带两种版式均已核对，左右栏正文未落入 bibliography；References 后的 Appendix 不再继承 reference 角色，`post_reference_auto_retained_count=0`，附录正文进入翻译批次。
- `<caption><title>` 与 `<p>` 均存在，标题以 `caption_title` 和 `/caption/title` 独立定位。
- 首页元数据角色已核对；正文中的邮箱或 arXiv 引用不会被单凭字符串自动保留。
- 连字已归一；换行连字符按原 PDF 复核，允许保留的断词形式未被误当作规范单词。
- PDF 已优先使用 `poppler_pdftohtml_spans`；降级警告已处理。span 识别的上下标/粗斜体已与原 PDF 抽查，未把日期、图内标签、分式、URL、DOI、snake_case 转成上下标。
- JATS 的 code/underline/sc/named-content/inline-formula/tex-math 语义标签与标签边缘空格已保留；literal `<`/`>` 以实体保存且仍参与数值审计，formula alternatives 未重复拼接。

## 二、术语

- 给定 glossary 全部摄入； malformed 行已修正，没有静默丢弃。
- 自建术语在翻译前锁定，source evidence 能定位到当前句 ID；空 locked 词表只有复核后显式 `allow_empty=true` 才接受。
- aliases、复数、连字符、大小写与易混词已检查。
- `credible interval / confidence interval` 等近义术语未相互替代。
- 缩写首次出现按任务要求处理，之后保持一致。
- 没有通过 resolution 豁免术语硬错误。

## 三、逐句回译

对每条非 reference/metadata/running_header 记录执行并填写 `sentence_reviews`：

- 主体、动作、对象、条件与因果关系未互换。
- `not / no / never / without / only / except` 等否定与限定未丢失或新增。
- `may / might / could` 等认识限定未改成确定事实。
- 比较级、倍数、增减方向与最高级准确。
- 数字、符号、小数点、范围、百分比、倍数、单位和顺序对应；数字与正确主体绑定。自然语序重排不等于错误，数值—单位交换必须拦截。
- 英文数词、千分位、`300k`、`式（2）`、`Smith 等，2020` 和英文模型名密集的中文译文已抽查，未因形式差异被硬误判。
- billion/million/thousand 与 亿/万/千等换算有依据；日期格式转换未改变日期。
- `[n]`、作者—年份引文、图表/公式引用和 XML `xref rid` 完整。
- `<sub>`、`<sup>`、斜体、粗体和公式对象保留；上下标内容与数量一致，标签闭合、属性与嵌套深度一致。原词仍在句内但被移出 i/b 的锚点错误已处理；无锚点的完全改写已用语义回译检查。
- 译文确实为中文，不是英文原文加少量汉字；参考文献按角色保留。
- 不以句长比例代替语义检查；长记录每个源 unit 均有对应译意。
- `uncertain/untranslated` 有定位、原因和建议处理，不计作完成。

## 四、图表、公式与参考文献

- 图题、图注、表题、表注、表内文字按任务范围处理。
- `Figure/Fig. → 图`、`Table → 表`、`Eq. → 式` 等本地化形式不误报，也不得漏编号。
- 图内文字重复出现但位置不同，不因文本相同自动去重。
- 公式中的变量、上下标、希腊字母与比较关系已视觉核对。
- 参考文献默认 `retained_source`，除非任务要求翻译；保留时原文一致，孤立编号与条目正文未拆成两个独立记录。
- 图片型表格体已视觉转录，或 `table_body_is_image` 警告以精确 issue ID、范围限制、证据和复核者豁免；未把图片单元格当作已读取，且披露与证据保留在 `result.json.uncertainties`。
- 原文参考文献缺项或编号异常只披露，不补造。

## 五、结果与证据

- `review.extraction_sha256` 与当前 source 完全一致；重新提取后已重新复核。
- 机械审计与语义复核分别通过；没有把其中一项当成另一项。
- 可豁免 warning 的 resolution 含精确 issue ID、证据和复核者；可使用 `resolutions.draft.json` 中预填的 ID，但空白草稿未被当作已复核；句级 ID 同时绑定 `source_sha256` 与 `target_sha256`，改原文或译文后旧豁免失效，`stale_resolution_count` 已检查；硬错误没有豁免。
- `coverage`、`translated_char_ratio`、`subsentence_coverage` 的分母与 scope 一致。
- `bilingual.md` 无 `〔未译〕`，非空 uncertain 也未被当作完成。
- 每次 `record` 后正式 `result.json` 已回写最新译文但保持 `partial`；跨工作目录仍写入 prepare 记录的绝对路径。
- `result.json` 由当前输入重新审计生成，保留原始合约字段，无伪造状态；默认无重复大对象别名，大论文体积已检查。
- 已核对提交包内脚本与实际测试版本逐字节一致。

## 六、必须保留的限制说明

- PDF bbox+span 提取不是完整版面/公式语义理解；复杂公式、堆叠分式、表格和扫描页需要人工视觉复核，受控上下标测试不等于真实论文召回率。
- 换行连字符仅对白名单常见词修复，其余保守保留；无明确单位/数量结构的数词不做强断言，未知单位与主体共指仍需人工核对。
- 语义规则只能发现部分风险，不能证明翻译等价或准确率达到某数值。
- 批次请求数、中文速度和 900 秒可行性是规划估算，不是平台实测。
- 本地自选论文与合成对抗测试不构成正式案例成绩。
