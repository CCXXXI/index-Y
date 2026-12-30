import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TAG_SCRIPT = PROJECT_ROOT / "scripts" / "tag.py"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


def commit(repo: Path, text: str) -> str:
    (repo / "book.txt").write_text(text, encoding="utf-8")
    git(repo, "add", "book.txt")
    git(repo, "commit", "-qm", text)
    return git(repo, "rev-parse", "HEAD")


def init_repo(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")
    return path


def run_tag(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(TAG_SCRIPT)],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def remote_tag_names(bare: Path) -> list[str]:
    out = git(bare, "tag", "-l")
    return out.splitlines() if out else []


@pytest.mark.parametrize("follow_tags", [True, False])
@pytest.mark.wsl_fast
def test_tag_push_only_publishes_target_tag(tmp_path: Path, follow_tags: bool) -> None:
    repo = init_repo(tmp_path / "repo")
    old = commit(repo, "old")
    head = commit(repo, "new")
    bare = tmp_path / "origin.git"
    git(repo, "init", "--bare", "-q", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    git(repo, "tag", "-a", "-m", "bookmark", "local-bookmark", head)
    git(repo, "tag", "-a", "-m", "old release", "v20250101T0000", old)
    git(repo, "config", "push.followTags", "true" if follow_tags else "false")

    result = run_tag(repo)

    assert result.returncode == 0, result.stderr
    tag = result.stdout.strip()
    assert tag != "v20250101T0000"
    assert remote_tag_names(bare) == [tag]
    assert git(bare, "rev-parse", f"{tag}^{{commit}}") == head


@pytest.mark.wsl_fast
def test_tag_compares_fetched_main_not_stale_origin_main(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    b = commit(repo, "b")
    bare = tmp_path / "origin.git"
    git(repo, "init", "--bare", "-q", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")

    # 在裸仓侧拉取 C，不更新本地 origin/main（仍停在 B）。
    c = commit(repo, "c")
    git(bare, "fetch", "-q", str(repo), f"{c}:refs/heads/main")
    git(repo, "reset", "-q", "--hard", b)
    assert git(repo, "rev-parse", "HEAD") == b
    assert git(repo, "rev-parse", "origin/main") == b

    # 非默认 narrow refspec：显式 fetch main 只更新 FETCH_HEAD。
    git(
        repo,
        "config",
        "remote.origin.fetch",
        "+refs/heads/other:refs/remotes/origin/other",
    )

    rejected = run_tag(repo)
    assert rejected.returncode != 0
    assert "main" in rejected.stderr
    assert remote_tag_names(bare) == []
    assert git(repo, "rev-parse", "origin/main") == b

    # 正面对照：HEAD 前进到 C 后即使 origin/main 仍旧，也能正常发布到 C。
    git(repo, "fetch", "-q", "--no-tags", "origin", "main")
    git(repo, "checkout", "-q", "--detach", c)
    accepted = run_tag(repo)
    assert accepted.returncode == 0, accepted.stderr
    tag = accepted.stdout.strip()
    assert remote_tag_names(bare) == [tag]
    assert git(bare, "rev-parse", f"{tag}^{{commit}}") == c
