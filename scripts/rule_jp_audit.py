"""规则日文依据核查：全部生效规则 × 当前 index-jp 原文。

本脚本生成「规则 × 命中点采样 × 当前原文」核查单元，
供批量 LLM 判定；verify 按本轮单元清单核对覆盖与样本内引文，随后人工分诊。

用法：
    uv run python scripts/rule_jp_audit.py units          # 生成单元 + 批次文件
    uv run python scripts/rule_jp_audit.py tasks 本轮目录 1 2  # 导出指定批次的派发 JSON
    uv run python scripts/rule_jp_audit.py verify 判定.json  # 机械复核 LLM 判定

单元口径：
- 生效同 active_rules：从有序管道中移除该规则会改变至少一个文件的终态。
  在这些文件中按规则应用前文本统计实际改写的起始行，同一行多次命中只计一次。
- 每条规则采样 ≤3 个命中行：优先有行号对齐（bw_aligned pass）的卷、优先正文
  xhtml、卷间尽量分散；命中总数与命中卷清单一并给出。
- jp 定位：对齐卷经 jp_align.jp_at 行号直读（±1 行上下文）；包装页/元数据文件
  无对应单元（metadata）；无法直读标 search_needed；仅清单内缺卷标 no_original。
- 引文核查：注释中「」引文（含假名）与裸日文片段，对当前语料逐字核验；语料归
  一化剥 rt/去标签/归并空白（proofreading_locate 姿势），另建 rt 内联变体覆盖
  注音引文；引文先原样试，再试「（x）→x」与「去括号段」变体（旧资源括号读音 vs
  BW ruby 的表示差异）。
"""

import argparse
import hashlib
import html
import json
import subprocess
import sys
from bisect import bisect_right
from pathlib import Path

import jp_align
import regex as re
from active_rules import active_inputs, changed_matches, volume_rules
from sync.epub_text import text_files
from sync.x2y import load_rule_records

ROOT = Path(__file__).parent.parent
X_DIR = ROOT / "index-X" / "EPUB"
JP_ROOT = ROOT.parent / "index-jp"
SAMPLE_PER_RULE = 3
BATCH_SIZE = 60
X_LINE_CAP = 400  # 命中行截断（围绕命中点开窗）
VERDICTS = ("ok", "wrong", "stale_evidence", "uncertain")

KANA = re.compile(r"[ぁ-んァ-ヶ]")
QUOTE = re.compile(r"「([^」]+)」")
SPLICE = re.compile(r"…|\.\.\.|・・・")
SEG_SPLIT = re.compile(r"[\s，。；：、（）()「」『』【】《》〈〉!?！？…—/=~・|]+")
JP_RUN = re.compile(r"[一-龥々〆ヵヶぁ-んァ-ヶーゝゞヽヾ]+")
GLOSS = re.compile(r"（[^）]*）")


# ---------- 语料 ----------


def strip_jp(raw: str, keep_rt: bool = False) -> str:
    if keep_rt:
        t = re.sub(r"<rt>(.*?)</rt>", r"\1", raw, flags=re.DOTALL)
    else:
        t = re.sub(r"<rt>.*?</rt>", "", raw, flags=re.DOTALL)
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\s+", "", html.unescape(t))


def build_jp_blobs() -> tuple[str, str]:
    """全语料两种变体拼接（剥 rt / rt 内联），供引文逐字核验。"""
    no_rt, rt = [], []
    for d in sorted(JP_ROOT.iterdir()):
        if not d.is_dir() or not jp_align.vol_code(d.name):
            continue
        for f in sorted(d.rglob("*")):
            if f.suffix in (".xhtml", ".html", ".opf", ".ncx") and f.is_file():
                raw = f.read_text(encoding="utf-8", errors="replace")
                no_rt.append(strip_jp(raw))
                rt.append(strip_jp(raw, keep_rt=True))
    return "\n".join(no_rt), "\n".join(rt)


# ---------- 规则命中扫描 ----------


def scan_hits(rules: list[dict]) -> None:
    """逐文件判定生效；区分 X 原文与实际触发替换的中间文本。"""
    vols = sorted(p.name for p in X_DIR.iterdir() if p.is_dir())
    for r in rules:
        r["hit_list"] = []
    for vol in vols:
        seq = volume_rules(vol, rules)
        for p in text_files(X_DIR / vol):
            original = p.read_text(encoding="utf-8")
            x_lines = original.split("\n")
            line_count = len(original.splitlines())
            rel = p.relative_to(X_DIR / vol).as_posix()
            for i, pre in active_inputs(original, seq):
                r = seq[i]
                lines = pre.split("\n")
                line_starts = [0]
                for line in lines[:-1]:
                    line_starts.append(line_starts[-1] + len(line) + 1)
                seen_lines = set()
                for m in changed_matches(r, pre):
                    line_index = bisect_right(line_starts, m.start()) - 1
                    lineno = line_index + 1
                    if lineno in seen_lines:
                        continue
                    seen_lines.add(lineno)
                    r["hit_list"].append(
                        {
                            "vol": vol,
                            "rel": rel,
                            "line": lineno,
                            "line_count": line_count,
                            "pos": m.start() - line_starts[line_index],
                            "text": lines[line_index],
                            "x_text": x_lines[line_index]
                            if len(x_lines) == len(lines)
                            else None,
                        }
                    )


# ---------- 命中采样与 jp 预取 ----------


def sample_hits(hits: list[dict], aligned: dict[str, Path]) -> list[dict]:
    """≤3 个命中：优先对齐卷、优先正文 xhtml，卷间分散，确定性。"""

    def rank(h):
        code = jp_align.vol_code(h["vol"])
        is_aligned = 0 if code in aligned else 1
        is_text = 0 if h["rel"].endswith(".xhtml") and "Text/" in h["rel"] else 1
        return (is_aligned, is_text, h["vol"], h["rel"], h["line"])

    ordered = sorted(hits, key=rank)
    picked, seen_vols = [], set()
    for h in ordered:  # 第一轮：每卷最多一个
        if len(picked) >= SAMPLE_PER_RULE:
            break
        if h["vol"] not in seen_vols:
            picked.append(h)
            seen_vols.add(h["vol"])
    for h in ordered:  # 第二轮：补足
        if len(picked) >= SAMPLE_PER_RULE:
            break
        if h not in picked:
            picked.append(h)
    return picked


def jp_for_hit(hit: dict, aligned: dict[str, Path], exempt: set[str]) -> dict:
    """命中点 → 当前日文原文（对齐卷行号直读）。"""
    code = jp_align.vol_code(hit["vol"])
    if code in exempt:
        return {"status": "no_original"}
    if hit["x_text"] is None:
        return {"status": "search_needed"}
    if code in aligned:
        unit = jp_align.unit_code(Path(hit["rel"]).name)
        if unit:
            got = jp_align.jp_at(
                aligned[code], unit, hit["line"], hit["line_count"], ctx=1
            )
            if got:
                jp_lines = []
                for c in got["context"]:
                    m = re.match(r"L(\d+): (.*)", c, flags=re.DOTALL)
                    if m:
                        jp_lines.append({"L": int(m.group(1)), "text": m.group(2)})
                return {"status": "aligned", "jp": jp_lines}
            return {"status": "search_needed"}
        return {"status": "metadata"}  # 包装页/元数据无对应 jp 单元
    return {"status": "search_needed"}


def cap_text(t: str, pos: int) -> str:
    if len(t) <= X_LINE_CAP:
        return t
    s = max(0, min(pos - X_LINE_CAP // 2, len(t) - X_LINE_CAP))
    return f"…{t[s : s + X_LINE_CAP]}…"


def sample_text(hit: dict) -> dict:
    x = hit["x_text"]
    sample = {"x_text": cap_text(x, hit["pos"]) if x is not None else None}
    if x != hit["text"]:
        sample["input_text"] = cap_text(hit["text"], hit["pos"])
    return sample


# ---------- 注释引文核查 ----------


def extract_citations(comment: str) -> list[tuple[str, str]]:
    """「」引文（含假名，…拼接拆分）+ 裸日文片段（含假名的日文连续段）。

    返回 (frag, kind)：kind=quoted 为逐字引文声明（严格核验）；
    kind=bare 为注释中提及的日文词（允许混排中文解说，按最长命中子串给覆盖度）。
    """
    frags: list[tuple[str, str]] = []
    for q in QUOTE.findall(comment):
        if KANA.search(q):
            frags += [(f, "quoted") for f in SPLICE.split(q) if f and KANA.search(f)]
    rest = QUOTE.sub(" ", comment)
    for seg in SEG_SPLIT.split(rest):
        if KANA.search(seg) and JP_RUN.fullmatch(seg):
            frags.append((seg, "bare"))
    seen, out = set(), []
    for f, k in frags:
        f = re.sub(r"\s+", "", f).strip("。、")
        if len(f) >= 2 and (f, k) not in seen:
            seen.add((f, k))
            out.append((f, k))
    return out


def _longest_hit(frag: str, blob: str, blob_rt: str) -> tuple[str, int]:
    """frag 在语料中的最长命中子串（含假名，len>=2），返回 (子串, 覆盖度分母 len(frag))。"""
    best = ""
    n = len(frag)
    for length in range(n, 1, -1):
        for s in range(n - length + 1):
            sub = frag[s : s + length]
            if not KANA.search(sub):
                continue
            if sub in blob or sub in blob_rt:
                return sub, n
    return best, n


def check_citation(frag: str, kind: str, blob_no_rt: str, blob_rt: str) -> dict:
    """quoted 严格核验（原样 / （x）→x / 去括号段）；bare 报最长命中覆盖度。"""
    if kind == "quoted":
        variants = [
            ("verbatim", frag),
            ("gloss_inline", GLOSS.sub(lambda m: m.group(0)[1:-1], frag)),
            ("gloss_strip", GLOSS.sub("", frag)),
        ]
        for vkind, v in variants:
            if len(v) >= 2 and KANA.search(v):
                if v in blob_no_rt:
                    return {"frag": frag, "kind": kind, "found": True, "variant": vkind}
                if v in blob_rt:
                    return {
                        "frag": frag,
                        "kind": kind,
                        "found": True,
                        "variant": vkind + "+rt",
                    }
        return {"frag": frag, "kind": kind, "found": False}
    sub, n = _longest_hit(frag, blob_no_rt, blob_rt)
    cov = len(sub) / n if n else 0
    return {
        "frag": frag,
        "kind": kind,
        "found": cov >= 0.95,
        "coverage": round(cov, 2),
        "matched": sub,
    }


# ---------- units 子命令 ----------


def unit_id(source: str, unit: dict) -> str:
    """行号标识出处，内容摘要绑定规则、命中、样本及其日文证据。"""
    payload = {k: v for k, v in unit.items() if k != "id"}
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    return source + "@" + hashlib.sha256(data).hexdigest()[:24]


def cmd_units(out_dir: Path) -> None:
    if not JP_ROOT.is_dir():
        sys.exit(f"缺少原文仓库：{JP_ROOT}")
    rules = load_rule_records()
    print(f"rules={len(rules)}", flush=True)
    scan_hits(rules)
    active = [r for r in rules if r["hit_list"]]
    hit_lines = sum(len(r["hit_list"]) for r in active)
    print(f"active={len(active)} hit_lines={hit_lines}", flush=True)
    available = set(jp_align.original_pages(JP_ROOT))
    exempt = jp_align.exempt_vols(JP_ROOT) - available
    volumes = {h["vol"] for r in active for h in r["hit_list"]}
    missing = sorted(
        v for v in volumes if jp_align.vol_code(v) not in available | exempt
    )
    if missing:
        sys.exit("缺原文且未登记豁免，请补充或确认不可得：" + "、".join(missing))
    aligned = {
        v: d for v, d in jp_align.aligned_vols(JP_ROOT).items() if v in available
    }
    print(f"aligned_vols={len(aligned)}", flush=True)
    blob_no_rt, blob_rt = build_jp_blobs()
    print(f"jp_blob={len(blob_no_rt)} chars", flush=True)

    units: list[dict] = []
    for r in active:
        code = jp_align.vol_code(r["section"]) if r["section"] != "*" else "_common"
        uid = f"{code}:{r['lineno']}"
        sampled = sample_hits(r["hit_list"], aligned)
        vols = {}
        for h in r["hit_list"]:
            vols[h["vol"]] = vols.get(h["vol"], 0) + 1
        citations = [
            check_citation(f, k, blob_no_rt, blob_rt)
            for f, k in extract_citations(r["note"])
        ]
        unit = {
            "old": r["old"],
            "new": r["new"],
            "note": r["note"],
            "hits_total": len(r["hit_list"]),
            "hits_by_vol": vols,
            "samples": [
                {
                    "vol": jp_align.vol_code(h["vol"]),
                    "file": h["rel"],
                    "line": h["line"],
                    **sample_text(h),
                    **jp_for_hit(h, aligned, exempt),
                }
                for h in sampled
            ],
            "citations": citations,
        }
        unit["id"] = unit_id(uid, unit)
        units.append(unit)

    if len({u["id"].partition("@")[0] for u in units}) != len(units):
        sys.exit("核查单元 id 重复，请检查卷码和规则出处")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "units.json").write_text(
        json.dumps(units, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    batches = [units[i : i + BATCH_SIZE] for i in range(0, len(units), BATCH_SIZE)]
    for i, b in enumerate(batches, 1):
        (out_dir / f"batch_{i:02d}.json").write_text(
            json.dumps(b, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    n_cit = sum(1 for u in units if u["citations"])
    n_cit_miss = sum(
        1
        for u in units
        if u["citations"] and any(not c["found"] for c in u["citations"])
    )
    statuses = {}
    for u in units:
        for s in u["samples"]:
            statuses[s["status"]] = statuses.get(s["status"], 0) + 1
    print(
        f"units={len(units)} batches={len(batches)} sampled_lines={sum(statuses.values())}/{hit_lines}"
    )
    print(f"with_citations={n_cit} citation_suspect={n_cit_miss}")
    print(f"sample jp status: {statuses}")
    print(f"out: {out_dir}")


# ---------- tasks 子命令 ----------


def cmd_tasks(folder: Path, numbers: list[int]) -> None:
    """仅输出本轮指定批次的派发参数，不调用模型。"""
    key = "indexy.ruleAuditRoute"
    config = subprocess.run(
        ["git", "config", "--local", "--get-all", key],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        check=False,
    )
    pins = config.stdout.decode().splitlines()
    if config.returncode or len(pins) != 1 or len(pins[0].split()) != 4:
        sys.exit(
            f"请在本仓库配置唯一的路由：git config --local {key} '路由 提供方 模型 推理强度'"
        )
    print(f"派发及收件须核对：{pins[0]}", file=sys.stderr)
    route = pins[0].split()[0]
    fields = {
        "id": {"type": "string"},
        "verdict": {"enum": list(VERDICTS)},
        "reason": {"type": "string", "minLength": 1},
        "jp_evidence": {"type": "string"},
    }
    item = {"type": "object", "required": list(fields), "properties": fields}
    schema = {
        "type": "object",
        "required": ["verdicts"],
        "properties": {"verdicts": {"type": "array", "items": item}},
    }
    folder = folder.resolve()
    units = json.loads((folder / "units.json").read_bytes())
    if len(set(numbers)) != len(numbers):
        sys.exit("批次号重复")
    tasks = []
    for number in numbers:
        path = folder / f"batch_{number:02d}.json"
        start = (number - 1) * BATCH_SIZE
        if not 0 <= start < len(units) or not path.is_file():
            sys.exit(f"批次号越界或文件缺失：{number}")
        if json.loads(path.read_bytes()) != units[start : start + BATCH_SIZE]:
            sys.exit(f"批次与本轮清单不符：{number}")
        tasks.append(
            {
                "option": route,
                "goal": (
                    '判定员不读主审手册。先 skill_view(name="rule-jp-audit", file_path="templates/judge.md")，'
                    f"用 read_file 读完 {JP_ROOT.resolve().as_posix()}/AGENTS.md 和 {path.as_posix()}。"
                    "只读，按模板独立判定，仅返回 JSON。"
                ),
                "output_schema": schema,
            }
        )
    lines = (json.dumps(t, ensure_ascii=False, separators=(",", ":")) for t in tasks)
    print('{"tasks":[\n' + ",\n".join(lines) + "\n]}")


# ---------- verify 子命令 ----------


def cmd_verify(units_path: Path, verdicts_path: Path) -> None:
    rows = json.loads(units_path.read_text(encoding="utf-8"))
    units = {u["id"]: u for u in rows}
    if len({uid.partition("@")[0] for uid in units}) != len(rows):
        sys.exit("核查单元 id 重复，无法核验覆盖度")
    for uid, unit in units.items():
        if uid != unit_id(uid.partition("@")[0], unit):
            sys.exit(f"核查单元内容与 id 不符：{uid}，请重新生成并核对判定来源")
    verdicts = json.loads(verdicts_path.read_text(encoding="utf-8"))
    if isinstance(verdicts, dict):
        verdicts = verdicts.get("verdicts", verdicts.get("results", []))
    if not isinstance(verdicts, list) or not all(isinstance(v, dict) for v in verdicts):
        sys.exit("判定须为 JSON 对象数组")

    errors, seen = [], set()
    if not units:
        errors.append("units 为空：没有可复核的核查单元")
    for v in verdicts:
        vid, verdict = v.get("id"), v.get("verdict")
        if not isinstance(vid, str) or vid not in units:
            errors.append(f"未知 id: {vid}")
            continue
        if vid in seen:
            errors.append(f"重复判定: {vid}")
        seen.add(vid)
        if verdict not in VERDICTS:
            errors.append(f"{vid}: 非法 verdict {verdict!r}")
        if not isinstance(v.get("reason"), str) or not v["reason"].strip():
            errors.append(f"{vid}: 缺少非空 reason")
        ev = v.get("jp_evidence")
        if not isinstance(ev, str):
            errors.append(f"{vid}: jp_evidence 必须为字符串，无引文请填空串")
            continue
        ev_n = re.sub(r"\s+", "", ev)
        if verdict in ("wrong", "stale_evidence") and not ev_n:
            errors.append(f"{vid}: verdict={verdict} 缺 jp_evidence")
        if ev_n:
            u = units[vid]
            in_sample = any(
                ev_n in re.sub(r"\s+", "", j["text"])
                for s in u["samples"]
                for j in s.get("jp", [])
            )
            if not in_sample:
                errors.append(f"{vid}: jp_evidence 未匹配本单元日文，须回原文核实")
    missing = set(units) - seen
    if missing:
        errors.extend(f"未判定: {uid}" for uid in sorted(missing))
    print(f"units={len(units)} verdicts={len(verdicts)} covered={len(seen)}")
    if missing:
        print(f"未判定 {len(missing)}: {sorted(missing)[:10]}...")
    counts = {}
    for v in verdicts:
        label = str(v.get("verdict"))
        counts[label] = counts.get(label, 0) + 1
    print(f"verdict 分布: {counts}")
    if errors:
        print(f"\n复核不通过 {len(errors)} 项：")
        for e in errors:
            print(f"  {e}")
        sys.exit(1)
    print("复核全部通过")


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    pu = sub.add_parser("units", help="生成核查单元与批次文件")
    pu.add_argument(
        "--out",
        type=Path,
        default=Path.home() / ".cache" / "rule_jp_audit",
        help="单元/批次输出目录（运行产物，不入库）",
    )
    pt = sub.add_parser("tasks", help="按本机固定路由导出一波派发 JSON，不调用模型")
    pt.add_argument("folder", type=Path, help="本轮 units 输出目录")
    pt.add_argument("numbers", type=int, nargs="+", help="批次号（从 1 起）")
    pv = sub.add_parser("verify", help="机械复核 LLM 判定")
    pv.add_argument("verdicts", type=Path, help="汇总的判定 JSON")
    pv.add_argument(
        "--units",
        type=Path,
        default=Path.home() / ".cache" / "rule_jp_audit" / "units.json",
    )
    args = p.parse_args()
    if args.cmd == "units":
        cmd_units(args.out)
    elif args.cmd == "tasks":
        cmd_tasks(args.folder, args.numbers)
    else:
        cmd_verify(args.units, args.verdicts)


if __name__ == "__main__":
    main()
