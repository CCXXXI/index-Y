"""agent 通读校对的切块方案：把整卷正文切块；行号对齐卷生成中日逐行对照文件，供并行分派。

bw_aligned pass 卷（Y 物理行号 ≡ 日文对齐单元行号，由 check_y_jp_alignment 门禁保证）：
每块生成一个对照文件（.triage/proofread_chunks/<卷码>/chunk-NN.txt，派生产物随轮重生成）——
每物理行一对「L<n> CN: …／L<n> JP: …」（CN=Y 侧剥标签、ruby 注音以〔〕标出；JP=对齐单元同行
剥标签），双空行与空 HTML <title> 行跳过，标题行加 H、重叠上下文行加 ctx 前缀；对齐缺失或行数不等的单元
该段只列 CN 并标注兜底。非 pass 卷维持旧形态（goal 直指 xhtml 行区间，locator 核对）。

输出计划：完整 output_schema 只放计划顶层公共字段（源为模板【output_schema】节）供
collect 验收；tasks 每项含精简 goal（材料绝对正斜杠路径、主区间指引与自载模板
指令）、初读路由和短传输 output_schema，可逐项原样交 delegate_task。
show 逐行打印可直接复制的 task JSON。分派按上下文大小、并发上限和复核能力分波。
切块规则：
- 按 EPUB 的 OPF spine 阅读顺序选取正文；作品级包装页（Cover/Back_cover/
  Illustrations/Information/Introduction/Note/Special 等无内容序后缀）跳过；
- 小文件合并为一块（整读）；大文件按行界切块，主区间无缝拼接，块间以
  --overlap 行互作上下文（发现只报主区间，由提示词约束）；块数随正文长度增长，
  不通过放大目标字符数限制块数。

用法：uv run python scripts/agent_proofread/plan_chunks.py <卷> [--target-chars 12000]
"""

import argparse
import hashlib
import html
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import jp_align
from epub_package import directory_spine

WRAPPER_SUFFIXES = (
    "Cover",
    "Back_cover",
    "Illustrations",
    "Information",
    "Introduction",
    "Note",
    "Special",
)

CHUNK_DIR = ROOT / ".triage" / "proofread_chunks"
TEMPLATE = ROOT / ".agents/skills/agent-proofread/templates/chapter-agent-prompt.md"
READER_SCOPE = (
    "初读只用本块、Y 和日文；不读 index-X（含规范）、其他包或回执；定位器仅 --side y。"
)
DEFAULT_BATCH_KIB = {"review": 20, "sweep": 24, "audit": 64}


def batch_bytes(plan, stage):
    return plan.get("batch_kib", DEFAULT_BATCH_KIB)[stage] * 1024


def strip_cn(line: str) -> str:
    t = re.sub(r"<rt>(.*?)</rt>", r"〔\1〕", line, flags=re.DOTALL)
    t = re.sub(r"<[^>]+>", "", t)
    return html.unescape(t)


def resolve_text_dir(vol_arg: str) -> tuple[str, Path]:
    vol = jp_align.resolve_vol(vol_arg, ROOT / "EPUB")
    text_dir = ROOT / "EPUB" / vol / "OEBPS" / "Text"
    if not text_dir.is_dir():
        sys.exit(f"正文目录不存在: {text_dir}")
    return vol, text_dir


def content_files(text_dir: Path) -> list[Path]:
    files = []
    for p in directory_spine(text_dir.parent.parent):
        if p.parent != text_dir:
            raise ValueError(f"spine 正文不在 {text_dir}：{p}")
        tail = p.stem.rsplit("-", 1)[-1]  # 作品级包装后缀（带内容序的文件不在此列）
        if tail in WRAPPER_SUFFIXES:
            continue
        files.append(p)
    if not files:
        sys.exit(f"{text_dir} 下没有正文文件")
    return files


class Part:
    """一个块内的一段：file 的 main_start..main_end 行（1 起始，含端点）。"""

    def __init__(self, path: Path, start: int, end: int, total: int) -> None:
        self.path, self.start, self.end, self.total = path, start, end, total

    @property
    def whole(self) -> bool:
        return self.start == 1 and self.end == self.total


class Chunk:
    def __init__(self) -> None:
        self.parts: list[Part] = []
        self.chars = 0

    def add(self, part: Part, chars: int) -> None:
        self.parts.append(part)
        self.chars += chars


def plan(files: list[Path], target: int) -> list[Chunk]:
    chunks: list[Chunk] = []
    cur = Chunk()
    for path in files:
        sizes = [
            len(strip_cn(ln)) for ln in path.read_text(encoding="utf-8").splitlines()
        ]
        total = len(sizes)
        lo = 0
        while lo < total:
            if cur.chars >= target:
                chunks.append(cur)
                cur = Chunk()
            hi, acc = lo, 0
            while hi < total and (acc + sizes[hi] <= target - cur.chars or hi == lo):
                acc += sizes[hi]
                hi += 1
            cur.add(Part(path, lo + 1, hi, total), acc)
            if hi < total:  # 大文件在此切断，主区间无缝，先收块
                chunks.append(cur)
                cur = Chunk()
            lo = hi
    if cur.parts:
        chunks.append(cur)
    return [chunk for chunk in chunks if chunk.chars > 0]


def readable(raw, jp_line):
    """与初读和包外复核共用正文范围；不把空 HTML 标题当作漏译。"""
    return bool(strip_cn(raw).strip() or (jp_line and "<title></title>" not in raw))


def pair_lines(part: Part, aligned_dir: Path, overlap: int) -> list[str]:
    """一段的对照文本行：L<n> CN/JP 成对；无对齐时只列 CN 并在横幅标注兜底。"""
    # splitlines 与 jp_align.paired_lines 口径一致（split("\n") 在文件
    # 末尾换行时多出空元素，会误判行数不等）；迭代上限按实际行数收。
    y_raw = part.path.read_text(encoding="utf-8").splitlines()
    unit = jp_align.unit_code(part.path.name)
    jp = (
        jp_align.paired_lines(aligned_dir, unit, len(y_raw))
        if (aligned_dir and unit)
        else None
    )
    paired = jp is not None
    banner = f"== {part.path.name} 主区间 L{part.start}-L{part.end}"
    banner += "（整文件）" if part.whole else "（ctx 行为重叠上下文，只读不报）"
    if not paired:
        banner += (
            " ※本单元无行号对齐（对齐缺失或行数不等），仅列 CN，日文核对用 locator 兜底"
        )
    out = [banner]
    lo = max(1, part.start - overlap)
    hi = min(part.total, part.end + overlap, len(y_raw))
    for n in range(lo, hi + 1):
        raw = y_raw[n - 1]
        jp_line = jp[n - 1] if paired else None
        if not readable(raw, jp_line):
            continue
        cn = re.sub(r"\s+", "", strip_cn(raw))
        marks = []
        if n < part.start or n > part.end:
            marks.append("ctx")
        if "<h1" in raw or "<h2" in raw:
            marks.append("H")
        prefix = " ".join(marks) + " " if marks else ""
        out.append(f"{prefix}L{n} CN: {cn}")
        if paired:
            out.append(f"{prefix}L{n} JP: {jp_line}")
    return out


def wrap_pairs(lines, limit):
    """仅折长正文，保留主行与 ctx 的读件边界；不折定位用的横幅。"""
    if max(map(len, lines)) <= limit:
        return lines
    note = "# 续行去掉开头的「+ 」或「ctx + 」后无缝接回上行，沿用其 L 行号、语种和主区间归属。"
    if len(note) > limit or any(
        len(row) > limit and row.startswith(("#", "== ")) for row in lines
    ):
        raise ValueError(f"初读行长上限 {limit} 不足以容纳说明或横幅")
    result = [lines[0], note]
    for row in lines[1:]:
        result.append(row[:limit])
        if len(row) > limit:
            prefix = "ctx + " if row.startswith("ctx ") else "+ "
            width = limit - len(prefix)
            result.extend(
                prefix + row[j : j + width] for j in range(limit, len(row), width)
            )
    return result


def pair_text(i, c, code, aligned_dir, overlap, line_chars=None):
    lines = [
        f"# chunk-{i:02d} 中日逐行对照材料（派生自 Y 产物与 ../index-jp/.cache/bw_aligned/{code}）",
        "# 行号=Y 源文件物理行号，两侧一一对应；CN=Y 剥标签文本（ruby 写作 基文〔注音〕，如 空间移动〔Teleport〕）；JP=日文原文同行剥标签文本",
        "# ctx=重叠上下文（只读不报）；H=标题行（h1/h2）；双空行与空 HTML <title> 行已跳过；其余 CN/JP 一空一非空=漏译或行号失配信号，照常列出",
        "# findings 的 file 填各段 == 横幅里的源文件名，line 填 L 行号",
    ]
    for part in c.parts:
        lines.append("")
        lines.extend(pair_lines(part, aligned_dir, overlap))
    if line_chars is not None:
        lines = wrap_pairs(lines, line_chars)
    return os.linesep.join([*lines, ""])


def workflow(*, manual: bool) -> dict:
    """初读沿用主编路由，集中主审不派深编。"""
    if Path.cwd().resolve() != ROOT.resolve():
        raise ValueError("请在本仓库根目录执行")
    from sync.lib_triage import git

    key = "indexy.proofreadRoutes"
    routes = git("config", "--local", "--default", "", "--get", key).decode().split()
    allowed = (1, 2) if manual else (2,)
    if len(routes) not in allowed or len(set(routes)) != len(routes):
        raise ValueError(
            f"请配置两个不同的路由：git config --local {key} '主编路由 深编路由'；"
            "仅派初读时可只配置主编路由"
        )
    if manual:
        return {"mode": "manual", "routes": routes[:1]}
    return {"mode": "full", "routes": routes}


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("vol", help="卷目录名或卷码（如 S1_02）")
    ap.add_argument(
        "--target-chars",
        type=int,
        default=None,
        help="每块目标中文字符数（默认：对照卷 12000，未对齐卷 15000）",
    )
    ap.add_argument("--overlap", type=int, default=10, help="上下文重叠行数")
    ap.add_argument(
        "--line-chars", type=int, help="初读工具的单行字符上限，超长对照正文无损折行"
    )
    args = ap.parse_args()

    try:
        policy = workflow(manual=True)
    except ValueError as exc:
        ap.error(str(exc))
    doc = make_plan(
        args.vol,
        args.target_chars,
        args.overlap,
        line_chars=args.line_chars,
        workflow=policy,
    )
    show(doc)
    return 0


def make_plan(
    volume,
    target_chars,
    overlap,
    folder: Path | None = None,
    *,
    verify=False,
    aligned=None,
    batch_kib=None,
    line_chars=None,
    workflow=None,
):
    """命令行与整轮入口共用一份切块、任务和模板。复验只比对，不重写材料。"""
    if (target_chars is not None and target_chars <= 0) or overlap < 0:
        raise ValueError("目标字符数须为正数，重叠行数不能为负")
    if line_chars is not None and (type(line_chars) is not int or line_chars <= 0):
        raise ValueError("初读行长上限须为正整数")
    if batch_kib is not None and (
        not isinstance(batch_kib, dict)
        or batch_kib.keys() != DEFAULT_BATCH_KIB.keys()
        or any(type(v) is not int or v <= 0 for v in batch_kib.values())
    ):
        raise ValueError("常规审读、补漏和预查的分包目标须为正整数 KiB")
    vol, text_dir = resolve_text_dir(volume)
    files = content_files(text_dir)
    code = jp_align.vol_code(vol)
    if aligned is None:
        aligned = jp_align.aligned_vols(ROOT.parent / "index-jp") if code else {}
    aligned_dir = aligned.get(code) if code else None
    target = target_chars or (12000 if aligned_dir else 15000)
    chunks = plan(files, target)
    if not chunks:
        raise ValueError("正文空，无法派发")
    if aligned_dir and folder is None:
        folder = CHUNK_DIR / str(code)
        folder.mkdir(parents=True, exist_ok=True)
        for stale in folder.glob("chunk-*.txt"):
            stale.unlink()
    skill_call = (
        'skill_view(name="agent-proofread", '
        'file_path="templates/chapter-agent-prompt.md")'
    )
    vol_prefix = vol.split("】")[0] + "】"
    scopes, goals, materials = [], [], {}
    covered = set()
    for i, c in enumerate(chunks, 1):
        parts = []
        for p in c.parts:
            parts.append([p.path.name, p.start, p.end])
            for line in range(p.start, p.end + 1):
                key = (p.path.name, line)
                if key in covered:
                    raise ValueError(f"重复主区间：{key}")
                covered.add(key)
        scopes.append(parts)
        if aligned_dir and folder is not None:
            path = folder / f"chunk-{i:02d}.txt"
            raw = pair_text(i, c, code, aligned_dir, overlap, line_chars).encode()
            if verify:
                if not path.is_file() or path.read_bytes() != raw:
                    raise ValueError(f"对照材料缺失或漂移：{path}")
            else:
                path.write_bytes(raw)
            materials[path.name] = hashlib.sha256(raw).hexdigest()
            goals.append(
                f"先 {skill_call}，按模板通读 {vol_prefix} {path.resolve().as_posix()}。"
                "按横幅主区间报 JSON；仓库只读，定位清单仅写 scratch。"
            )
        else:
            goal = "；".join(
                f"{p.path.resolve().as_posix()} 第 {p.start}-{p.end} 行"
                + ("" if p.whole else f"（前后各约 {overlap} 行为重叠上下文只读不报）")
                for p in c.parts
            )
            run_id = f"{folder.name}/" if folder else ""
            goals.append(
                f"先 {skill_call}，按模板无行号对齐模式通读 {vol_prefix} {run_id}chunk-{i:02}："
                f"{goal}；定位器 --side y，仓库只读，清单仅写 scratch。只返回 JSON。"
            )
    for path in files:
        raw = path.read_bytes()
        if not aligned_dir:
            materials[path.name] = hashlib.sha256(raw).hexdigest()
        for line, text in enumerate(raw.decode().splitlines(), 1):
            if not aligned_dir and line_chars is not None and len(text) > line_chars:
                raise ValueError(
                    f"初读行长超限，不能折写源文件：{path.name}:{line}（{len(text)} 字符）"
                )
            if strip_cn(text) and (path.name, line) not in covered:
                raise ValueError(f"遗漏正文：{path.name}:{line}")

    # 传输即检查每条发现的必填项；类型细节、枚举和引文仍按完整契约验收。
    template = TEMPLATE.read_text(encoding="utf-8")
    m = re.search(r"【output_schema】[^\n]*\n(\{.*?\})\s*$", template, flags=re.DOTALL)
    if not m:
        sys.exit("模板【output_schema】节提取失败，请检查模板尾部格式")
    schema = json.loads(m.group(1))

    def shape(node):
        result = {k: node[k] for k in ("type", "required") if k in node}
        if "items" in node:
            result["items"] = shape(node["items"])
        return result

    transport = shape(schema)
    transport["properties"] = {k: shape(v) for k, v in schema["properties"].items()}
    option = {"option": workflow["routes"][0]} if workflow is not None else {}
    return {
        "vol": vol,
        **({"workflow": workflow} if workflow is not None else {}),
        "target": target,
        "overlap": overlap,
        "paired": bool(aligned_dir),
        "chars": sum(c.chars for c in chunks),
        **({"line_chars": line_chars} if line_chars is not None else {}),
        **({"batch_kib": batch_kib} if batch_kib is not None else {}),
        "scopes": scopes,
        "materials": materials,
        "template": hashlib.sha256(template.strip().encode()).hexdigest(),
        "output_schema": schema,
        "tasks": [
            {**option, "goal": READER_SCOPE + g, "output_schema": transport}
            for g in goals
        ],
    }


def describe(doc):
    tasks = doc["tasks"]
    n = len({part[0] for parts in doc["scopes"] for part in parts})
    print(
        f"{doc['vol']}: {n} 个正文文件 -> {len(tasks)} 块（目标 {doc['target']} 字符/块，共 {doc['chars']} 字符）"
    )
    if "line_chars" in doc:
        print(f"初读行长已核验：每行至多 {doc['line_chars']} 字符（含上下文）。")


def show(doc):
    describe(doc)
    print(
        "以下每行是一个完整 task JSON，原样复制、按波组成 delegate_task 的 tasks 数组即可"
        "（仓库只读，定位清单仅写 scratch；任务内 output_schema 仅为传输约束）："
    )
    for t in doc["tasks"]:
        print(json.dumps(t, ensure_ascii=False, separators=(",", ":")))
    print(
        "\nplan 公共字段 output_schema（完整 schema，供 collect 验收，勿逐块传给任务）:"
    )
    print(json.dumps(doc["output_schema"], ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    sys.exit(main())
