"""按阶段准备同步审查材料或在验收后收尾。

默认（人工审查前）：check_y_freshness → JP 门禁 → triage_text 导出审查
材料（Y 侧文本块 diff）→ upstream_context（pin 区间记录 + ★ 预注）。
--sync 时先跑 update_x.py（index-X submodule checkout 上游 ref 起新轮）再接
默认流程——要求工作区干净且 submodule HEAD == pin，上轮未收尾会被拒绝
（在途审查会被新版顶掉）；另校验 HEAD 自洽（Y == x2y(X)），拦上轮改 rules/
后漏跑 x2y.py 的陈旧 Y。默认导出会轮转已有审查草稿，不用于续审。
--finish（人工审查后）：check_y_freshness → JP 门禁 → triage_text --commit
（原子同步提交，纯上游形态）；rules/ 有在途改动时以 HEAD 规则在独立临时目录渲染纯上游 Y，
经临时索引落纯上游提交（不拆卸工作区 rules/，暂存规则原样留在索引，提交窗口内对 rules/ 的
新写入不被覆盖），报告待提交清单并以非零码退出（轮次保持开放）——规则提交
（rules/ 与 Y 侧规则效果同 commit，diff 即规则生效形态）落地后本轮才收尾。
推进 pin 后自动补传已配置的 X 私有备份并回读；备份失败不撤销本地提交。

子脚本失败即中止。非零退出不代表未提交；先核对 HEAD、在途任务和索引状态再恢复；
遗留 rules_backup(.tmp) 时 --finish/--sync/直接 --commit 均阻断，须先人工核对恢复。
用法: uv run python scripts/sync/run_all.py [--sync [REF] | --finish]
"""

import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib_triage import (
    assert_rules_visible,
    ensure_x,
    pin_sha,
    repo_root,
    triage_parser,
    x_head,
)

SCRIPTS = os.path.dirname(os.path.abspath(__file__))


def run(script: str, *args: str) -> None:
    print(f"\n===== {script} {' '.join(args)} =====", flush=True)
    r = subprocess.run(
        [sys.executable, os.path.join(SCRIPTS, script), *args], check=False
    )
    if r.returncode != 0:
        raise SystemExit(f"{script} 失败（exit {r.returncode}），中止")


def guard_rules_backup(root: str | None = None) -> None:
    root = root or repo_root()
    backup = os.path.join(root, ".triage", "rules_backup")
    for transaction_path in (backup, backup + ".tmp"):
        if os.path.lexists(transaction_path):
            rel = os.path.relpath(transaction_path, root)
            raise SystemExit(
                f"检测到 {rel}：上次 rules 延迟提交事务可能中断。"
                "为防覆盖唯一备份，本次已阻断；请先人工核对并恢复该备份"
                "（不要删除），再重跑。"
            )


def finish() -> None:
    guard_rules_backup()
    run("triage_text.py", "--commit")


def update_x(ref: str | None) -> None:
    """起新轮前置：工作区必须干净、submodule 已在 pin 上，否则在途审查会被新版顶掉。

    用户确认放弃在途审查且必要材料已存档后，才可手动运行 update_x.py 并入新改动。
    """
    guard_rules_backup(repo_root())
    r = subprocess.run(
        ["git", "status", "--porcelain", "-z"],
        capture_output=True,
        text=True,
        check=True,
    )
    if r.stdout:
        raise SystemExit(
            "错误：工作区有未提交改动，拒绝并入新上游。先核对工作区和在途审查状态；"
            "仅在上轮审查验收后用 --finish 收尾。"
        )
    if x_head() != pin_sha():
        raise SystemExit(
            "错误：submodule HEAD 已离开 pin（上轮在途），拒绝再并入。"
            "先核对在途任务，完成审查验收后用 --finish 收尾。"
        )
    assert_rules_visible()
    # 先核验实际提交树，不能让缺件或陈旧的 Y 混进新轮。
    print("\n===== check_y_freshness.py（HEAD 自洽门控） =====", flush=True)
    r = subprocess.run(
        [sys.executable, os.path.join(SCRIPTS, "check_y_freshness.py"), "--committed"],
        check=False,
    )
    if r.returncode != 0:
        raise SystemExit(
            "HEAD 的 X/Y/rules 不自洽（上轮改 rules/ 后漏跑 x2y.py？）。先重跑 "
            "uv run python scripts/sync/x2y.py，把 Y 侧规则效果提交，再开始新一轮"
        )
    run("update_x.py", *(["--ref", ref] if ref else []))


def main() -> None:
    parser = triage_parser(__doc__)
    parser.allow_abbrev = False
    parser.add_argument(
        "--sync",
        nargs="?",
        const="",
        metavar="REF",
        help="起新轮：先运行 update_x（index-X checkout 上游 ref；缺省 origin/master 最新 commit）",
    )
    parser.add_argument(
        "--finish",
        action="store_true",
        help="审查后原子同步，推进 pin 后补传已配置的 X 私有备份；在途规则另行提交",
    )
    args = parser.parse_args()
    ensure_x()
    if args.finish:
        if args.sync is not None:
            parser.error("--finish 不接受 --sync 参数")
        finish()
        return
    if args.sync is not None:
        update_x(args.sync or None)
    run("check_y_freshness.py")
    run("check_y_jp_alignment.py")  # Y 与 JP 行结构一致性门禁（bw_aligned pass 卷）
    run("triage_text.py")
    # 上游上下文（commit/记录预注）须在 triage_text 之后：预注基于其刚覆写
    # 的审查材料；起新轮时带 --fetch，在途重跑离线复用
    run("upstream_context.py", *(["--fetch"] if args.sync is not None else []))


if __name__ == "__main__":
    main()
