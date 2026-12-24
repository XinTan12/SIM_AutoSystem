"""共用核心与系统专用代码之间的 import 边界测试。

作用：
    两套系统按目录管理（2026-12-03 决策）后，依赖方向只能是“系统专用 → 共用核心”。本测试静态扫描源码
    （AST，不执行 import），钉住四条边界：
        1. ``sim_control/`` 不 import ``systems``、``app``、``control_wangbo``，也不 import
           ``control_wangbo/`` 目录下用扁平名加载的历史模块（``mvsdk``、``MCUTriggerThread`` 等）；
        2. ``tests/`` 根目录的共用测试不 import 系统专用代码（``control_wangbo``、``app``、
           ``systems.microfluidics``、``systems.flm`` 及上述扁平模块）；可以用 ``systems`` 登记表、
           ``systems.startup``、``systems.launcher``；
        3. ``systems/`` 包里两套共用的模块（登记表、启动检查、启动器）同样不 import 系统专用代码；
        4. ``sim_control/``、``systems/`` 不直接 import PyTorch 和重建引擎，只经
           ``sim_reconstruction._load_backend()`` 加载（原因见 AGENTS.md「关键约束」）。
    ``importlib.import_module("...")`` 的字符串字面量也按 import 处理。

协作关系：
    上游：``unittest``、``ast``、文件系统。
    下游：无（只读源码）。

维护要点：
    - 依赖系统专用代码的测试放 ``tests/microfluidics/`` 或 ``tests/flm/``。
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONTROL_ROOT = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo"
# ``control_wangbo/main.py`` 用扁平名加载的同目录历史模块。
CONTROL_FLAT_MODULES = frozenset(path.stem for path in CONTROL_ROOT.glob("*.py"))
SYSTEM_SPECIFIC_PREFIXES = ("systems.microfluidics", "systems.flm")


def imported_modules(path: Path) -> set[str]:
    """返回文件里所有绝对 import 的模块名（相对 import 属于包内部，不计）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module)
            # ``from systems import microfluidics`` 也算 import ``systems.microfluidics``。
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            modules.add(node.args[0].value)
    return modules


def is_system_specific(module: str, *, forbid_systems_package: bool) -> bool:
    top = module.split(".")[0]
    if top in {"control_wangbo", "app"} or top in CONTROL_FLAT_MODULES:
        return True
    if forbid_systems_package and top == "systems":
        return True
    return any(module == prefix or module.startswith(prefix + ".") for prefix in SYSTEM_SPECIFIC_PREFIXES)


class PackageBoundaryTests(unittest.TestCase):
    def assert_no_system_specific_imports(self, files: list[Path], *, forbid_systems_package: bool) -> None:
        self.assertTrue(files)
        offenders = []
        for path in files:
            for module in sorted(imported_modules(path)):
                if is_system_specific(module, forbid_systems_package=forbid_systems_package):
                    offenders.append(f"{path.relative_to(PROJECT_ROOT).as_posix()}: {module}")
        self.assertEqual(offenders, [])

    def test_control_flat_modules_are_known(self):
        # 扫描依赖这份名单；目录挪走或改名时这里先失败。
        self.assertIn("main", CONTROL_FLAT_MODULES)
        self.assertIn("mvsdk", CONTROL_FLAT_MODULES)

    def test_core_does_not_import_system_specific_code(self):
        files = sorted((PROJECT_ROOT / "sim_control").rglob("*.py"))
        self.assert_no_system_specific_imports(files, forbid_systems_package=True)

    def test_shared_tests_do_not_import_system_specific_code(self):
        files = sorted((PROJECT_ROOT / "tests").glob("*.py"))
        self.assert_no_system_specific_imports(files, forbid_systems_package=False)

    def test_shared_systems_modules_do_not_import_system_specific_code(self):
        files = [PROJECT_ROOT / "systems" / name for name in ("__init__.py", "startup.py", "launcher.py")]
        self.assert_no_system_specific_imports(files, forbid_systems_package=False)

    def test_only_the_backend_loader_brings_pytorch_into_the_gui_process(self):
        engines = {
            path.stem
            for path in (PROJECT_ROOT / "reconstruction").glob("*.py")
            if any(module.split(".")[0] == "torch" for module in imported_modules(path))
        }
        self.assertIn("sim_wiener_gpu_emdapp_batchInGroup_batchBetGroup", engines)
        files = sorted(
            path for folder in ("sim_control", "systems") for path in (PROJECT_ROOT / folder).rglob("*.py")
        )
        self.assertTrue(files)
        offenders = [
            f"{path.relative_to(PROJECT_ROOT).as_posix()}: {module}"
            for path in files
            for module in sorted(imported_modules(path))
            if {"torch", *engines} & set(module.split("."))
        ]
        self.assertEqual(offenders, [])

    def test_scanner_detects_the_import_forms_it_guards(self):
        sample = (
            "import control_wangbo.main\n"
            "from systems import microfluidics\n"
            "import mvsdk\n"
            "importlib.import_module('control_wangbo.CellSorting_ui')\n"
            "from . import helpers\n"
        )
        tmp = PROJECT_ROOT / ".codex_tmp_pyc" / "boundary_sample.py"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(sample, encoding="utf-8")
        modules = imported_modules(tmp)
        self.assertTrue(
            {"control_wangbo.main", "systems.microfluidics", "mvsdk", "control_wangbo.CellSorting_ui"} <= modules
        )
        self.assertNotIn("helpers", modules)


if __name__ == "__main__":
    unittest.main()
