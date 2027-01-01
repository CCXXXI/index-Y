"""通校终审：邻文归属、当前表定位、跨包提示和一次性增量复核。"""

import json
from collections import Counter
from importlib import import_module
from types import SimpleNamespace

import pytest
import test_proof_round as rt
from test_proof_audit_drafts import deliver, handoff
from test_proof_packs import ONE, make_packets, submit
from test_proof_peer import TIPS
from test_proof_sweep import build, receipts
from test_proof_workflow import prepare


def test_neighbor_ownership_crosses_packet_boundary_once(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    audit = import_module("agent_proofread.audit")
    monkeypatch.setattr(audit.review, "ROOT", tmp_path)
    path = "【S1_02】别卷/OEBPS/Text/S1_02-01_Test.xhtml"
    base = [f"<p>位置{i}</p>" for i in range(1, 9)]
    jp = ["原文" * 250] * len(base)
    sources = SimpleNamespace(lines=lambda _: (base, base, jp))
    rows = [
        {
            "path": path,
            "line": i,
            "before": base[i - 1],
            "after": f"<p>新{i}</p>",
            "x": base[i - 1],
            "jp": jp[i - 1],
        }
        for i in (3, 5, 6)
    ]
    doc = {
        "rows": rows,
        "hits": [],
        "locate": {},
        "correct": {},
        "audit_route": "deep",
        "code": rt.CODE,
    }
    plan = {"vol": rt.VOL, "scopes": [], "batch_kib": {"audit": 1}}
    _, packets = audit.build(tmp_path / "round", plan, doc, "x", [], sources)
    assert len(packets) == 3
    assigned = Counter()
    for data, positions in packets.values():
        owners = [
            s.split("\t")[0][2:]
            for s in data.decode().splitlines()
            if s.startswith("* ")
        ]
        assert Counter(owners) == Counter(positions.keys())
        assigned.update(owners)
    assert assigned == Counter(f"S1_02-01:{n}" for n in range(2, 8))
    assert "邻 L6 <p>新6</p>" in packets["02"][0].decode()
    assert "邻 L4 " in packets["02"][0].decode()
    assert "位置1" not in packets["01"][0].decode()


def test_scope_owner_gets_collateral_context_before_join(copy_repo, tmp_path):
    root, folder, _ = make_packets(copy_repo, tmp_path)
    out = rt.run(
        root, "lookup", folder, "--claim", "1", "--scope", "共用", "共有", "--full"
    )
    assert "S1_02-01:2 Y <p>另卷</p>" in out and "S1_02-01:3 Y <p>共用</p>" in out
    assert "S1_01-01:2 X" not in out
    rt.run(root, "lookup", folder, "--at", "S1_02-01:2", error="尚未归并")


def test_neighbor_objection_and_position_lookup(copy_repo, tmp_path):
    root, folder, audit = handoff(
        copy_repo, tmp_path, extra="P@S1_02\t另\t他\t誤字\t称呼\n"
    )
    assert "* S1_02-01:3\t" in rt.text(audit, "01.md")
    header = rt.text(audit, "01.tsv")
    rt.write(audit / "01.tsv", header + "S1_01-01:3\t共用\t共有\t本卷只读邻行\n")
    rt.run(root, "audit", folder, "--seal", "1", error="不属于本包")
    rt.write(audit / "01.tsv", header + "S1_02-01:3\t共用\t共有\t卷外异议\n")
    deliver(root, folder, audit)
    token = rt.sha(rt.text(audit, "accepted.json"))
    approval = rt.sha(rt.text(folder, "preview.json"))
    lookup = ("lookup", folder, "--at", "S1_01-01:2", "S1_02-01:2-3,3")
    out = rt.run(root, *lookup)
    for s in (
        "前错字错字旧字",
        "开头错字错字旧词",
        "开头正确文字旧词",
        "誤字",
        "_common.tsv:",
        "初读 1",
        "edits.tsv:2",
        "V01:2",
        "卷外异议",
    ):
        assert s in out, out
    assert out.count("卷外异议") == 1
    rt.run(
        root, "apply", folder, "--approve", approval, "--audit", token, error="V01:2"
    )
    before = rt.text(folder, "edits.tsv")
    check = ("check", folder, "--sheet", rt.sha(before), "--set", "2", "new", "新译")
    rt.run(root, *check, "--at", "S1_01-01:2,900", error="越界")
    assert before == rt.text(folder, "edits.tsv")
    staged = rt.run(root, *check, "--at", "S1_01-01:2")
    assert "开头新译旧词" in staged and "拟写" in staged
    out = rt.run(root, *lookup)
    assert "开头新译旧词" in out and "未预览" in out
    assert rt.sha(rt.text(folder, "preview.json")) == approval
    rt.write(audit / "report.md", "已变")
    rt.run(root, *lookup, error="漂移")


def test_structural_edits_and_retry(copy_repo, tmp_path):
    root = copy_repo(rt.build_repo, tmp_path)
    folder = rt.prepare(root)
    rt.dump(folder / "read.json", rt.receipts(folder))
    rt.run(root, "collect", folder, folder / "read.json")
    table = folder / "edits.tsv"
    before = (
        rt.SHEET
        + ONE
        + "P@S1_02\t另卷\t他卷\t誤字\t补正\nP@_common\t共用\t共通\t共有\t改\n"
    )
    rt.write(table, before)
    path = folder / "rows.json"
    args = ("check", folder, "--sheet", rt.sha(before), "--splice", path)
    for raw, reason in [
        ('{"2":[],"2":[]}', "重复"),
        ('{"1":[]}', "行号"),
        ('{"2":["错\\n行"]}', "换行"),
        ('{"append":"abc"}', "数组"),
    ]:
        rt.write(path, raw)
        rt.run(root, *args, error=reason)
    rows = {
        "2": ["1\t错字错字\t正确用字\t誤字\t合并", "P\t旧字\t新字\t誤字\t补正"],
        "3": [],
        "append": ["P@S1_02\t另卷\t别卷\t错引\t改"],
    }
    rt.dump(path, rows)
    rt.run(root, *args, "--set", "2", "new", "冲突", error="整行")
    log = rt.run(
        root, *args, "--set", "4", "source", "1@_common", "--done", "1", error="依据"
    )
    assert "拟写表 edits.tsv:5 ← --splice append 第 1 行" in log, log
    draft = log.split("--retry ")[1].split()[0]
    assert (
        rt.text(folder, "edits.tsv") == before
        and not (folder / "progress.json").exists()
    )
    rt.dump(path, {"append": [rows["append"][0].replace("错引", "誤字")]})
    rt.run(
        root,
        "check",
        folder,
        "--retry",
        draft,
        "--splice",
        path,
        "--done",
        "1",
        "--preview",
    )
    expected = (
        rt.SHEET
        + "\n".join(
            [
                *rows["2"],
                "1@_common\t共用\t共通\t共有\t改",
                "P@S1_02\t另卷\t别卷\t誤字\t改",
            ]
        )
        + "\n"
    )
    assert table.read_bytes() == expected.encode()
    rt.run(root, *args, error="指纹")
    rt.run(root, "check", folder, "--retry", draft, error="指纹")
    assert "开头正确用字新字" in rt.text(folder, "preview.md")


def test_consistency_is_advisory_and_works_inside_long_rewrites(monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    final = import_module("agent_proofread.reports")
    path = f"{rt.VOL}/OEBPS/Text/{rt.FILE}"
    rows, rules, hits = [], [], []
    for n, (old, new, jp, cite) in enumerate(
        [
            ("使用一根输热管", "改用一根输热棒", "送熱ロッドを使う", "送熱ロッド"),
            ("延伸输热棒", "延伸输热管", "送熱ロッドを延ばす", "送熱ロッド"),
            ("相同台词", "改法甲", "同じ台詞", "台詞"),
            ("相同台词", "改法乙", "同じ台詞", "同じ台詞"),
            ("完全不相干", "不同", "別の文", "別の文"),
        ],
        1,
    ):
        rows.append({"path": path, "line": n, "before": old, "after": new, "jp": jp})
        hits.append(
            {
                "path": path,
                "line": n,
                "rule": n,
                "offset": 0,
                "y_span": [0, len(old)],
                "reported": [],
            }
        )
        rules.append({"old": old, "new": new, "note": f"原文「{cite}」；核实"})
    doc = {"rows": rows, "rules": rules, "hits": hits, "locate": {}}
    before = json.dumps(doc)
    text = final.consistency(doc)
    assert all(
        k in text
        for k in (
            "反向",
            "输热管",
            "输热棒",
            "同引文",
            "送熱ロッド",
            "同原文",
            "同じ台詞",
        )
    )
    assert all(f"S1_01-01:{i}" in text for i in range(1, 5))
    assert "S1_01-01:5" not in text and json.dumps(doc) == before


def test_delta_withdrawal_and_markup_are_not_skipped(monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    audit = import_module("agent_proofread.audit")
    path = f"{rt.VOL}/OEBPS/Text/{rt.FILE}"
    base = ["旧译", "原话！", "<ruby>词<rt>？</rt></ruby>", "原句", "未改"]

    def snapshot(changes):
        return {
            "rows": [
                {"path": path, "line": i, "before": base[i - 1], "after": value}
                for i, value in changes.items()
            ],
            "hits": [],
            "locate": {},
        }

    initial = snapshot({1: "撤销此改", 4: "保留修订"})
    latest = snapshot(
        {2: "原话！！", 3: "<ruby>词<rt>？！</rt></ruby>", 4: "保留修订", 5: "新句"}
    )
    assert list(audit.risks(initial, latest)) == [
        ((path, 1), "撤销此改"),
        ((path, 3), base[2]),
        ((path, 5), "未改"),
    ]
    assert not list(audit.risks(initial, initial))


def test_report_bookmarks_are_versioned_not_approvals(copy_repo, tmp_path):
    root, folder, audit = handoff(copy_repo, tmp_path)
    path = folder / "preview.md"
    before = rt.text(folder, "preview.md")
    n = len(before.splitlines())
    args = ("pages", folder, "preview")
    assert f"1:{n}" in rt.run(root, *args)
    token = rt.sha(before)
    rt.run(root, *args, "--read", token, "2:3", f"{n}:2", error="越界")
    assert f"1:{n}" in rt.run(root, *args)
    rt.run(root, *args, "--read", token, "2:3", "3:2")
    assert f"1:1 5:{n - 4}" in rt.run(root, *args)
    initial = rt.sha(rt.text(folder, "preview.json"))
    rt.run(root, "apply", folder, "--approve", initial, error="预查")
    deliver(root, folder, audit)
    rt.run(
        root,
        "check",
        folder,
        "--sheet",
        rt.sha(rt.text(folder, "edits.tsv")),
        "--set",
        "2",
        "new",
        "新译",
        "--preview",
        "--since",
        initial,
    )
    rt.run(root, *args, "--read", token, "1:1", error="指纹")
    assert f"1:{len(rt.text(folder, 'preview.md').splitlines())}" in rt.run(root, *args)
    assert "delta.md" in rt.run(root, "pages", folder, "delta")
    assert "report.md" in rt.run(root, "pages", folder, "audit")
    rt.write(path, before)
    rt.run(root, *args, error="漂移")


def test_second_pass_uses_first_not_last_delta_and_closes_once(
    copy_repo, tmp_path, monkeypatch
):
    root = copy_repo(build, tmp_path)
    folder, _ = prepare(root)
    rt.dump(folder / "read.json", rt.receipts(folder))
    rt.run(root, "collect", folder, folder / "read.json")
    rt.run(root, "pack", folder)
    packs = folder / "packs"
    rt.write(packs / "01/tips.tsv", TIPS + "01:4\t补正\t訂正\t另改\t订正\n")
    logs = [
        submit(root, folder, 1, ONE + "P@01:4\t上半\t前半\t前半\t改\n"),
        rt.run(root, "seal", folder, "1", "--peer"),
        submit(root, folder, 2, "P@01:6\t外段旧\t外段新\t外段\t补漏\n"),
    ]
    rt.dump(folder / "edit.json", receipts(packs, logs))
    rt.run(root, "join", folder, folder / "edit.json")
    audit = folder / "audit"
    rt.write(
        audit / "01.tsv",
        rt.text(audit, "01.tsv") + "S1_01-01:6\t外段新\t外段\t核对\t修改后\n",
    )
    deliver(root, folder, audit)
    token = rt.sha(rt.text(audit, "accepted.json"))
    orig = rt.sha(rt.text(folder, "preview.json"))
    rt.run(
        root, "preview", folder, "--since", orig, "--audit", token, "--take", "V01:2"
    )
    previous = rt.sha(rt.text(folder, "preview.json"))
    f = folder / "edits.tsv"
    rt.write(f, rt.text(folder, "edits.tsv") + "P@S1_02\t另卷\t他卷\t誤字\t扩查\n")
    rt.run(root, "preview", folder, "--since", previous)
    current = rt.sha(rt.text(folder, "preview.json"))
    args = ("apply", folder, "--approve", current, "--audit", token)
    rt.run(root, *args, error="recheck")
    start = ("recheck", folder, "--start", current)
    rt.run(root, "recheck", folder, "--start", previous, error="指纹")
    rt.run(root, *start)
    sub = folder / "recheck"
    material = rt.text(sub, "01.md")
    wave = rt.run(root, "tasks", folder, "recheck")
    frozen = json.loads(rt.text(sub, "plan.json"))["tasks"]
    assert json.loads(wave) == {"tasks": frozen}
    assert "output_schema" in frozen[0]
    assert "* S1_01-01:6\t" in material and "* S1_02-01:2\t" in material
    assert "* S1_01-01:2\t" not in material and "* S1_02-01:3\t" not in material
    rt.write(
        sub / "01.tsv", rt.text(sub, "01.tsv") + "S1_02-01:2\t他卷\t誤字\t措辞待核\n"
    )
    rt.run(root, *start)
    assert "措辞待核" in rt.text(sub, "01.tsv")
    rt.run(root, "preview", folder, error="未收齐")
    (rec,) = receipts(
        sub, [rt.run(root, "recheck", folder, "--seal", "1")], ["增量终审"]
    )
    path = folder / "late.json"
    for bad, error in [
        ({"id": "auditor"}, "重复"),
        ({"id": "reviewer2", "reads": {}}, "阅读覆盖"),
    ]:
        rt.dump(path, [dict(rec, **bad)])
        rt.run(root, "recheck", folder, path, error=error)
    rt.dump(path, [dict(rec, id="reviewer2", model="extra-model")])
    rt.run(root, "recheck", folder, path)
    late = rt.sha(rt.text(sub, "accepted.json"))
    rt.run(root, *args, error="recheck")
    rt.run(root, *args, "--recheck", late, error="R01:2")
    assert "R01:2" in rt.run(root, "lookup", folder, "--scan", "recheck", "措辞")
    assert "report.md" in rt.run(root, "pages", folder, "recheck")
    assert "措辞待核" in rt.run(root, "lookup", folder, "--at", "S1_02-01:2")
    # 即使同步重算报告和收件指纹，不能从汇总中删去交件原有的异议。
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    module = import_module("agent_proofread.audit")
    ledger = sub / "accepted.json"
    report = sub / "report.md"
    saved = ledger.read_bytes(), report.read_bytes()
    raw = module.encode(json.loads(saved[0]) | {"issues": []})
    ledger.write_bytes(raw)
    report.write_bytes(module.render(current, module.sha(raw), [], stage="recheck"))
    rt.run(root, "pages", folder, "recheck", error="与交件不符")
    ledger.write_bytes(saved[0])
    report.write_bytes(saved[1])
    rt.write(f, rt.text(folder, "edits.tsv").replace("他卷", "别卷"))
    rt.run(root, "preview", folder, "--since", current)
    approved = rt.sha(rt.text(folder, "preview.json"))
    rt.run(root, "recheck", folder, "--start", approved, error="已")
    rt.run(
        root,
        "apply",
        folder,
        "--approve",
        approved,
        "--audit",
        token,
        "--recheck",
        late,
    )
    stats = json.loads(rt.run(root, "stats", folder))["artifact"]
    assert stats["editors"][-1]["id"] == "reviewer2"
    assert stats["handoff_hits"] == {"主编": 3, "包外补漏": 1, "增量复核": 1}
    assert stats["final_hits"] == {"首稿沿用": 4, "预查选稿": 1, "主审另拟": 1}
    assert stats["revision_lines"] == {"新增": 1, "改写": 1, "撤销": 0}
    # 增审只计实际派发且与终稿逐字相同的位置；送审后另改的附带卷不计。
    assert stats["review_lines"]["本卷"]["增审同文"] == 1
    assert stats["review_lines"]["附带"]["其余"] == 1
    assert stats["review_lines"]["附带"]["增审同文"] == 0
    assert stats["added_off_packet"]["附带"] == 1  # 首版未涉及该卷，增审才纳入
    for scope in ("本卷", "附带"):
        assert sum(stats["review_lines"][scope].values()) == sum(
            stats["lines"][scope].values()
        )
    assert "初读 1" not in json.dumps(stats, ensure_ascii=False)
    assert "extra-model" in rt.run(root, "finish", folder, "--model", "chief")
    rt.write(sub / "01.tsv", "tamper")
    for action in [("stats", folder), ("finish", folder, "--model", "chief")]:
        rt.run(root, *action, error="漂移")


def test_attribution_distinguishes_same_line_and_reworked_draft(monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    reports = import_module("agent_proofread.reports")

    def snap(span, new):
        return {
            "rows": [{"path": "a", "line": 1, "after": "相同终态"}],
            "hits": [{"path": "a", "line": 1, "rule": 1, "y_span": span}],
            "rules": [{"section": "a", "old": "甲", "new": new}],
        }

    first = snap([0, 1], "乙") | {"handoff_hits": {"主编": 1}}
    last = snap([1, 2], "乙") | {"selected": ["V01:2"]}
    issues = [
        {
            "id": "V01:2",
            "path": "a",
            "line": 1,
            "edit": {"section": "a", "old": "甲", "new": "丙"},
        }
    ]
    assert reports.revision_stats(first, last, issues)["final_hits"] == {"主审另拟": 1}
    with pytest.raises(ValueError, match="选稿"):
        reports.revision_stats(first, last, [])
