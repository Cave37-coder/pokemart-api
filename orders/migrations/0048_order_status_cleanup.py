from django.db import migrations, models

CHOICES = [
    ("pending", "Order Received"),
    ("awaiting_payment", "Awaiting PayFast Payment"),
    ("pending_eft", "Awaiting EFT Payment (PoP)"),
    ("printed", "Order Processed to Pack"),
    ("packed", "Order Being Packed"),
    ("booked", "Courier to be Booked"),
    ("ready", "Ready for Collection"),
    ("invoiced", "Completed - Deposited / Collected"),
    ("cancelled", "Cancelled"),
]


def merge_collected(apps, schema_editor):
    """'Deposited at Pudo Locker' (collected) and 'Complete' (invoiced) are now one final status.
    queryset.update() -> no signals, so no customer emails go out."""
    Order = apps.get_model("orders", "Order")
    Order.objects.filter(status="collected").update(status="invoiced")
    apps.get_model("orders", "OrderTracking").objects.filter(status="collected").update(status="invoiced")


class Migration(migrations.Migration):
    dependencies = [("orders", "0047_auctions")]

    operations = [
        migrations.RunPython(merge_collected, migrations.RunPython.noop),
        migrations.AlterField(model_name="order", name="status",
                              field=models.CharField(choices=CHOICES, default="pending", max_length=20)),
        migrations.AlterField(model_name="ordertracking", name="status",
                              field=models.CharField(choices=CHOICES, max_length=20)),
    ]
