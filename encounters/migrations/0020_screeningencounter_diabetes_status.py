from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("encounters", "0019_encounter_working_note")]

    operations = [
        migrations.AddField(
            model_name="screeningencounter",
            name="diabetes_status",
            field=models.CharField(
                choices=[("unknown", "Not recorded"), ("yes", "Diabetes recorded"), ("no", "No diabetes recorded")],
                default="unknown",
                max_length=7,
            ),
        ),
    ]
