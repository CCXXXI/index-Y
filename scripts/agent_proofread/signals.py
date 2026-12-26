"""通读校对的机械筛查提示：在基线全文上独立产出 signals.md（只提示、不裁决）。

供 collect 收齐回执后调用 generate(folder, plan, sources)。只写 folder/signals.md，
不改规则、不改计划、不改裁决，也不读取子代理 findings 或事后 preview 结果作输入。
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import jp_align

# 仅收与中文量词有稳定对应关系的单位；泛用「つ」一对多噪声大，不收。
UNIT_MAP = {
    "メートル": ("米",),
    "センチ": ("厘米", "公分"),
    "ミリ": ("毫米",),
    "パーセント": ("％", "%"),
    "％": ("％", "%"),
    "度": ("度",),
    "機": ("架", "机", "台"),
    "架": ("架",),
    "人": ("人", "名"),
    "名": ("名", "人"),
    "発": ("发", "枚", "颗"),
    "個": ("个", "枚", "颗", "只"),
    "台": ("台", "架"),
    "本": ("本", "支", "根"),
    "歳": ("岁",),
    "才": ("岁",),
    "時": ("点", "小时"),
    "分": ("分", "分钟"),
    "秒": ("秒",),
    "階": ("层", "楼"),
    "円": ("日元", "円", "元"),
    "ドル": ("美元",),
    "フィート": ("英尺",),
}
_DIGITS = str.maketrans("零〇一二两三四五六七八九", "001223456789")
_NUM = r"[0-9０-９零〇一二两三四五六七八九十百千万]"
# 数字位置须从词首起，不截取小数点或分隔符后的尾数。
_NUMBER = rf"(?<!{_NUM})(?<!{_NUM}[.．・,，点])({_NUM}+)"
_APPROX_JP_RE = re.compile(
    rf"{_NUMBER}({'|'.join(UNIT_MAP)})(?:ほど|ぐらい|の辺り)(?!は)"
)
_CN_NUM_RE = re.compile(_NUMBER)
_APPROX_CN_RE = re.compile(r"约|大概|左右|上下|余|差不多|大致|将近|前后|接近")
_REDUNDANCY_RE = re.compile(
    r"仿佛[^。！？，]{0,12}(?:就像|好像|如同|犹如)"
    r"|(?:就像|好像|如同|犹如)[^。！？，]{0,6}仿佛"
    r"|最大极限"
)
_CLOSERS = "』」）)】"
_MARKS = str.maketrans("！？", "!?")
_LABELS = {
    "approx": "约数漏标",
    "redundancy": "语义叠用",
    "exclaim_tail": "句末连叹压平",
}


@dataclass(frozen=True)
class Hit:
    kind: str
    start: int
    end: int
    detail: str


def _section_int(s: str) -> int | None:
    if s.isdecimal():
        return int(s) if len(s) <= 8 else None
    # 只处理常见整数量级；多位连写混用十百千、倒序单位等有歧义，宁可漏提示。
    if not re.fullmatch(r"(?:[1-9]?千)?(?:0?[1-9]?百)?(?:0?[1-9]?十)?(?:0?[1-9])?", s):
        return None
    total = 0
    for digit, unit in re.findall(r"([1-9]?)([千百十])", s):
        total += int(digit or 1) * {"千": 1000, "百": 100, "十": 10}[unit]
    return total + (int(s[-1]) if s and s[-1].isdecimal() else 0)


def cn_to_int(text: str) -> int | None:
    """用于比较的汉字数词与竖排数字；不改变证据和候选原串。"""
    upper, sep, lower = text.translate(_DIGITS).partition("万")
    if not upper:
        return None
    hi = _section_int(upper)
    if not sep or hi is None:
        return hi
    lo = _section_int(lower)
    return hi * 10000 + lo if lo is not None and lo < 10000 else None


def _approx_hits(y: str, jp: str) -> list[Hit]:
    out = []
    for m in _APPROX_JP_RE.finditer(jp):
        val = cn_to_int(m[1])
        if val is None:
            continue
        units = sorted(UNIT_MAP[m[2]], key=len, reverse=True)
        matches = []
        for cm in _CN_NUM_RE.finditer(y):
            # 中文「两三米」等相邻数词是概数，不按日文竖排数字解析。
            if (
                re.fullmatch("[一二两三四五六七八九]{2,}", cm[0])
                or cn_to_int(cm[0]) != val
            ):
                continue
            unit = next((u for u in units if y.startswith(u, cm.end())), None)
            if unit:
                matches.append((cm.start(), cm.end() + len(unit)))
        if any(_APPROX_CN_RE.search(y[max(0, a - 6) : b + 4]) for a, b in matches):
            continue
        for a, b in matches:
            out.append(Hit("approx", a, b, f"核对约数：{m[0]} → {y[a:b]}"))
    return out


def line_signals(y: str, jp: str | None) -> list[Hit]:
    """对单行剥标签文本做机械模式匹配；jp 为 None 时只做不依赖日文的模式。"""
    hits = [
        Hit("redundancy", m.start(), m.end(), f"疑似叠用「{m.group()}」")
        for m in _REDUNDANCY_RE.finditer(y)
    ]
    if jp:
        hits.extend(_approx_hits(y, jp))
        jt, yt = jp.rstrip(_CLOSERS), y.rstrip(_CLOSERS)
        if jt.endswith(("!!", "！！")) and yt.endswith("。"):
            idx = y.rfind("。")
            hits.append(Hit("exclaim_tail", idx, idx + 1, "JP 句末 !!，CN 句末为 。"))
    unique = {(h.kind, h.start, h.end): h for h in hits if h.end > h.start}
    return sorted(unique.values(), key=lambda h: (h.start, h.end, h.kind))


def generate(folder: Path, plan: dict, sources) -> Path:
    """只扫已冻结的正文主区间。正文不重复，问叹数量差集中列位置而不生成裁决。"""
    by_file = defaultdict(list)
    for scope in plan["scopes"]:
        for name, lo, hi in scope:
            by_file[name].append((lo, hi))
    counts = Counter()
    scanned = skipped = marked_lines = 0
    details, skipped_ranges, punctuation = [], [], []
    for name, ranges in by_file.items():
        _, ys, jp = sources.lines(f"{plan['vol']}/OEBPS/Text/{name}")
        size = sum(hi - lo + 1 for lo, hi in ranges)
        if not plan["paired"] or jp is None or len(jp) != len(ys):
            skipped += size
            skipped_ranges.append(
                f"{name}：" + "、".join(f"L{a}-L{b}" for a, b in ranges)
            )
            continue
        scanned += size
        markers = []
        for lo, hi in ranges:
            for n in range(lo, hi + 1):
                y = jp_align.strip_line(ys[n - 1])
                original = jp[n - 1]
                hits = line_signals(y, original)
                if hits:
                    details.extend(
                        [
                            f"{name}:{n} " + "；".join(h.detail for h in hits),
                            f"Y {y}",
                            f"JP {original}",
                        ]
                    )
                    counts.update(h.kind for h in hits)
                cn, ja = y.translate(_MARKS), original.translate(_MARKS)
                if cn and ja and any(cn.count(mark) != ja.count(mark) for mark in "!?"):
                    markers.append(str(n))
        if markers:
            marked_lines += len(markers)
            punctuation.append(
                f"{jp_align.unit_code(name) or name}:{','.join(markers)}"
            )
    lines = [
        "# 机械线索（不作裁决，须核对原文及邻文）",
        f"主区间共 {scanned + skipped} 行；可直读扫描 {scanned} 行，未对齐/无直读 {skipped} 行（{len(skipped_ranges)} 个文件）。",
        "、".join(f"{label} {counts[k]} 处" for k, label in _LABELS.items()),
        *details,
    ]
    if punctuation:
        lines += [
            f"## 问叹数量不同 {marked_lines} 行（整行计数，含上列线索；核对断句及对应台词，用 context 批量回读）",
            *punctuation,
        ]
    elif not details:
        lines.append("本轮无可报告机械提示。")
    if skipped_ranges:
        lines += ["## 未纳入机械扫描的范围（无行号直读）", *skipped_ranges]
    out = folder / "signals.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf8", newline="\n")
    return out
