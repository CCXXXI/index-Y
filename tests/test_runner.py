"""全量测试入口：探测失败回到整套原生测试，开始分流后不掩盖任一侧的失败。"""

import subprocess
import sys
from importlib import import_module
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    return import_module("scripts.test")


@pytest.mark.parametrize(
    "platform,installed,probe",
    [("linux", True, None), ("win32", False, None), ("win32", True, 1)],
)
def test_native_suite_is_unfiltered(runner, monkeypatch, platform, installed, probe):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(
        runner.shutil, "which", lambda name: name if installed else None
    )
    calls = []

    def run(cmd, *, cwd, **kwargs):
        assert cwd == ROOT
        calls.append(cmd)
        if cmd[0] == "wsl.exe":
            assert probe is not None and "pytest" not in cmd
            return subprocess.CompletedProcess(cmd, probe)
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(subprocess, "run", run)
    assert runner.main() == 1
    assert len(calls) == 1 + (probe is not None)
    assert calls[-1] == [sys.executable, "-m", "pytest"]


@pytest.mark.parametrize("native,wsl", [(0, 0), (1, 0), (0, 2), (0, 5)])
def test_split_runs_both_sides_and_propagates_errors(
    runner, monkeypatch, capsys, native, wsl
):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(runner.shutil, "which", lambda name: name)
    calls = []

    def run(cmd, *, cwd, **kwargs):
        assert cwd == ROOT
        if "pytest" not in cmd:
            assert cmd[0] == "wsl.exe"
            return subprocess.CompletedProcess(cmd, 0)
        calls.append(cmd)
        if cmd[0] == "wsl.exe":
            assert "--isolated" in cmd and "--locked" in cmd
            assert cmd[cmd.index("-m") + 1] == "wsl_fast"
            return subprocess.CompletedProcess(cmd, wsl, b"linux result\n")
        assert cmd == [sys.executable, "-m", "pytest", "-m", "not wsl_fast"]
        return subprocess.CompletedProcess(cmd, native, b"native result\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert runner.main() == (native or wsl)
    assert sorted(c[0] for c in calls) == sorted([sys.executable, "wsl.exe"])
    out = capsys.readouterr().out
    assert "linux result" in out and "native result" in out
