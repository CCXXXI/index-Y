"""检查私有备份的历史 pin 覆盖度。默认只读，退出码 0 齐全、1 有缺口、2 出错。

在 Y 的本地 Git 配置中指定 indexy.backupRepoId（独立私有 GitHub 仓库的数字 ID）。
同步收尾推进 pin 后自动补传；单独运行须显式指定 --push。只新建缺少的
pins/<完整 SHA>，不推送 Y、上游分支或标签。
--bundle 从离线归档准备缺少的 pin；--verify 另从远端取回全部 pin 独立验证。
"""

import json
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from archive_x import (
    bare,
    check_objects,
    historical_pins,
    register,
    restore_bundle,
    x_objects,
)
from lib_triage import git, triage_parser

PREFIX = "refs/heads/pins/"
# 只使用 gh 当前账号的 HTTPS 凭据，不改全局配置，不跟随仓库重定向。
TRANSPORT = (
    "-c",
    "credential.helper=!gh auth git-credential",
    "-c",
    "http.followRedirects=false",
)


def gh(path: str) -> dict:
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", path],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"无法读取 GitHub {path}，请核对 gh 登录状态和仓库权限")
    return json.loads(result.stdout)


def destination() -> str | None:
    number = (
        git("config", "--local", "--default", "", "--get", "indexy.backupRepoId")
        .decode()
        .strip()
    )
    if not number:
        return None
    if not re.fullmatch(r"[1-9][0-9]*", number):
        raise ValueError("indexy.backupRepoId 必须是私有备份仓库的数字 ID")
    info = gh(f"repositories/{number}")
    name = info["full_name"]
    if (
        info["id"] != int(number)
        or info["private"] is not True
        or info["fork"] is not False
        or info["archived"]
        or info["disabled"]
        or name.split("/")[0] != gh("user")["login"]
    ):
        raise ValueError("目标必须是当前账号名下、ID 一致、未归档的独立私有仓库")
    if gh(f"repos/{name}/actions/permissions")["enabled"] is not False:
        raise ValueError("备份仓库须禁用 Actions，避免执行上游工作流")
    return f"https://github.com/{name}.git"


def missing_pins(repo: Path, url: str, pins: set[str]) -> set[str]:
    refs = bare(repo, *TRANSPORT, "ls-remote", "--refs", url, PREFIX + "*")
    present = set()
    for line in refs.decode().splitlines():
        oid, ref = line.split("\t")
        if ref != PREFIX + oid:
            raise ValueError(f"备份引用冲突：{ref} 指向 {oid}，拒绝覆盖")
        present.add(oid)
    missing = pins - present
    print(f"{url}：历史 pin 引用覆盖 {len(pins) - len(missing)}/{len(pins)}")
    return missing


def publish(repo: Path, url: str, missing: set[str], objects: str | None) -> None:
    if destination() != url:
        raise ValueError("备份目标已变，拒绝推送")
    refs = [PREFIX + p for p in sorted(missing)]
    # 空期望值要求引用不存在，连并发创建后的快进也不能覆盖；整批原子提交。
    bare(
        repo,
        *TRANSPORT,
        "push",
        "--atomic",
        "--no-follow-tags",
        *(f"--force-with-lease={ref}:" for ref in refs),
        url,
        *(f"{ref}:{ref}" for ref in refs),
        objects=objects,
    )


def verify_remote(url: str, pins: set[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        bare(repo, "init", "--bare", "-q")
        bare(
            repo,
            *TRANSPORT,
            "fetch",
            "--no-tags",
            "--atomic",
            url,
            f"{PREFIX}*:{PREFIX}*",
        )
        restored = (
            bare(repo, "for-each-ref", "--format=%(objectname) %(refname)", PREFIX)
            .decode()
            .splitlines()
        )
        if missing := {f"{p} {PREFIX}{p}" for p in pins} - set(restored):
            raise ValueError(f"独立恢复缺少引用：{sorted(missing)}")
        check_objects(repo, pins)
    print(f"空仓库独立恢复通过：{len(pins)} 个 pin")


def backup(
    *,
    push: bool,
    bundle: Path | None = None,
    verify: bool = False,
    skip_unconfigured: bool = False,
) -> int:
    try:
        url = destination()
        if url is None:
            if skip_unconfigured:
                print("未配置 indexy.backupRepoId，跳过 X 私有备份")
                return 0
            raise ValueError(
                "请先配置 git config --local indexy.backupRepoId <私有备份仓库数字 ID>"
            )
        pins = historical_pins()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            bare(repo, "init", "--bare", "-q")
            missing = missing_pins(repo, url, pins)
            if missing:
                print("缺少的 pin：", *sorted(missing), sep="\n")
                objects = None
                if bundle:
                    restore_bundle(repo, bundle.resolve(), missing)
                    print(f"已从 bundle 独立核验 {len(missing)} 个待补 pin")
                else:
                    objects = x_objects()
                    register(repo, missing, objects)
                if not push:
                    cmd = ["uv", "run", "python", "scripts/sync/backup_x.py", "--push"]
                    if bundle:
                        cmd.extend(["--bundle", bundle.as_posix()])
                    if verify:
                        cmd.append("--verify")
                    print("补传命令：", shlex.join(cmd))
                    return 1
                publish(repo, url, missing, objects)
                if missing_pins(repo, url, pins):
                    raise RuntimeError("推送后仍有引用缺失，请重新检查")
        if verify:
            verify_remote(url, pins)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(f"备份核验失败：{exc}", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = triage_parser(__doc__)
    parser.allow_abbrev = False
    parser.add_argument("--bundle", type=Path, help="用指定归档代替本地 X 提供缺失对象")
    parser.add_argument(
        "--push", action="store_true", help="只补传缺失的历史 pin，完成后回读远端引用"
    )
    parser.add_argument(
        "--verify", action="store_true", help="从远端完整取回并核验，需下载全部历史"
    )
    args = parser.parse_args(argv)
    return backup(push=args.push, bundle=args.bundle, verify=args.verify)


if __name__ == "__main__":
    sys.exit(main())
