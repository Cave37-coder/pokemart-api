from decimal import Decimal
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("orders", "0044_saleevent"),
    ]

    operations = [
        migrations.AddField(model_name="orderitem", name="was_on_sale", field=models.BooleanField(default=False)),
        migrations.CreateModel(
            name="LoyaltySettings",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("enabled", models.BooleanField(default=True)),
                ("rand_per_buck", models.DecimalField(decimal_places=2, default=Decimal("10.00"), max_digits=8)),
                ("redeem_bucks", models.PositiveIntegerField(default=100)),
                ("redeem_credit", models.DecimalField(decimal_places=2, default=Decimal("10.00"), max_digits=8)),
                ("expiry_months", models.PositiveIntegerField(default=12)),
                ("exclude_sale_items", models.BooleanField(default=False)),
                ("exclude_credit_portion", models.BooleanField(default=False)),
                ("exclude_no_credit_cards", models.BooleanField(default=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.CreateModel(
            name="LoyaltyTransaction",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(choices=[("earn", "Earned"), ("redeem", "Redeemed"), ("expire", "Expired"), ("reversal", "Order cancelled"), ("adjust", "Adjustment")], max_length=10)),
                ("points", models.IntegerField()),
                ("remaining", models.PositiveIntegerField(default=0)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("note", models.CharField(blank=True, max_length=200)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("order", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="loyalty_transactions", to="orders.order")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="loyalty_transactions", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-created_at", "-id"]},
        ),
        migrations.AddConstraint(
            model_name="loyaltytransaction",
            constraint=models.UniqueConstraint(condition=models.Q(("kind", "earn")), fields=("order",), name="one_earn_per_order"),
        ),
    ]
