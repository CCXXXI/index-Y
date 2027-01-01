"""通读校对：prepare → collect → pack → seal → join → audit → 修订 → 按需 recheck → apply → finish。"""

import argparse
import io
import json
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, redirect_stdout
from datetime import date as day
from itertools import batched
from pathlib import Path
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import jp_align
from agent_proofread import (
    audit,
    batch,
    coordination,
    final_review,
    packs,
    peer,
    plan_chunks,
    progress,
    review,
    scope,
    sheet,
)
from agent_proofread.apply_rules import HEADER
from agent_proofread.review import encode, save, sha, source_id
from sync import lib_triage as lib
from sync import x2y
from sync.lib_triage import git

ROUNDS = ROOT / ".triage/agent_proofread"
STATUS = ".agents/skills/agent-proofread/status.md"


def head():
    return git("rev-parse", "HEAD").decode().strip()


def status_row(content, code):
    rows = [s for s in content.splitlines() if s.startswith(f"| {code} |")]
    if len(rows) != 1:
        raise ValueError(f"{code} 状态表缺行或重复")
    fields = [v.strip() for v in rows[0].strip("|").split("|")]
    if len(fields) != 5 or fields[2] != "✓" or fields[3:] != ["—", "—"]:
        raise ValueError(f"{code} 上游未登记完成、已通校或状态异常：{rows[0]}")
    return rows[0]


def clean():
    if git("status", "--porcelain", "-z", "--untracked-files=all"):
        raise ValueError("工作区或暂存区不干净，拒绝覆盖")
    lib.assert_rules_visible()
    lib.assert_x_clean(lib.pin_sha())


def alignment(root):
    from sync import check_y_jp_alignment

    if check_y_jp_alignment.main(str(root)):
        raise ValueError("中日行结构不一致")


def workflow(manual):
    if manual:
        return {"mode": "manual"}
    key = "indexy.proofreadRoutes"
    routes = git("config", "--local", "--default", "", "--get", key).decode().split()
    if len(routes) != 2 or routes[0] == routes[1]:
        raise ValueError(
            f"完整并行须在本机配置两个不同的路由：git config --local {key} '主编路由 深编路由'"
        )
    return {"mode": "full", "routes": routes}


def prepare(args):
    budgets = {k: getattr(args, f"{k}_kib") for k in plan_chunks.DEFAULT_BATCH_KIB}
    if any(v <= 0 for v in budgets.values()):
        raise ValueError("分包目标须为正整数 KiB")
    if args.line_chars is not None and args.line_chars <= 0:
        raise ValueError("初读行长上限须为正整数")
    base = head()
    vol = jp_align.resolve_vol(args.volume, review.Y)
    code = jp_align.vol_code(vol)
    if not code:
        raise ValueError("无法解析卷码")
    status_row((ROOT / STATUS).read_text(encoding="utf8"), code)
    policy = workflow(args.manual)
    clean()
    alignment(review.Y)
    original = source_id([code])
    if lib.freshness_errors(str(ROOT), x2y.fixed):
        raise ValueError("Y 基线与 X/rules 不一致")
    ROUNDS.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=ROUNDS, prefix=code + "-"))
    plan = plan_chunks.make_plan(
        vol,
        args.target_chars,
        args.overlap,
        folder,
        batch_kib=budgets,
        line_chars=args.line_chars,
        workflow=policy,
    )
    if head() != base or original != source_id([code]):
        raise ValueError("准备期间基线变化")
    plan.update(base=base, original=original)
    (folder / "candidates").mkdir()
    raw = encode(plan)
    save(folder / "plan.json", raw)
    save(folder / "plan.sha256", sha(raw).encode())
    print(f"本轮目录：{folder.relative_to(ROOT).as_posix()}")
    if policy["mode"] == "full":
        editor, deep = policy["routes"]
        print(
            f"完整并行：初读、主编={editor}；深编、增量复核、包外补漏、终审预查、增量终审={deep}。"
        )
        print(
            "先核对实际可用路由与读件上限。初读收齐用 collect D 回执…，再 pack D，不写整卷表。"
        )
    else:
        print("手动模式：初读后集中主审，collect D 回执… --next。")
    print("分包目标（KiB）：" + "、".join(f"{k}={v}" for k, v in budgets.items()))
    plan_chunks.describe(plan)
    print(f"用 tasks {folder} initial 导出初读派发参数。")


def frozen(folder, sources=None):
    plan = json.loads((folder / "plan.json").read_bytes())
    if head() != plan["base"]:
        raise ValueError("校对基线已变化")
    clean()
    code = jp_align.vol_code(plan["vol"])
    sources = sources or review.Sources()
    if source_id([code], sources) != plan["original"]:
        raise ValueError("日文原文或对齐材料已变化")
    rebuilt = plan_chunks.make_plan(
        plan["vol"],
        plan["target"],
        plan["overlap"],
        folder,
        verify=True,
        aligned=sources.aligned,
        batch_kib=plan.get("batch_kib"),
        line_chars=plan.get("line_chars"),
        workflow=plan["workflow"],
    )
    if plan != dict(rebuilt, base=plan["base"], original=plan["original"]):
        raise ValueError("计划、模板或阅读材料漂移")
    return plan


def snapshot(folder, token):
    raw = (folder / "preview.json").read_bytes()
    if sha(raw) != token:
        raise ValueError("预览指纹不匹配")
    doc = json.loads(raw)
    peer.verify_receipts(folder, doc)
    plan = json.loads((folder / "plan.json").read_bytes())
    if plan.get("workflow", {}).get("mode") == "full":
        packs.verify_handoff(folder, plan, doc)
    return doc


def approved(folder, token):
    doc = snapshot(folder, token)
    if (
        set(doc["reports"]) not in ({"preview.md"}, {"preview.md", "delta.md"})
        or batch.input_id(folder) != doc["inputs"]
        or any(
            sha((folder / name).read_bytes()) != digest
            for name, digest in doc["reports"].items()
        )
    ):
        raise ValueError("预览后输入或报告变化，请重新预览")
    if (
        source_id({doc["code"]} | {jp_align.vol_code(h["path"]) for h in doc["hits"]})
        != doc["sources"]
    ):
        raise ValueError("预览后日文原文或对齐材料漂移")
    return doc


def verify_lines(doc, originals):
    """按 Git diff 的旧 blob 与工作树逐行对拍，不依赖补丁分块或路径转义。"""
    rows = defaultdict(dict)
    for r in doc["rows"]:
        by_line = rows["EPUB/" + r["path"]]
        if r["line"] in by_line:
            raise ValueError(f"Git 逐行核验：重复预览行 {r['path']}:{r['line']}")
        by_line[r["line"]] = (r["before"], r["after"])
    additions = defaultdict(list)
    for r in doc["rules"]:
        additions[r["section"]].append("\t".join((r["old"], r["new"], r["note"])))
    with closing(lib.CatFile()) as blobs:
        for name, digest in doc["files"].items():
            old = blobs.read(originals[name]) if name in originals else b""
            new = (ROOT / name).read_bytes()
            if sha(new) != digest:
                raise ValueError(f"{name} 与终审不符")
            if name.startswith("EPUB/"):
                left, right = old.decode().split("\n"), new.decode().split("\n")
                expected = rows.pop(name, {})
                if len(left) != len(right):
                    raise ValueError(f"Git 逐行核验：{name} 行结构改变")
                for n, pair in enumerate(zip(left, right, strict=True), 1):
                    if expected.get(n) != (pair if pair[0] != pair[1] else None):
                        raise ValueError(f"Git 逐行核验：{name}:{n} 与预览不符")
                continue
            stem = Path(name).stem
            section = stem if stem == "_common" else jp_align.vol_code(stem)
            removed = set(doc["replace"].get(section, []))
            original = old.decode("utf-8-sig").splitlines()[1:]
            kept = [s for s in original if s.partition("\t")[0] not in removed]
            extra = additions.pop(section, [])
            target = "\n".join([HEADER, *kept, *extra]) + "\n"
            if (
                not extra
                or len(original) - len(kept) != len(removed)
                or new != target.encode()
            ):
                raise ValueError(f"Git 逐行核验：{name} 规则增删或顺序与预览不符")
    if rows or additions:
        raise ValueError("Git 逐行核验：存在未交付的预览文件")


def verify_files(doc):
    """校验所有实际变更，含新建分卷表及中断后暂存的变更。"""
    expected = doc["files"]
    diff = ("diff", "--no-renames", "--no-ext-diff", "--no-textconv", "-z")
    raw = git(*diff, "--raw", "--no-abbrev", doc["base"]).decode().split("\0")[:-1]
    originals = {}
    actual = set()
    for meta, name in zip(raw[::2], raw[1::2], strict=True):
        before, after, oid, _, status = meta.split()
        if status == "M" and before == ":" + after:
            originals[name] = oid
        elif status != "A" or not name.startswith("rules/") or after != "100644":
            raise ValueError(f"意外的文件状态或模式：{name}")
        actual.add(name)
    actual.update(
        git("ls-files", "--others", "--exclude-standard", "-z")
        .decode()
        .split("\0")[:-1]
    )
    if actual != expected.keys():
        raise ValueError(f"工作区有意外增减：{actual ^ expected.keys()}")
    verify_lines(doc, originals)
    counts = Counter("EPUB/" + r["path"] for r in doc["rows"])
    nums = git(*diff, "--numstat", doc["base"], "--", "EPUB").decode().split("\0")[:-1]
    if {s.split("\t", 2)[2]: s.split("\t")[:2] for s in nums} != {
        p: [str(n), str(n)] for p, n in counts.items()
    }:
        raise ValueError("EPUB numstat 不符，检查同一行多处改写或位置漂移")
    git("diff", "--check", doc["base"])


def publish(stage, doc):
    """只发布预览覆盖的生产渲染字节。失败时仅回滚本次仍未被他人改动的文件。"""
    previous = {}
    try:
        for name in doc["files"]:
            path = ROOT / name
            previous[path] = path.read_bytes() if path.exists() else None
            os.replace(stage / name, path)
        verify_files(doc)
    except BaseException:
        for path, data in previous.items():
            if (
                path.is_file()
                and sha(path.read_bytes())
                == doc["files"][path.relative_to(ROOT).as_posix()]
            ):
                if data is None:
                    path.unlink()
                else:
                    save(path, data)
        raise


def verify_reasons(doc, unchanged, retain):
    required = (
        doc.get("retained", [])
        + unchanged
        + [label for label, _ in batch.reports.withdrawal_labels(doc)]
    )
    reasons = dict(retain)
    if (
        len(reasons) != len(retain)
        or set(reasons) != set(required)
        or any(
            not isinstance(reason, str) or not reason.strip()
            for reason in reasons.values()
        )
    ):
        raise ValueError(
            f"请对保留原引的意见及有意撤回的修订逐条 --retain 编号 理由，勿重复或越界：{required}"
        )
    return reasons


def apply(folder, token, retain=(), audit_token=None, late=None):
    doc = approved(folder, token)
    plan = frozen(folder)
    full = plan["workflow"]["mode"] == "full"
    _, unchanged = audit.verify_round(folder, doc, audit_token, late, require=full)
    reasons = verify_reasons(doc, unchanged, retain)
    if doc["base"] != plan["base"] or doc["code"] != jp_align.vol_code(plan["vol"]):
        raise ValueError("预览不属于本轮")
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp)
        _, decisions, _, tables, _ = batch.decisions(folder, plan)
        batch.candidates(tables, decisions, stage / "rules")
        # 整批一次生产渲染。变更与逐位置双模拟对拍，未变文件与基线 Git blob 对拍。
        x2y.render(stage / "rules", stage / "EPUB")
        alignment(stage / "EPUB")
        base = lib.tree_sha_map(plan["base"])
        base.pop("index-X")
        actual = lib.rendered_blobs(stage / "EPUB")
        if {p for p in actual.keys() | base.keys() if actual.get(p) != base.get(p)} != {
            p for p in doc["files"] if p.startswith("EPUB/")
        }:
            raise ValueError("生产渲染变更范围与预览不符")
        for name, digest in doc["files"].items():
            if sha((stage / name).read_bytes()) != digest:
                raise ValueError(f"{name} 生成结果与预览不符")
        clean()
        if head() != doc["base"] or approved(folder, token) != doc:
            raise ValueError("应用时输入漂移")
        audit.verify_round(folder, doc, audit_token, late, require=full)
        publish(stage, doc)
    save(
        folder / "applied.json",
        encode(
            {
                "approval": token,
                **({"retain": reasons} if reasons else {}),
                **({"audit": audit_token} if audit_token else {}),
                **({"recheck": late} if late else {}),
            }
        ),
    )
    print(
        f"全树和 Git 逐行核验通过：{len(doc['rows'])} 行、{len(doc['rules'])} 条规则。"
        f"用 finish {folder} --model 主模型 审核提交摘要。"
    )


def commit(parent, files, message):
    if head() != parent:
        raise ValueError("提交前 HEAD 变化")
    # 钩子失败后只复用完整且逐字匹配的暂存树，不覆盖现有暂存内容。
    if not git("diff", "--cached", "--name-only", "-z"):
        git(
            "add",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            input_bytes=b"".join(p.encode() + b"\0" for p in files),
        )
    if (
        set(git("diff", "--cached", "--name-only", "-z").decode().split("\0")[:-1])
        != files.keys()
    ):
        raise ValueError("暂存路径与核准路径不符")
    git("diff", "--cached", "--check")
    tree = git("write-tree").decode().strip()
    with closing(lib.CatFile()) as blobs:
        for name, digest in files.items():
            if sha(blobs.read(f"{tree}:{name}")) != digest:
                raise ValueError(f"{name} 暂存字节与核准内容不符")
    if (
        head() != parent
        or git("write-tree").decode().strip() != tree
        or git("diff", "--name-only", "-z")
    ):
        raise ValueError("暂存后出现并发变动")
    git(
        "commit", "--cleanup=verbatim", "-F", "-", input_bytes=(message + "\n").encode()
    )
    if (
        git("show", "-s", "--format=%T %P", "HEAD").decode().strip()
        != f"{tree} {parent}"
        or git("show", "-s", "--format=%B", "HEAD").decode().rstrip()
        != message.rstrip()
    ):
        raise ValueError("提交树、父提交或提交消息不符")
    print(head()[:8], message.splitlines()[0])
    return head()


def stats(folder):
    """只输出已应用快照的统计口径。历史复盘不以当前工作树或日文替代当时的产物。"""
    applied = json.loads((folder / "applied.json").read_bytes())
    doc = snapshot(folder, applied["approval"])
    workers, unchanged = audit.verify_round(
        folder, doc, applied.get("audit"), applied.get("recheck")
    )
    verify_reasons(doc, unchanged, applied.get("retain", {}))
    preflight = {}
    if "audit_route" in doc:
        issues = json.loads((folder / "audit/accepted.json").read_bytes())["issues"]
        first = audit.comparison(folder, doc, "audit")
        sent = (
            audit.comparison(folder, doc, "recheck") if applied.get("recheck") else None
        )
        preflight = {
            **batch.reports.revision_stats(first, doc, issues),
            **audit.review_stats(folder, first, sent, doc),
            "audit_retained": sum(i.startswith("V") for i in unchanged),
            "recheck_retained": sum(i.startswith("R") for i in unchanged),
            "audit_proposed": sum("new" in t for t in issues),
            "audit_selectable": sum("edit" in t for t in issues),
        }
    raw = (folder / "plan.json").read_bytes()
    plan = json.loads(raw)
    receipts = (folder / "accepted.json").read_bytes()
    if sha(encode(plan) + receipts) != doc["identity"]:
        raise ValueError("计划或回执与批准预览不符")
    records = json.loads(receipts)
    owners = [r["id"] for r in records]
    if (
        not owners
        or len(owners) != len(set(owners))
        or len(owners) != len(plan["tasks"])
    ):
        raise ValueError("回执身份重复或不全")
    strip = str.maketrans("", "", "？！。，：；、…—「」『』（）")
    return {
        "owners": owners,
        "directory": folder.name,
        "fingerprint": sha(raw),
        "program": Path(__file__).relative_to(ROOT).as_posix(),
        "actions": {
            "tasks": {},
            "collect": {},
            "pack": {},
            "seal": {},
            "join": {},
            "audit": {},
            "recheck": {},
            "pages": {},
            "check": {},
            "context": {},
            "lookup": {},
            "preview": {"--since": "delta"},
            "apply": {},
            "finish": {"--commit": "commit"},
        },
        "followups": {"check": {"--preview": "preview"}},
        "wait": {
            "between": ["collect", "apply"],
            "query_files": ["query-*.md", "recall-*.txt"],
            "query_flags": [
                "--lookup",
                "--context",
                "--find",
                "--rules",
                "--contrast",
                "--scope",
                "--outside",
                "--consistency",
                "--reports",
                "--rows",
                "--at",
                "--scan",
                "--tally",
                "--index",
            ],
            "groups": {
                "validation": [
                    "check",
                    "seal",
                    "join",
                    "audit",
                    "recheck",
                    "preview",
                    "delta",
                ],
                "query": ["context", "lookup", "pages"],
            },
        },
        "success": {
            "check": [
                r"局检通过：\d+ 条候选；.*",
                rf".*[/\\]{re.escape(folder.name)}/review\.md（未审批次 \d+；.*",
                r"待裁决 \d+ 项；待查 \d+ 处。",
                r"编辑表：--sheet [a-f0-9]{64}",
            ],
        },
        "milestones": [
            "collect",
            "join" if "packages" in doc else "preview",
            "apply",
            "commit",
        ],
        "edits": [
            "edits.tsv",
            "decisions.json",
            "candidates/*.tsv",
            "packs/*/edits.tsv",
            "packs/*/decisions.json",
        ],
        "edit_flags": ["--set", "--splice", "--retry", "--repair", "--take"],
        "artifact": {
            "code": doc["code"],
            "characters": plan["chars"],
            "workers": len(owners),
            "packages": doc.get("packages", 0),
            **(
                {
                    "editors": doc["editors"] + workers,
                    **preflight,
                    "tips": len(doc["tips"]),
                    "peer_proposed": sum("new" in tip for tip in doc["tips"]),
                    "peer_added": len(doc.get("peer_added", [])),
                    "retained": len(doc["retained"]),
                }
                if "editors" in doc
                else {}
            ),
            "worker_findings": [len(r["result"]["findings"]) for r in records],
            "reported": doc["accepted"] + len(doc["rejected"]),
            "accepted": doc["accepted"],
            "rules": len(doc["rules"]),
            "hits": len(doc["hits"]),
            "lines": batch.line_counts(doc),
            "main_nonpunct_lines": sum(
                row["before"].translate(strip) != row["after"].translate(strip)
                for row in doc["rows"]
                if jp_align.vol_code(row["path"]) == doc["code"]
            ),
        },
    }


def show_commit(folder, doc, token, message, models, full):
    path = folder / "commit-message.txt"
    save(path, (message + "\n").encode())
    print(message if full else message.splitlines()[0])
    if not full:
        print(*batch.totals(doc), sep="\n")
    print(
        "；".join(
            f"{key}纯问叹 {counts['纯问叹']} 行、其他 {counts['其他']} 行"
            for key, counts in batch.line_counts(doc).items()
        )
        + "。"
    )
    volumes = sorted(
        {
            jp_align.vol_code(r["path"]) or r["path"].partition("/")[0]
            for r in doc["rows"]
        }
    )
    files = Counter(name.partition("/")[0] for name in doc["files"])
    removed = sum(map(len, doc["replace"].values()))
    if volumes:
        print(
            f"范围：{'、'.join(volumes)}；EPUB {files['EPUB']} 个、规则表 {files['rules']} 个；另行登记。"
        )
    else:
        print("无修订，只登记。")
    print(
        f"新增 {len(doc['rules'])} 条，取代 {removed} 条；不采 {len(doc['rejected'])} 项、校正 {len(doc['correct'])} 项、另定位 {len(doc['locate'])} 处。"
    )
    for warning in batch.markup_changes(doc):
        print(warning)
    print("模型：", *models)
    print(
        f"已批准 {token}\n完整提交消息：{path}（--full 展开；--commit 从批准预览重新生成）"
    )


def finish(folder, models, do_commit, *, full=False):
    applied = json.loads((folder / "applied.json").read_bytes())
    token = applied["approval"]
    doc = approved(folder, token)
    plan = json.loads((folder / "plan.json").read_bytes())
    workers, unchanged = audit.verify_round(
        folder,
        doc,
        applied.get("audit"),
        applied.get("recheck"),
        require=plan["workflow"]["mode"] == "full",
    )
    verify_reasons(doc, unchanged, applied.get("retain", {}))
    base = doc["base"]
    code = doc["code"]
    models = list(dict.fromkeys(models + doc["models"] + [r["model"] for r in workers]))
    if any(not m.strip() or re.search(r"[|`\r\n]", m) for m in models):
        raise ValueError("模型名无效")
    n = sum(jp_align.vol_code(h["path"]) == code for h in doc["hits"])
    body = batch.summary(doc)
    has_fix = bool(doc["files"])
    names = "、".join(f"`{m}`" for m in models)

    def registration(result):
        docs = f"docs(agent-proofread): 登记 {code} 校对状态\n\n未通校→{result}；模型：{names}。"
        return docs if has_fix else docs + "\n" + body

    message = f"fix: 校正 {code}（{n} 处文本修订）\n\n{body}"
    if not do_commit:
        if not has_fix:
            message = registration(f"{day.today().isoformat()}（{n} 处）")
        return show_commit(folder, doc, token, message, models, full)
    current = head()
    log = git("rev-list", "--reverse", f"{base}..HEAD").decode().splitlines()
    if current != base and (
        not log
        or len(log) > 2
        or git("show", "-s", "--format=%P", log[0]).decode().strip() != base
    ):
        raise ValueError("不是本轮基线的直接后续提交")
    lib.assert_x_clean(lib.pin_sha())
    lib.assert_rules_visible()
    if has_fix and not log:
        verify_files(doc)
        log.append(commit(base, doc["files"], message))
    fix = log[0] if has_fix else base
    if has_fix:
        if git("show", "-s", "--format=%B", fix).decode().rstrip() != message.rstrip():
            raise ValueError("校对提交消息不匹配")
        if (
            set(git("diff", "--name-only", "-z", base, fix).decode().split("\0")[:-1])
            != doc["files"].keys()
        ):
            raise ValueError("校对提交范围不符")
        with closing(lib.CatFile()) as blobs:
            for name, digest in doc["files"].items():
                if sha(blobs.read(f"{fix}:{name}")) != digest:
                    raise ValueError(f"{name} 提交内容不符")
    text = git("show", f"{base}:{STATUS}").decode()
    row = status_row(text, code)
    reference = fix[:8] + "，" if has_fix else ""
    date = (
        git("show", "-s", "--format=%cs", log[0]).decode().strip()
        if log
        else day.today().isoformat()
    )
    result = f"{date}（{reference}{n} 处）"
    line = row.rsplit(" | ", 2)[0] + f" | {result} | {names} |"
    updated = text.replace(row, line).encode()
    if head() != fix:
        if (
            git("show", "-s", "--format=%P", "HEAD").decode().strip() != fix
            or git("diff", "--name-only", "-z", fix, "HEAD") != STATUS.encode() + b"\0"
            or git("show", f"HEAD:{STATUS}") != updated
        ):
            raise ValueError("不是本轮登记提交")
        clean()
        print("本轮已登记")
        return
    from sync import check_y_freshness

    if check_y_freshness.check(committed=True):
        raise ValueError("提交树无法由固定 X 与规则重建")
    path = ROOT / STATUS
    if path.read_bytes() == text.encode():
        clean()
        save(path, updated)
    elif path.read_bytes() != updated:
        raise ValueError("状态表已变化")
    commit(fix, {STATUS: sha(updated)}, registration(result))
    clean()


def field_changes(groups):
    """将同行修改还原为独立单格，重复和撤销冲突仍按单格核验。"""
    changes = []
    for number, *fields in groups:
        if not fields or len(fields) % 2:
            raise ValueError(f"--set {number} 后须成对指定字段和值")
        changes.extend((number, key, value) for key, value in batched(fields, 2))
    return changes


def draft_ids(groups):
    ids = []
    for group in groups:
        packet, _, numbers = group.partition(":")
        if not re.fullmatch(r"[0-9]+(?:,[0-9]+)*", numbers):
            raise ValueError(f"须逐个列出同包预查草稿编号：{group}")
        ids.extend(f"{packet}:{n}" for n in numbers.split(","))
    return ids


def retry_changes(folder, token, inputs, changes, drops):
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("草稿须为完整指纹")
    path = folder / "drafts" / f"{token}.json"
    if not path.is_file() or sha(data := path.read_bytes()) != token:
        raise ValueError("草稿不存在或指纹不符")
    draft = json.loads(data)
    if draft["inputs"] != inputs:
        raise ValueError("草稿基线指纹不符，请核对当前输入和编辑表行号")
    cells = {(n, key): value for n, key, value in draft["changes"]}
    # 允许覆盖上批的值；本批同一格不能同时撤销、重填或多次赋值。
    fields = [(n, key) for n, key, _ in changes] + [tuple(pair) for pair in drops]
    if len(set(fields)) != len(fields):
        raise ValueError("重试含重复字段")
    for n, key in drops:
        if (n, key) not in cells:
            raise ValueError(f"草稿中没有 edits.tsv:{n} {key}")
        del cells[n, key]
    cells.update({(n, key): value for n, key, value in changes})
    return [(n, key, value) for (n, key), value in cells.items()]


def check(args, folder, plan, query, *, sources=None):
    inputs = batch.input_id(folder)
    path = folder / "edits.tsv"
    edited = None
    changes = args.changes or []
    if args.retry is not None:
        changes = retry_changes(folder, args.retry, inputs, changes, args.drop)
    if changes:
        original = path.read_bytes()
        if args.retry is None and sha(original) != args.sheet:
            raise ValueError("编辑表指纹不符，请核对当前行号和内容")
        edited = sheet.revise(original, changes)
    try:
        findings, doc = batch.check(folder, plan, edited=edited, sources=sources)
        state = progress.load(folder, plan)
        state.confirm(args.done)
        if args.received:
            state.receive(args.received)
        remaining = query(state, doc, edited)
    except (ValueError, SystemExit) as exc:
        if edited is not None and inputs == batch.input_id(folder):
            raw = encode({"inputs": inputs, "changes": changes})
            token = sha(raw)
            (folder / "drafts").mkdir(exist_ok=True)
            save(folder / "drafts" / f"{token}.json", raw)
            for location in sheet.retry_locations(original, changes, exc):
                print(location)
            print(
                f"字段未写入。复用 {len(changes)} 项：--retry {token} 后用 --set 或 --splice 改原表坐标，--drop 行号 字段（整行用 row）撤销，确认和查询另传。"
            )
        raise
    if args.done or args.received or edited is not None:
        if batch.input_id(folder) != inputs:
            raise ValueError("局检期间输入漂移，未更新进度或编辑表")
        if edited is not None:
            save(path, edited)
        if args.done or args.received:
            try:
                state.save()
            except OSError:
                if edited is not None and path.read_bytes() == edited:
                    save(path, original)
                raise
    if edited is not None:
        print(f"已更新 {len(changes)} 项，须重新预览。")
    state.show(findings, doc, advancing=args.next)
    return remaining


def has_query(args):
    return bool(
        args.words
        or args.contrast
        or args.positions
        or args.find is not None
        or args.rules is not None
        or args.scope
    )


def has_scan(args):
    return bool(args.scan or args.tally or args.rows or args.at or args.consistency)


def read_stage(args, folder, plan, sources):
    if args.stage == "lookup" and args.claim is not None:
        if not args.full or not args.scope:
            raise ValueError("登记扩查须同时指定 --scope 和 --full")
        _, _, packets, _ = packs.layout(folder, plan)
        packet = packets.get(f"{args.claim:02}")
        if packet is None:
            raise ValueError("扩查包号越界")
        packet.verify(folder / "packs")
        args.scope = coordination.claim(
            folder / "packs", packet, plan, sources, args.scope
        )

    def query(state=None, decisions=None, edited=None):
        used = 0
        if args.reports:
            used = review.recall(folder, args.reports, args.around)
        if args.consistency:
            token = sha((folder / "preview.json").read_bytes())
            hints = (
                batch.reports.consistency(approved(folder, token))
                or "无跨包一致性疑点\n"
            )
            used += review.deliver_recall(
                folder, f"# 预览 {token}\n{hints}", review.INLINE_BYTES - used
            )
        if args.at:
            text = final_review.at(folder, plan, sources, args.at, edited)
            used += review.deliver_recall(folder, text, review.INLINE_BYTES - used)
        if args.scan or args.tally or args.rows:
            text = batch.scan(
                folder,
                plan,
                args.scan,
                args.tally,
                args.around,
                rows=args.rows,
                edited=edited,
            )
            used += review.deliver_recall(folder, text, review.INLINE_BYTES - used)
        if has_query(args):
            used += review.query(
                folder,
                args.words,
                args.positions,
                args.around,
                args.report,
                args.contrast,
                seen=state.seen(plan, decisions, sources=sources)
                if state and not args.full
                else None,
                sources=sources,
                find=args.find,
                vol=None if args.all_volumes else plan["vol"],
                rules=args.rules,
                scopes=args.scope,
                outside_volume=plan["vol"]
                if args.stage == "lookup" and (args.claim is not None or args.outside)
                else None,
                budget=review.INLINE_BYTES - used,
            )
        if args.next and state is not None:
            return state.show_next(review.INLINE_BYTES - used)
        return review.INLINE_BYTES - used

    if args.stage == "check":
        return check(args, folder, plan, query, sources=sources)
    if args.stage == "collect":
        review.collect(
            folder,
            plan,
            args.receipts,
            args.needles,
            sources=sources,
            scope_words=scope.requested(args.scope or []),
            sweep=args.sweep,
        )
    resume = (folder / "progress.json").exists()
    if resume or args.next:
        state = progress.load(folder, plan)
        if resume and args.stage == "collect":
            review.guide_batches(folder, state.batches, state.done, state.received)
        return query(state)
    return query()


def task_wave(args, folder, plan, sources):
    """只从验过的原计划选任务。未收齐不代表未派发，在途槽位由调用者排除。"""
    phase = args.phase
    done = set()
    if phase == "initial":
        jobs = plan["tasks"]
        done = set(review.accepted_tasks(folder, plan, partial=True))
    elif phase == "packs":
        root = folder / "packs"
        if (root / "received.json").exists():
            raise ValueError("编辑回执已经收齐，不再派发")
        if not root.is_dir():
            raise ValueError("须先 pack")
        _, _, parts, data = packs.layout(folder, plan)
        for part in parts.values():
            part.verify(root)
        jobs = json.loads(data).get("tasks", [])
    else:
        token = sha((folder / "preview.json").read_bytes())
        manifest, packets, _ = audit.assignments(
            folder, plan, sources, approved(folder, token), token, phase
        )
        audit.verify_packets(folder / phase, packets)
        jobs = manifest["tasks"]
    slots = args.slots or args.exclude or []
    selected = set(slots)
    if (
        len(selected) != len(slots)
        or any(not 1 <= n <= len(jobs) for n in slots)
        or (args.limit is not None and args.limit < 1)
    ):
        raise ValueError(f"波次下标重复、越界或上限无效（计划共 {len(jobs)} 项）")
    if args.slots and selected & done:
        raise ValueError(f"波次包含已验收任务：{sorted(selected & done)}")
    if not args.slots:
        selected = set(range(1, len(jobs) + 1)) - selected - done
    return [jobs[i - 1] for i in sorted(selected)[: args.limit]]


@contextmanager
def stage_result(folder, name, fingerprint):
    """记录实际执行的阶段；合并命令仍只有一个外部工具窗口。"""
    start = perf_counter_ns()
    status = "error"
    try:
        yield
        status = "ok"
    finally:
        elapsed = (perf_counter_ns() - start) // 1_000_000
        # 不把阶段标记混入可直接使用的查询正文或派发 JSON。
        stream = sys.stderr if name in ("context", "lookup", "tasks") else sys.stdout
        print(
            f"@stage {folder.name} {name} {status} {elapsed} {fingerprint}",
            file=stream,
            flush=True,
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    stages = p.add_subparsers(dest="stage", required=True)
    prep = stages.add_parser("prepare", help="检查资格和基线，冻结独立派发材料")
    prep.add_argument("volume")
    prep.add_argument(
        "--manual",
        action="store_true",
        help="仅按明确要求改用集中主审；默认完整并行，路由取本仓库本机 indexy.proofreadRoutes",
    )
    prep.add_argument("--target-chars", type=int)
    prep.add_argument("--overlap", type=int, default=10)
    prep.add_argument(
        "--line-chars", type=int, help="初读工具的单行字符上限，超长对照正文无损折行"
    )
    wave = stages.add_parser(
        "tasks", help="校验冻结计划并导出一波原始派发 JSON，不启动任务"
    )
    wave.add_argument("folder", type=Path)
    wave.add_argument("phase", choices=("initial", "packs", *audit.ROLES))
    selection = wave.add_mutually_exclusive_group()
    selection.add_argument(
        "--slots",
        type=int,
        nargs="+",
        help="仅取指定任务下标（1 起，不是包号），按计划顺序",
    )
    selection.add_argument(
        "--exclude", type=int, nargs="+", help="排除已派或在途的原计划下标"
    )
    wave.add_argument("--limit", type=int, help="筛选后最多取几项")
    for key, label in (
        ("review", "常规审读"),
        ("sweep", "包外补漏"),
        ("audit", "终审预查"),
    ):
        prep.add_argument(
            f"--{key}-kib",
            type=int,
            default=plan_chunks.DEFAULT_BATCH_KIB[key],
            metavar="KiB",
            help=f"{label}分包目标，默认 %(default)s KiB；不拆分共享证据",
        )
    reading = ("collect", "check", "lookup", "context")
    for stage, help_text in (
        ("pack", "从空白整卷表创建或核对独立审读包，不派发任务"),
        ("seal", "确认已完整审读并交回指定包；改动后需重新交回"),
        ("join", "仅接受全套交件，归并并联合预览，通过后移交整卷表"),
        ("audit", "按首版交回预查意见，或收齐预查回执并按位置列出仲裁证据"),
        (
            "recheck",
            "对首版后的实质增量独立终审一次；先 --start，再逐包 --seal，最后收件",
        ),
    ):
        cmd = stages.add_parser(stage, help=help_text, description=help_text)
        cmd.add_argument("folder", type=Path, help="collect 成功的轮次目录")
        if stage == "pack":
            cmd.add_argument(
                "--routes",
                nargs=2,
                metavar=("主编", "深编"),
                help="手动模式指定主编、深编；完整并行自动沿用准备时的路由",
            )
        elif stage == "join":
            cmd.add_argument(
                "--repair", type=Path, help="按本轮冲突指纹一次返修并重验相关包"
            )
            cmd.add_argument(
                "--audit", help="手动模式指定预查路由；完整并行自动使用深编路由"
            )
            cmd.add_argument(
                "receipts",
                type=Path,
                nargs="*",
                help="混合编辑的回执数组；收齐后冲突返修不用重传",
            )
        elif stage in audit.ROLES:
            cmd.add_argument(
                "receipts", type=Path, nargs="*", help="回执数组，全部收齐后传入"
            )
            mode = cmd.add_mutually_exclusive_group()
            mode.add_argument("--seal", type=int, help="只核验本人分件并返回交件指纹")
            if stage == "recheck":
                mode.add_argument(
                    "--start", help="冻结当前预览指纹并生成一次性增量终审计划"
                )
        elif stage == "seal":
            cmd.add_argument("number", type=int, help="已审包号")
            cmd.add_argument(
                "--peer", action="store_true", help="只核验增量复核稿，不读在写的编辑表"
            )
    for stage in (*reading, "preview", "apply", "finish", "stats", "pages"):
        cmd = stages.add_parser(stage)
        cmd.add_argument("folder", type=Path, help="prepare 输出的本轮目录")
        if stage in reading:
            output = cmd.add_mutually_exclusive_group()
            output.add_argument(
                "--report", action="store_true", help="保留独立查询报告，短结果同时直出"
            )
            output.add_argument(
                "--inline",
                dest="report",
                action="store_false",
                help="强制直出全部查询结果，不生成报告",
            )
            cmd.set_defaults(
                words=None,
                report=True if stage in ("collect", "check") else None,
                next=False,
                contrast=False,
                full=False,
                scan=[],
                tally=[],
                rows=[],
                at=[],
                consistency=False,
            )
            cmd.add_argument(
                "--around",
                type=int,
                default=2,
                help="基线或回查命中前后各补几行，默认 2",
            )
            cmd.add_argument("--find", help="按正则查本卷 X/Y 基线原始行，合并命中邻文")
            cmd.add_argument(
                "--all-volumes", action="store_true", help="将 --find 扩至全卷"
            )
            cmd.add_argument(
                "--rules", help="按正则查所有现行规则表原始行（含说明和禁用行）"
            )
            cmd.add_argument(
                "--scope",
                nargs="+",
                action="append",
                help="旧串 [日文锚点 …]，可重复；按 X 字面落点核对跨卷、同行锚点和长串",
            )
            cmd.add_argument(
                "--reports",
                nargs="+",
                help="正则 [query-*.md 文件名 …]，回查本轮既有报告，合并 --around 行邻文",
            )
            if stage != "collect":
                cmd.add_argument(
                    "--at",
                    nargs="+",
                    action="extend",
                    metavar="位置",
                    help="按单元码:行号回查 X、Y、当前试排、JP、触发规则及已收意见",
                )
                cmd.add_argument(
                    "--rows",
                    type=int,
                    action="extend",
                    nargs="+",
                    metavar="行号",
                    help="按物理行号回查当前 edits.tsv，与 --scan sheet 合并邻行",
                )
                for flag, label in (
                    ("--scan", "回查原行"),
                    ("--tally", "只计匹配行数"),
                ):
                    cmd.add_argument(
                        flag,
                        nargs=2,
                        action="append",
                        metavar=("来源", "正则"),
                        help=f"{label}，可重复；用逗号并列 {','.join(batch.SCAN_FILES)}",
                    )
            mode = cmd.add_mutually_exclusive_group()
            mode.add_argument(
                "--full", action="store_true", help="展开已确认读件中的重复位置"
            )
            if stage != "context":
                cmd.add_argument(
                    "--context", dest="positions", nargs="+", help="同时回读指定位置"
                )
                mode.add_argument(
                    "--contrast",
                    action="store_true",
                    help="按中日词对查异文，不指定词时用全部已登记词对",
                )
        if stage in ("collect", "check"):
            cmd.add_argument(
                "--next",
                action="store_true",
                help="按剩余直出容量附后续未取回批次，不自动确认",
            )
            cmd.add_argument(
                "--lookup",
                dest="words",
                nargs="+",
                help="同时查询指定词的证据",
            )
        if stage == "collect":
            cmd.add_argument("receipts", type=Path, nargs="*")
            cmd.add_argument(
                "--sweep",
                action="store_true",
                help="按初读主区间另列未展示正文，交独立补漏包（完整并行自动开启）",
            )
            cmd.add_argument(
                "--needles",
                type=Path,
                action="append",
                default=[],
                help="可重复，合并本次清单",
            )
        elif stage == "check":
            cmd.description = (
                "局检已写候选，列出待裁决与待查位置；默认不扫描全库，不生成预览。"
            )
            cmd.add_argument(
                "--index",
                nargs="?",
                const=True,
                metavar="正则",
                help="附当前编辑表行号与节选；给出正则只返回匹配的原行",
            )
            cmd.add_argument(
                "--received",
                nargs="+",
                action="extend",
                default=[],
                help="登记已完整取回的批号或起批-末批，仅跳过 --next，不替代 --done",
            )
            base = cmd.add_mutually_exclusive_group()
            base.add_argument("--sheet", help="改表时须指定当前 edits.tsv 的 SHA-256")
            base.add_argument(
                "--retry", help="复用失败草稿；--set、--splice 仍用原表行号"
            )
            cmd.add_argument(
                "--drop",
                action="append",
                default=[],
                nargs=2,
                metavar=("行号", "字段"),
                help="重试时撤销单格或整行修改（如 --drop 2 row 或 --drop append row）",
            )
            cmd.add_argument(
                "--splice",
                type=Path,
                help="JSON 文件：原表行号→完整 TSV 行数组，空数组删除，append 键追加；可与其他行 --set 合用",
            )
            cmd.add_argument(
                "--preview",
                action="store_true",
                help="局检成功后接做整批预览，复用本次基线核验",
            )
            cmd.add_argument("--since", help="与 --preview 同用，对比指定已审预览指纹")
            cmd.add_argument(
                "--set",
                dest="changes",
                action="append",
                nargs="+",
                metavar=("行号", "字段或值"),
                help="行号后跟一对或多对字段和值（source/old/new/cite/reason），另一行另用 --set；整批局检通过才写入",
            )
            cmd.add_argument(
                "--done",
                nargs="+",
                default=[],
                help="确认已审批号或 query-*.md 文件名；不推断采纳",
            )
        elif stage == "lookup":
            scopes = cmd.add_mutually_exclusive_group()
            scopes.add_argument(
                "--claim",
                type=int,
                help="写者包号：认领 --scope 跨卷扩查；不影响本地裁决",
            )
            scopes.add_argument(
                "--outside",
                action="store_true",
                help="一次附查 --scope 所有卷外落点及邻文，按位置合并，不认领",
            )
            cmd.add_argument(
                "--consistency",
                action="store_true",
                help="完整展开当前已核验预览的跨包一致性疑点",
            )
            cmd.add_argument(
                "words", nargs="*", help="本轮已索引的中文引文、词或日文锚点"
            )
        elif stage == "context":
            cmd.add_argument(
                "positions",
                nargs="+",
                help="单元码或文件名:行号（可用起行-末行、逗号并列）",
            )
        elif stage == "preview":
            cmd.add_argument("--since", help="与本轮已审预览指纹对比，另生成 delta.md")
            cmd.add_argument("--audit", help="选稿时给出已审预查收件指纹")
            cmd.add_argument(
                "--take",
                nargs="+",
                action="extend",
                metavar="编号",
                help="仅在未改首版与 --since、--audit 同用；逐个列编号如 V01:2,5 V03:7，联合预览通过才写表",
            )
        elif stage == "apply":
            cmd.add_argument("--audit", help="已审全的预查报告对应的收件指纹")
            cmd.add_argument("--recheck", help="已审全的增量终审报告对应的收件指纹")
            cmd.add_argument(
                "--retain",
                nargs=2,
                action="append",
                default=[],
                metavar=("编号", "理由"),
                help="终稿保留原引或有意撤回既有修订（W 编号），逐条说明理由",
            )
            cmd.add_argument(
                "--approve", required=True, help="已审 preview.json 的 SHA-256"
            )
        elif stage == "pages":
            cmd.add_argument(
                "report", choices=("preview", "delta", "audit", "first", "recheck")
            )
            cmd.add_argument(
                "--read",
                nargs="+",
                metavar="报告指纹或起行:行数",
                help="登记实际已读段，第一项为报告指纹；只供续读，不等于批准",
            )
        elif stage == "stats":
            cmd.description = "交付后按需复盘：输出已应用轮次的阶段、回执 ID 与产物计数，交运行环境适配器配对。"
        elif stage == "finish":
            cmd.add_argument(
                "--model",
                action="append",
                required=True,
                help="主审模型，多次指定可记录换模",
            )
            mode = cmd.add_mutually_exclusive_group()
            mode.add_argument("--full", action="store_true", help="展开完整提交消息")
            mode.add_argument(
                "--commit", action="store_true", help="执行本地提交；默认只打印摘要"
            )
    args = p.parse_args()
    if Path.cwd().resolve() != ROOT or Path(lib.repo_root()).resolve() != ROOT:
        raise ValueError("请在本仓库根目录执行")
    if args.stage == "prepare":
        return prepare(args)
    folder = args.folder.resolve(strict=True)
    if folder.parent != ROUNDS:
        raise ValueError("不属于本仓库的校对轮次目录")
    if args.stage == "check":
        args.changes = field_changes(args.changes or [])
        if args.splice is not None:
            rows = json.loads(
                args.splice.read_bytes(), object_pairs_hook=packs.unique_dict
            )
            if not isinstance(rows, dict) or not rows:
                raise ValueError("--splice 须为非空 JSON 对象")
            args.changes.extend(
                (number, "row", value) for number, value in rows.items()
            )
        if isinstance(args.index, str):
            args.index = review.search_pattern(args.index)
        if args.drop and args.retry is None:
            p.error("--drop 须与 --retry 同用")
        if args.retry is None and bool(args.changes) != (args.sheet is not None):
            p.error("--sheet 与 --set 或 --splice 须同时指定")
        if args.since is not None and not args.preview:
            p.error("check --since 须同时指定 --preview")
    if args.stage == "stats":
        return print(json.dumps(stats(folder)))
    if args.stage == "preview" and (
        bool(args.take) != (args.audit is not None)
        or (args.take and args.since is None)
    ):
        p.error("预查选稿须同时指定 --since 首版指纹 --audit 收件指纹 --take 编号 …")
    if args.stage in reading and args.all_volumes and args.find is None:
        p.error("--all-volumes 须与 --find 同用")
    if args.stage == "lookup":
        if args.outside and not args.scope:
            p.error("--outside 须与 --scope 同用")
        if not (has_query(args) or args.reports or has_scan(args)):
            p.error(
                "lookup 需要查询词、--contrast、--context、--find、--rules、--scope、--reports、--at、--consistency、--rows、--scan 或 --tally"
            )
        if args.claim is not None and has_scan(args):
            p.error("--claim 不可与终审回查同用")
    name = args.stage
    if name == "finish" and args.commit:
        name = "commit"
    if name == "preview" and args.since is not None:
        name = "delta"
    fingerprint = sha((folder / "plan.json").read_bytes())
    budget = review.INLINE_BYTES
    try:
        with stage_result(folder, name, fingerprint):
            stamp = folder / "plan.sha256"
            if not stamp.is_file() or stamp.read_bytes() != fingerprint.encode():
                raise ValueError("准备时的计划指纹缺失或漂移，不可更换模式、路由或材料")
            if (
                (folder / "packs").exists()
                and not (folder / "joined.json").exists()
                and args.stage not in ("pack", "seal", "join", "tasks")
                and (args.stage not in ("context", "lookup") or has_scan(args))
            ):
                raise ValueError("编辑包尚未归并，请逐包 seal 后 join")
            if args.stage == "apply":
                return apply(
                    folder, args.approve, args.retain, args.audit, args.recheck
                )
            if args.stage == "finish":
                return finish(folder, args.model, args.commit, full=args.full)
            sources = review.Sources()
            plan = frozen(folder, sources)
            if args.stage == "tasks":
                with redirect_stdout(sys.stderr):
                    jobs = task_wave(args, folder, plan, sources)
                lines = (
                    json.dumps(job, ensure_ascii=False, separators=(",", ":"))
                    for job in jobs
                )
                return print('{"tasks":[\n' + ",\n".join(lines) + "\n]}")
            if args.stage == "pages":
                files = batch.scan_materials(
                    folder, plan, {args.report}, None, sys.stdout
                )
                return final_review.pages(
                    folder, batch.SCAN_FILES[args.report], files[args.report], args.read
                )
            if plan["workflow"]["mode"] == "full":
                joined = (folder / "joined.json").is_file()
                if args.stage in ("check", "preview") and not joined:
                    raise ValueError(
                        "完整并行须先 pack、逐包交回并归并，不能直接集中审定"
                    )
                if args.stage == "collect" and joined:
                    raise ValueError("已归并，不可重建收件索引")
            if args.stage == "pack":
                return packs.pack(folder, plan, args.routes, sources=sources)
            if args.stage == "seal":
                return packs.seal(folder, plan, sources, args.number, audit=args.peer)
            if args.stage == "join":
                return packs.join(
                    folder,
                    plan,
                    sources,
                    args.receipts,
                    request=args.repair,
                    route=args.audit,
                )
            if args.stage in audit.ROLES:
                token = sha((folder / "preview.json").read_bytes())
                start = args.stage == "recheck" and args.start is not None
                if start and (args.start != token or args.receipts):
                    raise ValueError("送审指纹不符或同时收件")
                return audit.collect(
                    folder,
                    plan,
                    sources,
                    approved(folder, token),
                    token,
                    args.seal,
                    args.receipts,
                    stage=args.stage,
                    start=start,
                )
            if (
                args.stage in ("preview", "check", "collect")
                and (folder / "joined.json").is_file()
            ):
                doc = json.loads((folder / "preview.json").read_bytes())
                if plan["workflow"]["mode"] == "full":
                    packs.verify_handoff(folder, plan, doc)
                if "audit_route" in doc:
                    ledger = folder / "audit/accepted.json"
                    if not ledger.is_file():
                        raise ValueError("预查未收齐，保留归并首版，只读审阅")
                    audit.verify(folder, doc, sha(ledger.read_bytes()))
                    if (folder / "recheck").exists():
                        late = folder / "recheck/accepted.json"
                        if not late.is_file():
                            raise ValueError("增量终审未收齐，保留送审版，只读审阅")
                        audit.verify_round(
                            folder,
                            doc,
                            sha(ledger.read_bytes()),
                            sha(late.read_bytes()),
                        )
            if args.stage == "preview":
                selection = None
                if args.take:
                    approved(folder, args.since)
                    selection = args.audit, draft_ids(args.take)
                return batch.preview(
                    folder, plan, args.since, sources=sources, take=selection
                )
            budget = read_stage(args, folder, plan, sources)
        if args.stage == "check" and args.preview:
            with stage_result(
                folder, "delta" if args.since is not None else "preview", fingerprint
            ):
                batch.preview(
                    folder, plan, args.since, sources=sources, require_progress=True
                )
    finally:
        path = folder / "edits.tsv"
        if args.stage in ("check", "preview", "join") and path.is_file():
            raw = path.read_bytes()
            if args.stage == "check" and args.index:
                output = io.StringIO()
                sheet.show_index(raw, args.index, stream=output)
                review.deliver_recall(folder, output.getvalue(), budget)
            print(f"编辑表：--sheet {sha(raw)}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        sys.exit(str(exc))
