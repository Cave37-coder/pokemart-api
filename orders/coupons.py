"""Coupon rules (2026-12-07). One place that decides whether a code works and how much it takes off.

Best single discount wins: a coupon never stacks with the 5% community discount. quote() returns both so the
checkout page can say which one is being used."""
import random
import string
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import Coupon, CouponRedemption

Q2 = Decimal('0.01')


def normalise(code):
    return (code or '').strip().upper().replace(' ', '')


def _check(coupon, user, subtotal):
    """Return an error string, or '' when the coupon can be used."""
    now = timezone.now()
    if not coupon.active:
        return 'This code is no longer active.'
    if coupon.starts_at and now < coupon.starts_at:
        return 'This code is not active yet.'
    if coupon.expires_at and now > coupon.expires_at:
        return 'This code has expired.'
    if coupon.user_id and coupon.user_id != user.pk:
        return 'This code belongs to another customer.'
    if coupon.max_uses is not None and coupon.uses_count >= coupon.max_uses:
        return 'This code has already been used.'
    if coupon.per_customer and CouponRedemption.objects.filter(coupon=coupon, user=user).count() >= coupon.per_customer:
        return 'You have already used this code.'
    if subtotal < coupon.min_spend:
        return f'Spend at least R{coupon.min_spend:.2f} on cards to use this code.'
    return ''


def coupon_amount(coupon, subtotal):
    if coupon.kind == 'percent':
        amt = (subtotal * coupon.value / Decimal('100')).quantize(Q2)
    else:
        amt = coupon.value.quantize(Q2)
    return max(min(amt, subtotal), Decimal('0.00'))


def quote(user, code, subtotal, community_amount, lock=False):
    """-> dict(valid, error, coupon, amount, beats_community, message). `community_amount` is the Rand value
    of the community discount on the same subtotal."""
    code = normalise(code)
    if not code:
        return {'valid': False, 'error': 'Enter a code.', 'coupon': None, 'amount': Decimal('0.00')}
    qs = Coupon.objects.select_for_update() if lock else Coupon.objects
    coupon = qs.filter(code=code).first()
    if coupon is None:
        return {'valid': False, 'error': 'That code is not valid.', 'coupon': None, 'amount': Decimal('0.00')}
    err = _check(coupon, user, subtotal)
    if err:
        return {'valid': False, 'error': err, 'coupon': coupon, 'amount': Decimal('0.00')}
    amt = coupon_amount(coupon, subtotal)
    beats = amt > (community_amount or Decimal('0.00'))
    msg = (f'Code applied: -R{amt:.2f}.' if beats else
           f'Your community discount (R{community_amount:.2f}) is already better than this code, so it was kept.')
    return {'valid': True, 'error': '', 'coupon': coupon, 'amount': amt if beats else Decimal('0.00'),
            'face_amount': amt, 'beats_community': beats, 'message': msg}


def redeem(coupon, order, user, amount):
    Coupon.objects.filter(pk=coupon.pk).update(uses_count=F('uses_count') + 1)
    CouponRedemption.objects.create(coupon=coupon, order=order, user=user, amount=amount)


def release_coupon(order):
    """Order cancelled: give the use back."""
    with transaction.atomic():
        for r in list(order.coupon_redemptions.select_related('coupon')):
            Coupon.objects.filter(pk=r.coupon_id, uses_count__gt=0).update(uses_count=F('uses_count') - 1)
            r.delete()


_ALPHABET = ''.join(c for c in string.ascii_uppercase + string.digits if c not in 'O0I1L')


def random_code(prefix='PB', length=6):
    return f"{prefix}-" + ''.join(random.choice(_ALPHABET) for _ in range(length))


def unique_code(prefix='PB'):
    for _ in range(20):
        c = random_code(prefix)
        if not Coupon.objects.filter(code=c).exists():
            return c
    raise RuntimeError('Could not generate a unique code')
