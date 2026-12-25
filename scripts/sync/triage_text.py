"""审查材料导出 + 原子提交。

分流模型：X = 上游逐字镜像（index-X@pin 的 EPUB/ 树），Y = x2y(X) 净化产物（EPUB/）。

审查材料 = Y 侧 HEAD→工作区的文本块 diff。按构造其中只有上游驱动改动：
校对提交的 rules/ 与 Y 侧规则效果同 commit 入仓（HEAD 自洽），轮末
check_y_freshness 门挡陈旧/直接编辑的 Y。属性/版式/图片改动不产文本块
diff，天然不进审查；opf 时间戳块机械过滤。可疑块在审查期写成 x2y 规则
（校正或回钉），重跑 x2y.py 后 Y 即净化——本脚本不做分类，审查即门控。
新增文本文件（新卷/新章节）的 X→Y 规则生效形态单列 review_rule_fx.txt：
新增内容未经审查，规则在其上的生效（按规则归组，含出处与注释）须逐条
确认，误伤修规则后重跑 x2y.py 与本脚本同步刷新。

--commit（run_all --finish 调用，自行核验渲染源、Y、JP 与同步轮次）：
- 非文本改动（css/图片/字体等）经两侧逐字节镜像校验后自动随原子提交入仓
  （X 侧随 pin，Y 侧随暂存）；校验不过列出并中止。
- 挂起清单 .triage/hold.txt 内的 rel 跳过 Y 侧提交（X 侧随 pin 入仓）。
- 一笔原子提交 {gitlink 推进, 未挂起的纯上游 Y 改动}；
  仍有挂起或在途规则时单列报告并以非零码退出，轮次保持开放。
- 提交树核验通过且 pin 推进后，向已配置的私有备份仓库补传 X 历史 pin 并回读。
用法: uv run python scripts/sync/triage_text.py [--commit]
"""

import difflib
import json
import os
import re
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from functools import partial
from pathlib import Path

import regex

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backup_x
import sync_round
from lib_triage import (
    STATE_DIR,
    TEXT_EXT,
    X_PREFIX,
    X_REPO,
    CatFile,
    TextChunks,
    check_rendered_tree,
    clear_sync_ref,
    git,
    hold_path,
    norm_ws,
    parse_changes,
    pin_sha,
    prune_hold,
    read_hold,
    rendered_blobs,
    sync_ref,
    tree_sha_map,
    triage_parser,
    x_head,
    y_status,
)

# .triage 中脚本自管的状态文件；其余（verdicts、review_chunks 等）是审查草稿
MANAGED_STATE = {
    "hold.txt",
    "review_changes.json",
    "review_changes.txt",
    "review_rule_fx.txt",
    "upstream_context.txt",
    "sync_ref",
    "sync_round.json",
}

# 审查草稿目录（prepare_review 的产物），随新一轮导出整体轮转
REVIEW_DIRS = ("verdicts", "review_chunks", "review_prompts", "dispatch")

# opf 的 dcterms:modified 时间戳块：机械更新，不进审查
_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})?")


def read_review_changes(triage: str) -> list[dict]:
    """读取机器权威 JSON；旧 TXT 显式报迁移错误，不做有损解析。"""
    path = os.path.join(triage, "review_changes.json")
    if not os.path.exists(path) and os.path.exists(
        os.path.join(triage, "review_changes.txt")
    ):
        raise RuntimeError(
            "旧版 review_changes.txt 不能无损迁移解析；请重跑 triage_text 生成 "
            "review_changes.json"
        )
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_review_changes(triage: str, blocks: list[dict]) -> None:
    """以固定结构写机器权威 JSON，并由同一份数据生成人类可读 TXT。"""
    os.makedirs(triage, exist_ok=True)
    with open(os.path.join(triage, "review_changes.json"), "w", encoding="utf-8") as f:
        json.dump(blocks, f, ensure_ascii=False, indent=1)
        f.write("\n")
    with open(os.path.join(triage, "review_changes.txt"), "w", encoding="utf-8") as f:
        for b in blocks:
            f.write(
                f"[{len(b['files'])}次] {'、'.join(b['files'])}\n"
                f"- {b['old']}\n+ {b['new']}\n"
            )
            f.writelines(f"★ {annotation}\n" for annotation in b["annotations"])
            f.write("\n")


def clean_scratch() -> None:
    """默认模式导出新材料 = 新一轮审查开始：把上轮审查草稿（散文件 +
    REVIEW_DIRS 目录）轮转入 prev/（仅保留一轮），防止旧 verdict 被误当
    本轮结论。--commit 模式不清：中止时审查仍在继续，草稿还有用。"""
    scratch = [
        f
        for f in os.listdir(STATE_DIR)
        if f not in MANAGED_STATE
        and f != "prev"
        and os.path.isfile(os.path.join(STATE_DIR, f))
    ]
    dirs = [d for d in REVIEW_DIRS if os.path.isdir(os.path.join(STATE_DIR, d))]
    if not scratch and not dirs:
        return
    prev = os.path.join(STATE_DIR, "prev")
    shutil.rmtree(prev, ignore_errors=True)
    os.makedirs(prev)
    for f in scratch + list(dirs):
        os.replace(os.path.join(STATE_DIR, f), os.path.join(prev, f))
    print(f"上轮审查草稿 {len(scratch) + len(dirs)} 个移入 {prev}")


def term_summary(o: str, n: str, maxlen: int = 40) -> str:
    sm = difflib.SequenceMatcher(a=o, b=n, autojunk=False)
    outs = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        outs.append(f"{o[i1:i2][:maxlen]}→{n[j1:j2][:maxlen]}")
    return "；".join(outs)


class OpfTextChunks(TextChunks):
    """OPF 文本块；仅规范化 dcterms:modified 节点内的时间戳。"""

    def __init__(self) -> None:
        super().__init__()
        self.in_modified = 0
        self.modified_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        is_modified = tag == "dcterms:modified" or (
            tag == "meta" and dict(attrs).get("property") == "dcterms:modified"
        )
        if is_modified:
            self.in_modified += 1
            self.modified_tags.append(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.modified_tags and tag == self.modified_tags[-1]:
            self.modified_tags.pop()
            self.in_modified -= 1

    def handle_data(self, data: str) -> None:
        if self.in_modified and _TS.fullmatch(norm_ws(data)):
            data = "1970-01-01T00:00:00"
        super().handle_data(data)


def review_text_chunks(content: bytes, rel: str | None) -> TextChunks:
    parser = OpfTextChunks() if rel and rel.lower().endswith(".opf") else TextChunks()
    parser.feed(content.decode("utf-8"))
    parser.close()
    return parser


def block_changes(
    old: bytes, new: bytes, rel: str | None = None, *, ranges: list | None = None
) -> list[tuple[str, str]]:
    """Y 文本块 diff（norm_ws 形态）：1:1 替换为逐块 (旧, 新)；增删与
    非等长替换（结构改动）以块组呈现（一侧为空串表示纯增/删）。
    仅 OPF 的 dcterms:modified 时间戳节点被机械滤除。
    """
    before, after = review_text_chunks(old, rel), review_text_chunks(new, rel)
    oc = [norm_ws(c) for c in before.raw]
    nc = [norm_ws(c) for c in after.raw]
    out = []

    def add(i: int, end_i: int, j: int, end_j: int) -> None:
        out.append(("\n".join(oc[i:end_i]), "\n".join(nc[j:end_j])))
        if ranges is not None:
            ranges.append(
                [
                    [before.lines[i][0], before.lines[end_i - 1][1]]
                    if i < end_i
                    else None,
                    [after.lines[j][0], after.lines[end_j - 1][1]]
                    if j < end_j
                    else None,
                ]
            )

    # 同一物理布局按位置配对，避免相邻重复句把未变行吸进增删块。
    if before.lines == after.lines:
        for i, (a, b) in enumerate(zip(oc, nc, strict=True)):
            if a != b:
                add(i, i + 1, i, i + 1)
        return out
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        a=oc, b=nc, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace" and (i2 - i1) == (j2 - j1):
            for i, j in zip(range(i1, i2), range(j1, j2), strict=True):
                add(i, i + 1, j, j + 1)
        else:
            add(i1, i2, j1, j2)
    return out


def ordered_rules() -> tuple[dict[str, list[dict]], list[dict]]:
    """有序规则记录：卷名 → 分卷段规则（文件内自上而下），与通用段（_common）。

    管道顺序 = 分卷段先于通用段（同 x2y.fixed）。
    """
    import x2y  # 延迟导入：仅新增文本文件需要规则归因时才付出 ensure_x/校验开销

    records = x2y.load_rule_records()
    common = [r for r in records if r["section"] == "*"]
    vols: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        if r["section"] != "*":
            vols[r["section"]].append(r)
    return vols, common


def rule_firings(
    x_text: str, rules: list[dict]
) -> tuple[list[tuple[dict, str, str]], str]:
    """新增文本文件的规则生效模拟：按管道顺序逐条应用规则，逐条收集文本块效应。

    返回 ([(规则记录, 旧块, 新块)], 终态文本)；终态应与 Y 文件一致（Y == x2y(X)）。
    x_text 须与 x2y 同语义（文本模式读取，换行归一）；逐条归因使交叠规则
    各归其位；仅收集产生文本块差异的生效（属性/版式改动审查天然不可见）。
    """
    content = x_text
    out = []
    for r in rules:
        new = regex.sub(r["old"], r["new"], content)
        if new == content:
            continue
        for o, n in block_changes(content.encode("utf-8"), new.encode("utf-8")):
            out.append((r, o, n))
        content = new
    return out, content


def collect(
    changes: list[tuple[str, str, str | None]], epub: Path | None = None
) -> dict:
    """枚举 Y 侧在途改动并提取文本块 diff。

    返回 {blocks, new_files, deleted, nontext, format_only, rule_fx}：
    - blocks: rel -> [(旧块, 新块)]（M/R 文本文件；rename 跨路径取旧 blob）
    - new_files/deleted: 新增/删除的文本文件 rel（随原子提交，不入块审查）
    - rule_fx: 新增文本文件的规则生效 [(rel, 规则记录, 旧块, 新块)]
      （旧 = X 上游原文，新 = 规则输出；新增内容未经审查，生效形态逐条审查）
    - format_only: 文本块零差异的文本文件（纯格式化/属性/版式改动，
      审查天然不可见，随原子提交）
    - nontext: 非文本改动 rel（--commit 时经镜像校验自动入仓）
    """
    yhm = tree_sha_map("HEAD")
    cf = CatFile()
    blocks: dict[str, list[tuple[str, str]]] = {}
    ranges: dict[str, list] = {}
    rule_fx: list[tuple[str, dict, str, str]] = []
    new_files, deleted, nontext, format_only = [], [], [], []
    vol_rules: dict[str, list[dict]] | None = None
    common_rules: list[dict] = []
    try:
        for st, rel, old_rel in changes:
            if not rel.endswith(TEXT_EXT):
                nontext.append(rel)
                continue
            if st == "D":
                deleted.append(rel)
                continue
            old_path = "EPUB/" + (old_rel or rel)
            if st == "A" or old_path not in yhm:
                new_files.append(rel)
                if epub is not None:  # 规则归因只在工作区导出审查材料时使用
                    continue
                xp = os.path.join(X_REPO, X_PREFIX, rel)
                if not os.path.exists(xp):
                    print(f"警告: {rel} 无 X 侧对应文件，规则生效无法归因")
                    continue
                if vol_rules is None:
                    vol_rules, common_rules = ordered_rules()
                with open(xp, encoding="utf-8") as f:  # 文本模式读取，与 x2y 同语义
                    fx, final = rule_firings(
                        f.read(), vol_rules.get(rel.split("/")[0], []) + common_rules
                    )
                rule_fx.extend((rel, r, o, n) for r, o, n in fx)
                with open(os.path.join("EPUB", rel), encoding="utf-8") as f:
                    if f.read() != final:
                        print(
                            f"警告: {rel} 规则模拟终态与 Y 不一致（Y 滞后，先重跑 x2y.py）"
                        )
                continue
            old = cf.read(yhm[old_path])
            new = ((epub or Path("EPUB")) / rel).read_bytes()
            ranges[rel] = []
            ch = block_changes(old, new, rel, ranges=ranges[rel])
            if ch:
                blocks[rel] = ch
            else:
                format_only.append(rel)
    finally:
        cf.close()
    return {
        "blocks": blocks,
        "ranges": ranges,
        "new_files": new_files,
        "deleted": deleted,
        "nontext": nontext,
        "format_only": format_only,
        "rule_fx": rule_fx,
    }


def mirrored(rel: str) -> bool:
    """非文本改动两侧镜像一致（字节相同或两侧同缺）。"""
    xp, yp = os.path.join(X_REPO, X_PREFIX, rel), os.path.join("EPUB", rel)
    xe, ye = os.path.exists(xp), os.path.exists(yp)
    if not xe and not ye:
        return True
    if xe != ye:
        return False
    with open(xp, "rb") as f:
        xb = f.read()
    with open(yp, "rb") as f:
        yb = f.read()
    return xb == yb


def pending_rules() -> bool:
    """同路径先暂存再改动须单独核对；暂存删除和磁盘重建可分属两条记录。"""
    raw = git(
        "status",
        "--porcelain",
        "-z",
        "--no-renames",
        "--untracked-files=all",
        "--",
        "rules",
    )
    entries = [e for e in raw.decode().split("\0") if e]
    staged = {e[3:] for e in entries if e[0] not in " ?"}
    worktree = {e[3:] for e in entries if e[1] != " "}
    if conflicts := staged & worktree:
        raise SystemExit(
            "规则路径同时有暂存和工作树改动，请先保全并核对：\n"
            + "\n".join(sorted(conflicts))
        )
    return bool(entries)


def assert_no_stray(allow_rules: bool) -> None:
    """展开改名两端，不能把移入规则目录的其他改动漏作在途规则。"""
    raw = git("status", "--porcelain", "-z", "--no-renames")
    allowed = ("EPUB/", "rules/") if allow_rules else ("EPUB/",)
    stray = [
        e
        for e in raw.decode().split("\0")
        if e and e[3:] != X_REPO and not e[3:].startswith(allowed)
    ]
    if stray:
        raise SystemExit("中止：以下改动未被覆盖，请先核对：\n" + "\n".join(stray[:30]))


def y_covered_sets(changes: list, r: dict, hold: dict) -> tuple[set[str], set[str]]:
    """Y 侧逐文件覆盖核验：未挂起改动必须入覆盖集或为镜像非文本。"""
    covered = (
        set(r["blocks"])
        | set(r["new_files"])
        | set(r["deleted"])
        | set(r["format_only"])
    )
    uncovered, y_auto = [], set()
    for _st, rel, _old in changes:
        if rel in hold or rel in covered:
            continue
        if not rel.endswith(TEXT_EXT):
            if mirrored(rel):
                y_auto.add(rel)  # 非文本镜像改动：自动入仓
            else:
                uncovered.append(f"EPUB/{rel}（非文本，两侧不一致）")
        else:
            uncovered.append(f"EPUB/{rel}（未入覆盖集）")
    if uncovered:
        print("中止：以下 Y 侧改动未被覆盖，请核对后重跑 --commit：")
        print("\n".join(uncovered[:30]))
        raise SystemExit(1)
    return covered, y_auto


def stage_render(target: str) -> tuple[str, dict[str, str]]:
    """先核验全部渲染产物，再考虑挂起。忽略的新增文件也不得从计划中消失。"""
    rendered = rendered_blobs()
    git("add", "-A", "--", "EPUB", X_REPO)
    tree = git("write-tree").decode().strip()
    check_rendered_tree(tree, target, rendered, [])
    return tree, rendered


def rename_pairs(changes: list[tuple[str, str, str | None]]) -> set[tuple[str, str]]:
    return {(old, rel) for st, rel, old in changes if st == "R" and old}


def staged_renames(base: str, target: str) -> set[tuple[str, str]]:
    """工作区已确认的改名；重导后即使变成 D+A，也沿用仍匹配本轮增删的配对。"""
    changes = parse_changes(
        git(
            "diff", "--cached", "--name-status", "-z", "-M", "HEAD", "--", "EPUB"
        ).decode()
    )
    pairs = rename_pairs(changes)
    removed = {old for old, _ in pairs} | {rel for st, rel, _ in changes if st == "D"}
    added = {new for _, new in pairs} | {rel for st, rel, _ in changes if st == "A"}
    if removed and added:
        pairs.update(
            (old, new)
            for old, new in sync_round.saved_renames(base, target)
            if old in removed and new in added
        )
    return pairs


def active_holds(
    work: dict[str, str],
    pairs: set[tuple[str, str]],
    pure: dict[str, str] | None = None,
) -> tuple[dict[str, str], set[str]]:
    """返回挂起的实际路径和须保留的清单原键。仅两种渲染都无差异才算失效。"""
    entries = read_hold()
    if not entries:
        return {}, set()
    head = tree_sha_map("HEAD")
    paths = {key: tuple(p.strip() for p in key.split(" -> ", 1)) for key in entries}

    def changed(render: dict[str, str]) -> set[str]:
        return {
            key
            for key, ends in paths.items()
            if any(render.get("EPUB/" + rel) != head.get("EPUB/" + rel) for rel in ends)
        }

    keep = changed(work)
    if pure is not None:
        keep.update(changed(pure))
    elif keep != entries.keys() and pending_rules():
        # 仅重导时需要额外渲染；收尾已提供实际的纯上游树。
        from check_y_freshness import head_render

        try:
            with head_render() as epub:
                keep.update(changed(rendered_blobs(epub)))
        except (RuntimeError, OSError, ValueError, SystemExit) as exc:
            print(f"警告: 纯上游挂起核对未完成，本次不剔除挂起条目（{exc}）")
            keep.update(entries)

    expanded: dict[str, str] = {}
    links: dict[str, set[str]] = defaultdict(set)
    for old, new in pairs:
        links[old].add(new)
        links[new].add(old)
    for key, reason in entries.items():
        if key not in keep:
            continue
        ends = paths[key]
        for rel in ends:
            expanded[rel] = reason
        if len(ends) == 2:
            old, new = ends
            links[old].add(new)
            links[new].add(old)

    # 两阶段配对不一致时，不拆开提交任何一个有关联的端点。
    pending = list(expanded)
    while pending:
        rel = pending.pop()
        if len(links[rel]) > 1:
            print(
                f"提示: {rel} 存在多个改名候选，全部挂起待核实：{'、'.join(sorted(links[rel]))}"
            )
        for other in sorted(links[rel]):
            if other not in expanded:
                expanded[other] = f"改名配对联动（{rel}）"
                pending.append(other)
    return expanded, keep


def prune_inactive(keep_keys: set[str]) -> None:
    for rel in prune_hold(keep_keys):
        print(f"挂起条目失效（Y 侧无在途改动），剔除: {rel}")


def finish(staged: str, work: dict[str, str], index: Path, epub: Path | None) -> None:
    """临时索引只接收已核验的 EPUB 与 gitlink。保留原索引内的规则及工作树。"""
    candidate = partial(git, index_file=index)
    candidate("read-tree", "HEAD")
    candidate("reset", "-q", staged, "--", "EPUB", X_REPO)
    rendered = work
    if epub is not None:
        # 规则只替换内容，不增删文件。以相同的路径集替换成 HEAD 规则的输出。
        rendered = rendered_blobs(epub, write=True)
        if rendered.keys() != work.keys():
            raise SystemExit("纯上游与工作区 Y 文件清单不一致，拒绝提交")
        payload = "".join(
            f"100644 {sha}\t{path}\0"
            for path, sha in rendered.items()
            if sha != work[path]
        )
        if payload:
            candidate(
                "update-index", "-z", "--index-info", input_bytes=payload.encode()
            )
    changes = parse_changes(
        candidate(
            "diff", "--cached", "--name-status", "-z", "-M", "HEAD", "--", "EPUB"
        ).decode()
    )
    pairs = staged_renames(pin_sha(), x_head()) | rename_pairs(changes)
    hold, keep_keys = active_holds(work, pairs, rendered)
    result = collect(changes, epub)
    covered = y_covered_sets(changes, result, hold)
    paths = sorted(
        {f"EPUB/{p}" for _, rel, old in changes for p in (rel, old) if p and p in hold}
    )
    if paths:
        candidate(
            "reset",
            "-q",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            input_bytes="\0".join(paths).encode(),
        )
    tree = candidate("write-tree").decode().strip()
    check_rendered_tree(tree, sync_round.check(), rendered, paths)
    assert_no_stray(allow_rules=epub is not None)
    if git("write-tree").decode().strip() != staged:
        raise SystemExit("核验后暂存区改变，拒绝提交")
    commit_changes(
        result,
        hold,
        covered,
        tree,
        candidate,
        deferred=epub is not None,
        keep_keys=keep_keys,
    )


def main() -> None:
    parser = triage_parser(__doc__)
    parser.allow_abbrev = False
    parser.add_argument(
        "--commit",
        action="store_true",
        help="覆盖核验后原子提交，推进 pin 后补传已配置的 X 私有备份；默认只导出审查材料",
    )
    if parser.parse_args().commit:
        from run_all import guard_rules_backup

        guard_rules_backup()
        deferred = pending_rules()
        from check_y_freshness import check, head_render
        from check_y_jp_alignment import main as check_jp

        if check() or check_jp():
            raise SystemExit(1)
        target = sync_round.check()
        staged, work = stage_render(target)
        with tempfile.TemporaryDirectory(prefix="index-y-commit-") as tmp:
            index = Path(tmp) / "index"
            if deferred:
                with head_render() as epub:
                    if check_jp(y_root=str(epub)):
                        raise SystemExit(1)
                    finish(staged, work, index, epub)
            else:
                finish(staged, work, index, None)
        return

    base, target = pin_sha(), x_head()
    _, rendered = stage_render(target)
    changes = y_status()
    work_pairs = staged_renames(base, target) | rename_pairs(changes)
    r = collect(changes)
    hold, keep_keys = active_holds(rendered, work_pairs)
    blocks = r["blocks"]
    new_files, deleted = r["new_files"], r["deleted"]
    nontext, format_only = r["nontext"], r["format_only"]
    rule_fx = [t for t in r["rule_fx"] if t[0] not in hold]
    review_blocks = {rel: ch for rel, ch in blocks.items() if rel not in hold}
    n_blocks = sum(len(ch) for ch in review_blocks.values())
    print(f"{len(review_blocks):5d}  有文本改动的文件（待审查）")
    print(f"{n_blocks:5d}  改动块（去重前）")
    if rule_fx:
        fx_rules = {(t[1]["section"], t[1]["lineno"]) for t in rule_fx}
        print(
            f"{len(rule_fx):5d}  新增文件规则生效块（{len(fx_rules)} 条规则，"
            "逐条审查 review_rule_fx.txt）"
        )
    if new_files:
        print(f"{len(new_files):5d}  新增文件（随原子提交）")
    if deleted:
        print(f"{len(deleted):5d}  删除文件（随原子提交）")
    if format_only:
        print(f"{len(format_only):5d}  纯格式化/属性改动（文本不可见，随原子提交）")
    if nontext:
        print(f"{len(nontext):5d}  非文本改动（镜像校验后随原子提交）")

    export_materials(review_blocks, rule_fx, hold, r["ranges"])
    sync_round.save(base, target, None, work_pairs)
    prune_inactive(keep_keys)


def export_materials(
    review_blocks: dict, rule_fx: list, hold: dict, ranges: dict
) -> None:
    # 导出审查材料：按块聚合（相同改动跨文件去重为 [N次]）。
    # JSON 是跨脚本唯一机器权威；TXT 仅由同一结构渲染供人阅读。
    os.makedirs(STATE_DIR, exist_ok=True)
    agg = Counter()
    agg_rels = defaultdict(list)
    agg_ranges = defaultdict(list)
    for rel, ch in review_blocks.items():
        for (o, n), span in zip(ch, ranges[rel], strict=True):
            agg[(o, n)] += 1
            agg_rels[(o, n)].append(rel)
            agg_ranges[(o, n)].append(span)
    material = [
        {
            "id": i,
            "files": agg_rels[(o, n)],
            "ranges": agg_ranges[(o, n)],
            "old": o,
            "new": n,
            "commits": [],
            "annotations": [],
        }
        for i, ((o, n), _c) in enumerate(agg.most_common())
    ]
    write_review_changes(STATE_DIR, material)
    print(
        f"审查材料: {os.path.join(STATE_DIR, 'review_changes.txt')}"
        f"（{sum(agg.values())} 块 / 去重 {len(agg)}）"
    )

    # 新增文件规则生效清单：按规则归组（出处 + 注释 + 聚合块）。误伤修规则后
    # 重跑 x2y.py 与本脚本同步刷新；无生效时清除陈旧文件，防误当本轮产物
    fx_path = os.path.join(STATE_DIR, "review_rule_fx.txt")
    if rule_fx:
        order: list[tuple] = []
        fx_agg: dict[tuple, Counter] = {}
        fx_rels: dict[tuple, dict[tuple[str, str], list[str]]] = {}
        for rel, r, o, n in rule_fx:
            key = (
                "_common.tsv" if r["section"] == "*" else f"{r['section']}.tsv",
                r["lineno"],
                r["old"],
                r["new"],
                r["note"],
            )
            if key not in fx_agg:
                fx_agg[key] = Counter()
                fx_rels[key] = defaultdict(list)
                order.append(key)
            fx_agg[key][(o, n)] += 1
            if rel not in fx_rels[key][(o, n)]:
                fx_rels[key][(o, n)].append(rel)
        with open(fx_path, "w", encoding="utf-8") as f:
            f.write(
                "# 新增文本文件的规则生效清单（旧 = X 上游原文，新 = 规则输出）\n"
                "# 新增卷/章节未经审查，逐条确认规则未在新内容上误伤；误伤修规则\n"
                "# （守卫/作用域）后重跑 x2y.py 与本脚本，本文件同步刷新。\n\n"
            )
            for key in order:
                src, lineno, old, new, note = key
                f.write(
                    f"规则 {src}:{lineno}｜{old} → {new or '（删除）'}"
                    + (f"｜{note}" if note else "")
                    + "\n"
                )
                for (o, n), c in fx_agg[key].most_common():
                    f.write(
                        f"[{c}次] {'、'.join(fx_rels[key][(o, n)])}\n- {o}\n+ {n}\n\n"
                    )
    elif os.path.exists(fx_path):
        os.remove(fx_path)

    if hold:
        print(f"挂起清单 {len(hold)} 条（{hold_path()}）")
    clean_scratch()
    msg = "审查 review_changes.txt"
    if rule_fx:
        msg += "与 review_rule_fx.txt（新增文件规则生效逐条确认）"
    print(
        f"{msg}；可疑改动写 x2y 规则（校正或回钉旧文本），"
        "重跑 uv run python scripts/sync/x2y.py，再用 run_all.py --finish 收尾"
    )


def commit_changes(
    r: dict,
    hold: dict,
    covered_sets: tuple[set[str], set[str]],
    tree: str,
    candidate,
    *,
    deferred: bool,
    keep_keys: set[str],
) -> None:
    blocks, new_files, deleted = r["blocks"], r["new_files"], r["deleted"]
    covered, y_auto = covered_sets
    # 原子提交 {gitlink 推进, 全部 Y 侧改动}（跳过挂起清单内 rel 的 Y 侧；
    # X 侧随 pin 全量入仓）。
    commit_rels = sorted((covered | y_auto) - set(hold))
    need_bump = git("rev-parse", f"{tree}:{X_REPO}").decode().strip() != pin_sha()
    n_commit_blocks = sum(
        len(blocks.get(rel, []))
        for rel in commit_rels
        if rel not in set(new_files) | set(deleted)
    )
    backup_status = 0
    if commit_rels or need_bump:
        ref = sync_ref()
        if not commit_rels:
            subject = f"fix: sync X ← index-X@{ref}"
        elif n_commit_blocks == 0:
            subject = f"fix: sync X/Y ← index-X@{ref}（{len(commit_rels)} 文件）"
        else:
            subject = (
                f"fix: sync X/Y ← index-X@{ref}"
                f"（{len(commit_rels)} 文件，{n_commit_blocks} 处文本修订）"
            )
        body_lines = []
        new_set = set(new_files)
        for rel in commit_rels:
            if rel in new_set:
                body_lines.append(f"{rel}（新增文件）")
                continue
            ch = blocks.get(rel)
            if not ch:
                continue
            terms = [t for t in (term_summary(o, n) for o, n in ch) if t]
            body_lines.append(
                f"{rel}（{len(ch)} 处）: "
                + "；".join(terms[:3])
                + ("…" if len(terms) > 3 else "")
            )
        body = "\n".join(body_lines[:40])
        if len(body_lines) > 40:
            body += f"\n…（共 {len(body_lines)} 文件）"
        if y_auto:
            body += (
                f"\n非文本镜像改动 {len(y_auto)} 文件（css/图片等，"
                "两侧逐字节一致，随 pin 入仓）"
            )

        args = ["commit", "-q", "-m", subject]
        if body:
            args += ["-m", body]
        if candidate("write-tree").decode().strip() != tree:
            raise SystemExit("核验后暂存区改变，拒绝提交")
        candidate(*args)
        if git("rev-parse", "HEAD^{tree}").decode().strip() != tree:
            raise SystemExit("提交已发生，但提交树不同于核验树，请检查 HEAD 和 pin")
        clear_sync_ref()
        # 备份只跟随已核验的 gitlink 提交，失败也要继续报告本地收尾状态。
        if need_bump:
            print("pin 已推进", flush=True)
            backup_status = backup_x.backup(push=True, skip_unconfigured=True)
            if backup_status:
                print(
                    "同步提交已落地，X 备份未确认。排除故障后单独重试："
                    "uv run python scripts/sync/backup_x.py --push",
                    file=sys.stderr,
                )

    prune_inactive(keep_keys)
    if hold:
        print(
            f"挂起 {len(hold)} 条在途改动（{hold_path()}；核实后删行并重跑 --finish）："
        )
        for rel, reason in sorted(hold.items()):
            print(f"  {rel}: {reason}")
        raise SystemExit(1)
    if deferred or pending_rules():
        left = git(
            "status",
            "--porcelain",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--",
            "rules",
            "EPUB",
        )
        raise SystemExit(
            "纯上游同步已完成。以下待提交规则与 Y 侧效果请核对后一并提交（body 附旧→新），无需再跑 --finish：\n"
            + "\n".join(e for e in left.decode().split("\0") if e)
        )
    if y_status():
        raise SystemExit("提交后出现未挂起改动，请核对工作区")
    if commit_rels:
        print(
            f"完成。一笔原子提交 {len(commit_rels)} 个文件"
            f"（{n_commit_blocks} 处文本修订），工作区已清零"
        )
    else:
        print("工作区已清零（无待提交改动）")
    if backup_status:
        raise SystemExit(backup_status)


if __name__ == "__main__":
    main()
