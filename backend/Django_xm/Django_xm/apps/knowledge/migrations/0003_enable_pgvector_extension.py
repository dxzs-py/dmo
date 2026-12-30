"""启用 PostgreSQL pgvector 扩展（PGVector 向量存储前置条件）。

pgvector_backend 以 create_extension=False 运行，向量表创建依赖数据库中已存在
vector 类型；本迁移在标准 migrate 流程中统一执行 CREATE EXTENSION，避免新数据库
首次创建向量索引时因缺少扩展报 `type "vector" does not exist`。
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("knowledge", "0002_initial"),
    ]

    operations = [
        migrations.RunSQL(
            sql="CREATE EXTENSION IF NOT EXISTS vector;",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
