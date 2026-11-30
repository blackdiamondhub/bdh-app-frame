from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("frame", "0004_tv_power"),
    ]

    operations = [
        migrations.AddField(model_name="tv", name="socket",
                            field=models.CharField(blank=True, max_length=255)),
        migrations.AddField(model_name="tv", name="occ_gen", field=models.IntegerField(default=0)),
        migrations.AddField(model_name="tv", name="occ_power",
                            field=models.CharField(blank=True, max_length=10)),
        migrations.CreateModel(
            name="Occupancy",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False,
                                           verbose_name="ID")),
                ("state", models.CharField(default="home", max_length=10)),
                ("request_id", models.CharField(blank=True, max_length=64, null=True)),
                ("phase", models.CharField(default="done", max_length=10)),
                ("detail", models.CharField(blank=True, max_length=300)),
                ("updated", models.DateTimeField(blank=True, null=True)),
                ("arrival", models.DateTimeField(blank=True, null=True)),
                ("gen", models.IntegerField(default=0)),
                ("since", models.DateTimeField(blank=True, null=True)),
                ("away_at", models.DateTimeField(blank=True, null=True)),
                ("away_stay_key", models.CharField(blank=True, max_length=64)),
            ],
        ),
    ]
