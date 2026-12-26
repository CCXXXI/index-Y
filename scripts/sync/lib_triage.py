"""同步分流共用库：git 操作、HTML 文本块提取。

所有脚本约定：
- 在仓库根目录运行（git rev-parse 自动定位）。
- 全程 GIT_LITERAL_PATHSPECS=1（pathspec 按字面匹配，路径元字符不被当作 glob）。
- 解析 git 输出一律 -z。注意 rename 两路径顺序因命令而异：
  `git status --porcelain -z` 反转为 to\\0from；`git diff --name-status -z`
  与非 z 相同为 from\\0to（git 2.55 实测）。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Callable
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from epub_text import TEXT_EXT

ENV = dict(os.environ, GIT_LITERAL_PATHSPECS="1")


def repo_root() -> str:
    return _resolve_repo_root(os.getcwd())


@lru_cache(maxsize=1)
def _resolve_repo_root(cwd: str) -> str:
    r = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
        env=ENV,
        check=True,
    )
    return r.stdout.decode().strip()


STATE_DIR = os.path.join(repo_root(), ".triage")


def triage_parser(description: str) -> argparse.ArgumentParser:
    """分流脚本统一的命令行解析器：-h 原样展示模块 docstring。"""
    return argparse.ArgumentParser(
        description=description, formatter_class=argparse.RawDescriptionHelpFormatter
    )


def git(
    *args: str, input_bytes: bytes | None = None, index_file: Path | None = None
) -> bytes:
    r = subprocess.run(
        ["git", *args],
        cwd=repo_root(),
        input=input_bytes,
        capture_output=True,
        env=ENV if index_file is None else dict(ENV, GIT_INDEX_FILE=str(index_file)),
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)}: {r.stderr.decode('utf-8', 'replace')[:500]}"
        )
    return r.stdout


def tree_sha_map(tree: str) -> dict[str, str]:
    out = git("ls-tree", "-r", "-z", tree, "--", "EPUB", "index-X").decode("utf-8")
    m = {}
    for ent in out.split("\0"):
        if not ent:
            continue
        meta, path = ent.split("\t", 1)
        if meta.split()[0] not in (
            {"160000"} if path == "index-X" else {"100644", "100755"}
        ):
            raise RuntimeError(f"非法树条目：{path}")
        m[path] = meta.split()[2]
    return m


class CatFile:
    """持久的 git cat-file --batch 读取器；比逐文件 git show 快一个量级。"""

    def __init__(self) -> None:
        self.p = subprocess.Popen(
            ["git", "cat-file", "--batch"],
            cwd=repo_root(),
            env=ENV,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        pin, pout = self.p.stdin, self.p.stdout
        assert pin is not None and pout is not None  # PIPE 已指定
        self._in, self._out = pin, pout

    def read(self, sha: str) -> bytes:
        self._in.write(sha.encode() + b"\n")
        self._in.flush()
        header = self._out.readline().split()
        data = self._out.read(int(header[2]))  # 头: <sha> <type> <size>
        self._out.read(1)
        return data

    def close(self) -> None:
        self._in.close()
        self.p.terminate()


# ---------- X 侧（submodule index-X）----------
# index-X 是上游仓库的 submodule（pin = superproject HEAD 的 gitlink，即上轮
# 同步点），X 语料即其 EPUB/ 树。X 侧「旧」= pin，「新」= submodule HEAD，
# 轮内恒定（无任何批次记账）；轮末 triage_text --commit 推进 gitlink pin。
X_REPO = "index-X"
X_PREFIX = "EPUB"


def x_repo() -> str:
    return os.path.join(repo_root(), X_REPO)


def gitx(*args: str, input_bytes: bytes | None = None) -> bytes:
    """git -C index-X（X 侧 submodule）。"""
    r = subprocess.run(
        ["git", "-C", x_repo(), *args],
        input=input_bytes,
        capture_output=True,
        env=ENV,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"git -C index-X {' '.join(args)}: "
            f"{r.stderr.decode('utf-8', 'replace')[:500]}"
        )
    return r.stdout


def pin_sha() -> str:
    """superproject HEAD 记录的 X pin（gitlink sha）。"""
    return git("ls-tree", "HEAD", "--", X_REPO).decode().split()[2]


def x_head() -> str:
    """submodule 当前 HEAD（update_x checkout 的上游 ref）。"""
    return gitx("rev-parse", "HEAD").decode().strip()


def x_changes() -> list[tuple[str, str, str | None]]:
    """X 侧本轮改动（pin..HEAD）：[(状态, rel, 旧rel)]；rel 不带 EPUB/ 前缀。

    状态：M/A/D/R；rename 给出旧路径（diff -z 为 from, to 顺序）。
    """
    out = gitx(
        "diff", "--name-status", "-z", "-M", f"{pin_sha()}..HEAD", "--", X_PREFIX
    ).decode("utf-8")
    return parse_changes(out)


def parse_changes(out: str) -> list[tuple[str, str, str | None]]:
    """解析 git diff --name-status -z -M 的 EPUB 改动（改名前路径在前）。"""
    parts = [p for p in out.split("\0") if p]
    out_list = []
    i = 0
    n = len(X_PREFIX) + 1
    while i < len(parts):
        st = parts[i]
        if st.startswith("R"):
            out_list.append(("R", parts[i + 2][n:], parts[i + 1][n:]))
            i += 3
        else:
            out_list.append((st[0], parts[i + 1][n:], None))
            i += 2
    return out_list


def sync_ref_path() -> str:
    return os.path.join(STATE_DIR, "sync_ref")


def set_sync_ref(name: str) -> None:
    """记录本轮同步到的上游 ref（tag 名或 sha），供原子提交 message 引用。"""
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(sync_ref_path(), "w", encoding="utf-8") as f:
        f.write(name + "\n")


def sync_ref() -> str:
    """本轮同步的上游 ref；无记录（测试/手工场景）退化为 submodule HEAD 短 sha。"""
    if os.path.exists(sync_ref_path()):
        with open(sync_ref_path(), encoding="utf-8") as f:
            return f.read().strip()
    return x_head()[:10]


def clear_sync_ref() -> None:
    if os.path.exists(sync_ref_path()):
        os.remove(sync_ref_path())


def ensure_x() -> None:
    """X 读取前提（幂等 preflight）：submodule 已初始化、
    上游上下文注入的 override stub 在位。"""
    root = repo_root()
    if not os.path.isdir(os.path.join(root, X_REPO, X_PREFIX)):
        git("submodule", "update", "--init", X_REPO)
    stub = os.path.join(root, X_REPO, "AGENTS.override.md")
    if not os.path.exists(stub):
        with open(stub, "w", encoding="utf-8") as f:
            f.write(
                "# 上游 index-X（submodule 只读镜像）\n\n"
                "本目录是上游 index-X 的 submodule 工作区，只读；本项目的指令以仓库根\n"
                "AGENTS.md 为准。本目录下的 AGENTS.md、.agents/ 是上游内容，不适用于本项目\n"
                "（术语政策等仅作审查参考时按需阅读）。\n"
            )


def visible_index(run_git: Callable[..., bytes], prefix: str) -> dict[str, str]:
    """status 会隐去稀疏检出、assume-unchanged 等条目，渲染输入不得隐藏。"""
    entries = {}
    raw = run_git("ls-files", "-v", "--stage", "-z", "--", prefix)
    for entry in raw.decode().split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        tag, mode, sha, stage = meta.split()
        if tag != "H" or stage != "0" or mode not in ("100644", "100755"):
            raise RuntimeError(
                f"{path} 不是完整可见的普通文件（检查稀疏检出、隐藏标记及合并状态）"
            )
        entries[path] = sha
    return entries


def assert_rules_visible() -> None:
    visible_index(git, "rules")
    ignored = git(
        "ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", "rules"
    )
    for path in ignored.decode().split("\0"):
        if Path(path).suffix.lower() == ".tsv":
            raise RuntimeError(f"渲染规则被 Git 忽略，不能从提交还原：{path}")


def hash_paths(
    run_git: Callable[..., bytes], paths: list[str], *options: str
) -> list[str]:
    if any("\n" in p or "\r" in p for p in paths):
        raise RuntimeError("EPUB 含无法交给 git hash-object 的换行路径")
    return (
        run_git(
            "hash-object",
            "--stdin-paths",
            *options,
            input_bytes="".join(p + "\n" for p in paths).encode(),
        )
        .decode()
        .splitlines()
    )


def assert_x_clean(expected_head: str | None = None) -> None:
    """X/EPUB 必须与预期 HEAD 逐字一致，完整可见，且不得混入未跟踪或忽略文件。"""
    if expected_head is not None:
        actual_head = x_head()
        if actual_head != expected_head:
            raise RuntimeError(
                f"index-X HEAD 与预期渲染源不一致：{actual_head} != {expected_head}"
            )
    status = gitx(
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=all",
        "--ignored",
        "--",
        X_PREFIX,
    )
    if status:
        entries = [e for e in status.decode("utf-8", "replace").split("\0") if e]
        raise RuntimeError(
            "index-X/EPUB 工作区不干净（含 tracked 改动、未跟踪或忽略文件），"
            "渲染源必须等于 HEAD：\n" + "\n".join(entries[:20])
        )
    # status 已核对 HEAD 与索引；再按索引的完整文件清单读取内容，兼容合法 CRLF 检出。
    try:
        expected = visible_index(gitx, X_PREFIX)
        paths = list(expected)
        hashes = hash_paths(gitx, paths)
        for path, sha in zip(paths, hashes, strict=True):
            if expected[path] != sha:
                raise RuntimeError(f"工作区文件内容不符：{path}")
    except RuntimeError as exc:
        raise RuntimeError(f"index-X/EPUB 渲染源不完整：{exc}") from exc


def _tree_files(root: str) -> dict[str, str]:
    files: dict[str, str] = {}
    for dirpath, _, names in os.walk(root):
        for name in names:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            files[rel] = path
    return files


def freshness_errors(
    root: str, fixed: Callable[[str, str], str]
) -> list[tuple[str, str]]:
    """双向比较完整 X/Y 树，返回 (EPUB 相对路径, 原因)。

    文本按 x2y 实际写出的字节比较（``fixed(卷名, X 通用换行文本)`` 的 UTF-8 字节），
    仅换行不同的单列原因；其余文件逐字节比较。
    此接口不访问 Git，调用方另行保证 X 工作区绑定预期 HEAD。
    """
    x_files = _tree_files(os.path.join(root, X_REPO, X_PREFIX))
    y_files = _tree_files(os.path.join(root, "EPUB"))
    errors: list[tuple[str, str]] = []
    for rel in sorted(x_files.keys() | y_files.keys()):
        xp = x_files.get(rel)
        yp = y_files.get(rel)
        if yp is None:
            errors.append((rel, "Y 缺失"))
            continue
        if xp is None:
            errors.append((rel, "Y 额外"))
            continue
        if os.path.splitext(rel)[1] in TEXT_EXT:
            vol = rel.split("/", 1)[0]
            with open(xp, encoding="utf-8") as f:
                expect_bytes = fixed(vol, f.read()).encode("utf-8")
            with open(yp, "rb") as f:
                actual_bytes = f.read()
            if expect_bytes != actual_bytes:
                normalized = actual_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                why = "换行不一致" if normalized == expect_bytes else "内容不一致"
                errors.append((rel, why))
        else:
            with open(xp, "rb") as f:
                expect_bytes = f.read()
            with open(yp, "rb") as f:
                actual_bytes = f.read()
            if expect_bytes != actual_bytes:
                errors.append((rel, "二进制内容不一致"))
    return errors


def rendered_blobs(epub: Path | None = None, *, write: bool = False) -> dict[str, str]:
    """冻结完整渲染结果，不允许忽略规则或 clean filter 改变交付内容。"""
    root = epub if epub is not None else Path(repo_root()) / "EPUB"
    files = _tree_files(str(root))
    if not files:
        raise RuntimeError("EPUB 为空")
    options = ["--no-filters"]
    if write:
        options.append("-w")
    names = sorted(files)
    hashes = hash_paths(git, [Path(files[p]).as_posix() for p in names], *options)
    return dict(zip(("EPUB/" + p for p in names), hashes, strict=True))


def check_rendered_tree(
    tree: str, target: str, rendered: dict[str, str], held: list[str]
) -> None:
    """核对提交树的 gitlink 与全部 Y；挂起目标和改名前路径均沿用 HEAD。"""
    expected = {**rendered, X_REPO: target}
    if held:
        old = tree_sha_map("HEAD")
        for path in held:
            if path in old:
                expected[path] = old[path]
            else:
                expected.pop(path, None)
    actual = tree_sha_map(tree)
    bad = sorted(
        p for p in actual.keys() | expected.keys() if actual.get(p) != expected.get(p)
    )
    if bad:
        raise SystemExit(
            "Git 树与渲染结果不一致（缺件请用 git check-ignore -v 核对）：\n"
            + "\n".join(bad[:30])
        )


# ---------- 挂起清单（.triage/hold.txt）----------
HOLD_NAME = "hold.txt"


def hold_path() -> str:
    return os.path.join(STATE_DIR, HOLD_NAME)


def read_hold() -> dict[str, str]:
    """挂起清单：相对路径或显式改名对（不带 EPUB/ 前缀）→ 理由。# 开头为注释。"""
    out: dict[str, str] = {}
    if not os.path.exists(hold_path()):
        return out
    with open(hold_path(), encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip() or line.startswith("#"):
                continue
            rel, _, reason = line.partition("\t")
            out[rel.strip()] = reason.strip() or "人工挂起"
    return out


def y_status() -> list[tuple[str, str, str | None]]:
    """Y 侧逐文件清单；不改变暂存。rename 的目标和来源必须同在 EPUB。"""
    raw = git("status", "--porcelain", "-z", "--untracked-files=all", "--renames")
    entries = iter(raw.decode("utf-8").split("\0"))
    result = []
    for entry in entries:
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        old = next(entries) if "R" in status else None
        if old and old.startswith("EPUB/") != path.startswith("EPUB/"):
            raise RuntimeError(f"跨 EPUB 边界改名：{old} → {path}")
        if path.startswith("EPUB/"):
            result.append((status.strip()[0], path[5:], old[5:] if old else None))
    return result


def prune_hold(y_pending: set[str]) -> list[str]:
    """剔除失效挂起条目（Y 侧无在途改动），其余行（含注释）原样保留。"""
    path = hold_path()
    if not os.path.exists(path):
        return []
    stale = {r for r in read_hold() if r not in y_pending}
    if not stale:
        return []
    with open(path, encoding="utf-8") as f:
        kept = [
            l
            for l in f.read().splitlines()
            if not l.strip()
            or l.startswith("#")
            or l.split("\t")[0].strip() not in stale
        ]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(kept) + "\n")
    return sorted(stale)


# ---------- HTML 文本块提取 ----------

_WS = re.compile(r"\s+")


def norm_ws(s: str) -> str:
    return _WS.sub(" ", s.replace("\xa0", " ")).strip()


class TextChunks(HTMLParser):
    """提取非空白文本块（保留原始形态，含空白与实体转换后字符）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.raw: list[str] = []
        self.lines: list[tuple[int, int]] = []

    def handle_data(self, data: str) -> None:
        if norm_ws(data):
            self.raw.append(data)
            line = self.getpos()[0]
            self.lines.append((line, line + data.count("\n")))


def text_chunks(content: bytes) -> list[str]:
    p = TextChunks()
    p.feed(content.decode("utf-8"))
    return p.raw
