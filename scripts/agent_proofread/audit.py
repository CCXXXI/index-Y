"""归并首版预查与一次性增量终审。只收意见，不改表。"""

import json
import re
import tempfile
from collections import defaultdict
from pathlib import Path

import jp_align
from agent_proofread import audit_drafts, peer, plan_chunks, reports, review, sheet
from agent_proofread.review import encode, reference, save, sha

TEMPLATE = peer.TEMPLATE.with_name("audit.md")
HEADER = "位置\t首版终态\t引文\t问题"
LATE_HEADER = "位置\t送审终态\t引文\t问题"
ROLES = {"audit": "终审预查", "recheck": "增量终审"}


def targets(plan, doc, findings, sources):
    """只用首版、原始上报及写前基线。短独立句只是连读提示。"""
    current = reports.locations(doc)
    entries = {key: reports.entry(item) for key, item in current.items()}
    reports.annotate(entries, doc, current, sources)
    extras = defaultdict(list)
    for i, original in enumerate(findings, 1):
        f = original | doc["correct"].get(str(i), {})
        key = f"{plan['vol']}/OEBPS/Text/{f['file']}", f["line"]
        extras[key].append(
            f"上报 {i} {f['quote']}：{f['issue']}；首版：{doc['rejected'].get(str(i), '采纳')}"
        )
    for spans in plan["scopes"]:
        for name, start, end in spans:
            path = f"{plan['vol']}/OEBPS/Text/{name}"
            _, ys, _ = sources.lines(path)
            for n in range(start, end + 1):
                if re.fullmatch(r"[一-鿿]{1,5}。", reports.strip_cn(ys[n - 1])):
                    extras[path, n].append("独立短句：与相邻语义、断句和强调连读")
    related = defaultdict(list)
    for h in doc["hits"]:
        related[h["rule"]].append((h["path"], h["line"]))
    for rid, keys in related.items():
        rule = doc["rules"][rid - 1]
        risks = []
        if rule["section"] != doc["code"]:
            risks.append("跨卷正用")
        if re.escape(rule["old"]) != rule["old"]:
            risks.append("正则或定界")
        if len(keys) > 1:
            refs = ", ".join(reference(*key) for key in keys[:4])
            risks.append(f"同规则 {len(keys)} 处，含 {refs}")
        if risks:
            for key in set(keys):
                extras[key].append(f"规则 {rid}：{'；'.join(risks)}")
    for key, messages in extras.items():
        entries[key] = "\n".join([entries.get(key, ""), *messages]).strip()
    return blocks_for(entries, current, sources)


def blocks_for(entries, current, sources):
    positions = {}
    blocks = []
    for path, n in sorted(entries):
        key = path, n
        ref = reference(path, n)
        if ref in positions:
            raise ValueError(f"终审预查位置重名：{ref}")
        if key in current:
            row, _, page = current[key]
            final, jp = row["after"], row["jp"] if not page else None
            body = entries[key]
        else:
            _, ys, original = sources.lines(path)
            final, jp = ys[n - 1], original[n - 1] if original else None
            body = f"未改\n+ {final}\nJP {jp or '无直读'}\n{entries[key]}"
        if not jp:
            body += "\n无同行直读，回查后引文列填 -"
        positions[ref] = (path, n, final, jp)
        # 无单元码时 ref 为含卷名的相对路径，空格不能用作位置边界。
        blocks.append((f"* {ref}\t{body}", key, ref))
    return current, blocks, positions


def own_neighbors(plan, neighbors, positions, owned, sources):
    """只分配本来就会展示的卷外邻行。原有主位置优先，跨包邻行归首次展示包。"""
    for path, n in neighbors:
        if path.partition("/")[0] == plan["vol"]:
            continue
        ref = reference(path, n)
        if ref in positions:
            if positions[ref][:2] != (path, n):
                raise ValueError(f"终审预查位置重名：{ref}")
            continue
        xs, ys, jp = sources.lines(path)
        final, original = ys[n - 1], jp[n - 1] if jp else None
        owned[ref] = positions[ref] = (path, n, final, original)
        x = f"X {xs[n - 1]}\n" if xs[n - 1] != final else ""
        neighbors[path, n] = (
            f"* {ref}\t卷外邻行（未改）\n{x}+ {final}\nJP {original or '无同行直读'}"
        )


def risks(first, doc):
    """始终比较归并首版，不用最近一次 --since。机械排除不按关键词猜语义。"""
    old, new = reports.locations(first), reports.locations(doc)
    strip = str.maketrans("", "", "？！")
    for key in sorted(old.keys() | new.keys()):
        before = old[key][0]["after"] if key in old else new[key][0]["before"]
        after = new[key][0]["after"] if key in new else old[key][0]["before"]
        if before == after:
            continue
        if before.translate(strip) == after.translate(strip) and reports.markup(
            before
        ) == reports.markup(after):
            continue
        yield key, before


def changed_targets(first, doc, sources):
    current = reports.locations(doc)
    entries = {}
    for key, previous in risks(first, doc):
        body = reports.entry(current[key]) if key in current else "撤销首版修订"
        entries[key] = f"{body}\n首版 {previous}"
    return blocks_for(entries, current, sources)


def build(folder, plan, doc, token, findings, sources, *, first=None):
    if first is None:
        stage = "audit"
        current, blocks, positions = targets(plan, doc, findings, sources)
    else:
        stage = "recheck"
        current, blocks, positions = changed_targets(first, doc, sources)
    template = (
        TEMPLATE if first is None else TEMPLATE.with_name("recheck.md")
    ).read_text(encoding="utf8")
    tasks, batches, packets = [], {}, {}
    for i, group in enumerate(
        review.split_blocks(
            blocks, set(), budget=plan_chunks.batch_bytes(plan, "audit")
        ),
        1,
    ):
        if not group:
            continue
        name = f"{i:02}"
        entries = {key: text for text, key, _ in group}
        owned = {ref: positions[ref] for _, _, ref in group}
        neighbors = reports.neighborhood(entries.keys(), current, sources)
        if first is None:
            own_neighbors(plan, neighbors, positions, owned, sources)
        entries.update(neighbors)
        header = template.format(
            number=name,
            directory=folder.relative_to(review.ROOT).as_posix(),
            token=token,
        )
        raw = reports.grouped(header, entries)
        packets[name] = raw, owned
        batches[name] = sha(raw)
        path = folder / stage / f"{name}.md"
        tasks.append(peer.sealed_task(ROLES[stage], path, doc["audit_route"]))
    manifest = {"preview": token, "tasks": tasks, "batches": batches}
    if first is not None:
        manifest["audit"] = sha((folder / "audit/accepted.json").read_bytes())
    return manifest, packets


def prepare(folder, stage, plan, sources):
    raw = (stage / "preview.json").read_bytes()
    findings = json.loads((stage / "findings.json").read_bytes())
    manifest, packets = build(
        folder, plan, json.loads(raw), sha(raw), findings, sources
    )
    root = stage / "audit"
    write_packets(root, manifest, packets, HEADER)
    # 预查意见对应首版的表行号和终态，后续预览会覆盖 preview.md。
    save(root / "first.md", (stage / "preview.md").read_bytes())


def write_packets(root, manifest, packets, header):
    root.mkdir()
    save(root / "plan.json", encode(manifest))
    for name, (body, _) in packets.items():
        save(root / f"{name}.md", body)
        save(root / f"{name}.tsv", (header + "\n").encode())


def guide(folder, stage="audit"):
    path = folder / stage / "plan.json"
    tasks = json.loads(path.read_bytes())["tasks"]
    print(
        f"{ROLES[stage]} {len(tasks)} 包：用 tasks {folder} {stage} 导出派发参数；可同时审读预览。收齐前不改表。"
    )


def notes(root, name, packet):
    late = root.name == "recheck"
    header = LATE_HEADER if late else HEADER
    material, positions = packet
    path = root / f"{name}.md"
    draft = root / f"{name}.tsv"
    if (
        path.resolve() != path
        or draft.resolve() != draft
        or path.read_bytes() != material
    ):
        raise ValueError(f"预查包 {name} 材料漂移")
    raw = draft.read_bytes()
    lines = raw.decode("utf-8-sig").splitlines()
    if not lines or lines[0] != header or len(set(lines)) != len(lines):
        raise ValueError(f"{draft.name} 表头应为 {header}，不得重复行")
    issues = []

    def parse(i, line):
        address = f"{'R' if late else 'V'}{name}:{i}"
        fields = line.split("\t")
        if late and len(fields) != 4:
            raise ValueError(f"{address} 增量终审只收四列意见")
        if len(fields) not in (4, 5) or not all(s.strip() for s in fields):
            raise ValueError(f"{address} 须四列非空，可加第五列实值新译")
        ref, quote, cite, issue, *new = fields
        if ref not in positions:
            raise ValueError(f"{address} 位置不属于本包")
        rel, n, final, jp = positions[ref]
        sheet.unique(final, quote, address)
        if not (cite in jp if jp else cite == "-"):
            raise ValueError(f"{address} 日文须连续引自同行；无直读用 -")
        issues.append(
            {
                "id": address,
                "path": rel,
                "line": n,
                "quote": quote,
                "cite": cite,
                "issue": issue,
                **({"new": new[0]} if new else {}),
            }
        )

    sheet.check_rows(enumerate(lines[1:], 2), parse)
    return sha(encode([sha(material), sha(raw)])), issues


def materials(folder, plan, sources, doc, token):
    root = folder / "audit"
    if "audit_route" not in doc or root.resolve() != root:
        raise ValueError("未分派预查或目录越界")
    findings = json.loads((folder / "findings.json").read_bytes())
    manifest, packets = build(folder, plan, doc, token, findings, sources)
    if (root / "plan.json").read_bytes() != encode(manifest):
        raise ValueError("预查计划或首版漂移")
    return manifest, packets


def assignments(folder, plan, sources, doc, token, stage, *, start=False):
    root = folder / stage
    if (root / "accepted.json").exists():
        raise ValueError(f"{ROLES[stage]}已经收齐")
    prior = []
    if stage == "audit":
        manifest, packets = materials(folder, plan, sources, doc, token)
    else:
        if root.resolve() != root:
            raise ValueError("增量终审目录越界")
        digest = sha((folder / "audit/accepted.json").read_bytes())
        initial, first, _, _, prior = sealed(folder, doc, digest)
        reports.snapshot(folder, initial, doc["identity"])
        manifest, packets = build(folder, plan, doc, token, [], sources, first=first)
        if not packets:
            raise ValueError("没有须独立复核的增量，无需 recheck")
        if start and not root.exists():
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                staged = Path(tmp) / stage
                write_packets(staged, manifest, packets, LATE_HEADER)
                staged.rename(root)
        if not root.is_dir() or (root / "plan.json").read_bytes() != encode(manifest):
            raise ValueError(
                "先 recheck D --start 当前预览指纹；已启动的送审版不得变化"
            )
    return manifest, packets, prior


def verify_packets(root, packets):
    for name, (body, _) in packets.items():
        path = root / f"{name}.md"
        if path.resolve() != path or path.read_bytes() != body:
            raise ValueError(f"{ROLES[root.name]}材料漂移：{name}")


def collect(
    folder, plan, sources, doc, token, number, receipts, *, stage="audit", start=False
):
    root = folder / stage
    manifest, packets, prior = assignments(
        folder, plan, sources, doc, token, stage, start=start
    )
    if start:
        verify_packets(root, packets)
        return guide(folder, stage)
    if number is not None:
        name = f"{number:02}"
        if name not in packets or receipts:
            raise ValueError("预查包越界或同时收件")
        seal, _ = notes(root, name, packets[name])
        print(json.dumps({"seal": seal}))
        return
    owners = {
        r["id"]
        for r in json.loads((folder / "accepted.json").read_bytes())
        + doc["editors"]
        + prior
    }
    records = peer.ordered_receipts(receipts, manifest["tasks"], owners, ROLES[stage])
    issues = read_issues(root, packets, records)
    if stage == "audit":
        audit_drafts.assess(folder, plan, sources, doc, issues)
    data = encode(
        {
            "manifest": sha(encode(manifest)),
            "records": records,
            "issues": issues,
        }
    )
    report = render(token, sha(data), issues, stage=stage)
    save(root / "report.md", report)
    save(root / "accepted.json", data)
    review.guide(root / "report.md", report.decode())
    print(f"已验收 {len(records)} 包，{len(issues)} 项；完整审读报告，逐项仲裁。")
    if stage == "recheck":
        digest = manifest["audit"]
        verify(folder, doc, digest, show=True)
        verify(folder, doc, sha(data), show=True, stage=stage)
        print(
            f"仲裁后如有改动须重新预览，不再派发。若未改稿，确认后 apply {folder} --approve {token} --audit {digest} --recheck {sha(data)}"
        )
        return
    print(
        f"合并回查：lookup {folder} --scan preview,sheet 正则 --scan audit 编号 --around 0"
    )
    if count := sum("edit" in row for row in issues):
        print(
            f"可选草稿 {count} 项；审完整卷首版和报告后、手改前一次选择："
            f"preview {folder} --since {token} --audit {sha(data)} --take 编号 …（同包可用逗号逐个列行号）"
        )
    verify(folder, doc, sha(data), show=True)
    print(f"若未改稿，确认后 apply {folder} --approve {token} --audit {sha(data)}")


def read_issues(root, packets, records):
    issues = []
    for rec, (name, packet) in zip(records, packets.items(), strict=True):
        review.coverage(
            root / f"{name}.md",
            range(1, len(packet[0].decode().splitlines()) + 1),
            rec["reads"],
        )
        seal, rows = notes(root, name, packet)
        if rec["result"] != {"seal": seal}:
            raise ValueError(f"预查包 {name} 交件指纹不符")
        issues.extend(rows)
    issues.sort(key=lambda r: (r["path"], r["line"]))
    return issues


def select(folder, plan, sources, doc, initial, token, ids):
    """按封存稿重新定位，不能把收件账本中自行填入的字段当作预查者的交件。"""
    verify(folder, doc, token)
    _, packets = materials(folder, plan, sources, doc, initial)
    data = json.loads((folder / "audit/accepted.json").read_bytes())
    issues = read_issues(folder / "audit", packets, data["records"])
    audit_drafts.assess(folder, plan, sources, doc, issues)
    if issues != data["issues"]:
        raise ValueError("预查意见或草稿与交件不符")
    return audit_drafts.select(folder, sources, doc, issues, ids)


def render(initial, token, issues, *, stage="audit"):
    label = "首版" if stage == "audit" else "送审版"
    kind = "预查" if stage == "audit" else ROLES[stage]
    lines = [f"# {label} {initial} {kind} {token}；逐项终审，改过旧引不等于解决。"]
    for row in issues:
        text = f"{row['id']} {reference(row['path'], row['line'])} {row['quote']}"
        if "new" in row:
            text += f"→{row['new']}"
        text += f" / {row['cite']}：{row['issue']}"
        if edit := row.get("edit"):
            if "line" in edit:
                text += f" 【可选 编辑 edits.tsv:{edit['line']} {edit['section']} {edit['old']}→{edit['new']}】"
            else:
                text += f" 【可选 新增 P@{edit['section']}】"
            if row.get("conflicts"):
                text += " 冲突：" + ",".join(row["conflicts"])
        elif "blocked" in row:
            text += f" 【仅意见：{row['blocked']}】"
        lines.append(text)
    return ("\n".join(lines) + "\n").encode()


def sealed(folder, doc, token, *, stage="audit"):
    """一次验收归并首版、预查报告与逐包交件，回查也只取已封存的意见。"""
    if "audit_route" not in doc:
        raise ValueError("本轮无预查")
    root = folder / stage
    path = root / "accepted.json"
    if (
        not path.is_file()
        or root.resolve() != root
        or sha(raw := path.read_bytes()) != token
    ):
        raise ValueError(
            f"{ROLES[stage]}未收齐或指纹不符，请先 {stage} 并在 apply 加 --{stage} 已审指纹"
        )
    data = json.loads(raw)
    raw = (root / "plan.json").read_bytes()
    manifest = json.loads(raw)
    initial = manifest["preview"]
    report = (root / "report.md").read_bytes()
    if (
        sha(raw) != data["manifest"]
        or not re.fullmatch("[0-9a-f]{64}", initial)
        or report != render(initial, token, data["issues"], stage=stage)
        or (
            stage == "recheck"
            and manifest.get("audit")
            != sha((folder / "audit/accepted.json").read_bytes())
        )
    ):
        raise ValueError("预查计划或报告漂移")
    raw = (folder / "previews" / f"{initial}.json").read_bytes()
    if sha(raw) != initial:
        raise ValueError("预查首版漂移")
    first = json.loads(raw)
    if any(first[k] != doc[k] for k in ("identity", "receipts", "audit_route")):
        raise ValueError("预查不属于本轮")
    workers, submitted = [], []
    prefix = "R" if stage == "recheck" else "V"
    for rec, task, (name, digest) in zip(
        data["records"], manifest["tasks"], manifest["batches"].items(), strict=True
    ):
        material = (root / f"{name}.md").read_bytes()
        tsv = (root / f"{name}.tsv").read_bytes()
        seal = sha(encode([digest, sha(tsv)]))
        if (
            rec["task"] != task
            or sha(material) != digest
            or rec["result"] != {"seal": seal}
        ):
            raise ValueError(f"{ROLES[stage]}包 {name} 交件漂移")
        submitted.extend(
            (f"{prefix}{name}:{i}", line.split("\t"))
            for i, line in enumerate(tsv.decode("utf-8-sig").splitlines()[1:], 2)
        )
        workers.append(
            {
                "packet": name,
                "role": ROLES[stage],
                "id": rec["id"],
                "model": rec["model"],
                "reworked": False,
            }
        )
    # 报告可以从汇总重算；还须对拍逐包原稿，免得漏掉本应逐项裁决的意见。
    recorded = []
    for row in data["issues"]:
        fields = [
            reference(row["path"], row["line"]),
            row["quote"],
            row["cite"],
            row["issue"],
        ]
        if "new" in row:
            fields.append(row["new"])
        recorded.append((row["id"], fields))
    if sorted(submitted) != sorted(recorded):
        raise ValueError(f"{ROLES[stage]}意见与交件不符")
    return initial, first, report, data["issues"], workers


def verify(folder, doc, token, *, show=False, stage="audit"):
    """应用、登记与历史统计使用同一套封存证据，不从当前工作树猜旧译。"""
    if "audit_route" not in doc and token is None:
        return [], []
    _, first, _, issues, workers = sealed(folder, doc, token, stage=stage)
    final = {(r["path"], r["line"]): r["before"] for r in first["rows"]}
    final.update({(r["path"], r["line"]): r["after"] for r in doc["rows"]})
    remaining = [
        r for r in issues if r["quote"] in final.get((r["path"], r["line"]), r["quote"])
    ]
    retained = [r["id"] for r in remaining]
    if show:
        print(
            f"{ROLES[stage]} --{stage} {token}；终态仍含所引片段，核实后保留才逐条 --retain 编号 理由：{', '.join(retained) or '无'}"
        )
        if any(jp_align.vol_code(r["path"]) != doc["code"] for r in remaining):
            print(
                "卷外独立问题也须当轮核实，确认有误用 P@卷码 补正；不同题不是保留理由。"
            )
    return workers, retained


def comparison(folder, doc, stage):
    manifest = json.loads((folder / stage / "plan.json").read_bytes())
    return reports.archived(folder, manifest["preview"], doc["identity"])


def primary_refs(material):
    return re.findall(r"^\* ([^\t\n]+)\t", material.decode(), re.MULTILINE)


def review_stats(folder, first, sent, doc):
    """只算已验收的实派主位置与终稿逐行同文，不把邻文、整份快照或模拟分包当作独审。"""

    def primary(stage):
        root = folder / stage
        batches = json.loads((root / "plan.json").read_bytes())["batches"]
        refs = set()
        for name, digest in batches.items():
            raw = (root / f"{name}.md").read_bytes()
            if sha(raw) != digest:
                raise ValueError(f"{ROLES[stage]}材料漂移：{name}")
            refs.update(primary_refs(raw))
        return refs

    initial = primary("audit")
    late = primary("recheck") if sent is not None else set()
    first_rows = {(r["path"], r["line"]): r["after"] for r in first["rows"]}
    sent_rows = (
        {(r["path"], r["line"]): r["after"] for r in sent["rows"]}
        if sent is not None
        else {}
    )
    off = {"本卷": 0, "附带": 0}
    counts = {s: {"首版同文": 0, "增审同文": 0, "其余": 0} for s in off}
    for row in doc["rows"]:
        k = row["path"], row["line"]
        ref = reference(*k)
        scope = "本卷" if jp_align.vol_code(k[0]) == doc["code"] else "附带"
        if k not in first_rows and ref not in initial:
            off[scope] += 1
        if ref in initial and first_rows.get(k) == row["after"]:
            label = "首版同文"
        elif ref in late and sent_rows.get(k) == row["after"]:
            label = "增审同文"
        else:
            label = "其余"
        counts[scope][label] += 1
    return {"review_lines": counts, "added_off_packet": off}


def verify_round(folder, doc, token, late, *, require=False):
    workers, retained = verify(folder, doc, token)
    if late is not None or "recheck" in doc or (folder / "recheck").exists():
        if not late or doc.get("recheck", late) != late:
            raise ValueError(
                "增量终审未收齐或指纹不符，请在 apply 加 --recheck 已审指纹"
            )
        more, remaining = verify(folder, doc, late, stage="recheck")
        if "recheck" not in doc and comparison(folder, doc, "recheck") != doc:
            raise ValueError("并非本次送审版，须在 recheck 收齐后重新预览")
        workers.extend(more)
        retained.extend(remaining)
    elif require and any(risks(comparison(folder, doc, "audit"), doc)):
        raise ValueError(
            "有未复核的实质增量，请在定稿前 recheck D --start 当前预览指纹"
        )
    return workers, retained
