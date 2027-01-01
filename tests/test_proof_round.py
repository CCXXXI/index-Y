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
        if args[0] in ("context", "lookup", "tasks"):
            assert f"@stage {Path(args[1]).name} {args[0]} ok " in result.stderr
            return result.stdout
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
    git(root, "config", "--local", "indexy.proofreadRoutes", "reader deep")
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
    run(root, "prepare", CODE, "--manual", "--target-chars", "8")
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


@pytest.mark.wsl_fast
def test_replay_round(repo):
    folder = prepare(repo)
    a, b = receipts(folder)
    findings = a["result"]["findings"]
    findings.append({**findings[0], "quote": "旧词"})
    path = folder / "one.json"
    dump(path, [a])
    partial = run(repo, "collect", folder, path, error="缺块")
    assert not (folder / "review.md").exists()
    path = folder / "two.json"
    dump(path, [b])
    collected = run(repo, "collect", folder, path)
    fingerprint = sha(text(folder, "plan.json"))
    for result, status in ((partial, "error"), (collected, "ok")):
        [mark] = [s for s in result.splitlines() if s.startswith("@stage ")]
        assert mark.startswith(f"@stage {folder.name} collect {status} ")
        assert mark.split()[-1] == fingerprint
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
    args = ["finish", folder, "--model", "editor"]
    compact = run(repo, *args)
    assert token in compact and "commit-message.txt" in compact
    assert "上报 2 项，采纳 1 项" in compact and "4 次命中，变更 3 行" in compact
    assert "规则：本卷 1、其他分卷 0、通用 1" in compact
    assert "附带 1 卷" in compact and "未标来源" in compact
    assert "错字→正字" not in compact and "沿用现译" not in compact
    assert "模型： editor reader" in compact
    message = text(folder, "commit-message.txt")
    assert message in run(repo, *args, "--full") and "错字→正字" in message
    assert git(repo, "rev-parse", "HEAD") == info["base"]
    write(folder / "commit-message.txt", "不能从可编辑副本提交\n")
    run(repo, "finish", folder, "--model", "editor", "--commit")
    assert git(repo, "show", "-s", "--format=%B", "HEAD^") + "\n" == message
    # 交付后按批准版导出脱敏的阶段口径；不能把改动过的回执嫁接到另一批。
    report = run(repo, "stats", folder)
    assert "错字" not in report and "沿用现译" not in report and "goal" not in report
    spec = json.loads(report)
    assert spec["directory"] == folder.name
    assert spec["fingerprint"] == fingerprint
    assert spec["owners"] == [
        r["id"] for r in json.loads(text(folder, "accepted.json"))
    ]
    assert spec["actions"]["preview"]["--since"] == "delta"
    assert spec["followups"]["check"]["--preview"] == "preview"
    assert "--retry" in spec["edit_flags"]
    assert spec["milestones"] == ["collect", "preview", "apply", "commit"]
    assert spec["wait"]["between"] == ["collect", "apply"]
    assert "delta" in spec["wait"]["groups"]["validation"]
    assert spec["wait"]["query_files"] == ["query-*.md", "recall-*.txt"]
    assert {
        "--find",
        "--scope",
        "--index",
        "--reports",
        "--rows",
        "--scan",
        "--tally",
    } <= set(spec["wait"]["query_flags"])
    assert spec["artifact"]["worker_findings"] == [3, 0]  # 归并前按回执顺序
    assert spec["artifact"]["lines"]["附带"] == {"纯问叹": 0, "其他": 1}
    assert spec["artifact"]["hits"] == 4 and spec["artifact"]["reported"] == 2
    assert spec["artifact"]["main_nonpunct_lines"] == 2
    ledger = folder / "accepted.json"
    original = ledger.read_bytes()
    ledger.write_bytes(original + b" ")
    run(repo, "stats", folder, error="回执")
    ledger.write_bytes(original)
    preview = (folder / "preview.json").read_bytes()
    (folder / "preview.json").write_bytes(b"{}")
    run(repo, "stats", folder, error="预览指纹")
    (folder / "preview.json").write_bytes(preview)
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


@pytest.mark.wsl_fast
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


@pytest.mark.wsl_fast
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


@pytest.mark.wsl_fast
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
    report = (folder / "preview.md").read_text(encoding="utf8")
    assert "text/page.xhtml" in report and "誤字" in report and "ずれ" not in report


@pytest.mark.wsl_fast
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
        for name, lo, hi in plan["scopes"][i]:
            assert name == FILE and f"{p.as_posix()} 第 {lo}-{hi} 行" in task["goal"]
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
    compact = run(repo, "finish", folder, "--model", "editor")
    assert "只登记" in compact and "fix:" not in compact
    assert "纯问叹 0 行、其他 0 行" in compact
    message = (folder / "commit-message.txt").read_text(encoding="utf8")
    assert message.startswith("docs(agent-proofread):")
    run(repo, "finish", folder, "--model", "editor", "--commit")
    assert git(repo, "show", "-s", "--format=%B") + "\n" == message
    assert git(repo, "rev-parse", "HEAD^") == before
    assert (
        git(repo, "diff", "--name-only", "HEAD^", "HEAD")
        == (SKILL / "status.md").as_posix()
    )
    row = (repo / SKILL / "status.md").read_text(encoding="utf8")
    assert "0 处" in row and row.count("editor") == 1
    run(repo, "prepare", CODE, error="已通校")


@pytest.mark.wsl_fast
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
    assert "取代 1 条" in run(repo, *command[:-1])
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


def collect_wave(repo, *, more=(), needles=()):
    folder = prepare(repo)
    a, b = receipts(folder)
    findings = a["result"]["findings"]
    findings.extend({**findings[0], **fields} for fields in more)
    path = folder / "wave.json"
    dump(path, [a, b])
    args = []
    for i, data in enumerate(needles):
        file = folder / f"needles-{i}.txt"
        write(file, data)
        args.extend(["--needles", file])
    run(repo, "collect", folder, path, *args)
    candidates(folder)
    return folder


def text(folder, name):
    return (folder / name).read_text(encoding="utf8")


@pytest.mark.wsl_fast
def test_indexed_evidence_keeps_reverse_only_hits_and_all_anchors(repo):
    folder = collect_wave(
        repo,
        more=[{"quote": "旧词"}, {"quote": "旧词</p>\n<p>共用"}],
        needles=["错字\t誤字\n错字错字\n", "错字\t共有\n旧字\n"],
    )
    review = text(folder, "review.md")
    assert review.count("<p>开头错字错字旧词</p>") == 1
    assert "块 1：已读" in review and "块 2：已读" in review
    matches = text(folder, "evidence.md")
    assert "错字：X 2 / Y 2" in matches and "旧字：X 1 / Y 0" in matches
    assert matches.count("<p>前错字错字旧字</p>") == 1
    assert matches.count("<p>开头错字错字旧词</p>") == 1
    lines = matches.splitlines()
    ref = next(s for s in lines if s.startswith(r"旧词</p>\n<p>共用：X 0 / Y 1 → "))
    assert [lines[int(n) - 1].split()[0] for n in ref.split(" → ")[1].split(",")] == [
        "S1_01-01:2",
        "S1_01-01:3",
    ]
    anchors = run(repo, "lookup", folder, "誤字", "共有", "错字")
    assert "誤字" in anchors and "共有" in anchors and "text/page.xhtml" in anchors
    assert "S1_02-01_Test.xhtml" in matches and "<p>另卷</p>" in anchors
    assert "<p>共用</p>" in anchors and "对齐" in anchors
    # 日文单元中出现、中文没有任何关键词的行也须被找回。
    assert anchors.count("<p>开头错字错字旧词</p>") == 1
    assert "另卷" not in run(repo, "lookup", folder, "错字")
    assert "可直读扫描" in text(folder, "signals.md")
    assert "开头错字" not in run(
        repo, "lookup", folder, "错字", "没登记", error="未登记词"
    )
    run(repo, "collect", folder)
    assert "另卷" not in text(folder, "evidence.md")
    run(repo, "lookup", folder, "誤字", error="未登记词")


@pytest.mark.wsl_fast
def test_batch_context_is_read_only_and_merges_windows(repo):
    folder = collect_wave(repo)
    original = {f: f.read_bytes() for f in folder.rglob("*") if f.is_file()}
    output = run(
        repo,
        "context",
        folder,
        "S1_02-01:2",
        "S1_01-01:2,2-3",
        f"{FILE}:2",
        "--around",
        "0",
    )
    assert output.count("开头错字错字旧词") == 1 and "前错字错字旧字" in output
    assert "S1_02-01:2 Y <p>另卷</p>" in output and output.count("JP 誤字") == 2
    assert output.count("JP 共有") == 1 and "</body>" not in output
    assert "JP 共有" in run(repo, "context", folder, "S1_02-01:2")
    for ref in (
        "S1_01-01:3-1",
        "S1_01-01:2,",
        "S1_01-01:1,5",
        "S1_01-01:5",
        "S1_02-01:0",
        "S1_99-01:1",
        "../x:1",
    ):
        run(repo, "context", folder, ref, error="位置")
    assert original == {f: f.read_bytes() for f in folder.rglob("*") if f.is_file()}
    assert not git(repo, "status", "--porcelain")


SOURCED = HEADER.rstrip("\n") + "\t来源\n"


@pytest.mark.wsl_fast
def test_source_links_follow_changed_quotes_not_whole_line(repo):
    folder = collect_wave(repo, more=[{"quote": "开头错字"}])
    dump(folder / "decisions.json", {"accept": [1, 2], "reject": {}})
    main = folder / "candidates/S1_01.tsv"
    common = folder / "candidates/_common.tsv"
    write(
        main,
        SOURCED
        + "错字\t正字\t原文「誤字」；改。\t1,2\n旧字\t新字\t原文「誤字」；另改。\tP\n",
    )
    write(common, SOURCED + "共用\t共通\t原文「共有」；同题。\t2\n")
    log = run(repo, "preview", folder)
    doc = json.loads(text(folder, "preview.json"))
    same = sorted((h["offset"], h["reported"]) for h in doc["hits"] if h["line"] == 2)
    assert same == [(4, [1, 2]), (6, [1]), (8, [])]
    assert "上报原位 2、同题扩查 1、独立补正 1" in log
    assert "上报原位 0、同题扩查 1、独立补正 0" in log
    assert "上报 2 项，采纳 2 项；3 条规则，5 次命中，变更 3 行" in log
    preview = text(folder, "preview.md")
    assert "前错字错字旧字" in preview and "开头正字正字新字" in preview
    assert preview.count("S1_01.tsv:2 ") == 2 and "S1_01.tsv:3 " in preview
    assert preview.count("_common.tsv:2 ") == 2
    # 终审按位置把邻文和修改交织在一起。旧 Y 与终态只差命中区间时不整句重印。
    assert not (folder / "context.md").exists()
    assert preview.index("<p>另卷</p>") < preview.rindex("<p>共通</p>")
    assert "<p>开头错字错字旧词</p>" not in preview
    assert "旧字→新字" not in preview and "旧词→新字" in preview
    assert preview.count("错字→正字") == 2
    # 第一处只关联 1；同行另一处虽标了 2，却未触及引文。
    valid = text(folder, "candidates/S1_01.tsv")
    write(main, valid.replace("1,2", "1").replace("\tP\n", "\t2\n"))
    run(repo, "preview", folder, error="发现 2")
    for tag in ("1,1", "0", "1,3", "", "主审"):
        write(main, valid.replace("1,2", tag))
        run(repo, "preview", folder, error="来源")
    write(main, valid)
    run(repo, "apply", folder, "--approve", sha(text(folder, "preview.json")))
    assert text(repo, f"rules/{VOL}.tsv").endswith(
        "错字\t正字\t原文「誤字」；改。\n旧字\t新字\t原文「誤字」；另改。\n"
    )


@pytest.mark.wsl_fast
def test_three_columns_leave_unexplained_hits_unassigned(repo):
    # 附带卷无直读，不能丢掉核实过的实际原文页。
    dump(
        repo.parent / "index-jp/.cache/bw_aligned/manifest.json",
        {CODE: {"status": "pass", "units": 1}},
    )
    folder = collect_wave(repo)
    log = run(repo, "preview", folder)
    assert "未标来源 1" in log
    assert "独立补正 0" in log
    assert "回查原文页 text/page.xhtml：誤字共有" in text(folder, "preview.md")


@pytest.mark.wsl_fast
def test_preview_flags_markup_changes_for_editor(repo):
    folder = collect_wave(repo)
    run(repo, "preview", folder)
    token = sha(text(folder, "preview.json"))
    write(
        folder / "candidates/S1_01.tsv",
        HEADER + "错字\t<ruby>正字<rt>读音</rt></ruby>\t原文「誤字」；修订注音。\n",
    )
    log = run(repo, "preview", folder, "--since", token)
    for output in (log, text(folder, "preview.md"), text(folder, "delta.md")):
        assert f"标记或 ruby 变化：{FILE}:2" in output
    run(repo, "apply", folder, "--approve", sha(text(folder, "preview.json")))
    log = run(repo, "finish", folder, "--model", "editor")
    assert f"标记或 ruby 变化：{FILE}:2" in log and "<rt>读音" not in log


@pytest.mark.wsl_fast
def test_preview_since_compares_by_location_and_binds_review(repo):
    folder = collect_wave(repo)
    main = folder / "candidates/S1_01.tsv"
    common = folder / "candidates/_common.tsv"
    old = common.read_bytes()
    run(repo, "preview", folder)
    first = sha(text(folder, "preview.json"))
    common.unlink()  # 余下规则重编号，不算改写；已撤销的邻行仍影响连读。
    run(repo, "preview", folder, "--since", first)
    delta = text(folder, "delta.md")
    assert first in delta and "新增 0、变动 0、撤销 2" in delta
    assert "<p>共通</p>" in delta and "<p>共用</p>" in delta
    assert "<p>开头正字正字旧词</p>" in delta
    second = sha(text(folder, "preview.json"))
    common.write_bytes(old)
    write(main, HEADER + "错字\t正字\t原文「誤字」；补充理由。\n")
    run(repo, "preview", folder, "--since", second)
    delta = text(folder, "delta.md")
    assert "新增 2、变动 1、撤销 0" in delta and "补充理由" in delta
    run(repo, "preview", folder, "--since", first)
    assert "新增 0、变动 1、撤销 0" in text(folder, "delta.md")
    # 只改来源也要交复核；候选文件行号不参与差异认定。
    write(common, SOURCED + "共用\t共通\t原文「共有」；术语。\tP\n")
    run(repo, "preview", folder, "--since", sha(text(folder, "preview.json")))
    delta = text(folder, "delta.md")
    assert "新增 0、变动 2、撤销 0" in delta and "来源=P" in delta
    token = sha(text(folder, "preview.json"))
    run(repo, "preview", folder, "--since", "0" * 64, error="对比基准")
    assert token == sha(text(folder, "preview.json"))
    run(repo, "apply", folder, "--approve", first, error="指纹")
    for report in ("preview.md", "delta.md"):
        data = (folder / report).read_bytes()
        write(folder / report, "变动")
        run(repo, "apply", folder, "--approve", token, error="报告")
        (folder / report).write_bytes(data)
    assert not git(repo, "status", "--porcelain")
    run(repo, "apply", folder, "--approve", token)


@pytest.mark.parametrize("side", ["before", "after", "line", "rules"])
@pytest.mark.wsl_fast
def test_actual_git_lines_fail_closed_even_when_counts_and_hashes_match(repo, side):
    folder = collect_wave(repo)
    run(repo, "preview", folder)
    data = json.loads(text(folder, "preview.json"))
    if side == "rules":
        data["rules"][0]["note"] += "错误"
    elif side == "line":
        data["rows"][0]["line"] += 10
    else:
        data["rows"][0][side] += " "
    # 保持文件摘要、行数和候选不变，只替换预览账目，真实发布必须拒绝并回滚。
    dump(folder / "preview.json", data)
    token = sha(text(folder, "preview.json"))
    run(repo, "apply", folder, "--approve", token, error="Git 逐行")
    assert not git(repo, "status", "--porcelain")
    assert not (folder / "applied.json").exists()


@pytest.mark.wsl_fast
def test_mixed_origin_cross_line_and_new_rule_table(repo):
    folder = collect_wave(repo, more=[{"quote": "旧词共用", "jp_evidence": "共有"}])
    dump(folder / "decisions.json", {"accept": [1, 2], "reject": {}})
    common = folder / "candidates/_common.tsv"
    common.unlink()
    run(repo, "preview", folder, error="发现 2")
    write(common, SOURCED + "共用\t共通\t原文「共有」；另有补正。\t2,P\n")
    write(
        folder / "candidates/S1_02.tsv",
        SOURCED + "另卷\t他卷\t原文「誤字」；补正。\tP\n",
    )
    log = run(repo, "preview", folder)
    assert "合并修订 1" in log and "其他分卷 1" in log
    token = sha(text(folder, "preview.json"))
    run(repo, "apply", folder, "--approve", token)
    run(repo, "finish", folder, "--model", "editor", "--commit")
    assert (
        text(repo, "rules/【S1_02】测试.tsv")
        == HEADER + "另卷\t他卷\t原文「誤字」；补正。\n"
    )


@pytest.mark.wsl_fast
def test_since_rejects_invalid_baseline_and_changed_collateral_original(repo):
    folder = collect_wave(repo)
    run(repo, "preview", folder)
    token = sha(text(folder, "preview.json"))
    archive = folder / "previews" / f"{token}.json"
    raw = archive.read_bytes()
    archive.write_bytes(raw + b" ")
    run(repo, "preview", folder, "--since", token, error="对比基准")
    archive.write_bytes(raw)
    write(repo.parent / "index-jp/【S1_02】测试/text/page.xhtml", "同页新语境。共有")
    run(repo, "preview", folder, "--since", token, error="对比基准")
    assert sha(text(folder, "preview.json")) == token
    run(repo, "preview", folder)
    assert sha(text(folder, "preview.json")) != token
    assert not (folder / "delta.md").exists()


SHEET = "来源\t旧\t新\t引文\t理由\n"


@pytest.mark.wsl_fast
def test_edit_sheet_full_round_and_revision(repo):
    folder = prepare(repo)
    a, b = receipts(folder)
    first = a["result"]["findings"][0]
    a["result"]["findings"].append({**first, "quote": "旧词"})
    wave = folder / "wave.json"
    dump(wave, [a, b])
    run(repo, "collect", folder, wave)
    sheet = folder / "edits.tsv"
    initial = (
        SHEET
        + "1\t=\t正字\t=\t订正。\n"
        + "-2\t通用段有效。\n"
        + "1@_common\t共用\t共通\t共有\t同题。\n"
        + "P@S1_02\t另卷\t他卷\t誤字\t补正。\n"
    )
    write(sheet, initial)
    run(repo, "preview", folder)
    token = sha(text(folder, "preview.json"))
    details = text(folder, "preview.md")
    assert "不采第 2 项" in details and "通用段有效。" in details
    assert details.count("edits.tsv:2 ") == details.count("edits.tsv:4 ") == 2
    assert "edits.tsv:5 " in details and "他卷" in details
    assert not list((folder / "candidates").iterdir())
    assert not json.loads(text(folder, "decisions.json"))["accept"]
    # 失败不生成半成品；改依据和重排编辑表只引入一处实质变更。
    write(
        sheet, initial.replace("正字", "新字").replace("\t=\t订正。", "\t共有\t订正。")
    )
    run(repo, "preview", folder, error="依据")
    assert sha(text(folder, "preview.json")) == token
    run(repo, "apply", folder, "--approve", token, error="预览")
    lines = initial.replace("正字", "新字").splitlines(keepends=True)
    write(sheet, "".join(lines[:1] + lines[2:] + lines[1:2]))
    run(repo, "preview", folder, "--since", token)
    delta = text(folder, "delta.md")
    assert "新增 0、变动 1、撤销 0" in delta
    assert "开头正字正字旧词" in delta and "开头新字新字旧词" in delta
    assert delta.count("JP 誤字") == 1
    # 增量只标新版实际行号；重排本身不能当成修订，旧版不能误指本轮新表。
    assert delta.count("edits.tsv:5 ") == 2 and "edits.tsv:2 " not in delta
    run(repo, "apply", folder, "--approve", sha(text(folder, "preview.json")))
    run(repo, "finish", folder, "--model", "主审", "--commit")
    assert text(repo, f"rules/{VOL}.tsv").endswith("错字\t新字\t原文「誤字」；订正。\n")
    assert text(repo, "rules/_common.tsv").endswith(
        "共用\t共通\t原文「共有」；同题。\n"
    )
    assert "上报 2 项，采纳 1 项" in git(repo, "show", "-s", "--format=%b", "HEAD^")


@pytest.mark.wsl_fast
def test_retry_failed_changes_and_preview_together(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    edits = folder / "edits.tsv"
    raw = SHEET + "1\t=\t正字\t=\t订正。\nP@S1_02\t另卷\t他卷\t誤字\t补正。\n"
    write(edits, raw)
    run(repo, "preview", folder)
    old = text(folder, "preview.json")
    args = ["check", folder, "--done", "1", "--preview", "--since", sha(old)]
    failed = run(
        repo,
        *args,
        "--sheet",
        sha(raw),
        "--set",
        "2",
        "new",
        "新字",
        "reason",
        "",
        "--set",
        "3",
        "cite",
        "「誤字」",
        error="edits.tsv:2",
    )
    assert "edits.tsv:3" in failed and f"@stage {folder.name} check error " in failed
    assert f"@stage {folder.name} delta " not in failed
    token = failed.split("--retry ")[1].split()[0]
    assert len(token) == 64
    again = run(
        repo,
        *args,
        "--retry",
        token,
        "--set",
        "2",
        "reason",
        "重审。",
        error="edits.tsv:3",
    )
    second = again.split("--retry ")[1].split()[0]
    assert token != second
    assert text(folder, "edits.tsv") == raw and not (folder / "progress.json").exists()
    assert text(folder, "preview.json") == old
    retry = [*args, "--retry", second, "--drop", "3", "cite"]
    draft = folder / "drafts" / f"{second}.json"
    saved = draft.read_bytes()
    draft.write_bytes(saved + b" ")
    run(repo, *retry, error="草稿")
    draft.write_bytes(saved)
    run(repo, *retry, "--set", "3", "cite", "誤字", error="重复字段")
    run(repo, *retry, "--drop", "3", "old", error="草稿中没有")
    run(repo, "check", folder, "--drop", "2", "new", error="--retry")
    run(repo, "check", folder, "--retry", "", error="草稿")
    write(edits, raw.replace("正字", "并发变动"))
    run(repo, *retry, error="指纹")
    assert "并发变动" in text(folder, "edits.tsv")
    write(edits, raw)
    run(repo, "check", folder, "--retry", "../bad", error="草稿")
    run(repo, *retry, "--lookup", "未登记", error="未登记")
    assert text(folder, "edits.tsv") == raw and not (folder / "progress.json").exists()
    log = run(repo, *retry)
    assert (
        f"@stage {folder.name} check ok " in log
        and f"@stage {folder.name} delta ok " in log
    )
    assert text(folder, "edits.tsv") == raw.replace("正字", "新字").replace(
        "订正。", "重审。"
    )
    assert "重审。" in text(folder, "delta.md")
    assert json.loads(text(folder, "progress.json"))["done"] == [1]
    combined = text(folder, "preview.json")
    run(repo, "preview", folder, "--since", sha(old))
    assert text(folder, "preview.json") == combined
    run(repo, *retry, error="指纹")
    run(repo, "apply", folder, "--approve", sha(old), error="指纹")


@pytest.mark.wsl_fast
def test_check_reports_multiple_independent_sheet_errors(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    write(
        folder / "edits.tsv",
        SHEET + "P@01:2\t=\t甲\t=\t改。\nP@01:3\t=错|用\t乙\t=\t改。\n-1\t不改\n",
    )
    log = run(repo, "check", folder, "--done", "1", error="edits.tsv:2")
    assert "edits.tsv:3" in log and "片段" in log
    assert not (folder / "progress.json").exists()
    assert not (folder / "preview.json").exists()
    write(folder / "edits.tsv", SHEET + "1\t=\t正字\t=\t改。\n")
    run(repo, "check", folder, "--preview", error="未审批次")
    assert not (folder / "preview.json").exists()


@pytest.mark.wsl_fast
def test_check_reports_expansion_duplicate_and_overlap_in_same_revision(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    edits = folder / "edits.tsv"
    good = SHEET + "1\t=\t正字\t=\t订正。\n"
    write(edits, good)
    run(repo, "preview", folder)
    approved = (folder / "preview.json").read_bytes()
    raw = (
        good
        + "P@01:2\t=\t不能展开\t=\t有既有规则。\n"
        + "P@01:3\t=\t统一\t=\t定位。\n"
        + "?01:3\t另查。\n"
        + "P\t错字错字\t两个字\t誤字\t交叠。\n"
        + "P\t用\t他\t共有\t待改。\n"
    )
    write(edits, raw)
    log = run(
        repo,
        "check",
        folder,
        "--sheet",
        sha(raw),
        "--set",
        "7",
        "old",
        "共用",
        "--done",
        "1",
        "--preview",
        error="edits.tsv:3",
    )
    assert "纯文本段" in log and "未检查" in log
    [duplicate] = [s for s in log.splitlines() if "候选内 old 重复" in s]
    assert (
        "共用" in duplicate
        and "edits.tsv:4" in duplicate
        and "edits.tsv:7" in duplicate
    )
    [overlap] = [s for s in log.splitlines() if "候选交叠" in s]
    assert (
        f"{FILE}:2" in overlap and "edits.tsv:2" in overlap and "edits.tsv:6" in overlap
    )
    assert "--retry " in log and "局检通过" not in log
    assert f"@stage {folder.name} preview " not in log
    assert (
        edits.read_bytes() == raw.encode() and not (folder / "progress.json").exists()
    )
    assert (folder / "preview.json").read_bytes() == approved
    run(repo, "preview", folder, error="edits.tsv:3")
    assert (folder / "preview.json").read_bytes() == approved
    write(edits, good)
    run(repo, "check", folder, "--done", "1", "--preview")


@pytest.mark.wsl_fast
def test_query_merges_search_context_and_reuses_only_confirmed_evidence(repo):
    folder = collect_wave(repo, needles=["错字\t誤字\n"])
    args = ["--find", "旧字|开头|另卷|共用", "--around", "0"]
    result = run(repo, "lookup", folder, *args, "--rules", "旧词|开头")
    assert "_common.tsv:2" in result and f"{VOL}.tsv:3" in result
    assert "S1_01-01:2" in result and "S1_01-01:3" in result
    assert "S1_02-01:" not in result and "JP 誤字" in result
    assert "匹配 2 行" in result
    all_vols = [*args, "--all-volumes", "--context", "S1_02-01:2-3"]
    result = run(repo, "lookup", folder, "错字", *all_vols)
    assert "匹配 4 行" in result and result.count("<p>开头错字错字旧词</p>") == 1
    assert result.count("<p>另卷</p>") == 1 and result.count("<p>共用</p>") == 2
    assert "见本次词查" in result
    log = run(repo, "lookup", folder, *args, "--report")
    [report] = folder.glob("query-*.md")
    assert report.name in log
    short = run(repo, "lookup", folder, *args)
    assert short in log and "直出结束" in log
    assert "开头错字" in short
    run(repo, "check", folder, "--done", report.name)
    folded = run(repo, "lookup", folder, *args)
    assert "开头错字" not in folded and "已审" in folded
    assert "开头错字" in run(repo, "lookup", folder, *args, "--full")
    inline = run(
        repo,
        "check",
        folder,
        "--inline",
        "--find",
        "另卷",
        "--all-volumes",
        "--around",
        "0",
    )
    assert "<p>另卷</p>" in inline and list(folder.glob("query-*.md")) == [report]
    progress = (folder / "progress.json").read_bytes()
    run(repo, "check", folder, "--done", "1", "--find", "[", error="正则")
    assert progress == (folder / "progress.json").read_bytes()
    run(repo, "lookup", folder, "--rules", "[", error="正则")
    run(repo, "lookup", folder, "--find", "", error="正则")
    run(repo, "lookup", folder, "--all-volumes", error="--find")


@pytest.mark.wsl_fast
def test_next_returns_whole_unconfirmed_batches_and_does_not_acknowledge(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    log = run(repo, "collect", folder, wave, "--next", "--context", "S1_02-01:2")
    [query] = folder.glob("query-*.md")
    assert text(folder, "review.md") in log and query.read_text(encoding="utf8") in log
    assert "直出结束" in log and "读完后 --done 1" in log
    assert not (folder / "progress.json").exists()
    # 只确认查询并不跳过尚未确认的正文。写表的同时可无条件读冻结语料。
    log = run(repo, "check", folder, "--done", query.name, "--next")
    assert text(folder, "review.md") in log
    write(folder / "edits.tsv", "写入中的表")
    args = ["context", folder, "S1_02-01:2", "--around", "0", "--full"]
    raw = run(repo, *args, "--inline")
    assert "另卷" in raw and "解析" not in raw and raw == run(repo, *args)
    write(folder / "edits.tsv", SHEET + "1\t=\t正字\t=\t修订。\n")
    log = run(
        repo,
        "check",
        folder,
        "--done",
        "1",
        "--next",
        "--find",
        "另卷",
        "--all-volumes",
    )
    assert "S1_02-01:2 已审" in log and "另卷" not in log
    assert "未审批次 0" in log and "读完后 --done" not in log
    assert text(folder, "review.md") not in log


@pytest.mark.wsl_fast
def test_received_is_a_resumption_hint_not_review_or_acceptance(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave, "--next")
    write(folder / "edits.tsv", SHEET + "1\t=\t正字\t=\t修订。\n")
    args = ["check", folder, "--received", "1", "--next"]
    run(repo, *args, "--lookup", "未登记", error="未登记词")
    run(repo, *args, "--received", "1-2", error="批次")
    assert not (folder / "progress.json").exists()
    for log in (run(repo, *args), run(repo, "check", folder, "--next")):
        assert "已取回未确认 1" in log and "未审批次 1" in log
        assert "批 1 " in log and "直出结束" not in log
    assert "错字错字" in run(repo, "lookup", folder, "错字")
    run(repo, "preview", folder, error="未审批次")
    log = run(repo, "check", folder, "--done", "1", "--preview")
    assert "未审批次 0" in log and "已取回未确认 1" not in log
    assert "错字错字" not in run(repo, "lookup", folder, "错字")


@pytest.mark.wsl_fast
def test_scope_before_edit_and_advisories_do_not_approve_or_replace_preview(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    terms = folder / "terms.txt"
    write(terms, "共用\t誤字\n旧字\t誤字\n")
    log = run(
        repo,
        "collect",
        folder,
        wave,
        "--needles",
        terms,
        "--scope",
        "共用",
        "共有",
        "誤字",
        "--scope",
        "旧字",
    )
    assert "共用：X 2 处 / 2 卷" in log and "同行含 共有" in log
    assert "共用：跨 2 卷，同行未见登记锚点 2 处" in log
    assert "S1_01-01:3" in log and "S1_02-01:3" in log
    assert "旧字：X 1 处" in log and "_common.tsv:2" in log
    log = run(repo, "lookup", folder, "--scope", "另卷", "共有", "--scope", "另卷共用")
    assert "另卷：X 1 处" in log and "同行未见锚点" in log and "S1_02-01:2" in log
    assert "另卷共用：X 0 处" in log
    edits = folder / "edits.tsv"
    write(edits, SHEET + "1\t=\t正字\t=\t订正。\nP\t共用\t公用\t共有\t同题。\n")
    log = run(repo, "check", folder, "--done", "1")
    assert (
        "局检通过" in log
        and "edits.tsv:3" in log
        and "跨卷" in log
        and "S1_02-01:3" in log
    )
    write(
        edits,
        SHEET
        + "1\t=\t正字\t=\t订正。\nP@_common\t共用\t公用\t誤字\t引文不合。\nP@S1_02\t<p>共用</p>\t<p>共通</p>\t共有\t长串。\n",
    )
    log = run(repo, "check", folder)
    assert "局检通过" in log and "候选交叠" in log
    assert "edits.tsv:3" in log and "edits.tsv:4" in log and "日文依据" in log
    log = run(repo, "preview", folder, error="前置核验失败")
    assert "显式候选 3 条，预填 0 条" in log
    assert (
        "候选交叠" in log
        and "日文依据" in log
        and not (folder / "preview.json").exists()
    )


@pytest.mark.wsl_fast
def test_recover_specific_rows_and_query_windows_without_marking_or_recursion(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave, "--context", "S1_02-01:2-3", "--around", "0")
    [report] = folder.glob("query-*.md")
    rows = SHEET + "1\t=\t正字\t=\t要找的理由。\nP\t共用\t公用\t共有\t另一项。\n"
    write(folder / "edits.tsv", rows)
    args = ["--reports", "另卷|JP 誤字", "--around", "1"]
    log = run(repo, "check", folder, "--index", "要找|不在表中", *args)
    assert "edits.tsv:2 " + rows.splitlines()[1] in log and "另一项" not in log
    assert "--sheet " + sha(rows) in log
    lineno = next(
        i
        for i, s in enumerate(text(folder, report.name).splitlines(), 1)
        if "另卷" in s
    )
    assert f"{report.name}:{lineno} " in log and log.count("JP 誤字") == 1
    assert "JP 共有" not in log and list(folder.glob("query-*.md")) == [report]
    assert not (folder / "progress.json").exists()
    assert "另卷" in run(
        repo, "lookup", folder, "--reports", "另卷", report.name, "--full"
    )
    run(repo, "check", folder, "--done", "1", "--index", "[", error="正则")
    run(repo, "lookup", folder, "--reports", "词", "../" + report.name, error="报告名")
    report.write_bytes(report.read_bytes() + b"x")
    run(repo, "check", folder, "--done", "1", *args, error="漂移")
    assert not (folder / "progress.json").exists()


@pytest.mark.wsl_fast
def test_scan_sheet_and_preview_by_physical_line_before_publication(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    rows = SHEET + "1\t=\t正字\t=\t订正。\nP@S1_02\t另卷\t他卷\t誤字\t补正。\n"
    write(folder / "edits.tsv", rows)
    run(repo, "preview", folder)
    token = sha(text(folder, "preview.json"))
    out = run(
        repo, "lookup", folder, "--rows", "3", "2", "--rows", "3", "--around", "0"
    )
    assert sha(rows) in out and out.count("* edits.tsv:") == 2
    assert "* edits.tsv:3 " + rows.splitlines()[2] in out and "edits.tsv:1 " not in out
    run(repo, "lookup", folder, "--rows", "0", error="行号")
    run(repo, "lookup", folder, "--claim", "1", "--rows", "2", error="不可")
    args = [
        "check",
        folder,
        "--sheet",
        sha(rows),
        "--set",
        "2",
        "new",
        "新字",
        "--done",
        "1",
    ]
    run(repo, *args, "--rows", "2", "4", error="行号")
    for name, pattern, error in [
        ("sheet,../edits.tsv", "正", "回查来源"),
        ("preview", "[", "正则"),
        ("delta", "正", "delta.md"),
    ]:
        run(repo, *args, "--scan", name, pattern, error=error)
    saved = text(folder, "preview.md")
    write(folder / "preview.md", saved + "伪造\n")
    run(repo, *args, "--tally", "preview", ".", error="漂移")
    assert not (folder / "progress.json").exists()
    assert text(folder, "edits.tsv") == rows
    write(folder / "preview.md", saved)
    out = run(
        repo,
        *args,
        "--rows",
        "2",
        "--scan",
        "sheet,preview",
        "新字|正字",
        "--scan",
        "sheet",
        "订正",
        "--tally",
        "sheet",
        "另卷",
        "--around",
        "0",
        "--preview",
        "--since",
        token,
    )
    revised = rows.replace("正字", "新字")
    assert out.count("* edits.tsv:2 " + revised.splitlines()[1]) == 1
    assert "* edits.tsv:3 " not in out and "edits.tsv 计数 1 行" in out
    assert "旧版" in out and token in out and text(folder, "edits.tsv") == revised
    for i, line in enumerate(saved.splitlines(), 1):
        if "正字" in line:
            assert f"* preview.md:{i} {line}\n" in out
    out = run(
        repo,
        "context",
        folder,
        "S1_02-01:2",
        "--scan",
        "sheet",
        "订正|补正",
        "--tally",
        "delta",
        "不存在",
        "--around",
        "1",
    )
    assert "JP 誤字" in out and "delta.md 计数 0 行" in out
    assert out.count("  edits.tsv:1 ") == 1 and out.count("* edits.tsv:") == 2
    assert "旧版" not in out and not list(folder.glob("query-*.md"))


@pytest.mark.wsl_fast
def test_scan_spill_is_not_a_query_or_an_acknowledgement(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    reason = "长理由" * 4000
    write(folder / "edits.tsv", SHEET + f"-1\t{reason}\n")
    out = run(repo, "lookup", folder, "--scan", "sheet", "长理由", "--around", "0")
    [path] = folder.glob("recall-*.txt")
    assert path.name in out and reason not in out
    assert f"* edits.tsv:2 -1\t{reason}\n" in text(folder, path.name)
    assert (
        not list(folder.glob("query-*.md")) and not (folder / "progress.json").exists()
    )
    run(
        repo,
        "lookup",
        folder,
        "--scan",
        "sheet",
        "长理由",
        "--around",
        "-1",
        error="不能为负",
    )


@pytest.mark.wsl_fast
def test_next_budget_and_partial_resume_through_cli(repo):
    folder = prepare(repo)
    a, b = receipts(folder)
    # 超预算的一条发现不可拆，也不能越过该批跳到下一条。
    a["result"]["findings"] = [{**a["result"]["findings"][0], "issue": "长" * 12000}]
    b["result"]["findings"] = [
        {
            **a["result"]["findings"][0],
            "quote": "共用",
            "issue": "共享邻文",
            "line": 3,
            "jp_evidence": "共有",
        }
    ]
    wave = folder / "wave.json"
    dump(wave, [a, b])
    log = run(repo, "collect", folder, wave, "--next")
    assert "长长" not in log and "共享邻文" not in log and "offset:limit" in log
    assert "未审批次 1" in log  # 两项共享邻文，不能独立确认
    assert not (folder / "progress.json").exists()
    assert "共享邻文" in text(folder, "review.md")


@pytest.mark.wsl_fast
def test_check_index_locates_current_physical_rows_without_expanding_citations(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    rows = (
        SHEET
        + "1\t=\t正字\t=\t不应展开的理由。\n?01:2\t核对。\nP@S1_02\t另卷\t他卷\t誤字\t另一处。\n"
    )
    write(folder / "edits.tsv", rows)
    log = run(
        repo,
        "check",
        folder,
        "--index",
        "--sheet",
        sha(rows),
        "--set",
        "2",
        "new",
        "新字",
    )
    assert "2 1 =→新字" in log and "4 P@S1_02 另卷→他卷" in log
    assert "不应展开" not in log and "誤字" not in log and "待查 1 处" in log
    assert "--sheet " + sha(rows.replace("正字", "新字")) in log
    assert not (folder / "progress.json").exists()


@pytest.mark.wsl_fast
def test_checked_field_edits_are_bound_to_the_reviewed_sheet(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    path = folder / "edits.tsv"
    rows = SHEET + "1\t=\t正字\t=\t订正。\nP@S1_02\t另卷\t他卷\t誤字\t补正。\n"
    write(path, rows)
    key = sha(rows)
    log = run(repo, "preview", folder)
    assert f"--sheet {key}" in log
    approval = sha(text(folder, "preview.json"))
    args = ["check", folder, "--sheet", key, "--set", "2", "new", "新字", "--done", "1"]
    run(repo, "check", folder, "--sheet", key, error="须同时指定")
    run(repo, "check", folder, "--set", "2", "new", "字", error="须同时指定")
    run(repo, "check", folder, "--sheet", key, "--set", "2", error="字段")
    run(
        repo,
        "check",
        folder,
        "--sheet",
        key,
        "--set",
        "2",
        "new",
        "新字",
        "cite",
        error="字段",
    )
    run(repo, *args, "--set", "2", "reason", "改。", "new", "又改", error="重复字段")
    assert key in run(repo, *args, "--set", "3", "cite", "错引", error="依据")
    run(repo, *args, "--lookup", "未登记", error="未登记词")
    run(repo, *args, "--done", "99", error="批次")
    assert text(folder, "edits.tsv") == rows and not (folder / "progress.json").exists()
    assert sha(text(folder, "preview.json")) == approval
    log = run(repo, *args, "--set", "3", "reason", "另卷补正。", "new", "别卷")
    new = (
        rows.replace("正字", "新字")
        .replace("补正。", "另卷补正。")
        .replace("他卷", "别卷")
    )
    assert path.read_bytes() == new.encode()
    assert f"--sheet {sha(new)}" in log and "未审批次 0" in log
    run(repo, *args, error="编辑表指纹")
    assert path.read_bytes() == new.encode()
    run(repo, "apply", folder, "--approve", approval, error="预览后输入")
    run(repo, "preview", folder, "--since", approval)
    assert "开头新字新字旧词" in text(folder, "delta.md")
    assert "另卷补正。" in text(folder, "delta.md")
    assert "edits.tsv:3 " in text(folder, "delta.md")
    run(repo, "apply", folder, "--approve", sha(text(folder, "preview.json")))
    assert "错字\t新字\t原文「誤字」；订正。" in text(repo, f"rules/{VOL}.tsv")


@pytest.mark.wsl_fast
def test_edit_sheet_requires_explicit_complete_choices(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    good = "1\t=\t正字\t=\t改。\n"
    for rows, msg in [
        ("P\t错字\t正字\t誤字\t改。\n", "每项发现"),
        (good + "-1\t不改\n", "每项发现"),
        ("-1\t不改\n-1\t重复\n", "重复"),
        (good.replace("1\t", "P\t"), "edits.tsv:2"),
        (good.replace("1\t", "1@../other\t"), "edits.tsv:2"),
        (good.replace("1\t", "2\t"), "edits.tsv:2"),
        (good.replace("1\t", "1,P\t"), "edits.tsv:2"),
        (good.replace("=\t改。", "誤字」伪引\t改。"), "edits.tsv:2"),
        (good.replace("\t改。", "\t"), "edits.tsv:2"),
    ]:
        write(folder / "edits.tsv", SHEET + rows)
        run(repo, "preview", folder, error=msg)
    write(folder / "edits.tsv", SHEET + good)
    candidates(folder)
    run(repo, "preview", folder, error="混用")
    assert not (folder / "preview.json").exists()
    assert not git(repo, "status", "--porcelain")


@pytest.mark.wsl_fast
def test_collect_and_lookup_can_include_batch_queries(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    words = folder / "words.tsv"
    write(words, "错字\t共有\n")
    args = ["--context", "S1_02-01:2", "--around", "0"]
    log = run(
        repo,
        "collect",
        folder,
        wave,
        "--needles",
        words,
        "--lookup",
        "错字",
        "共有",
        *args,
    )
    [query] = folder.glob("query-*.md")
    assert query.name in log and "offset:limit" in log
    body = query.read_text(encoding="utf8")
    assert "另卷" in body and "共有" in body and "原文页" in body and "开头错字" in body
    log = run(repo, "lookup", folder, "错字", "共有", *args, "--report")
    [second] = set(folder.glob("query-*.md")) - {query}
    assert second.name in log and second.read_bytes() == query.read_bytes()
    run(
        repo,
        "lookup",
        folder,
        "错字",
        "--context",
        "S1_02-01:99",
        "--report",
        error="越界",
    )
    assert len(list(folder.glob("query-*.md"))) == 2
    all_pairs = run(repo, "lookup", folder, "--contrast")
    assert "同行共现 0" in all_pairs and "共有" in all_pairs
    assert all_pairs == run(repo, "lookup", folder, "错字", "共有", "--contrast")
    log = run(repo, "collect", folder, "--needles", words, "--contrast")
    [auto] = set(folder.glob("query-*.md")) - {query, second}
    assert auto.name in log and "同行共现 0" in auto.read_text(encoding="utf8")
    run(repo, "lookup", folder, error="查询词")


@pytest.mark.wsl_fast
def test_explicit_punctuation_selection_and_drift(repo):
    jp = repo.parent / "index-jp"
    file = Path("EPUB") / VOL / "OEBPS/Text" / FILE
    for base in (repo / "index-X", repo):
        write(
            base / file,
            text(base, file).replace("<p>共用</p>", "<p>停！再停！</p>\n<p>走！</p>"),
        )
        git(base, "add", "-A")
        git(base, "commit", "-qm", "test exclamations")
    write(jp / VOL / "text/page.xhtml", "誤字止まれ!!待て!!行け!!")
    write(
        jp / ".cache/bw_aligned/S1_01/S1_01-01.xhtml",
        "\n誤字\n止まれ!!待て!!\n行け!!\n\n",
    )
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    assert "!S1_01-01:3" in text(folder, "review.md")
    edits = folder / "edits.tsv"
    initial = SHEET + "1\t=\t正字\t=\t订正。\n"
    write(edits, initial)
    run(repo, "preview", folder)
    original = json.loads(text(folder, "preview.json"))
    assert len(original["rules"]) == 1
    assert "停！！" not in text(folder, "preview.md")
    choice = initial + "!S1_01-01:4,3\n"
    write(edits, choice)
    log = run(repo, "preview", folder)
    token = sha(text(folder, "preview.json"))
    doc = json.loads(text(folder, "preview.json"))
    assert "offset:limit" in log and "独立补正 2" in log
    assert "显式候选 1 条，预填 2 条" in log
    assert [r["origin"] for r in doc["rules"]] == [["1"], ["P"], ["P"]]
    assert [r["new"] for r in doc["rules"][1:]] == [
        "<p>走！！</p>",
        "<p>停！！再停！！</p>",
    ]
    assert "止まれ!!待て!!" in doc["rules"][-1]["note"]
    assert "!S1_01-01:3" in text(folder, "preview.md")
    actual = "".join(
        "P\t{}\t{}\t{}\t{}\n".format(r["old"], r["new"], *r["note"][3:].split("」；"))
        for r in doc["rules"][1:]
    )
    write(edits, initial + actual)
    log = run(repo, "preview", folder, "--since", token)
    assert "delta.md" in log and "新增 0、变动 0、撤销 0" in text(folder, "delta.md")
    other = json.loads(text(folder, "preview.json"))
    for k in ("rules", "rows", "hits", "files"):
        assert doc[k] == other[k]
    for bad in ("*", "2", "3-4", "3,3", "99", "3,", "03"):
        write(edits, initial + f"!S1_01-01:{bad}\n")
        run(repo, "preview", folder, error="edits.tsv:3")
    write(edits, initial + "!S1_02-01:3\n")
    run(repo, "preview", folder, error="edits.tsv:3")
    write(edits, choice)
    run(repo, "preview", folder)
    assert token == sha(text(folder, "preview.json"))
    write(edits, initial)
    run(repo, "apply", folder, "--approve", token, error="预览")
    write(edits, choice)
    run(repo, "apply", folder, "--approve", token)
    assert "停！！再停！！</p>\n<p>走！！" in text(repo, file)
    log = run(repo, "finish", folder, "--model", "editor")
    assert "本卷纯问叹 2 行、其他 1 行" in log
    assert "附带纯问叹 0 行、其他 0 行" in log
    assert "合计纯问叹 2 行、其他 1 行" in log
    assert "停！！" not in log
    write(edits, initial)
    run(repo, "finish", folder, "--model", "editor", error="预览后输入")


@pytest.mark.wsl_fast
def test_position_edits_equal_explicit_and_bind_the_actual_hit(repo):
    jp = repo.parent / "index-jp"
    file = Path("EPUB") / VOL / "OEBPS/Text" / FILE
    for base in (repo / "index-X", repo):
        write(base / file, text(base, file).replace("共用", "「先等等，再出门。」"))
        git(base, "add", "-A")
        git(base, "commit", "-qm", "dialogue")
    write(jp / VOL / "text/page.xhtml", "誤字「まず待って、それから出かける。」")
    write(
        jp / ".cache/bw_aligned/S1_01/S1_01-01.xhtml",
        "\n誤字\n「まず待って、それから出かける。」\n\n",
    )
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    edits = folder / "edits.tsv"
    start = SHEET + "1\t=\t正字\t=\t订正。\n"
    explicit = "P\t先等等，再出门\t先等一等，再出门\t待って、それから出かける\t补字。\n"
    write(edits, start + explicit)
    run(repo, "preview", folder)
    expected = json.loads(text(folder, "preview.json"))
    token = sha(text(folder, "preview.json"))
    short = "P@01:3\t=先|门\t~等等|等一等\t=待|る\t补字。\n"
    write(edits, start + short)
    run(repo, "preview", folder, "--since", token)
    actual = json.loads(text(folder, "preview.json"))
    for key in ("rules", "hits", "rows", "files"):
        assert expected[key] == actual[key]
    assert "新增 0、变动 0、撤销 0" in text(folder, "delta.md")
    assert "待って、それから出かける」；补字。" in text(folder, "preview.md")
    write(edits, start + "P@01:3\t=\t~等等|等一等\t=\t补字。\n")
    run(repo, "preview", folder)
    full = json.loads(text(folder, "preview.json"))
    assert full["rules"][-1]["old"] == "「先等等，再出门。」"
    assert full["rules"][-1]["note"] == "原文「まず待って、それから出かける。」；补字。"
    approved = sha(text(folder, "preview.json"))
    for bad in ("@01:0", "@01:2", "@02:3", "@01:03", "@01:99", "@S1_02-01:3"):
        write(edits, start + short.replace("@01:3", bad))
        run(repo, "check", folder, error="edits.tsv:3")
    for bad in ("=等|门", "=门|先", "=先|无", "=|", "=先|门|", "错行"):
        write(edits, start + short.replace("=先|门", bad))
        run(repo, "check", folder, error="edits.tsv:3")
    for bad in ("~等|字", "~|字", "~无|字", "~等等|等|等"):
        write(edits, start + short.replace("~等等|等一等", bad))
        run(repo, "check", folder, error="edits.tsv:3")
    write(edits, start + short.replace("=待|る", "誤字"))
    run(repo, "check", folder, error="依据")
    run(repo, "preview", folder, error="依据")
    assert sha(text(folder, "preview.json")) == approved
    run(repo, "apply", folder, "--approve", approved, error="预览")
    write(edits, start + short)
    run(repo, "preview", folder)
    run(repo, "apply", folder, "--approve", sha(text(folder, "preview.json")))
    assert "「先等一等，再出门。」" in text(repo, file)


@pytest.mark.wsl_fast
def test_check_partial_resume_and_confirmed_query_evidence(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    words = folder / "words.tsv"
    write(words, "共用\t共有\n")
    run(repo, "collect", folder, wave, "--needles", words, "--lookup", "共用")
    [query] = folder.glob("query-*.md")
    edits = folder / "edits.tsv"
    log = run(repo, "check", folder)
    assert "待裁决 1" in log and "未审批次 1" in log and f"{FILE}:2" in log
    assert not (folder / "progress.json").exists()
    write(edits, SHEET + "?01:2\t核对旧词。\n")
    before = edits.read_bytes()
    # 首次生成或未确认的查询不能自动变成已读；失败不推进进度。
    same = run(repo, "lookup", folder, "共用")
    assert same.count("<p>共用</p>") == 2
    run(repo, "check", folder, "--done", "1", "99", error="批次")
    run(repo, "check", folder, "--done", "1", "--lookup", "未登记", error="未登记词")
    assert not (folder / "progress.json").exists()
    log = run(repo, "check", folder, "--done", "1")
    assert "核对旧词" in log and "待裁决 1" in log
    item = next(line for line in log.splitlines() if "第 1 项" in line)
    first, count = map(int, item.split("offset:limit ")[1].split(":"))
    lines = text(folder, "review.md").splitlines()[first - 1 : first - 1 + count]
    assert lines[0].startswith("## 1 ") and "修复" in lines
    assert edits.read_bytes() == before
    assert "核对旧词" in run(repo, "check", folder)
    ledger = (folder / "progress.json").read_bytes()
    saved = query.read_bytes()
    query.write_bytes(saved + b"x")
    run(repo, "check", folder, "--done", query.name, error="漂移")
    assert (folder / "progress.json").read_bytes() == ledger
    query.write_bytes(saved)
    write(edits, SHEET)
    # 撤掉手写待查后，尚未给出采纳/不采结论的发现仍须展开。
    log = run(repo, "lookup", folder, "错字", "共用")
    assert "开头错字错字旧词" in log and log.count("<p>共用</p>") == 1
    assert "已审" in log and "S1_02-01:3" in log
    good = SHEET + "1\t=\t正字\t=\t改。\n"
    write(edits, good + "?01:2\t核对旧词。\n")
    assert "开头错字错字旧词" in run(repo, "lookup", folder, "错字")
    run(repo, "preview", folder, error="待查")
    write(edits, good)
    run(repo, "check", folder, "--done", query.name)
    log = run(repo, "lookup", folder, "共用", "错字")
    assert "<p>共用</p>" not in log and "开头错字错字旧词" not in log
    assert "已审" in log and "evidence.md" in log
    assert run(repo, "lookup", folder, "共用", "--full") == same
    nearby = run(repo, "context", folder, "S1_01-01:2", "S1_02-01:2")
    assert "开头错字错字旧词" not in nearby and "已审" in nearby and "另卷" in nearby
    assert "开头错字错字旧词" in run(repo, "context", folder, "S1_01-01:2", "--full")
    assert "开头错字错字旧词" in run(
        repo, "lookup", folder, "共用", "--context", "S1_01-01:2", "--full"
    )
    run(repo, "collect", folder, "--needles", words)
    assert "未审批次 0" in run(repo, "check", folder)
    assert not (folder / "preview.json").exists()
    run(repo, "preview", folder)
    original = text(folder, "preview.json")
    write(edits, good + "P\t前\t很早\t誤字\t候选。\n")
    run(repo, "check", folder, error="撞 old")
    assert text(folder, "preview.json") == original
    write(edits, good)
    write(folder / "review.md", "材料已变")
    run(repo, "check", folder, error="漂移")
    run(repo, "apply", folder, "--approve", sha(original), error="预览")
    assert not git(repo, "status", "--porcelain")


@pytest.mark.wsl_fast
def test_same_report_shares_position_and_unseen_evidence_is_not_hidden(repo):
    folder = collect_wave(repo, needles=["共用\t共有\n"])
    log = run(repo, "lookup", folder, "共用", "--context", "S1_02-01:3")
    assert log.count("<p>共用</p>") == 2
    run(repo, "lookup", folder, "--contrast", "--report")
    [query] = folder.glob("query-*.md")
    run(repo, "check", folder, "--done", query.name)
    run(repo, "preview", folder, error="未审批次")
    assert not (folder / "preview.json").exists()
    # 仅确认查异文结果不等于读到了折叠行。
    assert run(repo, "lookup", folder, "共用").count("<p>共用</p>") == 2
    run(repo, "check", folder, "--done", "1")
    run(repo, "preview", folder)
    assert json.loads(text(folder, "preview.json"))["accepted"] == 1


@pytest.mark.wsl_fast
def test_partial_check_verifies_declared_volumes_without_cross_volume_scan(repo):
    folder = prepare(repo)
    wave = folder / "wave.json"
    dump(wave, receipts(folder))
    run(repo, "collect", folder, wave)
    edits = folder / "edits.tsv"
    # 引文在原文页存在但对应行不符；另卷候选在其指定卷无命中。
    write(
        edits,
        SHEET + "P\t错字\t正字\t共有\t错行。\nP@S1_02\t缺失\t订正\t誤字\t错卷。\n",
    )
    log = run(repo, "check", folder, "--done", "1", error="依据")
    assert "缺失" in log and f"{FILE}:2" in log
    assert not (folder / "progress.json").exists()
    # 此时只有本卷位置通过；跨卷归属仍由第一次完整预览拦下。
    write(edits, SHEET + "1\t=\t正字\t=\t订正。\nP\t共用\t共通\t共有\t同题。\n")
    log = run(repo, "check", folder, "--done", "1", "--preview", error="归属待裁决")
    assert f"@stage {folder.name} check ok " in log
    assert f"@stage {folder.name} preview error " in log
    assert json.loads(text(folder, "progress.json"))["done"] == [1]
    run(repo, "preview", folder, error="归属待裁决")
    assert not (folder / "preview.json").exists()


@pytest.mark.wsl_fast
def test_resume_keeps_all_lines_of_undecided_quote_visible(repo):
    folder = prepare(repo)
    a, b = receipts(folder)
    for item in a["result"]["findings"]:
        item["quote"] = "旧词共用"
    wave = folder / "wave.json"
    dump(wave, [a, b])
    run(repo, "collect", folder, wave)
    run(repo, "check", folder, "--done", "1")
    lines = run(repo, "context", folder, "S1_01-01:2-3", "--around", "0")
    assert "旧词" in lines and "共用" in lines
