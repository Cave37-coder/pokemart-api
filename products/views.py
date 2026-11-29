import re

from rest_framework import viewsets, filters
from django.db.models import Case, When, IntegerField, Value, Q
from rest_framework.permissions import IsAuthenticatedOrReadOnly, IsAdminUser
from django_filters.rest_framework import DjangoFilterBackend
from django_filters import rest_framework as django_filters
from .models import PokemonProduct, Category, PokemonType, SiteAnnouncement
from .serializers import PokemonProductSerializer, CategorySerializer, PokemonTypeSerializer, SiteAnnouncementSerializer


class PokemonProductFilter(django_filters.FilterSet):
    era = django_filters.CharFilter(field_name='card_set__era__code', lookup_expr='iexact')
    card_set = django_filters.CharFilter(method='filter_card_set')
    energy_type = django_filters.CharFilter(field_name='pokemon_types__name', lookup_expr='iexact')
    supertype = django_filters.CharFilter(field_name='supertype', lookup_expr='icontains')
    rarity = django_filters.CharFilter(field_name='rarity', lookup_expr='iexact')
    sealed_set = django_filters.CharFilter(field_name='sealed_set_name', lookup_expr='iexact')
    sealed_type = django_filters.CharFilter(field_name='card_subtypes', lookup_expr='iexact')
    category_slug = django_filters.CharFilter(field_name='category__slug', lookup_expr='iexact')
    def filter_card_set(self, queryset, name, value):
        # Home set OR a set this card is shared with (also_in_sets) -- e.g. the
        # Black Bolt / White Flare Energy cards show up under both.
        shared = PokemonProduct.objects.filter(also_in_sets__code__iexact=value).values('id')
        return queryset.filter(Q(card_set__code__iexact=value) | Q(id__in=shared))

    # Tag-team cards ("Pikachu & Zekrom-GX") carry the second Pokemon's dex
    # number in pokedex_number_2 -- ?pokedex=0644 should surface that card
    # too, not just cards where Zekrom is the PRIMARY (pokedex_number) one.
    pokedex = django_filters.NumberFilter(method='filter_pokedex')
    card_number = django_filters.NumberFilter(field_name='card_number', lookup_expr='exact')
    subtype = django_filters.CharFilter(method='filter_subtype')
    min_price = django_filters.NumberFilter(field_name='price', lookup_expr='gte')
    max_price = django_filters.NumberFilter(field_name='price', lookup_expr='lte')
    in_stock = django_filters.BooleanFilter(field_name='stock', method='filter_in_stock')
    legal_standard = django_filters.BooleanFilter(field_name='legal_standard', method='filter_legal_standard')
    legality = django_filters.CharFilter(method='filter_legality')
    prize_pack_series = django_filters.CharFilter(field_name='prize_pack_series', lookup_expr='icontains')

    # Card "mechanic" tokens (Michael, 2026-11-02: EX, GX, V, VMAX, VSTAR and V-UNION all have to be
    # searchable). The old filter was a case-INSENSITIVE substring on card_subtypes, so "EX" (2008-2016
    # cards) and "ex" (Scarlet & Violet / Mega era) returned the very same cards, "V" also swept in VMAX /
    # VSTAR / V-UNION, and V-UNION had no button at all. These tokens are now matched as a whole word in
    # the card NAME (case-sensitive for EX vs ex), which is how Pokemon prints them: "Charizard EX",
    # "Mega Golisopod ex", "Pikachu & Zekrom-GX", "Zacian V", "Zacian VMAX", "Arceus VSTAR", "Zacian V-UNION".
    _MECHANIC_TOKENS = {'EX', 'ex', 'GX', 'V', 'VMAX', 'VSTAR', 'V-UNION'}

    def filter_subtype(self, queryset, name, value):
        value = (value or '').strip()
        if value in self._MECHANIC_TOKENS:
            # plain "V" must NOT also match V-UNION / VMAX / VSTAR, so it is only followed by space or end
            tail = r'($|\s)' if value == 'V' else r'($|[\s-])'
            pattern = r'(^|[\s-])' + re.escape(value) + tail
            return queryset.filter(name__regex=pattern)
        return queryset.filter(card_subtypes__icontains=value)

    def filter_pokedex(self, queryset, name, value):
        return queryset.filter(Q(pokedex_number=value) | Q(pokedex_number_2=value))

    def filter_in_stock(self, queryset, name, value):
        if value:
            return queryset.filter(stock__gt=0)
        return queryset

    def filter_legal_standard(self, queryset, name, value):
        if value:
            return queryset.filter(legal_standard=True)
        return queryset

    def filter_legality(self, queryset, name, value):
        # Drives the Browse Cards dropdown: All formats / Standard 2026
        # (H/I/J) / Expanded / Rotated -- SV era (G) / Rotated -- SwSh era
        # (F). rotated_g/rotated_f filter on the ACTUAL mark value (per-card
        # regulation_mark, falling back to card_set.regulation_mark when
        # blank) rather than a legal/illegal boolean -- useful as a standalone
        # "show me G-marked stock" filter for clearance, distinct from
        # legal_standard.
        if value == 'standard':
            return queryset.filter(legal_standard=True)
        elif value == 'expanded':
            return queryset.filter(legal_expanded=True)
        elif value == 'rotated_g':
            return queryset.filter(
                Q(regulation_mark='G') | (Q(regulation_mark='') & Q(card_set__regulation_mark='G'))
            )
        elif value == 'rotated_f':
            return queryset.filter(
                Q(regulation_mark='F') | (Q(regulation_mark='') & Q(card_set__regulation_mark='F'))
            )
        return queryset

    class Meta:
        model = PokemonProduct
        fields = ['era', 'card_set', 'energy_type', 'supertype', 'rarity', 'category', 'min_price', 'max_price', 'in_stock', 'subtype', 'legal_standard', 'legality', 'card_number', 'prize_pack_series']


class CardSearchFilter(filters.SearchFilter):
    """DRF search plus an HP shortcut (Michael, 2026-10-18: "expand the scope of the
    search function to include attacks, HP, Abilities and Attack names").

    "HP 30", "hp30", "30hp" or "hp:30" filter to cards with exactly 30 HP; any
    other words still search the normal fields (name, set, artist, attack and
    ability names ...), so "hp 120 water" works too. A bare number keeps its old
    meaning (card / dex number) so plain number searches aren't flooded."""
    _HP_ATTACHED = re.compile(r'^(?:hp[:=]?(\d{1,4})|(\d{1,4})hp)$', re.IGNORECASE)

    def _split(self, request):
        raw = super().get_search_terms(request)
        hps, rest, i = [], [], 0
        while i < len(raw):
            t = raw[i]
            m = self._HP_ATTACHED.match(t)
            if m:
                hps.append(int(m.group(1) or m.group(2))); i += 1; continue
            if t.lower() in ('hp', 'hp:', 'hp=') and i + 1 < len(raw) and raw[i + 1].isdigit():
                hps.append(int(raw[i + 1])); i += 2; continue
            if t.isdigit() and i + 1 < len(raw) and raw[i + 1].lower() == 'hp':
                hps.append(int(t)); i += 2; continue
            rest.append(t); i += 1
        return hps, rest

    def get_search_terms(self, request):
        return self._split(request)[1]

    def filter_queryset(self, request, queryset, view):
        for hp in self._split(request)[0]:
            queryset = queryset.filter(hp=hp)
        return super().filter_queryset(request, queryset, view)


class PokemonProductViewSet(viewsets.ModelViewSet):
    queryset = PokemonProduct.objects.filter(is_active=True).select_related(
        'category', 'card_set', 'card_set__era'
    ).prefetch_related('pokemon_types')
    serializer_class = PokemonProductSerializer
    filter_backends = [DjangoFilterBackend, CardSearchFilter, filters.OrderingFilter]
    filterset_class = PokemonProductFilter
    # NOTE: "=" prefix on the numeric fields switches DRF's SearchFilter from
    # its default icontains to an exact match for that field. Without it,
    # typing "25" into the search box matched every card whose dex/card
    # number CONTAINED "25" as a substring -- 125, 225, 251-259, etc (715
    # rows instead of the 178 that are actually #25) -- confirmed via
    # verify_search_fixes.py on 2026-08-03.
    # 2026-10-18: + ability and attack NAMES (short fields, so no flood of matches from
    # long rules text). HP is handled by CardSearchFilter ("HP 30").
    search_fields = ['name', 'card_set__name', 'sealed_set_name', 'description', 'artist', '=pokedex_number', '=pokedex_number_2', '=card_number',
                     'ability_name', 'ability_2_name', 'attack_1_name', 'attack_2_name', 'attack_3_name']
    # Michael, 2026-09-29: "sorting order must be done on release date of
    # set, the pokemon are all over the place!" -- root cause: DRF's
    # OrderingFilter silently DROPS any ?ordering= field that isn't in this
    # whitelist. The Pokedex/Collections pages request
    # ?ordering=card_set__release_date,card_number,variant_sort (see
    # getAllCardsForPokedex in both pokedex/[id]/page.tsx and
    # collections/[id]/page.tsx), but card_set__release_date and
    # variant_sort weren't whitelisted here -- only card_number survived,
    # so cards sorted by card number ACROSS every set mixed together with
    # zero grouping by release date. The `ordering` Meta-style default two
    # lines below was never the problem (that one applies fine when no
    # explicit ?ordering= is given); it's only the explicit query param
    # path that goes through this whitelist. Added the two missing fields
    # so the same chronological ordering can be requested explicitly, not
    # just used as the unrequested default.
    #
    # 2026-09-29, round 2: "Sword & Shield sets are disaster" -- Michael's
    # screenshot of /cards?era=SWSH showed cards from CRZ (the base Crown
    # Zenith-style set) and CRZGG (its Trainer Gallery subset) interleaved
    # card-by-card even with card_set__release_date leading the sort. Root
    # cause: a Trainer Gallery/Shiny Vault/Classic Collection subset always
    # ships the SAME DAY as its parent set (confirmed against
    # sync_tcgcsv.py's own PTCGIO_IMAGE_SETS pairs -- BRS/BRSTG, ASR/ASRTG,
    # CRZ/CRZGG, SHF/SHFSV, HIF/HIFSV all share a release_date with their
    # sibling), so "order by release_date" doesn't actually separate them --
    # every one of their cards TIES on release_date and falls straight
    # through to card_number, which is where GG01/GG02/... (parsed down to
    # bare 1/2/...) collides with the parent set's own 001/002/... numbering.
    # Added card_set__code as the tiebreaker BETWEEN release_date and
    # card_number so same-day sibling sets stay fully grouped/contiguous
    # even though neither of their real sort keys (date, number) can tell
    # them apart alone. This works because every one of these pairs follows
    # the same naming convention -- the subset's code is the parent code
    # PLUS a suffix ("CRZ" -> "CRZGG") -- so plain alphabetical sort always
    # puts the shorter parent code first, base set before its own subset,
    # with zero special-casing per set pair.
    ordering_fields = ['price', 'created_at', 'name', 'card_number', 'pokedex_number', 'card_set__release_date', 'card_set__code', 'variant_sort']
    ordering = ['-card_set__release_date', 'card_set__code', 'card_number', 'variant_sort']

    def get_queryset(self):
        qs = super().get_queryset()
        # Sealed product (supertype 'Sealed') only ever appears when explicitly asked for with ?supertype=Sealed
        # (the /sealed shop page) -- never in Browse Cards, Pokedex, set pages or search.
        if self.action == 'list' and (self.request.query_params.get('supertype') or '').strip().lower() != 'sealed':
            qs = qs.exclude(supertype='Sealed')
        # Accessories' Pile product rows (accessories/cart_link.py) are never listed as cards.
        if self.action == 'list':
            qs = qs.exclude(supertype='Accessory')
        return qs

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsAdminUser()]
        return [IsAuthenticatedOrReadOnly()]


class CategoryViewSet(viewsets.ModelViewSet):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsAdminUser()]
        return [IsAuthenticatedOrReadOnly()]


class PokemonTypeViewSet(viewsets.ModelViewSet):
    queryset = PokemonType.objects.all()
    serializer_class = PokemonTypeSerializer

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsAdminUser()]
        return [IsAuthenticatedOrReadOnly()]


# 2026-09-03, Michael: "add it to staff section of the site, like you did
# with the Orders" -- staff-only CRUD (list/create/update/delete) for
# restocks/announcements, feeding the new /staff/announcements dashboard.
# Unlike Category/PokemonType above, this is never publicly readable --
# it's purely an internal tool for building the monthly digest email.
class SiteAnnouncementViewSet(viewsets.ModelViewSet):
    queryset = SiteAnnouncement.objects.select_related('product', 'card_set').order_by('-date', '-created_at')
    serializer_class = SiteAnnouncementSerializer
    permission_classes = [IsAdminUser]


from collections import defaultdict
from datetime import date as date_type
from django.contrib.admin.views.decorators import staff_member_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.html import escape
from django.db import transaction
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
from django.db.models import Count
import json

from .models import PokemonProduct, CardSet, Era, StockMovement, log_stock_movement

ERA_ORDER = [
    'MEG', 'SV', 'SWSH', 'SM', 'XY', 'BW', 'HGSS', 'DP', 'EX',
    'WotCO', 'WotCL', 'WotCN', 'WotC', 'OTHER', 'PROMO',
]

ERA_LABELS = {
    'MEG':   'Mega Evolution',
    'SV':    'Scarlet & Violet',
    'SWSH':  'Sword & Shield',
    'SM':    'Sun & Moon',
    'XY':    'XY Era',
    'BW':    'Black & White',
    'HGSS':  'HG&SS',
    'DP':    'D&P / Platinum',
    'EX':    'EX Era',
    'WotCO': 'e-Card',
    'WotCL': 'Legendary',
    'WotCN': 'Neo',
    'WotC':  'WotC Base',
    'OTHER': 'Special / Other',
    'PROMO': 'Promos',
}


@staff_member_required
def stock_entry(request):
    selected_set_code = request.GET.get('set', '')

    all_sets = sorted(
        list(
            CardSet.objects
            .select_related('era')
            .annotate(card_count=Count('products', distinct=True) + Count('shared_products', distinct=True))
        ),
        key=lambda s: s.release_date if isinstance(s.release_date, date_type) else date_type(1900, 1, 1),
        reverse=True
    )

    cards = []
    if selected_set_code:
        cards = list(
            PokemonProduct.objects
            .filter(card_set__code=selected_set_code, is_active=True)
            .select_related('card_set')
            .order_by('card_number', 'variant_sort')
            .values('id', 'name', 'card_number', 'variant_sort', 'variant_override', 'rarity', 'stock', 'price', 'condition', 'tcgcsv_product_id')
        )
        VALID_VARIANTS = {'N','H','RH','FE','PB','MB','LB','FB','QB','UB','DB','TR','SE','PBP','MBP','CC','TT','HR-EX','EX','GX','V','VMAX','VSTAR','RR','RAD','CH','DE','DEH','CI','TI','ST'}
        for c in cards:
            vs = c.get('variant_override') or ''
            c['var_label'] = vs if vs in VALID_VARIANTS else 'N'
        tracker = _stock_tracker_totals([c['id'] for c in cards])
    else:
        tracker = {}

    # Build grouped dropdown
    sets_with_cards = [s for s in all_sets if s.card_count > 0]
    sets_empty      = [s for s in all_sets if s.card_count == 0]

    by_era = defaultdict(list)
    for s in sets_with_cards:
        era = s.era.code if s.era else 'OTHER'
        by_era[era].append(s)

    options_html = '<option value="">-- Choose a set --</option>'

    for era_code in ERA_ORDER:
        era_sets = by_era.get(era_code, [])
        if not era_sets:
            continue
        era_label = ERA_LABELS.get(era_code, era_code)
        options_html += f'<optgroup label="{era_label}">'
        for s in era_sets:
            sel = 'selected' if s.code == selected_set_code else ''
            release = str(s.release_date) if s.release_date else ''
            release_label = f' - {release}' if release else ''
            options_html += f'<option value="{s.code}" {sel}>[{s.code}] {s.name} ({s.card_count}){release_label}</option>'
        options_html += '</optgroup>'

    # Any era not in ERA_ORDER
    other_eras = set(by_era.keys()) - set(ERA_ORDER)
    if other_eras:
        options_html += '<optgroup label="Other">'
        for era_code in sorted(other_eras):
            for s in by_era[era_code]:
                sel = 'selected' if s.code == selected_set_code else ''
                release = str(s.release_date) if s.release_date else ''
                options_html += f'<option value="{s.code}" {sel}>[{s.code}] {s.name} ({s.card_count})</option>'
        options_html += '</optgroup>'

    # Empty sets at bottom
    if sets_empty:
        options_html += '<optgroup label="Empty Sets">'
        for s in sets_empty:
            sel = 'selected' if s.code == selected_set_code else ''
            options_html += f'<option value="{s.code}" {sel}>[{s.code}] {s.name}</option>'
        options_html += '</optgroup>'

    cards_html = ''
    cards_top = ''
    if cards:
        selected_set = next((s for s in all_sets if s.code == selected_set_code), None)
        set_name = selected_set.name if selected_set else selected_set_code
        total = len(cards)
        in_stock = sum(1 for c in cards if c['stock'] > 0)
        total_units = sum(c['stock'] for c in cards)

        VAR_COLORS = {
            'N':   '#e8e8e8;color:#333',
            'H':   '#fff3cd;color:#856404',
            'RH':  '#e8e4ff;color:#4c3d99',
            'PB':  '#d4edda;color:#155724',
            'MB':  '#6f42c1;color:#fff',
            'LB':  '#f8d7da;color:#721c24',
            'FB':  '#cce5ff;color:#004085',
            'QB':  '#fff3cd;color:#856404',
            'UB':  '#d6d8d9;color:#1b1e21',
            'DB':  '#343a40;color:#fff',
            'TR':  '#dc3545;color:#fff',
            'SE':  '#fd7e14;color:#fff',
            'PBP': '#20c997;color:#fff',
            'MBP': '#6610f2;color:#fff',
            'CC':  '#17a2b8;color:#fff',
            'TT':  '#ff6b35;color:#fff',
            'HR-EX': '#c026d3;color:#fff',
            'EX':    '#ca8a04;color:#fff',
            'GX':    '#2563eb;color:#fff',
            'V':     '#111827;color:#fff',
            'VMAX':  '#e11d48;color:#fff',
            'VSTAR': '#facc15;color:#422006',
            'RR':    '#db2777;color:#fff',
            'RAD':   '#b45309;color:#fff',
        }

        rows = ''
        for card in cards:
            var = card.get('var_label') or card.get('variant_override') or 'N'
            var_style = VAR_COLORS.get(var, '#e8e8e8;color:#333')
            price = float(card['price'] or 0)
            tk = tracker.get(card['id'], {'loaded': 0, 'sold': 0, 'on_order': 0, 'in_carts': 0})
            card_num = str(card['card_number']).zfill(3) if card['card_number'] is not None else '???'
            rows += f'''<tr style="scroll-margin-top:120px">
              <td style="font-family:monospace;color:#888;font-size:15px;padding:12px 14px">#{card_num}</td>
              <td style="font-size:15px;padding:12px 14px;font-weight:500">{card["name"]}</td>
              <td style="padding:12px 14px"><span style="background:{var_style};padding:4px 12px;border-radius:10px;font-size:14px;font-weight:700">{var}</span></td>
              <td style="font-size:13px;color:#888;padding:12px 14px">{card["rarity"] or ""}</td>
              <td style="color:#ff6b35;font-weight:600;font-size:15px;padding:12px 14px">R {price:.2f}</td>
              <td style="color:#2563eb;font-size:14px;padding:12px 8px;text-align:center" title="Total loaded (ledger)">{tk["loaded"]}</td>
              <td style="color:#059669;font-size:14px;padding:12px 8px;text-align:center" title="Sold (Complete orders + manual invoices)">{tk["sold"]}</td>
              <td style="color:{"#d97706" if tk["on_order"] else "#bbb"};font-size:14px;font-weight:{"700" if tk["on_order"] else "400"};padding:12px 8px;text-align:center" title="On open orders (not Complete/Cancelled)">{tk["on_order"]}</td>
              <td style="color:{"#7c3aed" if tk["in_carts"] else "#bbb"};font-size:14px;font-weight:{"700" if tk["in_carts"] else "400"};padding:12px 8px;text-align:center" title="In customer carts">{tk["in_carts"]}</td>
              <td style="color:#111;font-size:16px;font-weight:700;padding:12px 14px">{card["stock"]}</td>
              <td style="padding:12px 14px"><input type="number" class="qty" data-id="{card["id"]}" data-orig="{card["stock"]}"
                         min="0" placeholder="-" style="width:90px;padding:8px;border:1px solid #ddd;border-radius:4px;text-align:center;font-size:16px;font-weight:600"
                         oninput="this.style.borderColor=this.value!==''?'#10B981':'#ddd'"></td>
              <td style="padding:12px 14px;white-space:nowrap">
                <button onclick="delProd({card['id']},this)" style="background:#dc3545;color:#fff;border:none;border-radius:3px;padding:4px 10px;cursor:pointer;font-size:14px;line-height:1.6">✕</button>
                <button onclick="addPlayed({card['id']},{card['tcgcsv_product_id'] or 'null'},{card['price']},this)" style="background:#f59e0b;color:#fff;border:none;border-radius:3px;padding:4px 10px;cursor:pointer;font-size:11px;line-height:1.6;margin-left:4px">+Played</button>
                <button onclick="showHist({card['id']},this)" style="background:#2563eb;color:#fff;border:none;border-radius:3px;padding:4px 10px;cursor:pointer;font-size:11px;line-height:1.6;margin-left:4px">History</button>
              </td>
            </tr>
            <tr id="hist-row-{card['id']}" style="display:none;background:#eff6ff"><td colspan="12" style="padding:10px 18px;font-size:12px" id="hist-body-{card['id']}"></td></tr>
            <tr id="played-row-{card['id']}" style="display:none;background:#fffbeb">
              <td colspan="2" style="padding:6px 14px;font-size:12px;color:#92400e">↳ Add played copy of <strong>{card["name"]}</strong></td>
              <td style="padding:6px 14px">
                <select id="cond-{card['id']}" style="padding:5px 8px;border:1px solid #f59e0b;border-radius:4px;font-size:13px;font-weight:700">
                  <option value="LP">LP "” Lightly Played</option>
                  <option value="MP">MP "” Moderately Played</option>
                  <option value="HP">HP "” Heavily Played</option>
                  <option value="DMG">DMG "” Damaged</option>
                </select>
              </td>
              <td></td>
              <td style="padding:6px 14px;font-size:12px;color:#92400e" id="played-price-{card['id']}">R {price:.2f}</td>
              <td colspan="4"></td>
              <td style="padding:6px 14px;font-size:12px;color:#888">0</td>
              <td style="padding:6px 14px">
                <input type="number" id="played-qty-{card['id']}" min="1" value="1" placeholder="Qty"
                  style="width:70px;padding:6px;border:1px solid #f59e0b;border-radius:4px;font-size:14px;font-weight:600;text-align:center">
              </td>
              <td style="padding:6px 14px">
                <button onclick="savePlayed({card['id']},{card['price']})" style="background:#10B981;color:#fff;border:none;border-radius:4px;padding:6px 14px;cursor:pointer;font-size:13px;font-weight:700">Save</button>
                <button onclick="document.getElementById('played-row-{card['id']}').style.display='none'" style="background:#6b7280;color:#fff;border:none;border-radius:4px;padding:6px 10px;cursor:pointer;font-size:12px;margin-left:4px">✕</button>
              </td>
            </tr>'''

        cards_top = f'''
<div style="display:flex;gap:12px;margin-bottom:8px;flex-wrap:wrap">
  <div style="background:#fff;border-radius:8px;padding:12px 16px;box-shadow:0 1px 4px #0001;flex:1">
    <div style="font-size:22px;font-weight:700;color:#ff6b35">{total}</div>
    <div style="font-size:11px;color:#888">Total Cards</div>
  </div>
  <div style="background:#fff;border-radius:8px;padding:12px 16px;box-shadow:0 1px 4px #0001;flex:1">
    <div style="font-size:22px;font-weight:700;color:#ff6b35">{in_stock}</div>
    <div style="font-size:11px;color:#888">In Stock</div>
  </div>
  <div style="background:#fff;border-radius:8px;padding:12px 16px;box-shadow:0 1px 4px #0001;flex:1">
    <div style="font-size:22px;font-weight:700;color:#ff6b35">{total_units}</div>
    <div style="font-size:11px;color:#888">Total Units</div>
  </div>
  <div style="background:#fff;border-radius:8px;padding:12px 16px;box-shadow:0 1px 4px #0001;flex:1">
    <a href="/api/stock/print/?set={selected_set_code}" target="_blank"
       style="display:block;background:#ff6b35;color:#fff;text-align:center;padding:10px;border-radius:6px;font-weight:700;text-decoration:none;font-size:13px">
      Print Count Sheet
    </a>
  </div>
  <div style="background:#fff;border-radius:8px;padding:12px 16px;box-shadow:0 1px 4px #0001;flex:1">
    <a href="/api/stock/dividers/?set={selected_set_code}" target="_blank"
       style="display:block;background:#333;color:#fff;text-align:center;padding:10px;border-radius:6px;font-weight:700;text-decoration:none;font-size:13px">
      Divider Tabs
    </a>
  </div>
  <div style="background:#fff;border-radius:8px;padding:12px 16px;box-shadow:0 1px 4px #0001;flex:2">
    <div style="font-size:20px;font-weight:800;color:#ff6b35">{set_name}</div>
    <div style="font-size:12px;color:#888;margin-top:2px">[{selected_set_code}] - {selected_set_code}</div>
  </div>
</div>

<div id="msg"></div>

<div style="background:#fff;border-bottom:1px solid #eee;padding:10px 16px;display:flex;justify-content:space-between;align-items:center;margin-bottom:0">
  <div style="font-size:13px;color:#666">Enter quantities - only changed rows saved</div>
  <div>
    <button onclick="wipeSet()" style="background:#EF4444;color:#fff;border:none;padding:10px 20px;border-radius:6px;font-size:13px;cursor:pointer;margin-right:8px">Wipe to 0</button>
    <button onclick="saveStock()" style="background:#10B981;color:#fff;border:none;padding:10px 28px;border-radius:6px;font-size:14px;font-weight:700;cursor:pointer">Save Stock</button>
  </div>
</div>
'''

        cards_html = f'''
<table id="stockTable" style="width:100%;border-collapse:collapse;background:#fff;box-shadow:0 1px 4px #0001;margin-top:0">
<thead>
  <tr style="background:#f8f8f8">
    <th style="text-align:left;padding:12px 14px;font-size:13px;color:#666;border-bottom:1px solid #eee" width="70">Card #</th>
    <th style="text-align:left;padding:12px 14px;font-size:13px;color:#666;border-bottom:1px solid #eee">Name</th>
    <th style="text-align:left;padding:12px 14px;font-size:13px;color:#666;border-bottom:1px solid #eee" width="90">Variant</th>
    <th style="text-align:left;padding:12px 14px;font-size:13px;color:#666;border-bottom:1px solid #eee" width="120">Rarity</th>
    <th style="text-align:left;padding:12px 14px;font-size:13px;color:#666;border-bottom:1px solid #eee" width="100">Price</th>
    <th style="text-align:center;padding:12px 8px;font-size:12px;color:#2563eb;border-bottom:1px solid #eee" width="60" title="Total stock ever loaded (ledger)">Loaded</th>
    <th style="text-align:center;padding:12px 8px;font-size:12px;color:#059669;border-bottom:1px solid #eee" width="60" title="Sold: Complete orders + manual invoices">Sold</th>
    <th style="text-align:center;padding:12px 8px;font-size:12px;color:#d97706;border-bottom:1px solid #eee" width="60" title="On open orders (not Complete/Cancelled)">On Order</th>
    <th style="text-align:center;padding:12px 8px;font-size:12px;color:#7c3aed;border-bottom:1px solid #eee" width="60" title="In customer carts">In Carts</th>
    <th style="text-align:left;padding:12px 14px;font-size:13px;color:#111;border-bottom:1px solid #eee" width="80">Current</th>
    <th style="text-align:left;padding:12px 14px;font-size:13px;color:#666;border-bottom:1px solid #eee" width="120">New Qty</th>
    <th width="60"></th>
  </tr>
</thead>
<tbody>{rows}</tbody>
</table>

<script>
const SET_CODE = "{selected_set_code}";
// Keep the column header row pinned just below the frozen top block, whatever height that block is
function pinHeader(){{var b=document.getElementById("stockBar");if(b)document.documentElement.style.setProperty("--bar-h",b.offsetHeight+"px");}}
pinHeader();window.addEventListener("resize",pinHeader);
if(window.ResizeObserver)new ResizeObserver(pinHeader).observe(document.getElementById("stockBar"));
function delProd(id,btn){{
  if(!confirm('Wipe stock to 0 for this card?'))return;
  fetch('/api/stock/delete/'+id+'/',{{method:'POST',headers:{{'X-CSRFToken':getCookie('csrftoken')}}}})
  .then(r=>r.json()).then(d=>{{
    if(d.success){{
      const row=btn.closest('tr');
      row.querySelector('td:nth-child(10)').textContent='0';
      showMsg('Stock wiped to 0',true);
    }}else alert('Failed to wipe stock');
  }});
}}
function getCookie(n){{const v='; '+document.cookie;const p=v.split('; '+n+'=');if(p.length===2)return p.pop().split(';').shift();return'';}}
function showMsg(t,ok){{
  const el=document.getElementById('msg');
  el.innerHTML='<div style="padding:12px;border-radius:6px;margin-bottom:12px;background:'+(ok?'#d1fae5':'#fee2e2')+';color:'+(ok?'#065f46':'#991b1b')+'">'+t+'</div>';
  setTimeout(()=>el.innerHTML='',4000);
}}
function saveStock(){{
  const inputs=[...document.querySelectorAll('.qty')].filter(i=>i.value.trim()!=='');
  if(!inputs.length){{showMsg('No quantities entered',false);return;}}
  const updates=inputs.map(i=>({{id:parseInt(i.dataset.id),stock:parseInt(i.value)}}));
  fetch('/api/stock/update/',{{method:'POST',headers:{{'Content-Type':'application/json','X-CSRFToken':getCookie('csrftoken')}},body:JSON.stringify({{updates}})}})
  .then(r=>r.json()).then(d=>{{
    if(d.ok){{showMsg('Saved '+d.updated+' cards!',true);inputs.forEach(i=>{{i.closest('tr').querySelector('td:nth-child(10)').textContent=i.value;i.value='';i.style.borderColor='#ddd';}});}}
    else showMsg('Error: '+d.error,false);
  }});
}}
function wipeSet(){{
  if(!confirm('Wipe all stock in {selected_set_code} to 0?'))return;
  fetch('/api/stock/wipe/',{{method:'POST',headers:{{'Content-Type':'application/json','X-CSRFToken':getCookie('csrftoken')}},body:JSON.stringify({{set_code:SET_CODE}})}})
  .then(r=>r.json()).then(d=>{{if(d.ok){{showMsg('Wiped '+d.count+' cards to 0',true);document.querySelectorAll('td:nth-child(10)').forEach(td=>td.textContent='0');}}}});
}}
function showHist(id,btn){{
  const row=document.getElementById('hist-row-'+id);
  if(row.style.display!=='none'){{row.style.display='none';return;}}
  const body=document.getElementById('hist-body-'+id);
  body.textContent='Loading...';row.style.display='table-row';
  fetch('/api/stock/history/'+id+'/').then(r=>r.json()).then(d=>{{
    if(!d.ok){{body.textContent='Failed to load history';return;}}
    let h='<div style="margin-bottom:6px"><strong>'+d.name+'</strong> &mdash; Current <b>'+d.stock+'</b> &middot; Loaded <b>'+d.loaded+'</b> &middot; Sold <b>'+d.sold+'</b> &middot; On order <b>'+d.on_order+'</b> &middot; In carts <b>'+d.in_carts+'</b></div>';
    if(!d.moves.length)h+='<div style="color:#888">No stock movements logged yet.</div>';
    else{{h+='<table style="width:auto;border-collapse:collapse;font-size:12px"><tr style="color:#666"><th style="text-align:left;padding:2px 12px 2px 0">When (SAST)</th><th style="padding:2px 12px">Change</th><th style="padding:2px 12px">Stock after</th><th style="text-align:left;padding:2px 12px">Source</th><th style="text-align:left;padding:2px 12px">By</th></tr>';
      d.moves.forEach(m=>{{h+='<tr><td style="padding:2px 12px 2px 0">'+m.when+'</td><td style="padding:2px 12px;text-align:center;color:'+(m.delta>0?'#059669':'#dc2626')+';font-weight:700">'+(m.delta>0?'+':'')+m.delta+'</td><td style="padding:2px 12px;text-align:center">'+m.after+'</td><td style="padding:2px 12px">'+m.source+'</td><td style="padding:2px 12px">'+m.by+'</td></tr>';}});
      h+='</table>';}}
    body.innerHTML=h;
  }}).catch(()=>{{body.textContent='Failed to load history';}});
}}
const COND_MULT = {{LP:0.80,MP:0.60,HP:0.35,DMG:0.20}};
function addPlayed(id,tcgId,basePrice,btn){{
  const row=document.getElementById('played-row-'+id);
  row.style.display=row.style.display==='none'?'table-row':'none';
  const sel=document.getElementById('cond-'+id);
  const priceEl=document.getElementById('played-price-'+id);
  function updatePrice(){{
    const mult=COND_MULT[sel.value]||0.80;
    priceEl.textContent='R '+(basePrice*mult).toFixed(2);
  }}
  sel.onchange=updatePrice;
  updatePrice();
}}
function savePlayed(nmId,basePrice){{
  const cond=document.getElementById('cond-'+nmId).value;
  const qty=parseInt(document.getElementById('played-qty-'+nmId).value)||1;
  const mult=COND_MULT[cond]||0.80;
  const price=(basePrice*mult).toFixed(2);
  fetch('/api/stock/played/',{{method:'POST',headers:{{'Content-Type':'application/json','X-CSRFToken':getCookie('csrftoken')}},
    body:JSON.stringify({{nm_product_id:nmId,condition:cond,stock:qty,price:parseFloat(price)}})
  }}).then(r=>r.json()).then(d=>{{
    if(d.ok){{showMsg('Played copy saved! ID: '+d.product_id+' - '+cond+' - R'+price+' - Qty '+qty,true);
      document.getElementById('played-row-'+nmId).style.display='none';
    }}else showMsg('Error: '+d.error,false);
  }});
}}
document.addEventListener('keydown',function(e){{
  if(e.key==='Enter'){{
    const inputs=[...document.querySelectorAll('.qty')];
    const idx=inputs.indexOf(document.activeElement);
    if(idx>=0&&idx<inputs.length-1){{e.preventDefault();inputs[idx+1].focus();inputs[idx+1].select();}}
  }}
}});
</script>'''

    html = f'''<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Stock Entry - PokeBulk SA</title>
<style>*{{box-sizing:border-box;margin:0;padding:0}}body{{font-family:Arial,sans-serif;background:#f5f5f5}}
tr:hover td{{background:#fafafa}}td{{padding:12px 14px;border-bottom:1px solid #f0f0f0;font-size:15px}}
select optgroup{{font-weight:700;color:#ff6b35}}
select option{{font-weight:400;color:#333}}
#stockTable thead th{{position:sticky;top:var(--bar-h,58px);z-index:90;background:#f8f8f8;box-shadow:0 1px 0 #ddd,0 3px 6px #0001}}</style>
</head><body>
<div style="background:#ff6b35;color:#fff;padding:12px 20px;margin-bottom:20px">
  <h1 style="font-size:18px;display:inline">Stock Entry - PokeBulk SA</h1>
  <a href="/admin/" style="color:#fff;text-decoration:none;font-size:13px;opacity:0.8;margin-left:20px">Back to Admin</a>
</div>
<div style="max-width:1200px;margin:0 auto;padding:0 16px">
 <div id="stockBar" style="position:sticky;top:0;z-index:100;background:#f5f5f5;padding-top:8px">
  <div style="background:#fff;border-radius:8px;padding:10px 16px;margin-bottom:8px;box-shadow:0 1px 4px #0001">
    <h2 style="font-size:15px;margin-bottom:6px;color:#333">Select a Set</h2>
    <form method="GET">
      <select name="set" onchange="this.form.submit()" style="width:100%;padding:10px;border:1px solid #ddd;border-radius:6px;font-size:14px">
        {options_html}
      </select>
    </form>
  </div>
  {cards_top}
 </div>
  {cards_html}
</div></body></html>'''

    return HttpResponse(html, content_type='text/html; charset=utf-8')


def _stock_tracker_totals(product_ids):
    """Per-card tracker numbers for the Stock Entry page (Michael,
    2026-10-05). Returns {product_id: {loaded, sold, on_order, in_carts}}.
    - loaded: sum of positive StockMovement deltas (ledger; see backfill)
    - sold: units on Complete ('invoiced') orders + non-cancelled manual invoices
    - on_order: units on orders not yet Complete and not Cancelled (these are
      already deducted from Current stock at checkout)
    - in_carts: units sitting in customers' carts right now"""
    from django.db.models import Sum
    from orders.models import OrderItem, CartItem, ManualInvoiceItem

    def agg(qs, field='quantity'):
        return {r['product_id']: r['t'] or 0 for r in qs.values('product_id').annotate(t=Sum(field))}

    ids = list(product_ids)
    loaded = agg(StockMovement.objects.filter(product_id__in=ids, delta__gt=0), 'delta')
    sold_o = agg(OrderItem.objects.filter(product_id__in=ids, order__status='invoiced'))
    sold_m = agg(ManualInvoiceItem.objects.filter(product_id__in=ids).exclude(invoice__status='cancelled'))
    on_order = agg(OrderItem.objects.filter(product_id__in=ids).exclude(order__status__in=['invoiced', 'cancelled']))
    in_carts = agg(CartItem.objects.filter(product_id__in=ids))
    return {
        i: {
            'loaded': loaded.get(i, 0),
            'sold': sold_o.get(i, 0) + sold_m.get(i, 0),
            'on_order': on_order.get(i, 0),
            'in_carts': in_carts.get(i, 0),
        } for i in ids
    }


@staff_member_required
def stock_history(request, product_id):
    """Full movement history + live tracker numbers for one card (JSON)."""
    p = get_object_or_404(PokemonProduct, id=product_id)
    t = _stock_tracker_totals([p.id])[p.id]
    moves = [
        {
            'when': m.created_at.astimezone(__import__('zoneinfo').ZoneInfo('Africa/Johannesburg')).strftime('%Y-%m-%d %H:%M'),
            'delta': m.delta, 'after': m.stock_after, 'source': m.get_source_display(),
            'by': m.created_by.username if m.created_by else '',
        }
        for m in p.stock_movements.select_related('created_by')[:200]
    ]
    return JsonResponse({'ok': True, 'name': p.name, 'stock': p.stock, **t, 'moves': moves})


@staff_member_required
def delete_product(request, product_id):
    if request.method == 'POST':
        try:
            p = PokemonProduct.objects.get(id=product_id)
            old_stock = p.stock
            p.stock = 0
            p.save(update_fields=['stock'])
            log_stock_movement(p.id, old_stock, 0, 'wipe', request.user)
            return JsonResponse({'success': True})
        except PokemonProduct.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Not found'}, status=404)
    return JsonResponse({'success': False}, status=405)


@staff_member_required
@require_POST
def stock_update(request):
    try:
        data = json.loads(request.body)
        updates = data.get('updates', [])
        products = {p.id: p for p in PokemonProduct.objects.filter(id__in=[u['id'] for u in updates])}
        to_update = []
        moves = []
        for u in updates:
            p = products.get(u['id'])
            if p:
                old_stock = p.stock
                p.stock = max(0, int(u['stock']))
                to_update.append(p)
                if p.stock != old_stock:
                    moves.append(StockMovement(
                        product_id=p.id, delta=p.stock - old_stock, stock_after=p.stock,
                        source='entry', created_by=request.user,
                    ))
        with transaction.atomic():
            PokemonProduct.objects.bulk_update(to_update, ['stock'])
            StockMovement.objects.bulk_create(moves)
        return JsonResponse({'ok': True, 'updated': len(to_update)})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)})


@staff_member_required
@require_POST
def stock_wipe(request):
    try:
        data = json.loads(request.body)
        set_code = data.get('set_code', '')
        qs = PokemonProduct.objects.filter(card_set__code=set_code)
        moves = [
            StockMovement(product_id=pid, delta=-s, stock_after=0, source='wipe', created_by=request.user)
            for pid, s in qs.filter(stock__gt=0).values_list('id', 'stock')
        ]
        count = qs.update(stock=0)
        StockMovement.objects.bulk_create(moves)
        return JsonResponse({'ok': True, 'count': count})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)})


@staff_member_required
def stock_print(request):
    set_code = request.GET.get('set', '')
    if not set_code:
        return HttpResponse('<h2>No set selected. Go back and choose a set first.</h2>')

    try:
        card_set = CardSet.objects.select_related('era').get(code=set_code)
    except CardSet.DoesNotExist:
        return HttpResponse(f'<h2>Set "{set_code}" not found.</h2>')

    cards = list(
        PokemonProduct.objects
        .filter(card_set__code=set_code, is_active=True)
        .order_by('card_number', 'variant_sort')
        .values('id', 'name', 'card_number', 'variant_sort', 'variant_override', 'rarity', 'stock', 'price')
    )
    VALID_VARIANTS = {'N','H','RH','FE','PB','MB','LB','FB','QB','UB','DB','TR','SE','PBP','MBP','CC','TT','HR-EX','EX','GX','V','VMAX','VSTAR','RR','RAD','CH','DE','DEH','CI','TI','ST'}
    for c in cards:
        vs = c.get('variant_override') or ''
        c['var_label'] = vs if vs in VALID_VARIANTS else 'N'

    VARIANT_LABEL = {
        'N': 'Normal', 'H': 'Holo', 'RH': 'Rev Holo', 'FE': '1st Edition',
        'PB': 'Poke Ball', 'MB': 'Master Ball', 'LB': 'Love Ball',
        'FB': 'Friend Ball', 'QB': 'Quick Ball', 'UB': 'Ultra Ball',
        'DB': 'Dusk Ball', 'TR': 'Team Rocket', 'SE': 'Secret',
        'PBP': 'PB Pattern', 'MBP': 'MB Pattern',
        'CC': 'Code Card', 'TT': 'Trick or Trade', 'HR-EX': 'Illustration Rare',
        'EX': 'Double Rare', 'GX': 'GX', 'V': 'V', 'VMAX': 'VMAX', 'VSTAR': 'VSTAR',
        'RR': 'Rainbow Rare', 'RAD': 'Radiant', 'CH': 'Cosmos Holo',
        'DE': 'Deck Exclusive', 'DEH': 'Deck Exclusive Holo', 'CI': 'Cracked Ice Holo', 'TI': 'Tinsel Holo', 'ST': '30th Stamp',
    }

    from itertools import groupby as igroup
    grouped = []
    for num, grp in igroup(cards, key=lambda c: c['card_number']):
        variants = list(grp)
        grouped.append(variants)

    # Round-robin the card groups across the 3 columns so the printed sheet
    # reads in true card-number sequence (row 1: cards 1,2,3 / row 2: cards 4,5,6...)
    # instead of the old block layout (col1: 1..N/3, col2: N/3+1..2N/3, col3: 2N/3+1..N).
    cols = [[], [], []]
    for i, g in enumerate(grouped):
        cols[i % 3].append(g)
    col_size = max(len(cols[0]), len(cols[1]), len(cols[2]))

    def render_group(variants):
        if variants is None:
            return '<td colspan="6" style="border-bottom:2px solid #eee"></td>'
        rows = ''
        for vi, card in enumerate(variants):
            var = card.get('var_label') or card.get('variant_override') or 'N'
            var_label = VARIANT_LABEL.get(var, var)
            num_str = str(card['card_number'] or '').zfill(3)
            name = card['name'] if vi == 0 else ''
            num_cell = f'<td class="num">{num_str}</td>' if vi == 0 else '<td class="num"></td>'
            name_cell = f'<td class="name">{name}</td>' if vi == 0 else f'<td class="name" style="color:#888;font-size:7px;padding-left:8px">{var_label}</td>'
            held = card.get('stock')
            held_str = str(held) if held is not None else '0'
            border = 'border-bottom:1px solid #eee;' if vi < len(variants)-1 else 'border-bottom:2px solid #ccc;'
            rows += f'<tr style="{border}">{num_cell}{name_cell}<td class="var">{var}</td><td class="box held-box"><div class="held-num">{held_str}</div></td><td class="box"></td><td class="box"></td></tr>'
        return rows

    max_rows = col_size
    rows_html = ''
    for i in range(max_rows):
        g1 = cols[0][i] if i < len(cols[0]) else None
        g2 = cols[1][i] if i < len(cols[1]) else None
        g3 = cols[2][i] if i < len(cols[2]) else None

        r1 = list(render_group(g1).split('</tr>') if g1 else [''])
        r2 = list(render_group(g2).split('</tr>') if g2 else [''])
        r3 = list(render_group(g3).split('</tr>') if g3 else [''])
        r1 = [r for r in r1 if r.strip()]
        r2 = [r for r in r2 if r.strip()]
        r3 = [r for r in r3 if r.strip()]
        max_v = max(len(r1), len(r2), len(r3), 1)

        bg = '#ffffff' if i % 2 == 0 else '#f9f9f9'
        for vi in range(max_v):
            c1 = (r1[vi] + '</tr>') if vi < len(r1) else '<tr><td colspan="6"></td></tr>'
            c2 = (r2[vi] + '</tr>') if vi < len(r2) else '<tr><td colspan="6"></td></tr>'
            c3 = (r3[vi] + '</tr>') if vi < len(r3) else '<tr><td colspan="6"></td></tr>'
            def inner(r):
                import re
                tds = re.findall(r'<td[^>]*>.*?</td>', r, re.DOTALL)
                return ''.join(tds)
            rows_html += f'<tr style="background:{bg}">{inner(c1)}<td class="div"></td>{inner(c2)}<td class="div"></td>{inner(c3)}</tr>\n'

    set_name = card_set.name
    era_name = card_set.era.name if card_set.era else ''
    release = str(card_set.release_date) if card_set.release_date else ''
    total_cards = len(cards)

    html = f'''<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Stock Count - {set_name}</title>
<style>
  @page {{ size: A4 landscape; margin: 13mm; }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{ width: 100%; height: 100%; }}
  body {{ font-family: Arial, sans-serif; font-size: 9.6px; color: #111; }}
  .header {{ display: flex; justify-content: space-between; align-items: center;
             border-bottom: 2px solid #ff6b35; padding-bottom: 5px; margin-bottom: 6px; }}
  .header h1 {{ font-size: 15.6px; color: #ff6b35; font-weight: 800; }}
  .header h2 {{ font-size: 12px; color: #333; }}
  .header-right {{ display: flex; gap: 16px; align-items: center; font-size: 9.6px; color: #666; }}
  .field {{ display: flex; flex-direction: column; gap: 2px; }}
  .field label {{ font-size: 8.4px; color: #999; text-transform: uppercase; }}
  .field .line {{ border-bottom: 1px solid #999; width: 100px; height: 14px; }}
  table {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
  thead th {{ background: #ff6b35; color: #fff; padding: 3px 4px;
              text-align: left; font-size: 8.4px; font-weight: 700; text-transform: uppercase; }}
  td {{ padding: 2px 3px; border-bottom: 1px solid #eee; vertical-align: middle; overflow: hidden; white-space: nowrap; }}
  td.num  {{ width: 26px; font-family: monospace; color: #888; font-size: 8.4px; }}
  td.name {{ font-weight: 600; font-size: 9.6px; overflow: hidden; text-overflow: ellipsis; }}
  td.var  {{ width: 18px; font-size: 8.4px; font-weight: 700; color: #ff6b35; text-align:center; }}
  td.box  {{ width: 36px; }}
  td.box::after {{ content:""; display:block; border:1px solid #aaa; border-radius:2px; height:18px; width:32px; margin:0 auto; }}
  td.held-box::after {{ content: none; }}
  .held-num {{ border:1px solid #ff6b35; border-radius:2px; height:18px; width:32px; margin:0 auto;
               display:flex; align-items:center; justify-content:center;
               font-size:8.4px; font-weight:700; color:#ff6b35; background:#fff5f0; }}
  td.div  {{ width: 6px; background: #f0f0f0; }}
  .footer {{ margin-top: 6px; border-top: 1px solid #ddd; padding-top: 4px;
             display: flex; justify-content: space-between; font-size: 8.4px; color: #aaa; }}
  .page-header {{ display: none; }}
  @media print {{
    .no-print {{ display: none !important; }}
    body {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    .page-header {{ display: block; position: running(header); font-size: 10.8px; color: #ff6b35; font-weight: 700; text-align: right; }}
    @page {{ @top-right {{ content: element(header); }} }}
  }}
</style>
</head>
<body>
<div class="page-header">{set_name} - {set_code}</div>

<div class="no-print" style="background:#ff6b35;color:#fff;padding:8px 14px;margin-bottom:10px;display:flex;gap:12px;align-items:center">
  <strong>PokeBulk Stock Count - {set_name}</strong>
  <button onclick="window.print()" style="background:#fff;color:#ff6b35;border:none;padding:5px 14px;border-radius:4px;font-weight:700;cursor:pointer">Print</button>
  <a href="/api/stock/entry/?set={set_code}" style="color:#fff;font-size:12px">Back</a>
</div>

<div class="header">
  <div>
    <h1 style="font-size:16px;color:#ff6b35;font-weight:800">{set_name}</h1>
    <h2>PokeBulk SA Stock Count - {era_name} - {set_code} - {release} - {total_cards} variants</h2>
  </div>
  <div class="header-right">
    <div class="field"><label>Date</label><div class="line" style="width:80px"></div></div>
    <div class="field"><label>Counted By</label><div class="line" style="width:110px"></div></div>
  </div>
</div>

<table>
  <thead>
    <tr>
      <th style="width:24px">#</th><th style="width:130px">Card Name</th><th style="width:16px">V</th>
      <th style="width:34px">Held</th><th style="width:34px">2</th><th style="width:34px">3</th>
      <th style="width:5px"></th>
      <th style="width:24px">#</th><th style="width:130px">Card Name</th><th style="width:16px">V</th>
      <th style="width:34px">Held</th><th style="width:34px">2</th><th style="width:34px">3</th>
      <th style="width:5px"></th>
      <th style="width:24px">#</th><th style="width:130px">Card Name</th><th style="width:16px">V</th>
      <th style="width:34px">Held</th><th style="width:34px">2</th><th style="width:34px">3</th>
    </tr>
  </thead>
  <tbody>{rows_html}</tbody>
</table>

<div class="footer">
  <span>PokeBulk SA - 4 Heloise Street, Birchleigh North - enquiries@pokebulk.co.za</span>
  <span>Printed: <span id="now"></span></span>
</div>
<script>document.getElementById('now').textContent = new Date().toLocaleString('en-ZA');</script>
</body>
</html>'''

    return HttpResponse(html, content_type='text/html; charset=utf-8')


@staff_member_required
def stock_dividers(request):
    """Printable storage-box divider tabs for a single set: number-range
    bins built from that set's actual highest card number, plus a Trainer
    tab and only the energy types that actually appear in this set.
    Works automatically for any set, including new ones added later."""
    set_code = request.GET.get('set', '')
    if not set_code:
        return HttpResponse('<h2>No set selected. Go back and choose a set first.</h2>')

    try:
        card_set = CardSet.objects.select_related('era').get(code=set_code)
    except CardSet.DoesNotExist:
        return HttpResponse(f'<h2>Set "{set_code}" not found.</h2>')

    from django.db.models import Max

    active_cards = PokemonProduct.objects.filter(card_set__code=set_code, is_active=True)

    max_num = active_cards.exclude(card_number__isnull=True).aggregate(Max('card_number'))['card_number__max']
    # 2026-11-28, Michael: only print up to the BASE set number (001/192 -> tabs stop at 192); secret rares /
    # numbers past the printed total don't get tabs. Falls back to the highest card number if the set has no total.
    if card_set.total_cards and max_num and max_num > card_set.total_cards:
        max_num = card_set.total_cards

    # Number range tabs: one tab covering the whole set if it's small
    # (under 20 cards), otherwise 10-wide bins (1-9, 10-19, ...) ending
    # exactly at the set's real highest card number.
    number_tabs = []
    if max_num:
        if max_num < 20:
            number_tabs.append((1, max_num))
        else:
            number_tabs.append((1, 9))
            start = 10
            while start <= max_num:
                end = min(start + 9, max_num)
                number_tabs.append((start, end))
                start += 10

    # Only the energy types that actually show up in this set.
    TYPE_ORDER = ['Grass', 'Fire', 'Water', 'Lightning', 'Psychic',
                  'Fighting', 'Darkness', 'Metal', 'Fairy', 'Dragon', 'Colorless']
    # Real energy symbol images, uploaded to R2 at energy-types/ with these
    # exact filenames (kept as-is, including the source typos, so the code
    # matches whatever actually lands in the bucket).
    ENERGY_IMG_BASE = 'https://images.pokebulk.co.za/energy-types/'
    TYPE_IMG_FILE = {
        'Grass': 'Leaf_Energy_Symbol.png',
        'Fire': 'Fire_Energy_Symbol.png',
        'Water': 'Water_Energy_Symbol.png',
        'Lightning': 'Electric_Energy_Symbol.png',
        'Psychic': 'Physic_Energy_Symbol.png',
        'Fighting': 'Fighting_Energy_Symbol.png',
        'Darkness': 'Darkeness_energy_Symbol.png',
        'Metal': 'Metal_energy_Symbol.png',
        'Fairy': 'Fairy_Energy_Symbol.png',
        'Dragon': 'Dragon_Energy_Symbol.png',
        'Colorless': 'Colorless_Energy_Symbol.png',
    }
    raw_names = (
        active_cards.filter(pokemon_types__isnull=False)
        .values_list('pokemon_types__name', flat=True)
        .distinct()
    )
    found = set()
    for n in raw_names:
        if not n:
            continue
        for canon in TYPE_ORDER:
            if canon.lower() == n.strip().lower():
                found.add(canon)
                break
        else:
            found.add(n.strip().title())

    ordered_types = [t for t in TYPE_ORDER if t in found]
    ordered_types += sorted(t for t in found if t not in TYPE_ORDER)

    # 2026-11-28, Michael: a brand-new set (Delta Reign, 30th Celebration) can have no Pokemon type data yet, which
    # printed a divider with NO energy tabs. Fall back to the standard 9 types until the cards are enriched.
    fallback_note = ''
    if not ordered_types:
        ordered_types = ['Grass', 'Fire', 'Water', 'Lightning', 'Psychic', 'Fighting', 'Darkness', 'Metal', 'Colorless']
        fallback_note = ' (standard types: this set has no type data yet)'

    symbol_url = card_set.symbol_url or ''
    symbol_html = f'<img class="symbol" src="{symbol_url}" alt="">' if symbol_url else ''

    def render_number_tab(start, end):
        label = f'{start}-{end}' if start != end else f'{start}'
        return f'<div class="tab"><div class="numrow"><span class="range">{label}</span>{symbol_html}</div></div>'

    tabs_html = ''.join(render_number_tab(s, e) for s, e in number_tabs)
    tabs_html += '<div class="tab trainer"><div class="label">Trainers</div></div>'
    for t in ordered_types:
        img_file = TYPE_IMG_FILE.get(t)
        icon_html = f'<img class="energy-icon" src="{ENERGY_IMG_BASE}{img_file}" alt="">' if img_file else ''
        tabs_html += (
            f'<div class="tab">'
            f'{icon_html}'
            f'<div class="label">{t}</div></div>'
        )

    set_name = card_set.name

    divider_html = f'''<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Divider Tabs - {set_name}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: Arial, sans-serif; }}
  .no-print {{ background:#333; color:#fff; padding:8px 14px; margin-bottom:10px;
               display:flex; gap:12px; align-items:center; }}
  .no-print button {{ background:#fff; color:#333; border:none; padding:5px 14px;
                       border-radius:4px; font-weight:700; cursor:pointer; }}
  .no-print a {{ color:#fff; font-size:12px; }}
  h1 {{ font-size:16px; color:#ff6b35; font-weight:800; margin-bottom:2px; }}
  h2 {{ font-size:11px; color:#666; margin-bottom:10px; font-weight:400; }}
  /* 2026-11-28, Michael: print LANDSCAPE with the tabs touching (shared cut lines) so no paper is wasted:
     A4 landscape = 8 across x 2 down = 16 tabs per sheet (was 12 on portrait with gaps). */
  .grid {{ display:flex; flex-wrap:wrap; gap:0; width:282mm; border-top:1px dashed #999; border-left:1px dashed #999; }}
  .tab {{ width:35mm; height:80mm; border-right:1px dashed #999; border-bottom:1px dashed #999;
          display:flex; flex-direction:column; align-items:center; justify-content:flex-start;
          padding-top:4mm; text-align:center; line-height:1.05;
          break-inside: avoid; page-break-inside: avoid; }}
  .tab .numrow {{ display:flex; align-items:center; justify-content:center; gap:1.5mm; white-space:nowrap; }}
  .tab .range {{ font-weight:800; font-size:5mm; color:#000; white-space:nowrap; }}
  .tab .symbol {{ width:7mm; height:7mm; object-fit:contain; }}
  .tab .energy-icon {{ width:14mm; height:14mm; object-fit:contain; }}
  .tab .label {{ font-weight:800; font-size:4.5mm; color:#000; text-transform:uppercase;
                 letter-spacing:0; margin-top:2mm; white-space:nowrap; }}
  .tab.trainer .label {{ font-size:6mm; color:#c0392b; margin-top:4mm; }}
  @page {{ size: A4 landscape; margin: 5mm; }}
  @media print {{
    .no-print {{ display:none !important; }}
    body {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    h1, h2 {{ margin-bottom:1mm; }}
  }}
</style>
</head>
<body>

<div class="no-print">
  <strong>Divider Tabs - {set_name}</strong>
  <button onclick="window.print()">Print</button>
  <a href="/api/stock/entry/?set={set_code}">Back</a>
</div>

<h1>{set_name}</h1>
<h2>PokeBulk SA Divider Tabs - {set_code} - {len(number_tabs)} number tab(s), Trainers, {len(ordered_types)} energy type(s){fallback_note}</h2>

<div class="grid">
  {tabs_html}
</div>

</body>
</html>'''

    return HttpResponse(divider_html, content_type='text/html; charset=utf-8')


@csrf_exempt
@staff_member_required
@require_POST
def stock_add_played(request):
    """Create a played-condition copy of an existing NM product."""
    try:
        data = json.loads(request.body)
        nm_id = int(data['nm_product_id'])
        condition = data['condition']
        stock = max(1, int(data.get('stock', 1)))
        price = float(data['price'])

        if condition not in ('LP', 'MP', 'HP', 'DMG'):
            return JsonResponse({'ok': False, 'error': 'Invalid condition'})

        nm = PokemonProduct.objects.select_related('card_set', 'card_set__era', 'category').get(id=nm_id)

        # Check if played copy already exists for this condition
        existing = PokemonProduct.objects.filter(
            tcgcsv_product_id=nm.tcgcsv_product_id,
            condition=condition,
            variant_override=nm.variant_override,
        ).exclude(id=nm_id).first()

        if existing:
            # Update stock on existing played copy
            old_stock = existing.stock
            existing.stock += stock
            existing.price = price
            existing.save(update_fields=['stock', 'price', 'updated_at'])
            log_stock_movement(existing.id, old_stock, existing.stock, 'played', request.user)
            return JsonResponse({'ok': True, 'product_id': existing.id, 'action': 'updated'})

        # Create new played product row
        played = PokemonProduct(
            name=nm.name,
            name_japanese=nm.name_japanese,
            card_set=nm.card_set,
            category=nm.category,
            rarity=nm.rarity,
            condition=condition,
            variant_override=nm.variant_override,
            variant_sort=nm.variant_sort,
            card_number=nm.card_number,
            number=nm.number,
            pokedex_number=nm.pokedex_number,
            supertype=nm.supertype,
            card_subtypes=nm.card_subtypes,
            image_url=nm.image_url,
            image_small_url=nm.image_small_url,
            tcgcsv_product_id=nm.tcgcsv_product_id,
            price=price,
            stock=stock,
            is_active=True,
            legal_standard=nm.legal_standard,
            legal_expanded=nm.legal_expanded,
            legal_unlimited=nm.legal_unlimited,
        )
        played.save()
        log_stock_movement(played.id, 0, played.stock, 'played', request.user)

        # Copy pokemon types
        if nm.pokemon_types.exists():
            played.pokemon_types.set(nm.pokemon_types.all())

        return JsonResponse({'ok': True, 'product_id': played.id, 'action': 'created'})

    except PokemonProduct.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'NM product not found'})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)})


def sets_list(request):
    # pc counts the set's own cards PLUS cards linked into it (also_in_sets) -- the per-era Energy sets own none.
    sets = CardSet.objects.select_related('era').annotate(
        pc=Count('products', distinct=True) + Count('shared_products', distinct=True)
    ).filter(pc__gt=0).order_by('-release_date', 'name')
    data = []
    for s in sets:
        data.append({
            'code': s.code,
            'name': s.name,
            'symbol_url': s.symbol_url or '',
            'logo_url': s.logo_url or '',
            'release_date': str(s.release_date) if s.release_date else '',
            'era_code': s.era.code if s.era else '',
            'era_name': s.era.name if s.era else '',
            'regulation_mark': s.regulation_mark or '',
        })
    return JsonResponse({'results': data})


def eras_list(request):
    """Michael, 2026-08-08: "replace the simple Era labels with the actual
    Era Logo" on the Checklist Overview grid. Tiny, standalone list (~15
    rows) so the frontend can map era name -> logo_url at runtime without
    needing the giant static SET_INDEX/SETS checklist data regenerated --
    logo_url is blank until Michael fills it in via admin, and the frontend
    falls back to the existing text pill for any era that's still blank."""
    eras = Era.objects.all().order_by('name')
    data = [{'code': e.code, 'name': e.name, 'logo_url': e.logo_url or '', 'symbol_url': e.symbol_url or ''} for e in eras]
    return JsonResponse({'results': data})


@csrf_exempt
@staff_member_required
def bundle_stock_entry(request):
    bundles = list(
        PokemonProduct.objects
        .filter(category__slug='bundles')
        .select_related('card_set', 'card_set__era')
        .order_by('card_set__release_date', 'card_set__name')
        .exclude(card_set__release_date__isnull=True)
        .values('id', 'name', 'card_set__name', 'card_set__code', 'card_set__era__name',
                'card_set__logo_url', 'card_set__symbol_url', 'stock', 'price', 'is_active')
    )

    saved_msg = ''
    if request.method == 'POST':
        updated = 0
        for b in bundles:
            bid = str(b['id'])
            new_stock = request.POST.get('stock_' + bid)
            new_price = request.POST.get('price_' + bid)
            new_active = request.POST.get('active_' + bid) == 'on'
            if new_stock is not None:
                try:
                    log_stock_movement(b['id'], b['stock'], max(0, int(new_stock)), 'bundle', request.user)
                    PokemonProduct.objects.filter(id=b['id']).update(
                        stock=int(new_stock),
                        price=float(new_price) if new_price else 0,
                        is_active=new_active,
                    )
                    updated += 1
                except Exception:
                    pass
        bundles = list(
            PokemonProduct.objects
            .filter(category__slug='bundles')
            .select_related('card_set', 'card_set__era')
            .order_by('card_set__release_date', 'card_set__name')
            .exclude(card_set__release_date__isnull=True)
            .values('id', 'name', 'card_set__name', 'card_set__code', 'card_set__era__name',
                    'card_set__logo_url', 'card_set__symbol_url', 'stock', 'price', 'is_active')
        )
        saved_msg = f'<div style="background:#d4edda;color:#155724;padding:10px 16px;border-radius:6px;margin-bottom:16px;font-weight:600">Saved {updated} bundles successfully!</div>'

    rows = ''
    for b in bundles:
        logo = b['card_set__logo_url'] or b['card_set__symbol_url'] or ''
        logo_html = f'<img src="{logo}" style="height:28px;max-width:60px;object-fit:contain;vertical-align:middle;margin-right:8px">' if logo else ''
        era = b['card_set__era__name'] or ''
        set_name = b['card_set__name'] or b['name']
        active_checked = 'checked' if b['is_active'] else ''
        price = float(b['price'] or 0)
        stock = b['stock'] or 0
        row_bg = '#f8fff8' if b['is_active'] else '#ffffff'
        rows += f'''<tr style="background:{row_bg};border-bottom:1px solid #eee">
            <td style="padding:8px 10px;font-size:12px;color:#888">{era}</td>
            <td style="padding:8px 10px;font-size:13px">{logo_html}<strong>{set_name}</strong></td>
            <td style="padding:8px 10px"><input type="number" name="price_{b['id']}" value="{price:.2f}" step="0.01" min="0" style="width:90px;padding:5px 8px;border:1px solid #ddd;border-radius:4px;font-size:13px"></td>
            <td style="padding:8px 10px"><input type="number" name="stock_{b['id']}" value="{stock}" min="0" style="width:70px;padding:5px 8px;border:1px solid #ddd;border-radius:4px;font-size:13px"></td>
            <td style="padding:8px 10px;text-align:center"><input type="checkbox" name="active_{b['id']}" {active_checked} style="width:18px;height:18px;cursor:pointer"></td>
        </tr>'''

    active_count = sum(1 for b in bundles if b['is_active'])
    total = len(bundles)

    html = f'''<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Bundle Stock - PokeBulk SA</title>
<style>
body{{font-family:Arial,sans-serif;background:#f5f5f5;margin:0;padding:20px}}
.wrap{{max-width:900px;margin:0 auto;background:white;border-radius:8px;padding:24px;box-shadow:0 2px 8px rgba(0,0,0,.1)}}
h1{{color:#ff6b35;font-size:22px;margin:0 0 6px}}
.stats{{color:#666;font-size:13px;margin-bottom:16px}}
table{{width:100%;border-collapse:collapse}}
th{{background:#ff6b35;color:white;padding:10px;text-align:left;font-size:12px}}
tr:hover{{background:#fff8f5!important}}
.btn{{background:#ff6b35;color:white;border:none;padding:10px 24px;border-radius:6px;font-size:14px;font-weight:bold;cursor:pointer}}
.back{{color:#ff6b35;text-decoration:none;font-size:13px;display:inline-block;margin-bottom:16px}}
</style></head><body>
<div class="wrap">
<a href="/api/stock/entry/" class="back">&laquo; Back to Card Stock Entry</a>
<h1>Complete Set Bundle Stock</h1>
<div class="stats">{total} bundles total &middot; {active_count} active on site</div>
{saved_msg}
<form method="post">
<table>
<thead><tr>
  <th style="width:120px">Era</th>
  <th>Set Name</th>
  <th style="width:110px">Price (R)</th>
  <th style="width:90px">Stock</th>
  <th style="width:70px;text-align:center">Active</th>
</tr></thead>
<tbody>{rows}</tbody>
</table>
<div style="margin-top:16px;display:flex;gap:12px;align-items:center">
  <button type="submit" class="btn">Save all bundles</button>
  <span style="font-size:12px;color:#888">Tick Active to make bundle visible on site</span>
</div>
</form>
</div></body></html>'''

    return HttpResponse(html, content_type='text/html; charset=utf-8')


@staff_member_required
def checklist_stock(request):
    # NOTE (flagged by Claude, 2026-06-20): a second function named
    # `checklist_stock` is defined further down this file (the JsonResponse
    # API endpoint for checking stock by tcgcsv_product_id). Because Python
    # binds the name at module load time, that LATER definition silently
    # overwrites this one "” meaning this HTML staff page is currently
    # UNREACHABLE from urls.py, even though the URL route still resolves
    # without error. Rename one of these two functions (and update
    # urls.py / any templates referencing it) to restore this page.
    """Stock checklist "” shows all cards per set with current stock levels."""
    from .models import CardSet
    set_code = request.GET.get('set', '')
    sets = CardSet.objects.filter(
        products__isnull=False
    ).distinct().order_by('-release_date', 'name')

    products = []
    selected_set = None
    if set_code:
        selected_set = CardSet.objects.filter(code=set_code).first()
        if selected_set:
            products = list(
                PokemonProduct.objects
                .filter(card_set__code=set_code)
                .order_by('card_number', 'variant_sort')
                .values('id', 'name', 'number', 'variant_sort', 'rarity', 'stock', 'price', 'condition')
            )

    rows = ''
    for p in products:
        stock_val = p['stock'] or 0
        stock_color = '#22c55e' if stock_val > 0 else '#ef4444'
        rows += f'''<tr style="border-bottom:1px solid #2a2a3a">
            <td style="padding:6px 10px;font-size:12px;color:#a0a0b0">{p["number"] or "-"}</td>
            <td style="padding:6px 10px;font-size:12px;color:#fff">{p["name"]}</td>
            <td style="padding:6px 10px;font-size:12px;color:#a0a0b0">{p["variant_sort"] or "N"}</td>
            <td style="padding:6px 10px;font-size:12px;color:#a0a0b0">{p["rarity"] or "-"}</td>
            <td style="padding:6px 10px;font-size:12px;color:#a0a0b0">{p["condition"] or "NM"}</td>
            <td style="padding:6px 10px;font-size:12px;font-weight:bold;color:{stock_color}">{stock_val}</td>
            <td style="padding:6px 10px;font-size:12px;color:#a0a0b0">R {float(p["price"] or 0):.2f}</td>
        </tr>'''

    set_options = ''.join(
        f'<option value="{s.code}" {"selected" if s.code == set_code else ""}>{s.name} ({s.code})</option>'
        for s in sets
    )

    total_in_stock = sum(1 for p in products if (p['stock'] or 0) > 0)
    total_cards = len(products)

    html = f'''<!DOCTYPE html><html><head><meta charset="utf-8"><title>Stock Checklist</title>
<style>body{{background:#0e0e16;color:#fff;font-family:Arial,sans-serif;margin:0;padding:20px}}
select,button{{background:#1a1a2e;color:#fff;border:1px solid #2a2a3a;padding:8px 14px;border-radius:6px;font-size:13px}}
button{{background:#ff6b35;border-color:#ff6b35;cursor:pointer;font-weight:bold}}
table{{width:100%;border-collapse:collapse}}
th{{background:#1a1a2e;padding:8px 10px;font-size:11px;text-align:left;color:#a0a0b0;text-transform:uppercase;letter-spacing:.05em}}
</style></head><body>
<div style="max-width:900px;margin:0 auto">
<h2 style="color:#ff6b35;margin-bottom:20px">ðŸ“‹ Stock Checklist</h2>
<form method="get" style="display:flex;gap:12px;align-items:center;margin-bottom:24px">
  <select name="set" style="flex:1;max-width:400px">
    <option value="">"” Select a Set "”</option>
    {set_options}
  </select>
  <button type="submit">View</button>
  {"" if not set_code else f'<a href="?set={set_code}&fmt=print" target="_blank" style="background:#333;color:#fff;padding:8px 14px;border-radius:6px;text-decoration:none;font-size:13px;border:1px solid #555">ðŸ–¨ Print</a>'}
</form>
{"" if not selected_set else f'<div style="margin-bottom:16px;color:#a0a0b0;font-size:13px"><strong style="color:#fff">{selected_set.name}</strong> &nbsp;|&nbsp; {total_in_stock} / {total_cards} cards in stock</div>'}
{"<p style='color:#555;font-size:13px'>Select a set above to view its stock checklist.</p>" if not set_code else f"""
<table>
  <thead><tr>
    <th>#</th><th>Card Name</th><th>Variant</th><th>Rarity</th><th>Condition</th><th>Stock</th><th>Price</th>
  </tr></thead>
  <tbody>{rows}</tbody>
</table>"""}
</div></body></html>'''

    return HttpResponse(html, content_type='text/html; charset=utf-8')


from django.http import JsonResponse
from django.views.decorators.http import require_GET

@require_GET
def checklist_stock(request):
    # NOTE (flagged by Claude, 2026-06-20): this function shares its name
    # with the HTML staff checklist page defined earlier in this file.
    # This is the one urls.py actually resolves to right now "” the other
    # one is dead code until the names are made unique.
    raw = request.GET.get('product_ids', '')
    if not raw:
        return JsonResponse([], safe=False)
    try:
        pids = [int(p.strip()) for p in raw.split(',') if p.strip().isdigit()]
    except ValueError:
        return JsonResponse({'error': 'Invalid'}, status=400)
    if not pids:
        return JsonResponse([], safe=False)
    pids = pids[:1000]
    from products.models import PokemonProduct
    in_stock = list(PokemonProduct.objects.filter(tcgcsv_product_id__in=pids, stock__gt=0).values_list('tcgcsv_product_id', flat=True))
    return JsonResponse(in_stock, safe=False)


# --- Account-tied Checklist progress ---------------------------------------
# Replaces the old localStorage['pb_cl_'+code] approach, which lived only in
# one browser and vanished the moment a customer's login token went stale or
# they switched devices. See ChecklistEntry model for details.

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated, IsAdminUser
from rest_framework.response import Response
from django.contrib.auth import get_user_model
from decimal import Decimal
from .models import ChecklistEntry, SetCompletionEvent, PokedexCollectionEntry, BundleOpportunity
from .completion import (
    is_set_eligible, compute_user_set_completion, compute_set_completion,
    get_set_stock_keys, get_tier_pull_list, TIER_LABELS, TIER_ORDER,
)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def checklist_entries(request):
    """Every card this customer has checked off, across every set, in one call.
    Shape: {"ASC": ["001/217_N", "001/217_H"], "TK22": [...]}
    """
    entries = ChecklistEntry.objects.filter(user=request.user).values('card_set', 'card_key')
    grouped = {}
    for e in entries:
        grouped.setdefault(e['card_set'], []).append(e['card_key'])
    return Response(grouped)


import re
_CHECKLIST_PID_RE = re.compile(r"TCGCSV-(\d+)")


@api_view(['GET'])
@permission_classes([IsAuthenticatedOrReadOnly])
def checklist_price_check(request):
    """Lightweight bulk live-price lookup for the 'My Collection' pages
    (2026-09-19, Michael: "we need to have the My Collection syncing" --
    those pages used to read prices ONLY from the static, generated
    checklistData.ts blob, which drifts stale between manual regenerations
    -- see generate_checklist_data.py -- while Browse Cards always reads
    live from this same DB and never goes stale). This endpoint lets the
    frontend overlay CURRENT prices onto that static card/variant
    structure at render time instead, without waiting on a regeneration.

    Public and read-only (same visibility as prices already shown on
    Browse Cards to anyone, logged in or not) -- IsAuthenticatedOrReadOnly
    matches PokemonProductViewSet's own default.

    Query param: ?sets=CODE1,CODE2,... (required, comma-separated
    CardSet.code values) -- keeps the response scoped to whatever sets a
    page is actually showing (one era's worth, or a single set) rather
    than dumping every active product's price on every call.

    Response shape: {"<pid>_<variant>": <price float>, ...} -- pid and the
    key format deliberately mirror generate_checklist_data.py's own
    variants[].pid derivation exactly (TCGCSV id extracted from pb_id via
    the same "TCGCSV-(\\d+)" pattern, falling back to PokemonProduct.id
    when pb_id doesn't match it) so every key in the static SETS blob's
    variants has a matching entry here to overlay onto, with no separate
    reconciliation step needed on the frontend.
    """
    codes = [c.strip() for c in (request.GET.get('sets') or '').split(',') if c.strip()]
    if not codes:
        return Response({'error': 'sets query param is required, e.g. ?sets=PBL,30C'}, status=400)

    products = (
        PokemonProduct.objects
        .filter(card_set__code__in=codes, is_active=True)
        .values('id', 'pb_id', 'variant_override', 'price')
    )

    prices = {}
    for p in products:
        match = _CHECKLIST_PID_RE.search(p['pb_id'] or '')
        pid = int(match.group(1)) if match else p['id']
        variant = p['variant_override'] or 'N'
        price = float(p['price']) if p['price'] is not None else 0.0
        # Same-pid collision (a card's N/H/RH sharing one TCGCSV catalog
        # number, per pidToId's own note in checklists/page.tsx) can't
        # happen here since variant is part of the key -- unlike pidToId,
        # this never needs the "only when pid is unique" fallback because
        # we're not resolving a specific DB row, just a display price.
        prices[f'{pid}_{variant}'] = price

    return Response(prices)


@api_view(['GET'])
@permission_classes([IsAdminUser])
def checklist_admin_customer(request, user_id):
    """Staff-only equivalent of checklist_entries, but for ANY customer by id
    (2026-08-12, Michael: "I also want access to customers checklists, so
    that i can check what they need!"). Feeds the /staff/checklists page --
    same {"ASC": ["001/217_N", ...]} entries shape checklist_entries already
    returns, plus a bit of contact info so staff don't need a second lookup.
    Not gated by checklist_public/friendship like community.public_profile --
    staff can see everyone, same as they already can in Django admin.
    """
    User = get_user_model()
    try:
        customer = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return Response({'error': 'Customer not found'}, status=404)

    entries = ChecklistEntry.objects.filter(user=customer).values('card_set', 'card_key')
    grouped = {}
    for e in entries:
        grouped.setdefault(e['card_set'], []).append(e['card_key'])

    return Response({
        'customer': {
            'id': customer.id,
            'username': customer.username,
            'email': customer.email,
            'first_name': customer.first_name,
            'last_name': customer.last_name,
            'phone_number': customer.phone_number,
        },
        'entries': grouped,
    })


def _money(v):
    """Parse an optional money value from a request body; None for blank/invalid/negative."""
    from decimal import Decimal, InvalidOperation
    if v in (None, ''):
        return None
    try:
        d = Decimal(str(v)).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return None
    return d if 0 <= d < Decimal('10000000') else None


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def checklist_portfolio(request):
    """The customer's tracked values. Optional ?set=CODE. Returns
    [{"card_set","card_key","value_when_added","price_paid","checked_at"}, ...]."""
    qs = ChecklistEntry.objects.filter(user=request.user)
    if request.GET.get('set'):
        qs = qs.filter(card_set=request.GET['set'])
    return Response([
        {
            'card_set': e.card_set, 'card_key': e.card_key,
            'value_when_added': float(e.value_when_added) if e.value_when_added is not None else None,
            'price_paid': float(e.price_paid) if e.price_paid is not None else None,
            'checked_at': e.checked_at.isoformat(),
        } for e in qs
    ])


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def checklist_entry_meta(request):
    """Set the price paid (and/or the starting value) on a card the customer already ticked.
    Body: {"card_set","card_key","price_paid"?: number|null,"value_when_added"?: number}.
    Send price_paid: null (or "") to clear it."""
    card_set = (request.data.get('card_set') or '').strip()
    card_key = (request.data.get('card_key') or '').strip()
    entry = ChecklistEntry.objects.filter(user=request.user, card_set=card_set, card_key=card_key).first()
    if not entry:
        return Response({'error': 'Tick the card first'}, status=404)
    fields = []
    if 'price_paid' in request.data:
        entry.price_paid = _money(request.data.get('price_paid'))
        fields.append('price_paid')
    if 'value_when_added' in request.data:
        entry.value_when_added = _money(request.data.get('value_when_added'))
        fields.append('value_when_added')
    if fields:
        entry.save(update_fields=fields)
    return Response({
        'value_when_added': float(entry.value_when_added) if entry.value_when_added is not None else None,
        'price_paid': float(entry.price_paid) if entry.price_paid is not None else None,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def checklist_toggle(request):
    """Flip one card's checked state. Body: {"card_set": "ASC", "card_key": "001/217_N"}."""
    card_set = (request.data.get('card_set') or '').strip()
    card_key = (request.data.get('card_key') or '').strip()
    if not card_set or not card_key:
        return Response({'error': 'card_set and card_key are required'}, status=400)

    existing = ChecklistEntry.objects.filter(user=request.user, card_set=card_set, card_key=card_key).first()
    if existing:
        existing.delete()
        return Response({'checked': False})

    ChecklistEntry.objects.create(user=request.user, card_set=card_set, card_key=card_key,
                                  value_when_added=_money(request.data.get('value')))

    # Checking a card (never un-checking -- that can only ever move you
    # AWAY from 100%) might have just pushed a tier to complete. Scan for
    # that and log it for the Wall of Honour. get_or_create means this is
    # a no-op if the tier was already logged, so re-completing after an
    # unrelated uncheck/recheck never overwrites the original date.
    try:
        cs = CardSet.objects.get(code=card_set)
    except CardSet.DoesNotExist:
        cs = None
    if cs and is_set_eligible(cs):
        result = compute_user_set_completion(request.user, cs)
        for tier_key, data in result['tiers'].items():
            if data['complete']:
                SetCompletionEvent.objects.get_or_create(user=request.user, card_set=card_set, tier=tier_key)

    return Response({'checked': True})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def checklist_quantities(request):
    """How many of each print the customer owns for one collection. ?card_set=DEX-25 -> {"<product id>": 2, ...}.
    (Single Collections only; 2026-11-29.)"""
    card_set = (request.GET.get('card_set') or '').strip()
    if not card_set:
        return Response({'error': 'card_set is required'}, status=400)
    rows = ChecklistEntry.objects.filter(user=request.user, card_set=card_set).values_list('card_key', 'quantity')
    return Response({k: q for k, q in rows})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def checklist_quantity(request):
    """Set how many of one print the customer owns. Body: {"card_set","card_key","quantity", "value"?}.
    quantity 0 (or less) removes the card; 1+ creates the entry if needed and sets the count (capped at 999)."""
    card_set = (request.data.get('card_set') or '').strip()
    card_key = (request.data.get('card_key') or '').strip()
    if not card_set or not card_key:
        return Response({'error': 'card_set and card_key are required'}, status=400)
    try:
        qty = int(request.data.get('quantity'))
    except (TypeError, ValueError):
        return Response({'error': 'quantity must be a whole number'}, status=400)
    existing = ChecklistEntry.objects.filter(user=request.user, card_set=card_set, card_key=card_key).first()
    if qty <= 0:
        if existing:
            existing.delete()
        return Response({'checked': False, 'quantity': 0})
    qty = min(qty, 999)
    if existing:
        existing.quantity = qty
        existing.save(update_fields=['quantity'])
    else:
        ChecklistEntry.objects.create(user=request.user, card_set=card_set, card_key=card_key, quantity=qty,
                                      value_when_added=_money(request.data.get('value')))
    return Response({'checked': True, 'quantity': qty})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def checklist_clear_set(request):
    """Wipe every checked card for one set (the Checklists page's Reset button).
    Body: {"card_set": "ASC"}."""
    card_set = (request.data.get('card_set') or '').strip()
    if not card_set:
        return Response({'error': 'card_set is required'}, status=400)
    deleted, _ = ChecklistEntry.objects.filter(user=request.user, card_set=card_set).delete()
    return Response({'deleted': deleted})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def checklist_import(request):
    """One-time bulk upload of a customer's pre-existing localStorage checklist
    data into their account (see frontend migration step). Body:
    {"entries": [{"card_set": "ASC", "card_key": "001/217_N"}, ...]}
    Silently skips any that already exist -- safe to call more than once.
    """
    raw_entries = request.data.get('entries') or []
    to_create = [
        ChecklistEntry(user=request.user, card_set=(e.get('card_set') or '').strip(), card_key=(e.get('card_key') or '').strip())
        for e in raw_entries
        if e.get('card_set') and e.get('card_key')
    ]
    if to_create:
        ChecklistEntry.objects.bulk_create(to_create, ignore_conflicts=True)
    return Response({'imported': len(to_create)})


def _build_needed_pull_sheet_html(set_name, set_code, customer_name, customer_email, rows):
    """Same branded look as the staff order Pull Sheet / packing slip
    (print_order above) and the frontend's buildPullSheetHtml() in
    checklists/page.tsx -- kept in sync by hand, same as VARIANT_LABEL_FULL
    already is between print_order/_build_invoice_html in orders/views.py.
    2026-09-02, Michael: "must it be changed to pdf to match My Pull
    Sheets?" -- this is the version that goes out in the email itself
    (email clients render HTML, not a print dialog), the frontend's version
    (buildPullSheetHtml() in checklists/page.tsx) is what opens in a new
    tab, landscape, split into 2-3 columns, for the customer to print/save
    as a PDF. This one stays a single-column table -- flexbox columns
    render unreliably across email clients (Outlook/Gmail in particular),
    and landscape/multi-column only matters when something is being
    printed, not read in an inbox."""
    from django.utils.html import escape
    from django.utils import timezone

    rows_html = ''.join(
        f'<tr><td>{i}</td><td>{escape(num)}</td><td>{escape(name)}</td><td>{escape(variant)}</td><td style="font-size:13px">[ ]</td></tr>'
        for i, (num, name, variant) in enumerate(rows, 1)
    )
    generated = timezone.now().strftime('%d %b %Y %H:%M')
    email_line = f' ({escape(customer_email)})' if customer_email else ''
    return f'''<!DOCTYPE html><html><head><meta charset="utf-8"><title>Needed List — {escape(set_name)} - PokeBulk SA</title>
<style>* {{ margin:0;padding:0;box-sizing:border-box }} body {{ font-family:Arial,sans-serif;font-size:12px;color:#000;padding:14px;line-height:1.2 }} table {{ border-collapse:collapse;width:100% }} table td, table th {{ padding:4px 8px;border-bottom:1px solid #eee;font-size:11px }} th {{ background:#f0f0f0;text-align:left;font-size:10px }}</style>
</head><body>
<div style="display:flex;justify-content:space-between;margin-bottom:10px;border-bottom:2px solid #000;padding-bottom:8px">
  <div>
    <h1 style="font-size:20px;margin-bottom:4px">PokeBulk SA — Needed List</h1>
    <div style="font-size:10px;color:#ff6b35;font-weight:bold;letter-spacing:.5px">pokebulk.co.za</div>
    <div style="font-size:12px;color:#444;margin-top:2px">{escape(set_name)} [{escape(set_code)}] · {len(rows)} card{'s' if len(rows) != 1 else ''} needed</div>
    <div style="font-size:12px;color:#444">Customer: <strong>{escape(customer_name)}</strong>{email_line}</div>
  </div>
  <div style="text-align:right">
    <div style="font-size:12px;color:#444">Generated {generated}</div>
  </div>
</div>
<table>
  <thead><tr><th width="30">#</th><th width="80">Card #</th><th>Card Name</th><th width="140">Variant</th><th width="40">Done</th></tr></thead>
  <tbody>{rows_html}</tbody>
</table>
<div style="margin-top:16px;border-top:1px solid #ccc;padding-top:8px;font-size:10px;color:#666;text-align:center">
  Proudly brought to you by Poke Bulk SA · <a href="https://www.pokebulk.co.za" style="color:#ff6b35;text-decoration:none">www.pokebulk.co.za</a> · enquiries@pokebulk.co.za
</div>
</body></html>'''


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def checklist_email_pull_list(request):
    """Emails a customer's "needed" pull list for one set to Poke Bulk's
    decklists inbox (2026-09-02, Michael: Checklists CSV export -- "List of
    what is needed, follow my pull list format, no images just Card # full
    name and variant - add option to email to Poke Bulk", then: "must it be
    changed to pdf to match My Pull Sheets? the csv gives no customer
    details, no context of what set?"). The email body is the same branded
    pull sheet HTML the frontend opens in a new tab (_build_needed_pull_sheet_html
    above), with the CSV still attached for anyone who wants the raw data.
    The frontend already has the full card/variant/checked data client-side
    and builds the row list itself (same VARIANT_LABEL_FULL naming as the
    pull sheet / invoice in orders/views.py), so this view just formats it
    -- no DB lookups needed.

    Body: {"card_set": "ASC", "set_name": "Ascended Heroes",
           "rows": [{"num": "001/217", "name": "...", "variant": "Reverse Holo"}, ...]}
    """
    import csv
    import io as _io
    import re as _re
    import logging as _logging
    from django.core.mail import EmailMultiAlternatives
    from django.utils.html import strip_tags

    card_set = (request.data.get('card_set') or '').strip()
    set_name = (request.data.get('set_name') or card_set).strip()
    raw_rows = request.data.get('rows') or []

    if not card_set or not raw_rows:
        return Response({'error': 'card_set and rows are required'}, status=400)
    if not isinstance(raw_rows, list) or len(raw_rows) > 2000:
        return Response({'error': 'rows must be a list (max 2000)'}, status=400)

    rows = [
        (str(r.get('num', ''))[:50], str(r.get('name', ''))[:200], str(r.get('variant', ''))[:50])
        for r in raw_rows if isinstance(r, dict)
    ]
    if not rows:
        return Response({'error': 'rows are required'}, status=400)

    buf = _io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['Card #', 'Name', 'Variant'])
    writer.writerows(rows)
    csv_content = '\ufeff' + buf.getvalue()  # BOM so Excel handles accented names

    customer_name = f"{request.user.first_name} {request.user.last_name}".strip() or request.user.username
    customer_email = request.user.email or ''
    html = _build_needed_pull_sheet_html(set_name, card_set, customer_name, customer_email, rows)
    subject = f'Pull List — {set_name} ({card_set}) — {customer_name} ({len(rows)} needed)'
    text_body = strip_tags(html)

    email_kwargs = {
        'subject': subject,
        'body': text_body,
        'to': ['decklists@pokebulk.co.za'],
        'bcc': ['enquiries@pokebulk.co.za'],
    }
    if customer_email:
        email_kwargs['reply_to'] = [customer_email]
    email = EmailMultiAlternatives(**email_kwargs)
    email.attach_alternative(html, 'text/html')
    safe_set_code = _re.sub(r'[^A-Za-z0-9_-]+', '', card_set) or 'set'
    email.attach(f'pull-list-{safe_set_code}-{request.user.username}.csv', csv_content, 'text/csv')

    try:
        email.send(fail_silently=False)
    except Exception as e:
        _logging.getLogger(__name__).exception("Failed to email pull list for %s (user %s)", card_set, request.user.id)
        return Response({'error': f'Failed to send email: {e}'}, status=502)

    return Response({'sent': True, 'to': 'decklists@pokebulk.co.za', 'count': len(rows)})


# --- Pokedex collection (separate from Checklists) -------------------------
# Michael, 2026-08-02: "I want to be able to select the card or Variant of
# Card, add to a separate PokeDex collection, not tie in into Checklist,
# that was the one issue I had with pkmn.gg version. I want to track my Poke
# Dex separate to rest of my collection." So this is its own model
# (PokedexCollectionEntry), its own endpoints, zero shared data with
# ChecklistEntry/SetCompletionEvent above. A Pokemon counts as "caught" the
# moment the user owns ANY one of its cards.

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def pokedex_toggle(request):
    """Flip one exact card/variant's owned state in the Pokedex collection,
    scoped to ONE species. Body: {"product_id": 12345, "pokedex_number": 795}.
    pokedex_number is optional for single-species cards (defaults to the
    product's primary pokedex_number) but REQUIRED to mean anything for
    tag-team cards.

    Michael, 2026-08-04, after live-testing the "both species always credited"
    version: "if you select a card on a page for a pokemon, that selection
    must be for that pokemon only, not bleed into the other pokemon on the
    tag team card." So catching "Pheromosa & Buzzwole GX" from Pheromosa's
    page only creates a row for 795 -- Buzzwole stays uncaught until the
    SAME card is separately caught from Buzzwole's page too. That's why this
    looks up/creates by (user, product, pokedex_number) instead of just
    (user, product) -- the same product can have up to two independent rows.
    Returns {"owned": true/false, "pokedex_number": <int>}.
    """
    product_id = request.data.get('product_id')
    if not product_id:
        return Response({'error': 'product_id is required'}, status=400)
    try:
        product = PokemonProduct.objects.get(pk=product_id)
    except PokemonProduct.DoesNotExist:
        return Response({'error': 'Product not found'}, status=404)

    pokedex_number = request.data.get('pokedex_number')
    if pokedex_number is None:
        pokedex_number = product.pokedex_number
    else:
        pokedex_number = int(pokedex_number)

    existing = PokedexCollectionEntry.objects.filter(
        user=request.user, product=product, caught_for_pokedex_number=pokedex_number
    ).first()
    if existing:
        existing.delete()
        return Response({'owned': False, 'pokedex_number': pokedex_number})

    PokedexCollectionEntry.objects.create(user=request.user, product=product, caught_for_pokedex_number=pokedex_number)
    return Response({'owned': True, 'pokedex_number': pokedex_number})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def pokedex_quantity(request):
    """Set how many of one print the customer owns for ONE species.
    Body: {"product_id", "pokedex_number"?, "quantity"}. quantity <= 0 removes it; 1+ creates the entry if needed
    and sets the count (capped at 999). Returns {"owned": bool, "quantity": int}. (2026-11-29)"""
    product_id = request.data.get('product_id')
    if not product_id:
        return Response({'error': 'product_id is required'}, status=400)
    try:
        product = PokemonProduct.objects.get(pk=product_id)
    except PokemonProduct.DoesNotExist:
        return Response({'error': 'Product not found'}, status=404)
    try:
        qty = int(request.data.get('quantity'))
    except (TypeError, ValueError):
        return Response({'error': 'quantity must be a whole number'}, status=400)
    pokedex_number = request.data.get('pokedex_number')
    pokedex_number = product.pokedex_number if pokedex_number is None else int(pokedex_number)

    existing = PokedexCollectionEntry.objects.filter(
        user=request.user, product=product, caught_for_pokedex_number=pokedex_number).first()
    if qty <= 0:
        if existing:
            existing.delete()
        return Response({'owned': False, 'quantity': 0})
    qty = min(qty, 999)
    if existing:
        existing.quantity = qty
        existing.save(update_fields=['quantity'])
    else:
        PokedexCollectionEntry.objects.create(user=request.user, product=product,
                                              caught_for_pokedex_number=pokedex_number, quantity=qty)
    return Response({'owned': True, 'quantity': qty})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def pokedex_my_collection(request):
    """Everything this customer has marked owned in their Pokedex collection,
    in one call -- product_ids (so the frontend can mark checkboxes on any
    card list), caught_pokedex_numbers (every distinct pokedex_number owned,
    so the /pokedex grid can mark individual tiles as caught without fetching
    per-card data for all 1025 Pokemon), species_collected (its count, for
    the "X/1025 Collected" progress bar), collection_value (ZAR sum of every
    owned card's current catalog price), and top_valued/recently_added (each
    up to 3 full card objects -- same shape PokemonProductSerializer always
    returns, so the frontend can drop them straight into the existing
    CardTile component) for the Pokedex overview widgets Michael asked for
    2026-08-02.
    """
    entries = list(
        PokedexCollectionEntry.objects.filter(user=request.user)
        .select_related('product', 'product__card_set', 'product__card_set__era')
        .order_by('-added_at')
    )
    product_ids = []
    owned_pairs = []  # [product_id, pokedex_number] -- the exact species this specific catch counts for
    owned_quantities = {}  # "product_id:pokedex_number" -> how many of that print (2026-11-29)
    species = set()
    collection_value = Decimal('0')
    # Michael, 2026-08-02: "add the actual image in colour of card owned...
    # as the Pokemon on landing page" -- so the /pokedex grid can swap a
    # caught species' generic sprite for the real print the customer owns.
    # Keeps whichever owned print is worth the most, since that's the one
    # worth showing off.
    #
    # Michael, 2026-08-04, FINAL (superseding the "both species always
    # credited" version from earlier the same day): "if you select a card on
    # a page for a pokemon, that selection must be for that pokemon only,
    # not bleed into the other pokemon on the tag team card." So each entry
    # counts ONLY toward caught_for_pokedex_number -- catching "Pheromosa &
    # Buzzwole GX" from Pheromosa's page no longer auto-credits Buzzwole.
    best_image_by_species = {}  # pokedex_number -> (price, image_url)
    for e in entries:
        product_ids.append(e.product_id)
        price = e.product.price or Decimal('0')
        collection_value += price * (e.quantity or 1)
        # Legacy rows written before caught_for_pokedex_number existed were
        # backfilled to the product's primary pokedex_number in that field's
        # migration, but fall back defensively here too in case any slip
        # through with a null.
        pn = e.caught_for_pokedex_number or e.product.pokedex_number
        if pn:
            owned_pairs.append([e.product_id, pn])
            owned_quantities[f"{e.product_id}:{pn}"] = e.quantity or 1
            species.add(pn)
            if e.product.image_url and (pn not in best_image_by_species or price > best_image_by_species[pn][0]):
                best_image_by_species[pn] = (price, e.product.image_url)

    recently_added = entries[:3]  # already newest-first via order_by('-added_at')
    top_valued = sorted(entries, key=lambda e: e.product.price or Decimal('0'), reverse=True)[:3]

    return Response({
        'product_ids': product_ids,
        'owned_pairs': owned_pairs,
        'owned_quantities': owned_quantities,
        'caught_pokedex_numbers': sorted(species),
        'species_collected': len(species),
        'caught_card_images': {str(pn): img for pn, (_, img) in best_image_by_species.items()},
        'collection_value': str(collection_value),
        'top_valued': PokemonProductSerializer([e.product for e in top_valued], many=True, context={'request': request}).data,
        'recently_added': PokemonProductSerializer([e.product for e in recently_added], many=True, context={'request': request}).data,
    })


# --- Checklist Phase 1: Compare & Compete (leaderboards + Wall of Honour) --
# See products/completion.py for the tier math. All three endpoints below
# only ever surface users with checklist_public=True AND a non-blank
# public_display_name -- opted-out/unconfigured customers are invisible to
# every other customer, full stop, regardless of how much they've checked.

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def checklist_progress(request):
    """This customer's own tier completion for one set.
    GET /api/checklists/progress/?set=ASC"""
    set_code = (request.GET.get('set') or '').strip()
    if not set_code:
        return Response({'error': 'set is required'}, status=400)
    card_set = get_object_or_404(CardSet, code=set_code)
    if not is_set_eligible(card_set):
        return Response({'error': 'This set is not tracked for completion'}, status=400)
    return Response(compute_user_set_completion(request.user, card_set))


# Highest tier first -- "master_set"/"complete_set" both mean "done", so
# either can win the top spot; a set is only ever in one mode (simple vs
# full) at a time so the two never actually compete against each other.
_TIER_RANK = {t: i for i, t in enumerate(TIER_ORDER)}
_TIER_RANK['complete_set'] = len(TIER_ORDER)
_TIER_RANK['grand_master'] = len(TIER_ORDER) + 1


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def checklist_my_completions(request):
    """This customer's single highest completed tier per set, across every
    set, in one call -- powers the "you've completed this" highlight on the
    Checklists landing page grid without recomputing all ~146 sets client
    side. Shape: {"CRZ": "master_set", "TK22": "complete_set", ...}.
    Reuses SetCompletionEvent (already the source of truth for the Wall of
    Honour) rather than re-deriving tier completion from scratch, so this
    can never drift out of sync with what actually counts as "complete."
    """
    events = SetCompletionEvent.objects.filter(user=request.user).values_list('card_set', 'tier')
    best: dict[str, str] = {}
    for card_set, tier in events:
        current = best.get(card_set)
        if current is None or _TIER_RANK.get(tier, -1) > _TIER_RANK.get(current, -1):
            best[card_set] = tier
    return Response(best)


@api_view(['GET'])
def checklist_leaderboard(request):
    """Top 5 opted-in customers for one set + tier, ranked by cards owned,
    ties broken by who completed it first (blank for customers still short).
    GET /api/checklists/leaderboard/?set=ASC&tier=broke_base"""
    set_code = (request.GET.get('set') or '').strip()
    tier = (request.GET.get('tier') or '').strip()
    if not set_code or not tier:
        return Response({'error': 'set and tier are required'}, status=400)
    card_set = get_object_or_404(CardSet, code=set_code)
    if not is_set_eligible(card_set):
        return Response({'error': 'This set is not tracked for completion'}, status=400)

    User = get_user_model()
    candidate_ids = (
        ChecklistEntry.objects
        .filter(card_set=set_code, user__checklist_public=True)
        .exclude(user__public_display_name='')
        .values_list('user_id', flat=True).distinct()
    )
    candidates = User.objects.filter(id__in=candidate_ids)

    events = {
        e.user_id: e.completed_at
        for e in SetCompletionEvent.objects.filter(card_set=set_code, tier=tier, user_id__in=candidate_ids)
    }
    # Michael, 2026-08-01 ("make it more competition worthy... cross-tier
    # progress ladder"): every tier this candidate has ALREADY completed for
    # this set, not just the one currently selected -- lets the frontend
    # show a small ladder of dots (Broke Base/Base Set/Special Set
    # Base/Master Set, or Complete Set) per row instead of a single number.
    # Reuses SetCompletionEvent, same source of truth as Wall of Honour and
    # /my-completions/ above -- no separate completion math to keep in sync.
    tiers_complete_by_user: dict[int, list[str]] = {}
    for e in SetCompletionEvent.objects.filter(card_set=set_code, user_id__in=candidate_ids):
        tiers_complete_by_user.setdefault(e.user_id, []).append(e.tier)

    rows = []
    for user in candidates:
        result = compute_user_set_completion(user, card_set)
        tier_data = result['tiers'].get(tier)
        if not tier_data or tier_data['required'] == 0:
            continue
        completed_at = events.get(user.id)
        rows.append({
            'display_name': user.public_display_name,
            'avatar': user.avatar.url if user.avatar else None,
            'owned': tier_data['owned'],
            'required': tier_data['required'],
            'pct': tier_data['pct'],
            'complete': tier_data['complete'],
            'completed_at': completed_at.isoformat() if completed_at else None,
            'tiers_complete': tiers_complete_by_user.get(user.id, []),
        })

    rows.sort(key=lambda r: (-r['owned'], r['completed_at'] or '9999-99-99'))
    return Response({'set': set_code, 'tier': tier, 'leaderboard': rows[:5]})


@api_view(['GET'])
def checklist_wall_of_honour(request):
    """Chronological feed of set completions, newest first. Optionally
    scoped to one set. GET /api/checklists/wall-of-honour/?set=ASC"""
    set_code = (request.GET.get('set') or '').strip()
    qs = (
        SetCompletionEvent.objects
        .filter(user__checklist_public=True)
        .exclude(user__public_display_name='')
        .select_related('user')
    )
    if set_code:
        qs = qs.filter(card_set=set_code)
    qs = qs.order_by('-completed_at')[:100]

    set_codes = {e.card_set for e in qs}
    sets_by_code = {s.code: s for s in CardSet.objects.filter(code__in=set_codes)}

    events = []
    for e in qs:
        cs = sets_by_code.get(e.card_set)
        events.append({
            'display_name': e.user.public_display_name,
            'avatar': e.user.avatar.url if e.user.avatar else None,
            'set_code': e.card_set,
            'set_name': cs.name if cs else e.card_set,
            'logo_url': cs.logo_url if cs else '',
            'tier': e.tier,
            'tier_label': TIER_LABELS.get(e.tier, e.tier),
            'completed_at': e.completed_at.isoformat(),
        })
    return Response({'events': events})


# --- Set management page: per-row and bulk variant apply / delete ---------

VARIANT_LABEL_FULL = {
    'N': 'Normal', 'H': 'Holo', 'RH': 'Reverse Holo',
    'PB': 'Poke Ball', 'MB': 'Master Ball', 'LB': 'Love Ball',
    'FB': 'Friend Ball', 'QB': 'Quick Ball', 'UB': 'Ultra Ball',
    'DB': 'Dusk Ball', 'TR': 'Team Rocket', 'SE': 'Secret',
    'PBP': 'PB Pattern', 'MBP': 'MB Pattern',
    'CC': 'Code Card', 'TT': 'Trick or Trade',
    'ESH': 'Energy Symbol Holo',
    'HR-EX': 'Illustration Rare',
    'EX': 'Double Rare', 'GX': 'GX', 'V': 'V', 'VMAX': 'VMAX', 'VSTAR': 'VSTAR',
    'RR': 'Rainbow Rare', 'RAD': 'Radiant',
}


def _build_manage_set_dropdown_html(selected_set_code):
    """Era-grouped <option> list, same structure/ordering as stock_entry's dropdown."""
    all_sets = sorted(
        list(
            CardSet.objects
            .select_related('era')
            .annotate(card_count=Count('products', distinct=True) + Count('shared_products', distinct=True))
        ),
        key=lambda s: s.release_date if isinstance(s.release_date, date_type) else date_type(1900, 1, 1),
        reverse=True
    )
    sets_with_cards = [s for s in all_sets if s.card_count > 0]
    sets_empty = [s for s in all_sets if s.card_count == 0]

    by_era = defaultdict(list)
    for s in sets_with_cards:
        era = s.era.code if s.era else 'OTHER'
        by_era[era].append(s)

    options_html = '<option value="">-- Choose a set --</option>'

    for era_code in ERA_ORDER:
        era_sets = by_era.get(era_code, [])
        if not era_sets:
            continue
        era_label = ERA_LABELS.get(era_code, era_code)
        options_html += f'<optgroup label="{era_label}">'
        for s in era_sets:
            sel = 'selected' if s.code == selected_set_code else ''
            release = str(s.release_date) if s.release_date else ''
            release_label = f' - {release}' if release else ''
            options_html += f'<option value="{s.code}" {sel}>[{s.code}] {s.name} ({s.card_count}){release_label}</option>'
        options_html += '</optgroup>'

    other_eras = set(by_era.keys()) - set(ERA_ORDER)
    if other_eras:
        options_html += '<optgroup label="Other">'
        for era_code in sorted(other_eras):
            for s in by_era[era_code]:
                sel = 'selected' if s.code == selected_set_code else ''
                options_html += f'<option value="{s.code}" {sel}>[{s.code}] {s.name} ({s.card_count})</option>'
        options_html += '</optgroup>'

    if sets_empty:
        options_html += '<optgroup label="Empty Sets">'
        for s in sets_empty:
            sel = 'selected' if s.code == selected_set_code else ''
            options_html += f'<option value="{s.code}" {sel}>[{s.code}] {s.name}</option>'
        options_html += '</optgroup>'

    return options_html


@staff_member_required
def manage_set(request):
    from django.middleware.csrf import get_token
    csrf_token = get_token(request)

    selected_set_code = request.GET.get('set', '').strip()
    message = ''
    card_set = None

    if selected_set_code:
        card_set = CardSet.objects.filter(code=selected_set_code).first()
        if not card_set:
            message = f'Set "{selected_set_code}" not found.'
            selected_set_code = ''

    if request.method == 'POST' and card_set:
        action = request.POST.get('action')

        if action in ('delete_single', 'apply_variant_single', 'rename_single'):
            try:
                product_id = int(request.POST.get('product_id', ''))
            except (TypeError, ValueError):
                product_id = None

            p = PokemonProduct.objects.filter(id=product_id, card_set=card_set).first() if product_id else None
            if not p:
                message = 'Product not found "” nothing changed.'
            elif action == 'delete_single':
                name = p.name
                p.delete()
                message = f'Deleted "{name}".'
            elif action == 'rename_single':
                new_name = request.POST.get('new_name', '').strip()
                if not new_name:
                    message = 'Name cannot be empty "” nothing changed.'
                else:
                    old_name = p.name
                    p.name = new_name
                    p.save()
                    message = f'Renamed "{old_name}" to "{new_name}".'
            else:
                new_variant = request.POST.get('variant_value', '').strip()
                if not new_variant:
                    message = 'No variant chosen "” nothing changed.'
                else:
                    p.variant_override = new_variant
                    # 2026-09-29, Michael: "Rev Holo shows before the Holo!!"
                    # -- root cause was this action changing variant_override
                    # without ever touching variant_sort, so a card
                    # corrected here kept whatever sort value it already had
                    # instead of matching its new variant. Recompute it the
                    # same way sync_tcgcsv.py does (see PokemonProduct.
                    # VARIANT_SORT_ORDER's own comment).
                    p.variant_sort = PokemonProduct.VARIANT_SORT_ORDER.get(new_variant, 9)
                    new_pb_id = p.generate_pb_id()
                    if new_pb_id:
                        p.pb_id = new_pb_id
                    p.save()
                    message = f"Applied variant '{new_variant}' to \"{p.name}\"."

        elif action in ('delete', 'apply_variant'):
            selected_ids = [int(i) for i in request.POST.getlist('selected') if i.isdigit()]
            if not selected_ids:
                message = 'No products were selected "” nothing changed.'
            else:
                qs = PokemonProduct.objects.filter(id__in=selected_ids, card_set=card_set)
                if action == 'delete':
                    deleted_count = qs.count()
                    qs.delete()
                    message = f'Deleted {deleted_count} product(s).'
                else:
                    new_variant = request.POST.get('variant_value', '').strip()
                    if not new_variant:
                        message = 'No variant was chosen "” nothing changed.'
                    else:
                        updated = 0
                        with transaction.atomic():
                            for p in qs:
                                p.variant_override = new_variant
                                # Same fix as the single-product branch above
                                # -- keep variant_sort matched to whatever
                                # variant this bulk action just applied.
                                p.variant_sort = PokemonProduct.VARIANT_SORT_ORDER.get(new_variant, 9)
                                new_pb_id = p.generate_pb_id()
                                if new_pb_id:
                                    p.pb_id = new_pb_id
                                p.save()
                                updated += 1
                        message = f"Applied variant '{new_variant}' to {updated} product(s)."
        else:
            message = 'Unrecognized action "” nothing changed.'

    dropdown_html = _build_manage_set_dropdown_html(selected_set_code)
    msg_html = f'<div class="msg">{message}</div>' if message else ''

    if not card_set:
        html = f'''<!DOCTYPE html><html><head><meta charset="utf-8"><title>Manage Sets - PokeBulk SA</title>
<style>
* {{ box-sizing:border-box }}
body {{ font-family:Arial,sans-serif;background:#0d0d12;color:#eee;padding:24px;margin:0 }}
select {{ background:#1a1a24;border:1px solid #2a2a3a;color:#fff;padding:8px 12px;border-radius:6px;font-size:14px;width:100% }}
optgroup {{ color:#ff6b35 }}
.box {{ background:#14141c;border-radius:8px;padding:20px;max-width:600px }}
.msg {{ background:#1a1a24;border-left:3px solid #ff6b35;padding:10px 14px;border-radius:6px;margin-bottom:16px;font-size:13px }}
</style></head><body>
<h1 style="font-size:20px;margin-bottom:16px">Manage Set Products</h1>
{msg_html}
<div class="box">
  <form method="get">
    <select name="set" onchange="this.form.submit()">{dropdown_html}</select>
  </form>
</div>
</body></html>'''
        return HttpResponse(html, content_type='text/html; charset=utf-8')

    search = request.GET.get('q', '').strip()
    stock_filter = request.GET.get('stock', '')

    products = PokemonProduct.objects.filter(card_set=card_set).order_by(
        'card_number', 'variant_sort', 'name'
    )
    if search:
        products = products.filter(name__icontains=search)
    if stock_filter == 'in':
        products = products.filter(stock__gt=0)
    elif stock_filter == 'out':
        products = products.filter(stock=0)

    products = list(products)

    variant_options = ''.join(
        f'<option value="{code}">{code} - {label}</option>'
        for code, label in VARIANT_LABEL_FULL.items()
    )

    rows = ''
    for p in products:
        img = p.image_small_url or p.image_url or ''
        if img:
            img_tag = f'<img src="{img}" style="width:36px;height:50px;object-fit:cover;border-radius:4px;background:#222">'
        else:
            img_tag = '<div style="width:36px;height:50px;background:#333;border-radius:4px"></div>'
        stock_color = '#4ade80' if p.stock > 0 else '#f43f5e'
        variant_display = p.variant_override or '-'
        variant_label = VARIANT_LABEL_FULL.get(p.variant_override, '')

        row_variant_options = ''.join(
            f'<option value="{code}" {"selected" if code == p.variant_override else ""}>{code} - {label}</option>'
            for code, label in VARIANT_LABEL_FULL.items()
        )

        rows += f'''<tr style="border-bottom:1px solid #2a2a3a">
            <td style="padding:6px 8px"><input type="checkbox" name="selected" value="{p.id}" form="bulk-form"></td>
            <td style="padding:6px 8px">{img_tag}</td>
            <td style="padding:6px 8px;font-size:12px">{p.card_number if p.card_number is not None else '--'}</td>
            <td style="padding:6px 8px;font-size:12px">
              <form method="post" action="?set={selected_set_code}" style="display:flex;gap:4px;align-items:center;margin:0">
                <input type="hidden" name="csrfmiddlewaretoken" value="{csrf_token}">
                <input type="hidden" name="action" value="rename_single">
                <input type="hidden" name="product_id" value="{p.id}">
                <input type="text" name="new_name" value="{escape(p.name)}" style="width:150px;padding:3px 6px;font-size:11px">
                <button type="submit" style="background:#2a2a3a;color:#fff;border:none;padding:3px 8px;border-radius:4px;font-size:11px;cursor:pointer">Save</button>
              </form>
            </td>
            <td style="padding:6px 8px;font-size:12px">{p.get_rarity_display()}</td>
            <td style="padding:6px 8px;font-size:12px;font-weight:bold" title="{variant_label}">{variant_display}</td>
            <td style="padding:6px 8px;font-size:12px;color:#888">{p.variant_sort}</td>
            <td style="padding:6px 8px;font-size:12px;color:{stock_color};font-weight:bold">{p.stock}</td>
            <td style="padding:6px 8px;font-size:12px">R {p.price:.2f}</td>
            <td style="padding:6px 8px;font-size:10px;color:#888">{p.pb_id}</td>
            <td style="padding:6px 8px;font-size:10px;color:#888">{p.id}</td>
            <td style="padding:6px 8px;white-space:nowrap">
              <form method="post" action="?set={selected_set_code}" style="display:inline-flex;gap:4px;align-items:center;margin:0">
                <input type="hidden" name="csrfmiddlewaretoken" value="{csrf_token}">
                <input type="hidden" name="action" value="apply_variant_single">
                <input type="hidden" name="product_id" value="{p.id}">
                <select name="variant_value" style="padding:3px 4px;font-size:11px">{row_variant_options}</select>
                <button type="submit" style="background:#2a2a3a;color:#fff;border:none;padding:3px 8px;border-radius:4px;font-size:11px;cursor:pointer">Apply</button>
              </form>
              <form method="post" action="?set={selected_set_code}" style="display:inline;margin:0" onsubmit="return confirm('Delete this product? This cannot be undone.')">
                <input type="hidden" name="csrfmiddlewaretoken" value="{csrf_token}">
                <input type="hidden" name="action" value="delete_single">
                <input type="hidden" name="product_id" value="{p.id}">
                <button type="submit" style="background:#dc2626;color:#fff;border:none;padding:3px 8px;border-radius:4px;font-size:11px;cursor:pointer;margin-left:4px">Delete</button>
              </form>
            </td>
        </tr>'''

    html = f'''<!DOCTYPE html><html><head><meta charset="utf-8"><title>Manage {card_set.code} - PokeBulk SA</title>
<style>
* {{ box-sizing:border-box }}
body {{ font-family:Arial,sans-serif;background:#0d0d12;color:#eee;padding:0;margin:0 }}
table {{ border-collapse:collapse;width:100%;background:#14141c }}
th {{ background:#1a1a24;font-size:11px;text-align:left;padding:8px;color:#a0a0b0;border-bottom:1px solid #2a2a3a;position:sticky;top:118px;z-index:90 }}
input[type=text] {{ background:#0d0d12;border:1px solid #2a2a3a;color:#fff;padding:6px 10px;border-radius:6px }}
select {{ background:#0d0d12;border:1px solid #2a2a3a;color:#fff;padding:6px 10px;border-radius:6px }}
button {{ background:#ff6b35;color:#fff;border:none;padding:8px 16px;border-radius:6px;cursor:pointer;font-weight:bold }}
button.danger {{ background:#dc2626 }}
button.secondary {{ background:#2a2a3a;font-weight:normal }}
.msg {{ background:#1a1a24;border-left:3px solid #ff6b35;padding:10px 14px;border-radius:6px;font-size:13px }}
.topbar {{ position:sticky;top:0;z-index:100;background:#0d0d12;padding:16px 20px;border-bottom:1px solid #2a2a3a;box-shadow:0 4px 10px rgba(0,0,0,0.4) }}
.content {{ padding:0 20px 20px }}
optgroup {{ color:#ff6b35 }}
</style>
</head><body>

<div class="topbar">
  <h1 style="font-size:18px;margin-bottom:8px">Manage Set: {card_set.name} [{card_set.code}]</h1>
  <form method="get" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px">
    <select name="set" onchange="this.form.submit()" style="min-width:260px">{dropdown_html}</select>
    <input type="text" name="q" placeholder="Search card name..." value="{search}">
    <select name="stock" onchange="this.form.submit()">
      <option value="" {"selected" if stock_filter == "" else ""}>All stock</option>
      <option value="in" {"selected" if stock_filter == "in" else ""}>In stock only</option>
      <option value="out" {"selected" if stock_filter == "out" else ""}>Out of stock only</option>
    </select>
    <button type="submit">Filter</button>
  </form>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
    <button type="button" class="secondary" onclick="document.querySelectorAll('input[name=selected]').forEach(c=>c.checked=true)">Select All</button>
    <button type="button" class="secondary" onclick="document.querySelectorAll('input[name=selected]').forEach(c=>c.checked=false)">Select None</button>
    <select name="variant_value" form="bulk-form">
      <option value="">-- choose variant --</option>
      {variant_options}
    </select>
    <button type="submit" form="bulk-form" name="action" value="apply_variant" onclick="return confirm('Apply the selected variant to all checked products?')">Apply Variant (bulk)</button>
    <button type="submit" form="bulk-form" name="action" value="delete" class="danger" onclick="return confirm('Permanently delete all checked products? This cannot be undone.')">Delete Selected (bulk)</button>
  </div>
  {msg_html}
  <div style="color:#888;font-size:12px;margin-top:6px">{len(products)} product(s) shown</div>
</div>

<form method="post" id="bulk-form" action="?set={selected_set_code}">
  <input type="hidden" name="csrfmiddlewaretoken" value="{csrf_token}">
</form>

<div class="content">
  <table>
    <thead><tr>
      <th></th><th>Image</th><th>Card #</th><th>Name</th><th>Rarity</th><th>Variant</th><th>Sort</th><th>Stock</th><th>Price</th><th>pb_id</th><th>ID</th><th>Row actions</th>
    </tr></thead>
    <tbody>{rows}</tbody>
  </table>
</div>
<script>
// Preserve scroll position across any form submission on this page (rename,
// variant apply, delete, bulk actions) -- otherwise every save reloads the
// page and the browser resets scroll to the top, forcing a re-scroll every time.
document.querySelectorAll('form').forEach(function(f) {{
  f.addEventListener('submit', function() {{
    sessionStorage.setItem('pb_manage_scroll', window.scrollY);
  }});
}});
window.addEventListener('DOMContentLoaded', function() {{
  var y = sessionStorage.getItem('pb_manage_scroll');
  if (y !== null) {{
    window.scrollTo(0, parseInt(y, 10));
    sessionStorage.removeItem('pb_manage_scroll');
  }}
}});
</script>
</body></html>'''

    return HttpResponse(html, content_type='text/html; charset=utf-8')


# -- Bundle Opportunities: stock-based tier-completion scanner (2026-09-11) -
# Michael: "I want to have the checklist import to bundles, where it can go
# through the stock and then tell me when i can create bundles of any one
# of the set variants from the sets (must be 90% complete) before it shows.
# When i accept it gives me a print out of the cards available so i can put
# it up on the site." Design confirmed via AskUserQuestion, same date:
# stock counts as "available" the moment stock > 0 (no minimum quantity);
# lives here as a JWT-authed staff API (consumed by the new
# /staff/bundles React page, NOT Django admin -- Michael's explicit
# non-default pick); accepting an opportunity is permanent, even if stock
# later drops back below 90% (see BundleOpportunity's own docstring in
# models.py). This does not create or manage bundle PRODUCTS itself --
# Michael still lists the actual bundle for sale via his existing
# bundle_stock_entry admin tool above, using the printout this produces.
BUNDLE_OPPORTUNITY_THRESHOLD_PCT = 90


@api_view(['GET'])
@permission_classes([IsAdminUser])
def bundle_opportunities_scan(request):
    """
    Scores every eligible CardSet's CURRENT STOCK against the same tier
    ladder a customer's checklist is scored against (products/completion.py),
    using get_set_stock_keys() as the "owned" set in place of a real
    ChecklistEntry set. Returns every (set, tier) combination currently at
    >= 90% by stock, excluding anything already accepted (a permanent
    BundleOpportunity row already exists for it).

    Not a queue/cache -- every call re-scans live stock from scratch. With
    ~190 sets in the catalog that's a few hundred small queries; fine for a
    staff page opened occasionally, not something to poll on a timer.
    """
    already_accepted = set(BundleOpportunity.objects.values_list('card_set', 'tier'))

    opportunities = []
    for card_set in CardSet.objects.select_related('era').all():
        if not is_set_eligible(card_set):
            continue
        stock_keys = get_set_stock_keys(card_set)
        if not stock_keys:
            continue  # nothing in stock at all for this set -- skip without even scoring
        result = compute_set_completion(card_set, stock_keys)
        for tier_key, data in result['tiers'].items():
            if tier_key == 'grand_master':
                continue  # not a stock-bundle tier
            if (card_set.code, tier_key) in already_accepted:
                continue
            if data['required'] and data['pct'] >= BUNDLE_OPPORTUNITY_THRESHOLD_PCT:
                opportunities.append({
                    'card_set_code': card_set.code,
                    'card_set_name': card_set.name,
                    'era': card_set.era.name if card_set.era else '',
                    'tier': tier_key,
                    'tier_label': TIER_LABELS.get(tier_key, tier_key),
                    'owned': data['owned'],
                    'required': data['required'],
                    'pct': data['pct'],
                })

    opportunities.sort(key=lambda o: (-o['pct'], o['card_set_code']))
    return Response({'threshold_pct': BUNDLE_OPPORTUNITY_THRESHOLD_PCT, 'opportunities': opportunities})


@api_view(['POST'])
@permission_classes([IsAdminUser])
def bundle_opportunities_accept(request):
    """
    Body: {"card_set": "PBL", "tier": "master_set"}. Marks this (set, tier)
    opportunity permanently accepted (get_or_create -- accepting twice is a
    no-op, not an error) and returns the concrete in-stock pull list for it
    (get_tier_pull_list()) so Michael can physically pull those cards and
    list the bundle via bundle_stock_entry.
    """
    card_set_code = (request.data.get('card_set') or '').strip()
    tier = (request.data.get('tier') or '').strip()
    if not card_set_code or not tier:
        return Response({'error': 'card_set and tier are required'}, status=400)
    if tier not in dict(BundleOpportunity.TIER_CHOICES):
        return Response({'error': f'Unknown tier {tier!r}'}, status=400)

    try:
        card_set = CardSet.objects.get(code=card_set_code)
    except CardSet.DoesNotExist:
        return Response({'error': f'No CardSet found with code {card_set_code!r}'}, status=404)

    BundleOpportunity.objects.get_or_create(
        card_set=card_set_code, tier=tier, defaults={'accepted_by': request.user},
    )

    pull_list = get_tier_pull_list(card_set, tier)
    return Response({
        'card_set_code': card_set.code,
        'card_set_name': card_set.name,
        'tier': tier,
        'tier_label': TIER_LABELS.get(tier, tier),
        'cards': pull_list,
    })


@api_view(['GET'])
@permission_classes([IsAdminUser])
def bundle_opportunities_accepted(request):
    """List of already-accepted opportunities, for a small history panel on
    the staff page (who accepted what, when)."""
    rows = BundleOpportunity.objects.select_related('accepted_by').order_by('-accepted_at')[:200]
    return Response([
        {
            'card_set_code': r.card_set,
            'tier': r.tier,
            'tier_label': TIER_LABELS.get(r.tier, r.tier),
            'accepted_at': r.accepted_at,
            'accepted_by': r.accepted_by.username if r.accepted_by else None,
        }
        for r in rows
    ])

