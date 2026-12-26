"""主审输入：把一张编辑表或分卷候选读成同一批规则，保留实际编写位置。"""

import re
from pathlib import Path

import jp_align
from agent_proofread import apply_rules as ar
from agent_proofread import signals

HEADER = "来源\t旧\t新\t引文\t理由"


def read(folder, plan, choices, findings, *, sources=None):
    """短表以显式来源报采纳，不从建议或未拒绝编号推断。绝不回写另一种输入。"""
    sheet = folder / "edits.tsv"
    paths = sorted((folder / "candidates").glob("*.tsv"))
    tables = {}
    refs = {}
    if not sheet.exists():
        for path in paths:
            origins = {}
            rows = ar.parse_tsv(path, origins=origins)
            tables[path.stem] = rows, origins
            for n, (old, _, _) in enumerate(rows, 2):
                refs[path.stem, old] = f"{path.name}:{n}"
        return tables, refs

    if paths or choices["accept"] != [] or choices["reject"] != {}:
        raise ValueError("edits.tsv 不可与分卷候选或手填 accept/reject 混用")
    lines = sheet.read_text(encoding="utf-8-sig").splitlines()
    if not lines or lines[0] != HEADER:
        raise ValueError(f"edits.tsv:1 须为 {HEADER}")
    accepted = set()
    code = jp_align.vol_code(plan["vol"])
    if not code:
        raise ValueError("无法解析编辑表主卷码")
    drafts = None
    for n, line in enumerate(lines[1:], 2):
        where = f"edits.tsv:{n}"
        key, *fields = line.split("\t")
        if key.startswith("!") and not fields:
            if drafts is None:
                drafts = signals.scan(plan, sources).drafts
            unit, _, numbers = key.partition(":")
            for number in numbers.split(","):
                anchor = f"{unit}:{number}"
                if anchor not in drafts:
                    raise ValueError(f"{where} 无此预填位置或重复选取：{anchor}")
                rel, lineno, old, new, cite = drafts.pop(anchor)
                if f"{Path(rel).name}:{lineno}" in choices.get(
                    "locate", {}
                ) or old in choices.get("bounds", {}):
                    raise ValueError(f"{where} 错位或定界须改用显式候选：{anchor}")
                rows, origins = tables.setdefault(code, ([], {}))
                note = f"原文「{cite}」；{signals.REASON}"
                rows.append((old, new, note))
                origins[old] = "P"
                refs[code, old] = f"{where} {anchor} {note}"
                choices.setdefault("targets", {})[plan["vol"], old] = (rel, lineno)
            continue
        if re.fullmatch(r"-[1-9][0-9]*", key) and len(fields) == 1:
            if key[1:] in choices["reject"]:
                raise ValueError(f"{where} 重复不采：{key}")
            choices["reject"][key[1:]] = fields[0]
            continue
        if len(fields) != 4:
            raise ValueError(f"{where} 需要五列候选，或 -编号<TAB>不采理由")
        origin, sep, section = key.partition("@")
        if not sep:
            section = code
        if section != "_common" and jp_align.vol_code(section) != section:
            raise ValueError(f"{where} 目标须为卷码或 _common")
        ids = origin.split(",")
        for tag in ids:
            if tag == "P":
                continue
            if not re.fullmatch(r"[1-9][0-9]*", tag) or int(tag) > len(findings):
                raise ValueError(f"{where} 来源编号无效：{tag}")
            accepted.add(int(tag))
        old, new, cite, reason = fields
        if old == "=" or cite == "=":
            if len(ids) != 1 or origin == "P" or section != code:
                raise ValueError(f"{where} 仅本卷单个发现可用 = 取引文")
            item = findings[int(origin) - 1] | choices.get("correct", {}).get(
                origin, {}
            )
            if old == "=":
                old = item["quote"]
            if cite == "=":
                cite = item.get("jp_evidence")
                if not cite or "」「" in cite:
                    raise ValueError(f"{where} 请显式填写连续日文引文")
            if any("\t" in s or s.splitlines() != [s] for s in (old, cite) if s):
                raise ValueError(f"{where} 引文须为单行，不能含制表符")
        if not reason.strip() or (
            cite and not re.fullmatch(r"[^「」；]+(?:」「[^「」；]+)*", cite)
        ):
            raise ValueError(f"{where} 缺少理由或引文格式错误，多段用 」「 分隔")
        note = f"原文「{cite}」；{reason}" if cite else reason
        rows, origins = tables.setdefault(section, ([], {}))
        rows.append((old, new, note))
        origins[old] = origin
        refs[section, old] = where
    choices["accept"] = sorted(accepted)
    # 与分卷文件走相同的表序；表内严格保留编辑次序。
    return {k: tables[k] for k in sorted(tables, key=Path)}, refs
