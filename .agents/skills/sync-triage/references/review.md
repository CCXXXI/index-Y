# 分片审查与验收

从 Y 根目录运行，材料路径相对 `.triage/`。先按主流程确认轮次并读 `../index-jp/AGENTS.md`。已有任务或判定时先按[在途恢复](recovery.md)核实续点，不重新导出或重建整批。

## 分片审查路由

本机用 `git config --local indexy.syncReviewRoute '路由 提供方 模型 推理强度'` 固定获准处理本项目中日文的路由。选型时用相同的校正前分片独立盲审，先核交件、取材范围和引文，再在共同合格的分片上比较漏报和误报。按原因复核，区分上游修订和 Y 规则效果；同一错误批量复现时另计主审需复核的块数。

派发前读 `git config --local --get indexy.syncReviewRoute`，核对本会话可选路由及其提供方、模型和推理强度。每个任务用第一项显式设置 `delegate_task` 的 `option`，收件时逐任务核对实际路由。未配置、不可用或不符时暂停受影响的分片，保留已验结果并报告，不自行换用其他路由。

## 准备与派发

1. 新材料运行 `uv run python scripts/sync/prepare_review.py`。核对 `review_blocks.json`、`jp_text/`、`review_chunks/` 和 `review_prompts/`。只有逐字全半角映射（如 `＆→&`）可由脚本自动写入 `verdicts/auto.jsonl`，上标、圈号等其他兼容变换仍审。若本轮允许且决定[抽样](sampling.md)，先生成计划再派发。
2. 每个任务按绝对路径引用一份 `review_prompts/task_NN.md`，按上下文、实际并发和主审复核能力分波。对任务 JSON 的 `clusters` 按提示词严格核对代表块，逐块确认成员语境。证据可在同簇共享，语境敏感替换（如像／象）不能整簇照判。
3. `files` 与 `ranges` 逐次对应，后者为旧、新物理行范围，缺侧为 null。有 `jp_loc` 先读对应行及邻文，失配判 `unlocated`，纯删除、结构变动等按提示词检索。`jp_text/<卷>.aligned.txt` 仅供定位。连续引文须逐字落在当前原文单页，跨页或省略用 `…` 分隔。
4. 仅 `../index-jp/no_original.txt` 登记的缺卷豁免。其他缺卷以 `index-X/EPUB/` 完整目录名报用户补充，停止相关判定。只有整块所有卷均获豁免，才可按中文语境和惯例复核、留空 `jp`，在 `reason` 注明依据。豁免或原文变化按[在途恢复](recovery.md)处理。

## 验收与补缺

- 逐任务核对实际派发、回执、任务块和 `verdicts/task_NN.jsonl` 的 id 与行数，排查遗漏、重复和越界。每条保留该任务的 `task_key`；`dispatch/` 绑定材料与分派范围，`task_owners.json` 记录各块最新归属。转派后旧任务保留先前已审块，迟到补答不计覆盖；清理回执或复用任务号不恢复旧权限，不单删归属记录。
- `completed` 不等于交齐。保留有效结果，不重派在途任务。已结束仍缺件时，核实归属、权限、预算和可续状态；优先由原会话用 `delegate_task(action='continue')` 续原任务，否则补派或由主审接手。先读已有判定，只补缺失 id，逐块落盘。主审直接补审用 `verdicts/manual.jsonl`，不与任务判定重复。
- 抽样先完成升级补审。运行 `uv run python scripts/sync/aggregate_verdicts.py`，确认缺 0、引文核验通过。逐条复核 `verdict_suspect.json`、`verdict_unsure.json`、`verdict_unlocated.json`，抽查 `ok`。改判后重新聚合；引文存在不等于支持改动方向。

## 复核非 `ok`

- `unlocated` 先查 `jp_loc.context`，邻行确有原文可据以改判。卷外原文（如 BW 简介）另记人工依据，保留 `unlocated`；要转正式 `ok`，原文须先进入生成器，不能手补会被重建的 `jp_text/`。`Note.xhtml` 译注也保留 `unlocated`（`cls=semantic`、`jp` 空），在 `reason` 记录事实核查结论，不改 `cls=form` 绕过校验。
- 对「删漏」回新 X 全卷查是否移位，回源读完整段落排除分块截断或从句提前。对归属和指代，按日文叙述行确认动作主体和说话人。
- 数字先核同卷记数方法和上下文，如 `一二時間` 可能是 12 小时、`二三日` 可能是 23 天。字形相似不能放行原文指定字符的变动；全半角差异本身也不是退化。量词、单复数和指代须查前后文，不能只因日文未标量词就停在 `unsure`。

查清实际改动与原文后，按主流程的证据标准决定放行或写规则。逐块审查、全半角规范化、抽样覆盖外放行分列报告。
