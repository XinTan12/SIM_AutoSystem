from __future__ import annotations

import sys
import tempfile
import uuid
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_TEMP_ROOT = PROJECT_ROOT / ".codex_tmp_pyc"

# 和正式入口一样，赶在测试模块导入 PyQt5 之前先加载系统的 C++ 运行库，同一进程里才能再导入 torch。
# 入口自己有没有做，由 test_gui_torch_runtime.py 在干净的子进程里查。
if str(PROJECT_ROOT) not in sys.path:  # 直接用 pytest 命令运行时，仓库根不在导入路径里
    sys.path.insert(0, str(PROJECT_ROOT))
from sim_control.cpp_runtime import preload_system_msvcp140

preload_system_msvcp140()


class WorkspaceTemporaryDirectory:
    def __init__(
        self,
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | Path | None = None,
        ignore_cleanup_errors: bool = False,
    ) -> None:
        root = WORKSPACE_TEMP_ROOT if dir is None else Path(dir)
        root.mkdir(parents=True, exist_ok=True)
        name = f"{prefix or 'tmp'}{uuid.uuid4().hex}{suffix or ''}"
        self.name = str(root / name)
        Path(self.name).mkdir(parents=True, exist_ok=False)
        self.ignore_cleanup_errors = bool(ignore_cleanup_errors)

    def __enter__(self) -> str:
        return self.name

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.cleanup()
        return False

    def cleanup(self) -> None:
        # The current Windows sandbox can create and write these files but may
        # reject unlink/rmtree from the Python process. The root is gitignored.
        return None


tempfile.TemporaryDirectory = WorkspaceTemporaryDirectory
