"""阅读校对定位器：笔记关键词一次性输出三侧命中，供逐条判定与规则归属。

输入关键词清单（UTF-8 文本，一行一条；`#` 开头为注释行，空行忽略；
行内 TAB 分隔的后半为日文原文侧关键词，可省略）：

    数据数据
    细小随片	細かい破片

对每条关键词输出：

- X 侧全语料计数（按卷分组）——跨卷命中须逐处核实语义和替换效果，再决定规则归属；
- 目标卷 X 与 Y 的命中上下文（保留 xhtml 标签原文，供规则旧串逐字截取）；
- 日文原文侧命中上下文（剥 `<rt>` 注音、去标签、归并空白后搜索，
  原文卷目录按卷码与 index-X/EPUB/ 卷目录对应）。

用法：uv run python scripts/proofreading_locate.py S2_01 needles.txt
卷参数给卷目录全名或卷码（如 S2_01）均可；原文仓库默认 ../index-jp，用 --jp-root 覆盖。
"""

import argparse
import html
import re
import sys
from collections import Counter
from pathlib import Path
from typing import NamedTuple

import jp_align
from sync.epub_text import text_files
from tqdm import tqdm

ROOT = Path(__file__).parent.parent
CONTEXT_CHARS = 60


class Needle(NamedTuple):
    cn: str
    jp: str | None


def parse_needles(path: Path) -> list[Needle]:
    needles = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        cn, _, jp = line.partition("\t")
        needles.append(Needle(cn, jp.strip() or None))
    return needles


def resolve_vol(vol_arg: str, x_dir: Path) -> str:
    """卷参数支持全名或卷码（括号可省），须唯一匹配 index-X/EPUB/ 下卷目录。"""
    return jp_align.resolve_vol(vol_arg, x_dir)


def strip_jp(raw: str) -> str:
    """原文搜索预处理：剥 rt 注音、去标签、归并空白（index-jp AGENTS.md 要求的对照姿势）。"""
    t = re.sub(r"<rt>.*?</rt>", "", raw, flags=re.DOTALL)
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\s+", "", html.unescape(t))


def find_contexts(text: str, needle: str, width: int = CONTEXT_CHARS) -> list[str]:
    contexts = []
    start = 0
    while (i := text.find(needle, start)) >= 0:
        s, e = max(0, i - width), min(len(text), i + width)
        contexts.append(text[s:e].replace("\n", ""))
        start = i + 1
    return contexts


def corpus_counts(root: Path, needles: list[Needle]) -> dict[str, dict[str, int]]:
    """单遍扫描 root 下全语料，返回 {cn: {卷/文件: 次数}}（只保留有命中的条目）。"""
    counts: dict[str, dict[str, int]] = {n.cn: {} for n in needles}
    # 不含内嵌标记的完整 p 互不相交，一次提取后按原串查表；其余仍独立计数。
    para = re.compile(r"<p>[^<>]*</p>")
    paragraphs = {word for word in counts if para.fullmatch(word)}
    fragments = counts.keys() - paragraphs
    for f in tqdm(text_files(root), desc="scan"):
        text = f.read_text(encoding="utf-8")
        rel = f.relative_to(root).as_posix()
        if paragraphs:
            hits = Counter(p for p in para.findall(text) if p in paragraphs)
            for word, c in hits.items():
                counts[word][rel] = c
        for word in fragments:
            if c := text.count(word):
                counts[word][rel] = c
    return counts


def vol_contexts(root: Path, vol: str, needle: str) -> list[str]:
    hits = []
    vol_dir = root / vol
    if not vol_dir.is_dir():
        return hits
    for f in text_files(vol_dir):
        text = f.read_text(encoding="utf-8")
        hits += [
            f"{f.relative_to(vol_dir).as_posix()} :: {c}"
            for c in find_contexts(text, needle)
        ]
    return hits


def jp_contexts(jp_root: Path, vol: str, needle: str) -> list[str]:
    code = jp_align.vol_code(vol)
    matches = [
        d for d in jp_root.iterdir() if d.is_dir() and jp_align.vol_code(d.name) == code
    ]
    if not matches:
        return [f"(../index-jp 无 {code} 对应目录）"]
    hits = []
    for f in sorted(matches[0].rglob("*")):
        if f.suffix not in (".xhtml", ".html", ".htm"):
            continue
        text = strip_jp(f.read_text(encoding="utf-8"))
        hits += [f"{f.name} :: {c}" for c in find_contexts(text, needle)]
    return hits


def line_hits(root: Path, vol: str, needle: str) -> list[tuple[str, int, int]]:
    """逐行扫描目标卷，返回 [(文件名, 行号, 文件行数)]。"""
    hits = []
    for f in text_files(root / vol):
        if f.suffix != ".xhtml":
            continue
        lines = f.read_text(encoding="utf-8").splitlines()
        for n, ln in enumerate(lines, 1):
            if needle in ln:
                hits.append((f.name, n, len(lines)))
    return hits


def jp_direct(aligned: Path | None, vol: str, needle: str, x_dir: Path) -> list[str]:
    """行号直读（bw_aligned pass 卷）：所给语料侧命中行的同行号日文行。"""
    if aligned is None:
        return []
    out = []
    for name, lineno, count in line_hits(x_dir, vol, needle)[:5]:
        unit = jp_align.unit_code(name)
        if not unit:
            continue
        got = jp_align.jp_at(aligned, unit, lineno, count)
        if got:
            out.append(f"{unit} L{lineno} :: {got['jp'][:80]}")
    return out


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("vol", help="目标卷（index-X/EPUB/ 下卷目录全名或卷码，如 S2_01）")
    p.add_argument("needles", type=Path, help="关键词清单文件（UTF-8）")
    p.add_argument("--jp-root", type=Path, default=ROOT.parent / "index-jp")
    p.add_argument(
        "--side",
        choices=["both", "y"],
        default="both",
        help="both=计数与上下文含 X 侧（默认，供规则归属与旧串截取）；"
        "y=只给 Y 侧（agent 通读校对用：子代理证据侧是 Y+日文原文，"
        "X/Y 差异只会诱导误报）",
    )
    args = p.parse_args()

    needles = parse_needles(args.needles)
    if not needles:
        sys.exit(f"{args.needles}: 关键词清单为空")
    vol = resolve_vol(args.vol, ROOT / "index-X" / "EPUB")
    count_root = ROOT / "index-X" / "EPUB" if args.side == "both" else ROOT / "EPUB"
    counts = corpus_counts(count_root, needles)
    aligned = jp_align.aligned_vols(args.jp_root).get(jp_align.vol_code(vol))
    print("字面匹配：计数不重叠（替换次数），上下文含重叠（逐处核对）。")

    for n in needles:
        print(f"===== {n.cn}")
        per_file = counts[n.cn]
        total = sum(per_file.values())
        if args.side == "both":
            placement = (
                "分卷段"
                if total and {k.split("/")[0] for k in per_file} == {vol}
                else "_common.tsv"
            )
            print(f"  [计数] 全语料 {total} 次 -> {placement if total else '无命中'}")
        else:
            print(f"  [计数] Y 全语料 {total} 次")
        for k, c in per_file.items():
            print(f"         {k} x{c}")
        sides = (
            (("X", ROOT / "index-X" / "EPUB"), ("Y", ROOT / "EPUB"))
            if args.side == "both"
            else (("Y", ROOT / "EPUB"),)
        )
        for label, side_root in sides:
            for hit in vol_contexts(side_root, vol, n.cn):
                print(f"  [{label}] {hit}")
        for hit in jp_direct(aligned, vol, n.cn, count_root):
            print(f"  [JP直读] {hit}")
        if n.jp:
            for hit in jp_contexts(args.jp_root, vol, n.jp):
                print(f"  [JP] {hit}")


if __name__ == "__main__":
    main()
