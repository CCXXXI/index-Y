"""把审定的候选规则写入分卷 TSV：归属验证 + fixed() 双模拟，全过才落盘。

输入候选规则 TSV（UTF-8，首行表头 `旧<TAB>新<TAB>注释`，与 rules/ 同格式）：
1. 字段卫生：无 tab/换行污染、old≠new、候选内不重复、不与既有分卷规则撞 old
   （取代既有规则用 --replace <旧串>，可重复）；
2. 正则守卫：rules/ 的旧串是 regex（x2y 用 re.sub 应用）——逐条编译，且全语料上
   字面与正则匹配的每个起止位置必须完全一致；
3. 归属验证：每条 old 的全语料命中须全部落在本卷（入分卷段）；有跨卷命中即失败
   并打印各条计数，由人裁决（加长旧串保分卷，或人工评估后另行入 _common.tsv）；
4. 管道模拟：按 x2y 顺序（分卷先、通用后，文件内自上而下）对本卷 X 语料跑替换，
   逐文件跟踪 X 命中区间，核验每处触发位置和终态（新串再过通用规则）；
5. 在临时 rules 树重新加载真实 x2y 模块再验一遍（真实规则校验 + 真管道终验），
   全过才原子替换目标 TSV（保留表头与 # 行、删 --replace 行、追加候选）。

落盘后：重跑 `uv run python scripts/sync/x2y.py`，再用 --verify-y 对 Y 产物终验，
rules/ 与 EPUB/ 同一 commit 提交。

用法：
  uv run python scripts/agent_proofread/apply_rules.py <卷> candidates.tsv [--replace 旧串]...
  uv run python scripts/agent_proofread/apply_rules.py <卷> candidates.tsv --verify-y
"""

import argparse
import importlib.util
import os
import shutil
import sys
import tempfile
from itertools import zip_longest
from pathlib import Path

import regex as re
from tqdm import tqdm

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import jp_align
from sync.epub_text import text_files

RULES_DIR = ROOT / "rules"
HEADER = "旧\t新\t注释"


def parse_tsv(path: Path, *, origins=None) -> list[tuple[str, str, str]]:
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    # 仅整轮候选可带第四列；不改变生产规则和单卷命令的严格三列契约。
    tagged = origins is not None and lines and lines[0] == HEADER + "\t来源"
    if not tagged and (not lines or lines[0] != HEADER):
        sys.exit(f"{path}: 首行须为表头「{HEADER}」")
    width = 4 if tagged else 3
    out = []
    for lineno, raw in enumerate(lines[1:], 2):
        fields = raw.split("\t")
        if len(fields) != width:
            sys.exit(f"{path}:{lineno}: 字段数 {len(fields)} ≠ {width}")
        if tagged:
            origins[fields[0]] = fields[3]
        out.append((fields[0], fields[1], fields[2]))
    return out


def resolve_vol(vol_arg: str) -> str:
    return jp_align.resolve_vol(vol_arg, ROOT / "index-X" / "EPUB")


def corpus_files():
    for vol_dir in sorted((ROOT / "index-X" / "EPUB").iterdir()):
        if not vol_dir.is_dir():
            continue
        for p in text_files(vol_dir):
            yield vol_dir.name, p


def final_form(new: str, common: list[tuple[str, str]]) -> str:
    for old, new_ in common:
        new = re.sub(old, new_, new)
    return new


class TriggerMismatch(SystemExit):
    """保留原退出语义，供分包归并从本次投射的实触发中诊断顺序依赖。"""

    def __init__(self, path, key, original, prior):
        super().__init__(f"{path.name}: {key[1]} 实际触发位置与 X 不一致")
        self.path = path
        self.key = key
        self.original = original
        self.prior = prior


def project_spans(path, original, seq, spans, *, baseline=False):
    """将每个 X 区间映射到真实管道终态。基线内原有改写可以落在区间内。"""
    content = original
    fired = set(spans) if baseline else set()
    active = [(key, locations) for key, locations in spans.items() if locations]
    for section, old, new in seq:
        pattern = old if not isinstance(old, str) else re.compile(old)
        old_text = pattern.pattern
        key = (section, old_text)
        check_key = not baseline and key in spans
        if not active and not check_key:
            content = pattern.sub(new, content)
            continue
        edits = []
        plain_new = "\\" not in new

        def replace(match, new=new, plain_new=plain_new, edits=edits):
            value = new if plain_new else match.expand(new)
            if value != match.group():
                a, b = match.span()
                edits.append((a, b, len(value) - (b - a)))
            return value

        content = pattern.sub(replace, content)
        if check_key:
            if [(a, b) for a, b, _ in edits] != spans[key]:
                prior = [k for k, _ in active if k in fired and k[0] == section]
                raise TriggerMismatch(path, key, original, prior)
            fired.add(key)
        if not edits or not active:
            continue
        for tracked_key, locations in active:
            for i, (start, end) in enumerate(locations):
                shift = growth = 0
                for a, b, delta in edits:
                    if b <= start:
                        shift += delta
                    elif a >= end:
                        break
                    elif tracked_key in fired and start <= a and b <= end:
                        growth += delta
                    else:
                        sys.exit(
                            f"{path.name}: {tracked_key} 的位置与规则 {old_text} 交叠，请扩大候选上下文"
                        )
                locations[i] = (start + shift, end + shift + growth)
    if set(spans) != fired:
        sys.exit(f"{path.name}: 候选未进入管道 {set(spans) - fired}")
    return content


def sequence(vol, fixes):
    return [(s, o, n) for s in (vol, "*") for o, n in fixes.get(s, [])]


def compiled_sequence(vol, fixes, cache=None):
    """预编译规则序列；同一 old 源串在 cache 中只编译一次。"""
    cache = {} if cache is None else cache
    seq = []
    for s, o, n in sequence(vol, fixes):
        pattern = cache.get(o)
        if pattern is None:
            pattern = cache[o] = re.compile(o)
        seq.append((s, pattern, n))
    return seq


def check_positions(vol, candidates, fixes, fixed):
    expected = {(vol, o): final_form(n, fixes.get("*", [])) for o, n, _ in candidates}
    seen = set()
    seq = compiled_sequence(vol, fixes)
    literals = {key: re.compile(re.escape(key[1])) for key in expected}
    for path in text_files(ROOT / "index-X/EPUB" / vol):
        original = path.read_text(encoding="utf-8")
        spans = {
            key: [m.span() for m in pattern.finditer(original)]
            for key, pattern in literals.items()
        }
        content = project_spans(path, original, seq, spans)
        if content != fixed(vol, original):
            sys.exit(f"{path.name}: 位置模拟与实际 x2y 结果不一致")
        for key, locations in spans.items():
            for start, end in locations:
                seen.add(key)
                if content[start:end] != expected[key]:
                    sys.exit(f"{path.name}: {key} 在位置 {start} 的终态不符")
    if missing := expected.keys() - seen:
        sys.exit(f"没有实际触发位置：{sorted(missing)}")


def validate(candidates):
    if not candidates or any(o.startswith("#") for o, _, _ in candidates):
        sys.exit("候选不能为空或包含非规则行")
    seen: set[str] = set()
    for old, new, note in candidates:
        if not old:
            sys.exit("存在空 old")
        if old == new:
            sys.exit(f"old==new: {old[:40]}")
        if old in seen:
            sys.exit(f"候选内 old 重复: {old[:40]}")
        seen.add(old)
        try:
            re.compile(old)
        except re.error as e:
            sys.exit(f"正则编译失败 {old[:40]}: {e}")


def merged_tsv(tsv, candidates, replace):
    seen = {o for o, _, _ in candidates}
    existing_rows = parse_tsv(tsv) if tsv.exists() else []
    existing = [(o, n, c) for o, n, c in existing_rows if not o.startswith("#")]
    replace_set = set(replace)
    missing_replace = replace_set - {o for o, _, _ in existing}
    if missing_replace:
        sys.exit(f"--replace 的串不在既有分卷规则中: {missing_replace}")
    kept = [(o, n, c) for o, n, c in existing_rows if o not in replace_set]
    active_kept = [(o, n, c) for o, n, c in kept if not o.startswith("#")]
    clash = seen & {o for o, _, _ in active_kept}
    if clash:
        sys.exit(f"候选与既有分卷规则撞 old（取代请加 --replace）: {clash}")

    return "\n".join([HEADER] + ["\t".join(r) for r in kept + candidates]) + "\n"


def is_literal(old: str) -> bool:
    """转义前后完全相同，正则与字面守卫就是同一式子。"""
    return bool(old) and re.escape(old) == old


def scan_corpus(groups, bounds, *, labels=None, corpus=None):
    """扫描所有卷，在回放前收齐守卫与归属错误；保留回放所用的同一份 X。"""
    if corpus is not None:
        return scan_texts(groups, bounds, corpus, labels=labels)
    return scan_files(
        groups, bounds, tqdm(list(corpus_files()), desc="语料扫描"), labels=labels
    )


def scan_files(groups, bounds, files, *, labels=None):
    """对给定范围检查实际命中。只扫指定卷可验本卷位置，不证明无跨卷命中。"""
    return scan_texts(groups, bounds, texts(files), labels=labels)


def texts(files):
    for vol, path in files:
        yield vol, path, path.read_text(encoding="utf-8")


def scan_texts(groups, bounds, corpus, *, labels=None):
    patterns = {}
    for section, rows in groups.items():
        for old, _, _ in rows:
            key = (section, old)
            guard = (
                None if key in bounds or is_literal(old) else re.compile(re.escape(old))
            )
            patterns[key] = re.compile(old), guard
    found = {key: set() for key in patterns}
    samples = {key: {} for key in patterns}
    problems, items = [], []
    for vol, path, raw in corpus:
        rel = path.relative_to(ROOT / "index-X/EPUB").as_posix()
        hits = {}
        for key, (pattern, guard) in patterns.items():
            section, old = key
            if guard is None and key not in bounds and old not in raw:
                continue
            locations = [m.span() for m in pattern.finditer(raw)]
            if key in bounds:
                bad = next(
                    (a for a, b in locations if a >= b or raw[a:b] != bounds[key]), None
                )
                if bad is not None:
                    line = raw.count("\n", 0, bad) + 1
                    problems.append(f"{rel}:{line} 定界式未匹配指定片段 {old}")
                    continue
            elif guard is not None:
                literal = (m.span() for m in guard.finditer(raw))
                mismatch = next(
                    (a or b for a, b in zip_longest(locations, literal) if a != b), None
                )
                if mismatch:
                    line = raw.count("\n", 0, mismatch[0]) + 1
                    problems.append(f"正则守卫失败：{rel}:{line} {old}")
                    continue
            if not locations:
                continue
            found[key].add(vol)
            if section in (vol, "*"):
                hits[key] = locations
            elif vol not in samples[key]:
                line = raw.count("\n", 0, locations[0][0]) + 1
                samples[key][vol] = f"{rel}:{line}"
        items.append((vol, path, raw, hits))
    for key, vols in found.items():
        section, old = key
        if not vols or (section != "*" and vols != {section}):
            examples = "、".join(samples[key].values())
            prefix = f"{labels[key]} " if labels else ""
            problems.append(
                f"{prefix}归属待裁决（跨卷命中或本卷无命中）：{old}：{sorted(vols)} {examples}"
            )
    return items, problems


def scan_candidates(groups, bounds):
    items, problems = scan_corpus(groups, bounds)
    if problems:
        sys.exit("\n".join(problems))
    return items


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("vol", help="卷目录名或卷码（如 S1_02）")
    ap.add_argument("candidates", type=Path, help="候选规则 TSV（旧/新/注释）")
    ap.add_argument(
        "--replace",
        action="append",
        default=[],
        help="被候选取代、需从分卷 TSV 删除的既有旧串（可重复）",
    )
    ap.add_argument(
        "--verify-y",
        action="store_true",
        help="不写盘：对 Y 产物终验（x2y 重建后运行）",
    )
    args = ap.parse_args()

    vol = resolve_vol(args.vol)
    tsv = RULES_DIR / f"{vol}.tsv"
    candidates = parse_tsv(args.candidates)
    validate(candidates)
    if args.verify_y:
        spec = importlib.util.spec_from_file_location(
            "x2y_verify_y", ROOT / "scripts/sync/x2y.py"
        )
        assert spec is not None and spec.loader is not None, "x2y.py 加载失败"
        x2y_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(x2y_mod)
        fixes = x2y_mod.__dict__["load_rules"]()
        x2y_mod.__dict__["fixes"] = fixes
        from sync.lib_triage import assert_x_clean, freshness_errors, pin_sha

        assert_x_clean(pin_sha())
        stale = freshness_errors(str(ROOT), x2y_mod.__dict__["fixed"])
        if stale:
            details = "\n".join(f"  {why}: {rel}" for rel, why in stale[:20])
            sys.exit(
                f"Y 终验失败：{len(stale)} 个文件与当前 X/rules 不一致：\n"
                + details
                + "\n请先运行: uv run python scripts/sync/x2y.py"
            )
        active = fixes.get(vol, [])
        missing = [(old, new) for old, new, _ in candidates if (old, new) not in active]
        if missing:
            details = "\n".join(f"  {old}→{new}" for old, new in missing)
            sys.exit("Y 终验失败：候选未进入活动分卷规则：\n" + details)
        check_positions(vol, candidates, fixes, x2y_mod.__dict__["fixed"])
        print(f"Y 终验通过：全树与当前 X/rules 一致（{len(candidates)} 条候选）")
        return 0

    replace_set = set(args.replace)
    rendered = merged_tsv(tsv, candidates, replace_set)
    scan_candidates({vol: candidates}, {})
    with tempfile.TemporaryDirectory(prefix=".apply-rules-", dir=RULES_DIR) as tmp:
        temp_rules = Path(tmp)
        for rule_file in RULES_DIR.glob("*.tsv"):
            shutil.copy2(rule_file, temp_rules / rule_file.name)
        (temp_rules / tsv.name).write_text(rendered, encoding="utf-8", newline="\n")
        spec = importlib.util.spec_from_file_location(
            "x2y_mod", ROOT / "scripts/sync/x2y.py"
        )
        assert spec is not None and spec.loader is not None, "x2y.py 加载失败"
        x2y_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(x2y_mod)
        x2y_mod.__dict__["RULES_DIR"] = temp_rules
        x2y_mod.__dict__["fixes"] = x2y_mod.__dict__["load_rules"]()
        check_positions(
            vol, candidates, x2y_mod.__dict__["fixes"], x2y_mod.__dict__["fixed"]
        )

    temp_output: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f".{tsv.name}.",
            suffix=".tmp",
            dir=RULES_DIR,
            delete=False,
        ) as f:
            temp_output = Path(f.name)
            f.write(rendered)
        os.replace(temp_output, tsv)
    finally:
        if temp_output is not None:
            temp_output.unlink(missing_ok=True)

    print(
        f"OK：{len(candidates)} 条写入 {tsv.name}"
        f"（删除被取代 {len(replace_set)} 条），双模拟全过。"
    )
    print(
        "下一步：uv run python scripts/sync/x2y.py && "
        f"uv run python {Path(__file__).relative_to(ROOT)} {vol} {args.candidates} --verify-y"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
