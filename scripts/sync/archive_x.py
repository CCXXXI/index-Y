"""离线归档本仓全部历史 gitlink 指向的 index-X 提交，不写子模块。

uv run python scripts/sync/archive_x.py .triage/recovery/index-X.bundle
uv run python scripts/sync/archive_x.py --verify .triage/recovery/index-X.bundle
续建用新文件名，--base 指定旧归档（可补回本机已经回收的历史对象）。
"""

import os
import subprocess
import tempfile
from pathlib import Path

from lib_triage import X_REPO, git, gitx, triage_parser


def historical_pins() -> set[str]:
    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("浅检出无法枚举全部历史 pin")
    log = git(
        "log",
        "--format=",
        "--raw",
        "--no-renames",
        "--no-abbrev",
        "--full-history",
        "--root",
        "-m",
        "--all",
        "--",
        X_REPO,
    )
    pins = {
        fields[3]
        for line in log.decode().splitlines()
        if line.startswith(":") and (fields := line.split())[1] == "160000"
    }
    if not pins:
        raise ValueError("历史中未找到 index-X gitlink")
    return pins


def bare(
    repo: Path, *args: str, objects: str | None = None, data: bytes | None = None
) -> bytes:
    # 恢复库不继承本机 URL 改写、额外推送目标或对象库。
    env = dict(
        os.environ,
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_COUNT="0",
    )
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_OBJECT_DIRECTORY",
        "GIT_CONFIG_PARAMETERS",
        "GIT_COMMON_DIR",
    ):
        env.pop(name, None)
    if objects:
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = objects
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        input=data,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", "replace")[-1000:])
    return result.stdout


def register(repo: Path, pins: set[str], objects: str | None = None) -> None:
    refs = "".join(f"create refs/heads/pins/{p} {p}\n" for p in sorted(pins))
    bare(repo, "update-ref", "--stdin", objects=objects, data=refs.encode())


def check_objects(repo: Path, pins: set[str]) -> None:
    """核验完整对象图与每个 pin 实际消费的 EPUB 子树。"""
    bare(repo, "fsck", "--full", "--no-reflogs", "--no-dangling")
    paths = "".join(f"{p}:EPUB\n" for p in pins)
    types = bare(
        repo, "cat-file", "--batch-check=%(objecttype)", data=paths.encode()
    ).splitlines()
    if types != [b"tree"] * len(pins):
        raise ValueError("归档中有 pin 缺少 EPUB 树")


def restore_bundle(repo: Path, bundle: Path, pins: set[str]) -> None:
    """只在空仓库还原所需引用，不借用本机 X 对象。"""
    bare(repo, "bundle", "verify", str(bundle))
    heads = bare(repo, "bundle", "unbundle", str(bundle)).decode().splitlines()
    if missing := {f"{p} refs/heads/pins/{p}" for p in pins} - set(heads):
        raise ValueError(f"归档缺少 pin 引用：{sorted(missing)}")
    register(repo, pins)
    check_objects(repo, pins)


def verify(bundle: Path, pins: set[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        bare(repo, "init", "--bare", "-q")
        restore_bundle(repo, bundle, pins)


def x_objects() -> str:
    return (
        gitx("rev-parse", "--path-format=absolute", "--git-path", "objects")
        .decode()
        .strip()
    )


def create(bundle: Path, pins: set[str], base: Path | None) -> None:
    if bundle.exists():
        raise FileExistsError(f"拒绝覆盖已有归档：{bundle}")
    objects = x_objects()
    bundle.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=bundle.parent) as tmp:
        repo = Path(tmp)
        bare(repo, "init", "--bare", "-q")
        if base:
            bare(repo, "bundle", "unbundle", str(base.resolve()))
        register(repo, pins, objects)
        staged = repo / "pins.bundle"
        bare(repo, "bundle", "create", str(staged), "--branches", objects=objects)
        verify(staged, pins)
        os.link(staged, bundle)  # 同文件系统原子发布，目标已存在则失败


def main() -> None:
    parser = triage_parser(__doc__)
    parser.add_argument("bundle", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true", help="只在空仓库还原核验")
    mode.add_argument("--base", type=Path, help="提供历史对象的旧归档")
    args = parser.parse_args()
    bundle = args.bundle.resolve()
    try:
        pins = historical_pins()
        if args.verify:
            verify(bundle, pins)
        else:
            create(bundle, pins, args.base)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    print(f"独立恢复通过：{len(pins)} 个历史 pin，{bundle}")


if __name__ == "__main__":
    main()
