from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("frame", "0005_occupancy"),
    ]

    operations = [
        migrations.RemoveField(model_name="tv", name="occ_power"),
    ]
