---
name: rule-jp-audit
description: "Use when 规则日文依据核查：index-jp 资源更新后，全量生效规则回当前原文核查。"
---

# 规则日文依据核查

先读 `../index-jp/AGENTS.md`。对**全部生效规则**逐条核查，不按资源更新范围或有无日文注释过滤。生效与 `scripts/active_rules.py` 同义：从完整管道移除该规则会改变至少一个文件的终态。规则全覆盖，命中行采样。

## 流程

1. **生成单元**：`uv run python scripts/rule_jp_audit.py units --out <本轮独立工作目录>`。以 `units.json` 的完整 id（卷码:规则行号@内容摘要）为清单，核对 `batch_NN.json` 合并后无重漏。规则、命中或样本证据变化后不得只按行号沿用判定。优先采样对齐卷、正文和不同卷，实际批次和采样覆盖以脚本输出为准。未登记豁免的缺卷须先报用户补充或确认，不用旧批次代替。
2. **判定**：每批一个任务，按批次规模、并发上限和复核能力分波。给子代理批次文件绝对路径，不抄全文；只读判定，核对实际 `output_schema` 要求 `verdicts` 数组及每项的 `id,verdict,reason,jp_evidence`。verdict 取 `ok / wrong / stale_evidence / uncertain`，reason 非空，允许无引文时 jp_evidence 填空串。日文依据只能逐字引用本单元提供的 JP 行；需查原文但证据不足时判 `uncertain`。
3. **机械复核**：取本轮完整产出按批核对 id，合并后运行 `uv run python scripts/rule_jp_audit.py verify verdicts.json --units <units.json>`。核对规则覆盖，逐字检查引文；`wrong` 和 `stale_evidence` 必须有依据。未匹配先回源，不凭引文存在判定归属或结论。
4. **主代理终判**：逐条复核非 `ok`，抽查 `ok`。对可疑规则查所有相关命中、前置规则和日文上下文；需要旧版归因时按对应卷的更新记录定位版本。仅引文过时且前提仍成立时只刷新注释。
5. **落地**：改规则后重跑 `uv run python scripts/sync/x2y.py`，按预期改动位置核对 diff，`rules/` 与 `EPUB/` 同一 commit。分别报告已判规则数/生效规则数、采样行数/命中行数及未决项，不把采样当作命中点穷尽。

## 判定口径

- **撤删**（前提失效）：现版原文支持「旧」不支持「新」——如 S1_01 奇术师案（现版 奇術師は終焉を与える，旧资源作 魔術師，git 旧 ref 实证）。
- **张冠李戴**：注释引文真实存在但属于另一行，本行 X 忠实——撤规则；原意图若确有缺陷，在正确行另立规则。
- **误命中**：通用规则跨卷绞杀正用（采出/开采出、反应在/金属反应在飞舞、公车/社用車）——缩窄正则（lookahead）或收缩为分卷规则。
- **原文内部不一致**（如 S3_05 搀扶案：L167 上条借肩给白井 vs L186/312 肩を貸している白井黒子）：以本行逐字为准，X 逐行忠实即撤规则，不以场景逻辑翻案。

## 经验

- 引文核验的弱匹配（剥汉字前缀落假名锚点）会把真变化洗白（魔術師→奇術師 也能靠尾部「は終焉を与える」假通过）——quoted 引文只许严格逐字 + 括号/ruby 表示差异变体；注释混排提及词（bare）另列覆盖度，不作判据。
- 术语依据见 `index-X/docs/translation-spec.md` 和 `index-X/docs/translation-name-rulings.md`。
- `line` 是规则应用前文本的起始行，同一文件同一规则同一起始行只计一次。`x_text` 为 X 原文，前置规则改过的行另列 `input_text`，以此核对触发条件。行结构变化无法对应时 `x_text` 留空，回源定位，不猜同行。
- `search_needed` 需检索原文；`metadata` 先确认是否有原文对应。只有 `../index-jp/no_original.txt` 内确实缺原文的卷才标 `no_original`，按注释与中文侧依据核实。
