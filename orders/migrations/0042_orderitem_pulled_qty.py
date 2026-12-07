from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("orders", "0041_orderitem_pull_sheet")]

    operations = [
        migrations.AddField(model_name="orderitem", name="pulled_qty",
            field=models.PositiveIntegerField(default=0)),
    ]
