"""前置校验：确认 Y 树与当前 X 同步（Y == x2y(X)）。

分流前必须跑。Y 滞后会让「两侧不一致」「仅 X 改动」桶系统性失真。
用法: uv run python scripts/sync/check_y_freshness.py
退出码 0 = 新鲜；1 = 存在滞后文件（需 uv run python scripts/sync/x2y.py 后重新分流）。
"""

import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

import x2y
from lib_triage import (
    CatFile,
    assert_rules_visible,
    assert_x_clean,
    check_rendered_tree,
    ensure_x,
    freshness_errors,
    git,
    pin_sha,
    rendered_blobs,
    repo_root,
    triage_parser,
)


@contextmanager
def head_render():
    """用 HEAD 规则独立渲染已核验的 X。供提交级自检和纯上游提交共用。"""
    with tempfile.TemporaryDirectory(prefix="index-y-render-") as tmp:
        root = Path(tmp)
        rules = root / "rules"
        rules.mkdir()
        raw = git("ls-tree", "-r", "-z", "HEAD", "--", "rules")
        with closing(CatFile()) as blobs:
            for entry in raw.decode().split("\0"):
                if not entry:
                    continue
                meta, path = entry.split("\t", 1)
                mode, kind, sha = meta.split()
                if kind != "blob" or mode not in ("100644", "100755"):
                    raise RuntimeError(f"规则不是普通文件：{path}")
                if Path(path).parent == Path("rules"):
                    (root / path).write_bytes(blobs.read(sha))
        x2y.render(rules, root / "EPUB")
        yield root / "EPUB"


def check(committed: bool = False) -> int:
    ensure_x()  # submodule init + override stub（幂等）
    assert_x_clean(pin_sha() if committed else None)
    root = repo_root()
    if committed:
        with head_render() as epub:
            check_rendered_tree("HEAD", pin_sha(), rendered_blobs(epub), [])
    else:
        assert_rules_visible()
        stale = freshness_errors(root, x2y.fixed)
        if stale:
            print(f"Y 滞后: {len(stale)} 个文件与 x2y(X) 不一致")
            for rel, why in stale[:20]:
                print(f"  {why}: {rel}")
            if len(stale) > 20:
                print(f"  ... 共 {len(stale)} 个")
            print("请先运行: uv run python scripts/sync/x2y.py")
            return 1
    print("Y 与当前 X 同步 ✓")
    return 0


def main() -> int:
    parser = triage_parser(__doc__)
    parser.add_argument(
        "--committed",
        action="store_true",
        help="仅用 HEAD 的规则和固定 X 核验已提交的 EPUB 树",
    )
    return check(parser.parse_args().committed)


if __name__ == "__main__":
    sys.exit(main())
