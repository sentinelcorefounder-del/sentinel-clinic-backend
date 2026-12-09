from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("encounters", "0020_screeningencounter_diabetes_status")]
    operations = [
        migrations.AddField(
            model_name="oculardiagnosticassessmentversion",
            name="audience_artifacts",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
