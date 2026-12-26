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


def project_spans(path, original, seq, spans, *, baseline=False):
    """将每个 X 区间映射到真实管道终态。基线内原有改写可以落在区间内。"""
    content = original
    fired = set(spans) if baseline else set()
    for section, old, new in seq:
        edits = []

        def replace(match, new=new, edits=edits):
            value = match.expand(new)
            if value != match.group():
                edits.append((*match.span(), len(value) - len(match.group())))
            return value

        content = re.sub(old, replace, content)
        key = (section, old)
        if not baseline and key in spans:
            if [(a, b) for a, b, _ in edits] != spans[key]:
                sys.exit(f"{path.name}: {old} 实际触发位置与 X 不一致")
            fired.add(key)
        if not edits:
            continue
        for key, locations in spans.items():
            for i, (start, end) in enumerate(locations):
                shift = growth = 0
                for a, b, delta in edits:
                    if b <= start:
                        shift += delta
                    elif a >= end:
                        break
                    elif key in fired and start <= a and b <= end:
                        growth += delta
                    else:
                        sys.exit(
                            f"{path.name}: {key} 的位置与规则 {old} 交叠，请扩大候选上下文"
                        )
                locations[i] = (start + shift, end + shift + growth)
    if set(spans) != fired:
        sys.exit(f"{path.name}: 候选未进入管道 {set(spans) - fired}")
    return content


def sequence(vol, fixes):
    return [(s, o, n) for s in (vol, "*") for o, n in fixes.get(s, [])]


def check_positions(vol, candidates, fixes, fixed):
    expected = {(vol, o): final_form(n, fixes.get("*", [])) for o, n, _ in candidates}
    seen = set()
    for path in text_files(ROOT / "index-X/EPUB" / vol):
        original = path.read_text(encoding="utf-8")
        spans = {
            key: [m.span() for m in re.finditer(re.escape(key[1]), original)]
            for key in expected
        }
        content = project_spans(path, original, sequence(vol, fixes), spans)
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


def scan_candidates(groups, bounds):
    """全语料单遍枚举 X 坐标。显式定界式必须逐处匹配指定的字面片段。"""
    patterns = {(s, o): re.compile(o) for s, rows in groups.items() for o, _, _ in rows}
    found = {k: set() for k in patterns}
    for vol, path in tqdm(list(corpus_files()), desc="语料扫描"):
        raw = path.read_text(encoding="utf-8")
        hits = {}
        for key, pattern in patterns.items():
            section, old = key
            locations = [m.span() for m in pattern.finditer(raw)]
            if key in bounds:
                if any(raw[a:b] != bounds[key] or not a < b for a, b in locations):
                    sys.exit(f"{path.name}: 定界式未匹配指定片段 {old}")
            elif locations != [m.span() for m in re.finditer(re.escape(old), raw)]:
                sys.exit(f"正则守卫失败：{path.name} {old}")
            if locations:
                found[key].add(vol)
                if section in (vol, "*"):
                    hits[key] = locations
        yield vol, path, raw, hits
    bad = [
        f"{old}：{sorted(vols)}"
        for (sec, old), vols in found.items()
        if not vols or (sec != "*" and vols != {sec})
    ]
    if bad:
        sys.exit("归属待裁决（跨卷命中或本卷无命中）：\n" + "\n".join(bad))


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
    for _ in scan_candidates({vol: candidates}, {}):
        pass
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
