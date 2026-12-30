"""挂起与改名配对在重导、收尾、重试和解挂中的真实 Git 树回归。"""

from pathlib import Path

import pytest
from test_sync_transaction import CHAPTER, aligned_repo, commit, git, run

__all__ = ["aligned_repo"]

DST = "EPUB/【S1_01】测试/OEBPS/Text/S1_01-02_Moved.xhtml"
IMAGE = "EPUB/旧卷/pic.jpg"
HEADER = "旧\t新\t注释\n"


def rel(epub_path: str) -> str:
    return epub_path.removeprefix("EPUB/")


def in_head(repo: Path, path: str) -> bool:
    return bool(git(repo, "ls-tree", "HEAD", "--", path))


def head_bytes(repo: Path, path: str) -> bytes:
    return git(repo, "show", f"HEAD:{path}")


def setup_sync_with_image(repo: Path) -> str:
    x = repo / "index-X"
    (x / CHAPTER).write_text("<p>新词</p>\n", encoding="utf-8", newline="\n")
    (x / IMAGE).write_bytes(b"upstream-image-bytes")
    target = commit(x)
    git(x, "update-ref", "refs/remotes/origin/master", target)
    assert run(repo, "x2y.py").returncode == 0
    return target


def write_rule_text(repo: Path, body: str) -> Path:
    common = repo / "rules/_common.tsv"
    common.write_text(HEADER + body, encoding="utf-8")
    assert run(repo, "x2y.py").returncode == 0
    return common


def write_pinback(repo: Path, new: str = "旧词") -> Path:
    return write_rule_text(repo, f"新词\t{new}\t挂起回钉\n")


def commit_deferred(repo: Path, paths: list[str]) -> None:
    git(repo, "add", "--", *paths)
    git(repo, "commit", "-qm", "rule effect", "--", *paths)
    assert not git(repo, "status", "--porcelain")
    fresh = run(repo, "check_y_freshness.py", "--committed")
    assert fresh.returncode == 0, fresh


@pytest.mark.parametrize("reexport", [False, True])
@pytest.mark.wsl_fast
def test_pinback_hold_keeps_chapter_out_of_pure_commit(
    aligned_repo: Path, reexport: bool
):
    repo = aligned_repo
    target = setup_sync_with_image(repo)
    assert run(repo, "run_all.py").returncode == 0
    chapter_rel = rel(CHAPTER)
    hold = repo / ".triage/hold.txt"
    hold.write_text(f"{chapter_rel}\t查证前勿提交本章\n", encoding="utf-8")
    rules_head_before = head_bytes(repo, "rules/_common.tsv")
    write_pinback(repo)
    assert (repo / CHAPTER).read_bytes() == "<p>旧词</p>\n".encode()

    if reexport:
        exported = run(repo, "run_all.py")
        assert exported.returncode == 0, exported
        assert "挂起条目失效" not in exported.stdout
        assert chapter_rel in hold.read_text(encoding="utf-8")

    seen_heads = []
    for _ in range(2):
        result = run(repo, "run_all.py", "--finish")
        assert result.returncode != 0 and "挂起" in result.stdout, result
        assert "Traceback" not in result.stderr
        assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
        assert head_bytes(repo, CHAPTER) == "<p>旧词</p>\n".encode()
        assert head_bytes(repo, IMAGE) == b"upstream-image-bytes"
        assert head_bytes(repo, "rules/_common.tsv") == rules_head_before
        assert chapter_rel in hold.read_text(encoding="utf-8")
        seen_heads.append(git(repo, "rev-parse", "HEAD"))
    assert seen_heads[0] == seen_heads[1]  # 重试不产生重复提交

    hold.write_text("", encoding="utf-8")
    released = run(repo, "run_all.py", "--finish")
    assert released.returncode != 0 and "待提交" in (
        released.stdout + released.stderr
    ), released
    assert head_bytes(repo, CHAPTER) == "<p>新词</p>\n".encode()
    commit_deferred(repo, ["rules/_common.tsv", CHAPTER])


@pytest.mark.wsl_fast
def test_stale_hold_still_pruned_when_no_rules_in_flight(aligned_repo: Path):
    repo = aligned_repo
    assert run(repo, "run_all.py").returncode == 0
    hold = repo / ".triage/hold.txt"
    hold.write_text("旧卷/old.xhtml\t已无差异\n", encoding="utf-8")
    result = run(repo, "run_all.py")
    assert result.returncode == 0, result
    assert "旧卷/old.xhtml" not in hold.read_text(encoding="utf-8")


def setup_renamed_upstream(repo: Path, edit_after_move: bool = True) -> str:
    x = repo / "index-X"
    base = git(x, "rev-parse", "HEAD").decode().strip()
    git(x, "mv", CHAPTER, DST)
    move = commit(x)
    assert (
        git(x, "diff", "--name-status", "-M", base, "HEAD").decode().startswith("R100")
    )
    if edit_after_move:
        (x / DST).write_text("<p>新词</p>\n", encoding="utf-8", newline="\n")
        (x / IMAGE).write_bytes(b"rename-image")
        target = commit(x)
    else:
        target = move
    git(x, "update-ref", "refs/remotes/origin/master", target)
    assert run(repo, "x2y.py").returncode == 0
    return target


@pytest.mark.parametrize("both", [False, True])
@pytest.mark.wsl_fast
def test_rename_hold_keeps_both_ends_across_finish_retry_and_rule_edit(
    aligned_repo: Path, both: bool
):
    repo = aligned_repo
    target = setup_renamed_upstream(repo)
    write_pinback(repo)
    assert not (repo / CHAPTER).exists()
    assert (repo / DST).read_bytes() == "<p>旧词</p>\n".encode()
    assert run(repo, "run_all.py").returncode == 0
    staged = git(
        repo,
        "diff",
        "--cached",
        "--name-status",
        "-M",
        "HEAD",
        "--",
        CHAPTER,
        DST,
    ).decode()
    assert staged.startswith("R100"), staged

    old_rel, new_rel = rel(CHAPTER), rel(DST)
    hold = repo / ".triage/hold.txt"
    lines = [f"{new_rel}\t查证改名\n"]
    if both:
        lines.append(f"{old_rel}\t两端一起挂起\n")
    hold.write_text("".join(lines), encoding="utf-8")

    first = run(repo, "run_all.py", "--finish")
    assert first.returncode != 0 and "挂起" in first.stdout, first
    assert "Traceback" not in first.stderr
    head1 = git(repo, "rev-parse", "HEAD").decode().strip()
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    assert in_head(repo, CHAPTER) and not in_head(repo, DST)
    assert head_bytes(repo, CHAPTER) == "<p>旧词</p>\n".encode()
    assert head_bytes(repo, IMAGE) == b"rename-image"

    retry = run(repo, "run_all.py", "--finish")
    assert (
        retry.returncode != 0
        and git(repo, "rev-parse", "HEAD").decode().strip() == head1
    )
    assert in_head(repo, CHAPTER) and not in_head(repo, DST)

    # 改规则使工作区也拆成 D+A 且不回导：仍须沿用首次确认的配对，不拆开提交。
    write_pinback(repo, "修正后截然不同的全新措辞甲乙丙丁戊己庚辛壬癸")
    direct = run(repo, "triage_text.py", "--commit")
    assert direct.returncode != 0 and "Traceback" not in direct.stderr, direct
    assert git(repo, "rev-parse", "HEAD").decode().strip() == head1
    assert head_bytes(repo, CHAPTER) == "<p>旧词</p>\n".encode()
    assert not in_head(repo, DST)

    hold.write_text("", encoding="utf-8")
    released = run(repo, "run_all.py", "--finish")
    assert released.returncode != 0 and "待提交" in (
        released.stdout + released.stderr
    ), released
    assert not in_head(repo, CHAPTER) and in_head(repo, DST)
    assert head_bytes(repo, DST) == "<p>新词</p>\n".encode()
    commit_deferred(repo, ["rules/_common.tsv", DST])


@pytest.mark.parametrize("after_pin", [False, True])
@pytest.mark.wsl_fast
def test_rename_survives_reexport_as_delete_and_add(
    aligned_repo: Path, after_pin: bool
):
    repo = aligned_repo
    target = setup_renamed_upstream(repo)
    write_pinback(repo)
    assert run(repo, "run_all.py").returncode == 0
    hold = repo / ".triage/hold.txt"
    hold.write_text(f"{rel(DST)}\t改名待核\n", encoding="utf-8")
    if after_pin:
        assert run(repo, "run_all.py", "--finish").returncode == 1
        assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    write_pinback(repo, "全新措辞甲乙丙丁戊己庚辛壬癸")
    assert run(repo, "triage_text.py").returncode == 0
    diff = git(
        repo, "diff", "--cached", "--name-status", "-M", "HEAD", "--", CHAPTER, DST
    )
    assert {row[:1] for row in diff.splitlines()} == {b"A", b"D"}
    result = run(repo, "triage_text.py", "--commit")
    assert result.returncode == 1 and "挂起" in result.stdout, result
    assert in_head(repo, CHAPTER) and not in_head(repo, DST)
    assert head_bytes(repo, IMAGE) == b"rename-image"
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    hold.write_text("", encoding="utf-8")
    assert run(repo, "run_all.py", "--finish").returncode == 1
    assert not in_head(repo, CHAPTER) and in_head(repo, DST)
    commit_deferred(repo, ["rules/_common.tsv", DST])


@pytest.mark.wsl_fast
def test_pure_r_worktree_da_pairing_keeps_source(aligned_repo: Path):
    repo = aligned_repo
    target = setup_renamed_upstream(repo, edit_after_move=False)
    # 纯上游渲染保持 <p>旧词</p>（候选识别 R100），在途规则使工作区 Y 改为长句（工作区 D+A）。
    write_rule_text(
        repo, "旧词\t工作区校正后的长句内容甲戊庚乙己辛丙丁壬癸\t纯上游改名对照\n"
    )
    assert run(repo, "run_all.py").returncode == 0
    git(repo, "add", "-A", "EPUB")
    staged = git(
        repo, "diff", "--cached", "--name-status", "-M", "HEAD", "--", CHAPTER, DST
    ).decode()
    assert staged.startswith("D"), staged

    hold = repo / ".triage/hold.txt"
    hold.write_text(f"{rel(DST)}\t只按目标登记\n", encoding="utf-8")
    first = run(repo, "run_all.py", "--finish")
    assert first.returncode != 0 and "Traceback" not in first.stderr, first
    head1 = git(repo, "rev-parse", "HEAD").decode().strip()
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    assert in_head(repo, CHAPTER) and not in_head(repo, DST)

    retry = run(repo, "run_all.py", "--finish")
    assert (
        retry.returncode != 0
        and git(repo, "rev-parse", "HEAD").decode().strip() == head1
    )
    assert in_head(repo, CHAPTER) and not in_head(repo, DST)

    hold.write_text("", encoding="utf-8")
    released = run(repo, "run_all.py", "--finish")
    assert released.returncode != 0, released
    assert not in_head(repo, CHAPTER) and in_head(repo, DST)
    commit_deferred(repo, ["rules/_common.tsv", DST])


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.wsl_fast
def test_unpaired_da_keeps_independent_add_and_delete_independent(
    aligned_repo: Path, direct: bool
):
    repo = aligned_repo
    x = repo / "index-X"
    git(x, "rm", "-q", "EPUB/旧卷/old.xhtml")
    (x / "EPUB/旧卷").mkdir(parents=True, exist_ok=True)
    new_rel_path = "EPUB/旧卷/indep_new.xhtml"
    (x / new_rel_path).write_text("<p>完全无关的新增文件</p>\n", encoding="utf-8")
    target = commit(x)
    git(x, "update-ref", "refs/remotes/origin/master", target)
    assert run(repo, "x2y.py").returncode == 0
    export = run(repo, "triage_text.py" if direct else "run_all.py")
    assert export.returncode == 0, export

    hold = repo / ".triage/hold.txt"
    hold.write_text("旧卷/indep_new.xhtml\t只挂新增，不挂独立删除\n", encoding="utf-8")
    script, args = (
        ("triage_text.py", ["--commit"]) if direct else ("run_all.py", ["--finish"])
    )
    first = run(repo, script, *args)
    assert first.returncode != 0, first
    assert not in_head(repo, "EPUB/旧卷/old.xhtml")  # 独立删除不被吞掉
    assert not in_head(repo, new_rel_path)  # 挂起新增不入仓
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    head1 = git(repo, "rev-parse", "HEAD").decode().strip()

    retry = run(repo, script, *args)
    assert (
        retry.returncode != 0
        and git(repo, "rev-parse", "HEAD").decode().strip() == head1
    )
    hold.write_text("", encoding="utf-8")
    done = run(repo, script, *args)
    assert done.returncode == 0, done
    assert in_head(repo, new_rel_path) and not git(repo, "status", "--porcelain")


@pytest.mark.wsl_fast
def test_explicit_pair_line_pairs_unrecognized_da_and_preserves_conflicts(
    aligned_repo: Path,
):
    repo = aligned_repo
    x = repo / "index-X"
    src2 = "EPUB/旧卷/src2.xhtml"
    (x / src2).write_text("<p>第二个源文件旧内容</p>\n", encoding="utf-8")
    (repo / src2).write_text("<p>第二个源文件旧内容</p>\n", encoding="utf-8")
    commit(x)
    commit(repo)
    dst1 = "EPUB/旧卷/rewritten1.xhtml"
    git(x, "rm", "-q", "EPUB/旧卷/old.xhtml", src2)
    (x / "EPUB/旧卷").mkdir(parents=True, exist_ok=True)
    (x / dst1).write_text(
        "<p>彻底重写的文件一完全不同内容甲乙丙丁戊己庚辛</p>\n", encoding="utf-8"
    )
    target = commit(x)
    git(x, "update-ref", "refs/remotes/origin/master", target)
    assert run(repo, "x2y.py").returncode == 0
    assert run(repo, "triage_text.py").returncode == 0
    assert (
        "R"
        not in git(
            repo, "diff", "--cached", "--name-status", "-M", "HEAD", "--", "EPUB/旧卷"
        ).decode()
    )

    hold = repo / ".triage/hold.txt"
    pair_line = f"{rel('EPUB/旧卷/old.xhtml')} -> {rel(dst1)}\t显式配对\n"
    hold.write_text(pair_line, encoding="utf-8")
    first = run(repo, "triage_text.py", "--commit")
    assert first.returncode == 1, first
    assert in_head(repo, "EPUB/旧卷/old.xhtml") and not in_head(repo, dst1)
    assert pair_line in hold.read_text(encoding="utf-8")  # 显式配对行不被误剔除
    head1 = git(repo, "rev-parse", "HEAD").decode().strip()
    retry = run(repo, "triage_text.py", "--commit")
    assert (
        retry.returncode == 1
        and git(repo, "rev-parse", "HEAD").decode().strip() == head1
    )

    hold.write_text("", encoding="utf-8")
    done = run(repo, "triage_text.py", "--commit")
    assert done.returncode == 0, done
    assert not in_head(repo, "EPUB/旧卷/old.xhtml") and in_head(repo, dst1)
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target


@pytest.mark.wsl_fast
def test_conflicting_explicit_pairs_do_not_delete_any_source(aligned_repo: Path):
    repo = aligned_repo
    x = repo / "index-X"
    src2 = "EPUB/旧卷/src2.xhtml"
    (x / src2).write_text("<p>第二个源文件旧内容</p>\n", encoding="utf-8")
    (repo / src2).write_text("<p>第二个源文件旧内容</p>\n", encoding="utf-8")
    commit(x)
    commit(repo)
    dst = "EPUB/旧卷/shared_target.xhtml"
    git(x, "rm", "-q", "EPUB/旧卷/old.xhtml", src2)
    (x / "EPUB/旧卷").mkdir(parents=True, exist_ok=True)
    (x / dst).write_text(
        "<p>多源竞争同一目标的新内容完全不同句子</p>\n", encoding="utf-8"
    )
    target = commit(x)
    git(x, "update-ref", "refs/remotes/origin/master", target)
    assert run(repo, "x2y.py").returncode == 0
    assert run(repo, "triage_text.py").returncode == 0

    hold = repo / ".triage/hold.txt"
    hold.write_text(
        f"{rel('EPUB/旧卷/old.xhtml')} -> {rel(dst)}\t冲突源一\n"
        f"{rel(src2)} -> {rel(dst)}\t冲突源二\n",
        encoding="utf-8",
    )
    result = run(repo, "triage_text.py", "--commit")
    assert result.returncode != 0 and "Traceback" not in result.stderr, result
    assert in_head(repo, "EPUB/旧卷/old.xhtml") and in_head(repo, src2)
    assert not in_head(repo, dst)
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target

    hold.write_text("", encoding="utf-8")
    done = run(repo, "triage_text.py", "--commit")
    assert done.returncode == 0, done
    assert not in_head(repo, "EPUB/旧卷/old.xhtml") and not in_head(repo, src2)
    assert in_head(repo, dst)
