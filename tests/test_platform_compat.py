"""跨平台兼容守卫：静态扫描 src 里可能在 Windows 上出错的写法。

检查四类问题：
- 直接访问只在 POSIX 提供的 os 属性（应通过 getattr 回退）；
- 文本模式打开或读写文件时没显式指定 encoding；
- subprocess 使用 text=True 时没显式指定 encoding；
- os.open 没带二进制标志（Windows 文本模式会改写字节）。
"""

import ast
import pathlib
import unittest

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "ww_manager"

# Windows 没有或语义不同的 POSIX 专用 os 属性。
POSIX_ONLY_ATTRS = frozenset(
    {
        "pread",
        "pwrite",
        "preadv",
        "pwritev",
        "fork",
        "forkpty",
        "getuid",
        "geteuid",
        "setuid",
        "seteuid",
        "getgid",
        "getegid",
        "setgid",
        "setegid",
        "getgroups",
        "setgroups",
        "setsid",
        "getpgrp",
        "setpgrp",
        "getpgid",
        "setpgid",
        "killpg",
        "waitpid",
        "statvfs",
        "fstatvfs",
        "pathconf",
        "fpathconf",
        "uname",
        "getloadavg",
        "sched_getaffinity",
        "sched_setaffinity",
        "initgroups",
        "tcgetpgrp",
        "tcsetpgrp",
    }
)

SUBPROCESS_TEXT_FUNCS = frozenset({"run", "Popen", "call", "check_call", "check_output"})
TEXT_OPEN_FUNCS = frozenset({"open", "NamedTemporaryFile"})


def _parsed_files():
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        yield path, source, ast.parse(source)


def _keyword(call: ast.Call, name: str):
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


def _is_true(node) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _binary_mode(node):
    """模式表达式是否确定为二进制；无法静态确定时返回 None。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return "b" in node.value
    if isinstance(node, ast.IfExp):
        left = _binary_mode(node.body)
        right = _binary_mode(node.orelse)
        if left is None or right is None:
            return None
        return left and right
    return None


class PlatformCompatTests(unittest.TestCase):
    def test_no_direct_posix_only_os_attributes(self):
        problems = []
        for path, _source, tree in _parsed_files():
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "os"
                    and node.attr in POSIX_ONLY_ATTRS
                ):
                    problems.append(f"{path.name}:{node.lineno} os.{node.attr}")
        self.assertEqual(problems, [])

    def test_text_file_operations_have_encoding(self):
        problems = []
        for path, _source, tree in _parsed_files():
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if isinstance(func, ast.Name):
                    name = func.id
                    is_method = False
                elif isinstance(func, ast.Attribute):
                    name = func.attr
                    is_method = True
                else:
                    continue
                if name not in TEXT_OPEN_FUNCS:
                    continue
                mode = _keyword(node, "mode")
                if mode is None and is_method:
                    if name == "open" and node.args:
                        mode = node.args[0]
                elif mode is None and not is_method:
                    if name == "open":
                        mode = node.args[1] if len(node.args) > 1 else ast.Constant(value="r")
                    elif name == "NamedTemporaryFile":
                        mode = node.args[0] if node.args else None
                if mode is None:
                    continue
                if _binary_mode(mode) is False and _keyword(node, "encoding") is None:
                    problems.append(f"{path.name}:{node.lineno} {name} 文本模式缺少 encoding")
        self.assertEqual(problems, [])

    def test_text_subprocess_has_encoding(self):
        problems = []
        for path, _source, tree in _parsed_files():
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                    continue
                module = node.func.value
                if not (
                    isinstance(module, ast.Name)
                    and module.id == "subprocess"
                    and node.func.attr in SUBPROCESS_TEXT_FUNCS
                ):
                    continue
                text = _keyword(node, "text")
                universal = _keyword(node, "universal_newlines")
                uses_text = (text is not None and _is_true(text)) or (universal is not None and _is_true(universal))
                if uses_text and _keyword(node, "encoding") is None:
                    problems.append(f"{path.name}:{node.lineno} subprocess.{node.func.attr} 缺少 encoding")
        self.assertEqual(problems, [])

    def test_os_open_uses_binary_flags(self):
        problems = []
        for path, source, tree in _parsed_files():
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "os"
                    and node.func.attr == "open"
                ):
                    continue
                flags = node.args[1] if len(node.args) > 1 else _keyword(node, "flags")
                if flags is None:
                    problems.append(f"{path.name}:{node.lineno} os.open 缺少 flags")
                    continue
                snippet = ast.unparse(flags)
                if "O_BINARY" not in snippet and not ("_OPEN_FLAGS" in snippet and "O_BINARY" in source):
                    problems.append(f"{path.name}:{node.lineno} os.open flags 未含二进制模式: {snippet}")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
