"""主审输入：把一张编辑表或分卷候选读成同一批规则，保留实际编写位置。"""

import re
from dataclasses import dataclass
from pathlib import Path

import jp_align
from agent_proofread import apply_rules as ar
from agent_proofread import signals

HEADER = "来源\t旧\t新\t引文\t理由"


def show_index(raw, pattern=True, *, stream=None):
    """恢复物理行号；不展开简写，也不替代预览中的依据和实际落点。"""

    lines = raw.decode("utf-8-sig").splitlines()
    if pattern is not True:
        matches = [(n, s) for n, s in enumerate(lines, 1) if pattern.search(s)]
        print(f"# edits.tsv 匹配 {len(matches)} 行（当前原表）", file=stream)
        for n, s in matches:
            print(f"edits.tsv:{n} {s}", file=stream)
        return

    def brief(value):
        return value if len(value) <= 16 else value[:8] + "…" + value[-7:]

    print("# edits.tsv 行号 来源 旧→新（节选）", file=stream)
    for n, line in enumerate(lines[1:], 2):
        key, *fields = line.split("\t")
        if len(fields) == 4:
            print(n, key, f"{brief(fields[0])}→{brief(fields[1])}", file=stream)
        else:
            print(n, key, file=stream)


def row_errors(rows, parse):
    for row in rows:
        try:
            parse(*row)
        except ValueError as exc:
            yield str(exc)


def check_rows(rows, parse):
    if errors := list(row_errors(rows, parse)):
        raise ValueError("\n".join(errors))


def revise(raw, changes):
    """所有坐标均取原表；先处理单格，最后一次拼接，未改行逐字保留。"""
    columns = {"source": 0, "old": 1, "new": 2, "cite": 3, "reason": 4}
    lines = raw.decode().splitlines(keepends=True)
    seen = {}
    replacements = {}

    def change(number, field, value):
        if number == "append" and field == "row":
            index = len(lines)
        elif re.fullmatch(r"[1-9][0-9]*", number) and 2 <= int(number) <= len(lines):
            index = int(number) - 1
        else:
            raise ValueError(f"edits.tsv 行号无效：{number}")
        where = f"edits.tsv:{number}"
        used = seen.setdefault(number, set())
        if used and (field == "row" or "row" in used):
            raise ValueError(f"{where} 整行替换不能重复或与字段修改混用")
        if field == "row":
            if not isinstance(value, list) or (not value and number == "append"):
                raise ValueError(f"{where} 整行须用字符串数组，追加不得为空")
            if any(not isinstance(s, str) or s.splitlines() != [s] for s in value):
                raise ValueError(f"{where} 数组须为单行非空字符串，不得含换行")
            used.add(field)
            replacements[index] = value
            return
        line = lines[index]
        body = line.splitlines()[0]
        cells = body.split("\t")
        if len(cells) != 5 or cells[0].startswith(("!", "?", "-")):
            raise ValueError(f"{where} 不是五列候选")
        if field not in columns or field in used:
            raise ValueError(f"{where} 未知或重复字段：{field}")
        if "\t" in value or (value and value.splitlines() != [value]):
            raise ValueError(f"{where} 字段不能含换行或制表符")
        used.add(field)
        cells[columns[field]] = value
        lines[index] = "\t".join(cells) + line[len(body) :]

    check_rows(changes, change)
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    tail = replacements.pop(len(lines), [])
    for index, rows in replacements.items():
        lines[index] = "".join(s + newline for s in rows)
    result = "".join(lines)
    if tail:
        if result and not result.endswith(("\n", "\r")):
            result += newline
        result += "".join(s + newline for s in tail)
    return result.encode()


def retry_locations(raw, changes, error):
    """局检报拟写表行号；仅对报错行给出重试所需的原表坐标。"""
    sizes = {n: len(rows) for n, field, rows in changes if field == "row"}
    if not sizes:
        return
    wanted = {int(n) for n in re.findall(r"edits\.tsv:(\d+)", str(error))}
    end = len(raw.decode().splitlines()) + 1
    target = 2
    for n in range(2, end + 1):
        key = "append" if n == end else str(n)
        count = sizes.get(key, 0 if n == end else 1)
        for i in range(1, count + 1):
            if target in wanted:
                source = (
                    f"--splice {key} 第 {i} 行"
                    if key in sizes
                    else f"原表 edits.tsv:{n}"
                )
                yield f"拟写表 edits.tsv:{target} ← {source}"
            target += 1


def position(plan, address, where):
    """只接受本卷实际主区间内的单个位置，保留单元号的前导零。"""
    unit, _, number = address.partition(":")
    code = jp_align.vol_code(plan["vol"])
    names = {
        name
        for scope in plan["scopes"]
        for name, _, _ in scope
        if jp_align.unit_code(name) == f"{code}-{unit}"
    }
    if len(names) != 1 or not re.fullmatch(r"[1-9][0-9]*", number):
        raise ValueError(f"{where} 本卷位置无效或不唯一：{address}")
    [name] = names
    n = int(number)
    if not any(
        f == name and lo <= n <= hi for scope in plan["scopes"] for f, lo, hi in scope
    ):
        raise ValueError(f"{where} 超出主区间：{address}")
    return f"{plan['vol']}/OEBPS/Text/{name}", n


def unique(text, part, where):
    start = text.find(part)
    if not part or start < 0 or start != text.rfind(part):
        raise ValueError(f"{where} 片段为空、缺失或不唯一：{part}")
    return start


def excerpt(text, field, where):
    if not field.startswith("="):
        return field
    if field == "=":
        return text
    left, sep, right = field[1:].partition("|")
    if not sep or "|" in right or not (left or right):
        raise ValueError(f"{where} 片段须为 =首锚|尾锚")
    start = unique(text, left, where) if left else 0
    stop = unique(text, right, where) if right else len(text)
    if start + len(left) > stop:
        raise ValueError(f"{where} 两锚倒置或交叠")
    return text[start : stop + len(right)]


def expand(plan, choices, sources, address, fields, where):
    rel, n = position(plan, address, where)
    xs, ys, jp = sources.lines(rel)
    para = re.fullmatch(r"<p>([^<>\t]+)</p>", xs[n - 1])
    if (
        not plan["paired"]
        or not jp
        or not jp[n - 1]
        or not para
        or xs[n - 1] != ys[n - 1]
        or f"{Path(rel).name}:{n}" in choices.get("locate", {})
    ):
        diff = f"\nX {xs[n - 1]}\nY {ys[n - 1]}" if xs[n - 1] != ys[n - 1] else ""
        raise ValueError(
            f"{where} {address} 须为 X=Y、有同行直读的纯文本段，其他情况用显式候选{diff}"
        )
    original = jp[n - 1]
    if original.startswith("「") and original.endswith("」"):
        original = original[1:-1]
    old, new, cite, reason = fields
    old = excerpt(para[1], old, where)
    unique(para[1], old, where)
    if not ar.is_literal(old) or old in choices.get("bounds", {}):
        raise ValueError(f"{where} 正则或定界须用显式候选")
    if new.startswith("~"):
        before, sep, after = new[1:].partition("|")
        if not sep or "|" in after:
            raise ValueError(f"{where} 局部替换须为 ~原片段|新片段")
        unique(old, before, where)
        new = old.replace(before, after, 1)
    cite = excerpt(original, cite, where)
    if not cite or "\t" in cite or "」「" in cite or cite not in original:
        raise ValueError(f"{where} 日文依据须为对应行的连续片段")
    choices.setdefault("targets", {})[plan["vol"], old] = (rel, n)
    return old, new, cite, reason


@dataclass(frozen=True)
class Entry:
    """一条展开后的候选，保留编辑物理行；同一行可逐个展开多个 ! 位置。"""

    line: int
    section: str
    origin: str
    old: str
    new: str
    cite: str
    reason: str
    anchor: str = ""

    @property
    def note(self):
        return f"原文「{self.cite}」；{self.reason}" if self.cite else self.reason


def add_ref(refs, key, label):
    # 同段同旧串共用一组 X 命中，诊断必须保留每个实际编写位置。
    refs[key] = f"{refs[key]}、{label}" if key in refs else label


def tables_for(entries):
    tables, refs = {}, {}
    for e in entries:
        rows, origins = tables.setdefault(e.section, ([], {}))
        rows.append((e.old, e.new, e.note))
        origins[e.old] = e.origin
        where = f"edits.tsv:{e.line}"
        add_ref(
            refs,
            (e.section, e.old),
            f"{where} {e.anchor} {e.note}" if e.anchor else where,
        )
    # 与分卷文件走相同的表序；表内严格保留编辑次序。
    return {k: tables[k] for k in sorted(tables, key=Path)}, refs


def read(folder, plan, choices, findings, *, sources=None, edited=None):
    """短表以显式来源报采纳，不从建议或未拒绝编号推断。绝不回写另一种输入。"""
    sheet = folder / "edits.tsv"
    paths = sorted((folder / "candidates").glob("*.tsv"))
    tables = {}
    refs = {}
    if edited is None and not sheet.exists():
        for path in paths:
            origins = {}
            rows = ar.parse_tsv(path, origins=origins)
            tables[path.stem] = rows, origins
            for n, (old, _, _) in enumerate(rows, 2):
                add_ref(refs, (path.stem, old), f"{path.name}:{n}")
        return tables, refs

    if paths or choices["accept"] != [] or choices["reject"] != {}:
        raise ValueError("edits.tsv 不可与分卷候选或手填 accept/reject 混用")
    raw = sheet.read_bytes() if edited is None else edited
    return tables_for(entries(raw, plan, choices, findings, sources))


class InvalidRows(ValueError):
    """已展开项仅供失败时补查冲突，不作为解析成功的返回值。"""

    def __init__(self, errors, parsed):
        super().__init__("\n".join(errors))
        self.parsed = parsed


def entries(raw, plan, choices, findings, sources, *, prefill=None):
    result = []
    lines = raw.decode("utf-8-sig").splitlines()
    if not lines or lines[0] != HEADER:
        raise ValueError(f"edits.tsv:1 须为 {HEADER}")
    accepted = set()
    code = jp_align.vol_code(plan["vol"])
    if not code:
        raise ValueError("无法解析编辑表主卷码")
    drafts = None
    choices["prefilled"] = 0

    def parse(n, line):
        nonlocal drafts
        where = f"edits.tsv:{n}"
        key, *fields = line.split("\t")
        if key.startswith("?"):
            if len(fields) != 1 or not fields[0].strip():
                raise ValueError(f"{where} 待查位置须附说明")
            rel, number = position(plan, key[1:], where)
            choices.setdefault("pending", []).append((rel, number, fields[0]))
            return
        if key.startswith("!") and not fields:
            if drafts is None:
                drafts = (
                    signals.scan(plan, sources).drafts
                    if prefill is None
                    else prefill.copy()
                )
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
                result.append(
                    Entry(n, code, "P", old, new, cite, signals.REASON, anchor)
                )
                choices["prefilled"] += 1
                choices.setdefault("targets", {})[plan["vol"], old] = (rel, lineno)
            return
        if re.fullmatch(r"-[1-9][0-9]*", key) and len(fields) == 1:
            if key[1:] in choices["reject"]:
                raise ValueError(f"{where} 重复不采：{key}")
            choices["reject"][key[1:]] = fields[0]
            return
        if len(fields) != 4:
            raise ValueError(f"{where} 需要五列候选，或 -编号<TAB>不采理由")
        origin, sep, section = key.partition("@")
        address = section if ":" in section else None
        if not sep or address:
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
        if address:
            old, new, cite, reason = expand(
                plan, choices, sources, address, fields, where
            )
        elif old == "=" or cite == "=":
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
        if old == new:
            raise ValueError(
                f"{where} old==new: {old[:40]}；不采写 -编号，补查不改则不写"
            )
        result.append(
            Entry(
                n,
                section,
                origin,
                old,
                new,
                cite,
                reason,
                f"@{address}" if address else "",
            )
        )

    if errors := list(row_errors(enumerate(lines[1:], 2), parse)):
        raise InvalidRows(errors, result)
    choices["accept"] = sorted(accepted)
    return result
