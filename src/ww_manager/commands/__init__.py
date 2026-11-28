"""用例层：一边对应一个用户会做的事（切换服务器、同步、装档位、增量更新……）。

规则在 `game/`，外设在 `base/`，屏幕上怎么显示在 `ui/`；这里负责把它们串成一个动作，
包括什么时候问网络、出错怎么回滚、需要用户确认什么。

* :mod:`commands.checkout` —— `ww checkout`：服务器切换、差异缓存与增量补丁。
* :mod:`commands.sync` —— `ww sync` / `ww download`：公共资源与画质档位一次对齐。
* :mod:`commands.resource` —— `ww resource`：SD/HD/UHD 档位的安装、校验、切换与移除。
* :mod:`commands.incremental` —— `ww incremental` / `ww apply` / `ww verify`：
  选新式分包计划还是老引擎，失败怎么兜。
* :mod:`commands.resource_updates` —— 新式分包计划的编排本体（下载不动游戏、
  应用支持分包断点），只被 `commands.incremental` 调用。

每个用例的首参都是协议（`CheckoutDeps` / `SyncDeps` / `ResourceDeps` / `UpdaterDeps`），
显式声明它需要管理器提供什么；`core.WGameManager` 保留同名的一行委托，
所以方法级测试接缝（`patch.object(manager, "...")`）依然有效。

依赖方向：可以 import `game/`、`base/`、`ui/`、`incremental/`、`commands/` 与 `config`，
但不得被它们反向 import。
"""
