"""真实 Git 索引：挂起、改名、重试与审查材料的生命周期。"""

import importlib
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


def run_python(root: Path, *args: str, local: bool = False):
    return subprocess.run(
        [sys.executable, *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env={
            **os.environ,
            "GIT_ALLOW_PROTOCOL": "file" if local else "",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )


def run(root: Path, script: str, *args: str, local: bool = False):
    return run_python(root, str(root / "scripts/sync" / script), *args, local=local)


def build_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    x = root / "index-X"
    init(root)
    init(x)
    scripts = root / "scripts/sync"
    scripts.mkdir(parents=True)
    for source in SYNC.glob("*.py"):
        (scripts / source.name).write_bytes(source.read_bytes())
    # 干净克隆也按 Y 的交付行尾检出，不受宿主 core.autocrlf 影响。
    (root / ".gitattributes").write_bytes(
        (SYNC.parents[1] / ".gitattributes").read_bytes()
    )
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


CHAPTER = "EPUB/【S1_01】测试/OEBPS/Text/S1_01-02_Chapter1.xhtml"


def build_aligned_repo(tmp_path: Path) -> Path:
    repo = build_repo(tmp_path)
    x = repo / "index-X"
    (repo / "scripts/jp_align.py").write_bytes(
        (SYNC.parent / "jp_align.py").read_bytes()
    )
    (x / "tools").mkdir()
    (x / "tools/alignment_rules.py").write_text(
        "TEXTUAL_IMAGE_HEADERS=set()\nPAIR_RULES={}\n", encoding="utf-8"
    )
    for where in (x, repo):
        chapter = where / CHAPTER
        chapter.parent.mkdir(parents=True)
        chapter.write_text("<p>旧词</p>\n", encoding="utf-8", newline="\n")
        commit(where)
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
    return repo


@pytest.fixture
def repo(copy_repo, tmp_path):
    return copy_repo(build_repo, tmp_path)


@pytest.fixture
def aligned_repo(copy_repo, tmp_path):
    return copy_repo(build_aligned_repo, tmp_path)


@pytest.mark.wsl_fast
def test_copy_repo_disables_auto_maintenance_only_during_build(
    copy_repo, tmp_path, monkeypatch
):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "maintenance.auto")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")

    def build(parent):
        repo = build_repo(parent)
        for root in (repo, repo / "index-X"):
            assert git(root, "config", "--bool", "maintenance.auto").strip() == b"false"
        return repo

    repo = copy_repo(build, tmp_path)
    assert git(repo, "config", "--bool", "maintenance.auto").strip() == b"true"


def advance(repo, text="新词"):
    x = repo / "index-X"
    (x / CHAPTER).write_text(f"<p>{text}</p>\n", encoding="utf-8", newline="\n")
    target = commit(x)
    git(x, "update-ref", "refs/remotes/origin/master", target)
    assert run(repo, "x2y.py").returncode == 0
    return target


@pytest.mark.parametrize("rename", [False, True])
@pytest.mark.wsl_fast
def test_hold_survives_unstaging_and_retry(aligned_repo: Path, rename: bool):
    repo = aligned_repo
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
    before = materials.read_bytes()
    for attempt in range(2):
        result = run(repo, "triage_text.py", "--commit")
        assert result.returncode == 1 and "挂起" in result.stdout, result
        assert ("未配置 indexy.backupRepoId" in result.stdout) == (attempt == 0)
        assert not git(repo, "ls-tree", "HEAD", "--", "EPUB/" + rel)
        assert git(repo, "ls-tree", "HEAD", "--", "EPUB/旧卷/old.xhtml")
        assert rel in hold.read_text(encoding="utf-8")
        assert materials.read_bytes() == before
    hold.write_text("", encoding="utf-8")
    result = run(repo, "triage_text.py", "--commit")
    assert result.returncode == 0, result
    assert "备份" not in result.stdout
    assert git(repo, "show", "HEAD:EPUB/" + rel) == new.read_bytes()
    assert not git(repo, "status", "--porcelain")


@pytest.mark.parametrize("failure", ["dirty-x", "jp", "jp-with-rules"])
@pytest.mark.wsl_fast
def test_finish_checks_actual_source_and_alignment(aligned_repo, failure):
    repo = aligned_repo
    git(repo, "config", "--local", "indexy.backupRepoId", "invalid")
    before = git(repo, "rev-parse", "HEAD")
    advance(repo)
    assert run(repo, "run_all.py").returncode == 0
    rules = repo / "rules/_common.tsv"
    if failure == "jp-with-rules":
        rules.write_text("旧\t新\t注释\n新词\t修订\t\n", encoding="utf-8")
        assert run(repo, "x2y.py").returncode == 0
    if failure == "dirty-x":
        for where in (repo, repo / "index-X"):
            (where / CHAPTER).write_bytes(b"dirty")
    else:
        (repo.parent / "index-jp/.cache/bw_aligned/manifest.json").unlink()
    pending = rules.read_bytes(), (repo / CHAPTER).read_bytes()
    result = run(repo, "run_all.py", "--finish")
    assert (
        result.returncode
        and ("index-X/EPUB" if failure == "dirty-x" else "JP")
        in result.stdout + result.stderr
    ), result
    assert "indexy.backupRepoId" not in result.stdout + result.stderr
    assert git(repo, "rev-parse", "HEAD") == before
    assert pending == (rules.read_bytes(), (repo / CHAPTER).read_bytes())


@pytest.mark.wsl_fast
def test_offline_finish_preserves_annotated_material(aligned_repo):
    repo = aligned_repo
    rel = CHAPTER.removeprefix("EPUB/")
    current = advance(repo)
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
                "task_key": json.loads(
                    (triage / "review_chunks/task_00.json").read_bytes()
                )["task_key"],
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


@pytest.mark.wsl_fast
def test_sync_rejects_reverse_before_checkout_and_accepts_annotated_tag(aligned_repo):
    repo = aligned_repo
    x = repo / "index-X"
    start = git(x, "rev-parse", "HEAD").decode().strip()
    target = advance(repo)
    git(x, "tag", "-a", "2026.12.10", "-m", "fixture")
    git(x, "checkout", "--detach", start)
    assert run(repo, "x2y.py").returncode == 0
    remote = repo.parent / "origin.git"
    git(repo, "init", "--bare", "-q", str(remote))
    git(
        remote,
        "fetch",
        str(x),
        f"{target}:refs/heads/master",
        "refs/tags/2026.12.10:refs/tags/2026.12.10",
    )
    git(x, "remote", "add", "origin", str(remote))
    for ref in ("HEAD~1", "HEAD^{tree}"):
        result = run(repo, "run_all.py", "--sync", ref, local=True)
        assert result.returncode != 0
        assert git(x, "rev-parse", "HEAD").decode().strip() == start
        assert not git(repo, "status", "--porcelain")
        assert not (repo / ".triage/review_changes.json").exists()
    result = run(repo, "run_all.py", "--sync", "2026.12.10", local=True)
    assert result.returncode == 0, result
    assert run(repo, "run_all.py", "--finish").returncode == 0
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    git(x, "checkout", "--detach", start)
    assert run(repo, "x2y.py").returncode == 0
    assert run(repo, "triage_text.py").returncode == 0
    assert run(repo, "upstream_context.py", "--context-base", start).returncode != 0
    assert run(repo, "run_all.py", "--finish").returncode != 0
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target


@pytest.mark.wsl_fast
def test_finish_and_aggregate_reject_changed_source(aligned_repo):
    repo = aligned_repo
    start = git(repo, "rev-parse", "HEAD")
    advance(repo)
    for cmd in ("run_all.py", "prepare_review.py"):
        assert run(repo, cmd).returncode == 0
    row = {
        "id": 0,
        "task_key": json.loads(
            (repo / ".triage/review_chunks/task_00.json").read_bytes()
        )["task_key"],
        "verdict": "ok",
        "cls": "semantic",
        "jp": "原文",
        "reason": "已核实",
    }
    (repo / ".triage/verdicts/task_00.jsonl").write_text(
        json.dumps(row) + "\n", encoding="utf-8"
    )
    assert run(repo, "aggregate_verdicts.py").returncode == 0
    advance(repo, "换源")
    for script, args in [
        ("aggregate_verdicts.py", ()),
        ("prepare_review.py", ("--pending",)),
        ("run_all.py", ("--finish",)),
        ("triage_text.py", ("--commit",)),
    ]:
        result = run(repo, script, *args)
        assert result.returncode != 0 and "轮次" in result.stderr + result.stdout, (
            result
        )
        assert git(repo, "rev-parse", "HEAD") == start


@pytest.mark.wsl_fast
def test_rewrite_requires_verified_context_before_finish(aligned_repo):
    repo = aligned_repo
    x = repo / "index-X"
    git(x, "checkout", "--orphan", "replacement")
    (x / "docs").mkdir()
    doc = x / "docs/translation-spec.md"
    doc.write_text("说明", encoding="utf-8")
    equivalent = commit(x)
    doc.write_text("规范", encoding="utf-8")
    policy = commit(x)
    target = advance(repo)
    assert run(repo, "run_all.py").returncode != 0
    assert run(repo, "run_all.py", "--finish").returncode != 0
    assert (
        run(repo, "upstream_context.py", "--context-base", equivalent).returncode == 0
    )
    context = (repo / ".triage/upstream_context.txt").read_text(encoding="utf-8")
    assert "docs/translation-spec.md" in context and policy[:8] in context
    assert run(repo, "run_all.py", "--finish").returncode == 0
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target


@pytest.mark.parametrize("kind", ["modify", "add-delete", "rename"])
@pytest.mark.wsl_fast
def test_finish_preserves_distinct_staged_rules(aligned_repo, kind):
    repo = aligned_repo
    advance(repo)
    assert run(repo, "run_all.py").returncode == 0
    common = repo / "rules/_common.tsv"
    other = repo / "rules/旧卷.tsv"
    target = common if kind == "modify" else other
    if kind == "rename":
        common.rename(other)
    target.write_text("旧\t新\t注释\n临时\t独有\t\n", encoding="utf-8")
    git(repo, "add", "-A", "rules")
    if kind == "add-delete":
        target.unlink()
    else:
        target.write_text("旧\t新\t注释\n", encoding="utf-8")
    before = git(repo, "write-tree"), git(repo, "rev-parse", "HEAD")
    result = run(repo, "run_all.py", "--finish")
    assert result.returncode != 0 and "暂存" in result.stderr + result.stdout, result
    assert before == (git(repo, "write-tree"), git(repo, "rev-parse", "HEAD"))
    assert not (repo / ".triage/rules_backup").exists()


@pytest.mark.wsl_fast
def test_ignored_file_cannot_be_omitted_from_sync(aligned_repo):
    repo = aligned_repo
    x = repo / "index-X"
    new = "EPUB/旧卷/图.jpg"
    (x / new).write_bytes(b"image")
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/exclude").write_text("*.jpg\n", encoding="utf-8")
    before = git(repo, "rev-parse", "HEAD")
    advance(repo)
    result = run(repo, "run_all.py")
    if not result.returncode:
        result = run(repo, "run_all.py", "--finish")
    assert result.returncode and "图.jpg" in result.stderr + result.stdout, result
    assert git(repo, "rev-parse", "HEAD") == before
    (repo / ".git/info/exclude").write_text("", encoding="utf-8")
    assert run(repo, "run_all.py").returncode == 0
    assert run(repo, "run_all.py", "--finish").returncode == 0
    assert git(repo, "show", "HEAD:" + new) == b"image"
    assert run(repo, "check_y_freshness.py", "--committed").returncode == 0
    git(repo, "rm", "--cached", new)
    git(repo, "commit", "-qm", "omit")
    assert run(repo, "check_y_freshness.py").returncode == 0
    result = run(repo, "check_y_freshness.py", "--committed")
    assert result.returncode and "图.jpg" in result.stderr, result


@pytest.mark.wsl_fast
def test_direct_commit_requires_rendered_tree_and_alignment(aligned_repo):
    repo = aligned_repo
    before = git(repo, "rev-parse", "HEAD")
    advance(repo)
    assert run(repo, "run_all.py").returncode == 0
    (repo / CHAPTER).write_text("手改", encoding="utf-8")
    result = run(repo, "triage_text.py", "--commit")
    assert result.returncode and "滞后" in result.stdout + result.stderr, result
    assert run(repo, "x2y.py").returncode == 0
    (repo.parent / "index-jp/.cache/bw_aligned/manifest.json").unlink()
    result = run(repo, "triage_text.py", "--commit")
    assert result.returncode and "JP" in result.stdout + result.stderr, result
    assert git(repo, "rev-parse", "HEAD") == before


@pytest.mark.wsl_fast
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


@pytest.mark.wsl_fast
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


@pytest.fixture
def backup(repo, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.syspath_prepend(str(SYNC))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    backup_x = importlib.import_module("backup_x")

    remote = repo.parent / "local backup.git"
    git(repo, "init", "--bare", "-q", str(remote))
    monkeypatch.setattr(backup_x, "destination", lambda: str(remote))
    return backup_x, remote


@pytest.mark.wsl_fast
def test_backup_requires_explicit_push(backup):
    app, remote = backup
    with pytest.raises(SystemExit) as exc:
        app.main(["--p"])
    assert exc.value.code == 2
    assert not git(remote, "for-each-ref")


@pytest.mark.wsl_fast
def test_standalone_backup_requires_configuration(repo):
    result = run(repo, "backup_x.py", "--push")
    assert result.returncode == 2 and "indexy.backupRepoId" in result.stderr, result


@pytest.mark.parametrize(
    "script,flag", [("run_all.py", "--f"), ("triage_text.py", "--c")]
)
@pytest.mark.wsl_fast
def test_backup_capable_finish_requires_full_flag(aligned_repo, script, flag):
    repo = aligned_repo
    before = git(repo, "rev-parse", "HEAD")
    advance(repo)
    assert run(repo, "run_all.py").returncode == 0
    result = run(repo, script, flag)
    assert result.returncode == 2 and flag in result.stderr, result
    assert git(repo, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.wsl_fast
def test_commit_backs_up_pins_only_on_advance(aligned_repo, held):
    repo = aligned_repo
    remote = repo.parent / "local backup.git"
    git(repo, "init", "--bare", "-q", str(remote))
    target = advance(repo)
    exported = run(repo, "run_all.py")
    assert exported.returncode == 0 and "私有备份" not in exported.stdout, exported
    if held:
        (repo / ".triage/hold.txt").write_text(
            CHAPTER.removeprefix("EPUB/") + "\t待核\n", encoding="utf-8"
        )

    # 仅替换 GitHub 目标发现；本地裸仓执行真实的查缺、原子推送和回读。
    wrapper = (
        "import sys\n"
        "sys.path.insert(0, 'scripts/sync')\n"
        "import backup_x, triage_text\n"
        f"backup_x.destination = lambda: {str(remote)!r}\n"
        "triage_text.main()\n"
    )
    result = run_python(repo, "-c", wrapper, "--commit", local=True)
    assert result.returncode == int(held), result
    assert ("挂起" in result.stdout) == held
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    pins = {
        git(repo, "rev-parse", f"{rev}:index-X").decode().strip()
        for rev in git(repo, "rev-list", "HEAD").decode().splitlines()
    }
    assert set(
        git(remote, "for-each-ref", "--format=%(refname) %(objectname)")
        .decode()
        .splitlines()
    ) == {f"refs/heads/pins/{p} {p}" for p in pins}
    assert f"{len(pins)}/{len(pins)}" in result.stdout
    assert not git(repo / "index-X", "for-each-ref", "refs/heads/pins/")

    before = git(repo, "rev-parse", "HEAD")
    again = run_python(repo, "-c", wrapper, "--commit", local=True)
    assert again.returncode == int(held), again
    assert "历史 pin 引用覆盖" not in again.stdout
    assert git(repo, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.wsl_fast
def test_finish_reports_backup_failure_without_losing_sync(aligned_repo, deferred):
    repo = aligned_repo
    git(repo, "config", "--local", "indexy.backupRepoId", "invalid")
    target = advance(repo)
    assert run(repo, "run_all.py").returncode == 0
    if deferred:
        (repo / "rules/_common.tsv").write_text(
            "旧\t新\t注释\n新词\t修订\t\n", encoding="utf-8"
        )
        assert run(repo, "x2y.py").returncode == 0
    result = run(repo, "run_all.py", "--finish")
    assert git(repo, "rev-parse", "HEAD:index-X").decode().strip() == target
    assert git(repo, "show", "HEAD:" + CHAPTER).decode() == "<p>新词</p>\n"
    assert result.returncode != 0 and "indexy.backupRepoId" in result.stderr, result
    assert "backup_x.py --push" in result.stderr
    if deferred:
        assert "待提交" in result.stderr and "rules/_common.tsv" in result.stderr
        assert "修订" in (repo / CHAPTER).read_text(encoding="utf-8")
    else:
        assert "工作区已清零" in result.stdout
        assert not git(repo, "status", "--porcelain")


@pytest.mark.wsl_fast
def test_backup_bootstrap_increment_and_independent_restore(repo, backup, capsys):
    app, remote = backup
    x = repo / "index-X"
    first = git(x, "rev-parse", "HEAD").decode().strip()
    bundle = repo / ".triage/recovery/first.bundle"
    assert run(repo, "archive_x.py", str(bundle)).returncode == 0
    x.rename(repo.parent / "old X")
    assert app.main(["--bundle", str(bundle)]) == 1
    out = capsys.readouterr().out
    assert "0/1" in out and "--push" in out and first in out
    assert not git(remote, "for-each-ref")
    assert app.main(["--push", "--bundle", str(bundle), "--verify"]) == 0
    assert (
        git(remote, "rev-parse", f"refs/heads/pins/{first}").decode().strip() == first
    )
    init(x)
    (x / "EPUB").mkdir()
    (x / "EPUB/new.xhtml").write_text("第二版", encoding="utf-8")
    second = commit(x)
    commit(repo)
    (x / "EPUB/new.xhtml").write_text("未采用", encoding="utf-8")
    not_pinned = commit(x)
    git(x, "tag", "unrelated")
    assert app.main([]) == 1
    assert "1/2" in capsys.readouterr().out
    assert app.main(["--push"]) == 0
    assert app.main(["--push"]) == 0
    assert not git(x, "for-each-ref", "refs/heads/pins/")
    assert git(x, "rev-parse", "HEAD").decode().strip() == not_pinned
    assert set(
        git(remote, "for-each-ref", "--format=%(refname) %(objectname)")
        .decode()
        .splitlines()
    ) == {f"refs/heads/pins/{p} {p}" for p in (first, second)}
    x.rename(repo.parent / "new X")
    bundle.unlink()
    assert app.main(["--verify"]) == 0
    assert "2/2" in capsys.readouterr().out
    git(remote, "update-ref", f"refs/heads/pins/{second}", first)
    assert app.main(["--push"]) == 2
    assert "引用冲突" in capsys.readouterr().err
    assert (
        git(remote, "rev-parse", f"refs/heads/pins/{second}").decode().strip() == first
    )


@pytest.mark.wsl_fast
def test_backup_race_cannot_move_even_fast_forward_or_partially_publish(
    repo, backup, monkeypatch
):
    app, remote = backup
    x = repo / "index-X"
    first = git(x, "rev-parse", "HEAD").decode().strip()
    (x / "EPUB/旧卷/old.xhtml").write_text("第二版", encoding="utf-8")
    second = commit(x)
    commit(repo)
    real = app.bare
    attempted = []

    def race(path, *args, **kwargs):
        if "push" in args:
            attempted.append(True)
            git(
                remote,
                "fetch",
                "--no-tags",
                str(x),
                f"{first}:refs/heads/pins/{second}",
            )
        return real(path, *args, **kwargs)

    monkeypatch.setattr(app, "bare", race)
    assert app.main(["--push"]) == 2
    assert attempted == [True]
    assert git(
        remote, "for-each-ref", "--format=%(refname) %(objectname)"
    ).decode().splitlines() == [f"refs/heads/pins/{second} {first}"]


@pytest.mark.parametrize(
    "unsafe", ["private", "id", "fork", "actions", "owner", "archived"]
)
@pytest.mark.wsl_fast
def test_backup_private_identity_guard(repo, monkeypatch, unsafe):
    monkeypatch.chdir(repo)
    monkeypatch.syspath_prepend(str(SYNC))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    backup_x = importlib.import_module("backup_x")

    git(repo, "config", "--local", "indexy.backupRepoId", "123")
    info = {
        "id": 123,
        "full_name": "owner/backup",
        "private": True,
        "fork": False,
        "archived": False,
        "disabled": False,
    }
    responses = {
        "user": {"login": "owner"},
        "repositories/123": info,
        "repos/owner/backup/actions/permissions": {"enabled": False},
    }
    monkeypatch.setattr(backup_x, "gh", responses.__getitem__)
    assert backup_x.destination() == "https://github.com/owner/backup.git"
    if unsafe == "actions":
        responses["repos/owner/backup/actions/permissions"]["enabled"] = True
    elif unsafe == "owner":
        responses["user"]["login"] = "other"
    elif unsafe == "id":
        info["id"] = 345
    else:
        info[unsafe] = not info[unsafe]
    with pytest.raises(ValueError):
        backup_x.destination()
