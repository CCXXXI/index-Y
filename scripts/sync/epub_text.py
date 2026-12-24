"""X → Y 转换及其计数、校验共用的文本范围。"""

from pathlib import Path

TEXT_EXT = (".xhtml", ".opf", ".ncx")


def text_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.suffix in TEXT_EXT and p.is_file())
