from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("encounters", "0021_ocular_version_audience_artifacts")]

    operations = [
        migrations.AddField(
            model_name="oculardiagnosticassessment",
            name="structured_findings",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
