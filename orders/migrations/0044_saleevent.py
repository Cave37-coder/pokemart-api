from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("products", "0050_pokedexcollectionentry_quantity"),
        ("orders", "0043_coupons"),
    ]

    operations = [
        migrations.CreateModel(
            name="SaleEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=120)),
                ("percent", models.DecimalField(decimal_places=2, max_digits=5)),
                ("scope", models.CharField(choices=[("site", "Whole site"), ("sets", "Chosen sets"), ("cards", "Chosen cards / products")], default="site", max_length=10)),
                ("include_sealed", models.BooleanField(default=True)),
                ("include_accessories", models.BooleanField(default=True)),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("active", models.BooleanField(default=True)),
                ("banner", models.CharField(blank=True, max_length=200)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("card_sets", models.ManyToManyField(blank=True, related_name="+", to="products.cardset")),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("products", models.ManyToManyField(blank=True, related_name="+", to="products.pokemonproduct")),
            ],
            options={"ordering": ["-starts_at"]},
        ),
    ]
