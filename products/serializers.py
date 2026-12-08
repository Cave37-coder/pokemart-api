from rest_framework import serializers
from .models import PokemonProduct, Category, PokemonType, Era, CardSet, SiteAnnouncement


class EraSerializer(serializers.ModelSerializer):
    class Meta:
        model = Era
        fields = ["id", "code", "name"]


class CardSetSerializer(serializers.ModelSerializer):
    era = EraSerializer(read_only=True)

    class Meta:
        model = CardSet
        fields = ["id", "code", "name", "era", "symbol_url", "logo_url", "total_cards", "release_date"]


# 2026-09-03, Michael: "add it to staff section of the site, like you did
# with the Orders" -- feeds the new staff Announcements dashboard so
# restocks/announcements can be logged without going through Django admin.
class SiteAnnouncementSerializer(serializers.ModelSerializer):
    kind_display = serializers.CharField(source='get_kind_display', read_only=True)
    product_name = serializers.CharField(source='product.name', read_only=True, default='')
    card_set = serializers.SlugRelatedField(
        slug_field='code', queryset=CardSet.objects.all(), required=False, allow_null=True,
    )
    card_set_name = serializers.CharField(source='card_set.name', read_only=True, default='')

    class Meta:
        model = SiteAnnouncement
        fields = [
            'id', 'kind', 'kind_display', 'title', 'body', 'date',
            'product', 'product_name', 'card_set', 'card_set_name', 'link_url', 'created_at',
        ]


class PokemonTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = PokemonType
        fields = ["id", "name"]


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "name", "slug"]


class PokemonProductSerializer(serializers.ModelSerializer):
    pokemon_types = PokemonTypeSerializer(many=True, read_only=True)
    category = CategorySerializer(read_only=True)
    card_set = CardSetSerializer(read_only=True)
    category_id = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.all(), source="category", write_only=True, required=False
    )
    card_set_id = serializers.PrimaryKeyRelatedField(
        queryset=CardSet.objects.all(), source="card_set", write_only=True, required=False
    )
    pokemon_type_ids = serializers.PrimaryKeyRelatedField(
        queryset=PokemonType.objects.all(), source="pokemon_types",
        write_only=True, many=True, required=False
    )
    in_stock = serializers.BooleanField(read_only=True)
    # True while the R600+ cost floor is what's holding this card's price up.
    # Deliberately a bare flag -- never expose our cost or the floor figure.
    price_lock = serializers.BooleanField(source="price_lock_active", read_only=True)
    # Sale events (2026-12-07): live sale price, null when not on sale. `price` is always the regular price.
    sale_price = serializers.SerializerMethodField()
    sale_percent = serializers.SerializerMethodField()
    sale_name = serializers.SerializerMethodField()

    def _sale(self, obj):
        from orders.sales import sale_info, effective_price
        pct, name = sale_info(obj)
        return (str(effective_price(obj)), format(pct.normalize(), 'f'), name) if pct else (None, None, '')

    def get_sale_price(self, obj):
        return self._sale(obj)[0]

    def get_sale_percent(self, obj):
        return self._sale(obj)[1]

    def get_sale_name(self, obj):
        return self._sale(obj)[2]

    class Meta:
        model = PokemonProduct
        fields = [
            "price_lock", "sale_price", "sale_percent", "sale_name",
            "pb_id", "sku", "tcgplayer_id", "gengar_id",
            "id", "name", "name_japanese", "description", "flavour_text",
            "category", "category_id", "card_set", "card_set_id",
            "pokemon_types", "pokemon_type_ids",
            "rarity", "pokedex_number", "pokedex_number_2", "card_number", "number", "variant_override",
            "variant_sort", "condition",
            "supertype", "card_subtypes", "sealed_set_name", "hp", "artist",
            "weakness_type", "weakness_value",
            "resistance_type", "resistance_value", "retreat_cost",
            "ability_name", "ability_type", "ability_text",
            "attack_1_name", "attack_1_damage", "attack_1_text",
            "attack_2_name", "attack_2_damage", "attack_2_text",
            "attack_1_cost", "attack_2_cost",
            "attack_3_name", "attack_3_damage", "attack_3_text", "attack_3_cost",
            "ability_2_name", "ability_2_type", "ability_2_text",
            "stage", "evolves_from", "evolves_to", "rules_text", "ancient_trait", "card_level",
            "image", "image_url", "image_small_url",
            "price", "price_normal", "price_holo",
            "price_reverse_holo", "price_first_edition",
            "stock", "in_stock", "is_active",
            "legal_standard", "legal_expanded",
            "prize_pack_series", "no_store_credit",
            "created_at", "updated_at",
        ]
        read_only_fields = ["pb_id", "sku", "id", "legal_standard", "legal_expanded", "created_at", "updated_at"]
