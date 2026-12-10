import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0001_initial"),
        ("encounters", "0022_ocular_structured_findings"),
    ]

    operations = [
        migrations.AddField(
            model_name="oculardiagnosticassessment",
            name="amendment_request",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="audit.patienttimelineevent"),
        ),
        migrations.AddField(
            model_name="oculardiagnosticassessment",
            name="amendment_candidate",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="encounters.oculardiagnosticassessmentversion"),
        ),
    ]
