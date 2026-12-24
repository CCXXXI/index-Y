"""抽样计划和放行条件：生成、续跑与聚合按同一份材料独立重算。"""

from collections import Counter, defaultdict

import jp_align
import regex

TOKENS = regex.compile(r"[0-9]+|[A-Za-z]+")
REPEATS = [
    regex.compile(pattern)
    for pattern in (r"([一-鿿぀-ヿ]{2})\1", r"([一-鿿぀-ヿ])\1", r"(\p{P})\1")
]


def red_flag(b: dict) -> str | None:
    old, new = b["old"], b["new"]
    if old.strip() and not new.strip():
        return "delete"
    if TOKENS.findall(old) != TOKENS.findall(new):
        return "alnum"
    for pattern in REPEATS:
        if Counter(pattern.findall(new, overlapped=True)) - Counter(
            pattern.findall(old, overlapped=True)
        ):
            return "dup"
    return None


def group_key(block: dict) -> tuple:
    commits = [c for c in block["commits"] if c != "NONE"]
    file = block["files"][0]
    return (commits[-1] if commits else "NONE", jp_align.vol_code(file), file)


def make_plan(blocks: list[dict], prior: set[int]) -> dict:
    """排雷不替代抽样；子波内按 id 等距取样。prior 是切换抽样前已审的块。"""
    waves = defaultdict(list)
    flagged = {}
    for b in blocks:
        i = b["id"]
        if i in prior:
            continue
        waves[group_key(b)].append(i)
        if reason := red_flag(b):
            flagged[str(i)] = reason
    groups = []
    for key, ids in sorted(waves.items()):
        k = 8 if len(ids) >= 15 else 4
        if key[0] == "NONE" or len(ids) <= k:
            sampled = ids
        else:
            sampled = [ids[round(i * (len(ids) - 1) / (k - 1))] for i in range(k)]
        groups.append(
            {
                "key": list(key),
                "sampled": sampled,
                "deferred": [
                    i for i in ids if i not in sampled and str(i) not in flagged
                ],
            }
        )
    return {"prior": sorted(prior), "groups": groups, "flagged": flagged}


def decisions(
    doc: dict, blocks: list[dict], verdicts: dict[int, dict]
) -> tuple[set[int], set[int], set[int]]:
    """返回缺判定的首轮、应升级的覆盖外块、允许自动放行的覆盖外块。"""
    manual = {i for i, v in verdicts.items() if v["cls"] != "auto"}
    prior = set(doc["prior"])
    expected = make_plan(blocks, prior)
    if not prior <= manual or any(doc.get(k) != v for k, v in expected.items()):
        raise ValueError("抽样计划与审查材料、排雷或已审记录不一致")
    flags = defaultdict(set)
    for i in prior:
        flags[group_key(blocks[i])].add(i)
    for key in expected["flagged"]:
        flags[group_key(blocks[int(key)])].add(int(key))
    missing, escalation, allowed = set(), set(), set()
    upgraded = set(doc.get("upgraded", []))
    for group in expected["groups"]:
        judged = set(group["sampled"]) | flags[tuple(group["key"])]
        if lack := judged - manual:
            missing.update(lack)
            continue
        deferred = set(group["deferred"]) - manual
        judged.update(set(group["deferred"]) & manual)
        kinds = Counter(verdicts[i]["verdict"] for i in judged)
        if (
            kinds["suspect"]
            or len(judged) - kinds["ok"] >= 2
            or upgraded.intersection(group["deferred"])
        ):
            escalation.update(deferred)
        else:
            allowed.update(deferred)
    return missing, escalation, allowed
