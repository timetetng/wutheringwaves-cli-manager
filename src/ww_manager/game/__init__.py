"""游戏规则层：鸣潮自身的目录约定、渠道、官方索引 schema 与档位语义。

判定逻辑留在这里，用例只管「什么时候问、问到结果做什么」。本包不 import
`commands/` 与 `ui/`，规则变动只往上影响一层。

* :mod:`game.launcher` —— 启动器配置与渠道判定；
* :mod:`game.logs` —— 客户端日志的加密格式；
* :mod:`game.hashes` —— 本地文件摘要缓存。

依赖方向：只允许 ``ww_manager.base.*``、``ww_manager.game.*`` 与 ``ww_manager.config``。
"""
