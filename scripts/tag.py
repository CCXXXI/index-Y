"""以当前时间创建并推送 v20260826T1008 格式的 tag，触发 release workflow。

守卫：HEAD 必须已推送（== origin/main），且距上个 tag 有新 commits。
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


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    git("fetch", "-q", "origin", "main")
    head = git("rev-parse", "HEAD")
    if head != git("rev-parse", "origin/main"):
        sys.exit("error: HEAD 与 origin/main 不一致（未 push 或远端已更新）")
    tags = [t for t in git("tag", "--points-at", head).splitlines() if release_tag(t)]
    if len(tags) > 1:
        sys.exit(f"error: HEAD 对应多个发布标签，无法确定重试目标：{tags}")
    if tags:
        tag = tags[0]
        if git("ls-remote", "--tags", "origin", f"refs/tags/{tag}"):
            sys.exit(f"error: 距上个 tag {tag} 没有新 commits")
    else:
        tag = datetime.now().astimezone().strftime(TAG_FORMAT)
        git("tag", "-a", tag, "-m", "", head)
    git("push", "origin", f"refs/tags/{tag}")
    print(tag)


if __name__ == "__main__":
    main()
