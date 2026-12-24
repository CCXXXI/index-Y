"""上游上下文导出：本轮 pin 区间的 commit 记录与归属预注，供审查参考。

参考源是 index-X submodule（全程经 git plumbing 读，不依赖其工作区状态）。
区间精确：基准 = superproject HEAD 的 gitlink pin（上轮同步点），
新侧 = submodule HEAD（本轮 update_x checkout 的 ref）；未起新轮
（pin == HEAD）时静默跳过并清除陈旧产物。
提交记录是上游自报证据，【不免检】：本脚本只做机械层（区间列举、diff 归属），
「引文是否真支持改动」的语义判断保留给审查者
（.agents/skills/sync-triage/SKILL.md「上游提交记录（index-X submodule）的使用纪律」）。

产物（.triage/ 下）：
- upstream_context.txt：pin 区间、逐卷新 commit 列表（含 body）、政策文件变更。
- review_changes.json：块级机器权威预注（commits 为 8 位 sha；annotations
  为人类可读预注）；review_changes.txt 由该 JSON 重生成，仅供人读：
  commit 归属——块文本在区间内逐 commit 的 diff 纯文本中整段逐字命中，
  标出引入 commit（短 sha + subject，时间序；2+ 个 = 振荡链/多区域块/拆分波次）。
--fetch：先 git fetch（起新轮时 run_all 带入）；在途重跑不带，离线幂等。
用法: uv run python scripts/sync/upstream_context.py [--fetch] [--context-base COMMIT]
`--context-base` 仅用于上游历史重写：候选须为新 HEAD 祖先，且与真实旧 pin
的 EPUB 文本（xhtml/opf/ncx）零差异；实际 X/Y diff 始终仍用真实 pin。
"""

import os
import sys
from functools import cache
from typing import NamedTuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sync_round
from lib_triage import (
    STATE_DIR,
    TEXT_EXT,
    X_PREFIX,
    gitx,
    norm_ws,
    pin_sha,
    text_chunks,
    triage_parser,
    x_changes,
    x_head,
    y_status,
)
from triage_text import read_review_changes, write_review_changes

ATTR_LONG = 10  # 较长侧 ≥ATTR_LONG 为长块：单侧整段命中即归属（整句逐字巧合可忽略）
ATTR_MIN_SIDE = 2  # 任一侧 <ATTR_MIN_SIDE（1 字）无区分度，未定位
ATTR_MIN_SINGLE = 6  # 纯增删块（一侧为空）：非空侧 ≥ATTR_MIN_SINGLE 才归属
MAX_HIT_COMMITS = 4  # 每块最多列出的归属 commit 数


def vol_commits(base: str, head: str, vol: str) -> list[str]:
    """base..head 中改动过 EPUB/<vol> 的 commit（新→旧）。"""
    out = gitx("log", "--format=%H", f"{base}..{head}", "--", f"{X_PREFIX}/{vol}")
    return [l for l in out.decode("utf-8").splitlines() if l]


@cache  # 同一 commit 触及多卷时在逐卷列表中重复出现
def commit_brief(sha: str) -> tuple[str, str, str]:
    """(短 sha, 日期, subject+body)。body 原样保留（上游的差异摘要）。"""
    out = gitx("show", "-s", "--format=%h %cI%n%B", sha).decode("utf-8")
    first, _, body = out.partition("\n")
    short, _, date = first.partition(" ")
    return short, date, body.rstrip("\n")


def changed_vols() -> list[str]:
    """本轮在途改动涉及的卷（X 侧 pin..HEAD ∪ Y 侧工作区）。"""
    vols = set()
    for _st, rel, old in x_changes():
        vols.add(rel.split("/")[0])
        if old:
            vols.add(old.split("/")[0])
    for _, rel, old in y_status():
        vols.add(rel.split("/")[0])
        if old:
            vols.add(old.split("/")[0])
    return sorted(vols)


def policy_changes(base: str, head: str) -> list[str]:
    paths = (
        "AGENTS.md",
        ".agents",
        "docs/translation-spec.md",
        "docs/translation-name-rulings.md",
    )
    commits = (
        gitx("log", "--format=%H", f"{base}..{head}", "--", *paths).decode().split()
    )
    result = []
    for sha in commits:
        names = gitx(
            "show", "--format=", "--no-renames", "--name-only", "-z", sha, "--", *paths
        )
        result.extend(f"{sha[:8]} {p}" for p in names.decode().split("\0") if p)
    return result


class CommitDiff(NamedTuple):
    """区间内一个触及 EPUB/ 的 commit：短 sha、subject、删除/新增侧纯文本。

    纯文本经 text_chunks 去标记 + norm_ws，与审查块文本同形态（防标签边界、
    实体、空白差异造成的假阴性）。
    """

    short: str
    subject: str
    removed: str
    added: str


def commit_corpus(base: str, head: str) -> list[CommitDiff]:
    """pin 区间内触及 EPUB/ 的 commit（旧→新时间序，振荡链按叙述顺序呈现）。"""
    shas = (
        gitx("log", "--format=%H", f"{base}..{head}", "--", X_PREFIX).decode().split()
    )
    out = []
    for sha in reversed(shas):  # log 输出新→旧，反转回时间序
        subject = gitx("show", "-s", "--format=%s", sha).decode().strip()
        diff = gitx("show", "--format=", "-U0", sha, "--", X_PREFIX).decode()
        removed = [l[1:] for l in diff.splitlines() if l[:1] == "-" and l[:3] != "---"]
        added = [l[1:] for l in diff.splitlines() if l[:1] == "+" and l[:3] != "+++"]

        def plain(lines: list[str]) -> str:
            runs = text_chunks("\n".join(lines).encode("utf-8", "replace"))
            return "\n".join(t for t in (norm_ws(r) for r in runs) if t)

        out.append(CommitDiff(sha[:8], subject, plain(removed), plain(added)))
    return out


def attribute(old: str, new: str, corpus: list[CommitDiff]) -> list[CommitDiff]:
    """块的归属 commit（时间序）：块文本在 commit diff 纯文本中的整段逐字命中。

    整段逐字（而非碎片统计）天然免疫巧合：完整句子在同区间无关 commit 的
    diff 中逐字出现的概率可忽略，无需防巧合门槛。多 commit 归属均属合法：
    振荡链（旧全文命中首改的 removed、新全文命中末改的 added）、多区域段落
    块（各 commit 各改一处）、聚合块的拆分波次。长度校准：短块（较长侧
    <ATTR_LONG）要求双侧命中同一 commit（单侧短词巧合多）；任一侧
    <ATTR_MIN_SIDE（1 字）无区分度；纯增删块非空侧 ≥ATTR_MIN_SINGLE 才归属。
    漏归（ruby 隔断、规则交叠等块文本与 X 侧不逐字一致的情形）以未定位呈现
    ——宁可空缺不错指。
    """
    if not old or not new:
        t = old or new
        if len(t) < ATTR_MIN_SINGLE:
            return []
        return [c for c in corpus if t in (c.removed if old else c.added)]
    if min(len(old), len(new)) < ATTR_MIN_SIDE:
        return []
    need_both = max(len(old), len(new)) < ATTR_LONG
    out = []
    for c in corpus:
        o_hit, n_hit = old in c.removed, new in c.added
        if (o_hit and n_hit) if need_both else (o_hit or n_hit):
            out.append(c)
    return out


def annotate(path: str, commits: list[CommitDiff]) -> int:
    """把 commit 归属预注写回 JSON，并由 JSON 重生成 TXT。

    commits 保留全部 8 位归属 sha；annotations 保存 TXT 去掉 ``★ `` 的
    全部预注行（含人类可读的 commit subject 与未定位）。
    """
    triage = os.path.dirname(path)
    if not os.path.exists(os.path.join(triage, "review_changes.json")):
        if not os.path.exists(path):
            return 0
        read_review_changes(triage)  # 旧 TXT：显式报迁移错误
    blocks = read_review_changes(triage)
    n_commit = 0
    for b in blocks:
        o_text, n_text = b["old"], b["new"]
        b["commits"] = []
        b["annotations"] = []
        if not o_text and not n_text:
            continue
        if commits:
            at = attribute(o_text, n_text, commits)
            if at:
                n_commit += 1
                b["commits"] = [c.short for c in at]
                for c in at[:MAX_HIT_COMMITS]:
                    b["annotations"].append(f"commit {c.short}: {c.subject}")
                if len(at) > MAX_HIT_COMMITS:
                    b["annotations"].append(
                        f"commit …共 {len(at)} 个，详见 upstream_context.txt"
                    )
            else:
                b["annotations"].append("commit: 未定位")
    write_review_changes(triage, blocks)
    return n_commit


def rewritten_context_base(base: str, head: str, candidate: str) -> tuple[str, int]:
    """校验历史重写后的上下文基线：是 head 祖先，且 EPUB 文本与旧 pin 一致。

    返回（候选 commit 全 sha, 两基线间的非文本改动数）。实际 X/Y diff 仍使用
    旧 pin；这里只允许改变 commit 记录与块归属的检索起点。
    """
    resolved = gitx("rev-parse", f"{candidate}^{{commit}}").decode().strip()
    merge_base = gitx("merge-base", resolved, head).decode().strip()
    if merge_base != resolved:
        raise RuntimeError("上下文基线不是新 HEAD 的祖先")
    paths = [
        p
        for p in gitx(
            "diff", "--name-only", "--no-renames", "-z", base, resolved, "--", X_PREFIX
        )
        .decode("utf-8")
        .split("\0")
        if p
    ]
    text_paths = [p for p in paths if os.path.splitext(p)[1] in TEXT_EXT]
    if text_paths:
        raise RuntimeError(
            "上下文基线与旧 pin 存在 EPUB 文本差异：\n" + "\n".join(text_paths[:20])
        )
    return resolved, len(paths)


def main() -> int:
    parser = triage_parser(__doc__)
    parser.add_argument(
        "--fetch", action="store_true", help="先 git fetch index-X（起新轮时用）"
    )
    parser.add_argument(
        "--context-base",
        metavar="COMMIT",
        help="历史重写时指定旧 pin 的等价上下文基线（须为 HEAD 祖先且 EPUB 文本一致）",
    )
    args = parser.parse_args()
    os.makedirs(STATE_DIR, exist_ok=True)
    ctx_path = os.path.join(STATE_DIR, "upstream_context.txt")

    if args.fetch:
        print("fetch index-X ...", flush=True)
        gitx("fetch", "-q", "--tags", "--force", "origin")
    base, head = pin_sha(), x_head()
    if base == head:
        if os.path.exists(ctx_path):
            os.remove(ctx_path)  # 防陈旧文件被误当本轮材料
        print("pin 未推进（未起新轮），跳过上游上下文导出")
        return 0
    try:
        merge_base = gitx("merge-base", base, head).decode().strip()
    except RuntimeError:
        merge_base = ""
    context_base = base
    rewrite_note = ""
    if merge_base != base:
        if merge_base == head or not args.context_base:
            print(
                "错误：仅支持 pin 为新 HEAD 祖先的正向区间；"
                f"拒绝反向/分叉区间 {base[:8]}..{head[:8]}；"
                "历史重写可用 --context-base 指定经校验的等价基线"
            )
            return 2
        try:
            context_base, n_nontext = rewritten_context_base(
                base, head, args.context_base
            )
        except RuntimeError as e:
            print(f"错误：--context-base 校验失败：{e}")
            return 2
        rewrite_note = (
            f"# 上游历史重写：旧 pin {base[:8]} 的上下文等价基线为 "
            f"{context_base[:8]}；两基线 EPUB 文本一致，仅 {n_nontext} 个非文本差异，"
            "commit 区间从等价基线起算。"
        )
        print(rewrite_note)
    elif args.context_base:
        print("错误：pin 已是新 HEAD 祖先，无须 --context-base")
        return 2

    sync_round.check(annotating=True)
    vols = changed_vols()
    commits = {
        v: [(s, commit_brief(s)) for s in vol_commits(context_base, head, v)]
        for v in vols
    }
    policies = policy_changes(context_base, head)
    master = gitx("rev-parse", "origin/master").decode().strip()
    ahead = gitx("rev-list", "--count", f"{head}..{master}").decode().strip()

    tags = gitx("tag", "--points-at", head).decode().split()
    w = [
        f"# 上游上下文（index-X pin 区间 {base[:8]}..{head[:8]}"
        + (f"，tag {max(tags)}" if tags else "")
        + "）",
    ]
    if rewrite_note:
        w.append(rewrite_note)
    w += [
        "# 提交记录是上游自报证据，不免检：机械比对已做，",
        "# 「引文→改动」的语义支持关系仍需审查者逐条判断。",
    ]
    if ahead != "0":
        w.append(f"# 注：origin/master 领先本轮同步点 {ahead} 个 commit（属下轮内容）")
    w += ["", "## 本轮新 commit"]
    any_commit = False
    for vol in vols:
        items = commits.get(vol) or []
        if not items:
            continue
        any_commit = True
        w.append(f"### {vol}")
        for _sha, (short, date, body) in items:
            w.append(f"{short} {date[:10]} {body}")
            w.append("")
    if not any_commit:
        w.append("（无）")
    if policies:
        w += ["", "## 政策文件变更（项目指令、技能及翻译规范与裁定，区间内）"]
        w += [f"- {p}" for p in policies]
    with open(ctx_path, "w", encoding="utf-8") as f:
        f.write("\n".join(w) + "\n")
    print(
        f"上游上下文: {ctx_path}"
        f"（{len(vols)} 卷，新 commit {sum(len(v) for v in commits.values())} 条）"
    )

    n_commit = annotate(
        os.path.join(STATE_DIR, "review_changes.txt"),
        commit_corpus(context_base, head),
    )
    sync_round.save(base, head, context_base)
    print(f"review_changes.txt: {n_commit} 块归属上游 commit（★ 预注）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
