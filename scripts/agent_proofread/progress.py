"""主审显式确认已读批次。进度只决定从哪里续读，不代替编辑表中的裁决。"""

import json
import re
from dataclasses import dataclass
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

    def confirm(self, names):
        for name in names:
            if re.fullmatch(r"[1-9][0-9]*", name) and int(name) <= len(self.batches):
                self.done.add(int(name))
            elif re.fullmatch(r"query-[a-z0-9_]+\.md", name):
                path = self.folder / name
                meta = json.loads(path.with_suffix(".json").read_bytes())
                if meta["review"] != self.digest or meta["sha"] != sha(
                    path.read_bytes()
                ):
                    raise ValueError(f"{name} 查询报告漂移或不属于本轮")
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
            if i in self.done:
                continue
            body = "\n".join(
                line for a, b in part["pages"] for line in lines[a - 1 : a - 1 + b]
            )
            block = (
                f"# review.md 批 {i} {part['file']} 直出\n{body}\n"
                f"# 批 {i} 直出结束；读完后 --done {i}\n"
            )
            budget -= len(block.encode())
            if budget < 0:
                print(f"批 {i} 起未直出，按未审批次页码续读。")
                break
            print(block, end="")

    def show(self, findings, doc, *, advancing=False):
        review.guide_batches(self.folder, self.batches, self.done)
        missing = list(self.undecided(doc))
        pending = doc.get("pending", [])
        print(f"待裁决 {len(missing)} 项；待查 {len(pending)} 处。")
        for i, number, entry in missing:
            if (advancing or self.done) and i not in self.done:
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
                }
            ),
        )

    def require_complete(self):
        if len(self.done) != len(self.batches):
            raise ValueError("仍有未审批次，用 check 续读并显式确认")


def load(folder, plan):
    raw = (folder / "review.json").read_bytes()
    index = json.loads(raw)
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
    if not batches or any(
        type(i) is not int or not 1 <= i <= len(batches) for i in done
    ):
        raise ValueError("进度中的批次无效")
    return Progress(
        folder,
        digest,
        batches,
        set(done),
        state["queries"] if state is not None else {},
        report,
    )
