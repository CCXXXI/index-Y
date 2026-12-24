"""以当前时间创建并推送 v20260826T1008 格式的 tag，触发 release workflow。

守卫：HEAD 必须已推送（== 本次取到的远端 refs/heads/main），且距上个 tag 有新 commits。
"""

import argparse
import subprocess
import sys
from datetime import datetime
from time import strftime, strptime

TAG_FORMAT = "v%Y%m%dT%H%M"


def release_tag(name: str) -> bool:
    try:
        return strftime(TAG_FORMAT, strptime(name, TAG_FORMAT)) == name
    except ValueError:
        return False


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def published_tags() -> dict[str, str]:
    """远端轻量标签取目标，附注标签优先取解引用后的提交，不依赖本地标签。"""
    targets = {}
    peeled = {}
    for line in git("ls-remote", "--tags", "origin", "refs/tags/v*").splitlines():
        oid, ref = line.split("\t")
        name = ref.removeprefix("refs/tags/").removesuffix("^{}")
        if release_tag(name):
            table = peeled if ref.endswith("^{}") else targets
            table[name] = oid
    return targets | peeled


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    git("fetch", "-q", "--no-tags", "origin", "refs/heads/main")
    head = git("rev-parse", "HEAD")
    if head != git("rev-parse", "FETCH_HEAD"):
        sys.exit("error: HEAD 与远端 main 不一致（未 push 或远端已更新）")
    published = published_tags()
    for name, target in published.items():
        if target == head:
            sys.exit(f"error: 距上个 tag {name} 没有新 commits")
    tags = [t for t in git("tag", "--points-at", head).splitlines() if release_tag(t)]
    if len(tags) > 1:
        sys.exit(f"error: HEAD 对应多个发布标签，无法确定重试目标：{tags}")
    tag = tags[0] if tags else datetime.now().astimezone().strftime(TAG_FORMAT)
    if tag in published:
        sys.exit(f"error: 远端标签 {tag} 已指向其他提交")
    if not tags:
        git("tag", "-a", tag, "-m", "", head)
    git("push", "--no-follow-tags", "origin", f"refs/tags/{tag}")
    if published_tags().get(tag) != head:
        sys.exit(f"error: 推送后无法确认远端 {tag} 指向 HEAD，请核对后再试")
    print(tag)


if __name__ == "__main__":
    main()
