"""归并首稿的独立终审预查。证据按位置归属，不向编辑表自动写回。"""

import json
import re
from collections import defaultdict

import jp_align
from agent_proofread import audit_drafts, peer, plan_chunks, reports, review, sheet
from agent_proofread.review import encode, reference, save, sha

TEMPLATE = peer.TEMPLATE.with_name("audit.md")
HEADER = "位置\t首版终态\t引文\t问题"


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


def build(folder, plan, doc, token, findings, sources):
    current, blocks, positions = targets(plan, doc, findings, sources)
    template = TEMPLATE.read_text(encoding="utf8")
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
        entries.update(reports.neighborhood(entries.keys(), current, sources))
        header = template.format(
            number=name,
            directory=folder.relative_to(review.ROOT).as_posix(),
            token=token,
        )
        raw = reports.grouped(header, entries)
        packets[name] = raw, {ref: positions[ref] for _, _, ref in group}
        batches[name] = sha(raw)
        path = folder / "audit" / f"{name}.md"
        tasks.append(
            {
                "option": doc["audit_route"],
                "goal": f"终审预查：read_file 完整读取 {path.as_posix()}，按首部指令独立交回。",
            }
        )
    return {"preview": token, "tasks": tasks, "batches": batches}, packets


def prepare(folder, stage, plan, sources):
    raw = (stage / "preview.json").read_bytes()
    findings = json.loads((stage / "findings.json").read_bytes())
    manifest, packets = build(
        folder, plan, json.loads(raw), sha(raw), findings, sources
    )
    root = stage / "audit"
    root.mkdir()
    save(root / "plan.json", encode(manifest))
    # 预查意见对应首版的表行号和终态，后续预览会覆盖 preview.md。
    save(root / "first.md", (stage / "preview.md").read_bytes())
    for name, (body, _) in packets.items():
        save(root / f"{name}.md", body)
        save(root / f"{name}.tsv", (HEADER + "\n").encode())


def guide(folder):
    path = folder / "audit/plan.json"
    tasks = json.loads(path.read_bytes())["tasks"]
    print(
        f"终审预查 {len(tasks)} 包：按 {path} 的 tasks 派发；可同时审读 preview.md。收齐前不改表。"
    )
    for task in tasks:
        print(json.dumps(task, ensure_ascii=False))


def notes(root, name, packet):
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
    if not lines or lines[0] != HEADER or len(set(lines)) != len(lines):
        raise ValueError(f"{draft.name} 表头应为 {HEADER}，不得重复行")
    issues = []

    def parse(i, line):
        address = f"V{name}:{i}"
        fields = line.split("\t")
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


def collect(folder, plan, sources, doc, token, number, receipts):
    root = folder / "audit"
    if (root / "accepted.json").exists():
        raise ValueError("预查已经收齐")
    manifest, packets = materials(folder, plan, sources, doc, token)
    if number is not None:
        name = f"{number:02}"
        if name not in packets or receipts:
            raise ValueError("预查包越界或同时收件")
        seal, _ = notes(root, name, packets[name])
        print(json.dumps({"seal": seal}))
        return
    owners = {
        r["id"]
        for r in json.loads((folder / "accepted.json").read_bytes()) + doc["editors"]
    }
    records = peer.ordered_receipts(receipts, manifest["tasks"], owners, "预查")
    issues = read_issues(root, packets, records)
    audit_drafts.assess(folder, plan, sources, doc, issues)
    data = encode(
        {
            "manifest": sha(encode(manifest)),
            "records": records,
            "issues": issues,
        }
    )
    report = render(token, sha(data), issues)
    save(root / "report.md", report)
    save(root / "accepted.json", data)
    review.guide(root / "report.md", report.decode())
    print(f"已验收 {len(records)} 包，{len(issues)} 项；完整审读报告，逐项仲裁。")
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


def render(initial, token, issues):
    lines = [f"# 首版 {initial} 预查 {token}；逐项终审，改过旧引不等于解决。"]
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


def sealed(folder, doc, token):
    """一次验收归并首版、预查报告与逐包交件，回查也只取已封存的意见。"""
    if "audit_route" not in doc:
        raise ValueError("本轮无预查")
    root = folder / "audit"
    path = root / "accepted.json"
    if (
        not path.is_file()
        or root.resolve() != root
        or sha(raw := path.read_bytes()) != token
    ):
        raise ValueError(
            "预查未收齐或指纹不符，请先 audit 并在 apply 加 --audit 已审指纹"
        )
    data = json.loads(raw)
    raw = (root / "plan.json").read_bytes()
    manifest = json.loads(raw)
    initial = manifest["preview"]
    report = (root / "report.md").read_bytes()
    if (
        sha(raw) != data["manifest"]
        or not re.fullmatch("[0-9a-f]{64}", initial)
        or report != render(initial, token, data["issues"])
    ):
        raise ValueError("预查计划或报告漂移")
    raw = (folder / "previews" / f"{initial}.json").read_bytes()
    if sha(raw) != initial:
        raise ValueError("预查首版漂移")
    first = json.loads(raw)
    if any(first[k] != doc[k] for k in ("identity", "receipts", "audit_route")):
        raise ValueError("预查不属于本轮")
    workers = []
    for rec, (name, digest) in zip(
        data["records"], manifest["batches"].items(), strict=True
    ):
        material = (root / f"{name}.md").read_bytes()
        seal = sha(encode([digest, sha((root / f"{name}.tsv").read_bytes())]))
        if sha(material) != digest or rec["result"] != {"seal": seal}:
            raise ValueError(f"预查包 {name} 交件漂移")
        workers.append(
            {
                "packet": name,
                "role": "终审预查",
                "id": rec["id"],
                "model": rec["model"],
                "reworked": False,
            }
        )
    return initial, first, report, data["issues"], workers


def verify(folder, doc, token, *, show=False):
    """应用、登记与历史统计使用同一套封存证据，不从当前工作树猜旧译。"""
    if "audit_route" not in doc and token is None:
        return [], []
    _, first, _, issues, workers = sealed(folder, doc, token)
    final = {(r["path"], r["line"]): r["before"] for r in first["rows"]}
    final.update({(r["path"], r["line"]): r["after"] for r in doc["rows"]})
    remaining = [
        r for r in issues if r["quote"] in final.get((r["path"], r["line"]), r["quote"])
    ]
    retained = [r["id"] for r in remaining]
    if show:
        print(
            f"预查 --audit {token}；终态仍含所引片段，核实后保留才逐条 --retain 编号 理由：{', '.join(retained) or '无'}"
        )
        if any(jp_align.vol_code(r["path"]) != doc["code"] for r in remaining):
            print(
                "卷外独立问题也须当轮核实，确认有误用 P@卷码 补正；不同题不是保留理由。"
            )
    return workers, retained
