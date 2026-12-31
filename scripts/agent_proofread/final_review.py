"""主审回查与续读。只读当前候选和封存交件，不代替预览或批准。"""

import json
import re
from collections import defaultdict
from itertools import groupby
from pathlib import Path

import jp_align
from agent_proofread import audit, batch, peer, reports, review
from agent_proofread.review import encode, reference, save, sha
from sync import x2y


def at(folder, plan, sources, addresses, edited=None):
    """回放所查文件的当前表，而非按首版或上次预览的物理行号猜测。"""
    windows, _ = review.resolve_positions(addresses, 0, sources)
    inputs = batch.input_id(folder, edited=edited)
    findings, choices, _, tables, refs = batch.decisions(
        folder, plan, sources, partial=True, edited=edited
    )
    groups, _, _, _ = batch.candidates(tables, choices)
    baseline = x2y.load_rule_records()
    removed = choices.get("replace", {})
    pipeline = [
        r
        for r in baseline
        if r["old"]
        not in removed.get(
            "_common" if r["section"] == "*" else jp_align.vol_code(r["section"]), []
        )
    ]
    for section, rows in groups.items():
        for old, new, note in rows:
            label = batch.rule_label((section, old), refs).split(" ", 1)[0]
            pipeline.append(
                {
                    "section": section,
                    "old": old,
                    "new": new,
                    "ref": f"候选 {label} {note}",
                }
            )

    details = defaultdict(list)
    for i, f in enumerate(findings, 1):
        rel = f"{plan['vol']}/OEBPS/Text/{f['file']}"
        line = f.get("found_at") or f["line"]
        for n in range(line, (f.get("found_end") or line) + 1):
            decision = choices["reject"].get(
                str(i), "采纳" if i in choices["accept"] else "待裁决"
            )
            details[rel, n].append(
                f"初读 {i} {f['quote']} / {f.get('jp_evidence') or '—'}：{f['issue']}（{decision}）"
            )
    status = "未预览"
    if (folder / "preview.json").is_file():
        token = sha((folder / "preview.json").read_bytes())
        doc = reports.archived(
            folder, token, sha(encode(plan) + (folder / "accepted.json").read_bytes())
        )
        peer.verify_receipts(folder, doc)
        if doc["inputs"] == inputs:
            status = f"预览 {token}"
        issues = list(doc.get("tips", []))
        for name in ("audit", "recheck"):
            ledger = folder / name / "accepted.json"
            if ledger.is_file():
                issues.extend(
                    audit.sealed(folder, doc, sha(ledger.read_bytes()), stage=name)[3]
                )
            elif (folder / name).exists():
                status += f"；{name} 未收齐"
        for t in issues:
            draft = f"→{t['new']}" if "new" in t else ""
            details[t["path"], t["line"]].append(
                f"意见 {t['id']} {t['quote']}{draft} / {t['cite']}：{t['issue']}"
            )

    out = [
        f"# {'本次局检拟写表' if edited is not None else '当前表'}（{status}）；按文件试排，不替代全库核验。"
    ]
    for rel, numbers in windows.items():
        xs, ys, jp = sources.lines(rel)
        old_hits = review.trace(rel, baseline)
        rendered, fired = review.trace_rules(rel, pipeline)
        lines = rendered.splitlines()
        if len(lines) != len(ys):
            raise ValueError(f"{rel} 试排行结构改变")
        for n in sorted(numbers):
            page = choices.get("locate", {}).get(f"{Path(rel).name}:{n}")
            original = (
                f"错位，回查 {page}"
                if page
                else (jp[n - 1] if jp else "无直读，回定位器")
            )
            out.extend(
                [
                    f"## {reference(rel, n)}",
                    f"X {xs[n - 1]}",
                    f"Y {ys[n - 1]}",
                    f"+ {lines[n - 1]}",
                    f"JP {original}",
                ]
            )
            out.extend("基线 " + s for s in old_hits[n])
            out.extend("试排 " + s for s in fired[n] if s not in old_hits[n])
            out.extend(details[rel, n])
    if inputs != batch.input_id(folder, edited=edited):
        raise ValueError("回查期间输入漂移")
    return "\n".join(out) + "\n"


def pages(folder, name, raw, read):
    """书签按文件内容隔离；只记实际读段，不进入编辑输入指纹。"""
    digest = sha(raw)
    text = raw.decode().splitlines(keepends=True)
    ledger = folder / "bookmarks" / f"{digest}.json"
    if ledger.resolve() != ledger:
        raise ValueError("书签路径越界")
    old = json.loads(ledger.read_bytes()) if ledger.is_file() else []
    if read and (len(read) < 2 or read[0] != digest):
        raise ValueError("请按当前报告指纹 --read 指纹 起行:行数 …")
    seen = set()
    for item in [*old, *(read[1:] if read else [])]:
        if not re.fullmatch("[1-9][0-9]*:[1-9][0-9]*", item):
            raise ValueError(f"无效读段：{item}")
        start, count = map(int, item.split(":"))
        if start + count - 1 > len(text):
            raise ValueError(f"读段越界：{item}")
        seen.update(range(start, start + count))
    pending, done = [], []
    for covered, group in groupby(range(1, len(text) + 1), key=seen.__contains__):
        indices = list(group)
        start = indices[0]
        if covered:
            done.append(f"{start}:{len(indices)}")
        else:
            block = "".join(text[start - 1 : indices[-1]])
            pending.extend(f"{start + a - 1}:{n}" for a, n in review.windows(block))
    if read:
        if (folder / name).read_bytes() != raw:
            raise ValueError("报告漂移")
        ledger.parent.mkdir(exist_ok=True)
        save(ledger, encode(done))
    print(
        f"{name} --read {digest}；未读 offset:limit {' '.join(pending) or '无'}（仅续读，不代表批准）"
    )
