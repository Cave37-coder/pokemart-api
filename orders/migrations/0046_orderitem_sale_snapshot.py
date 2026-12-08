from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("orders", "0045_bulk_bucks")]

    operations = [
        migrations.AddField(model_name="orderitem", name="regular_price",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
        migrations.AddField(model_name="orderitem", name="sale_percent",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True)),
    ]
