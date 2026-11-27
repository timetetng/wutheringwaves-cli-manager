"""用例层：一边对应一个用户会做的事（切换服务器、同步、装档位……）。

规则在 `game/`，外设在 `base/`，屏幕上怎么显示在 `ui/`；这里负责把它们串成一个动作，
包括什么时候问网络、出错怎么回滚、需要用户确认什么。

现阶段以 mixin 形式挂在 `core.WGameManager` 上（`core.py` 正在淡出）：

* :mod:`commands.checkout` —— `ww checkout`：服务器切换与差异缓存。

依赖方向：可以 import `game/`、`base/`、`ui/`、`incremental/` 与 `config`，
但不得被它们反向 import。
"""
