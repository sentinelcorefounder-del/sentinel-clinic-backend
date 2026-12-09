import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("reports", "0020_structuredreport_structured_findings")]

    operations = [migrations.AddField(
        model_name="diabeticrecall",
        name="follow_up_encounter",
        field=models.ForeignKey(
            blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
            related_name="completed_diabetic_recalls", to="encounters.screeningencounter",
        ),
    )]
