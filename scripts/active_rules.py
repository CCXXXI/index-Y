"""报告指定范围内当前生效的 x2y 规则及其首次生效点。

失活规则保留在 rules/ 中不删除（见 .agents/skills/sync-triage/SKILL.md「规则
生命周期」），因此 rules/ 不再等同于「当前生效的规则清单」；向上游反馈某卷/某章
的修订时用本脚本实测。

「生效」定义：把该规则从管道（分卷段先于通用段，段内自上而下）中移除后，
范围内某文本文件的最终输出发生改变；仅命中但被后续规则再收敛的不算生效。
首次生效点取单独跳过该次改写会改变终态的首处；仅联合生效时不报单一行号。
扫描对象为工作区 index-X/EPUB 中的 .xhtml/.opf/.ncx（与 x2y.py 的 TEXT_EXT 一致）。
"""

import argparse
import io
import sys
from collections.abc import Container, Iterator
from pathlib import Path

import colorama
import regex as re
from colorama import Fore, Style
from sync.epub_text import text_files
from sync.x2y import load_rule_records
from tqdm import tqdm

ROOT = Path(__file__).parent.parent
X_DIR = ROOT / "index-X" / "EPUB"


def pick_volume(arg: str) -> str:
    vols = sorted(p.name for p in X_DIR.iterdir() if p.is_dir())
    if arg in vols:
        return arg
    hits = [v for v in vols if arg in v]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        sys.exit(f"index-X/EPUB/ 下没有匹配「{arg}」的卷目录")
    sys.exit(f"「{arg}」匹配到多个卷目录：\n" + "\n".join(hits))


def pick_files(vol: str, chap: str | None) -> list[Path]:
    base = X_DIR / vol
    files = text_files(base)
    if chap is None:
        return files
    hits = [p for p in files if chap in p.relative_to(base).as_posix()]
    if not hits:
        sys.exit(f"{vol} 内没有匹配「{chap}」的文本文件")
    return hits


def trace_pos(original: str, seq: list[dict], i: int, pos: int) -> int | None:
    """把 pos（规则 i 应用前文本中的位置）回溯到 original 中的位置。
    位置落入前置规则改写的区间（文本是前置规则的产物）时返回 None。"""
    history = []
    text = original
    for r in seq[:i]:
        spans = []

        def repl(m_, _spans=spans, _new=r["new"]):
            _spans.append((m_.start(), m_.end(), len(m_.expand(_new))))
            return m_.expand(_new)

        text = re.sub(r["old"], repl, text)
        history.append(spans)
    for spans in reversed(history):
        shift = 0
        for s, e, nlen in spans:
            ns = s + shift  # 该替换区间在替换后文本中的起点
            if pos < ns:
                pos -= shift
                break
            if pos < ns + nlen:
                return None
            shift += nlen - (e - s)
        else:
            pos -= shift
    return pos


def first_point(
    vol: str, fidx: int, path: Path, original: str, pre: str, m, seq: list[dict], i: int
) -> dict:
    """定位首个匹配：回溯到 X 原文位置；匹配文本本身是前置规则的产物时
    （落入被前置规则改写的区间），退化为规则应用时文本中的位置并加注。"""
    rel = path.relative_to(X_DIR / vol).as_posix()
    matched = m.group(0)
    s = trace_pos(original, seq, i, m.start())
    if s is None or original[s : s + len(matched)] != matched:
        base, s, note = pre, m.start(), "（位置为规则应用时文本，已被前置规则改写）"
    else:
        base, note = original, ""
    e = s + len(matched)
    line = base.count("\n", 0, s) + 1
    w = 30
    a, b = max(0, s - w), min(len(base), e + w)
    snip = re.sub(
        r"\s+",
        " ",
        f"{base[a:s]}{Fore.RED}{Style.BRIGHT}{matched}{Style.RESET_ALL}{base[e:b]}",
    )
    return {
        "fidx": fidx,
        "rel": rel,
        "line": line,
        "snip": "…" + snip.strip() + "…",
        "note": note,
    }


def volume_rules(vol: str, rules: list[dict]) -> list[dict]:
    """按 x2y.fixed 的顺序选取记录，保留各条规则的来源身份。"""
    return [r for section in (vol, "*") for r in rules if r["section"] == section]


def render(text: str, rules: list[dict]) -> str:
    for rule in rules:
        text = re.sub(rule["old"], rule["new"], text)
    return text


def active_inputs(
    original: str, seq: list[dict], known: Container[int] = ()
) -> Iterator[tuple[int, str]]:
    """返回本文件中影响终态的规则下标和应用前文本。已知生效的规则仍参与渲染。"""
    content = original
    pending = {}
    for i, rule in enumerate(seq):
        out = re.sub(rule["old"], rule["new"], content)
        if out != content and i not in known:
            pending[i] = content
        content = out
    for i, pre in pending.items():
        if render(pre, seq[i + 1 :]) != content:
            yield i, pre


def changed_matches(rule: dict, pre: str):
    """只计入真正改写文本的匹配，排除正则分支中的原样替换。"""
    for match in re.finditer(rule["old"], pre):
        if match.expand(rule["new"]) != match.group(0):
            yield match


def first_effect(pre: str, seq: list[dict], i: int):
    """调用方已确认整条规则生效，只有多次改写才需要逐处回放。"""
    rule = seq[i]
    matches = list(changed_matches(rule, pre))
    if len(matches) == 1:
        return matches[0]
    full = render(pre, seq[i:])
    for match in matches:

        def skip(m, target=match):
            return m.group() if m.span() == target.span() else m.expand(rule["new"])

        without = re.sub(rule["old"], skip, pre)
        if render(without, seq[i + 1 :]) != full:
            return match
    return None


def scan(vol: str, files: list[Path], seq: list[dict]) -> dict:
    """逐文件跑完整管道，返回 {seq 下标: 首次生效点}（仅生效规则）。"""
    active = {}
    for fidx, path in enumerate(tqdm(files, "scan")):
        original = path.read_text(encoding="utf-8")
        for i, pre in active_inputs(original, seq, active):
            match = first_effect(pre, seq, i)
            if match is not None:
                active[i] = first_point(vol, fidx, path, original, pre, match, seq, i)
            else:
                active[i] = {
                    "fidx": fidx,
                    "rel": path.relative_to(X_DIR / vol).as_posix(),
                    "line": None,
                    "note": "（多处联合生效，无法归于单处）",
                }
    return active


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    colorama.init()
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "volume", metavar="卷", help="index-X/EPUB/ 下卷目录名或其唯一子串（如 S4_01）"
    )
    parser.add_argument(
        "chapter",
        metavar="章节",
        nargs="?",
        help="卷内文本文件相对路径的子串（如 Chapter1 或 "
        "S4_01-04）；匹配到多个文件时全部纳入范围",
    )
    args = parser.parse_args()
    vol = pick_volume(args.volume)
    files = pick_files(vol, args.chapter)
    rules = load_rule_records()
    seq = volume_rules(vol, rules)
    active = scan(vol, files, seq)

    head = f"范围：index-X/EPUB/{vol}"
    if args.chapter is not None:
        head += f" 内匹配「{args.chapter}」的 {len(files)} 个文本文件"
    else:
        head += f"（{len(files)} 个文本文件）"
    print(f"{Style.BRIGHT}{head}{Style.RESET_ALL}")
    if not active:
        print("范围内无生效规则。")
        return 0
    ordered = sorted(
        active, key=lambda i: (active[i]["fidx"], active[i]["line"] or 0, i)
    )
    n_vol = sum(1 for i in ordered if seq[i]["section"] == vol)
    print(
        f"{Style.BRIGHT}"
        f"生效规则 {len(ordered)} 条"
        f"（分卷段 {n_vol} · 通用段 {len(ordered) - n_vol}），"
        f"按首次生效点排序：{Style.RESET_ALL}\n"
    )
    for i in ordered:
        r, p = seq[i], active[i]
        sec, sec_color = (
            ("分卷", Fore.CYAN) if r["section"] == vol else ("通用", Fore.MAGENTA)
        )
        new = r["new"] if r["new"] else "（删除）"
        print(
            f"{sec_color}[{sec}:{r['lineno']}]{Style.RESET_ALL} "
            f"{Fore.RED}{r['old']}{Style.RESET_ALL} -> "
            f"{Fore.GREEN}{new}{Style.RESET_ALL}"
        )
        if r["note"]:
            print(f"  注释：{r['note']}")
        location = p["rel"] + (f":{p['line']}" if p["line"] is not None else "")
        print(
            f"  首次生效 {Fore.CYAN}{location}{Style.RESET_ALL}"
            f"{Fore.YELLOW}{p['note']}{Style.RESET_ALL}"
        )
        if "snip" in p:
            print(f"  {p['snip']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
