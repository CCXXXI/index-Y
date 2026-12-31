# 同步中断、续审与挂起

先核对 Y 的 HEAD 与 gitlink、index-X HEAD、暂存区和工作树、`.triage/sync_round.json`、在途任务与已落地结果。以下材料路径相对 `.triage/`。只处理对应阶段，不用起新轮试探状态。

## 基线异常

- 发现 `rules_backup` 或 `rules_backup.tmp`，先保全并人工核对恢复，不能删除来解除阻断。规则在索引和工作树各有改动（包括暂存删除后磁盘仍有文件）时，分别保全、核对两份版本。
- `uv run python scripts/sync/check_y_freshness.py` 核验工作区；加 `--committed` 核验 HEAD 的 pin、规则及 Y。连换行都按交付字节核对。确认 X 与规则正确后才重跑 `uv run python scripts/sync/x2y.py` 并复验；若是上轮漏交 Y，先提交对应规则效果再起新轮。
- 行结构失配先查 JP 原始页。清单缺失、无 pass 卷或单元不全时先在 index-jp 重建缓存。文本化图片页看上游 `TEXTUAL_IMAGE_HEADERS`；`PAIR_RULES` 不豁免配对和行数。逐卷核实的合法缺席单元见 `check_y_jp_alignment.py` 的 `UNPAIRED_NUMERIC_UNITS`，不把未核实失配当例外。
- **上游历史重写**：旧 pin 不再是新 HEAD 祖先时，在新历史按 author/committer 时间与 subject 找唯一等价提交。仅重跑 `uv run python scripts/sync/upstream_context.py --context-base <COMMIT>`。候选须是新 HEAD 祖先，且与真实旧 pin 的 EPUB 文本（xhtml/opf/ncx）零差异，只允许图片等非文本差异。核对 `upstream_context.txt` 的映射和差异数。实际 X/Y 差异仍取真实 pin。映射不唯一或有文本差异即停报用户，不绕过门禁或伪造归属。

## 续审，不重新导出

1. 块 id 仅在同一份 `review_changes.json` 内有效。逐块核对 `review_blocks.json`（含文件和归属预注）、任务归属、`review_sources.json` 绑定的分页、对齐单元及审查快照。轮次或材料不符先保留现场，不能按编号套旧判定。
2. 原任务尚在运行时不重排。先按[分片审查](review.md)核对实交和可续任务。无在途写入、确需续排时，全量模式用 `uv run python scripts/sync/prepare_review.py --pending` 只排未审块；已有[抽样计划](sampling.md)只用 `sample_review.py --apply`。
3. 换源后先续排再聚合；分页或对齐快照丢失用同一入口从原文重建。分页换版而对齐未变时按分页检索，并核对邻仓缓存。续排与抽样先按当前分页预验已有引文再刷新快照。失败保留快照和判定；补齐原文使空引文不合规时只撤销失效豁免，补核后再续。
4. 在途新增豁免先保留 `unlocated`，运行 `uv run python scripts/sync/prepare_review.py --refresh-exemptions`，核对相关 id 的 `jp_exempt`。该命令不重排任务、不改判定、不刷新原文，旧提示词不代表当前豁免。按整块豁免条件复核后再改判、重新聚合。豁免撤销须补核原文。

确需重新导出时，先验收并存档必要材料。`triage_text.clean_scratch` 将非自管散文件和审查草稿目录轮转到 `prev/`，有内容要轮转时替换旧 `prev/`。不要把 `recovery/` 中的历史 pin 归档当草稿。只有用户明确确认放弃在途审查且必要材料已存档，才可手动运行 `uv run python scripts/sync/update_x.py [--ref REF]` 并入新改动。

## 挂起清单

需暂缓提交的 Y 文件逐行写入 `hold.txt`：`相对路径（不带 EPUB/ 前缀）<TAB>理由`，`#` 开头为注释。导出时排除该路径的块和新增文件的规则效果；收尾不交其 Y 改动，**X 仍随 pin 全量入仓**。

- 以导出、暂存和提交候选中的 Git `R` 记录确认改名。任一端挂起，两端均保留 HEAD 版本；多种配对要核实全部候选。只有 `D`、`A` 时不猜配对，需联动就登记两行或写 `旧相对路径 -> 新相对路径<TAB>理由`。
- 重导和收尾时同时核对工作区 Y 与按 HEAD 规则渲染的纯上游 Y；两者相对 HEAD 都无改动才剔除。回钉恢复旧文不等于解挂。核验未完成保留清单，重试不解挂。
- `--finish` 可先提交未挂起部分并非零退出。核实挂起项后才从清单删行并重跑 `--finish`；处理完挂起再按主流程核对在途规则和备份，不因 pin 已推进就起新轮。
