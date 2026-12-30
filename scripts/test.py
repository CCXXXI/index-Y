"""运行全量 pytest；Windows 有可用的 WSL 时并行分流实测明显更快的用例。"""

import argparse
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WSL = ["wsl.exe", "--cd", str(ROOT), "--shell-type", "login"]


def wsl_ready() -> bool:
    if sys.platform != "win32" or not shutil.which("wsl.exe"):
        return False
    probe = subprocess.run(
        [*WSL, "sh", "-c", "command -v uv && command -v git"],
        cwd=ROOT,
        check=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return probe.returncode == 0


def run_group(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(cmd, cwd=ROOT, check=False, stdout=subprocess.PIPE)


def main() -> int:
    native = [sys.executable, "-m", "pytest"]
    if not wsl_ready():
        print("当前平台运行全量 pytest", flush=True)
        return subprocess.run(native, cwd=ROOT, check=False).returncode

    print("并行运行：WSL (wsl_fast) + Windows (其余用例)", flush=True)
    # 共用工作树，不共用虚拟环境和 pytest 缓存。
    linux = [*WSL, "uv", "run", "--isolated", "--locked", "pytest"]
    commands = {
        "WSL": [*linux, "-m", "wsl_fast", "-o", "cache_dir=.triage/pytest-wsl"],
        "Windows": [*native, "-m", "not wsl_fast"],
    }
    status = 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {pool.submit(run_group, cmd): name for name, cmd in commands.items()}
        for job in as_completed(jobs):
            result = job.result()
            print(f"\n=== {jobs[job]} (exit {result.returncode}) ===", flush=True)
            sys.stdout.buffer.write(result.stdout)
            sys.stdout.flush()
            status = status or result.returncode
    return status


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    raise SystemExit(main())
