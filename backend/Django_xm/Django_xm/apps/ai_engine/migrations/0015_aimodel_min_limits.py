from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ai_engine", "0014_aimodel_max_output_tokens_limit"),
    ]

    operations = [
        migrations.AddField(
            model_name="aimodel",
            name="context_window_min",
            field=models.IntegerField(
                default=0,
                help_text="该模型允许的最小上下文窗口；0=系统默认 32768",
                verbose_name="上下文窗口下限(tokens)",
            ),
        ),
        migrations.AddField(
            model_name="aimodel",
            name="max_output_tokens_min",
            field=models.IntegerField(
                default=0,
                help_text="该模型允许的最小输出 token 数；0=系统默认 64",
                verbose_name="输出下限(tokens)",
            ),
        ),
    ]
