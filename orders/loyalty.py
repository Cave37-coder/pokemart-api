"""Bulk Bucks (2026-12-08). Rules agreed with Michael: 1 Buck per R10 spent, 100 Bucks = R10 store credit,
12-month expiry, earned on every product (exclusions exist but are all switched off).

Ledger: LoyaltyTransaction. Earned/adjusted(+) rows carry `remaining` + `expires_at`; spending consumes the OLDEST
remaining first (FIFO), so what expires first is always spent first. Balance = sum of unexpired `remaining`."""
import logging
from datetime import timedelta
from decimal import Decimal, ROUND_FLOOR

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import LoyaltySettings, LoyaltyTransaction

logger = logging.getLogger(__name__)
EARN_STATUSES = ('collected', 'invoiced')  # Deposited at Pudo Locker / Complete


class LoyaltyError(Exception):
    pass


def get_settings():
    s, _ = LoyaltySettings.objects.get_or_create(pk=1)
    return s


def _expiry(s, now=None):
    if not s.expiry_months:
        return None
    return (now or timezone.now()) + timedelta(days=round(s.expiry_months * 30.44))


def balance(user):
    uid = getattr(user, 'pk', user)
    now = timezone.now()
    qs = LoyaltyTransaction.objects.filter(user_id=uid, remaining__gt=0)
    qs = qs.filter(expires_at__isnull=True) | qs.filter(expires_at__gt=now)
    return qs.aggregate(t=Sum('remaining'))['t'] or 0


def points_for_order(order, s=None):
    """Bucks an order earns under the current settings (goods only, after discounts, shipping excluded)."""
    s = s or get_settings()
    base = (order.total_price or Decimal('0')) - (order.shipping_cost or Decimal('0'))
    if s.exclude_credit_portion:
        base -= (order.store_credit_applied or Decimal('0'))
    if s.exclude_sale_items or s.exclude_no_credit_cards:
        items = list(order.items.select_related('product').all())
        gross = sum((i.price_at_purchase * i.quantity for i in items), Decimal('0'))
        net_goods = (order.total_price or Decimal('0')) - (order.shipping_cost or Decimal('0'))
        ratio = (net_goods / gross) if gross else Decimal('1')
        for i in items:
            skip = (s.exclude_sale_items and i.was_on_sale) or \
                   (s.exclude_no_credit_cards and i.product is not None and i.product.no_store_credit)
            if skip:
                base -= i.price_at_purchase * i.quantity * ratio
    base = max(base, Decimal('0'))
    if not s.rand_per_buck or s.rand_per_buck <= 0:
        return 0
    return int((base / s.rand_per_buck).to_integral_value(rounding=ROUND_FLOOR))


def award_for_order(order, note=''):
    s = get_settings()
    if not s.enabled:
        return None
    if LoyaltyTransaction.objects.filter(order=order, kind='earn').exists():
        return None
    pts = points_for_order(order, s)
    if pts <= 0:
        return None
    return LoyaltyTransaction.objects.create(
        user_id=order.user_id, kind='earn', points=pts, remaining=pts, expires_at=_expiry(s),
        order=order, note=note or f'Order #{order.pk}')


def reverse_for_order(order):
    """Order cancelled: take back whatever of its Bucks is still unspent."""
    with transaction.atomic():
        earn = (LoyaltyTransaction.objects.select_for_update()
                .filter(order=order, kind='earn').first())
        if earn is None or LoyaltyTransaction.objects.filter(order=order, kind='reversal').exists():
            return 0
        take = earn.remaining
        earn.remaining = 0
        earn.save(update_fields=['remaining'])
        LoyaltyTransaction.objects.create(user_id=order.user_id, kind='reversal', points=-take, order=order,
                                          note=f'Order #{order.pk} cancelled')
        return take


def _consume(user_id, pts):
    """Spend `pts` from the oldest unexpired rows. Caller holds the transaction. Raises if not enough."""
    now = timezone.now()
    rows = list(LoyaltyTransaction.objects.select_for_update()
                .filter(user_id=user_id, remaining__gt=0).order_by('created_at', 'id'))
    rows = [r for r in rows if r.expires_at is None or r.expires_at > now]
    if sum(r.remaining for r in rows) < pts:
        raise LoyaltyError('Not enough Bulk Bucks.')
    left = pts
    for r in rows:
        if left <= 0:
            break
        take = min(r.remaining, left)
        r.remaining -= take
        r.save(update_fields=['remaining'])
        left -= take


def redeem(user, pts):
    """Turn `pts` Bucks into store credit. pts must be a multiple of the redemption step."""
    from store_credit import services as credit
    s = get_settings()
    if not s.enabled:
        raise LoyaltyError('Bulk Bucks are paused right now.')
    pts = int(pts)
    if pts <= 0 or pts % s.redeem_bucks:
        raise LoyaltyError(f'Redeem in steps of {s.redeem_bucks} Bucks.')
    value = (Decimal(pts // s.redeem_bucks) * s.redeem_credit).quantize(Decimal('0.01'))
    with transaction.atomic():
        _consume(user.pk, pts)
        LoyaltyTransaction.objects.create(user=user, kind='redeem', points=-pts, note=f'Redeemed for R{value} store credit')
        credit.adjust(user, value, note=f'Bulk Bucks: {pts} Bucks redeemed')
    return value


def adjust(user, pts, note='', by=None):
    """Staff +/- correction."""
    s = get_settings()
    pts = int(pts)
    if pts == 0:
        raise LoyaltyError('Enter a number of Bucks.')
    with transaction.atomic():
        if pts > 0:
            LoyaltyTransaction.objects.create(user=user, kind='adjust', points=pts, remaining=pts, expires_at=_expiry(s),
                                              note=(note or 'Manual adjustment')[:200], created_by=by)
        else:
            _consume(user.pk, -pts)
            LoyaltyTransaction.objects.create(user=user, kind='adjust', points=pts, note=(note or 'Manual adjustment')[:200], created_by=by)


def expire_due(now=None):
    """Daily: expire unspent Bucks past their date. Returns (rows_expired, bucks_expired)."""
    now = now or timezone.now()
    n = total = 0
    for r in LoyaltyTransaction.objects.filter(remaining__gt=0, expires_at__isnull=False, expires_at__lte=now):
        with transaction.atomic():
            r = LoyaltyTransaction.objects.select_for_update().get(pk=r.pk)
            if r.remaining <= 0:
                continue
            lost = r.remaining
            r.remaining = 0
            r.save(update_fields=['remaining'])
            LoyaltyTransaction.objects.create(user_id=r.user_id, kind='expire', points=-lost, order=r.order, note='Expired')
            n += 1
            total += lost
    return n, total


def next_expiry(user):
    now = timezone.now()
    r = (LoyaltyTransaction.objects.filter(user_id=getattr(user, 'pk', user), remaining__gt=0, expires_at__gt=now)
         .order_by('expires_at').first())
    return (r.expires_at, r.remaining) if r else (None, 0)
