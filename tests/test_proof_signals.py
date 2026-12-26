"""agent_proofread.signals：机械筛查提示的纯函数与独立文件生成测试。"""

from __future__ import annotations

import copy
import importlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

signals = importlib.import_module("agent_proofread.signals")


class FakeSources:
    """只提供 review.Sources.lines 接口，记录实际读取范围。"""

    def __init__(self, mapping):
        self.mapping = mapping
        self.queries = []

    def lines(self, rel):
        self.queries.append(rel)
        xs, ys, jp = self.mapping[rel]
        return (
            list(xs),
            list(ys),
            list(jp) if jp is not None else None,
        )


def kinds_at(y, jp, kind=None):
    hits = signals.line_signals(y, jp)
    if kind is not None:
        hits = [h for h in hits if h.kind == kind]
    return hits


def test_cn_to_int_formats():
    samples = {
        150: ["150", "１５０", "一百五十", "一五〇"],
        15: ["十五"],
        20: ["二十"],
        4000: ["四〇〇〇"],
        200: ["二〇〇"],
        100000: ["十万"],
        12000: ["一万二千"],
        2000000: ["二〇〇万"],
        5: ["五"],
        0: ["零"],
        None: ["", "abc", "一万万", "十十"],
    }
    for value, examples in samples.items():
        for example in examples:
            assert signals.cn_to_int(example) == value


def test_approx_flags_missing_approx_marker_on_number_span():
    y = "两棵树相距五十米。"
    jp = "木は五〇メートルほど離れていた。"
    hits = kinds_at(y, jp, "approx")
    assert len(hits) == 1
    h = hits[0]
    assert y[h.start : h.end] == "五十米"
    assert "ほど" in h.detail


def test_approx_handles_jp_positional_kanji_and_no_no():
    y = "上空四千米处有一片云。"
    jp = "上空四〇〇〇メートルの辺りに雲がある。"
    hits = kinds_at(y, jp, "approx")
    assert len(hits) == 1
    assert y[hits[0].start : hits[0].end] == "四千米"


def test_approx_skips_when_approx_word_near_matching_number():
    for cn_num in ("约五十米", "大约五十米", "五十米左右", "五十米上下"):
        y = f"他们拉开了{cn_num}的距离。"
        jp = "五〇メートルほど距離を取った。"
        assert kinds_at(y, jp, "approx") == []


def test_approx_skips_minimum_threshold_and_mismatched_unit_or_value():
    # ぐらいは 表「至少」，非约数
    assert kinds_at("至少离开一米。", "一メートルぐらいは離れろ。") == []
    # 同行同值数字，只有参照语带约数；不能套到另一量纲上。
    y = "他们只剩下约十人，随后掷出十颗手雷。"
    jp = "一〇人ほどになった。十発の爆発物を投げた。"
    assert kinds_at(y, jp, "approx") == []
    # JP 是人数，CN 是枚数，不应跨单位绑定
    assert kinds_at("只有十颗子弹。", "一〇人ほどいた。") == []


def test_approx_requires_jp():
    assert kinds_at("与他们拉开了五十米的距离。", None, "approx") == []


def test_approx_does_not_match_number_suffixes_or_ambiguous_values():
    assert not kinds_at("距离五米。", "一・五メートルほど")
    assert not kinds_at("距离1.5米。", "五メートルほど")
    assert not kinds_at("距离两三米。", "二三メートルほど")
    assert not kinds_at("距离一千二百米。", "一〇〇〇〇一二〇〇メートルほど")
    assert not kinds_at("距离差不多五米。", "五メートルほど")
    assert not kinds_at("只有三十来人。", "三〇人ほど")
    assert not kinds_at("距离一百米。", "一万〇〇一〇〇メートルほど")


def test_repeated_punctuation_gives_index_not_a_verdict(tmp_path):
    plan, mapping, rel, other = build_fixture()
    mapping[rel][1][1:4] = ["「喊！」", "「是吗？！」", "「啊？！」"]
    mapping[rel][2][1:4] = ["「声!!」", "「え!?」", "「あ!??」"]
    mapping[other][1][1] = "「喊！」"
    output = signals.generate(tmp_path, plan, FakeSources(mapping)).read_text(
        encoding="utf8"
    )
    assert "问叹数量" in output and "S9_99-01:2,4" in output
    assert "喊！" not in output and "S9_99-02:" not in output


def test_redundancy_patterns():
    y1 = "水面仿佛就像镜子。"
    h1 = kinds_at(y1, None, "redundancy")
    assert len(h1) == 1
    assert y1[h1[0].start : h1[0].end] == "仿佛就像"
    y2 = "这种负重已是最大极限。"
    assert len(kinds_at(y2, None, "redundancy")) == 1
    # 单一喻词或分开较远的普通比喻不报
    assert kinds_at("这就像打交叉反击拳一样。", None, "redundancy") == []
    assert kinds_at("极限已经很高，最强大的人也到顶了。", None, "redundancy") == []


def test_exclaim_tail_only_flags_double_bang_flattened_to_period():
    # JP 句末 !! 被压成 。 才提示；引号结尾不干扰定位
    y = "「快回来。」"
    jp = "「戻って!!」"
    hits = kinds_at(y, jp, "exclaim_tail")
    assert len(hits) == 1
    assert y[hits[0].start : hits[0].end] == "。"
    # JP 单叹 vs CN 双叹：不提示
    assert kinds_at("「太强了！！」", "「すごい!」", "exclaim_tail") == []
    # 单叹与连叹的数量差另列索引，不重复印正文。
    assert (
        kinds_at("「这事不简单啊！」", "「たいへんなことだ!!」", "exclaim_tail") == []
    )
    # JP 句号对应 CN 句号：不报
    assert kinds_at("「他已经走了。」", "「彼はもう行った。」", "exclaim_tail") == []
    # 无 JP 时不报
    assert kinds_at("「好。」", None, "exclaim_tail") == []


# ---------- generate ----------


def build_fixture():
    rel_a = "【S9_99】测试卷/OEBPS/Text/S9_99-01_A.xhtml"
    rel_b = "【S9_99】测试卷/OEBPS/Text/S9_99-02_B.xhtml"
    ys_a = [
        "<p>普通句子。</p>",
        "<p>与他们拉开了五十米的距离。</p>",
        "<p>就像平常的句子。</p>",
        "<p>救两个人是我的最大极限。</p>",
        "<p>「不管怎样都敌不过它啊。」</p>",
    ]
    jp_a = [
        "普通の文。",
        "五〇メートルほど距離を取る。",
        "普通の文。",
        "まぁ、限界だろう。",
        "「どっちにしろ話にならねえ!!」",
    ]
    ys_b = ["<p>与他在远处拉开了五十米。</p>", "<p>普通句子。</p>"]
    mapping = {
        rel_a: (ys_a, ys_a, jp_a),
        rel_b: (ys_b, ys_b, None),  # B 单元无行号直读
    }
    plan = {
        "vol": "【S9_99】测试卷",
        "paired": True,
        "scopes": [
            [["S9_99-01_A.xhtml", 1, 3]],
            [["S9_99-01_A.xhtml", 4, 5]],
            [["S9_99-02_B.xhtml", 1, 2]],
        ],
    }
    return plan, mapping, rel_a, rel_b


def test_generate_writes_only_signals_md_and_marks_unaligned_scope(tmp_path):
    plan, mapping, rel_a, rel_b = build_fixture()
    folder = tmp_path / "round"
    folder.mkdir()
    sentinel = folder / "decisions.json"
    sentinel.write_bytes(b'{"accept": [1]}\n')
    sentinel_bytes = sentinel.read_bytes()
    sources = FakeSources(mapping)
    plan_copy = copy.deepcopy(plan)

    out = signals.generate(folder, plan, sources)

    assert out == folder / "signals.md"
    assert out.is_file()
    assert sorted(p.name for p in folder.iterdir()) == ["decisions.json", "signals.md"]
    assert sentinel.read_bytes() == sentinel_bytes
    assert plan == plan_copy
    assert sources.queries == [rel_a, rel_b]

    text = out.read_text(encoding="utf-8")
    # 对齐范围：5 行主区间可直读；B 文件 2 行未对齐且明确列出范围
    assert "主区间共 7 行" in text
    assert "可直读扫描 5 行" in text
    assert "未对齐/无直读 2 行" in text
    assert "不" in text and "裁决" in text
    assert "S9_99-02_B.xhtml" in text
    assert "L1-L2" in text
    # B 文件虽有漏约数模式，但未对齐行不应产出候选提示
    body_candidates = text.split("## 未纳入")[0]
    assert "S9_99-02_B.xhtml:" not in body_candidates

    # 三种线索各命中一次。
    assert "S9_99-01_A.xhtml:2" in body_candidates
    assert "S9_99-01_A.xhtml:4" in body_candidates
    assert "S9_99-01_A.xhtml:5" in body_candidates
    assert "S9_99-01_A.xhtml:1" not in body_candidates
    assert "S9_99-01_A.xhtml:3" not in body_candidates

    # 幂等：重复生成字节一致，不产生额外文件
    signals.generate(folder, plan, sources)
    assert out.read_text(encoding="utf-8") == text
    assert sorted(p.name for p in folder.iterdir()) == ["decisions.json", "signals.md"]


def test_generate_when_whole_volume_unaligned(tmp_path):
    plan = {
        "vol": "【S9_98】无原文卷",
        "paired": False,
        "scopes": [[["S9_98-01_C.xhtml", 1, 2]]],
    }
    rel = "【S9_98】无原文卷/OEBPS/Text/S9_98-01_C.xhtml"
    ys = ["<p>最大极限。</p>", "<p>五十米外。</p>"]
    # 即使 sources 意外给出 jp，paired=False 也按未对齐处理并明确范围
    sources = FakeSources({rel: (ys, ys, ["五十メートルほど。", "x"])})
    out = signals.generate(tmp_path, plan, sources)
    text = out.read_text(encoding="utf-8")
    assert "本轮无可报告机械提示" in text
    assert "S9_98-01_C.xhtml" in text and "L1-L2" in text


def test_generate_reads_only_plan_scopes_and_preserves_plan_bytes(tmp_path):
    plan, mapping, _rel_a, _ = build_fixture()
    # 给 plan 加上多余字段确保不被改写；candidates 若存在也不受影响
    (tmp_path / "candidates").mkdir()
    cand = tmp_path / "candidates" / "S9_99.tsv"
    cand.write_text("旧\t新\t注释\n", encoding="utf-8")
    plan["tasks"] = [{"goal": "x"}]
    raw_plan = json.dumps(plan, ensure_ascii=False).encode()
    sources = FakeSources(mapping)
    signals.generate(tmp_path, plan, sources)
    assert json.dumps(plan, ensure_ascii=False).encode() == raw_plan
    assert cand.read_text(encoding="utf-8") == "旧\t新\t注释\n"


def test_generate_partial_scope_and_jp_length_mismatch(tmp_path):
    rel = "【S9_99】测试卷/OEBPS/Text/S9_99-01_A.xhtml"
    rel2 = "【S9_99】测试卷/OEBPS/Text/S9_99-02_D.xhtml"
    ys1 = ["<p>五十米外。</p>", "<p>五十米外。</p>", "<p>五十米外。</p>"]
    jp1 = ["五十メートルほど。", "五十メートルほど。", "五十メートルほど。"]
    ys2 = ["<p>最大极限。</p>", "<p>普通句。</p>"]
    jp2 = ["限界。"]  # 行数不等，模拟配对失败
    mapping = {rel: (ys1, ys1, jp1), rel2: (ys2, ys2, jp2)}
    # 只派发 rel 的 L2-L3，L1 不在主区间不应扫描；rel2 行数不等整体未对齐
    plan = {
        "vol": "【S9_99】测试卷",
        "paired": True,
        "scopes": [[["S9_99-01_A.xhtml", 2, 3], ["S9_99-02_D.xhtml", 1, 2]]],
    }
    sources = FakeSources(mapping)
    out = signals.generate(tmp_path, plan, sources)
    text = out.read_text(encoding="utf-8")
    assert "主区间共 4 行" in text
    assert "可直读扫描 2 行" in text
    assert "未对齐/无直读 2 行（1 个文件）" in text
    assert "S9_99-01_A.xhtml:1" not in text
    assert "S9_99-01_A.xhtml:2" in text and "S9_99-01_A.xhtml:3" in text
    assert "L1-L2" in text


def test_draft_only_doubles_matched_exclamations():
    x = "<p>「还好吗？跑！快跑！停！！」</p>"
    jp = "「大丈夫？走れ!!急げ！！止まれ!!」"
    assert signals.propose(x, x, jp) == (
        x,
        "<p>「还好吗？跑！！快跑！！停！！」</p>",
        "走れ!!急げ！！",
    )
    # 同一拟声词可在别卷长串末尾重现。按位置预填不能顺带改掉它。
    draft = signals.propose("<p>铿！</p>", "<p>铿！</p>", "ガン!!")
    assert draft is not None and draft[0] not in "<p>铿铿！</p>"
    assert signals.propose(x, x.replace("跑", "走"), jp) is None
    for cn, ja in [
        ("好！", "いい？"),
        ("好！", "いい!!待て!!"),
        ("好！", "いい!!!"),
        ("好？！", "いい?!!"),
        ("好！", "いい！"),
        ("好！", "!!"),
        ("<ruby>跑<rt>跑！</rt></ruby>", "走れ!!"),
        ("第.一！", "一番!!"),
        ("好！", ""),
        ("好！", None),
        ("甲？乙！", "甲!!乙?"),
    ]:
        raw = f"<p>{cn}</p>"
        assert signals.propose(raw, raw, ja) is None
