"""`base/errors.py` 的异常层级与 `as_context` 的类别保持行为。

这类测试守的是「调用方靠类别分辨失败性质」这个契约：一旦 `as_context` 把子类降级成
`WWError`，`except NetworkError` 与重试逻辑都会静默失效，而单元测试若只断言「抛了
WWError」是看不出来的。
"""

import unittest

from ww_manager.base.errors import (
    ConfigError,
    DiskSpaceError,
    DownloadSpaceError,
    IncrementalError,
    NetworkError,
    WWError,
    as_context,
)


class TypedSpaceError(WWError):
    """假想中的「带数值」异常：证明 `as_context` 不依赖单参构造器。

    放在模块级是刻意的——枚举子类的用例必须连它一起覆盖，不能靠它在别的测试方法里
    「碰巧还没注册」才通过（unittest 按方法名排序，那种通过顺序是脆的）。
    """

    def __init__(self, required, available):
        super().__init__(f"需要 {required}，可用 {available}")
        self.required = required
        self.available = available


def all_subclasses(cls):
    for sub in cls.__subclasses__():
        yield sub
        yield from all_subclasses(sub)


def bare_instance(cls):
    """不经 `__init__` 造一个实例：枚举用例不该要求每个子类都能单参构造。"""
    instance = cls.__new__(cls)
    instance.args = ()
    return instance


class AsContextTests(unittest.TestCase):
    def test_keeps_subclass_and_replaces_message(self):
        error = NetworkError("connection reset by peer")
        wrapped = as_context(error, "下载分包失败: connection reset by peer")
        self.assertIsInstance(wrapped, NetworkError)
        self.assertEqual(str(wrapped), "下载分包失败: connection reset by peer")

    def test_every_declared_subclass_survives(self):
        """枚举子类逐个验证，防止新加的子类构造器与 `as_context` 不兼容。

        旧实现写的是 `type(error)(message)`，子类一旦需要额外参数就会在运行期
        抛 `TypeError`，而 mypy 看不出来。这里用 `bare_instance` 构造，所以
        「子类需要额外参数」不会让用例本身报错。
        """
        subclasses = list(all_subclasses(WWError))
        self.assertGreaterEqual(len(subclasses), 5, "子类数量异常，检查枚举是否失效")
        for sub in subclasses:
            with self.subTest(error=sub.__name__):
                wrapped = as_context(bare_instance(sub), f"{sub.__name__}: 原因")
                self.assertIs(type(wrapped), sub)
                self.assertEqual(wrapped.args, (f"{sub.__name__}: 原因",))

    def test_subclass_with_required_constructor_args_is_supported(self):
        wrapped = as_context(TypedSpaceError(10, 3), "解压空间不足")
        self.assertIs(type(wrapped), TypedSpaceError)
        self.assertEqual(str(wrapped), "解压空间不足")

    def test_subclass_fields_survive_the_rebuild(self):
        """换消息不能把字段丢掉：下游可能读 `e.required` 给用户算「还要腾多少」。"""
        wrapped = as_context(TypedSpaceError(10, 3), "解压空间不足")
        self.assertEqual(vars(wrapped), {"required": 10, "available": 3})

    def test_plain_exception_becomes_ww_error(self):
        wrapped = as_context(ValueError("boom"), "解析失败: boom")
        self.assertIs(type(wrapped), WWError)
        self.assertEqual(str(wrapped), "解析失败: boom")

    def test_download_space_error_is_catchable_as_disk_space(self):
        with self.assertRaises(DiskSpaceError):
            raise DownloadSpaceError("需要 5 GiB，可用 1 GiB")

    def test_each_subclass_is_distinct(self):
        classes = [ConfigError, IncrementalError, NetworkError, DiskSpaceError]
        self.assertEqual(len({id(cls) for cls in classes}), len(classes))
        self.assertIn(DownloadSpaceError, list(all_subclasses(DiskSpaceError)))


if __name__ == "__main__":
    unittest.main()
