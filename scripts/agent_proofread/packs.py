"""按收件批次独立编辑。只归并同一轮的显式交件，联合预览通过后移交整卷表。"""

import json
import os
import shutil
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import jp_align
import regex
from agent_proofread import (
    audit,
    batch,
    coordination,
    peer,
    progress,
    review,
    sheet,
    signals,
)
from agent_proofread.apply_rules import TriggerMismatch
from agent_proofread.review import encode, save, sha

EMPTY = {"accept": [], "reject": {}, "replace": {}}


def unique_dict(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复裁决键：{key}")
        result[key] = value
    return result


@dataclass
class Packet:
    name: str
    ids: list[str]
    shown: set[str]
    material: bytes
    sweep: bool = False

    def verify(self, root):
        path = root / self.name
        if (
            path.resolve() != path
            or any(
                (path / name).is_symlink()
                for name in (
                    "review.md",
                    "edits.tsv",
                    "decisions.json",
                    "sealed.json",
                    "tips.tsv",
                    "peer.json",
                )
            )
            or (path / "review.md").read_bytes() != self.material
        ):
            raise ValueError(f"编辑包 {self.name} 材料漂移")
        return path

    def read(self, root):
        path = self.verify(root)
        edits = (path / "edits.tsv").read_bytes()
        decisions = (path / "decisions.json").read_bytes()
        return self.submission(edits, decisions)

    def submission(self, edits, decisions):
        token = sha(encode([sha(self.material), sha(edits), sha(decisions)]))
        return token, edits, decisions


def partition(state, findings):
    """以收件索引而非工作目录定分母；补查批和总览同样要交回。"""
    lines = state.report.decode().splitlines()
    packets = {}
    cursor = 1
    owners = Counter()
    for n, part in enumerate(state.batches, 1):
        name = f"{n:02}"
        start = cursor
        for a, size in part["pages"]:
            if type(a) is not int or type(size) is not int or a != cursor or size <= 0:
                raise ValueError(f"批 {n} 页段不连续")
            cursor += size
        ids = list(part["items"])
        if not part["pages"] or any(
            not key.isdecimal()
            or not 1 <= int(key) <= len(findings)
            or findings[int(key) - 1]["file"] != part["file"]
            for key in ids
        ):
            raise ValueError(f"批 {n} 缺页或发现归属错误")
        owners.update(ids)
        title = f"# 编辑包 {name} {part['file']}；发现 {','.join(ids) or '无'}；审读索引 {state.digest}"
        body = "\n".join([title, *lines[start - 1 : cursor - 1]])
        packets[name] = Packet(
            name,
            ids,
            set(part["shown"].values()),
            body.encode(),
            part.get("sweep", False),
        )
    if cursor != len(lines) + 1 or owners != Counter(
        map(str, range(1, len(findings) + 1))
    ):
        raise ValueError("审读页段或发现归属有遗漏、重复或越界")
    return packets


def layout(folder, plan, routes=None):
    if (folder / "joined.json").exists():
        raise ValueError("本轮已归并，请在整卷表上修订并重新预览")
    if (
        any(
            (folder / name).exists()
            for name in (
                "progress.json",
                "edits.tsv",
                "preview.json",
                "previews",
                "applied.json",
            )
        )
        or any((folder / "candidates").glob("*.tsv"))
        or json.loads((folder / "decisions.json").read_bytes()) != EMPTY
    ):
        raise ValueError("编辑包须从收齐后的空白整卷表开始，不覆盖已有输入或进度")
    state = progress.load(folder, plan)
    findings = json.loads((folder / "findings.json").read_bytes())
    packets = partition(state, findings)
    root = folder / "packs"
    if plan["workflow"]["mode"] == "full":
        expected = plan["workflow"]["routes"]
        if routes is not None and routes != expected:
            raise ValueError("编辑路由与准备时的计划不符")
        routes = expected
    elif root.exists() and routes is None:
        routes = json.loads((root / "plan.json").read_bytes()).get("routes")
    dispatch = peer.dispatch(folder, packets, routes) if routes is not None else {}
    manifest = encode(
        {
            "inputs": batch.input_id(folder),
            "review": state.digest,
            "batches": {name: sha(p.material) for name, p in packets.items()},
            **dispatch,
        }
    )
    if root.exists() and (
        root.resolve() != root
        or (root / "plan.json").read_bytes() != manifest
        or {p.name for p in root.iterdir() if p.is_dir()} != packets.keys()
    ):
        raise ValueError("编辑包计划、批次或输入漂移")
    return state, findings, packets, manifest


def verify_sweep(plan, state, sources):
    """按冻结主区间和常规展示重取差集；差集可以为空，不能只看开启标志。"""
    regular = [b for b in state.batches if not b.get("sweep")]
    offset = sum(size for b in regular for _, size in b["pages"])
    expected = list(review.sweep_batches(plan, sources, regular, offset))
    if (
        encode(state.batches) != encode([*regular, *(b for _, b in expected)])
        or state.report.decode().splitlines()[offset:]
        != "\n".join(text for text, _ in expected).splitlines()
    ):
        raise ValueError("包外补漏范围或读件与初读主区间不符")


def verify_handoff(folder, plan, doc):
    """收件索引确定应交角色，归并后的再预览和发布均不得缩减。"""
    state = progress.load(folder, plan)
    state.require_complete()
    packets = partition(state, json.loads((folder / "findings.json").read_bytes()))
    expected = [(p.name, role) for p, role in peer.roles(packets)]
    editors = doc.get("editors", [])
    if (
        not (folder / "joined.json").is_file()
        or doc.get("packages") != len(packets)
        or [(e["packet"], e["role"]) for e in editors] != expected
        or doc.get("audit_route") != plan["workflow"]["routes"][1]
    ):
        raise ValueError("完整并行缺少对应的归并、编辑、增量复核或终审预查")


def pack(folder, plan, routes=None, *, sources=None):
    state, findings, packets, manifest = layout(folder, plan, routes)
    tasks = json.loads(manifest).get("tasks", [])
    if review.merge(folder, plan, [])[0] != findings:
        raise ValueError("发现与回执不符")
    root = folder / "packs"
    if not root.exists():
        if plan["workflow"]["mode"] == "full":
            verify_sweep(plan, state, sources or review.Sources())
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            stage = Path(tmp) / "packs"
            stage.mkdir()
            save(stage / "plan.json", manifest)
            for name, p in packets.items():
                path = stage / name
                path.mkdir()
                save(path / "review.md", p.material)
                save(path / "edits.tsv", (sheet.HEADER + "\n").encode())
                save(path / "decisions.json", encode(EMPTY))
                if tasks and p.ids:
                    save(path / "tips.tsv", (peer.HEADER + "\n").encode())
            stage.rename(root)
    print(
        f"共 {len(packets)} 包，{len(findings)} 项发现；逐包读完并裁决后用 seal 交回。"
    )
    for p, part in zip(packets.values(), state.batches, strict=True):
        token, _, _ = p.read(root)
        marker = root / p.name / "sealed.json"
        status = "未交回"
        if marker.exists():
            status = "已交回" if marker.read_bytes() == encode(token) else "交回后已改"
        pages = " ".join(f"{a}:{b}" for a, b in review.windows(p.material.decode()))
        print(
            f"{status} packs/{p.name}/review.md {pages}；发现 {len(p.ids)}，展示位置 {len(part['shown'])}"
        )
    if tasks:
        print(
            f"混合派发 {len(tasks)} 项，按 packs/plan.json 的 tasks 核对回执，不重复派发。"
            f"全部交回后 join {folder} 编辑和复核回执…："
        )
        for task in tasks:
            print(json.dumps(task, ensure_ascii=False, separators=(",", ":")))


@dataclass
class Submission:
    name: str
    token: str
    entries: list[sheet.Entry]
    lines: list[str]
    controls: dict


def parse(packet, data, plan, findings, sources, *, prefill=None):
    token, edits, raw = data
    controls = json.loads(raw, object_pairs_hook=unique_dict)
    if (
        not isinstance(controls, dict)
        or controls.keys()
        - {"accept", "reject", "correct", "replace", "bounds", "locate"}
        or controls.get("accept") != []
        or controls.get("reject") != {}
        or any(not isinstance(v, dict) for k, v in controls.items() if k != "accept")
    ):
        raise ValueError(
            "包内裁决只填 correct、replace、bounds、locate，采纳与不采写入编辑表"
        )
    if any(
        not isinstance(v, dict) for v in controls.get("correct", {}).values()
    ) or any(
        not isinstance(v, str) or not v.strip()
        for k in ("locate", "bounds")
        for v in controls.get(k, {}).values()
    ):
        raise ValueError("校正、定位或定界格式错误")
    doc = {**controls, "reject": {}}
    rows = sheet.entries(edits, plan, doc, findings, sources, prefill=prefill)
    if doc.get("pending"):
        raise ValueError("仍有待查位置")
    actual = Counter([*map(str, doc["accept"]), *doc["reject"]])
    if actual != Counter(packet.ids):
        raise ValueError(
            f"发现归属不符：须逐项裁决 {packet.ids}，实际 {list(actual.elements())}"
        )
    batch.validate_decisions(plan, [f.copy() for f in findings], doc, partial=True)
    for e in rows:
        if e.anchor.startswith("!") and e.anchor[1:] not in packet.shown:
            raise ValueError(f"预填不属于本包：{e.anchor}")
        tags = e.origin.split(",")
        if len(tags) != len(set(tags)):
            raise ValueError(f"edits.tsv:{e.line} 来源重复")
    if set(doc.get("bounds", {})) - {e.old for e in rows} or set(
        doc.get("replace", {})
    ) - {e.section for e in rows}:
        raise ValueError("包内替换或定界没有相应候选")
    for remove in controls.get("replace", {}).values():
        if (
            not isinstance(remove, list)
            or not all(isinstance(x, str) and x for x in remove)
            or len(remove) != len(set(remove))
        ):
            raise ValueError("包内替换清单非法")
    return Submission(
        packet.name, token, rows, edits.decode("utf-8-sig").splitlines(), controls
    )


def check_part(
    folder,
    plan,
    sources,
    findings,
    part,
    *,
    prefill=None,
    full=False,
    owned=None,
    corpus=None,
):
    """同包同键按归并语义局检，报错仍指向原稿行，校正不得影响其他包。"""
    raw, doc, _, labels = combine([part], [])
    findings = [f.copy() for f in findings]
    entries = sheet.entries(raw, plan, doc, findings, sources, prefill=prefill)
    tables, _ = sheet.tables_for(entries)
    refs = {
        key: "、".join(f"edits.tsv:{ref.partition(':')[2]}" for ref in group)
        for key, group in labels.items()
    }
    batch.validate_decisions(plan, findings, doc, partial=True)
    if doc["accept"]:
        batch.vf.verify(
            plan["vol"],
            [findings[n - 1] for n in doc["accept"]],
            review.JP,
            sources.aligned,
        )
    if full:
        batch.check_local(plan, findings, doc, tables, refs, sources)
        result = batch.simulate(folder, doc, sources, tables, refs=refs, corpus=corpus)
        batch.attribute(result, findings, doc, plan, sources)
        if owned is not None:
            check_sweep(result, owned, refs, jp_align.vol_code(plan["vol"]))
        print(
            f"包内全库扫描、双模拟和来源核验通过：{len(result['hits'])} 处，跨包联合核验留待 join。"
        )
    else:
        batch.check_tables(folder, plan, findings, doc, tables, refs, sources)


def check_sweep(result, owned, refs, code):
    landed = {
        h["rule"]
        for h in result["hits"]
        if review.reference(h["path"], h["line"]) in owned
    }
    for i, rule in enumerate(result["rules"], 1):
        key = rule["section"], rule["old"]
        if not landed or (rule["section"] in (code, "_common") and i not in landed):
            raise ValueError(
                f"{refs[key]} 未命中本包补漏范围，ctx 仅供参考，附带扩查须有本包主改"
            )


def seal_peer(folder, packet, plan, sources):
    root = folder / "packs"
    token, rows = peer.notes(root, packet, plan, sources)
    direct = [r for r in rows if "new" in r]
    if direct:
        raw = "\n".join([sheet.HEADER, *map(peer.candidate, direct)]).encode()
        doc = {"accept": [], "reject": {}}
        try:
            entries = sheet.entries(raw, plan, doc, [], sources)
            tables, _ = sheet.tables_for(entries)
            refs = {
                (e.section, e.old): f"tips.tsv:{r['id'].split(':')[1]}"
                for e, r in zip(entries, direct, strict=True)
            }
            batch.check_local(plan, [], doc, tables, refs, sources)
            batch.simulate(folder, doc, sources, tables, refs=refs)
        except (ValueError, SystemExit) as exc:
            mapping = ", ".join(f"{i}→{r['id']}" for i, r in enumerate(direct, 2))
            raise ValueError(
                f"直接候选未通过（edits.tsv 行→包号:复核行 {mapping}）：{exc}"
            ) from exc
    if token != peer.notes(root, packet, plan, sources)[0]:
        raise ValueError("复核件在核验中漂移")
    save(root / packet.name / "peer.json", encode(token))
    print(f"增量复核 {packet.name}：{len(rows)} 条，直接候选 {len(direct)} 条。")
    print(json.dumps({"seal": token}))


def seal(folder, plan, sources, number, *, audit=False):
    _, findings, packets, manifest = layout(folder, plan)
    mixed = "tasks" in json.loads(manifest)
    root = folder / "packs"
    name = f"{number:02}"
    if name not in packets:
        raise ValueError(f"编辑包越界：{number}")
    packet = packets[name]
    if audit:
        if not mixed or not packet.ids:
            raise ValueError("未分派增量复核")
        packet.verify(root)
        return seal_peer(folder, packet, plan, sources)
    data = packet.read(root)
    prefill = signals.scan(plan, sources).drafts if b"\n!" in data[1] else None
    part = parse(packet, data, plan, findings, sources, prefill=prefill)
    check_part(
        folder,
        plan,
        sources,
        findings,
        part,
        prefill=prefill,
        full=mixed or packet.sweep,
        owned=packet.shown if packet.sweep else None,
    )
    if packet.read(root)[0] != part.token:
        raise ValueError("交回期间输入漂移")
    save(root / name / "sealed.json", encode(part.token))
    print(f"已交回 {name}：{len(packet.ids)} 项裁决，{len(part.entries)} 条候选。")
    if mixed:
        print(json.dumps({"seal": part.token}))


def submitted(root, packets):
    missing = []
    result = {}
    for name, p in packets.items():
        marker = root / name / "sealed.json"
        if not marker.is_file():
            missing.append(name)
            continue
        data = p.read(root)
        if marker.read_bytes() != encode(data[0]):
            raise ValueError(f"编辑包 {name} 交回后漂移，请复核后重新 seal")
        result[name] = data
    if missing:
        raise ValueError(f"未交回编辑包：{', '.join(missing)}")
    return result


def combine(parts, conflicts, *, order=None):
    """默认批号、包内行序；重放已分拆的有序表时可提供拆前的稳定顺序。"""
    choices: dict = {"accept": [], "reject": {}, "replace": {}}
    metadata = defaultdict(list)
    groups = defaultdict(list)
    rejects = []
    for part in parts:
        for field in ("bounds", "locate", "correct"):
            for k, v in part.controls.get(field, {}).items():
                metadata[field, k].append((part.name, v))
        for code, removes in part.controls.get("replace", {}).items():
            target = choices["replace"].setdefault(code, [])
            target.extend(old for old in removes if old not in target)
        for e in part.entries:
            groups[e.section, e.old].append((part, e))
        for i, line in enumerate(part.lines, 1):
            if line.startswith("-"):
                rejects.append((line, [f"{part.name}:{i}"]))
    for (field, k), values in metadata.items():
        value = values[0][1]
        if any(v != value for _, v in values):
            conflicts.append(
                {"kind": f"{field} 冲突", "key": k, "sources": [n for n, _ in values]}
            )
        choices.setdefault(field, {})[k] = value
    labels = {}
    lines = []
    for key, group in groups.items():
        first, row = group[0]
        refs = [f"{p.name}:{e.line}" for p, e in group]
        labels[key] = refs
        if any(
            (e.new, e.cite, e.reason, e.anchor)
            != (row.new, row.cite, row.reason, row.anchor)
            or p.controls.get("bounds", {}).get(e.old)
            != choices.get("bounds", {}).get(e.old)
            for p, e in group
        ):
            conflicts.append(
                {"kind": "同键译文、依据或定界不一致", "key": key, "sources": refs}
            )
            continue
        text = first.lines[row.line - 1]
        tags = list(dict.fromkeys(t for _, e in group for t in e.origin.split(",")))
        if row.anchor.startswith("!"):
            text = row.anchor
        elif len(group) > 1:
            # 跨发现合并后不能再用单编号 =；定位简写仍需保留唯一落点约束。
            origin = ",".join(tags)
            if row.anchor:
                text = origin + text[text.index("@") :]
            else:
                text = "\t".join(
                    [origin + "@" + row.section, row.old, row.new, row.cite, row.reason]
                )
        lines.append((text, refs))
    if conflicts:
        raise ValueError("、".join(dict.fromkeys(c["kind"] for c in conflicts)))
    lines.extend(rejects)
    if order is not None:
        lines.sort(key=lambda pair: order[pair[1][0]])
    raw = ("\n".join([sheet.HEADER, *(s for s, _ in lines)]) + "\n").encode()
    trace = {
        "seals": {p.name: p.token for p in sorted(parts, key=lambda p: int(p.name))},
        "lines": {str(i): refs for i, (_, refs) in enumerate(lines, 2)},
        "sheet": sha(raw),
    }
    return raw, choices, trace, labels


def install(folder, stage):
    """交接只做一次。最后发布来源账本，失败不留下半张可用的整卷表。"""
    old = (folder / "decisions.json").read_bytes()
    installed = []
    try:
        for name in (
            "edits.tsv",
            "decisions.json",
            "progress.json",
            "previews",
            "preview.md",
            "preview.json",
            *(("audit",) if (stage / "audit").is_dir() else ()),
            "joined.json",
        ):
            dest = folder / name
            if name != "decisions.json" and dest.exists():
                raise ValueError(f"拒绝覆盖已有文件：{name}")
            os.replace(stage / name, dest)
            installed.append(name)
    except BaseException:
        for name in reversed(installed):
            os.replace(folder / name, stage / name)
            if name == "decisions.json":
                save(folder / name, old)
        raise


def dependency(exc, parts, labels, choices):
    """仅在实际投射失败后，在同一 X 文件上隔离会消掉定界命中的前序候选。"""
    section, old = exc.key
    name = "_common" if section == "*" else jp_align.vol_code(section)
    if old not in choices.get("bounds", {}):
        return []
    pattern = regex.compile(old)
    count = len(pattern.findall(exc.original))
    values = {e.old: e.new for p in parts for e in p.entries if e.section == name}
    result = []
    for _, prior in exc.prior:
        changed = regex.sub(prior, values[prior], exc.original)
        if len(pattern.findall(changed)) < count:
            result.append(
                {
                    "file": exc.path.name,
                    "before": labels[name, old],
                    "after": labels[name, prior],
                }
            )
    return result


def project(
    folder, stage, plan, sources, parts, conflicts, *, order=None, parallel=None
):
    """先按批号尝试。仅用可复现的同段失配增加包间先后约束，重跑完整核验。"""
    if Counter(p.name for p in parts) != Counter(
        f"{i:02}" for i in range(1, len(parts) + 1)
    ):
        raise ValueError("交件不全、重复或越界")
    by_name = {p.name: p for p in sorted(parts, key=lambda p: int(p.name))}
    graph = {name: [] for name in by_name}
    dependencies = []
    while True:
        try:
            ordered = [by_name[n] for n in TopologicalSorter(graph).static_order()]
        except CycleError as exc:
            conflicts.append({"kind": "包间顺序成环", "dependencies": dependencies})
            raise ValueError("包间顺序成环，须重拟定界或合并候选") from exc
        draft = combine(ordered, conflicts, order=order)
        _, choices, trace, labels = draft
        if parallel:
            trace.update(parallel)
        trace["dependencies"] = dependencies
        try:
            project_once(folder, stage, plan, sources, ordered, conflicts, draft)
            return draft
        except TriggerMismatch as exc:
            if order is not None:
                raise  # 已有显式次序的回放不得改序通过。
            more = dependency(exc, parts, labels, choices)
            added = False
            for item in more:
                before, after = (
                    item[side][0].partition(":")[0] for side in ("before", "after")
                )
                if before not in graph[after]:
                    graph[after].append(before)
                    dependencies.append(item)
                    added = True
            if not added:
                section, old = exc.key
                key = ("_common" if section == "*" else jp_align.vol_code(section), old)
                conflicts.append(
                    {
                        "kind": "无法确定顺序",
                        "file": exc.path.name,
                        "key": key,
                        "sources": labels[key],
                        "dependencies": dependencies,
                    }
                )
                raise


def project_once(folder, stage, plan, sources, parts, conflicts, draft):
    """暂存完整输入，沿用生产归属、双模拟、引文归因和进度门禁。"""
    raw, choices, trace, labels = draft

    def overlap(place, keys):
        refs = [
            ref
            for section, old in keys
            for ref in labels[
                "_common" if section == "*" else jp_align.vol_code(section), old
            ]
        ]
        conflicts.append({"kind": "候选交叠", "location": place, "sources": refs})

    for name in (
        "plan.json",
        "accepted.json",
        "findings.json",
        "review.md",
        "review.json",
    ):
        shutil.copyfile(folder / name, stage / name)
    state = progress.load(stage, plan)
    if len(parts) != len(state.batches):
        raise ValueError("交件不全、重复或越界")
    save(stage / "edits.tsv", raw)
    save(stage / "decisions.json", encode(choices))
    save(stage / "joined.json", encode(trace))
    state.confirm(str(int(p.name)) for p in parts)
    state.save()
    batch.preview(
        stage,
        plan,
        sources=sources,
        require_progress=True,
        receipt_dir=folder,
        on_overlap=overlap,
    )
    # locate 会放宽指定行的同行直读核验，不能借另一包的回查页替自己放行。
    if choices.get("locate"):
        result = json.loads((stage / "preview.json").read_bytes())
        owners = defaultdict(set)
        for hit in result["hits"]:
            key = f"{Path(hit['path']).name}:{hit['line']}"
            rule = result["rules"][hit["rule"] - 1]
            owners[key].update(
                ref.partition(":")[0] for ref in labels[rule["section"], rule["old"]]
            )
        for key in choices["locate"]:
            declared = {p.name for p in parts if key in p.controls.get("locate", {})}
            if declared != owners[key]:
                conflicts.append(
                    {
                        "kind": "定位归属不符",
                        "location": key,
                        "sources": sorted(declared | owners[key]),
                    }
                )
        if conflicts:
            raise ValueError("原文页定位归属不符")


def handoff(folder, stage, plan, sources, parts, conflicts, parallel):
    """先验写者原稿；仅在独立候选的合并版通过同一整卷门禁后交接新版。"""
    raw, choices, trace, labels = project(
        folder, stage, plan, sources, parts, conflicts, parallel=parallel
    )
    tips = trace.get("tips", [])
    if not any("new" in t for t in tips):
        return stage
    preview = json.loads((stage / "preview.json").read_bytes())
    extra = list(peer.independent(tips, preview, sources))
    if not extra:
        return stage
    lines = raw.decode().splitlines()
    code = jp_align.vol_code(plan["vol"])
    for tip in extra:
        lines.append(peer.candidate(tip))
        ref = [f"复核/{tip['id']}"]
        trace["lines"][str(len(lines))] = ref
        labels[code, tip["quote"]] = ref
    raw = ("\n".join(lines) + "\n").encode()
    trace["sheet"] = sha(raw)
    trace["peer_added"] = [t["id"] for t in extra]
    candidate = stage / "augmented"
    candidate.mkdir()
    try:
        project_once(
            folder, candidate, plan, sources, parts, [], (raw, choices, trace, labels)
        )
    except (ValueError, SystemExit) as exc:
        # 例如候选改掉了另一规则的跨行定界。只交接已独立通过的写者稿；
        # 全部提案仍在终审对照中，未改处必须补正或给出保留依据。
        print(f"直接候选联合核验未通过，全部保留为逐处意见，未改原稿：{exc}")
        return stage
    return candidate


def repair(folder, plan, sources, packets, findings, inputs, parts, prefill, path):
    root = folder / "packs"
    report = root / "conflicts.json"
    if not report.is_file() or path.resolve(strict=True).parent != folder:
        raise ValueError("须先有归并冲突，返修单须放本轮目录")
    request = json.loads(path.read_bytes(), object_pairs_hook=unique_dict)
    raw = report.read_bytes()
    ticket = sha(raw)
    prior = json.loads(raw)
    if (
        not isinstance(request, dict)
        or request.get("against") != ticket
        or prior["seals"] != {p.name: p.token for p in parts}
    ):
        raise ValueError("冲突指纹或交件已变化，请核对当前稿件后仲裁")
    changed, verified, errors = {}, {}, []
    for name, rows, meta in coordination.changes(request, prior, parts):
        p = packets[name]
        _, sheet_bytes, decision_bytes = inputs[name]
        data = p.submission(
            rows if rows is not None else sheet_bytes,
            meta if meta is not None else decision_bytes,
        )
        if data != inputs[name]:
            changed[name] = data
    if not changed:
        raise ValueError("返修前后无变化")
    # 同一份 X 只读快照，每包独立试算规则树；按包号收齐全部错误再决定是否写回。
    corpus = tuple(batch.ar.texts(batch.ar.corpus_files()))

    def check(name):
        p = packets[name]
        part = parse(p, changed[name], plan, findings, sources, prefill=prefill)
        check_part(
            folder,
            plan,
            sources,
            findings,
            part,
            prefill=prefill,
            full=True,
            owned=p.shown if p.sweep else None,
            corpus=corpus,
        )
        return part

    with ThreadPoolExecutor(max_workers=min(4, len(changed))) as pool:
        jobs = {name: pool.submit(check, name) for name in changed}
        for name, job in jobs.items():
            try:
                part = job.result()
            except (ValueError, TypeError, KeyError, SystemExit) as exc:
                errors.append(f"包 {name}：{exc}")
            else:
                verified[name] = part
                print(f"返修包 {name} 核验通过：{len(part.entries)} 条候选。")
    if errors:
        raise ValueError("返修未写入：\n" + "\n".join(errors))
    if submitted(root, packets) != inputs or report.read_bytes() != raw:
        raise ValueError("返修期间交件或冲突漂移")
    coordination.publish(root, inputs, changed, ticket, request, prior)
    return inputs | changed, [verified.get(p.name, p) for p in parts]


def join(folder, plan, sources, receipts=(), *, request=None, route=None):
    if plan["workflow"]["mode"] == "full":
        deep = plan["workflow"]["routes"][1]
        if route is not None and route != deep:
            raise ValueError("预查路由与准备时的计划不符")
        route = deep
    _, findings, packets, manifest = layout(folder, plan)
    root = folder / "packs"
    if not root.is_dir():
        raise ValueError("请先 pack")
    inputs = submitted(root, packets)
    parallel = peer.submit(folder, plan, packets, manifest, inputs, sources, receipts)
    if route is not None and (not route.strip() or not parallel):
        raise ValueError("终审预查须使用混合编辑及非空路由")
    coordination.shared(root)
    prefill = signals.scan(plan, sources).drafts
    parts = [
        parse(p, inputs[p.name], plan, findings, sources, prefill=prefill)
        for p in packets.values()
    ]
    if request is not None:
        inputs, parts = repair(
            folder, plan, sources, packets, findings, inputs, parts, prefill, request
        )
        parallel = peer.submit(folder, plan, packets, manifest, inputs, sources, ())
    conflicts = []
    report = root / "conflicts.json"
    try:
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            stage = handoff(
                folder,
                Path(tmp),
                plan,
                sources,
                parts,
                conflicts,
                dict(parallel, audit_route=route) if route else parallel,
            )
            if route:
                audit.prepare(folder, stage, plan, sources)
            if (
                layout(folder, plan)[3] != manifest
                or submitted(root, packets) != inputs
                or peer.submit(folder, plan, packets, manifest, inputs, sources, ())
                != parallel
            ):
                raise ValueError("联合预览期间输入漂移")
            install(folder, stage)
    except (ValueError, SystemExit) as exc:
        save(
            report,
            encode(
                {
                    "seals": {p.name: p.token for p in parts},
                    **({"receipts": parallel["receipts"]} if parallel else {}),
                    "groups": conflicts,
                    "evidence": coordination.evidence(parts, conflicts),
                    "error": str(exc),
                }
            ),
        )
        raise ValueError(
            f"{exc}\n归并未发布，见 {report}，返修单 against={sha(report.read_bytes())}，用 join --repair 或逐包修正并重新 seal。"
        ) from exc
    report.unlink(missing_ok=True)
    data = (folder / "preview.json").read_bytes()
    doc = json.loads(data)
    print(f"已归并 {len(parts)} 包，来源见 joined.json。后续只改整卷表。")
    if route:
        audit.guide(folder)
    batch.guide_preview(
        folder,
        sha(data),
        batch.summary(doc, details=False),
        {"preview.md": (folder / "preview.md").read_bytes()},
        None,
        doc,
    )
