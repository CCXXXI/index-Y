import shutil
from collections.abc import Callable
from functools import cache
from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def copy_repo(tmp_path_factory: pytest.TempPathFactory):
    """每种仓库在每个 worker 内只建一次；用例独占工作树、Git 元数据和同级原文。"""

    @cache
    def template(build: Callable[[Path], Path]) -> Path:
        return build(tmp_path_factory.mktemp("template"))

    def copy(build: Callable[[Path], Path], tmp_path: Path) -> Path:
        root = template(build)
        shutil.copytree(root.parent, tmp_path, dirs_exist_ok=True)
        return tmp_path / root.name

    return copy
