"""整轮终审：按原始落点归属，按文件和物理行共享对照与邻文。"""

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import jp_align
from agent_proofread.review import sha, source_id
from agent_proofread.verify_findings import strip_cn

ORIGINS = ("上报原位", "同题扩查", "主审补正", "合并修订", "未标来源")


def source(reported, rule):
    tags = rule["origin"]
    if "P" in tags:
        return "主审补正" if len(tags) == 1 else "合并修订"
    if reported:
        return "上报原位"
    return "同题扩查" if tags else "未标来源"


def snapshot(folder, token, identity):
    if not re.fullmatch("[0-9a-f]{64}", token):
        raise ValueError("对比基准须为已审预览的完整指纹")
    path = folder / "previews" / f"{token}.json"
    if not path.is_file() or sha(raw := path.read_bytes()) != token:
        raise ValueError("对比基准不存在或已变化")
    doc = json.loads(raw)
    if doc["identity"] != identity:
        raise ValueError("对比基准不属于本轮计划和回执")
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


def entry(item, candidates=None):
    row, edits, page = item
    descriptions = []
    for x, (start, end), ids, rule in edits:
        refs = ",".join(str(i) for i in (ids or rule["origin"]) if i != "P")
        label = source(ids, rule)
        s = f"X{x + 1}/Y{start + 1}:{end} {label}" + (f"·{refs}" if refs else "")
        if candidates is None:
            s += f" {rule['section']} {rule['old']}→{rule['new']} {rule['note']} 来源={','.join(rule['origin']) or '—'}"
        else:
            s = candidates[rule["section"], rule["old"]] + " " + s
        descriptions.append(s)
    lines = [f"L{row['line']} " + "；".join(descriptions)]
    if row["x"] != row["before"]:
        lines.append(f"X {row['x']}")
    lines.extend(
        (f"- {row['before']}", f"+ {row['after']}", f"JP {japanese(row, page)}")
    )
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


def delta(previous, current, sources, token, header):
    before = locations(previous)
    added = current.keys() - before.keys()
    removed = before.keys() - current.keys()
    changed = {k for k in before.keys() & current.keys() if before[k] != current[k]}
    header += f"\n对比 {token}：新增 {len(added)}、变动 {len(changed)}、撤销 {len(removed)} 行。"
    entries = neighborhood(added | removed | changed, current, sources)
    for key in added:
        entries[key] = "新增 " + entry(current[key])
    for key in changed:
        entries[key] = "原版 " + entry(before[key]) + "\n变动 " + entry(current[key])
    for key in removed:
        entries[key] = (
            "撤销 " + entry(before[key]) + "\n恢复 " + before[key][0]["before"]
        )
    return grouped(header, entries)


def render(doc, sources, header, since, previous):
    current = locations(doc)
    candidates = {}
    numbers = Counter()
    for rule in doc["rules"]:
        section = rule["section"]
        numbers[section] += 1
        candidates[section, rule["old"]] = f"{section}.tsv:{numbers[section] + 1}"
    header += "\n省略 X 表示 X=旧 Y；列号从 1 起，Y 为旧译区间，含首尾。"
    for i, changes in doc["correct"].items():
        header += f"\n校正第 {i} 项：{changes}"
    reports = {
        "preview.md": grouped(
            header, {k: entry(v, candidates) for k, v in current.items()}
        ),
        "context.md": grouped(
            "# 未改动的邻文，已变更的邻行见 preview.md 同文件相邻条目。",
            neighborhood(current.keys(), current, sources),
        ),
    }
    if previous is not None:
        for field, label in (
            ("correct", "引文校正"),
            ("rejected", "不采"),
            ("replace", "取代旧规则"),
        ):
            if previous[field] != doc[field]:
                header += f"\n{label}有变动，原版：{previous[field]}"
        reports["delta.md"] = delta(previous, current, sources, since, header)
    return reports
