from django.db import migrations, models


class Migration(migrations.Migration):
    """Pokedex collection: how many of one print the customer owns (existing rows = 1)."""

    dependencies = [("products", "0049_checklistentry_quantity")]

    operations = [
        migrations.AddField(
            model_name="pokedexcollectionentry",
            name="quantity",
            field=models.PositiveIntegerField(default=1),
        ),
    ]
