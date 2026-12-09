from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("reports", "0018_eyehealth_supporting_investigations")]
    operations = [
        migrations.AddField(
            model_name="structuredreportversion",
            name="audience_artifacts",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="eyehealthscreeningreportversion",
            name="audience_artifacts",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
