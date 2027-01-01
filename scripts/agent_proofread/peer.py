"""并行编辑与增量复核的交件契约。路由名来自调用者，不推定实际模型。"""

import json
import re

from agent_proofread import review, sheet
from agent_proofread.review import encode, save, sha

TEMPLATE = review.ROOT / ".agents/skills/agent-proofread/templates/packet.md"
HEADER = "位置\t旧译\t引文\t问题"
SEAL_PATTERN = "^[0-9a-f]{64}$"


def sealed_task(role, path, route):
    """交件格式在传输时即检查；收件仍按实交材料核对完整指纹。"""
    return {
        "option": route,
        "goal": f"{role}：read_file 完整读取 {path.as_posix()}，按首部指令独立交回。",
        "output_schema": {
            "type": "object",
            "required": ["seal"],
            "additionalProperties": False,
            "properties": {
                "seal": {"type": "string", "pattern": SEAL_PATTERN, "maxLength": 64}
            },
        },
    }


def packet_roles(packet):
    if packet.ids:
        return ("主编", "增量复核")
    return ("包外补漏" if packet.sweep else "深编",)


def roles(packets):
    for p in packets.values():
        for role in packet_roles(p):
            yield p, role


def dispatch(folder, packets, routes):
    if (
        not isinstance(routes, list)
        or len(routes) != 2
        or not all(isinstance(x, str) and x.strip() for x in routes)
    ):
        raise ValueError("须指定主编、深编路由")
    template = TEMPLATE.read_text(encoding="utf8")
    for p in packets.values():
        prefix = template.format(
            directory=folder.relative_to(review.ROOT).as_posix(),
            number=p.name,
            roles="、".join(packet_roles(p)),
        )
        p.material = prefix.encode() + b"\n" + p.material
    tasks = []
    for p, role in roles(packets):
        path = folder / "packs" / p.name / "review.md"
        tasks.append(sealed_task(role, path, routes[0 if role == "主编" else 1]))
    return {"routes": routes, "tasks": tasks}


def notes(root, packet, plan, sources):
    path = root / packet.name / "tips.tsv"
    if not packet.ids or path.resolve() != path:
        raise ValueError("未分派增量复核或文件越界")
    raw = path.read_bytes()
    lines = raw.decode("utf-8-sig").splitlines()
    if not lines or lines[0] != HEADER:
        raise ValueError(f"tips.tsv:1 须为 {HEADER}")
    rows = []

    def parse(i, line):
        where = f"tips.tsv:{i}"
        fields = line.split("\t")
        if len(fields) not in (4, 5) or not all(v.strip() for v in fields):
            raise ValueError(f"{where} 须四列非空，可加第五列实值新译")
        address, quote, cite, issue, *new = fields
        rel, n = sheet.position(plan, address, where)
        if review.reference(rel, n) not in packet.shown:
            raise ValueError(f"{where} 位置不属于本包")
        _, ys, jp = sources.lines(rel)
        sheet.unique(ys[n - 1], quote, where)
        if not (cite in jp[n - 1] if jp and jp[n - 1] else cite == "-"):
            raise ValueError(f"{where} 日文引文与同行不符")
        if new and (
            quote.startswith("=") or cite.startswith("=") or new[0].startswith("~")
        ):
            raise ValueError(f"{where} 直接候选只接受实值，不用简写")
        rows.append(
            {
                "id": f"{packet.name}:{i}",
                "path": rel,
                "line": n,
                "quote": quote,
                "cite": cite,
                "issue": issue,
                **({"address": address, "new": new[0]} if new else {}),
            }
        )

    sheet.check_rows(enumerate(lines[1:], 2), parse)
    if len(set(lines[1:])) != len(rows):
        raise ValueError("增量复核重复行")
    return sha(encode([sha(packet.material), sha(raw)])), rows


def candidate(tip):
    return "\t".join(
        ["P@" + tip["address"], tip["quote"], tip["new"], tip["cite"], tip["issue"]]
    )


def independent(tips, preview, sources):
    """只在旧 Y 上比较实际区间。同一行的不相交修改不互相遮蔽。"""
    occupied = {}
    for hit in preview["hits"]:
        occupied.setdefault((hit["path"], hit["line"]), []).append(hit["y_span"])
    for tip in tips:
        if "new" not in tip:
            continue
        path, n = key = tip["path"], tip["line"]
        text = sources.lines(path)[1][n - 1]
        start = sheet.unique(text, tip["quote"], tip["id"])
        end = start + len(tip["quote"])
        if not any(start < b and end > a for a, b in occupied.get(key, ())):
            yield tip


def ordered_receipts(paths, jobs, owners, role):
    """逐项核对实际路由、参数和身份；不可与前波共用任务。"""
    records = []
    for path in paths:
        if not path.is_file():
            raise ValueError(f"{role}缺回执：{path}")
        chunk = json.loads(path.read_bytes())
        if not isinstance(chunk, list):
            raise TypeError(f"{role}回执须为数组")
        records.extend(chunk)
    accepted = {}
    for rec in records:
        if rec["task"] not in jobs:
            raise ValueError(f"{role}回执参数或路由不符")
        i = jobs.index(rec["task"])
        if i in accepted or rec["id"] in owners:
            raise ValueError(f"{role}回执或身份重复")
        for field in ("id", "model"):
            if not isinstance(rec[field], str) or not rec[field].strip():
                raise ValueError(f"{role}回执缺少 {field}")
        owners.add(rec["id"])
        accepted[i] = rec
    missing = [str(i + 1) for i in range(len(jobs)) if i not in accepted]
    if missing:
        raise ValueError(f"{role}任务缺回执：" + ",".join(missing))
    return [accepted[i] for i in range(len(jobs))]


def submit(folder, plan, packets, manifest, inputs, sources, paths):
    """同一轮只接受一次完整的编辑回执；归并冲突后可由协调者定点重交编辑稿。"""
    root = folder / "packs"
    jobs = json.loads(manifest).get("tasks")
    if not jobs:
        if paths:
            raise ValueError("未启用混合派发")
        return {}
    ledger = root / "received.json"
    owners = {r["id"] for r in json.loads((folder / "accepted.json").read_bytes())}
    ordered = ordered_receipts(paths or [ledger], jobs, owners, "编辑")
    raw = encode(ordered)
    digest = sha(raw)
    prior = ledger.is_file()
    conflict = root / "conflicts.json"
    retry = prior and conflict.is_file()
    if (prior and ledger.read_bytes() != raw) or (
        retry and json.loads(conflict.read_bytes()).get("receipts") != digest
    ):
        raise ValueError("编辑回执漂移")
    editors = []
    tips = []
    for rec, (p, role) in zip(ordered, roles(packets), strict=True):
        path = root / p.name
        review.coverage(
            path / "review.md",
            range(1, len(p.material.decode().splitlines()) + 1),
            rec["reads"],
        )
        if role == "增量复核":
            token, rows = notes(root, p, plan, sources)
            marker = path / "peer.json"
            if not marker.is_file() or marker.read_bytes() != encode(token):
                raise ValueError(f"{p.name} 增量未交回或漂移")
            tips.extend(rows)
        else:
            token = inputs[p.name][0]
        result = rec["result"]
        if (
            not isinstance(result, dict)
            or set(result) != {"seal"}
            or not isinstance(result["seal"], str)
            or not re.fullmatch(SEAL_PATTERN, result["seal"])
        ):
            raise ValueError(f"{p.name} {role} 缺交回指纹")
        changed = result["seal"] != token
        if changed and (not retry or role == "增量复核"):
            raise ValueError(f"{p.name} {role} 交回指纹不符")
        editors.append(
            {
                "packet": p.name,
                "role": role,
                "id": rec["id"],
                "model": rec["model"],
                "reworked": changed,
            }
        )
    if not prior:
        save(ledger, raw)
    return {"editors": editors, "tips": tips, "receipts": digest}


def verify_receipts(folder, doc):
    if "editors" in doc:
        path = folder / "packs/received.json"
        if not path.is_file() or sha(path.read_bytes()) != doc["receipts"]:
            raise ValueError("编辑回执缺失或漂移")
