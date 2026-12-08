from decimal import Decimal
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("products", "0050_pokedexcollectionentry_quantity"),
        ("orders", "0046_orderitem_sale_snapshot"),
    ]

    operations = [
        migrations.CreateModel(
            name="Auction",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("title", models.CharField(max_length=200)),
                ("description", models.TextField(blank=True)),
                ("stock_held", models.BooleanField(default=False)),
                ("status", models.CharField(choices=[("draft", "Draft"), ("live", "Live"), ("closed_reserve", "Ended - reserve not met"), ("awaiting_payment", "Awaiting payment"), ("sold", "Sold"), ("unsold", "Unsold"), ("cancelled", "Cancelled")], default="draft", max_length=20)),
                ("start_price", models.DecimalField(decimal_places=2, max_digits=10)),
                ("bid_step", models.DecimalField(decimal_places=2, default=Decimal("5.00"), max_digits=10)),
                ("reserve_price", models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ("buy_now_price", models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ("current_price", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=10)),
                ("bid_count", models.PositiveIntegerField(default=0)),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("anti_snipe_minutes", models.PositiveIntegerField(default=3)),
                ("payment_hours", models.PositiveIntegerField(default=12)),
                ("winning_price", models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("closed_at", models.DateTimeField(blank=True, null=True)),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("high_bidder", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("product", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="products.pokemonproduct")),
                ("winner", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-ends_at"]},
        ),
        migrations.CreateModel(
            name="AuctionMedia",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(choices=[("front", "Card front"), ("back", "Card back"), ("photo", "Extra photo"), ("video", "Video")], max_length=10)),
                ("url", models.URLField(max_length=500)),
                ("sort", models.PositiveIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("auction", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="media", to="orders.auction")),
            ],
            options={"ordering": ["sort", "id"]},
        ),
        migrations.CreateModel(
            name="AuctionMaxBid",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("max_amount", models.DecimalField(decimal_places=2, max_digits=10)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("auction", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="max_bids", to="orders.auction")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddConstraint(
            model_name="auctionmaxbid",
            constraint=models.UniqueConstraint(fields=("auction", "user"), name="one_max_bid_per_user"),
        ),
        migrations.CreateModel(
            name="AuctionBid",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=2, max_digits=10)),
                ("kind", models.CharField(choices=[("bid", "Bid"), ("auto", "Auto-bid"), ("buynow", "Buy it now")], default="bid", max_length=8)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("auction", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="bids", to="orders.auction")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-id"]},
        ),
        migrations.CreateModel(
            name="AuctionOffer",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=2, max_digits=10)),
                ("status", models.CharField(choices=[("offered", "Awaiting payment"), ("paid", "Paid"), ("defaulted", "Did not pay"), ("cancelled", "Cancelled")], default="offered", max_length=10)),
                ("is_second_chance", models.BooleanField(default=False)),
                ("offered_at", models.DateTimeField(auto_now_add=True)),
                ("due_at", models.DateTimeField()),
                ("reminder_sent", models.BooleanField(default=False)),
                ("payment_method", models.CharField(blank=True, max_length=10)),
                ("auction", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="offers", to="orders.auction")),
                ("order", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="orders.order")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["id"]},
        ),
    ]
