"""把预查者给出的首版片段替换定位到整卷表。只拟稿，不选稿。"""

import json
import re
from collections import Counter, defaultdict
from itertools import combinations
from xml.etree import ElementTree

import jp_align
import proofreading_locate as locator
from agent_proofread import apply_rules as ar
from agent_proofread import reports, review, sheet


def text_position(line, fragment, where):
    """只改段落的直接正文；相邻 ruby 不妨碍定位，不在注音、属性或标记内改字。"""
    start = sheet.unique(line, fragment, where)
    try:
        p = ElementTree.fromstring(line)
    except ElementTree.ParseError as exc:
        raise ValueError("非完整段落") from exc
    if (
        p.tag != "p"
        or "&" in line
        or not any(
            fragment in (text or "") for text in [p.text, *(child.tail for child in p)]
        )
    ):
        raise ValueError("非段落直接正文或含实体")
    return start


def target(issue, current, entries, counts, bounds, sources):
    """命中记录是旧 Y 坐标，预查引的是归并终态。先把命中投射到同一坐标系。"""
    path, n = key = issue["path"], issue["line"]
    code = jp_align.vol_code(path)
    quote, new, cite = issue["quote"], issue["new"], issue["cite"]
    if key in current:
        row, hits, page = current[key]
        x, before, final = row["x"], row["before"], row["after"]
        jp = None if page else row["jp"]
    else:
        xs, ys, original = sources.lines(path)
        x, before, final = xs[n - 1], ys[n - 1], ys[n - 1]
        jp = original[n - 1] if original else None
        hits = []
    if (
        not code
        or not jp
        or cite not in jp
        or cite.startswith("=")
        or re.search("[「」；]", cite)
        or not sources.contains(code, cite)
    ):
        raise ValueError("须有可入表的同行、同页连续引文")
    if re.search(r"[<>&\\]", new + quote) or new.startswith("~") or new == quote:
        raise ValueError("须为不同的纯文本实值")
    start = text_position(final, quote, issue["id"])
    end = start + len(quote)
    shift = 0
    for _, (a, b), _, rule in hits:
        lo = a + shift
        hi = lo + len(rule["new"])
        if end <= lo:
            break
        if start >= hi:
            shift += hi - lo - (b - a)
            continue
        if start < lo or end > hi:
            raise ValueError("跨候选边界")
        k = rule["section"], rule["old"]
        entry = entries[k]
        if (
            entry.section != code
            or counts[k] != 1
            or entry.anchor.startswith("!")
            or entry.old in bounds
            or not ar.is_literal(entry.old)
        ):
            raise ValueError("通用、多命中、预填或定界候选")
        if entry.new != final[lo:hi] or entry.new != rule["new"]:
            raise ValueError("首版与编辑表不符")
        if re.search("[<>&]", entry.old + entry.new + before[a:b]):
            raise ValueError("候选含标记或实体")
        value = final[lo:start] + new + final[end:hi]
        if value in (entry.old, before[a:b]) or value.startswith("~"):
            raise ValueError("撤销或简写须重拟")
        return start, {
            "line": entry.line,
            "section": code,
            "old": entry.old,
            "new": value,
        }

    # 同行另有候选也可新增，但独立旧串必须确实还在相应的旧 Y 位置及 X 原行。
    if (
        not ar.is_literal(quote)
        or quote.startswith(("#", "="))
        or quote in bounds
        or (code, quote) in entries
        or text_position(before, quote, issue["id"]) != start - shift
    ):
        raise ValueError("须另拟旧串或定界")
    text_position(x, quote, issue["id"])
    return start, {"section": code, "old": quote, "new": new}


def assess(folder, plan, sources, doc, issues):
    """一次核实整轮草稿，不能直接采用的仍保留原意见。冲突只提示，不选胜者。"""
    proposed = [t for t in issues if "new" in t]
    if not proposed:
        return
    choices = json.loads((folder / "decisions.json").read_bytes())
    entries = sheet.entries(
        (folder / "edits.tsv").read_bytes(),
        plan,
        choices,
        json.loads((folder / "findings.json").read_bytes()),
        sources,
    )
    index = {(e.section, e.old): e for e in entries}
    current = reports.locations(doc)
    counts = Counter(
        (r["section"], r["old"])
        for _, hits, _ in current.values()
        for _, _, _, r in hits
    )
    additions = []
    positions = {}
    for t in proposed:
        try:
            pos, edit = target(
                t, current, index, counts, choices.get("bounds", {}), sources
            )
        except ValueError as exc:
            t["blocked"] = str(exc)
            continue
        t["edit"] = edit
        positions[t["id"]] = pos
        if "line" not in edit:
            additions.append(t)
    if additions:
        files = locator.corpus_counts(
            review.X, [locator.Needle(t["quote"], None) for t in additions]
        )
        for t in additions:
            if files[t["quote"]] != {t["path"]: 1}:
                del t["edit"]
                t["blocked"] = "新增旧串在全库 X 不是唯一命中"

    by_place = defaultdict(list)
    for t in proposed:
        if "edit" in t:
            key = t["path"], t["line"]
            pos = positions[t["id"]]
            by_place[key].append((pos, pos + len(t["quote"]), t))
    for group in by_place.values():
        for (a, b, left), (c, d, right) in combinations(group, 2):
            line = left["edit"].get("line")
            if (a < d and c < b) or (line and line == right["edit"].get("line")):
                left.setdefault("conflicts", []).append(right["id"])
                right.setdefault("conflicts", []).append(left["id"])


def select(folder, sources, doc, issues, ids):
    """不按命令行排列改变规则序；另从首版终态独立合成预期整行，供双模拟后对拍。"""
    selected = set(ids)
    if not selected or len(selected) != len(ids):
        raise ValueError("预查草稿编号为空或重复")
    if bad := selected - {t["id"] for t in issues if "edit" in t}:
        raise ValueError(f"预查编号无可选草稿：{sorted(bad)}")
    changes, additions = [], []
    expected = {(r["path"], r["line"]): r["after"] for r in doc["rows"]}
    replacements = defaultdict(list)
    for t in issues:
        if t["id"] not in selected:
            continue
        if conflict := selected.intersection(t.get("conflicts", [])):
            raise ValueError(f"预查草稿冲突：{t['id']} 与 {sorted(conflict)}")
        edit = t["edit"]
        if "line" in edit:
            for field, value in (
                ("new", edit["new"]),
                ("cite", t["cite"]),
                ("reason", t["issue"]),
            ):
                changes.append((str(edit["line"]), field, value))
        else:
            additions.append(
                "\t".join(
                    (
                        "P@" + edit["section"],
                        edit["old"],
                        edit["new"],
                        t["cite"],
                        t["issue"],
                    )
                )
            )
        key = t["path"], t["line"]
        if key not in expected:
            expected[key] = sources.lines(key[0])[1][key[1] - 1]
        pos = sheet.unique(expected[key], t["quote"], t["id"])
        replacements[key].append((pos, pos + len(t["quote"]), t["new"]))
    for key, edits in replacements.items():
        for a, b, new in sorted(edits, reverse=True):
            expected[key] = expected[key][:a] + new + expected[key][b:]
    raw = sheet.revise((folder / "edits.tsv").read_bytes(), changes)
    if additions:
        raw += ("\n".join(additions) + "\n").encode()
    return raw, expected
