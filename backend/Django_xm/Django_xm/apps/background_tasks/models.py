"""异步后台任务与通知模型。

- BackgroundToolTask：长耗时工具/命令后台执行记录（shell_exec run_in_background）。
- AgentNotification：后台任务终态通知收件箱（主代理/子代理/根会话自动续跑共用）。
"""

from django.db import models


class BackgroundTaskKind(models.TextChoices):
    COMMAND = "command", "后台命令"
    TOOL = "tool", "后台工具"


class BackgroundTaskStatus(models.TextChoices):
    RUNNING = "running", "执行中"
    COMPLETED = "completed", "已完成"
    FAILED = "failed", "执行失败"
    CANCELLED = "cancelled", "已取消"
    TIMED_OUT = "timed_out", "已超时"


TERMINAL_BACKGROUND_STATUSES = frozenset(
    {
        BackgroundTaskStatus.COMPLETED,
        BackgroundTaskStatus.FAILED,
        BackgroundTaskStatus.CANCELLED,
        BackgroundTaskStatus.TIMED_OUT,
    }
)


class BackgroundToolTask(models.Model):
    task_id = models.CharField(max_length=64, unique=True, db_index=True, verbose_name="后台任务 ID")
    kind = models.CharField(
        max_length=20, choices=BackgroundTaskKind.choices, default=BackgroundTaskKind.COMMAND
    )
    tool_name = models.CharField(max_length=100, verbose_name="工具名称")
    owner_thread_id = models.CharField(max_length=200, db_index=True, verbose_name="所属代理线程 ID")
    root_session_id = models.CharField(max_length=200, db_index=True, blank=True, default="", verbose_name="根会话 ID")
    user_id = models.IntegerField(null=True, blank=True, db_index=True, verbose_name="用户 ID")
    tool_call_id = models.CharField(max_length=200, blank=True, default="", verbose_name="工具调用 ID")
    assistant_message_id = models.CharField(max_length=100, blank=True, default="", verbose_name="关联消息 ID")
    title = models.CharField(max_length=300, blank=True, default="", verbose_name="任务标题")
    parameters = models.JSONField(default=dict, blank=True, verbose_name="调用参数")
    status = models.CharField(
        max_length=20,
        choices=BackgroundTaskStatus.choices,
        default=BackgroundTaskStatus.RUNNING,
        db_index=True,
    )
    exit_code = models.IntegerField(null=True, blank=True, verbose_name="退出码")
    output_path = models.CharField(max_length=500, blank=True, default="", verbose_name="输出文件路径")
    output_preview = models.TextField(blank=True, default="", verbose_name="输出预览")
    error = models.TextField(blank=True, default="", verbose_name="错误信息")
    metadata = models.JSONField(default=dict, blank=True, verbose_name="元数据")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "background_tool_task"
        verbose_name = "后台工具任务"
        verbose_name_plural = "后台工具任务"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.task_id} ({self.tool_name}: {self.status})"


class NotificationSourceKind(models.TextChoices):
    SUBAGENT = "subagent", "子代理"
    TOOL_TASK = "tool_task", "后台工具任务"


class NotificationStatus(models.TextChoices):
    PENDING = "pending", "待投递"
    DISPATCHING = "dispatching", "自动续跑中"
    DELIVERED = "delivered", "已注入代理"
    CONSUMED = "consumed", "已由等待结果消费"
    SKIPPED = "skipped", "已跳过"


class AgentNotification(models.Model):
    recipient_thread_id = models.CharField(max_length=200, db_index=True, verbose_name="接收代理线程 ID")
    root_session_id = models.CharField(max_length=200, db_index=True, blank=True, default="", verbose_name="根会话 ID")
    source_kind = models.CharField(max_length=30, choices=NotificationSourceKind.choices)
    source_id = models.CharField(max_length=200, db_index=True)
    event_type = models.CharField(max_length=30, default="completed")
    title = models.CharField(max_length=300, blank=True, default="")
    content = models.TextField()
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=20, choices=NotificationStatus.choices, default=NotificationStatus.PENDING, db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agent_notification"
        verbose_name = "代理通知"
        verbose_name_plural = "代理通知"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["source_kind", "source_id"], name="uniq_agent_notification_source")
        ]

    def __str__(self):
        return f"{self.source_kind}:{self.source_id} -> {self.recipient_thread_id} ({self.status})"
