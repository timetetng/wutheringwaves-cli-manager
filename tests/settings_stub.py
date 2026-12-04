"""测试用的设置替身：把 settings.get 换成给定取值加当前取值的查表。"""

from unittest.mock import patch

from ww_manager.base import settings


def stub_settings(**values):
    """返回可 start 的 patch 上下文，未指定的键沿用调用时的 settings.get。

    values 的键是 settings.OPTIONS 里的键名。
    """
    fallback = settings.get
    return patch.object(settings, "get", side_effect=lambda key: values[key] if key in values else fallback(key))
