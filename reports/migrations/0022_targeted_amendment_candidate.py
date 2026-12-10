import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0001_initial"),
        ("reports", "0021_diabeticrecall_follow_up_encounter"),
    ]
    operations = [
        migrations.AddField(
            model_name="eyehealthscreeningreport", name="amendment_request",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="audit.patienttimelineevent"),
        ),
        migrations.AddField(
            model_name="eyehealthscreeningreport", name="amendment_candidate",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="reports.eyehealthscreeningreportversion"),
        ),
    ]
