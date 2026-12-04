"""i18n 文案表与源码 t() 调用的一致性守卫。"""

import ast
import unittest
from pathlib import Path
from string import Formatter

from ww_manager.base.i18n import (
    MESSAGES,
    en_checkout,
    en_cli,
    en_commands,
    en_engine,
    en_ui,
    get_language,
    set_language,
    t,
)

SRC = Path(__file__).resolve().parents[1] / "src" / "ww_manager"
EN_MODULES = (en_cli, en_commands, en_checkout, en_ui, en_engine)


def has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef" for ch in text)


def docstring_nodes(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def imports_t(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "ww_manager.base.i18n"
            and any(alias.name == "t" for alias in node.names)
        ):
            return True
    return False


def t_keys(tree: ast.AST) -> list[str]:
    keys = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "t" and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                keys.append(arg.value)
    return keys


def cjk_literals(tree: ast.AST) -> list[str]:
    skip = docstring_nodes(tree)
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in skip:
            continue
        if has_cjk(node.value):
            out.append(node.value)
    return out


def placeholders(text: str) -> set[str]:
    fields = set()
    for _, field, _, _ in Formatter().parse(text):
        if field:
            fields.add(field.split(".")[0].split("[")[0])
    return fields


def dynamic_keys() -> set[str]:
    """t() 的取键来自数据表时，这些键需单独登记。"""
    from ww_manager.base.settings import OPTIONS
    from ww_manager.commands.clean import CATEGORY_LABELS
    from ww_manager.commands.interactive import _CACHE_MODE_COPY
    from ww_manager.config import SERVER_NAMES
    from ww_manager.game.tiers import TIER_NAMES, TIER_STATE_LABELS
    from ww_manager.ui.config import _SOURCES

    keys = {option.description for option in OPTIONS}
    keys.update(_SOURCES.values())
    keys.update(TIER_NAMES.values())
    keys.update(TIER_STATE_LABELS.values())
    keys.update(SERVER_NAMES.values())
    for label, description in CATEGORY_LABELS.values():
        keys.update((label, description))
    for label, description in _CACHE_MODE_COPY.values():
        keys.update((label, description))
    return keys


class MessageTableTest(unittest.TestCase):
    def test_t_keys_translated(self):
        missing = []
        for path in SRC.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for key in t_keys(tree):
                if key not in MESSAGES:
                    missing.append((str(path.relative_to(SRC)), key))
        self.assertEqual(missing, [], "以下 t() 文案缺少英文翻译")

    def test_no_orphan_messages(self):
        used = set()
        for path in SRC.rglob("*.py"):
            used.update(t_keys(ast.parse(path.read_text(encoding="utf-8"))))
        used |= dynamic_keys()
        orphans = sorted(set(MESSAGES) - used)
        self.assertEqual(orphans, [], "英文表中存在源码未使用的条目")

    def test_placeholders_match(self):
        bad = [
            (key, placeholders(key), placeholders(value))
            for key, value in MESSAGES.items()
            if placeholders(key) != placeholders(value)
        ]
        self.assertEqual(bad, [], "译文与原文的占位符不一致")

    def test_no_duplicate_keys(self):
        seen: dict[str, str] = {}
        for module in EN_MODULES:
            for key, value in module.MESSAGES.items():
                if key in seen and seen[key] != value:
                    self.fail(f"重复条目且译文不一致: {key}")
                seen[key] = value

    def test_converted_modules_have_no_bare_literals(self):
        offenders = []
        for path in SRC.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            if not imports_t(tree):
                continue
            for literal in cjk_literals(tree):
                if literal not in MESSAGES:
                    offenders.append((str(path.relative_to(SRC)), literal))
        self.assertEqual(offenders, [], "已接入 t() 的模块里存在未登记的文案")


class TranslateTest(unittest.TestCase):
    def tearDown(self):
        set_language("zh")

    def test_chinese_returns_source(self):
        set_language("zh")
        self.assertEqual(t("下载完成：{name}", name="x"), "下载完成：x")

    def test_english_lookup(self):
        set_language("en")
        self.assertEqual(get_language(), "en")
        self.assertEqual(t("占位键不参与翻译"), "占位键不参与翻译")

    def test_unknown_language_falls_back_to_zh(self):
        set_language("fr")
        self.assertEqual(get_language(), "zh")

    def test_placeholder_mismatch_falls_back_to_source(self):
        set_language("en")
        MESSAGES["测试 {a}"] = "needs {b}"
        try:
            self.assertEqual(t("测试 {a}", a=1), "测试 1")
        finally:
            del MESSAGES["测试 {a}"]


if __name__ == "__main__":
    unittest.main()
