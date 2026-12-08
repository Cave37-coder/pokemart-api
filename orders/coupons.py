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
    if coupon is not None and subtotal <= 0:
        return {'valid': False, 'error': "Coupons don't apply to items that are already on sale.", 'coupon': coupon,
                'amount': Decimal('0.00')}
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


# ---------------------------------------------------------------- customer email

WHATSAPP = "https://wa.me/27744886919"


def _describe(coupon):
    off = f"{coupon.value.normalize():f}% off" if coupon.kind == 'percent' else f"R{coupon.value:,.2f} off"
    return off


def build_coupon_email(coupon, name, note='', site_url='https://pokebulk.co.za'):
    from django.utils import timezone as _tz
    from django.utils.html import escape
    from zoneinfo import ZoneInfo
    SA = ZoneInfo("Africa/Johannesburg")
    off = _describe(coupon)
    terms = []
    if coupon.kind == 'percent':
        terms.append(f"Takes {off} the cards in your order (shipping not included).")
    else:
        terms.append(f"Takes {off} the cards in your order (shipping not included).")
    if coupon.min_spend and coupon.min_spend > 0:
        terms.append(f"Minimum card spend of R{coupon.min_spend:,.2f}.")
    if coupon.expires_at:
        _e = coupon.expires_at.astimezone(SA)
        terms.append(f"Valid until {_e.day} {_e:%B %Y}.")
    if coupon.max_uses == 1 or coupon.per_customer == 1:
        terms.append("One use only.")
    terms.append("Can't be combined with the community discount: whichever saves you more is applied automatically.")
    terms_html = ''.join(f'<li style="margin:0 0 4px">{escape(t)}</li>' for t in terms)
    note_html = ''
    if note and note.strip():
        note_html = (f'<div style="background:#fff7f2;border-left:4px solid #ff6b35;border-radius:6px;padding:12px 16px;'
                     f'margin:0 0 16px;font-size:14px;color:#444;line-height:1.6;white-space:pre-line">{escape(note.strip())}'
                     f'<div style="margin-top:8px;font-weight:700;color:#1a1a2e">&mdash; Michael, PokeBulk SA</div></div>')
    return f'''<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>A little something from PokeBulk SA</title></head>
<body style="margin:0;padding:0;background:#f2efe9;font-family:Arial,Helvetica,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f2efe9;padding:24px 12px">
<tr><td align="center">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:12px;overflow:hidden">
<tr><td style="background:#ff6b35;height:5px;line-height:5px;font-size:0">&nbsp;</td></tr>
<tr><td style="padding:28px 32px 4px"><div style="font-size:22px;font-weight:800;color:#1a1a2e">PokeBulk <span style="color:#ff6b35">SA</span></div></td></tr>
<tr><td style="padding:16px 32px 0">
  <p style="font-size:16px;color:#1a1a2e;margin:0 0 12px">Hey {escape(name)}! 🎁</p>
  <p style="font-size:14px;color:#444;line-height:1.6;margin:0 0 16px">We've got a little something for you: a coupon for your next PokeBulk SA order.</p>
  {note_html}
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#1a1a2e;border-radius:12px;margin:0 0 16px">
    <tr><td align="center" style="padding:22px 16px">
      <div style="font-size:13px;color:#a0a0b0;letter-spacing:1px">YOUR COUPON</div>
      <div style="font-size:32px;font-weight:800;color:#ff6b35;letter-spacing:4px;margin:6px 0">{escape(coupon.code)}</div>
      <div style="font-size:18px;font-weight:700;color:#ffffff">{escape(off)}</div>
    </td></tr>
  </table>
  <p style="font-size:14px;color:#1a1a2e;font-weight:700;margin:0 0 6px">How to use it</p>
  <ol style="font-size:14px;color:#444;line-height:1.6;margin:0 0 16px;padding-left:20px">
    <li>Add your cards to your Pile at <a href="{site_url}" style="color:#ff6b35">pokebulk.co.za</a></li>
    <li>Go to Checkout and type your code in the <strong>Coupon code</strong> box</li>
    <li>Tap <strong>Apply</strong> and watch the total drop</li>
  </ol>
  <p style="font-size:13px;color:#1a1a2e;font-weight:700;margin:0 0 4px">The small print</p>
  <ul style="font-size:12px;color:#777;line-height:1.5;margin:0 0 8px;padding-left:18px">{terms_html}</ul>
</td></tr>
<tr><td style="padding:12px 32px 4px" align="center">
  <a href="{site_url}" style="display:inline-block;background:#ff6b35;color:#fff;text-decoration:none;font-size:14px;font-weight:700;padding:12px 28px;border-radius:8px">Start shopping &rarr;</a>
</td></tr>
<tr><td style="padding:20px 32px 28px;border-top:1px solid #eee">
  <p style="font-size:11px;color:#999;line-height:1.7;text-align:center;margin:16px 0 0">
    Questions? Message us on <a href="{WHATSAPP}" style="color:#ff6b35">WhatsApp (074 488 6919)</a>.<br>Poke Bulk SA (Pty) Ltd
  </p>
</td></tr>
</table></td></tr></table></body></html>'''


def send_coupon_email(coupon, to_email, name, note=''):
    """Returns '' on success, else an error string."""
    from django.conf import settings
    from django.core.mail import EmailMultiAlternatives
    from django.utils.html import strip_tags
    html = build_coupon_email(coupon, name or 'Trainer', note, getattr(settings, 'SITE_URL', 'https://pokebulk.co.za'))
    try:
        msg = EmailMultiAlternatives(subject=f"A coupon for you from PokeBulk SA 🎁 ({coupon.code})",
                                     body=strip_tags(html), to=[to_email])
        msg.attach_alternative(html, "text/html")
        msg.send(fail_silently=False)
        return ''
    except Exception as e:
        return str(e)[:200]
