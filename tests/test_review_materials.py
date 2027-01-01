from __future__ import annotations

import importlib
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "sync"))
sys.path.insert(0, str(ROOT / "scripts"))

pr = importlib.import_module("prepare_review")
tt = importlib.import_module("triage_text")
uc = importlib.import_module("upstream_context")


def review_block(**overrides) -> dict:
    block = {
        "id": 0,
        "files": ["【S1_01】甲、乙/OEBPS/Text/S1_01-01_a.xhtml"],
        "old": "旧甲\n- 旧乙\n★ 旧丙",
        "new": "新甲\n+ 新乙\n★ 新丙",
        "commits": [],
        "annotations": [],
    }
    block.update(overrides)
    return block


def test_parse_blocks_uses_json_as_machine_authority(tmp_path: Path) -> None:
    triage = tmp_path / ".triage"
    triage.mkdir()
    expected = review_block()
    (triage / "review_changes.json").write_text(
        json.dumps([expected], ensure_ascii=False), encoding="utf-8"
    )
    (triage / "review_changes.txt").write_text(
        "[1次] wrong.xhtml\n- 有损旧文本\n+ 有损新文本\n\n", encoding="utf-8"
    )

    assert pr.parse_blocks(str(triage)) == [expected]


def test_parse_blocks_rejects_legacy_txt_without_silent_loss(tmp_path: Path) -> None:
    triage = tmp_path / ".triage"
    triage.mkdir()
    (triage / "review_changes.txt").write_text(
        "[1次] chapter.xhtml\n- 旧\n+ 新\n\n", encoding="utf-8"
    )

    with pytest.raises(RuntimeError, match="迁移.*triage_text"):
        pr.parse_blocks(str(triage))


def test_triage_export_writes_fixed_json_and_human_txt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    triage = tmp_path / ".triage"
    expected = review_block(ranges=[[[1, 3], [1, 3]]])
    rel = expected["files"][0]
    monkeypatch.setattr(tt, "STATE_DIR", str(triage))
    monkeypatch.setattr(tt, "pin_sha", lambda: "a" * 40)
    monkeypatch.setattr(tt, "x_head", lambda: "b" * 40)
    monkeypatch.setattr(tt.sync_round, "save", lambda *args: None)
    monkeypatch.setattr(tt, "y_status", list)
    monkeypatch.setattr(tt, "rendered_blobs", dict)
    monkeypatch.setattr(tt, "check_rendered_tree", lambda *args: None)
    monkeypatch.setattr(tt, "git", lambda *args: b"")
    monkeypatch.setattr(tt, "prune_hold", lambda pending: [])
    monkeypatch.setattr(tt, "read_hold", dict)
    monkeypatch.setattr(tt, "clean_scratch", lambda: None)
    monkeypatch.setattr(
        tt,
        "collect",
        lambda changes: {
            "blocks": {rel: [(expected["old"], expected["new"])]},
            "ranges": {rel: expected["ranges"]},
            "new_files": [],
            "deleted": [],
            "nontext": [],
            "format_only": [],
            "rule_fx": [],
        },
    )
    monkeypatch.setattr(sys, "argv", ["triage_text.py"])

    tt.main()

    json_path = triage / "review_changes.json"
    assert json_path.exists(), "JSON 必须是跨脚本机器权威产物"
    assert json.loads(json_path.read_text(encoding="utf-8")) == [expected]
    txt = (triage / "review_changes.txt").read_text(encoding="utf-8")
    assert rel in txt
    assert expected["old"] in txt
    assert expected["new"] in txt


def test_upstream_commit_annotations_update_json_and_regenerate_txt(
    tmp_path: Path,
) -> None:
    triage = tmp_path / ".triage"
    old = "旧原文句子甲乙丙丁"
    new = "新原文句子戊己庚辛"
    tt.write_review_changes(str(triage), [review_block(old=old, new=new)])
    commits = [uc.CommitDiff("deadbeef", "修正译文", old, new)]

    assert uc.annotate(str(triage / "review_changes.txt"), commits) == 1

    annotated = json.loads(
        (triage / "review_changes.json").read_text(encoding="utf-8")
    )[0]
    assert annotated["commits"] == ["deadbeef"]
    assert annotated["annotations"] == ["commit deadbeef: 修正译文"]
    txt = (triage / "review_changes.txt").read_text(encoding="utf-8")
    assert "★ commit deadbeef: 修正译文\n" in txt


def test_xhtml_timestamp_text_is_not_filtered() -> None:
    old = b"<html><body><p>2026-01-01T01:02:03</p></body></html>"
    new = b"<html><body><p>2027-02-02T01:02:03</p></body></html>"

    assert tt.block_changes(old, new) == [
        ("2026-01-01T01:02:03", "2027-02-02T01:02:03")
    ]


def test_opf_filter_is_limited_to_dcterms_modified_timestamp_node() -> None:
    old = b"""<package><metadata>
<meta property="dcterms:modified">2026-01-01T01:02:03Z</meta>
<meta name="other">2026-01-01T01:02:03Z</meta>
</metadata></package>"""
    new = b"""<package><metadata>
<meta property="dcterms:modified">2027-02-02T01:02:03Z</meta>
<meta name="other">2027-02-02T01:02:03Z</meta>
</metadata></package>"""

    assert tt.block_changes(old, new, "content.opf") == [
        ("2026-01-01T01:02:03Z", "2027-02-02T01:02:03Z")
    ]


def test_write_task_collects_all_block_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    triage = tmp_path / ".triage"
    for name in ("review_chunks", "review_prompts", "verdicts", "dispatch"):
        (triage / name).mkdir(parents=True)
    (triage / "review_sources.json").write_text(
        '{"S1_01":{},"S1_02":{}}', encoding="utf-8"
    )
    files = [
        "【S1_01】一卷/OEBPS/Text/S1_01-01_a.xhtml",
        "【S1_02】二卷/OEBPS/Text/S1_02-01_a.xhtml",
    ]
    monkeypatch.setattr(pr, "locate_block", lambda *args: None)

    pr.write_task(
        str(tmp_path),
        str(triage),
        0,
        [review_block(files=files)],
        {},
        {},
        {},
        {"S1_01": "first.txt", "S1_02": "second.txt"},
        [],
    )

    task = json.loads(
        (triage / "review_chunks" / "task_00.json").read_text(encoding="utf-8")
    )
    prompt = (triage / "review_prompts" / "task_00.md").read_text(encoding="utf-8")
    assert task["vols"] == ["S1_01", "S1_02"]
    assert "first.txt" in prompt
    assert "second.txt" in prompt


def test_prepare_marks_cross_volume_exemption_and_uses_all_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    triage = root / ".triage"
    files = [
        "【S1_01】一卷/OEBPS/Text/S1_01-01_a.xhtml",
        "【S1_02】二卷/OEBPS/Text/S1_02-01_a.xhtml",
    ]
    tt.write_review_changes(str(triage), [review_block(files=files)])
    for rel in files:
        (root / "index-X" / "EPUB" / rel.split("/")[0]).mkdir(parents=True)
    jp_root = tmp_path / "index-jp"
    jp_root.mkdir()
    (jp_root / "no_original.txt").write_text("S1_01\nS1_02\n", encoding="utf-8")
    monkeypatch.setattr(pr, "repo_root", lambda: str(root))
    monkeypatch.setattr(sys, "argv", ["prepare_review.py"])

    assert pr.main() == 0

    blocks = json.loads((triage / "review_blocks.json").read_text(encoding="utf-8"))
    assert [b.get("jp_exempt") for b in blocks] == [True]
    prompt = (triage / "review_prompts" / "task_00.md").read_text(encoding="utf-8")
    assert "豁免原文对照：以下卷" in prompt
    assert "S1_01、S1_02" in prompt


def test_refresh_exemptions_keeps_review_ids_tasks_and_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    triage = root / ".triage"
    jp_root = tmp_path / "index-jp"
    jp_root.mkdir()
    first = review_block()
    cross = review_block(id=1, files=[*first["files"], "【S1_02】乙/S1_02-01.xhtml"])
    tt.write_review_changes(str(triage), [first, cross])
    (root / "index-X/EPUB").mkdir(parents=True)
    monkeypatch.setattr(pr, "repo_root", lambda: str(root))
    monkeypatch.setattr(sys, "argv", ["prepare_review.py"])
    assert pr.main() == 0
    path = triage / "review_blocks.json"
    assert not any(b["jp_exempt"] for b in json.loads(path.read_text(encoding="utf-8")))
    record = {
        "task_key": json.loads((triage / "review_chunks/task_00.json").read_bytes())[
            "task_key"
        ],
        "id": 0,
        "verdict": "unlocated",
        "cls": "semantic",
        "jp": "",
        "reason": "未定位",
    }
    verdict = triage / "verdicts/task_00.jsonl"
    verdict.write_text(json.dumps(record) + "\n", encoding="utf-8")
    (triage / "sample_plan.json").write_text("{}", encoding="utf-8")
    before = {p: p.read_bytes() for p in triage.rglob("*") if p.is_file() and p != path}

    (jp_root / "no_original.txt").write_text("S1_01 # 已确认\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["prepare_review.py", "--refresh-exemptions"])
    assert pr.main() == 0
    blocks = json.loads(path.read_text(encoding="utf-8"))
    assert blocks == [dict(first, jp_exempt=True), dict(cross, jp_exempt=False)]
    assert before == {
        p: p.read_bytes() for p in triage.rglob("*") if p.is_file() and p != path
    }
    verdict.write_text(json.dumps(dict(record, verdict="ok")) + "\n", encoding="utf-8")
    assert pr.verdict_io.load_verdicts(str(triage), blocks)[0]["verdict"] == "ok"
    (jp_root / "no_original.txt").write_text("", encoding="utf-8")
    assert pr.main() == 0
    with pytest.raises(pr.verdict_io.VerdictError, match="非豁免"):
        pr.verdict_io.load_verdicts(
            str(triage), json.loads(path.read_text(encoding="utf-8"))
        )


def test_refresh_exemptions_rejects_replaced_material_without_rotating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    triage = root / ".triage"
    tt.write_review_changes(str(triage), [])
    path = triage / "review_blocks.json"
    path.write_text(json.dumps([review_block(jp_exempt=False)]), encoding="utf-8")
    before = path.read_bytes()
    monkeypatch.setattr(pr, "repo_root", lambda: str(root))
    monkeypatch.setattr(sys, "argv", ["prepare_review.py", "--refresh-exemptions"])
    assert pr.main() == 1
    assert path.read_bytes() == before


def test_missing_original_removes_stale_text_and_aligned_artifacts(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    vol_dir = tmp_path / "index-jp" / "【S1_01】一卷"
    page = vol_dir / "item" / "xhtml" / "p001.xhtml"
    page.parent.mkdir(parents=True)
    page.write_text("<html><body><p>旧原文</p></body></html>", encoding="utf-8")
    aligned_dir = tmp_path / "aligned" / "S1_01"
    aligned_dir.mkdir(parents=True)
    (aligned_dir / "S1_01-01.xhtml").write_text("<p>旧对齐原文</p>", encoding="utf-8")
    paths, missing = pr.build_jp_text(str(root), ["S1_01"])
    aligned_paths = pr.build_aligned_text(
        str(root), ["S1_01"], {"S1_01": str(aligned_dir)}
    )
    assert missing == []
    assert Path(paths["S1_01"]).exists()
    assert Path(aligned_paths["S1_01"]).exists()

    shutil.rmtree(vol_dir)
    paths2, missing2 = pr.build_jp_text(str(root), ["S1_01"])

    assert paths2 == {}
    assert missing2 == ["S1_01"]
    assert not Path(paths["S1_01"]).exists()
    assert not Path(aligned_paths["S1_01"]).exists()


def test_original_pages_distinguish_epub_chapters_from_empty_directories(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    jp = tmp_path / "index-jp"
    page = jp / "【S3_16】一卷/EPUB/chapter1.xhtml"
    page.parent.mkdir(parents=True)
    page.write_text("<p>本文</p>", encoding="utf-8")
    (jp / "【S1_02】空卷/item/xhtml").mkdir(parents=True)
    paths, missing = pr.build_jp_text(str(root), ["S3_16", "S1_02"])
    assert missing == ["S1_02"]
    assert Path(paths["S3_16"]).read_text(encoding="utf-8") == "〔chapter1〕本文"


@pytest.mark.parametrize("source", ["live", "snapshot", "aligned"])
def test_refresh_does_not_exempt_available_source(tmp_path: Path, source: str) -> None:
    root = tmp_path / "repo"
    triage = root / ".triage"
    jp = tmp_path / "index-jp"
    jp.mkdir()
    (jp / "no_original.txt").write_text("S1_01\n", encoding="utf-8")
    block = review_block()
    tt.write_review_changes(str(triage), [block])
    path = triage / "review_blocks.json"
    path.write_text(json.dumps([dict(block, jp_exempt=False)]), encoding="utf-8")
    original = {
        "live": jp / "【S1_01】一卷/text/page.html",
        "snapshot": triage / "jp_text/S1_01.txt",
        "aligned": triage / "jp_text/S1_01.aligned.txt",
    }[source]
    original.parent.mkdir(parents=True)
    original.write_text("本文", encoding="utf-8")
    assert pr.refresh_exemptions(str(root), [block]) == 0
    assert json.loads(path.read_text(encoding="utf-8"))[0]["jp_exempt"] is False


def test_unaligned_volume_removes_stale_aligned_artifact(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    stale = root / ".triage" / "jp_text" / "S1_01.aligned.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("陈旧对齐原文", encoding="utf-8")

    assert pr.build_aligned_text(str(root), ["S1_01"], {}) == {}
    assert not stale.exists()


def test_prepare_does_not_recreate_aligned_text_for_missing_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    triage = root / ".triage"
    rel = "【S1_01】一卷/OEBPS/Text/S1_01-01_a.xhtml"
    tt.write_review_changes(str(triage), [review_block(files=[rel])])
    (root / "index-X" / "EPUB" / "【S1_01】一卷").mkdir(parents=True)
    jp_root = tmp_path / "index-jp"
    jp_root.mkdir()
    (jp_root / "no_original.txt").write_text("S1_01\n", encoding="utf-8")
    aligned_dir = tmp_path / "aligned" / "S1_01"
    aligned_dir.mkdir(parents=True)
    (aligned_dir / "S1_01-01.xhtml").write_text("<p>缓存原文</p>", encoding="utf-8")
    monkeypatch.setattr(pr, "repo_root", lambda: str(root))
    monkeypatch.setattr(pr, "aligned_vols", lambda root: {"S1_01": str(aligned_dir)})
    located_with = []

    def fake_locate(root, xdirs, aligned, block):
        located_with.append(aligned)

    monkeypatch.setattr(pr, "locate_block", fake_locate)
    monkeypatch.setattr(sys, "argv", ["prepare_review.py"])

    assert pr.main() == 0
    assert not (triage / "jp_text" / "S1_01.aligned.txt").exists()
    assert located_with == [{}]


def test_prepare_pending_strictly_validates_old_metadata_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "repo"
    triage = root / ".triage"
    current = [review_block(id=i, old=f"旧{i}", new=f"新{i}") for i in range(3)]
    tt.write_review_changes(str(triage), current)
    old_blocks = [dict(b, jp_exempt=True) for b in current]
    (triage / "review_blocks.json").write_text(
        json.dumps(old_blocks, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    for name in ("review_chunks", "review_prompts", "verdicts"):
        (triage / name).mkdir(parents=True, exist_ok=True)
    (triage / "review_chunks/task_00.json").write_text(
        json.dumps({"blocks": old_blocks[:1]}), encoding="utf-8"
    )
    (triage / "review_prompts/task_00.md").write_text("旧任务", encoding="utf-8")
    records = [
        {"id": 0, "verdict": "ok", "cls": "semantic", "jp": "", "reason": "旧豁免"},
        {
            "id": 1,
            "verdict": "suspect",
            "cls": "semantic",
            "jp": "编造原文",
            "reason": "非法证据",
        },
    ]
    (triage / "verdicts/manual.jsonl").write_text(
        "".join(json.dumps(v, ensure_ascii=False) + "\n" for v in records),
        encoding="utf-8",
    )
    jp_text = triage / "jp_text/S1_01.txt"
    jp_text.parent.mkdir(parents=True)
    jp_text.write_text("真实原文", encoding="utf-8")
    (root / "index-X/EPUB/【S1_01】甲、乙").mkdir(parents=True)
    page = tmp_path / "index-jp/【S1_01】甲、乙/item/xhtml/p001.xhtml"
    page.parent.mkdir(parents=True)
    page.write_text("<p>真实原文</p>", encoding="utf-8")
    before = {
        str(path.relative_to(triage)): path.read_bytes()
        for path in triage.rglob("*")
        if path.is_file()
    }
    monkeypatch.setattr(pr, "repo_root", lambda: str(root))
    monkeypatch.setattr(sys, "argv", ["prepare_review.py", "--pending"])

    rc = pr.main()

    out = capsys.readouterr().out
    assert rc == 1
    assert "id 1" in out
    assert "id 0" not in out
    after = {
        str(path.relative_to(triage)): path.read_bytes()
        for path in triage.rglob("*")
        if path.is_file()
    }
    assert after == before


def test_empty_input_writes_empty_blocks_and_clears_old_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    triage = root / ".triage"
    tt.write_review_changes(str(triage), [])
    (triage / "review_blocks.json").write_text(
        json.dumps([review_block()], ensure_ascii=False), encoding="utf-8"
    )
    stale_files = {
        "review_chunks": "task_00.json",
        "review_prompts": "task_00.md",
        "verdicts": "task_00.jsonl",
    }
    for directory, name in stale_files.items():
        path = triage / directory / name
        path.parent.mkdir(parents=True)
        path.write_text("stale" if name != "task_00.jsonl" else "", encoding="utf-8")
    (triage / "sample_plan.json").write_text("stale-plan", encoding="utf-8")
    (triage / "sample_plan.json.tmp").write_text("stale-tmp", encoding="utf-8")
    monkeypatch.setattr(pr, "repo_root", lambda: str(root))
    monkeypatch.setattr(sys, "argv", ["prepare_review.py"])

    assert pr.main() == 0

    assert json.loads((triage / "review_blocks.json").read_text(encoding="utf-8")) == []
    for directory, name in stale_files.items():
        assert not (triage / directory / name).exists()
    assert not (triage / "sample_plan.json").exists()
    assert not (triage / "sample_plan.json.tmp").exists()


@pytest.mark.parametrize("range_kind", ["reverse", "diverged"])
def test_upstream_rejects_non_forward_ranges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    range_kind: str,
) -> None:
    base, head = "b" * 40, "a" * 40
    merge_base = head if range_kind == "reverse" else "c" * 40
    monkeypatch.setattr(uc, "STATE_DIR", str(tmp_path / ".triage"))
    monkeypatch.setattr(uc, "pin_sha", lambda: base)
    monkeypatch.setattr(uc, "x_head", lambda: head)
    monkeypatch.setattr(uc, "changed_vols", list)
    monkeypatch.setattr(uc, "policy_changes", lambda base, head: [])

    def fake_gitx(*args: str, input_bytes: bytes | None = None) -> bytes:
        if args[0] == "merge-base":
            return f"{merge_base}\n".encode()
        if args[0] == "rev-parse":
            return f"{head}\n".encode()
        if args[0] == "rev-list":
            return b"0\n"
        if args[0] in ("tag", "log"):
            return b""
        raise AssertionError(f"unexpected gitx call: {args}")

    monkeypatch.setattr(uc, "gitx", fake_gitx)
    monkeypatch.setattr(sys, "argv", ["upstream_context.py"])

    assert uc.main() != 0
    assert "反向/分叉" in capsys.readouterr().out
    assert not (tmp_path / ".triage" / "upstream_context.txt").exists()


def test_upstream_rewritten_context_base_accepts_nontext_only_differences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, head, candidate = "b" * 40, "a" * 40, "d" * 40

    def fake_gitx(*args: str) -> bytes:
        if args[0] == "rev-parse":
            assert args[1] == f"{candidate}^{{commit}}"
            return f"{candidate}\n".encode()
        if args[0] == "merge-base":
            assert args[1:] == (candidate, head)
            return f"{candidate}\n".encode()
        if args[0] == "diff":
            assert args[1:] == (
                "--name-only",
                "--no-renames",
                "-z",
                base,
                candidate,
                "--",
                "EPUB",
            )
            return "EPUB/卷/a.jpg\0EPUB/卷/b.png\0".encode()
        raise AssertionError(f"unexpected gitx call: {args}")

    monkeypatch.setattr(uc, "gitx", fake_gitx)

    assert uc.rewritten_context_base(base, head, candidate) == (candidate, 2)


def test_upstream_rewritten_context_base_rejects_text_differences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, head, candidate = "b" * 40, "a" * 40, "d" * 40

    def fake_gitx(*args: str) -> bytes:
        if args[0] == "rev-parse":
            return f"{candidate}\n".encode()
        if args[0] == "merge-base":
            return f"{candidate}\n".encode()
        if args[0] == "diff":
            return "EPUB/卷/a.jpg\0EPUB/卷/nav.xhtml\0".encode()
        raise AssertionError(f"unexpected gitx call: {args}")

    monkeypatch.setattr(uc, "gitx", fake_gitx)

    with pytest.raises(RuntimeError, match="(?s)EPUB 文本差异.*nav.xhtml"):
        uc.rewritten_context_base(base, head, candidate)


def test_upstream_rewritten_context_base_rejects_nonancestor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = "d" * 40
    monkeypatch.setattr(
        uc,
        "gitx",
        lambda *args: (
            f"{candidate}\n".encode()
            if args[0] == "rev-parse"
            else b"not-the-candidate\n"
        ),
    )

    with pytest.raises(RuntimeError, match="不是新 HEAD 的祖先"):
        uc.rewritten_context_base("b" * 40, "a" * 40, candidate)


def test_current_translation_is_the_first_anchor_and_mismatch_disables_direct(tmp_path):
    name = "S1_01-02_Chapter1.xhtml"
    vol = "【S1_01】一卷"
    rel = f"{vol}/OEBPS/Text/{name}"
    src = tmp_path / "index-X/EPUB" / rel
    src.parent.mkdir(parents=True)
    aligned = tmp_path / "aligned"
    aligned.mkdir()
    unit = aligned / "S1_01-02.xhtml"
    unit.write_text("原文一\n原文二\n", encoding="utf-8")
    old, new = "这里是更长且重复的旧译文原句。", "这里是修改后的新译文。"
    src.write_text(old + "\n" + new + "\n", encoding="utf-8")
    args = (
        str(tmp_path),
        {"S1_01": vol},
        {"S1_01": aligned},
        review_block(old=old, new=new, files=[rel]),
    )
    pr._JPLINES_CACHE.clear()
    assert pr.locate_block(*args)[0]["line"] == 2
    unit.write_text("多出行\n原文一\n原文二\n", encoding="utf-8")
    pr._JPLINES_CACHE.clear()
    assert pr.locate_block(*args) is None


def test_review_prompts_use_portable_repository_paths() -> None:
    for prompt in (pr.PROMPT, pr.PROMPT_ALIGNED):
        assert "C:\\Users\\" not in prompt
        assert "ccxxx" not in prompt
        assert "index-Y 仓库根目录" in prompt
    assert "由运行环境提供实际路径" in pr.PROMPT


@pytest.mark.parametrize(
    "prompt", [pr.PROMPT, pr.PROMPT_ALIGNED], ids=["search", "aligned"]
)
def test_review_prompts_distinguish_rendered_text_and_direct_evidence(
    prompt: str,
) -> None:
    assert "old、new 分别是 Y 的 HEAD 与工作区文本" in prompt
    assert "index-X/EPUB/" in prompt and "rules/" in prompt
    assert "new=上游新译文" not in prompt
    evidence = next(line for line in prompt.splitlines() if "旁证" in line)
    assert "unlocated" in evidence and "jp 留空" in evidence
    assert "Note.xhtml" in prompt
