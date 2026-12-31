"""紧凑派发计划与按完整 schema 验收的新旧、正反及尺寸回归。"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[1]
VOL = "【S1_01】测试"
CODE = "S1_01"


@pytest.fixture
def modules(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return (
        importlib.import_module("agent_proofread.plan_chunks"),
        importlib.import_module("agent_proofread.review"),
    )


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def full_read(path: Path) -> dict:
    lines = path.read_text(encoding="utf8").splitlines()
    return {path.resolve().as_posix(): [[1, len(lines), sha("\n".join(lines))]]}


def build_inputs(
    modules,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    paired: bool,
    n_files: int = 3,
    lines_per_file: int = 12,
    target: int = 120,
):
    plan_chunks, review = modules
    y_root = (tmp_path / "repo/EPUB").resolve()
    text_dir = y_root / VOL / "OEBPS/Text"
    text_dir.mkdir(parents=True)
    files = []
    for i in range(1, n_files + 1):
        name = f"{CODE}-{i:02d}_Chapter{i}.xhtml"
        p = text_dir / name
        body = "\n".join(f"<p>第{i}文件第{j}行内容</p>" for j in range(lines_per_file))
        p.write_text(f"<html>\n{body}\n</html>\n", encoding="utf-8", newline="\n")
        files.append(p)

    monkeypatch.setattr(plan_chunks, "resolve_text_dir", lambda _: (VOL, text_dir))
    monkeypatch.setattr(
        plan_chunks, "content_files", lambda d: sorted(d.glob("*.xhtml"))
    )
    monkeypatch.setattr(plan_chunks.jp_align, "vol_code", lambda _: CODE)
    if paired:
        aligned_dir = tmp_path / "aligned"
        aligned_dir.mkdir()
        monkeypatch.setattr(
            plan_chunks.jp_align, "aligned_vols", lambda _: {CODE: aligned_dir}
        )
        monkeypatch.setattr(plan_chunks.jp_align, "unit_code", lambda _: f"{CODE}-01")
        monkeypatch.setattr(
            plan_chunks.jp_align,
            "paired_lines",
            lambda _dir, _unit, total: [f"原文{i + 1}" for i in range(total)],
        )
    else:
        monkeypatch.setattr(plan_chunks.jp_align, "aligned_vols", lambda _: {})
        monkeypatch.setattr(review, "Y", y_root)
    return text_dir, files


def receipt_for(
    folder: Path, plan: dict, index: int, y_root: Path | None = None
) -> dict:
    task = copy.deepcopy(plan["tasks"][index])
    n = index + 1
    name, lo, _hi = plan["scopes"][index][0]
    result = {
        "findings": [
            {
                "file": name,
                "line": lo,
                "category": "错字",
                "issue": "错别字",
                "jp_evidence": None,
                "quote": "错字",
                "suggestion": "正字",
            }
        ],
        "stats": {"note": ""},
    }
    if plan["paired"]:
        reads = full_read(folder / f"chunk-{n:02d}.txt")
    else:
        reads = {}
        assert y_root is not None
        for part_name, _lo, _hi in plan["scopes"][index]:
            p = (y_root / plan["vol"] / "OEBPS/Text" / part_name).resolve()
            reads.update(full_read(p))
    return {
        "id": f"child-{n}",
        "model": "reader",
        "task": task,
        "result": result,
        "instructions": [plan["template"]],
        "reads": reads,
    }


def compact(doc) -> int:
    return len(
        json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf8")
    )


def test_new_paired_plan_compact_and_goal_contract(modules, monkeypatch, tmp_path):
    plan_chunks, _review = modules
    _text_dir, _files = build_inputs(
        modules, monkeypatch, tmp_path, paired=True, n_files=4, target=100
    )
    folder = (tmp_path / "round").resolve()
    folder.mkdir()
    plan = plan_chunks.make_plan(CODE, 100, 2, folder)

    assert plan["paired"] is True
    full_schema = plan["output_schema"]
    finding_item = full_schema["properties"]["findings"]["items"]
    assert set(finding_item["required"]) == {
        "file",
        "line",
        "category",
        "quote",
        "issue",
        "jp_evidence",
    }
    assert set(finding_item["properties"]) == {*finding_item["required"], "suggestion"}
    template = plan_chunks.TEMPLATE.read_text(encoding="utf-8")
    assert plan["template"] == sha(template.strip())

    for i, task in enumerate(plan["tasks"], 1):
        # 不含 context，可直接作为 delegate_task 的 task 原样提交。
        assert set(task) == {"goal", "output_schema"}
        transport = task["output_schema"]
        jsonschema.Draft202012Validator.check_schema(transport)
        assert transport != full_schema
        assert transport["required"] == ["findings", "stats"]
        assert (
            transport["properties"]["findings"]["items"]["required"]
            == finding_item["required"]
        )
        assert "不读 index-X" in task["goal"] and "--side y" in task["goal"]
        assert compact(transport) < compact(full_schema)
        # 传输 schema 本身有效且可校验一份最小合法结果。
        jsonschema.validate({"findings": [], "stats": {"note": ""}}, transport)

        chunk_path = (folder / f"chunk-{i:02d}.txt").resolve().as_posix()
        assert chunk_path in task["goal"]
        assert "\\" not in task["goal"]
        # 生产 delegate_task 的模板标记与占位检查不能拦截 goal。
        assert "{" not in task["goal"] and "<" not in task["goal"]
        assert (
            "skill_view" in task["goal"] and "chapter-agent-prompt.md" in task["goal"]
        )
        assert "【S1_01】" in task["goal"]

    assert compact(plan["tasks"]) < compact(
        [dict(t, output_schema=full_schema) for t in plan["tasks"]]
    )


def test_initial_reader_limit_keeps_source_lines_and_requires_continuations(
    modules, monkeypatch, tmp_path
):
    planner, review = modules
    _, (page,) = build_inputs(modules, monkeypatch, tmp_path, paired=True, n_files=1)
    page.write_text(
        "<p>短</p>\n<h1>" + "汉" * 300 + "</h1>\n<p>末</p>\n", encoding="utf8"
    )
    jp = ["短", "あ い　" * 100, "終"]
    monkeypatch.setattr(planner.jp_align, "paired_lines", lambda *_: jp)
    folder = tmp_path / "round"
    folder.mkdir()
    original = planner.make_plan(CODE, 100, 1, folder)
    assert "line_chars" not in original
    paths = sorted(folder.glob("chunk-*.txt"))
    before = [path.read_text(encoding="utf8").splitlines() for path in paths]
    plan = planner.make_plan(CODE, 100, 1, folder, line_chars=120)
    assert plan["line_chars"] == 120
    assert plan["scopes"] == original["scopes"] and len(paths) == 3
    assert planner.make_plan(CODE, 100, 1, folder, line_chars=120, verify=True) == plan
    with pytest.raises(ValueError, match="漂移"):
        planner.make_plan(CODE, 100, 1, folder, verify=True)
    for i, path in enumerate(paths):
        rows = path.read_text(encoding="utf8").splitlines()
        assert max(map(len, rows)) <= 120
        prefix = "+ " if i == 1 else "ctx + "
        joined = []
        for row in rows:
            if row.startswith(prefix):
                joined[-1] += row[len(prefix) :]
            elif not row.startswith("#"):
                joined.append(row)
        assert joined == [row for row in before[i] if not row.startswith("#")]
        receipt = receipt_for(folder, plan, i)
        assert review.validate(folder, plan, receipt) == i + 1
        # 只缺一行折出的内容：主区间不放过，ctx 不转为必读正文。
        skip = next(j for j, row in enumerate(rows) if row.startswith(prefix))
        receipt["reads"][path.resolve().as_posix()] = [
            [1, skip, sha("\n".join(rows[:skip]))],
            [skip + 2, len(rows), sha("\n".join(rows[skip + 1 :]))],
        ]
        if i == 1:
            with pytest.raises(ValueError, match="阅读覆盖缺口"):
                review.validate(folder, plan, receipt)
        else:
            assert review.validate(folder, plan, receipt) == i + 1
    with pytest.raises(ValueError, match="行长"):
        planner.make_plan(CODE, 100, 1, folder, line_chars=5)


def test_new_unpaired_goal_has_abs_paths_and_line_ranges(
    modules, monkeypatch, tmp_path
):
    plan_chunks, _review = modules
    text_dir, files = build_inputs(
        modules,
        monkeypatch,
        tmp_path,
        paired=False,
        n_files=3,
        lines_per_file=9,
        target=20,
    )
    folder = (tmp_path / "round-unpaired").resolve()
    folder.mkdir()
    plan = plan_chunks.make_plan(CODE, 20, 1, folder)

    assert plan["paired"] is False
    assert "output_schema" in plan
    for task, parts in zip(plan["tasks"], plan["scopes"], strict=True):
        assert "context" not in task
        assert "\\" not in task["goal"]
        assert "第 " in task["goal"] and " 行" in task["goal"]
        assert "不读 index-X" in task["goal"] and "--side y" in task["goal"]
        for name, lo, hi in parts:
            p = (text_dir / name).resolve().as_posix()
            assert f"{p} 第 {lo}-{hi} 行" in task["goal"]
    # 主区间拼接无缝覆盖全部正文行。
    covered = sorted(
        (name, line)
        for parts in plan["scopes"]
        for name, lo, hi in parts
        for line in range(lo, hi + 1)
    )
    expected = sorted(
        (p.name, line)
        for p in files
        for line in range(1, len(p.read_text(encoding="utf8").splitlines()) + 1)
    )
    assert covered == expected


def test_validate_new_unpaired_plan_coverage_and_scope(modules, monkeypatch, tmp_path):
    plan_chunks, review = modules
    build_inputs(modules, monkeypatch, tmp_path, paired=False, n_files=2, target=40)
    folder = (tmp_path / "round-unpaired-v").resolve()
    folder.mkdir()
    plan = plan_chunks.make_plan(CODE, 40, 1, folder)
    y_root = review.Y.resolve()
    rec = receipt_for(folder, plan, 0, y_root=y_root)

    # 回执只读主区间片段（连续段 sha256 口径），不以全文整读代替校验。
    part_reads = {}
    for name, lo, hi in plan["scopes"][0]:
        p = (y_root / plan["vol"] / "OEBPS/Text" / name).resolve()
        all_lines = p.read_text(encoding="utf8").splitlines()
        part_reads[p.as_posix()] = [[lo, hi, sha("\n".join(all_lines[lo - 1 : hi]))]]
    rec["reads"] = part_reads
    assert review.validate(folder, plan, rec) == 1

    # 目标绝对路径与 goal 内路径一致，符合导出器 goal 子串过滤口径。
    for path_key in rec["reads"]:
        assert path_key in rec["task"]["goal"]

    gap = copy.deepcopy(rec)
    first = next(iter(gap["reads"]))
    lo, hi, _ = gap["reads"][first][0]
    line = Path(first).read_text(encoding="utf8").splitlines()[lo - 1]
    gap["reads"][first] = [[lo, lo, sha(line)]] if lo < hi else []
    with pytest.raises(ValueError, match="阅读覆盖"):
        review.validate(folder, plan, gap)
    with pytest.raises(ValueError, match="行长.*xhtml"):
        plan_chunks.make_plan(CODE, 40, 1, folder, line_chars=8)


def test_exporter_matching_contract_for_wave_subsets(modules, monkeypatch, tmp_path):
    plan_chunks, _review = modules
    build_inputs(modules, monkeypatch, tmp_path, paired=True, n_files=4, target=80)
    folder = (tmp_path / "round-exp").resolve()
    folder.mkdir()
    plan = plan_chunks.make_plan(CODE, 80, 2, folder)
    # 导出器按 goal 与 context.get 匹配计划项，允许精简 schema 差异，按 goal 过滤 reads。
    submitted = [copy.deepcopy(t) for t in plan["tasks"][1:3]]
    plan_tasks = plan["tasks"]
    for task in submitted:
        matches = [
            i
            for i, t in enumerate(plan_tasks, 1)
            if t["goal"] == task["goal"] and t.get("context") == task.get("context")
        ]
        assert len(matches) == 1
    for rec in [receipt_for(folder, plan, i) for i in range(len(plan["tasks"]))]:
        for path_key in rec["reads"]:
            assert path_key in rec["task"]["goal"].replace("\\", "/")


def test_show_outputs_copyable_tasks(modules, monkeypatch, tmp_path, capsys):
    plan_chunks, _review = modules
    build_inputs(modules, monkeypatch, tmp_path, paired=True, n_files=3, target=60)
    folder = (tmp_path / "round-show").resolve()
    folder.mkdir()
    plan = plan_chunks.make_plan(CODE, 60, 2, folder)
    plan_chunks.show(plan)
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert f"-> {len(plan['tasks'])} 块" in lines[0]
    parsed = [json.loads(line) for line in lines if line.startswith('{"goal":')]
    assert parsed == plan["tasks"]
    # 完整 output_schema 在 show 中至多公共说明出现一次，不逐任务重复。
    full_compact = json.dumps(
        plan["output_schema"], ensure_ascii=False, separators=(",", ":")
    )
    assert out.count(full_compact) == 1


def test_validate_new_plan_uses_full_schema_and_keeps_all_checks(
    modules, monkeypatch, tmp_path
):
    plan_chunks, review = modules
    build_inputs(modules, monkeypatch, tmp_path, paired=True, n_files=3, target=100)
    folder = (tmp_path / "round-v").resolve()
    folder.mkdir()
    plan = plan_chunks.make_plan(CODE, 100, 2, folder)
    base = receipt_for(folder, plan, 0)

    assert review.validate(folder, plan, copy.deepcopy(base)) == 1

    # 缺项在传输时拦截；能过传输的枚举错误仍须被 collect 拒绝。
    bad_full = copy.deepcopy(base)
    del bad_full["result"]["findings"][0]["issue"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad_full["result"], bad_full["task"]["output_schema"])
    with pytest.raises(ValueError, match="schema"):
        review.validate(folder, plan, bad_full)
    bad_full = copy.deepcopy(base)
    bad_full["result"]["findings"][0]["category"] = "未知"
    jsonschema.validate(bad_full["result"], bad_full["task"]["output_schema"])
    with pytest.raises(ValueError, match="schema"):
        review.validate(folder, plan, bad_full)

    # 2. 篡改或缺失回执中的 output_schema 也不放宽完整校验。
    for schema_override in (None, {}):
        rec = copy.deepcopy(base)
        if schema_override is None:
            rec["task"].pop("output_schema")
        else:
            rec["task"]["output_schema"] = schema_override
        assert review.validate(folder, plan, rec) == 1
        rec["result"] = {"findings": [], "stats": {}}
        with pytest.raises(ValueError, match="schema"):
            review.validate(folder, plan, rec)

    # 3. 模板实读、阅读覆盖、主区间、日文依据、身份与归属检查均不跳过。
    mutations = [
        (lambda r: r.update(instructions=[]), "模板"),
        (lambda r: r.update(reads={}), "阅读覆盖"),
        (
            lambda r: r["reads"].update({"C:\\repo\\index-X\\docs\\rulings.md": []}),
            "初读越界",
        ),
        (lambda r: r["result"]["findings"][0].update(line=9999), "主区间"),
        (
            lambda r: r["result"]["findings"][0].update(
                category="误译存疑", jp_evidence=" "
            ),
            "日文依据",
        ),
        (lambda r: r.update(model=" "), "model"),
        (lambda r: r["task"].update(context="多余上下文"), "不属于本轮"),
    ]
    for mutate, expected_msg in mutations:
        rec = copy.deepcopy(base)
        mutate(rec)
        with pytest.raises(ValueError, match=expected_msg):
            review.validate(folder, plan, rec)


def test_validate_old_plan_uses_its_per_task_schema_and_context(modules, tmp_path):
    _plan_chunks, review = modules
    folder = tmp_path.resolve()
    lines = ["# 头", "L1 CN: 甲", "L1 JP: あ"]
    chunk = folder / "chunk-01.txt"
    chunk.write_text("\n".join(lines) + "\n", encoding="utf-8")
    full = {"type": "object", "required": ["findings", "stats", "legacy_extra"]}
    plan = {
        "vol": VOL,
        "paired": True,
        "template": "a" * 64,
        "scopes": [[["S1_01-01.xhtml", 1, 1]]],
        "tasks": [{"goal": "旧 goal", "context": "旧 context", "output_schema": full}],
    }
    rec = receipt_for(folder, plan, 0)
    rec["result"]["legacy_extra"] = "旧计划特有字段"
    assert review.validate(folder, plan, rec) == 1

    # 新计划的宽松结果不满足旧计划原 schema，不能借新逻辑放行。
    wrong = copy.deepcopy(rec)
    wrong["result"].pop("legacy_extra")
    with pytest.raises(ValueError, match="schema"):
        review.validate(folder, plan, wrong)

    # 旧计划回执漏传 schema 仍按其原 schema 验收；context 不匹配则拒绝。
    no_schema = copy.deepcopy(rec)
    no_schema["task"].pop("output_schema")
    assert review.validate(folder, plan, no_schema) == 1

    bad_ctx = copy.deepcopy(rec)
    bad_ctx["task"]["context"] = "别的上下文"
    with pytest.raises(ValueError, match="不属于本轮"):
        review.validate(folder, plan, bad_ctx)


def test_merge_accepts_new_plan_receipts_in_waves(modules, monkeypatch, tmp_path):
    plan_chunks, review = modules
    build_inputs(modules, monkeypatch, tmp_path, paired=True, n_files=3, target=100)
    folder = (tmp_path / "round-merge").resolve()
    folder.mkdir()
    plan = plan_chunks.make_plan(CODE, 100, 2, folder)
    assert len(plan["tasks"]) >= 2

    r0 = receipt_for(folder, plan, 0)
    w1 = folder / "wave1.json"
    w1.write_text(json.dumps([r0], ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="缺块"):
        review.merge(folder, plan, [w1])

    rest = [receipt_for(folder, plan, i) for i in range(1, len(plan["tasks"]))]
    w2 = folder / "wave2.json"
    w2.write_text(json.dumps(rest, ensure_ascii=False), encoding="utf-8")
    findings, records = review.merge(folder, plan, [w2])
    assert len(records) == len(plan["tasks"])
    assert len(findings) == len(plan["tasks"])
