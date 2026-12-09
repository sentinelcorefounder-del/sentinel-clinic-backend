from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("reports", "0019_eyehealth_version_audience_artifacts")]

    operations = [
        migrations.AddField(
            model_name="structuredreport",
            name="structured_findings",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
