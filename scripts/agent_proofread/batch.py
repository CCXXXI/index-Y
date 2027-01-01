"""按一次审定的全部候选预演；只输出可复核、可逐处归属的独立修订。"""

import io
import json
import re
import shutil
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from xml.etree import ElementTree

import jp_align
from agent_proofread import apply_rules as ar
from agent_proofread import audit, peer, progress, reports, review, scope, sheet
from agent_proofread import verify_findings as vf
from agent_proofread.review import (
    JP,
    ROOT,
    Sources,
    X,
    Y,
    encode,
    evidence,
    guide,
    merge,
    save,
    search_pattern,
    sha,
    show_matches,
    source_id,
)
from sync import x2y
from sync.epub_text import text_files

SCAN_FILES = {
    "sheet": "edits.tsv",
    "preview": "preview.md",
    "delta": "delta.md",
    "audit": "audit/report.md",
    "first": "audit/first.md",
    "recheck": "recheck/report.md",
}


def decisions(
    folder, plan, sources=None, receipt_dir=None, *, partial=False, edited=None
):
    # 归并先在临时目录验整卷；阅读回执仍按派发时的绝对路径验收。
    findings, records = merge(receipt_dir or folder, plan, [])
    if json.loads((folder / "findings.json").read_bytes()) != findings:
        raise ValueError("发现清单与验收结果不符，请重新 collect")
    doc = json.loads((folder / "decisions.json").read_bytes())
    if doc.keys() - {"accept", "reject", "replace", "correct", "bounds", "locate"}:
        raise ValueError("未知裁决字段")
    sources = sources or Sources()
    try:
        tables, refs = sheet.read(
            folder, plan, doc, findings, sources=sources, edited=edited
        )
    except sheet.InvalidRows as exc:
        if not partial:
            raise
        tables, refs = sheet.tables_for(exc.parsed)
        raise structure_error(tables, refs, doc, str(exc)) from exc
    # refs 按 (段, old) 唯一；同键多行不能用最后一行的来源和定位代替整组。
    if partial and len(refs) != sum(len(rows) for rows, _ in tables.values()):
        raise structure_error(tables, refs, doc)
    validate_decisions(plan, findings, doc, partial=partial)
    vf.verify(plan["vol"], findings, JP, sources.aligned)
    models = list(dict.fromkeys(r["model"] for r in records))
    return findings, doc, models, tables, refs


def validate_decisions(plan, findings, doc, *, partial):
    yes, no = doc["accept"], doc["reject"]
    if (
        not isinstance(yes, list)
        or not isinstance(no, dict)
        or any(type(i) is not int for i in yes)
        or not Counter([str(i) for i in yes] + list(no))
        <= Counter(str(i) for i in range(1, len(findings) + 1))
        or (not partial and len(yes) + len(no) != len(findings))
    ):
        raise ValueError("每项发现必须恰有一个采纳或不采结论")
    if not all(isinstance(v, str) and v.strip() for v in no.values()):
        raise ValueError("不采须说明原因")
    if not partial and doc.get("pending"):
        raise ValueError("编辑表仍有待查位置，用 check 查看")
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


def bound_literal(literal):
    if not isinstance(literal, str) or not literal or "\n" in literal:
        raise ValueError("定界片段须为单行非空字面值")
    return literal


def candidates(tables, doc, stage=None):
    """局检只在内存合表。完整预览和应用另在临时目录生成生产规则。"""
    groups = {}
    bounds = {}
    rules = []
    changed = {}
    replace = doc.get("replace", {})
    anchored = doc.get("bounds", {})
    allowed = {str(i) for i in doc["accept"]} | {"P"}
    if stage is not None:
        shutil.copytree(ROOT / "rules", stage)
    for name, (rows, origins) in tables.items():
        section = "*" if name == "_common" else ar.resolve_vol(name)
        if section in groups or (section != "*" and name != jp_align.vol_code(section)):
            raise ValueError(f"按卷码或 _common 命名候选：{name}")
        ar.validate(rows)
        groups[section] = rows
        target = (stage or ROOT / "rules") / (
            ("_common" if section == "*" else section) + ".tsv"
        )
        remove = replace.get(name, [])
        if not isinstance(remove, list) or len(set(remove)) != len(remove):
            raise ValueError(f"{name} 替换清单非法")
        content = ar.merged_tsv(target, rows, remove).encode()
        if stage is not None:
            target.write_bytes(content)
            changed["rules/" + target.name] = sha(content)
        for old, new, note in rows:
            if old in anchored:
                bounds[section, old] = bound_literal(anchored[old])
            tags = origins[old].split(",") if old in origins else []
            if set(tags) - allowed or len(set(tags)) != len(tags):
                raise ValueError(f"{name} 来源须为不重复的采纳编号或 P：{old}")
            rules.append(
                {
                    "section": name,
                    "old": old,
                    "new": new,
                    "note": note,
                    "origin": sorted(tags),
                }
            )
    if set(replace) - {r["section"] for r in rules} or set(anchored) - {
        o for _, o in bounds
    }:
        raise ValueError("替换或定界清单没有相应候选")
    return groups, bounds, rules, changed


def check_note(code, note, jp, sources, location, page):
    if code in sources.exempt and code not in sources.pages:
        if not note.strip():
            raise ValueError(f"{location} 缺少豁免卷修订理由")
        return []
    prefix, _, reason = note.partition("；")
    cites = re.findall("「([^」]+)」", prefix)
    if not cites or not reason.strip():
        raise ValueError(f"{location} 注释须为 原文「连续引文」；理由")
    bad = [
        cite
        for cite in cites
        if not sources.contains(code, cite, page)
        or (page is None and jp is not None and cite not in jp)
    ]
    if bad:
        raise ValueError(f"{location} 日文依据未在原文页和对应行核实：{'、'.join(bad)}")
    return cites


def clashes(name, section, rows, refs, doc):
    path = ROOT / "rules" / f"{section}.tsv"
    old_keys = {r[0] for r in ar.parse_tsv(path)} if path.exists() else set()
    old_keys.difference_update(doc.get("replace", {}).get(name, []))
    for old, _, _ in rows:
        if old in old_keys:
            yield f"{refs[name, old]} 与既有规则撞 old：{old}；核对旧 Y 和 replace"
            old_keys.remove(old)


def check_local(plan, findings, doc, tables, refs, sources):
    """合报已知撞键和采纳引文问题。复杂映射仍以实际命中逐处投射为准。"""
    problems = []
    linked = defaultdict(list)
    main = jp_align.vol_code(plan["vol"])
    for name, (rows, origins) in tables.items():
        section = "_common" if name == "_common" else ar.resolve_vol(name)
        problems.extend(clashes(name, section, rows, refs, doc))
        if name in (main, "_common"):
            for old, new, _ in rows:
                for tag in origins.get(old, "").split(","):
                    linked[tag].append((old, new, refs[name, old]))
    for i in doc["accept"]:
        f = findings[i - 1]
        evidence = f.get("jp_evidence")
        page = doc.get("locate", {}).get(f"{f['file']}:{f['line']}")
        if (
            not f["quote_ok"]
            or f["found_at"] != f["line"]
            or (
                evidence is not None
                and (
                    not f["jp_ok"]
                    or f.get("jp_flex")
                    or (page is None and f["jp_on_line"] is False)
                    or not sources.contains(main, vf.norm_jp(evidence), page)
                )
            )
        ):
            problems.append(
                f"发现 {i} 引文未核实或错行：{f['file']}:{f['line']}，核对中文引文、日文依据及原文页{page or ''}，先校正或不采"
            )
    if not linked[""]:  # 无来源的三列表仍须由最终逐处归属判断。
        for i in doc["accept"]:
            f = findings[i - 1]
            choices = linked[str(i)]
            if not choices or not f["quote_ok"] or f["found_at"] != f["found_end"]:
                continue
            quote = f["quote"]
            if not all(
                old == quote and quote in new and not re.search(r"[<>&]", new)
                for old, new, _ in choices
            ):
                continue
            rel = f"{plan['vol']}/OEBPS/Text/{f['file']}"
            xs, ys, _ = sources.lines(rel)
            n = f["found_at"] - 1
            if (
                xs[n] == ys[n]
                and ys[n].count(quote) == 1
                and vf.strip_cn(ys[n]).count(vf.strip_cn(quote)) == 1
            ):
                places = "、".join(where for _, _, where in choices)
                problems.append(
                    f"{places} 发现 {i} 对应引文未改：新串仍含完整旧引文，核对候选和编号"
                )
    if problems:
        raise ValueError("本地核验失败（全语料扫描前）：\n" + "\n".join(problems))


def check(folder, plan, *, edited=None, sources=None):
    """允许未裁决项，仅检查已有输入；不扫描全库、不写预览。"""
    sources = sources or Sources()
    findings, doc, _, tables, refs = decisions(
        folder, plan, sources, partial=True, edited=edited
    )
    check_tables(folder, plan, findings, doc, tables, refs, sources)
    return findings, doc


def structure_error(tables, refs, doc, *errors):
    """坏表只比较可定位的旧串，不以残缺的来源、引文或目标作裁决。"""
    problems = list(errors)
    anchored = doc.get("bounds", {})
    for name, (rows, _) in tables.items():
        for old, count in Counter(old for old, _, _ in rows).items():
            if count > 1:
                problems.append(f"{refs[name, old]} 候选内 old 重复: {old[:40]}")
        try:
            vol = "_common" if name == "_common" else ar.resolve_vol(name)
            problems.extend(clashes(name, vol, rows, refs, doc))
        except SystemExit as exc:
            problems.append(f"{name} 未检查：{exc}")
            continue
        if name == "_common":
            continue
        if name != jp_align.vol_code(vol):
            problems.append(f"{name} 未检查：按卷码或 _common 命名候选")
            continue
        valid = {}
        bounds = {}
        for row in rows:
            old = row[0]
            if old in valid:
                continue
            try:
                ar.validate([row])
                if old in anchored:
                    bounds[vol, old] = bound_literal(anchored[old])
            except (ValueError, SystemExit) as exc:
                problems.append(f"{refs[name, old]} 未检查：{exc}")
                continue
            valid[old] = row
        if valid:
            items, errors = scan_volume(vol, list(valid.values()), bounds, refs)
            problems.extend(errors)
            for _, path, raw, spots in items:
                check_overlaps(
                    path.relative_to(X).as_posix(), raw, spots, problems, refs
                )
    return ValueError(
        "局检失败（未展开项未检查落点；整表裁决、引文和定位须修正后重检）：\n"
        + "\n".join(problems)
    )


def scan_volume(vol, rows, bounds, refs):
    files = ((vol, path) for path in text_files(X / vol))
    code = jp_align.vol_code(vol)
    labels = {(vol, old): refs[code, old] for old, _, _ in rows}
    return ar.scan_files({vol: rows}, bounds, files, labels=labels)


def check_tables(folder, plan, findings, doc, tables, refs, sources):
    check_local(plan, findings, doc, tables, refs, sources)
    groups, bounds, _, _ = candidates(tables, doc)
    problems = []
    known = {}
    for vol, rows in groups.items():
        if vol == "*":
            continue  # 通用段没有指定卷，不能预设命中范围。
        items, errors = scan_volume(vol, rows, bounds, refs)
        problems.extend(errors)
        check_spots(items, problems, rule_keys({vol: rows}), sources, doc, refs=refs)
        known.update(
            {
                path.relative_to(X).as_posix(): (raw, spots)
                for _, path, raw, spots in items
                if spots
            }
        )
    if problems:
        raise ValueError("分卷局检失败：\n" + "\n".join(problems))
    if groups:
        advise(folder, known, groups, bounds, sources, doc, refs)
    print(f"局检通过：{len(refs)} 条候选；通用段落点、跨卷归属和双模拟留待 preview。")


def advise(folder, known, groups, bounds, sources, doc, refs):
    """复用局检命中文件和收件索引，仅报能定位的风险；未见不证明无冲突。"""
    keys = rule_keys(groups)
    literals = [key for key in keys if key not in bounds and ar.is_literal(key[1])]
    indexed = (
        evidence(folder)[0].get("x_files", {})
        if (folder / "evidence.json").exists()
        else {}
    )
    # 分卷长串的实命中也能给未登记短串定位。不要把所有词再扫一遍所有命中文件。
    located = defaultdict(set)
    for rel, (_, spots) in known.items():
        for key in spots:
            located[bounds.get(key, key[1])].add(rel)
    warnings = []
    common = defaultdict(dict)
    for key in literals:
        section, old = key
        files = set(indexed.get(old, ()))
        if old not in indexed:
            files.update(indexed.get(f"<p>{old}</p>", ()))
            if section == "*":
                files.update(known)
            else:
                for longer, paths in located.items():
                    if old in longer:
                        files.update(paths)
        foreign = {}
        for rel in sorted(files):
            vol = rel.partition("/")[0]
            if section == vol or vol in foreign:
                continue
            if rel not in known:
                path = scope.checked_path(X, rel)
                known[rel] = path.read_text(encoding="utf8"), {}
            raw, _ = known[rel]
            pos = raw.find(old)
            if pos < 0:
                continue
            if section == "*":
                common[rel][key] = [m.span() for m in re.finditer(re.escape(old), raw)]
            else:
                foreign[vol] = scope.reference(rel, raw.count("\n", 0, pos) + 1)
        if foreign:
            warnings.append(
                f"{refs[jp_align.vol_code(section), old]} 跨卷命中：{old}；各卷示例 {'、'.join(foreign.values())}"
            )
    shared = [
        (rel.partition("/")[0], X / rel, known[rel][0], known[rel][1] | matches)
        for rel, matches in common.items()
    ]
    check_spots(shared, warnings, keys, sources, doc, refs=refs)
    if warnings:
        print("范围提示（仅据已定位的 X；须核对引文、扩大旧串或定界，不自动改归属）：")
        print(*warnings, sep="\n")


def rule_keys(groups):
    keys = {}
    for section, rows in groups.items():
        for old, new, note in rows:
            keys[section, old] = (len(keys) + 1, new, note)
    return keys


def rule_label(key, refs):
    section, old = key
    name = "_common" if section == "*" else jp_align.vol_code(section)
    return refs[name, old] if refs else old


def check_overlaps(rel, raw, spots, problems, refs, on_overlap=None):
    spans = sorted((a, b, key) for key, matches in spots.items() for a, b in matches)
    # 按交叠连通区间分组；长串内的多个不相邻短串也属同一仲裁组。
    i = 0
    while i < len(spans):
        start, end, _ = spans[i]
        j = i + 1
        while j < len(spans) and spans[j][0] < end:
            end = max(end, spans[j][1])
            j += 1
        if j > i + 1:
            line = raw.count("\n", 0, start) + 1
            place = f"{rel}:{line}"
            group = list(dict.fromkeys(key for _, _, key in spans[i:j]))
            labels = " / ".join(rule_label(key, refs) for key in group)
            problems.append(f"{place} 候选交叠：{labels}")
            if on_overlap:
                on_overlap(place, group)
        i = j


def check_spots(
    items, problems, keys, sources, doc, *, refs=None, on_overlap=None, projecting=False
):
    """以扫描所得真实区间核对交叠和逐行依据；不从修订理由中另取引文。"""
    locate = doc.get("locate", {})
    targets = doc.get("targets", {})
    fallback = defaultdict(dict)

    for vol, path, raw, spots in items:
        if not spots:
            continue
        code = jp_align.vol_code(vol)
        rel = path.relative_to(X).as_posix()
        _, _, jp = sources.lines(rel)
        check_overlaps(rel, raw, spots, problems, refs, on_overlap)
        for key, positions in spots.items():
            note = keys[key][2]
            source = f"{rule_label(key, refs)} " if refs else ""
            lines = [raw.count("\n", 0, a) + 1 for a, _ in positions]
            if key in targets and (len(lines) != 1 or (rel, lines[0]) != targets[key]):
                places = "、".join(scope.reference(rel, n) for n in lines)
                problems.append(
                    f"{source}定位或预填候选存在未确认落点：{places} {key[1]}，请显式定界"
                )
            for n in sorted(set(lines)):
                page = locate.get(f"{path.name}:{n}")
                try:
                    cites = check_note(
                        code,
                        note,
                        jp[n - 1] if jp else None,
                        sources,
                        f"{rel}:{n}",
                        page,
                    )
                except ValueError as exc:
                    problems.append(f"{source}{exc}（旧串：{key[1]}）")
                    continue
                if projecting and (page is not None or jp is None):
                    for cite in cites:
                        for name, excerpt in sources.contexts(code, cite, page):
                            fallback[rel, n][f"回查原文页 {name}：{excerpt}"] = None
    return fallback


def changes(
    vol, path, raw, spots, sequences, new_pipeline, keys, sources, locate, fallback
):
    """独立投射到旧 Y 和新 Y，按旧 Y 偏移逆序合成，防同一行的成功掩盖漏改。"""
    rel = path.relative_to(X).as_posix()
    prior = {k: v.copy() for k, v in spots.items()}
    final = {k: v.copy() for k, v in spots.items()}
    old_seq, new_seq = sequences
    before = ar.project_spans(path, raw, old_seq, prior, baseline=True)
    after = ar.project_spans(path, raw, new_seq, final)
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
        idx, new, _ = keys[key]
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
            y_start = start - before.rfind("\n", 0, start) - 1
            hits.append(
                {
                    "rule": idx,
                    "path": rel,
                    "line": line,
                    "offset": a - raw.rfind("\n", 0, a) - 1,
                    "y_span": [y_start, y_start + end - start],
                    "reported": [],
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
    for row in rows:
        n = row["line"]
        if jp is None or f"{path.name}:{n}" in locate:
            row["fallback"] = "\n".join(fallback[rel, n]) or "无原文豁免"
    return hits, rows, sha(after.encode())


def simulate(folder, doc, sources, tables, *, on_overlap=None, refs=None, corpus=None):
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / "rules"
        groups, bounds, rules, files = candidates(tables, doc, stage)
        old_pipeline = x2y.load_rules()
        new_pipeline = x2y.load_rules(stage)
    hits = []
    rows = []
    keys = rule_keys(groups)
    if groups:
        locate = doc.get("locate", {})
        compile_cache = {}
        seqs = {}

        def vol_seqs(vol):
            if vol not in seqs:
                seqs[vol] = (
                    ar.compiled_sequence(vol, old_pipeline, compile_cache),
                    ar.compiled_sequence(vol, new_pipeline, compile_cache),
                )
            return seqs[vol]

        labels = {key: rule_label(key, refs) for key in keys} if refs else None
        items, problems = ar.scan_corpus(groups, bounds, labels=labels, corpus=corpus)
        fallback = check_spots(
            items,
            problems,
            keys,
            sources,
            doc,
            refs=refs,
            on_overlap=on_overlap,
            projecting=True,
        )
        if problems:
            raise ValueError("前置核验失败（回放前）：\n" + "\n".join(problems))
        for vol, path, raw, spots in items:
            if vol not in groups and "*" not in groups:
                continue
            # 通用段可命中中间文本，删除旧规则也可改变没有候选的文件。
            for key in keys:
                if key[0] in (vol, "*"):
                    spots.setdefault(key, [])
            if not any(spots.values()):
                output = ar.project_spans(path, raw, vol_seqs(vol)[1], spots)
                if output != (Y / path.relative_to(X)).read_text(encoding="utf8"):
                    raise ValueError(f"{path} 变化没有对应 X 命中")
                continue
            local, diff, digest = changes(
                vol,
                path,
                raw,
                spots,
                vol_seqs(vol),
                new_pipeline,
                keys,
                sources,
                locate,
                fallback,
            )
            hits.extend(local)
            rows.extend(diff)
            files[path.relative_to(ROOT / "index-X").as_posix()] = digest
    if {h["rule"] for h in hits} != set(range(1, len(rules) + 1)):
        raise ValueError("存在无实际命中的候选")
    return {"files": files, "hits": hits, "rows": rows, "rules": rules}


def attribute(result, findings, doc, plan, sources):
    """单独代入每处真实 Y 区间，确认采纳引文确被该处改动，不以同行变化归因。"""
    by_line = defaultdict(list)
    for hit in result["hits"]:
        by_line[hit["path"], hit["line"]].append(hit)
    rows = {(r["path"], r["line"]): r for r in result["rows"]}
    locate = doc.get("locate", {})
    if set(locate) - {f"{Path(path).name}:{line}" for path, line in rows}:
        raise ValueError("回查原文页没有相应修订位置")
    for i in sorted(doc["accept"]):
        f = findings[i - 1]
        rel = f"{plan['vol']}/OEBPS/Text/{f['file']}"
        _, ys, _ = sources.lines(rel)
        start = f["line"]
        before = ys[start - 1 : f["found_end"]]
        after = before.copy()
        needle = vf.strip_cn(f["quote"])

        def occurrences(lines, needle=needle):
            return vf.strip_cn("\n".join(lines)).count(needle)

        original = occurrences(before)
        linked = False
        for k, line in enumerate(before):
            key = (rel, start + k)
            if key not in rows:
                continue
            after[k] = rows[key]["after"]
            for hit in by_line[key]:
                rule = result["rules"][hit["rule"] - 1]
                if rule["origin"] and str(i) not in rule["origin"]:
                    continue
                a, b = hit["y_span"]
                single = before.copy()
                single[k] = line[:a] + rule["new"] + line[b:]
                if occurrences(single) < original:
                    hit["reported"].append(i)
                    linked = True
        if not needle or not linked or occurrences(after) >= original:
            raise ValueError(f"发现 {i} 对应引文未改或来源不符，核对候选和编号")


def preview(
    folder,
    plan,
    since=None,
    *,
    sources=None,
    require_progress=False,
    receipt_dir=None,
    on_overlap=None,
    take=None,
):
    inputs = input_id(folder)
    identity = sha(encode(plan) + (folder / "accepted.json").read_bytes())
    previous = reports.snapshot(folder, since, identity) if since is not None else None
    # --since 只选择展示基准；跨版回退始终从上次成功发布的预览接续。
    last = None
    latest = folder / "preview.json"
    if latest.is_file():
        last_token = sha(latest.read_bytes())
        last = (
            previous
            if last_token == since
            else reports.archived(folder, last_token, identity)
        )
    elif (folder / "previews").exists() and any((folder / "previews").glob("*.json")):
        raise ValueError("缺少上次成功预览，不能核对撤回")
    sources = sources or Sources()
    edited = None
    if take is not None:
        if previous is None or previous["inputs"] != inputs or receipt_dir is not None:
            raise ValueError("选稿须使用未修改的归并首版")
        digest, ids = take
        edited, expected = audit.select(
            folder, plan, sources, previous, since, digest, ids
        )
    findings, doc, models, tables, refs = decisions(
        folder, plan, sources, receipt_dir, edited=edited
    )
    total = sum(len(rows) for rows, _ in tables.values())
    prefilled = doc.get("prefilled", 0)
    print(f"预览输入：显式候选 {total - prefilled} 条，预填 {prefilled} 条。")
    check_local(plan, findings, doc, tables, refs, sources)
    if require_progress or (folder / "progress.json").exists():
        progress.load(folder, plan).require_complete()
    code = jp_align.vol_code(plan["vol"])
    result = simulate(folder, doc, sources, tables, on_overlap=on_overlap)
    result.update(
        identity=identity,
        code=code,
        base=plan["base"],
        locate=doc.get("locate", {}),
        correct=doc.get("correct", {}),
        models=models,
        accepted=len(doc["accept"]),
        rejected={
            k: f"{findings[int(k) - 1]['file']}:{findings[int(k) - 1]['line']} {findings[int(k) - 1]['quote']}：{v}"
            for k, v in doc["reject"].items()
        },
        replace=doc.get("replace", {}),
    )
    attribute(result, findings, doc, plan, sources)
    result["sources"] = source_id(
        {code} | {jp_align.vol_code(h["path"]) for h in result["hits"]}
    )
    if (folder / "joined.json").exists():
        trace = json.loads((folder / "joined.json").read_bytes())
        result["packages"] = len(trace["seals"])
        if receipt_dir is None and (
            "editors" in trace or (folder / "packs/received.json").exists()
        ):
            # 归并后只允许修整卷表，不能重预览时静默删去复核意见或更换交件人。
            if last is None or any(
                last.get(k) != trace.get(k)
                for k in ("editors", "tips", "receipts", "peer_added", "audit_route")
            ):
                raise ValueError("归并记录与原交件不符")
            peer.verify_receipts(folder, trace)
        if "editors" in trace:
            if "audit_route" in trace:
                result["audit_route"] = trace["audit_route"]
                if take is not None:
                    result["selected"] = ids
                elif last is not None and "selected" in last:
                    result["selected"] = last["selected"]
                table = folder / "edits.tsv"
                if (
                    edited is None
                    and table.is_file()
                    and trace["sheet"] == sha(table.read_bytes())
                ):
                    reports.record_handoff(result, trace, refs)
                if receipt_dir is None and (folder / "recheck").is_dir():
                    result["recheck"] = sha(
                        (folder / "recheck/accepted.json").read_bytes()
                    )
            result["editors"] = trace["editors"]
            result["receipts"] = trace["receipts"]
            result["models"] = list(
                dict.fromkeys([*(e["model"] for e in trace["editors"]), *models])
            )
            result["tips"] = trace["tips"]
            if "peer_added" in trace:
                result["peer_added"] = trace["peer_added"]
            after = {(r["path"], r["line"]): r["after"] for r in result["rows"]}
            result["retained"] = [
                t["id"]
                for t in trace["tips"]
                if t["quote"] in after.get((t["path"], t["line"]), t["quote"])
            ]
    if last is not None and (lost := reports.withdrawals(last, result)):
        result["withdrawals"] = lost
    header = summary(result, details=False)
    if take is not None:
        actual = {(r["path"], r["line"]): r["after"] for r in result["rows"]}
        if actual != expected:
            raise ValueError("联合模拟与逐处选用的预查草稿不符，未写表")
        header += f"\n预查 {digest} 选稿：{', '.join(ids)}"
    materials = reports.render(result, sources, header, since, previous, refs)
    if take is not None:
        audit.verify(folder, result, digest)
        result["inputs"] = input_id(folder, edited=edited)
    else:
        result["inputs"] = inputs
    if inputs != input_id(folder) or source_id([code]) != plan["original"]:
        raise ValueError("预览期间材料或原文漂移")
    result["reports"] = {name: sha(data) for name, data in materials.items()}
    raw = encode(result)
    token = sha(raw)
    (folder / "previews").mkdir(exist_ok=True)
    outputs = {**materials, f"previews/{token}.json": raw, "preview.json": raw}
    if edited is not None:
        outputs = {"edits.tsv": edited, **outputs}
    save_selection(folder, outputs)
    if since is None:
        (folder / "delta.md").unlink(missing_ok=True)
    if receipt_dir is not None:
        return
    guide_preview(
        folder,
        token,
        header,
        materials,
        since,
        result,
        previous=previous,
        sources=sources,
    )


def save_selection(folder, outputs):
    """最后发布预览指纹；写件失败仍可针对同一首版重新选稿。"""
    saved = {}
    try:
        for name, data in outputs.items():
            path = folder / name
            before = path.read_bytes() if path.exists() else None
            save(path, data)
            saved[name] = before
    except BaseException:
        for name, before in reversed(saved.items()):
            path = folder / name
            if path.is_file() and path.read_bytes() == outputs[name]:
                if before is None:
                    path.unlink()
                else:
                    save(path, before)
        raise


def guide_preview(
    folder, token, header, materials, since, doc, *, previous=None, sources=None
):
    print(header)
    report = "preview.md" if since is None else "delta.md"
    guide(folder / report, materials[report].decode())
    print(
        f"定点回查：lookup {folder} --at 单元码:行号 …；续读：pages {folder} {Path(report).stem}"
    )
    if hints := reports.consistency(doc, previous=previous, sources=sources):
        review.deliver_recall(folder, hints, review.INLINE_BYTES // 2)
    print(f"修改后 preview {folder} --since {token}")
    suffix = ""
    if "audit_route" in doc:
        ledger = folder / "audit/accepted.json"
        if not ledger.is_file():
            print(f"预查未收齐，先审读首版。收齐后 audit {folder} 预查回执…")
            return
        digest = sha(ledger.read_bytes())
        audit.verify(folder, doc, digest, show=True)
        suffix = f" --audit {digest}"
        if "recheck" in doc:
            late = doc["recheck"]
            audit.verify(folder, doc, late, show=True, stage="recheck")
            suffix += f" --recheck {late}"
            count = sum(
                1 for _ in audit.risks(audit.comparison(folder, doc, "recheck"), doc)
            )
            print(f"送审后实质变动 {count} 行，由主审核对，不重复派发。")
        elif (
            json.loads((folder / "plan.json").read_bytes())["workflow"]["mode"]
            == "full"
        ):
            count = sum(
                1 for _ in audit.risks(audit.comparison(folder, doc, "audit"), doc)
            )
            if count:
                print(
                    f"相对首版实质变动 {count} 行。集中改完后一次 recheck {folder} --start {token}"
                )
                return
    print(f"确认后 apply {folder} --approve {token}{suffix}")


def scan_materials(folder, plan, keys, edited, output):
    """回查已生成的报告，不将其当成当前编辑表的模拟或批准凭据。"""
    paths = {key: folder / SCAN_FILES[key] for key in keys}
    if any(path.resolve() != path for path in paths.values()):
        raise ValueError("回查来源越界")
    files = {}
    if "sheet" in paths:
        if edited is None:
            edited = paths["sheet"].read_bytes()
            print(f"# 编辑表 --sheet {sha(edited)}", file=output)
        else:
            print(f"# 本次局检拟写表 {sha(edited)}，写入以局检回执为准", file=output)
        files["sheet"] = edited
    if keys == {"sheet"}:
        return files

    token = sha((folder / "preview.json").read_bytes())
    identity = sha(encode(plan) + (folder / "accepted.json").read_bytes())
    doc = reports.archived(folder, token, identity)
    peer.verify_receipts(folder, doc)
    print(f"# 已生成预览 {token}", file=output)
    if doc["inputs"] != input_id(folder, edited=edited):
        print("# 输入已变，预览为旧版，勿套用旧表行号。", file=output)
    for key in keys & {"preview", "delta"}:
        path = paths[key]
        if not path.is_file() or sha(raw := path.read_bytes()) != doc["reports"].get(
            path.name
        ):
            raise ValueError(f"{path.name} 未生成或漂移")
        files[key] = raw
    if "recheck" in keys:
        ledger = folder / "recheck/accepted.json"
        if not ledger.is_file():
            raise ValueError("增量终审未收齐")
        files["recheck"] = audit.sealed(
            folder, doc, sha(ledger.read_bytes()), stage="recheck"
        )[2]
    if keys & {"audit", "first"}:
        ledger = folder / "audit/accepted.json"
        if not ledger.is_file():
            raise ValueError("预查未收齐，不能回查预查意见或首版存档")
        digest = sha(ledger.read_bytes())
        initial, first, report, _, _ = audit.sealed(folder, doc, digest)
        print(f"# 预查 {digest}，表行号对应归并首版 {initial}", file=output)
        files["audit"] = report
        if "first" in paths:
            raw = paths["first"].read_bytes()
            if sha(raw) != first["reports"]["preview.md"]:
                raise ValueError("预查首版报告漂移")
            files["first"] = raw
    return files


def scan(folder, plan, scans, tallies, around, *, rows=(), edited=None):
    if around < 0:
        raise ValueError("上下文行数不能为负")
    requests = defaultdict(list)
    if rows:
        requests["sheet"] = []
    for show, queries in ((True, scans), (False, tallies)):
        for targets, expr in queries:
            pattern = search_pattern(expr)
            for key in dict.fromkeys(targets.split(",")):
                if key not in SCAN_FILES:
                    raise ValueError(f"无效回查来源：{key}")
                requests[key].append((show, pattern))
    output = io.StringIO()
    files = scan_materials(folder, plan, requests.keys(), edited, output)
    for key, searches in requests.items():
        name = SCAN_FILES[key]
        lines = files[key].decode().splitlines()
        matches = set()
        if key == "sheet" and rows:
            for n in rows:
                if not 1 <= n <= len(lines):
                    raise ValueError(f"edits.tsv 行号无效：{n}（共 {len(lines)} 行）")
                matches.add(n - 1)
            print(f"# {name} 指定 {len(matches)} 行", file=output)
        for show, pattern in searches:
            hits = {i for i, line in enumerate(lines) if pattern.search(line)}
            label = "匹配" if show else "计数"
            print(f"# {name} {label} {len(hits)} 行：{pattern.pattern}", file=output)
            if show:
                matches.update(hits)
        show_matches(output, name, lines, matches, around)
    return output.getvalue()


def input_id(folder, *, edited=None):
    files = ["plan.json", "accepted.json", "findings.json", "decisions.json"]
    if (folder / "joined.json").exists():
        files.append("joined.json")
    if (folder / "edits.tsv").exists():
        files.append("edits.tsv")
    if (folder / "progress.json").exists():
        files.extend(["review.md", "review.json", "progress.json"])
    files.extend(
        sorted(
            p.relative_to(folder).as_posix()
            for p in (folder / "candidates").glob("*.tsv")
        )
    )
    digests = {
        k: sha(
            edited
            if k == "edits.tsv" and edited is not None
            else (folder / k).read_bytes()
        )
        for k in files
    }
    return sha(encode(digests))


def totals(doc):
    hits, rows = doc["hits"], doc["rows"]
    vols = {jp_align.vol_code(h["path"]) for h in hits} - {doc["code"]}
    count = doc["accepted"]
    rejected = doc["rejected"]
    result = [
        f"上报 {count + len(rejected)} 项，采纳 {count} 项；{len(doc['rules'])} 条规则，{len(hits)} 次命中，变更 {len(rows)} 行。"
    ]
    sections = Counter(r["section"] for r in doc["rules"])
    common, local = sections["_common"], sections[doc["code"]]
    result.append(
        f"规则：本卷 {local}、其他分卷 {sections.total() - common - local}、通用 {common}。"
    )
    for main, label in [(True, doc["code"]), (False, f"附带 {len(vols)} 卷")]:
        n, l = (
            sum((jp_align.vol_code(r["path"]) == doc["code"]) == main for r in group)
            for group in (hits, rows)
        )
        origins = Counter(
            reports.source(h["reported"], doc["rules"][h["rule"] - 1])
            for h in hits
            if (jp_align.vol_code(h["path"]) == doc["code"]) == main
        )
        split = "、".join(
            f"{k} {origins[k]}"
            for k in reports.ORIGINS
            if origins[k] or k in reports.ORIGINS[:3]
        )
        result.append(f"{label}：{n} 处、{l} 行。{split}。")
    return result


def line_counts(doc):
    """按已核验的整行终态计，不把带有其他修改的问叹行算作纯问叹。"""
    strip = str.maketrans("", "", "？！")
    counts = {key: {"纯问叹": 0, "其他": 0} for key in ("本卷", "附带", "合计")}
    for row in doc["rows"]:
        scope = "本卷" if jp_align.vol_code(row["path"]) == doc["code"] else "附带"
        pure = row["before"].translate(strip) == row["after"].translate(strip)
        kind = "纯问叹" if pure else "其他"
        counts[scope][kind] += 1
        counts["合计"][kind] += 1
    return counts


def markup_changes(doc):
    # 只提示编辑复核；修订注音本身可以是校对目标，XML 合法性另由整文件解析保证。
    for row in doc["rows"]:
        if reports.markup(row["before"]) != reports.markup(row["after"]):
            yield f"标记或 ruby 变化：{Path(row['path']).name}:{row['line']}"


def summary(doc, *, details=True):
    result = totals(doc)
    if not details and "tips" in doc:
        if proposed := sum("new" in t for t in doc["tips"]):
            result.append(
                f"复核直接候选 {proposed} 条，归并首稿并入 {len(doc.get('peer_added', []))} 条；未并入者仍须核实。"
            )
        result.append(
            f"增量复核 {len(doc['tips'])} 条，逐处终审；旧引仍在的须用 --retain 编号 理由：{', '.join(doc['retained']) or '无'}"
        )
    result.extend(f"不采第 {i} 项：{text}" for i, text in doc["rejected"].items())
    for sec, olds in doc["replace"].items():
        result.extend(f"{sec} 取代旧规则：{o}" for o in olds)
    if not details:
        if doc.get("withdrawals"):
            result.append(
                "疑似撤回：漏改须修正并重新预览；有意撤回逐处 --retain W编号 理由。"
            )
            result.extend(
                f"{label} {where}" for label, where in reports.withdrawal_labels(doc)
            )
        result.extend(markup_changes(doc))
        return "\n".join(result)
    by_rule = defaultdict(Counter)
    for hit in doc["hits"]:
        by_rule[hit["rule"]][f"{Path(hit['path']).name}:L{hit['line']}"] += 1
    for i, r in enumerate(doc["rules"], 1):
        locs = by_rule[i]
        locations = "、".join(f"{k}×{v}" if v > 1 else k for k, v in locs.items())
        result.append(f"{r['section']} {r['old']}→{r['new']}（{locations}）")
    return "\n".join(result)
