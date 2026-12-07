from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("orders", "0040_tradedayitem")]

    operations = [
        migrations.AddField(model_name="orderitem", name="pull_status",
            field=models.CharField(choices=[("pending", "To pull"), ("pulled", "Pulled"), ("missing", "Missing"), ("refunded", "Refunded")], default="pending", max_length=10)),
        migrations.AddField(model_name="orderitem", name="pull_note",
            field=models.CharField(blank=True, max_length=300)),
        migrations.AddField(model_name="orderitem", name="refunded_amount",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=10)),
    ]
