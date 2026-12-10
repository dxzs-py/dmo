from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ai_engine", "0012_alter_subagentinstance_pending_interrupt_info"),
    ]

    operations = [
        migrations.AddField(
            model_name="aimodel",
            name="context_window_limit",
            field=models.IntegerField(
                default=0,
                help_text="管理员允许的该模型最大上下文窗口；0=用内置默认表。如 DeepSeek 开 1M 填 1048576",
                verbose_name="上下文窗口上限(tokens)",
            ),
        ),
    ]
