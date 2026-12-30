from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import types
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[1]
SYNC = REPO / "scripts" / "sync"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(f"{name}_{uuid.uuid4().hex}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_lib(root: Path, monkeypatch: pytest.MonkeyPatch):
    lib = load_module("test_sync_lib_triage", SYNC / "lib_triage.py")
    monkeypatch.setattr(lib, "repo_root", lambda: str(root))
    monkeypatch.setattr(lib, "STATE_DIR", str(root / ".triage"))
    monkeypatch.setitem(sys.modules, "lib_triage", lib)
    return lib


def git(cwd: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True
    ).stdout


def init_repo(path: Path) -> None:
    path.mkdir(parents=True)
    git(path, "init", "-q")


@pytest.mark.wsl_fast
def test_repo_root_reuses_lookup_until_working_directory_changes(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    x = root / "index-X"
    init_repo(root)
    init_repo(x)
    (root / "scripts").mkdir()
    monkeypatch.chdir(root / "scripts")
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        lib = load_module("test_sync_root", SYNC / "lib_triage.py")
        assert Path(lib.repo_root()) == root
        assert Path(lib.x_repo()) == x
        assert run.call_count == 1

        monkeypatch.chdir(x)
        assert Path(lib.repo_root()) == x
        assert Path(lib.repo_root()) == x
        assert run.call_count == 2


def make_x_repo(root: Path) -> tuple[Path, Path, str]:
    init_repo(root)
    xrepo = root / "index-X"
    init_repo(xrepo)
    source = xrepo / "EPUB" / "Vol" / "chapter.xhtml"
    source.parent.mkdir(parents=True)
    source.write_text("HEAD content\n", encoding="utf-8", newline="\n")
    git(xrepo, "add", "EPUB/Vol/chapter.xhtml")
    git(
        xrepo,
        "-c",
        "user.name=sync-test",
        "-c",
        "user.email=sync-test@example.invalid",
        "commit",
        "-q",
        "-m",
        "fixture",
    )
    head = git(xrepo, "rev-parse", "HEAD").decode().strip()
    return xrepo, source, head


def load_jp_check(base: Path, monkeypatch: pytest.MonkeyPatch, units=1):
    root = base / "super"
    init_repo(root)
    aligned = base / "index-jp" / ".cache" / "bw_aligned"
    adir = aligned / "S1_01"
    adir.mkdir(parents=True)
    (aligned / "manifest.json").write_text(
        json.dumps({"S1_01": {"status": "pass", "units": units}}), encoding="utf-8"
    )
    (adir / "S1_01-1.xhtml").write_text("jp1\njp2\n", encoding="utf-8")
    page = base / "index-jp/【S1_01】fixture/text/source.html"
    page.parent.mkdir(parents=True)
    page.write_text("jp1\njp2\n", encoding="utf-8")
    load_lib(root, monkeypatch)
    jp_align = load_module("test_sync_jp_align", REPO / "scripts" / "jp_align.py")
    monkeypatch.setitem(sys.modules, "jp_align", jp_align)
    fake_rules = types.ModuleType("alignment_rules")
    fake_rules.__dict__["PAIR_RULES"] = {}
    fake_rules.__dict__["TEXTUAL_IMAGE_HEADERS"] = frozenset()
    monkeypatch.setitem(sys.modules, "alignment_rules", fake_rules)
    check = load_module("test_sync_jp_check", SYNC / "check_y_jp_alignment.py")
    monkeypatch.setattr(sys, "argv", [str(SYNC / "check_y_jp_alignment.py")])
    return root, check


@pytest.mark.parametrize(
    "failure", ["missing", "empty", "partial", "no-files", "exception", "other-unit"]
)
@pytest.mark.wsl_fast
def test_gate_requires_complete_alignment(tmp_path, monkeypatch, failure):
    root, check = load_jp_check(tmp_path, monkeypatch, 2 if failure == "partial" else 1)
    folder = root / "EPUB" / "【S1_01】fixture" / "OEBPS/Text"
    folder.mkdir(parents=True)
    (folder / "S1_01-1_a.xhtml").write_text("y1\ny2\n", encoding="utf-8")
    cache = tmp_path / "index-jp/.cache/bw_aligned"
    if failure == "missing":
        (cache / "manifest.json").unlink()
    elif failure == "empty":
        (cache / "manifest.json").write_text("{}", encoding="utf-8")
    elif failure == "no-files":
        (cache / "S1_01/S1_01-1.xhtml").unlink()
    elif failure == "other-unit":
        (folder / "S1_01-2_c.xhtml").write_text("缺少日文单元", encoding="utf-8")
    elif failure == "exception":
        sys.modules["alignment_rules"].__dict__["PAIR_RULES"]["S1_01-1"] = (
            "right-wrapper"
        )
        (folder / "S1_01-1_a.xhtml").write_text("y1\n", encoding="utf-8")
    assert check.main() == 1


@pytest.mark.wsl_fast
def test_sp_direct_lookup_and_gate_use_exact_named_chapters(tmp_path, monkeypatch):
    root, check = load_jp_check(tmp_path, monkeypatch)
    jp = check.jp_align
    monkeypatch.setattr(jp, "ROOT", root)
    tools = root / "index-X/tools"
    tools.mkdir(parents=True)
    (tools / "bw_sp.py").touch()
    sp = types.ModuleType("bw_sp")
    names = frozenset({"S1_25-Mark_Space.xhtml", "S1_25-Afterwords.xhtml"})
    sp.__dict__["SP_CHAPTER_FILES"] = names
    monkeypatch.setitem(sys.modules, "bw_sp", sp)
    page = tmp_path / "index-jp/【S1_25】SP/item/xhtml/p-002.xhtml"
    page.parent.mkdir(parents=True)
    page.write_text("原文", encoding="utf-8")
    cache = tmp_path / "index-jp/.cache/bw_aligned/S1_25"
    cache.mkdir()
    (cache.parent / "manifest.json").write_text(
        json.dumps({"S1_25": {"status": "pass", "units": len(names)}}), encoding="utf-8"
    )
    folder = root / "EPUB/【S1_25】SP/OEBPS/Text"
    folder.mkdir(parents=True)
    for name in names:
        (cache / name).write_text(f"<p>{name}</p>\n", encoding="utf-8")
        (folder / name).write_text("译文\n", encoding="utf-8")
        unit = jp.unit_code(f"OEBPS/Text/{name}")
        assert unit == Path(name).stem
        assert jp.jp_at(cache, unit, 1, 1)["jp"] == name
    for other in ("S1_25-Cover", "S1_25-Mark_Space_extra", "S2_11-Afterwords"):
        assert jp.unit_code(other + ".xhtml") is None
    assert check.main() == 0
    story = folder / "S1_25-Mark_Space.xhtml"
    story.write_text("多了\n一行\n", encoding="utf-8")
    assert check.main() == 1
    story.write_text("译文\n", encoding="utf-8")
    wrong = story.rename(folder / "S1_25-Mark_Space_extra.xhtml")
    assert check.main() == 1
    wrong.rename(story)
    (cache / story.name).rename(cache / "S1_25-Other.xhtml")
    assert not jp.aligned_vols(tmp_path / "index-jp")
    assert check.main() == 1


@pytest.mark.wsl_fast
def test_assert_x_clean_rejects_untracked_epub_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "repo"
    xrepo, _, _ = make_x_repo(root)
    orphan = xrepo / "EPUB" / "Vol" / "orphan.xhtml"
    orphan.write_text("not in HEAD\n", encoding="utf-8")
    lib = load_lib(root, monkeypatch)

    with pytest.raises(RuntimeError, match="index-X/EPUB"):
        lib.assert_x_clean()


@pytest.mark.wsl_fast
def test_update_x_rejects_head_mismatch_before_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "repo"
    _, _, old_head = make_x_repo(root)
    lib = load_lib(root, monkeypatch)
    state = {"head": old_head}
    monkeypatch.setattr(lib, "x_head", lambda: state["head"])
    rendered = False
    fake_x2y = types.ModuleType("x2y")

    def render() -> None:
        nonlocal rendered
        rendered = True

    fake_x2y.__dict__["x2y"] = render
    monkeypatch.setitem(sys.modules, "x2y", fake_x2y)
    update = load_module("test_sync_update_x", SYNC / "update_x.py")
    monkeypatch.setattr(update, "ensure_x", lambda: None)
    monkeypatch.setattr(update, "pin_sha", lambda: old_head)
    monkeypatch.setattr(update, "x_head", lambda: state["head"])
    monkeypatch.setattr(update, "set_sync_ref", lambda _name: None)
    target = "b" * 40

    def fake_gitx(*args: str) -> bytes:
        if args[0] == "rev-parse":
            return f"{target}\n".encode()
        return b""

    monkeypatch.setattr(update, "gitx", fake_gitx)
    monkeypatch.setattr(
        sys, "argv", [str(SYNC / "update_x.py"), "--ref", "origin/master"]
    )
    with pytest.raises(RuntimeError, match="HEAD"):
        update.main()
    assert not rendered


@pytest.mark.wsl_fast
def test_freshness_checks_full_tree_and_exposes_reusable_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "repo"
    xrepo, source, _ = make_x_repo(root)
    yfile = root / "EPUB" / "Vol" / "chapter.xhtml"
    yfile.parent.mkdir(parents=True)
    yfile.write_bytes(source.read_bytes())
    x_image = xrepo / "EPUB" / "Vol" / "cover.png"
    x_image.write_bytes(b"new-image")
    git(xrepo, "add", "EPUB/Vol/cover.png")
    git(
        xrepo,
        "-c",
        "user.name=sync-test",
        "-c",
        "user.email=sync-test@example.invalid",
        "commit",
        "-q",
        "-m",
        "add image",
    )
    (root / "EPUB" / "Vol" / "cover.png").write_bytes(b"old-image")
    (root / "EPUB" / "Vol" / "orphan.xhtml").write_text("not in X\n", encoding="utf-8")
    lib = load_lib(root, monkeypatch)
    fake_x2y = types.ModuleType("x2y")
    fake_x2y.__dict__["fixed"] = lambda _vol, content: content
    monkeypatch.setitem(sys.modules, "x2y", fake_x2y)
    check = load_module("test_sync_tree_check", SYNC / "check_y_freshness.py")
    monkeypatch.setattr(check, "ensure_x", lambda: None)
    monkeypatch.setattr(sys, "argv", [str(SYNC / "check_y_freshness.py")])

    assert check.main() == 1

    (xrepo / "EPUB" / "Vol" / "missing.xhtml").write_text(
        "missing in Y\n", encoding="utf-8"
    )
    assert lib.freshness_errors(str(root), fake_x2y.fixed) == [
        ("Vol/cover.png", "二进制内容不一致"),
        ("Vol/missing.xhtml", "Y 缺失"),
        ("Vol/orphan.xhtml", "Y 额外"),
    ]


def test_freshness_matches_x2y_case_sensitive_text_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "repo"
    for side in ("index-X/EPUB", "EPUB"):
        target = root / side / "Vol" / "upper.XHTML"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("old\n", encoding="utf-8")
    lib = load_lib(root, monkeypatch)

    assert lib.freshness_errors(str(root), lambda _vol, _text: "new\n") == []


def test_freshness_checks_y_bytes_against_rendered_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "repo"
    x_file = root / "index-X" / "EPUB" / "Vol" / "chapter.xhtml"
    y_file = root / "EPUB" / "Vol" / "chapter.xhtml"
    x_file.parent.mkdir(parents=True)
    y_file.parent.mkdir(parents=True)
    # X 合法 CRLF 检出时 x2y 仍按通用换行读入并写出 LF 字节。
    x_file.write_bytes("<p>一行</p>\r\n<p>二行</p>\r\n".encode())
    lf = "<p>一行</p>\n<p>二行</p>\n".encode()
    y_file.write_bytes(lf)
    lib = load_lib(root, monkeypatch)

    def fixed(_vol: str, text: str) -> str:
        return text

    assert lib.freshness_errors(str(root), fixed) == []

    y_file.write_bytes(lf.replace(b"\n", b"\r\n"))
    assert lib.freshness_errors(str(root), fixed) == [
        ("Vol/chapter.xhtml", "换行不一致")
    ]

    y_file.write_bytes(lf.replace(b"\n", b"\r"))
    assert lib.freshness_errors(str(root), fixed) == [
        ("Vol/chapter.xhtml", "换行不一致")
    ]

    y_file.write_bytes("<p>改动</p>\r\n".encode())
    assert lib.freshness_errors(str(root), fixed) == [
        ("Vol/chapter.xhtml", "内容不一致")
    ]


@pytest.mark.parametrize("backup_name", ["rules_backup", "rules_backup.tmp"])
def test_stranded_rules_backup_blocks_finish_without_data_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backup_name: str
):
    root = tmp_path / "repo"
    rules = root / "rules"
    rules.mkdir(parents=True)
    current = rules / "_common.tsv"
    current.write_text("current rules\n", encoding="utf-8")
    backup_file = root / ".triage" / backup_name / "new.tsv"
    backup_file.parent.mkdir(parents=True)
    backup_file.write_text("sole copy of old in-flight rules\n", encoding="utf-8")
    load_lib(root, monkeypatch)
    run_all = load_module("test_sync_backup_guard", SYNC / "run_all.py")
    calls: list[str] = []

    monkeypatch.setattr(run_all, "run", lambda script, *args: calls.append(script))
    with pytest.raises(SystemExit, match="rules_backup"):
        run_all.finish()
    assert backup_file.read_text(encoding="utf-8") == (
        "sole copy of old in-flight rules\n"
    )
    assert current.read_text(encoding="utf-8") == "current rules\n"
    assert calls == []


@pytest.mark.wsl_fast
def test_sync_with_stranded_rules_backup_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "repo"
    init_repo(root)
    backup = root / ".triage" / "rules_backup"
    backup.mkdir(parents=True)
    (backup / "new.tsv").write_text("sole copy\n", encoding="utf-8")
    load_lib(root, monkeypatch)
    run_all = load_module("test_sync_backup_update_guard", SYNC / "run_all.py")
    monkeypatch.setattr(run_all, "repo_root", lambda: str(root))
    monkeypatch.setattr(run_all, "x_head", lambda: "a" * 40)
    monkeypatch.setattr(run_all, "pin_sha", lambda: "a" * 40)
    monkeypatch.setattr(
        run_all.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 0, stdout="", stderr=""
        ),
    )
    calls = []
    monkeypatch.setattr(run_all, "run", lambda *args: calls.append(args))

    with pytest.raises(SystemExit, match="rules_backup"):
        run_all.update_x(None)
    assert calls == []


@pytest.mark.parametrize(
    "recognized_volume", [False, True], ids=["missing-volume", "zero-pairs"]
)
@pytest.mark.wsl_fast
def test_jp_alignment_rejects_missing_pass_volume_and_zero_pairs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recognized_volume: bool,
):
    root, check = load_jp_check(tmp_path, monkeypatch)
    volume = "【S1_01】fixture" if recognized_volume else "【卷一】new-name"
    (root / "EPUB" / volume / "OEBPS" / "Text").mkdir(parents=True)

    assert check.main() == 1
    assert "S1_01" in capsys.readouterr().out


@pytest.mark.wsl_fast
def test_jp_alignment_rejects_missing_numeric_unit_with_matched_sibling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    root, check = load_jp_check(tmp_path, monkeypatch, 2)
    ytext = root / "EPUB" / "【S1_01】fixture" / "OEBPS" / "Text"
    ytext.mkdir(parents=True)
    (ytext / "S1_01-1_correct.xhtml").write_text("y1\ny2\n", encoding="utf-8")
    aligned = root.parent / "index-jp" / ".cache" / "bw_aligned" / "S1_01"
    (aligned / "S1_01-2.xhtml").write_text("missing\n", encoding="utf-8")

    assert check.main() == 1
    assert "S1_01-2" in capsys.readouterr().out


@pytest.mark.wsl_fast
def test_jp_alignment_allows_registered_numeric_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, check = load_jp_check(tmp_path, monkeypatch, 2)
    ytext = root / "EPUB" / "【S1_01】fixture" / "OEBPS" / "Text"
    ytext.mkdir(parents=True)
    (ytext / "S1_01-1_correct.xhtml").write_text("y1\ny2\n", encoding="utf-8")
    aligned = root.parent / "index-jp" / ".cache" / "bw_aligned" / "S1_01"
    (aligned / "S1_01-08.xhtml").write_text("author profile\n", encoding="utf-8")

    assert check.main() == 0


@pytest.mark.wsl_fast
def test_jp_alignment_uses_exact_unit_code_on_prefix_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    root, check = load_jp_check(tmp_path, monkeypatch)
    ytext = root / "EPUB" / "【S1_01】fixture" / "OEBPS" / "Text"
    ytext.mkdir(parents=True)
    wrong = ytext / "S1_01-10_other.xhtml"
    correct = ytext / "S1_01-1_correct.xhtml"
    wrong.write_text("wrong1\nwrong2\n", encoding="utf-8")
    correct.write_text("correct1\ncorrect2\ncorrect3\n", encoding="utf-8")
    real_listdir = check.os.listdir

    def ordered_listdir(path):
        if Path(path) == ytext:
            return [wrong.name, correct.name]
        return real_listdir(path)

    monkeypatch.setattr(check.os, "listdir", ordered_listdir)
    assert check.main() == 1
    assert correct.name in capsys.readouterr().out


@pytest.mark.wsl_fast
def test_jp_alignment_skips_unpaired_nonnumeric_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, check = load_jp_check(tmp_path, monkeypatch, 2)
    ytext = root / "EPUB" / "【S1_01】fixture" / "OEBPS" / "Text"
    ytext.mkdir(parents=True)
    (ytext / "S1_01-1_correct.xhtml").write_text("y1\ny2\n", encoding="utf-8")
    aligned = root.parent / "index-jp" / ".cache" / "bw_aligned" / "S1_01"
    (aligned / "S1_01-fm01.xhtml").write_text("front matter\n", encoding="utf-8")

    assert check.main() == 0
