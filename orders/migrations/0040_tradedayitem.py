import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """Trade Day bag: cards taken off the site to sell/trade at an event (Michael, 2026-12-03)."""

    dependencies = [
        ("products", "0050_pokedexcollectionentry_quantity"),
        ("orders", "0039_buyorderitem_no_store_credit"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="TradeDayItem",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=500)),
                ("set_name", models.CharField(blank=True, max_length=255)),
                ("card_number", models.CharField(blank=True, max_length=20)),
                ("variant", models.CharField(blank=True, max_length=10)),
                ("condition", models.CharField(blank=True, max_length=10)),
                ("quantity", models.PositiveIntegerField(default=1)),
                ("unit_price", models.DecimalField(decimal_places=2, default=0, max_digits=10)),
                ("status", models.CharField(
                    choices=[("out", "In the bag"), ("sold_cash", "Sold - Cash"), ("sold_eft", "Sold - EFT"),
                             ("traded", "Traded"), ("returned", "Returned to site")],
                    db_index=True, default="out", max_length=12)),
                ("note", models.CharField(blank=True, help_text="e.g. what you got in a trade", max_length=300)),
                ("stock_held", models.BooleanField(default=True, help_text="True while this card's stock is held off the site.")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                 related_name="+", to=settings.AUTH_USER_MODEL)),
                ("invoice", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                              related_name="trade_day_items", to="orders.manualinvoice")),
                ("product", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                              related_name="trade_day_items", to="products.pokemonproduct")),
            ],
            options={"ordering": ["-created_at", "-id"]},
        ),
    ]
