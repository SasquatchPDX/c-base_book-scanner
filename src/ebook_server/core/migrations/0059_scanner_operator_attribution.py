from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0058_upload_contributions"),
    ]

    operations = [
        migrations.AddField(
            model_name="scanjob",
            name="operator_name",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="scanjob",
            name="operator_resolution",
            field=models.CharField(
                blank=True,
                choices=[
                    ("", "Unstated"),
                    ("unresolved", "LDAP unresolved"),
                    ("anonymous", "Anonymous"),
                    ("member", "Member"),
                ],
                default="",
                max_length=10,
            ),
        ),
    ]
