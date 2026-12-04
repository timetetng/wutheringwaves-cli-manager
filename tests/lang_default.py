"""测试默认界面语言：断言中文文案的用例不随用户配置变成英文。"""

from unittest.mock import patch

from ww_manager.base import settings
from ww_manager.base.i18n import set_language


def pin_chinese() -> None:
    """把界面语言固定为中文。

    cli 每次启动都按设置取语言，所以既固定设置层，也固定当前取值。
    """
    original = settings.get
    patch.object(settings, "get", side_effect=lambda key, *a: "zh" if key == "lang" else original(key, *a)).start()
    set_language("zh")


pin_chinese()
