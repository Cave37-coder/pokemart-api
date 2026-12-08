"""Sale events (2026-12-07). Sale price = live calculation; product.price is never touched.

Rules: the best (highest) matching sale percent wins -- sales never stack with each other. Community discount and
coupons do not apply to items that are on sale (best single discount wins), see Cart.eligible_subtotal."""
from decimal import Decimal

from django.core.cache import cache
from django.utils import timezone

_KEY = 'sale_events_active_v1'
_TTL = 30  # seconds
TEN = Decimal('0.10')


def _load():
    data = cache.get(_KEY)
    if data is not None:
        return data
    from .models import SaleEvent
    now = timezone.now()
    out = []
    for s in SaleEvent.objects.filter(active=True, starts_at__lte=now, ends_at__gte=now).prefetch_related('card_sets', 'products'):
        out.append({
            'id': s.id, 'name': s.name, 'percent': s.percent, 'scope': s.scope, 'banner': s.banner,
            'ends_at': s.ends_at.isoformat(),
            'set_ids': frozenset(c.pk for c in s.card_sets.all()),
            'product_ids': frozenset(p.pk for p in s.products.all()),
            'sealed': s.include_sealed, 'acc': s.include_accessories,
        })
    cache.set(_KEY, out, _TTL)
    return out


def clear_cache():
    cache.delete(_KEY)


def _matches(s, p):
    st = (p.supertype or '')
    if s['scope'] == 'cards':
        return p.pk in s['product_ids']
    if st == 'Sealed' and not s['sealed']:
        return False
    if st == 'Accessory' and not s['acc']:
        return False
    if s['scope'] == 'site':
        return True
    return p.card_set_id in s['set_ids']  # sets (sealed/accessories have no set, so only listed cards match)


def sale_info(product):
    """-> (percent, name) of the best active sale on this product, or (None, '')."""
    if product is None or not product.price or product.price <= 0:
        return None, ''
    best = None
    for s in _load():
        if _matches(s, product) and (best is None or s['percent'] > best['percent']):
            best = s
    return (best['percent'], best['name']) if best else (None, '')


def effective_price(product):
    """What the customer pays per unit right now."""
    pct, _ = sale_info(product)
    if not pct:
        return product.price or Decimal('0')
    p = (product.price * (Decimal('100') - pct) / Decimal('100')).quantize(TEN)
    return max(min(p, product.price), TEN)


def is_on_sale(product):
    return sale_info(product)[0] is not None


def active_banners():
    return [{'id': s['id'], 'name': s['name'], 'percent': str(s['percent']), 'banner': s['banner'],
             'scope': s['scope'], 'ends_at': s['ends_at']} for s in _load()]
