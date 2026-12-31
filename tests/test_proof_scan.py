"""preview 全语料扫描、前置核验与管道位置投射的针对性回归。"""

from __future__ import annotations

import importlib
import random
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
import regex

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

ar = importlib.import_module("agent_proofread.apply_rules")
batch = importlib.import_module("agent_proofread.batch")
x2y = importlib.import_module("sync.x2y")

HEADER = "旧\t新\t注释\n"
VOL1 = "【S1_01】甲"
VOL2 = "【S1_02】乙"
REL1 = f"{VOL1}/OEBPS/Text/S1_01-01_Test.xhtml"
REL2 = f"{VOL2}/OEBPS/Text/S1_02-01_Test.xhtml"
F1 = "S1_01-01_Test.xhtml"
F2 = "S1_02-01_Test.xhtml"

DEFAULT_X1 = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><body>\n'
    "<p>前错字错字旧字</p>\n"
    "<p>共用</p>\n"
    "<p>同文</p>\n"
    "<p>同文</p>\n"
    "</body></html>\n"
)
DEFAULT_X2 = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><body>\n'
    "<p>另卷共用</p>\n"
    "</body></html>\n"
)


class FakeSources:
    def __init__(self, jp_lines, page_texts, exempt=()):
        self.aligned = {}
        self._jp_lines = jp_lines
        self._page_texts = page_texts
        self.pages = {code: [f"{code}/page.xhtml"] for code in page_texts}
        self.exempt = set(exempt)

    def page_texts(self, code):
        return self._page_texts.get(code, {})

    def contains(self, code, fragment, page=None):
        pages = self.page_texts(code)
        if page is not None:
            return bool(fragment) and fragment in pages.get(page, "")
        return bool(fragment) and any(fragment in text for text in pages.values())

    def lines(self, rel):
        x = (batch.X / rel).read_text(encoding="utf8").splitlines()
        y = (batch.Y / rel).read_text(encoding="utf8").splitlines()
        return x, y, self._jp_lines.get(rel)

    def contexts(self, code, word, page=None):
        for name, text in self.page_texts(code).items():
            if (page is None or name == page) and word in text:
                yield name, text


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    for vol, name, text in (
        (VOL1, F1, DEFAULT_X1),
        (VOL2, F2, DEFAULT_X2),
    ):
        p = root / "index-X/EPUB" / vol / "OEBPS/Text" / name
        p.parent.mkdir(parents=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    (root / "rules").mkdir()
    (root / "rules/_common.tsv").write_text(HEADER + "旧字\t旧词\t\n", encoding="utf-8")
    (root / f"rules/{VOL1}.tsv").write_text(HEADER + "前\t开头\t\n", encoding="utf-8")
    monkeypatch.setattr(x2y, "ROOT", root)
    monkeypatch.setattr(x2y, "RULES_DIR", root / "rules")
    monkeypatch.setattr(x2y, "ensure_x", lambda: None)
    monkeypatch.setattr(ar, "ROOT", root)
    monkeypatch.setattr(batch, "ROOT", root)
    monkeypatch.setattr(batch, "X", root / "index-X/EPUB")
    monkeypatch.setattr(batch, "Y", root / "EPUB")
    _sync_y(root)

    folder = root / ".triage/round"
    (folder / "candidates").mkdir(parents=True)

    def sources(jp1=None, jp2=None, pages=None):
        if jp1 is None:
            jp1 = [
                '<html xmlns="http://www.w3.org/1999/xhtml"><body>',
                "<p>前誤字</p>",
                "<p>共有</p>",
                "<p>いる、と思う</p>",
                "<p>いる。と思う</p>",
                "</body></html>",
            ]
        if jp2 is None:
            jp2 = [
                '<html xmlns="http://www.w3.org/1999/xhtml"><body>',
                "<p>共有</p>",
                "</body></html>",
            ]
        if pages is None:
            pages = {
                "S1_01": {"text/page.xhtml": "\n".join(jp1)},
                "S1_02": {"text/page.xhtml": "\n".join(jp2)},
            }
        return FakeSources({REL1: jp1, REL2: jp2}, pages)

    return root, folder, sources


def _sync_y(root):
    pipeline = x2y.load_rules()
    for vol in (VOL1, VOL2):
        for p in (root / "index-X/EPUB" / vol).rglob("*.xhtml"):
            out = x2y.apply_rules(vol, p.read_text(encoding="utf-8"), pipeline)
            q = root / "EPUB" / p.relative_to(root / "index-X/EPUB")
            q.parent.mkdir(parents=True, exist_ok=True)
            q.write_text(out, encoding="utf-8", newline="\n")


def write_candidates(folder, section_name, rows):
    body = "".join("\t".join(r) + "\n" for r in rows)
    (folder / f"candidates/{section_name}.tsv").write_text(
        HEADER + body, encoding="utf-8"
    )


def simulate(folder, doc, sources):
    tables, _ = batch.sheet.read(folder, {"vol": VOL1}, doc, [])
    return batch.simulate(folder, doc, sources, tables)


def test_replay_keeps_unassigned_context_edits_together_per_section(env, tmp_path):
    replay = importlib.import_module("replay_proof_packs")
    root, folder, make_sources = env
    # 两卷各有一对定界与邻文，卷内顺序均可执行。按单行轮转会凭空造出 01↔02。
    (batch.X / REL2).write_text(DEFAULT_X2.replace("共用", "异文"), encoding="utf8")
    _sync_y(root)
    first, second = "错字错字(?=旧字)", "另卷(?=异文)"
    original = (
        batch.sheet.HEADER + "\n"
        f"P@S1_01\t{first}\t正字\t誤字\t改\n"
        f"P@S1_02\t{second}\t他卷\t共有\t改\n"
        "P@S1_02\t异文\t新文\t共有\t改\n"
        "P@S1_01\t旧字\t新字\t誤字\t改\n"
    ).encode()
    (folder / "edits.tsv").write_bytes(original)
    controls = dict(replay.packs.EMPTY, bounds={first: "错字错字", second: "另卷"})
    (folder / "decisions.json").write_bytes(replay.encode(controls))
    plan, sources = {"vol": VOL1, "scopes": []}, make_sources()
    packets = {name: replay.packs.Packet(name, [], set(), b"") for name in ("01", "02")}
    parts, order, stats = replay.split(folder, plan, packets, [], sources, tmp_path)
    assert stats["unassigned_P"] == 4
    assert replay.packs.combine(parts, [], order=order)[0] == original
    assert sorted([e.section for e in part.entries] for part in parts) == [
        ["S1_01", "S1_01"],
        ["S1_02", "S1_02"],
    ]
    raw, doc, _, _ = replay.packs.combine(sorted(parts, key=lambda p: p.name), [])
    tables, _ = batch.sheet.read(folder, plan, doc, [], sources=sources, edited=raw)
    assert len(batch.simulate(folder, doc, sources, tables)["hits"]) == 4


def base_doc(**extra):
    return {"accept": [1], "reject": {}, "replace": {}, **extra}


def reference_project_spans(path, original, seq, spans, *, baseline=False):
    """逐规则逐处投影的独立参考，覆盖早先规则改变长度、回溯引用与零宽匹配。"""
    content = original
    fired = set(spans) if baseline else set()
    for section, old, new in seq:
        edits = []

        def replace(match, new=new, edits=edits):
            value = match.expand(new)
            if value != match.group():
                edits.append((*match.span(), len(value) - len(match.group())))
            return value

        content = regex.sub(old, replace, content)
        key = (section, old)
        if not baseline and key in spans:
            if [(a, b) for a, b, _ in edits] != spans[key]:
                sys.exit(f"{path.name}: {old} 实际触发位置与 X 不一致")
            fired.add(key)
        if not edits:
            continue
        for key, locations in spans.items():
            for i, (start, end) in enumerate(locations):
                shift = growth = 0
                for a, b, delta in edits:
                    if b <= start:
                        shift += delta
                    elif a >= end:
                        break
                    elif key in fired and start <= a and b <= end:
                        growth += delta
                    else:
                        sys.exit(
                            f"{path.name}: {key} 的位置与规则 {old} 交叠，请扩大候选上下文"
                        )
                locations[i] = (start + shift, end + shift + growth)
    if set(spans) != fired:
        sys.exit(f"{path.name}: 候选未进入管道 {set(spans) - fired}")
    return content


# --- 字面识别与逐处守卫 ---


def test_is_literal_only_accepts_plain_strings():
    for text in ("错字", "あいうえお", "abc123", "「引文」"):
        assert ar.is_literal(text)
    for text in ("a+", r"\d", "a.b", "(a)", "a|b", "[ab]", "a{2}", r"a\+", "a\nb", ""):
        assert not ar.is_literal(text)


def test_pure_literal_positions_match_direct_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "ROOT", tmp_path)
    for vol, text in (("【S1_01】甲", "x错字y\n错字"), ("【S1_02】乙", "无")):
        p = tmp_path / "index-X/EPUB" / vol / "OEBPS/Text/t.xhtml"
        p.parent.mkdir(parents=True)
        p.write_text(text, encoding="utf-8")
    groups = {"【S1_01】甲": [("错字", "正字", "")]}
    out = list(ar.scan_candidates(groups, {}))
    assert len(out) == 2 and not out[1][3]
    raw = out[0][2]
    expected = [(m.start(), m.end()) for m in regex.finditer("错字", raw)]
    assert out[0][3][("【S1_01】甲", "错字")] == expected


def test_regex_and_bounds_guards_cover_non_target_volumes(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "ROOT", tmp_path)
    p1 = tmp_path / "index-X/EPUB/【S1_01】甲/OEBPS/Text/t.xhtml"
    p1.parent.mkdir(parents=True)
    p2 = tmp_path / "index-X/EPUB/【S1_02】乙/OEBPS/Text/t.xhtml"
    p2.parent.mkdir(parents=True)
    # r"x(?=y)" 在 VOL1 不出现；在 VOL2 匹配非字面位置。
    p1.write_text("<p>没有目标</p>\n", encoding="utf-8")
    p2.write_text("<p>xy 而非字面</p>\n", encoding="utf-8")
    groups = {"【S1_01】甲": [(r"x(?=y)", "X", "")]}
    with pytest.raises(SystemExit, match="正则守卫失败") as exc:
        for _ in ar.scan_candidates(groups, {}):
            pass
    assert "【S1_02】" in str(exc.value)

    # 定界式在非目标卷匹配到不同片段，同样不得漏检。
    p1.write_text("<p>【甲】</p>\n", encoding="utf-8")
    p2.write_text("<p>【乙】</p>\n", encoding="utf-8")
    old = r"【.+?】"
    groups = {"【S1_01】甲": [(old, "X", "")]}
    with pytest.raises(SystemExit, match="定界式未匹配指定片段") as exc:
        for _ in ar.scan_candidates(groups, {("【S1_01】甲", old): "【甲】"}):
            pass
    assert "【S1_02】" in str(exc.value)


# --- project_spans 等价性与位置守卫 ---


@pytest.mark.parametrize("baseline", [False, True])
def test_project_spans_matches_reference_fuzz(tmp_path, baseline):
    rng = random.Random(20261226)
    path = tmp_path / "f.xhtml"
    literal_pool = ["ab", "cd", "bc"]
    regex_pool = ["ab", "cd", "a", "z*", r"(a)b", r"\n"]
    for case in range(120):
        raw = "".join(rng.choice("abcdz\n") for _ in range(rng.randint(10, 60)))
        seq = []
        for _ in range(rng.randint(1, 5)):
            old = rng.choice(regex_pool)
            choices = ["X", "YY", "长替换文本", ""] + (
                [r"\1Z"] if old == "(a)b" else []
            )
            seq.append((rng.choice(["V", "*"]), old, rng.choice(choices)))
        seq = list(dict.fromkeys(seq))
        spans = {}
        if baseline:
            for i in range(rng.randint(0, 3)):
                lit = rng.choice(literal_pool)
                locs = [m.span() for m in regex.finditer(regex.escape(lit), raw)]
                spans[(rng.choice(["V", "*"]), lit)] = locs
        else:
            # 非 baseline：取 seq 中实际存在的字面规则键，位置为 X 字面命中。
            literal_rules = [s for s in seq if s[1] in literal_pool]
            for s in literal_rules:
                spans[(s[0], s[1])] = [
                    m.span() for m in regex.finditer(regex.escape(s[1]), raw)
                ]
        results = []
        for fn in (reference_project_spans, ar.project_spans):
            sp = {k: v.copy() for k, v in spans.items()}
            try:
                results.append(("ok", fn(path, raw, seq, sp, baseline=baseline), sp))
            except SystemExit as e:
                results.append(("exit", e.code, sp))
        assert results[0] == results[1], f"case {case}: {results}"


def test_project_spans_rejects_intermediate_hit_on_empty_x_span(tmp_path):
    path = tmp_path / "f.xhtml"
    raw = "<p>原料</p>\n"
    seq = [("V", "原料", "新造"), ("V", "新造", "成品")]
    spans = {("V", "原料"): [(3, 5)], ("V", "新造"): []}
    with pytest.raises(SystemExit, match="实际触发位置与 X 不一致"):
        ar.project_spans(path, raw, seq, spans)


# --- simulate 前置核验 ---


def test_same_chinese_two_lines_jp_punctuation_prechecked_before_replay(
    env, monkeypatch
):
    _, folder, make_sources = env
    sources = make_sources()
    write_candidates(
        folder, "S1_01", [("同文", "异文", "原文「いる、と思う」；统一标点。")]
    )
    # 第 5 行 JP 为「いる。と思う」，不含所引「いる、と思う」，但页内第 4 行含有。
    monkeypatch.setattr(
        batch, "changes", lambda *a, **k: pytest.fail("前置失败不应回放")
    )
    with pytest.raises(ValueError) as exc:
        simulate(folder, base_doc(), sources)
    msg = str(exc.value)
    assert "日文依据未在原文页和对应行核实" in msg
    assert f"{REL1}:5" in msg and f"{REL1}:4" not in msg


def test_precheck_reports_all_bad_positions_and_cross_volume_together(env, monkeypatch):
    root, folder, make_sources = env
    # 越卷：S1_01 分卷候选「错字」也落到 S1_02；同时本卷第 2 行 JP 依据不符。
    p2 = root / "index-X/EPUB" / VOL2 / "OEBPS/Text" / F2
    p2.write_text(
        p2.read_text(encoding="utf-8").replace("另卷", "前错字"),
        encoding="utf-8",
        newline="\n",
    )
    write_candidates(folder, "S1_01", [("错字", "正字", "原文「誤字」；改。")])
    sources = make_sources(
        jp1=[
            '<html xmlns="http://www.w3.org/1999/xhtml"><body>',
            "<p>ずれ</p>",
            "<p>共有</p>",
            "<p>いる、と思う</p>",
            "<p>いる。と思う</p>",
            "</body></html>",
        ]
    )
    # 页内含「誤字」使 sources.contains 通过，但第 2 行 JP 不含「誤字」→ 检验对应行核验。
    sources._page_texts["S1_01"]["text/page.xhtml"] += "\n誤字在别行"
    monkeypatch.setattr(
        batch, "changes", lambda *a, **k: pytest.fail("前置失败不应进入 changes 回放")
    )
    with pytest.raises(ValueError) as exc:
        simulate(folder, base_doc(), sources)
    msg = str(exc.value)
    assert "归属待裁决" in msg and VOL2 in msg and f"{F2}:2" in msg
    assert "日文依据未在原文页和对应行核实" in msg and f"{REL1}:2" in msg


def test_locate_override_passes_precheck_and_exempt_reason_checked(env, monkeypatch):
    _, folder, make_sources = env
    # 对齐行错位（JP 第 2 行不是誤字），用 locate 指定原文页后应通过。
    jp1 = [
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>',
        "<p>ずれ</p>",
        "<p>共有</p>",
        "<p>いる、と思う</p>",
        "<p>いる。と思う</p>",
        "</body></html>",
    ]
    sources = make_sources(
        jp1=jp1,
        pages={"S1_01": {"text/page.xhtml": "誤字 共有 いる、と思う"}},
    )
    write_candidates(folder, "S1_01", [("错字", "正字", "原文「誤字」；订正。")])
    doc = base_doc(locate={f"{F1}:2": "text/page.xhtml"})
    result = simulate(folder, doc, sources)
    assert len(result["rules"]) == 1 and result["hits"]

    # 豁免卷无原文页时，注释理由不能为空。
    sources_exempt = FakeSources({REL1: None}, {}, exempt={"S1_01"})
    write_candidates(folder, "S1_01", [("错字", "正字", "")])
    with pytest.raises(ValueError, match="豁免卷修订理由"):
        simulate(folder, base_doc(), sources_exempt)
    write_candidates(folder, "S1_01", [("错字", "正字", "无原文豁免：字形讹误")])
    assert simulate(folder, base_doc(), sources_exempt)["hits"]


def test_simulate_preserves_deleted_rule_no_hit_file_check(env):
    root, folder, make_sources = env
    (root / f"rules/{VOL1}.tsv").write_text(
        HEADER + "前\t开头\t\n旧甲\t旧乙\t\n", encoding="utf-8"
    )
    extra = root / "index-X/EPUB" / VOL1 / "OEBPS/Text/S1_01-02_Extra.xhtml"
    extra.write_text("<html><body>旧甲</body></html>\n", encoding="utf-8")
    _sync_y(root)
    write_candidates(folder, "S1_01", [("错字", "正字", "原文「誤字」；改。")])
    doc = base_doc(replace={"S1_01": ["旧甲"]})
    with pytest.raises(ValueError, match="变化没有对应 X 命中"):
        simulate(folder, doc, make_sources())


def test_simulate_rejects_candidate_rewritten_by_later_rule(env):
    root, folder, make_sources = env
    # 基线通用规则「后续词→终态词」排在分卷候选之后，候选 new 会被后续规则再改写。
    (root / "rules/_common.tsv").write_text(
        HEADER + "旧字\t旧词\t\n后续词\t终态词\t\n", encoding="utf-8"
    )
    _sync_y(root)
    write_candidates(folder, "S1_01", [("错字", "后续词", "原文「誤字」；改。")])
    with pytest.raises(ValueError, match="候选无独立修订或终态不符"):
        simulate(folder, base_doc(), make_sources())


def test_simulate_success_double_simulation_and_files(env):
    root, folder, make_sources = env
    write_candidates(folder, "S1_01", [("错字", "正字", "原文「誤字」；订正。")])
    write_candidates(folder, "_common", [("共用", "共通", "原文「共有」；术语。")])
    result = simulate(folder, base_doc(), make_sources())
    # 错字在 VOL1 第 2 行两处、共用 在 VOL1 第 3 行一处 + VOL2 第 2 行一处 → 4 次命中、3 行变更。
    assert len(result["hits"]) == 4
    assert {h["rule"] for h in result["hits"]} == {1, 2}
    assert {(r["path"], r["line"]) for r in result["rows"]} == {
        (REL1, 2),
        (REL1, 3),
        (REL2, 2),
    }
    digests = {k: v for k, v in result["files"].items() if k.startswith("EPUB/")}
    assert set(digests) == {f"EPUB/{REL1}", f"EPUB/{REL2}"}
    assert [r["after"] for r in result["rows"] if r["path"] == REL1] == [
        "<p>开头正字正字旧词</p>",
        "<p>共通</p>",
    ]
    assert (root / "index-X/EPUB" / REL1).read_text(encoding="utf-8") == DEFAULT_X1


def test_local_problems_collected_before_corpus_scan(env, monkeypatch):
    _, folder, make_sources = env
    bad = folder / "candidates/S1_01.tsv"
    bad.write_text(
        HEADER.rstrip()
        + "\t来源\n前\t前缀\t原文「前」；改。\tP\n共用\t共用左右\t原文「共有」；改。\t1\n",
        encoding="utf8",
    )
    f = {
        "file": F1,
        "line": 3,
        "quote": "共用",
        "quote_ok": True,
        "found_at": 3,
        "found_end": 3,
    }
    doc = base_doc()
    tables, refs = batch.sheet.read(folder, {"vol": VOL1}, doc, [f])
    (folder / "accepted.json").write_text("[]", encoding="utf8")

    def decisions(*args, edited=None):
        assert edited is None  # 普通预览只读现有候选，不注入预查草稿。
        return [f], doc, [], tables, refs

    monkeypatch.setattr(batch, "input_id", lambda *args: "identity")
    monkeypatch.setattr(batch, "decisions", decisions)
    monkeypatch.setattr(batch, "Sources", make_sources)
    monkeypatch.setattr(
        ar, "scan_corpus", lambda *args: pytest.fail("本地已能查出的错误不应整批扫描")
    )
    with pytest.raises(ValueError) as exc:
        batch.preview(folder, {"vol": VOL1, "base": "base"})
    assert "撞 old" in str(exc.value) and "发现 1" in str(exc.value)
    assert "S1_01.tsv:3" in str(exc.value)
    assert not (folder / "preview.json").exists()


def test_selected_draft_cannot_hit_another_location(env):
    _, folder, make_sources = env
    write_candidates(folder, "S1_01", [("同文", "异文", "原文「いる」；改。")])
    doc = base_doc(targets={(VOL1, "同文"): (REL1, 4)})
    with pytest.raises(ValueError, match="预填.*落点"):
        simulate(folder, doc, make_sources())


def test_local_check_detects_same_position_overlap_before_scan(env, monkeypatch):
    _, folder, make_sources = env
    monkeypatch.setattr(ar, "scan_corpus", lambda *a: pytest.fail("局检不得扫描全库"))
    plan = {"vol": VOL1, "paired": True, "scopes": [[[F1, 1, 6]]]}
    sources = make_sources(jp1=["", "前誤字", "共有", "いる", "いる", ""])
    doc = base_doc(accept=[])
    edits = folder / "edits.tsv"
    edits.write_text(
        batch.sheet.HEADER + "\nP@01:4\t=\t正文\t=\t订正。\nP\t同\t别\tいる\t另改。\n",
        encoding="utf8",
    )
    tables, refs = batch.sheet.read(folder, plan, doc, [], sources=sources)
    monkeypatch.setattr(batch, "Sources", make_sources)
    monkeypatch.setattr(
        batch, "decisions", lambda *a, **kw: ([], doc, [], tables, refs)
    )
    with pytest.raises(ValueError, match="交叠") as exc:
        batch.check(folder, plan)
    assert all(f"edits.tsv:{n}" in str(exc.value) for n in (2, 3))


@pytest.mark.parametrize("single_sheet", [True, False])
def test_duplicate_keeps_each_owner_and_its_real_spans(env, monkeypatch, single_sheet):
    _, folder, make_sources = env
    monkeypatch.setattr(ar, "scan_corpus", lambda *a: pytest.fail("局检不得扫描全库"))
    (folder / "findings.json").write_text("[]", encoding="utf8")
    (folder / "decisions.json").write_text('{"accept":[],"reject":{}}', encoding="utf8")
    rows = [("共用", "甲"), ("共", "乙"), ("共用", "丙"), ("共用", "丁")]
    if single_sheet:
        name = "edits.tsv"
        (folder / name).write_text(
            batch.sheet.HEADER
            + "\n"
            + "".join(f"P\t{old}\t{new}\t共有\t改。\n" for old, new in rows)
            + "P@S1_02\t共用\t戊\t共有\t另一卷。\n",
            encoding="utf8",
        )
    else:
        name = "S1_01.tsv"
        write_candidates(
            folder, "S1_01", [(s, t, "原文「共有」；改。") for s, t in rows]
        )
        write_candidates(folder, "S1_02", [("共用", "戊", "原文「共有」；另一卷。")])
    with pytest.raises(ValueError) as exc:
        batch.check(folder, {"vol": VOL1, "tasks": []}, sources=make_sources())
    messages = str(exc.value).splitlines()
    [dup] = [line for line in messages if "候选内 old 重复" in line]
    [overlap] = [line for line in messages if "候选交叠" in line]
    assert all(f"{name}:{i}" in dup and f"{name}:{i}" in overlap for i in (2, 4, 5))
    assert f"{name}:3" not in dup and f"{name}:3" in overlap and f"{F1}:3" in overlap
    assert "S1_02.tsv" not in dup and "edits.tsv:6" not in dup


def test_local_conflicts_respect_bounds_and_never_use_unexpanded_rows(env, monkeypatch):
    _, folder, make_sources = env
    monkeypatch.setattr(batch, "simulate", lambda *a, **kw: pytest.fail("残表不可预览"))
    (folder / "findings.json").write_text("[]", encoding="utf8")
    (folder / "decisions.json").write_text(
        '{"accept":[],"reject":{},"bounds":{"(?<=前)错字":"错字","共用":""}}',
        encoding="utf8",
    )
    plan = {"vol": VOL1, "tasks": [], "paired": True, "scopes": [[[F1, 2, 5]]]}
    raw = (
        batch.sheet.HEADER + "\n"
        "P@01:2\t前错字\t甲\t=\t段落不合格。\n"
        "P\t(?<=前)错字\t乙\t誤字\t只匹配第一个错字。\n"
        "P\t错字旧字\t丙\t誤字\t只匹配第二个错字。\n"
        "P\t错字错字\t丁\t誤字\t跨两处。\n"
        "P\t[\t戊\t共有\t正则无效。\n"
        "P\t共用\t己\t共有\t定界无效。\n"
        "P\t前\t庚\t前\t已存在。\n"
    ).encode()
    with pytest.raises(ValueError) as exc:
        batch.check(folder, plan, edited=raw, sources=make_sources())
    lines = str(exc.value).splitlines()
    [overlap] = [s for s in lines if "候选交叠" in s]
    assert all(f"edits.tsv:{n}" in overlap for n in (3, 4, 5))
    assert "edits.tsv:2" not in overlap and "edits.tsv:8" not in overlap
    for n, cause in [
        (2, "纯文本段"),
        (6, "正则编译失败"),
        (7, "定界片段"),
        (8, "撞 old"),
    ]:
        assert any(f"edits.tsv:{n}" in line and cause in line for line in lines)


def test_revise_only_named_cells_preserving_other_bytes():
    prefix = (
        "\ufeff" + batch.sheet.HEADER + "\r\n-1\t不改。\n!S1_01-01:2\r\n?01:2\t查。\n"
    )
    raw = (prefix + "P@01:4\t=\t新字\t=\t改。").encode()
    changes = [("5", "old", "同文"), ("5", "new", ""), ("5", "cite", "いる")]
    expected = (prefix + "P@01:4\t同文\t\tいる\t改。").encode()
    assert batch.sheet.revise(raw, changes) == expected
    assert batch.sheet.revise(raw, [("5", "source", "1@01:4")]) == raw.replace(
        b"P@", b"1@"
    )
    assert (
        batch.sheet.revise(raw, [("2", "row", []), ("append", "row", ["-1\t保留"])])
        == (raw.decode().replace("-1\t不改。\n", "") + "\r\n-1\t保留\r\n").encode()
    )
    assert list(
        batch.sheet.retry_locations(
            raw,
            [("2", "row", []), ("3", "row", ["a", "b", "c"])],
            "edits.tsv:3，edits.tsv:6",
        )
    ) == [
        "拟写表 edits.tsv:3 ← --splice 3 第 2 行",
        "拟写表 edits.tsv:6 ← 原表 edits.tsv:5",
    ]
    for n in ("0", "1", "2", "3", "4", "6", "-1", "x"):
        with pytest.raises(ValueError):
            batch.sheet.revise(raw, [(n, "new", "别字")])
    for args in [
        changes * 2,
        [("5", "unknown", "1")],
        [("5", "new", "a\tb")],
        [("5", "new", "a\n")],
        [("5", "new", "a\u2028b")],
    ]:
        with pytest.raises(ValueError):
            batch.sheet.revise(raw, args)


def test_checked_revision_preserves_concurrent_edits_and_rolls_back_save_error(
    tmp_path, monkeypatch
):
    runner = importlib.import_module("agent_proofread.run")
    path = tmp_path / "edits.tsv"
    raw = (batch.sheet.HEADER + "\nP\t旧\t新\t原文\t理由\n").encode()
    args = SimpleNamespace(
        changes=[("2", "new", "订正")],
        sheet=runner.sha(raw),
        retry=None,
        done=["1"],
        received=[],
    )
    path.write_bytes(raw)
    monkeypatch.setattr(batch, "input_id", lambda _: runner.sha(path.read_bytes()))
    monkeypatch.setattr(batch, "check", lambda *a, **kw: ([], {}))

    def save_error():
        assert "订正" in path.read_text(encoding="utf8")
        raise OSError("进度写入失败")

    state = SimpleNamespace(confirm=lambda _: None, save=save_error)
    monkeypatch.setattr(runner.progress, "load", lambda *a: state)
    with pytest.raises(OSError, match="进度写入失败"):
        runner.check(args, tmp_path, {}, lambda *a: None)
    assert path.read_bytes() == raw
    with pytest.raises(ValueError, match="输入漂移"):
        runner.check(args, tmp_path, {}, lambda *a: path.write_bytes(raw + b"x"))
    assert path.read_bytes() == raw + b"x"


def test_position_guards_and_unchanged_baseline(env):
    root, folder, make_sources = env
    plan = {"vol": VOL1, "paired": True, "scopes": [[[F1, 2, 4]], [[F1, 5, 6]]]}
    sources = make_sources(jp1=["", "前誤字", "共有", "いる", "いる", ""])
    edits = folder / "edits.tsv"
    edits.write_text(
        batch.sheet.HEADER + "\nP@01:4\t=\t正文\t=\t订正。\n", encoding="utf8"
    )
    for change, extra in (
        ({"paired": False}, {}),
        ({"scopes": [[[F1, 2, 3]]]}, {}),
        ({"scopes": [[[F1, 1, 6], ["S1_01-01_X.xhtml", 1, 2]]]}, {}),
        ({}, {"bounds": {"同文": "同文"}}),
        ({}, {"locate": {f"{F1}:4": "text/page.xhtml"}}),
    ):
        with pytest.raises(ValueError, match="edits.tsv:2"):
            batch.sheet.read(
                folder, plan | change, base_doc(accept=[], **extra), [], sources=sources
            )
    doc = base_doc(accept=[])
    tables, _ = batch.sheet.read(folder, plan, doc, [], sources=sources)
    with pytest.raises(ValueError, match="未确认落点"):
        batch.simulate(folder, doc, sources, tables)
    assert (root / "index-X/EPUB" / REL1).read_text(encoding="utf8") == DEFAULT_X1


def test_simulate_precompiles_patterns_once(env, monkeypatch):
    root, folder, make_sources = env
    for i in range(3, 8):
        p = root / "index-X/EPUB" / VOL1 / f"OEBPS/Text/S1_01-0{i}_T.xhtml"
        p.write_text(DEFAULT_X1, encoding="utf-8", newline="\n")
        (root / "EPUB" / VOL1 / f"OEBPS/Text/S1_01-0{i}_T.xhtml").write_text(
            x2y.apply_rules(VOL1, DEFAULT_X1, x2y.load_rules()),
            encoding="utf-8",
            newline="\n",
        )
    write_candidates(folder, "S1_01", [("错字", "正字", "原文「誤字」；改。")])
    scanned_compiles = []
    real_compile = ar.re.compile
    real_project = ar.project_spans
    seen_seqs = 0

    def counting_compile(pattern, *args, **kwargs):
        if isinstance(pattern, str):
            scanned_compiles.append(pattern)
        return real_compile(pattern, *args, **kwargs)

    def checked_project(path, original, seq, spans, *, baseline=False):
        nonlocal seen_seqs
        assert all(not isinstance(old, str) for _, old, _ in seq)
        seen_seqs += 1
        return real_project(path, original, seq, spans, baseline=baseline)

    monkeypatch.setattr(ar.re, "compile", counting_compile)
    monkeypatch.setattr(ar, "project_spans", checked_project)
    result = simulate(folder, base_doc(), make_sources())
    assert len(result["hits"]) == 2 * 6  # 每文件「错字」2 处，共 6 文件
    assert seen_seqs >= 6

    # 单独全语料扫描（含非字面守卫对照式）各模式只编译一次，与文件数无关。
    scanned_compiles.clear()
    items, problems = ar.scan_corpus({"【S1_01】甲": [("错字", "正字", "")]}, {})
    assert not problems and len(items) == 7
    assert Counter(scanned_compiles)["错字"] == 1
