"""分包扩查分工与协调者的逐组仲裁。分工不代表任何一包的译法优先。"""

import sqlite3
from collections import defaultdict
from contextlib import closing

from agent_proofread import scope
from agent_proofread.review import encode, reference, save


def claim(root, packet, plan, sources, scopes):
    words = scope.requested(scopes)
    visible = []
    for name in {name for span in plan["scopes"] for name, _, _ in span}:
        rel = f"{plan['vol']}/OEBPS/Text/{name}"
        xs, ys, _ = sources.lines(rel)
        for n, x in enumerate(xs, 1):
            if reference(rel, n) in packet.shown:
                visible.extend((x, ys[n - 1]))
    missing = [w for w in words if not any(w in s for s in visible)]
    if missing:
        raise ValueError(f"旧串不在本包展示位置：{missing}；查其他串请去掉 --claim")
    path = root / "topics.sqlite3"
    if path.resolve() != path or (root / "received.json").exists():
        raise ValueError("拒绝在外部或已收件的计划上登记扩查")
    # rowid 仅定首次登记顺序。事务只覆盖分工，不占用语料检索窗口。
    assigned = []
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS topics (word TEXT, packet TEXT, anchor TEXT, UNIQUE(word,packet,anchor))"
        )
        for word, anchors in words.items():
            db.executemany(
                "INSERT OR IGNORE INTO topics VALUES (?,?,?)",
                [(word, packet.name, a) for a in anchors or [""]],
            )
            (owner,) = db.execute(
                "SELECT packet FROM topics WHERE word=? ORDER BY rowid LIMIT 1", (word,)
            ).fetchone()
            if owner == packet.name:
                assigned.append([word, *anchors])
            print(
                f"「{word}」扩查包 {owner}；"
                + (
                    "逐处核实全库"
                    if owner == packet.name
                    else "本包仍独立裁决本地命中与异议，不重复扩查"
                )
            )
    return assigned


def shared(root):
    path = root / "topics.sqlite3"
    if not path.exists():
        return
    if path.resolve() != path:
        raise ValueError("扩查登记路径越界")
    topics = defaultdict(dict)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for word, packet, anchor in db.execute(
            "SELECT word,packet,anchor FROM topics ORDER BY rowid"
        ):
            topics[word].setdefault(packet, []).append(anchor)
    for word, owners in topics.items():
        if len(owners) > 1:
            print(
                f"共同题「{word}」扩查包 {next(iter(owners))}；核对各包锚点：{owners}"
            )


def evidence(parts, conflicts):
    """行号之外保留各稿依据；同一行参与多个实际交叠组时不重复展开。"""
    wanted = {ref for c in conflicts for ref in c.get("sources", [])}
    rows = defaultdict(list)
    for part in parts:
        for e in part.entries:
            ref = f"{part.name}:{e.line}"
            if ref in wanted:
                bound = part.controls.get("bounds", {}).get(e.old)
                rows[ref].append(
                    f"{e.origin}@{e.section} {e.anchor} {e.old}→{e.new} / {e.cite}；{e.reason}"
                    + (f" 定界={bound}" if bound else "")
                )
    groups = defaultdict(list)
    for c in conflicts:
        refs = c.get("sources", [])
        packets = tuple(sorted({ref.partition(":")[0] for ref in refs}))
        groups[c["kind"], packets].append(
            f"{c.get('location', c.get('key', ''))} {' '.join(refs)}"
        )
    for (kind, packets), items in groups.items():
        print(f"{kind} 包 {'/'.join(packets)}：" + "；".join(items))
    for ref, items in rows.items():
        print(f"{ref} " + "；".join(items))
    return rows


def changes(request, report, parts):
    """use 仅对无歧义的同键组复制选定稿，保留各包独立来源；交叠须显式改写。"""
    rows = request.get("rows", {})
    choices = request.get("use", [])
    controls = request.get("decisions", {})
    related = request.get("related", {})
    if (
        request.keys() - {"against", "use", "rows", "decisions", "related"}
        or not isinstance(rows, dict)
        or not isinstance(controls, dict)
        or not isinstance(choices, list)
        or not isinstance(related, dict)
        or not all(
            isinstance(reason, str) and reason.strip() for reason in related.values()
        )
    ):
        raise ValueError("返修须用 against、use 数组、rows 和 decisions 对象")
    by_name = {p.name: p for p in parts}
    affected = {
        s.partition(":")[0] for g in report["groups"] for s in g.get("sources", [])
    }
    replacements = defaultdict(dict)
    used = set()
    for ref in choices:
        groups = [
            g
            for g in report["groups"]
            if g["kind"].startswith("同键") and ref in g["sources"]
        ]
        if len(groups) != 1:
            raise ValueError(f"{ref} 不属于唯一同键组，改用 rows")
        (group,) = groups
        if used.intersection(group["sources"]) or rows.keys() & set(group["sources"]):
            raise ValueError(f"重复仲裁：{ref}")
        used.update(group["sources"])
        entries = {}
        for address in group["sources"]:
            name, _, number = address.partition(":")
            part = by_name[name]
            matches = [e for e in part.entries if e.line == int(number)]
            if (
                len(matches) != 1
                or matches[0].anchor.startswith("!")
                or [matches[0].section, matches[0].old] != group["key"]
            ):
                raise ValueError(f"{address} 非单条显式同键候选，改用 rows")
            entries[address] = matches[0]
        e = entries[ref]
        for address, target in entries.items():
            if target.anchor != e.anchor:
                raise ValueError(f"{address} 定位不同，改用 rows")
            if address != ref:
                source = target.origin + (e.anchor or "@" + e.section)
                name, _, number = address.partition(":")
                replacements[name][int(number)] = [
                    f"{source}\t{e.old}\t{e.new}\t{e.cite}\t{e.reason}"
                ]
    for ref, lines in rows.items():
        name, _, n = ref.partition(":")
        if (
            name not in by_name
            or not n.isascii()
            or not n.isdecimal()
            or n.startswith("0")
            or not 2 <= int(n) <= len(by_name[name].lines)
        ):
            raise ValueError(f"返修行号越界：{ref}")
        if not isinstance(lines, list) or any(
            not isinstance(s, str) or s.splitlines() != [s] for s in lines
        ):
            raise ValueError(f"{ref} 需要完整单行数组，删除用空数组")
        replacements[name][int(n)] = lines
    names = replacements.keys() | controls.keys()
    if not names or names - affected != related.keys() or not names <= by_name.keys():
        raise ValueError(
            f"须指定冲突组涉及的包，组外联动另在 related 逐包说明：{sorted(names - affected)}"
        )
    for name in sorted(names):
        part = by_name[name]
        raw = None
        if name in replacements:
            expanded = [
                s
                for n, row in enumerate(part.lines, 1)
                for s in replacements[name].get(n, [row])
            ]
            raw = ("\n".join(expanded) + "\n").encode()
        yield name, raw, encode(controls[name]) if name in controls else None


def publish(root, before, after, ticket, request, report):
    """全部包各自核验后才替换；联合再报冲突也保留原稿和仲裁路径。"""
    saved = {}
    history = root / f"repair-{ticket}.json"
    if history.exists():
        raise ValueError("重复应用同一冲突指纹")
    archive = {}
    try:
        for name, (seal, edits, decisions) in after.items():
            old, sheet, meta = before[name]
            archive[name] = {
                "seal": old,
                "edits": sheet.decode(),
                "decisions": meta.decode(),
                "new": seal,
            }
            for file, prior, updated in (
                ("edits.tsv", sheet, edits),
                ("decisions.json", meta, decisions),
                ("sealed.json", encode(old), encode(seal)),
            ):
                path = root / name / file
                if path.read_bytes() != prior or path.resolve() != path:
                    raise ValueError(f"返修期间交件漂移：{name}")
                if prior != updated:
                    save(path, updated)
                    saved[path] = prior
        save(
            history, encode({"report": report, "request": request, "packages": archive})
        )
    except BaseException:
        for path, raw in reversed(saved.items()):
            save(path, raw)
        raise
