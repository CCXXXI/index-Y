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


@pytest.mark.wsl_fast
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


@pytest.mark.wsl_fast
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
    (vd / "task_00.jsonl").write_text(one, encoding="utf-8")
    (vd / "task_01.jsonl").write_text(two + answer(triage, 1, 0), encoding="utf-8")
    assert av.main() == 1
    (vd / "task_00.jsonl").unlink()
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


def triage_files(triage):
    return {
        str(p.relative_to(triage)): p.read_bytes()
        for p in triage.rglob("*")
        if p.is_file()
    }


def run_argv(fn, *argv):
    old = sys.argv
    sys.argv = [old[0], *argv]
    try:
        return fn()
    finally:
        sys.argv = old


@pytest.mark.parametrize("late_first", [True, False])
@pytest.mark.parametrize("completion", ["task", "manual"])
def test_pending_reassignment_ignores_old_task_late_results(
    review, monkeypatch, late_first, completion
):
    sr, av, triage, _, unit, prepare = review
    prepare(14)
    key0 = json.loads((triage / "review_chunks/task_00.json").read_bytes())["task_key"]
    (triage / "verdicts/task_00.jsonl").write_text(
        answer(triage, 0, 0), encoding="utf-8"
    )
    unit.write_text("<p>对应原文</p>\n<p>新增对齐上下文</p>\n", encoding="utf-8")
    assert run_argv(sr.pr.main, "--pending") == 0
    task1 = json.loads((triage / "review_chunks/task_01.json").read_bytes())
    assert {b["id"] for b in task1["blocks"]} == set(range(1, 14))
    assert task1["task_key"] != key0

    def deliver_late():
        with (triage / "verdicts/task_00.jsonl").open("a", encoding="utf-8") as f:
            for i in range(1, 14):
                f.write(answer(triage, 0, i, key=key0))

    if late_first:
        deliver_late()
        assert run_argv(av.main) == 1
        blocks = sr.pr.current_blocks(str(triage))
        assert set(sr.pr.verdict_io.load_verdicts(str(triage), blocks)) == {0}

    if completion == "task":
        with (triage / "verdicts/task_01.jsonl").open("w", encoding="utf-8") as f:
            for i in range(1, 14):
                f.write(
                    answer(
                        triage,
                        1,
                        i,
                        kind="suspect" if i == 13 else "ok",
                    )
                )
    else:
        rows = [
            {
                "id": i,
                "verdict": "suspect" if i == 13 else "ok",
                "cls": "form",
                "jp": "",
                "reason": "手工补审",
            }
            for i in range(1, 14)
        ]
        (triage / "verdicts/manual.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8",
        )
    if not late_first:
        deliver_late()
    assert av.main() == 0
    suspect = json.loads((triage / "verdict_suspect.json").read_bytes())
    assert [item["id"] for item in suspect] == [13]


@pytest.mark.wsl_fast
def test_sampling_reassignment_late_old_results_cannot_fill_new_tasks(
    review, monkeypatch
):
    sr, av, triage, _, unit, prepare = review
    prepare(14)
    assert sr.plan() == 0
    chunk0 = json.loads((triage / "review_chunks/task_00.json").read_bytes())
    key0 = chunk0["task_key"]
    sampled = [b["id"] for b in chunk0["blocks"]]
    assert len(sampled) == 4
    (triage / "verdicts/task_00.jsonl").write_text(
        answer(triage, 0, sampled[0]), encoding="utf-8"
    )
    unit.write_text("<p>对应原文</p>\n<p>换源后的对齐上下文</p>\n", encoding="utf-8")
    assert sr.apply() == 0

    later_tasks = [
        json.loads(p.read_bytes())
        for p in sorted((triage / "review_chunks").glob("task_*.json"))
        if p.name != "task_00.json"
    ]
    moved = [
        i
        for t in later_tasks
        for b in t["blocks"]
        for i in [b["id"]]
        if i in sampled[1:]
    ]
    assert set(moved) == set(sampled[1:])

    with (triage / "verdicts/task_00.jsonl").open("a", encoding="utf-8") as f:
        for i in moved:
            f.write(answer(triage, 0, i, key=key0))

    assert sr.apply() == 0
    current = sr.pr.current_blocks(str(triage))
    got = sr.pr.verdict_io.load_verdicts(str(triage), current)
    assert got[sampled[0]]["source"] == "task_00.jsonl"
    assert not (set(moved) & set(got))
    assert av.main() == 1

    for p in sorted((triage / "review_chunks").glob("task_*.json")):
        if p.name == "task_00.json":
            continue
        task = json.loads(p.read_bytes())
        n = int(p.stem.split("_")[1])
        out = triage / f"verdicts/task_{n:02d}.jsonl"
        lines = [
            answer(triage, n, b["id"], key=task["task_key"])
            for b in task["blocks"]
            if b["id"] not in got
        ]
        if lines:
            out.write_text("".join(lines), encoding="utf-8")
    assert sr.apply() == 0
    assert av.main() == 0


@pytest.mark.parametrize("missing", ["txt", "aligned", "both"])
def test_pending_rebuilds_missing_snapshots_from_authoritative_pages(
    review, monkeypatch, missing
):
    sr, av, triage, _, _, prepare = review
    prepare(14)
    (triage / "verdicts/task_00.jsonl").write_text(
        answer(triage, 0, 0), encoding="utf-8"
    )
    txt_path = triage / "jp_text/S1_01.txt"
    aligned_path = triage / "jp_text/S1_01.aligned.txt"
    orig_txt, orig_aligned = txt_path.read_bytes(), aligned_path.read_bytes()

    if missing in ("txt", "both"):
        txt_path.unlink()
    if missing in ("aligned", "both"):
        aligned_path.unlink()
    assert run_argv(av.main) == 1

    for _ in range(2):
        assert run_argv(sr.pr.main, "--pending") == 0
        assert txt_path.read_bytes() == orig_txt
        assert aligned_path.read_bytes() == orig_aligned

    rows = [
        {"id": i, "verdict": "ok", "cls": "form", "jp": "", "reason": "补审"}
        for i in range(1, 14)
    ]
    (triage / "verdicts/manual.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )
    assert av.main() == 0


def test_pending_missing_snapshot_still_rejects_changed_original_without_writes(
    review, monkeypatch
):
    sr, av, triage, page, _, prepare = review
    prepare()
    (triage / "verdicts/task_00.jsonl").write_text(answer(triage), encoding="utf-8")
    (triage / "jp_text/S1_01.txt").unlink()
    page.write_text("<p>已经彻底替换的新原文内容</p>\n", encoding="utf-8")
    before = triage_files(triage)
    for _ in range(2):
        assert run_argv(sr.pr.main, "--pending") == 1
        assert run_argv(av.main) == 1
        assert triage_files(triage) == before


def test_reassignment_with_invalidated_quote_recovers_after_fresh_review(
    review, monkeypatch
):
    sr, av, triage, page, unit, prepare = review
    prepare(2)
    (triage / "verdicts/task_00.jsonl").write_text(
        answer(triage, 0, 0) + answer(triage, 0, 1), encoding="utf-8"
    )
    page.write_text("<p>完全不同的替换文本</p>\n", encoding="utf-8")
    unit.write_text("<p>完全不同的替换文本</p>\n", encoding="utf-8")
    before = triage_files(triage)
    assert run_argv(sr.pr.main, "--pending") == 1
    assert triage_files(triage) == before
    assert run_argv(av.main) == 1

    page.write_text("<p>新原文含对应原文片段</p>\n", encoding="utf-8")
    unit.write_text("<p>新原文含对应原文片段</p>\n", encoding="utf-8")
    assert run_argv(sr.pr.main, "--pending") == 0
    assert run_argv(av.main) == 0


def test_lost_plan_cannot_be_reset_by_full_review(review):
    sr, _, triage, _, _, prepare = review
    prepare(14)
    assert sr.plan() == 0
    path = triage / "sample_plan.json"
    plan = path.read_bytes()
    path.unlink()
    assert sr.pr.main() == 1
    assert run_argv(sr.pr.main, "--pending") == 1
    assert sr.apply() == 0
    assert path.read_bytes() == plan


def old_task_lines(triage, n, ids, key, kind="ok"):
    return "".join(answer(triage, n, i, key=key, kind=kind) for i in ids)


@pytest.mark.parametrize("late", ["none", "before", "after", "legacy"])
@pytest.mark.wsl_fast
def test_sampling_after_pending_never_revives_reassigned_answers(review, late):
    sr, av, triage, _, unit, prepare = review
    prepare(14)
    key0 = json.loads((triage / "dispatch/task_00.json").read_bytes())["task_key"]
    out0 = triage / "verdicts/task_00.jsonl"
    out0.write_text(answer(triage, 0, 0, key=key0), encoding="utf-8")
    unit.write_text("<p>对应原文</p>\n<p>换源后的对齐上下文</p>\n", encoding="utf-8")
    assert run_argv(sr.pr.main, "--pending") == 0
    assert not (triage / "verdicts/task_01.jsonl").exists()
    key1 = json.loads((triage / "dispatch/task_01.json").read_bytes())["task_key"]
    assert key1 != key0

    if late == "legacy":
        (triage / "task_owners.json").unlink()
    if late == "before":
        out0.write_text(old_task_lines(triage, 0, range(14), key0), encoding="utf-8")
        assert av.main() == 1
    before = out0.read_bytes()
    assert sr.plan() == 0
    assert out0.read_bytes() == before
    doc = json.loads((triage / "sample_plan.json").read_bytes())
    assert doc["prior"] == [0]
    (group,) = doc["groups"]
    sampled, deferred = group["sampled"], group["deferred"]
    assert 2 in deferred and len(deferred) == 9
    (current,) = doc["tasks"]
    ck = json.loads((triage / f"dispatch/task_{current:02d}.json").read_bytes())[
        "task_key"
    ]
    assert ck not in {key0, key1}
    out_cur = triage / f"verdicts/task_{current:02d}.jsonl"

    if late in ("after", "legacy"):
        out0.write_text(
            old_task_lines(triage, 0, [0, *deferred], key0), encoding="utf-8"
        )
    out_cur.write_text(
        "".join(
            answer(
                triage,
                current,
                i,
                key=ck,
                kind="suspect" if i == sampled[-1] else "ok",
            )
            for i in sampled
        ),
        encoding="utf-8",
    )
    esc_tasks = None
    for _ in range(2):
        assert sr.apply() == 0
        doc = json.loads((triage / "sample_plan.json").read_bytes())
        assert set(doc["upgraded"]) == set(deferred)
        assert doc["escalation_tasks"]
        if esc_tasks is None:
            esc_tasks = list(doc["escalation_tasks"])
        assert doc["escalation_tasks"] == esc_tasks
        assert av.main() == 1
        assert not (triage / "verdicts/auto_sample.jsonl").exists()

    blocks = sr.pr.current_blocks(str(triage))
    got = sr.pr.verdict_io.load_verdicts(str(triage), blocks)
    assert set(got) == {0, *sampled}
    assert got[0]["source"] == "task_00.jsonl"

    covered = set()
    for n in esc_tasks:
        chunk = json.loads((triage / f"review_chunks/task_{n:02d}.json").read_bytes())
        ids = [b["id"] for b in chunk["blocks"]]
        covered.update(ids)
        (triage / f"verdicts/task_{n:02d}.jsonl").write_text(
            old_task_lines(triage, n, ids, chunk["task_key"]), encoding="utf-8"
        )
    assert covered == set(deferred)
    assert sr.apply() == 0
    assert av.main() == 0
    suspect = json.loads((triage / "verdict_suspect.json").read_bytes())
    assert [item["id"] for item in suspect] == [sampled[-1]]


@pytest.mark.wsl_fast
def test_lost_latest_receipt_and_reused_number_late_keys_stay_stale(review):
    sr, av, triage, _, unit, prepare = review
    prepare(14)
    key0 = json.loads((triage / "dispatch/task_00.json").read_bytes())["task_key"]
    out0 = triage / "verdicts/task_00.jsonl"
    out0.write_text(answer(triage, 0, 0, key=key0), encoding="utf-8")
    unit.write_text("<p>对应原文</p>\n<p>丢回执前的对齐变化</p>\n", encoding="utf-8")
    assert run_argv(sr.pr.main, "--pending") == 0
    key1 = json.loads((triage / "dispatch/task_01.json").read_bytes())["task_key"]

    (triage / "dispatch/task_01.json").unlink()
    out0.write_text(old_task_lines(triage, 0, range(14), key0), encoding="utf-8")
    out1 = triage / "verdicts/task_01.jsonl"
    late1 = old_task_lines(triage, 1, range(1, 14), key1)
    out1.write_text(late1, encoding="utf-8")
    blocks = sr.pr.current_blocks(str(triage))
    assert set(sr.pr.verdict_io.load_verdicts(str(triage), blocks)) == {0}
    assert av.main() == 1

    out1.unlink()
    assert sr.plan() == 0
    doc = json.loads((triage / "sample_plan.json").read_bytes())
    (group,) = doc["groups"]
    sampled, deferred = group["sampled"], group["deferred"]
    (current,) = doc["tasks"]
    assert current == 1
    ck = json.loads((triage / f"dispatch/task_{current:02d}.json").read_bytes())[
        "task_key"
    ]
    target = triage / f"verdicts/task_{current:02d}.jsonl"
    target.write_text(
        late1
        + "".join(
            answer(
                triage,
                current,
                i,
                key=ck,
                kind="suspect" if i == sampled[-1] else "ok",
            )
            for i in sampled
        ),
        encoding="utf-8",
    )
    assert sr.apply() == 0
    assert not (triage / "verdicts/auto_sample.jsonl").exists()
    assert av.main() == 1
    doc = json.loads((triage / "sample_plan.json").read_bytes())
    assert set(doc["upgraded"]) == set(deferred)

    for n in doc["escalation_tasks"]:
        chunk = json.loads((triage / f"review_chunks/task_{n:02d}.json").read_bytes())
        (triage / f"verdicts/task_{n:02d}.jsonl").write_text(
            old_task_lines(
                triage, n, [b["id"] for b in chunk["blocks"]], chunk["task_key"]
            ),
            encoding="utf-8",
        )
    assert sr.apply() == 0
    assert av.main() == 0


@pytest.mark.wsl_fast
def test_broken_task_repair_and_manual_review_keep_ownership(review):
    sr, av, triage, _, _, prepare = review
    prepare(14)
    key0 = json.loads((triage / "dispatch/task_00.json").read_bytes())["task_key"]
    out0 = triage / "verdicts/task_00.jsonl"
    out0.write_text(answer(triage, 0, 0, key=key0), encoding="utf-8")
    assert sr.plan() == 0
    doc = json.loads((triage / "sample_plan.json").read_bytes())
    (group,) = doc["groups"]
    sampled, deferred = group["sampled"], group["deferred"]
    current = doc["tasks"][0]
    (triage / f"review_prompts/task_{current:02d}.md").unlink()
    (triage / f"dispatch/task_{current:02d}.json").unlink()
    with out0.open("a", encoding="utf-8") as f:
        f.write(old_task_lines(triage, 0, sampled, key0))

    for _ in range(2):
        assert sr.apply() == 0
        blocks = sr.pr.current_blocks(str(triage))
        assert set(sr.pr.verdict_io.load_verdicts(str(triage), blocks)) == {0}

    rows = [
        {
            "id": i,
            "verdict": "ok",
            "cls": "form",
            "jp": "",
            "reason": "主代理手工补审",
        }
        for i in deferred
    ]
    (triage / "verdicts/manual.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )
    for p in sorted((triage / "review_chunks").glob("task_*.json")):
        n = int(p.stem.split("_")[1])
        if n == 0:
            continue
        chunk = json.loads(p.read_bytes())
        ids = [b["id"] for b in chunk["blocks"] if b["id"] in sampled]
        (triage / f"verdicts/task_{n:02d}.jsonl").write_text(
            old_task_lines(triage, n, ids, chunk["task_key"]), encoding="utf-8"
        )
    assert sr.apply() == 0
    assert av.main() == 0
    verdicts = sr.pr.verdict_io.load_verdicts(str(triage), blocks)
    assert all(verdicts[i]["source"] == "manual.jsonl" for i in deferred)


def test_owner_ledger_resets_on_rebuild_and_rotates_with_round(review, monkeypatch):
    sr, _, triage, _, _, prepare = review
    prepare(4)
    ledger = triage / "task_owners.json"
    assert ledger.is_file()
    sr.pr.clear_task_outputs(str(triage))
    assert not ledger.exists()

    prepare(4)
    assert ledger.is_file()
    ledger.unlink()
    (triage / "verdicts/task_00.jsonl").write_text(answer(triage), encoding="utf-8")
    blocks = sr.pr.current_blocks(str(triage))
    assert set(sr.pr.verdict_io.load_verdicts(str(triage), blocks)) == {0}

    sr.pr.clear_task_outputs(str(triage))
    prepare(4)
    assert (triage / "task_owners.json").is_file()
    tt = importlib.import_module("triage_text")
    monkeypatch.setattr(tt, "STATE_DIR", str(triage))
    tt.clean_scratch()
    assert not (triage / "task_owners.json").exists()
    assert (triage / "prev/task_owners.json").is_file()


@pytest.mark.parametrize("bad", ["material", "owners", "keys"])
def test_damaged_ledger_does_not_authorize_old_receipts(review, bad):
    sr, av, triage, _, _, prepare = review
    prepare()
    (triage / "verdicts/task_00.jsonl").write_text(answer(triage), encoding="utf-8")
    assert av.main() == 0
    ledger = triage / "task_owners.json"
    doc = json.loads(ledger.read_bytes())
    doc[bad] = None
    ledger.write_text(json.dumps(doc), encoding="utf-8")
    before = triage_files(triage)
    assert av.main() == 1
    assert sr.plan() == 1
    assert triage_files(triage) == before


@pytest.mark.wsl_fast
def test_interrupted_plan_dispatch_does_not_revive_old_answers(review, monkeypatch):
    sr, av, triage, _, unit, prepare = review
    prepare(14)
    key0 = json.loads((triage / "dispatch/task_00.json").read_bytes())["task_key"]
    out0 = triage / "verdicts/task_00.jsonl"
    out0.write_text(answer(triage, 0, 0, key=key0), encoding="utf-8")
    unit.write_text("<p>对应原文</p>\n<p>中断前的对齐变化</p>\n", encoding="utf-8")
    assert run_argv(sr.pr.main, "--pending") == 0
    out0.write_text(old_task_lines(triage, 0, range(14), key0), encoding="utf-8")

    real_save_json = sr.pr.save_json
    failed = False

    def flaky_save_json(path, data):
        nonlocal failed
        if not failed and Path(path).parent.name == "dispatch":
            failed = True
            raise RuntimeError("模拟写回执前中断")
        return real_save_json(path, data)

    monkeypatch.setattr(sr.pr, "save_json", flaky_save_json)
    with pytest.raises(RuntimeError, match="模拟写回执前中断"):
        sr.plan()
    assert failed
    monkeypatch.setattr(sr.pr, "save_json", real_save_json)

    out0.write_text(old_task_lines(triage, 0, range(14), key0), encoding="utf-8")
    assert av.main() == 1
    for _ in range(2):
        assert sr.apply() == 0
    doc = json.loads((triage / "sample_plan.json").read_bytes())
    assert not doc["upgraded"] and not (triage / "verdicts/auto_sample.jsonl").exists()
    for p in sorted((triage / "review_chunks").glob("task_*.json")):
        n = int(p.stem.split("_")[1])
        if n == 0:
            continue
        chunk = json.loads(p.read_bytes())
        out = triage / f"verdicts/task_{n:02d}.jsonl"
        ids = [
            b["id"]
            for b in chunk["blocks"]
            if b["id"]
            not in sr.pr.verdict_io.load_verdicts(
                str(triage), sr.pr.current_blocks(str(triage))
            )
        ]
        if ids:
            out.write_text(
                old_task_lines(triage, n, ids, chunk["task_key"]), encoding="utf-8"
            )
    assert sr.apply() == 0
    assert av.main() == 0
