"""整轮终审：按原始落点归属，按文件和物理行共享对照与邻文。"""

import json
import re
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

import jp_align
from agent_proofread.review import reference, sha, source_id
from agent_proofread.verify_findings import strip_cn

ORIGINS = ("上报原位", "同题扩查", "独立补正", "合并修订", "未标来源")
markup = re.compile(r"<ruby\b[^>]*>.*?</ruby>|<[^>]+>").findall


def source(reported, rule):
    tags = rule["origin"]
    if "P" in tags:
        return ORIGINS[2] if len(tags) == 1 else "合并修订"
    if reported:
        return "上报原位"
    return "同题扩查" if tags else "未标来源"


def record_handoff(result, trace, refs):
    """仅在交接表上解析物理行。合并稿、仲裁返修不能算作单个写者原稿。"""
    writers = {e["packet"]: e for e in trace["editors"] if e["role"] != "增量复核"}
    counts = defaultdict(int)
    for hit in result["hits"]:
        rule = result["rules"][hit["rule"] - 1]
        label = refs[rule["section"], rule["old"]].partition(" ")[0]
        line = label.removeprefix("edits.tsv:")
        owners = trace["lines"][line]
        if len(owners) > 1:
            role = "合稿"
        elif owners[0].startswith("复核/"):
            role = "增量复核"
        else:
            writer = writers[owners[0].partition(":")[0]]
            role = "仲裁返修包" if writer["reworked"] else writer["role"]
        counts[role] += 1
    result["handoff_hits"] = dict(counts)


def revision_stats(first, doc, issues):
    """只归属可对拍的替换；同一行的别处改动不是采纳证据。"""
    before = {(r["path"], r["line"]): r["after"] for r in first["rows"]}
    after = {(r["path"], r["line"]): r["after"] for r in doc["rows"]}
    stats = {
        "revision_lines": {
            "新增": len(after.keys() - before.keys()),
            "撤销": len(before.keys() - after.keys()),
            "改写": sum(after[k] != before[k] for k in before.keys() & after.keys()),
        }
    }
    if "handoff_hits" not in first:
        return stats

    def changes(snapshot):
        for hit in snapshot["hits"]:
            rule = snapshot["rules"][hit["rule"] - 1]
            yield (hit["path"], hit["line"], tuple(hit["y_span"]), rule["new"]), rule

    initial = dict(changes(first))
    selected = set(doc.get("selected", []))
    drafts = {
        (t["path"], t["line"], e["section"], e["old"], e["new"])
        for t in issues
        if t["id"] in selected
        for e in [t["edit"]]
    }
    if len(drafts) != len(selected):
        raise ValueError("选稿来源与预查意见不符")
    final = defaultdict(int)
    for key, rule in changes(doc):
        if key in initial:
            role = "首稿沿用"
        elif (key[0], key[1], rule["section"], rule["old"], rule["new"]) in drafts:
            role = "预查选稿"
        else:
            role = "主审另拟"
        final[role] += 1
    return {**stats, "handoff_hits": first["handoff_hits"], "final_hits": dict(final)}


def archived(folder, token, identity):
    if not re.fullmatch("[0-9a-f]{64}", token):
        raise ValueError("对比基准须为已审预览的完整指纹")
    path = folder / "previews" / f"{token}.json"
    if not path.is_file() or sha(raw := path.read_bytes()) != token:
        raise ValueError("对比基准不存在或已变化")
    doc = json.loads(raw)
    if doc["identity"] != identity:
        raise ValueError("对比基准不属于本轮计划和回执")
    return doc


def snapshot(folder, token, identity):
    doc = archived(folder, token, identity)
    codes = {doc["code"]} | {jp_align.vol_code(h["path"]) for h in doc["hits"]}
    if source_id(codes) != doc["sources"]:
        raise ValueError("对比基准的原文或对齐材料已变化，请不带 --since 全量复核")
    return doc


def locations(doc):
    """规则顺序只在本版内寻址。增量比较保留实际坐标、规则内容和归因。"""
    edits = defaultdict(list)
    for h in sorted(doc["hits"], key=lambda h: h["offset"]):
        rule = doc["rules"][h["rule"] - 1]
        edits[h["path"], h["line"]].append(
            (h["offset"], h["y_span"], h["reported"], rule)
        )
    result = {}
    for r in doc["rows"]:
        key = r["path"], r["line"]
        page = doc["locate"].get(f"{Path(key[0]).name}:{key[1]}")
        result[key] = (r, edits[key], page)
    return result


def consistency(doc):
    """只列实际改动的交叉线索；同引文不保证同义，不据此选稿。"""
    groups = defaultdict(lambda: defaultdict(set))
    directions = defaultdict(set)
    for (path, n), (row, edits, page) in locations(doc).items():
        ref = reference(path, n)
        after = strip_cn(row["after"])
        jp = row["jp"] if not page else None
        if jp:
            groups["同原文", jp][after].add(ref)
        before = strip_cn(row["before"])
        if before:
            groups["同旧译", before][after].add(ref)
        for _, (a, b), _, rule in edits:
            old, new = strip_cn(row["before"][a:b]), strip_cn(rule["new"])
            if jp:
                for anchor in re.findall(
                    "「([^」]+)」", rule["note"].partition("；")[0]
                ):
                    if anchor in jp and len(anchor) >= 2:
                        groups["同引文", anchor][new].add(ref)
            if old == new or not (old and new):
                continue
            directions[old, new].add(ref)
            # 长句里的反向单字改动须连同相同的词干比对，避免把无关的单字归到一起。
            for op, i, j, k, l in SequenceMatcher(
                None, old, new, autojunk=False
            ).get_opcodes():
                if op != "replace":
                    continue
                left, right = old[i:j], new[k:l]
                if (
                    min(i, k) >= 2
                    and old[i - 2 : i] == new[k - 2 : k]
                    and old[i - 2 : i].isalnum()
                ):
                    directions[old[i - 2 : j], new[k - 2 : l]].add(ref)
                if (
                    len(old[j : j + 2]) == 2
                    and old[j : j + 2] == new[l : l + 2]
                    and old[j : j + 2].isalnum()
                ):
                    directions[old[i : j + 2], new[k : l + 2]].add(ref)
                if min(len(left), len(right)) >= 2:
                    directions[left, right].add(ref)
    lines = []
    for (a, b), refs in sorted(directions.items()):
        if a < b and (b, a) in directions and any(c.isalnum() for c in a + b):
            lines.append(
                f"反向 {a}→{b} {'、'.join(sorted(refs))}；{b}→{a} {'、'.join(sorted(directions[b, a]))}"
            )
    for (label, anchor), values in sorted(groups.items()):
        if len(values) > 1 and len(set().union(*values.values())) > 1:
            lines.append(
                f"{label}「{anchor}」："
                + "；".join(
                    f"{value} {'、'.join(sorted(refs))}"
                    for value, refs in sorted(values.items())
                )
            )
    if not lines:
        return ""
    return (
        f"# 跨包一致性疑点 {len(lines)} 组；仅比较本版修改，核对实际指代，不自动统一。\n"
        + "\n".join(lines)
        + "\n"
    )


def neighborhood(keys, current, sources):
    """前后各取一行非空正文，邻行也在改写时使用整批终态。"""
    context = {}
    for path, n in sorted(keys):
        _, ys, jp = sources.lines(path)
        for step in (-1, 1):
            for i in range(n + step, len(ys) + 1 if step > 0 else 0, step):
                key = path, i
                if key in current:
                    row, _, page = current[key]
                    y, original = row["after"], japanese(row, page)
                else:
                    y = ys[i - 1]
                    original = jp[i - 1] if jp else "无直读"
                if strip_cn(y) or (jp and original):
                    if key not in keys:
                        context[key] = f"邻 L{i} {y}\nJP {original}"
                    break
    return context


def japanese(row, page):
    if row["jp"] is not None and not page:
        return row["jp"]
    return row["fallback"]


def entry(item, candidates=None, *, previous=None, restore=False, detailed=False):
    row, edits, page = item
    descriptions = []
    # 短改动印旧 Y 的实际片段；长改动直接印旧行。不能拿 X 规则串代替旧译。
    brief = (
        not detailed
        and candidates is not None
        and sum(
            len(f" {row['before'][a:b]}→{rule['new']}") for _, (a, b), _, rule in edits
        )
        <= len(f"- {row['before']}\n")
    )
    for x, (start, end), ids, rule in edits:
        refs = ",".join(str(i) for i in (ids or rule["origin"]) if i != "P")
        label = source(ids, rule)
        s = f"X{x + 1}/Y{start + 1}:{end} {label}" + (f"·{refs}" if refs else "")
        if candidates is not None:
            location = candidates[rule["section"], rule["old"]]
            # 增量中只给新版标当前行号，规则依据另按两版完整展开。
            s = (location.partition(" ")[0] if detailed else location) + " " + s
            if brief:
                s += f" {row['before'][start:end]}→{rule['new']}"
        if candidates is None or detailed:
            s += f" {rule['section']} {rule['old']}→{rule['new']} {rule['note']} 来源={','.join(rule['origin']) or '—'}"
        descriptions.append(s)
    lines = [f"L{row['line']} " + "；".join(descriptions)]
    if row["x"] != row["before"] and (not previous or previous[0]["x"] != row["x"]):
        lines.append(f"X {row['x']}")
    if (
        not brief
        and not restore
        and (not previous or previous[0]["before"] != row["before"])
    ):
        lines.append(f"- {row['before']}")
    if not previous or previous[0]["after"] != row["after"]:
        lines.append(f"+ {row['after']}")
    else:
        lines.append("终态同原版")
    if restore:
        lines.append(f"恢复 {row['before']}")
    original = japanese(row, page)
    if not previous or japanese(previous[0], previous[2]) != original:
        lines.append(f"JP {original}")
    return "\n".join(lines)


def grouped(header, entries):
    lines = [header]
    group = None
    for (path, _), body in sorted(entries.items()):
        if path != group:
            lines.append(f"\n## {path}")
            group = path
        lines.append(body)
    return "\n".join(lines).encode()


def annotate(entries, doc, current, sources, *, changed=None):
    for tip in doc.get("tips", []):
        path, n = key = tip["path"], tip["line"]
        if changed is not None and key not in changed:
            continue
        if key not in current:
            _, ys, jp = sources.lines(path)
            if key not in entries or entries[key].startswith("邻 "):
                entries[key] = (
                    f"L{n} 未改 {ys[n - 1]}\nJP {jp[n - 1] if jp else '无直读'}"
                )
        status = (
            "旧引仍在，需处理或 --retain"
            if tip["id"] in doc["retained"]
            else "旧引有变，核对是否解决"
        )
        entries[key] += (
            f"\n增量 {tip['id']}（{status}）{tip['quote']} / {tip['cite']}：{tip['issue']}"
        )
        if "new" in tip:
            source = (
                "首稿并入"
                if tip["id"] in doc.get("peer_added", [])
                else "未直接并入，须仲裁"
            )
            entries[key] += f"（{source}：{tip['quote']}→{tip['new']}）"


def delta(previous, current, sources, token, header, refs, doc):
    before = locations(previous)
    added = current.keys() - before.keys()
    removed = before.keys() - current.keys()
    changed = {k for k in before.keys() & current.keys() if before[k] != current[k]}
    header += f"\n对比 {token}：新增 {len(added)}、变动 {len(changed)}、撤销 {len(removed)} 行。"
    entries = neighborhood(added | removed | changed, current, sources)
    for key in added:
        entries[key] = "新增 " + entry(current[key], refs, detailed=True)
    for key in changed:
        entries[key] = (
            "原版 "
            + entry(before[key])
            + "\n变动 "
            + entry(current[key], refs, previous=before[key], detailed=True)
        )
    for key in removed:
        entries[key] = "撤销 " + entry(before[key], restore=True)
    if previous.get("tips") != doc.get("tips"):
        raise ValueError("增量复核材料变化，须全量审读")
    annotate(entries, doc, current, sources, changed=added | removed | changed)
    return grouped(header, entries)


def render(doc, sources, header, since, previous, refs):
    current = locations(doc)
    header += "\n省略 X 表示 X=旧 Y；列号从 1 起，Y 为旧译区间，含首尾。短改动印旧译→终态片段，+ 为整行终态。"
    for i, changes in doc["correct"].items():
        header += f"\n校正第 {i} 项：{changes}"
    entries = neighborhood(current.keys(), current, sources)
    entries.update((k, entry(v, refs)) for k, v in current.items())
    annotate(entries, doc, current, sources)
    reports = {"preview.md": grouped(header, entries)}
    if previous is not None:
        for field, label in (
            ("correct", "引文校正"),
            ("rejected", "不采"),
            ("replace", "取代旧规则"),
        ):
            if previous[field] != doc[field]:
                header += f"\n{label}有变动，原版：{previous[field]}"
        reports["delta.md"] = delta(
            previous, current, sources, since, header, refs, doc
        )
    return reports
