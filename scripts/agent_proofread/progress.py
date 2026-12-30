"""主审显式确认已读批次。进度只决定从哪里续读，不代替编辑表中的裁决。"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from agent_proofread import review, sheet
from agent_proofread.review import encode, sha


@dataclass
class Progress:
    folder: Path
    digest: str
    batches: list
    done: set[int]
    queries: dict[str, str]
    report: bytes
    received: set[int] = field(default_factory=set)

    def receive(self, ranges):
        """仅记调用方核对过起止的整批，不能从打印成功推断下游已收到。"""
        for span in ranges:
            if not re.fullmatch(r"[1-9][0-9]*(?:-[1-9][0-9]*)?", span):
                raise ValueError(f"取回批次无效：{span}")
            first, _, last = span.partition("-")
            a, b = int(first), int(last or first)
            if not 1 <= a <= b <= len(self.batches):
                raise ValueError(f"取回批次越界或倒置：{span}")
            self.received.update(range(a, b + 1))
        self.received.difference_update(self.done)

    def confirm(self, names):
        for name in names:
            if re.fullmatch(r"[1-9][0-9]*", name) and int(name) <= len(self.batches):
                self.done.add(int(name))
                self.received.discard(int(name))
            elif name.startswith("query-"):
                _, meta = review.read_query(self.folder, name, self.digest)
                # 只并入当时实际展开的证据，不连带确认折叠行。重建词表后仍按内容比对。
                self.queries.update(meta["shown"])
            else:
                raise ValueError(f"无效批次或查询报告名：{name}")

    def undecided(self, doc):
        decided = set(map(str, doc["accept"])) | doc["reject"].keys()
        for i, part in enumerate(self.batches, 1):
            for number, item in part["items"].items():
                if number not in decided:
                    yield i, int(number), item

    def seen(self, plan, doc=None, *, sources=None):
        shown = self.queries.copy()
        for i in self.done:
            shown.update(self.batches[i - 1]["shown"])
        # 已读与已决定分开。修订表仍在写时，以不折叠为准，不能挡住补查。
        if doc is None:
            doc = json.loads((self.folder / "decisions.json").read_bytes())
            if (self.folder / "edits.tsv").exists():
                findings = json.loads((self.folder / "findings.json").read_bytes())
                try:
                    sheet.read(
                        self.folder,
                        plan,
                        doc,
                        findings,
                        sources=sources or review.Sources(),
                    )
                except ValueError as exc:
                    print(f"编辑表未通过解析，不折叠已审证据：{exc}")
                    return set()
        pending = {review.reference(rel, n) for rel, n, _ in doc.get("pending", [])}
        for _, _, item in self.undecided(doc):
            pending.update(item["refs"])
        return {key for key, ref in shown.items() if ref not in pending}

    def show_next(self, budget):
        """按未审顺序附完整批次。超预算时仍由原页码续读，不改变确认状态。"""
        lines = self.report.decode().splitlines()
        for i, part in enumerate(self.batches, 1):
            if i in self.done or i in self.received:
                continue
            body = "\n".join(
                line for a, b in part["pages"] for line in lines[a - 1 : a - 1 + b]
            )
            block = (
                f"# review.md 批 {i} {part['file']} 直出\n{body}\n"
                f"# 批 {i} 直出结束；读完后 --done {i}\n"
            )
            size = len(block.encode())
            if size > budget:
                print(f"批 {i} 起未直出，按未审批次页码续读。")
                break
            print(block, end="")
            budget -= size
        return budget

    def show(self, findings, doc, *, advancing=False):
        review.guide_batches(self.folder, self.batches, self.done, self.received)
        missing = list(self.undecided(doc))
        pending = doc.get("pending", [])
        print(f"待裁决 {len(missing)} 项；待查 {len(pending)} 处。")
        for i, number, entry in missing:
            if (
                (advancing or self.done or self.received)
                and i not in self.done
                and i not in self.received
            ):
                continue  # 未读批已列整批范围。
            item = findings[number - 1]
            print(
                f"批 {i} 第 {number} 项 {item['file']}:{item['line']} offset:limit {entry['span']}"
            )
        for rel, n, note in pending:
            print(f"待查 {review.reference(rel, n)} {note}")
        if not pending and not missing and len(self.done) == len(self.batches):
            print("可运行 preview 做整批核验。")

    def save(self):
        review.save(
            self.folder / "progress.json",
            encode(
                {
                    "review": self.digest,
                    "done": sorted(self.done),
                    "queries": self.queries,
                    **({"received": sorted(self.received)} if self.received else {}),
                }
            ),
        )

    def require_complete(self):
        if len(self.done) != len(self.batches):
            raise ValueError("仍有未审批次，用 check 续读并显式确认")


def load(folder, plan):
    raw = (folder / "review.json").read_bytes()
    index = json.loads(raw)
    if (
        plan.get("workflow", {}).get("mode") == "full"
        and index.get("sweep") is not True
    ):
        raise ValueError("完整并行缺少包外补漏索引")
    ledger = folder / "progress.json"
    state = json.loads(ledger.read_bytes()) if ledger.exists() else None
    digest = sha(raw)
    report = (folder / "review.md").read_bytes()
    if (
        sha(report) != index["sha"]
        or sha(encode(plan) + (folder / "accepted.json").read_bytes())
        != index["identity"]
        or (state is not None and state["review"] != digest)
    ):
        raise ValueError("审读材料或进度漂移，不能沿用已审位置")
    batches = index["batches"]
    done = state["done"] if state is not None else []
    received = state.get("received", []) if state is not None else []
    if not batches or any(
        type(i) is not int or not 1 <= i <= len(batches) for i in (*done, *received)
    ):
        raise ValueError("进度中的批次无效")
    return Progress(
        folder,
        digest,
        batches,
        set(done),
        state["queries"] if state is not None else {},
        report,
        set(received) - set(done),
    )
