"""深度研究结果落库与广播公共模块。

单一真相源（深度研究独立任务域）：
- ``ResearchTask`` 是研究执行态的唯一权威：content / blocks / tool_calls /
  subagent_contents / final_report 只落 ``ResearchTask``，不再同步写入
  ``ChatMessage`` 的研究过程字段。
- 研究实时事件只广播到 ``task:{task_id}`` 频道；聊天深度研究消息通过共享
  工作区组件订阅 task 频道渲染研究过程与审批，不再依赖 session 频道复制事件。
- ``ChatMessage`` 仅保留 ``research_task_id`` 引用与最终报告文本：研究收尾时
  通过最小 ``MESSAGE_UPDATED``（session 频道）通知聊天页刷新/讨论。
"""

import logging
import threading
import time

from Django_xm.common.event_schema import EventSource, EventType, PayloadValidationError
from Django_xm.common.realtime_events import publish_event_sync

logger = logging.getLogger(__name__)

# stream_reasoning 广播节流（推理逐 chunk 累积广播）：若每个 chunk 都发布，
# 一次长推理会产生上千事件/任务（seq 5000+），拖慢流式循环并造成前端实时
# 同步风暴与间隙等待/快照校对风暴。广播内容始终为累积全文（前端 AiReasoning
# 为覆盖语义），节流仅跳过窗口内的中间广播，内容不丢失；推理结束由
# broadcast_stream_completed 触发快照同步兜底补齐尾部。
REASONING_BROADCAST_INTERVAL_SECONDS = 0.2

_reasoning_throttle_lock = threading.Lock()
# key: (task_id, message_id) -> [last_broadcast_time, (latest_content, extra)]
_reasoning_throttle_state = {}


def broadcast_stream_completed(
    task_id: str,
    *,
    success: bool,
    final_report: str = "",
    error: str = "",
    error_code: str = "",
    message_id: str | None = None,
    user_id: int | None = None,
    content: str = "",
    stopped: bool = False,
):
    """广播 stream_completed 事件到 task:{task_id} 频道。

    深度研究完成（成功/失败/取消）时的权威完成事件。研究事件只发 task 频道，
    聊天模块的深研消息由内嵌共享工作区订阅同一 task 频道消费；同时向 user 频道
    发布 task_status_changed 通知任务列表刷新。
    """
    payload = {
        "source": EventSource.DEEP_RESEARCH,
        "source_id": task_id,
        "task_id": task_id,
        "success": success,
        "final_report": final_report,
        "finalized": True,
    }
    if stopped:
        payload["stopped"] = True
    if error:
        payload["error"] = error
    if error_code:
        payload["error_code"] = error_code
    if message_id:
        payload["message_id"] = message_id
    if content:
        payload["content"] = content

    try:
        publish_event_sync(
            EventType.STREAM_COMPLETED,
            payload,
            task_id=task_id,
        )
    except PayloadValidationError:
        logger.exception(
            f"[Writeback] STREAM_COMPLETED payload 校验失败，跳过广播: task_id={task_id}, success={success}"
        )
    except Exception as e:
        logger.warning(f"[Writeback] 广播 STREAM_COMPLETED 失败: {e}")

    # 任务进入终态：发布 task_status_changed 到 user 频道，通知深度研究模块任务列表
    # 自动刷新状态（completed/failed/cancelled）。
    if user_id:
        try:
            if stopped:
                terminal_status = "cancelled"
            else:
                terminal_status = "completed" if success else "failed"
            publish_event_sync(
                EventType.TASK_STATUS_CHANGED,
                {"task_id": task_id, "status": terminal_status},
                user_id=user_id,
            )
        except Exception as e:
            logger.warning(f"[Writeback] 发布 task_status_changed 失败: task_id={task_id}, error={e}")


def broadcast_stream_reasoning(
    task_id: str,
    message_id: str,
    content: str,
    *,
    blocks: list | None = None,
    block_id: str = "",
    finished: bool = False,
    duration: float = 0,
):
    """广播主 agent 推理快照（stream_reasoning）到 task:{task_id} 频道（带节流）。"""
    if not task_id:
        return
    now = time.monotonic()
    key = (task_id, message_id or "")
    extra = {
        "block_id": block_id,
        "finished": finished,
        "duration": duration,
    }
    if blocks is not None:
        extra["blocks"] = blocks
    with _reasoning_throttle_lock:
        last = _reasoning_throttle_state.get(key)
        if last is not None and now - last[0] < REASONING_BROADCAST_INTERVAL_SECONDS:
            last[1] = (content, extra)  # 节流窗口内仅记录最新内容，下个窗口补发
            return
        _reasoning_throttle_state[key] = [now, (content, extra)]
    _publish_stream_reasoning(task_id, message_id, content, extra)


def _publish_stream_reasoning(task_id, message_id, content, extra: dict | None = None):
    """实际发布 stream_reasoning 事件（不节流）。

    persist_history=False（E9/P2-8 对齐 chat 链 D2）：中间态推理快照仅实时
    广播不入回放历史 List——payload 为累积全量（前端覆盖语义），晚订阅浏览器
    经下一条实时快照收敛；终态恢复权威源为 ResearchTask.blocks。
    """
    payload = {
        "source": EventSource.DEEP_RESEARCH,
        "source_id": task_id,
        "message_id": message_id or None,
        "task_id": task_id,
        "data": {"content": content, **(extra or {})},
    }

    try:
        publish_event_sync(
            EventType.STREAM_REASONING,
            payload,
            task_id=task_id,
            persist_history=False,
        )
    except PayloadValidationError:
        logger.debug(f"[Writeback] STREAM_REASONING payload 校验失败，跳过广播: task_id={task_id}")
    except Exception as e:
        logger.debug(f"[Writeback] 广播 STREAM_REASONING 失败: {e}")


# stream_content 广播节流（主 agent 正文逐 chunk 累积广播）：若每个 chunk 都发布会
# 造成事件风暴。广播内容始终为累积全文（前端覆盖语义），节流仅跳过窗口内中间
# 广播，内容不丢失；完成时由 broadcast_stream_completed 携带 content 兜底补齐尾部。
CONTENT_BROADCAST_INTERVAL_SECONDS = 0.5

_content_throttle_lock = threading.Lock()
# key: (task_id, message_id) -> [last_broadcast_time, (latest_content, blocks)]
_content_throttle_state = {}


def broadcast_stream_content(
    task_id: str,
    message_id: str,
    content: str,
    *,
    blocks: list | None = None,
):
    """广播主 agent 累计正文（stream_content_update）到 task:{task_id} 频道（带节流）。"""
    if not task_id:
        return
    now = time.monotonic()
    key = (task_id, message_id or "")
    with _content_throttle_lock:
        last = _content_throttle_state.get(key)
        if last is not None and now - last[0] < CONTENT_BROADCAST_INTERVAL_SECONDS:
            last[1] = (content, blocks)  # 节流窗口内仅记录最新内容，下个窗口补发
            return
        _content_throttle_state[key] = [now, (content, blocks)]
    _publish_stream_content(task_id, message_id, content, blocks)


def _publish_stream_content(task_id, message_id, content, blocks=None):
    """实际发布 stream_content_update 事件（不节流）。

    persist_history=False：正文快照仅实时广播不入回放历史 List；终态恢复权威源
    为 stream_completed（携带最终全量 content）与 ResearchTask.blocks。
    """
    payload = {
        "source": EventSource.DEEP_RESEARCH,
        "source_id": task_id,
        "message_id": message_id or None,
        "task_id": task_id,
        "data": {"content": content, **({"blocks": blocks} if blocks is not None else {})},
    }

    try:
        publish_event_sync(
            EventType.STREAM_CONTENT_UPDATE,
            payload,
            task_id=task_id,
            persist_history=False,
        )
    except PayloadValidationError:
        logger.debug(f"[Writeback] STREAM_CONTENT_UPDATE payload 校验失败，跳过广播: task_id={task_id}")
    except Exception as e:
        logger.debug(f"[Writeback] 广播 STREAM_CONTENT_UPDATE 失败: {e}")


def persist_research_task_final_state(
    task_id: str,
    *,
    tool_entries: dict | None = None,
    subagent_contents: dict | None = None,
    blocks: list | None = None,
    main_content: str | None = None,
    final_report: str = "",
    success: bool = True,
) -> bool:
    """研究终态快照写入 ResearchTask（唯一权威，不依赖是否存在关联 ChatMessage）。

    合并本次运行的工具条目（字段级演进）、覆盖子代理正文 / 时间线 blocks、
    补全主 agent 过程正文与最终报告。幂等：无变化不写库。
    """
    try:
        from Django_xm.apps.research.models import ResearchTask

        research_task = ResearchTask.objects.filter(task_id=task_id, is_deleted=False).first()
    except Exception:
        logger.exception(f"[Writeback] 查询 ResearchTask 失败: task_id={task_id}")
        return False
    if research_task is None:
        logger.warning(f"[Writeback] ResearchTask 不存在: task_id={task_id}")
        return False

    update_fields: list[str] = []
    merge_source: list[dict] = []
    if isinstance(tool_entries, dict):
        merge_source.extend(dict(entry) for entry in tool_entries.values() if isinstance(entry, dict))
    if merge_source:
        from Django_xm.apps.chat.services.stream_persistence import merge_tool_calls_incremental

        existing_tc = research_task.tool_calls or []
        merged_tc = merge_tool_calls_incremental(existing_tc, merge_source)
        if merged_tc != existing_tc:
            research_task.tool_calls = merged_tc
            update_fields.append("tool_calls")

    if isinstance(subagent_contents, dict) and subagent_contents:
        existing_sub = research_task.subagent_contents or {}
        if not isinstance(existing_sub, dict):
            existing_sub = {}
        if subagent_contents != existing_sub:
            research_task.subagent_contents = dict(subagent_contents)
            update_fields.append("subagent_contents")

    if isinstance(blocks, list) and blocks and (research_task.blocks or []) != blocks:
        research_task.blocks = blocks
        update_fields.append("blocks")

    if main_content and len(main_content) > len(research_task.content or ""):
        research_task.content = main_content
        update_fields.append("content")

    if success and final_report and (research_task.final_report or "") != final_report:
        research_task.final_report = final_report
        update_fields.append("final_report")

    if update_fields:
        research_task.save(update_fields=[*update_fields, "updated_at"])
        logger.info(f"[Writeback] 研究终态快照落库: task_id={task_id}, fields={update_fields}")
    return True


def bridge_research_to_chat_message(
    task_id: str,
    content: str,
    success: bool,
    *,
    chat_session_id: str | None = None,
) -> str | None:
    """研究收尾的聊天侧最小桥接：只写最终报告文本 + 最小 message_updated。

    ChatMessage 不承载研究过程态（tool_calls/blocks/subagent_contents 均以
    ResearchTask 为唯一权威）；这里仅更新聊天消息用于后续讨论的最终文本，
    并广播最小 ``message_updated`` 通知聊天页刷新。

    Returns:
        关联 ChatMessage ID（字符串）；无关联消息（独立研究）时返回 None。
    """
    try:
        from django.apps import apps

        ChatMessage = apps.get_model("chat", "ChatMessage")
        msg = (
            ChatMessage.objects.filter(
                research_task_id=task_id, role="assistant", is_deleted=False
            )
            .order_by("-created_at")
            .first()
        )
        if msg is None:
            return None

        if chat_session_id is None:
            chat_session_id = getattr(msg.session, "session_id", None)

        new_content = content if success else f"深度研究执行失败：{content}"
        current_content = msg.content or ""
        save_fields: list[str] = []
        if len(new_content) > len(current_content):
            msg.content = new_content
            save_fields.append("content")
            final_content = new_content
        else:
            final_content = current_content

        versions = msg.versions
        if final_content and isinstance(versions, list) and versions:
            ver0 = versions[0] if isinstance(versions[0], dict) else {}
            if ver0.get("content") != final_content:
                ver0["content"] = final_content
                versions[0] = ver0
                msg.versions = versions
                save_fields.append("versions")

        if msg.is_streaming:
            msg.is_streaming = False
            save_fields.append("is_streaming")

        if save_fields:
            msg.save(update_fields=[*save_fields, "updated_at"])

        chat_msg_id = str(msg.id)
        try:
            publish_event_sync(
                EventType.MESSAGE_UPDATED,
                {
                    "message_id": chat_msg_id,
                    "session_id": chat_session_id,
                    "content": final_content,
                    "is_streaming": False,
                    "research_task_id": task_id,
                },
                session_id=chat_session_id,
            )
        except PayloadValidationError:
            logger.exception(
                f"[Writeback] MESSAGE_UPDATED payload 校验失败，跳过广播（回写仍生效）: "
                f"task_id={task_id}, message_id={chat_msg_id}"
            )
        return chat_msg_id
    except Exception:
        logger.exception(f"[Writeback] 聊天侧桥接失败: task_id={task_id}")
        return None


def finalize_research_writeback(
    task_id: str,
    content: str,
    success: bool,
    *,
    chat_session_id: str | None = None,
    subagent_contents: dict | None = None,
    tool_entries: dict | None = None,
    blocks: list | None = None,
    final_report: str = "",
) -> str | None:
    """研究收尾统一入口：先原子写 ResearchTask 权威快照，再最小桥接 ChatMessage。"""
    persist_research_task_final_state(
        task_id,
        tool_entries=tool_entries,
        subagent_contents=subagent_contents,
        blocks=blocks,
        main_content=content if success else None,
        final_report=final_report if success else "",
        success=success,
    )
    return bridge_research_to_chat_message(
        task_id,
        content,
        success,
        chat_session_id=chat_session_id,
    )


def finalize_chat_message_cancelled(
    task_id: str,
    error_message: str = "用户已取消该研究任务",
) -> str | None:
    """研究取消收尾：最小桥接关联 ChatMessage + 广播 task 频道 stream_completed(stopped)。

    独立研究（无关联 ChatMessage）同样广播 task 频道完成事件；ChatMessage 仅补
    空内容提示 + is_streaming=False，不写任何研究过程字段。
    """
    user_id = None
    try:
        from Django_xm.apps.research.models import ResearchTask

        research_task = ResearchTask.objects.filter(task_id=task_id, is_deleted=False).first()
        if research_task is not None:
            user_id = research_task.created_by_id
    except Exception:
        logger.warning(f"[Writeback] 取消收尾查询 ResearchTask 失败: task_id={task_id}", exc_info=True)

    chat_msg_id = None
    try:
        from django.apps import apps

        ChatMessage = apps.get_model("chat", "ChatMessage")
        msg = (
            ChatMessage.objects.filter(research_task_id=task_id, role="assistant", is_deleted=False)
            .order_by("-created_at")
            .first()
        )
        if msg is not None:
            save_fields: list[str] = []
            final_content = msg.content or ""
            if not final_content.strip():
                final_content = "深度研究已取消。"
                msg.content = final_content
                save_fields.append("content")
                versions = msg.versions
                if isinstance(versions, list) and versions:
                    ver0 = versions[0] if isinstance(versions[0], dict) else {}
                    if ver0.get("content") != final_content:
                        ver0["content"] = final_content
                        versions[0] = ver0
                        msg.versions = versions
                        save_fields.append("versions")
            if msg.is_streaming:
                msg.is_streaming = False
                save_fields.append("is_streaming")
            if save_fields:
                msg.save(update_fields=[*save_fields, "updated_at"])
            chat_msg_id = str(msg.id)

            chat_session_id = getattr(msg.session, "session_id", None)
            try:
                publish_event_sync(
                    EventType.MESSAGE_UPDATED,
                    {
                        "message_id": chat_msg_id,
                        "session_id": chat_session_id,
                        "content": final_content,
                        "is_streaming": False,
                        "research_task_id": task_id,
                    },
                    session_id=chat_session_id,
                )
            except Exception as e:
                logger.warning(
                    f"[Writeback] 取消收尾 MESSAGE_UPDATED 广播失败: task_id={task_id}, err={e}"
                )
    except Exception:
        logger.exception(f"[Writeback] 取消收尾聊天侧桥接失败: task_id={task_id}")

    broadcast_stream_completed(
        task_id,
        success=False,
        error=error_message,
        message_id=chat_msg_id,
        user_id=user_id,
        stopped=True,
    )
    return chat_msg_id


def persist_research_subagent_contents(
    thread_id: str,
    subagent_thread_id: str,
    content: str,
    reasoning_content: str,
    blocks: list | None = None,
) -> None:
    """运行期落库单条子代理图层正文快照到 ResearchTask.subagent_contents。

    合并语义：按 subagent_thread_id 单键合并（其余线程条目保留），相同则跳过。
    仅写 ResearchTask（唯一权威），不同步 ChatMessage。
    """
    if not thread_id or not subagent_thread_id:
        return
    incoming = {"content": content or "", "reasoning_content": reasoning_content or ""}
    if isinstance(blocks, list) and blocks:
        incoming["blocks"] = blocks
    try:
        from Django_xm.apps.research.models import ResearchTask

        research_task = ResearchTask.objects.filter(task_id=thread_id, is_deleted=False).first()
        if research_task is None:
            return
        existing_sub = research_task.subagent_contents or {}
        if not isinstance(existing_sub, dict):
            existing_sub = {}
        prev_entry = existing_sub.get(subagent_thread_id)
        if isinstance(prev_entry, dict) and "blocks" in prev_entry and "blocks" not in incoming:
            incoming["blocks"] = prev_entry["blocks"]
        merged = {**existing_sub, subagent_thread_id: incoming}
        if merged.get(subagent_thread_id) != existing_sub.get(subagent_thread_id):
            research_task.subagent_contents = merged
            research_task.save(update_fields=["subagent_contents", "updated_at"])
    except Exception:
        logger.warning(
            f"[Writeback] 运行期落库子代理正文失败: task_id={thread_id}, subagent={subagent_thread_id}",
            exc_info=True,
        )


def persist_research_progress(
    thread_id: str,
    subagent_contents: dict | None = None,
    tool_entries: dict | None = None,
    main_content: str | None = None,
    blocks: list | None = None,
) -> None:
    """挂起/取消前将深度研究内存态落库到 ResearchTask（唯一权威）。

    覆盖挂起期间刷新浏览器与服务重启恢复两条链路；只写 ResearchTask，
    不写 ChatMessage（聊天页通过共享工作区读 task 频道与快照）。
    """
    from Django_xm.apps.chat.services.stream_persistence import merge_tool_calls_incremental

    merge_source: list[dict] = []
    if isinstance(tool_entries, dict):
        merge_source.extend(dict(entry) for entry in tool_entries.values() if isinstance(entry, dict))

    try:
        from Django_xm.apps.research.models import ResearchTask

        research_task = ResearchTask.objects.filter(task_id=thread_id, is_deleted=False).first()
    except Exception:
        logger.warning(f"[Writeback] persist_research_progress 查询 ResearchTask 失败: task_id={thread_id}")
        return
    if research_task is None:
        return

    save_fields: list[str] = []
    if merge_source:
        existing_tc = research_task.tool_calls or []
        merged_tc = merge_tool_calls_incremental(existing_tc, merge_source)
        if merged_tc != existing_tc:
            research_task.tool_calls = merged_tc
            save_fields.append("tool_calls")
    if isinstance(subagent_contents, dict) and subagent_contents:
        existing_sub = research_task.subagent_contents or {}
        if not isinstance(existing_sub, dict):
            existing_sub = {}
        if subagent_contents != existing_sub:
            research_task.subagent_contents = dict(subagent_contents)
            save_fields.append("subagent_contents")
    if main_content and len(main_content) > len(research_task.content or ""):
        research_task.content = main_content
        save_fields.append("content")
    if isinstance(blocks, list) and blocks and (research_task.blocks or []) != blocks:
        research_task.blocks = blocks
        save_fields.append("blocks")
    if save_fields:
        research_task.save(update_fields=[*save_fields, "updated_at"])
        logger.info(f"[Writeback] 研究进度落库: task_id={thread_id}, fields={save_fields}")
