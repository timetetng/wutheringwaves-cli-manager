"""国际服缓存策略：配置项声明与决策分支。"""

import unittest

from ww_manager.base import settings
from ww_manager.commands.checkout.policy import CACHE_MODES, DEFAULT_CACHE_MODE, resolve_cache_mode


class CacheModeConfigTests(unittest.TestCase):
    def test_option_defaults_to_full_and_shares_the_mode_list(self):
        option = settings.option("checkout.cache_mode")
        self.assertEqual(option.kind, settings.ENUM)
        self.assertEqual(option.default, "full")
        self.assertEqual(option.choices, CACHE_MODES)
        self.assertEqual(DEFAULT_CACHE_MODE, "full")


class ResolveCacheModeTests(unittest.TestCase):
    def resolve(self, *, current="cn", target="global", explicit=None, configured=None, interactive=True, ask=None):
        return resolve_cache_mode(
            current=current,
            target=target,
            explicit=explicit,
            configured=configured,
            interactive=interactive,
            ask=ask or (lambda: None),
        )

    def test_explicit_mode_wins_and_is_not_saved(self):
        decision = self.resolve(explicit="patch", configured="full")
        self.assertEqual(decision.mode, "patch")
        self.assertFalse(decision.save)

    def test_configured_mode_is_used_without_asking(self):
        def ask():
            raise AssertionError("配置显式取值时不应询问")

        decision = self.resolve(configured="auto", ask=ask)
        self.assertEqual(decision.mode, "auto")
        self.assertFalse(decision.save)

    def test_non_global_switch_uses_default_without_asking(self):
        decision = self.resolve(current="cn", target="bilibili", ask=lambda: "patch")
        self.assertEqual(decision.mode, "full")
        self.assertFalse(decision.save)

    def test_non_interactive_global_switch_uses_default(self):
        decision = self.resolve(interactive=False, ask=lambda: "patch")
        self.assertEqual(decision.mode, "full")
        self.assertFalse(decision.save)

    def test_interactive_global_switch_asks_and_marks_save(self):
        decision = self.resolve(ask=lambda: "patch")
        self.assertEqual(decision.mode, "patch")
        self.assertTrue(decision.save)

    def test_cancelled_question_returns_none(self):
        decision = self.resolve(ask=lambda: None)
        self.assertIsNone(decision.mode)
        self.assertFalse(decision.save)


if __name__ == "__main__":
    unittest.main()
