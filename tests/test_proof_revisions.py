"""在同一写前 Y 上核对多版修订：撤回不能消失，未变证据不再重复。"""

import json
from importlib import import_module
from types import SimpleNamespace

import jsonschema
import pytest
import test_proof_round as rt
from test_proof_packs import make_packets


@pytest.fixture
def reports(monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    return import_module("agent_proofread.reports")


PATH = f"{rt.VOL}/OEBPS/Text/{rt.FILE}"


def snapshot(*changes):
    """每项为（物理行，旧 Y，按基线坐标列出的多处改动）。"""
    rows, rules, hits = [], [], []
    for n, before, edits in changes:
        after = before
        for a, b, new in reversed(edits):
            after = after[:a] + new + after[b:]
            rules.append(
                {
                    "old": before[a:b],
                    "new": new,
                    "note": "原文「同文」；据上下文",
                    "section": rt.CODE,
                    "origin": ["P"],
                }
            )
            hits.append(
                {
                    "path": PATH,
                    "line": n,
                    "rule": len(rules),
                    "offset": a,
                    "y_span": [a, b],
                    "reported": [],
                }
            )
        rows.append(
            {
                "path": PATH,
                "line": n,
                "before": before,
                "after": after,
                "x": before,
                "jp": "同文",
            }
        )
    return {"rows": rows, "hits": hits, "rules": rules, "locate": {}}


def test_lost_hit_survives_fresh_preview_until_explicit_resolution(copy_repo, tmp_path):
    root = copy_repo(rt.build_repo, tmp_path)
    folder = rt.collect_wave(root)
    main = folder / "candidates/S1_01.tsv"
    original = rt.text(folder, "candidates/S1_01.tsv")
    rt.run(root, "preview", folder)
    start = rt.sha(rt.text(folder, "preview.json"))
    # 只留下第二处，行仍有修改、同词仍在，且原有初读指控仍获采纳。
    rt.write(main, rt.HEADER + "错字旧字\t正字旧词\t原文「誤字」；仅改后处\n")
    log = rt.run(root, "preview", folder, "--since", start)
    assert "撤销 0" in rt.text(folder, "delta.md")
    for text in (log, rt.text(folder, "preview.md"), rt.text(folder, "delta.md")):
        assert "W1" in text and "S1_01-01:2" in text and "错字→正字" in text
    prior = rt.sha(rt.text(folder, "preview.json"))
    rt.run(root, "preview", folder, "--since", prior)
    assert "W1" in rt.text(folder, "delta.md")
    rt.run(root, "preview", folder)
    token = rt.sha(rt.text(folder, "preview.json"))
    rt.run(root, "apply", folder, "--approve", token, error="W1")
    assert not (folder / "applied.json").exists() and not rt.git(
        root, "status", "--porcelain"
    )
    rt.write(main, original)
    rt.run(root, "preview", folder, "--since", token)
    assert "W1" not in rt.text(folder, "preview.md")
    rt.run(root, "apply", folder, "--approve", rt.sha(rt.text(folder, "preview.json")))


def test_withdrawal_requires_reason_even_when_delta_skips_a_version(
    copy_repo, tmp_path
):
    root = copy_repo(rt.build_repo, tmp_path)
    folder = rt.collect_wave(root)
    extra = folder / "candidates/S1_02.tsv"
    rt.run(root, "preview", folder)
    first = rt.sha(rt.text(folder, "preview.json"))
    rt.write(extra, rt.HEADER + "另卷\t他卷\t原文「誤字」；独立修订\n")
    rt.run(root, "preview", folder, "--since", first)
    extra.unlink()
    rt.run(root, "preview", folder, "--since", first)
    token = rt.sha(rt.text(folder, "preview.json"))
    args = ("apply", folder, "--approve", token)
    assert "S1_02-01:2" in rt.text(folder, "delta.md")
    rt.run(root, *args, error="W1")
    rt.run(root, *args, "--retain", "W1", " ", error="W1")
    rt.run(root, *args, "--retain", "W1", "本处保留另卷")
    rec = json.loads(rt.text(folder, "applied.json"))
    assert rec["retain"] == {"W1": "本处保留另卷"}
    rt.dump(folder / "applied.json", {"approval": token})
    rt.run(root, "finish", folder, "--model", "chief", error="W1")


def test_replacement_and_repackaging_are_not_automatic_withdrawals(reports):
    before = "甲看板乙看板丙"
    a = snapshot((2, before, [(1, 3, "标牌"), (4, 6, "标牌")]))
    merged = snapshot((2, before, [(0, 7, "新甲标牌乙招牌丙")]))
    assert not reports.withdrawals(a, merged)
    b = snapshot((2, before, [(0, 7, "新甲看板乙招牌丁")]))
    lost = reports.withdrawals(a, b)
    assert len(lost) == 1 and lost[0]["span"] == [1, 3]
    assert not reports.withdrawals(b | {"withdrawals": lost}, merged)
    # 旧 Y 上一次插入、一次删除：改回前者不能掩盖后者，亦不按新串全行搜索。
    d = snapshot((2, "甲乙丙", [(0, 1, ""), (2, 2, "甲")]))
    for edits, span in [([(0, 1, "")], [2, 2]), ([(2, 2, "甲")], [0, 1])]:
        assert [
            t["span"] for t in reports.withdrawals(d, snapshot((2, "甲乙丙", edits)))
        ] == [span]


def test_disjoint_change_within_old_context_does_not_hide_withdrawal(reports):
    before = "禁止通行的看板。"
    old = snapshot((2, before, [(0, 7, "禁止通行的标牌")]))
    for edits in ([(0, 4, "不得通行")], [(0, 8, "不得通行的看板！")], [(7, 7, "旁")]):
        [lost] = reports.withdrawals(old, snapshot((2, before, edits)))
        assert lost["span"] == [0, 7] and lost["new"] == "禁止通行的标牌"
    narrower = snapshot((2, before, [(5, 7, "告示牌")]))
    assert not reports.withdrawals(old, narrower)
    # 原旧 Y 上的空区间是插入点；相邻的替换不会自动补回该插入。
    inserted = snapshot((2, before, [(5, 5, "新")]))
    [lost] = reports.withdrawals(inserted, narrower)
    assert lost["span"] == [5, 5]
    assert "Y6:5" not in next(reports.withdrawal_labels({"withdrawals": [lost]}))[1]


def test_wrapping_or_rewording_near_insertion_keeps_hit(reports):
    s = "甲的根与树。"
    quoted = snapshot((2, s, [(0, 4, "甲的『根』与")]))
    for edits in ([(0, 4, "甲的『根』与"), (4, 5, "叶")], [(0, 6, "甲的『根』与叶。")]):
        assert not reports.withdrawals(quoted, snapshot((2, s, edits)))
    old = snapshot((2, "国产的树", [(0, 4, "由国内培育的树")]))
    new = snapshot((2, "国产的树", [(0, 4, "国内生产的树")]))
    assert not reports.withdrawals(old, new)


def test_replay_locates_by_whole_file_match_not_isolated_lines(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    replay = import_module("replay_proof_packs")
    monkeypatch.setattr(replay.review, "X", tmp_path)
    rt.write(tmp_path / PATH, "前前\n旧\n后\n旧\n末\n")
    pages = {f"{rt.FILE}:2": "page-a", f"{rt.FILE}:4": "page-b"}
    # 同字分属不同断言，变长后顾须与生产引擎一致；合稿的每个来源都要有回查页。
    keys = {
        (rt.CODE, r"(?<=前+\n)旧(?=\n后)"): ["01", "02"],
        ("_common", r"旧(?=\n末)"): ["03"],
        ("S1_02", "旧"): ["04"],
    }
    aux = {name: {} for name in ("01", "02", "03", "04")}
    replay.assign_pages(pages, keys, aux)
    assert aux["01"] == aux["02"] == {"locate": {f"{rt.FILE}:2": "page-a"}}
    assert aux["03"] == {"locate": {f"{rt.FILE}:4": "page-b"}}
    assert not aux["04"]


def fixtures():
    lines = ["一", "看板", "三", "看板", "五", "六", "七", "八", "九"]
    sources = SimpleNamespace(lines=lambda path: (lines, lines, ["同文"] * len(lines)))
    return sources, [
        (n, lines[n - 1], [(0, len(lines[n - 1]), new)])
        for n, new in [(2, "标牌"), (4, "招牌"), (8, "末行")]
    ]


def test_hint_delta_reuses_only_identical_groups_and_context(reports):
    sources, changes = fixtures()
    a = snapshot(*changes)
    b = snapshot(*changes[:2], (8, "八", [(0, 1, "别处")]))
    # 独立组的展示不因远处修改而整份重发；同原文组的成员变了仍须交回。
    old = reports.consistency(a)
    assert "同旧译「看板」" in old
    diff = reports.consistency(b, previous=a, sources=sources)
    assert "同旧译「看板」" not in diff and "同原文" in diff and "别处" in diff
    assert "同旧译「看板」" in reports.consistency(b)
    for variant in (
        snapshot(*changes, (3, "三", [(0, 1, "新邻文")])),
        snapshot(*changes),
    ):
        if len(variant["rows"]) == len(a["rows"]):
            variant["rules"][0]["note"] += "新理由"
        assert "同旧译「看板」" in reports.consistency(
            variant, previous=a, sources=sources
        )
    resolved = snapshot(changes[0], (4, "看板", [(0, 2, "标牌")]), changes[2])
    diff = reports.consistency(resolved, previous=a, sources=sources)
    assert "失效" in diff and "同旧译「看板」" in diff
    same = reports.consistency(a, previous=a, sources=sources)
    assert "同旧译「看板」" not in same and "复用" in same


def test_delta_groups_only_shared_reason_changes(reports):
    src, edits = fixtures()
    a = snapshot(edits[0], (4, "看板", [(0, 2, "标牌")]))
    for hit in a["hits"]:
        hit["rule"] = 1
    a["rules"].pop()
    b = json.loads(json.dumps(a))
    refs = {(rt.CODE, "看板"): "edits.tsv:9 示例"}
    b["rules"][0]["note"] = "原文「同文」；补充依据"

    def delta():
        return reports.delta(
            a, reports.locations(b), src, "a" * 64, "标题", refs, b
        ).decode()

    text = delta()
    assert text.count("补充依据") == text.count("据上下文") == 1
    assert all(ref in text for ref in ("S1_01-01:2", "S1_01-01:4", "edits.tsv:9"))
    assert "邻 L" not in text
    b["rules"][0]["note"] = "原文「同」；换引文"
    assert delta().count("换引文") == 2 and "JP 同文" in delta()
    b["rules"][0]["note"] = "原文「同文」；补充依据"
    b["rows"].extend(snapshot((3, "三", [(0, 1, "新邻文")]))["rows"])
    assert "新邻文" in delta() and delta().count("补充依据") == 2


def test_scope_can_show_collateral_once_without_claiming(copy_repo, tmp_path):
    root = copy_repo(rt.build_repo, tmp_path)
    folder = rt.collect_wave(root)
    query = ("lookup", folder, "--scope", "共用", "共有", "--scope", "另卷", "--full")
    assert "# 基线对照" not in rt.run(root, *query)
    out = rt.run(root, *query, "--outside")
    assert "共用：X 2 处" in out
    assert out.count("S1_02-01:3 Y <p>共用</p>") == 1
    assert out.count("S1_02-01:2 Y <p>另卷</p>") == 1
    assert "S1_01-01:2 X" not in out and "S1_01-01:3 Y" not in out
    assert not (folder / "packs").exists()
    rt.run(root, "lookup", folder, "--outside", error="须与 --scope")
    rt.run(root, "preview", folder)
    args = ("lookup", folder, "--consistency")
    assert "无跨包一致性疑点" in rt.run(root, *args)
    rt.write(folder / "preview.md", "已改")
    rt.run(root, *args, error="报告变化")


def test_wave_selects_original_slots_and_checks_seal_contract(copy_repo, tmp_path):
    root, folder, packs = make_packets(
        copy_repo, tmp_path, "--routes", "editor", "deep"
    )
    plan = json.loads(rt.text(packs, "plan.json"))
    args = ("tasks", folder, "packs")
    wave = rt.run(root, *args, "--slots", "5", "2", "1")
    batch = json.loads(wave)
    assert batch == {"tasks": [plan["tasks"][i] for i in (0, 1, 4)]}
    assert "本包角色：深编" in rt.text(packs, "03/review.md")
    assert "本包角色：主编、增量复核" in rt.text(packs, "01/review.md")
    rest = rt.run(root, *args, "--exclude", "1", "2", "5", "--limit", "1")
    assert json.loads(rest) == {"tasks": plan["tasks"][2:3]}
    for task in plan["tasks"]:
        schema = task["output_schema"]
        jsonschema.validate({"seal": "a" * 64}, schema)
        for reply in ({"seal": "b" * 62}, {"seal": "G" * 64}, {}, {"seal": False}):
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(reply, schema)
    for flags in [
        ("--slots", "0"),
        ("--slots", "1", "1"),
        ("--exclude", "6"),
        ("--limit", "0"),
    ]:
        rt.run(root, *args, *flags, error="波次")
    assert not (packs / "received.json").exists()
    plan["tasks"][4]["goal"] = plan["tasks"][4]["goal"].replace("深编", "包外补漏")
    rt.dump(packs / "plan.json", plan)
    rt.run(root, *args, error="漂移")
