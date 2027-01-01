"""同题只分配扩查权；返修、终审预查均须绑定原始交件。"""

import json
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from types import SimpleNamespace

import pytest
import test_proof_round as rt
from test_proof_packs import ONE, TWO, make_packets, submit
from test_proof_peer import sent


def test_preflight_delimits_fallback_paths_and_adjacent_final_lines(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    audit = import_module("agent_proofread.audit")
    monkeypatch.setattr(audit.review, "ROOT", tmp_path)
    rel = "【S1_01】测试 SP/OEBPS/Text/S1_01-Extra.xhtml"
    original = ["<p>甲</p>", "<p>但是。</p>", "<p>乙</p>"]
    jp = ["甲" * 200, "だが" * 100, "乙"]
    sources = SimpleNamespace(lines=lambda path: (original, original, jp))
    row = {
        "path": rel,
        "line": 1,
        "before": original[0],
        "after": "<p>丙</p>",
        "x": original[0],
        "jp": jp[0],
    }
    doc = {
        "rows": [row],
        "hits": [],
        "locate": {},
        "correct": {},
        "audit_route": "deep",
    }
    plan = {"vol": rel.split("/")[0], "scopes": [[(rel.split("/")[-1], 1, 3)]]}
    assert len(audit.build(tmp_path / "round", plan, doc, "x", [], sources)[1]) == 1
    plan["batch_kib"] = {"review": 2, "sweep": 3, "audit": 1}
    _, packets = audit.build(tmp_path / "round", plan, doc, "x", [], sources)
    assert len(packets) == 2
    for n, (raw, positions) in enumerate(packets.values(), 1):
        ref = f"{rel}:{n}"
        assert list(positions) == [ref]
        assert f"* {ref}\t" in raw.decode()
    assert "邻 L1 <p>丙</p>" in packets["02"][0].decode()


@pytest.mark.wsl_fast
def test_shared_scope_is_atomic_and_does_not_silence_local_evidence(
    copy_repo, tmp_path
):
    root, folder, packs = make_packets(copy_repo, tmp_path)

    def claim(n):
        return rt.run(
            root, "lookup", folder, "--claim", n, "--scope", "错字", "誤字", "--full"
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ("1", "2")))
    (owner,) = [i for i, log in enumerate(results, 1) if "# X 字面落点" in log]
    assert all(f"扩查包 {owner:02}" in log for log in results)
    assert "# X 字面落点" in claim(str(owner))
    rt.run(
        root,
        "lookup",
        folder,
        "--claim",
        "3",
        "--scope",
        "错字",
        "--full",
        error="本包",
    )
    submit(root, folder, 1, ONE)
    submit(root, folder, 2, TWO.replace("正字", "异字"))
    submit(root, folder, 3, "")
    log = rt.run(root, "join", folder, error="同键")
    assert "错字" in log and "正字" in log and "异字" in log
    assert rt.sha(rt.text(packs, "conflicts.json")) in log


@pytest.mark.wsl_fast
def test_repair_frozen_group_and_roll_back_two_packages(copy_repo, tmp_path):
    root, folder, packs = make_packets(
        copy_repo, tmp_path, "--routes", "editor", "deep"
    )
    logs = [
        submit(root, folder, 1, ONE),
        rt.run(root, "seal", folder, "1", "--peer"),
        submit(root, folder, 2, TWO.replace("正字", "异字")),
        rt.run(root, "seal", folder, "2", "--peer"),
        submit(root, folder, 3, ""),
    ]
    rt.dump(folder / "wave2.json", sent(packs, logs))
    rt.run(root, "join", folder, folder / "wave2.json", error="同键")
    ticket = rt.sha(rt.text(packs, "conflicts.json"))
    path = folder / "repair.json"
    original = {p: p.read_bytes() for p in packs.rglob("*") if p.is_file()}
    for changes, error in [
        ({"against": "0" * 64, "use": ["01:2"]}, "指纹"),
        ({"use": ["01:2", "02:2"]}, "重复"),
        ({"rows": {"01:1": []}}, "行号"),
        ({"rows": {"01:2": [ONE.strip()]}}, "无变化"),
        ({"rows": {"01:2": [], "02:2": []}}, "包 01"),
        ({"rows": {"01:2": [ONE.strip().replace("正字", "异字")], "02:2": []}}, "02"),
    ]:
        rt.dump(path, {"against": ticket, **changes})
        log = rt.run(root, "join", folder, "--repair", path, error=error)
        if error == "包 01":
            assert "包 02" in log
        assert all(p.read_bytes() == raw for p, raw in original.items())
        assert not (folder / "joined.json").exists()
    rt.dump(path, {"against": ticket, "use": ["01:2"]})
    rt.run(root, "join", folder, "--repair", path)
    doc = json.loads(rt.text(folder, "preview.json"))
    assert doc["rules"][0]["origin"] == ["1", "2"] and doc["rules"][0]["new"] == "正字"
    assert [e["packet"] for e in doc["editors"] if e["reworked"]] == ["02"]
    assert (packs / "received.json").read_bytes() == original[packs / "received.json"]
    assert not (packs / "conflicts.json").exists()
    archive = json.loads(rt.text(packs, f"repair-{ticket}.json"))
    assert (
        archive["packages"]["02"]["edits"].encode() == original[packs / "02/edits.tsv"]
    )


@pytest.mark.wsl_fast
def test_physical_overlap_requires_explicit_repair(copy_repo, tmp_path):
    root, folder, packs = make_packets(copy_repo, tmp_path)
    submit(root, folder, 1, ONE)
    submit(root, folder, 2, TWO.replace("错字\t", "错字再\t"))
    submit(root, folder, 3, "")
    log = rt.run(root, "join", folder, error="交叠")
    assert "01:2" in log and "02:2" in log
    ticket = rt.sha(rt.text(packs, "conflicts.json"))
    path = folder / "repair.json"
    rt.dump(path, {"against": ticket, "use": ["01:2"]})
    rt.run(root, "join", folder, "--repair", path, error="同键")
    rt.dump(path, {"against": ticket, "rows": {"02:2": [TWO.strip()]}})
    rt.run(root, "join", folder, "--repair", path)
    assert json.loads(rt.text(folder, "joined.json"))["lines"]["2"] == ["01:2", "02:2"]


@pytest.mark.wsl_fast
def test_preflight_requires_original_reads_and_final_arbitration(copy_repo, tmp_path):
    root, folder, packs = make_packets(
        copy_repo, tmp_path, "--routes", "editor", "deep"
    )
    logs = [
        submit(root, folder, 1, ONE),
        rt.run(root, "seal", folder, "1", "--peer"),
        submit(root, folder, 2, TWO),
        rt.run(root, "seal", folder, "2", "--peer"),
        submit(root, folder, 3, ""),
    ]
    rt.dump(folder / "wave2.json", sent(packs, logs))
    rt.run(root, "join", folder, folder / "wave2.json", "--audit", "deep")
    initial = rt.sha(rt.text(folder, "preview.json"))
    audit = folder / "audit"
    (task,) = json.loads(rt.text(audit, "plan.json"))["tasks"]
    material = rt.text(audit, "01.md")
    assert task["option"] == "deep" and (audit / "01.md").as_posix() in task["goal"]
    assert "* S1_01-02:2" in material and "+ <p>正字再正字</p>" in material
    rt.run(root, "preview", folder, error="预查")
    rt.run(root, "apply", folder, "--approve", initial, error="预查")
    header = rt.text(audit, "01.tsv")
    for note, err in [
        ("S1_01-03:2\t走！\t行け!!\t越界", "本包"),
        ("S1_01-02:2\t错字再\t誤字\t基线", "唯一"),
        ("S1_01-02:2\t正字再\t別\t错行", "日文"),
    ]:
        rt.write(audit / "01.tsv", header + note + "\n")
        rt.run(root, "audit", folder, "--seal", "1", error=err)
    rt.write(audit / "01.tsv", header + "S1_01-02:2\t正字再\t誤字\t检查连接\n")
    result = next(
        json.loads(s)
        for s in rt.run(root, "audit", folder, "--seal", "1").splitlines()
        if s.startswith('{"seal"')
    )
    lines = material.splitlines()
    record = {
        "id": "audit1",
        "task": task,
        "model": "inspector",
        "result": result,
        "reads": {
            (audit / "01.md").as_posix(): [[1, len(lines), rt.sha("\n".join(lines))]]
        },
    }
    path = folder / "wave3.json"
    for bad, error in [
        ({"reads": {}}, "覆盖缺口"),
        ({"id": "task0"}, "重复"),
        ({"task": dict(task, option="other")}, "路由"),
        ({"result": {"seal": "0" * 64}}, "指纹"),
    ]:
        rt.dump(path, [dict(record, **bad)])
        rt.run(root, "audit", folder, path, error=error)
        assert not (audit / "accepted.json").exists()
    rt.dump(path, [record])
    log = rt.run(root, "audit", folder, path)
    token = rt.sha(rt.text(audit, "accepted.json"))
    assert token in log and "检查连接" in rt.text(audit, "report.md")
    args = ("apply", folder, "--approve", initial, "--audit", token)
    rt.run(root, *args, error="V01:2")
    ledger = rt.text(audit, "accepted.json")
    rt.dump(audit / "accepted.json", dict(json.loads(ledger), issues=[]))
    rt.run(root, "preview", folder, "--since", initial, error="预查")
    assert rt.sha(rt.text(folder, "preview.json")) == initial
    rt.write(audit / "accepted.json", ledger)
    rt.write(folder / "edits.tsv", rt.SHEET + "-1\t不改\n-2\t不改\n")
    instructions = rt.run(root, "preview", folder, "--since", initial)
    final = rt.sha(rt.text(folder, "preview.json"))
    assert initial != final
    assert f"--approve {final} --audit {token}" in instructions
    rt.run(root, "apply", folder, "--approve", final, "--audit", "0" * 64, error="预查")
    args = ("apply", folder, "--approve", final, "--audit", token)
    rt.run(root, *args, error="W4")
    assert not (folder / "applied.json").exists()
    rt.run(
        root,
        *args,
        *(s for n in range(1, 5) for s in ("--retain", f"W{n}", "重审后保留原译")),
    )
    spec = json.loads(rt.run(root, "stats", folder))
    assert spec["artifact"]["editors"][-1]["id"] == "audit1"
    assert "inspector" in rt.run(root, "finish", folder, "--model", "reviewer")
    rt.write(audit / "report.md", "改写意见")
    rt.run(root, "stats", folder, error="预查")
    rt.run(root, "finish", folder, "--model", "reviewer", error="预查")
