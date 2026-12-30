"""混合编辑的读件、返修、增量证据和最终批准。"""

import json

import pytest
import test_proof_round as rt
from test_proof_packs import ONE, TWO, make_packets, submit

TIPS = "位置\t旧译\t引文\t问题\n"


@pytest.fixture
def mixed_packets(copy_repo, tmp_path):
    return make_packets(copy_repo, tmp_path, "--routes", "editor", "deep")


def sent(packs, results):
    records = []
    tasks = json.loads(rt.text(packs, "plan.json"))["tasks"]
    assert [t["option"] for t in tasks] == ["editor", "deep", "editor", "deep", "deep"]
    for i, (task, log) in enumerate(zip(tasks, results, strict=True)):
        path = packs / f"{i // 2 + 1:02}" / "review.md"
        assert path.as_posix() in task["goal"]
        material = rt.text(path.parent, path.name).splitlines()
        reply = next(json.loads(s) for s in log.splitlines() if s.startswith('{"seal"'))
        records.append(
            {
                "id": f"task{i}",
                "model": f"actual-{task['option']}",
                "task": task,
                "result": reply,
                "reads": {
                    path.as_posix(): [[1, len(material), rt.sha("\n".join(material))]]
                },
            }
        )
    return records


@pytest.mark.wsl_fast
def test_mixed_self_repair_and_evidence(mixed_packets):
    root, folder, packs = mixed_packets
    rt.run(root, "pack", folder, "--routes", "other", "deep", error="漂移")
    rt.run(root, "pack", folder)
    assert "增量复核" in rt.text(packs / "01", "review.md")
    bad = submit(root, folder, 1, ONE + "P\t共用\t共通\t共有\t跨卷\n", error="跨卷命中")
    assert "edits.tsv:3" in bad and "S1_02" in bad
    assert not (packs / "01/sealed.json").exists()
    submit(root, folder, 1, ONE + "P\t共用\t共用\t共有\t不改\n", error="edits.tsv:3")
    for tip, msg in [
        ("02:2\t错字再\t誤字\t越界", "本包"),
        ("01:2\t开头\t共有\t错行", "日文"),
        ("01:2\t错字\t誤字\t短串", "不唯一"),
    ]:
        rt.write(packs / "01/tips.tsv", TIPS + tip + "\n")
        rt.run(root, "seal", folder, "1", "--peer", error=msg)
    rt.run(root, "seal", folder, "3", "--peer", error="未分派")
    rt.write(
        packs / "01/tips.tsv",
        TIPS + "01:2\t开头\t誤字\t核对开头\n01:2\t错字错字\t誤字\t检查叠用\n",
    )
    logs = [
        submit(root, folder, 1, ONE),
        rt.run(root, "seal", folder, "1", "--peer"),
        submit(root, folder, 2, TWO),
        rt.run(root, "seal", folder, "2", "--peer"),
        submit(root, folder, 3, ""),
    ]
    records = sent(packs, logs)
    path = folder / "mixed.json"
    for rec, msg in [
        (records[:-1], "缺回执"),
        ([*records, records[0]], "重复"),
        ([dict(records[0], reads={}), *records[1:]], "覆盖缺口"),
        ([dict(records[0], result=records[1]["result"]), *records[1:]], "指纹"),
    ]:
        rt.dump(path, rec)
        rt.run(root, "join", folder, path, error=msg)
        assert not (folder / "joined.json").exists()
    rt.dump(path, records)
    rt.run(root, "join", folder, path)
    doc = json.loads(rt.text(folder, "preview.json"))
    assert set(doc["models"]) == {"reader", "actual-editor", "actual-deep"}
    assert doc["retained"] == ["01:2"] and "检查叠用" in rt.text(folder, "preview.md")
    token = rt.sha(rt.text(folder, "preview.json"))
    rt.run(root, "apply", folder, "--approve", token, error="--retain")
    rt.run(
        root,
        "apply",
        folder,
        "--approve",
        token,
        "--retain",
        "01:3",
        "不同位置",
        error="--retain",
    )
    rt.run(
        root, "apply", folder, "--approve", token, "--retain", "01:2", "旧译已有依据"
    )
    stats = json.loads(rt.run(root, "stats", folder))
    assert len(stats["artifact"]["editors"]) == 5 and stats["artifact"]["tips"] == 2
    rt.run(root, "finish", folder, "--model", "reviewer")
    assert "--retain" not in rt.text(folder, "commit-message.txt")
    rt.dump(packs / "received.json", records[:-1])
    rt.run(root, "stats", folder, error="编辑回执")


@pytest.mark.wsl_fast
def test_parallel_notes_survive_repair_and_delta(mixed_packets):
    root, folder, packs = mixed_packets
    rt.write(packs / "02/tips.tsv", TIPS + "02:2\t错字再\t誤字\t再字是否恰当\n")
    records = sent(
        packs,
        [
            submit(root, folder, 1, ONE),
            rt.run(root, "seal", folder, "1", "--peer"),
            submit(root, folder, 2, TWO.replace("正字", "异字")),
            rt.run(root, "seal", folder, "2", "--peer"),
            submit(root, folder, 3, ""),
        ],
    )
    rt.dump(folder / "wave2.json", records)
    rt.run(root, "join", folder, folder / "wave2.json", error="同键")
    submit(root, folder, 2, TWO)
    ledger = rt.text(packs, "received.json")
    rt.write(packs / "received.json", ledger.replace("actual-editor", "wrong"))
    rt.run(root, "join", folder, error="回执漂移")
    rt.write(packs / "received.json", ledger)
    initial = rt.text(packs / "02", "tips.tsv")
    rt.write(packs / "02/tips.tsv", TIPS)
    rt.run(root, "join", folder, error="漂移")
    rt.write(packs / "02/tips.tsv", initial)
    rt.run(root, "join", folder)
    prior = rt.sha(rt.text(folder, "preview.json"))
    handoff = rt.text(folder, "joined.json")
    rt.dump(folder / "joined.json", dict(json.loads(handoff), tips=[]))
    rt.run(root, "preview", folder, error="归并记录")
    rt.write(folder / "joined.json", handoff)
    rt.write(folder / "edits.tsv", rt.SHEET + "-1\t不改\n-2\t不改\n")
    rt.run(root, "preview", folder, "--since", prior)
    assert "再字是否恰当" in rt.text(folder, "delta.md")
    assert json.loads(rt.text(folder, "preview.json"))["retained"] == ["02:2"]
