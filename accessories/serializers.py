from rest_framework import serializers
from .models import Accessory


class AccessorySerializer(serializers.ModelSerializer):
    in_stock = serializers.BooleanField(read_only=True)
    # The product id My Pile takes (POST /api/cart/add/ product_id=...).
    cart_product_id = serializers.IntegerField(read_only=True)
    # Sale events (2026-12-07): the sale applies to the linked cart product.
    sale_price = serializers.SerializerMethodField()
    sale_percent = serializers.SerializerMethodField()

    def _sale(self, obj):
        p = getattr(obj, 'cart_product', None)
        if p is None:
            return None, None
        from orders.sales import sale_info, effective_price
        pct, _ = sale_info(p)
        return (str(effective_price(p)), format(pct.normalize(), 'f')) if pct else (None, None)

    def get_sale_price(self, obj):
        return self._sale(obj)[0]

    def get_sale_percent(self, obj):
        return self._sale(obj)[1]

    class Meta:
        model = Accessory
        fields = [
            "id", "sku", "name", "category", "manufacturer", "description",
            "image_url", "price", "sale_price", "sale_percent", "stock", "in_stock", "is_active", "cart_product_id",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "sku", "created_at", "updated_at"]
