"""短入口：只有准备时才能选择集中主审，完整轮次按计划收齐各阶段。"""

import json

import pytest
import test_proof_round as rt
from test_proof_audit_drafts import deliver
from test_proof_packs import ONE, submit
from test_proof_sweep import build, receipts


@pytest.fixture
def project(copy_repo, tmp_path):
    return copy_repo(build, tmp_path)


def routes(root, names):
    rt.git(root, "config", "--local", "indexy.proofreadRoutes", names)


def prepare(root):
    routes(root, "writer deep")
    log = rt.run(root, "prepare", rt.CODE, "--target-chars", "14")
    [folder] = (root / ".triage/agent_proofread").iterdir()
    return folder, log


@pytest.mark.wsl_fast
def test_complete_by_default(project):
    folder, log = prepare(project)
    plan = json.loads(rt.text(folder, "plan.json"))
    assert plan["batch_kib"] == {"review": 20, "sweep": 24, "audit": 64}
    assert plan["workflow"] == {"mode": "full", "routes": ["writer", "deep"]}
    assert "完整并行" in log and all(t["option"] == "writer" for t in plan["tasks"])
    first_wave = rt.run(project, "tasks", folder, "initial", "--limit", "1")
    assert json.loads(first_wave) == {"tasks": plan["tasks"][:1]}
    # 改本机配置不能改变已经派出的计划，缺、错路由不按初读默认值接收。
    routes(project, "other another")
    records = rt.receipts(folder)
    path = folder / "wave.json"
    for option in (None, "other"):
        task = records[0]["task"].copy()
        if option is None:
            del task["option"]
        else:
            task["option"] = option
        rt.dump(path, [dict(records[0], task=task)])
        rt.run(project, "collect", folder, path, error="路由")
        assert not (folder / "accepted.json").exists()
    rt.dump(path, records[:1])
    rt.run(project, "collect", folder, path, error="缺块")
    remaining = rt.run(project, "tasks", folder, "initial")
    assert json.loads(remaining) == {"tasks": plan["tasks"][1:]}
    rt.run(project, "tasks", folder, "initial", "--slots", "1", error="已验收")
    rt.dump(path, records)
    result = rt.run(project, "collect", folder, path)
    assert "pack " in result and "check D --done" not in result
    index = json.loads(rt.text(folder, "review.json"))
    assert index["sweep"] and [b.get("sweep", False) for b in index["batches"]] == [
        False,
        True,
    ]
    for step in ("preview", "check"):
        rt.run(project, step, folder, error="归并")
    assert not (folder / "progress.json").exists()
    assert not (folder / "preview.json").exists()
    rt.run(project, "pack", folder, "--routes", "other", "another", error="路由")
    assert not (folder / "packs").exists()
    rt.run(project, "pack", folder)
    packs = folder / "packs"
    tasks = json.loads(rt.text(packs, "plan.json"))["tasks"]
    assert [t["option"] for t in tasks] == ["writer", "deep", "deep"]
    logs = [
        submit(project, folder, 1, ONE),
        rt.run(project, "seal", folder, "1", "--peer"),
        submit(project, folder, 2, ""),
    ]
    edits = receipts(packs, logs)
    for omit in (1, 2):
        rt.dump(path, edits[:omit] + edits[omit + 1 :])
        rt.run(project, "join", folder, path, error="缺回执")
        assert not (folder / "joined.json").exists()
    rt.dump(path, edits)
    rt.run(project, "join", folder, path, "--audit", "other", error="路由")
    assert not (packs / "received.json").exists()
    rt.run(project, "join", folder, path)
    audit = folder / "audit"
    [job] = json.loads(rt.text(audit, "plan.json"))["tasks"]
    assert job["option"] == "deep"
    wave = rt.run(project, "tasks", folder, "audit")
    assert json.loads(wave) == {"tasks": [job]}
    assert "output_schema" in job
    first = rt.text(folder, "preview.json")
    token = rt.sha(first)
    apply = ("apply", folder, "--approve", token)
    rt.run(project, "preview", folder, error="预查未收齐")
    rt.run(project, *apply, error="预查")
    assert not (folder / "applied.json").exists()
    deliver(project, folder, audit)
    rt.run(project, "tasks", folder, "audit", error="已经收齐")
    rt.run(project, *apply, error="预查")
    # 即使重算了损坏的预览指纹，也不能把缺少复核或预查的版本当成完整轮次。
    for field in ("editors", "audit_route"):
        broken = json.loads(first)
        del broken[field]
        rt.dump(folder / "preview.json", broken)
        bad = rt.sha(rt.text(folder, "preview.json"))
        rt.run(project, "apply", folder, "--approve", bad, error="完整并行")
        assert not (folder / "applied.json").exists()
    rt.write(folder / "preview.json", first)
    rt.run(project, *apply, "--audit", rt.sha(rt.text(audit, "accepted.json")))
    finish = ("finish", folder, "--model", "reviewer", "--commit")
    applied = rt.text(folder, "applied.json")
    rt.dump(folder / "applied.json", {"approval": token})
    rt.run(project, *finish, error="预查")
    assert rt.git(project, "rev-parse", "HEAD") == plan["base"]
    rt.write(folder / "applied.json", applied)
    rt.run(project, *finish)
    assert rt.git(project, "rev-parse", "HEAD^^") == plan["base"]
    assert not rt.git(project, "status", "--porcelain")
    stats = json.loads(rt.run(project, "stats", folder))
    assert [r["role"] for r in stats["artifact"]["editors"]] == [
        "主编",
        "增量复核",
        "包外补漏",
        "终审预查",
    ]


@pytest.mark.wsl_fast
def test_freeze_before_first_receipt(project):
    folder, _ = prepare(project)
    original = rt.text(folder, "plan.json")
    plan = json.loads(original)
    path = folder / "readers.json"
    rt.dump(path, rt.receipts(folder))
    for mode in ({"mode": "manual"}, None):
        altered = dict(plan)
        if mode:
            altered["workflow"] = mode
        else:
            altered.pop("workflow", None)
        rt.dump(folder / "plan.json", altered)
        rt.run(project, "collect", folder, path, error="漂移")
        assert not (folder / "accepted.json").exists()
    rt.write(folder / "plan.json", original)
    rt.run(project, "collect", folder, path)
    index = json.loads(rt.text(folder, "review.json"))
    original = rt.text(folder, "review.json")
    rt.dump(folder / "review.json", dict(index, sweep=False))
    rt.run(project, "pack", folder, error="补漏")
    # 保留开启标志，仅去掉实质覆盖也要拒绝。
    index["batches"][-1]["shown"].popitem()
    rt.dump(folder / "review.json", index)
    rt.run(project, "pack", folder, error="补漏范围")
    assert not (folder / "packs").exists()
    rt.write(folder / "review.json", original)
    rt.run(project, "pack", folder)


@pytest.mark.wsl_fast
def test_missing_routes_never_downgrade(project):
    rt.git(project, "config", "--local", "--unset", "indexy.proofreadRoutes")
    for names in (None, "one", "same same", "one two three"):
        if names:
            routes(project, names)
        rt.run(project, "prepare", rt.CODE, error="indexy.proofreadRoutes")
        if names != "one":
            rt.run(
                project, "prepare", rt.CODE, "--manual", error="indexy.proofreadRoutes"
            )
        assert not (project / ".triage/agent_proofread").exists()


@pytest.mark.parametrize("names", ["reader", "reader deep"])
def test_manual_freezes_only_the_reader(project, names):
    routes(project, names)
    log = rt.run(project, "prepare", rt.CODE, "--manual", "--target-chars", "14")
    [folder] = (project / ".triage/agent_proofread").iterdir()
    plan = json.loads(rt.text(folder, "plan.json"))
    assert "初读=reader" in log
    assert plan["workflow"] == {"mode": "manual", "routes": ["reader"]}
    routes(project, "other another")
    jobs = json.loads(rt.run(project, "tasks", folder, "initial"))["tasks"]
    assert jobs == plan["tasks"] and all(t["option"] == "reader" for t in jobs)
    path = folder / "readers.json"
    records = rt.receipts(folder)
    task = records[0]["task"].copy()
    del task["option"]
    for bad in (task, dict(task, option="other")):
        rt.dump(path, [dict(records[0], task=bad)])
        rt.run(project, "collect", folder, path, error="初读路由")
        assert not (folder / "accepted.json").exists()
    rt.dump(path, records)
    rt.run(project, "collect", folder, path)
    assert "sweep" not in json.loads(rt.text(folder, "review.json"))
    rt.candidates(folder)
    rt.run(project, "preview", folder)
    assert "editors" not in json.loads(rt.text(folder, "preview.json"))


@pytest.mark.wsl_fast
def test_complete_with_no_gaps_and_with_no_advice(copy_repo, tmp_path):
    root = copy_repo(rt.build_repo, tmp_path)
    routes(root, "writer deep")
    rt.run(root, "prepare", rt.CODE, "--target-chars", "8")
    [folder] = (root / ".triage/agent_proofread").iterdir()
    readers = rt.receipts(folder)
    path = folder / "readers.json"
    rt.dump(path, readers)
    rt.run(root, "collect", folder, path)
    rt.run(root, "pack", folder)
    index = json.loads(rt.text(folder, "review.json"))
    assert index["sweep"] and not any(b.get("sweep") for b in index["batches"])

    # 另一轮零上报、零改动：补漏仍实交，预查应验收空计划而不是跳过。
    log = rt.run(root, "prepare", rt.CODE, "--target-chars", "8")
    other = next(p for p in folder.parent.iterdir() if p != folder)
    assert other.name in log
    readers = rt.receipts(other)
    readers[0]["result"]["findings"] = []
    path = other / "readers.json"
    rt.dump(path, readers)
    rt.run(root, "collect", other, path)
    rt.run(root, "pack", other)
    drafts = receipts(
        other / "packs",
        [submit(root, other, i, "") for i in (1, 2)],
        ["深编", "包外补漏"],
    )
    rt.dump(other / "edit.json", drafts)
    rt.run(root, "join", other, other / "edit.json")
    assert json.loads(rt.text(other, "audit/plan.json"))["tasks"] == []
    token = rt.sha(rt.text(other, "preview.json"))
    args = ("apply", other, "--approve", token)
    rt.run(root, *args, error="预查未收齐")
    rt.run(root, "audit", other)
    rt.run(root, *args, "--audit", rt.sha(rt.text(other, "audit/accepted.json")))
    rt.run(root, "finish", other, "--model", "reviewer", "--commit")
    assert (
        rt.git(root, "diff", "--name-only", "HEAD^", "HEAD")
        == (rt.SKILL / "status.md").as_posix()
    )
