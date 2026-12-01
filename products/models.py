from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone


class Era(models.Model):
    code = models.CharField(max_length=10, unique=True)
    name = models.CharField(max_length=100)
    # Michael, 2026-08-08: "replace the simple Era labels with the actual
    # Era Logo" on the Checklist page's Overview grid -- distinct from
    # CardSet.logo_url (one specific set's box art), this is a single
    # wordmark/logo representing the whole era (e.g. "Scarlet & Violet",
    # "Sword & Shield"). Blank by default -- Michael is sourcing/pasting
    # these himself via admin; the frontend falls back to the existing
    # coloured text pill for any era left blank.
    logo_url = models.URLField(max_length=500, blank=True)
    # Michael, 2026-09-16: "the era symbols... so we can add them to the
    # page for era selection" -- a small ICON per era (parallel to
    # CardSet.symbol_url, which already distinguishes a set's small badge
    # symbol from its full box-art logo_url above). The era home screen
    # cards are compact, so a small icon reads better there than the wider
    # wordmark logo -- frontend prefers symbol_url and falls back to
    # logo_url, then the plain coloured text pill if both are blank.
    symbol_url = models.URLField(max_length=500, blank=True)

    def __str__(self):
        return f"{self.code} - {self.name}"


class CardSet(models.Model):
    era = models.ForeignKey(Era, on_delete=models.SET_NULL, null=True, related_name="sets")
    code = models.CharField(max_length=10, unique=True)
    name = models.CharField(max_length=100)
    symbol_url = models.URLField(max_length=500, blank=True)
    logo_url = models.URLField(max_length=500, blank=True)
    total_cards = models.PositiveIntegerField(default=0)
    release_date = models.DateField(null=True, blank=True)
    regulation_mark = models.CharField(max_length=5, blank=True, default='')
    checklist_pdf = models.FileField(upload_to='checklists/', blank=True, null=True)
    checklist_xlsx = models.FileField(upload_to='checklists/', blank=True, null=True)
    tcgio_code = models.CharField(max_length=20, blank=True, default='', help_text='pokemontcg.io API set code e.g. swsh1. Used for API lookups only, never in filenames or paths.')
    bulba_code = models.CharField(max_length=20, blank=True, default='', help_text='Official Bulbapedia set abbreviation e.g. SSH')
    # 2026-09-02, Michael: monthly site-update email -- lets the monthly
    # digest command auto-detect "sets added this month" from real data
    # (when this row was created on PokeBulk) rather than release_date,
    # which is the card set's real-world TCG release date and would surface
    # decades-old sets during a bulk catalog backfill. auto_now_add so every
    # future set gets this for free with zero extra work; existing sets all
    # backfill to NULL (see the migration), which is fine -- they're
    # already live/already announced, the monthly digest only cares about
    # sets added AFTER this ships.
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)

    def __str__(self):
        return f"{self.code} - {self.name}"


class PokemonType(models.Model):
    name = models.CharField(max_length=50, unique=True)

    def __str__(self):
        return self.name


class Category(models.Model):
    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(unique=True)

    class Meta:
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name


class PokemonProduct(models.Model):
    RARITY_CHOICES = [
        ("common", "Common"),
        ("uncommon", "Uncommon"),
        ("rare", "Rare"),
        ("holo_rare", "Holo Rare"),
        ("ultra_rare", "Ultra Rare"),
        # 2026-09-11, Michael: Pitch Black rarity cleanup -- TCGCSV's own
        # vocabulary distinguishes "Double Rare" (a card's normal-numbered ex
        # print, e.g. Lurantis ex 004/084) from "Ultra Rare" (that same
        # Pokemon's separate full-art reprint beyond the set's numbered
        # total, e.g. Lurantis ex 096/084) -- two different real-world
        # rarities. Before this, RARITY_MAP collapsed both into "ultra_rare",
        # which is exactly the "Lurantis EX exists twice under the same
        # rarity" bug Michael flagged. Added as its own choice (Michael's
        # explicit pick over reusing an existing bucket) so the two stay
        # distinct everywhere -- not just Pitch Black, every MEG/SV-era set
        # with ex cards has this same pair.
        ("double_rare", "Double Rare"),
        ("illustration_rare", "Illustration Rare"),
        ("special_illustration_rare", "Special Illustration Rare"),
        ("hyper_rare", "Hyper Rare"),
        ("mega_hyper_rare", "Mega Hyper Rare"),
        ("mega_attack_rare", "Mega Attack Rare"),
        ("secret_rare", "Secret Rare"),
        ("legendary", "Legendary"),
        ("ace_spec", "ACE SPEC"),
        ("gold_star", "Gold Star"),
        ("shining", "Shining"),
        # 2026-09-16, 30th Celebration: two brand new tiers this set
        # introduces. "Pikachu Rare" is the 30 unique chase-Pikachu cards
        # (1 per pack); "Futuristic Rare" is a new top tier reserved for
        # just Mewtwo ex / Mew ex, illustrated by YOSHIROTTEN. Added as
        # their own choices rather than folding into an existing bucket,
        # same reasoning as the double_rare split above -- these are
        # visually and pricing-wise distinct tiers, not reprints of
        # something already covered.
        ("pikachu_rare", "Pikachu Rare"),
        ("futuristic_rare", "Futuristic Rare"),
        # 2026-09-29: the 30th Celebration "Mew" trio (TCGCSV numbers
        # "R/RGB", "G/RGB", "B/RGB" -- no normal set position) -- Michael
        # flagged these as missing from the site. New tier, own choice for
        # the same reason as double_rare/pikachu_rare/futuristic_rare
        # above: visually and pricing-wise its own thing, not a reprint of
        # an existing bucket.
        ("rgb_rare", "RGB Rare"),
    ]

    VARIANT_CODES = {
        "common": "N",
        "uncommon": "N",
        "rare": "N",
        "holo_rare": "H",
        "ultra_rare": "UR",
        "secret_rare": "SR",
        "legendary": "RA",
    }

    # 2026-09-29, Michael: "the cards aren't all in the correct sequence of
    # variant, First must be Normal or Holo then only the Rev Holo after,
    # for some reason the Rev Holo shows before the Holo!!" -- this mapping
    # itself was always right (N=0 < H=1 < RH=2), but it used to live only
    # as a local dict inside sync_tcgcsv.py, so `variant_sort` only ever got
    # set correctly for a row at the moment sync_tcgcsv created it. Any row
    # whose variant_override was later changed a different way -- the
    # manage_set admin tool's "apply variant" action (see views.py) is the
    # one other place that touches variant_override -- kept its OLD
    # variant_sort, since that code path never recomputed it. A card whose
    # Rev Holo print got its variant corrected via that admin tool after the
    # fact would keep whatever stale sort value it already had, which is
    # exactly the kind of mismatch that makes RH float above H. Promoted to
    # a shared constant here so every write path (sync_tcgcsv.py, the
    # manage_set admin view, and the one-off sync_variant_sort backfill
    # command) computes variant_sort from the exact same table instead of
    # each keeping its own copy that can drift.
    VARIANT_SORT_ORDER = {
        # 1st Edition printings (WotC era) sort before Unlimited/Shadowless:
        # oldest printing first (2026-11-06, see sync_tcgcsv SUBTYPE_MAP).
        "FE": -1,
        "N": 0, "H": 1, "RH": 2, "ESH": 3,
        "PB": 4, "LB": 5, "FB": 6, "QB": 7, "UB": 8, "DB": 9, "MB": 10,
        "TR": 11, "SE": 12, "PBP": 13, "MBP": 14, "CC": 15, "TT": 16,
        # CH = Cosmos Holo print of a normal set card from a blister / box
        # (sync_blister_cosmos, 2026-10-27).
        "CH": 17,
        # Deck Exclusive prints (DE non-holo, DEH holo, CI Cracked Ice Holo, TI Tinsel Holo) and
        # 30th Celebration stamped prints (ST) -- sync_blister_cosmos, 2026-11-15, Grand Master Set.
        "DE": 18, "DEH": 19, "CI": 20, "TI": 21, "ST": 22,
    }

    CONDITION_CHOICES = [
        ('NM', 'Near Mint'),
        ('LP', 'Lightly Played'),
        ('MP', 'Moderately Played'),
        ('HP', 'Heavily Played'),
        ('DMG', 'Damaged'),
    ]

    CONDITION_MULTIPLIERS = {
        'NM': 1.00,
        # 2026-10-20 (Michael): LP 84 / MP 65 / HP 45 / DMG 30 -- set from the
        # mid-point of published third-party condition guides.
        'LP': 0.84,
        'MP': 0.65,
        'HP': 0.45,
        'DMG': 0.30,
    }

    # Identifiers
    pb_id = models.CharField(max_length=50, unique=True, blank=True, editable=False)
    sku = models.CharField(max_length=20, unique=True, blank=True)
    csv_sku = models.CharField(max_length=100, blank=True, db_index=True)
    tcgplayer_id = models.CharField(max_length=50, blank=True)
    tcgcsv_product_id = models.IntegerField(null=True, blank=True, db_index=True)
    gengar_id = models.CharField(max_length=50, blank=True)

    # Product details
    name = models.CharField(max_length=200)
    name_japanese = models.CharField(max_length=200, blank=True)
    description = models.TextField(blank=True)
    flavour_text = models.TextField(blank=True)
    category = models.ForeignKey(Category, on_delete=models.SET_NULL, null=True, related_name="products")
    card_set = models.ForeignKey(CardSet, on_delete=models.SET_NULL, null=True, blank=True, related_name="products")
    pokemon_types = models.ManyToManyField(PokemonType, blank=True, related_name="products")
    rarity = models.CharField(max_length=30, choices=RARITY_CHOICES, default="common")
    pokedex_number = models.PositiveIntegerField(null=True, blank=True)
    # Michael, 2026-08-02: "the TAG Team cards with 2 Pokemon, must have
    # Pokedex numbers added" -- cards like "Pikachu & Zekrom-GX" depict two
    # separate Pokemon. Deliberately a SECOND nullable field rather than
    # restructuring pokedex_number into a list: every existing filter, the
    # Pokedex pages, and the ?pokedex= query param all assume a single int
    # and keep working unchanged for the ~99% of cards with one Pokemon.
    # Only tag-team/multi-Pokemon cards ever get this set.
    pokedex_number_2 = models.PositiveIntegerField(null=True, blank=True)
    card_number = models.PositiveIntegerField(null=True, blank=True)
    number = models.CharField(max_length=20, blank=True)
    variant_override = models.CharField(max_length=20, blank=True)
    variant_sort = models.IntegerField(default=9)
    condition = models.CharField(max_length=3, choices=CONDITION_CHOICES, default='NM')
    legal_standard = models.BooleanField(null=True, blank=True)
    legal_expanded = models.BooleanField(null=True, blank=True)
    legal_unlimited = models.BooleanField(default=True)
    # Per-card regulation mark (e.g. "H", "I", "J"). Takes priority over
    # card_set.regulation_mark when computing Standard legality -- confirmed
    # 2026-06-20 that regulation mark is NOT always uniform across an entire
    # set (pokemontcg.io exposes it per individual card, not per set), so
    # the set-level field alone is an unsafe approximation for SV/MEG-era
    # cards in particular. Blank means "no per-card override known yet,
    # fall back to card_set.regulation_mark".
    regulation_mark = models.CharField(max_length=5, blank=True, default='')

    # Comma-separated Prize Pack series numbers this exact card+variant has
    # appeared in, e.g. "7,8,9" — a card can legitimately appear in multiple
    # series since the official Pokemon.com checklists overlap. Blank means
    # "not a Prize Pack reprint, or not yet matched against the official lists".
    prize_pack_series = models.CharField(max_length=50, blank=True, default='')

    # Card stats
    hp = models.PositiveIntegerField(null=True, blank=True)
    artist = models.CharField(max_length=200, blank=True)
    supertype = models.CharField(max_length=50, blank=True)
    # Sealed product (2026-11-04): supertype == 'Sealed' rows are ETBs/boxes/tins etc. They have NO card_set (so
    # checklists, completion and Pokedex logic never see them) -- the set they belong to lives here instead, and
    # card_subtypes holds the product type (Booster Box, Elite Trainer Box ...).
    sealed_set_name = models.CharField(max_length=120, blank=True, db_index=True)
    card_subtypes = models.CharField(max_length=200, blank=True)
    weakness_type = models.CharField(max_length=50, blank=True)
    weakness_value = models.CharField(max_length=10, blank=True)
    resistance_type = models.CharField(max_length=50, blank=True)
    resistance_value = models.CharField(max_length=10, blank=True)
    retreat_cost = models.PositiveIntegerField(null=True, blank=True)

    # Ability
    ability_name = models.CharField(max_length=200, blank=True)
    ability_type = models.CharField(max_length=50, blank=True)
    ability_text = models.TextField(blank=True)

    # Attacks
    attack_1_name = models.CharField(max_length=200, blank=True)
    attack_1_damage = models.CharField(max_length=20, blank=True)
    attack_1_text = models.TextField(blank=True)
    attack_2_name = models.CharField(max_length=200, blank=True)
    attack_2_damage = models.CharField(max_length=20, blank=True)
    attack_2_text = models.TextField(blank=True)

    # 2026-10-07 enrichment gap-fill (Michael: "add all the gaps ... Mega Era,
    # huge holes there"). Energy costs are stored as comma-separated type
    # names in order, e.g. "Grass,Grass,Colorless". Attack 3 / second ability
    # cover the cards (Mega ex, VSTAR/VMAX, multi-ability) the old 2-attack /
    # 1-ability columns silently truncated.
    attack_1_cost = models.CharField(max_length=80, blank=True)
    attack_2_cost = models.CharField(max_length=80, blank=True)
    attack_3_name = models.CharField(max_length=200, blank=True)
    attack_3_damage = models.CharField(max_length=20, blank=True)
    attack_3_text = models.TextField(blank=True)
    attack_3_cost = models.CharField(max_length=80, blank=True)
    ability_2_name = models.CharField(max_length=200, blank=True)
    ability_2_type = models.CharField(max_length=50, blank=True)
    ability_2_text = models.TextField(blank=True)
    stage = models.CharField(max_length=40, blank=True, help_text="Basic / Stage 1 / Stage 2 / Mega etc.")
    evolves_from = models.CharField(max_length=100, blank=True)
    evolves_to = models.CharField(max_length=200, blank=True, help_text="Comma-separated.")
    rules_text = models.TextField(blank=True, help_text="Rule box text (ex / V / Mega rules).")
    ancient_trait = models.CharField(max_length=400, blank=True)
    card_level = models.CharField(max_length=10, blank=True)

    # Media
    image = models.ImageField(upload_to="products/", blank=True, null=True)
    image_url = models.URLField(max_length=500, blank=True)
    image_small_url = models.URLField(max_length=500, blank=True)

    # Manual price lock (2026-10-15) -- Michael: high-priced cards bought in
    # must be sold at e.g. 1.2 x TCG to recover the investment. A buying
    # invoice sets price + price_locked=True on completion; the nightly price
    # syncs (sync_prices_only / sync_tcgcsv) skip locked rows so the manual
    # price survives. Untick in Django admin to hand the card back to the sync.
    price_locked = models.BooleanField(
        default=False,
        help_text="Manual price -- the nightly TCGCSV price sync will not overwrite it."
    )

    # Pricing
    price = models.DecimalField(max_digits=10, decimal_places=2)
    # Plain TCG market price in Rand -- market USD x that night's exchange
    # rate, NO 10% markup, no floor, no lock (2026-11-07, for Poke-Trade:
    # "relative values, based purely on current tcg price"). Written by the
    # nightly sync_prices_only and by sync_tcgcsv. Null until first synced.
    tcg_market_zar = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    price_normal = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_holo = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_reverse_holo = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_first_edition = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_pokeball = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_masterball = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_friendball = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_loveball = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_quickball = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_duskball = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    stock = models.PositiveIntegerField(default=0)
    # Separate from `stock` above on purpose: `stock` drives what's live and
    # purchasable on the website (via Cart/Order/ManualInvoice). pos_stock is
    # a completely independent counter, incremented only by Buy Orders in
    # the standalone POS (pokebulk-pos) -- physical cards bought at the
    # counter that haven't been sorted/verified/listed yet. Nothing here
    # ever flows into the real `stock` field automatically; moving pos_stock
    # into live `stock` is a deliberate, separate manual step.
    pos_stock = models.PositiveIntegerField(
        default=0,
        help_text="Physical stock acquired via the POS Buy screen. Separate from live website stock -- does not affect what's purchasable on the site."
    )
    # Extra sets whose checklist also lists this card (2026-10-16). Basic Energy
    # cards were all dumped into era "Energies" sets; they now live in the set
    # they were released with, and an energy released with two sets at once
    # (Black Bolt + White Flare) is shared: one row, one stock count, listed in
    # both checklists. `card_set` stays the single home set.
    also_in_sets = models.ManyToManyField(
        "CardSet", blank=True, related_name="shared_products",
        help_text="Other sets whose checklist also includes this card (shared Energy)."
    )
    # Michael, 2026-11-22: very high-value cards we can't afford to "lose" to store credit. A customer's store
    # credit can't pay for these (checkout applies credit to the other cards only); they pay cash/EFT/card.
    # Set from a Buy-in line (when the invoice completes) or by hand here / in stock admin.
    no_store_credit = models.BooleanField(
        default=False,
        help_text="Cannot be paid for with store credit (high-value cards). Customers see a 'No store credit' badge."
    )
    # "Follows the market" selling price (2026-10-16): when set, the nightly price
    # sync prices this card at (TCG market x rate x 1.1) x sell_pct/100 -- and,
    # for played copies, x the condition multiplier -- instead of the plain
    # market price, so a buy-in markup (e.g. 120%) keeps tracking TCG and the
    # exchange rate. Set from buying invoices; blank = plain market price.
    sell_pct = models.DecimalField(
        max_digits=7, decimal_places=2, null=True, blank=True,
        help_text="Sell at this % of the (condition-adjusted) TCG-derived price; updated by the nightly sync."
    )
    # Cost tracking (2026-10-16) -- see products/costing.py. Units on hand whose
    # purchase cost is known, and their combined cost. Maintained only by
    # buying-invoice completion and sales; not editable by hand.
    cost_units = models.PositiveIntegerField(default=0, editable=False)
    cost_total = models.DecimalField(max_digits=12, decimal_places=2, default=0, editable=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.pb_id} - {self.name}" if self.pb_id else self.name

    @property
    def avg_cost(self):
        """Weighted average purchase cost of the costed units on hand, or None."""
        if self.cost_units and self.cost_units > 0:
            return (self.cost_total / self.cost_units).quantize(__import__('decimal').Decimal('0.01'))
        return None

    # Price lock for high-end cards (2026-10-17, Michael): "cards valued over
    # R600 and up, we freeze at -10% of cost and flag the card on the website".
    # While we hold costed stock of a card worth R600+ (by cost or current
    # price), the nightly sync never lets the price fall below 90% of our
    # average cost, even if TCG keeps dropping. Bulk / cheaper cards are never
    # touched. Lock ends by itself when the costed stock is sold out.
    PRICE_LOCK_MIN_VALUE = __import__('decimal').Decimal('600')
    PRICE_LOCK_FACTOR = __import__('decimal').Decimal('0.90')

    @property
    def price_lock_floor(self):
        """Lowest price the nightly sync may set, or None when no lock applies."""
        from decimal import Decimal, ROUND_CEILING
        cost = self.avg_cost
        if cost is None or self.stock <= 0:
            return None
        if max(cost, self.price or Decimal('0')) < self.PRICE_LOCK_MIN_VALUE:
            return None
        floor = cost * self.PRICE_LOCK_FACTOR
        return (floor / Decimal('0.1')).to_integral_value(rounding=ROUND_CEILING) * Decimal('0.1')

    @property
    def price_lock_active(self):
        """True when the lock is what's holding the price up (shown on the site)."""
        floor = self.price_lock_floor
        return floor is not None and self.price is not None and self.price <= floor

    def apply_price_lock(self, price):
        floor = self.price_lock_floor
        return max(price, floor) if floor is not None else price

    @property
    def in_stock(self):
        return self.stock > 0

    def generate_pb_id(self):
        if not self.card_set or not self.pokedex_number or not self.card_number:
            # 2026-12-01: pb_id is unique (not nullable), so every row without a real
            # card_set/pokedex_number/card_number used to fall back to the same blank
            # string "" -- fine for the FIRST such row ever saved, but an IntegrityError
            # (duplicate key on products_pokemonproduct_pb_id_key) for any row after
            # that. Only hit in practice via a dedicated creation path that sets its own
            # pb_id first (accessories/cart_link.py "ACC-{pk}", sync_sealed_catalog.py
            # "SEALED-{pid}") -- a plain Django admin Add (e.g. a manually-added sealed
            # product) had no such path and crashed on save. self.sku is already unique
            # and already generated above in save() by the time this runs, so reuse it.
            return f"PB-{self.sku}" if self.sku else ""
        era_code = self.card_set.era.code if self.card_set.era else "XX"
        set_code = self.card_set.code
        pokedex = str(self.pokedex_number).zfill(3)
        variant = self.variant_override or self.VARIANT_CODES.get(self.rarity, "N")
        card_num = str(self.card_number).zfill(3)
        return f"PB-{era_code}-{set_code}-{pokedex}-{variant}-{card_num}"

    def generate_sku(self):
        last = PokemonProduct.objects.order_by("id").last()
        next_num = (last.id + 1) if last else 1
        return f"PKB-{str(next_num).zfill(3)}"

    # R1.80 minimum sale price (2026-08-17), Michael: "we need to impliment
    # R1.80 minimum price on the site" -- a handful of bulk commons price
    # out under R1 from raw TCGCSV market data, not worth listing/shipping
    # at that price. Enforced here so it's a real site-wide floor no matter
    # how a price gets set (Django admin edit, import/enrich management
    # commands, etc) -- the nightly sync command has its own copy of this
    # same floor too since it writes via bulk_update(), which bypasses
    # save() entirely.
    MINIMUM_PRICE = Decimal("1.80")

    def save(self, *args, **kwargs):
        if not self.sku:
            self.sku = self.generate_sku()
        if not self.pb_id:
            self.pb_id = self.generate_pb_id()
        if self.price is not None and self.price > 0 and self.price < self.MINIMUM_PRICE:
            self.price = self.MINIMUM_PRICE
        super().save(*args, **kwargs)


class ChecklistEntry(models.Model):
    """
    One row = one customer has ticked one card as owned, on the Checklists
    page. Existence of the row is the "checked" state -- unchecking a box
    just deletes the row, checking one creates it. This replaces the old
    localStorage['pb_cl_'+code] behaviour, which lived only in one browser
    and vanished the moment a customer's session/device changed. Tying it
    to the user account instead is also what makes any future
    sharing/community features (comparing collections between customers)
    possible -- can't share what's trapped in one browser.

    card_set/card_key intentionally mirror the frontend's existing
    identifiers (CardSet.code, and the "001/217_N" style key already used
    in the Checklists page) rather than a FK straight to PokemonProduct --
    a checklist entry should survive even if the underlying product row
    gets resynced/replaced by a catalog sync script.
    """
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="checklist_entries")
    card_set = models.CharField(max_length=20, help_text="CardSet.code, e.g. 'ASC', 'TK22'")
    card_key = models.CharField(max_length=64, help_text="Checklist item key, e.g. '001/217_N'")
    checked_at = models.DateTimeField(auto_now_add=True)
    # 2026-11-04, Michael: collectors track gain/loss. value_when_added = the card's site price (ZAR)
    # at the moment it was ticked; price_paid = what the customer actually paid (optional, entered by them).
    value_when_added = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_paid = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # 2026-11-29, Michael: Single Collections let customers capture MULTIPLES -- how many of this one print/variant
    # they own. Existing ticks are 1. (Checklists ignore it: a tick there still just means "have it".)
    quantity = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "card_set", "card_key"], name="unique_checklist_entry"),
        ]
        indexes = [
            models.Index(fields=["user", "card_set"]),
        ]

    def __str__(self):
        return f"{self.user.username}: {self.card_set}/{self.card_key}"


class CustomCollection(models.Model):
    """A customer's free-form collection ("Trade binder", "Favourite art"). 2026-11-04, Michael: Sets, Pokedex,
    My Pokemon and custom collections are counted SEPARATELY -- no shared data, so each gives a true figure."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="custom_collections")
    name = models.CharField(max_length=60)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user_id}: {self.name}"


class CustomCollectionItem(models.Model):
    collection = models.ForeignKey(CustomCollection, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey("PokemonProduct", on_delete=models.CASCADE, related_name="custom_collection_items")
    quantity = models.PositiveIntegerField(default=1)
    value_when_added = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    price_paid = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["collection", "product"], name="unique_custom_collection_item")]
        ordering = ["-added_at"]


class SetCompletionEvent(models.Model):
    """
    One row = one customer hit 100% on one tier of one set, for the first
    time. Powers the Wall of Honour (see products/completion.py for the
    tier definitions and the actual percentage math). Created automatically
    by checklist_toggle the moment a check pushes a tier to complete --
    never created directly, never updated after creation, so the
    completed_at timestamp always reflects the FIRST time they got there
    even if they later uncheck something and re-complete it.

    card_set mirrors ChecklistEntry's pattern (CardSet.code as a plain
    string, not an FK) for the same reason: a completion record should
    survive a catalog resync.
    """
    TIER_CHOICES = [
        ("broke_base", "Broke Base"),
        ("base_set", "Base Set"),
        ("special_set_base", "Special Set Base"),
        ("master_set", "Master Set"),
        ("complete_set", "Complete Set"),
    ]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="set_completions")
    card_set = models.CharField(max_length=20, help_text="CardSet.code, e.g. 'ASC', 'TK22'")
    tier = models.CharField(max_length=20, choices=TIER_CHOICES)
    completed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "card_set", "tier"], name="unique_set_completion_event"),
        ]
        indexes = [
            models.Index(fields=["card_set", "tier"]),
            models.Index(fields=["-completed_at"]),
        ]
        ordering = ["-completed_at"]

    def __str__(self):
        return f"{self.user.username}: {self.card_set} -- {self.get_tier_display()}"


class PokedexCollectionEntry(models.Model):
    """
    One row = one customer has marked one exact card/variant (a single
    PokemonProduct row) as owned in their personal Pokedex collection.

    Michael, 2026-08-02: deliberately a SEPARATE feature from ChecklistEntry
    / set completion -- "I want to be able to select the card or Variant of
    Card, add to a separate PokeDex collection, not tie in into Checklist,
    that was the one issue I had with pkmn.gg version. I want to track my
    Poke Dex separate to rest of my collection." So a Pokemon "counts" as
    caught on the Pokedex the moment ANY one of its cards has a row here,
    independent of whatever's checked on that card's set Checklist -- the
    two features share no data.

    Uses a direct FK to PokemonProduct (unlike ChecklistEntry's string-based
    card_set/card_key) since a Pokedex entry is inherently about one exact
    physical print a customer says they own, not an abstract per-set card
    slot that needs to survive a catalog resync the same way a checklist
    tick does.
    """
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="pokedex_entries")
    product = models.ForeignKey(PokemonProduct, on_delete=models.CASCADE, related_name="pokedex_entries")
    added_at = models.DateTimeField(auto_now_add=True)
    # Michael, 2026-08-04: tag-team cards ("Pheromosa & Buzzwole GX") depict
    # TWO Pokemon on one physical card/product row. Final decision after
    # testing the "both species always get credit" behaviour live: "if you
    # select a card on a page for a pokemon, that selection must be for that
    # pokemon only, not bleed into the other pokemon on the tag team card" --
    # i.e. catching this card from Pheromosa's page credits ONLY Pheromosa;
    # catching the SAME physical card again from Buzzwole's page is a
    # separate, independent action that credits Buzzwole. This field records
    # which of the (up to two) species this particular catch was for, so the
    # same product can have zero, one, or two rows for the same user -- one
    # per species it's been caught for. Null only for rows written before
    # this field existed; those were backfilled to the product's primary
    # pokedex_number in the migration that added this field.
    caught_for_pokedex_number = models.IntegerField(null=True, blank=True)
    # 2026-11-29, Michael: capture MULTIPLES of the same print (per variant, no gross total). Existing rows = 1.
    quantity = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "product", "caught_for_pokedex_number"], name="unique_pokedex_entry_per_species"),
        ]
        indexes = [
            models.Index(fields=["user"]),
        ]

    def __str__(self):
        return f"{self.user.username}: {self.product.name} (product #{self.product_id})"


# -- Monthly update email: restocks & announcements (2026-09-03) -----------
# Michael: "Can you build a simple addition to task that i can access that i
# can add any rstock or announcement on a specific day, so when we run the
# month scheduled task, we can use the info to build the email?" -- lets
# Michael log a restock or general announcement from Django admin (no new
# frontend needed), tagged with the date it counts toward. The monthly
# digest command (send_monthly_update_email) pulls whatever falls in the
# current month alongside the auto-detected new sets, so the email isn't
# limited to just "sets added this month" anymore.
class SiteAnnouncement(models.Model):
    KIND_CHOICES = [
        ("restock", "Restock"),
        ("announcement", "Announcement"),
    ]
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default="announcement")
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True, help_text="Optional extra detail shown under the title in the email.")
    date = models.DateField(default=timezone.localdate, help_text="Which month this counts toward in the monthly update email -- doesn't have to be today's date.")
    product = models.ForeignKey(
        PokemonProduct, on_delete=models.SET_NULL, null=True, blank=True, related_name="announcements",
        help_text="Optional -- link this to a specific product so the email can point straight at it.",
    )
    # 2026-09-03, Michael: "dropdown for which set" -- optional alternative
    # to `product` above for restocks that are about a whole set rather
    # than one specific product. `product`, if set, still wins for the
    # email link (see send_monthly_update_email.py).
    card_set = models.ForeignKey(
        CardSet, on_delete=models.SET_NULL, null=True, blank=True, related_name="announcements",
        help_text="Optional -- which set this is about, if not a specific product. Used for the email link when no product is linked.",
    )
    link_url = models.URLField(max_length=500, blank=True, help_text="Optional link if this isn't about one specific product or set (e.g. the Community page).")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date"]

    def __str__(self):
        return f"[{self.get_kind_display()}] {self.title} ({self.date})"


# -- Bundle Opportunities: stock-based tier-completion scanner (2026-09-11) -
# Michael: "I want to have the checklist import to bundles, where it can go
# through the stock and then tell me when i can create bundles of any one
# of the set variants from the sets (must be 90% complete) before it shows.
# When i accept it gives me a print out of the cards available so i can put
# it up on the site." This is a STAFF tool, separate from the customer-
# facing Checklist -- it scores each CardSet's own IN-STOCK products
# against the exact same tier ladder (products/completion.py) that a
# customer's checklist is scored against, using
# products.completion.get_set_stock_keys() as the "owned" set instead of a
# real ChecklistEntry set. Feeds Michael's EXISTING `bundle_stock_entry`
# admin tool (category='bundles' PokemonProduct rows) -- this model doesn't
# create or manage bundle products itself, it only tracks which (set, tier)
# opportunities Michael has already acted on so the scan doesn't keep
# re-surfacing them.
#
# One row = Michael clicked Accept on one (set, tier) opportunity. Created
# only by the accept endpoint, never by the scan itself (a qualifying
# opportunity that hasn't been accepted yet has NO row here -- the scan
# computes those live from stock on every request, it isn't a queue). Once
# accepted, permanent -- confirmed via AskUserQuestion, 2026-09-11: "Yes,
# mark it done (Recommended)" -- even if stock later drops back below the
# threshold, this stays marked so it never reappears.
#
# card_set is a plain CardSet.code string (not an FK), matching
# ChecklistEntry/SetCompletionEvent's own convention -- see
# SetCompletionEvent's docstring for why (survives a catalog resync).
#
# tier choices intentionally include "full_master", unlike
# SetCompletionEvent.TIER_CHOICES (that omission is pre-existing/unrelated
# to this feature, not touched here) -- Bundle Opportunities scans every
# rung of the real ladder including the top one.
class BundleOpportunity(models.Model):
    TIER_CHOICES = [
        ("broke_base", "Broke Base"),
        ("base_set", "Base Set"),
        ("special_set_base", "Special Set Base"),
        ("master_set", "Master Set"),
        ("full_master", "Full Master"),
        ("complete_set", "Complete Set"),
    ]
    card_set = models.CharField(max_length=20, help_text="CardSet.code, e.g. 'PBL', 'TT22'")
    tier = models.CharField(max_length=20, choices=TIER_CHOICES)
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="bundle_opportunities_accepted"
    )
    accepted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["card_set", "tier"], name="unique_bundle_opportunity"),
        ]
        indexes = [
            models.Index(fields=["card_set", "tier"]),
        ]
        ordering = ["-accepted_at"]

    def __str__(self):
        return f"{self.card_set} -- {self.get_tier_display()} (accepted {self.accepted_at:%Y-%m-%d})"


# -- Stock movement ledger (2026-10-05) -------------------------------------
# Michael: "add a stock tracker on each card -- stock loaded total, current
# stock, stock on order, stock in carts ... a full history of each card,
# helps track my best sellers and then we can also follow trends."
# Every change made through the Stock Entry tools (save, wipe, delete,
# +Played, bundle stock) appends one row here. "Loaded total" on the Stock
# Entry page = sum of the positive deltas; the rows themselves are the
# per-card history. Sales/cart numbers are NOT stored here -- they're read
# live from OrderItem/CartItem/ManualInvoiceItem. source='opening' rows are
# written once by the backfill_stock_ledger command as a card's starting
# balance (current stock + units already sold) so history isn't blank.
class StockMovement(models.Model):
    SOURCE_CHOICES = [
        ("entry", "Stock Entry"),
        ("played", "Played copy added"),
        ("bundle", "Bundle stock"),
        ("wipe", "Wiped to 0"),
        ("opening", "Opening balance"),
        ("buyin", "Buying invoice"),
    ]
    product = models.ForeignKey(PokemonProduct, on_delete=models.CASCADE, related_name="stock_movements")
    delta = models.IntegerField(help_text="Change in stock (+ loaded, - removed/wiped).")
    stock_after = models.IntegerField()
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default="entry")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["product", "created_at"], name="products_st_product_5f1c2e_idx")]

    def __str__(self):
        return f"{self.product_id}:{self.delta:+d} -> {self.stock_after} ({self.source})"


def log_stock_movement(product_id, old_stock, new_stock, source="entry", user=None):
    """Append a ledger row if stock actually changed. Never raises -- the
    ledger is bookkeeping and must not break a stock save."""
    try:
        old_stock = int(old_stock or 0)
        new_stock = int(new_stock or 0)
        if old_stock == new_stock:
            return
        StockMovement.objects.create(
            product_id=product_id, delta=new_stock - old_stock, stock_after=new_stock,
            source=source, created_by=user if getattr(user, "pk", None) else None,
        )
    except Exception:
        pass
