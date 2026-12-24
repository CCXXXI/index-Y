"""真实 Git 索引：挂起、改名、重试与审查材料的生命周期。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SYNC = Path(__file__).resolve().parents[1] / "scripts/sync"


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, check=True
    ).stdout


def init(root: Path) -> None:
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "core.quotepath", "true")


def commit(root: Path) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD").decode().strip()


def run(root: Path, script: str, *args: str):
    return subprocess.run(
        [sys.executable, str(root / "scripts/sync" / script), *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env={
            **os.environ,
            "GIT_ALLOW_PROTOCOL": "",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )


@pytest.fixture
def repo(tmp_path: Path):
    root = tmp_path / "repo"
    x = root / "index-X"
    init(root)
    init(x)
    scripts = root / "scripts/sync"
    scripts.mkdir(parents=True)
    for source in SYNC.glob("*.py"):
        (scripts / source.name).write_bytes(source.read_bytes())
    (root / ".gitignore").write_text(".triage/\n", encoding="utf-8")
    (root / ".gitmodules").write_text(
        '[submodule "index-X"]\n path = index-X\n url = unused\n ignore = untracked\n',
        encoding="utf-8",
    )
    (root / "rules").mkdir()
    (root / "rules/_common.tsv").write_text("旧\t新\t注释\n", encoding="utf-8")
    for where in (x, root):
        (where / "EPUB/旧卷").mkdir(parents=True)
        (where / "EPUB/旧卷/old.xhtml").write_text("<p>原文</p>", encoding="utf-8")
        commit(where)
    return root


@pytest.mark.parametrize("rename", [False, True])
def test_hold_survives_unstaging_and_retry(repo: Path, rename: bool):
    x = repo / "index-X"
    rel = "新 卷/新章.xhtml"
    new = x / "EPUB" / rel
    new.parent.mkdir()
    if rename:
        (x / "EPUB/旧卷/old.xhtml").rename(new)
    else:
        new.write_text("<p>新增</p>", encoding="utf-8")
    commit(x)
    assert run(repo, "x2y.py").returncode == 0
    assert run(repo, "triage_text.py").returncode == 0
    git(repo, "reset", "-q")
    hold = repo / ".triage/hold.txt"
    hold.write_text(rel + "\t待查\n", encoding="utf-8")
    materials = repo / ".triage/review_changes.json"
    materials.write_text(
        json.dumps([{"id": 0, "annotations": ["保留"]}]), encoding="utf-8"
    )
    before = materials.read_bytes()
    for _ in range(2):
        result = run(repo, "triage_text.py", "--commit")
        assert result.returncode == 1 and "挂起" in result.stdout, result
        assert not git(repo, "ls-tree", "HEAD", "--", "EPUB/" + rel)
        assert git(repo, "ls-tree", "HEAD", "--", "EPUB/旧卷/old.xhtml")
        assert rel in hold.read_text(encoding="utf-8")
        assert materials.read_bytes() == before
    hold.write_text("", encoding="utf-8")
    result = run(repo, "triage_text.py", "--commit")
    assert result.returncode == 0, result
    assert git(repo, "show", "HEAD:EPUB/" + rel) == new.read_bytes()
    assert not git(repo, "status", "--porcelain")


def test_offline_finish_requires_alignment_and_preserves_annotated_material(repo):
    x = repo / "index-X"
    (repo / "scripts/jp_align.py").write_bytes(
        (SYNC.parent / "jp_align.py").read_bytes()
    )
    (x / "tools").mkdir()
    (x / "tools/alignment_rules.py").write_text(
        "TEXTUAL_IMAGE_HEADERS=set()\nPAIR_RULES={}\n", encoding="utf-8"
    )
    rel = "【S1_01】测试/OEBPS/Text/S1_01-02_Chapter1.xhtml"
    for where in (x, repo):
        chapter = where / "EPUB" / rel
        chapter.parent.mkdir(parents=True)
        chapter.write_text("<p>旧词</p>\n", encoding="utf-8")
        commit(where)
    pin = git(repo, "rev-parse", "HEAD:index-X")
    (x / "EPUB" / rel).write_text("<p>新词</p>\n", encoding="utf-8")
    current = commit(x)
    git(x, "update-ref", "refs/remotes/origin/master", current)
    assert run(repo, "x2y.py").returncode == 0
    assert run(repo, "run_all.py", "--finish").returncode != 0
    assert git(repo, "rev-parse", "HEAD:index-X") == pin
    jp = repo.parent / "index-jp"
    page = jp / "【S1_01】测试/text/page.html"
    page.parent.mkdir(parents=True)
    page.write_text("原文", encoding="utf-8")
    cache = jp / ".cache/bw_aligned/S1_01"
    cache.mkdir(parents=True)
    (cache / "S1_01-02.xhtml").write_text("原文\n", encoding="utf-8")
    (cache.parent / "manifest.json").write_text(
        '{"S1_01":{"status":"pass","units":1}}', encoding="utf-8"
    )
    for script in ("run_all.py", "prepare_review.py"):
        result = run(repo, script)
        assert result.returncode == 0, result
    triage = repo / ".triage"
    changes = triage / "review_changes.json"
    before = changes.read_bytes()
    [block] = json.loads(before)
    assert block["commits"] == [current[:8]]
    (triage / "verdicts/task_00.jsonl").write_text(
        json.dumps(
            {
                "id": 0,
                "verdict": "ok",
                "cls": "semantic",
                "jp": "原文",
                "reason": "夹具",
            }
        ),
        encoding="utf-8",
    )
    assert run(repo, "aggregate_verdicts.py").returncode == 0
    (triage / "hold.txt").write_text(rel + "\t待核\n", encoding="utf-8")
    assert run(repo, "run_all.py", "--finish").returncode != 0
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == current
    assert changes.read_bytes() == before
    assert run(repo, "prepare_review.py", "--pending").returncode == 0
    (triage / "hold.txt").write_text("", encoding="utf-8")
    result = run(repo, "run_all.py", "--finish")
    assert result.returncode == 0, result
    assert not git(repo, "status", "--porcelain")
    assert run(repo, "aggregate_verdicts.py").returncode == 0
    assert changes.read_bytes() == before


def test_archive_restores_orphaned_pins_and_extends_without_source_history(repo):
    x = repo / "index-X"
    first = git(x, "rev-parse", "HEAD").decode().strip()
    git(x, "checkout", "--orphan", "new-history")
    (x / "EPUB/旧卷/old.xhtml").write_text("改版", encoding="utf-8")
    second = commit(x)
    commit(repo)
    out = repo / ".triage/recovery/first.bundle"
    assert run(repo, "archive_x.py", str(out)).returncode == 0
    assert run(repo, "archive_x.py", "--verify", str(out)).returncode == 0
    before = out.read_bytes()
    assert run(repo, "archive_x.py", str(out)).returncode != 0
    assert out.read_bytes() == before
    # 替换夹具中的 X 仓库，第二次归档必须从首份 bundle 取回两枚旧 pin。
    x.rename(repo.parent / "separate")
    init(x)
    (x / "EPUB").mkdir()
    (x / "EPUB/new.xhtml").write_text("新版", encoding="utf-8")
    third = commit(x)
    commit(repo)
    new = out.with_name("next.bundle")
    assert run(repo, "archive_x.py", "--verify", str(out)).returncode != 0
    assert run(repo, "archive_x.py", str(new)).returncode != 0
    assert not new.exists()
    result = run(repo, "archive_x.py", str(new), "--base", str(out))
    assert result.returncode == 0, result
    heads = git(repo, "bundle", "list-heads", str(new)).decode().splitlines()
    assert set(heads) == {
        f"{oid} refs/heads/pins/{oid}" for oid in (first, second, third)
    }
    assert git(x, "rev-parse", "HEAD").decode().strip() == third
    assert not git(x, "for-each-ref", "refs/heads/pins")
    new.write_bytes(new.read_bytes()[:-60])
    assert run(repo, "archive_x.py", "--verify", str(new)).returncode != 0


def test_rewritten_base_rejects_rename_out_of_text(repo: Path):
    x = repo / "index-X"
    base = git(x, "rev-parse", "HEAD").decode().strip()
    chapter = x / "EPUB/旧卷/old.xhtml"
    git(x, "checkout", "--orphan", "rewrite")
    chapter.rename(chapter.with_suffix(".txt"))
    candidate = commit(x)
    assert candidate != base
    git(x, "update-ref", "refs/remotes/origin/master", candidate)
    result = run(repo, "upstream_context.py", "--context-base", candidate)
    assert result.returncode == 2 and "old.xhtml" in result.stdout, result
    assert not (repo / ".triage/upstream_context.txt").exists()
