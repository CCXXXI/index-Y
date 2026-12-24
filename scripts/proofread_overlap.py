"""X/Y 双校重合度分析：本项目校对提交 vs 上游通校提交，逐处比对。

用途：上游（index-X）对某卷做完全卷通校后，评估本项目已落地规则与上游改动
的重合度，找出上游漏修（可反馈）与双方一致（互证）的发现。

用法：
    uv run python scripts/proofread_overlap.py S1_01 \
        --y-commit c2bf7be0 \
        --x-commits 57c1f162 610f96a7 68aba2b5 012d8a4f

输出：Y 侧每处修订一行——行级匹配（上游通校是否改了同一行）+ 跨度比对
（上游改动是否覆盖对应位置的 Y 旧跨度）+ 当前 X 语料存亡确认。等价/重写/漏修的最终
裁决需人工读表（新旧跨度并列印出）。

口径说明：
- 改动单位 = diff 行对（x2y 规则为纯行内替换，上游通校亦按行统计规模）。
- 行级匹配：同文件内上游改动行与 Y 改动行归一化相似度 ≥0.9。
- 纯插入无旧跨度；行或位置不能唯一投影时单列待核，不计作跨度重合。
"""

import argparse
import re
import subprocess
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
X_REPO = REPO_ROOT / "index-X"
Y_REPO = REPO_ROOT

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def norm(text: str) -> str:
    """剥标签、并空白，供跨仓库/跨规则层的文本比对。"""
    return WS_RE.sub("", TAG_RE.sub("", text))


def git(repo: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr[:500]}")
    return r.stdout


@dataclass
class Pair:
    file: str  #  basename，如 S1_01-02_Chapter1.xhtml
    old: str
    new: str


def extract_pairs(repo: Path, commit: str, vol_code: str) -> list[Pair]:
    """提取单个提交中该卷正文 xhtml 的改动行对（--unified=0，按序配对）。"""
    out = git(
        repo,
        "show",
        commit,
        "--format=",
        "--unified=0",
        "--src-prefix=a/",
        "--dst-prefix=b/",
    )
    pairs: list[Pair] = []
    cur: str | None = None
    previous = ""
    in_hunk = False
    minus: list[str] = []
    plus: list[str] = []

    def flush() -> None:
        assert cur is not None  # 调用点均以 cur 非空为条件
        for i in range(max(len(minus), len(plus))):
            o = minus[i] if i < len(minus) else ""
            n = plus[i] if i < len(plus) else ""
            pairs.append(Pair(cur, o, n))

    for line in out.splitlines():
        if line.startswith(("diff --git ", "@@")):
            if cur and (minus or plus):
                flush()
            minus, plus = [], []
            in_hunk = line.startswith("@@")
            if not in_hunk:
                previous, cur = "", None
        elif not in_hunk and line.startswith("--- a/"):
            previous = line[6:].rstrip("\t")
        elif not in_hunk and line.startswith("+++ "):
            path = (
                previous
                if line[4:].rstrip("\t") == "/dev/null"
                else line[6:].rstrip("\t")
            )
            base = path.rsplit("/", 1)[-1]
            if (
                base.startswith(vol_code)
                and "/Text/" in path
                and path.endswith(".xhtml")
            ):
                cur = base
            else:
                cur = None
        elif in_hunk and cur and line.startswith("-"):
            minus.append(line[1:])
        elif in_hunk and cur and line.startswith("+"):
            plus.append(line[1:])
    if cur and (minus or plus):
        flush()
    return pairs


def changed_spans(old: str, new: str) -> list[tuple[int, str, str]]:
    """在与行匹配相同的归一化文本上保留旧起点及新旧片段。"""
    sm = SequenceMatcher(None, old, new, autojunk=False)
    return [
        (i, old[i:end], new[j:stop])
        for tag, i, end, j, stop in sm.get_opcodes()
        if tag != "equal"
    ]


def span_overlap(y: Pair, x: Pair) -> bool | None:
    """同一底稿直接比位置；不同底稿只投影两侧唯一且对齐的旧片段。"""
    matched = SequenceMatcher(None, y.old, x.old, autojunk=False).get_matching_blocks()
    spans = changed_spans(x.old, x.new)
    ambiguous = False
    for start, old, _ in changed_spans(y.old, y.new):
        if not old:
            continue
        pos = start
        if x.old != y.old:
            pos = x.old.find(old)
            if (
                pos < 0
                or x.old.rfind(old) != pos
                or y.old.find(old) != y.old.rfind(old)
                or not any(
                    a <= start and start + len(old) <= a + size and start - a == pos - b
                    for a, b, size in matched
                )
            ):
                ambiguous = True
                continue
        if any(i <= pos and pos + len(old) <= i + len(s) for i, s, _ in spans):
            return True
    return None if ambiguous else False


def current_corpus(vol_dir: str) -> str:
    """当前 X HEAD 该卷正文全量（归一化），用于确认旧串存亡。"""
    names = git(
        X_REPO, "ls-tree", "--name-only", "-r", "HEAD", f"{vol_dir}/OEBPS/Text/"
    )
    return "\n".join(
        norm(git(X_REPO, "show", f"HEAD:{n}"))
        for n in names.splitlines()
        if n.endswith(".xhtml")
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("vol", help="卷码（如 S1_01），须为正文文件 basename 前缀")
    ap.add_argument("--y-commit", required=True, help="本项目校对提交")
    ap.add_argument(
        "--x-commits", nargs="+", required=True, help="上游通校 campaign 提交"
    )
    args = ap.parse_args()

    y_pairs = extract_pairs(Y_REPO, args.y_commit, args.vol)
    x_pairs: list[Pair] = []
    for c in args.x_commits:
        x_pairs += extract_pairs(X_REPO, c, args.vol)

    # 当前 X 卷目录名（归一化查找，兼容改名）
    ls = git(X_REPO, "ls-tree", "--name-only", "HEAD", "EPUB/")
    vol_dir = next(
        (d for d in ls.splitlines() if d.startswith(f"EPUB/【{args.vol}】")),
        None,
    )
    cur = current_corpus(vol_dir) if vol_dir else ""

    x_by_file: dict[str, list[Pair]] = {}
    for p in x_pairs:
        x_by_file.setdefault(p.file, []).append(Pair(p.file, norm(p.old), norm(p.new)))

    n_untouched = n_line_match = n_span = n_gone = 0
    n_na = n_uncertain = 0
    for idx, pair in enumerate(y_pairs):
        y = Pair(pair.file, norm(pair.old), norm(pair.new))
        spans = changed_spans(y.old, y.new)
        ytxt = " | ".join(f"{o}→{n}" for _, o, n in spans)
        y_olds = [o for _, o, _ in spans if o]
        if not y_olds:
            n_na += 1
            print(f"[{idx}] 不适用（无旧跨度） | Y: {ytxt}")
            continue
        best, br, tied = None, 0.0, False
        for x in x_by_file.get(y.file, []):
            r = SequenceMatcher(None, y.old, x.old, autojunk=False).ratio()
            if r > br:
                best, br, tied = x, r, False
            elif r == br:
                tied = True
        if best is None or br < 0.9:
            n_untouched += 1
            remains = all(s in cur for s in y_olds)
            tag = "未匹配同行(旧串仍在)" if remains else "未匹配同行(旧串未全检出)"
            if not remains:
                n_gone += 1
            print(f"[{idx}] {tag} | Y: {ytxt}")
            continue
        hit = None if tied else span_overlap(y, best)
        if hit is None:
            n_uncertain += 1
            print(f"[{idx}] 行或位置歧义，待核 | Y: {ytxt}")
            continue
        n_line_match += 1
        x_spans = changed_spans(best.old, best.new)
        if hit:
            n_span += 1
        print(f"[{idx}] {'跨度重合' if hit else '同行异改'} | Y: {ytxt}")
        print(f"      X旧跨度: {' | '.join(old for _, old, _ in x_spans)[:140]}")
        print(f"      X新跨度: {' | '.join(new for _, _, new in x_spans)[:140]}")

    print()
    print(f"Y 修订 {len(y_pairs)} 处；X 通校改动 {len(x_pairs)} 行")
    print(
        f"行级匹配 {n_line_match}（其中跨度重合 {n_span}）；未匹配同行 {n_untouched}（旧串未全检出 {n_gone}）；歧义 {n_uncertain}；不适用 {n_na}"
    )
    print("→ 读表逐条裁决：同改等价 / 整句重写覆盖 / X 漏修（可反馈上游）")


if __name__ == "__main__":
    main()
