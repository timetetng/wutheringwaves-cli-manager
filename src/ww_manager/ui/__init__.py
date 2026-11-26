"""终端表现层：进度条、菜单、统计文案。

这一层只决定「屏幕上长什么样」，不做任何判断——没有档位逻辑、不读清单、不选文件。
所以它可以被 `base/` 之外的所有层导入，而自己只依赖 `base/` 和第三方渲染库。

* :mod:`ui.menu` —— prompt_toolkit 单选菜单组件；
* :mod:`ui.progress` —— apply 阶段进度条与分组子任务；
* :mod:`ui.report` —— 一次 apply 结束后的统计文案。

依赖方向：只允许 ``ww_manager.base.*``、``ww_manager.ui.*``、标准库与第三方库。
"""
