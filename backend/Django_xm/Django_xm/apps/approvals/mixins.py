"""审批访问控制 Mixin。

统一审批归属校验入口：Approval.user 外键直接过滤与比较（无跨表 JOIN）。

被 ApprovalDetailView / ApprovalResumeView / ApprovalRejectView / ApprovalStateView 复用。
"""

from django.core.exceptions import PermissionDenied

from Django_xm.apps.approvals.models import Approval


class BaseApprovalAccessMixin:
    """审批归属校验 Mixin。

    使用方式::

        class ApprovalDetailView(BaseApprovalAccessMixin, APIView):
            def get(self, request, interrupt_id):
                approval = Approval.objects.get(interrupt_id=interrupt_id)
                self._assert_ownership(approval, request.user)
                # ...

    或直接通过 `_get_owned_approval` 查询并校验::

        approval = self._get_owned_approval(interrupt_id, request.user)
        self._assert_ownership(approval, request.user)
    """

    @staticmethod
    def _user_owns_approval(user, approval: Approval | None) -> bool:
        """检查用户是否拥有该审批（仅按 Approval.user 归属判定）。"""
        if approval is None:
            return False
        return approval.user_id == user.id

    @classmethod
    def _get_owned_approval(cls, interrupt_id: str, user) -> Approval | None:
        """查询单个 Approval（按 user 字段过滤）。

        Returns:
            Approval | None: 命中且归属通过则返回模型实例；不存在或不归属则返回 None。
        """
        return Approval.objects.filter(user=user, interrupt_id=interrupt_id).first()

    @classmethod
    def _assert_ownership(cls, approval: Approval | None, user) -> None:
        """校验归属，不通过抛 PermissionDenied。

        Args:
            approval: Approval 模型实例（可能为 None）
            user: 当前请求用户

        Raises:
            PermissionDenied: 当 approval 为 None 或不属于该用户时。
        """
        if approval is None or not cls._user_owns_approval(user, approval):
            raise PermissionDenied("无权访问该审批")
