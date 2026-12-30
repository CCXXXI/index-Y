"""编辑包只分派审读权，按批次交回，一次性转回整卷终审。"""

import json
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from types import SimpleNamespace

import pytest
import test_proof_round as rt


@pytest.fixture
def packets(copy_repo, tmp_path):
    return make_packets(copy_repo, tmp_path)


def make_packets(copy_repo, tmp_path, *options):
    root = copy_repo(rt.build_repo, tmp_path)
    second = "S1_01-02_Test.xhtml"
    third = "S1_01-03_Test.xhtml"
    for base in (root / "index-X", root):
        opf = base / "EPUB" / rt.VOL / "OEBPS/book.opf"
        book = opf.read_text(encoding="utf8")
        for key, file, line in [("b2", second, "错字再错字"), ("b3", third, "走！")]:
            book = book.replace(
                "</manifest>",
                f'<item id="{key}" href="Text/{file}" media-type="application/xhtml+xml"/></manifest>',
            ).replace("</spine>", f'<itemref idref="{key}"/></spine>')
            rt.write(
                opf.parent / "Text" / file,
                f'<html xmlns="http://www.w3.org/1999/xhtml"><body>\n<p>{line}</p>\n</body></html>\n',
            )
        rt.write(opf, book)
        rt.git(base, "add", "-A")
        rt.git(base, "commit", "-qm", "more chapters")
    jp = root.parent / "index-jp"
    aligned = jp / ".cache/bw_aligned"
    manifest = json.loads(rt.text(aligned, "manifest.json"))
    manifest[rt.CODE]["units"] = 3
    rt.dump(aligned / "manifest.json", manifest)
    rt.write(jp / rt.VOL / "text/page.xhtml", "誤字共有行け!!")
    rt.write(aligned / "S1_01/S1_01-02.xhtml", "\n誤字\n\n")
    rt.write(aligned / "S1_01/S1_01-03.xhtml", "\n行け!!\n\n")
    rt.run(root, "prepare", rt.CODE, "--manual", "--target-chars", "12")
    [folder] = (root / ".triage/agent_proofread").iterdir()
    a, b = rt.receipts(folder)
    b["result"]["findings"] = [dict(a["result"]["findings"][0], file=second)]
    rt.dump(folder / "wave.json", [b, a])
    rt.run(root, "collect", folder, folder / "wave.json")
    parts = json.loads(rt.text(folder, "review.json"))["batches"]
    assert [list(part["items"]) for part in parts] == [["1"], ["2"], []]
    assert "!S1_01-03:2" in rt.text(folder, "review.md")
    rt.run(root, "pack", folder, *options)
    packs = folder / "packs"
    for i in (1, 2, 3):
        part = packs / f"{i:02}"
        assert rt.text(part, "edits.tsv") == rt.SHEET
        for start, count in parts[i - 1]["pages"]:
            assert "\n".join(
                rt.text(folder, "review.md").splitlines()[start - 1 : start - 1 + count]
            ) in rt.text(part, "review.md")
    return root, folder, packs


ONE = "1\t=\t正字\t=\t改错\n"
TWO = "2\t错字\t正字\t誤字\t改错\n"


def submit(root, folder, number, rows, *, error=None):
    part = folder / "packs" / f"{number:02}"
    rt.write(part / "edits.tsv", rt.SHEET + rows)
    return rt.run(root, "seal", folder, str(number), error=error)


@pytest.mark.wsl_fast
def test_packs_merge_sources_and_require_empty_packet(packets):
    root, folder, packs = packets
    rt.run(root, "lookup", folder, "--scan", "sheet", ".", error="尚未归并")
    rt.run(root, "lookup", folder, "--rows", "2", error="尚未归并")
    with ThreadPoolExecutor(max_workers=2) as workers:
        second = workers.submit(submit, root, folder, 2, TWO)
        first = workers.submit(
            submit, root, folder, 1, ONE + "P@_common\t共用\t共通\t共有\t术语\n"
        )
        first.result()
        second.result()
    rt.run(root, "pack", folder)
    assert rt.text(packs / "02", "edits.tsv") == rt.SHEET + TWO
    rt.run(root, "join", folder, error="未交回")
    assert not (folder / "edits.tsv").exists()
    assert not (folder / "progress.json").exists()
    submit(root, folder, 3, "!S1_01-03:2\n")
    result = rt.run(root, "join", folder)
    assert "编辑表：--sheet " in result
    doc = json.loads(rt.text(folder, "preview.json"))
    assert doc["accepted"] == 2 and not doc["rejected"]
    assert len(doc["hits"]) == 7
    assert [r["old"] for r in doc["rules"] if r["section"] == rt.CODE] == [
        "错字",
        "<p>走！</p>",
    ]
    assert next(r["origin"] for r in doc["rules"] if r["old"] == "错字") == ["1", "2"]
    assert {tuple(h["reported"]) for h in doc["hits"]} == {(), (1,), (2,)}
    assert json.loads(rt.text(folder, "progress.json"))["done"] == [1, 2, 3]
    assert json.loads(rt.text(folder, "joined.json"))["lines"]["2"] == ["01:2", "02:2"]
    assert not rt.git(root, "status", "--porcelain")
    token = rt.sha(rt.text(folder, "preview.json"))
    rt.run(root, "join", folder, error="已归并")
    rt.run(root, "preview", folder)
    assert rt.sha(rt.text(folder, "preview.json")) == token
    rt.run(root, "apply", folder, "--approve", token)
    assert "正字再正字" in rt.text(
        root / "EPUB" / rt.VOL / "OEBPS/Text", "S1_01-02_Test.xhtml"
    )
    spec = json.loads(rt.run(root, "stats", folder))
    assert spec["milestones"] == ["collect", "join", "apply", "commit"]
    assert spec["artifact"]["packages"] == 3
    assert {"pack", "seal", "join"} <= spec["actions"].keys()
    assert {"seal", "join"} <= set(spec["wait"]["groups"]["validation"])
    assert "packs/*/edits.tsv" in spec["edits"]


@pytest.mark.wsl_fast
def test_packs_reject_wrong_owner_pending_drift_and_mixed_modes(packets):
    root, folder, packs = packets
    rt.run(root, "check", folder, "--done", "1", error="编辑包")
    rt.run(root, "preview", folder, error="编辑包")
    submit(root, folder, 1, TWO, error="归属")
    submit(root, folder, 1, "", error="归属")
    submit(root, folder, 1, ONE + "?01:2\t再查\n", error="待查")
    submit(root, folder, 1, ONE)
    submit(root, folder, 2, "-2\t其他问题，不采\n")
    submit(root, folder, 3, "")
    rt.write(packs / "01/edits.tsv", rt.SHEET + ONE.replace("正字", "另字"))
    rt.run(root, "join", folder, error="漂移")
    submit(root, folder, 1, ONE)
    rt.write(packs / "02/review.md", "异批材料")
    rt.run(root, "join", folder, error="漂移")
    assert not (folder / "edits.tsv").exists()
    assert not (folder / "preview.json").exists()


@pytest.mark.wsl_fast
def test_packs_arbitrate_and_reseal_without_partial_state(packets):
    root, folder, packs = packets
    submit(root, folder, 1, ONE)
    submit(root, folder, 2, TWO.replace("正字", "异字"))
    submit(root, folder, 3, "")
    baseline = rt.text(folder, "decisions.json")
    for problem, edits in [
        ("同键", None),
        ("同键", TWO.replace("改错", "其他理由")),
        ("交叠", TWO.replace("错字\t", "错字再\t")),
        ("交叠", "-2\t保留\nP@_common\t错字再\t订正\t誤字\t扩大\n"),
    ]:
        if edits is not None:
            submit(root, folder, 2, edits)
        rt.run(root, "join", folder, error=problem)
        report = rt.text(packs, "conflicts.json")
        assert "01:2" in report and ("02:2" in report or "02:3" in report)
        assert not any(
            (folder / name).exists()
            for name in ["edits.tsv", "progress.json", "joined.json", "preview.json"]
        )
        assert rt.text(folder, "decisions.json") == baseline
    submit(root, folder, 2, TWO)
    rt.run(root, "join", folder)
    assert not (packs / "conflicts.json").exists()
    assert json.loads(rt.text(folder, "preview.json"))["accepted"] == 2


@pytest.mark.wsl_fast
def test_local_check_and_cross_packet_page_override(packets):
    root, folder, packs = packets
    error = submit(
        root, folder, 1, "-1\t不采\nP\t错字\t正字\t无依据\t误引\n", error="日文依据"
    )
    assert "edits.tsv:3" in error
    submit(root, folder, 1, "1\t错字\t正字\t无依据\t误引\n", error="日文依据")
    assert not (packs / "01/sealed.json").exists()
    submit(root, folder, 1, ONE)
    submit(root, folder, 2, TWO)
    # 包三没有改写这一行，不能用另一包的定位放宽同行核验。
    meta = json.loads(rt.text(packs / "03", "decisions.json"))
    meta["locate"] = {rt.FILE + ":2": "text/page.xhtml"}
    rt.dump(packs / "03/decisions.json", meta)
    submit(root, folder, 3, "")
    rt.run(root, "join", folder, error="定位归属")
    assert not (folder / "edits.tsv").exists()


@pytest.mark.wsl_fast
def test_no_borrowed_prefill_or_duplicate_control(packets):
    root, folder, packs = packets
    submit(root, folder, 1, ONE + "!S1_01-03:2\n", error="预填不属于")
    rt.write(
        packs / "02/decisions.json", '{"accept":[],"reject":{},"bounds":{},"bounds":{}}'
    )
    submit(root, folder, 2, TWO, error="重复裁决键")
    (packs / "04").mkdir()
    rt.run(root, "pack", folder, error="漂移")


@pytest.mark.wsl_fast
def test_neighbor_dependency_precedes_edit_and_cycle_stops(packets):
    root, folder, packs = packets
    # 先改第 3 行会让第 2 行的跨段前瞻失配；X 实际落点互不交叠。
    guard = r"旧字(?=</p>\n<p>共用)"
    neighbor = r"(?<=旧字</p>\n<p>)共用"
    meta1 = json.loads(rt.text(packs / "01", "decisions.json"))
    meta2 = json.loads(rt.text(packs / "02", "decisions.json"))
    meta1["bounds"] = {neighbor: "共用"}
    meta2["bounds"] = {guard: "旧字"}
    rt.dump(packs / "01/decisions.json", meta1)
    rt.dump(packs / "02/decisions.json", meta2)
    submit(root, folder, 1, "-1\t留\n" + f"P\t{neighbor}\t共享\t共有\t改\n")
    submit(root, folder, 2, "-2\t留\n" + f"P\t{guard}\t新字\t誤字\t改\n")
    submit(root, folder, 3, "")
    rt.run(root, "join", folder, error="顺序")
    assert not (folder / "preview.json").exists()
    diag = rt.text(packs, "conflicts.json")
    assert "01:3" in diag and "02:3" in diag
    # 后瞻只要求前一段的其他文字，解除反向依赖。
    neighbor = r"(?<=错字错字..</p>\n<p>)共用"
    meta1["bounds"] = {neighbor: "共用"}
    rt.dump(packs / "01/decisions.json", meta1)
    submit(root, folder, 1, "-1\t留\n" + f"P\t{neighbor}\t共享\t共有\t改\n")
    rt.run(root, "join", folder)
    result = json.loads(rt.text(folder, "preview.json"))
    assert result["rules"][0]["old"] == guard
    assert [r["after"] for r in result["rows"]] == [
        "<p>开头错字错字新字</p>",
        "<p>共享</p>",
    ]
    assert json.loads(rt.text(folder, "joined.json"))["dependencies"]


@pytest.fixture
def api(monkeypatch):
    monkeypatch.syspath_prepend(str(rt.ROOT / "scripts"))
    return import_module("agent_proofread.packs")


def test_partition_rejects_duplicate_id_and_page_hole(api):
    parts = [
        {"file": "f", "items": {"1": {}}, "shown": {}, "pages": [[n, 1]]}
        for n in (1, 2)
    ]
    state = SimpleNamespace(report=b"a\nb", digest="d", batches=parts)
    with pytest.raises(ValueError, match="归属"):
        api.partition(state, [{"file": "f"}, {"file": "f"}])
    parts[1]["items"] = {"2": {}}
    parts[1]["pages"] = [[3, 1]]
    with pytest.raises(ValueError, match="页段"):
        api.partition(state, [{"file": "f"}, {"file": "f"}])


@pytest.mark.parametrize("ordered", [True, False])
def test_replay_matches_removals_per_section_not_packet_order(tmp_path, ordered):
    compare = import_module("replay_proof_packs").compare
    original = {
        "rules": [{"old": "甲"}, {"old": "乙"}],
        "hits": [{"rule": 1, "line": 2}],
        "files": {},
        "replace": {"S1_01": ["甲", "乙"], "S1_02": ["丙"]},
    }
    path = tmp_path / "preview.json"
    reversed_keys = {"S1_01": ["乙", "甲"], "S1_02": ["丙"]}
    rt.dump(path, dict(original, replace=reversed_keys))
    compare(original, tmp_path, ordered=ordered)
    for change in (
        {"replace": {"S1_01": ["甲"], "S1_02": ["丙"]}},
        {"replace": {"S1_01": ["甲", "乙", "甲"], "S1_02": ["丙"]}},
        {"replace": {"S1_01": ["甲"], "S1_02": ["乙", "丙"]}},
        {"rules": original["rules"][::-1]},
    ):
        rt.dump(path, {**original, **change})
        with pytest.raises(AssertionError):
            compare(original, tmp_path, ordered=ordered)


def test_rollback_after_promotion_failure(api, tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir()
    rt.write(tmp_path / "decisions.json", "old")
    for file in (
        "edits.tsv",
        "decisions.json",
        "progress.json",
        "preview.md",
        "preview.json",
        "joined.json",
    ):
        rt.write(stage / file, "new")
    (stage / "previews").mkdir()
    replace = api.os.replace

    def failing(src, dst):
        if dst == tmp_path / "preview.json":
            raise OSError("injected")
        return replace(src, dst)

    monkeypatch.setattr(api.os, "replace", failing)
    with pytest.raises(OSError, match="injected"):
        api.install(tmp_path, stage)
    assert {p.name for p in tmp_path.iterdir()} == {"stage", "decisions.json"}
    assert rt.text(tmp_path, "decisions.json") == "old"
