"""依赖方向守卫：下层包不允许反向 import 上层。

层与层的关系只写在文档里是不够的——搬代码时一次 from ww_manager.core import ...
就能悄悄把环建起来。这里用 ast 静态扫一遍 imports，比引入 import-linter 更省事。

五层 + 三个装配点：

    base   ←  ui / game / incremental  ←  commands  ←  core / cli / serve

core.py、cli.py 与 serve.py 是装配点，可以往下用任何东西；反过来谁都不许 import 它们。
config.py 是纯数据表，不 import 任何内部模块。

if TYPE_CHECKING: 里的导入放行：那是类型标注用的，不进运行时依赖图。
"""

import ast
import pathlib
import tempfile
import unittest

SRC = pathlib.Path(__file__).resolve().parent.parent / "src"
PKG = SRC / "ww_manager"

# 包名 -> 允许出现的 ww_manager.* 前缀
RULES = {
    "base": ("ww_manager.base",),
    "ui": ("ww_manager.base", "ww_manager.ui"),
    # config.py 是游戏侧数据表的入口，纯数据、不 import 任何内部模块
    "game": ("ww_manager.base", "ww_manager.game", "ww_manager.config"),
    # 增量子系统：协议 → 补丁器 → 引擎，内部自己一层，对外只用包入口
    "incremental": ("ww_manager.base", "ww_manager.ui", "ww_manager.incremental"),
    # 用例层可以往下用，但不能反过来被下层 import
    "commands": (
        "ww_manager.base",
        "ww_manager.game",
        "ww_manager.ui",
        "ww_manager.config",
        "ww_manager.incremental",
        "ww_manager.commands",
    ),
}

# 顶层模块：config 是纯数据，不许依赖内部模块；core / cli / serve 是装配点，不设上限。
TOP_LEVEL_RULES = {
    "config": (),
}

# 只有这些文件可以 import 装配点自己。
COMPOSITION_ROOTS = {"core", "cli", "serve"}


def module_name(path, src):
    """把文件路径换算成模块名，相对导入要靠它算绝对名。"""
    rel = path.parent.relative_to(src).parts
    return ".".join((*rel, path.stem))


def _is_type_checking(node):
    return isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"


def imported_modules(path):
    """产出 (kind, 模块名, 相对层数)，跳过 if TYPE_CHECKING: 块。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if not _is_type_checking(n)]
    for node in ast.walk(ast.Module(body=nodes, type_ignores=[])):
        if isinstance(node, ast.ImportFrom):
            if node.level:  # 相对导入按所在包绝对化
                yield "relative", node.module or "", node.level
            elif node.module:
                yield "absolute", node.module, 0
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield "absolute", alias.name, 0


def resolved(path, kind, name, level, src):
    if kind == "absolute":
        return name
    parts = module_name(path, src).split(".")[:-level]
    return ".".join([*parts, name] if name else parts)


def ww_imports(path, src):
    """文件里出现的所有 ww_manager.* 目标（已绝对化）。"""
    for kind, name, level in imported_modules(path):
        target = resolved(path, kind, name, level, src)
        if target.startswith("ww_manager"):
            yield target


def package_violations(root, allowed, src):
    """root 下每个 .py 里超出 allowed 前缀的 import，返回 (文件, 目标) 列表。"""
    bad = []
    for path in sorted(root.rglob("*.py")):
        for target in ww_imports(path, src):
            if not target.startswith(allowed):
                bad.append((path.relative_to(src).as_posix(), target))
    return bad


def composition_violations(pkg, src):
    """包内除装配点自身外，谁 import 了 core / cli / serve。"""
    bad = []
    for path in sorted(pkg.rglob("*.py")):
        if path.stem in COMPOSITION_ROOTS and path.parent == pkg:
            continue
        for target in ww_imports(path, src):
            head = target.split(".")[1] if "." in target else ""
            if head in COMPOSITION_ROOTS:
                bad.append((path.relative_to(src).as_posix(), target))
    return bad


class LayerDirectionTest(unittest.TestCase):
    def test_lower_layers_do_not_import_upwards(self):
        for package, allowed in RULES.items():
            root = PKG / package
            self.assertTrue(root.is_dir(), f"{root} 不存在，RULES 需要同步")
            self.assertEqual(
                package_violations(root, allowed, SRC),
                [],
                f"{package}/ 只允许依赖 {', '.join(allowed)}",
            )

    def test_top_level_modules_follow_their_rules(self):
        for stem, allowed in TOP_LEVEL_RULES.items():
            path = PKG / f"{stem}.py"
            self.assertTrue(path.is_file(), f"{path} 不存在，TOP_LEVEL_RULES 需要同步")
            bad = [(path.name, t) for t in ww_imports(path, SRC) if not t.startswith(allowed)]
            self.assertEqual(bad, [], f"{stem}.py 只允许依赖 {allowed or '（无）'}")

    def test_composition_roots_are_not_imported(self):
        self.assertEqual(composition_violations(PKG, SRC), [], "装配点只能 import 别人，不能被 import")


class GuardItselfTest(unittest.TestCase):
    """守卫自己也要有测试：假绿比没有守卫更糟。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-layers-")
        self.addCleanup(temporary.cleanup)
        self.src = pathlib.Path(temporary.name) / "src"
        self.pkg = self.src / "ww_manager"
        (self.pkg / "base").mkdir(parents=True)

    def write(self, rel, body):
        path = self.pkg / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def test_catches_absolute_upward_import(self):
        self.write("base/bad.py", "from ww_manager.commands import sync\n")
        bad = package_violations(self.pkg / "base", ("ww_manager.base",), self.src)
        self.assertEqual(bad, [("ww_manager/base/bad.py", "ww_manager.commands")])

    def test_catches_relative_upward_import(self):
        self.write("base/bad.py", "from ..core import WGameManager\n")
        bad = package_violations(self.pkg / "base", ("ww_manager.base",), self.src)
        self.assertEqual(bad, [("ww_manager/base/bad.py", "ww_manager.core")])

    def test_type_checking_imports_are_allowed(self):
        self.write(
            "base/bad.py",
            "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from ww_manager.core import WGameManager\n",
        )
        self.assertEqual(package_violations(self.pkg / "base", ("ww_manager.base",), self.src), [])

    def test_allowed_import_passes(self):
        self.write("base/ok.py", "from ww_manager.base.errors import WWError\n")
        self.assertEqual(package_violations(self.pkg / "base", ("ww_manager.base",), self.src), [])

    def test_catches_import_of_composition_root(self):
        self.write("ui/bad.py", "from ww_manager.core import WGameManager\n")
        self.assertEqual(composition_violations(self.pkg, self.src), [("ww_manager/ui/bad.py", "ww_manager.core")])


if __name__ == "__main__":
    unittest.main()
