"""BW 行号对齐共享库：index-jp .cache/bw_aligned pass 卷的注册表与行号直读。

index-jp `scripts/bw_align.py` 复用上游对齐管线，把 BW 分页格式卷重建为与中文侧
日文章节单元（`.cache/bw_aligned/<卷码>/`）。manifest.json 的 pass 是卷级结果，
直读还需排除图片、节序差异，并核对当前译文与日文单元的物理行数。

本库统一各校对流程对该产物的消费（prepare_review 行号直读、proofreading_locate
直读标注、verify_findings 语料并入等）：

- `original_pages(jp_root)`：有原文的卷码 → 正文页面清单；`exempt_vols` 只读显式豁免
- `aligned_vols(jp_root)`：pass 卷注册表 卷码 → 对齐单元目录
- `unit_code(name)`：译文文件名 → 数字单元码或 SP 完整篇名
- `strip_line(line)`：单行 xhtml → 剥 <rt>/标签、归并空白的纯文本
- `jp_at(aligned_dir, unit, line, expected_lines, ctx)`：行号直读 → {line, jp, context}
- `aligned_corpus(jp_root, vol)`：全卷对齐剥标签文本（供逐字核验语料并入）
"""

import html
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
# 卷码：日期形在前，防 S6_10.06.26 被 S\d+_\d+ 截成 S6_10
VOL_RE = re.compile(r"S6_\d{2}\.\d{2}\.\d{2}|S\d+_\d+(?:_\d+)?", re.IGNORECASE)
UNIT_RE = re.compile(rf"({VOL_RE.pattern})-(\d+)(?:_.*)?\.xhtml", re.IGNORECASE)


def _x_tool(filename: str) -> bool:
    """仅在已初始化的子模块中加载上游规则；无 X 时仍可使用独立工具。"""
    tools = ROOT / "index-X/tools"
    if not (tools / filename).is_file():
        return False
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    return True


def _sp_chapters() -> frozenset[str]:
    if not _x_tool("bw_sp.py"):
        return frozenset()
    from bw_sp import SP_CHAPTER_FILES  # ty: ignore[import-not-found]

    return SP_CHAPTER_FILES


def unit_code(name: str) -> str | None:
    """数字单元去掉描述后缀；SP 的下划线属于篇名，保留缓存文件的大小写。"""
    path = Path(name)
    if m := UNIT_RE.fullmatch(path.name):
        return f"{m.group(1).upper()}-{m.group(2)}"
    if path.name.startswith("S1_25-") and path.name in _sp_chapters():
        return path.stem
    return None


def vol_code(name: str) -> str | None:
    """卷目录名（或以其为首段的路径）→ 卷码（【S3_04】创约… → S3_04）。"""
    m = VOL_RE.search(str(name).replace("\\", "/").split("/")[0])
    return m.group(0).upper() if m else None


def resolve_vol(vol_arg: str, root: Path) -> str:
    """卷参数（卷目录全名或卷码，卷码的包裹括号可省）→ root 下唯一匹配目录名。"""
    code = vol_code(vol_arg.strip("[]【】"))
    matches = [
        d.name
        for d in Path(root).iterdir()
        if d.is_dir() and (d.name == vol_arg or (code and vol_code(d.name) == code))
    ]
    if len(matches) != 1:
        sys.exit(
            f"卷参数 {vol_arg!r} 在 {root} 下匹配到 {len(matches)} 个目录: {matches}"
        )
    return matches[0]


def original_pages(jp_root: Path) -> dict[str, list[Path]]:
    """按 index-jp 的正文布局识别原文，不用卷目录、导航或对齐缓存代替正文。"""
    volumes = {}
    for directory in jp_root.iterdir():
        code = vol_code(directory.name)
        if not code or not directory.is_dir():
            continue
        for sub in ("item/xhtml", "text", "EPUB"):
            pages = sorted(
                p
                for p in (directory / sub).glob("*")
                if p.suffix in (".xhtml", ".html") and p.is_file()
            )
            if pages:
                volumes[code] = pages
                break
    return volumes


def exempt_vols(jp_root: str | Path) -> set[str]:
    """读取 index-jp 明确登记的豁免卷码，缺清单时不授予豁免。"""
    path = Path(jp_root) / "no_original.txt"
    if not path.exists():
        return set()
    with path.open(encoding="utf-8-sig") as f:
        return {code for line in f if (code := line.partition("#")[0].strip())}


def aligned_vols(
    jp_root: Path, *, required: bool = False, pages=None
) -> dict[str, Path]:
    """只使用有原文且单元齐全的 pass 卷；门禁不允许降级为检索。"""
    mf = jp_root / ".cache" / "bw_aligned" / "manifest.json"
    if not required and not mf.exists():
        return {}
    m = json.loads(mf.read_text(encoding="utf-8"))
    if not isinstance(m, dict) or not all(
        isinstance(record, dict) for record in m.values()
    ):
        raise ValueError(f"{mf} 格式错误，请重建对齐")
    if pages is None:
        pages = original_pages(jp_root)
    result = {}
    for vol, record in m.items():
        if record.get("status") != "pass":
            continue
        directory = mf.parent / vol
        count = record.get("units")
        files = {p.name for p in directory.glob("*.xhtml") if p.is_file()}
        actual = len(files)
        if vol not in pages or type(count) is not int or not actual or count != actual:
            if required:
                raise ValueError(
                    f"{vol}: 原文缺失或单元不全（manifest {count}，实际 {actual}），请重建对齐"
                )
            continue
        if vol == "S1_25" and files != _sp_chapters():
            if required:
                raise ValueError(f"{vol}: 缓存篇名与 X 的 SP 篇目不符，请重建对齐")
            continue
        result[vol] = directory
    if required and not result:
        raise ValueError(f"{mf} 无可核验 pass 卷")
    return result


def strip_line(line: str) -> str:
    """单行 xhtml → 剥 <rt> 注音、去标签、归并空白的纯文本。"""
    t = re.sub(r"<rt>.*?</rt>", "", line, flags=re.DOTALL)
    t = re.sub(r"<[^>]+>", "", t)
    return html.unescape(re.sub(r"\s+", "", t))


def paired_lines(aligned_dir, unit: str, expected_lines: int) -> list[str] | None:
    """当前译文与单元等长且行序可对照时返回剥标签行，保留空行占位。"""
    if _x_tool("alignment_rules.py"):
        from alignment_rules import PAIR_RULES, TEXTUAL_IMAGE_HEADERS  # ty: ignore[import-not-found]

        if (
            unit.upper() in TEXTUAL_IMAGE_HEADERS
            or PAIR_RULES.get(unit.upper()) == "section-order"
        ):
            return None
    p = Path(aligned_dir) / f"{unit}.xhtml"
    if not p.is_file():
        return None
    lines = p.read_text(encoding="utf-8").splitlines()
    if len(lines) != expected_lines:
        return None
    return [strip_line(ln) for ln in lines]


def jp_at(
    aligned_dir, unit: str, line: int, expected_lines: int, ctx: int = 2
) -> dict | None:
    """行号直读：译文物理行号（1 起）→ {line, jp, context（L行号: 文本）}。"""
    lines = paired_lines(aligned_dir, unit, expected_lines)
    return line_context(lines, line, ctx)


def line_context(lines: list[str] | None, line: int, ctx: int = 2) -> dict | None:
    if lines is None or not (1 <= line <= len(lines)):
        return None
    i = line - 1
    context = []
    for k in range(max(0, i - ctx), min(len(lines), i + ctx + 1)):
        if lines[k]:
            context.append(f"L{k + 1}: {lines[k]}")
    return {"line": line, "jp": lines[i], "context": context}


def locate(lines: list[str], anchors: list[str]) -> int | None:
    """在剥标签行序列中按锚点唯一定位：逐个尝试（调用方按长度降序给），
    返回唯一命中行号（1 起）；无唯一命中返回 None。"""
    for a in anchors:
        found = [i for i, ln in enumerate(lines) if a and a in ln]
        if len(found) == 1:
            return found[0] + 1
    return None


def aligned_corpus(jp_root: Path, vol: str, aligned=None) -> str:
    """全卷对齐剥标签文本拼接（供 jp 引文逐字核验语料并入）；非 pass 卷返回 ""。"""
    if aligned is None:
        aligned = aligned_vols(jp_root)
    d = aligned.get(vol)
    if d is None:
        return ""
    parts = []
    for p in sorted(d.glob("*.xhtml")):
        parts.append(strip_line(p.read_text(encoding="utf-8")))
    return "\n".join(parts)
