"""按派发计划验收实际读件；给主审生成逐条证据和全语料同词对照。"""

import hashlib
import io
import json
import os
import tempfile
from collections import Counter, defaultdict
from functools import lru_cache
from itertools import groupby, pairwise
from pathlib import Path

import active_rules
import jp_align
import jsonschema
import proofreading_locate as locator
import regex
from agent_proofread import plan_chunks, scope, sheet, signals
from agent_proofread import verify_findings as vf
from agent_proofread.scope import reference
from sync import x2y
from sync.epub_text import text_files

ROOT = Path(__file__).resolve().parents[2]
JP = ROOT.parent / "index-jp"
X = ROOT / "index-X/EPUB"
Y = ROOT / "EPUB"

# 查询和续读共享直出预算，另给进度、诊断和阶段回执留余量。批大小只是目标，不能拆开证据。
INLINE_BYTES = 32 * 1024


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


def windows(text: str, *, chars=82000, rows=1800):
    """按整行给出可并读的 offset、limit，给行号和返回包装留余量。"""
    start = 1
    count = size = 0
    for line in text.splitlines(keepends=True):
        if count and (count >= rows or size + len(line) > chars):
            yield start, count
            start += count
            count = size = 0
        count += 1
        size += len(line)
    if count:
        yield start, count


def guide(path: Path, text: str):
    pages = list(windows(text))
    ranges = " ".join(f"{start}:{count}" for start, count in pages)
    print(f"{path.as_posix()}（{len(text)} 字符；并读 offset:limit {ranges}）")


def source_id(codes, sources=None):
    sources = sources or Sources()
    files = {}
    for code in sorted(codes):
        if code not in sources.pages and code not in sources.exempt:
            raise ValueError(f"{code} 缺少日文原文且未豁免")
        paths = list(sources.pages.get(code, []))
        if code in sources.aligned:
            paths.extend(sorted(sources.aligned[code].glob("*.xhtml")))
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
        if t["goal"] == task["goal"] and t.get("context") == task.get("context")
    ]
    if len(matches) != 1:
        raise ValueError("派发 goal/context 不属于本轮")
    i = matches[0]
    n = i + 1
    if (
        "option" in plan["tasks"][i]
        and task.get("option") != plan["tasks"][i]["option"]
    ):
        raise ValueError(f"块 {n} 初读路由与计划不符")
    # 新计划按顶层公共完整 schema 验收；旧计划（无顶层字段）按各任务原 schema 验收。
    expected = plan.get("output_schema")
    if expected is None:
        expected = plan["tasks"][i]["output_schema"]
    if task.get("output_schema") != plan["tasks"][i].get("output_schema"):
        print(f"块 {n} 派发 schema 缺失或有别，改按计划完整验证返回值")
    if plan["template"] not in record["instructions"]:
        raise ValueError(f"块 {n} 缺模板读件")
    if any(
        "index-x" in p.replace("\\", "/").casefold().split("/") for p in record["reads"]
    ):
        raise ValueError(f"块 {n} 初读越界：回执含 index-X 读件")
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


def accepted_tasks(folder, plan, paths=(), *, partial=False):
    """逐波验收；导出任务时只复核现有账本，允许尚有缺块。"""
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
    accepted = dict(sorted(accepted.items()))
    if paths and accepted:
        save(ledger, encode(list(accepted.values())))
    if not partial and (
        gaps := set(range(1, len(plan["tasks"]) + 1)) - accepted.keys()
    ):
        errors.append(f"缺块 {sorted(gaps)}；已保留 {sorted(accepted)}")
    if errors:
        raise ValueError("\n".join(errors))
    return accepted


def merge(folder, plan, paths):
    ordered = list(accepted_tasks(folder, plan, paths).values())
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
        self.aligned = jp_align.aligned_vols(JP, pages=self.pages)
        self.exempt = jp_align.exempt_vols(JP)
        self.raw = {}
        self.lines = lru_cache(maxsize=64)(self._lines)

    def page_texts(self, code):
        if code not in self.raw:
            self.raw[code] = {
                p.relative_to(JP).as_posix().split("/", 1)[1]: jp_align.strip_line(
                    p.read_text(encoding="utf8")
                )
                for p in self.pages.get(code, [])
            }
        return self.raw[code]

    def contains(self, code, fragment, page=None):
        pages = self.page_texts(code)
        if page is not None:
            return bool(fragment) and fragment in pages.get(page, "")
        return bool(fragment) and any(fragment in text for text in pages.values())

    def contexts(self, code, word, page=None):
        for name, text in self.page_texts(code).items():
            if page is None or name == page:
                for excerpt in locator.find_contexts(
                    text, word, max(locator.CONTEXT_CHARS, len(word))
                ):
                    yield name, excerpt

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


def trace_rules(rel, records):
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
            where = r.get("ref") or f"{source}.tsv:{r['lineno']}"
            affected[n].append(f"{where} @列{col} {m.group()}→{m.expand(r['new'])}")
        before = after
    return before, affected


def trace(rel, records):
    before, affected = trace_rules(rel, records)
    if before != (Y / rel).read_text(encoding="utf8"):
        raise ValueError(f"{rel} 规则回放与 Y 不符")
    return affected


def parallel_text(x, y, jp):
    return (
        f"X {x}\n" if x != y else ""
    ) + f"Y {y}\nJP {jp if jp is not None else '无直读，回定位器'}"


def evidence_key(rel, n, text):
    """不依赖查询序号、词表或卷内重名的单元码；仅同一位置同一读件可复用。"""
    return sha(encode([rel, n, text]))


def search_pattern(value):
    if not value:
        raise ValueError("检索正则不能为空")
    try:
        return regex.compile(value)
    except regex.error as exc:
        raise ValueError(f"检索正则无效：{exc}") from exc


def rule_matches(pattern, stream):
    count = 0
    for path in sorted((ROOT / "rules").glob("*.tsv")):
        for n, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            if pattern.search(line):
                print(f"{path.name}:{n} {line}", file=stream)
                count += 1
    print(f"# 规则表匹配 {count} 行（含非规则行）", file=stream)


def resolve_positions(positions, around, sources, *, find=None, vol=None):
    """只在实际语料中解析标识，不自行拼装路径。"""
    if around < 0:
        raise ValueError("上下文行数不能为负")
    sources = sources or Sources()
    names = defaultdict(list)
    windows = defaultdict(set)
    matched = set()
    for path in text_files(Y if positions or vol is None else Y / vol):
        rel = path.relative_to(Y).as_posix()
        if positions:
            names[rel].append(rel)
            names[path.name].append(rel)
            if unit := jp_align.unit_code(rel):
                names[unit].append(rel)
        if find is None or (vol is not None and Path(rel).parts[0] != vol):
            continue
        # 只对命中文件加载日文。两侧任一匹配就取该位置，统一合并邻文。
        xs = (X / rel).read_text(encoding="utf8").splitlines()
        ys = path.read_text(encoding="utf8").splitlines()
        for n, (x, y) in enumerate(zip(xs, ys, strict=True), 1):
            if find.search(x) or (x != y and find.search(y)):
                matched.add((rel, n))
                windows[rel].update(
                    range(max(1, n - around), min(len(ys), n + around) + 1)
                )
    for pos in positions:
        name, _, span = pos.rpartition(":")
        if len(names[name]) != 1:
            raise ValueError(f"位置无效或不唯一：{pos}")
        [rel] = names[name]
        length = len(sources.lines(rel)[1])
        for part in span.split(","):
            if not regex.fullmatch(r"[0-9]+(?:-[0-9]+)?", part):
                raise ValueError(f"位置无效：{pos}")
            first, _, last = part.partition("-")
            lo, hi = int(first), int(last or first)
            if not 1 <= lo <= hi <= length:
                raise ValueError(f"位置越界：{pos}（共 {length} 行）")
            windows[rel].update(
                range(max(1, lo - around), min(length, hi + around) + 1)
            )
    return windows, matched


def context(
    positions,
    around,
    *,
    stream=None,
    shown=None,
    seen=None,
    sources=None,
    find=None,
    vol=None,
    mark=None,
):
    sources = sources or Sources()
    windows, matched = resolve_positions(positions, around, sources, find=find, vol=vol)
    if find is not None:
        print(
            f"# {vol or '全卷'} X/Y 正则匹配 {len(matched)} 行，* 标命中", file=stream
        )
    print("# 基线对照（不含候选），省略 X 表示 X=Y", file=stream)
    for rel, lines in windows.items():
        if mark:
            unit = None if find is not None and vol is None else jp_align.unit_code(rel)
            mark(f"邻文/{unit or jp_align.vol_code(rel) or '其他'}")
        print(f"## {rel}", file=stream)
        xs, ys, jp = sources.lines(rel)
        for n in sorted(lines):
            i = n - 1
            text = parallel_text(xs[i], ys[i], jp[i] if jp else None)
            key, ref = evidence_key(rel, n, text), reference(rel, n)
            prefix = "* " if (rel, n) in matched else ""
            if seen and key in seen:
                print(prefix + ref, "已审（--full 展开）", file=stream)
            elif shown and key in shown:
                print(prefix + ref, "见本次词查", file=stream)
            else:
                print(prefix + ref, text, file=stream)
                if shown is not None:
                    shown[key] = ref


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\r", r"\r").replace("\n", r"\n")


def _page_windows(text: str, words: list[str]):
    """返回 (合并后的不重叠窗口列表, 各词重叠出现次数 Counter)；命中本身不截断。"""
    raw, counts = [], Counter()
    for word in words:
        start = 0
        while (found := text.find(word, start)) >= 0:
            end = found + len(word)
            counts[word] += 1
            pad = max(locator.CONTEXT_CHARS, len(word))
            raw.append((max(0, found - pad), min(len(text), end + pad)))
            start = found + 1
    merged = []
    for lo, hi in sorted(raw):
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return merged, counts


def concordance(folder, sources, fields, extra, vol, *, screen=None, scope_words=()):
    """两种查询共用一份按物理位置排列的正文。JSON 只定位行段，不再存第二份材料。"""
    code = jp_align.vol_code(vol)
    words = dict.fromkeys(f["quote"] for f in fields)
    anchors = defaultdict(dict)
    for file in extra:
        for needle in locator.parse_needles(file):
            words[needle.cn] = None
            if needle.jp:
                anchors[needle.jp][needle.cn] = None
    keys = [locator.Needle(k, None) for k in words]
    # 补查整段和预填共用本次 X 扫描，不把补查正文加入中日词表。
    indexed = words.keys() | set(scope_words)
    paragraphs = {}
    if screen:
        paragraphs = {(rel, n): sources.lines(rel)[0][n - 1] for rel, n in screen.hints}
    x_keys = [
        locator.Needle(w, None) for w in sorted(indexed | set(paragraphs.values())) if w
    ]
    left = locator.corpus_counts(X, x_keys) if x_keys else {}
    if screen:
        screen.restrict(left)
        for pos, old in paragraphs.items():
            vols = {rel.partition("/")[0] for rel in left.get(old, {})}
            if len(vols) > 1:
                screen.hints[pos] += f"（X 整段跨 {len(vols)} 卷，分卷须定界）"
    counts = {}
    files = defaultdict(list)
    if keys:
        right = locator.corpus_counts(Y, keys)
        for word in words:
            counts[word] = (
                f"X {sum(left[word].values())} / Y {sum(right[word].values())}"
            )
            for rel in left[word].keys() | right[word].keys():
                files[rel].append(word)

    # 日文检索不能限于已命中中文的文件。
    if anchors:
        for path in text_files(Y):
            rel = path.relative_to(Y).as_posix()
            if jp_align.vol_code(rel) in sources.aligned and jp_align.unit_code(rel):
                files.setdefault(rel, [])
    body = []
    positions = []
    labels = []
    cn_refs, jp_refs, page_refs = (
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    )
    local, other, pages = Counter(), Counter(), Counter()
    paired = {jp: {cn: [] for cn in names} for jp, names in anchors.items()}
    # 只提示有差异或缺直读的跨卷词；不把 Y 独有词计入规则旧串范围。
    cross = {}
    for jp, names in anchors.items():
        for word in names:
            volumes = {rel.partition("/")[0] for rel in left[word]}
            if len(volumes) > 1:
                cross.setdefault(word, (len(volumes), set()))[1].add(jp)
    absent, unknown = Counter(), Counter()

    def append(label, evidence, cn, jp, *, rel, number, page=None):
        i = len(positions)
        for w in cn:
            cn_refs[w].append(i)
        for w in jp:
            jp_refs[w].append(i)
        if page is not None:
            page_refs[page].append(i)
        start = len(body)
        body.extend(f"{label} {evidence}".split("\n"))
        positions.append((start, len(body)))
        labels.append(
            (
                evidence_key(rel, number, evidence),
                label if page else reference(rel, number),
            )
        )

    for rel, terms in sorted(files.items()):
        xs, ys, jp = sources.lines(rel)
        text = "\n".join(jp) if jp and anchors else ""
        active = [w for w in anchors if w in text]
        if not terms and not active:
            continue
        spanning = defaultdict(list)
        for w in terms:
            if "\n" in w:
                for lines in (xs, ys):
                    for lo, hi in vf.quote_ranges(lines, w, stripped=False):
                        for n in range(lo, hi + 1):
                            spanning[n].append(w)
        here = jp_align.vol_code(rel) == code
        counter = local if here else other
        first = True
        for n, (x, y) in enumerate(zip(xs, ys, strict=True), 1):
            line = jp[n - 1] if jp else None
            cn = [w for w in terms if w in x or w in y]
            cn.extend(dict.fromkeys(spanning.get(n, ())))
            matches = [w for w in active if line and w in line]
            if not cn and not matches:
                continue
            for word in cn:
                if word in cross and word in x:
                    if not line:
                        unknown[word] += x.count(word)
                    elif cross[word][1].isdisjoint(matches):
                        absent[word] += x.count(word)
            if first:
                body.append(f"## {rel}")
                first = False
            if line:
                for w in matches:
                    counter[w] += line.count(w)
                    # 共现索引不代替逐处判断。只收单一字面命中；不折叠 X/Y 异文。
                    if x == y and line.find(w) == line.rfind(w):
                        for term in paired[w]:
                            if term in y and y.find(term) == y.rfind(term):
                                paired[w][term].append(len(positions))
            origin = "中文" if cn else ""
            if matches:
                origin += "直读本卷" if here else "直读他卷"
            append(
                f"{reference(rel, n)} {origin}",
                parallel_text(x, y, line),
                cn,
                matches,
                rel=rel,
                number=n,
            )

    for word, (num, _) in cross.items():
        if absent[word] or unknown[word]:
            print(
                f"X {word}：跨 {num} 卷，同行未见登记锚点 {absent[word]} 处、无直读 {unknown[word]} 处；用 --scope 查位置。"
            )

    if anchors:
        for name, text in sources.page_texts(code).items():
            windows, numbers = _page_windows(text, list(anchors))
            pages.update(numbers)
            for lo, hi in windows:
                excerpt = text[lo:hi]
                append(
                    f"原文页:{name}@{lo}",
                    excerpt,
                    [],
                    [w for w in numbers if w in excerpt],
                    rel=name,
                    number=lo,
                    page=name,
                )

    # 三个索引都指向同一组物理行。只记录偏移，不从译文或 Markdown 反解边界。
    header = [
        "# 证据索引 → 本文件行号；中文为全语料字面次数，省略 X 表示 X=Y。",
        "# 原文页含重叠；对齐仅计可直读同行非重叠次数，两种日文范围不相加，未对齐不能判零。",
    ]
    offset = len(header) + len(counts) + len(anchors) + len(page_refs)
    spans = [(offset + a, offset + b) for a, b in positions]
    index = defaultdict(list)

    def add_index(title, ids):
        refs = ",".join(str(spans[i][0] + 1) for i in ids) or "—"
        header.append(f"{title} → {refs}")

    for w, total in counts.items():
        index[w].append((len(header), cn_refs[w]))
        add_index(f"{_esc(w)}：{total}", cn_refs[w])
    for w, names in anchors.items():
        index[w].append((len(header), jp_refs[w]))
        add_index(
            f"{_esc(w)}：原文页 {pages[w]} / 对齐本卷 {local[w]}、他卷 {other[w]}；对应 {'、'.join(names)}",
            jp_refs[w],
        )
    for name, ids in page_refs.items():
        add_index("页 " + name, ids)
    assert len(header) == offset
    raw = "\n".join(header + body).encode()
    save(folder / "evidence.md", raw)
    save(
        folder / "evidence.json",
        encode(
            {
                "sha": sha(raw),
                "index": index,
                "spans": spans,
                "paired": paired,
                "labels": labels,
                "x_files": {
                    w: matches
                    for w, matches in left.items()
                    if w in indexed or len(matches) > 1
                },
            }
        ),
    )
    return counts


def evidence(folder):
    doc = json.loads((folder / "evidence.json").read_bytes())
    raw = (folder / "evidence.md").read_bytes()
    if sha(raw) != doc["sha"]:
        raise ValueError("证据和索引不一致，请重新 collect")
    return doc, raw


def lookup(
    folder,
    words,
    *,
    contrast=False,
    stream=None,
    seen=None,
    shown=None,
    mark=None,
    indexed=None,
):
    """一次读取多个词的全部证据，按位置去重。"""
    doc, raw = indexed or evidence(folder)
    if contrast and not words:
        words = [
            part
            for jp, names in doc.get("paired", {}).items()
            for cn in names
            for part in (cn, jp)
        ]
        if not words:
            raise ValueError("没有已登记的中日词对，请用 collect --needles 补查")
    words = [words] if isinstance(words, str) else words
    requested = dict.fromkeys(words)
    if missing := requested.keys() - doc["index"].keys():
        raise ValueError(
            "未登记词：" + "、".join(sorted(missing)) + "；请用 collect --needles 补查"
        )
    lines = raw.decode().split("\n")
    by_word = {
        w: {i for _, matches in doc["index"][w] for i in matches} for w in requested
    }
    ids = set().union(*by_word.values())
    folded = set()
    if contrast:
        if len(words) % 2:
            raise ValueError("--contrast 须按中文、日文传入完整词对")
        required = set()
        for cn, jp in zip(words[::2], words[1::2], strict=True):
            pairs = doc.get("paired", {}).get(jp, {})
            if cn not in pairs:
                raise ValueError(f"未登记词对 {cn} / {jp}，请用 collect --needles 补查")
            # 同时命中另一组的单侧时，必须展开这一位置。
            required.update((by_word[cn] | by_word[jp]).difference(pairs[cn]))
        folded = ids - required
    for word in requested:
        for row, _ in doc["index"][word]:
            print(lines[row], file=stream)
    print(
        f"# 出处共 {len(ids)} 处；省略 X 表示 X=Y。原文页与对齐计数不相加。",
        file=stream,
    )
    if contrast:
        refs = ",".join(str(doc["spans"][i][0] + 1) for i in sorted(folded)) or "—"
        print(
            f"# 仅折叠同行共现 {len(folded)} 处（非同译结论）；evidence.md 行：{refs}",
            file=stream,
        )
    reused = []
    for i in sorted(ids - folded):
        start, stop = doc["spans"][i]
        key, ref = doc["labels"][i]
        if seen and key in seen:
            reused.append(f"{ref}→{start + 1}")
            continue
        if shown is not None:
            shown[key] = ref
        if mark:
            mark(
                "原文页"
                if ref.startswith("原文页:")
                else f"词查/{jp_align.vol_code(ref) or '其他'}"
            )
        print("\n".join(lines[start:stop]), file=stream)
    if reused:
        if mark:
            mark("词查已审")
        print(
            f"# 已审同位置同内容 {len(reused)} 处（位置→evidence.md 行，--full 展开）："
            + "、".join(reused),
            file=stream,
        )


def read_query(folder, name, digest):
    if not regex.fullmatch(r"query-[a-z0-9_]+\.md", name):
        raise ValueError(f"无效查询报告名：{name}")
    path = folder / name
    meta = json.loads(path.with_suffix(".json").read_bytes())
    raw = path.read_bytes()
    if meta["review"] != digest or meta["sha"] != sha(raw):
        raise ValueError(f"{name} 查询报告漂移或不属于本轮")
    return raw, meta


def show_matches(output, name, lines, matches, around):
    """同一文件的邻行只印一次，保留全部命中标记和原行号。"""
    stop = 0
    for n in sorted(matches):
        end = min(len(lines), n + around + 1)
        for i in range(max(stop, n - around), end):
            prefix = "* " if i in matches else "  "
            print(f"{prefix}{name}:{i + 1} {lines[i]}", file=output)
        stop = end


def recall(folder, args, around):
    """只搜本轮原报告。回查片段不另存为可确认的报告，避免递归命中。"""
    if around < 0:
        raise ValueError("上下文行数不能为负")
    expr, *names = args
    pattern = search_pattern(expr)
    digest = sha((folder / "review.json").read_bytes())
    if not names:
        names = sorted(p.name for p in folder.glob("query-*.md"))
    output = io.StringIO()
    total = 0
    for name in dict.fromkeys(names):
        raw, _ = read_query(folder, name, digest)
        lines = raw.decode().splitlines()
        matches = {i for i, line in enumerate(lines) if pattern.search(line)}
        total += len(matches)
        show_matches(output, name, lines, matches, around)
    print(f"# 既有查询报告匹配 {total} 行，* 标命中（不确认原报告）", file=output)
    return deliver_recall(folder, output.getvalue(), INLINE_BYTES)


def deliver_recall(folder, text, budget):
    """旧报告、编辑表回查不混进可确认的查询报告。"""
    raw = text.encode()
    if len(raw) <= budget:
        print(text, end="")
        return len(raw)
    with tempfile.NamedTemporaryFile(
        dir=folder, prefix="recall-", suffix=".txt", delete=False
    ) as f:
        f.write(raw)
    guide(Path(f.name), text)
    return 0


def query(
    folder,
    words,
    positions,
    around,
    report,
    contrast,
    *,
    seen=None,
    sources=None,
    find=None,
    vol=None,
    rules=None,
    scopes=None,
    outside_volume=None,
    budget=None,
):
    """一次冻结、一次合并查询。全部成功后才交付读件。"""
    buffer = io.StringIO()
    shown = {}
    sections = []

    def mark(label):
        # 在排印时定位，既不解析正文，也不把 evidence.md 的行号当作本次报告行号。
        if not sections or sections[-1][1] != label:
            sections.append((buffer.tell(), label))

    indexed = None
    if scopes:
        indexed = evidence(folder)
        mark("旧串范围")
        places = scope.describe(scopes, indexed[0], sources or Sources(), X, buffer)
        if outside_volume:
            positions = list(positions or []) + [
                f"{rel}:{n}"
                for rel, n in sorted(places)
                if rel.partition("/")[0] != outside_volume
            ]
    if words or contrast:
        mark("词查索引")
        lookup(
            folder,
            words,
            contrast=contrast,
            stream=buffer,
            seen=seen,
            shown=shown,
            mark=mark,
            indexed=indexed,
        )
    if rules is not None:
        mark("规则")
        rule_matches(search_pattern(rules), buffer)
    if positions or find is not None:
        mark("邻文索引")
        context(
            positions or [],
            around,
            stream=buffer,
            shown=shown,
            seen=seen,
            sources=sources,
            find=search_pattern(find) if find is not None else None,
            vol=vol,
            mark=mark,
        )
    return deliver_query(
        folder, buffer.getvalue(), shown, report, sections, budget=budget
    )


def deliver_query(folder, text, shown, report, sections=(), *, budget=None):
    """返回已直出的正文占用。默认短查直出、长查落盘；显式保留报告时短查仍可当场读完。"""
    raw = text.encode()
    if budget is None:
        budget = INLINE_BYTES
    if report is False or (report is None and len(raw) <= budget):
        print(text, end="")
        return len(raw)
    if not raw:
        return 0
    with tempfile.NamedTemporaryFile(
        dir=folder, prefix="query-", suffix=".md", delete=False
    ) as f:
        f.write(raw)
    path = Path(f.name)
    index = folder / "review.json"
    if index.is_file():
        save(
            path.with_suffix(".json"),
            encode(
                {"review": sha(index.read_bytes()), "sha": sha(raw), "shown": shown}
            ),
        )
    if len(raw) > budget:
        guide(path, text)
        start = 1
        for (a, name), (b, _) in pairwise([*sections, (len(text), "")]):
            count = text.count("\n", a, b)
            print(f"{name} {start}:{count}")
            start += count
        return 0
    print(f"# {path.as_posix()} 直出")
    print(text, end="")
    print(f"# {path.name} 直出结束")
    return len(raw)


def review_flags(f):
    normal = {
        "quote_ok": True,
        "quote_ambiguous": False,
        "x_same": True,
        "jp_flex": False,
    }
    if f.get("jp_evidence"):
        normal.update(jp_ok=True, jp_on_line=True, jp_page=True)
    return [f"{k}={f[k]}" for k, v in normal.items() if k in f and f[k] != v]


def guide_batches(folder, batches, done=(), received=()):
    print(
        f"{(folder / 'review.md').as_posix()}（未审批次 {len(batches) - len(done)}；其中已取回未确认 {len(received)}；批内并读 offset:limit）"
    )
    for i, part in enumerate(batches, 1):
        if i not in done:
            ranges = " ".join(f"{start}:{count}" for start, count in part["pages"])
            status = " 已取回，仍须 --done" if i in received else ""
            print(f"批 {i} {part['file']} {ranges}{status}")


def split_blocks(blocks, joined, *, budget):
    """仅在无跨界引用的位置分批，保留发现次序及其共享邻文。"""
    cuts = [i for i in range(len(blocks)) if i not in joined]
    first = size = 0
    for a, b in pairwise([*cuts, len(blocks)]):
        cost = sum(len(text.encode()) + 1 for text, _, _ in blocks[a:b])
        if size and size + cost > budget:
            yield blocks[first:a]
            first, size = a, 0
        size += cost
    yield blocks[first:]


def sweep_batches(plan, sources, batches, offset):
    """按初读主区间扣除已展示处；邻文只读，不给第二个包重复签收。"""
    covered = {ref for batch in batches for ref in batch["shown"].values()}
    chapters = defaultdict(list)
    for scope_rows in plan["scopes"]:
        for name, start, end in scope_rows:
            chapters[name].extend(range(start, end + 1))
    for name, numbers in chapters.items():
        rel = f"{plan['vol']}/OEBPS/Text/{name}"
        xs, ys, jp = sources.lines(rel)
        if len(set(numbers)) != len(numbers):
            raise ValueError(f"补漏主区间重复：{name}")
        data = {}
        blocks = []
        for n in numbers:
            original = jp[n - 1] if jp else None
            if not plan_chunks.readable(ys[n - 1], original):
                continue
            ref = reference(rel, n)
            text = parallel_text(xs[n - 1], ys[n - 1], original)
            data[n] = f"{ref} {text}"
            if ref not in covered:
                blocks.append((data[n], n, {evidence_key(rel, n, text): ref}))
        if not blocks:
            continue
        # 补漏件是逐行对照而非逐项裁决，按成对正文装批；保留交界邻文。
        for group in split_blocks(
            blocks, set(), budget=plan_chunks.batch_bytes(plan, "sweep")
        ):
            main = {n for _, n, _ in group}
            nearby = {j for n in main for j in range(n - 2, n + 3) if j in data}
            lines = [f"## 包外补漏 {name}；* 为主区间，ctx 只读不报。"]
            lines.extend(
                ("* " if n in main else "ctx ") + data[n] for n in sorted(nearby)
            )
            text = "\n".join(lines)
            yield (
                text,
                {
                    "file": name,
                    "items": {},
                    "sweep": True,
                    "pages": [(offset + start, size) for start, size in windows(text)],
                    "shown": {k: v for _, _, refs in group for k, v in refs.items()},
                },
            )
            offset += len(text.splitlines())


def collect(
    folder, plan, receipts, extra, *, sources=None, scope_words=(), sweep=False
):
    full = plan.get("workflow", {}).get("mode") == "full"
    sweep = full or sweep
    index = folder / "review.json"
    if index.exists():
        prior = json.loads(index.read_bytes())
        if prior["identity"] != sha(
            encode(plan) + (folder / "accepted.json").read_bytes()
        ):
            raise ValueError("计划或已验回执漂移，不能重建审读索引")
        enabled = prior.get("sweep", False)
        if sweep and not enabled and (folder / "progress.json").exists():
            raise ValueError("已有审读进度，不可变更补漏范围")
        sweep = sweep or enabled
    findings, records = merge(folder, plan, receipts)
    identity = sha(encode(plan) + encode(records))
    save(folder / "findings.json", encode(findings))
    vol = plan["vol"]
    code = jp_align.vol_code(vol)
    sources = sources or Sources()
    vf.verify(vol, findings, JP, sources.aligned)
    rules = x2y.load_rule_records()
    traces = {}
    screen = signals.scan(plan, sources)
    counts = concordance(
        folder, sources, findings, extra, vol, screen=screen, scope_words=scope_words
    )
    signals.generate(folder, plan, sources, screen=screen)
    lines = [
        f"# {code} 复核：{len(findings)} 项；同文件上下文按行共享，省略 X 表示 X=Y。引文核验只列异常及未知项；不等于语义正确。",
        *screen.summary,
    ]
    if screen.drafts:
        lines.append(
            f"!单元码:行号 可选预填 {len(screen.drafts)} 行（整段含 p，来源 P）：！→！！，{signals.REASON} 只选逐处核准的位置。"
        )
    hints = screen.hints
    visible = {}

    def show_line(rel, n):
        xs, ys, jp = sources.lines(rel)
        text = parallel_text(xs[n - 1], ys[n - 1], jp[n - 1] if jp else None)
        visible[evidence_key(rel, n, text)] = reference(rel, n)
        if rel not in traces:
            traces[rel] = trace(rel, rules)
        if hint := hints.get((rel, n)):
            lines.append(f"L{n} {hint}")
        if xs[n - 1] != ys[n - 1]:
            lines.append(f"X{n} {xs[n - 1]}")
        lines.extend(traces[rel].get(n, []))
        lines.extend(
            [f"Y{n} {ys[n - 1]}", f"JP{n} {jp[n - 1] if jp else '无直读，回定位器'}"]
        )

    shown = {}
    for i, r in enumerate(records, 1):
        if note := r["result"]["stats"]["note"]:
            lines.append(f"块 {i}：{note}")

    def show_finding(i, f):
        rel = f"{vol}/OEBPS/Text/{f['file']}"
        _, ys, _ = sources.lines(rel)
        start = f.get("found_at") or f["line"]
        end = f.get("found_end") or start
        if f.get("jp_evidence"):
            f["jp_page"] = sources.contains(code, vf.norm_jp(f["jp_evidence"]))
        flags = " ".join(review_flags(f))
        span = f" → {start}-{end}" if (start, end) != (f["line"], f["line"]) else ""
        suggestion = f" → {f['suggestion']}" if f.get("suggestion") else ""
        lines.extend(
            [
                "",
                f"## {i} {f['file']}:{f['line']}{span} {f['category']}",
                f"引文 {f['quote']}（{counts.get(f['quote'], '—')}）{suggestion}",
                f["issue"],
                f"原文引文：{f.get('jp_evidence') or '—'}"
                + (f"；{flags}" if flags else ""),
            ]
        )
        lo, hi = max(1, start - 2), min(len(ys), end + 2)
        for owner, window in groupby(
            range(lo, hi + 1), key=lambda n: shown.get((rel, n))
        ):
            if owner is not None:
                joined.update(range(order[owner] + 1, order[i] + 1))
                first, *rest = window
                last = f"-{rest[-1]}" if rest else ""
                lines.append(f"L{first}{last} 见第 {owner} 项")
                continue
            for n in window:
                shown[rel, n] = i
                show_line(rel, n)
        return [reference(rel, n) for n in sorted({f["line"], *range(start, end + 1)})]

    # 按书脊排章，不改发现编号；补查以完整位置为最小单位。
    chapters = dict.fromkeys(name for scope in plan["scopes"] for name, _, _ in scope)
    by_file = defaultdict(list)
    for i, f in enumerate(findings, 1):
        by_file[f["file"]].append(i)
    supplemental = defaultdict(list)
    for rel, n in hints:
        supplemental[rel].append(n)
    batches, parts = [], []
    offset = 0
    for name in chapters:
        rel = f"{vol}/OEBPS/Text/{name}"
        ids = by_file[name]
        if not ids and not supplemental[rel]:
            continue
        # 引文、问题和块注可能含换行。按实际输出计数，未决项可单独续读。
        cursor = offset + sum(1 + s.count("\n") for s in lines)
        blocks, joined = [], set()
        order = {number: pos for pos, number in enumerate(ids)}
        for i in ids:
            first = len(lines)
            locations = show_finding(i, findings[i - 1])
            size = sum(1 + s.count("\n") for s in lines[first:])
            item = {"span": f"{cursor + 2}:{size - 1}", "refs": locations}
            blocks.append(("\n".join(lines), {str(i): item}, visible))
            lines, visible = [], {}
            cursor += size
        remaining = [n for n in supplemental[rel] if (rel, n) not in shown]
        if remaining:
            lines.append(f"\n## 补查 {name}")
            for n in remaining:
                show_line(rel, n)
                blocks.append(("\n".join(lines), {}, visible))
                lines, visible = [], {}
        for group in split_blocks(
            blocks, joined, budget=plan_chunks.batch_bytes(plan, "review")
        ):
            part = "\n".join(text for text, _, _ in group)
            pages = [(offset + a, b) for a, b in windows(part)]
            batches.append(
                {
                    "file": name,
                    "items": {k: v for _, items, _ in group for k, v in items.items()},
                    "pages": pages,
                    "shown": {k: v for _, _, refs in group for k, v in refs.items()},
                }
            )
            offset += len(part.splitlines())
            parts.append(part)
    if not batches:
        parts.append("\n".join(lines))
        batches.append(
            {"file": "总览", "items": {}, "pages": list(windows(parts[0])), "shown": {}}
        )
    if sweep:
        offset = sum(len(part.splitlines()) for part in parts)
        for text, part in sweep_batches(plan, sources, batches, offset):
            parts.append(text)
            batches.append(part)
        gaps = [b for b in batches if b.get("sweep")]
        print(
            f"包外补漏 {len(gaps)} 批、{sum(len(b['shown']) for b in gaps)} 个主位置。"
        )
    save(folder / "findings.verified.json", encode(findings))
    report = "\n".join(parts).encode()
    save(folder / "review.md", report)
    save(
        folder / "review.json",
        encode(
            {
                "identity": identity,
                "sha": sha(report),
                "batches": batches,
                **({"sweep": True} if sweep else {}),
            }
        ),
    )
    if not (folder / "decisions.json").exists():
        save(
            folder / "decisions.json",
            encode({"accept": [], "reject": {}, "replace": {}}),
        )
    print(
        f"验收 {len(records)} 块，去重后 {len(findings)} 项；已并入机械线索 {len(hints)} 行。"
    )
    if full:
        print(
            f"先读 review.md 开头总览及各块备注，再 pack {folder}；整卷表和进度由归并生成。"
        )
        return
    if not (folder / "progress.json").exists():
        guide_batches(folder, batches)
    print(
        f"证据 evidence.md：lookup D 词 日文 … [--context 单元码:行号 …] [--report]。\nedits.tsv 表头：{sheet.HEADER}\n"
        "本卷位置写 来源@单元尾号:行号，旧与引文可用 = 或 =首锚|尾锚，新可用 ~原片段|新片段。\n"
        "写表后 check D --done 已读批号或查询报告名 … --next 附后续整批；可同查 --find 正则、--rules 正则和 --context 位置 …。\n"
        "整批取回尚未审完可随局检加 --received 起批-末批，--next 跳过但不算已审。\n"
        "拟写前查 --scope 旧串 [日文锚点 …]（可重复）；回查 --reports 正则 [报告名 …] 或 check D --index [正则]。\n"
        "裁决齐、各批已审且 ?单元尾号:行号 待查项已解决时，末次局检可加 --preview。"
    )
