"""从实际收件到整卷预览，覆盖补漏范围、附带卷、增量候选和冲突仲裁。"""

import json
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_proof_round as rt
from test_proof_packs import ONE, submit
from test_proof_peer import TIPS


def build(tmp_path):
    root = rt.build_repo(tmp_path)
    jp = root.parent / "index-jp"
    more = ["上半错写和补正", "邻句", "外段旧", "末句"]
    for base in (root / "index-X", root):
        page = base / "EPUB" / rt.VOL / "OEBPS/Text" / rt.FILE
        body = "".join(f"<p>{line}</p>\n" for line in more)
        rt.write(
            page, page.read_text(encoding="utf8").replace("</body>", body + "</body>")
        )
        rt.git(base, "add", "-A")
        rt.git(base, "commit", "-qm", "longer body")
    rt.write(
        jp / ".cache/bw_aligned/S1_01/S1_01-01.xhtml",
        "\n誤字\n共有\n前半と訂正\n隣\n外段\n末尾\n\n",
    )
    rt.write(jp / rt.VOL / "text/page.xhtml", "<p>誤字共有前半と訂正隣外段末尾</p>")
    return root


@pytest.fixture
def sweep(copy_repo, tmp_path):
    root = copy_repo(build, tmp_path)
    rt.run(root, "prepare", rt.CODE, "--manual", "--target-chars", "14")
    [folder] = (root / ".triage/agent_proofread").iterdir()
    rt.dump(folder / "readers.json", rt.receipts(folder))
    rt.run(root, "collect", folder, folder / "readers.json", "--sweep")
    return root, folder


@pytest.mark.wsl_fast
def test_sweep_owns_only_missing_positions_and_keeps_context(sweep):
    root, folder = sweep
    frozen = rt.text(folder, "review.json")
    rt.run(root, "collect", folder)
    assert frozen == rt.text(folder, "review.json")
    normal, extra = json.loads(frozen)["batches"]
    assert not normal.get("sweep") and extra["sweep"]
    assert set(extra["shown"].values()) == {f"S1_01-01:{n}" for n in (5, 6, 7)}
    assert not set(normal["shown"].values()) & set(extra["shown"].values())
    rt.run(root, "pack", folder, "--routes", "writer", "deep")
    packs = folder / "packs"
    report = rt.text(packs / "02", "review.md")
    assert "ctx S1_01-01:4" in report and "* S1_01-01:5" in report
    assert "* S1_01-01:4" not in report
    assert "末句" in report and "末尾" in report
    submit(root, folder, 2, "P@01:4\t补正\t订正\t訂正\t邻文\n", error="补漏范围")
    submit(root, folder, 2, "P\t上半\t前半\t前半\t非本包\n", error="补漏范围")
    submit(root, folder, 2, "P@S1_02\t另卷\t别卷\t誤字\t无主卷\n", error="补漏范围")
    submit(root, folder, 2, "P@01:6\t外段旧\t外段新\t外段\t补漏\n")
    rt.run(root, "join", folder, error="未交回")
    assert not (folder / "edits.tsv").exists()


@pytest.mark.wsl_fast
def test_prepare_freezes_independent_batch_sizes(copy_repo, tmp_path):
    root = copy_repo(build, tmp_path)
    rounds = root / ".triage/agent_proofread"
    for option, value in (
        ("--review-kib", "0"),
        ("--sweep-kib", "-1"),
        ("--audit-kib", "0"),
        ("--line-chars", "0"),
    ):
        rt.run(root, "prepare", rt.CODE, option, value, error="正整数")
    assert not list(rounds.glob("*/plan.json"))
    rt.run(
        root,
        "prepare",
        rt.CODE,
        "--manual",
        "--target-chars",
        "14",
        "--sweep-kib",
        "30",
        "--line-chars",
        "2000",
    )
    [folder] = rounds.iterdir()
    plan = json.loads(rt.text(folder, "plan.json"))
    assert plan["line_chars"] == 2000
    assert plan["batch_kib"] == {"review": 20, "sweep": 30, "audit": 64}
    rt.dump(folder / "readers.json", rt.receipts(folder))
    rt.run(root, "collect", folder, folder / "readers.json", "--sweep")
    frozen = rt.text(folder, "review.json")
    rt.run(root, "collect", folder)
    assert rt.text(folder, "review.json") == frozen
    for invalid in ({"review": 1}, {**plan["batch_kib"], "review": True}):
        rt.dump(folder / "plan.json", {**plan, "batch_kib": invalid})
        rt.run(root, "pack", folder, error="计划指纹")
    assert not (folder / "packs").exists()
    plan["batch_kib"]["audit"] = 8
    rt.dump(folder / "plan.json", plan)
    rt.run(root, "collect", folder, error="漂移")
    assert rt.text(folder, "review.json") == frozen


def test_sweep_pages_cover_readable_lines_once(monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    review = import_module("agent_proofread.review")
    scopes = [[[rt.FILE, 1, 3]], [[rt.FILE, 4, 6]]]
    plan = {"vol": rt.VOL, "scopes": scopes}
    y = ["<title></title>", "<p>中文</p>", "<p></p>", "", "<p>已读</p>", "<p>末句</p>"]
    y[1] = "<p>" + "文" * 220 + "</p>"
    x = [*y[:-1], "<p>末行</p>"]
    jp = ["題", "", "和文", "", "済", "末尾"]
    for i in (2, 5):
        jp[i] += "文" * 220
    sources = SimpleNamespace(lines=lambda _: (x, y, jp))
    read = [{"shown": {"hash": "S1_01-01:5"}}]
    assert len(list(review.sweep_batches(plan, sources, read, 9))) == 1
    plan["batch_kib"] = {"review": 3, "sweep": 1, "audit": 4}
    pages = list(review.sweep_batches(plan, sources, read, 9))
    assert [list(b["shown"].values()) for _, b in pages] == [
        [f"S1_01-01:{n}"] for n in (2, 3, 6)
    ]
    offset = 9
    for text, part in pages:
        size = len(text.splitlines())
        assert part["pages"] == [(offset + 1, size)]
        offset += size
    assert "ctx S1_01-01:3" in pages[0][0]
    assert "* S1_01-01:6 X <p>末行</p>\nY <p>末句</p>" in pages[-1][0]
    scopes[1][0][1] = 3
    with pytest.raises(ValueError, match="主区间重复"):
        list(review.sweep_batches(plan, sources, read, 9))


def receipts(packs, output, roles=("主编", "增量复核", "包外补漏")):
    tasks = json.loads(rt.text(packs, "plan.json"))["tasks"]
    assert [t["goal"].split("：")[0] for t in tasks] == list(roles)
    result = []
    for i, (job, log) in enumerate(zip(tasks, output, strict=True)):
        path = Path(job["goal"].split("读取 ")[1].split("，按")[0])
        lines = path.read_text(encoding="utf8").splitlines()
        reply = next(json.loads(s) for s in log.splitlines() if s.startswith('{"seal"'))
        result.append(
            {
                "task": job,
                "result": reply,
                "model": job["option"],
                "id": f"edit{i}",
                "reads": {path.as_posix(): [[1, len(lines), rt.sha("\n".join(lines))]]},
            }
        )
    return result


@pytest.mark.wsl_fast
def test_peer_candidates_disjoint_only_and_approved(sweep):
    root, folder = sweep
    rt.run(root, "pack", folder, "--routes", "writer", "deep")
    packs = folder / "packs"
    notes = packs / "01/tips.tsv"
    for line, msg in [
        ("01:3\t共用\t共有\t跨卷\t共通", "跨卷命中"),
        ("01:4\t补正\t訂正\t不变\t补正", "old==new"),
        ("01:4\t补正\t訂正\t空列\t", "非空"),
        ("01:2\t开头\t誤字\t不同\t开端", "X=Y"),
        ("01:6\t外段旧\t外段\t邻包\t外段新", "本包"),
    ]:
        rt.write(notes, TIPS + line + "\n")
        rt.run(root, "seal", folder, "1", "--peer", error=msg)
        assert not (notes.parent / "peer.json").exists()
    rt.write(
        notes,
        TIPS
        + "01:4\t补正\t訂正\t独立订正\t订正\n01:4\t上半错写\t前半\t另一方案\t前半另译\n01:3\t共用\t共有\t留审\n",
    )
    logs = [
        submit(root, folder, 1, ONE + "P@01:4\t上半\t前半\t前半\t前后\n"),
        rt.run(root, "seal", folder, "1", "--peer"),
        submit(
            root,
            folder,
            2,
            "P@01:6\t外段旧\t外段新\t外段\t补漏\nP@S1_02\t另卷\t别卷\t誤字\t扩查\n",
        ),
    ]
    rec = receipts(packs, logs)
    path = folder / "mixed.json"
    rt.dump(path, [*rec[:2], dict(rec[2], reads={})])
    rt.run(root, "join", folder, path, error="覆盖缺口")
    assert not (folder / "edits.tsv").exists()
    rt.dump(path, rec)
    rt.run(root, "join", folder, path)
    trace = json.loads(rt.text(folder, "joined.json"))
    text = rt.text(folder, "preview.json")
    doc = json.loads(text)
    assert trace["peer_added"] == doc["peer_added"] == ["01:2"]
    assert len(doc["rules"]) == 5
    assert doc["retained"] == ["01:4"]
    assert "前半错写和订正" in rt.text(folder, "preview.md")
    assert "前半另译" in rt.text(folder, "preview.md")
    assert "前半另译" not in rt.text(folder, "edits.tsv")
    assert "订正" in rt.text(folder, "edits.tsv")
    assert list((folder / "previews").glob("*.json")) == [
        folder / "previews" / f"{rt.sha(text)}.json"
    ]
    rt.run(root, "preview", folder)
    assert text == rt.text(folder, "preview.json")
    rt.run(root, "apply", folder, "--approve", rt.sha(text), error="--retain")
    rt.run(root, "apply", folder, "--approve", rt.sha(text), "--retain", "01:4", "保留")
    stats = json.loads(rt.run(root, "stats", folder))["artifact"]
    assert stats["peer_proposed"] == 2 and stats["peer_added"] == 1
    assert "外段新" in rt.text(root / "EPUB" / rt.VOL / "OEBPS/Text", rt.FILE)


@pytest.mark.wsl_fast
def test_joint_failure_keeps_writer_and_all_evidence(sweep):
    root, folder = sweep
    rt.run(root, "pack", folder, "--routes", "writer", "deep")
    packs = folder / "packs"
    notes = packs / "01/tips.tsv"
    tip = TIPS + "01:4\t补正\t訂正\t独立订正\t订正\n"
    rt.write(notes, tip)
    # 两处原串不相交，但写者的终态会让后一条规则多命中一次。
    writer = ONE + "P@01:4\t上半\t补正\t前半\t前后\n"
    logs = [
        submit(root, folder, 1, writer),
        rt.run(root, "seal", folder, "1", "--peer"),
        submit(root, folder, 2, ""),
    ]
    path = folder / "mixed.json"
    rt.dump(path, receipts(packs, logs))
    rt.write(notes, tip.replace("\t订正\n", "\t修订\n"))
    rt.run(root, "join", folder, path, error="漂移")
    assert not (folder / "joined.json").exists()
    rt.write(notes, tip)
    assert "联合核验未通过" in rt.run(root, "join", folder, path)
    text = rt.text(folder, "preview.json")
    doc = json.loads(text)
    assert doc["retained"] == ["01:2"] and "peer_added" not in doc
    assert doc["tips"][0]["new"] == "订正"
    assert "未直接并入" in rt.text(folder, "preview.md")
    assert "补正错写和补正" in rt.text(folder, "preview.md")
    assert "订正" not in rt.text(folder, "edits.tsv")
    rt.run(root, "apply", folder, "--approve", rt.sha(text), error="--retain")
