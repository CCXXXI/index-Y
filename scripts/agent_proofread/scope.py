"""拟写前查 X 字面范围。只复用检索的文件定位，不代替正则守卫或管道回放。"""

import re
from collections import defaultdict
from functools import cache
from pathlib import Path

import jp_align
import proofreading_locate as locator
from agent_proofread import apply_rules as ar


def reference(rel, n):
    return f"{jp_align.unit_code(rel) or rel}:{n}"


def checked_path(root, rel):
    name = Path(rel)
    path = root / name
    if (
        name.anchor
        or ".." in name.parts
        or name.as_posix() != rel
        or not path.resolve().is_relative_to(root.resolve())
    ):
        raise ValueError("X 范围索引越界，请重新 collect")
    return path


def requested(scopes):
    words = defaultdict(dict)
    for old, *anchors in scopes:
        if any(not s.strip() or s.splitlines() != [s] for s in (old, *anchors)):
            raise ValueError("范围查询须用非空单行旧串和日文锚点")
        words[old].update(dict.fromkeys(anchors))
    return words


def covered(text, old, longer):
    """只关联真正包含该次 X 命中的字面区间；同行其它位置不能代为归因。"""
    spans = [m.span() for m in re.finditer(re.escape(old), text)]
    for word, labels in longer.items():
        if word not in text:
            continue
        ranges = [m.span() for m in re.finditer(re.escape(word), text)]
        columns = [
            str(a + 1)
            for a, b in spans
            if any(lo <= a and b <= hi for lo, hi in ranges)
        ]
        if columns:
            for label in labels:
                yield label + ("@列" + ",".join(columns) if len(spans) > 1 else "")


def describe(scopes, index, sources, root, stream):
    """已登记词只回命中文件；未登记旧串合并一遍补查。同行可含多个锚点。"""
    words = requested(scopes)
    places = set()
    files = index.get("x_files", {}).copy()
    missing = [locator.Needle(w, None) for w in words if w not in files]
    if missing:
        files.update(locator.corpus_counts(root, missing))

    @cache
    def rules(section):
        path = ar.RULES_DIR / f"{section}.tsv"
        if not path.is_file():
            return []
        return [
            (w, f"{path.name}:{i}")
            for i, (w, _, _) in enumerate(ar.parse_tsv(path), 2)
            if not w.startswith("#") and ar.is_literal(w)
        ]

    print(
        "# X 字面落点；同行含锚点不等于同译，未见不等于错译。长串只核对字面包含，不推断管道触发。",
        file=stream,
    )
    for old, anchors in words.items():
        if not anchors:
            anchors.update(
                {
                    jp: None
                    for jp, pairs in index.get("paired", {}).items()
                    if old in pairs
                }
            )
        groups = defaultdict(list)
        volumes = set()
        total = 0
        for rel in sorted(files[old]):
            checked_path(root, rel)
            vol = rel.partition("/")[0]
            volumes.add(vol)
            xs, ys, jp = sources.lines(rel)
            code = jp_align.vol_code(vol)
            longer = {w: [f"同查「{w}」"] for w in words if old != w and old in w}
            for section in (vol, "_common"):
                for w, label in rules(section):
                    if old in w:
                        longer.setdefault(w, []).append(label)
            hits = 0
            for n, x in enumerate(xs, 1):
                count = x.count(old)
                if not count:
                    continue
                hits += count
                places.add((rel, n))
                if not jp or not jp[n - 1]:
                    kind = (
                        "无原文豁免"
                        if code in sources.exempt and code not in sources.pages
                        else "无直读"
                    )
                elif anchors:
                    present = [word for word in anchors if word in jp[n - 1]]
                    kind = "同行含 " + "、".join(present) if present else "同行未见锚点"
                else:
                    kind = "有直读"
                if x != ys[n - 1]:
                    kind += "；同行 X≠Y"
                covers = list(covered(x, old, longer)) if longer else []
                if covers:
                    kind += "；字面覆盖 " + "、".join(covers)
                groups[kind].append(
                    reference(rel, n) + (f"×{count}" if count > 1 else "")
                )
            if hits != files[old][rel]:
                raise ValueError(f"{rel} X 落点与计数不符，请重新 collect")
            total += hits
        label = "；锚点 " + "、".join(anchors) if anchors else ""
        print(f"{old}：X {total} 处 / {len(volumes)} 卷{label}", file=stream)
        for kind, refs in groups.items():
            print(f"  {kind}：{'、'.join(refs)}", file=stream)
    return places
