from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("grading_service", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="grading",
            name="meta",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]