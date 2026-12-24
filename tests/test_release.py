import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import package_release
from scripts.agent_proofread import plan_chunks

CHAPTER = '<html xmlns="http://www.w3.org/1999/xhtml"><body><p id="p">正文&amp;测试</p></body></html>'
OPF = """<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
<manifest>
<item id="a" href="Text/chapter.xhtml" media-type="application/xhtml+xml"/>
<item id="b" href="Text/z%20first.xhtml" media-type="application/xhtml+xml"/>
<item id="c" href="Text/S1_01-Cover.xhtml" media-type="application/xhtml+xml"/>
<item id="nav" href="../nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
</manifest>
<spine><itemref idref="c"/><itemref idref="b"/><itemref idref="a"/></spine></package>"""


def make_volume(root: Path) -> Path:
    volume = root / "【S1_01】测试卷"
    (volume / "META-INF").mkdir(parents=True)
    (volume / "OEBPS" / "Text").mkdir(parents=True)
    (volume / "mimetype").write_bytes(b"application/epub+zip")
    (volume / "META-INF/container.xml").write_text(
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        encoding="utf-8",
    )
    (volume / "OEBPS/book.opf").write_text(OPF, encoding="utf-8")
    for name in ("chapter.xhtml", "S1_01-Cover.xhtml", "z first.xhtml"):
        (volume / "OEBPS/Text" / name).write_text(CHAPTER, encoding="utf-8")
    (volume / "nav.xhtml").write_text(
        CHAPTER.replace("正文", '<a href="OEBPS/Text/chapter.xhtml#p">正文</a>'),
        encoding="utf-8",
    )
    return volume


def test_package_epub_writes_required_mimetype_layout(tmp_path: Path) -> None:
    volume = make_volume(tmp_path)
    destination = tmp_path / "book.epub"

    package_release.package_epub(volume, destination)

    with zipfile.ZipFile(destination) as archive:
        first = archive.infolist()[0]
        assert first.filename == "mimetype"
        assert first.compress_type == zipfile.ZIP_STORED
        assert first.header_offset == 0
        assert archive.read("mimetype") == b"application/epub+zip"
        assert archive.read("OEBPS/Text/chapter.xhtml") == CHAPTER.encode()

    data = destination.read_bytes()
    assert data[:4] == b"PK\x03\x04"
    compression = struct.unpack_from("<H", data, 8)[0]
    name_length, extra_length = struct.unpack_from("<HH", data, 26)
    assert compression == zipfile.ZIP_STORED
    assert data[30 : 30 + name_length] == b"mimetype"
    assert extra_length == 0


def test_package_epub_preserves_nested_mimetype_resources(tmp_path: Path) -> None:
    volume = make_volume(tmp_path)
    (volume / "OEBPS" / "mimetype").write_bytes(b"nested resource")
    (volume / "OEBPS/book.opf").write_text(
        OPF.replace(
            "</manifest>",
            '<item id="resource" href="mimetype" media-type="application/octet-stream"/></manifest>',
        ),
        encoding="utf-8",
    )
    destination = tmp_path / "book.epub"

    package_release.package_epub(volume, destination)

    with zipfile.ZipFile(destination) as archive:
        assert "OEBPS/mimetype" in archive.namelist()
        assert archive.read("OEBPS/mimetype") == b"nested resource"
        assert archive.namelist().count("mimetype") == 1


def test_planner_uses_spine_after_wrapper_filter(tmp_path):
    volume = make_volume(tmp_path)
    files = plan_chunks.content_files(volume / "OEBPS/Text")
    assert [p.name for p in files] == ["z first.xhtml", "chapter.xhtml"]


@pytest.mark.parametrize(
    "bad",
    [
        OPF.replace('idref="b"', 'idref="missing"'),
        OPF.replace('idref="b"', 'idref="a"'),
        OPF.replace('id="b"', 'id="a"'),
        OPF.replace('<itemref idref="a"/>', ""),
        OPF.replace("Text/chapter.xhtml", "Text/missing.xhtml"),
        OPF.replace("Text/chapter.xhtml", "../../outside.xhtml"),
    ],
)
def test_broken_spine_blocks_planning_and_release(tmp_path, bad):
    volume = make_volume(tmp_path / "EPUB")
    (volume / "OEBPS/book.opf").write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError):
        plan_chunks.content_files(volume / "OEBPS/Text")
    with pytest.raises(ValueError):
        package_release.package_release(volume.parent, tmp_path / "build", "v-test")


@pytest.mark.parametrize(
    "bad",
    [
        "&",
        '<img src="missing.jpg"/>',
        '<a href="#absent"/>',
        '<p id="p"/>',
        '<p style="background:url(lost.png)"/>',
    ],
)
def test_release_rejects_corrupt_xml_or_internal_reference(tmp_path, bad):
    volume = make_volume(tmp_path / "EPUB")
    (volume / "OEBPS/Text/chapter.xhtml").write_text(
        CHAPTER.replace("&amp;", bad), encoding="utf-8"
    )
    build = tmp_path / "build"
    with pytest.raises(ValueError):
        package_release.package_release(volume.parent, build, "v-test")
    assert not list(build.glob("*.zip")) and not list(build.glob("*.epub"))


@pytest.mark.parametrize("kind", ["container", "mimetype", "extra", "stylesheet"])
def test_failed_release_preserves_previous_build(tmp_path, kind):
    volume = make_volume(tmp_path / "EPUB")
    build = tmp_path / "build"
    package_release.package_release(volume.parent, build, "v-test")
    before = {p.name: p.read_bytes() for p in build.iterdir()}
    if kind == "container":
        (volume / "META-INF/container.xml").write_text("<container/>", encoding="utf-8")
    elif kind == "mimetype":
        (volume / "mimetype").write_bytes(b"text/plain")
    elif kind == "extra":
        (volume / "OEBPS/Text/extra.xhtml").write_text(CHAPTER, encoding="utf-8")
    else:
        (volume / "OEBPS/book.opf").write_text(
            OPF.replace(
                "</manifest>",
                '<item id="css" href="style.css" media-type="text/css"/></manifest>',
            ),
            encoding="utf-8",
        )
        (volume / "OEBPS/style.css").write_text(
            'p { background: url("missing.png"); }', encoding="utf-8"
        )
    with pytest.raises(ValueError):
        package_release.package_release(volume.parent, build, "v-test")
    assert {p.name: p.read_bytes() for p in build.iterdir()} == before


def test_package_release_preserves_aggregate_zip(tmp_path: Path) -> None:
    epub_root = tmp_path / "EPUB"
    volume = make_volume(epub_root)
    build = tmp_path / "build"

    package_release.package_release(epub_root, build, "v-test")

    epub = build / f"{volume.name}.epub"
    aggregate = build / "index-Y-v-test.zip"
    assert epub.is_file()
    with zipfile.ZipFile(aggregate) as archive:
        assert archive.namelist() == [epub.name]
        assert archive.read(epub.name) == epub.read_bytes()


def test_cli_builds_release(tmp_path: Path) -> None:
    epub_root = tmp_path / "EPUB"
    volume = make_volume(epub_root)
    build = tmp_path / "build"
    script = Path(__file__).resolve().parents[1] / "scripts" / "package_release.py"

    subprocess.run(
        [sys.executable, str(script), str(epub_root), str(build), "v-test"],
        check=True,
        cwd=tmp_path,
    )

    assert (build / f"{volume.name}.epub").is_file()
    assert (build / "index-Y-v-test.zip").is_file()
