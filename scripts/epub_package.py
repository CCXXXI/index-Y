"""EPUB 目录和实际发布包共用的阅读顺序与包内引用检查（只用标准库）。"""

import posixpath
import re
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

CONTAINER = "META-INF/container.xml"
OCF = "{urn:oasis:names:tc:opendocument:xmlns:container}"
OPF = "{http://www.idpf.org/2007/opf}"
XHTML = "application/xhtml+xml"
XML_ROOTS = {
    ".opf": OPF + "package",
    ".xhtml": "{http://www.w3.org/1999/xhtml}html",
    ".ncx": "{http://www.daisy.org/z3986/2005/ncx/}ncx",
    ".svg": "{http://www.w3.org/2000/svg}svg",
}


def xml(name: str, data: bytes) -> ET.Element:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"{name}: {exc}") from exc
    expected = (
        OCF + "container"
        if name == CONTAINER
        else XML_ROOTS.get(posixpath.splitext(name)[1])
    )
    if expected and root.tag != expected:
        raise ValueError(f"{name}: 根元素应为 {expected}")
    return root


def local_target(source: str, href: str) -> tuple[str, str] | None:
    """以包根为边界解析相对 URL；外部链接不访问。"""
    url = urlsplit(href)
    if url.scheme or url.netloc:
        return None
    path = unquote(url.path, errors="strict")
    target = (
        posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
        if path
        else source
    )
    if not target or target.startswith(("/", "../")) or target == ".." or "\\" in path:
        raise ValueError(f"{source}: 非法包内路径 {href!r}")
    return target, unquote(url.fragment, errors="strict")


def spine_files(names: set[str], read: Callable[[str], bytes]) -> list[str]:
    """按唯一 rootfile → manifest → spine 取有序正文，禁止缺件、重号与遗漏。"""
    if CONTAINER not in names:
        raise ValueError(f"缺少 {CONTAINER}")
    container = xml(CONTAINER, read(CONTAINER))
    roots = container.findall(f"{OCF}rootfiles/{OCF}rootfile")
    if len(roots) != 1 or roots[0].get("media-type") != "application/oebps-package+xml":
        raise ValueError(f"{CONTAINER}: 需要唯一的 OPF 入口")
    opf = roots[0].get("full-path", "")
    if not opf.endswith(".opf") or opf not in names:
        raise ValueError(f"{CONTAINER}: OPF 路径无效 {opf!r}")
    package = xml(opf, read(opf))
    manifests = package.findall(OPF + "manifest")
    spines = package.findall(OPF + "spine")
    if len(manifests) != 1 or len(spines) != 1:
        raise ValueError(f"{opf}: 需要唯一的 manifest 和 spine")
    items: dict[str, str] = {}
    resources: set[str] = set()
    nav = set()
    for item in manifests[0].findall(OPF + "item"):
        key, href = item.get("id", ""), item.get("href", "")
        ref = local_target(opf, href)
        if not key or key in items or not href or not ref or ref[1]:
            raise ValueError(f"{opf}: manifest id/href 非法或重复 {key!r} {href!r}")
        name = ref[0]
        if name not in names or name in resources:
            raise ValueError(f"{opf}: 资源缺失或重复 {name}")
        if name.endswith(".xhtml") != (item.get("media-type") == XHTML):
            raise ValueError(f"{opf}: XHTML 媒体类型不符 {name}")
        if "nav" in item.get("properties", "").split():
            nav.add(name)
        resources.add(name)
        items[key] = name
    files = {n for n in names if not n.startswith("META-INF/")} - {"mimetype", opf}
    if files != resources:
        raise ValueError(
            f"{opf}: 资源与 manifest 不一致 {sorted(files ^ resources)[:10]}"
        )
    spine = spines[0]
    if "toc" in spine.attrib and not items.get(spine.attrib["toc"], "").endswith(
        ".ncx"
    ):
        raise ValueError(f"{opf}: spine 的 toc 无效")
    ordered = []
    for ref_item in spine.findall(OPF + "itemref"):
        key = ref_item.get("idref", "")
        name = items.get(key, "")
        if not name.endswith(".xhtml") or name in ordered:
            raise ValueError(f"{opf}: spine idref 非法或重复 {key!r}")
        ordered.append(name)
    if not ordered or len(nav) != 1 or not next(iter(nav)).endswith(".xhtml"):
        raise ValueError(f"{opf}: 缺少阅读顺序或唯一导航文档")
    missing = {n for n in names if n.endswith(".xhtml")} - nav - set(ordered)
    if missing:
        raise ValueError(f"{opf}: spine 遗漏 {sorted(missing)}")
    return [name for name in ordered if name not in nav]


def directory_spine(volume: Path) -> list[Path]:
    names = {p.relative_to(volume).as_posix() for p in volume.rglob("*") if p.is_file()}
    return [
        volume / name
        for name in spine_files(names, lambda n: (volume / n).read_bytes())
    ]


def css_links(css: str) -> Iterator[str]:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    for match in re.finditer(
        r"""(?:url\(\s*|@import\s+)(?:"([^"]*)"|'([^']*)'|([^)'"\s]+))""",
        css,
        re.IGNORECASE,
    ):
        yield match[1] or match[2] or match[3] or ""


def validate_epub(path: Path) -> None:
    """检查最终 ZIP 而非打包前目录。对包内文档解析 XML，核对资源及片段。"""
    with zipfile.ZipFile(path) as book:
        names = set(book.namelist())
        if not names or len(names) != len(book.infolist()):
            raise ValueError(f"{path.name}: 空包或重复条目")
        if bad := book.testzip():
            raise ValueError(f"{path.name}: CRC 错误 {bad}")
        first = book.infolist()[0]
        if (
            first.filename != "mimetype"
            or first.compress_type != zipfile.ZIP_STORED
            or first.header_offset
            or first.extra
            or book.read(first) != b"application/epub+zip"
        ):
            raise ValueError(f"{path.name}: mimetype 错误")
        spine_files(names, book.read)
        ids: dict[str, set[str]] = {}
        refs: list[tuple[str, str]] = []
        for name in sorted(names):
            suffix = posixpath.splitext(name)[1]
            if suffix == ".css":
                refs.extend(
                    (name, link) for link in css_links(book.read(name).decode("utf-8"))
                )
            elif suffix in XML_ROOTS or suffix == ".xml":
                ids[name] = set()
                for node in xml(name, book.read(name)).iter():
                    key = node.get("id")
                    if key is not None:
                        if not key or key in ids[name]:
                            raise ValueError(f"{name}: 空或重复 id {key!r}")
                        ids[name].add(key)
                    for attr, value in node.items():
                        if attr.rsplit("}", 1)[-1] in {
                            "src",
                            "href",
                            "poster",
                            "data",
                            "refines",
                        }:
                            refs.append((name, value))
                    css = node.get("style", "")
                    if node.tag.rsplit("}", 1)[-1] == "style":
                        css += node.text or ""
                    if css:
                        refs.extend((name, link) for link in css_links(css))
        for source, link in refs:
            ref = local_target(source, link)
            if ref is None:
                continue
            target, fragment = ref
            if (
                not link
                or target not in names
                or (fragment and fragment not in ids.get(target, set()))
            ):
                raise ValueError(f"{path.name}: {source} 引用不存在 {link!r}")
