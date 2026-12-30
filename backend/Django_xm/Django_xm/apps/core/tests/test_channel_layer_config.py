"""通道层生产配置守卫测试。

注意：测试环境 ``settings/test.py`` 覆盖为 InMemoryChannelLayer，
因此守卫必须直接读 ``settings/base.py`` 的模块级配置（生产实际生效的那份）。
该测试归属 apps 层（配置守卫依赖 settings 模块，common 基础层禁止依赖 apps）。
"""

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from django.test import SimpleTestCase


class ChannelLayerConfigGuardTests(SimpleTestCase):
    """配置守卫：防止回退到“加密封装 + 无兜底”的旧实现。"""

    def setUp(self):
        from Django_xm.settings import base as base_settings

        self.default_layer = base_settings.CHANNEL_LAYERS["default"]

    def test_default_backend_is_resilient(self):
        self.assertEqual(
            self.default_layer["BACKEND"],
            "Django_xm.common.channels_layer.ResilientRedisChannelLayer",
        )

    def test_symmetric_encryption_keys_removed(self):
        """对称加密会把跨进程 SECRET_KEY 漂移放大成连接崩溃，禁止再启用。"""
        self.assertNotIn("symmetric_encryption_keys", self.default_layer["CONFIG"])
