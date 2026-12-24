"""验收抽样审查：上游已多轮复核前提下的二校降本。

三层分流无 verdict 的待审块：
1. 机械排雷（删除内容/两侧拉丁数字不一致/新增重复字词）→ 全量深审
2. 子波（块末次归属 commit × 卷 × 文件）验收抽样：≥15 块抽 8（id 等距
   分层），5-14 块抽 4；--apply 时样本 ≥1 suspect 或 ≥2 非 ok → 该子波
   全量深审（升级），通过则覆盖外块标 auto 放行（verdicts/auto_sample.jsonl，
   聚合时与 LLM-ok 分列）
3. <5 块子波与无归属块全量深审（异质长尾，风险集中）

--plan：生成抽样任务（编号续排）+ sample_plan.json，并清理被抽样方案
  接管的旧待审任务文件（无 verdict 的 task_* chunk/prompt）
--apply：消费抽样 verdict → 逐子波升级（追加全量任务）或放行（写 auto_sample）
用法: uv run python scripts/sync/sample_review.py --plan | --apply
"""

import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import prepare_review as pr
import sampling
import verdict_io
from lib_triage import triage_parser
from sync_round import review_root as repo_root


def save_plan(triage: Path, doc: dict) -> None:
    """先记录同材料检查点，避免升级后因主文件丢失退回首次抽样。"""
    path, checkpoint = (triage / name for name in verdict_io.PLAN_FILES)
    version = verdict_io.material_key(triage)
    ledger = triage / verdict_io.OWNERS_FILE
    if not ledger.exists():
        pr.save_json(ledger, verdict_io.task_ledger(triage, version))
    pr.save_json(checkpoint, {"material": version, "plan": doc})
    pr.save_json(path, doc)


def task_files(triage: Path, n: int) -> tuple[Path, Path, Path]:
    name = f"task_{n:02d}"
    return (
        triage / f"review_chunks/{name}.json",
        triage / f"review_prompts/{name}.md",
        triage / f"verdicts/{name}.jsonl",
    )


def assign(
    triage: Path,
    doc: dict,
    kind: str,
    wanted: set[int],
    blocks: list[dict],
    sources: tuple,
) -> None:
    """只认本计划内完整的任务对；保留已有产出，残缺任务按缺口补建。"""
    pending = wanted.copy()
    task_ids = doc.setdefault(kind, [])
    for n in list(task_ids):
        chunk, prompt, output = task_files(triage, n)
        receipt = triage / "dispatch" / chunk.name
        try:
            record = json.loads(receipt.read_bytes())
            rows = [blocks[i] for i in record["ids"]]
            ids = set(record["ids"])
            expected, text, dispatch = pr.task_content(
                str(triage.parent), str(triage), n, rows, *sources
            )
            intact = (
                len(ids) == len(rows)
                and record == dispatch
                and json.loads(chunk.read_bytes()) == expected
                and prompt.read_text(encoding="utf-8") == text
            )
        except FileNotFoundError, ValueError, KeyError, TypeError, IndexError:
            intact = False
            ids = set()
        if intact:
            pending.difference_update(ids)
            continue
        if output.is_file() and output.stat().st_size:
            continue
        chunk.unlink(missing_ok=True)
        prompt.unlink(missing_ok=True)
        receipt.unlink(missing_ok=True)
        task_ids.remove(n)
    ordered = sorted(pending, key=lambda i: (blocks[i]["files"][0], i))
    n = pr.next_task_number(triage)
    for start in range(0, len(ordered), pr.CHUNK):
        group = [blocks[i] for i in ordered[start : start + pr.CHUNK]]
        task_ids.append(n)
        save_plan(triage, doc)
        pr.write_task(str(triage.parent), str(triage), n, group, *sources)
        n += 1
    save_plan(triage, doc)


def plan() -> int:
    root = repo_root()
    triage = Path(root) / ".triage"
    try:
        blocks = pr.current_blocks(str(triage))
        path, checkpoint = (triage / name for name in verdict_io.PLAN_FILES)
        if path.exists() or checkpoint.exists():
            if not path.exists():
                pr.save_json(path, verdict_io.read_plan(triage))
            raise ValueError("已有抽样计划，请沿原计划执行 --apply")
        if not blocks:
            print("审查材料 0 块，无需抽样")
            return 0
        verdicts = pr.prevalidate_verdicts(root, str(triage), blocks)
        if any(v["cls"] == "auto" for v in verdicts.values()):
            raise ValueError("已有抽样放行，请沿原计划执行 --apply")
        sources = pr.bind_sources(root, blocks)
        verdicts = verdict_io.load_verdicts(str(triage), blocks)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"审查材料或判定校验失败：{exc}")
        return 1
    doc = sampling.make_plan(blocks, set(verdicts))
    doc.update(tasks=[], escalation_tasks=[], upgraded=[])
    review, _, _ = sampling.decisions(doc, blocks, verdicts)
    print(f"待审 {len(blocks) - len(verdicts)} 块，已完成 {len(verdicts)} 块")
    print(
        f"机械排雷命中 {len(doc['flagged'])} 块：{dict(Counter(doc['flagged'].values()))}"
    )
    print(f"子波 {len(doc['groups'])} 个，进深审合计 {len(review)} 块")
    # 只接管无产出的旧任务。先持久化计划，写任务中断后可直接 --apply。
    save_plan(triage, doc)
    for directory in ("review_chunks", "review_prompts", "dispatch"):
        for path in (triage / directory).glob("task_*"):
            if m := re.fullmatch(r"task_(\d+)\.(?:md|json)", path.name):
                _, _, output = task_files(triage, int(m[1]))
                if not output.exists() or not output.stat().st_size:
                    path.unlink()
    assign(triage, doc, "tasks", review, blocks, sources)
    print(f"抽样任务 {len(doc['tasks'])} 个；抽样判定齐后运行 --apply")
    return 0


def save_auto(triage: Path, allowed: set[int]) -> None:
    path = triage / "verdicts/auto_sample.jsonl"
    if not allowed:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for i in sorted(allowed):
            value = {
                "id": i,
                "verdict": "ok",
                "cls": "auto",
                "jp": "",
                "reason": "auto: 子波验收抽样覆盖外，未逐块审查",
            }
            f.write(json.dumps(value, ensure_ascii=False) + "\n")
    tmp.replace(path)


def apply() -> int:
    root = repo_root()
    triage = Path(root) / ".triage"
    try:
        blocks = pr.current_blocks(str(triage))
        if not blocks:
            print("审查材料 0 块，无需 apply")
            return 0
        doc = verdict_io.read_plan(triage)
        verdicts = pr.prevalidate_verdicts(
            root, str(triage), blocks, reconcile_auto=True
        )
        sampling.decisions(doc, blocks, verdicts)  # 计划无效时不刷新快照
        sources = pr.bind_sources(root, blocks)
        verdicts = verdict_io.load_verdicts(str(triage), blocks, reconcile_auto=True)
        missing, escalation, allowed = sampling.decisions(doc, blocks, verdicts)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(f"审查材料、计划或判定校验失败：{exc}")
        return 1
    manual = {i for i, v in verdicts.items() if v["cls"] != "auto"}
    if revoked := verdicts.keys() - manual - allowed:
        print(f"撤销抽样自动放行：{len(revoked)} 块")
    if escalation:
        doc["upgraded"] = sorted(set(doc.get("upgraded", [])) | escalation)
    save_plan(triage, doc)
    save_auto(triage, allowed)
    print(f"抽样放行 {len(allowed)} 块")
    if missing:
        print(f"样本或排雷判定未齐，缺 {sorted(missing)[:50]}")
        assign(triage, doc, "tasks", missing, blocks, sources)
    if escalation:
        print(f"升级子波待审 {len(escalation)} 块，补审后重新 --apply")
        assign(triage, doc, "escalation_tasks", escalation, blocks, sources)
    if left := set(range(len(blocks))) - manual - allowed:
        print(f"尚缺 {len(left)} 块，未闭环")
    else:
        print("全部块已覆盖；抽样审查闭环，须再聚合与复核")
    return 0


def main() -> int:
    parser = triage_parser(__doc__)
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--plan", action="store_true", help="生成抽样任务与计划")
    g.add_argument("--apply", action="store_true", help="消费抽样 verdict，升级或放行")
    args = parser.parse_args()
    return plan() if args.plan else apply()


if __name__ == "__main__":
    sys.exit(main())
