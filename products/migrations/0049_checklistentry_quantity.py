from django.db import migrations, models


class Migration(migrations.Migration):
    """Single Collections: how many of one print the customer owns (existing ticks = 1)."""

    dependencies = [("products", "0048_pokemonproduct_no_store_credit")]

    operations = [
        migrations.AddField(
            model_name="checklistentry",
            name="quantity",
            field=models.PositiveIntegerField(default=1),
        ),
    ]
