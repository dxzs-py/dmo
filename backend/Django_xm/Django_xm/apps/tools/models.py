from django.conf import settings
from django.db import models

from Django_xm.apps.tools.fields import EncryptedCharField


class ToolCategory(models.Model):
    code = models.CharField(max_length=50, unique=True, verbose_name="分类编码")
    name = models.CharField(max_length=100, verbose_name="分类名称")
    description = models.TextField(blank=True, default="", verbose_name="描述")
    icon = models.CharField(max_length=100, blank=True, default="", verbose_name="图标")
    sort_order = models.IntegerField(default=0, verbose_name="排序")
    is_active = models.BooleanField(default=True, verbose_name="是否启用")

    class Meta:
        db_table = "tools_category"
        ordering = ["sort_order"]
        verbose_name = "功能分类"
        verbose_name_plural = "功能分类"

    def __str__(self):
        return self.name


class UserToolResource(models.Model):
    """用户工具资源抽象基类

    公共字段：user / name / description / tool_type / category / source / status / created_at / updated_at
    """

    class ToolType(models.TextChoices):
        LANGCHAIN = "langchain", "LangChain 工具"
        MCP = "mcp", "MCP 工具"
        SKILL = "skill", "Skill 工具"

    class Source(models.TextChoices):
        SYSTEM = "system", "系统内置"
        USER = "user", "用户上传"
        MARKETPLACE = "marketplace", "市场安装"

    class ToolStatus(models.TextChoices):
        ACTIVE = "active", "已激活"
        DISABLED = "disabled", "已禁用"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        verbose_name="所属用户",
    )
    name = models.CharField(max_length=100, verbose_name="名称")
    description = models.CharField(max_length=500, blank=True, default="", verbose_name="描述")
    tool_type = models.CharField(
        max_length=20,
        choices=ToolType.choices,
        db_index=True,
        default=ToolType.LANGCHAIN,
        verbose_name="工具类型",
    )
    category = models.ForeignKey(
        ToolCategory,
        on_delete=models.PROTECT,
        related_name="%(class)s_set",
        verbose_name="功能分类",
    )
    source = models.CharField(
        max_length=20,
        choices=Source.choices,
        default=Source.USER,
        db_index=True,
        verbose_name="来源",
    )
    status = models.CharField(
        max_length=20,
        choices=ToolStatus.choices,
        default=ToolStatus.ACTIVE,
        verbose_name="状态",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="更新时间")

    class Meta:
        abstract = True
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.user.username})"


class CustomTool(UserToolResource):
    """用户自定义工具模型

    用户上传的代码需经管理员审核（approval_status）通过后才生效：
        - pending: 新上传，等待审核（不会加载为可执行工具）
        - approved: 管理员通过，可加载为 BaseTool
        - rejected: 管理员拒绝，不会加载

    审核状态与 status 字段独立：
        - status: 运行时启用/禁用（用户自行切换）
        - approval_status: 管理员审核结果（决定是否加载）
    """

    class ApprovalStatus(models.TextChoices):
        PENDING = "pending", "待审核"
        APPROVED = "approved", "已通过"
        REJECTED = "rejected", "已拒绝"

    code = models.TextField(verbose_name="工具代码")
    approval_status = models.CharField(
        max_length=20,
        choices=ApprovalStatus.choices,
        default=ApprovalStatus.PENDING,
        db_index=True,
        verbose_name="审核状态",
    )

    class Meta(UserToolResource.Meta):
        db_table = "tools_custom_tool"
        verbose_name = "自定义工具"
        verbose_name_plural = "自定义工具"
        unique_together = [("user", "name")]

    @property
    def is_effective(self) -> bool:
        """工具是否实际生效（已审核通过且处于 active 状态）"""
        return self.approval_status == self.ApprovalStatus.APPROVED and self.status == "active"


class McpServerConfig(UserToolResource):
    """用户自定义 MCP Server 配置模型"""

    class Transport(models.TextChoices):
        SSE = "sse", "SSE"
        STDIO = "stdio", "STDIO"
        HTTP = "http", "HTTP"
        WEBSOCKET = "websocket", "WebSocket"

    transport = models.CharField(
        max_length=20,
        choices=Transport.choices,
        default=Transport.SSE,
        verbose_name="传输协议",
    )
    url = models.URLField(blank=True, default="", verbose_name="服务器 URL")
    command = models.CharField(max_length=500, blank=True, default="", verbose_name="可执行命令")
    args = models.JSONField(default=list, blank=True, verbose_name="命令参数")
    env = models.JSONField(default=dict, blank=True, verbose_name="环境变量")
    headers = models.JSONField(default=dict, blank=True, verbose_name="请求头")
    auth_token = EncryptedCharField(max_length=500, blank=True, default="", verbose_name="认证 Token")

    class Meta(UserToolResource.Meta):
        db_table = "tools_mcp_server_config"
        verbose_name = "MCP Server 配置"
        verbose_name_plural = "MCP Server 配置"
        unique_together = [("user", "name")]

    def __str__(self):
        return f"{self.name} ({self.user.username}, {self.transport})"

    def to_config_dict(self):
        """转换为 MCP 连接配置字典"""
        config = {
            "name": self.name,
            "transport": self.transport,
            "description": self.description,
            "enabled": self.status == "active",
        }
        if self.transport == "stdio":
            config["command"] = self.command
            config["args"] = self.args or []
            if self.env:
                config["env"] = self.env
        else:
            if self.url:
                config["url"] = self.url
            if self.headers:
                config["headers"] = self.headers
            if self.auth_token:
                config["auth_token"] = self.auth_token
        return config


class SkillInvocation(models.Model):
    """技能调用统计（B4）：description 预算按使用频率裁剪的数据源。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="skill_invocations",
        verbose_name="所属用户",
    )
    skill_name = models.CharField(max_length=64, db_index=True, verbose_name="技能名")
    count = models.PositiveIntegerField(default=0, verbose_name="调用次数")
    last_invoked_at = models.DateTimeField(auto_now=True, verbose_name="最近调用时间")

    class Meta:
        db_table = "tools_skill_invocation"
        unique_together = [("user", "skill_name")]
        ordering = ["-count", "-last_invoked_at"]
        verbose_name = "技能调用统计"
        verbose_name_plural = "技能调用统计"

    def __str__(self):
        return f"{self.skill_name} ({self.user.username}): {self.count}"
