"""回填 Approval.user 归属（审批创建链此前未写入 user 外键）。"""

from django.db import migrations


def backfill_approval_user(apps, schema_editor):
    Approval = apps.get_model("approvals", "Approval")
    ChatSession = apps.get_model("chat", "ChatSession")
    ResearchTask = apps.get_model("research", "ResearchTask")

    for approval in Approval.objects.filter(user__isnull=True).only(
        "id", "chat_session_id", "source", "source_id"
    ).iterator():
        user_id = None
        if approval.chat_session_id:
            user_id = (
                ChatSession.objects.filter(session_id=approval.chat_session_id)
                .values_list("user_id", flat=True)
                .first()
            )
        if user_id is None and approval.source == "chat":
            user_id = (
                ChatSession.objects.filter(session_id=approval.source_id)
                .values_list("user_id", flat=True)
                .first()
            )
        if user_id is None and approval.source == "deep_research":
            user_id = (
                ResearchTask.objects.filter(task_id=approval.source_id)
                .values_list("created_by_id", flat=True)
                .first()
            )
        if user_id is not None:
            Approval.objects.filter(pk=approval.pk).update(user_id=user_id)


class Migration(migrations.Migration):
    dependencies = [
        ("approvals", "0003_remove_approval_danger_level"),
        ("chat", "0002_initial"),
        ("research", "0002_initial"),
    ]

    operations = [
        migrations.RunPython(backfill_approval_user, migrations.RunPython.noop),
    ]
