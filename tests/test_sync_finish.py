"""同步收尾事务的真实 Git 黑盒回归。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_sync_transaction import CHAPTER, advance, aligned_repo, commit, git, repo, run

__all__ = ["aligned_repo", "repo"]
HEADER = "旧\t新\t注释\n"


def write_rule(repo: Path, body: str, name: str = "_common.tsv") -> Path:
    path = repo / "rules" / name
    path.write_text(HEADER + body, encoding="utf-8", newline="")
    return path


def test_export_tree_check_failure_preserves_hold_file(aligned_repo: Path):
    repo = aligned_repo
    x = repo / "index-X"
    for name in ("held.jpg", "extra.jpg"):
        (x / "EPUB/旧卷" / name).write_bytes(name.encode())
    (repo / "EPUB/旧卷/held.jpg").write_bytes(b"held.jpg")
    (repo / "EPUB/旧卷/extra.jpg").write_bytes(b"extra.jpg")
    target = commit(x)
    git(x, "update-ref", "refs/remotes/origin/master", target)
    assert run(repo, "x2y.py").returncode == 0
    hold = repo / ".triage/hold.txt"
    hold.parent.mkdir(exist_ok=True)
    hold.write_text(
        "旧卷/held.jpg\t挂起图片\n旧卷/old.xhtml\t无差异条目\n", encoding="utf-8"
    )
    (repo / ".git/info/exclude").write_text("*.jpg\n", encoding="utf-8")
    head_before = git(repo, "rev-parse", "HEAD")

    # extra.jpg 未挂起但被忽略，候选树核验在导出阶段失败；不得改写原挂起清单。
    exported = run(repo, "run_all.py")
    assert exported.returncode != 0 and "extra.jpg" in (
        exported.stdout + exported.stderr
    ), exported
    assert hold.read_text(encoding="utf-8") == (
        "旧卷/held.jpg\t挂起图片\n旧卷/old.xhtml\t无差异条目\n"
    )
    assert git(repo, "rev-parse", "HEAD") == head_before

    # 撤销忽略后重试：有效挂起保留、真失效条目剔除，held.jpg 不入提交。
    (repo / ".git/info/exclude").write_text("", encoding="utf-8")
    exported_ok = run(repo, "run_all.py")
    assert exported_ok.returncode == 0, exported_ok
    finished = run(repo, "run_all.py", "--finish")
    assert finished.returncode != 0 and "挂起" in finished.stdout, finished
    text = hold.read_text(encoding="utf-8")
    assert "旧卷/held.jpg" in text
    assert "旧卷/old.xhtml" not in text  # 真失效条目仍自动剔除
    assert not git(repo, "ls-tree", "HEAD", "--", "EPUB/旧卷/held.jpg")

    # 再试一次仍不解挂；只有人工从清单删行后才入仓。
    again = run(repo, "run_all.py", "--finish")
    assert again.returncode != 0
    assert not git(repo, "ls-tree", "HEAD", "--", "EPUB/旧卷/held.jpg")
    hold.write_text("", encoding="utf-8")
    done = run(repo, "run_all.py", "--finish")
    assert done.returncode == 0, done
    assert git(repo, "show", "HEAD:EPUB/旧卷/held.jpg") == b"held.jpg"


def test_held_ignored_new_file_not_auto_committed_after_unignore(aligned_repo: Path):
    repo = aligned_repo
    x = repo / "index-X"
    (x / "EPUB/旧卷/art.jpg").write_bytes(b"art-bytes")
    target = commit(x)
    git(x, "update-ref", "refs/remotes/origin/master", target)
    assert run(repo, "x2y.py").returncode == 0
    assert run(repo, "run_all.py").returncode == 0
    git(repo, "reset", "-q")
    hold = repo / ".triage/hold.txt"
    hold.write_text("旧卷/art.jpg\t待人工确认图片\n", encoding="utf-8")
    (repo / ".git/info/exclude").write_text("*.jpg\n", encoding="utf-8")

    before = git(repo, "rev-parse", "HEAD")
    first = run(repo, "run_all.py", "--finish")
    assert git(repo, "rev-parse", "HEAD") == before
    assert first.returncode != 0 and "art.jpg" in (first.stdout + first.stderr)
    assert "art.jpg" in hold.read_text(encoding="utf-8")
    assert not git(repo, "ls-tree", "HEAD", "--", "EPUB/旧卷/art.jpg")

    # 只撤销忽略设置，不解除挂起：图片仍不得进入 HEAD。
    (repo / ".git/info/exclude").write_text("", encoding="utf-8")
    second = run(repo, "run_all.py", "--finish")
    assert second.returncode != 0 and "挂起" in second.stdout, second
    assert not git(repo, "ls-tree", "HEAD", "--", "EPUB/旧卷/art.jpg")
    assert "art.jpg" in hold.read_text(encoding="utf-8")

    hold.write_text("", encoding="utf-8")
    third = run(repo, "run_all.py", "--finish")
    assert third.returncode == 0, third
    assert git(repo, "show", "HEAD:EPUB/旧卷/art.jpg") == b"art-bytes"


@pytest.mark.parametrize("stage_name", ["rules_backup", "rules_backup.tmp"])
def test_legacy_rules_backup_blocks_commit_finish_and_sync(aligned_repo, stage_name):
    repo = aligned_repo
    advance(repo)
    assert run(repo, "run_all.py").returncode == 0
    backup = repo / ".triage" / stage_name
    backup.mkdir(parents=True)
    sole = backup / "sole.tsv"
    sole.write_text("唯一备份内容\n", encoding="utf-8")
    head_before = git(repo, "rev-parse", "HEAD")
    x_before = git(repo / "index-X", "rev-parse", "HEAD")

    for script, args in [
        ("triage_text.py", ("--commit",)),
        ("run_all.py", ("--finish",)),
        ("run_all.py", ("--sync",)),
    ]:
        result = run(repo, script, *args)
        assert result.returncode != 0 and "rules_backup" in (
            result.stdout + result.stderr
        ), (script, result)
        assert git(repo, "rev-parse", "HEAD") == head_before
        assert git(repo / "index-X", "rev-parse", "HEAD") == x_before
        assert sole.read_text(encoding="utf-8") == "唯一备份内容\n"


def test_staged_delete_with_worktree_file_conflict_rejected(aligned_repo: Path):
    repo = aligned_repo
    advance(repo)
    assert run(repo, "run_all.py").returncode == 0
    git(repo, "rm", "--cached", "-q", "rules/_common.tsv")
    common = repo / "rules/_common.tsv"
    disk_before = common.read_bytes()
    index_before = git(repo, "ls-files", "-s", "--", "rules")
    head_before = git(repo, "rev-parse", "HEAD")

    result = run(repo, "run_all.py", "--finish")
    assert result.returncode != 0 and "_common.tsv" in (result.stdout + result.stderr)
    assert "暂存" in (result.stdout + result.stderr)
    assert git(repo, "rev-parse", "HEAD") == head_before
    assert git(repo, "ls-files", "-s", "--", "rules") == index_before
    assert common.read_bytes() == disk_before


def test_pure_staged_deletion_is_allowed_and_kept(aligned_repo: Path):
    repo = aligned_repo
    tracked = repo / "rules/旧卷.tsv"
    tracked.write_text(HEADER + "旧词\t旧值\t已跟踪\n", encoding="utf-8", newline="")
    commit(repo)
    advance(repo)
    write_rule(repo, "新词\t规则修正\t纯暂存删除对照\n")
    assert run(repo, "x2y.py").returncode == 0
    assert run(repo, "run_all.py").returncode == 0
    git(repo, "rm", "-q", "rules/旧卷.tsv")
    assert not tracked.exists()
    common = repo / "rules/_common.tsv"
    assert "规则修正" in common.read_text(encoding="utf-8")

    result = run(repo, "run_all.py", "--finish")
    assert result.returncode != 0, result
    # _common.tsv 未入 HEAD（纯上游提交），纯暂存删除仍留在索引和磁盘状态里。
    assert "规则修正" not in git(repo, "show", "HEAD:rules/_common.tsv").decode()
    assert git(repo, "ls-files", "-s", "--", "rules/旧卷.tsv") == b""
    cached = git(repo, "diff", "--cached", "--name-status", "-z").decode("utf-8")
    assert "D\0rules/旧卷.tsv" in cached
    assert not tracked.exists()
    assert "规则修正" in common.read_text(encoding="utf-8")


def test_fully_staged_rules_stay_staged_and_out_of_pure_commit(aligned_repo: Path):
    repo = aligned_repo
    target = advance(repo)
    write_rule(repo, "新词\t规则修正\t已暂存规则\n")
    assert run(repo, "x2y.py").returncode == 0
    git(repo, "add", "rules/_common.tsv")
    assert run(repo, "run_all.py").returncode == 0
    rules_index_before = git(repo, "ls-files", "-s", "--", "rules")
    rules_disk_before = (repo / "rules/_common.tsv").read_bytes()
    rules_tree_before = git(repo, "rev-parse", "HEAD:rules")

    result = run(repo, "run_all.py", "--finish")
    assert result.returncode != 0, result
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    assert git(repo, "rev-parse", "HEAD:rules") == rules_tree_before
    assert "规则修正" not in git(repo, "show", "HEAD:" + CHAPTER).decode()
    # 已完整暂存的规则仍在索引暂存区且磁盘不变，工作树 Y 仍保留规则效果。
    assert git(repo, "ls-files", "-s", "--", "rules") == rules_index_before
    assert (repo / "rules/_common.tsv").read_bytes() == rules_disk_before
    assert "规则修正" in (repo / CHAPTER).read_text(encoding="utf-8")
    assert "rules/_common.tsv" in (result.stdout + result.stderr)
    assert not (repo / ".triage/rules_backup").exists()
    assert not (repo / ".triage/rules_backup.tmp").exists()

    # 人工提交规则与 Y 侧规则效果后，本轮完成且 HEAD 自洽。
    commit(repo)
    assert run(repo, "check_y_freshness.py", "--committed").returncode == 0
    assert not git(repo, "status", "--porcelain")


def test_rules_edit_during_pure_commit_survives(aligned_repo: Path):
    repo = aligned_repo
    advance(repo)
    common = write_rule(repo, "新词\t规则修正A\t原在途规则\n")
    staged_other = write_rule(repo, "别的\t已暂存\t另一文件规则\n", name="旧卷.tsv")
    assert run(repo, "x2y.py").returncode == 0
    git(repo, "add", "rules/旧卷.tsv")
    assert run(repo, "run_all.py").returncode == 0
    other_index_before = git(repo, "ls-files", "-s", "--", "rules/旧卷.tsv")
    rules_head_tree = git(repo, "rev-parse", "HEAD:rules")

    hook = repo / ".git/hooks/post-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        "#!/bin/sh\nprintf '钩子新词\\t钩子修正\\t并发窗口写入\\n' >> rules/_common.tsv\n",
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)

    result = run(repo, "run_all.py", "--finish")
    assert result.returncode != 0, result
    # 提交窗口内写入 rules/_common.tsv 的新编辑绝不能被恢复备份覆盖。
    text = common.read_text(encoding="utf-8")
    assert "新词\t规则修正A" in text
    assert "钩子新词\t钩子修正" in text
    assert git(repo, "ls-files", "-s", "--", "rules/旧卷.tsv") == other_index_before
    assert "已暂存" in staged_other.read_text(encoding="utf-8")
    assert git(repo, "rev-parse", "HEAD:rules") == rules_head_tree
    assert not (repo / ".triage/rules_backup").exists()
    assert not (repo / ".triage/rules_backup.tmp").exists()


def test_hard_exit_before_pure_commit_leaves_rules_index_and_disk_intact(aligned_repo):
    repo = aligned_repo
    advance(repo)
    common = write_rule(repo, "新词\t硬中断规则\t必须在场\n")
    assert run(repo, "x2y.py").returncode == 0
    # _common.tsv 为纯工作树改动，另以旧卷.tsv 提供纯暂存改动。
    write_rule(repo, "另一\t纯暂存\t\n", name="旧卷.tsv")
    git(repo, "add", "rules/旧卷.tsv")
    assert run(repo, "run_all.py").returncode == 0
    common_bytes = common.read_bytes()
    index_rules_before = git(repo, "ls-files", "-s", "--", "rules")

    wrapper = (
        "import os, sys\n"
        "sys.path.insert(0, os.path.join(os.getcwd(), 'scripts', 'sync'))\n"
        "import run_all\n"
        "real_run = run_all.run\n"
        "def hooked(script, *args):\n"
        "    if script == 'triage_text.py':\n"
        "        os._exit(71)\n"
        "    return real_run(script, *args)\n"
        "run_all.run = hooked\n"
        "run_all.finish()\n"
    )
    crashed = subprocess.run(
        [sys.executable, "-c", wrapper],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "GIT_ALLOW_PROTOCOL": "file", "PYTHONUTF8": "1"},
    )
    assert crashed.returncode == 71, crashed
    assert common.read_bytes() == common_bytes
    assert git(repo, "ls-files", "-s", "--", "rules") == index_rules_before
    assert not (repo / ".triage/rules_backup").exists()
    assert not (repo / ".triage/rules_backup.tmp").exists()

    # 无需手工恢复备份即可直接重跑 --finish 完成纯上游提交。
    retry = run(repo, "run_all.py", "--finish")
    assert retry.returncode != 0 and "待提交" in (retry.stdout + retry.stderr), retry
    assert common.read_bytes() == common_bytes
    assert git(repo, "diff", "--cached", "--name-only", "--", "rules/旧卷.tsv")
    assert "纯暂存" in (repo / "rules/旧卷.tsv").read_text(encoding="utf-8")
    assert "硬中断规则" not in git(repo, "show", "HEAD:rules/_common.tsv").decode()
    assert not git(repo, "ls-tree", "HEAD", "--", "rules/旧卷.tsv")


def test_hard_exit_after_pure_commit_retry_is_idempotent(aligned_repo: Path):
    repo = aligned_repo
    target = advance(repo)
    common = write_rule(repo, "新词\t中断后规则\t保留\n")
    assert run(repo, "x2y.py").returncode == 0
    git(repo, "add", "rules/_common.tsv")
    assert run(repo, "run_all.py").returncode == 0
    common_bytes = common.read_bytes()
    index_rules = git(repo, "ls-files", "-s", "--", "rules")

    wrapper = (
        "import os, sys\n"
        "sys.path.insert(0, os.path.join(os.getcwd(), 'scripts', 'sync'))\n"
        "import run_all\n"
        "real_run = run_all.run\n"
        "def hooked(script, *args):\n"
        "    try:\n"
        "        real_run(script, *args)\n"
        "    finally:\n"
        "        if script == 'triage_text.py':\n"
        "            os._exit(72)\n"
        "run_all.run = hooked\n"
        "run_all.finish()\n"
    )
    crashed = subprocess.run(
        [sys.executable, "-c", wrapper],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "GIT_ALLOW_PROTOCOL": "file", "PYTHONUTF8": "1"},
    )
    assert crashed.returncode == 72, crashed
    head_after_pure = git(repo, "rev-parse", "HEAD")
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    assert common.read_bytes() == common_bytes
    assert git(repo, "ls-files", "-s", "--", "rules") == index_rules
    assert not (repo / ".triage/rules_backup").exists()

    retry = run(repo, "run_all.py", "--finish")
    assert retry.returncode != 0 and "待提交" in (retry.stdout + retry.stderr), retry
    assert git(repo, "rev-parse", "HEAD") == head_after_pure  # 不产生重复空提交
    assert common.read_bytes() == common_bytes
    assert git(repo, "ls-files", "-s", "--", "rules") == index_rules


def test_dirty_rules_with_hold_retries_until_unheld(aligned_repo: Path):
    repo = aligned_repo
    x = repo / "index-X"
    advance(repo)
    extra_x = x / "EPUB/旧卷/extra.xhtml"
    extra_x.write_text("<p>新章</p>\n", encoding="utf-8", newline="\n")
    target = commit(x)
    git(x, "update-ref", "refs/remotes/origin/master", target)
    assert run(repo, "x2y.py").returncode == 0
    common = write_rule(repo, "新词\t延迟规则\t挂起与规则并存\n")
    assert run(repo, "x2y.py").returncode == 0
    hold = repo / ".triage/hold.txt"
    hold.parent.mkdir(exist_ok=True)
    hold.write_text("旧卷/extra.xhtml\t留待下轮核对\n", encoding="utf-8")
    assert run(repo, "run_all.py").returncode == 0

    first = run(repo, "run_all.py", "--finish")
    assert first.returncode != 0, first
    head_pure = git(repo, "rev-parse", "HEAD")
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    assert not git(repo, "ls-tree", "HEAD", "--", "EPUB/旧卷/extra.xhtml")
    assert "延迟规则" in common.read_text(encoding="utf-8")
    assert "旧卷/extra.xhtml" in hold.read_text(encoding="utf-8")

    second = run(repo, "run_all.py", "--finish")
    assert second.returncode != 0, second
    assert git(repo, "rev-parse", "HEAD") == head_pure  # 重试幂等
    assert not git(repo, "ls-tree", "HEAD", "--", "EPUB/旧卷/extra.xhtml")

    hold.write_text("", encoding="utf-8")
    third = run(repo, "run_all.py", "--finish")
    assert third.returncode != 0 and "待提交" in (third.stdout + third.stderr), third
    assert git(repo, "show", "HEAD:EPUB/旧卷/extra.xhtml").decode() == "<p>新章</p>\n"

    commit(repo)
    assert run(repo, "check_y_freshness.py", "--committed").returncode == 0
    assert not git(repo, "status", "--porcelain")


def test_deferred_rules_still_enforce_jp_gate_and_non_y_stray(aligned_repo: Path):
    repo = aligned_repo
    advance(repo)
    write_rule(repo, "新词\t规则修正\t门禁\n")
    assert run(repo, "x2y.py").returncode == 0
    assert run(repo, "run_all.py").returncode == 0
    hold = repo / ".triage/hold.txt"
    hold.write_text("旧卷/old.xhtml\t不应在失败时改写\n", encoding="utf-8")
    head_before = git(repo, "rev-parse", "HEAD")

    stray = repo / "stray.txt"
    stray.write_text("非 Y 杂项文件\n", encoding="utf-8")
    bad_stray = run(repo, "run_all.py", "--finish")
    assert bad_stray.returncode != 0 and "stray.txt" in (
        bad_stray.stdout + bad_stray.stderr
    ), bad_stray
    assert git(repo, "rev-parse", "HEAD") == head_before
    assert hold.read_text(encoding="utf-8") == "旧卷/old.xhtml\t不应在失败时改写\n"
    stray.unlink()

    (repo.parent / "index-jp/.cache/bw_aligned/manifest.json").unlink()
    bad_jp = run(repo, "run_all.py", "--finish")
    assert bad_jp.returncode != 0 and "JP" in (bad_jp.stdout + bad_jp.stderr), bad_jp
    assert git(repo, "rev-parse", "HEAD") == head_before
    assert hold.read_text(encoding="utf-8") == "旧卷/old.xhtml\t不应在失败时改写\n"
