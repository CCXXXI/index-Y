"""预查只交草稿。主审在同一首版按编号仲裁，联合核验通过才换表。"""

import json
from importlib import import_module
from types import SimpleNamespace

import pytest
import test_proof_round as rt
from test_proof_packs import make_packets, submit
from test_proof_peer import sent


def handoff(copy_repo, tmp_path, *, extra=""):
    root, folder, packs = make_packets(
        copy_repo, tmp_path, "--routes", "editor", "deep"
    )
    logs = [
        submit(root, folder, 1, "1\t错字错字\t正确文字\t誤字\t改叠用\n" + extra),
        rt.run(root, "seal", folder, "1", "--peer"),
        submit(root, folder, 2, "2@02:2\t错字再\t首处修正\t誤字\t改错\n"),
        rt.run(root, "seal", folder, "2", "--peer"),
        submit(root, folder, 3, "P@03:2\t=|走\t~走|出发吧\t行け\t动作\n"),
    ]
    rt.dump(folder / "edit.json", sent(packs, logs))
    rt.run(root, "join", folder, folder / "edit.json", "--audit", "deep")
    return root, folder, folder / "audit"


def deliver(root, folder, audit):
    (task,) = json.loads(rt.text(audit, "plan.json"))["tasks"]
    raw = rt.text(audit, "01.md").splitlines()
    seal = next(
        json.loads(s)
        for s in rt.run(root, "audit", folder, "--seal", "1").splitlines()
        if s.startswith('{"seal"')
    )
    receipt = {
        "id": "auditor",
        "task": task,
        "model": "reviewer",
        "result": seal,
        "reads": {
            (audit / "01.md").as_posix(): [[1, len(raw), rt.sha("\n".join(raw))]]
        },
    }
    path = folder / "audit-receipt.json"
    rt.dump(path, [receipt])
    return rt.run(root, "audit", folder, path)


@pytest.mark.wsl_fast
def test_scan_sealed_advice_with_first_and_revised_previews(copy_repo, tmp_path):
    root, folder, audit = handoff(copy_repo, tmp_path)
    initial = rt.sha(rt.text(folder, "preview.json"))
    before = rt.text(folder, "preview.md")
    assert initial in rt.run(root, "lookup", folder, "--scan", "preview", "出发吧")
    rt.run(root, "lookup", folder, "--scan", "audit", ".", error="预查未收齐")
    rt.write(
        audit / "01.tsv",
        rt.text(audit, "01.tsv") + "S1_01-03:2\t出发\t行け\t改命令\t前进\n",
    )
    deliver(root, folder, audit)
    token = rt.sha(rt.text(audit, "accepted.json"))
    rt.run(
        root, "preview", folder, "--since", initial, "--audit", token, "--take", "V01:2"
    )
    final = rt.sha(rt.text(folder, "preview.json"))
    call = (
        "lookup",
        folder,
        "--scan",
        "first,preview,sheet,delta",
        "出发吧|前进吧",
        "--scan",
        "audit",
        "^V01:2 ",
        "--around",
        "0",
    )
    out = rt.run(root, *call)
    assert all(s in out for s in (initial, token, final, "* audit/report.md:2 V01:2 "))
    assert rt.text(audit, "first.md") == before and "前进吧" not in before
    for name in ["audit/first.md", "preview.md", "edits.tsv", "delta.md"]:
        lines = rt.text(folder, name).splitlines()
        matches = [
            f"* {name}:{i} {s}"
            for i, s in enumerate(lines, 1)
            if "出发吧" in s or "前进吧" in s
        ]
        assert (
            matches
            and [s for s in out.splitlines() if s.startswith(f"* {name}:")] == matches
        )
    for name in [
        "audit/first.md",
        "audit/report.md",
        "delta.md",
        "packs/received.json",
    ]:
        path = folder / name
        old = path.read_bytes()
        path.write_bytes(old + b" ")
        rt.run(root, *call, error="漂移")
        path.write_bytes(old)


@pytest.mark.wsl_fast
def test_select_frozen_drafts_and_recheck_joint_render(copy_repo, tmp_path):
    root, folder, audit = handoff(copy_repo, tmp_path)
    saved = {
        folder / name: (folder / name).read_bytes()
        for name in (
            "preview.md",
            "preview.json",
            "edits.tsv",
            "joined.json",
            "decisions.json",
        )
    }
    initial = rt.sha(rt.text(folder, "preview.json"))
    header = rt.text(audit, "01.tsv")
    rt.write(
        audit / "01.tsv",
        header
        + "S1_01-03:2\t出发\t行け\t改命令\t前进\n"
        + "S1_01-03:2\t！\t行け!!\t语气\t！！\n"
        + "S1_01-03:2\t出发吧\t行け\t另一译法\t前进！\n"
        + "S1_01-03:2\t出发吧！\t行け\t只作意见\n"
        + "S1_01-03:2\t吧！\t行け!!\t跨边界\t呀！！\n"
        + "S1_01-02:2\t错字\t誤字\t不能在首版外误击\t正字\n"
        + "S1_01-01:2\t文字\t誤字\t重字\t用字\n",
    )
    log = deliver(root, folder, audit)
    token = rt.sha(rt.text(audit, "accepted.json"))
    assert token in log and "--take" in log
    report = rt.text(audit, "report.md")
    lines = {s.split()[0]: s for s in report.splitlines()[1:]}
    assert "前进吧" in lines["V01:2"] and "V01:4" in lines["V01:2"]
    assert "新增" in lines["V01:3"] and "只作意见" in lines["V01:5"]
    assert "仅意见" in lines["V01:6"] and "仅意见" in lines["V01:7"]
    assert all(path.read_bytes() == raw for path, raw in saved.items())
    args = ("preview", folder, "--since", initial, "--audit", token, "--take")
    for ids, error in [
        (["V01:2", "V01:2"], "重复"),
        (["V01:2,3", "V01:2"], "重复"),
        (["V01:2,4"], "冲突"),
        (["V01:2,5"], "V01:5"),
        (["V01:2,"], "编号"),
        (["V01:2-3"], "编号"),
        (["V01:2", "V01:4"], "冲突"),
        (["V01:2", "V01:5"], "V01:5"),
        (["V01:6"], "V01:6"),
        (["V01:7"], "V01:7"),
        (["V01:99"], "V01:99"),
        # 单独选 V01:4 合法，但它会给独立新规则「！」制造第二个命中。
        (["V01:3", "V01:4"], "实际触发位置"),
    ]:
        rt.run(root, *args, *ids, error=error)
        assert all(path.read_bytes() == raw for path, raw in saved.items())
        assert not (folder / "delta.md").exists()
    rt.run(root, *args[:5], "0" * 64, "--take", "V01:2", error="预查")
    rt.write(audit / "report.md", report + "改\n")
    rt.run(root, *args, "V01:2", error="预查")
    rt.write(audit / "report.md", report)
    original = rt.text(folder, "edits.tsv")
    rt.write(folder / "edits.tsv", original.replace("动作", "手改"))
    rt.run(root, *args, "V01:2", error="变化")
    assert "手改" in rt.text(folder, "edits.tsv")
    rt.write(folder / "edits.tsv", original)
    result = rt.run(root, *args, "V01:8,3", "V01:2")
    assert "选稿：V01:8, V01:3, V01:2" in result
    assert "delta.md" in result and f"--audit {token}" in result
    revised = rt.text(folder, "edits.tsv")
    assert "P@03:2\t=|走\t前进吧\t行け\t改命令" in revised
    assert "1\t错字错字\t正确用字\t誤字\t重字" in revised
    assert "P@S1_01\t！\t！！\t行け!!\t语气" in revised
    assert "前进吧！！" in rt.text(folder, "delta.md")
    final = rt.sha(rt.text(folder, "preview.json"))
    rt.run(root, *args, "V01:2", error="指纹")
    rt.run(
        root,
        "preview",
        folder,
        "--since",
        final,
        "--audit",
        token,
        "--take",
        "V01:2",
        error="首版",
    )
    assert rt.text(folder, "edits.tsv") == revised
    approve = ("apply", folder, "--approve", final, "--audit", token)
    rt.run(root, *approve, error="V01:7")
    rt.run(
        root,
        *approve,
        "--retain",
        "V01:3",
        "单叹是双叹前缀",
        "--retain",
        "V01:6",
        "保留语气词",
        "--retain",
        "V01:7",
        "另处正用",
    )
    stats = json.loads(rt.run(root, "stats", folder))
    assert "--take" in stats["edit_flags"]
    assert stats["artifact"]["audit_proposed"] == 6
    assert stats["artifact"]["audit_selectable"] == 4
    assert stats["artifact"]["audit_retained"] == 3


@pytest.mark.wsl_fast
def test_cross_volume_advice_is_resolved_in_the_same_round(copy_repo, tmp_path):
    root, folder, audit = handoff(
        copy_repo, tmp_path, extra="P@S1_02\t另\t他\t誤字\t称呼\n"
    )
    # 附带卷同一句还有另一处问题，不属于首版的修改区间。
    rt.write(
        audit / "01.tsv",
        rt.text(audit, "01.tsv") + "S1_02-01:2\t卷\t誤字\t量词\t册\n",
    )
    log = deliver(root, folder, audit)
    assert "卷外独立问题" in log and "V01:2" in log
    assert "可选 新增 P@S1_02" in rt.text(audit, "report.md")
    token = rt.sha(rt.text(audit, "accepted.json"))
    initial = rt.sha(rt.text(folder, "preview.json"))
    result = rt.run(
        root, "preview", folder, "--since", initial, "--audit", token, "--take", "V01:2"
    )
    assert "卷外独立问题" not in result
    assert "P@S1_02\t卷\t册" in rt.text(folder, "edits.tsv")
    final = rt.sha(rt.text(folder, "preview.json"))
    rt.run(root, "apply", folder, "--approve", final, "--audit", token)
    page = "EPUB/【S1_02】测试/OEBPS/Text/S1_02-01_Test.xhtml"
    assert "<p>他册</p>" in rt.text(root, page)


def test_draft_checks_its_text_node_and_whole_corpus(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    drafts = import_module("agent_proofread.audit_drafts")
    path = f"{rt.VOL}/OEBPS/Text/{rt.FILE}"
    x = tmp_path / "X"
    monkeypatch.setattr(drafts.review, "X", x)
    paragraph = (
        '<p>起句<ruby>名字<rt>读音</rt></ruby>旧译结尾<b title="属性">强调</b></p>'
    )
    rt.write(x / path, paragraph)
    rt.write(x / "【S1_02】测试/other.xhtml", "<p>起句</p>")
    rt.write(tmp_path / "edits.tsv", rt.SHEET)
    rt.dump(tmp_path / "decisions.json", {"reject": {}})
    rt.dump(tmp_path / "findings.json", [])
    sources = SimpleNamespace(
        lines=lambda _: ([paragraph], [paragraph], ["原文"]),
        contains=lambda code, word: code == rt.CODE and word == "原文",
    )
    doc = {"hits": [], "rows": []}
    issues = [
        {
            "id": f"V01:{i}",
            "path": path,
            "line": 1,
            "quote": quote,
            "new": new,
            "issue": "改译",
            "cite": "原文",
        }
        for i, (quote, new) in enumerate(
            [
                ("旧译结尾", "新译"),
                ("结尾", "尾声"),
                ("起句", "开头"),
                ("名字", "名"),
                ("属性", "新值"),
                ("读音", "音"),
                ("旧译", "<b>新译</b>"),
                ("旧译", "旧译"),
                ("旧译", "~旧|新"),
            ],
            2,
        )
    ]
    drafts.assess(tmp_path, {"vol": rt.VOL}, sources, doc, issues)
    assert [r["id"] for r in issues if "edit" in r] == ["V01:2", "V01:3"]
    assert issues[2]["blocked"] == "新增旧串在全库 X 不是唯一命中"
    with pytest.raises(ValueError, match="冲突"):
        drafts.select(tmp_path, sources, doc, issues, ["V01:2", "V01:3"])
    edited, expected = drafts.select(tmp_path, sources, doc, issues, ["V01:2"])
    assert expected == {(path, 1): paragraph.replace("旧译结尾", "新译")}
    assert edited.decode() == rt.SHEET + "P@S1_01\t旧译结尾\t新译\t原文\t改译\n"


@pytest.mark.wsl_fast
def test_only_one_draft_per_field_and_no_rewriting_sealed_advice(
    copy_repo, tmp_path, monkeypatch
):
    root, folder, audit = handoff(copy_repo, tmp_path)
    initial = rt.sha(rt.text(folder, "preview.json"))
    header = rt.text(audit, "01.tsv")
    rt.write(
        audit / "01.tsv",
        header + "S1_01-03:2\t出发\t行け\t命令\t前进\nS1_01-03:2\t吧\t行け\t语气\t呀\n",
    )
    deliver(root, folder, audit)
    args = ("preview", folder, "--since", initial, "--audit")
    ledger = json.loads(rt.text(audit, "accepted.json"))
    token = rt.sha(rt.text(audit, "accepted.json"))
    rt.run(root, *args, token, "--take", "V01:2", "V01:3", error="冲突")
    # 即便报告和收件摘要一起改写，也不能代替实际预查交件。
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    module = import_module("agent_proofread.audit")
    ledger["issues"][0]["edit"]["new"] = "自行改稿"
    raw = module.encode(ledger)
    (audit / "accepted.json").write_bytes(raw)
    forged = module.sha(raw)
    (audit / "report.md").write_bytes(module.render(initial, forged, ledger["issues"]))
    rt.run(root, *args, forged, "--take", "V01:2", error="与交件不符")
    assert rt.sha(rt.text(folder, "preview.json")) == initial
    assert "自行改稿" not in rt.text(folder, "edits.tsv")


def test_failed_selection_write_restores_previous_version(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    batch = import_module("agent_proofread.batch")
    save = batch.save
    old = {"edits.tsv": b"old", "preview.json": b"approved", "preview.md": b"report"}
    for name, contents in old.items():
        save(tmp_path / name, contents)

    def fail(path, data):
        if path.name == "preview.json":
            raise OSError("write failed")
        save(path, data)

    monkeypatch.setattr(batch, "save", fail)
    with pytest.raises(OSError, match="write failed"):
        batch.save_selection(
            tmp_path,
            {
                "edits.tsv": b"new",
                "preview.md": b"new",
                "delta.md": b"new",
                "preview.json": b"new",
            },
        )
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == old
