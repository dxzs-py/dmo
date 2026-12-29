from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("approvals", "0002_initial"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="approval",
            name="danger_level",
        ),
    ]
