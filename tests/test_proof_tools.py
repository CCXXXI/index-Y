from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import types
from pathlib import Path

import jsonschema
import pytest

REPO = Path(__file__).resolve().parents[1]
VOL = "【S1_01】fixture"


def load_module(
    name: str, relative: str, monkeypatch: pytest.MonkeyPatch, *, stub_x2y: bool = False
):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    if stub_x2y:
        sync_x2y = types.ModuleType("sync.x2y")
        sync_x2y.__dict__["load_rule_records"] = list
        monkeypatch.setitem(sys.modules, "sync.x2y", sync_x2y)
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def load_rule_audit(monkeypatch: pytest.MonkeyPatch):
    return load_module(
        "test_proof_rule_jp_audit",
        "scripts/rule_jp_audit.py",
        monkeypatch,
        stub_x2y=True,
    )


def apply_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    x_text: str,
    target_rows: list[str],
    candidate_rows: list[str],
    common_rows: list[str] | None = None,
):
    root = tmp_path / "repo"
    rel = Path("OEBPS/Text/S1_01-01.xhtml")
    source = root / "index-X/EPUB" / VOL / rel
    source.parent.mkdir(parents=True)
    source.write_text(x_text, encoding="utf-8")
    rules_dir = root / "rules"
    rules_dir.mkdir()
    common = ["旧\t新\t注释", "不存在\t存在\t", *(common_rows or [])]
    (rules_dir / "_common.tsv").write_text("\n".join(common) + "\n", encoding="utf-8")
    target = rules_dir / f"{VOL}.tsv"
    target.write_text(
        "\n".join(["旧\t新\t注释", *target_rows]) + "\n", encoding="utf-8"
    )
    candidates = root / "candidates.tsv"
    candidates.write_text(
        "\n".join(["旧\t新\t注释", *candidate_rows]) + "\n", encoding="utf-8"
    )
    sync_dir = root / "scripts/sync"
    sync_dir.mkdir(parents=True)
    for name in ("x2y.py", "epub_text.py"):
        shutil.copyfile(REPO / "scripts/sync" / name, sync_dir / name)
    lib_triage = types.ModuleType("lib_triage")
    lib_triage.__dict__["ensure_x"] = lambda: None
    monkeypatch.setitem(sys.modules, "lib_triage", lib_triage)
    module = load_module(
        "test_proof_apply_rules",
        "scripts/agent_proofread/apply_rules.py",
        monkeypatch,
    )
    monkeypatch.setattr(module, "ROOT", root)
    monkeypatch.setattr(module, "RULES_DIR", rules_dir)
    monkeypatch.setattr(
        module, "__file__", str(root / "scripts/agent_proofread/apply_rules.py")
    )
    monkeypatch.setattr(sys, "argv", ["apply_rules.py", "S1_01", str(candidates)])
    return module, target


def findings_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    y_text: str,
    findings: list[dict],
    x_text: str | None = None,
    jp_text: str = "<p>原文です</p>\n",
):
    root = tmp_path / "repo"
    rel = Path("OEBPS/Text/S1_01-01.xhtml")
    for side in ("index-X/EPUB", "EPUB"):
        source = root / side / VOL / rel
        source.parent.mkdir(parents=True)
        text = x_text if side == "index-X/EPUB" and x_text is not None else y_text
        source.write_text(text, encoding="utf-8", newline="\n")
    jp_root = root / "jp"
    jp_file = jp_root / VOL / "OEBPS/Text/S1_01-01.xhtml"
    jp_file.parent.mkdir(parents=True)
    jp_file.write_text(jp_text, encoding="utf-8", newline="\n")
    findings_path = root / "findings.json"
    findings_path.write_text(json.dumps(findings, ensure_ascii=False), encoding="utf-8")
    out_path = root / "verified.json"
    module = load_module(
        "test_proof_verify_findings",
        "scripts/agent_proofread/verify_findings.py",
        monkeypatch,
    )
    monkeypatch.setattr(module, "ROOT", root)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify_findings.py",
            "S1_01",
            str(findings_path),
            "--jp-root",
            str(jp_root),
            "-o",
            str(out_path),
        ],
    )
    return module, out_path


@pytest.mark.parametrize(
    ("old", "text"),
    [
        ("foo|bar", "<p>bar</p>\n"),
        ("(?<!函)授与", "<p>授与</p>\n"),
        ("<p>甲</p>\\n<p>乙</p>", "<p>甲</p>\n<p>乙</p>\n"),
    ],
    ids=["alternation", "lookaround", "cross-line"],
)
def test_rule_scan_uses_full_text_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, text: str
):
    audit = load_rule_audit(monkeypatch)
    x_dir = tmp_path / "X"
    source = x_dir / VOL / "OEBPS/Text/S1_01-01.xhtml"
    source.parent.mkdir(parents=True)
    source.write_text(text, encoding="utf-8")
    monkeypatch.setattr(audit, "X_DIR", x_dir)
    rule: dict = {"old": old, "new": "替换", "section": VOL}

    audit.scan_hits([rule])

    assert [(h["rel"], h["line"], h["text"]) for h in rule["hit_list"]] == [
        ("OEBPS/Text/S1_01-01.xhtml", 1, text.splitlines()[0])
    ]


def test_audit_units_follow_pipeline_instead_of_raw_x(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    audit = load_rule_audit(monkeypatch)
    monkeypatch.setattr(audit, "X_DIR", tmp_path / "X")
    monkeypatch.setattr(audit, "JP_ROOT", tmp_path / "jp")
    source = audit.X_DIR / VOL / "OEBPS/Text/S1_01-01.xhtml"
    source.parent.mkdir(parents=True)
    source.write_text("通讯录\n自称是风\n甲\n甲甲\n甲\n甲\n", encoding="utf-8")
    page = audit.JP_ROOT / VOL / "text/p001.xhtml"
    page.parent.mkdir(parents=True)
    page.write_text("<p>原文です</p>", encoding="utf-8")
    rules = [
        {"section": section, "lineno": n, "old": old, "new": new, "note": ""}
        for section, n, old, new in [
            ("*", 17, "通讯", "通信"),
            ("*", 54, "通信录", "通讯录"),
            ("*", 75, "自称风", "自称「风」"),
            ("*", 76, "自称是风", "已被分卷消耗"),
            ("*", 77, "甲", "乙"),
            (VOL, 2, "自称是", "自称"),
        ]
    ]
    monkeypatch.setattr(audit, "load_rule_records", lambda: rules)
    out = tmp_path / "out"
    audit.cmd_units(out)

    units = json.loads((out / "units.json").read_text(encoding="utf-8"))
    assert [u["id"].partition("@")[0] for u in units] == [
        "_common:54",
        "_common:75",
        "_common:77",
        "S1_01:2",
    ]
    sample = units[0]["samples"][0]
    assert (sample["line"], sample["x_text"], sample["input_text"]) == (
        1,
        "通讯录",
        "通信录",
    )
    assert units[1]["samples"][0]["input_text"] == "自称风"
    assert units[2]["hits_total"] == 4
    assert [s["line"] for s in units[2]["samples"]] == [3, 4, 5]
    assert "sampled_lines=6/7" in capsys.readouterr().out


def test_audit_rejects_missing_original_until_listed_even_with_stale_alignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    audit = load_rule_audit(monkeypatch)
    monkeypatch.setattr(audit, "X_DIR", tmp_path / "X")
    monkeypatch.setattr(audit, "JP_ROOT", tmp_path / "jp")
    source = audit.X_DIR / VOL / "OEBPS/Text/S1_01-01.xhtml"
    source.parent.mkdir(parents=True)
    source.write_text("<p>甲</p>", encoding="utf-8")
    aligned = audit.JP_ROOT / ".cache/bw_aligned/S1_01"
    aligned.mkdir(parents=True)
    (aligned.parent / "manifest.json").write_text(
        '{"S1_01":{"status":"pass"}}', encoding="utf-8"
    )
    (aligned / source.name).write_text("<p>旧原文</p>", encoding="utf-8")
    rule = {"section": VOL, "lineno": 2, "old": "甲", "new": "乙", "note": ""}
    monkeypatch.setattr(audit, "load_rule_records", lambda: [rule])
    out = tmp_path / "out"
    with pytest.raises(SystemExit, match=VOL):
        audit.cmd_units(out)
    assert not out.exists()

    (audit.JP_ROOT / "no_original.txt").write_text(
        "# 清单\nS1_01  # 已确认\n", encoding="utf-8-sig"
    )
    audit.cmd_units(out)
    units = out / "units.json"
    [unit] = json.loads(units.read_bytes())
    sample = unit["samples"][0]
    assert sample["status"] == "no_original"
    assert "jp" not in sample
    verdicts = tmp_path / "verdicts.json"
    verdicts.write_text(
        json.dumps(
            [
                {
                    "id": unit["id"],
                    "verdict": "wrong",
                    "reason": "核实",
                    "jp_evidence": "旧原文",
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit):
        audit.cmd_verify(out / "units.json", verdicts)
    verdicts.write_text(
        json.dumps(
            [{"id": unit["id"], "verdict": "ok", "reason": "已核对", "jp_evidence": ""}]
        ),
        encoding="utf-8",
    )
    audit.cmd_verify(units, verdicts)
    rule["new"] = "丙"
    audit.cmd_units(out)
    with pytest.raises(SystemExit):
        audit.cmd_verify(units, verdicts)
    unit["new"] = "丙"
    units.write_text(json.dumps([unit]), encoding="utf-8")
    with pytest.raises(SystemExit):
        audit.cmd_verify(units, verdicts)


def test_audit_tasks_require_local_route_and_preserve_batch_identity(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    shutil.copytree(
        REPO / "scripts",
        tmp_path / "scripts",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    script = tmp_path / "scripts/rule_jp_audit.py"
    batch = tmp_path / "batch_01.json"
    batch.write_text('[{"id":"test"}]', encoding="utf8")
    (tmp_path / "units.json").write_bytes(batch.read_bytes())

    def tasks(*numbers):
        return subprocess.run(
            [sys.executable, str(script), "tasks", ".", *numbers],
            check=False,
            cwd=tmp_path,
            capture_output=True,
            encoding="utf8",
        )

    key = "indexy.ruleAuditRoute"
    for value in (None, "reader", "reader provider model effort extra"):
        if value:
            subprocess.run(
                ["git", "config", "--local", key, value], cwd=tmp_path, check=True
            )
        failed = tasks("1")
        assert failed.returncode and not failed.stdout and key in failed.stderr
    pin = "reader provider model effort"
    subprocess.run(["git", "config", "--local", key, pin], cwd=tmp_path, check=True)
    result = tasks("1")
    assert result.returncode == 0 and pin in result.stderr
    [task] = json.loads(result.stdout)["tasks"]
    assert task["option"] == "reader" and batch.as_posix() in task["goal"]
    assert "templates/judge.md" in task["goal"]
    record = {"id": "test", "verdict": "ok", "reason": "已核对", "jp_evidence": ""}
    schema = task["output_schema"]
    jsonschema.validate({"verdicts": [record]}, schema)
    for field in record:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(
                {"verdicts": [{k: v for k, v in record.items() if k != field}]}, schema
            )
    for numbers in (("0",), ("1", "1"), ("2",)):
        bad = tasks(*numbers)
        assert bad.returncode and not bad.stdout and "批次" in bad.stderr
    batch.write_text("[]", encoding="utf8")
    bad = tasks("1")
    assert bad.returncode and not bad.stdout and "批次" in bad.stderr
    subprocess.run(
        ["git", "config", "--local", "--add", key, pin], cwd=tmp_path, check=True
    )
    bad = tasks("1")
    assert bad.returncode and not bad.stdout and key in bad.stderr


def test_audit_verify_accepts_evidence_from_the_supplied_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    audit = load_rule_audit(monkeypatch)
    units, verdicts = tmp_path / "units.json", tmp_path / "verdicts.json"
    sample = {"vol": "S1_01", "jp": [{"L": 8, "text": "これは原文です"}]}
    uid = audit.unit_id("S1_01:2", {"samples": [sample]})
    units.write_text(json.dumps([{"id": uid, "samples": [sample]}]), encoding="utf-8")
    verdicts.write_text(
        json.dumps(
            [
                {
                    "id": uid,
                    "verdict": "wrong",
                    "jp_evidence": "原文 です",
                    "reason": "样本内引文",
                }
            ]
        ),
        encoding="utf-8",
    )
    audit.cmd_verify(units, verdicts)


def test_audit_missing_chapter_alignment_is_not_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    audit = load_rule_audit(monkeypatch)
    hit = {
        "vol": VOL,
        "rel": "OEBPS/Text/S1_01-01.xhtml",
        "line": 1,
        "x_text": "甲",
        "line_count": 1,
    }
    result = audit.jp_for_hit(hit, {"S1_01": tmp_path}, set())
    assert result == {"status": "search_needed"}


def test_audit_matches_only_changed_branches_and_handles_shifted_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    audit = load_rule_audit(monkeypatch)
    monkeypatch.setattr(audit, "X_DIR", tmp_path / "X")
    source = audit.X_DIR / VOL / "OEBPS/Text/S1_01-01.xhtml"
    source.parent.mkdir(parents=True)
    source.write_text("多余行\n排名第一\n排占第二\n", encoding="utf-8")
    rules: list[dict] = [
        {"section": VOL, "old": r"多余行\n", "new": ""},
        {"section": "*", "old": r"排(名)第一|排占第二", "new": r"排\1第一"},
    ]
    audit.scan_hits(rules)
    [hit] = rules[1]["hit_list"]
    assert hit["line"] == 2
    assert audit.sample_text(hit) == {"x_text": None, "input_text": "排占第二"}
    assert (
        audit.jp_for_hit(hit, {"S1_01": tmp_path}, set())["status"] == "search_needed"
    )


@pytest.mark.parametrize("missing", ["reason", "jp_evidence", "blank-reason"])
def test_audit_verify_requires_complete_record(tmp_path, monkeypatch, missing):
    audit = load_rule_audit(monkeypatch)
    uid = audit.unit_id("S1_01:2", {"samples": []})
    record = {"id": uid, "verdict": "ok", "reason": "已复核", "jp_evidence": ""}
    if missing == "blank-reason":
        record["reason"] = " "
    else:
        record.pop(missing)
    units = tmp_path / "units.json"
    units.write_text(json.dumps([{"id": uid, "samples": []}]), encoding="utf-8")
    verdicts = tmp_path / "verdicts.json"
    verdicts.write_text(json.dumps([record]), encoding="utf-8")
    with pytest.raises(SystemExit):
        audit.cmd_verify(units, verdicts)


def test_audit_verify_rejects_duplicate_unit_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    audit = load_rule_audit(monkeypatch)
    monkeypatch.setattr(audit, "JP_ROOT", tmp_path / "jp")
    units = tmp_path / "units.json"
    units.write_text(
        json.dumps([{"id": "S1_01:2", "samples": []}] * 2), encoding="utf-8"
    )
    verdicts = tmp_path / "verdicts.json"
    verdicts.write_text('[{"id":"S1_01:2","verdict":"ok"}]', encoding="utf-8")
    with pytest.raises(SystemExit):
        audit.cmd_verify(units, verdicts)


@pytest.mark.parametrize(
    ("unit_count", "verdicts"),
    [
        (2, []),
        (2, [{"id": "S1_01:1", "verdict": "ok"}]),
        (
            1,
            [
                {"id": "S1_01:1", "verdict": "ok"},
                {"id": "S1_01:1", "verdict": "ok"},
            ],
        ),
        (
            1,
            [
                {"id": "S1_01:1", "verdict": "ok"},
                {"id": "S1_01:unknown", "verdict": "ok"},
            ],
        ),
    ],
    ids=["empty", "missing", "duplicate", "unknown"],
)
def test_audit_verify_rejects_invalid_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unit_count: int,
    verdicts: list[dict],
):
    audit = load_rule_audit(monkeypatch)
    monkeypatch.setattr(audit, "JP_ROOT", tmp_path / "jp")
    units_path = tmp_path / "units.json"
    verdicts_path = tmp_path / "verdicts.json"
    units_path.write_text(
        json.dumps(
            [
                {"id": audit.unit_id(f"S1_01:{n}", {"samples": []}), "samples": []}
                for n in range(1, unit_count + 1)
            ]
        ),
        encoding="utf-8",
    )
    verdicts_path.write_text(
        json.dumps(
            [
                dict(
                    v,
                    id=audit.unit_id(v["id"], {"samples": []}),
                    reason="判定",
                    jp_evidence="",
                )
                for v in verdicts
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_info:
        audit.cmd_verify(units_path, verdicts_path)

    assert exc_info.value.code != 0


def test_audit_verify_rejects_empty_units(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
):
    audit = load_rule_audit(monkeypatch)
    monkeypatch.setattr(audit, "JP_ROOT", tmp_path / "jp")
    units_path = tmp_path / "units.json"
    verdicts_path = tmp_path / "verdicts.json"
    units_path.write_text("[]", encoding="utf-8")
    verdicts_path.write_text('{"verdicts": []}', encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        audit.cmd_verify(units_path, verdicts_path)

    assert exc_info.value.code != 0
    output = capsys.readouterr().out
    assert "units 为空" in output
    assert "复核全部通过" not in output


def test_apply_rules_preserves_non_rule_lines_in_original_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module, target = apply_fixture(
        tmp_path,
        monkeypatch,
        x_text="<p>甲</p>\n",
        target_rows=["# 卷级说明\t\t", "旧\t新\t", "# 尾部说明\t\t"],
        candidate_rows=["甲\t乙\t"],
    )

    assert module.main() == 0

    assert target.read_text(encoding="utf-8") == (
        "旧\t新\t注释\n# 卷级说明\t\t\n旧\t新\t\n# 尾部说明\t\t\n甲\t乙\t\n"
    )


def test_apply_rules_real_validation_failure_preserves_target_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module, target = apply_fixture(
        tmp_path,
        monkeypatch,
        x_text="<p>#甲</p>\n",
        target_rows=["# 卷级说明\t\t"],
        candidate_rows=["#甲\t乙\t"],
    )
    before = target.read_bytes()

    with pytest.raises(SystemExit) as exc_info:
        module.main()

    assert exc_info.value.code != 0
    assert target.read_bytes() == before


def test_apply_rules_ignores_disabled_common_rows_in_simulation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module, target = apply_fixture(
        tmp_path,
        monkeypatch,
        x_text="<p>甲</p>\n",
        target_rows=[],
        candidate_rows=["甲\t# 禁用\t"],
        common_rows=["# 禁用\tX\t"],
    )

    assert module.main() == 0
    assert "甲\t# 禁用\t\n" in target.read_text(encoding="utf-8")


def test_apply_rules_regex_guard_rejects_count_only_coincidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module, target = apply_fixture(
        tmp_path,
        monkeypatch,
        x_text="<p>a+</p>\n",
        target_rows=[],
        candidate_rows=["a+\tZ\t"],
    )
    before = target.read_bytes()

    with pytest.raises(SystemExit) as exc_info:
        module.main()

    assert exc_info.value.code != 0
    assert target.read_bytes() == before


@pytest.mark.parametrize("field", ["jp_evidence", "jp"])
def test_findings_recheck_edited_evidence(tmp_path, monkeypatch, field):
    module, out = findings_fixture(
        tmp_path,
        monkeypatch,
        y_text="<p>正文</p>",
        findings=[
            {"file": "S1_01-01.xhtml", "line": 1, "quote": "正文", field: "原文です"}
        ],
    )
    assert module.main() == 0
    [item] = json.loads(out.read_bytes())
    assert item["jp_ok"] and item["jp_evidence"] == "原文です" and "jp" not in item
    sys.argv[2] = str(out)
    for evidence, expected in [
        ("原文です", True),
        ("不存在的证据", False),
        ("", False),
        (None, None),
    ]:
        item.update(
            jp_evidence=evidence, jp_ok=True, jp_flex=True, jp_direct={"jp": "残留"}
        )
        out.write_text(json.dumps([item]), encoding="utf-8")
        assert module.main() == 0
        [item] = json.loads(out.read_bytes())
        assert item["jp_ok"] is expected
        assert "jp_flex" not in item and "jp_direct" not in item and "jp" not in item
    item["jp"] = "旧值"
    out.write_text(json.dumps([item]), encoding="utf-8")
    before = out.read_bytes()
    with pytest.raises(SystemExit, match="冲突"):
        module.main()
    assert out.read_bytes() == before


def test_findings_separate_same_line_from_corpus(tmp_path, monkeypatch):
    module, out = findings_fixture(
        tmp_path,
        monkeypatch,
        y_text="甲\n乙",
        findings=[
            {"file": "S1_01-01.xhtml", "line": 1, "quote": "甲", "jp_evidence": jp}
            for jp in ("一番", "二番")
        ],
        jp_text="一番\n二番",
    )
    monkeypatch.setattr(module.jp_align, "aligned_vols", lambda _: {"S1_01": tmp_path})
    monkeypatch.setattr(module.jp_align, "paired_lines", lambda *_: ["一番", "二番"])
    assert module.main() == 0
    rows = json.loads(out.read_bytes())
    assert all(r["jp_ok"] for r in rows)
    assert [r.get("jp_on_line") for r in rows] == [True, False]


def test_findings_rejects_empty_quote_and_whitespace_jp_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module, out_path = findings_fixture(
        tmp_path,
        monkeypatch,
        y_text="<p>甲乙</p>\n<p>丙丁</p>\n",
        findings=[
            {
                "file": "S1_01-01.xhtml",
                "line": 1,
                "quote": "",
                "jp_evidence": " \n\t",
            }
        ],
    )

    assert module.main() == 0
    verified = json.loads(out_path.read_text(encoding="utf-8"))[0]
    assert verified["quote_ok"] is False
    assert verified["found_at"] is None
    assert verified["jp_ok"] is False


@pytest.mark.parametrize("verdict", ["wrong", "stale_evidence"])
def test_audit_verify_rejects_whitespace_only_required_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
):
    audit = load_rule_audit(monkeypatch)
    monkeypatch.setattr(audit, "JP_ROOT", tmp_path / "jp")
    units_path = tmp_path / "units.json"
    verdicts_path = tmp_path / "verdicts.json"
    unit = {"samples": [{"vol": "S1_01", "jp": [{"L": 1, "text": "原文です"}]}]}
    uid = audit.unit_id("S1_01:1", unit)
    units_path.write_text(json.dumps([dict(unit, id=uid)]), encoding="utf-8")
    verdicts_path.write_text(
        json.dumps(
            [{"id": uid, "verdict": verdict, "reason": "核查", "jp_evidence": " \n"}]
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc_info:
        audit.cmd_verify(units_path, verdicts_path)

    assert exc_info.value.code != 0


def test_audit_citations_cannot_span_corpus_file_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    audit = load_rule_audit(monkeypatch)
    for vol, text in ((VOL, "<p>断片あ</p>"), ("【S1_02】fixture", "<p>断片い</p>")):
        source = tmp_path / "jp" / vol / "OEBPS/Text/source.xhtml"
        source.parent.mkdir(parents=True)
        source.write_text(text, encoding="utf-8")
    monkeypatch.setattr(audit, "JP_ROOT", tmp_path / "jp")

    blob_no_rt, blob_rt = audit.build_jp_blobs()

    assert (
        audit.check_citation("断片あ断片い", "quoted", blob_no_rt, blob_rt)["found"]
        is False
    )


def test_findings_jp_evidence_cannot_span_corpus_file_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module, out_path = findings_fixture(
        tmp_path,
        monkeypatch,
        y_text="<p>甲乙</p>\n",
        findings=[
            {
                "file": "S1_01-01.xhtml",
                "line": 1,
                "quote": "甲乙",
                "jp_evidence": "断片あ断片い",
            }
        ],
        jp_text="<p>断片あ</p>\n",
    )
    second = out_path.parent / "jp" / VOL / "OEBPS/Text/S1_01-02.xhtml"
    second.write_text("<p>断片い</p>\n", encoding="utf-8")

    assert module.main() == 0
    verified = json.loads(out_path.read_text(encoding="utf-8"))[0]
    assert verified["jp_ok"] is False


def test_locator_side_y_uses_only_y_hits_for_jp_direct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    root = tmp_path / "repo"
    rel = Path("OEBPS/Text/S1_01-01.xhtml")
    for side, text in (("index-X/EPUB", "<p>旧词</p>\n"), ("EPUB", "<p>新词</p>\n")):
        source = root / side / VOL / rel
        source.parent.mkdir(parents=True)
        source.write_text(text, encoding="utf-8", newline="\n")
    aligned = root / "jp/.cache/bw_aligned/S1_01"
    aligned.mkdir(parents=True)
    (aligned.parent / "manifest.json").write_text(
        json.dumps({"S1_01": {"status": "pass", "units": 1}}), encoding="utf-8"
    )
    (aligned / "S1_01-01.xhtml").write_text("<p>日本語</p>\n", encoding="utf-8")
    source = root / "jp" / VOL / "text/page.html"
    source.parent.mkdir(parents=True)
    source.write_text("日本語", encoding="utf-8")
    needles = root / "needles.txt"
    needles.write_text("新词\n旧词\n", encoding="utf-8")
    module = load_module(
        "test_proof_locator", "scripts/proofreading_locate.py", monkeypatch
    )
    monkeypatch.setattr(module, "ROOT", root)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "proofreading_locate.py",
            "S1_01",
            str(needles),
            "--jp-root",
            str(root / "jp"),
            "--side",
            "y",
        ],
    )

    module.main()
    output = capsys.readouterr().out

    new_section, old_section = output.split("===== 旧词")
    assert "计数不重叠" in output and "上下文含重叠" in output
    assert len(module.find_contexts("甲甲甲", "甲甲")) == 2
    assert "===== 新词" in new_section
    assert "[JP直读] S1_01-01 L1 :: 日本語" in new_section
    assert "[JP直读]" not in old_section
    (aligned / "S1_01-01.xhtml").write_text("错行\n日本語\n", encoding="utf-8")
    assert not module.jp_direct(aligned, VOL, "新词", root / "EPUB")


def test_direct_uses_exact_chapter_and_skips_structural_exceptions(
    tmp_path, monkeypatch
):
    mod = load_module("direct_policy", "scripts/jp_align.py", monkeypatch)
    assert mod.unit_code("S1_01-02_Chapter.xhtml") == "S1_01-02"
    assert mod.unit_code("metadata-S1_01-02.opf") is None
    assert mod.unit_code("S1_01-02extra.xhtml") is None
    tools = tmp_path / "index-X/tools"
    tools.mkdir(parents=True)
    (tools / "alignment_rules.py").touch()
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    policy = types.ModuleType("alignment_rules")
    policy.__dict__.update(
        PAIR_RULES={"S1_01-02": "section-order", "S1_01-03": "right-wrapper"},
        TEXTUAL_IMAGE_HEADERS={"S1_01-01"},
    )
    monkeypatch.setitem(sys.modules, "alignment_rules", policy)
    for n in [1, 2, 3]:
        unit = f"S1_01-{n:02d}"
        (tmp_path / f"{unit}.xhtml").write_text("本文\n", encoding="utf-8")
        assert (mod.jp_at(tmp_path, unit, 1, 1) is not None) == (n == 3)


def test_locator_scans_conversion_corpus(tmp_path, monkeypatch):
    mod = load_module("locate_meta", "scripts/proofreading_locate.py", monkeypatch)
    for path in ("a.xhtml", "meta.opf", "a.ncx", "sub/a.xhtml", "skip.html"):
        f = tmp_path / VOL / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("甲", encoding="utf-8")
    counts = mod.corpus_counts(tmp_path, [mod.Needle("甲", None)])
    assert sum(counts["甲"].values()) == 4
    assert len(mod.vol_contexts(tmp_path, VOL, "甲")) == 4


def test_findings_exact_line_beats_earlier_hit_and_ambiguous_fallback(
    tmp_path, monkeypatch
):
    name = "S1_01-01.xhtml"
    module, path = findings_fixture(
        tmp_path,
        monkeypatch,
        x_text="ArsMagna\nars magna\n其他\n",
        y_text="ArsMagna\nArs Magna\n其他\n",
        findings=[
            {"line": i, "file": name, "quote": "ArsMagna", "jp_direct": {"line": 99}}
            for i in (2, 3)
        ],
    )
    aligned = path.parent / "jp/.cache/bw_aligned/S1_01"
    aligned.mkdir(parents=True)
    (aligned.parent / "manifest.json").write_text(
        '{"S1_01":{"status":"pass","units":1}}', encoding="utf-8"
    )
    (aligned / name).write_text("一\n二\n", encoding="utf-8")
    src = path.parent / "jp" / VOL / "text/original.html"
    src.parent.mkdir()
    src.write_text("一二", encoding="utf-8")
    assert module.main() == 0
    first, second = json.loads(path.read_text(encoding="utf-8"))
    assert first["found_at"] == 2 and first["x_same"] is False
    assert (
        second["quote_ambiguous"]
        and not second["quote_ok"]
        and second["x_same"] is None
    )
    assert all("jp_direct" not in row for row in (first, second))
    audit = load_rule_audit(monkeypatch)
    hit = {"vol": VOL, "rel": name, "line": 2, "x_text": "ars magna", "line_count": 3}
    assert audit.jp_for_hit(hit, {"S1_01": aligned}, set()) == {
        "status": "search_needed"
    }


@pytest.mark.parametrize(
    "rows,existing,common",
    [
        ([], ["甲\t丙\t"], []),
        (["甲\t丁\t"], ["原甲\t原丙\t", "新乙\t新甲\t"], []),
        (["甲\t丁\t"], [], ["(?<=原)丁\t戊\t"]),
        (["#甲\t丁\t"], [], []),
    ],
)
def test_apply_rejects_missing_or_displaced_hits(
    tmp_path, monkeypatch, rows, existing, common
):
    module, target = apply_fixture(
        tmp_path,
        monkeypatch,
        x_text="原甲 新乙 丁",
        target_rows=existing,
        candidate_rows=rows,
        common_rows=common,
    )
    if not rows:
        monkeypatch.setattr(sys, "argv", [*sys.argv, "--replace", "甲"])
    before = target.read_bytes()
    with pytest.raises(SystemExit):
        module.main()
    assert target.read_bytes() == before


def test_apply_tracks_shifts_and_deletion(tmp_path, monkeypatch):
    module, _ = apply_fixture(
        tmp_path,
        monkeypatch,
        x_text="前甲原乙原乙",
        target_rows=["前\t前缀\t"],
        candidate_rows=["甲\t\t", "乙\t丁丁\t"],
        common_rows=["丁\t丙\t"],
    )
    assert module.main() == 0


def test_findings_supports_raw_and_stripped_cross_line_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module, out_path = findings_fixture(
        tmp_path,
        monkeypatch,
        y_text="<p>甲<rt>A</rt>乙</p>\n<p>丙丁</p>\n<p>戊己</p>\n",
        findings=[
            {
                "file": "S1_01-01.xhtml",
                "line": 1,
                "quote": "丙丁</p>\n<p>戊己",
            },
            {
                "file": "S1_01-01.xhtml",
                "line": 1,
                "quote": "甲〔A〕乙丙丁",
            },
            {
                "file": "S1_01-01.xhtml",
                "line": 1,
                "quote": "甲A乙丙丁",
            },
        ],
    )

    assert module.main() == 0
    verified = json.loads(out_path.read_text(encoding="utf-8"))
    assert [f["quote_ok"] for f in verified] == [True, True, False]
    assert [f["found_at"] for f in verified] == [2, 1, None]
    assert [f["found_end"] for f in verified] == [3, 2, None]


def test_findings_cross_line_comparison_covers_every_physical_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module, out_path = findings_fixture(
        tmp_path,
        monkeypatch,
        y_text="<p>甲乙</p>\n<p>丙丁</p>\n",
        x_text="<p>甲乙</p>\n<p>丙不同的丁</p>\n",
        findings=[
            {
                "file": "S1_01-01.xhtml",
                "line": 1,
                "quote": "甲乙</p>\n<p>丙丁",
            }
        ],
    )

    assert module.main() == 0
    verified = json.loads(out_path.read_text(encoding="utf-8"))[0]
    assert verified["quote_ok"] is True
    assert (verified["found_at"], verified["found_end"]) == (1, 2)
    assert verified["x_same"] is False


def test_plan_chunks_marks_ruby_annotations(
    monkeypatch: pytest.MonkeyPatch,
):
    module = load_module(
        "test_proof_plan_chunks_ruby",
        "scripts/agent_proofread/plan_chunks.py",
        monkeypatch,
    )

    assert (
        module.strip_cn(
            "<p><ruby>空间移动<rt>Teleport</rt></ruby>与"
            "<ruby>普通人<rt>我们</rt></ruby></p>"
        )
        == "空间移动〔Teleport〕与普通人〔我们〕"
    )


def test_plan_chunks_filters_empty_html_title_from_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module = load_module(
        "test_proof_plan_chunks_empty_title",
        "scripts/agent_proofread/plan_chunks.py",
        monkeypatch,
    )
    raw_lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<!DOCTYPE html>",
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title></title></head><body>',
        '<h1 class="heading-main">第五章</h1>',
        "<p>正文</p>",
        "</body></html>",
    ]
    source = tmp_path / "S1_10-01_Chapter5.xhtml"
    source.write_text("\n".join(raw_lines) + "\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(module.jp_align, "unit_code", lambda _: "S1_10-01")
    monkeypatch.setattr(
        module.jp_align,
        "paired_lines",
        lambda *_: [
            "宣言",
            "DOCTYPE",
            "とある魔術の禁書目録(10)",
            "第五章",
            "本文",
            "終了",
        ],
    )

    lines = module.pair_lines(module.Part(source, 1, 6, 6), tmp_path, 0)

    assert not any(line.startswith("L3 ") for line in lines)
    assert "H L4 JP: 第五章" in lines
    assert "L5 CN: 正文" in lines


def test_plan_chunks_uses_physical_lines_and_emits_no_empty_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    module = load_module(
        "test_proof_plan_chunks",
        "scripts/agent_proofread/plan_chunks.py",
        monkeypatch,
    )
    source = tmp_path / "source.xhtml"
    source.write_text("<p>xx</p>\n", encoding="utf-8", newline="\n")
    blank = tmp_path / "blank.xhtml"
    blank.write_text("\n", encoding="utf-8", newline="\n")

    chunks = module.plan([source, blank], target=1)

    assert len(chunks) == 1
    assert chunks[0].chars > 0
    assert [(p.start, p.end, p.total) for p in chunks[0].parts] == [(1, 1, 1)]


def test_plan_chunks_does_not_grow_target_to_limit_chunk_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    monkeypatch.setattr("sync.lib_triage.git", lambda *args: b"reader deep\n")
    module = load_module(
        "test_proof_plan_chunks_fixed_target",
        "scripts/agent_proofread/plan_chunks.py",
        monkeypatch,
    )
    for i in range(12):
        (tmp_path / f"S1_01-{i + 1:02d}_Chapter{i + 1}.xhtml").write_text(
            "<p>xx</p>\n", encoding="utf-8"
        )
    monkeypatch.setattr(module, "resolve_text_dir", lambda _: ("VOL", tmp_path))
    monkeypatch.setattr(module, "content_files", lambda d: sorted(d.glob("*.xhtml")))
    monkeypatch.setattr(module.jp_align, "vol_code", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["plan_chunks.py", "VOL", "--target-chars", "2"])

    assert module.main() == 0

    output = capsys.readouterr().out
    assert "-> 12 块（目标 2 字符/块" in output
    assert "不修改任何文件" not in output
    assert "scratch" in output
    jobs = [
        json.loads(line) for line in output.splitlines()[:-1] if line.startswith("{")
    ]
    assert len(jobs) == 12 and all(t["option"] == "reader" for t in jobs)
    schema = json.loads(output.splitlines()[-1])
    assert "jp_evidence" in schema["properties"]["findings"]["items"]["required"]


def test_plan_chunks_rejects_foreign_repository_routes(tmp_path, monkeypatch, capsys):
    module = load_module(
        "test_plan_route_root", "scripts/agent_proofread/plan_chunks.py", monkeypatch
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "--local", "indexy.proofreadRoutes", "foreign"],
        cwd=tmp_path,
        check=True,
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["plan_chunks.py", "VOL"])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 2 and "本仓库根目录" in capsys.readouterr().err


def test_plan_chunks_has_no_chunk_count_cap(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    module = load_module(
        "test_proof_plan_chunks_help",
        "scripts/agent_proofread/plan_chunks.py",
        monkeypatch,
    )
    monkeypatch.setattr(sys, "argv", ["plan_chunks.py", "--help"])

    with pytest.raises(SystemExit) as exc_info:
        module.main()

    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "--max-chunks" not in module.__doc__
    assert "--max-chunks" not in help_text
    assert "40000" not in module.__doc__
    assert "40000" not in help_text
    assert "--target-chars" in help_text
