import organizations.timezones
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("organizations", "0009_organization_treasury_designation")]
    operations = [
        migrations.AddField(
            model_name="organization",
            name="timezone_name",
            field=models.CharField(
                default="UTC", max_length=64, validators=[organizations.timezones.validate_timezone_name],
            ),
        ),
    ]
