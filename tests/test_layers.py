"""依赖方向守卫：`base/` 不允许反向 import 上层。

层与层的关系只在文档里写是不够的——搬代码时一次 `from ww_manager.core import ...`
就能悄悄把环建起来。这里用 ast 静态扫一遍 imports，比引入 import-linter 更省事。
"""

import ast
import pathlib
import unittest

SRC = pathlib.Path(__file__).resolve().parent.parent / "src"
BASE = SRC / "ww_manager" / "base"


def imported_modules(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:  # 相对导入由调用方文件的位置决定，单独处理
                yield "relative", node.module or "", node.level
            elif node.module:
                yield "absolute", node.module, 0
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield "absolute", alias.name, 0


def module_name(path):
    """把文件路径换算成模块名，相对导入要靠它算绝对名。"""
    rel = path.parent.relative_to(SRC).parts
    return ".".join((*rel, path.stem))


class LayerDirectionTest(unittest.TestCase):
    def test_base_imports_nothing_above(self):
        for path in BASE.glob("*.py"):
            pkg = module_name(path)
            for kind, name, level in imported_modules(path):
                if kind == "relative":
                    parts = pkg.split(".")[:-level]
                    name = ".".join([*parts, name] if name else parts)
                if not name.startswith("ww_manager"):
                    continue
                self.assertTrue(
                    name.startswith("ww_manager.base"),
                    f"{path.relative_to(SRC)} 禁止 import {name}：base/ 是地层，只允许依赖自身",
                )


if __name__ == "__main__":
    unittest.main()
