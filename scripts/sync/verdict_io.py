"""verdict JSONL 的严格读取与共享校验。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

import jp_align
import sampling

PLAN_FILES = ("sample_plan.json", "sample_plan_mirror.json")
VERDICTS = {"ok", "suspect", "unsure", "unlocated"}
CLASSES = {"form", "semantic", "auto"}
REQUIRED_FIELDS = ("id", "verdict", "cls", "jp", "reason")


class VerdictError(ValueError):
    """审查产出格式或内容不合法。"""


def width_form(char: str) -> str:
    parts = unicodedata.decomposition(char).split()
    if parts and parts[0] in ("<wide>", "<narrow>"):
        return chr(int(parts[1], 16))
    return char


def compat_only(b: dict) -> bool:
    """仅放行逐字一致的 Unicode 全半角映射。"""
    old, new = b["old"], b["new"]
    return (
        old != new
        and len(old) == len(new)
        and all(
            a == b or width_form(a) == width_form(b)
            for a, b in zip(old, new, strict=True)
        )
    )


def digest(data) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def material_key(triage: Path) -> str:
    return digest(
        [
            json.loads((triage / name).read_bytes())
            for name in ("sync_round.json", "review_changes.json")
            if (triage / name).is_file()
        ]
    )


def read_plan(triage: Path) -> dict:
    """核对同轮次检查点。主文件丢失时允许 --apply 恢复，不接受相互矛盾的计划。"""
    path, checkpoint = (triage / name for name in PLAN_FILES)
    if not checkpoint.is_file():
        return json.loads(path.read_bytes())
    saved = json.loads(checkpoint.read_bytes())
    if not isinstance(saved, dict) or saved.get("material") != material_key(triage):
        raise VerdictError("抽样计划备份与当前材料不符")
    doc = saved.get("plan")
    if not isinstance(doc, dict) or not {"prior", "groups", "flagged"} <= doc.keys():
        raise VerdictError("抽样计划备份缺少必要字段")
    if path.exists() and json.loads(path.read_bytes()) != doc:
        raise VerdictError(
            "抽样计划与备份不一致，先保全并核对两份计划，再用 --apply 续排"
        )
    return doc


def norm_jp(s: str) -> str:
    return re.sub(r"\s+", "", s)


def source_texts(lines, aligned: bool) -> list[str]:
    """每页各自核验；对齐语料仅在同一单元内接行，正文中的〔…〕不是标签。"""
    texts = []
    previous = None
    for line in lines:
        if aligned and (match := re.match(r"〔([^〕]+) L\d+〕", line)):
            unit = match[1]
            if unit != previous:
                texts.append([])
            texts[-1].append(norm_jp(line[match.end() :]))
            previous = unit
        else:
            texts.append([norm_jp(re.sub(r"^〔[^〕]+〕", "", line))])
            previous = None
    return ["".join(parts) for parts in texts]


def validate_evidence(
    triage: str,
    blocks: list[dict],
    verdicts: dict[int, dict],
    rebuilt: dict[str, dict[str, list[str]]] | None = None,
) -> None:
    """非豁免语义判定必须有真实原文；引文片段可在块的任一涉及卷中命中。

    rebuilt 提供按当前权威分页/对齐单元在内存重建的快照行时，不依赖盘上快照，
    避免快照文件丢失时误判或仅凭旧对齐文本放行。
    """
    jp_cache: dict[str, list[str]] = {}
    originals: dict[str, str] = {}
    errors: list[str] = []

    def sources(vol: str) -> list[str]:
        if vol not in jp_cache:
            texts = []
            for suffix in (".txt", ".aligned.txt"):
                if rebuilt is None:
                    path = os.path.join(triage, "jp_text", f"{vol}{suffix}")
                    lines = (
                        Path(path).read_text(encoding="utf-8").splitlines()
                        if os.path.exists(path)
                        else None
                    )
                else:
                    lines = rebuilt.get(vol, {}).get(suffix)
                if lines is not None:
                    texts.extend(source_texts(lines, suffix == ".aligned.txt"))
                if suffix == ".txt":
                    originals[vol] = "".join(texts)
            jp_cache[vol] = texts
        return jp_cache[vol]

    for block_id, value in sorted(verdicts.items()):
        block = blocks[block_id]
        jp = value["jp"]
        required = (
            value["cls"] == "semantic"
            and value["verdict"] != "unlocated"
            and not block.get("jp_exempt", False)
        )
        if not jp.strip():
            if required:
                errors.append(f"id {block_id}: 非豁免 semantic verdict 的 jp 不能为空")
            continue
        parts = []
        for fragment in re.split(r"…|\.{3,}", jp):
            normalized = norm_jp(fragment)
            if normalized:
                parts.append(normalized)
        if not parts:
            errors.append(f"id {block_id}: jp 引用必须含非省略号的非空片段")
            continue
        vols = []
        for path in block["files"]:
            vol = jp_align.vol_code(path)
            if vol is None:
                errors.append(f"id {block_id}: 无法从路径识别卷码: {path}")
                continue
            if vol not in vols:
                vols.append(vol)
        available = [(vol, text) for vol in vols for text in sources(vol)]
        if not available:
            errors.append(f"id {block_id}: 涉及卷 {vols} 无 jp_text 而 jp 引用非空")
            continue
        for part in parts:
            # 命中同一页或同一对齐单元，且原始分页亦有此串。不能只凭旧缓存举证。
            if not any(
                part in text and part in originals[vol] for vol, text in available
            ):
                errors.append(
                    f"id {block_id}: jp 引用不在涉及卷 {vols} 原文中"
                    f"（待核实）: {part[:60]}"
                )
    if errors:
        raise VerdictError("\n".join(errors))


def current_task_owners(triage: Path, version: str) -> dict[int, int]:
    """各块当前可提交的任务号：同材料派发记录中最近一次包含该块的任务。

    续排与升级补派均使用更大的新任务号；未被重新派发的已完成块仍归原任务。
    """
    owners: dict[int, int] = {}
    ddir = triage / "dispatch"
    for path in ddir.glob("task_*.json"):
        match = re.fullmatch(r"task_(\d+)\.json", path.name)
        if not match:
            continue
        number = int(match[1])
        record = json.loads(path.read_bytes())
        if (
            not isinstance(record, dict)
            or record.get("material") != version
            or not isinstance(record.get("ids"), list)
        ):
            continue
        for bid in record["ids"]:
            if (
                isinstance(bid, int)
                and not isinstance(bid, bool)
                and number > owners.get(bid, -1)
            ):
                owners[bid] = number
    return owners


def load_verdicts(
    triage: str,
    blocks: list[dict],
    *,
    reconcile_auto: bool = False,
    rebuilt: dict[str, dict[str, list[str]]] | None = None,
) -> dict[int, dict]:
    """读取全部 verdict；任一记录非法则拒绝整批，不返回部分结果。

    已转派给更新任务的原任务块只保留归属期内结果：旧任务迟到的新答案忽略并提示，
    不填补缺口、不与当前任务或 manual.jsonl 的合法答复冲突。
    """
    domain = range(len(blocks))
    verdicts: dict[int, dict] = {}
    errors: list[str] = []
    stale: list[str] = []
    vdir = os.path.join(triage, "verdicts")
    if not os.path.isdir(vdir):
        return verdicts
    version = material_key(Path(triage))
    owners = current_task_owners(Path(triage), version)
    for fname in sorted(f for f in os.listdir(vdir) if f.endswith(".jsonl")):
        dispatch = None
        task_match = re.fullmatch(r"task_(\d+)\.jsonl", fname)
        my_num = int(task_match[1]) if task_match else None
        if my_num is not None:
            record = Path(triage) / "dispatch" / Path(fname).with_suffix(".json")
            if record.is_file():
                dispatch = json.loads(record.read_bytes())
        with open(os.path.join(vdir, fname), encoding="utf-8") as f:
            for ln, line in enumerate(f, 1):
                if not line.strip():
                    continue
                where = f"{fname}:{ln}"
                try:
                    value = json.loads(line)
                except json.JSONDecodeError as exc:
                    errors.append(f"{where}: JSON 不可解析（{exc.msg}）")
                    continue
                if not isinstance(value, dict):
                    errors.append(f"{where}: verdict 必须是 JSON 对象")
                    continue
                missing = [key for key in REQUIRED_FIELDS if key not in value]
                if missing:
                    errors.append(f"{where}: 缺字段 {', '.join(missing)}")
                    continue
                block_id = value["id"]
                if isinstance(block_id, bool) or not isinstance(block_id, int):
                    errors.append(f"{where}: id 必须是整数")
                    continue
                if block_id not in domain:
                    errors.append(f"{where}: 未知 id {block_id}")
                    continue
                if fname not in {
                    "manual.jsonl",
                    "auto.jsonl",
                    "auto_sample.jsonl",
                } and not (
                    isinstance(dispatch, dict)
                    and dispatch.get("material") == version
                    and dispatch.get("task_key")
                    and dispatch["task_key"] == value.get("task_key")
                    and block_id in dispatch.get("ids", [])
                ):
                    errors.append(
                        f"{where}: id {block_id} 不属于本轮派发或任务版本不符"
                    )
                    continue
                if my_num is not None and my_num != owners.get(block_id, my_num):
                    stale.append(f"{where} 的 id {block_id}")
                    continue
                if block_id in verdicts:
                    errors.append(f"{where}: 重复 id {block_id}")
                    continue
                kind = value["verdict"]
                if not isinstance(kind, str) or kind not in VERDICTS:
                    errors.append(f"{where}: 非法 verdict {kind!r}")
                    continue
                cls = value["cls"]
                if not isinstance(cls, str) or cls not in CLASSES:
                    errors.append(f"{where}: 非法 cls {cls!r}")
                    continue
                for key in ("jp", "reason"):
                    if not isinstance(value[key], str):
                        errors.append(f"{where}: {key} 必须是字符串")
                        break
                else:
                    sample = fname == "auto_sample.jsonl"
                    compat = fname == "auto.jsonl"
                    if (cls == "auto") != sample or (
                        compat and (cls != "form" or not compat_only(blocks[block_id]))
                    ):
                        errors.append(f"{where}: 自动放行来源与块或类别不符")
                        continue
                    if (sample or compat) and (kind != "ok" or value["jp"]):
                        errors.append(f"{where}: 自动放行必须是无引文的 ok")
                        continue
                    verdicts[block_id] = dict(value, source=fname)
    if stale:
        print(
            f"忽略已转派块在旧任务中的迟到判定 {len(stale)} 条"
            f"（{'、'.join(stale[:5])}），以当前归属任务或 manual.jsonl 为准"
        )
    if errors:
        raise VerdictError("\n".join(errors))
    validate_evidence(triage, blocks, verdicts, rebuilt=rebuilt)
    auto = {i for i, v in verdicts.items() if v["cls"] == "auto"}
    if auto and not reconcile_auto:
        try:
            doc = read_plan(Path(triage))
            _, _, allowed = sampling.decisions(doc, blocks, verdicts)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise VerdictError(f"无法核实自动放行：{exc}") from exc
        if invalid := auto - allowed:
            raise VerdictError(f"抽样放行条件不成立：{sorted(invalid)}，请重新 --apply")
    return verdicts
