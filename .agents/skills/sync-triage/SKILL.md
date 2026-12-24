---
name: sync-triage
description: "Use when 同步上游：index-X 推进 pin 起新轮并分流提交。"
---

# 上游同步分流操作手册

本文记录「index-X checkout 新 ref + 重跑 x2y.py 后」把改动审查、入仓的完整方法。

**按阶段选择入口。** 恢复时先核对 HEAD、pin、submodule HEAD、工作区、`.triage/` 在途结果与遗留规则备份。重新导出会轮转草稿；`--finish` 非零退出也可能已经提交，先查实际状态再决定下一步。

```bash
# ===== 起新轮：index-X checkout 上游 ref（自动跑 update_x）+ 导出审查材料 =====
uv run python scripts/sync/run_all.py --sync        # 缺省对齐 origin/master 最新 commit；--sync <REF> 指定
# 要求工作区干净且 submodule HEAD == pin：上轮未收尾会被拒绝（在途审查会被新版顶掉）——
# 先完成审查再 --finish 收尾；只有用户确认放弃在途审查、已存档必要材料时，才可
# 手动 uv run python scripts/sync/update_x.py [--ref REF]
# 起新轮还会先校验 HEAD 自洽（Y == x2y(X)），拦「上轮改 rules/ 后漏跑
# x2y.py」的陈旧 Y——被拒时重跑 x2y.py 并把 Y 侧规则效果提交，再重新起新轮

# ===== 重新导出当前工作区（非续审；将轮转草稿） =====
uv run python scripts/sync/run_all.py

# ===== 人工审查 =====
# 审查 .triage/review_changes.txt（Y 侧文本块 diff 聚合，★ 行为上游 commit
# 归属预注；机器消费权威为同目录 review_changes.json）；
# 有新卷/新章节时另审 .triage/review_rule_fx.txt
#（新增文件的规则生效清单，见「2. 审查材料与审查」），
# 为可疑改动写 x2y 规则（校正或回钉，见「上游错误的规则化」），
# 重跑 uv run python scripts/sync/x2y.py；
# 需暂缓提交的 rel 写入挂起清单 .triage/hold.txt（见「挂起清单」）

# ===== 审查后收尾（自动） =====
uv run python scripts/sync/run_all.py --finish
# 无在途规则和挂起项：有改动时落一笔原子同步提交，工作区清零。
# 有在途规则：按 HEAD 规则独立渲染纯上游 Y，用临时索引提交，不替换工作区规则与 Y，
# 报告待提交清单（非零码退出，轮次保持开放）；把 rules/ 改动与 Y 侧规则效果文件
# 作为单个规则提交入仓（diff 即规则生效形态），工作区清零后本轮才结束。
# 终态：pin 推进到新 ref（X 与上游逐字一致）、Y == x2y(X)，无任何改动残留在工作区
```

`run_all.py` 依次调用的单步脚本（调试/单步重跑时用）：

```bash
uv run python scripts/sync/check_y_freshness.py      # 前置校验：工作区 Y == x2y(X)；--committed 按 HEAD 规则、pin 和已提交的 Y 验证
uv run python scripts/sync/check_y_jp_alignment.py   # 门禁：Y 与 JP 行结构一致（bw_aligned pass 卷）
uv run python scripts/sync/triage_text.py            # 导出审查材料；--commit 覆盖核验 + 原子提交
uv run python scripts/sync/upstream_context.py       # 上游上下文导出 + commit 归属预注（--fetch 起新轮）
# --finish 调用 triage_text --commit，入口内核验 X、Y、JP、轮次和拟提交树。
```

脚本间共享状态在仓库根目录 `.triage/`（已 gitignore）。轮转范围见 `triage_text.clean_scratch`，不要把 `recovery/` 中的历史 pin 归档当审查草稿。

**数据模型**：`index-X/` 是上游仓库的 submodule（pin = superproject HEAD 的 gitlink，
即上轮同步点），X 语料即其 `EPUB/` 树。X 侧「旧」= pin，「新」= submodule HEAD，轮内恒定。

`review_changes.json` 聚合导出时 Y 侧 HEAD→工作区的文本块差异。起新轮时规则未变，差异由上游驱动；修改规则后重导会混入本轮规则效果。新增文件的规则效果另审 `review_rule_fx.txt`。`sync_round.json` 绑定真实 pin、目标 X、规则基线、材料摘要与上下文基线。轮次失配时保留现场，不把其他轮的文件混入本轮。`--finish` 核验覆盖和拟提交树，不代替审查结论验收。规则有独立暂存版本时先分别保全、核对暂存和工作树改动。
以下改动不进 `review_changes.json`（文本块提取不可见或机械过滤），未挂起时随原子提交入仓：

- 纯格式化/属性/版式改动（文本块零差异的文本文件）；
- 非文本改动（css/图片/字体等，经两侧逐字节镜像校验）；
- opf 的 `dcterms:modified` 时间戳块（机械滤除）；
- 新增/删除文件（上游增删章节，内容审查属通读校对而非同步审查；新增文本文件的规则生效形态单列 review_rule_fx.txt 审查，见「2. 审查材料与审查」）；
- xhtml rename：纯移动文本零差异（随原子提交），捆绑的文本改动照常进材料。

**重新导出与续审不同**：`triage_text` 默认从实时工作区重新提取材料，把非自管散文件和 `verdicts/`、`review_chunks/`、`review_prompts/` 轮转到 `.triage/prev/`，有内容要轮转时替换旧 `prev/`。`--commit` 不轮转。审查中保留原材料和块 id，先核验、存档结果再决定是否重导；不得把旧 verdict 按编号套到新材料上。

## 分流规则

终态模型：**X 是上游逐字镜像（index-X@pin 的 EPUB/ 树），Y 是 `x2y(X)` 净化产物；
每次分流结束工作区必须清零。**

1. **正常同步**：Y 侧改动看起来正常 → 随原子提交入仓。
2. **疑似上游错误**：确认后写成 x2y 规则（能修正写**校正规则**，有证据但无法修正写
   **回钉规则**把该句钉回旧译文），重跑 `scripts/sync/x2y.py` 后 Y 即净化。X 侧照常
   接收上游原文，Y 侧为规则净化后的文本。判 suspect 与写规则都以可坐实的积极证据为
   前提（宁漏报勿误报：宁可放行上游错误改动，不错误指控上游正确改动；「新旧难辨优劣」
   不构成证据，放行入仓）。
3. **规则生命周期**：失活规则保留不删（X 持续增长，错误类规则可能在新内容上复发，
   删除会把未来的漏校正变成人工审查成本，保留的扫描开销可忽略）。同步流程不产出
   失活报告；向上游反馈规则生效状态时用 `scripts/active_rules.py` 现场实测。
4. **规则键腐烂**：上游机械规范化（标点翻转、同句改写）会使既有规则键失配停火，
   Y 退回未净化形态，该句以「净化形态→原始缺陷形态」的退化样态重现审查材料。复核
   此类 suspect 时按管道顺序检查既有规则的输入和终态；原始 X 零命中不能证明规则失活。确认缺陷仍在且旧键失配后更新键，核实同段其余规则未受波及，不新建重复规则。

## 提交形态

同步提交包含 gitlink 推进和未挂起的 Y 侧改动（纯上游形态）；有在途规则时另作
规则提交（rules/ 改动与其 Y 侧规则效果同 commit，diff 即规则
生效形态，便于人工核查）。原子提交命名 `fix: sync X/Y ← index-X@<ref>（N 文件，
M 处文本修订）`，body 列逐文件摘要；规则提交命名 `fix: 校正…（卷清单）`，body 附
最小差异摘要（`旧→新`）。X 是上游逐字镜像（含已鉴定并写规则的缺陷文本），Y 是
净化产物；`check_y_freshness`（--finish 前置）保证不变式对全部文件成立。

## 0. 前置校验：Y 必须与当前 X 同步

**分流前先确认 Y 是由当前 X 生成的**，否则审查材料系统性失真（典型原因：忘记重跑
x2y.py，Y 滞后一个上游版本）。

- 症状：改动块异常多；抽查发现 Y 缺上游文本修订。
- 根因：x2y.py 的输出 = `copytree(X)` + fixes，X 若在跑完后又更新，Y 即滞后。
- 验证：`check_y_freshness.py` 用 `regex` 模块（规则含 `\p{}`，stdlib `re` 不支持）
  复算 `fixed(vol, X内容)`，按交付字节核对 Y；仅 Y 换行不同也会提示重渲染。
- 处理：确认 X 和规则正确后重跑 `uv run python scripts/sync/x2y.py`，复验并从对应阶段继续。

## 0.5 分流中途修改规则

审查中改 `rules/` **无需中途提交**。先保留改规则前的 Y 基线，重跑 `uv run python scripts/sync/x2y.py`，对比两次渲染核实规则效果；不要用包含上游改动的 HEAD diff 代替。保留本轮审查材料至验收结束，规则改动留在工作区由 `--finish` 延迟落地（见「4. 收尾」）。

## 1. 通用 git 操作坑（本仓库路径含中文）

- **NUL 分隔**：路径含空格/中文，解析 `git status --porcelain`、`--name-status` 等输出一律加 `-z`（非 z 模式下带空格路径被引号包裹、quotepath 下非 ASCII 被八进制转义，按行解析会静默失配）。rename 的两个路径顺序**因命令而异**：`git status --porcelain -z` 反转为 `to\0from`（省略 `->`），而 `git diff --name-status -z` 与非 z 相同为 `from\0to`（git 2.55 实测，勿凭文档记忆推断）。
- **批量读 git 对象**：逐个 `git show HEAD:path` 起上千个子进程很慢；改用 `git ls-tree -r -z HEAD` 取 path→sha 映射，再挂一个持久的 `git cat-file --batch` 进程按需读内容。
- **挂起与改名**：`triage_text` 先暂存 `EPUB` 和 `index-X`，展开新增目录后再核对挂起清单，已确认的改名按任一端登记、两端一起挂起。`lib_triage.y_status()` 只读；`--commit` 不重导审查材料，非零退出时仍须核对 pin 与剩余改动。
- **按路径提交**：分流在途期间索引长期保持大量暂存，任何提交（含文档/脚本这类无关提交）都必须带路径限定（`git commit -m msg -- <paths>`），否则裸 `git commit` 会把全部在途暂存卷进去；`--fixup`/`--amend` 等不接受 pathspec 的形式同样吞整个索引——手写 fixup 消息再带路径（`git commit -m "fixup! <目标主题>" -- <paths>`）。工作区恢复同理：`git checkout -- <path>` 从索引恢复（拿到的是已暂存的改动），要从 HEAD 恢复用 `git checkout HEAD -- <path>`。
- **Python 生成清单喂 bash 循环**：Windows 文本模式写出 `\r\n`，`while read` 读入的路径带尾 `\r`，git 路径匹配全部失败；先 `tr -d '\r'`，或全程在 Python 内处理。
- **cwd 漂移**：terminal 会话的 cwd 跨调用保持，`cd` 进相邻仓库后 `git show HEAD:EPUB/...` 会作用在错误仓库上（路径不存在时返回该仓库 HEAD 的提交信息而非报错，是假阳性来源）；跑仓库命令前先确认 cwd。Hermes 文件工具的相对路径同样跟随 terminal 实时 cwd。

## 2. 审查材料与审查

`review_changes.json`：跨脚本机器权威，块内保存 files/old/new/commits/annotations，任意多行与控制前缀均可逆。
`review_changes.txt` 由 JSON 派生供人阅读：Y 侧文本块 diff 按块聚合（相同改动跨文件去重为 `[N次]`），
每块 `- 旧` / `+ 新` 两行（结构改动为块组多行），块尾 `★` 行是上游 commit 归属预注，详见「上游提交记录的使用纪律」。
写规则需要 X 侧原文时直接在 `index-X/EPUB/<卷>/` 检索片段。

`review_rule_fx.txt`：新增文本文件（新卷/新章节）的规则生效清单——新增内容未经
审查，规则在其上的生效（旧 = X 上游原文，新 = 规则输出）按规则归组列出（出处
行号 + 规则注释 + 聚合块与命中文件），逐条确认未误伤新内容；误伤修规则（守卫/
作用域），重跑 `x2y.py` 后核验该处 X/Y；重新导出才会刷新本文件。无生效
时文件不产出（陈旧文件自动清除）；挂起清单内新增文件的生效同样豁免。

### 上游错误的规则化

确认有缺陷的块写成 x2y 规则（默认分卷 TSV），重跑 `x2y.py` 后核验 Y 侧终态：

- **校正规则**（缺陷文本 → 修正文本）：确认是上游错误且能给出修正时使用；有原文对照的规则在 TSV 第三列（注释列）附原文引文与理由。
- **回钉规则**（新文本 → 旧文本）：有积极证据表明新译有误、但无法给出修正时使用，把该句钉在旧译文上（「存疑」指有具体疑点支撑，如无原文坐实的新旧难辨不适用——放行入仓不写规则）。上游日后再改这句时规则失配，该句以新形态重新进入审查。
- 回钉不等于默认整句恢复旧译：先检查旧译是否仍含上游本批已正确修正的问题（如第三人称旁白的「我／我们」、多余前缀）。新旧各有问题时写最小校正规则，只修有积极证据的缺陷，不让另一处正确改动回退。
- 规则键要求：
  - 键在全卷 X 中的命中数必须恰为预期（防误伤，短键务必实测计数）。
  - 回钉/插入类规则的键不得命中旧文本（否则改写既有正确文本）；把键加长到只匹配新文本。
  - 默认写分卷规则限定作用域；跨卷通用的高置信缺陷才进 `_common.tsv`。
- **行结构以 JP 为唯一权威**（`check_y_jp_alignment.py` 门禁强制，run_all 默认流与
  --finish 均跑）：bw_aligned pass 卷逐单元要求 Y 文件行数 == JP 对齐单元行数。
  回钉恢复被删内容、插入补译、删除上游误加时，值按 JP 行结构行内书写——JP 多句
  合一段就并段，不照搬旧译的拆段（旧译拆段未必忠实 JP）。清单缺失、无 pass 卷或单元不全时先在 index-jp 重建缓存。文本化图片页按上游 `TEXTUAL_IMAGE_HEADERS` 豁免；`PAIR_RULES` 不豁免配对和行数检查。逐卷核实的合法缺席单元在
  `check_y_jp_alignment.py` 的 `UNPAIRED_NUMERIC_UNITS` 显式登记，脚本自动跳过。门禁报失配时先复核 JP
  原始页：确系规则前提错误（如误判「原文无节号」删了上游正确行）则删除该规则
  （证伪证据写入 commit message），不改 Y 迁就规则。

### 正常性判断

上游同步的文本改动绝大多数是：术语统一、错别字、的地得、标点全半角、人名译名统一、以及整段流畅的重译。这些都算正常。

需要**剔除留审**的异常特征。上游的错误改动一般是**批量替换未经充分检查**的机械产物；整卷的「重译波」同样可能是批量机械产物，不因其文风统一而豁免逐块判定：

- 明显退化（错别字、的地误用方向反了等）；
- 重复字词/标点、混入杂字符；
- 删字导致病句、句子成分残缺；
- 无法从翻译角度解释的名词/术语替换；
- 数字、专名改动且无规律可循。

**对照前显式读取 `../index-jp/AGENTS.md`，按其中的核实规则和例外执行。** 语义/措辞类改动（含整句重译、含义反转、语序调整）须对照日文后再判；通顺不等于正确。人名/译名统一类改动查既定裁定和 Y 语料惯例，统一成错误形式即退化。

- 术语统一波次先查上游有无新增译注说明政策（命中不全 ≠ 批量误替，可能是按政策的语境区分；带 ruby 注音的术语在文本块提取中是独立块，按基底+注音结构核对命中范围与未命中原因）；统一方向的判定看目标形式是否为错误形式（原文既定形式或语料多数形式任一成立即非退化），不看改前是否为多数。
- `Note.xhtml` 译注的新增/调整是翻译团队自加内容，无原文可对照，按事实准确性审查。
- 插入块可用上下文自洽性实证：若后文存在引用该插入内容的悬空指代（旧文本中无先行词），插入即补译而非杜撰。

难以判断的一律保留审查；处分（写规则）以可坐实的积极证据为前提，宁漏报勿误报。

### 上游提交记录（index-X submodule）的使用纪律

`index-X/` submodule 是审查参考源（仅经 git plumbing 读，不依赖其工作区状态）。`upstream_context.py`（run_all 自动调用，起新轮带 `--fetch`）做两层机械工作：

- **pin 区间列举**：基准 = superproject HEAD 的 gitlink（上轮同步点），新侧 = submodule HEAD（本轮 checkout 的 ref），区间精确到 commit。导出区间内逐卷新 commit 列表（含 body）至 `.triage/upstream_context.txt`；origin/master 领先本轮同步点时附注（属下轮内容）。
- **块级预注**：`★ commit <sha>: <subject>` 插入审查材料块尾（prepare_review 解析时跳过），标出块的引入 commit（块文本在区间 commit 的 diff 纯文本中整段逐字命中，时间序；短块要求双侧命中同一 commit，整句逐字巧合概率可忽略故无需统计门槛）。2+ 个 = 振荡链（旧文命中首改、新文命中末改）/多区域段落块/聚合块拆分波次。`未定位` = 无逐字命中（1 字块、ruby 隔断、规则交叠等）——宁可空缺不错指。body 在 `upstream_context.txt` 区间列表查。
- **历史重写区间**：上游重写历史会使旧 pin 不再是新 HEAD 祖先，默认门禁必须保留。先在新 HEAD 历史中按 author/committer 时间与 subject 定位旧 pin 的唯一等价 commit，再运行 `uv run python scripts/sync/upstream_context.py --context-base <COMMIT>`（在途重跑同样用此单步命令）。脚本强制候选是新 HEAD 祖先、与真实旧 pin 的 EPUB 文本（xhtml/opf/ncx）零差异，只允许图片等非文本差异，并在 `upstream_context.txt` 记录映射与差异数；实际 X/Y diff 始终仍取真实 pin。映射不唯一或存在文本差异时中止报用户，不绕过门禁、不伪造归属。

提交记录是上游的**自报证据，不免检**。使用分四层：

1. 提交记录描述的 `旧→新` 与实际 diff 机械一致；
2. 所引日文原文真实存在——程序化 grep 核验；
3. 引文是否真支持改动方向、统一方向裁定是否合理；
4. 提交记录未说明改动依据的块（如整卷重译波）走原有 JP 核实路径，不变。

提交记录的检索价值：把语义块的「开放式 JP 检索」降级为「按引文确认」；但读完 `upstream_context.txt` 与 ★ 预注后仍按「正常性判断」逐块判定。

### 大规模 AI 审查（子代理流程）

候选块多、语义改动占比大时，派子代理分片对照日文。按任务所需上下文、实际并发上限和主代理复核能力分波。**先做机械筛选，风险块一律全量深审。**

```bash
uv run python scripts/sync/prepare_review.py   # 解析材料 → jp_text/ 原文 + review_chunks/ 任务块 + review_prompts/ 提示词
# 如需验收抽样，在派发前先按下文 --plan。按本轮任务清单逐波派发 task_NN.md。
uv run python scripts/sync/aggregate_verdicts.py  # 校验完整性 + jp 引用逐字核验 + 导出 suspect/unsure/unlocated
```

- **行号直读**：`ranges` 与 `files` 逐次对应，记录旧、新物理行区间，缺侧为 null。带 `jp_loc` 的块看对应 JP 行和上下文；失配判 `unlocated`，纯删除、结构变动等未定位块按提示词检索。扩大上下文可查 `jp_text/<卷>.aligned.txt`。引文必须能回到当前分页，不能只命中对齐缓存。
- **缺卷**：仅 `../index-jp/no_original.txt` 登记的缺卷豁免对照，其他缺卷以 `index-X/EPUB/` 完整目录名报用户补充，停止相关判定。在途新增豁免，先保留 `unlocated`，运行 `uv run python scripts/sync/prepare_review.py --refresh-exemptions`，核对 `.triage/review_blocks.json` 中相关 id 的 `jp_exempt`。只在整块所涉卷均豁免时，按中文语境和惯例复核后才可改判并留空 jp；reason 注明依据，重新聚合。该命令不重排任务、不改判定、不刷新原文；已有提示词仍按派发时版本，不能据此推断当前豁免。豁免撤销后须补核原文。
- 仅全半角差异（如 ＆→&）由 prepare_review 自动判 ok 写入 `verdicts/auto.jsonl`。上标、圈号等其他兼容折叠照常审查。其余块按 diff 片段形态聚合：≥3 块同形态整簇不拆分，簇按大到小装箱成 ≤50 块任务（超 50 的簇才切分）；任务 JSON 带 clusters 字段、提示词附簇判定口径（代表块严格对照、成员逐块确认语境、同簇证据共享；像/象类语境敏感替换仍逐块判）。形态 Top 与逐任务簇规模打印供抽查。
- 子代理 verdict 是自报结论：suspect/unsure/unlocated 逐条人工复核、ok 抽查后，再放行或写规则。错位治理类提交（红/黄区）的 suspect 复核先过两道排伪：①「被删」内容可能只是归位移位——在新 X 全卷检索该内容，仍在则放行；②块截断会把句内重组伪装成漏译——回源文件读完整段落再判（如从句提前）。复核「归属/指代错改」类时，以 jp 叙述行（谁皱眉、谁答话）锁定说话人，不凭语感觉归属。
- **波次验收与故障恢复**：`completed` 不代表产物齐备。逐任务核对实际派发、回执、chunk 与 verdict 的 id 和行数，排除遗漏、重复、越界，验证证据后才报完成。先保留有效结果；任务仍在运行时不要重复派发。已结束且有缺口时，核实归属、权限、明确的预算限制和可续状态，能续则由原分派会话用 `delegate_task(action='continue')` 续原任务，不可续才补派或由主代理接手。要求先读已有 verdict、只补缺失 id，逐块增量落盘。
- **非 ok 复核补充**：unlocated 先查 `jp_loc.context`，相邻行含有对应原文时可据以改判，仅前后文也无法定位才维持；卷外原文（如 BW 简介）的人工改判保留 unlocated 并另记依据，由人工复核承接，`sample_review.py --apply` 会重建 `jp_text`，正式 ok 所需的卷外原文应先纳入生成器；`Note.xhtml` 译注同样无原文可对照，verdict 保留 unlocated（cls=semantic、jp 空），人工按事实准确性复核并在 reason 记录放行，不改 cls=form 绕过聚合校验。数字改动不得按中文阅读语感直接判 suspect：本语料日文有按位记数形态（如一〇〇=100、一二時間=12 小时、二三日=23 天、四五センチ=45 厘米），须结合同语料数字形态与上下文核实。字形相似不构成放行依据，原文指定的字符被换成另一字符仍按语义变动审；标点全半角差异本身不构成 suspect。量词、单复数与指代以同卷前后文实证，不因原文未标量词就直接停在 unsure；仍无积极退化证据才放行。
- **验收抽样**：默认全量深审。仅在本轮验收目标允许抽样时，结合改动风险和明确的资源约束决定是否抽样，说明依据；要求全量时不得自行降级。`uv run python scripts/sync/sample_review.py --plan` 会清理无产出的旧任务并生成 `sample_plan.json`，只在无运行中任务时切换。待审块中 `red_flag` 命中（整块删除、ASCII 字母数字序列变化、新增重复字词或标点）、小子波及无归属块全量深审，其余按子波等距抽取，参数见脚本。等距抽样可能漏掉孤例或集中在样本外的整组错误，不承诺固定检出率。
- **抽样收尾**：已有计划只用 `uv run python scripts/sync/sample_review.py --apply` 续排。若 `sample_plan.json` 丢失，按同轮 `sample_plan_mirror.json` 找回，不能重新抽样；两份不一致时先保全核对。按同子波样本、排雷块与已审块的去重并集判定升级；一旦升级，改判也须补齐。重复 `--apply`，直到无新增升级、无缺口。覆盖外放行写入 `verdicts/auto_sample.jsonl`，与逐块深审和兼容规范化分列。全量聚合确认缺 0、复核非 ok 与抽查 ok 后，才写规则并走 `--finish`。
- **判定来源**：任务按提示词写入 `verdicts/task_NN.jsonl`，每条保留该任务的 `task_key`，由 `dispatch/` 核对材料版本和分派范围。`task_owners.json` 按轮次记录各块最新任务号与键；转派后旧任务保留先前已审块，迟到的补答不计入覆盖。切抽样清理回执或复用任务号不恢复旧权限，勿单独删除归属记录。主代理直接补审用 `verdicts/manual.jsonl`，不与任务判定重复。`review_sources.json` 绑定分页、对齐单元与审查快照；换源后先续排再聚合。分页换版而对齐未变时按分页检索，并核对邻仓缓存。
- **在途续审**：id 只在同一份 `review_changes.json` 内有效。续审、抽样和聚合逐块对照 `review_blocks.json`（包括文件和归属预注），不一致时保留现场，不按编号套用旧判定。无在途写入时用 `prepare_review.py --pending` 续排未审块；抽样中沿用 `sample_plan.json` 和 `--apply` 修复缺失的任务或提示词。分页或对齐快照丢失时用同一入口从原文重建，每段连续引文必须在当前原文单页内命中，跨页或省略处用 `…` 分隔，对齐文本仅供定位。`--pending`、`--plan`、`--apply` 先按当前分页复核已有判定，再刷新快照和任务；引文预验失败保留快照和判定，原文补齐导致空引文不再合规时只撤销失效豁免。`auto` 只由抽样脚本生成，聚合按当前计划与样本判定重验资格。
- **暂停**：遇到实际阻塞或触及明确的停止条件时，暂停派发，保留已验收结果，报告原因、在途任务和待派清单，等用户消息；不自行设置定时任务或自动续跑。

## 3. 挂起清单

需暂缓提交的 rel 写入 `.triage/hold.txt`（每行 `相对路径（不带 EPUB/ 前缀）<TAB>理由`，
`#` 开头为注释）：该 rel 的块不进审查材料，`--commit` 跳过其 Y 侧提交（X 侧随 pin
全量入仓）。重导和收尾都要核对工作区 Y 与按 HEAD 规则渲染的纯上游 Y；两者相对 HEAD 都无改动才剔除。回钉使工作区恢复旧文不代表解挂。核验未完成时保留清单，重试不解挂。

改名以本轮导出、暂存和提交候选的 Git `R` 记录为据。任一端挂起，关联路径都保留 HEAD 版本；有多种配对时核实所有候选。只有独立删除和新增（`D`、`A`）时不猜配对；需联动时登记两行，或写 `旧相对路径 -> 新相对路径<TAB>理由`。

`--commit` 后仅剩挂起改动时
单列报告并以非零码退出（轮次保持开放，下一轮 `--sync` 仍被 update_x 拒绝）；
核实完成后从清单删行重跑 `--finish`（Y 侧改动经 freshness 验证后直接随原子提交
入仓），直至输出「工作区已清零」。

## 4. 收尾

只要实际推进了 pin（包括挂起或规则延迟提交导致的非零退出），按 `AGENTS.md`「X 历史备份」另跑 `uv run python scripts/sync/backup_x.py` 核对远端。缺口与同步状态分开报告，把脚本给出的补传命令交维护者手动执行。不能因备份未完成而重复提交同步或覆盖旧引用。

`--finish` 与直接 `triage_text.py --commit` 共用收尾入口。X 的 EPUB 树须完整，拒绝隐藏跟踪文件或忽略新规则表。遇到遗留的 `.triage/rules_backup` 或 `.tmp` 备份时，收尾及 `--sync` 均阻断，先保全并人工核对恢复。

- **无在途规则**：先跑 check_y_jp_alignment，再由 triage_text `--commit` 核验覆盖（文本块/新增/删除/纯格式化/非文本镜像/挂起；非 Y 侧 stray 同样列出）。覆盖核验失败时该次调用不提交，先处理未覆盖项。核验通过后可提交未挂起的改动；若仍有挂起项，非零退出时 pin 可能已推进。
- **有在途规则**：同一路径在暂存区和工作树各有改动（包括暂存删除后磁盘仍有该文件）时先保全、核对两份改动。单侧改动可保留，已暂存的规则不会混入同步提交。工作区 Y 与按 HEAD 规则独立渲染的纯上游 Y 均须通过 JP 门禁。用临时索引提交纯上游形态，不替换工作区 `rules/` 或 `EPUB/`；非零退出，轮次保持开放。
  先处理剩余挂起项，再核对待提交清单，把 `rules/` 改动与 Y 侧规则效果文件作为单个规则提交入仓（diff 即规则生效形态），工作区清零后本轮结束，无需再跑 `--finish`。
