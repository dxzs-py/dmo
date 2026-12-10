from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ai_engine", "0013_aimodel_context_window_limit"),
    ]

    operations = [
        migrations.AddField(
            model_name="aimodel",
            name="max_output_tokens_limit",
            field=models.IntegerField(
                default=0,
                help_text="该模型单次生成最大输出 token 数（对齐 DeepSeek Harness 的 maxTokens）；0=系统默认 32768",
                verbose_name="输出上限(tokens)",
            ),
        ),
    ]
