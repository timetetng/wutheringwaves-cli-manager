"""依赖方向守卫：下层包不允许反向 import 上层。

层与层的关系只写在文档里是不够的——搬代码时一次 `from ww_manager.core import ...`
就能悄悄把环建起来。这里用 ast 静态扫一遍 imports，比引入 import-linter 更省事。

`if TYPE_CHECKING:` 里的导入放行：那是类型标注用的，不进运行时依赖图。
"""

import ast
import pathlib
import unittest

SRC = pathlib.Path(__file__).resolve().parent.parent / "src"
PKG = SRC / "ww_manager"

# 包名 -> 允许出现的 ww_manager.* 前缀
RULES = {
    "base": ("ww_manager.base",),
    "ui": ("ww_manager.base", "ww_manager.ui"),
    # config.py 是游戏侧数据表的入口，纯数据、不 import 任何内部模块
    "game": ("ww_manager.base", "ww_manager.game", "ww_manager.config"),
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


def module_name(path):
    """把文件路径换算成模块名，相对导入要靠它算绝对名。"""
    rel = path.parent.relative_to(SRC).parts
    return ".".join((*rel, path.stem))


def _is_type_checking(node):
    return isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"


def imported_modules(path):
    """产出 (kind, 模块名, 相对层数)，跳过 `if TYPE_CHECKING:` 块。"""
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


def resolved(path, kind, name, level):
    if kind == "absolute":
        return name
    parts = module_name(path).split(".")[:-level]
    return ".".join([*parts, name] if name else parts)


class LayerDirectionTest(unittest.TestCase):
    def test_lower_layers_do_not_import_upwards(self):
        for package, allowed in RULES.items():
            root = PKG / package
            self.assertTrue(root.is_dir(), f"{root} 不存在，RULES 需要同步")
            for path in root.rglob("*.py"):
                for kind, name, level in imported_modules(path):
                    target = resolved(path, kind, name, level)
                    if not target.startswith("ww_manager"):
                        continue
                    self.assertTrue(
                        target.startswith(allowed),
                        f"{path.relative_to(SRC)} 禁止 import {target}：{package}/ 只允许依赖 {', '.join(allowed)}",
                    )


if __name__ == "__main__":
    unittest.main()
