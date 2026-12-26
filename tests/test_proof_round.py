"""通校的真实出入口：读件覆盖、证据、跨卷模拟与两次本地提交。"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL = Path(".agents/skills/agent-proofread")
CODE = "S1_01"
VOL = "【S1_01】测试"
FILE = "S1_01-01_Test.xhtml"
HEADER = "旧\t新\t注释\n"


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root).decode().strip()


def write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def dump(p, doc):
    write(p, json.dumps(doc, ensure_ascii=False))


def run(root, *args, error=None):
    result = subprocess.run(
        [sys.executable, "scripts/agent_proofread/run.py", *args],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf8",
        env={
            **os.environ,
            "GIT_ALLOW_PROTOCOL": "",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        },
    )
    log = result.stdout + result.stderr
    if error is not None:
        assert result.returncode and error in log, log
    else:
        assert not result.returncode, log
    return log


def package(folder, code, para):
    name = f"{code}-01_Test.xhtml"
    write(
        folder / "META-INF/container.xml",
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
    )
    write(
        folder / "OEBPS/book.opf",
        f'<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="a" href="Text/{name}" media-type="application/xhtml+xml"/><item id="b" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/></manifest><spine><itemref idref="a"/></spine></package>',
    )
    write(folder / "OEBPS/nav.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml"/>')
    write(
        folder / "OEBPS/Text" / name,
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>\n'
        + para
        + "\n</body></html>\n",
    )


def build_repo(tmp_path: Path) -> Path:
    root = tmp_path / "y"
    x = root / "index-X"
    jp = tmp_path / "index-jp"
    for p in (root, x):
        p.mkdir()
        git(p, "init", "-q")
        git(p, "config", "user.name", "Test")
        git(p, "config", "user.email", "test@example.invalid")
    shutil.copytree(
        ROOT / "scripts", root / "scripts", ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copytree(ROOT / SKILL, root / SKILL)
    shutil.copy2(ROOT / ".gitattributes", root / ".gitattributes")
    write(root / ".gitignore", ".triage/\n__pycache__/\n")
    write(
        root / ".gitmodules",
        '[submodule "index-X"]\n path = index-X\n url = unused\n ignore = untracked\n',
    )
    write(root / SKILL / "status.md", "| S1_01 | 测试 | ✓ | — | — |\n")
    write(
        x / "tools/alignment_rules.py", "PAIR_RULES={}\nTEXTUAL_IMAGE_HEADERS=set()\n"
    )
    write(root / "rules/_common.tsv", HEADER + "旧字\t旧词\t\n")
    write(root / "rules" / f"{VOL}.tsv", HEADER + "#说明\t\t\n前\t开头\t\n")
    aligned = jp / ".cache/bw_aligned"
    for code in (CODE, "S1_02"):
        vol = f"【{code}】测试"
        para = (
            "<p>前错字错字旧字</p>\n<p>共用</p>"
            if code == CODE
            else "<p>另卷</p>\n<p>共用</p>"
        )
        package(x / "EPUB" / vol, code, para)
        package(
            root / "EPUB" / vol,
            code,
            para.replace("前", "开头").replace("旧字", "旧词"),
        )
        write(jp / vol / "text/page.xhtml", "<p>誤字</p>\n<p>共有</p>")
        write(aligned / code / f"{code}-01.xhtml", "\n誤字\n共有\n\n")
    dump(
        aligned / "manifest.json",
        {c: {"status": "pass", "units": 1} for c in [CODE, "S1_02"]},
    )
    for p in (x, root):
        git(p, "add", "-A")
        git(p, "commit", "-qm", "fixture")
    return root


@pytest.fixture
def repo(copy_repo, tmp_path):
    return copy_repo(build_repo, tmp_path)


def prepare(root):
    run(root, "prepare", CODE, "--target-chars", "8")
    [p] = (root / ".triage/agent_proofread").glob("*/plan.json")
    return p.parent


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def receipts(folder):
    plan = json.loads((folder / "plan.json").read_bytes())
    tasks = plan["tasks"]
    assert len(tasks) == 2
    finding = {
        "file": FILE,
        "line": 2,
        "quote": "错字",
        "category": "误译存疑",
        "jp_evidence": "誤字",
        "issue": "修复",
        "confidence": "高",
    }
    out = []
    for i, task in enumerate(tasks, 1):
        p = folder / f"chunk-{i:02}.txt"
        text = p.read_text(encoding="utf8").splitlines()
        out.append(
            {
                "id": f"child-{i}",
                "model": "reader",
                "task": task,
                "reads": {p.as_posix(): [[1, len(text), sha("\n".join(text))]]},
                "instructions": [plan["template"]],
                "result": {
                    "findings": [finding, finding] if i == 1 else [],
                    "stats": {"note": "已读"},
                },
            }
        )
    return out


def candidates(folder, *, reject=None):
    write(
        folder / "candidates/S1_01.tsv", HEADER + "错字\t正字\t原文「誤字」；订正。\n"
    )
    write(
        folder / "candidates/_common.tsv", HEADER + "共用\t共通\t原文「共有」；术语。\n"
    )
    dump(
        folder / "decisions.json",
        {"accept": [1], "reject": reject or {}, "replace": {}},
    )


def test_replay_round(repo):
    folder = prepare(repo)
    a, b = receipts(folder)
    findings = a["result"]["findings"]
    findings.append({**findings[0], "quote": "旧词"})
    path = folder / "one.json"
    dump(path, [a])
    run(repo, "collect", folder, path, error="缺块")
    assert not (folder / "review.md").exists()
    path = folder / "two.json"
    dump(path, [b])
    run(repo, "collect", folder, path)
    review = (folder / "review.md").read_text(encoding="utf-8")
    for label in (
        "原文",
        "誤字",
        "前错字错字旧字",
        "开头错字错字旧词",
        "_common.tsv:2",
        "旧字",
        "旧词",
    ):
        assert label in review
    candidates(folder, reject={"2": "沿用现译"})
    run(repo, "preview", folder)
    info = json.loads((folder / "preview.json").read_bytes())
    assert len(info["hits"]) == 4 and len(info["rows"]) == 3
    assert not git(repo, "status", "--porcelain")
    token = sha((folder / "preview.json").read_text(encoding="utf8"))
    run(repo, "apply", folder, "--approve", token)
    assert "开头正字正字旧词" in (repo / "EPUB" / VOL / "OEBPS/Text" / FILE).read_text(
        encoding="utf8"
    )
    run(repo, "finish", folder, "--model", "editor", "--commit")
    assert (
        git(repo, "log", "-1", "--format=%s", "HEAD^")
        == "fix: 校正 S1_01（3 处文本修订）"
    )
    body = git(repo, "log", "-1", "--format=%b", "HEAD^")
    assert "错字→正字" in body and "共用→共通" in body
    assert f"不采第 2 项：{FILE}:2 旧词：沿用现译" in body.splitlines()
    line = (repo / SKILL / "status.md").read_text(encoding="utf8")
    assert all(
        k in line
        for k in ("editor", "reader", "3 处", git(repo, "rev-parse", "HEAD^")[:8])
    )
    assert "token" not in line and not git(repo, "status", "--porcelain")
    before = git(repo, "rev-parse", "HEAD")
    run(repo, "finish", folder, "--model", "editor", "--commit")
    assert git(repo, "rev-parse", "HEAD") == before


def test_incomplete_or_stale_delivery(repo):
    folder = prepare(repo)
    a, b = receipts(folder)
    path = folder / "wave.json"
    for fail, key in [
        ("阅读覆盖", {"reads": {}}),
        ("主区间", {"result": a["result"]}),
        ("派发", {"task": {**b["task"], "context": "错"}}),
        ("模板", {"instructions": []}),
        ("schema", {"result": {"findings": []}}),
    ]:
        dump(path, [dict(b, **key)])
        run(repo, "collect", folder, path, error=fail)
    dump(path, [a, b])
    p = folder / "chunk-01.txt"
    before = p.read_bytes()
    p.write_bytes(before + b"x")
    run(repo, "collect", folder, path, error="材料")
    assert p.read_bytes() == before + b"x"
    p.write_bytes(before)
    run(repo, "collect", folder, path)
    candidates(folder)
    write(repo.parent / "index-jp" / VOL / "text/page.xhtml", "已换源")
    run(repo, "preview", folder, error="原文")
    assert not git(repo, "status", "--porcelain")


def test_block_misplaced_evidence_and_drift(repo):
    folder = prepare(repo)
    path = folder / "wave.json"
    dump(path, receipts(folder))
    run(repo, "collect", folder, path)
    candidates(folder)
    common = folder / "candidates/_common.tsv"
    old = common.read_bytes()
    write(common, HEADER + "共用\t共通\t原文「誤字」；错行。\n")
    run(repo, "preview", folder, error="依据")
    common.write_bytes(old)
    run(repo, "preview", folder)
    token = sha((folder / "preview.json").read_text(encoding="utf8"))
    write(common, HEADER + "共用\t不同\t原文「共有」；已改。\n")
    run(repo, "apply", folder, "--approve", token, error="预览")
    assert not git(repo, "status", "--porcelain")
    common.write_bytes(old)
    write(repo / "other.txt", "不属于任务")
    git(repo, "add", "other.txt")
    run(repo, "apply", folder, "--approve", token, error="工作区")
    assert git(repo, "status", "--porcelain") == "A  other.txt"


def test_misalignment_requires_current_original_page(repo):
    # 行数相同不代表语义对齐。只允许以具体原文页纠正错行。
    write(
        repo.parent / "index-jp/.cache/bw_aligned/S1_01/S1_01-01.xhtml",
        "\nずれ\n共有\n\n",
    )
    folder = prepare(repo)
    path = folder / "results.json"
    dump(path, receipts(folder))
    run(repo, "collect", folder, path)
    candidates(folder)
    run(repo, "preview", folder, error="依据")
    decisions = {
        "accept": [1],
        "reject": {},
        "locate": {f"{FILE}:2": "text/not-this-page.xhtml"},
    }
    dump(folder / "decisions.json", decisions)
    run(repo, "preview", folder, error="原文页")
    decisions["locate"] = {f"{FILE}:2": "text/page.xhtml"}
    dump(folder / "decisions.json", decisions)
    run(repo, "preview", folder)
    assert "text/page.xhtml" in (folder / "preview.md").read_text(encoding="utf8")


def test_unpaired_zero_findings_and_no_fake_fix(repo):
    # 本卷不按行对齐，别卷仍受全树门禁保护。
    manifest = repo.parent / "index-jp/.cache/bw_aligned/manifest.json"
    dump(manifest, {"S1_02": {"status": "pass", "units": 1}})
    folder = prepare(repo)
    plan = json.loads((folder / "plan.json").read_bytes())
    assert not plan["paired"] and len(plan["tasks"]) == 2
    p = repo / "EPUB" / VOL / "OEBPS/Text" / FILE
    text = p.read_text(encoding="utf8").splitlines()
    reports = []
    for i, task in enumerate(plan["tasks"]):
        assert folder.name in task["goal"]
        reports.append(
            {
                "id": str(i),
                "model": "editor",
                "task": task,
                "result": {"findings": [], "stats": {"note": ""}},
                "instructions": [plan["template"]],
                "reads": {p.as_posix(): [[1, len(text), sha("\n".join(text))]]},
            }
        )
    path = folder / "zero.json"
    dump(path, reports)
    run(repo, "collect", folder, path)
    run(repo, "preview", folder)
    token = sha((folder / "preview.json").read_text(encoding="utf8"))
    before = git(repo, "rev-parse", "HEAD")
    run(repo, "apply", folder, "--approve", token)
    run(repo, "finish", folder, "--model", "editor", "--commit")
    assert git(repo, "rev-parse", "HEAD^") == before
    assert (
        git(repo, "diff", "--name-only", "HEAD^", "HEAD")
        == (SKILL / "status.md").as_posix()
    )
    row = (repo / SKILL / "status.md").read_text(encoding="utf8")
    assert "0 处" in row and row.count("editor") == 1
    run(repo, "prepare", CODE, error="已通校")


def test_explicit_bounds_replacement_and_interrupted_commit(repo):
    folder = prepare(repo)
    a, b = receipts(folder)
    wave = folder / "wave.json"
    # 仅漏传 schema：仍按计划校验实际记录。对照语料出现过的错行引文不得采纳。
    b["task"].pop("output_schema")
    a["result"]["findings"][0]["jp_evidence"] = "共有"
    dump(wave, [a, b])
    assert "schema" in run(repo, "collect", folder, wave)
    candidates(folder)
    run(repo, "preview", folder, error="引文未核实")
    pattern = r"前错字错字旧字(?=</p>\n<p>共用)"
    choice = {
        "accept": [1],
        "reject": {},
        "correct": {"1": {"jp_evidence": "誤字"}},
        "replace": {CODE: ["前"]},
    }
    dump(folder / "decisions.json", choice)
    write(
        folder / "candidates/S1_01.tsv",
        f"{HEADER}{pattern}\t开头正字旧词\t原文「誤字」；定界。\n",
    )
    run(repo, "preview", folder, error="正则守卫")
    choice["bounds"] = {pattern: "前错字错字旧字"}
    dump(folder / "decisions.json", choice)
    run(repo, "preview", folder)
    token = sha((folder / "preview.json").read_text(encoding="utf8"))
    run(repo, "apply", folder, "--approve", token)
    command = ["finish", folder, "--model", "editor", "--commit"]
    # 精确复现 git commit 在钩子处失败、已核准内容仍在索引的状态。
    hook = repo / ".git/hooks/pre-commit"
    write(hook, "#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    before = git(repo, "rev-parse", "HEAD")
    run(repo, *command, error="git commit")
    assert git(repo, "rev-parse", "HEAD") == before and git(
        repo, "diff", "--cached", "--name-only"
    )
    hook.unlink()
    run(repo, *command)
    assert git(repo, "rev-parse", "HEAD~2") == before
    assert "#说明\t\t" in (repo / "rules" / f"{VOL}.tsv").read_text(encoding="utf8")
