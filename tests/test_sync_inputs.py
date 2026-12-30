"""渲染输入完整性门禁：稀疏/隐藏 X、忽略或隐藏规则、提交规则集自洽与干净重建。"""

import shutil
from pathlib import Path

import pytest
from test_sync_transaction import CHAPTER, advance, aligned_repo, git, run

__all__ = ["aligned_repo"]


def combined(result) -> str:
    return result.stdout + result.stderr


def clean_rebuild_status(repo_path: Path, tmp_path: Path, name: str) -> str:
    """从提交树另检出完整仓库与完整 X，重跑 x2y 后返回 EPUB 工作区差异。"""
    dst = tmp_path / name
    git(repo_path, "clone", "-q", str(repo_path), str(dst))
    shutil.rmtree(dst / "index-X")
    git(
        dst,
        "clone",
        "-q",
        "--no-checkout",
        str(repo_path / "index-X"),
        str(dst / "index-X"),
    )
    pin = git(dst, "ls-tree", "HEAD", "--", "index-X").decode().split()[2]
    git(dst / "index-X", "checkout", "-q", "--detach", pin)
    rendered = run(dst, "x2y.py")
    assert rendered.returncode == 0, combined(rendered)
    return git(
        dst, "status", "--porcelain", "--untracked-files=all", "--", "EPUB"
    ).decode("utf-8")


def apply_sparse_x(x: Path) -> None:
    git(x, "config", "core.sparseCheckout", "true")
    sparse = x / ".git/info/sparse-checkout"
    sparse.parent.mkdir(parents=True, exist_ok=True)
    sparse.write_text("/*\n!/EPUB/旧卷/art.jpg\n", encoding="utf-8")
    git(x, "read-tree", "-mu", "HEAD")


@pytest.mark.wsl_fast
def test_control_sync_and_clean_rebuild(aligned_repo: Path, tmp_path: Path):
    advance(aligned_repo, "新词")
    assert run(aligned_repo, "run_all.py").returncode == 0
    result = run(aligned_repo, "run_all.py", "--finish")
    assert result.returncode == 0, combined(result)
    assert run(aligned_repo, "check_y_freshness.py").returncode == 0
    assert run(aligned_repo, "check_y_freshness.py", "--committed").returncode == 0
    assert clean_rebuild_status(aligned_repo, tmp_path, "rebuild") == ""


@pytest.mark.wsl_fast
def test_visible_inflight_rules_allowed(aligned_repo: Path):
    repo_path = aligned_repo
    extra = repo_path / "rules/旧卷.tsv"
    extra.write_text("旧\t新\t注释\n原文\t在途\t\n", encoding="utf-8")
    assert run(repo_path, "x2y.py").returncode == 0
    result = run(repo_path, "check_y_freshness.py")
    assert result.returncode == 0, combined(result)
    assert run(repo_path, "check_y_freshness.py", "--committed").returncode == 0
    # 在途规则按设计延迟为随后的规则提交：纯上游原子提交完成，在途规则与效果保留。
    result = run(repo_path, "run_all.py", "--finish")
    assert result.returncode != 0
    assert "在途" in (repo_path / "rules/旧卷.tsv").read_text(encoding="utf-8")
    assert run(repo_path, "check_y_freshness.py").returncode == 0


@pytest.mark.wsl_fast
def test_ignored_new_rule_blocks_gates_and_commit_not_reproducible(
    aligned_repo: Path, tmp_path: Path
):
    repo_path = aligned_repo
    exclude = repo_path / ".git/info/exclude"
    exclude.write_text(
        exclude.read_text(encoding="utf-8") + "rules/*.tsv\n", encoding="utf-8"
    )
    extra = repo_path / "rules/旧卷.tsv"
    extra.write_text("旧\t新\t注释\n原文\t忽略生效\t\n", encoding="utf-8")
    assert run(repo_path, "x2y.py").returncode == 0
    git(repo_path, "add", "-A")
    assert b"rules/\xe6\x97\xa7\xe5\x8d\xb7.tsv" not in git(
        repo_path, "ls-files", "--cached", "-z"
    )

    before = git(repo_path, "rev-parse", "HEAD")
    checked = run(repo_path, "check_y_freshness.py")
    assert checked.returncode != 0 and "旧卷.tsv" in combined(checked), checked
    finished = run(repo_path, "run_all.py", "--finish")
    assert finished.returncode != 0 and "旧卷.tsv" in combined(finished), finished
    assert git(repo_path, "rev-parse", "HEAD") == before
    assert extra.is_file()

    # 模拟绕过门禁直接提交：Y 带规则效果而 HEAD 无该 TSV，提交级核验与干净重建均须发现。
    git(repo_path, "commit", "-qm", "bypass ignored rule")
    committed = run(repo_path, "check_y_freshness.py", "--committed")
    assert committed.returncode != 0, committed
    assert clean_rebuild_status(repo_path, tmp_path, "rebuild-ignored") != ""

    # 撤销忽略后，同一 TSV 变为可见在途规则，非 committed 模式允许其存在。
    exclude.write_text(".triage/\n", encoding="utf-8")
    assert run(repo_path, "check_y_freshness.py").returncode == 0


@pytest.mark.parametrize("mode", ["skip-worktree", "assume-unchanged"])
@pytest.mark.wsl_fast
def test_hidden_rule_input_rejected(aligned_repo: Path, mode: str):
    repo_path = aligned_repo
    extra = repo_path / "rules/旧卷.tsv"
    extra.write_text("旧\t新\t注释\n原文\t卷内\t\n", encoding="utf-8")
    git(repo_path, "add", "rules")
    git(repo_path, "commit", "-qm", "add volume rule")
    assert run(repo_path, "x2y.py").returncode == 0
    git(repo_path, "add", "EPUB")
    git(repo_path, "commit", "-qm", "render volume rule")

    if mode == "skip-worktree":
        git(repo_path, "update-index", "--skip-worktree", "rules/旧卷.tsv")
        extra.unlink()
    else:
        extra.write_text("旧\t新\t注释\n原文\t隐藏改动\t\n", encoding="utf-8")
        git(repo_path, "update-index", "--assume-unchanged", "rules/旧卷.tsv")
    assert git(repo_path, "status", "--porcelain") == b""
    assert run(repo_path, "x2y.py").returncode == 0
    # 非 committed 模式不得把被隐藏的残缺规则输入当作正常在途规则放行。
    checked = run(repo_path, "check_y_freshness.py")
    assert checked.returncode != 0 and "旧卷.tsv" in combined(checked), checked


@pytest.mark.wsl_fast
def test_committed_mode_uses_committed_rules_not_local_tsv(aligned_repo: Path):
    repo_path = aligned_repo
    extra = repo_path / "rules/旧卷.tsv"
    extra.write_text("旧\t新\t注释\n原文\t已入库\t\n", encoding="utf-8")
    git(repo_path, "add", "rules")
    git(repo_path, "commit", "-qm", "committed rules")
    assert run(repo_path, "x2y.py").returncode == 0
    git(repo_path, "add", "EPUB")
    git(repo_path, "commit", "-qm", "rendered committed rules")
    assert run(repo_path, "check_y_freshness.py", "--committed").returncode == 0

    common = repo_path / "rules/_common.tsv"
    common.write_text("旧\t新\t注释\n原文\t本地未渲染\t\n", encoding="utf-8")
    extra.unlink()
    (repo_path / ".git/info/exclude").write_text("*.tsv\n", encoding="utf-8")
    local_only = repo_path / "rules/【S1_01】测试.tsv"
    local_only.write_text("旧\t新\t注释\n在途\t忽略\t\n", encoding="utf-8")

    committed = run(repo_path, "check_y_freshness.py", "--committed")
    assert committed.returncode == 0, combined(committed)
    worktree = run(repo_path, "check_y_freshness.py")
    assert worktree.returncode != 0


@pytest.mark.wsl_fast
def test_sparse_x_new_image_rejected_and_commit_not_reproducible(
    aligned_repo: Path, tmp_path: Path
):
    repo_path = aligned_repo
    x = repo_path / "index-X"
    image = x / "EPUB/旧卷/art.jpg"
    image.write_bytes(b"\xff\xd8synthetic-image")
    git(x, "add", "EPUB/旧卷/art.jpg")
    git(x, "commit", "-qm", "add art.jpg")
    apply_sparse_x(x)
    assert not image.exists()
    assert git(x, "status", "--porcelain") == b""

    rendered = run(repo_path, "x2y.py")
    assert rendered.returncode != 0 and "index-X/EPUB" in combined(rendered), rendered
    before = git(repo_path, "rev-parse", "HEAD")
    for script, args in [
        ("check_y_freshness.py", ()),
        ("check_y_freshness.py", ("--committed",)),
        ("run_all.py", ("--finish",)),
    ]:
        result = run(repo_path, script, *args)
        assert result.returncode != 0, (script, args, combined(result))
    assert git(repo_path, "rev-parse", "HEAD") == before

    # 模拟稀疏渲染产物直接入提交：HEAD 的 X pin 含图而 Y 缺图，稀疏工作区下两模式均须拒绝。
    git(repo_path, "add", "EPUB", "index-X")
    git(repo_path, "commit", "-qm", "sparse commit without art.jpg")
    assert run(repo_path, "check_y_freshness.py").returncode != 0
    committed = run(repo_path, "check_y_freshness.py", "--committed")
    assert committed.returncode != 0 and "art.jpg" in combined(committed), committed
    assert clean_rebuild_status(repo_path, tmp_path, "rebuild-sparse") != ""


@pytest.mark.wsl_fast
def test_assume_unchanged_x_edit_rejected(aligned_repo: Path):
    repo_path = aligned_repo
    x = repo_path / "index-X"
    rel = "EPUB/旧卷/old.xhtml"
    target = x / rel
    target.write_text("<p>隐藏改动</p>", encoding="utf-8")
    git(x, "update-index", "--assume-unchanged", rel)
    assert git(x, "status", "--porcelain") == b""

    rendered = run(repo_path, "x2y.py")
    assert rendered.returncode != 0 and "index-X/EPUB" in combined(rendered), rendered
    checked = run(repo_path, "check_y_freshness.py")
    assert checked.returncode != 0, checked


@pytest.mark.wsl_fast
def test_gitattributes_crlf_worktree_source_accepted(aligned_repo: Path):
    repo_path = aligned_repo
    x = repo_path / "index-X"
    chapter = x / "EPUB/旧卷/old.xhtml"
    chapter.write_text("<p>第一行</p>\n<p>原文</p>\n", encoding="utf-8", newline="\n")
    (x / ".gitattributes").write_text("*.xhtml text eol=crlf\n", encoding="utf-8")
    git(x, "add", ".gitattributes", "EPUB/旧卷/old.xhtml")
    git(x, "commit", "-qm", "crlf attributes")
    chapter.unlink()
    git(x, "checkout", "-q", "--", "EPUB/旧卷/old.xhtml")
    expected_crlf = "<p>第一行</p>\r\n<p>原文</p>\r\n".encode()
    assert chapter.read_bytes() == expected_crlf
    assert git(x, "status", "--porcelain") == b""

    rendered = run(repo_path, "x2y.py")
    assert rendered.returncode == 0, combined(rendered)
    checked = run(repo_path, "check_y_freshness.py")
    assert checked.returncode == 0, combined(checked)


@pytest.mark.wsl_fast
def test_y_crlf_drift_rejected_and_committed_mode_ignores_local_edit(
    aligned_repo: Path,
):
    repo_path = aligned_repo
    x = repo_path / "index-X"
    chapter_x = x / CHAPTER
    # 用本地 info/attributes 让 X 按 CRLF 检出，pin 与工作区状态均保持合法。
    (x / ".git/info/attributes").write_text("*.xhtml text eol=crlf\n", encoding="utf-8")
    chapter_x.unlink()
    git(x, "checkout", "-q", "--", CHAPTER)
    assert b"\r\n" in chapter_x.read_bytes()
    assert git(x, "status", "--porcelain") == b""

    rendered = run(repo_path, "x2y.py")
    assert rendered.returncode == 0, combined(rendered)
    fresh = run(repo_path, "check_y_freshness.py")
    assert fresh.returncode == 0, combined(fresh)

    chapter_y = repo_path / CHAPTER
    lf_bytes = chapter_y.read_bytes()
    assert b"\n" in lf_bytes and b"\r\n" not in lf_bytes
    chapter_y.write_bytes(lf_bytes.replace(b"\n", b"\r\n"))

    head_before = git(repo_path, "rev-parse", "HEAD")
    checked = run(repo_path, "check_y_freshness.py")
    assert checked.returncode == 1, combined(checked)
    assert "换行" in combined(checked) and Path(CHAPTER).name in combined(checked)
    assert "x2y.py" in combined(checked) and "check-ignore" not in combined(checked)

    exported = run(repo_path, "run_all.py")
    assert exported.returncode != 0 and "换行" in combined(exported)
    finished = run(repo_path, "run_all.py", "--finish")
    assert finished.returncode != 0 and "换行" in combined(finished)
    assert git(repo_path, "rev-parse", "HEAD") == head_before

    committed = run(repo_path, "check_y_freshness.py", "--committed")
    assert committed.returncode == 0, combined(committed)

    rerendered = run(repo_path, "x2y.py")
    assert rerendered.returncode == 0, combined(rerendered)
    assert chapter_y.read_bytes() == lf_bytes
    assert run(repo_path, "check_y_freshness.py").returncode == 0
