import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0001_initial"),
        ("reports", "0022_targeted_amendment_candidate"),
    ]
    operations = [
        migrations.AddField(
            model_name="structuredreport", name="amendment_request",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="audit.patienttimelineevent"),
        ),
        migrations.AddField(
            model_name="structuredreport", name="amendment_candidate",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="reports.structuredreportversion"),
        ),
        migrations.AddField(
            model_name="structuredreport", name="hospital_released_version",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="reports.structuredreportversion"),
        ),
    ]
