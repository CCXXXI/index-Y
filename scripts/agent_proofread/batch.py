"""按一次审定的全部候选预演；只输出可复核、可逐处归属的独立修订。"""

import json
import re
import shutil
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from xml.etree import ElementTree

import jp_align
from agent_proofread import apply_rules as ar
from agent_proofread import verify_findings as vf
from agent_proofread.review import (
    JP,
    ROOT,
    Sources,
    X,
    Y,
    encode,
    merge,
    save,
    sha,
    source_id,
)
from sync import x2y


def decisions(folder, plan):
    findings, records = merge(folder, plan, [])
    if json.loads((folder / "findings.json").read_bytes()) != findings:
        raise ValueError("发现清单与验收结果不符，请重新 collect")
    doc = json.loads((folder / "decisions.json").read_bytes())
    if doc.keys() - {"accept", "reject", "replace", "correct", "bounds", "locate"}:
        raise ValueError("未知裁决字段")
    yes, no = doc["accept"], doc["reject"]
    if (
        not isinstance(yes, list)
        or not isinstance(no, dict)
        or any(type(i) is not int for i in yes)
        or Counter([str(i) for i in yes] + list(no))
        != Counter(str(i) for i in range(1, len(findings) + 1))
    ):
        raise ValueError("每项发现必须恰有一个采纳或不采结论")
    if not all(isinstance(v, str) and v.strip() for v in no.values()):
        raise ValueError("不采须说明原因")
    for key, changes in doc.get("correct", {}).items():
        if key not in {str(i) for i in yes} or changes.keys() - {
            "quote",
            "jp_evidence",
            "line",
        }:
            raise ValueError(f"无效引文校正：{key}")
        f = findings[int(key) - 1]
        if "line" in changes and (
            type(changes["line"]) is not int
            or not any(
                name == f["file"]
                and lo <= f["line"] <= hi
                and lo <= changes["line"] <= hi
                for scope in plan["scopes"]
                for name, lo, hi in scope
            )
        ):
            raise ValueError("校正超出原主区间")
        if any(
            not isinstance(changes[k], str) or not changes[k].strip()
            for k in changes.keys() - {"line"}
        ):
            raise ValueError("校正引文不能为空")
        f.update(changes)
    vf.verify(plan["vol"], findings, JP)
    return findings, doc, list(dict.fromkeys(r["model"] for r in records))


def candidates(folder, doc, stage):
    groups = {}
    bounds = {}
    rules = []
    changed = {}
    replace = doc.get("replace", {})
    anchored = doc.get("bounds", {})
    shutil.copytree(ROOT / "rules", stage)
    for path in sorted((folder / "candidates").glob("*.tsv")):
        name = path.stem
        section = "*" if name == "_common" else ar.resolve_vol(name)
        if section in groups or (section != "*" and name != jp_align.vol_code(section)):
            raise ValueError(f"按卷码或 _common 命名候选：{name}")
        rows = ar.parse_tsv(path)
        ar.validate(rows)
        groups[section] = rows
        target = stage / (("_common" if section == "*" else section) + ".tsv")
        remove = replace.get(name, [])
        if not isinstance(remove, list) or len(set(remove)) != len(remove):
            raise ValueError(f"{name} 替换清单非法")
        content = ar.merged_tsv(target, rows, remove).encode()
        target.write_bytes(content)
        changed["rules/" + target.name] = sha(content)
        for old, new, note in rows:
            if old in anchored:
                literal = anchored[old]
                if not isinstance(literal, str) or not literal or "\n" in literal:
                    raise ValueError("定界片段须为单行非空字面值")
                bounds[section, old] = literal
            rules.append({"section": name, "old": old, "new": new, "note": note})
    if set(replace) - {r["section"] for r in rules} or set(anchored) - {
        o for _, o in bounds
    }:
        raise ValueError("替换或定界清单没有相应候选")
    return groups, bounds, rules, changed


def check_note(code, note, jp, sources, location, page):
    if code in sources.exempt and code not in sources.pages:
        if not note.strip():
            raise ValueError(f"{location} 缺少豁免卷修订理由")
        return
    prefix, _, reason = note.partition("；")
    cites = re.findall("「([^」]+)」", prefix)
    if not cites or not reason.strip():
        raise ValueError(f"{location} 注释须为 原文「连续引文」；理由")
    for cite in cites:
        if not sources.contains(code, cite, page) or (
            page is None and jp is not None and cite not in jp
        ):
            raise ValueError(f"{location} 日文依据未在原文页和对应行核实：{cite}")


def changes(vol, path, raw, spots, old_pipeline, new_pipeline, keys, sources, locate):
    """独立投射到旧 Y 和新 Y，按旧 Y 偏移逆序合成，防同一行的成功掩盖漏改。"""
    rel = path.relative_to(X).as_posix()
    code = jp_align.vol_code(vol)
    prior = {k: v.copy() for k, v in spots.items()}
    final = {k: v.copy() for k, v in spots.items()}
    before = ar.project_spans(
        path, raw, ar.sequence(vol, old_pipeline), prior, baseline=True
    )
    after = ar.project_spans(path, raw, ar.sequence(vol, new_pipeline), final)
    if before != (Y / rel).read_text(encoding="utf8") or after != x2y.apply_rules(
        vol, raw, new_pipeline
    ):
        raise ValueError(f"{rel} 生产管道与模拟不符")
    if len(before.splitlines()) != len(after.splitlines()) or len(
        raw.splitlines()
    ) != len(after.splitlines()):
        raise ValueError(f"{rel} 行结构改变")
    ElementTree.fromstring(after)
    xs, ys, jp = sources.lines(rel)
    new_lines = after.splitlines()
    hits = []
    edits = []
    affected = set()
    for key, positions in spots.items():
        idx, new, note = keys[key]
        for (a, b), (start, end), (lo, hi) in zip(
            positions, prior[key], final[key], strict=True
        ):
            line = raw.count("\n", 0, a) + 1
            place = f"{rel}:{line}"
            if (
                "\n" in raw[a:b]
                or "\n" in before[start:end]
                or after[lo:hi] != new
                or before[start:end] == new
            ):
                raise ValueError(f"{place} 候选无独立修订或终态不符：{key[1]}")
            page = locate.get(f"{path.name}:{line}")
            check_note(code, note, jp[line - 1] if jp else None, sources, place, page)
            hits.append(
                {
                    "rule": idx,
                    "path": rel,
                    "line": line,
                    "offset": a - raw.rfind("\n", 0, a) - 1,
                }
            )
            affected.add(line)
            edits.append((start, end, new))
    predicted = before
    last = len(before)
    for a, b, value in sorted(edits, reverse=True):
        if b > last:
            raise ValueError(f"{rel} 交叠改写，请扩大上下文合并候选")
        predicted = predicted[:a] + value + predicted[b:]
        last = a
    if predicted != after:
        raise ValueError(f"{rel} 实际差异超出候选范围（检查替换掉的既有规则）")
    rows = [
        {
            "path": rel,
            "line": n,
            "x": xs[n - 1],
            "before": ys[n - 1],
            "after": new_lines[n - 1],
            "jp": jp[n - 1] if jp else None,
        }
        for n in sorted(affected)
    ]
    return hits, rows, sha(after.encode())


def simulate(folder, doc, sources):
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / "rules"
        groups, bounds, rules, files = candidates(folder, doc, stage)
        old_pipeline = x2y.load_rules()
        new_pipeline = x2y.load_rules(stage)
    hits = []
    rows = []
    keys = {}
    for section, candidates_in_section in groups.items():
        for old, new, note in candidates_in_section:
            keys[section, old] = (len(keys) + 1, new, note)
    if groups:
        for vol, path, raw, spots in ar.scan_candidates(groups, bounds):
            if not spots:
                # 通用段可命中中间文本，删除旧规则也可改变没有候选的文件。
                if "*" in groups or vol in groups:
                    empty = {k: [] for k in keys if k[0] in (vol, "*")}
                    output = ar.project_spans(
                        path, raw, ar.sequence(vol, new_pipeline), empty
                    )
                    if output != (Y / path.relative_to(X)).read_text(encoding="utf8"):
                        raise ValueError(f"{path} 变化没有对应 X 命中")
                continue
            for key in keys:
                if key[0] in (vol, "*"):
                    spots.setdefault(key, [])
            local, diff, digest = changes(
                vol,
                path,
                raw,
                spots,
                old_pipeline,
                new_pipeline,
                keys,
                sources,
                doc.get("locate", {}),
            )
            hits.extend(local)
            rows.extend(diff)
            files[path.relative_to(ROOT / "index-X").as_posix()] = digest
    if {h["rule"] for h in hits} != set(range(1, len(rules) + 1)):
        raise ValueError("存在无实际命中的候选")
    return {"files": files, "hits": hits, "rows": rows, "rules": rules}


def preview(folder, plan):
    inputs = input_id(folder)
    findings, doc, models = decisions(folder, plan)
    sources = Sources()
    code = jp_align.vol_code(plan["vol"])
    result = simulate(folder, doc, sources)
    rows = {(r["path"], r["line"]): r for r in result["rows"]}
    locate = doc.get("locate", {})
    if set(locate) - {f"{Path(path).name}:{line}" for path, line in rows}:
        raise ValueError("回查原文页没有相应修订位置")
    for i in doc["accept"]:
        f = findings[i - 1]
        evidence = f.get("jp_evidence")
        page = locate.get(f"{f['file']}:{f['line']}")
        if (
            not f["quote_ok"]
            or f["found_at"] != f["line"]
            or (
                evidence is not None
                and (
                    not f["jp_ok"]
                    or f.get("jp_flex")
                    or (page is None and f["jp_on_line"] is False)
                    or not sources.contains(code, vf.norm_jp(evidence), page)
                )
            )
        ):
            raise ValueError(f"发现 {i} 引文未核实或错行，先校正或不采")
        rel = f"{plan['vol']}/OEBPS/Text/{f['file']}"
        related = [
            rows[rel, n]
            for n in range(f["line"], f["found_end"] + 1)
            if (rel, n) in rows
        ]
        if not related or (
            f["found_at"] == f["found_end"]
            and all(
                vf.strip_cn(r["before"]).count(vf.strip_cn(f["quote"]))
                <= vf.strip_cn(r["after"]).count(vf.strip_cn(f["quote"]))
                for r in related
            )
        ):
            raise ValueError(f"发现 {i} 对应引文未改，核对候选或补足引文")
    result.update(
        code=code,
        base=plan["base"],
        models=models,
        accepted=len(doc["accept"]),
        rejected={
            k: f"{findings[int(k) - 1]['file']}:{findings[int(k) - 1]['line']} {findings[int(k) - 1]['quote']}：{v}"
            for k, v in doc["reject"].items()
        },
        replace=doc.get("replace", {}),
    )
    result["sources"] = source_id(
        {code} | {jp_align.vol_code(h["path"]) for h in result["hits"]}
    )
    if inputs != input_id(folder) or source_id([code]) != plan["original"]:
        raise ValueError("预览期间材料或原文漂移")
    result["inputs"] = inputs
    lines = [summary(result)]
    for r in result["rows"]:
        page = locate.get(f"{Path(r['path']).name}:{r['line']}")
        lines.extend(
            [
                "",
                f"{r['path']}:{r['line']}",
                f"X {r['x']}",
                f"- {r['before']}",
                f"+ {r['after']}",
                f"JP 回查原文页 {page}"
                if page
                else f"JP {r['jp'] if r['jp'] is not None else '无直读，逐处检索或核实豁免'}",
            ]
        )
    data = "\n".join(lines).encode()
    result["report"] = sha(data)
    save(folder / "preview.md", data)
    save(folder / "preview.json", encode(result))
    print(lines[0])
    print(
        f"审阅 preview.md、候选及不采理由，确认后 apply {folder} --approve {sha(encode(result))}"
    )


def input_id(folder):
    files = ["plan.json", "accepted.json", "findings.json", "decisions.json"]
    files.extend(
        sorted(
            p.relative_to(folder).as_posix()
            for p in (folder / "candidates").glob("*.tsv")
        )
    )
    return sha(encode({k: sha((folder / k).read_bytes()) for k in files}))


def summary(doc):
    hits, rows = doc["hits"], doc["rows"]
    vols = {jp_align.vol_code(h["path"]) for h in hits} - {doc["code"]}
    count = doc["accepted"]
    rejected = doc["rejected"]
    result = [
        f"上报 {count + len(rejected)} 项，采纳 {count} 项；{len(doc['rules'])} 条规则，{len(hits)} 次命中，变更 {len(rows)} 行。"
    ]
    for main, label in [(True, doc["code"]), (False, f"附带 {len(vols)} 卷")]:
        n, l = (
            sum((jp_align.vol_code(r["path"]) == doc["code"]) == main for r in group)
            for group in (hits, rows)
        )
        result.append(f"{label}：{n} 处、{l} 行。")
    result.extend(f"不采第 {i} 项：{text}" for i, text in rejected.items())
    for sec, olds in doc["replace"].items():
        result.extend(f"{sec} 取代旧规则：{o}" for o in olds)
    by_rule = defaultdict(Counter)
    for hit in hits:
        by_rule[hit["rule"]][f"{Path(hit['path']).name}:L{hit['line']}"] += 1
    for i, r in enumerate(doc["rules"], 1):
        locs = by_rule[i]
        locations = "、".join(f"{k}×{v}" if v > 1 else k for k, v in locs.items())
        result.append(f"{r['section']} {r['old']}→{r['new']}（{locations}）")
    return "\n".join(result)
