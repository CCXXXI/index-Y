"""显式离线回放：uv run python tests/replay_proof_packs.py <原轮次目录> <校正提交>。

用当前实现、原收件、原审读索引和写前树拆合历史编辑表。保留原行序用于精确对拍；
另用新包的默认顺序验证效果。分配的是回放负载，不声称恢复历史执行者或语义判断。
混合派发另用实交稿重建初次归并预览，与事后拆分终稿分开核验。
"""

import argparse
import io
import json
import os
import re
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing, redirect_stdout
from importlib import import_module
from itertools import cycle
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
run = import_module("agent_proofread.run")
batch, packs, review, progress = run.batch, run.packs, run.review, run.progress
plan_chunks, sheet, signals = run.plan_chunks, run.sheet, review.signals
encode, sha = review.encode, review.sha
lib, x2y = run.lib, run.x2y


def rule_tree(rev):
    entries = lib.git("ls-tree", "-rz", rev, "--", "rules").decode().split("\0")[:-1]
    result = {}
    for ent in entries:
        meta, path = ent.split("\t", 1)
        assert meta.startswith("100644 blob ") and Path(path).parent == Path("rules")
        result[path] = meta.split()[2]
    assert result
    return result


def baseline(root, base, pin, patch):
    # 固定 X 只读。对照树单独生成，绝不以当前已校 Y 或规则作写前基线。
    lib.assert_x_clean(pin)
    (root / "rules").mkdir()
    with closing(lib.CatFile()) as blobs:
        for path, oid in rule_tree(base).items():
            (root / path).write_bytes(blobs.read(oid))
    x2y.render(root / "rules", root / "EPUB")
    lib.check_rendered_tree(base, pin, lib.rendered_blobs(root / "EPUB"), [])
    x = root / "index-X/EPUB"
    shutil.copytree(review.X, x, copy_function=os.link)
    for module in (plan_chunks, batch.vf, batch, batch.ar, review):
        patch.setattr(module, "ROOT", root)
    for module in (batch, review):
        patch.setattr(module, "X", x)
        patch.setattr(module, "Y", root / "EPUB")
    patch.setattr(x2y, "RULES_DIR", root / "rules")


def assign_pages(pages, by_key, aux):
    """回查页按 X 全文件匹配的起行归包：定界的前后断言可以跨行。"""
    files = defaultdict(dict)
    for key in pages:
        file, n = key.rsplit(":", 1)
        files[file][int(n)] = key
    for file, lines in files.items():
        [path] = review.X.rglob(file)
        code = batch.jp_align.vol_code(path.relative_to(review.X).as_posix())
        text = path.read_text(encoding="utf8")
        for (section, old), names in by_key.items():
            if section not in (code, "_common"):
                continue
            for match in batch.ar.re.finditer(old, text):
                if key := lines.get(text.count("\n", 0, match.start()) + 1):
                    for name in names:
                        aux[name].setdefault("locate", {})[key] = pages[key]
    assert {k for a in aux.values() for k in a.get("locate", {})} == pages.keys()


def split(folder, plan, packets, findings, sources, tmp):
    """仅以写前索引和输入表拆件，不读批准版的规则、命中或排序。"""
    owner = {key: p.name for p in packets.values() for key in p.ids}
    shown = {s: p.name for p in packets.values() for s in p.shown}
    edits = (folder / "edits.tsv").read_bytes()
    lines = edits.decode("utf-8-sig").splitlines()
    controls = json.loads((folder / "decisions.json").read_bytes())
    prefill = signals.scan(plan, sources).drafts
    rows = sheet.entries(
        edits, plan, {**controls, "reject": {}}, findings, sources, prefill=prefill
    )
    local = {name: [sheet.HEADER] for name in packets}
    aux = {name: json.loads(encode(packs.EMPTY)) for name in packets}
    order = {}
    first = {}
    by_key = defaultdict(list)
    shared = []
    unassigned = 0
    slots = cycle(packets)
    supplemental = defaultdict(lambda: next(slots))

    def put(name, line, rank):
        local[name].append(line)
        order[f"{name}:{len(local[name])}"] = rank

    for i, e in enumerate(rows):
        line = lines[e.line - 1]
        tags = defaultdict(list)
        for t in e.origin.split(","):
            if t != "P":
                tags[owner[t]].append(t)
        if len(tags) > 1:
            shared.append(list(tags))
        if "P" in e.origin.split(","):
            if tags:
                name = next(iter(tags))
            elif e.anchor.startswith("!"):
                name = shown[e.anchor[1:]]
            elif e.anchor and (ref := f"{e.section}-{e.anchor[1:]}") in shown:
                name = shown[ref]
            else:
                # 无归属的 P 按规则段分摊，避免把各卷独立的定界与邻文拆成循环依赖。
                name = supplemental[e.section]
                unassigned += 1
            tags[name].append("P")
        for name, items in tags.items():
            first.setdefault(e.section, name)
            by_key[e.section, e.old].append(name)
            if e.old in controls.get("bounds", {}):
                aux[name].setdefault("bounds", {})[e.old] = controls["bounds"][e.old]
            if e.anchor.startswith("!"):
                text = e.anchor
            else:
                text = ",".join(items) + line[len(e.origin) :]
            put(name, text, i)
    for i, line in enumerate(lines[1:], len(rows)):
        if line.startswith("-"):
            put(owner[line[1:].split("\t")[0]], line, i)
    for tag, correction in controls.get("correct", {}).items():
        aux[owner[tag]].setdefault("correct", {})[tag] = correction
    for section, remove in controls.get("replace", {}).items():
        for old in remove:
            # 原键重写必须随同键候选交回（含拆开的多来源），不能交给同卷首包。
            for name in by_key.get((section, old), [first[section]]):
                aux[name]["replace"].setdefault(section, []).append(old)
    assign_pages(controls.get("locate", {}), by_key, aux)
    parts = []
    for name, packet in reversed(packets.items()):
        path = tmp / name
        path.mkdir()
        (path / "review.md").write_bytes(packet.material)
        (path / "edits.tsv").write_bytes(("\n".join(local[name]) + "\n").encode())
        (path / "decisions.json").write_bytes(encode(aux[name]))
        part = packs.parse(
            packet, packet.read(tmp), plan, findings, sources, prefill=prefill
        )
        with redirect_stdout(io.StringIO()):
            packs.check_part(folder, plan, sources, findings, part, prefill=prefill)
        parts.append(part)
    return (
        parts,
        order,
        {
            "split_origins": shared,
            "unassigned_P": unassigned,
            "explicit": sum(not e.anchor.startswith("!") for e in rows),
        },
    )


def sweep_coverage(folder, plan, state, sources):
    """只用写前材料分配，再与初读实件的主行逐一对拍；ctx 不算覆盖。"""
    core = [b for b in state.batches if not b.get("sweep")]
    seen = {ref for b in core for ref in b["shown"].values()}
    pages = list(review.sweep_batches(plan, sources, core, 0))
    assigned = Counter()
    for text, part in pages:
        refs = re.findall(r"^\* (.+?:\d+) [XY] ", text, re.MULTILINE)
        assert refs and refs == list(part["shown"].values())
        assigned.update(refs)
    if plan["paired"]:
        primary = set()
        for name in plan["materials"]:
            rel = None
            for line in (folder / name).read_text(encoding="utf8").splitlines():
                if line.startswith("== "):
                    file = line[3:].partition(" 主区间 ")[0]
                    rel = f"{plan['vol']}/OEBPS/Text/{file}"
                elif m := re.match(r"(?:H )?L(\d+) CN:", line):
                    assert rel
                    ref = review.reference(rel, int(m[1]))
                    assert ref not in primary
                    primary.add(ref)
        assert primary and assigned == Counter(primary - seen)
    assert not (seen & assigned.keys()) and all(n == 1 for n in assigned.values())
    if json.loads((folder / "review.json").read_bytes()).get("sweep"):
        assert assigned == Counter(
            ref for b in state.batches if b.get("sweep") for ref in b["shown"].values()
        )
    return seen, set(assigned), len(pages)


def audit_coverage(folder, stage, plan, findings, sources, first, token, original):
    """先按首版生成并核对实际派发材料，再用终稿量覆盖；不将覆盖解释为检出。"""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(review, "ROOT", ROOT)
        _, proposed = run.audit.build(
            folder, plan, first | {"audit_route": "offline"}, token, findings, sources
        )
        expanded = Counter(
            (p, n) for _, places in proposed.values() for p, n, _, _ in places.values()
        )
        assert all(n == 1 for n in expanded.values())
        hints = batch.reports.consistency(first)
        if "audit_route" in first:
            _, late = run.audit.build(
                folder, plan, original, sha(encode(original)), [], sources, first=first
            )
            rechecked = Counter(
                (p, n) for _, places in late.values() for p, n, _, _ in places.values()
            )
            assert all(n == 1 for n in rechecked.values())
            template = stage / "audit.md"
            relative = run.audit.TEMPLATE.relative_to(ROOT).as_posix()
            template.write_bytes(lib.git("show", f"{plan['base']}:{relative}"))
            patch.setattr(run.audit, "TEMPLATE", template)
            if "邻行供连读，不单独报。" in template.read_text(encoding="utf8"):
                patch.setattr(run.audit, "own_neighbors", lambda *_: None)
        manifest, packets = run.audit.build(
            folder,
            plan,
            first | {"audit_route": first.get("audit_route", "offline")},
            token,
            findings,
            sources,
        )
    assert len(manifest["tasks"]) == len(packets)
    if "audit_route" in first:
        # 实交稿按原模板和读件验收；物理表行号只能在交接时重建的表上核对。
        root = folder / "audit"
        assert (root / "plan.json").read_bytes() == encode(manifest)
        ledger = json.loads((root / "accepted.json").read_bytes())
        assert [r["task"] for r in ledger["records"]] == manifest["tasks"]
        issues = run.audit.read_issues(root, packets, ledger["records"])
        run.audit.audit_drafts.assess(stage, plan, sources, first, issues)
        assert issues == ledger["issues"]
    main = Counter()
    for raw, positions in packets.values():
        refs = run.audit.primary_refs(raw)
        assert Counter(refs) == Counter(positions.keys())
        main.update((p, n) for p, n, _, _ in positions.values())
    assert all(n == 1 for n in main.values())
    assigned = set(main)
    initial = {(r["path"], r["line"]): r["after"] for r in first["rows"]}
    assert initial.keys() <= assigned
    reported = {}
    for i, f in enumerate(findings, 1):
        line = first["correct"].get(str(i), {}).get("line", f["line"])
        reported[str(i)] = f"{plan['vol']}/OEBPS/Text/{f['file']}", line
    assert set(reported.values()) <= assigned
    tips = {t["id"]: (t["path"], t["line"]) for t in first.get("tips", [])}
    assert set(tips.values()) <= assigned
    final = {(r["path"], r["line"]): r["after"] for r in original["rows"]}
    added = final.keys() - initial.keys()
    extras = expanded.keys() - assigned
    assert assigned <= expanded.keys()
    assert all(batch.jp_align.vol_code(p) != first["code"] for p, _ in extras)
    if "audit_route" in first:
        baseline = {
            (r["path"], r["line"]): r["before"]
            for doc in (first, original)
            for r in doc["rows"]
        }
        delta = {k for k, b in baseline.items() if initial.get(k, b) != final.get(k, b)}
        assert rechecked.keys() <= delta
        assert all(
            re.sub("[？！]", "", initial.get(k, baseline[k]))
            == re.sub("[？！]", "", final.get(k, baseline[k]))
            for k in delta - rechecked.keys()
        )
    return {
        "packets": len(packets),
        "positions": len(assigned),
        "revoked": sum(
            reported[i] in assigned
            for i in original["rejected"].keys() - first["rejected"].keys()
        ),
        "withdrawn": len(initial.keys() - final.keys()),
        "rewritten": sum(
            initial[key] != final[key] for key in final.keys() & initial.keys()
        ),
        "retained": sum(tips[i] in assigned for i in original.get("retained", [])),
        "added": len(added),
        "added_covered": len(added & assigned),
        "current_neighbor_assignments": len(extras),
        "added_in_neighbors": len(added & extras),
        "current_added_covered": len(added & expanded.keys()),
        "consistency_groups": max(0, len(hints.splitlines()) - 1),
        "reverse_groups": sum(s.startswith("反向 ") for s in hints.splitlines()),
        **(
            {
                "delta_review_positions": len(rechecked),
                "delta_review_packets": len(late),
            }
            if "audit_route" in first
            else {}
        ),
    }


def handoff(folder, stage, plan, state, findings, sources, parallel, original):
    """归并时的包内稿、实际回执和审读材料须能重建原始首版，不能拿终稿倒推。"""
    stage.mkdir()
    root = folder / "packs"
    manifest = json.loads((root / "plan.json").read_bytes())
    packets = packs.partition(state, findings)
    peer = packs.peer
    template = stage / "packet.md"
    relative = peer.TEMPLATE.relative_to(ROOT).as_posix()
    template.write_bytes(lib.git("show", f"{plan['base']}:{relative}"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(peer, "TEMPLATE", template)
        patch.setattr(review, "ROOT", ROOT)
        jobs = peer.dispatch(folder, packets, manifest["routes"])["tasks"]
    assert jobs == manifest["tasks"] and state.digest == manifest["review"]
    assert manifest["batches"] == {k: sha(p.material) for k, p in packets.items()}
    inputs = packs.submitted(root, packets)
    records = json.loads((root / "received.json").read_bytes())
    tips = []
    for rec, job, (p, role), editor in zip(
        records, jobs, peer.roles(packets), parallel["editors"], strict=True
    ):
        assert rec["task"] == job
        review.coverage(
            root / p.name / "review.md",
            range(1, len(p.material.decode().splitlines()) + 1),
            rec["reads"],
        )
        token = inputs[p.name][0]
        if role == "增量复核":
            token, notes = peer.notes(root, p, plan, sources)
            assert (root / p.name / "peer.json").read_bytes() == encode(token)
            assert rec["result"] == {"seal": token}
            tips.extend(notes)
        assert editor == {
            "packet": p.name,
            "role": role,
            "id": rec["id"],
            "model": rec["model"],
            "reworked": rec["result"]["seal"] != token,
        }
    assert tips == parallel["tips"]
    prefill = signals.scan(plan, sources).drafts
    parts = [
        packs.parse(p, inputs[p.name], plan, findings, sources, prefill=prefill)
        for p in packets.values()
    ]
    stage = packs.handoff(folder, stage, plan, sources, parts, [], parallel)
    assert (stage / "joined.json").read_bytes() == (folder / "joined.json").read_bytes()
    raw = (stage / "preview.json").read_bytes()
    token = sha(raw)
    assert (folder / "previews" / f"{token}.json").read_bytes() == raw
    doc = json.loads(raw)

    def main_rows(snapshot):
        return {
            review.reference(r["path"], r["line"])
            for r in snapshot["rows"]
            if batch.jp_align.vol_code(r["path"]) == snapshot["code"]
        }

    core, sweep, count = sweep_coverage(folder, plan, state, sources)
    added = main_rows(original) - main_rows(doc)
    return {
        "handoff": token,
        "preflight_scope": audit_coverage(
            folder, stage, plan, findings, sources, doc, token, original
        ),
        "editors": len(records),
        "tips": len(tips),
        "peer_proposed": sum("new" in tip for tip in tips),
        "peer_added": len(doc.get("peer_added", [])),
        "core_positions": len(core),
        "sweep_positions": len(sweep),
        "sweep_batches": count,
        "main_added": len(added),
        "added_in_core": len(added & core),
        "added_in_sweep": len(added & sweep),
        "added_outside": len(added - core - sweep),
        "initial_rules": len(doc["rules"]),
        "initial_hits": len(doc["hits"]),
        "initial_lines": len(doc["rows"]),
    }


def compare(original, stage, *, ordered):
    result = json.loads((stage / "preview.json").read_bytes())

    # merged_tsv 按旧键成员过滤；取代声明的包序不决定保留规则或新增规则的次序。
    # 连同所属分卷和重复数逐一核对，不对生产规则或命中去重。
    def removals(doc):
        return {section: Counter(keys) for section, keys in doc["replace"].items()}

    # 实交者、选稿和增量终审属于首版交接及封存意见，不由拆分终稿的回放负载推断。
    for key in original.keys() - {
        "inputs",
        "reports",
        "rules",
        "hits",
        "files",
        "handoff_hits",
        "selected",
        "recheck",
        "withdrawals",
    }:
        if key == "replace":
            assert removals(result) == removals(original), key
        else:
            assert result[key] == original[key], key
    if ordered:
        for key in ("rules", "hits", "files"):
            assert result[key] == original[key], key
    else:
        # 同一规则可能因批次顺序不同而改号。比较全部规则和每个实际命中的关联内容。
        def signatures(doc):
            rules = [encode(r) for r in doc["rules"]]
            hits = [
                encode({**h, "rule": sha(rules[h["rule"] - 1])}) for h in doc["hits"]
            ]
            return (
                Counter(rules),
                Counter(hits),
                {n: d for n, d in doc["files"].items() if n.startswith("EPUB/")},
            )

        assert signatures(result) == signatures(original)
    return result


def replay(folder, fix, tmp, patch):
    assert folder.parent == run.ROUNDS and re.fullmatch("[0-9a-f]{7,40}", fix)
    plan = json.loads((folder / "plan.json").read_bytes())
    token = json.loads((folder / "applied.json").read_bytes())["approval"]
    original = run.approved(folder, token)
    base = plan["base"]
    assert (
        original["base"]
        == base
        == lib.git("show", "-s", "--format=%P", fix).decode().strip()
    )
    assert (
        sha(encode(plan) + (folder / "accepted.json").read_bytes())
        == original["identity"]
    )
    pin = lib.git("rev-parse", f"{base}:index-X").decode().strip()
    baseline(tmp, base, pin, patch)
    template = tmp / "chapter-agent-prompt.md"
    relative = plan_chunks.TEMPLATE.relative_to(ROOT).as_posix()
    template.write_bytes(lib.git("show", f"{base}:{relative}"))
    patch.setattr(plan_chunks, "TEMPLATE", template)
    # 仅回放时按历史模板恢复当时的传输外形；仍逐项核对实派、原计划和完整指纹。
    if "editors" in original:
        packet = packs.peer.TEMPLATE.relative_to(ROOT).as_posix()
        if "{roles}" not in lib.git("show", f"{base}:{packet}").decode():
            current_task = packs.peer.sealed_task

            def old_task(*args):
                task = current_task(*args)
                del task["output_schema"]
                return task

            patch.setattr(packs.peer, "sealed_task", old_task)
    # 旧模板的派发只传外壳。还原历史参数、来源标题与当时的预览字段，不改存档或验收 schema。
    envelope = (
        "items" not in plan["tasks"][0]["output_schema"]["properties"]["findings"]
    )
    if envelope:
        patch.setattr(plan_chunks, "READER_SCOPE", "")
        origins = batch.reports.ORIGINS
        patch.setattr(
            batch.reports, "ORIGINS", (*origins[:2], "主审补正", *origins[3:])
        )
        patch.setattr(batch.reports, "record_handoff", lambda *_: None)
    sources = review.Sources()
    actual = plan_chunks.make_plan(
        plan["vol"],
        plan["target"],
        plan["overlap"],
        folder,
        verify=True,
        aligned=sources.aligned,
        batch_kib=plan.get("batch_kib"),
        line_chars=plan.get("line_chars"),
        workflow=plan.get("workflow"),
    )
    if envelope:
        for task in actual["tasks"]:
            task["output_schema"]["properties"]["findings"].pop("items", None)
    assert (
        dict(actual, base=base, original=review.source_id([original["code"]], sources))
        == plan
    )
    findings, records = review.merge(folder, plan, [])
    assert findings == json.loads((folder / "findings.json").read_bytes())
    state = progress.load(folder, plan)
    state.require_complete()
    packets = packs.partition(state, findings)
    parallel = {}
    initial = {}
    if "editors" in original:
        trace = json.loads((folder / "joined.json").read_bytes())
        parallel = {key: trace[key] for key in ("editors", "tips", "receipts")}
        if "audit_route" in trace:
            parallel["audit_route"] = trace["audit_route"]
            applied = json.loads((folder / "applied.json").read_bytes())
            run.audit.verify_round(
                folder, original, applied["audit"], applied.get("recheck")
            )
        initial = handoff(
            folder, tmp / "handoff", plan, state, findings, sources, parallel, original
        )
        if "peer_added" in trace:
            parallel["peer_added"] = trace["peer_added"]
    parts, order, stats = split(folder, plan, packets, findings, sources, tmp)
    for ordered in (True, False):
        stage = tmp / ("ordered" if ordered else "native")
        stage.mkdir()
        packs.project(
            folder,
            stage,
            plan,
            sources,
            parts,
            [],
            order=order if ordered else None,
            parallel=parallel,
        )
        assert progress.load(stage, plan).done == state.done
        result = compare(original, stage, ordered=ordered)
        assert result["packages"] == len(parts)
        _, doc, _, tables, _ = batch.decisions(stage, plan, sources, folder)
        rules = stage / "rules"
        batch.candidates(tables, doc, rules)
        if ordered:
            paths = sorted(rules.iterdir())
            hashes = lib.hash_paths(
                lib.git, [p.as_posix() for p in paths], "--no-filters"
            )
            assert {
                f"rules/{p.name}": oid for p, oid in zip(paths, hashes, strict=True)
            } == rule_tree(fix)
        x2y.render(rules, stage / "EPUB")
        blobs = lib.rendered_blobs(stage / "EPUB")
        lib.check_rendered_tree(fix, pin, blobs, [])
        for name, digest in result["files"].items():
            assert sha((stage / name).read_bytes()) == digest, name
        stats["epub_files"] = len(blobs)
        stats["native_order_changed"] = result["rules"] != original["rules"]
        stats["dependencies"] = json.loads((stage / "joined.json").read_bytes())[
            "dependencies"
        ]
    assert run.approved(folder, token) == original
    return {
        "code": original["code"],
        "base": base,
        "fix": fix,
        "approval": token,
        "readers": len(records),
        "packets": len(parts),
        "supplemental": sum(not p.ids for p in packets.values()),
        "positions": sum(len(p.shown) for p in packets.values()),
        "findings": len(findings),
        "rules": len(original["rules"]),
        "hits": len(original["hits"]),
        "lines": len(original["rows"]),
        **initial,
        **stats,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("fix")
    args = parser.parse_args()
    if not __debug__ or Path.cwd() != ROOT or Path(lib.repo_root()).resolve() != ROOT:
        parser.error("须在仓库根目录启用断言运行")
    with (
        tempfile.TemporaryDirectory(dir=run.ROUNDS.parent) as tmp,
        pytest.MonkeyPatch.context() as patch,
    ):
        result = replay(args.folder.resolve(strict=True), args.fix, Path(tmp), patch)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
