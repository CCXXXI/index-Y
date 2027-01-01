# AGENTS.md

## 项目结构

- `index-X/`：上游 [index-X](https://github.com/1204244136/index-X)（粉丝校对版）的 submodule，pin 即同步点；其 `EPUB/` 是 X 的内容本体，`.agents/`（术语政策）与 Git 提交记录是审查参考源。只读，不在其中编辑。
- `rules/`：x2y 规则数据（严格 TSV：首行表头 `旧<TAB>新<TAB>注释`，规则一行一条 `旧<TAB>新<TAB>注释`，注释可空、写依据（原文引文+理由）；`#` 开头的行是非规则行（禁用规则、卷级说明），同样 3 字段；空行禁止）。`_common.tsv` 为全卷通用段，`<卷名>.tsv` 为分卷段（文件名 = `index-X/EPUB/` 下卷目录名，无规则的卷不建文件）。
- `EPUB/`：对 `index-X/EPUB` 运行 `scripts/sync/x2y.py` 的产物（Y）。EPUB/ 的一切内容都由 X 派生，不直接编辑。
- `scripts/sync/`：同步并分流——`x2y.py`（X → Y 转换引擎，加载 `rules/` 并应用：分卷规则先于通用规则，文件内自上而下）、`update_x.py`（index-X fetch + checkout 上游 ref 起新轮）、`run_all.py` 驱动的分流流水线 + 共用库。
- `scripts/active_rules.py`：报告范围内当前生效的 x2y 规则及首次生效点，供反馈上游。
- `scripts/proofreading_locate.py`：阅读校对定位器（关键词清单 → X 侧全语料计数、目标卷 X/Y 上下文、日文原文侧命中）。
- `scripts/jp_align.py`：BW 行号对齐共享库（index-jp `.cache/bw_aligned` pass 卷注册表、行号直读、对齐语料；上游管线复现见 index-jp `scripts/bw_align.py`）。
- `scripts/agent_proofread/`：agent 通读校对。`run.py` 串联 `plan_chunks.py` 切块派发、`review.py` 与 `verify_findings.py` 验收和按章审读、`scope.py` 查旧串范围与锚点、`progress.py` 续读与已审证据复用、`signals.py` 生成复核线索及可选预填、`sheet.py` 解析和批改编辑表、`packs.py` 拆包与归并、`peer.py` 混合交件与增量复核、`batch.py` 与 `apply_rules.py` 局检、跨卷模拟和逐处核验、`reports.py` 终审对照与归因、`audit.py` 首版预查与增量终审、`final_review.py` 定点回查与报告续读，最后重建及提交登记。
- `scripts/rule_jp_audit.py`：规则日文依据全量核查——生成生效规则、命中样本和当前日文原文的核查单元（`units`），按本机路由导出分批判定任务（`tasks`），机械复核判定（`verify`）。
- `scripts/tag.py`：发新版本（打 tag 触发 release 编译 epub）。
- `.agents/skills/`：任务流程 project skills（`hermes skills trust <仓库路径>` 后按需加载）。
- `../index-jp`（同级目录，如存在）：私有日文原文仓库。需要对照日文时先显式读取 `../index-jp/AGENTS.md`；无原文豁免卷以 `../index-jp/no_original.txt` 为唯一权威。可在 `rules/` 注释中摘抄原文片段作为规则依据，不得将其内容批量导入本仓库。

不变式：**X（`index-X/EPUB`）是上游逐字镜像，Y（`EPUB/`）是 `x2y(X, rules)` 净化产物。**

## X 历史备份

- 日常备份只保留完整 Y 历史实际采用的 gitlink，远端分支名 `pins/<完整 SHA>`，只增不改。上游仍是唯一同步源，备份不接入 `.gitmodules`，不修改子模块的引用或 remote。
- 首次配置或换机：用 `gh` 登录 GitHub，确认本人名下的独立私有备份仓库已禁用 Actions（历史提交带上游工作流）。用 `gh api repos/<owner>/<repo> --jq .id` 取得仓库数字 ID，在 Y 根目录运行 `git config --local indexy.backupRepoId <ID>`。目标和凭据不入库。
- 配置后，同步收尾推进 pin 时自动补传缺少的 X 历史引用并回读。agent 可单独运行 `uv run python scripts/sync/backup_x.py --push` 补传或重试；授权仅限上述私有备份，不推送 Y 主仓、上游分支或标签。
- `uv run python scripts/sync/backup_x.py` 默认只读，退出码 0 表示引用齐全、1 表示有缺口、2 表示出错。用 `--bundle <归档>` 可从已保存的 bundle 提供待补对象。首次备份或恢复演练加 `--verify`，从远端重新下载到空仓库，核验引用、对象完整性和所有 pin 的 `EPUB` 树。
- 独立灾备：`uv run python scripts/sync/archive_x.py .triage/recovery/index-X.bundle` 在空仓库还原核验后才发布离线归档。用 `--verify <归档>` 复核；续建用 `--base <旧归档> <新归档>`。归档另存异机，不以本机对象、reflog 或同盘副本代替。

## 脚本开发

- 功能优先调用成熟库实现（如 argparse 解析命令行、colorama 输出颜色），不手写等价逻辑（如自行解析 sys.argv、拼 ANSI 转义序列）。
- 增改 `scripts/` 后，提交前须跑全量 pytest、`uv run ruff format`、`uv run ruff check`、`uv run ty check`。
- 全量入口：从仓库根运行 `uv run --locked python scripts/test.py`。Windows 有可用的 WSL（含 Linux 版 uv 和 Git）时，`wsl_fast` 组在 WSL 隔离环境中跑，其余在 Windows 原生跑；否则在当前平台跑全量。直接 `uv run pytest` 不分流，可指定用例在当前平台复测。
- 新用例默认原生。只给两端多轮实测均明显受益、无需 Windows 特有行为的测试函数加 `@pytest.mark.wsl_fast`；参数化用例须所有参数都符合。涉及 Windows 特有行为的改动，仍须在 Windows 原生复测相关用例。

## 任务流程

- **同步上游**（index-X 推进 pin 起新轮并分流提交）：流程见 `.agents/skills/sync-triage/SKILL.md`。入口：`uv run python scripts/sync/run_all.py --sync`。
- **阅读校对**（维护者阅读 Y 产物时记下的可疑词句）：流程见 `.agents/skills/proofreading/SKILL.md`。
- **agent 通读校对**：`/agent-proofread <卷>` 默认完整并行，路由配置、执行条件及集中主审入口见 `.agents/skills/agent-proofread/SKILL.md`。脚本从 `uv run --locked python scripts/agent_proofread/run.py prepare <卷>` 开始。
- **规则日文依据核查**（index-jp 资源更新后，全量生效规则回当前原文核查）：流程见 `.agents/skills/rule-jp-audit/SKILL.md`。入口：`uv run python scripts/rule_jp_audit.py units`。

## 提交信息

遵循 Conventional Commits；body 附最小差异摘要（`旧→新`），便于日后回溯。各任务的提交命名见对应 skill。
