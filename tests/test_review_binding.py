"""从原文、差分到派发和聚合，直接走文件交接，不替换证据生成器。"""

import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REL = "【S1_01】一卷/OEBPS/Text/S1_01-01_a.xhtml"


def test_repeated_neighbors_keep_occurrence_ranges(review, monkeypatch):
    sr, _, triage, _, unit, _ = review
    tt = importlib.import_module("triage_text")
    old = "重复的旧译文内容在这里"
    new = "重复的新译文内容在这里"

    def chapter(lines):
        return "\n".join(f"<p>{text}</p>" for text in lines).encode()

    before = chapter([old, old, old, "对照", new])
    current = chapter([new, old, new, "对照", new])
    ranges = []
    changes = tt.block_changes(before, current, REL, ranges=ranges)
    assert changes == [(old, new), (old, new)]
    monkeypatch.setattr(tt, "STATE_DIR", str(triage))
    tt.export_materials({REL: changes}, [], {}, {REL: ranges})
    [b] = sr.pr.parse_blocks(str(triage))
    assert b["ranges"] == [[[1, 1], [1, 1]], [[3, 3], [3, 3]]]
    (triage.parent / "index-X/EPUB" / REL).write_bytes(current)
    unit.write_text("甲\n乙\n丙\n丁\n戊", encoding="utf-8")
    sources = sr.pr.bind_sources(str(triage.parent), [b])
    args = (str(triage.parent), *sources[:2])
    assert [r["line"] for r in sr.pr.locate_block(*args, b)] == [1, 3]
    assert (
        sr.pr.locate_block(*args, dict(b, new="", ranges=[[[1, 1], None]] * 2)) is None
    )
    del b["ranges"]
    assert sr.pr.locate_block(*args, b) is None


@pytest.fixture
def review(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.syspath_prepend(str(ROOT / "scripts/sync"))
    sr = importlib.import_module("sample_review")
    av = importlib.import_module("aggregate_verdicts")
    root = tmp_path / "repo"
    triage = root / ".triage"
    triage.mkdir(parents=True)
    for mod in (sr, sr.pr, av):
        monkeypatch.setattr(mod, "repo_root", lambda: str(root))
    monkeypatch.setattr(sys, "argv", ["review"])
    src = root / "index-X/EPUB" / REL
    src.parent.mkdir(parents=True)
    src.write_text("<p>这里是当前译文的句子</p>\n", encoding="utf-8")
    jp = tmp_path / "index-jp"
    page = jp / "【S1_01】一卷/text/page.html"
    unit = jp / ".cache/bw_aligned/S1_01/S1_01-01.xhtml"
    for path in (page, unit):
        path.parent.mkdir(parents=True)
        path.write_text("<p>对应原文</p>\n", encoding="utf-8")
    (unit.parent.parent / "manifest.json").write_text(
        '{"S1_01":{"status":"pass","units":1}}', encoding="utf-8"
    )

    def prepare(count=1):
        rows = [
            {
                "files": [REL],
                "id": i,
                "old": "这里是修改之前的句子",
                "new": "这里是当前译文的句子",
                "commits": ["abcdef12"],
                "annotations": [],
            }
            for i in range(count)
        ]
        (triage / "review_changes.json").write_text(json.dumps(rows), encoding="utf-8")
        assert sr.pr.main() == 0

    return sr, av, triage, page, unit, prepare


def answer(triage, n=0, i=0, *, kind="ok", key=None):
    chunk = json.loads((triage / f"review_chunks/task_{n:02d}.json").read_bytes())
    return (
        json.dumps(
            {
                "id": i,
                "verdict": kind,
                "cls": "semantic",
                "jp": "对应原文",
                "reason": "已核对",
                "task_key": key or chunk.get("task_key"),
            }
        )
        + "\n"
    )


def test_replan_cannot_cancel_escalation(review):
    sr, av, triage, _, _, prepare = review
    prepare(14)
    assert sr.plan() == 0
    plan = triage / "sample_plan.json"
    ids = json.loads(plan.read_bytes())["groups"][0]["sampled"]
    assert len(ids) == 4
    out = triage / "verdicts/task_00.jsonl"
    out.write_text(
        "".join(answer(triage, i=i, kind="suspect" if not i else "ok") for i in ids),
        encoding="utf-8",
    )
    assert sr.apply() == 0
    before = plan.read_bytes()
    assert len(json.loads(before)["upgraded"]) == 10
    assert sr.plan() != 0 and plan.read_bytes() == before
    assert sr.pr.main() != 0 and plan.read_bytes() == before
    out.write_text("".join(answer(triage, i=i) for i in ids), encoding="utf-8")
    assert sr.apply() == 0 and not (triage / "verdicts/auto_sample.jsonl").exists()
    assert av.main() != 0
    (triage / "verdicts/task_01.jsonl").write_text(
        "".join(answer(triage, 1, i) for i in range(14) if i not in ids),
        encoding="utf-8",
    )
    assert sr.apply() == av.main() == 0


@pytest.mark.parametrize("change", ["both", "page", "snapshot"])
def test_aggregate_checks_live_source_and_snapshot(review, change, monkeypatch):
    sr, av, triage, page, unit, prepare = review
    prepare()
    output = triage / "verdicts/task_00.jsonl"
    output.write_text(answer(triage), encoding="utf-8")
    assert av.main() == 0
    if change == "snapshot":
        (triage / "jp_text/S1_01.txt").write_text(
            "对应原文与多余证据", encoding="utf-8"
        )
    else:
        page.write_text("新原文", encoding="utf-8")
        if change == "both":
            unit.write_text("新原文", encoding="utf-8")
    assert av.main() == 1
    if change != "snapshot":
        for _ in range(2):
            monkeypatch.setattr(sys, "argv", ["prepare_review", "--pending"])
            assert sr.pr.main() == 1
            monkeypatch.setattr(sys, "argv", ["aggregate_verdicts"])
            assert av.main() == 1
    assert output.exists()


def test_repair_prompt_and_dynamic_location(review):
    sr, _, triage, page, unit, prepare = review
    prepare()
    assert sr.plan() == 0
    prompt = triage / "review_prompts/task_00.md"
    chunk = triage / "review_chunks/task_00.json"
    assert json.loads(chunk.read_bytes())["blocks"][0]["jp_loc"][0]["jp"] == "对应原文"
    for p in (page, unit):
        p.write_text("新原文", encoding="utf-8")
    assert sr.apply() == 0
    assert json.loads(chunk.read_bytes())["blocks"][0]["jp_loc"][0]["jp"] == "新原文"
    expected = prompt.read_bytes()
    prompt.write_bytes(b"partial")
    assert sr.apply() == 0 and prompt.read_bytes() == expected
    prompt.unlink()
    prompt.parent.rmdir()
    assert sr.apply() == 0 and prompt.read_bytes() == expected


def test_cold_cache_quote_needs_current_pages(review):
    _, av, triage, page, _, prepare = review
    page.write_text("实际分页已经替换", encoding="utf-8")
    prepare()
    output = triage / "verdicts/task_00.jsonl"
    output.write_text(answer(triage), encoding="utf-8")
    assert av.main() == 1


def test_verdict_bound_to_dispatch_and_content(review, monkeypatch):
    sr, av, triage, _, _, prepare = review
    monkeypatch.setattr(sr.pr, "CHUNK", 1)
    prepare(2)
    vd = triage / "verdicts"
    one = answer(triage, 0, 0)
    two = answer(triage, 1, 1)
    (vd / "task_01.jsonl").write_text(two, encoding="utf-8")
    for filename, line in [
        ("task_88.jsonl", one),
        ("task_00.jsonl", answer(triage, key="stale")),
        ("task_00.jsonl", answer(triage, 1, 0)),
    ]:
        path = vd / filename
        path.write_text(line, encoding="utf-8")
        assert av.main() == 1
        path.unlink()
    (vd / "task_01.jsonl").write_text(two + answer(triage, 1, 0), encoding="utf-8")
    assert av.main() == 1
    (vd / "task_01.jsonl").write_text(two, encoding="utf-8")
    (vd / "manual.jsonl").write_text(one, encoding="utf-8")
    assert av.main() == 0


def test_only_width_compatibility_is_automatic(review):
    sr, av, triage, _, _, _ = review
    rows = [
        {
            "id": i,
            "files": [REL],
            "old": old,
            "new": new,
            "commits": [],
            "annotations": [],
        }
        for i, (old, new) in enumerate([("＆", "&"), ("10²", "102"), ("①", "1")])
    ]
    (triage / "review_changes.json").write_text(json.dumps(rows), encoding="utf-8")
    assert sr.pr.main() == 0
    auto = triage / "verdicts/auto.jsonl"
    assert [json.loads(line)["id"] for line in auto.read_bytes().splitlines()] == [0]
    assert [
        b["id"]
        for b in json.loads((triage / "review_chunks/task_00.json").read_bytes())[
            "blocks"
        ]
    ] == [1, 2]
    row = json.loads(auto.read_bytes())
    auto.write_text(
        "".join(json.dumps(dict(row, id=i)) + "\n" for i in range(3)), encoding="utf-8"
    )
    assert av.main() == 1
