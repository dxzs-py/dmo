"""通用工具后台能力包装层。

给任意 BaseTool（内置 / MCP / 自定义）在工具 schema 上追加可选参数
``run_in_background: bool = False``：
- false / 缺省：同步执行原工具（行为完全不变）；
- true：通过 tool_runner 在后台线程/事件循环执行原工具并立即返回 task_id，
  完成后走统一通知/唤醒链路；审批仍由 ApprovalMiddleware 按原工具名与策略执行。

shell_exec 已原生支持 run_in_background（需要进程树/沙箱容器强杀语义），
子代理与后台管理/等待工具属于编排工具，均在豁免清单中不重复包装。
"""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field, create_model

logger = logging.getLogger(__name__)

BACKGROUND_FIELD_NAME = "run_in_background"
BACKGROUND_FIELD_DESC = (
    "是否在后台执行（默认 false 同步执行）。长耗时操作可设为 true：立即返回 task_id，"
    "完成后系统自动通知；可用 get_background_task_result / wait_for_background_task / "
    "cancel_background_task 管理。"
)

EXEMPT_TOOL_NAMES = frozenset(
    {
        "spawn_sub_agent",
        "wait_for_subagent",
        "wait_for_background_task",
        "list_background_tasks",
        "get_background_task_result",
        "cancel_background_task",
        "shell_exec",
    }
)


def _format_started_message(tool_name: str, info: dict[str, Any]) -> str:
    return (
        "后台任务已启动\n"
        f"- task_id: {info['task_id']}\n"
        f"- 工具: {tool_name}\n"
        f"- 状态: {info['status']}\n\n"
        "该工具在后台继续执行，完成后系统会自动通知你；"
        "需要立即等待结果可调用 wait_for_background_task，"
        "查询状态用 get_background_task_result，取消用 cancel_background_task。"
    )


def _extend_args_schema(tool: BaseTool) -> Any | None:
    schema = getattr(tool, "args_schema", None)
    field_def = (bool, Field(default=False, description=BACKGROUND_FIELD_DESC))
    if schema is None:
        logger.debug(f"[BackgroundWrap] 工具无 args_schema，跳过后台包装: {tool.name}")
        return None
    if isinstance(schema, dict):
        properties = dict(schema.get("properties") or {})
        if BACKGROUND_FIELD_NAME in properties:
            return None
        properties[BACKGROUND_FIELD_NAME] = {
            "type": "boolean",
            "default": False,
            "description": BACKGROUND_FIELD_DESC,
        }
        return {**schema, "properties": properties}
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        if BACKGROUND_FIELD_NAME in schema.model_fields:
            return None
        try:
            return create_model(
                f"{tool.name}_BgArgs",
                __base__=schema,
                **{BACKGROUND_FIELD_NAME: field_def},
            )
        except Exception as exc:
            logger.warning(f"[BackgroundWrap] 扩展工具参数 schema 失败，跳过: {tool.name} - {exc}")
            return None
    logger.debug(f"[BackgroundWrap] 不支持的 args_schema 类型，跳过后台包装: {tool.name}")
    return None


def _strip_callbacks(config: RunnableConfig | None) -> RunnableConfig | None:
    if not config:
        return None
    cfg = dict(config)
    cfg.pop("callbacks", None)
    return cfg


class BackgroundCapableTool(BaseTool):
    """给任意内部工具追加 run_in_background 参数的后台包装工具。"""

    inner: Any

    @staticmethod
    def _extract_payload(args: tuple, kwargs: dict) -> dict[str, Any]:
        if kwargs:
            return dict(kwargs)
        if len(args) == 1 and isinstance(args[0], dict):
            return dict(args[0])
        return {}

    def _run(self, *args, config: RunnableConfig = None, **kwargs) -> Any:
        payload = self._extract_payload(args, kwargs)
        run_in_background = bool(payload.pop(BACKGROUND_FIELD_NAME, False))
        if run_in_background:
            from Django_xm.apps.background_tasks.services.tool_runner import start_tool_task

            configurable = ((config or {}).get("configurable") or {}) if config else {}
            info = start_tool_task(self.inner, payload, configurable=configurable)
            return _format_started_message(self.name, info)
        return self.inner.invoke(payload, config=_strip_callbacks(config))

    async def _arun(self, *args, config: RunnableConfig = None, **kwargs) -> Any:
        payload = self._extract_payload(args, kwargs)
        run_in_background = bool(payload.pop(BACKGROUND_FIELD_NAME, False))
        if run_in_background:
            from asgiref.sync import sync_to_async

            from Django_xm.apps.background_tasks.services.tool_runner import start_tool_task

            configurable = ((config or {}).get("configurable") or {}) if config else {}
            info = await sync_to_async(start_tool_task, thread_sensitive=False)(
                self.inner, payload, configurable=configurable
            )
            return _format_started_message(self.name, info)
        return await self.inner.ainvoke(payload, config=_strip_callbacks(config))


def wrap_background_capable_tools(tools: list) -> list:
    """对工具集逐个套 BackgroundCapableTool（幂等：已包装/豁免工具原样返回）。"""
    wrapped: list = []
    for tool in tools or []:
        try:
            if not isinstance(tool, BaseTool):
                wrapped.append(tool)
                continue
            name = getattr(tool, "name", "")
            metadata = dict(getattr(tool, "metadata", None) or {})
            if name in EXEMPT_TOOL_NAMES or metadata.get("background_capable"):
                wrapped.append(tool)
                continue
            schema = _extend_args_schema(tool)
            if schema is None:
                wrapped.append(tool)
                continue
            metadata["background_capable"] = True
            wrapper = BackgroundCapableTool(
                name=name,
                description=tool.description or name,
                args_schema=schema,
                inner=tool,
                metadata=metadata,
            )
            wrapped.append(wrapper)
        except Exception as exc:
            logger.warning(
                f"[BackgroundWrap] 后台包装失败，保留原工具: {getattr(tool, 'name', tool)} - {exc}"
            )
            wrapped.append(tool)
    return wrapped
