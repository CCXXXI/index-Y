"""绑定同步轮次与导出的审查材料；挂起补交沿用首次导出的区间。"""

import hashlib
import json
from pathlib import Path

from lib_triage import STATE_DIR, assert_x_clean, git, gitx, pin_sha, repo_root, x_head

ROUND = Path(STATE_DIR) / "sync_round.json"


def materials_digest() -> str:
    return hashlib.sha256(
        ROUND.with_name("review_changes.json").read_bytes()
    ).hexdigest()


def save(base: str, head: str, context: str | None = None) -> None:
    if (pin_sha(), x_head()) != (base, head):
        raise SystemExit("导出时同步轮次已变，请核对现场")
    doc = {
        "base": base,
        "head": head,
        "context": context,
        "rules": git("rev-parse", "HEAD:rules").decode().strip(),
        "changes": materials_digest(),
    }
    tmp = ROUND.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc) + "\n", encoding="utf-8")
    tmp.replace(ROUND)


def check(*, annotating: bool = False) -> str:
    """核实真实目标、原材料与上下文基线；不以同号块或同步标签代替提交。"""
    try:
        doc = json.loads(ROUND.read_bytes())
        base, head = doc["base"], doc["head"]
        pin = pin_sha()
        if (
            head != x_head()
            or pin not in (base, head)
            or doc["changes"] != materials_digest()
            or (
                pin == base
                and doc["rules"] != git("rev-parse", "HEAD:rules").decode().strip()
            )
        ):
            raise ValueError("pin、X、规则基线或审查材料已改变")
        assert_x_clean(head)
        if pin != head and not annotating:
            if gitx("rev-list", "--count", f"{base}..{head}").strip() == b"0":
                raise ValueError("拒绝反向同步")
            context = doc["context"] or base
            if context != base:
                from upstream_context import rewritten_context_base

                rewritten_context_base(base, head, context)
            elif gitx("merge-base", base, head).decode().strip() != base:
                raise ValueError("分叉区间须先核实 --context-base")
        return head
    except (OSError, KeyError, TypeError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"同步轮次核验失败，请核对原材料和 X 区间：{exc}") from exc


def review_root() -> str:
    check()
    return repo_root()
