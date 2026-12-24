"""引文单页口径与失败不刷新派生产物的端到端回归。"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VOL = "【S1_01】一卷"
REL = f"{VOL}/OEBPS/Text/S1_01-01_a.xhtml"


def load_mod(name: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.syspath_prepend(str(ROOT / "scripts/sync"))
    return importlib.import_module(name)


def triage_files(triage: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(triage)): p.read_bytes()
        for p in triage.rglob("*")
        if p.is_file()
    }


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )


def row(block_id: int, **kw) -> dict:
    value = {
        "id": block_id,
        "verdict": "ok",
        "cls": "semantic",
        "jp": "",
        "reason": "对照原文",
    }
    value.update(kw)
    return value


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pr = load_mod("prepare_review", monkeypatch)
    sr = load_mod("sample_review", monkeypatch)
    av = load_mod("aggregate_verdicts", monkeypatch)
    root = tmp_path / "repo"
    triage = root / ".triage"
    (root / "index-X/EPUB" / VOL).mkdir(parents=True)
    jp = tmp_path / "index-jp"
    page_dir = jp / VOL / "item/xhtml"
    page_dir.mkdir(parents=True)
    (page_dir / "p001.xhtml").write_text("<p>前段</p><p>结尾甲</p>", encoding="utf-8")
    (page_dir / "p002.xhtml").write_text("<p>乙后段开始</p>", encoding="utf-8")
    unit_dir = jp / ".cache/bw_aligned/S1_01"
    unit_dir.mkdir(parents=True)
    (unit_dir / "S1_01-01.xhtml").write_text(
        "<p>前段结尾甲乙后段开始</p>", encoding="utf-8"
    )
    write_json(
        jp / ".cache/bw_aligned/manifest.json",
        {"S1_01": {"status": "pass", "units": 1}},
    )
    for mod in (pr, sr, av):
        monkeypatch.setattr(mod, "repo_root", lambda: str(root))
    monkeypatch.setattr(pr, "locate_block", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["review"])

    def prepare(count: int = 5) -> list[dict]:
        blocks = [
            {
                "id": i,
                "files": [REL],
                "old": f"旧{'甲乙丙丁戊'[i]}",
                "new": f"新{'甲乙丙丁戊'[i]}",
                "commits": ["deadbeef"],
                "annotations": [],
            }
            for i in range(count)
        ]
        write_json(triage / "review_changes.json", blocks)
        with contextlib.redirect_stdout(io.StringIO()):
            assert pr.main() == 0
        return blocks

    def run_pending() -> int:
        monkeypatch.setattr(sys, "argv", ["prepare_review.py", "--pending"])
        with contextlib.redirect_stdout(io.StringIO()):
            return pr.main()

    def set_manual(rows: list[dict]) -> None:
        write_jsonl(triage / "verdicts/manual.jsonl", rows)

    def run_agg() -> int:
        monkeypatch.setattr(sys, "argv", ["aggregate_verdicts.py"])
        with contextlib.redirect_stdout(io.StringIO()):
            return av.main()

    return pr, sr, triage, jp, prepare, run_pending, set_manual, run_agg


def test_continuous_quote_must_hit_one_page_not_aligned_splice(env):
    _, _, triage, _, prepare, _, set_manual, run_agg = env
    prepare(1)
    txt = (triage / "jp_text/S1_01.txt").read_text(encoding="utf-8")
    aligned = (triage / "jp_text/S1_01.aligned.txt").read_text(encoding="utf-8")
    assert "前段结尾甲" in txt.splitlines()[0]
    assert "前段结尾甲乙后段开始" in aligned

    # 对齐单元与全卷拼接串都含跨页连续串，但任何单页都不含。
    set_manual([row(0, jp="结尾甲乙后")])
    assert run_agg() == 1

    # 同一页内跨多个 <p> 行的连续片段允许；跨页用省略号分段允许。
    for jp in ("前段结尾甲", "前段结尾甲…乙后段", "前段结尾甲...乙后段"):
        set_manual([row(0, jp=jp)])
        assert run_agg() == 0


def test_evidence_ignores_missing_or_stale_aligned_snapshot(env):
    pr, _, triage, _, prepare, _, set_manual, _ = env
    prepare(1)
    aligned_path = triage / "jp_text/S1_01.aligned.txt"
    aligned_path.unlink()
    aligned_path.write_text("〔S1_01-01 L0001〕前段结尾甲乙后段开始", encoding="utf-8")
    blocks = pr.current_blocks(str(triage))
    set_manual([row(0, jp="前段结尾甲")])
    assert pr.verdict_io.load_verdicts(str(triage), blocks)[0]["jp"] == "前段结尾甲"
    set_manual([row(0, jp="结尾甲乙")])
    with pytest.raises(pr.verdict_io.VerdictError):
        pr.verdict_io.load_verdicts(str(triage), blocks)


def test_pending_stale_alignment_failure_keeps_snapshots_until_fixed(env):
    _, _, triage, jp, prepare, run_pending, set_manual, run_agg = env
    prepare(1)
    set_manual([row(0, jp="前段结尾")])
    assert run_agg() == 0

    # 只改分页不改对齐单元：预验与落盘若口径不同，会先删旧快照再失败。
    page_dir = jp / VOL / "item/xhtml"
    (page_dir / "p001.xhtml").write_text("<p>无关新分页</p>", encoding="utf-8")
    (page_dir / "p002.xhtml").write_text("<p>乙后段已改</p>", encoding="utf-8")
    before = triage_files(triage)
    assert run_pending() == 1
    assert triage_files(triage) == before

    set_manual([row(0, jp="无关新分页")])
    assert run_pending() == 0
    assert "无关新分页" in (triage / "jp_text/S1_01.txt").read_text(encoding="utf-8")
    assert run_agg() == 0


@pytest.mark.parametrize("entry", ["plan", "apply"])
def test_sample_failure_keeps_sources_tasks_and_plan_until_fixed(env, entry):
    _, sr, triage, jp, prepare, _, set_manual, _ = env
    prepare(5)
    if entry == "apply":
        with contextlib.redirect_stdout(io.StringIO()):
            assert sr.plan() == 0
        sampled = json.loads((triage / "sample_plan.json").read_bytes())["groups"][0][
            "sampled"
        ]
        rows = [row(i, cls="form") for i in sampled]
        rows[0] = row(rows[0]["id"], jp="前段结尾甲")
        set_manual(rows)
    else:
        set_manual([row(0, jp="前段结尾甲")])

    (jp / VOL / "item/xhtml/p001.xhtml").write_text(
        "<p>替换后的分页原文</p>", encoding="utf-8"
    )
    before = triage_files(triage)
    with contextlib.redirect_stdout(io.StringIO()):
        rc = sr.plan() if entry == "plan" else sr.apply()
    assert rc == 1
    assert triage_files(triage) == before

    # 改正陈旧引文后重新执行同一入口才刷新快照并发布。
    if entry == "apply":
        rows[0]["jp"] = "替换后的分页原文"
        set_manual(rows)
        with contextlib.redirect_stdout(io.StringIO()):
            assert sr.apply() == 0
    else:
        set_manual([row(0, jp="替换后的分页原文")])
        with contextlib.redirect_stdout(io.StringIO()):
            assert sr.plan() == 0
    assert "替换后的分页原文" in (triage / "jp_text/S1_01.txt").read_text(
        encoding="utf-8"
    )


def test_sample_apply_invalid_plan_keeps_sources_and_rebuilds_missing_snapshot(env):
    _, sr, triage, jp, prepare, _, set_manual, _ = env
    prepare(5)
    with contextlib.redirect_stdout(io.StringIO()):
        assert sr.plan() == 0
    sampled = json.loads((triage / "sample_plan.json").read_bytes())["groups"][0][
        "sampled"
    ]
    set_manual([row(i, cls="form") for i in sampled])
    plan_path = triage / "sample_plan.json"
    saved_plan = plan_path.read_bytes()
    doc = json.loads(saved_plan)
    doc["prior"] = [99]
    write_json(plan_path, doc)
    (jp / VOL / "item/xhtml/p001.xhtml").write_text(
        "<p>计划错误期间的新分页</p>", encoding="utf-8"
    )
    before = triage_files(triage)
    with contextlib.redirect_stdout(io.StringIO()):
        assert sr.apply() == 1
    assert triage_files(triage) == before

    plan_path.write_bytes(saved_plan)
    txt_path = triage / "jp_text/S1_01.txt"
    txt_path.unlink()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = sr.apply()
    assert rc == 0, out.getvalue()
    assert "计划错误期间的新分页" in txt_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("entry", ["pending", "plan"])
def test_revoked_exemption_failure_only_updates_review_blocks(env, entry, monkeypatch):
    _, sr, triage, jp, prepare, run_pending, set_manual, _ = env
    (jp / VOL / "item/xhtml/p001.xhtml").unlink()
    (jp / VOL / "item/xhtml/p002.xhtml").unlink()
    (jp / "no_original.txt").write_text("S1_01\n", encoding="utf-8")
    prepare(5)
    set_manual([row(i) for i in range(5)])
    before = triage_files(triage)

    (jp / VOL / "item/xhtml/p001.xhtml").write_text("<p>已补原文</p>", encoding="utf-8")
    if entry == "pending":
        rc = run_pending()
    else:
        monkeypatch.setattr(sys, "argv", ["sample_review.py", "--plan"])
        with contextlib.redirect_stdout(io.StringIO()):
            rc = sr.plan()
    assert rc == 1
    after = triage_files(triage)
    assert json.loads(after["review_blocks.json"])[0]["jp_exempt"] is False
    for name in before.keys() - {"review_blocks.json"}:
        assert after[name] == before[name]
    assert after.keys() == before.keys()
