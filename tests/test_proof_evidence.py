"""合并证据 evidence.md 与按词批量回读 lookup 的行为测试。"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import ClassVar

import pytest

REPO = Path(__file__).resolve().parents[1]
CODE = "S1_01"
VOL = f"【{CODE}】证据"
OTHER_VOL = "【S1_02】他卷"
OTHER_CODE = "S1_02"
PLAIN_VOL = "【S1_03】无直读"
FILE = "S1_01-01_a.xhtml"
REL1 = f"{VOL}/OEBPS/Text/{FILE}"
REL2 = f"{OTHER_VOL}/OEBPS/Text/S1_02-01_b.xhtml"
REL3 = f"{PLAIN_VOL}/OEBPS/Text/S1_03-01_c.xhtml"

LONG_TAIL = "长" * 500
LINE1 = "<p>词甲与词乙同处错错错，跨</p>"
LINE2 = f"<p>界尾与{LONG_TAIL}</p>"
CROSS = "跨</p>\n<p>界尾"
OTHER_JP_LINE = "<p>另卷独有译法</p>"
PLAIN_LINE = "<p>无直读关键词</p>"


class FakeSources:
    aligned: ClassVar[dict[str, Path]] = {
        CODE: Path("aligned-local"),
        OTHER_CODE: Path("aligned-other"),
    }

    def __init__(self):
        self.raw_lines = {
            REL1: (
                [LINE1, LINE2, "<p>第三行</p>", "<p>第四行</p>"],
                [LINE1, LINE2, "<p>第三行</p>", "<p>第四行</p>"],
                ["誤字共有誤誤誤", "補足のみ", "三行目", "四行目"],
            ),
            REL2: (
                [OTHER_JP_LINE, "<p>词甲在他卷</p>"],
                [OTHER_JP_LINE, "<p>词甲在他卷</p>"],
                ["共有と別訳", "誤字"],
            ),
            REL3: (
                [PLAIN_LINE, "<p>次行</p>"],
                [PLAIN_LINE, "<p>次行</p>"],
                None,
            ),
        }
        self.pages = {
            "text/page1.xhtml": "前" * 80 + "誤誤誤誤字共有" + "中" * 80,
            "text/page2.xhtml": "页二独有" + "別訳" + "文" * 200,
        }

    def lines(self, rel):
        return self.raw_lines[rel]

    def page_texts(self, code):
        return self.pages if code == CODE else {}

    def contains(self, code, fragment, page=None):
        return bool(fragment) and any(
            fragment in t for t in self.page_texts(code).values()
        )


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts"))
    review = importlib.import_module("agent_proofread.review")

    x_root, y_root = tmp_path / "x", tmp_path / "y"
    sources = FakeSources()
    for rel, (xs, ys, _jp) in sources.raw_lines.items():
        for root, lines in ((x_root, xs), (y_root, ys)):
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(review, "X", x_root)
    monkeypatch.setattr(review, "Y", y_root)
    monkeypatch.setattr(review, "JP", tmp_path / "jp")
    return review, sources, tmp_path / "round"


def write_needles(folder: Path, text: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "needles.txt"
    path.write_text(text, encoding="utf-8")
    return path


def index_line(text: str, word: str) -> str:
    escaped = word.replace("\\", "\\\\").replace("\r", r"\r").replace("\n", r"\n")
    return next(line for line in text.splitlines() if line.startswith(escaped + "："))


def pointed_lines(md: str, word: str) -> list[int]:
    tail = index_line(md, word).rsplit(" → ", 1)[1]
    return [] if tail == "—" else [int(n) for n in tail.split(",")]


def test_concordance_merges_by_position_and_keeps_separate_counts(corpus, tmp_path):
    review, sources, folder = corpus
    extra = write_needles(
        tmp_path / "n", "词乙\n词甲\t誤字\n错错\t誤誤\n无中译\t別訳\n无直读\t无直读JP\n"
    )
    fields = [{"quote": "词甲"}, {"quote": CROSS}, {"quote": "无直读"}]
    folder.mkdir()

    counts = review.concordance(folder, sources, fields, [extra], f"{VOL}/{FILE}")

    assert counts["词甲"] == "X 2 / Y 2"
    assert not (folder / "matches.md").exists()
    assert not (folder / "anchors.md").exists()
    md = (folder / "evidence.md").read_text(encoding="utf-8")
    lines = md.splitlines()

    # 中文独立 X/Y 字面次数与跨行词位置索引（报告物理行号指回位置首行）。
    assert "词甲：X 2 / Y 2" in index_line(md, "词甲")
    assert index_line(md, "无中译").startswith("无中译：X 0 / Y 0 → —")
    cross_nums = pointed_lines(md, CROSS)
    assert [lines[n - 1].split()[0] for n in cross_nums] == ["S1_01-01:1", "S1_01-01:2"]

    # 日文页名索引与报告行号索引。
    page_index = [line for line in lines if line.startswith("页 text/page")]
    assert any("text/page1.xhtml" in line for line in page_index)
    assert any("text/page2.xhtml" in line for line in page_index)

    # 本卷原文页含重叠、可直读同行非重叠，二者分开计数且互不相加。
    jp_idx = index_line(md, "誤誤")
    assert "原文页 3 / 对齐本卷 1、他卷 0" in jp_idx
    assert "別訳：原文页 1 / 对齐本卷 0、他卷 1" in index_line(md, "別訳")
    assert "无直读JP：原文页 0 / 对齐本卷 0、他卷 0" in index_line(md, "无直读JP")

    # 同一行被多个中/日词命中只印一次；跨行与长行证据完整不截断。
    assert md.count(LINE1) == 1
    assert LINE2 in md and LONG_TAIL in md
    assert md.count(OTHER_JP_LINE) == 1  # 中文未命中，仅由日文反查找回
    assert PLAIN_LINE in md and "无直读，回定位器" in md

    # 位置首行的报告行号与索引一致。
    l1 = pointed_lines(md, "词甲")
    l2 = pointed_lines(md, "誤字")
    assert set(l1) & set(l2)  # 中文「词甲」与日文「誤字」共享同一行位置

    doc = json.loads((folder / "evidence.json").read_text(encoding="utf-8"))
    assert set(doc["index"]) >= {
        "词甲",
        CROSS,
        "无中译",
        "无直读",
        "誤字",
        "誤誤",
        "別訳",
        "无直读JP",
    }
    assert LONG_TAIL not in json.dumps(doc, ensure_ascii=False)


def test_lookup_reads_structured_evidence_and_rejects_unknown(corpus, tmp_path, capsys):
    review, sources, folder = corpus
    extra = write_needles(
        tmp_path / "n", "词乙\n词甲\t誤字\n无中译\t別訳\n无直读\t无直读JP\n"
    )
    folder.mkdir()
    review.concordance(
        folder,
        sources,
        [{"quote": "词甲"}, {"quote": CROSS}, {"quote": "无直读"}],
        [extra],
        f"{VOL}/{FILE}",
    )
    capsys.readouterr()

    # 中日共享位置在批量查读时只印一次，并带出处与汇总。
    review.lookup(folder, ["词甲", "誤字"])
    out = capsys.readouterr().out
    assert "出处共 3 处" in out  # 两个共享行位置 + page1 原文页位置
    assert out.count(LINE1) == 1
    assert "词甲在他卷" in out and "出处" in out
    assert "中文" in out and "直读本卷" in out
    assert "X 2 / Y 2" in out
    assert PLAIN_LINE not in out

    # 反向词只给共享出处，不夹带未请求位置。
    review.lookup(folder, "別訳")
    out = capsys.readouterr().out
    assert OTHER_JP_LINE in out and "页二独有別訳" in out
    assert "原文页" in out and "直读他卷" in out and out.count(OTHER_JP_LINE) == 1

    # 跨行词与零命中已登记词都能直接查。
    before = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    review.lookup(folder, [CROSS])
    out = capsys.readouterr().out
    assert "出处共 2 处" in out and LONG_TAIL in out
    review.lookup(folder, ["无直读JP"])
    assert "出处共 0 处" in capsys.readouterr().out
    assert before == {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}

    # 未登记词整批报错，不输出半截结果。
    with pytest.raises(ValueError, match="未登记词.*不在册"):
        review.lookup(folder, ["词甲", "不在册"])
    assert capsys.readouterr().out == ""
    (folder / "evidence.md").write_bytes(b"drift")
    with pytest.raises(ValueError, match="证据和索引"):
        review.lookup(folder, ["词甲"])


def test_contrast_only_folds_unambiguous_literal_cooccurrences(
    corpus, tmp_path, capsys
):
    review, sources, folder = corpus
    extra = write_needles(
        tmp_path / "n", "词甲\t誤字\n词甲\t共有\n无中译\t別訳\n无直读\t無\n"
    )
    folder.mkdir()
    sources.raw_lines[REL2][0][1] = "<p>词甲旧译</p>"
    review.concordance(folder, sources, [], [extra], VOL)
    capsys.readouterr()
    words = ["词甲", "誤字", "无中译", "別訳", "无直读", "無"]
    review.lookup(folder, words, contrast=True)
    out = capsys.readouterr().out
    assert "同行共现 1" in out and "evidence.md" in out and LINE1 not in out
    for text in (
        "词甲旧译",
        "词甲在他卷",
        OTHER_JP_LINE,
        PLAIN_LINE,
        "页二独有",
        "原文页",
    ):
        assert text in out
    # 第一对共现不掩盖另一对的单侧命中；全量视图仍逐行可读。
    review.lookup(folder, ["词甲", "誤字", "无中译", "別訳"], contrast=False)
    assert LINE1 in capsys.readouterr().out
    more = write_needles(tmp_path / "m", "词乙\t別訳\n")
    review.concordance(folder, sources, [], [extra, more], VOL)
    review.lookup(folder, ["词甲", "誤字", "词乙", "別訳"], contrast=True)
    assert LINE1 in capsys.readouterr().out
    for invalid in (["词甲"], ["词甲", "別訳"]):
        with pytest.raises(ValueError, match="词对"):
            review.lookup(folder, invalid, contrast=True)
        assert capsys.readouterr().out == ""


def test_count_plain_paragraphs_like_literal_substrings(corpus):
    review, _, _ = corpus
    root = review.X
    extra = root / "extra.opf"
    extra.write_text(
        "<p>甲</p><p>甲</p>\n<p><p>乙</p></p>\n<p>甲<ruby>标</ruby></p><p></p>",
        encoding="utf8",
    )
    words = [
        "甲",
        "甲</p>",
        "<p>甲</p>",
        "<p>乙</p>",
        "<p>甲<ruby>标</ruby></p>",
        "<p></p>",
        "<p>不存在</p>",
        CROSS,
    ]
    expected = {w: {} for w in words}
    for path in review.text_files(root):
        text = path.read_text(encoding="utf8")
        for word in words:
            if count := text.count(word):
                expected[word][path.relative_to(root).as_posix()] = count
    assert (
        review.locator.corpus_counts(
            root, [review.locator.Needle(w, None) for w in words]
        )
        == expected
    )


def test_scope_reuses_x_files_groups_anchors_and_batches_new_literals(
    corpus, monkeypatch, capsys
):
    review, sources, folder = corpus
    monkeypatch.setattr(review.scope.ar, "RULES_DIR", folder)
    sources.exempt = set()
    extra = write_needles(folder, "词甲\t共有\n词甲\t誤字\n无直读\n")
    review.concordance(folder, sources, [], [extra], VOL, scope_words=["界尾"])
    original = review.locator.corpus_counts
    calls = []

    def counted(root, needles):
        calls.append((root, [item.cn for item in needles]))
        return original(root, needles)

    monkeypatch.setattr(review.locator, "corpus_counts", counted)
    capsys.readouterr()
    args = (folder, [], [], 0, None, False)
    review.query(*args, scopes=[["词甲"], ["无直读"], ["界尾"]], sources=sources)
    log = capsys.readouterr().out
    assert not calls and "同行含 共有、誤字" in log and "无直读：S1_03-01:1" in log
    review.query(*args, scopes=[["词甲"], ["词甲与词乙"], ["错"]], sources=sources)
    log = capsys.readouterr().out
    assert calls == [(review.X, ["词甲与词乙", "错"])]
    assert "同查「词甲与词乙」" in log and "S1_01-01:1×3" in log
    assert list(review.scope.covered("甲乙甲", "甲", {"甲乙": ["长串"]})) == [
        "长串@列1"
    ]
    assert not list(review.scope.covered("甲甲甲", "甲甲", {"甲甲甲乙": ["邻行"]}))
    with pytest.raises(ValueError, match="越界"):
        review.scope.checked_path(review.X, "../y/" + REL1)
    with pytest.raises(ValueError, match="单行"):
        review.query(*args, scopes=[["词甲\n"]], sources=sources)
    assert len(calls) == 1


def test_recall_merges_windows_binds_digest_and_never_feeds_itself(
    corpus, monkeypatch, capsys
):
    review, _, folder = corpus
    folder.mkdir()
    index = folder / "review.json"
    index.write_bytes(b"{}")
    review.deliver_query(folder, "一\n二\n三\n四\n五\n", {}, True)
    [report] = folder.glob("query-*.md")
    capsys.readouterr()
    monkeypatch.setattr(review, "INLINE_BYTES", 8)
    assert review.recall(folder, ["二|三", report.name, report.name], 1) == 0
    [saved] = folder.glob("recall-*.txt")
    lines = saved.read_text(encoding="utf8").splitlines()
    assert len(lines) == 5 and "匹配 2 行" in lines[-1]
    assert [line.split()[-1] for line in lines[:-1]] == list("一二三四")
    assert sorted(folder.glob("query-*.md")) == [report]
    index.write_bytes(b'{"other":true}')
    with pytest.raises(ValueError, match="漂移"):
        review.recall(folder, ["二"], 0)


def test_recollect_drops_stale_reverse_hits(corpus, tmp_path):
    review, sources, folder = corpus
    extra = write_needles(tmp_path / "n", "无中译\t別訳\n")
    folder.mkdir()
    review.concordance(folder, sources, [], [extra], f"{VOL}/{FILE}")
    assert "別訳" in (folder / "evidence.md").read_text(encoding="utf-8")

    review.concordance(folder, sources, [], [], f"{VOL}/{FILE}")
    md = (folder / "evidence.md").read_text(encoding="utf-8")
    assert "別訳" not in md and "text/page2.xhtml" not in md
    assert not (folder / "matches.md").exists() and not (folder / "anchors.md").exists()


def test_collect_review_md_drops_normal_flags_but_keeps_evidence(
    corpus, tmp_path, monkeypatch, capsys
):
    review, sources, folder = corpus
    folder.mkdir()
    findings = [
        {
            "file": FILE,
            "line": 1,
            "quote": "词甲",
            "category": "误译存疑",
            "confidence": "高",
            "issue": "问题一",
            "suggestion": "建议一",
            "jp_evidence": "誤字",
            "jp_ok": True,
            "quote_ok": True,
            "quote_ambiguous": False,
            "x_same": True,
            "jp_on_line": True,
        },
        {
            "file": FILE,
            "line": 2,
            "quote": "词乙",
            "category": "漏译存疑",
            "confidence": "中",
            "issue": "问题二",
            "jp_evidence": "缺原文",
            "jp_ok": False,
            "quote_ok": False,
            "quote_ambiguous": True,
            "x_same": False,
            "jp_on_line": False,
            "jp_flex": True,
        },
    ]
    records = [{"result": {"stats": {"note": "块注"}}}]
    monkeypatch.setattr(review, "merge", lambda *a: (findings, records))
    monkeypatch.setattr(review.vf, "verify", lambda *a: None)
    monkeypatch.setattr(review, "Sources", lambda: sources)
    monkeypatch.setattr(
        review, "trace", lambda rel, rules: {1: ["_common.tsv:2 @列1 词甲→词乙"]}
    )
    monkeypatch.setattr(review.x2y, "load_rule_records", list)
    plan = {"vol": VOL, "paired": True, "scopes": [[[FILE, 1, 4]]]}

    review.collect(folder, plan, [], [])
    review_md = (folder / "review.md").read_text(encoding="utf-8")
    assert "块 1：块注" in review_md
    assert "_common.tsv:2 @列1 词甲→词乙" in review_md
    assert "问题一" in review_md and "建议一" in review_md and "誤字" in review_md
    for bad in (
        "quote_ok=False",
        "quote_ambiguous=True",
        "x_same=False",
        "jp_ok=False",
        "jp_page=False",
    ):
        assert bad in review_md
    assert "quote_ok=True" not in review_md and "quote_ambiguous=False" not in review_md
    assert review_md.count(LINE2) == 1  # 相邻发现共享上下文只印一次
    assert "见第 1 项" in review_md
    assert (folder / "evidence.md").is_file() and (folder / "evidence.json").is_file()
    assert not (folder / "matches.md").exists() and not (folder / "anchors.md").exists()
    log = capsys.readouterr().out
    assert "evidence.md" in log and "matches.md" not in log
    assert "offset:limit" in log and f"1:{len(review_md.splitlines())}" in log


def test_read_windows_cover_whole_report_without_splitting_lines(corpus):
    review, _, _ = corpus
    lines = ["头", "", "非常长" * 8, "末段", "尾", "又一行", "完"]
    windows = list(review.windows("\n".join(lines), chars=16, rows=2))
    assert windows == [(1, 2), (3, 1), (4, 2), (6, 2)]
    assert [s for a, b in windows for s in lines[a - 1 : a - 1 + b]] == lines


def test_collect_shares_signal_context_and_only_offers_safe_drafts(corpus, monkeypatch):
    review, sources, folder = corpus
    folder.mkdir()
    xs = ["<p>同意！</p>", "<p>等一等！</p>", "<p>停！</p>", "<p>出发！</p>"]
    ys = [*xs[:2], "<p>停下！</p>", xs[3]]
    jp = ["いいぞ!!", "待て!!", "止まれ!!", "行け!!"]
    sources.raw_lines[REL1] = xs, ys, jp
    for root, rows in [(review.X, xs), (review.Y, ys)]:
        (root / REL1).write_text("\n".join(rows), encoding="utf8")
        with (root / REL2).open("a", encoding="utf8") as f:
            f.write(xs[1] + "\n")
    sources.pages = {"a": "いいぞ!!待て!!止まれ!!行け!!"}
    findings = [
        {
            "file": FILE,
            "line": 1,
            "quote": "同意",
            "confidence": "中",
            "category": "误译存疑",
            "issue": "核对",
        }
    ]
    monkeypatch.setattr(review, "merge", lambda *a: (findings, []))
    monkeypatch.setattr(review.vf, "verify", lambda *a: None)
    monkeypatch.setattr(review, "Sources", lambda: sources)
    monkeypatch.setattr(review, "trace", lambda *a: {3: ["旧规则出处"]})
    monkeypatch.setattr(review.x2y, "load_rule_records", list)
    plan = {"vol": VOL, "paired": True, "scopes": [[[FILE, 1, 4]]]}
    review.collect(folder, plan, [], [])
    report = (folder / "review.md").read_text(encoding="utf8")
    assert "问叹数量不同 4 行" in report and "旧规则出处" in report
    for i in (1, 4):
        assert report.count(f"!S1_01-01:{i}") == 1
    assert "!S1_01-01:2" not in report and "多处" in report
    assert "X 整段跨 2 卷" in report
    assert "!S1_01-01:3" not in report and xs[2] in report
    for row in ys:
        assert report.count(row) == 1
    assert all(s in report for s in jp)
    assert not (folder / "edits.tsv").exists()
    assert json.loads((folder / "decisions.json").read_bytes())["accept"] == []


def test_review_batches_follow_spine_and_cover_notes_and_late_hints(
    corpus, monkeypatch
):
    review, sources, folder = corpus
    folder.mkdir()
    last = "S1_01-02_end.xhtml"
    rel = f"{VOL}/OEBPS/Text/{last}"
    sources.raw_lines[rel] = (["<p>后！</p>"], ["<p>后！</p>"], ["後？"])
    findings = [
        {
            "file": FILE,
            "line": 1,
            "quote": "词甲",
            "confidence": "中",
            "category": "语病",
            "issue": "第一\n问题",
        }
    ]
    records = [{"result": {"stats": {"note": "说明\n两行"}}}]
    monkeypatch.setattr(review, "merge", lambda *a: (findings, records))
    monkeypatch.setattr(review.vf, "verify", lambda *a: None)
    monkeypatch.setattr(review, "Sources", lambda: sources)
    monkeypatch.setattr(review, "trace", lambda *a: {})
    monkeypatch.setattr(review.x2y, "load_rule_records", list)
    plan = {
        "vol": VOL,
        "paired": True,
        "scopes": [[[FILE, 1, 2]], [[FILE, 3, 4], [last, 1, 1]]],
    }
    review.collect(folder, plan, [], [])
    batches = json.loads((folder / "review.json").read_bytes())["batches"]
    lines = (folder / "review.md").read_text(encoding="utf8").splitlines()
    assert len(batches) == 2
    spans = [
        [i for start, count in b["pages"] for i in range(start, start + count)]
        for b in batches
    ]
    assert spans[0] + spans[1] == list(range(1, len(lines) + 1))
    first, second = ["\n".join(lines[i - 1] for i in ids) for ids in spans]
    assert "说明\n两行" in first and "第一\n问题" in first and "后！" not in first
    assert "后！" in second and "後？" in second and last in second


def test_query_delivery_uses_bytes_and_keeps_whole_result(corpus, capsys):
    review, sources, folder = corpus
    folder.mkdir()
    args = (folder, [], ["S1_01-01:2"], 0)
    y = sources.raw_lines[REL1][1]
    y[1] = "<p>" + "文" * 12000 + "</p>"
    # 少于三万字符但超过字节预算，不能只印半段或丢掉原始标记。
    review.query(*args, None, False, sources=sources)
    log = capsys.readouterr().out
    assert "文文" not in log and "offset:limit" in log
    [report] = folder.glob("query-*.md")
    review.query(*args, False, False, sources=sources)
    inline = capsys.readouterr().out
    assert y[1] in inline and inline.encode() == report.read_bytes()
    assert list(folder.glob("query-*.md")) == [report]


def test_long_query_guide_points_at_actual_sections(corpus, monkeypatch, capsys):
    review, sources, folder = corpus
    monkeypatch.setattr(review, "ROOT", folder)
    extra = write_needles(folder, "词甲\t誤字\n")
    review.concordance(folder, sources, [], [extra], VOL)
    capsys.readouterr()
    monkeypatch.setattr(review, "INLINE_BYTES", 100)
    args = (folder, ["词甲", "誤字"], ["S1_01-01:1", "S1_02-01:2"], 1)
    review.query(*args, None, False, sources=sources, rules="不匹配的测试词")
    log = capsys.readouterr().out
    [report] = folder.glob("query-*.md")
    lines = report.read_text(encoding="utf8").splitlines()
    # 同一位置先出现于词查，再在邻文中回指；索引须指向各自的实际读件。
    targets = {
        "词查/S1_01": "S1_01-01:1 中文",
        "词查/S1_02": "S1_02-01:2 中文",
        "原文页": "原文页:text/page1.xhtml@",
        "规则": "# 规则表匹配",
        "邻文/S1_01-01": "S1_01-01:1 见本次词查",
        "邻文/S1_02-01": "S1_02-01:2 见本次词查",
    }
    for name, match in targets.items():
        start, count = map(int, log.split(name + " ")[1].split()[0].split(":"))
        assert match in "\n".join(lines[start - 1 : start - 1 + count])
    assert "词甲" not in log and "原文页:text" not in log
    review.query(*args, False, False, sources=sources, rules="不匹配的测试词")
    assert report.read_bytes() == capsys.readouterr().out.encode()


def test_partial_chapter_confirmation_keeps_owner_groups_and_pending(
    corpus, monkeypatch, capsys
):
    review, sources, folder = corpus
    progress = importlib.import_module("agent_proofread.progress")

    folder.mkdir()
    ys = [f"<p>字{i}！</p>" for i in range(1, 18)]
    jp = [f"原{i}？" for i in range(1, 18)]
    sources.raw_lines[REL1] = ys, ys, jp
    for root in (review.X, review.Y):
        (root / REL1).write_text("\n".join(ys), encoding="utf8")
    findings = [
        {
            "file": FILE,
            "line": n,
            "quote": f"字{n}",
            "category": "语病",
            "confidence": "高",
            "issue": f"复核{n}\n说明" + "文" * 300,
        }
        for n in (1, 9, 3, 14)
    ]
    plan = {"vol": VOL, "paired": True, "scopes": [[[FILE, 1, 17]]]}
    monkeypatch.setattr(review, "merge", lambda *a: (findings, []))
    monkeypatch.setattr(review.vf, "verify", lambda *a: None)
    monkeypatch.setattr(review, "trace", lambda *a: {})
    monkeypatch.setattr(review.x2y, "load_rule_records", list)
    control = folder / "control"
    control.mkdir()
    review.collect(control, plan, [], [], sources=sources)
    baseline = (control / "review.md").read_bytes()
    plan["batch_kib"] = {"review": 1, "sweep": 3, "audit": 4}
    (folder / "accepted.json").write_bytes(review.encode([]))
    review.collect(folder, plan, [], [], sources=sources)
    assert baseline == (folder / "review.md").read_bytes()
    state = progress.load(folder, plan)
    parts = state.batches
    assert len(parts) > 2 and list(parts[0]["items"]) == ["1", "2", "3"]
    assert not parts[-1]["items"] and parts[-1]["shown"]  # 只有补查的尾批
    lines = baseline.decode().splitlines()
    covered = []
    for part in parts:
        indices = [n for a, b in part["pages"] for n in range(a, a + b)]
        covered.extend(indices)
        body = "\n".join(lines[i - 1] for i in indices)
        for num, item in part["items"].items():
            a, b = map(int, item["span"].split(":"))
            assert lines[a - 1].startswith(f"## {num} ") and a + b - 1 in indices
        for ref in part["shown"].values():
            n = int(ref.split(":")[1])
            assert f"Y{n} {ys[n - 1]}\nJP{n} {jp[n - 1]}" in body
    assert covered == list(range(1, len(lines) + 1))
    state.confirm(["1"])
    state.save()
    state = progress.load(folder, plan)
    doc = {"accept": [1, 3], "reject": {}}
    assert set(state.seen(plan, doc)) == {
        key for key, ref in parts[0]["shown"].items() if ref != "S1_01-01:9"
    }
    with pytest.raises(ValueError, match="未审批次"):
        state.require_complete()
    capsys.readouterr()
    state.show_next(0)
    assert "复核" not in capsys.readouterr().out
    state.receive(["1-2", str(len(parts))])
    state.save()
    state = progress.load(folder, plan)
    assert state.received == {2, len(parts)} and state.done == {1}
    assert not state.seen(plan, doc).intersection(parts[1]["shown"])
    state.show_next(len(baseline))
    log = capsys.readouterr().out
    assert "读完后 --done 2" not in log and f"读完后 --done {len(parts)}" not in log
    with pytest.raises(ValueError, match="批次"):
        state.receive(["2-1"])
    state.received.clear()
    state.show_next(len(baseline))
    text = capsys.readouterr().out
    assert "复核1\n" not in text and "复核14" in text and "见第 1 项" not in text
    assert state.done == {1}
    state.confirm([str(i) for i in range(2, len(parts) + 1)])
    state.require_complete()
    assert [n for _, n, _ in state.undecided(doc)] == [2, 4]
