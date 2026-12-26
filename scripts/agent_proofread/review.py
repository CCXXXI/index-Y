"""按派发计划验收实际读件；给主审生成逐条证据和全语料同词对照。"""

import hashlib
import json
import os
import tempfile
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import active_rules
import jp_align
import jsonschema
import proofreading_locate as locator
import regex
from agent_proofread import verify_findings as vf
from sync import x2y

ROOT = Path(__file__).resolve().parents[2]
JP = ROOT.parent / "index-jp"
X = ROOT / "index-X/EPUB"
Y = ROOT / "EPUB"


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def encode(doc) -> bytes:
    return (json.dumps(doc, ensure_ascii=False, indent=1) + "\n").encode()


def save(path: Path, data: bytes):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(data)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def source_id(codes):
    pages = jp_align.original_pages(JP)
    aligned = jp_align.aligned_vols(JP)
    exempt = jp_align.exempt_vols(JP)
    files = {}
    for code in sorted(codes):
        if code not in pages and code not in exempt:
            raise ValueError(f"{code} 缺少日文原文且未豁免")
        paths = list(pages.get(code, []))
        if code in aligned:
            paths.extend(sorted(aligned[code].glob("*.xhtml")))
        files[code] = [
            (p.relative_to(JP).as_posix(), sha(p.read_bytes())) for p in paths
        ]
    return sha(encode(files))


def coverage(path, required, reads):
    lines = path.read_text(encoding="utf8").splitlines()
    missing = set(required)
    for first, last, digest in reads.get(path.as_posix(), []):
        if (
            type(first) is not int
            or type(last) is not int
            or not 1 <= first <= last <= len(lines)
        ):
            raise ValueError(f"阅读覆盖范围非法：{path.name}")
        if sha("\n".join(lines[first - 1 : last]).encode()) == digest:
            missing.difference_update(range(first, last + 1))
    if missing:
        raise ValueError(
            f"阅读覆盖缺口：{path.name} 共 {len(missing)} 行，起始 {sorted(missing)[:8]}"
        )


def validate(folder, plan, record):
    task = record["task"]
    matches = [
        i
        for i, t in enumerate(plan["tasks"])
        if t["goal"] == task["goal"] and t["context"] == task.get("context")
    ]
    if len(matches) != 1:
        raise ValueError("派发 goal/context 不属于本轮")
    i = matches[0]
    n = i + 1
    expected = plan["tasks"][i]["output_schema"]
    if task.get("output_schema") != expected:
        print(f"块 {n} 派发 schema 缺失或有别，改按计划完整验证返回值")
    if plan["template"] not in record["instructions"]:
        raise ValueError(f"块 {n} 缺模板读件")
    for key in ("model", "id"):
        if not isinstance(record[key], str) or not record[key].strip():
            raise ValueError(f"块 {n} 缺少 {key}")
    result = record["result"]
    try:
        jsonschema.validate(result, expected)
    except jsonschema.ValidationError as exc:
        raise ValueError(f"块 {n} schema：{exc.message}") from exc
    parts = plan["scopes"][i]
    if plan["paired"]:
        path = folder / f"chunk-{n:02}.txt"
        lines = path.read_text(encoding="utf8").splitlines()
        required = {
            j
            for j, row in enumerate(lines, 1)
            if row and not row.startswith(("#", "ctx "))
        }
        coverage(path, required, record["reads"])
    else:
        for name, lo, hi in parts:
            coverage(
                Y / plan["vol"] / "OEBPS/Text" / name,
                range(lo, hi + 1),
                record["reads"],
            )
    for f in result["findings"]:
        if type(f["line"]) is not int or not any(
            f["file"] == name and lo <= f["line"] <= hi for name, lo, hi in parts
        ):
            raise ValueError(f"块 {n} 主区间越界：{f['file']}:{f['line']}")
        if (
            not f["quote"].strip()
            or not f["issue"].strip()
            or (
                f["category"] in ("误译存疑", "漏译存疑")
                and not (f["jp_evidence"] or "").strip()
            )
        ):
            raise ValueError(f"块 {n} 缺引文、问题或必要日文依据")
    return n


def merge(folder, plan, paths):
    """逐波累积；部分失败保留成功块，同一块不允许静默换件。"""
    ledger = folder / "accepted.json"
    accepted = {}
    owners = set()
    errors = []
    for path in ([ledger] if ledger.exists() else []) + list(paths):
        records = json.loads(path.read_bytes())
        if not isinstance(records, list):
            raise TypeError(f"{path} 须为回执数组")
        for record in records:
            try:
                n = validate(folder, plan, record)
                if n in accepted and accepted[n] == record and path != ledger:
                    continue
                if n in accepted or record["id"] in owners:
                    raise ValueError(f"重复派发或冲突回执：块 {n}")
                accepted[n] = record
                owners.add(record["id"])
            except (KeyError, TypeError, ValueError) as exc:
                if path == ledger:
                    raise ValueError(f"已验回执损坏：{exc}") from exc
                errors.append(str(exc))
    ordered = [accepted[k] for k in sorted(accepted)]
    if paths and ordered:
        save(ledger, encode(ordered))
    if gaps := set(range(1, len(plan["tasks"]) + 1)) - accepted.keys():
        errors.append(f"缺块 {sorted(gaps)}；已保留 {sorted(accepted)}")
    if errors:
        raise ValueError("\n".join(errors))
    unique = {}
    for record in ordered:
        for f in record["result"]["findings"]:
            key = tuple(f[k] for k in ("file", "line", "category", "quote"))
            if key in unique and unique[key] != f:
                raise ValueError(f"同键发现内容冲突：{key}")
            unique[key] = f
    return list(unique.values()), ordered


class Sources:
    def __init__(self):
        self.pages = jp_align.original_pages(JP)
        self.aligned = jp_align.aligned_vols(JP)
        self.exempt = jp_align.exempt_vols(JP)
        self.raw = {}
        self.lines = lru_cache(maxsize=64)(self._lines)

    def contains(self, code, fragment, page=None):
        if code not in self.raw:
            self.raw[code] = {
                p.relative_to(JP).as_posix().split("/", 1)[1]: jp_align.strip_line(
                    p.read_text(encoding="utf8")
                )
                for p in self.pages.get(code, [])
            }
        if page is not None:
            return bool(fragment) and fragment in self.raw[code].get(page, "")
        return bool(fragment) and any(
            fragment in text for text in self.raw[code].values()
        )

    def _lines(self, rel):
        x = (X / rel).read_text(encoding="utf8").splitlines()
        y = (Y / rel).read_text(encoding="utf8").splitlines()
        folder = self.aligned.get(jp_align.vol_code(rel))
        unit = jp_align.unit_code(rel)
        jp = (
            jp_align.paired_lines(folder, unit, len(y))
            if folder and unit and len(x) == len(y)
            else None
        )
        return x, y, jp


def trace(rel, records):
    """保留实际触发顺序和位置。同一行上的另一处变化不自动归因为回归。"""
    before = (X / rel).read_text(encoding="utf8")
    affected = defaultdict(list)
    for r in active_rules.volume_rules(Path(rel).parts[0], records):
        after = regex.sub(r["old"], r["new"], before)
        if before == after:
            continue
        for m in active_rules.changed_matches(r, before):
            n = before.count("\n", 0, m.start()) + 1
            col = m.start() - before.rfind("\n", 0, m.start())
            source = "_common" if r["section"] == "*" else r["section"]
            affected[n].append(
                f"{source}.tsv:{r['lineno']} @列{col} {m.group()}→{m.expand(r['new'])}"
            )
        before = after
    if before != (Y / rel).read_text(encoding="utf8"):
        raise ValueError(f"{rel} 规则回放与 Y 不符")
    return affected


def concordance(folder, sources, fields, extra, vol):
    needles = {f["quote"]: None for f in fields}
    if extra:
        needles.update((n.cn, n.jp) for n in locator.parse_needles(extra))
    keys = [locator.Needle(k, v) for k, v in needles.items()]
    lines = []
    counts = {}
    if keys:
        both = [locator.corpus_counts(root, keys) for root in (X, Y)]
        for word, anchor in needles.items():
            left, right = (b[word] for b in both)
            counts[word] = f"X {sum(left.values())} / Y {sum(right.values())}"
            lines.append(f"\n## {word}：{counts[word]}（XHTML 字面）")
            for rel in sorted(left.keys() | right.keys()):
                xs, ys, jp = sources.lines(rel)
                for i, (x, y) in enumerate(zip(xs, ys, strict=True), 1):
                    if word not in x and word not in y:
                        continue
                    lines.extend(
                        [
                            f"{rel}:{i} X×{x.count(word)} Y×{y.count(word)}",
                            f"X {x}",
                            f"Y {y}",
                            f"JP {jp[i - 1] if jp else '无直读，回定位器'}",
                        ]
                    )
            if anchor:
                lines.extend(locator.jp_contexts(JP, vol, anchor))
    save(folder / "matches.md", "\n".join(lines).encode())
    return counts


def collect(folder, plan, receipts, extra):
    findings, records = merge(folder, plan, receipts)
    save(folder / "findings.json", encode(findings))
    vol = plan["vol"]
    code = jp_align.vol_code(vol)
    vf.verify(vol, findings, JP)
    sources = Sources()
    rules = x2y.load_rule_records()
    traces = {}
    counts = concordance(folder, sources, findings, extra, vol)
    lines = [f"# {code} 复核：{len(findings)} 项，跨卷逐处对照见 matches.md"]
    for i, r in enumerate(records, 1):
        if note := r["result"]["stats"]["note"]:
            lines.append(f"块 {i}：{note}")
    for i, f in enumerate(findings, 1):
        rel = f"{vol}/OEBPS/Text/{f['file']}"
        xs, ys, jp = sources.lines(rel)
        start = f["found_at"] or f["line"]
        end = f["found_end"] or start
        if rel not in traces:
            traces[rel] = trace(rel, rules)
        if f.get("jp_evidence"):
            f["jp_page"] = sources.contains(code, vf.norm_jp(f["jp_evidence"]))
        flags = " ".join(
            f"{k}={f[k]}"
            for k in (
                "quote_ok",
                "quote_ambiguous",
                "x_same",
                "jp_ok",
                "jp_on_line",
                "jp_page",
                "jp_flex",
            )
            if k in f
        )
        lines.extend(
            [
                "",
                f"## {i} {f['file']}:{f['line']} → {start}-{end} {f['category']} {f['confidence']}",
                f"{f['quote']}（{counts[f['quote']]}）→ {f.get('suggestion') or '—'}",
                f["issue"],
                f"原文引文：{f.get('jp_evidence') or '—'}；{flags}",
            ]
        )
        for n in range(max(1, start - 2), min(len(ys), end + 2) + 1):
            if start <= n <= end:
                lines.append(f"X{n} {xs[n - 1]}")
                lines.extend(traces[rel].get(n, []))
            lines.extend(
                [
                    f"Y{n} {ys[n - 1]}",
                    f"JP{n} {jp[n - 1] if jp else '无直读，回定位器'}",
                ]
            )
    save(folder / "findings.verified.json", encode(findings))
    save(folder / "review.md", "\n".join(lines).encode())
    if not (folder / "decisions.json").exists():
        save(
            folder / "decisions.json",
            encode({"accept": [], "reject": {}, "replace": {}}),
        )
    print(
        f"验收 {len(records)} 块，去重后 {len(findings)} 项；审读 {folder}/review.md 和 matches.md"
    )
