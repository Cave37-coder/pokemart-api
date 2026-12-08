"""Auctions (2026-12-08). All the rules live here; views only call these functions.

Bidding is proxy ("max") bidding, like eBay: a customer enters the most they will pay, the site bids for them in
steps only as far as needed. Maxes are secret. Reserve is hidden (only "met / not met" is shown). A bid inside the last
`anti_snipe_minutes` extends the end to now + that many minutes. Buy-it-now ends the auction at once.

When it ends, the winner has until 18:00 the next day to pay (PayFast or EFT with proof of payment to WhatsApp
074 488 6919). A reminder goes out in the last hour. If they miss it, the next-highest bidder is offered the item at
their own highest bid, and so on until someone pays or nobody is left."""
import logging
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.html import escape, strip_tags

from products.models import PokemonProduct
from .models import Auction, AuctionBid, AuctionMaxBid, AuctionOffer, Order, OrderItem

logger = logging.getLogger(__name__)
SA = ZoneInfo("Africa/Johannesburg")
WHATSAPP_NUMBER = "074 488 6919"
WHATSAPP_LINK = "https://wa.me/27744886919"
Q2 = Decimal("0.01")
PAY_DEADLINE_HOUR = 18  # Michael 2026-12-08: winners pay by 18:00 (SAST) the next day; all auctions end 20:30 SAST


def payment_due(from_dt=None):
    """18:00 SAST on the calendar day after `from_dt` (the auction close, or the moment a 2nd-chance offer is made)."""
    d = (from_dt or timezone.now()).astimezone(SA) + timedelta(days=1)
    return d.replace(hour=PAY_DEADLINE_HOUR, minute=0, second=0, microsecond=0)


class AuctionError(Exception):
    pass


def money(v):
    return Decimal(str(v)).quantize(Q2)


def site_url():
    return getattr(settings, "SITE_URL", "https://pokebulk.co.za")


def next_min_bid(a):
    return a.start_price if a.bid_count == 0 else money(a.current_price + a.bid_step)


def reserve_met(a):
    return a.reserve_price is None or (a.bid_count > 0 and a.current_price >= a.reserve_price)


def state_of(a, now=None):
    """'draft' | 'upcoming' | 'live' | 'ended' | 'cancelled' -- what the public page cares about."""
    now = now or timezone.now()
    if a.status == "draft":
        return "draft"
    if a.status == "cancelled":
        return "cancelled"
    if a.status == "live":
        return "upcoming" if now < a.starts_at else ("live" if now < a.ends_at else "ended")
    return "ended"


# ---------------------------------------------------------------- emails

def _email(to, subject, name, heading, body_html, cta_label=None, cta_url=None):
    cta = (f'<tr><td style="padding:12px 32px 4px" align="center"><a href="{cta_url}" style="display:inline-block;'
           f'background:#ff6b35;color:#fff;text-decoration:none;font-size:14px;font-weight:700;padding:12px 28px;'
           f'border-radius:8px">{escape(cta_label)} &rarr;</a></td></tr>') if cta_label else ""
    html = f'''<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f2efe9;font-family:Arial,Helvetica,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f2efe9;padding:24px 12px"><tr><td align="center">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#fff;border-radius:12px;overflow:hidden">
<tr><td style="background:#ff6b35;height:5px;line-height:5px;font-size:0">&nbsp;</td></tr>
<tr><td style="padding:28px 32px 4px"><div style="font-size:22px;font-weight:800;color:#1a1a2e">PokeBulk <span style="color:#ff6b35">SA</span> <span style="font-size:13px;color:#999;font-weight:600">Auctions</span></div></td></tr>
<tr><td style="padding:16px 32px 0"><p style="font-size:16px;color:#1a1a2e;margin:0 0 10px">Hey {escape(name)}!</p>
<p style="font-size:19px;font-weight:800;color:#1a1a2e;margin:0 0 10px">{escape(heading)}</p>
<div style="font-size:14px;color:#444;line-height:1.6">{body_html}</div></td></tr>
{cta}
<tr><td style="padding:20px 32px 28px;border-top:1px solid #eee"><p style="font-size:11px;color:#999;line-height:1.7;text-align:center;margin:16px 0 0">
Questions? <a href="{WHATSAPP_LINK}" style="color:#ff6b35">WhatsApp {WHATSAPP_NUMBER}</a><br>Poke Bulk SA (Pty) Ltd</p></td></tr>
</table></td></tr></table></body></html>'''
    try:
        msg = EmailMultiAlternatives(subject=subject, body=strip_tags(html), to=[to])
        msg.attach_alternative(html, "text/html")
        msg.send(fail_silently=False)
    except Exception:
        logger.exception("Auction email to %s failed", to)


def _name(u):
    return (u.first_name or u.username or "Trainer").strip()


def _fmt_due(dt):
    d = dt.astimezone(SA)
    return f"{d:%a %d %b}, {d:%H:%M}"


def _mail_outbid(a, user):
    _email(user.email, f"You've been outbid: {a.title}", _name(user), "You've been outbid",
           f"<p>Someone has bid higher on <strong>{escape(a.title)}</strong>. The price is now "
           f"<strong>R{a.current_price:,.2f}</strong>. It ends {_fmt_due(a.ends_at)}.</p>"
           f"<p>Want it? Raise your max bid before it ends.</p>", "Bid again", f"{site_url()}/auctions/{a.pk}")


def _terms_block(due_at, hours=None):
    return (f"<p><strong>Please pay by {_fmt_due(due_at)}</strong>:</p>"
            f"<ul><li><strong>PayFast</strong> (card / instant EFT): choose it on the auction page and pay online</li>"
            f"<li><strong>EFT</strong>: choose it on the auction page for our banking details, then send your "
            f"<strong>proof of payment to WhatsApp {WHATSAPP_NUMBER}</strong></li></ul>"
            f"<p>If we haven't received payment in time, the item is offered to the next bidder.</p>")


def _mail_offer(a, offer):
    u = offer.user
    if offer.is_second_chance:
        head, intro = "Good news: it's yours if you want it!", (
            f"<p>The previous winner didn't pay for <strong>{escape(a.title)}</strong>, so we're offering it to you at "
            f"your highest bid: <strong>R{offer.amount:,.2f}</strong>.</p>")
    else:
        head, intro = "You won! 🎉", (f"<p>Congratulations, you won <strong>{escape(a.title)}</strong> for "
                                       f"<strong>R{offer.amount:,.2f}</strong>.</p>")
    _email(u.email, f"{'Your auction offer' if offer.is_second_chance else 'You won'}: {a.title}", _name(u), head,
           intro + _terms_block(offer.due_at), "Pay now", f"{site_url()}/auctions/{a.pk}")


def _mail_reminder(a, offer):
    _email(offer.user.email, f"1 hour left to pay: {a.title}", _name(offer.user), "Only about 1 hour left to pay",
           f"<p>Your win <strong>{escape(a.title)}</strong> (R{offer.amount:,.2f}) must be paid by "
           f"<strong>{_fmt_due(offer.due_at)}</strong>.</p>"
           f"<p>EFT? Send your proof of payment to <strong>WhatsApp {WHATSAPP_NUMBER}</strong>. After that the item goes "
           f"to the next bidder.</p>", "Pay now", f"{site_url()}/auctions/{a.pk}")


def _mail_defaulted(a, offer):
    _email(offer.user.email, f"Payment time ran out: {a.title}", _name(offer.user), "Payment time ran out",
           f"<p>We didn't receive payment for <strong>{escape(a.title)}</strong> by the deadline, so it has "
           f"gone to the next bidder.</p><p>If you did pay, please WhatsApp us your proof of payment on "
           f"{WHATSAPP_NUMBER} right away.</p>")


def _mail_ended(a, user):
    _email(user.email, f"Auction ended: {a.title}", _name(user), "This auction has ended",
           f"<p><strong>{escape(a.title)}</strong> was sold by Buy-it-now before the timer ran out.</p>",
           "See more auctions", f"{site_url()}/auctions")


# ---------------------------------------------------------------- stock hold (optional linked card)

def _hold_stock(a):
    if a.product_id and not a.stock_held:
        n = PokemonProduct.objects.filter(pk=a.product_id, stock__gt=0).update(stock=F("stock") - 1)
        if not n:
            raise AuctionError("That card has no stock to hold for the auction.")
        a.stock_held = True


def _release_stock(a):
    if a.product_id and a.stock_held:
        PokemonProduct.objects.filter(pk=a.product_id).update(stock=F("stock") + 1)
    a.stock_held = False


def publish(a):
    """draft -> live (holds 1 copy of the linked card off the shop)."""
    if a.status != "draft":
        raise AuctionError("Only a draft can be published.")
    if not a.media.filter(kind="front").exists():
        raise AuctionError("Add at least a front photo of the card first.")
    with transaction.atomic():
        _hold_stock(a)
        a.status = "live"
        a.current_price = Decimal("0.00")
        a.save()


# ---------------------------------------------------------------- bidding

def place_bid(user, auction_id, max_amount):
    """Place / raise a max bid. Returns dict(result, price, ends_at, extended, message)."""
    try:
        m = money(max_amount)
    except Exception:
        raise AuctionError("Enter a valid amount.")
    now = timezone.now()
    notify = []
    with transaction.atomic():
        a = Auction.objects.select_for_update().get(pk=auction_id)
        if a.status != "live" or now < a.starts_at or now >= a.ends_at:
            raise AuctionError("This auction isn't open for bids.")
        lowest = next_min_bid(a)
        existing = AuctionMaxBid.objects.filter(auction=a, user=user).first()
        if existing is None and m < lowest:
            raise AuctionError(f"Your bid must be at least R{lowest:,.2f}.")
        if existing is not None:
            if m <= existing.max_amount:
                raise AuctionError(f"You already have a max bid of R{existing.max_amount:,.2f}. Enter a higher amount.")
            if a.high_bidder_id != user.pk and m < lowest:
                raise AuctionError(f"Your bid must be at least R{lowest:,.2f}.")
        if a.buy_now_price and m >= a.buy_now_price:
            raise AuctionError(f"That's at or above the Buy-it-now price (R{a.buy_now_price:,.2f}). Use Buy it now instead.")
        if existing is None:
            AuctionMaxBid.objects.create(auction=a, user=user, max_amount=m)
        else:
            existing.max_amount = m
            existing.save()
        maxes = list(AuctionMaxBid.objects.select_for_update().filter(auction=a).select_related("user")
                     .order_by("-max_amount", "created_at", "id"))
        top = maxes[0]
        prev_high_id, prev_price = a.high_bidder_id, a.current_price
        if len(maxes) == 1:
            price = a.current_price if a.bid_count > 0 else a.start_price
        else:
            price = min(top.max_amount, maxes[1].max_amount + a.bid_step)
            price = max(price, a.start_price)
            if a.bid_count > 0:
                price = max(price, a.current_price)
        price = money(price)
        rows = []
        if top.user_id == user.pk:
            if price != prev_price or prev_high_id != user.pk or a.bid_count == 0:
                rows.append((user, price, "bid"))
        else:
            rows.append((user, m, "bid"))
            rows.append((top.user, price, "auto"))
        for u, amt, kind in rows:
            AuctionBid.objects.create(auction=a, user=u, amount=amt, kind=kind)
        a.current_price = price
        a.high_bidder = top.user
        a.bid_count += len(rows)
        extended = False
        window = timedelta(minutes=a.anti_snipe_minutes)
        if a.anti_snipe_minutes and now >= a.ends_at - window:
            a.ends_at = max(a.ends_at, now + window)
            extended = True
        a.save()
        if prev_high_id and prev_high_id != top.user_id:
            notify.append(("outbid", a, maxes_user(prev_high_id)))
    for kind, a_, u_ in notify:
        if u_ and u_.email:
            _mail_outbid(a_, u_)
    leading = a.high_bidder_id == user.pk
    return {
        "result": "leading" if leading else "outbid",
        "price": str(a.current_price), "ends_at": a.ends_at.isoformat(), "extended": extended,
        "message": (f"You're the highest bidder at R{a.current_price:,.2f}." if leading else
                    f"Someone already has a higher max bid. Price is now R{a.current_price:,.2f}."),
    }


def maxes_user(uid):
    from django.contrib.auth import get_user_model
    return get_user_model().objects.filter(pk=uid).first()


def buy_now(user, auction_id):
    now = timezone.now()
    prev = None
    with transaction.atomic():
        a = Auction.objects.select_for_update().get(pk=auction_id)
        if a.status != "live" or now < a.starts_at or now >= a.ends_at:
            raise AuctionError("This auction isn't open.")
        if not a.buy_now_price:
            raise AuctionError("This auction has no Buy-it-now price.")
        if a.bid_count > 0 and a.current_price >= a.buy_now_price:
            raise AuctionError("Bidding has passed the Buy-it-now price.")
        prev = a.high_bidder
        AuctionBid.objects.create(auction=a, user=user, amount=a.buy_now_price, kind="buynow")
        a.bid_count += 1
        a.current_price = a.buy_now_price
        a.high_bidder = user
        a.ends_at = now
        a.save()
        offer = _award(a, user, a.buy_now_price)
    _mail_offer(a, offer)
    if prev and prev.pk != user.pk and prev.email:
        _mail_ended(a, prev)
    return offer


# ---------------------------------------------------------------- closing + payment chase

def _award(a, user, amount, second=False):
    now = timezone.now()
    offer = AuctionOffer.objects.create(auction=a, user=user, amount=money(amount), is_second_chance=second,
                                        due_at=payment_due(now))
    a.status = "awaiting_payment"
    a.winner = user
    a.winning_price = offer.amount
    a.closed_at = a.closed_at or now
    a.save()
    return offer


def finalize_due():
    now = timezone.now()
    for aid in list(Auction.objects.filter(status="live", ends_at__lte=now).values_list("pk", flat=True)):
        offer = None
        with transaction.atomic():
            a = Auction.objects.select_for_update().get(pk=aid)
            if a.status != "live" or a.ends_at > now:
                continue
            if a.bid_count == 0 or a.high_bidder_id is None:
                _release_stock(a)
                a.status, a.closed_at = "unsold", now
                a.save()
            elif a.reserve_price is not None and a.current_price < a.reserve_price:
                a.status, a.closed_at = "closed_reserve", now
                a.save()
            else:
                offer = _award(a, a.high_bidder, a.current_price)
        if offer:
            _mail_offer(offer.auction, offer)


def accept_below_reserve(a):
    """Staff: sell to the top bidder even though the reserve wasn't met."""
    with transaction.atomic():
        a = Auction.objects.select_for_update().get(pk=a.pk)
        if a.status != "closed_reserve" or not a.high_bidder_id:
            raise AuctionError("Nothing to accept.")
        offer = _award(a, a.high_bidder, a.current_price)
    _mail_offer(a, offer)


def _paid(order):
    from .views import _order_is_paid
    return order is not None and _order_is_paid(order)


def detect_paid():
    for offer in AuctionOffer.objects.filter(status="offered", order__isnull=False).select_related("order", "auction"):
        if _paid(offer.order):
            with transaction.atomic():
                offer.status = "paid"
                offer.save(update_fields=["status"])
                a = offer.auction
                a.status = "sold"
                a.stock_held = False  # the held copy is now sold, never restored
                a.save(update_fields=["status", "stock_held"])


def remind_due():
    now = timezone.now()
    for offer in AuctionOffer.objects.filter(status="offered", reminder_sent=False, due_at__lte=now + timedelta(hours=1),
                                             due_at__gt=now).select_related("auction", "user"):
        offer.reminder_sent = True
        offer.save(update_fields=["reminder_sent"])
        _mail_reminder(offer.auction, offer)


def default_due():
    now = timezone.now()
    for oid in list(AuctionOffer.objects.filter(status="offered", due_at__lte=now).values_list("pk", flat=True)):
        nxt = None
        with transaction.atomic():
            offer = AuctionOffer.objects.select_for_update().select_related("auction", "order", "user").get(pk=oid)
            if offer.status != "offered":
                continue
            if offer.order_id and _paid(offer.order):
                offer.status = "paid"
                offer.save(update_fields=["status"])
                offer.auction.status = "sold"
                offer.auction.save(update_fields=["status"])
                continue
            offer.status = "defaulted"
            offer.save(update_fields=["status"])
            if offer.order_id and offer.order.status != "cancelled":
                offer.order.status = "cancelled"
                offer.order.internal_note = (offer.order.internal_note + "\n" if offer.order.internal_note else "") + \
                    "Auction win not paid in time: offered to next bidder."
                offer.order.save()
            a = Auction.objects.select_for_update().get(pk=offer.auction_id)
            tried = list(a.offers.values_list("user_id", flat=True))
            floor = a.reserve_price or a.start_price
            cand = (AuctionMaxBid.objects.filter(auction=a, max_amount__gte=floor).exclude(user_id__in=tried)
                    .select_related("user").order_by("-max_amount", "created_at").first())
            if cand:
                nxt = _award(a, cand.user, cand.max_amount, second=True)
            else:
                a.status = "unsold"
                _release_stock(a)
                a.save()
        _mail_defaulted(offer.auction, offer)
        if nxt:
            _mail_offer(nxt.auction, nxt)


def tick(force=False):
    """Run everything that is due. Called by the 5-minute cron and (rate-limited) whenever auctions are viewed."""
    if not force:
        if cache.get("auction_tick"):
            return
        cache.set("auction_tick", 1, 20)
    for fn in (finalize_due, detect_paid, remind_due, default_due):
        try:
            fn()
        except Exception:
            logger.exception("auction tick step %s failed", fn.__name__)


# ---------------------------------------------------------------- winner chooses how to pay

def create_order_for_offer(offer, method):
    if method not in ("payfast", "eft"):
        raise AuctionError("Choose PayFast or EFT.")
    a = offer.auction
    now = timezone.now()
    with transaction.atomic():
        offer = AuctionOffer.objects.select_for_update().get(pk=offer.pk)
        if offer.status != "offered" or offer.due_at <= now:
            raise AuctionError("This payment window has closed.")
        if offer.order_id:
            o = offer.order
            if _paid(o):
                raise AuctionError("Already paid.")
            o.payment_method = method
            o.status = "awaiting_payment" if method == "payfast" else "pending_eft"
            o.save()
        else:
            o = Order.objects.create(
                user=offer.user, total_price=offer.amount, shipping_cost=Decimal("0.00"),
                status="awaiting_payment" if method == "payfast" else "pending_eft",
                payment_method=method, shipping_method="collection", delivery_method="collection",
                customer_note=f"Auction win: {a.title}",
                internal_note=f"AUCTION #{a.pk}. Confirm delivery/collection with the customer (courier cost extra).")
            OrderItem.objects.create(
                order=o, product=None, product_name=a.title,
                product_sku=((a.product.csv_sku or "") if a.product_id else f"AUCTION-{a.pk}"),
                quantity=1, price_at_purchase=offer.amount)
            offer.order = o
        offer.payment_method = method
        offer.save()
    return o


def extend_payment(offer, hours=24):
    offer.due_at = max(offer.due_at, timezone.now()) + timedelta(hours=hours)
    offer.reminder_sent = False
    offer.save(update_fields=["due_at", "reminder_sent"])


def cancel(a):
    with transaction.atomic():
        a = Auction.objects.select_for_update().get(pk=a.pk)
        if a.status in ("sold", "awaiting_payment"):
            raise AuctionError("This one already has a winner; deal with the payment instead.")
        _release_stock(a)
        a.status = "cancelled"
        a.save()
