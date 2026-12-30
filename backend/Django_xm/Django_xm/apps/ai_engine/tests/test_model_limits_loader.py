"""AIModel 上下文窗口上限 loader 在异步事件循环内的可调用性测试。"""

import asyncio
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "Django_xm.settings.test")
import django

django.setup()

from django.test import TransactionTestCase

from Django_xm.apps.ai_engine.apps import load_custom_model_limits
from Django_xm.apps.ai_engine.models import AIModel, AIProvider


class LoadCustomModelLimitsTests(TransactionTestCase):
    def test_loader_works_inside_running_event_loop(self):
        """FastAPI 异步上下文触发 loader 时不再抛 SynchronousOnlyOperation。"""
        provider = AIProvider.objects.create(
            provider_id="test-limits-provider",
            provider="openai",
            label="Limits Test Provider",
        )
        AIModel.objects.create(
            provider=provider,
            name="limits-test-model",
            context_window_limit=262144,
            is_enabled=True,
        )

        async def _call_in_loop():
            return load_custom_model_limits()

        result = asyncio.run(_call_in_loop())
        self.assertEqual(result.get("limits-test-model"), 262144)
