import logging
import re
from decimal import Decimal

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import F, Prefetch, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.html import strip_tags
from rest_framework import generics, status
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from products.models import PokemonProduct
from .models import SaleEvent, Coupon, Cart, CartItem, Order, OrderItem, OrderTracking, ManualInvoice, ManualInvoiceItem, BuyOrder, BuyOrderItem, BulkSortEntry, community_discount_percent
from .banking import EFT_BANKING_DETAILS_HTML
from .serializers import (
    CartSerializer, CartItemSerializer, OrderSerializer,
    OrderStatusUpdateSerializer, AdminOrderListSerializer,
    ManualInvoiceListSerializer, BuyInvoiceSerializer,
)

logger = logging.getLogger(__name__)
# Some products (mainly ASC-era stamped Reverse Holos) carry their physical
# stamp/pattern as a trailing parenthetical on the product name, e.g.
# "Team Rocket's Spidops (Energy Symbol Pattern)" vs "...(Team Rocket)" vs
# "...(Poke Ball)". These are visually distinct physical prints that all
# share variant_override='RH', so a plain "Reverse Holo" badge alone can't
# tell them apart when packing. These helpers pull the pattern out so it
# can be shown as its own badge/label, and return the cleaned display name
# without the suffix.
_PATTERN_SUFFIX_RE = re.compile(r'\s*\(([^)]+)\)\s*$')

# WHITELIST ONLY. Confirmed via scan_name_pattern_suffixes.py (2026-07-26)
# against the live catalog. A trailing "(...)" is extremely common in card
# names for reasons that are NOT a stamp/pattern -- rarity (Secret, Full
# Art), card mechanics (Delta Species, Alpha/Omega, Attack Forme), event
# context (Prerelease, World Championships 2019), disambiguating numbers
# ((28), (H30)), letters (Unown (Y)), etc. Stripping those would corrupt
# the displayed card name and mislabel the variant. Only strip a suffix
# if it exactly matches (case-insensitive) one of these known physical
# stamp/pattern names -- confirmed sets: ASC (Energy Symbol/ball/Team
# Rocket patterns on RH cards), WHT/BLK/PRE (Poke/Master Ball Pattern on
# H cards), and various Cosmos/Cosmo Holo(foil) sets.
_KNOWN_NAME_PATTERNS = {
    'energy symbol pattern': 'Energy Symbol Pattern',
    'team rocket': 'Team Rocket',
    'poke ball': 'Poke Ball',
    'master ball': 'Master Ball',
    'love ball': 'Love Ball',
    'friend ball': 'Friend Ball',
    'quick ball': 'Quick Ball',
    'dusk ball': 'Dusk Ball',
    'poke ball pattern': 'Poke Ball Pattern',
    'master ball pattern': 'Master Ball Pattern',
    'cosmos holo': 'Cosmos Holo',
    'cosmo holo': 'Cosmo Holo',
    'cosmos holofoil': 'Cosmos Holofoil',
    'cosmo holofoil': 'Cosmo Holofoil',
}

_PATTERN_BADGE_COLORS = {
    'Energy Symbol Pattern': '#e1f5fe;color:#01579b',
    'Team Rocket': '#37474f;color:#ffffff',
    'Poke Ball': '#ffebee;color:#c62828',
    'Master Ball': '#ede7f6;color:#4527a0',
    'Love Ball': '#fce4ec;color:#ad1457',
    'Friend Ball': '#e8f5e9;color:#2e7d32',
    'Quick Ball': '#fff3e0;color:#e65100',
    'Dusk Ball': '#efebe9;color:#4e342e',
    'Poke Ball Pattern': '#ffebee;color:#c62828',
    'Master Ball Pattern': '#ede7f6;color:#4527a0',
    'Cosmos Holo': '#e0f7fa;color:#006064',
    'Cosmo Holo': '#e0f7fa;color:#006064',
    'Cosmos Holofoil': '#e0f7fa;color:#006064',
    'Cosmo Holofoil': '#e0f7fa;color:#006064',
}

# Short labels so the pattern badge doesn't blow up the row -- full name
# is still in the CSS title="" tooltip on hover/inspection.
_PATTERN_BADGE_SHORT = {
    'Energy Symbol Pattern': 'Energy Symbol',
    'Team Rocket': 'Team Rocket',
    'Poke Ball': 'Poke Ball',
    'Master Ball': 'Master Ball',
    'Love Ball': 'Love Ball',
    'Friend Ball': 'Friend Ball',
    'Quick Ball': 'Quick Ball',
    'Dusk Ball': 'Dusk Ball',
    'Poke Ball Pattern': 'Poke Ball',
    'Master Ball Pattern': 'Master Ball',
    'Cosmos Holo': 'Cosmos',
    'Cosmo Holo': 'Cosmos',
    'Cosmos Holofoil': 'Cosmos',
    'Cosmo Holofoil': 'Cosmos',
}


def _split_name_pattern(name):
    match = _PATTERN_SUFFIX_RE.search(name or '')
    if not match:
        return name, None
    raw = match.group(1).strip()
    canonical = _KNOWN_NAME_PATTERNS.get(raw.lower())
    if not canonical:
        # Not a known stamp/pattern -- leave the name untouched.
        return name, None
    display_name = name[:match.start()].strip()
    return display_name, canonical


def _pattern_badge_color(pattern):
    return _PATTERN_BADGE_COLORS.get(pattern, '#e8e8e8;color:#333')


class CartView(generics.RetrieveAPIView):
    serializer_class = CartSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        Cart.objects.get_or_create(user=self.request.user)
        # The nested PokemonProductSerializer pulls in category, card_set (+ its era),
        # and pokemon_types for every item. Without prefetching those specifically,
        # each cart item fires 3-4 extra queries -- this is what was causing
        # WORKER TIMEOUT / 500s on /api/cart/ for carts with several items.
        return Cart.objects.prefetch_related(
            Prefetch(
                'items',
                queryset=CartItem.objects.select_related(
                    'product__category', 'product__card_set__era'
                ).prefetch_related('product__pokemon_types')
            )
        ).get(user=self.request.user)


class CartAddView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        cart, _ = Cart.objects.get_or_create(user=request.user)
        product_id = request.data.get('product_id')
        quantity = int(request.data.get('quantity', 1))
        try:
            product = PokemonProduct.objects.get(id=product_id, is_active=True)
        except PokemonProduct.DoesNotExist:
            return Response({'error': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)

        # BUG FIX 2026-08-18 (Sarfraz via WhatsApp: "First it said
        # insufficient stock on dunsparce, then it says insufficient stock
        # on petrel... when I remove and add them again it shows sufficient
        # stock"). This used to check product.stock against just the
        # incoming `quantity` param, ignoring whatever was already in the
        # cart -- so clicking Buy twice on a 1-in-stock card (e.g. once from
        # Checklist Grid view, once from List view, or just a double-click)
        # passed both times, silently leaving quantity=2 against stock=1.
        # Checkout then correctly rejected it, but with a confusing error
        # that only "fixed itself" once the item was removed and re-added
        # fresh. Now checks against what the cart quantity would BECOME.
        # TBC (2026-11-06): price 0 means "price to be confirmed" -- never
        # sellable through the site until it has a real price.
        if not product.price or product.price <= 0:
            return Response({'error': 'Price to be confirmed -- please contact us for this card'}, status=status.HTTP_400_BAD_REQUEST)

        existing_qty = CartItem.objects.filter(cart=cart, product=product).values_list('quantity', flat=True).first() or 0
        if product.stock < existing_qty + quantity:
            return Response({'error': 'Insufficient stock'}, status=status.HTTP_400_BAD_REQUEST)

        item, created = CartItem.objects.get_or_create(cart=cart, product=product)
        if not created:
            item.quantity += quantity
        else:
            item.quantity = quantity
        item.save()
        return Response(CartSerializer(cart).data)


class CartFixStockView(APIView):
    """Bring the customer's pile in line with what is actually in stock: sold-out items are removed, items
    with fewer in stock than asked for are reduced to what is left. POST -> {removed: [...], reduced: [...]}."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        cart, _ = Cart.objects.get_or_create(user=request.user)
        removed, reduced = [], []
        for item in cart.items.select_related('product'):
            if item.product is None:
                item.delete()
                continue
            avail = max(item.product.stock, 0)
            if avail == 0:
                removed.append(item.product.name)
                item.delete()
            elif item.quantity > avail:
                reduced.append({'name': item.product.name, 'now': avail})
                item.quantity = avail
                item.save(update_fields=['quantity'])
        return Response({'removed': removed, 'reduced': reduced})


class CartRemoveView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, item_id):
        """
        Michael, 2026-09-18: "the remove button can we change it to remove a
        single card, not the full quantity, so if customer double clicks by
        mistake and want to remove 1, not both" -- this used to delete the
        WHOLE CartItem row in one click regardless of quantity, so removing
        1 of 2 (e.g. an accidental double Add) wiped out both. Now
        decrements by exactly one unit per click, only deleting the row
        once quantity would drop to zero -- repeat clicks still empty the
        line completely, just one card at a time instead of all at once.
        """
        try:
            item = CartItem.objects.get(id=item_id, cart__user=request.user)
        except CartItem.DoesNotExist:
            return Response({'error': 'Item not found'}, status=status.HTTP_404_NOT_FOUND)

        if item.quantity > 1:
            item.quantity -= 1
            item.save(update_fields=['quantity'])
            return Response({'detail': 'One unit removed', 'quantity': item.quantity})

        item.delete()
        return Response({'detail': 'Item removed', 'quantity': 0})


class CheckoutView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        cart, _ = Cart.objects.get_or_create(user=request.user)
        items = cart.items.select_related('product').all()
        items = [i for i in items if i.product is not None]
        if not items:
            return Response({'error': 'Cart is empty'}, status=status.HTTP_400_BAD_REQUEST)
        # Every short item in one go, with a plain-English message the checkout page can act on
        # (2026-11-05: a customer left cards in his pile for days, one sold out, and the bare
        # "Insufficient stock for X" left him stuck).
        short = [i for i in items if i.product.stock < i.quantity]
        if short:
            lines = []
            for i in short:
                avail = max(i.product.stock, 0)
                lines.append(f"{i.product.name} ({'sold out' if avail == 0 else f'only {avail} left'})")
            return Response(
                {
                    'error': 'Sorry, some cards in your pile were sold while they were waiting: ' + '; '.join(lines)
                             + '. Tap "Fix my pile" to remove them and carry on.',
                    'stock_issues': [{'item_id': i.id, 'name': i.product.name, 'available': max(i.product.stock, 0)} for i in short],
                },
                status=status.HTTP_400_BAD_REQUEST
            )
        # TBC (2026-11-06): a card whose price is 0 ("to be confirmed") can't be checked out.
        tbc = [i.product.name for i in items if not i.product.price or i.product.price <= 0]
        if tbc:
            return Response(
                {'error': 'These cards have no confirmed price yet, please remove them from your pile: ' + '; '.join(tbc)},
                status=status.HTTP_400_BAD_REQUEST
            )
        subtotal = sum(item.subtotal for item in items)
        payment_method = request.data.get('payment_method', 'payfast')
        shipping_method = request.data.get('shipping_method', 'pudo_locker')
        is_eft = payment_method == 'eft'
        is_coc = shipping_method == 'collection'

        pudo_locker_name = request.data.get('pudo_locker_name', '')
        pudo_locker_address = request.data.get('pudo_locker_address', '')
        pudo_locker_code = str(request.data.get('pudo_locker_code', '') or '').strip().upper()[:50]
        # Michael, 2026-08-02: 3 orders came through with a Pudo locker/kiosk
        # method selected but no locker name/address attached -- nothing to
        # actually book the courier against. Reject the order at checkout
        # instead of letting it through silently. Only the locker-to-*
        # methods need pudo_locker_name/address -- pudo_door delivers to a
        # street address instead (frontend's own needsLocker list), so
        # that one is deliberately excluded here.
        PUDO_LOCKER_METHODS = {'pudo_locker', 'pudo_kiosk', 'pudo_medium'}
        if shipping_method in PUDO_LOCKER_METHODS and (not pudo_locker_name or not pudo_locker_address):
            return Response(
                {'error': 'Please select a Pudo locker/kiosk before placing this order.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Collection date / No Rush (2026-10-30, orders/schedule.py). A date
        # that's sent must be bookable (not too soon, not an event day). If
        # neither is sent (an older cached checkout page) the order still goes
        # through with no date, so a deploy-order mismatch can't block sales.
        collection_date = None
        no_rush = request.data.get('no_rush') in (True, 'true', '1', 1)
        if is_coc and not no_rush and request.data.get('collection_date'):
            from . import schedule as _schedule
            collection_date, date_error = _schedule.validate_collection_date(request.data.get('collection_date'))
            if date_error:
                return Response({'error': date_error}, status=status.HTTP_400_BAD_REQUEST)

        # Shipping is priced HERE from the method and the number of cards (orders/shipping.py): we decide the
        # parcel size, not the customer, and the client-sent shipping_cost is ignored.
        from . import shipping as _shipping
        shipping_cost = _shipping.shipping_price(shipping_method, sum(i.quantity for i in items),
                                                 _shipping.min_tier_for_items(items))

        # Community discount (2026-08-11) -- 5% off for anyone with a public
        # community profile. Snapshotted onto the order (see Order model
        # docstring) rather than only ever computed live, so the invoice
        # keeps showing what was actually charged even if the rate or the
        # customer's opt-in status changes later.
        discount_percent = community_discount_percent(request.user)
        from .sales import is_on_sale as _on_sale, effective_price as _eff_price, sale_info as _sale_info
        eligible_subtotal = sum((i.subtotal for i in items if not _on_sale(i.product)), Decimal('0.00'))
        discount_amount = (
            (eligible_subtotal * discount_percent / Decimal('100')).quantize(Decimal('0.01'))
            if discount_percent else Decimal('0.00')
        )

        # Coupon (2026-12-07): best single discount wins -- a coupon replaces the community discount when it is
        # worth more, otherwise it is ignored (never stacked). Re-checked here under a row lock.
        from . import coupons as _coupons
        coupon_obj, coupon_amt, coupon_code = None, Decimal('0.00'), ''
        raw_code = request.data.get('coupon_code')
        if raw_code:
            cq = _coupons.quote(request.user, raw_code, eligible_subtotal, discount_amount, lock=True)
            if not cq['valid']:
                return Response({'error': cq['error']}, status=status.HTTP_400_BAD_REQUEST)
            if cq['beats_community']:
                coupon_obj, coupon_amt, coupon_code = cq['coupon'], cq['amount'], cq['coupon'].code
                discount_percent, discount_amount = Decimal('0'), Decimal('0.00')
        eff_discount_pct = ((discount_amount + coupon_amt) * Decimal('100') / subtotal) if subtotal else Decimal('0')

        total = subtotal - discount_amount - coupon_amt + shipping_cost

        # Store credit (2026-10-27): "Use my store credit" at checkout takes
        # as much of the order as the balance covers; the rest is paid by the
        # chosen method. If credit covers everything, the order is confirmed
        # straight away with payment method "Store Credit".
        from store_credit import services as credit
        credit_to_use = Decimal('0.00')
        if request.data.get('use_store_credit') in (True, 'true', '1', 1):
            # Michael 2026-11-22: cards flagged "no store credit" (very high value) can't be paid with credit. Credit
            # applies to everything else (their share after the community discount excluded from what credit can cover).
            blocked = sum((i.subtotal for i in items if i.product.no_store_credit), Decimal('0.00'))
            blocked_after_discount = (blocked * (Decimal('100') - eff_discount_pct) / Decimal('100')).quantize(Decimal('0.01'))
            credit_cap = max(total - blocked_after_discount, Decimal('0.00'))
            credit_to_use = min(credit.balance(request.user), credit_cap).quantize(Decimal('0.01'))
        fully_credit = credit_to_use > 0 and credit_to_use >= total
        if fully_credit:
            order_status, order_payment = 'pending', 'credit'
        else:
            order_status = 'pending_eft' if is_eft else ('awaiting_payment' if payment_method == 'payfast' else 'pending')
            order_payment = 'coc' if is_coc else payment_method

        order = Order.objects.create(
            user=request.user,
            total_price=total,
            discount_percent=discount_percent,
            discount_amount=discount_amount,
            store_credit_applied=credit_to_use,
            coupon_code=coupon_code,
            coupon_amount=coupon_amt,
            status=order_status,
            payment_method=order_payment,
            shipping_method=shipping_method,
            shipping_cost=shipping_cost,
            delivery_method='collection' if is_coc else 'courier',
            delivery_address_line1=request.data.get('address_line1', ''),
            delivery_address_line2=request.data.get('address_line2', ''),
            delivery_city=request.data.get('city', ''),
            delivery_province=request.data.get('province', ''),
            delivery_postal_code=request.data.get('postal_code', ''),
            pudo_locker_name=pudo_locker_name,
            pudo_locker_address=pudo_locker_address,
            pudo_locker_code=pudo_locker_code,
            customer_note=request.data.get('customer_note', ''),
            collection_date=collection_date,
            no_rush=no_rush,
        )
        if coupon_obj is not None:
            _coupons.redeem(coupon_obj, order, request.user, coupon_amt)
        if credit_to_use > 0:
            try:
                credit.set_order_credit(order, credit_to_use)
            except credit.StoreCreditError as e:
                transaction.set_rollback(True)
                return Response({'error': f'{e} Please refresh and try again.'}, status=status.HTTP_400_BAD_REQUEST)
        for item in items:
            order_item = OrderItem.objects.create(
                order=order,
                product=item.product,
                product_name=item.product.name,
                product_sku=item.product.csv_sku or '',
                quantity=item.quantity,
                price_at_purchase=_eff_price(item.product),
                was_on_sale=_on_sale(item.product),
                regular_price=(item.product.price if _on_sale(item.product) else None),
                sale_percent=_sale_info(item.product)[0],
            )
            item.product.stock -= item.quantity
            item.product.save()
            # Cost snapshot AFTER the full save above (which writes every column,
            # including the cost counters, from this in-memory copy).
            from products.costing import consume_cost
            cost = consume_cost(item.product_id, item.quantity)
            if cost is not None:
                OrderItem.objects.filter(pk=order_item.pk).update(unit_cost=cost)
        cart.items.all().delete()
        OrderTracking.objects.create(
            order=order,
            status=order.status,
            note='Order received successfully.' + (
                f' R{credit_to_use} paid with store credit' + ('.' if fully_credit else f'; R{order.amount_due} still to pay.')
                if credit_to_use > 0 else ''),
        )

        # Automated order-confirmation email -- fires only after the DB
        # transaction actually commits (transaction.on_commit below), NOT
        # inline here. Uses the exact same _build_invoice_html the manual
        # "Email Order" admin button already uses, so there's one source of
        # truth for what an invoice looks like.
        #
        # Michael, 2026-08-02: this used to run inline, right here, before
        # the view returned -- still inside the @transaction.atomic block.
        # If literally anything after the send raised (e.g. a hiccup while
        # serializing the response two lines below), Django rolled back the
        # whole transaction -- order, order items, stock decrement, cart
        # clear, all of it -- but the email had already gone out
        # irreversibly, since sending mail isn't part of the DB transaction
        # and can't be undone. Customer got a confirmation email for an
        # order that no longer existed in the DB, with their cart/Pile still
        # full and nothing to show for it. transaction.on_commit() defers
        # the send until Django confirms the transaction actually committed
        # -- if it rolls back for any reason, on_commit's callback is simply
        # discarded and no email goes out. Failures inside the send itself
        # are still caught and logged, never raised.
        def _send_confirmation_email():
            try:
                html, invoice_num, customer_email = _build_invoice_html(order, show_controls=False)
                if customer_email:
                    subject = f'Your PokeBulk SA Order Confirmation — Order #{order.id} ({invoice_num})'
                    text_body = strip_tags(html)
                    email = EmailMultiAlternatives(
                        subject=subject,
                        body=text_body,
                        to=[customer_email],
                        bcc=['enquiries@pokebulk.co.za'],
                    )
                    email.attach_alternative(html, 'text/html')
                    email.send(fail_silently=False)
                    logger.info(
                        "Order confirmation email sent for order_id=%s to=%s",
                        order.id, customer_email,
                    )
                else:
                    logger.warning(
                        "Order #%s placed but user_id=%s has no email on file -- confirmation not sent.",
                        order.id, order.user_id,
                    )
            except Exception:
                logger.exception(
                    "Failed to send order confirmation email for order_id=%s", order.id,
                )

        transaction.on_commit(_send_confirmation_email)

        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)


class OrderListView(generics.ListAPIView):
    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Order.objects.filter(
            user=self.request.user
        ).prefetch_related(
            Prefetch(
                'items',
                queryset=OrderItem.objects.select_related(
                    'product__category', 'product__card_set__era'
                ).prefetch_related('product__pokemon_types')
            ),
            'tracking',
        )


class OrderDetailView(generics.RetrieveAPIView):
    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Order.objects.filter(
            user=self.request.user
        ).prefetch_related(
            Prefetch(
                'items',
                queryset=OrderItem.objects.select_related(
                    'product__category', 'product__card_set__era'
                ).prefetch_related('product__pokemon_types')
            ),
            'tracking',
        )


class OrderStatusUpdateView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def patch(self, request, pk):
        try:
            # PERF FIX 2026-08-12 (Michael: "everytime i retry, it sends
            # email again!", seen on order #135 with 274 items): a bare
            # Order.objects.get() here meant the OrderSerializer(order).data
            # call at the bottom of this view triggered one extra query PER
            # item just to fetch its product -- 274+ queries for a big
            # order. Slow enough on a big order to plausibly blow past a
            # gateway timeout, which drops the client's connection before it
            # ever sees the (eventually successful) response -- the save
            # looks "failed" in the browser even though it committed and the
            # status-update email already went out, so every retry sends
            # another one. select_related/prefetch_related here cuts that
            # down to a handful of queries regardless of order size.
            order = Order.objects.select_related('user').prefetch_related(
                Prefetch('items', queryset=OrderItem.objects.select_related('product')),
                'tracking',
            ).get(pk=pk)
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)

        new_status = request.data.get('status')
        note = request.data.get('note', '')
        waybill = request.data.get('waybill_number', '')
        courier_name = request.data.get('courier_name', '')
        courier_url = request.data.get('courier_tracking_url', '')

        # status is now optional -- a request can be payment-confirmation-only
        # (see below) with no status change at all.
        if new_status is not None and new_status not in dict(Order.STATUS_CHOICES):
            return Response({'error': f'Invalid status: {new_status}'}, status=status.HTTP_400_BAD_REQUEST)

        prev_status = order.status
        if new_status is not None:
            order.status = new_status
        if waybill:
            order.waybill_number = waybill

        # Pudo auto-booking (2026-10-28): moving a locker/kiosk order to 'Courier to be Booked' books the
        # parcel with Pudo and writes the waybill onto the order BEFORE it is saved, so the status email the
        # customer gets already carries it. A failure leaves the status untouched and tells staff why; typing
        # a waybill by hand in the same request bypasses the booking (manual fallback).
        if new_status == 'booked' and prev_status != 'booked' and not waybill:
            from . import pudo
            if pudo.enabled() and order.shipping_method in pudo.LOCKER_METHODS and not order.pudo_shipment_id:
                try:
                    pudo.apply_booking(order, pudo.book_order(order))
                except pudo.PudoError as e:
                    Order.objects.filter(pk=order.pk).update(pudo_booking_error=str(e)[:300])
                    return Response(
                        {'error': f'Pudo booking failed - status NOT changed. {e} '
                                  f'(Fix it and try again, or book on Pudo yourself and type the waybill in.)'},
                        status=status.HTTP_502_BAD_GATEWAY)
        if courier_name:
            order.courier_name = courier_name
        if courier_url:
            order.courier_tracking_url = courier_url

        # Payment confirmation (2026-08-12): Michael, "only feature to add,
        # is payment confirmation, Cash - EFT - Payfast" -- EFT/Cash are
        # manual tick boxes, matching OrderAdmin's own eft_confirmed/
        # cash_confirmed fields exactly. PayFast is normally confirmed
        # automatically by the ITN webhook writing stripe_payment_intent,
        # but that field's exposed here too as an editable reference for
        # the rare case staff need to correct it by hand -- the same
        # capability OrderAdmin's collapsed "Technical" fieldset already
        # allows, just surfaced in the new staff dashboard too. Checked
        # with 'in' (not truthiness) so explicitly un-ticking a
        # confirmation (False) is distinguishable from "wasn't sent".
        if 'eft_confirmed' in request.data:
            order.eft_confirmed = bool(request.data.get('eft_confirmed'))
        if 'cash_confirmed' in request.data:
            order.cash_confirmed = bool(request.data.get('cash_confirmed'))
        if 'stripe_payment_intent' in request.data:
            order.stripe_payment_intent = request.data.get('stripe_payment_intent') or ''

        # Stashed as plain attributes (never saved to the DB) so
        # orders/signals.py's post_save receiver can build a richer
        # OrderTracking entry -- real note/waybill/created_by -- instead of
        # the bare one it used to create alone.
        #
        # Found while wiring this up: now that the signal actually fires
        # (orders/apps.py's ready() fix, earlier today), this view's OWN
        # unconditional OrderTracking.objects.create() call that used to
        # sit right after order.save() would have started producing a
        # DUPLICATE tracking row -- plus a second status-update email to
        # the customer -- every single time, since the signal already
        # creates one too whenever status changes. That call is removed
        # below entirely; the signal is now the one and only place a
        # status change ever creates a tracking row or sends the update
        # email, no matter whether the change came from this view, the
        # Django admin form, or anywhere else that calls order.save().
        order._tracking_note = note
        order._tracking_waybill = waybill
        order._tracking_created_by = request.user

        order.save()

        return Response(OrderSerializer(order).data)


class ShippingQuoteView(APIView):
    """The delivery prices for the signed-in customer's cart (parcel size is decided by card count, see
    orders/shipping.py). GET -> {cards, size, size_short, up_to_cards, prices{method: price}}."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from . import shipping as _shipping
        cart, _ = Cart.objects.get_or_create(user=request.user)
        live = [i for i in cart.items.select_related('product').all() if i.product is not None]
        n = sum(i.quantity for i in live)
        return Response(_shipping.quote(n, _shipping.min_tier_for_items(live)))


class PrepTimeView(APIView):
    """Public: the current order preparation time for the landing and
    checkout pages (2026-10-30, see orders/prep_time.py).
    GET -> {low_days, high_days, label, message, open_orders, updated_at}."""
    permission_classes = []
    authentication_classes = []

    def get(self, request):
        from . import prep_time
        est = prep_time.current()
        low, high = est.display_range()
        label = f"{low} day" + ("" if low == 1 else "s") if low == high else f"{low}\u2013{high} days"
        resp = Response({
            'low_days': low,
            'high_days': high,
            'label': label,
            'message': est.override_message if est.override_active() else '',
            'open_orders': est.open_orders,
            'updated_at': est.computed_at,
        })
        resp['Cache-Control'] = 'public, max-age=600'
        return resp


class CollectionCalendarView(APIView):
    """Public: which days can be booked for collection + upcoming public
    events (2026-10-30, orders/schedule.py). Feeds the checkout date picker
    and the /calendar page."""
    permission_classes = []
    authentication_classes = []

    def get(self, request):
        from django.utils import timezone
        from . import schedule
        from .models import CalendarEvent
        earliest, days = schedule.collection_days()
        today = timezone.localdate()
        events = CalendarEvent.objects.filter(public=True).exclude(
            end_date__lt=today).exclude(end_date__isnull=True, start_date__lt=today)[:50]
        resp = Response({
            'earliest': earliest.isoformat(),
            'days': days,
            'hours': {'weekday': '\u2013'.join(schedule.WEEKDAY_HOURS),
                      'weekend': '\u2013'.join(schedule.WEEKEND_HOURS)},
            'whatsapp': schedule.WHATSAPP_NUMBER,
            'whatsapp_link': schedule.WHATSAPP_LINK,
            'events': [{
                'id': e.id, 'title': e.title, 'kind': e.kind, 'kind_display': e.get_kind_display(),
                'start_date': e.start_date.isoformat(),
                'end_date': (e.end_date or e.start_date).isoformat(),
                'start_time': e.start_time.strftime('%H:%M') if e.start_time else None,
                'end_time': e.end_time.strftime('%H:%M') if e.end_time else None,
                'venue': e.venue, 'details': e.details,
                'blocks_collection': e.blocks_collection,
            } for e in events],
        })
        resp['Cache-Control'] = 'public, max-age=300'
        return resp


class AdminCalendarEventListView(generics.ListCreateAPIView):
    """Staff Calendar tab (2026-10-30): GET upcoming (or ?past=1 for all),
    POST to add. Same rules as Django admin's CalendarEvent."""
    permission_classes = [IsAdminUser]
    pagination_class = None

    def get_serializer_class(self):
        from .serializers import CalendarEventSerializer
        return CalendarEventSerializer

    def get_queryset(self):
        from django.utils import timezone
        from .models import CalendarEvent
        qs = CalendarEvent.objects.all()
        if self.request.query_params.get('past') != '1':
            today = timezone.localdate()
            qs = qs.exclude(end_date__lt=today).exclude(end_date__isnull=True, start_date__lt=today)
        return qs.order_by('start_date', 'start_time')


class AdminCalendarEventDetailView(generics.RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAdminUser]

    def get_serializer_class(self):
        from .serializers import CalendarEventSerializer
        return CalendarEventSerializer

    def get_queryset(self):
        from .models import CalendarEvent
        return CalendarEvent.objects.all()


class PudoLockerSearchView(APIView):
    """Public locker/kiosk search for the checkout / profile pickers: GET ?q=sandton -> [{code,name,address,town}]."""
    permission_classes = []
    authentication_classes = []

    def get(self, request):
        from . import pudo
        try:
            return Response({'results': pudo.search_lockers(request.query_params.get('q', ''))})
        except pudo.PudoError as e:
            return Response({'results': [], 'error': str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


class AdminOrderPudoBookView(APIView):
    """Book (or re-try booking) this order's Pudo shipment without changing its status."""
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def post(self, request, pk):
        from . import pudo
        order = get_object_or_404(Order.objects.select_related('user'), pk=pk)
        if order.pudo_shipment_id:
            return Response({'error': f'Already booked (waybill {order.waybill_number}).'}, status=status.HTTP_400_BAD_REQUEST)
        if not pudo.enabled():
            return Response({'error': 'Pudo booking is switched off (PUDO_BOOKING_ENABLED).'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            pudo.apply_booking(order, pudo.book_order(order))
        except pudo.PudoError as e:
            Order.objects.filter(pk=order.pk).update(pudo_booking_error=str(e)[:300])
            return Response({'error': str(e)}, status=status.HTTP_502_BAD_GATEWAY)
        order.save(update_fields=['waybill_number', 'courier_name', 'courier_tracking_url', 'pudo_shipment_id',
                                  'pudo_pin', 'pudo_booked_at', 'pudo_booking_error'])
        return Response(AdminOrderListSerializer(order).data)


class AdminOrderPudoWaybillView(APIView):
    """Signed PDF url of the Pudo waybill for this order (frontend opens it in a new tab)."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        from . import pudo
        order = get_object_or_404(Order, pk=pk)
        if not order.pudo_shipment_id:
            return Response({'error': 'This order has no Pudo booking.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            return Response({'url': pudo.waybill_pdf_url(order.pudo_shipment_id)})
        except pudo.PudoError as e:
            return Response({'error': str(e)}, status=status.HTTP_502_BAD_GATEWAY)


# Standard Pudo prices -- MUST mirror SHIPPING_OPTIONS in
# pokemart-frontend/src/app/checkout/page.tsx. Staff can override the price per
# order (the request's shipping_cost wins), these are just the prefilled default.
PUDO_RATES = {
    'pudo_locker': Decimal('75'),
    'pudo_kiosk': Decimal('85'),
    'pudo_medium': Decimal('95'),
    'pudo_door': Decimal('105'),
}


class OrderDeliveryUpdateView(APIView):
    """Staff: change how an existing order is delivered (Michael, 2026-10-13:
    "customer want to change order from 'Collection' to Pudo can you add the
    ability to Staff section?"). Switches shipping_method/delivery_method,
    stores the locker (or door address), swaps the old shipping charge for the
    new one inside total_price, and logs a tracking note.

    Collection -> courier orders were Cash on Collection, i.e. unpaid, and now
    ship before the customer arrives -- so the request MUST say how they'll pay
    (payment_method eft|payfast). If the order is still plain 'pending' and not
    yet paid, status moves to Awaiting EFT / PayFast Payment (the normal status
    email goes out) so it can't be packed unpaid."""
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def patch(self, request, pk):
        try:
            order = Order.objects.select_for_update().get(pk=pk)
        except Order.DoesNotExist:
            return Response({'error': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)

        if order.status in ('cancelled', 'invoiced'):
            return Response({'error': f'Order is {order.get_status_display()} -- delivery can no longer be changed.'},
                            status=status.HTTP_400_BAD_REQUEST)

        method = (request.data.get('shipping_method') or '').strip()
        if method != 'collection' and method not in PUDO_RATES:
            return Response({'error': 'shipping_method must be collection or one of: ' + ', '.join(PUDO_RATES)},
                            status=status.HTTP_400_BAD_REQUEST)

        locker_name = (request.data.get('pudo_locker_name') or '').strip()
        locker_address = (request.data.get('pudo_locker_address') or '').strip()
        locker_code = (request.data.get('pudo_locker_code') or '').strip().upper()[:50]
        addr1 = (request.data.get('address_line1') or '').strip()
        addr2 = (request.data.get('address_line2') or '').strip()
        city = (request.data.get('city') or '').strip()
        province = (request.data.get('province') or '').strip()
        postal = (request.data.get('postal_code') or '').strip()

        # Same rules as checkout: locker-to-* needs a locker, door needs an address.
        if method in ('pudo_locker', 'pudo_kiosk', 'pudo_medium') and (not locker_name or not locker_address):
            return Response({'error': 'Please enter the Pudo locker/kiosk name and address.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if method == 'pudo_door' and not (addr1 and city and postal):
            return Response({'error': 'Door delivery needs address line 1, city and postal code.'},
                            status=status.HTTP_400_BAD_REQUEST)

        if 'shipping_cost' in request.data and str(request.data.get('shipping_cost')).strip() != '':
            try:
                new_cost = Decimal(str(request.data.get('shipping_cost'))).quantize(Decimal('0.01'))
                if new_cost < 0:
                    raise ValueError
            except Exception:
                return Response({'error': 'shipping_cost must be a number, 0 or more.'},
                                status=status.HTTP_400_BAD_REQUEST)
        else:
            from . import shipping as _shipping
            _oi = list(order.items.select_related('product').all())
            new_cost = _shipping.shipping_price(method, sum(i.quantity for i in _oi),
                                                _shipping.min_tier_for_items(_oi)).quantize(Decimal('0.01'))

        old_method_label = order.get_shipping_method_display() or order.shipping_method or '—'
        old_cost = order.shipping_cost or Decimal('0')
        was_paid = bool(order.stripe_payment_intent) or order.eft_confirmed or order.cash_confirmed or order.paid_by_credit

        payment_method = (request.data.get('payment_method') or '').strip()
        if payment_method and payment_method not in ('eft', 'payfast', 'coc'):
            return Response({'error': 'payment_method must be eft, payfast or coc.'},
                            status=status.HTTP_400_BAD_REQUEST)
        going_courier = method != 'collection'
        if going_courier and order.payment_method == 'coc' and not was_paid and payment_method not in ('eft', 'payfast'):
            return Response({'error': 'This was a Cash on Collection order -- choose how the customer will pay '
                                      'for courier delivery (EFT or PayFast).'},
                            status=status.HTTP_400_BAD_REQUEST)

        # ---- apply -------------------------------------------------------
        order.shipping_method = method
        order.delivery_method = 'courier' if going_courier else 'collection'
        order.shipping_cost = new_cost
        order.total_price = (order.total_price - old_cost + new_cost).quantize(Decimal('0.01'))
        order.pudo_locker_name = locker_name if method in ('pudo_locker', 'pudo_kiosk', 'pudo_medium') else ''
        order.pudo_locker_address = locker_address if method in ('pudo_locker', 'pudo_kiosk', 'pudo_medium') else ''
        order.pudo_locker_code = locker_code if method in ('pudo_locker', 'pudo_kiosk', 'pudo_medium') else ''
        if method == 'pudo_door':
            order.delivery_address_line1, order.delivery_address_line2 = addr1, addr2
            order.delivery_city, order.delivery_province, order.delivery_postal_code = city, province, postal
        elif method == 'collection':
            order.delivery_address_line1 = order.delivery_address_line2 = ''
            order.delivery_city = order.delivery_province = order.delivery_postal_code = ''
        if payment_method:
            order.payment_method = payment_method

        status_changed = False
        if going_courier and not was_paid and order.status == 'pending' and payment_method in ('eft', 'payfast'):
            order.status = 'pending_eft' if payment_method == 'eft' else 'awaiting_payment'
            status_changed = True

        parts = [f'Delivery changed by staff: {old_method_label} -> {order.get_shipping_method_display()}']
        if method in ('pudo_locker', 'pudo_kiosk', 'pudo_medium'):
            parts.append(f'Locker: {locker_name}, {locker_address}')
        if method == 'pudo_door':
            parts.append(f'Address: {addr1}, {city} {postal}')
        parts.append(f'Shipping R{old_cost} -> R{new_cost}; new total R{order.total_price}')
        if payment_method:
            parts.append(f'Payment: {order.get_payment_method_display()}')
        note = '. '.join(parts) + '.'

        # Store credit can never be more than the (new) order total.
        if order.store_credit_applied and order.store_credit_applied > order.total_price:
            from store_credit import services as credit
            order.store_credit_applied = credit.set_order_credit(order, order.total_price, created_by=request.user)
            note += f' Store credit reduced to R{order.store_credit_applied}.'

        if status_changed:
            # post_save signal writes the tracking row + customer status email
            order._tracking_note = note
            order._tracking_waybill = ''
            order._tracking_created_by = request.user
            order.save()
        else:
            order.save()
            OrderTracking.objects.create(order=order, status=order.status, note=note, created_by=request.user)

        data = AdminOrderListSerializer(order).data
        data['note'] = note
        return Response(data)


# =============================================================================
# BUYING INVOICES (staff dashboard, 2026-10-13) -- Michael: "create a buying
# invoice from customer, which can add the stock to the site once I complete
# the invoice... run the same as manual invoicing from staff page."
# Draft (editable) -> Paid (seller paid) -> Complete (adds each catalogue
# line to LIVE website stock, once; off-catalogue lines add nothing).
# =============================================================================

def _buy_invoice_qs():
    return BuyOrder.objects.select_related('user').prefetch_related(
        Prefetch('items', queryset=BuyOrderItem.objects.select_related('product', 'accessory', 'stock_product').prefetch_related('sorts__product'))
    )


def _parse_buy_lines(raw_items, bulk=False):
    """-> (lines, error). Validates and normalises the posted item lines.
    bulk=True: a Bulk Buy-in -- every line must be a bundle (Commons / Holos /
    Reverse Holos); bulk=False: bundle lines are not allowed."""
    if not isinstance(raw_items, list) or not raw_items:
        return None, 'Add at least one line to the invoice.'
    lines = []
    for n, it in enumerate(raw_items, 1):
        if not isinstance(it, dict):
            return None, f'Line {n} is invalid.'
        has_bundle = bool((it.get('bundle_type') or '').strip())
        if bulk and not has_bundle:
            return None, f'Line {n}: a bulk buy-in only takes bundle lines (Commons, Holos, Reverse Holos, Energies or Deck Exclusives).'
        if has_bundle and not bulk:
            return None, f'Line {n}: bulk bundles go on a Bulk Buy-in, not a standard buying invoice.'
        product = None
        pid = it.get('product_id')
        if pid:
            product = PokemonProduct.objects.filter(pk=pid).first()
            if product is None:
                return None, f'Line {n}: that card no longer exists.'
        # Accessory / sealed line (2026-10-26) -- only when no card is linked.
        accessory = None
        aid = it.get('accessory_id')
        if aid and not product:
            from accessories.models import Accessory
            accessory = Accessory.objects.filter(pk=aid).first()
            if accessory is None:
                return None, f'Line {n}: that accessory no longer exists.'
        description = (it.get('description') or '').strip()
        if accessory and not description:
            description = accessory.name
        # Bulk bundle (2026-10-28): an unsorted Common / Holo / Reverse Holo bundle.
        # Never linked to a card or accessory; adds no stock on Complete.
        bundle_type = (it.get('bundle_type') or '').strip().lower()
        if bundle_type:
            if bundle_type not in dict(BuyOrderItem.BUNDLE_TYPE_CHOICES):
                return None, f'Line {n}: pick a valid bundle type.'
            product = None
            accessory = None
            if not description:
                label = dict(BuyOrderItem.BUNDLE_TYPE_CHOICES)[bundle_type]
                where = (it.get('set_name') or '').strip() or 'mixed sets'
                description = f'Bulk bundle - {label} - {where}'
        if not product and not accessory and not description:
            return None, f'Line {n}: pick a card or type a description.'
        try:
            qty = int(it.get('quantity') or 1)
            if qty < 1:
                raise ValueError
        except (TypeError, ValueError):
            return None, f'Line {n}: quantity must be 1 or more.'
        try:
            price = Decimal(str(it.get('unit_price') if it.get('unit_price') not in (None, '') else '0')).quantize(Decimal('0.01'))
            if price < 0:
                raise ValueError
        except Exception:
            return None, f'Line {n}: price paid must be a number, 0 or more.'
        condition = (it.get('condition') or 'NM').strip().upper()
        if condition not in dict(BuyOrderItem.CONDITION_CHOICES):
            return None, f'Line {n}: invalid condition.'
        sell_raw = it.get('sell_price')
        sell_price = None
        if sell_raw not in (None, ''):
            try:
                sell_price = Decimal(str(sell_raw)).quantize(Decimal('0.01'))
                if sell_price < 0:
                    raise ValueError
            except Exception:
                return None, f'Line {n}: sell price must be a number, 0 or more.'
            if sell_price == 0:
                sell_price = None
            elif not product and not accessory:
                sell_price = None  # off-catalogue lines have no site price to set
        # Selling price as a % of the condition-adjusted TCG price (what the
        # nightly sync will keep applying).
        tcg_snapshot = None
        if product and product.price and product.price > 0:
            tcg_snapshot = (product.price * Decimal(str(PokemonProduct.CONDITION_MULTIPLIERS.get(condition, 1.0)))).quantize(Decimal('0.01'))
        if accessory:
            condition = 'NM'  # condition only applies to cards
            if accessory.price and accessory.price > 0:
                tcg_snapshot = Decimal(accessory.price).quantize(Decimal('0.01'))
        sell_pct = None
        if sell_price and tcg_snapshot:
            sell_pct = (sell_price / tcg_snapshot * 100).quantize(Decimal('0.01'))
        if accessory:
            lines.append(dict(
                sell_pct=sell_pct, product=None, accessory=accessory, description=description,
                set_name=accessory.get_category_display(), card_number='', variant='',
                quantity=qty, unit_price=price, condition='NM', sell_price=sell_price,
                # Reference price for an accessory = its current site price.
                tcg_price=tcg_snapshot,
            ))
            continue
        lines.append(dict(
            sell_pct=sell_pct, bundle_type=bundle_type,
            product=product, description=description,
            set_name=(it.get('set_name') or '').strip(), card_number=str(it.get('card_number') or '').strip(),
            variant=(it.get('variant') or '').strip(), quantity=qty, unit_price=price,
            condition=condition, sell_price=sell_price,
            no_store_credit=bool(product) and it.get('no_store_credit') in (True, 'true', '1', 1),
            # Snapshot of the condition-adjusted reference price (NM site price x
            # condition multiplier) -- what the client receipt shows as "TCG price".
            tcg_price=(
                (product.price * Decimal(str(PokemonProduct.CONDITION_MULTIPLIERS.get(condition, 1.0)))).quantize(Decimal('0.01'))
                if product and product.price and product.price > 0 else None
            ),
        ))
    return lines, None


def _apply_buy_payload(buy, data):
    """Copy seller/notes fields from the request onto `buy` (not saved)."""
    for f in ('seller_name', 'seller_email', 'seller_phone', 'seller_note', 'internal_note'):
        if f in data:
            setattr(buy, f, (data.get(f) or '').strip())
    if 'amount_paid' in data:
        raw = data.get('amount_paid')
        if raw in (None, ''):
            buy.amount_paid = None
        else:
            try:
                amt = Decimal(str(raw)).quantize(Decimal('0.01'))
                if amt >= 0:
                    buy.amount_paid = amt
            except Exception:
                pass
    # Box # is auto-assigned on first save; staff may override it with a
    # positive whole number. Blank / invalid leaves the current value alone.
    if 'box_number' in data:
        try:
            bn = int(str(data.get('box_number')).strip())
            if bn > 0:
                buy.box_number = bn
        except (TypeError, ValueError):
            pass
    if 'user_id' in data:
        from django.contrib.auth import get_user_model
        uid = data.get('user_id')
        buy.user = get_user_model().objects.filter(pk=uid).first() if uid else None
    # Store credit part of the payout (2026-10-27). Only changeable while
    # Draft -- the credit is issued when the invoice is marked Paid.
    if 'store_credit_amount' in data and buy.status in ('draft', None, ''):
        raw = data.get('store_credit_amount')
        try:
            amt = Decimal(str(raw if raw not in (None, '') else '0')).quantize(Decimal('0.01'))
            buy.store_credit_amount = max(amt, Decimal('0.00'))
        except Exception:
            pass


class AdminBuyCardBrowseView(APIView):
    """Card browser for the buying-invoice screen (same behaviour as the
    Manual Invoice POS search, but JWT-auth for the staff dashboard).
    ?set_code=X  -> the whole set (NM only, card number order, max 500)
    ?term=abc    -> free-text name/sku/set search (2+ chars, max 30)"""
    permission_classes = [IsAdminUser]

    def get(self, request):
        set_code = request.query_params.get('set_code', '').strip()
        term = request.query_params.get('term', '').strip()
        variant = request.query_params.get('variant', '').strip()
        if not set_code and len(term) < 2:
            return Response({'results': []})
        products = PokemonProduct.objects.select_related('card_set').filter(condition='NM')
        if set_code:
            # Home set OR a set the card is shared with (e.g. BLK/WHT Energy).
            shared = PokemonProduct.objects.filter(also_in_sets__code=set_code).values('id')
            products = products.filter(Q(card_set__code=set_code) | Q(id__in=shared))
            if term:
                products = products.filter(name__icontains=term)
            if variant:
                products = products.filter(variant_override=variant)
            # 2026-10-24: cap raised 500 -> 2500 (see orders/admin.py pos_search_view).
            products = products.order_by('card_number', 'variant_sort', 'name')[:2500]
            from products.energy_order import ERA_ENERGY_SET_CODES, browse_sort_key
            if set_code in ERA_ENERGY_SET_CODES:   # per-era Energy set: release date, then Grass/Fire/Water... order
                products = sorted(products, key=browse_sort_key)
        else:
            products = products.filter(
                Q(name__icontains=term) | Q(sku__icontains=term) |
                Q(card_set__name__icontains=term) | Q(card_set__code__icontains=term)
            )
            if variant:
                products = products.filter(variant_override=variant)
            products = products.order_by('-card_set__release_date', 'name')[:30]
        return Response({'results': [{
            'id': p.id, 'name': p.name,
            'set_name': p.card_set.name if p.card_set else '',
            'set_code': p.card_set.code if p.card_set else '',
            'card_number': p.card_number or '',
            'variant': p.variant_override or '',
            'price': float(p.price or 0), 'stock': p.stock,
            'image_url': p.image_url or '',  # 2026-11-15: so a card in a customer's video can be matched by sight
            'no_store_credit': bool(p.no_store_credit),  # 2026-11-22: already flagged on the site -> tick-box starts ticked
        } for p in products]})


def _accessory_row(a):
    return {
        'id': a.id, 'sku': a.sku, 'name': a.name, 'category': a.category,
        'category_display': a.get_category_display(), 'manufacturer': a.manufacturer,
        'price': float(a.price or 0), 'stock': a.stock, 'image_url': a.image_url,
        'barcode': a.barcode or '', 'tcgcsv_product_id': a.tcgcsv_product_id,
    }


class AdminBuyAccessoryBrowseView(APIView):
    """Accessory / sealed search for the buying-invoice screen (2026-10-26).
    ?term=abc (2+ chars: name / SKU / manufacturer / barcode / TCGCSV id)
    ?category=playmats (optional filter; on its own lists that category).
    Searches every accessory row, in stock or not -- sync_accessories has
    already imported the Pokemon TCGCSV accessory catalogue at stock 0."""
    permission_classes = [IsAdminUser]

    def get(self, request):
        from accessories.models import Accessory
        term = request.query_params.get('term', '').strip()
        category = request.query_params.get('category', '').strip()
        if not category and len(term) < 2:
            return Response({'results': [], 'categories': Accessory.CATEGORY_CHOICES})
        qs = Accessory.objects.all()
        if category:
            qs = qs.filter(category=category)
        for word in term.split():
            q = (Q(name__icontains=word) | Q(sku__iexact=word) | Q(manufacturer__icontains=word)
                 | Q(barcode=word))
            if word.isdigit():
                q |= Q(tcgcsv_product_id=int(word))
            qs = qs.filter(q)
        qs = qs.order_by('-stock', 'name')[:60]
        return Response({'results': [_accessory_row(a) for a in qs], 'categories': Accessory.CATEGORY_CHOICES})


class AdminBuyAccessoryCreateView(APIView):
    """POST: add a product that isn't in the catalogue yet, straight from the
    buying-invoice screen (2026-10-26). Body: name, category, price (site
    sell price, R), optional manufacturer, barcode, tcgcsv_product_id,
    image_url. Created with stock 0 (stock only arrives when the invoice is
    completed). Image: an uploaded/pasted URL, else the TCGplayer 200w image
    for tcgcsv_product_id -- either way re-hosted on R2 (CLAUDE.md).
    If tcgcsv_product_id already exists, that row is returned instead."""
    permission_classes = [IsAdminUser]

    def post(self, request):
        from accessories.models import Accessory
        from accessories.r2 import rehost_from_url, TCGPLAYER_IMAGE
        d = request.data
        tid = d.get('tcgcsv_product_id')
        try:
            tid = int(str(tid).strip()) if tid not in (None, '') else None
        except (TypeError, ValueError):
            return Response({'error': 'TCGplayer product ID must be a number.'}, status=status.HTTP_400_BAD_REQUEST)
        if tid:
            existing = Accessory.objects.filter(tcgcsv_product_id=tid).first()
            if existing:
                return Response({'result': _accessory_row(existing), 'message': 'Already in the catalogue -- using it.'})
        name = (d.get('name') or '').strip()
        if not name:
            return Response({'error': 'Name is required.'}, status=status.HTTP_400_BAD_REQUEST)
        category = (d.get('category') or 'other').strip()
        if category not in dict(Accessory.CATEGORY_CHOICES):
            return Response({'error': 'Invalid category.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            price = Decimal(str(d.get('price') or '0')).quantize(Decimal('0.01'))
            if price < 0:
                raise ValueError
        except Exception:
            return Response({'error': 'Sell price must be a number, 0 or more.'}, status=status.HTTP_400_BAD_REQUEST)
        barcode = (d.get('barcode') or '').strip() or None
        if barcode and Accessory.objects.filter(barcode=barcode).exists():
            return Response({'error': 'Another product already has that barcode.'}, status=status.HTTP_400_BAD_REQUEST)
        acc = Accessory.objects.create(
            name=name[:200], category=category, price=price, price_locked=price > 0,
            manufacturer=(d.get('manufacturer') or '').strip()[:100], barcode=barcode,
            tcgcsv_product_id=tid, stock=0, is_active=True,
            tcgplayer_url=f'https://www.tcgplayer.com/product/{tid}' if tid else '',
        )
        src = (d.get('image_url') or '').strip() or (TCGPLAYER_IMAGE.format(pid=tid) if tid else '')
        message = 'Product added.'
        if src:
            try:
                rehost_from_url(acc, src)
            except Exception as e:
                message = f'Product added, but the image could not be copied to R2 ({e}). Add one in Django admin.'
        acc.refresh_from_db()
        return Response({'result': _accessory_row(acc), 'message': message}, status=status.HTTP_201_CREATED)


class AdminCardTraceView(APIView):
    """Cost trace for one card (2026-10-16): where the stock came from (completed
    buying invoices -> box, seller, real cost) and what it sold for vs what it
    cost. ?product_id=<id>  (a played copy's id works too)."""
    permission_classes = [IsAdminUser]

    def get(self, request):
        try:
            pid = int(request.query_params.get('product_id'))
        except (TypeError, ValueError):
            return Response({'error': 'product_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        p = PokemonProduct.objects.select_related('card_set').filter(pk=pid).first()
        if p is None:
            return Response({'error': 'Card not found.'}, status=status.HTTP_404_NOT_FOUND)

        # Purchases: lines whose stock went to this row (stock_product) or, for
        # older completed lines, whose product is this row.
        buys = (BuyOrderItem.objects.select_related('buy_order')
                .filter(Q(stock_product_id=pid) | Q(stock_product__isnull=True, product_id=pid))
                .filter(buy_order__status='complete').order_by('-buy_order__completed_at')[:50])
        purchases = [{
            'buy_number': b.buy_order.buy_number, 'box_number': b.buy_order.box_number,
            'seller': b.buy_order.seller_name,
            'date': (b.buy_order.completed_at or b.buy_order.created_at).isoformat(),
            'quantity': b.quantity, 'condition': b.condition,
            'invoice_price': str(b.unit_price),
            'real_cost': str(b.buy_order.effective_unit_cost(b).quantize(Decimal('0.01'))),
            'sell_price': str(b.sell_price) if b.sell_price else None,
        } for b in buys]

        sales = []
        for oi in OrderItem.objects.filter(product_id=pid).select_related('order').order_by('-order__created_at')[:30]:
            sales.append({'source': f'Order #{oi.order_id}', 'date': oi.order.created_at.isoformat(),
                          'quantity': oi.quantity, 'price': str(oi.price_at_purchase),
                          'unit_cost': str(oi.unit_cost.quantize(Decimal('0.01'))) if oi.unit_cost is not None else None})
        for mi in ManualInvoiceItem.objects.filter(product_id=pid).select_related('invoice').order_by('-invoice__created_at')[:30]:
            sales.append({'source': mi.invoice.invoice_number, 'date': mi.invoice.created_at.isoformat(),
                          'quantity': mi.quantity, 'price': str(mi.unit_price or 0),
                          'unit_cost': str(mi.unit_cost.quantize(Decimal('0.01'))) if mi.unit_cost is not None else None})
        sales.sort(key=lambda r: r['date'], reverse=True)

        revenue = cogs = Decimal('0')
        units_costed = 0
        for r in sales:
            if r['unit_cost'] is not None:
                q = r['quantity']
                revenue += Decimal(r['price']) * q
                cogs += Decimal(r['unit_cost']) * q
                units_costed += q
        return Response({
            'product': {
                'id': p.id, 'name': p.name, 'set_name': p.card_set.name if p.card_set else '',
                'card_number': p.card_number, 'variant': p.variant_override or 'N', 'condition': p.condition,
                'stock': p.stock, 'price': str(p.price), 'price_locked': p.price_locked,
                'cost_units': p.cost_units, 'avg_cost': str(p.avg_cost) if p.avg_cost is not None else None,
                'cost_on_hand': str(p.cost_total),
            },
            'purchases': purchases,
            'sales': sales[:40],
            'sales_summary': {
                'units_costed': units_costed, 'revenue': str(revenue.quantize(Decimal('0.01'))),
                'cost': str(cogs.quantize(Decimal('0.01'))), 'profit': str((revenue - cogs).quantize(Decimal('0.01'))),
            },
        })


class AdminBuyInvoiceListView(generics.ListAPIView):
    """GET: staff list (status/search filters, newest first).
    POST: create a DRAFT buying invoice with its lines."""
    serializer_class = BuyInvoiceSerializer
    permission_classes = [IsAdminUser]

    def get_queryset(self):
        qs = _buy_invoice_qs()
        st = self.request.query_params.get('status')
        if st in dict(BuyOrder.STATUS_CHOICES):
            qs = qs.filter(status=st)
        kind = self.request.query_params.get('kind')
        if kind in dict(BuyOrder.KIND_CHOICES):
            qs = qs.filter(kind=kind)
        search = self.request.query_params.get('search', '').strip()
        if search:
            q = (Q(seller_name__icontains=search) | Q(seller_email__icontains=search)
                 | Q(buy_number__icontains=search) | Q(seller_phone__icontains=search))
            if search.lstrip('#').isdigit():
                q |= Q(box_number=int(search.lstrip('#')))
            qs = qs.filter(q)
        return qs.order_by('-created_at')

    @transaction.atomic
    def post(self, request):
        data = request.data
        if not (data.get('seller_name') or '').strip():
            return Response({'error': 'Seller name is required.'}, status=status.HTTP_400_BAD_REQUEST)
        is_bulk = (data.get('kind') or '') == 'bulk'
        lines, err = _parse_buy_lines(data.get('items'), bulk=is_bulk)
        if err:
            return Response({'error': err}, status=status.HTTP_400_BAD_REQUEST)
        buy = BuyOrder(stock_mode='site', status='draft', created_by=request.user, kind='bulk' if is_bulk else 'standard')
        _apply_buy_payload(buy, data)
        buy.save()
        for ln in lines:
            BuyOrderItem.objects.create(buy_order=buy, **ln)
        buy = _buy_invoice_qs().get(pk=buy.pk)
        return Response(BuyInvoiceSerializer(buy).data, status=status.HTTP_201_CREATED)


class AdminBuyInvoiceDetailView(APIView):
    """GET one / PATCH edit. Lines can only be changed while Draft; once Paid
    only seller details and notes are editable; Complete/Cancelled are locked."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        buy = _buy_invoice_qs().filter(pk=pk).first()
        if buy is None:
            return Response({'error': 'Buying invoice not found.'}, status=status.HTTP_404_NOT_FOUND)
        return Response(BuyInvoiceSerializer(buy).data)

    @transaction.atomic
    def patch(self, request, pk):
        buy = BuyOrder.objects.select_for_update().filter(pk=pk).first()
        if buy is None:
            return Response({'error': 'Buying invoice not found.'}, status=status.HTTP_404_NOT_FOUND)
        if buy.stock_mode != 'site':
            return Response({'error': 'Legacy POS buy orders are edited in Django admin.'}, status=status.HTTP_400_BAD_REQUEST)
        if buy.status in ('complete', 'cancelled'):
            return Response({'error': f'A {buy.get_status_display().lower()} invoice can no longer be edited.'},
                            status=status.HTTP_400_BAD_REQUEST)
        data = request.data
        if 'seller_name' in data and not (data.get('seller_name') or '').strip():
            return Response({'error': 'Seller name is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if buy.status != 'draft' and buy.store_credit_amount:
            new_uid = data.get('user_id', buy.user_id) or None
            if 'user_id' in data and (int(new_uid) if new_uid else None) != buy.user_id:
                return Response({'error': 'Store credit has already been paid to this seller account. '
                                          'Move the invoice back to Draft before changing the account.'},
                                status=status.HTTP_400_BAD_REQUEST)
        if 'items' in data:
            if buy.status != 'draft':
                return Response({'error': 'Lines can only be changed while the invoice is a Draft. Un-pay it first.'},
                                status=status.HTTP_400_BAD_REQUEST)
            lines, err = _parse_buy_lines(data.get('items'), bulk=(buy.kind == 'bulk'))
            if err:
                return Response({'error': err}, status=status.HTTP_400_BAD_REQUEST)
            buy.items.all().delete()
            for ln in lines:
                BuyOrderItem.objects.create(buy_order=buy, **ln)
        _apply_buy_payload(buy, data)
        buy.save()
        return Response(BuyInvoiceSerializer(_buy_invoice_qs().get(pk=buy.pk)).data)


def _sort_bulk(buy_pk, raw_sorts, user):
    """Move cards sorted OUT of a bulk buy-in's bundles INTO live stock (2026-10-28).
    raw_sorts: [{item_id, product_id, quantity, condition?}]. Atomic. Each card's real
    cost is its bundle's price per card scaled to what was actually paid, so the stock
    carries the right cost for margins. A bundle line can never be over-sorted.
    Returns a user-facing message; raises ValueError with a user-facing reason."""
    from products.models import log_stock_movement
    from products.costing import add_cost
    from .models import _played_copy_for

    if not isinstance(raw_sorts, list) or not raw_sorts:
        raise ValueError('Add at least one card to sort.')
    with transaction.atomic():
        buy = BuyOrder.objects.select_for_update().get(pk=buy_pk)
        if buy.kind != 'bulk':
            raise ValueError('Only a Bulk Buy-in can be sorted.')
        if buy.status not in ('paid', 'complete'):
            raise ValueError('Mark the bulk buy-in as paid before sorting its cards into stock.')
        items = {i.pk: i for i in buy.items.all() if i.bundle_type}

        # Validate every row and total per bundle line first (nothing changes until all pass).
        planned, per_item = [], {}
        for n, s in enumerate(raw_sorts, 1):
            if not isinstance(s, dict):
                raise ValueError(f'Row {n} is invalid.')
            try:
                item = items[int(s.get('item_id'))]
            except (KeyError, TypeError, ValueError):
                raise ValueError(f'Row {n}: pick which bundle the card came from.')
            try:
                qty = int(s.get('quantity'))
                if qty < 1:
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError(f'Row {n}: quantity must be 1 or more.')
            prod = PokemonProduct.objects.filter(pk=s.get('product_id')).first()
            if prod is None:
                raise ValueError(f'Row {n}: that card no longer exists.')
            cond = (s.get('condition') or 'NM').strip().upper()
            if cond not in dict(BuyOrderItem.CONDITION_CHOICES):
                raise ValueError(f'Row {n}: invalid condition.')
            per_item[item.pk] = per_item.get(item.pk, 0) + qty
            planned.append((item, prod, qty, cond))
        for pk_, total in per_item.items():
            it = items[pk_]
            if total > it.remaining_qty:
                raise ValueError(
                    f'Too many cards for “{it.description}”: you are adding {total} but only {it.remaining_qty} '
                    f'of its {it.quantity} are still unsorted.')

        added = 0
        for item, prod, qty, cond in planned:
            target = PokemonProduct.objects.select_for_update().get(pk=prod.pk)
            if cond != 'NM' and target.condition == 'NM':
                target = _played_copy_for(target, cond, None)
                target = PokemonProduct.objects.select_for_update().get(pk=target.pk)
            old = target.stock
            PokemonProduct.objects.filter(pk=target.pk).update(stock=old + qty)
            log_stock_movement(target.pk, old, old + qty, source='buyin', user=user)
            unit = buy.effective_unit_cost(item)
            add_cost(target.pk, qty, unit)
            BulkSortEntry.objects.create(
                item=item, product=prod, stock_product=target, quantity=qty, condition=cond,
                unit_cost=unit, created_by=user if getattr(user, 'pk', None) else None,
            )
            added += qty
        if not buy.cost_applied:
            BuyOrder.objects.filter(pk=buy.pk).update(cost_applied=True)
        remaining = sum(i.remaining_qty for i in BuyOrder.objects.get(pk=buy.pk).items.all() if i.bundle_type)
    return f'{added} card(s) added to live stock from the bulk buy-in. {remaining} card(s) still unsorted.'


class AdminBuyInvoiceActionView(APIView):
    """POST {action: mark_paid|unpay|complete|cancel|sort_bulk, payment_method?}"""
    permission_classes = [IsAdminUser]

    def post(self, request, pk):
        action = (request.data.get('action') or '').strip()
        buy = BuyOrder.objects.filter(pk=pk).first()
        if buy is None:
            return Response({'error': 'Buying invoice not found.'}, status=status.HTTP_404_NOT_FOUND)
        if buy.stock_mode != 'site':
            return Response({'error': 'Legacy POS buy orders have no status flow.'}, status=status.HTTP_400_BAD_REQUEST)

        message = ''
        if action == 'set_premium':
            buy.premium_accepted = bool(request.data.get('premium_accepted'))
            buy.save(update_fields=['premium_accepted', 'updated_at'])
            message = 'Premium marked as accepted.' if buy.premium_accepted else 'Premium flag cleared.'
        elif action in ('set_amount_paid', 'apply_cost'):
            # Allowed in ANY status except cancelled (BUY-00003: "I only paid R3400").
            try:
                with transaction.atomic():
                    buy = BuyOrder.objects.select_for_update().get(pk=pk)
                    if buy.status == 'cancelled':
                        return Response({'error': 'A cancelled invoice has no cost.'}, status=status.HTTP_400_BAD_REQUEST)
                    if action == 'set_amount_paid':
                        raw = request.data.get('amount_paid')
                        if raw in (None, ''):
                            buy.amount_paid = None
                        else:
                            try:
                                amt = Decimal(str(raw)).quantize(Decimal('0.01'))
                                if amt < 0:
                                    raise ValueError
                            except Exception:
                                return Response({'error': 'Amount paid must be a number, 0 or more.'}, status=status.HTTP_400_BAD_REQUEST)
                            buy.amount_paid = amt
                        buy.save(update_fields=['amount_paid', 'updated_at'])
                        if buy.cost_applied:
                            buy.reapply_costs()
                        message = 'Actual amount paid saved' + (' and stock cost re-priced.' if buy.cost_applied else '.')
                    else:
                        units = buy.apply_cost_retroactively()
                        message = f'Cost recorded for {units} unit(s) still in stock.'
            except ValueError as e:
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        elif action == 'sort_bulk':
            if buy.kind != 'bulk':
                return Response({'error': 'Only a Bulk Buy-in can be sorted.'}, status=status.HTTP_400_BAD_REQUEST)
            try:
                message = _sort_bulk(pk, request.data.get('sorts'), request.user)
            except ValueError as e:
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        elif action == 'complete' and buy.kind == 'bulk':
            return Response({'error': 'A Bulk Buy-in has no completion step -- sort its cards into stock instead.'},
                            status=status.HTTP_400_BAD_REQUEST)
        elif action == 'complete':
            try:
                added, skipped = buy.complete(completed_by=request.user)
            except ValueError as e:
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
            message = f'Completed. {added} item(s) added to live website stock.'
            if skipped:
                message += f' {skipped} off-catalogue item(s) were not added to stock.'
            bundle_cards = sum(i.quantity for i in buy.items.all() if i.bundle_type)
            if bundle_cards:
                message += f' {bundle_cards} card(s) in bulk bundles were recorded but not added to stock (add them once sorted).'
        else:
            from store_credit import services as credit
            try:
                with transaction.atomic():
                    buy = BuyOrder.objects.select_for_update().get(pk=pk)
                    if buy.status in ('complete', 'cancelled'):
                        return Response({'error': f'This invoice is already {buy.get_status_display().lower()}.'},
                                        status=status.HTTP_400_BAD_REQUEST)
                    if action == 'mark_paid':
                        if not buy.items.exists():
                            return Response({'error': 'The invoice has no lines.'}, status=status.HTTP_400_BAD_REQUEST)
                        owed = Decimal(buy.amount_owed).quantize(Decimal('0.01'))
                        store_credit = buy.store_credit_amount or Decimal('0.00')
                        if store_credit > owed:
                            return Response({'error': f'Store credit (R{store_credit}) is more than the seller is owed (R{owed}).'},
                                            status=status.HTTP_400_BAD_REQUEST)
                        if store_credit > 0 and not buy.user_id:
                            return Response({'error': 'Link the seller to their site account before paying out store credit.'},
                                            status=status.HTTP_400_BAD_REQUEST)
                        pm = (request.data.get('payment_method') or '').strip()
                        if store_credit > 0 and store_credit >= owed:
                            pm = 'credit'  # whole payout is credit -- no cash method needed
                        elif pm not in ('eft', 'cash', 'card'):
                            msg = ('Choose how you paid the seller (EFT, Cash or Card).' if not store_credit else
                                   f'Choose how you paid the other R{owed - store_credit} (EFT, Cash or Card).')
                            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)
                        buy.status, buy.payment_made, buy.payment_method = 'paid', True, pm
                        buy.save()
                        credit.set_buyin_credit(buy, store_credit, created_by=request.user)
                        message = 'Marked as paid.'
                        if store_credit:
                            message += (f' R{store_credit} added to @{buy.user.username}\'s store credit '
                                        f'(balance now R{credit.balance(buy.user)}).')
                    elif action == 'unpay':
                        if buy.status != 'paid':
                            return Response({'error': 'Only a Paid invoice can be moved back to Draft.'},
                                            status=status.HTTP_400_BAD_REQUEST)
                        if BulkSortEntry.objects.filter(item__buy_order=buy).exists():
                            return Response({'error': 'Cards from this bulk buy-in have already been sorted into stock, so it cannot go back to Draft.'},
                                            status=status.HTTP_400_BAD_REQUEST)
                        credit.set_buyin_credit(buy, 0, created_by=request.user)
                        buy.status, buy.payment_made, buy.payment_method = 'draft', False, ''
                        message = 'Moved back to Draft.' + (' Store credit taken back.' if buy.store_credit_amount else '')
                        buy.save()
                    elif action == 'cancel':
                        if BulkSortEntry.objects.filter(item__buy_order=buy).exists():
                            return Response({'error': 'Cards from this bulk buy-in have already been sorted into stock, so it cannot be cancelled.'},
                                            status=status.HTTP_400_BAD_REQUEST)
                        credit.set_buyin_credit(buy, 0, created_by=request.user)
                        buy.status = 'cancelled'
                        message = 'Cancelled. No stock was added.'
                        buy.save()
                    else:
                        return Response({'error': 'action must be mark_paid, unpay, complete or cancel.'},
                                        status=status.HTTP_400_BAD_REQUEST)
            except credit.StoreCreditError as e:
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        data = BuyInvoiceSerializer(_buy_invoice_qs().get(pk=pk)).data
        data['message'] = message
        return Response(data)


class AdminOrderLabelView(APIView):
    """40x30 mm thermal label PNG for an order (Volkano LabelPro Duo via Labelnize "Image Printing")."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        from .labels import order_label_png
        order = get_object_or_404(Order.objects.select_related('user'), pk=pk)
        resp = HttpResponse(order_label_png(order), content_type='image/png')
        resp['Content-Disposition'] = f'inline; filename="label-order-{order.pk}.png"'
        resp['Cache-Control'] = 'no-store'
        return resp


class AdminOrderThankYouView(APIView):
    """14x40 mm 'Thank you' sticker with the customer's name. ?portrait=1 rotates it for a roll that feeds the other way."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        from .labels import thankyou_label_png, thankyou_sticker_png
        order = get_object_or_404(Order.objects.select_related('user'), pk=pk)
        u = order.user
        name = (u.first_name or "").strip() or u.username  # first name only, per Michael
        if request.query_params.get('size') == '40x30':
            png = thankyou_sticker_png(name)
        else:
            png = thankyou_label_png(name, portrait=request.query_params.get('portrait') in ('1', 'true'))
        resp = HttpResponse(png, content_type='image/png')
        resp['Content-Disposition'] = f'inline; filename="thankyou-order-{order.pk}.png"'
        resp['Cache-Control'] = 'no-store'
        return resp


class AdminOrderStoreCreditView(APIView):
    """Staff: use a customer's store credit on an order that already exists (e.g. one placed before store credit
    was introduced). GET -> what is available; POST {"amount": 150.00} -> make the credit used on this order equal
    that amount (0 returns it). The amount comes off the customer's balance through the ledger, is capped at the
    order total, and a fully covered order that was waiting for payment is confirmed (same as checkout)."""
    permission_classes = [IsAdminUser]

    def _state(self, order):
        from store_credit import services as credit
        u = order.user
        return {
            'customer': (f"{u.first_name} {u.last_name}".strip() or u.username),
            'balance': str(credit.balance(u)),
            'applied': str(order.store_credit_applied or 0),
            'total': str(order.total_price),
            'amount_due': str(order.amount_due),
            'status': order.status,
        }

    def get(self, request, pk):
        order = get_object_or_404(Order.objects.select_related('user'), pk=pk)
        return Response(self._state(order))

    def post(self, request, pk):
        from store_credit import services as credit
        order = get_object_or_404(Order.objects.select_related('user'), pk=pk)
        if order.status == 'cancelled':
            return Response({'error': 'This order is cancelled.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            target = Decimal(str(request.data.get('amount'))).quantize(Decimal('0.01'))
        except Exception:
            return Response({'error': 'Enter an amount.'}, status=status.HTTP_400_BAD_REQUEST)
        if target < 0 or target > order.total_price:
            return Response({'error': f'Amount must be between 0 and the order total (R{order.total_price}).'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            with transaction.atomic():
                used = credit.set_order_credit(order, target, created_by=request.user)
                order.store_credit_applied = used
                note = f'Store credit on this order set to R{used} by staff.'
                if used > 0 and used >= order.total_price:
                    order.payment_method = 'credit'
                    if order.status in ('awaiting_payment', 'pending_eft'):
                        order.status = 'pending'
                        note += ' Fully paid with store credit -- order confirmed.'
                    order._tracking_note = note
                    order._tracking_waybill = ''
                    order._tracking_created_by = request.user
                    order.save()
                else:
                    order.save()
                    OrderTracking.objects.create(order=order, status=order.status, note=note, created_by=request.user)
        except credit.StoreCreditError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        return Response({**self._state(order), 'note': note})


class AdminWeightCalibrationView(APIView):
    """Staff: the weight-counter calibrations used on the Bulk Buy-in screen.
    GET  -> [{scope, scope_key, card_type, grams_per_card, sample_cards, updated_at}, ...]
    POST {scope: 'era'|'set', scope_key, card_type, sample_cards, sample_grams, mode: 'replace'|'add'}
         -> sets (replace) or pools into (add) the average for that era/set and type.
    DELETE ?scope=&scope_key=&card_type= -> removes one."""
    permission_classes = [IsAdminUser]

    @staticmethod
    def _row(c):
        return {'scope': c.scope, 'scope_key': c.scope_key, 'card_type': c.card_type,
                'grams_per_card': float(c.grams_per_card), 'sample_cards': c.sample_cards,
                'updated_at': c.updated_at.isoformat()}

    def get(self, request):
        from .models import WeightCalibration
        return Response([self._row(c) for c in WeightCalibration.objects.all()])

    def post(self, request):
        from .models import WeightCalibration
        d = request.data
        scope, key, ctype = d.get('scope'), (d.get('scope_key') or '').strip(), d.get('card_type')
        if scope not in ('era', 'set') or not key or ctype not in dict(WeightCalibration.TYPE_CHOICES):
            return Response({'error': 'Pick an era or set and a card type.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            n = int(d.get('sample_cards'))
            g = Decimal(str(d.get('sample_grams'))).quantize(Decimal('0.01'))
        except Exception:
            return Response({'error': 'Enter the number of cards counted and their weight in grams.'}, status=status.HTTP_400_BAD_REQUEST)
        if n < 10 or g <= 0:
            return Response({'error': 'Use a sample of at least 10 hand-counted cards (50 or more is better).'}, status=status.HTTP_400_BAD_REQUEST)
        avg_new = g / n
        if not (Decimal('0.5') <= avg_new <= Decimal('10')):
            return Response({'error': f'{avg_new:.2f} g per card looks wrong for a Pokemon card -- check the count and weight.'},
                            status=status.HTTP_400_BAD_REQUEST)
        cal = WeightCalibration.objects.filter(scope=scope, scope_key=key, card_type=ctype).first()
        if cal and d.get('mode') == 'add':
            n += cal.sample_cards
            g += cal.sample_grams
        if not cal:
            cal = WeightCalibration(scope=scope, scope_key=key, card_type=ctype)
        cal.sample_cards, cal.sample_grams = n, g
        cal.grams_per_card = (g / n).quantize(Decimal('0.0001'))
        cal.updated_by = request.user
        cal.save()
        return Response(self._row(cal))

    def delete(self, request):
        from .models import WeightCalibration
        n, _ = WeightCalibration.objects.filter(
            scope=request.GET.get('scope'), scope_key=request.GET.get('scope_key'), card_type=request.GET.get('card_type')).delete()
        return Response({'deleted': n})


class AdminManualInvoiceLabelView(APIView):
    """40x30 mm parcel tag for a manual invoice."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        from .labels import manual_label_png
        inv = get_object_or_404(ManualInvoice, pk=pk)
        resp = HttpResponse(manual_label_png(inv), content_type='image/png')
        resp['Content-Disposition'] = f'inline; filename="label-{inv.invoice_number}.png"'
        resp['Cache-Control'] = 'no-store'
        return resp


class AdminManualInvoiceThankYouView(APIView):
    """14x40 mm Thank-you sticker (first name) for a manual invoice. ?portrait=1 for the standing version."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        from .labels import thankyou_label_png, thankyou_sticker_png
        inv = get_object_or_404(ManualInvoice, pk=pk)
        first = ((inv.customer_name or "").strip().split() or [""])[0]
        if request.query_params.get('size') == '40x30':
            png = thankyou_sticker_png(first)
        else:
            png = thankyou_label_png(first, portrait=request.query_params.get('portrait') in ('1', 'true'))
        resp = HttpResponse(png, content_type='image/png')
        resp['Content-Disposition'] = f'inline; filename="thankyou-{inv.invoice_number}.png"'
        resp['Cache-Control'] = 'no-store'
        return resp


class AdminBuyBoxLabelView(APIView):
    """40x30 mm stock-box label for a buy-in. ?i=<k>&n=<total> labels box k of n (frontend loops 1..n)."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        from .labels import box_label_png
        buy = get_object_or_404(BuyOrder, pk=pk)
        try:
            n = max(1, min(int(request.query_params.get('n', 1)), 50))
            i = max(1, min(int(request.query_params.get('i', 1)), n))
        except ValueError:
            n = i = 1
        resp = HttpResponse(box_label_png(buy, i, n), content_type='image/png')
        resp['Content-Disposition'] = f'inline; filename="box-{buy.buy_number}-{i}of{n}.png"'
        resp['Cache-Control'] = 'no-store'
        return resp


class AdminBulkLabelView(APIView):
    """40x30 mm thermal label PNG for a Bulk Buy-in bundle (BULK-xxxxx)."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        from .labels import bulk_label_png
        buy = get_object_or_404(BuyOrder.objects.prefetch_related('items'), pk=pk)
        if buy.kind != 'bulk':
            return Response({'error': 'Bundle labels are only for Bulk Buy-ins.'}, status=status.HTTP_400_BAD_REQUEST)
        resp = HttpResponse(bulk_label_png(buy), content_type='image/png')
        resp['Content-Disposition'] = f'inline; filename="label-{buy.buy_number}.png"'
        resp['Cache-Control'] = 'no-store'
        return resp


class AdminOrderListView(generics.ListAPIView):
    """Feeds the staff Orders dashboard's changelist-style table (2026-08-12).
    Deliberately lean -- no nested item/product data, just what a
    changelist row needs, plus status/paid/search filters mirroring
    OrderAdmin's own list_filter/search_fields/PaidFilter so the new
    dashboard and Django admin stay behaviourally consistent."""
    serializer_class = AdminOrderListSerializer
    permission_classes = [IsAdminUser]

    def get_queryset(self):
        qs = Order.objects.select_related('user').prefetch_related('items')

        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)
        else:
            # Same default as OrderAdmin's changelist -- open orders only,
            # unless a status is explicitly requested (including 'cancelled'
            # or 'invoiced' themselves).
            # 2026-12-01: 'ready' (Ready for Collection) orders live in the
            # staff "Collection Orders" tab (?status=ready), not here.
            qs = qs.exclude(status__in=['cancelled', 'invoiced', 'ready'])

        paid_filter = self.request.query_params.get('paid')
        if paid_filter in ('yes', 'no'):
            # Decoupled from payment_method (2026-08-14) -- see
            # AdminOrderListSerializer.get_is_paid for why: actual payment
            # on collection can differ from what the customer selected.
            paid_q = (
                ~Q(stripe_payment_intent='')
                | Q(eft_confirmed=True)
                | Q(cash_confirmed=True)
            )
            qs = qs.filter(paid_q) if paid_filter == 'yes' else qs.exclude(paid_q)

        search = self.request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(
                Q(user__username__icontains=search) | Q(user__email__icontains=search)
                | Q(user__first_name__icontains=search) | Q(user__last_name__icontains=search)
                | Q(waybill_number__icontains=search)
            )

        # ?sort=collection (2026-10-30): "who needs what when" -- booked
        # collection dates first (soonest first), then undated, No Rush last.
        if self.request.query_params.get('sort') == 'collection':
            from django.db.models import F
            return qs.order_by('no_rush', F('collection_date').asc(nulls_last=True), 'created_at')
        return qs.order_by('-created_at')


class AdminManualInvoiceListView(generics.ListAPIView):
    """Manual Invoice's first REST API (2026-08-12) -- read-only, feeds the
    staff dashboard's Manual Invoices tab. Creating/editing invoices still
    goes through the existing POS screen (admin.py's pos_view), linked out
    to rather than rebuilt here."""
    serializer_class = ManualInvoiceListSerializer
    permission_classes = [IsAdminUser]

    def get_queryset(self):
        qs = ManualInvoice.objects.select_related('user').prefetch_related('items')

        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)
        else:
            # 2026-09-04: same default as AdminOrderListView -- open
            # invoices only (hide Complete/Cancelled) unless a status is
            # explicitly requested.
            qs = qs.exclude(status__in=['cancelled', 'complete'])

        payment_filter = self.request.query_params.get('payment_received')
        if payment_filter in ('true', 'false'):
            qs = qs.filter(payment_received=(payment_filter == 'true'))

        search = self.request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(
                Q(customer_name__icontains=search) | Q(customer_email__icontains=search)
                | Q(invoice_number__icontains=search)
                # 2026-08-12: also matches by the linked site account, so
                # searching a username/account email finds invoices where
                # the free-text customer_name/email don't happen to match.
                | Q(user__username__icontains=search) | Q(user__email__icontains=search)
            )

        return qs.order_by('-created_at')


class AdminManualInvoiceStatusUpdateView(APIView):
    """PATCH-only status update for a Manual Invoice (2026-08-12) -- Michael:
    "Manual Invoicing can we do a status too?" Mirrors OrderStatusUpdateView's
    shape (status + optional payment fields in one PATCH) but much simpler:
    no waybill/courier/tracking, no OrderTracking-equivalent history table.
    payment_received/payment_method can be updated in the same call, but
    ManualInvoice.save() already auto-syncs payment_received once status
    reaches 'payment_confirmed' or later, so that's rarely needed separately."""
    permission_classes = [IsAdminUser]

    def patch(self, request, pk):
        try:
            invoice = ManualInvoice.objects.get(pk=pk)
        except ManualInvoice.DoesNotExist:
            return Response({'error': 'Manual invoice not found'}, status=status.HTTP_404_NOT_FOUND)

        new_status = request.data.get('status')
        if new_status is not None:
            if new_status not in dict(ManualInvoice.STATUS_CHOICES):
                return Response({'error': f'Invalid status: {new_status}'}, status=status.HTTP_400_BAD_REQUEST)
            invoice.status = new_status

        if 'payment_received' in request.data:
            invoice.payment_received = bool(request.data.get('payment_received'))
        if 'payment_method' in request.data:
            method = request.data.get('payment_method') or ''
            if method and method not in dict(ManualInvoice.PAYMENT_METHOD_CHOICES):
                return Response({'error': f'Invalid payment_method: {method}'}, status=status.HTTP_400_BAD_REQUEST)
            invoice.payment_method = method

        invoice.save()
        return Response(ManualInvoiceListSerializer(invoice).data)


class AdminCustomerSalesSummaryView(APIView):
    """Staff-only per-customer sales totals (2026-08-12) -- Michael: "Can we
    add individual customer totaling? Show active orders and their total and
    then customers total sales, must include manual invoices." Feeds the
    customer panel on /staff/checklists, right alongside the checklist
    have/needed view already there.

    Matched on the linked ManualInvoice.user account (reliable) OR a
    matching email (covers older/walk-in invoices from before account
    linking existed) -- same join key Michael already uses himself when a
    repeat customer calls in. Every total here excludes 'cancelled' (both
    Order and ManualInvoice), matching how the Store Overview page already
    defines "sales" so the two pages agree.

    2026-08-12 follow-up -- Michael: "not pulling in the manual invoices?"
    -- the totals DID already include manual invoices, but the "active"
    list itself was Order-only, so an in-progress manual invoice was
    invisible even though it was silently baked into the total. active_*
    below is now a single combined list of both types, sorted together.
    """
    permission_classes = [IsAdminUser]

    def get(self, request, user_id):
        from django.contrib.auth import get_user_model
        from django.db.models import Sum
        User = get_user_model()
        try:
            customer = User.objects.get(pk=user_id)
        except User.DoesNotExist:
            return Response({'error': 'Customer not found'}, status=status.HTTP_404_NOT_FOUND)

        orders_qs = Order.objects.filter(user=customer)
        order_sales_total = orders_qs.exclude(status='cancelled').aggregate(t=Sum('total_price'))['t'] or Decimal('0.00')

        email_q = Q(customer_email__iexact=customer.email) if customer.email else Q(pk__in=[])
        manual_invoices_qs = ManualInvoice.objects.filter(Q(user=customer) | email_q).exclude(status='cancelled')
        manual_invoice_total = sum((mi.total for mi in manual_invoices_qs), Decimal('0.00'))

        # "Active" = not yet finished either way. Orders: same exclude set
        # AdminOrderListView already defaults to. Manual Invoice: excludes
        # its own equivalent 'finished' states (complete/cancelled) --
        # 'cancelled' is already excluded on manual_invoices_qs above.
        active_items = [{
            'type': 'order',
            'id': o.id,
            'label': f'#{o.id}',
            'status': o.status,
            'status_display': o.get_status_display(),
            'total': str(o.total_price),
            'created_at': o.created_at,
        } for o in orders_qs.exclude(status__in=['cancelled', 'invoiced'])]

        active_items += [{
            'type': 'manual_invoice',
            'id': mi.id,
            'label': mi.invoice_number,
            'status': mi.status,
            'status_display': mi.get_status_display(),
            'total': str(mi.total),
            'created_at': mi.created_at,
        } for mi in manual_invoices_qs.exclude(status='complete')]

        active_items.sort(key=lambda x: x['created_at'], reverse=True)
        active_total = sum((Decimal(x['total']) for x in active_items), Decimal('0.00'))

        return Response({
            'active_orders': active_items,
            'active_orders_total': str(active_total),
            'order_sales_total': str(order_sales_total),
            'manual_invoice_total': str(manual_invoice_total),
            'manual_invoice_count': manual_invoices_qs.count(),
            'total_sales': str(order_sales_total + manual_invoice_total),
        })


@staff_member_required
def print_order(request, order_id):
    from django.utils import timezone
    from itertools import groupby

    VARIANT_LABEL_FULL = {
        'N': 'Normal', 'H': 'Holo', 'RH': 'Reverse Holo', 'FE': '1st Edition',
        'PB': 'Poke Ball', 'MB': 'Master Ball', 'LB': 'Love Ball',
        'FB': 'Friend Ball', 'QB': 'Quick Ball', 'UB': 'Ultra Ball',
        'DB': 'Dusk Ball', 'TR': 'Team Rocket', 'SE': 'Secret',
        'PBP': 'PB Pattern', 'MBP': 'MB Pattern',
        'CC': 'Code Card', 'TT': 'Trick or Trade', 'HR-EX': 'Illustration Rare',
        'EX': 'Double Rare', 'GX': 'GX', 'V': 'V', 'VMAX': 'VMAX', 'VSTAR': 'VSTAR',
        'RR': 'Rainbow Rare', 'RAD': 'Radiant',
    }

    order = get_object_or_404(Order, id=order_id)
    items = list(order.items.select_related(
        'product', 'product__card_set', 'product__card_set__era'
    ).order_by('product__card_set__era__code', 'product__card_set__name', 'product__card_number', 'product_name'))

    null_skus = [i.product_sku for i in items if i.product is None and i.product_sku]
    sku_lookup = {}
    if null_skus:
        from products.models import PokemonProduct as PP
        found = PP.objects.filter(sku__in=null_skus).select_related('card_set', 'card_set__era')
        sku_lookup = {p.sku: p for p in found}

    # Box locations (2026-10-28): the box holding the OLDEST remaining copy of each card (see box_locations.py).
    from .box_locations import box_locations
    _pids = set()
    for _it in items:
        _pid = _it.product_id or (sku_lookup.get(_it.product_sku).pk if sku_lookup.get(_it.product_sku) else None)
        if _pid:
            _pids.add(_pid)
    box_map = box_locations(list(_pids), ('order', order.id))

    def get_set_key(item):
        # (set name, set code, era name) -- the era is shown in the set heading (Michael 2026-11-17: "add the ERA
        # to the set name") so look-alike sets are told apart on the printed sheet.
        if item.product and item.product.card_set:
            cs = item.product.card_set
            return (cs.name, cs.code, cs.era.name if cs.era else '')
        p = sku_lookup.get(item.product_sku)
        if p and p.card_set:
            return (p.card_set.name, p.card_set.code, p.card_set.era.name if p.card_set.era else '')
        return ('Unknown Set', '???', '')

    def get_item_display(item):
        if item.product:
            p = item.product
        else:
            p = sku_lookup.get(item.product_sku)
        if p:
            num = str(p.card_number or '').zfill(3)
            var_code = p.variant_override or 'N'
            name, pattern = _split_name_pattern(p.name)
        else:
            num = '--'
            var_code = '?'
            name = item.product_name or item.product_sku or 'Unknown card'
            pattern = None
        return num, name, var_code, pattern

    sets_html = ''
    for (set_name, set_code, era_name), group in groupby(sorted(items, key=get_set_key), key=get_set_key):
        cards = list(group)
        line_count = len(cards)
        total_qty = sum(item.quantity for item in cards)
        era_label = f' &middot; {era_name}' if era_name else ''
        rows = ''
        for i, item in enumerate(cards, 1):
            num, name, var_code, pattern = get_item_display(item)
            var_label = VARIANT_LABEL_FULL.get(var_code, var_code or 'Unknown')
            var_colors = {
                'N': '#e8e8e8;color:#333', 'H': '#fff3cd;color:#856404', 'RH': '#e8e4ff;color:#4c3d99',
                'PB': '#fce4ec;color:#ad1457', 'MB': '#ede7f6;color:#5e35b1', 'LB': '#fff0f3;color:#c2185b',
                'FB': '#e8f5e9;color:#2e7d32', 'QB': '#fff3e0;color:#e65100', 'UB': '#e3f2fd;color:#1565c0',
                'DB': '#efebe9;color:#4e342e', 'TR': '#eceff1;color:#37474f', 'SE': '#fffde7;color:#f57f17',
                'PBP': '#fce4ec;color:#ad1457', 'MBP': '#ede7f6;color:#5e35b1',
                'CC': '#f5f5f5;color:#616161', 'TT': '#fce4ec;color:#880e4f',
                'HR-EX': '#fbcfe8;color:#831843',
                'EX': '#fef3c7;color:#92400e', 'GX': '#dbeafe;color:#1e40af', 'V': '#e5e7eb;color:#1f2937',
                'VMAX': '#ffe4e6;color:#9f1239', 'VSTAR': '#fef9c3;color:#854d0e',
                'RR': '#fce7f3;color:#9d174d', 'RAD': '#fed7aa;color:#7c2d12',
            }
            var_style = var_colors.get(var_code, '#e8e8e8;color:#333')
            variant_cell = f'<div style="display:flex;gap:3px;align-items:center;white-space:nowrap"><span style="background:{var_style};padding:1px 5px;border-radius:8px;font-size:9px;font-weight:bold">{var_label}</span>'
            if pattern:
                pattern_style = _pattern_badge_color(pattern)
                pattern_short = _PATTERN_BADGE_SHORT.get(pattern, pattern)
                variant_cell += f'<span title="{pattern}" style="background:{pattern_style};padding:1px 5px;border-radius:8px;font-size:9px;font-weight:bold">{pattern_short}</span>'
            variant_cell += '</div>'
            rows += f'''<tr>
              <td>{i}</td><td>{num}</td><td>{name}</td>
              <td>{variant_cell}</td>
              <td style="font-weight:bold;white-space:nowrap;font-size:11px">{box_map.get(item.product_id or (sku_lookup.get(item.product_sku).pk if sku_lookup.get(item.product_sku) else 0), '') or '&mdash;'}</td>
              <td>{item.quantity}</td><td>R {item.price_at_purchase:.2f}</td>
              <td style="font-size:13px">[ ]</td>
            </tr>'''

        if total_qty != line_count:
            set_count_label = f'{line_count} line{"s" if line_count != 1 else ""} / {total_qty} card{"s" if total_qty != 1 else ""} total'
        else:
            set_count_label = f'{total_qty} card{"s" if total_qty != 1 else ""}'

        sets_html += f'''<div style="margin-bottom:6px">
          <h3 style="font-size:13px;background:#f0f0f0;padding:3px 8px;border-left:3px solid #ff6b35;margin-bottom:2px">{set_name} [{set_code}]{era_label} ({set_count_label})</h3>
          <table style="width:100%;border-collapse:collapse">
            <thead><tr style="background:#eee">
              <th style="text-align:left;padding:2px 8px;font-size:10px;border-bottom:1px solid #ccc" width="40">#</th>
              <th style="text-align:left;padding:2px 8px;font-size:10px;border-bottom:1px solid #ccc" width="60">Card #</th>
              <th style="text-align:left;padding:2px 8px;font-size:10px;border-bottom:1px solid #ccc">Card Name</th>
              <th style="text-align:left;padding:2px 8px;font-size:10px;border-bottom:1px solid #ccc" width="130">Variant</th>
              <th style="text-align:left;padding:2px 8px;font-size:10px;border-bottom:1px solid #ccc" width="90">Box</th>
              <th style="text-align:left;padding:2px 8px;font-size:10px;border-bottom:1px solid #ccc" width="40">Qty</th>
              <th style="text-align:left;padding:2px 8px;font-size:10px;border-bottom:1px solid #ccc" width="90">Price</th>
              <th style="text-align:left;padding:2px 8px;font-size:10px;border-bottom:1px solid #ccc" width="30">Done</th>
            </tr></thead>
            <tbody>{rows}</tbody>
          </table></div>'''

    if order.delivery_method == 'collection':
        delivery_info = 'LOCAL COLLECTION - Unit 4, Sunkist Village, 11 Heliose Street, Birchleigh North, Kempton Park'
    else:
        parts = [order.delivery_address_line1, order.delivery_address_line2,
                 order.delivery_city, order.delivery_province, order.delivery_postal_code]
        delivery_info = ', '.join(p for p in parts if p) or order.customer_note or '-- no address provided --'

    subtotal = sum(item.price_at_purchase * item.quantity for item in items)
    shipping = order.total_price - subtotal
    item_count = sum(i.quantity for i in items)
    printed_at = timezone.now().strftime('%d %b %Y %H:%M')

    # Parcel size (2026-10-28): we decide it from the card count -- shown big so the packer boxes it right.
    from .shipping import parcel_label as _parcel_label, min_tier_for_items as _min_tier
    _plabel = _parcel_label(item_count, order.shipping_method, _min_tier(items))
    parcel_html = (f'<div style="margin-top:6px;display:inline-block;border:2px solid #222;padding:3px 12px;'
                   f'font-size:16px;font-weight:bold">PUDO PARCEL: {_plabel} &middot; {item_count} cards</div>'
                   if _plabel and order.delivery_method != 'collection' else '')

    html = f'''<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Order #{order.id} - PokeBulk SA</title>
<style>* {{ margin:0;padding:0;box-sizing:border-box }} body {{ font-family:Arial,sans-serif;font-size:12px;color:#000;padding:14px;line-height:1.2 }} table {{ border-collapse:collapse }} table td {{ padding:2px 8px;border-bottom:1px solid #eee;font-size:11px }} @media print {{ .no-print {{ display:none }} @page {{ margin:10mm;size:A4 }} }}</style>
</head><body>
<div class="no-print" style="margin-bottom:16px">
  <button onclick="window.print()" style="background:#ff6b35;color:#fff;border:none;padding:8px 20px;border-radius:6px;font-size:14px;cursor:pointer">Print</button>
  <button onclick="window.close()" style="margin-left:8px;padding:8px 20px;border-radius:6px;border:1px solid #ccc;cursor:pointer">Close</button>
</div>
<div style="display:flex;justify-content:space-between;margin-bottom:10px;border-bottom:2px solid #000;padding-bottom:8px">
  <div>
    <h1 style="font-size:20px;margin-bottom:4px">PokeBulk SA - Packing Slip</h1>
    <div style="font-size:12px;color:#444;margin-top:2px">Order #{order.id} | {order.created_at.strftime("%d %b %Y %H:%M")} | {item_count} cards</div>
    <div style="font-size:12px;color:#444">Customer: <strong>{order.user.username}</strong> ({order.user.email})</div>
    {parcel_html}
  </div>
  <div style="text-align:right">
    <div style="font-size:24px;font-weight:bold;color:#ff6b35">R {order.total_price:.2f}</div>
    <div style="font-size:12px;color:#444">{order.get_delivery_method_display()}</div>
    <div style="font-size:12px;color:#444">Status: {order.get_status_display()}</div>
  </div>
</div>
<div style="border:1px solid #ccc;padding:6px 10px;border-radius:4px;margin-bottom:8px;font-size:11px;line-height:1.3">
  <strong>Delivery Details</strong><br>{delivery_info}
</div>
{"<div style='border:2px solid #111;padding:6px 10px;border-radius:4px;margin-bottom:8px;font-size:13px;line-height:1.3'><strong>Collection day:</strong> " + _collection_day_text(order) + "</div>" if _collection_day_text(order) else ""}
{"<div style='border:1px solid #ff6b35;padding:6px 10px;border-radius:4px;margin-bottom:8px;font-size:11px;line-height:1.3'><strong>Customer Note</strong><br>" + order.customer_note + "</div>" if order.customer_note else ""}
<h2 style="margin-bottom:4px;font-size:14px">Cards to Pack - Grouped by Set</h2>
<div style="font-size:9px;color:#777;margin-bottom:4px">Box = where the OLDEST stock of that card is filed (oldest is always pulled first). Old Boxes = stock from before box numbers.</div>
{sets_html}
<table style="width:100%;border-collapse:collapse;margin-top:4px">
  <tr style="font-weight:bold;background:#fff3e8"><td colspan="6" style="text-align:right;padding:4px 8px">Total Cards to Pack</td><td style="padding:4px 8px;color:#ff6b35">{item_count}</td><td></td></tr>
  <tr style="font-weight:bold;background:#f9f9f9"><td colspan="6" style="text-align:right;padding:4px 8px">Subtotal</td><td style="padding:4px 8px">R {subtotal:.2f}</td><td></td></tr>
  {f'<tr style="font-weight:bold;background:#f9f9f9;color:#2e7d32"><td colspan="6" style="text-align:right;padding:4px 8px">Community discount ({order.discount_percent:.0f}%)</td><td style="padding:4px 8px">-R {order.discount_amount:.2f}</td><td></td></tr>' if order.discount_amount else ''}
  <tr style="font-weight:bold;background:#f9f9f9"><td colspan="6" style="text-align:right;padding:4px 8px">Shipping</td><td style="padding:4px 8px">R {shipping:.2f}</td><td></td></tr>
  <tr style="font-weight:bold;font-size:14px"><td colspan="6" style="text-align:right;padding:4px 8px">TOTAL</td><td style="padding:4px 8px;color:#ff6b35">R {order.total_price:.2f}</td><td></td></tr>
</table>
<div style="margin-top:10px;border-top:1px solid #ccc;padding-top:6px;font-size:10px;color:#666">
  Printed: {printed_at} | PokeBulk SA - Unit 4, Sunkist Village, 11 Heliose Street, Birchleigh North, Kempton Park | enquiries@pokebulk.co.za
</div>
</body></html>'''

    return HttpResponse(html, content_type='text/html; charset=utf-8')


@staff_member_required
def print_shipping_label(request, order_id):
    """A6 shipping/pickup label -- PokeBulk SA sender details up top, the
    customer's delivery details large and centered below (or a LOCAL
    COLLECTION callout for collection orders, matching the pattern already
    used in print_order/_build_invoice_html). Meant to be printed directly
    onto A6 label/card stock and stuck on the parcel, or used as a bag tag
    for in-store collection."""
    order = get_object_or_404(Order, id=order_id)
    customer_name = f"{order.user.first_name} {order.user.last_name}".strip() or order.user.username
    phone = getattr(order.user, 'phone_number', '') or ''

    if order.delivery_method == 'collection':
        to_heading = 'Local Collection'
        address_html = 'Collecting in-store --<br>Unit 4, Sunkist Village, 11 Heliose Street,<br>Birchleigh North, Kempton Park'
    elif order.pudo_locker_name:
        to_heading = order.get_shipping_method_display()
        address_html = f'{order.pudo_locker_name}<br>{order.pudo_locker_address or ""}'
    else:
        to_heading = order.get_shipping_method_display() or 'Ship To'
        parts = [order.delivery_address_line1, order.delivery_address_line2,
                 order.delivery_city, order.delivery_province, order.delivery_postal_code]
        address_html = '<br>'.join(p for p in parts if p) or (order.customer_note or '-- no address provided --')

    courier_line = ' &nbsp;|&nbsp; '.join(
        p for p in [order.courier_name, order.waybill_number] if p
    )
    phone_html = f'<div class="to-phone">☎ {phone}</div>' if phone else ''

    html = f'''<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Shipping Label - Order #{order.id} - PokeBulk SA</title>
<style>
* {{ margin:0;padding:0;box-sizing:border-box }}
html, body {{ height:100% }}
body {{ font-family:Arial,sans-serif;color:#000;padding:6mm;line-height:1.25 }}
@media print {{ .no-print {{ display:none }} @page {{ size:A6;margin:5mm }} }}
.label {{ display:flex;flex-direction:column;min-height:100%; }}
.from-block {{ border-bottom:1px dashed #999;padding-bottom:6px;margin-bottom:10px;font-size:9px;color:#444 }}
.from-block strong {{ font-size:11px;color:#ff6b35 }}
.to-heading {{ font-size:10px;letter-spacing:1px;text-transform:uppercase;color:#888;font-weight:bold;margin-bottom:4px }}
.to-name {{ font-size:22px;font-weight:bold;margin-bottom:6px;word-break:break-word }}
.to-address {{ font-size:14px;line-height:1.45;color:#111 }}
.to-phone {{ font-size:13px;margin-top:8px;color:#333;font-weight:bold }}
.footer {{ margin-top:auto;border-top:1px solid #ccc;padding-top:6px;display:flex;justify-content:space-between;align-items:flex-end;font-size:9px;color:#555 }}
</style>
</head><body>
<div class="no-print" style="margin-bottom:10px">
  <button onclick="window.print()" style="background:#ff6b35;color:#fff;border:none;padding:8px 20px;border-radius:6px;font-size:14px;cursor:pointer">Print</button>
  <button onclick="window.close()" style="margin-left:8px;padding:8px 20px;border-radius:6px;border:1px solid #ccc;cursor:pointer">Close</button>
</div>
<div class="label">
  <div class="from-block">
    <strong>Poke Bulk SA</strong> (Pty) Ltd<br>
    Unit 4, Sunkist Village, 11 Heliose Street, Birchleigh North, Kempton Park, 1618<br>
    Tel: 074 488 6919 &nbsp;|&nbsp; enquiries@pokebulk.co.za
  </div>
  <div class="to-heading">{to_heading}</div>
  <div class="to-name">{customer_name}</div>
  <div class="to-address">{address_html}</div>
  {phone_html}
  <div class="footer">
    <span>Order #{order.id}<br>{order.created_at.strftime("%d %b %Y")}</span>
    <span style="text-align:right">{courier_line}</span>
  </div>
</div>
</body></html>'''

    return HttpResponse(html, content_type='text/html; charset=utf-8')


def _collection_day_text(order):
    """'Tue 03 Nov, 18:15-20:30' / 'No Rush' / '' -- for invoices and pull
    sheets (2026-10-30 collection calendar, orders/schedule.py)."""
    if order.delivery_method != 'collection':
        return ''
    if order.no_rush:
        return 'No Rush (collect when it suits)'
    if order.collection_date:
        from .schedule import collection_hours
        a, b = collection_hours(order.collection_date)
        return f"{order.collection_date:%a %d %b}, {a}\u2013{b}"
    return ''


def _build_invoice_html(order, show_controls=True):
    """Builds the full invoice HTML for an order. Shared by the browser
    print view and the email-send view. show_controls=False strips the
    Print/Close buttons (no point emailing those to a customer)."""
    VARIANT_LABEL_FULL = {
        'N': 'Normal', 'H': 'Holo', 'RH': 'Reverse Holo', 'FE': '1st Edition',
        'PB': 'Poke Ball', 'MB': 'Master Ball', 'LB': 'Love Ball',
        'FB': 'Friend Ball', 'QB': 'Quick Ball', 'UB': 'Ultra Ball',
        'DB': 'Dusk Ball', 'TR': 'Team Rocket', 'SE': 'Secret',
        'PBP': 'PB Pattern', 'MBP': 'MB Pattern',
        'CC': 'Code Card', 'TT': 'Trick or Trade', 'HR-EX': 'Illustration Rare',
        'EX': 'Double Rare', 'GX': 'GX', 'V': 'V', 'VMAX': 'VMAX', 'VSTAR': 'VSTAR',
        'RR': 'Rainbow Rare', 'RAD': 'Radiant',
    }
    items = list(order.items.select_related(
        'product', 'product__card_set', 'product__card_set__era'
    ).order_by('product__card_set__name', 'product__card_number'))

    null_skus = [i.product_sku for i in items if i.product is None and i.product_sku]
    sku_lookup = {}
    if null_skus:
        from products.models import PokemonProduct as PP
        found = PP.objects.filter(sku__in=null_skus).select_related('card_set')
        sku_lookup = {p.sku: p for p in found}

    rows = ''
    refund_total = 0.0
    sale_savings = 0.0
    for i, item in enumerate(items, 1):
        p = item.product or sku_lookup.get(item.product_sku)
        if p is not None:
            num = str(p.card_number or '').zfill(3)
            var_code = p.variant_override or 'N'
            var_base = VARIANT_LABEL_FULL.get(var_code, var_code)
            set_name = p.card_set.name if p.card_set else '-'
            set_code = p.card_set.code if p.card_set else ''
            rarity = (p.rarity or '').replace('_', ' ').title()
            name, pattern = _split_name_pattern(p.name)
            if pattern:
                pattern_short = _PATTERN_BADGE_SHORT.get(pattern, pattern)
                var = f'{var_base} ({pattern_short})'
            else:
                var = var_base
        else:
            num = '--'; var = '?'; set_name = '-'; set_code = ''; rarity = ''; name = item.product_name or item.product_sku or 'Unknown card'
        # Live Pull Sheet: copies we could not supply and refunded are struck off the invoice.
        ref_qty = 0
        if item.pull_status == 'refunded' and item.refunded_amount and item.price_at_purchase:
            ref_qty = min(item.quantity, int(round(float(item.refunded_amount) / float(item.price_at_purchase))))
        item._supplied = item.quantity - ref_qty
        if ref_qty:
            refund_total += float(item.refunded_amount)
            qty_cell = (f'<span style="text-decoration:line-through;color:#999">{item.quantity}</span> {item._supplied}'
                        if item._supplied else f'<span style="text-decoration:line-through;color:#999">{item.quantity}</span> 0')
            rows += f'''<tr style="border-bottom:1px solid #eee;background:#fff5f5">
            <td style="padding:1px 5px;font-size:9px">{i}</td>
            <td style="padding:1px 5px;font-size:9px"><strong>{set_code}</strong></td>
            <td style="padding:1px 5px;font-size:9px">#{num}</td>
            <td style="padding:1px 5px;font-size:9px" colspan="3">{name} &mdash; <em style="color:#c62828">{ref_qty} not available, refunded</em></td>
            <td style="padding:1px 5px;font-size:9px;text-align:center">{qty_cell}</td>
            <td style="padding:1px 5px;font-size:9px;text-align:right">R {item.price_at_purchase:.2f}</td>
            <td style="padding:1px 5px;font-size:9px;text-align:right;white-space:nowrap">R {float(item.price_at_purchase) * item._supplied:.2f}</td>
        </tr>'''
            continue
        sale_tag, unit_cell = '', f'R {item.price_at_purchase:.2f}'
        if item.regular_price and item.sale_percent:
            sale_tag = (f' <span style="background:#dc2626;color:#fff;font-weight:700;font-size:8px;border-radius:3px;'
                        f'padding:0 4px">SALE -{item.sale_percent.normalize():f}%</span>')
            unit_cell = (f'<span style="text-decoration:line-through;color:#999">R {item.regular_price:.2f}</span> '
                         f'<strong style="color:#2e7d32">R {item.price_at_purchase:.2f}</strong>')
            sale_savings += float(item.regular_price - item.price_at_purchase) * getattr(item, '_supplied', item.quantity)
        rows += f'''<tr style="border-bottom:1px solid #eee">
            <td style="padding:1px 5px;font-size:9px">{i}</td>
            <td style="padding:1px 5px;font-size:9px;white-space:nowrap" title="{set_name}"><strong>{set_code}</strong></td>
            <td style="padding:1px 5px;font-size:9px;white-space:nowrap">#{num}</td>
            <td style="padding:1px 5px;font-size:9px">{name}{sale_tag}</td>
            <td style="padding:1px 5px;font-size:9px;white-space:nowrap">{rarity}</td>
            <td style="padding:1px 5px;font-size:9px;white-space:nowrap">{var}</td>
            <td style="padding:1px 5px;font-size:9px;text-align:center">{item.quantity}</td>
            <td style="padding:1px 5px;font-size:9px;text-align:right;white-space:nowrap">{unit_cell}</td>
            <td style="padding:1px 5px;font-size:9px;text-align:right;white-space:nowrap">R {float(item.price_at_purchase) * item.quantity:.2f}</td>
        </tr>'''

    subtotal = sum(float(item.price_at_purchase) * getattr(item, '_supplied', item.quantity) for item in items)
    shipping = float(order.shipping_cost or 0)
    discount_amount = float(order.discount_amount or 0)
    coupon_amt = float(order.coupon_amount or 0)
    total = subtotal - discount_amount - coupon_amt + shipping
    item_count = sum(getattr(i, '_supplied', i.quantity) for i in items)
    sale_row = ''
    if sale_savings > 0.004:
        sale_row = (f'<tr><td style="padding:2px 8px;color:#dc2626;font-weight:700">🔥 You saved with our sale prices</td>'
                    f'<td style="padding:2px 8px;text-align:right;color:#dc2626;font-weight:700">R {sale_savings:.2f}</td></tr>')
    refund_row = ''
    if refund_total:
        _msg = 'Refunded to your store credit' if _order_is_paid(order) else 'Missing cards removed from your order'
        refund_row = (f'<tr><td style="padding:2px 8px;color:#c62828">{_msg}</td>'
                      f'<td style="padding:2px 8px;text-align:right;color:#c62828">R {refund_total:.2f}</td></tr>')
    invoice_date = order.created_at.strftime('%d-%m-%Y')
    invoice_num = f'INV {order.id:08d}'
    customer_name = f"{order.user.first_name} {order.user.last_name}".strip() or order.user.username
    customer_email = order.user.email
    phone = getattr(order.user, 'phone_number', '') or ''

    if order.delivery_method == 'collection':
        delivery_label = 'Local Collection'
        delivery_detail = 'Unit 4, Sunkist Village, 11 Heliose Street, Birchleigh North, Kempton Park'
        if _collection_day_text(order):
            delivery_detail += f'<br><strong>Collection day: {_collection_day_text(order)}</strong>'
    elif order.pudo_locker_name:
        delivery_label = order.get_shipping_method_display()
        delivery_detail = f'{order.pudo_locker_name}<br>{order.pudo_locker_address or ""}'
    else:
        parts = [order.delivery_address_line1, order.delivery_address_line2,
                 order.delivery_city, order.delivery_province, order.delivery_postal_code]
        delivery_label = order.get_shipping_method_display()
        delivery_detail = ', '.join(p for p in parts if p) or '-'

    waybill_row = f'<tr><td style="color:#555;padding:1px 0;font-size:11px">Waybill</td><td style="padding:1px 0;font-size:11px;font-weight:bold">{order.waybill_number}</td></tr>' if order.waybill_number else ''
    eft_notice = f'<div style="background:#f5f5f5;border-radius:6px;padding:6px 14px;margin-bottom:10px;font-size:11px;color:#333"><strong>Banking details:</strong> {EFT_BANKING_DETAILS_HTML}</div>' if order.payment_method in ['eft', 'coc'] else ''

    invoice_note_block = ''
    if order.invoice_note:
        note_text = order.invoice_note.replace('\n', '<br>')
        invoice_note_block = f'''<div style="background:#fff7f2;border-left:3px solid #ff6b35;border-radius:6px;padding:6px 10px;margin-bottom:12px">
      <div style="font-size:9px;color:#888;font-weight:bold;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:3px">Note</div>
      <div style="font-size:11px;color:#333;line-height:1.3">{note_text}</div>
    </div>'''

    controls_html = '''<div class="no-print" style="margin-bottom:16px;display:flex;gap:8px">
  <button onclick="window.print()" style="background:#ff6b35;color:#fff;border:none;padding:9px 20px;border-radius:6px;font-size:13px;cursor:pointer;font-weight:bold">Print Invoice</button>
  <button onclick="window.close()" style="background:#eee;color:#333;border:none;padding:9px 16px;border-radius:6px;font-size:13px;cursor:pointer">Close</button>
</div>''' if show_controls else ''

    html = f'''<!DOCTYPE html><html><head><meta charset="utf-8"><title>{invoice_num} - PokeBulk SA</title>
<style>* {{ box-sizing:border-box;margin:0;padding:0 }} body {{ font-family:Arial,sans-serif;padding:10px;color:#222;font-size:10px;line-height:1.15 }} @media print {{ .no-print {{ display:none !important }} @page {{ margin:7mm;size:A4 }} }} table {{ border-collapse:collapse }} th {{ background:#f0f0f0;font-size:9px;font-weight:bold;padding:2px 5px;text-align:left;border-bottom:2px solid #ddd }}</style>
</head><body>
{controls_html}
<div style="display:flex;justify-content:space-between;align-items:flex-start;padding-bottom:6px;border-bottom:3px solid #ff6b35;margin-bottom:8px">
  <div><div style="font-size:15px;font-weight:bold;color:#ff6b35">Poke Bulk SA <span style="color:#222">(Pty) Ltd</span></div>
  <div style="font-size:9px;color:#555;line-height:1.25;margin-top:2px">Reg. No: 2024/615040/07<br>Unit 4, Sunkist Village, 11 Heliose Street, Birchleigh North, Kempton Park, 1618<br>Tel: 074 488 6919 &nbsp;|&nbsp; enquiries@pokebulk.co.za</div></div>
  <div style="text-align:right"><div style="font-size:16px;font-weight:bold;color:#333">INVOICE</div>
  <div style="font-size:11px;margin-top:2px"><strong>{invoice_num}</strong></div>
  <div style="font-size:9px;color:#555;margin-top:1px">{invoice_date}</div>
  <div style="margin-top:3px;font-size:9px;color:#555">Status: <strong>{order.get_status_display()}</strong></div></div>
</div>
{eft_notice}
<div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-bottom:8px">
  <div style="background:#f9f9f9;border-radius:5px;padding:4px 8px">
    <div style="font-size:8px;color:#888;font-weight:bold;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:2px">Buyer</div>
    <div style="font-weight:bold;font-size:10px">{customer_name}</div>
    <div style="font-size:9px;color:#555;margin-top:1px;line-height:1.2">{customer_email}<br>{phone}</div>
  </div>
  <div style="background:#f9f9f9;border-radius:5px;padding:4px 8px">
    <div style="font-size:8px;color:#888;font-weight:bold;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:2px">Delivery</div>
    <div style="font-weight:bold;font-size:10px">{delivery_label}</div>
    <div style="font-size:9px;color:#555;margin-top:1px;line-height:1.2">{delivery_detail}</div>
  </div>
  <div style="background:#f9f9f9;border-radius:5px;padding:4px 8px">
    <div style="font-size:8px;color:#888;font-weight:bold;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:2px">Payment</div>
    <table style="width:100%;font-size:9px">
      <tr><td style="color:#555;padding:1px 0">Method</td><td style="font-weight:bold;padding:1px 0;text-align:right">{order.get_payment_method_display()}</td></tr>
      {waybill_row}
    </table>
  </div>
</div>
{invoice_note_block}
<table style="width:100%;margin-bottom:8px">
  <thead><tr><th width="22">#</th><th width="38">Set</th><th width="55">Card #</th><th>Card name</th><th width="65">Rarity</th><th width="115">Variant</th><th width="30" style="text-align:center">Qty</th><th width="55" style="text-align:right">Unit</th><th width="60" style="text-align:right">Total</th></tr></thead>
  <tbody>{rows}</tbody>
</table>
<div style="display:flex;justify-content:flex-end;margin-bottom:12px">
  <table style="width:260px">
    <tr><td style="padding:2px 8px;color:#555">Subtotal ({item_count} items)</td><td style="padding:2px 8px;text-align:right">R {subtotal:.2f}</td></tr>
    {f'<tr><td style="padding:2px 8px;color:#2e7d32">Community discount ({order.discount_percent:.0f}%)</td><td style="padding:2px 8px;text-align:right;color:#2e7d32">-R {discount_amount:.2f}</td></tr>' if discount_amount else ''}
    {sale_row}
    {f'<tr><td style="padding:2px 8px;color:#2e7d32">Coupon {order.coupon_code}</td><td style="padding:2px 8px;text-align:right;color:#2e7d32">-R {coupon_amt:.2f}</td></tr>' if coupon_amt else ''}
    {f'<tr><td style="padding:2px 8px;color:#555">Shipping</td><td style="padding:2px 8px;text-align:right">R {shipping:.2f}</td></tr>' if shipping else ''}
    <tr style="font-weight:bold;font-size:14px;border-top:2px solid #ff6b35"><td style="padding:5px 8px">TOTAL</td><td style="padding:5px 8px;text-align:right;color:#ff6b35">R {total:.2f}</td></tr>
    {refund_row}
    {f'<tr><td style="padding:2px 8px;color:#2e7d32">Paid with store credit</td><td style="padding:2px 8px;text-align:right;color:#2e7d32">-R {float(order.store_credit_applied):.2f}</td></tr><tr style="font-weight:bold"><td style="padding:3px 8px">AMOUNT DUE</td><td style="padding:3px 8px;text-align:right">R {max(total - float(order.store_credit_applied), 0):.2f}</td></tr>' if order.store_credit_applied else ''}
  </table>
</div>
<div style="border-top:1px solid #eee;padding-top:8px;font-size:10px;color:#888;text-align:center">
  Thank you for your order! &nbsp;|&nbsp; Poke Bulk SA (Pty) Ltd &nbsp;|&nbsp; Reg. No: 2024/615040/07 &nbsp;|&nbsp; enquiries@pokebulk.co.za
</div>
</body></html>'''
    return html, invoice_num, customer_email


@staff_member_required
def print_invoice(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    html, _, _ = _build_invoice_html(order, show_controls=True)
    return HttpResponse(html, content_type='text/html; charset=utf-8')


@staff_member_required
def email_invoice(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    html, invoice_num, customer_email = _build_invoice_html(order, show_controls=False)

    if not customer_email:
        messages.error(request, f"Order #{order.id}: customer has no email address on file — nothing sent.")
        return redirect(reverse('admin:orders_order_change', args=[order.id]))

    subject = f'Your PokeBulk SA Invoice — Order #{order.id} ({invoice_num})'
    text_body = strip_tags(html)

    email = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        to=[customer_email],
        bcc=['enquiries@pokebulk.co.za'],
    )
    email.attach_alternative(html, 'text/html')

    try:
        email.send(fail_silently=False)
        OrderTracking.objects.create(
            order=order,
            status=order.status,
            note=f'Invoice emailed to {customer_email}.',
            created_by=request.user,
        )
        messages.success(request, f"Invoice for Order #{order.id} emailed to {customer_email}.")
    except Exception as e:
        messages.error(request, f"Failed to email Order #{order.id} invoice: {e}")

    return redirect(reverse('admin:orders_order_change', args=[order.id]))


# =============================================================================
# TRADE DAY BAG (2026-12-03) -- cards taken off the site to sell/trade at an event.
# See orders.models.TradeDayItem for the stock rules. Staff dashboard tab: "Trade Day".
# =============================================================================

def _td_row(i):
    return {
        'id': i.id, 'code': i.code, 'product_id': i.product_id, 'name': i.name, 'set_name': i.set_name,
        'card_number': i.card_number, 'variant': i.variant, 'condition': i.condition,
        'quantity': i.quantity, 'unit_price': float(i.unit_price), 'line_total': float(i.unit_price * i.quantity),
        'status': i.status, 'status_display': i.get_status_display(), 'note': i.note,
        'invoice_number': i.invoice.invoice_number if i.invoice_id else '',
        'created_at': i.created_at.isoformat(), 'resolved_at': i.resolved_at.isoformat() if i.resolved_at else None,
        'image_url': (i.product.image_url or '') if i.product_id else '',   # for the Trade Day flyer
    }


class AdminTradeDayView(APIView):
    """GET: the bag + summary (?status=all for everything, default = still in the bag).
    POST {product_id, quantity, price?}: take a card off the site into the bag."""
    permission_classes = [IsAdminUser]

    def get(self, request):
        from .models import TradeDayItem
        qs = TradeDayItem.objects.select_related('invoice', 'product')
        shown = qs if request.query_params.get('status') == 'all' else qs.filter(status='out')
        summary = {}
        for it in qs:
            s = summary.setdefault(it.status, {'label': it.get_status_display(), 'cards': 0, 'value': 0.0})
            s['cards'] += it.quantity
            s['value'] += float(it.unit_price * it.quantity)
        return Response({'results': [_td_row(i) for i in shown[:500]], 'summary': summary})

    def post(self, request):
        from .models import TradeDayItem
        try:
            pid = int(request.data.get('product_id'))
            qty = int(request.data.get('quantity') or 1)
        except (TypeError, ValueError):
            return Response({'error': 'product_id and quantity must be numbers.'}, status=status.HTTP_400_BAD_REQUEST)
        if qty < 1:
            return Response({'error': 'Quantity must be at least 1.'}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            # of=('self',): lock only the product row (Postgres can't FOR UPDATE the nullable card_set join)
            p = PokemonProduct.objects.select_related('card_set').select_for_update(of=('self',)).filter(pk=pid).first()
            if not p:
                return Response({'error': 'Card not found.'}, status=status.HTTP_404_NOT_FOUND)
            if p.stock < qty:
                return Response({'error': f'Only {p.stock} in stock for {p.name}.'}, status=status.HTTP_400_BAD_REQUEST)
            try:
                price = Decimal(str(request.data.get('price'))) if request.data.get('price') not in (None, '') else (p.price or Decimal('0'))
            except Exception:
                return Response({'error': 'Price is not a number.'}, status=status.HTTP_400_BAD_REQUEST)
            PokemonProduct.objects.filter(pk=p.pk).update(stock=p.stock - qty)   # held off the site
            item = TradeDayItem.objects.create(
                product=p, name=p.name, set_name=(p.card_set.name if p.card_set else '') or p.sealed_set_name or '', card_number=p.card_number or '',
                variant=p.variant_override or '', condition=p.condition or '', quantity=qty, unit_price=price,
                created_by=request.user)
        return Response(_td_row(item), status=status.HTTP_201_CREATED)


class AdminTradeDayActionView(APIView):
    """POST {action, ids:[...], customer_name?, note?, price?}
    actions: sold_cash | sold_eft | traded | returned | reopen | remove | set_price | set_note"""
    permission_classes = [IsAdminUser]

    def post(self, request):
        from .models import TradeDayItem
        from django.utils import timezone
        d = request.data
        action = d.get('action')
        ids = [int(x) for x in (d.get('ids') or []) if str(x).isdigit()]
        if not ids or not action:
            return Response({'error': 'Pick at least one card.'}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            items = list(TradeDayItem.objects.select_for_update().filter(pk__in=ids))
            if len(items) != len(set(ids)):
                return Response({'error': 'Some cards were not found (refresh and try again).'}, status=status.HTTP_404_NOT_FOUND)
            now = timezone.now()

            def give_back(it):          # put held stock back on the site
                if it.stock_held and it.product_id:
                    PokemonProduct.objects.filter(pk=it.product_id).update(stock=F('stock') + it.quantity)
                it.stock_held = False

            if action in ('sold_cash', 'sold_eft'):
                if any(i.status != 'out' for i in items):
                    return Response({'error': 'Only cards still in the bag can be sold.'}, status=status.HTTP_400_BAD_REQUEST)
                for it in items:
                    give_back(it)     # the Manual Invoice below takes the stock (and cost) the normal way
                inv = ManualInvoice.objects.create(
                    customer_name=(d.get('customer_name') or 'Trade Day customer').strip()[:255],
                    status='complete', payment_method='cash' if action == 'sold_cash' else 'eft', payment_received=True,
                    internal_note='Trade Day sale: ' + ', '.join(i.code for i in items), created_by=request.user)
                for it in items:
                    ManualInvoiceItem.objects.create(
                        invoice=inv, product=it.product, description=it.name, set_name=it.set_name,
                        card_number=it.card_number, variant=it.variant or 'N', quantity=it.quantity, unit_price=it.unit_price)
                    it.status, it.invoice, it.resolved_at = action, inv, now
                    it.save()
                return Response({'ok': True, 'invoice_number': inv.invoice_number, 'total': float(inv.total)})

            for it in items:
                if action == 'traded':
                    if it.status != 'out':
                        continue
                    it.status, it.stock_held, it.resolved_at = 'traded', False, now   # stock stays off the site
                    if d.get('note'):
                        it.note = str(d['note'])[:300]
                elif action in ('returned', 'remove'):
                    if it.status != 'out':
                        continue
                    give_back(it)
                    if action == 'remove':
                        it.delete()
                        continue
                    it.status, it.resolved_at = 'returned', now
                elif action == 'reopen':
                    if it.status == 'traded':
                        it.status, it.stock_held, it.resolved_at = 'out', True, None
                    elif it.status == 'returned':
                        p = PokemonProduct.objects.select_for_update().filter(pk=it.product_id).first() if it.product_id else None
                        if not p or p.stock < it.quantity:
                            return Response({'error': f'{it.name}: not enough stock on the site to put back in the bag.'}, status=status.HTTP_400_BAD_REQUEST)
                        PokemonProduct.objects.filter(pk=p.pk).update(stock=p.stock - it.quantity)
                        it.status, it.stock_held, it.resolved_at = 'out', True, None
                    else:
                        continue
                elif action == 'set_price':
                    try:
                        it.unit_price = Decimal(str(d.get('price')))
                    except Exception:
                        return Response({'error': 'Price is not a number.'}, status=status.HTTP_400_BAD_REQUEST)
                elif action == 'set_note':
                    it.note = str(d.get('note') or '')[:300]
                else:
                    return Response({'error': 'Unknown action.'}, status=status.HTTP_400_BAD_REQUEST)
                it.save()
        return Response({'ok': True})


class AdminTradeDayLabelView(APIView):
    """40x30 mm sticker PNG for a Trade Day card."""
    permission_classes = [IsAdminUser]

    def get(self, request, pk):
        from .models import TradeDayItem
        from .labels import trade_label_png
        item = get_object_or_404(TradeDayItem, pk=pk)
        resp = HttpResponse(trade_label_png(item), content_type='image/png')
        resp['Content-Disposition'] = f'inline; filename="{item.code}.png"'
        resp['Cache-Control'] = 'no-store'
        return resp


class AdminPosCardSearchView(APIView):
    """Card / sealed / accessory search for the staff dashboard's Trade Day tab (JWT), modelled on the Manual
    Invoice POS search (orders/admin.py pos_search_view). Everything lives on PokemonProduct rows:
      kind=cards (default)  supertype not Sealed/Accessory. Set browse lists the WHOLE set (no paging); free text
                            (2+ chars) is paged 60 at a time. Near Mint is the standard row; a played copy with
                            stock is its own row. Optional variant.
      kind=sealed           supertype 'Sealed': filters sealed_set (set name) / sealed_type (product type) / term.
      kind=accessories      supertype 'Accessory': filter category / term.
      in_stock=1            only rows with stock (the Trade Day default); in_stock=0 shows everything.
    Response: results, total, page, pages, page_size (+ facets for sealed / accessories)."""
    permission_classes = [IsAdminUser]
    PAGE_SIZE = 60

    def get(self, request):
        from django.db.models import Case, IntegerField, Value, When
        q = request.query_params
        kind = q.get('kind', 'cards')
        term, set_code, variant = q.get('term', '').strip(), q.get('set_code', '').strip(), q.get('variant', '').strip()
        in_stock = q.get('in_stock', '1') != '0'
        facets = {}
        empty = {'results': [], 'total': 0, 'page': 1, 'pages': 1, 'page_size': self.PAGE_SIZE}

        if kind == 'sealed':
            products = PokemonProduct.objects.filter(supertype='Sealed')
            facets = {
                'sets': sorted(x for x in products.exclude(sealed_set_name='').values_list('sealed_set_name', flat=True).distinct() if x),
                'types': sorted(x for x in products.exclude(card_subtypes='').values_list('card_subtypes', flat=True).distinct() if x),
            }
            if q.get('sealed_set'):
                products = products.filter(sealed_set_name=q['sealed_set'])
            if q.get('sealed_type'):
                products = products.filter(card_subtypes=q['sealed_type'])
            for word in term.split():
                products = products.filter(Q(name__icontains=word) | Q(sealed_set_name__icontains=word) | Q(card_subtypes__icontains=word))
            if in_stock:
                products = products.filter(stock__gt=0)
            products = products.order_by('sealed_set_name', 'card_subtypes', 'name')
        elif kind == 'accessories':
            from accessories.models import Accessory
            products = PokemonProduct.objects.filter(supertype='Accessory')
            facets = {'categories': [list(c) for c in Accessory.CATEGORY_CHOICES]}
            if q.get('category'):
                products = products.filter(accessory_listing__category=q['category'])
            for word in term.split():
                products = products.filter(Q(name__icontains=word) | Q(accessory_listing__manufacturer__icontains=word)
                                           | Q(accessory_listing__sku__iexact=word))
            if in_stock:
                products = products.filter(stock__gt=0)
            products = products.order_by('name')
        else:
            if not set_code and len(term) < 2:
                return Response(empty)
            base = PokemonProduct.objects.select_related('card_set').exclude(supertype__in=['Sealed', 'Accessory'])
            if in_stock:
                base = base.filter(stock__gt=0)       # NM or played, whichever has stock
            else:
                base = base.filter(Q(condition='NM') | Q(stock__gt=0))
            products = base.annotate(cond_rank=Case(When(Q(condition='NM'), then=Value(0)), default=Value(1),
                                                    output_field=IntegerField()))
            if set_code:
                shared = PokemonProduct.objects.filter(also_in_sets__code=set_code).values('id')
                products = products.filter(Q(card_set__code=set_code) | Q(id__in=shared))
                if term:
                    products = products.filter(name__icontains=term)
                if variant:
                    products = products.filter(variant_override=variant)
                products = products.order_by('card_number', 'variant_sort', 'name', 'cond_rank', 'condition')
                from products.energy_order import ERA_ENERGY_SET_CODES, browse_sort_key
                if set_code in ERA_ENERGY_SET_CODES:
                    products = sorted(products[:2500], key=lambda p: (browse_sort_key(p), p.cond_rank))
            else:
                products = products.filter(
                    Q(name__icontains=term) | Q(sku__icontains=term) |
                    Q(card_set__name__icontains=term) | Q(card_set__code__icontains=term))
                if variant:
                    products = products.filter(variant_override=variant)
                products = products.order_by('-card_set__release_date', 'name', 'card_number', 'cond_rank', 'condition')

        total = len(products) if isinstance(products, list) else products.count()
        if kind == 'cards' and set_code:        # a set browse is never paged: the whole set is listed (cap 2500)
            page, pages = 1, 1
            products = products[:2500]
        else:
            pages = max(1, -(-total // self.PAGE_SIZE))
            try:
                page = min(max(1, int(q.get('page', 1))), pages)
            except (TypeError, ValueError):
                page = 1
            products = products[(page - 1) * self.PAGE_SIZE: page * self.PAGE_SIZE]
        rows = list(products)
        if kind != 'cards':
            for p in rows:
                p.card_set = None
        return Response({'results': [{
            'id': p.id, 'name': p.name, 'condition': p.condition,
            'set_name': (p.card_set.name if p.card_set else '') or (p.sealed_set_name if kind == 'sealed' else ''),
            'set_code': p.card_set.code if p.card_set else '',
            'card_number': p.card_number or '', 'variant': p.variant_override or '',
            'type': p.card_subtypes if kind == 'sealed' else '',
            'price': float(p.price or 0), 'stock': p.stock, 'image_url': p.image_url or '',
        } for p in rows], 'total': total, 'page': page, 'pages': pages, 'page_size': self.PAGE_SIZE, 'facets': facets})


# =============================================================================
# LIVE PULL SHEET (2026-12-07) -- on-screen replacement for the printed pull sheet
# =============================================================================
PULL_STATUSES = ['pending', 'pending_eft', 'printed', 'packed']


def _order_is_paid(order):
    """True when the customer has actually paid (so a refund must go back as store credit)."""
    m = order.payment_method
    if m == 'payfast':
        return order.status != 'awaiting_payment'
    if m == 'eft':
        return bool(order.eft_confirmed)
    if m == 'credit':
        return True
    return bool(order.cash_confirmed)  # coc


_PULL_VARIANT_LABEL = {
    'N': 'Normal', 'H': 'Holo', 'RH': 'Reverse Holo', 'FE': '1st Edition', 'CH': 'Cosmos Holo',
    'DE': 'Deck Exclusive', 'DEH': 'Deck Exclusive Holo', 'CI': 'Cracked Ice Holo', 'TI': 'Tinsel Holo',
    'ST': '30th Celebration Stamp', 'PB': 'Poke Ball', 'MB': 'Master Ball', 'LB': 'Love Ball',
    'FB': 'Friend Ball', 'QB': 'Quick Ball', 'UB': 'Ultra Ball', 'DB': 'Dusk Ball', 'TR': 'Team Rocket',
    'SE': 'Secret', 'PBP': 'Poke Ball Pattern', 'MBP': 'Master Ball Pattern', 'CC': 'Code Card',
    'TT': 'Trick or Trade', 'HR-EX': 'Illustration Rare', 'EX': 'Double Rare', 'GX': 'GX', 'V': 'V',
    'VMAX': 'VMAX', 'VSTAR': 'VSTAR', 'RR': 'Rainbow Rare', 'RAD': 'Radiant',
}
_NUM_SUFFIX = re.compile(r'\s*[-\u2013]\s*[A-Za-z]{0,6}\d+\s*/\s*[A-Za-z0-9-]+\s*$')


def _pull_line(i, box_map, p):
    cs = p.card_set if p else None
    if p:
        try:
            _nm, _pattern = _split_name_pattern(p.name)
        except Exception:
            _nm, _pattern = p.name, None
    else:
        _nm, _pattern = (i.product_name or i.product_sku or 'Unknown card'), None
    _nm = _NUM_SUFFIX.sub('', _nm or '').strip() or (i.product_name or 'Unknown card')
    _code = (p.variant_override or 'N') if p else ''
    _vlabel = _PULL_VARIANT_LABEL.get(_code, _code)
    if _pattern:
        _vlabel = f'{_vlabel} ({_pattern})'
    return {
        'id': i.id,
        'variant_label': _vlabel,
        'name': _nm,
        'set_name': cs.name if cs else '',
        'set_code': cs.code if cs else '',
        'era': (cs.era.name if cs and cs.era else ''),
        'card_number': str(p.card_number or '') if p else '',
        'variant': (p.variant_override or 'N') if p else '',
        'supertype': p.supertype if p else '',
        'image_url': (p.image_url or '') if p else '',
        'quantity': i.quantity,
        'price': str(i.price_at_purchase),
        'box': box_map.get(p.pk, '') if p else '',
        'pull_status': i.pull_status,
        'pulled_qty': i.pulled_qty,
        'pull_note': i.pull_note,
        'refunded_amount': str(i.refunded_amount),
    }


def _pull_sheet_data(order):
    from .box_locations import box_locations
    items = list(order.items.select_related('product', 'product__card_set', 'product__card_set__era')
                 .order_by('product__card_set__era__code', 'product__card_set__name',
                           'product__card_number', 'product_name', 'id'))
    prods = {i.id: i.product for i in items}
    pids = [p.pk for p in prods.values() if p]
    box_map = box_locations(pids, ('order', order.id))
    lines = [_pull_line(i, box_map, prods[i.id]) for i in items]
    done = sum(1 for l in lines if l['pull_status'] != 'pending')
    return {
        'order_id': order.id,
        'customer': order.user.get_full_name() or order.user.username,
        'status': order.status,
        'status_label': order.get_status_display(),
        'payment_method': order.payment_method,
        'paid': _order_is_paid(order),
        'delivery_method': order.delivery_method,
        'total_price': str(order.total_price),
        'customer_note': order.customer_note,
        'internal_note': order.internal_note,
        'lines': lines,
        'done': done,
        'total': len(lines),
    }


def _pull_auto_status(order, user):
    """Live Pull Sheet drives the order status (Michael 2026-12-09):
    first card confirmed -> 'packed' (Order Being Packed); every line pulled/refunded -> 'ready' (collection orders,
    they then show on the Collection Orders tab) or 'booked' (courier orders: Courier to be Booked).
    One save only, so the customer gets a single status email. Never touches unpaid, cancelled or later-stage orders."""
    if order.status not in ('pending', 'printed', 'packed'):
        return
    items = list(order.items.all())
    active = [i for i in items if i.pull_status != 'refunded']
    if not active:
        return
    any_pulled = any(i.pull_status == 'pulled' or i.pulled_qty > 0 for i in active)
    all_done = all(i.pull_status == 'pulled' for i in active)
    if all_done:
        collection = order.delivery_method == 'collection' or order.shipping_method == 'collection' or order.payment_method == 'coc'
        target, note = ('ready', 'Live pull sheet complete: ready for collection.') if collection else \
                       ('booked', 'Live pull sheet complete: courier to be booked.')
    elif any_pulled and order.status != 'packed':
        target, note = 'packed', 'First card confirmed on the live pull sheet.'
    else:
        return
    if target != order.status:
        order._tracking_note = note
        order._tracking_created_by = user
        order.status = target
        order.save()


class AdminPullSheetListView(APIView):
    """Orders waiting to be pulled/packed, with progress."""
    permission_classes = [IsAdminUser]

    def get(self, request):
        orders = (Order.objects.filter(status__in=PULL_STATUSES)
                  .select_related('user').prefetch_related('items').order_by('created_at'))
        out = []
        for o in orders:
            its = list(o.items.all())
            out.append({
                'order_id': o.id, 'customer': o.user.get_full_name() or o.user.username,
                'status': o.status, 'status_label': o.get_status_display(),
                'created_at': o.created_at.isoformat(), 'lines': len(its),
                'done': sum(1 for i in its if i.pull_status != 'pending'),
                'missing': sum(1 for i in its if i.pull_status in ('missing', 'refunded')),
            })
        return Response({'orders': out})


class AdminPullSheetView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request, order_id):
        order = get_object_or_404(Order.objects.select_related('user'), pk=order_id)
        return Response(_pull_sheet_data(order))

    def post(self, request, order_id):
        """body: {item_id, action: pulled|pending|missing|refund|pull_all, note?}"""
        from store_credit import services as credit
        action = request.data.get('action')
        note = (request.data.get('note') or '')[:300]
        try:
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order_id)
                if action == 'pull_all':
                    order.items.filter(pull_status='pending').update(pull_status='pulled', pulled_qty=F('quantity'))
                elif action == 'mark_packed':
                    if order.items.filter(pull_status__in=['pending', 'missing']).exists():
                        return Response({'error': 'Some lines are still to pull or missing (refund or find them first).'}, status=400)
                    if order.status in ('pending', 'pending_eft', 'printed'):
                        order._tracking_note = 'Packed (live pull sheet).'
                        order._tracking_created_by = request.user
                        order.status = 'packed'
                        order.save()
                else:
                    item = get_object_or_404(OrderItem.objects.select_for_update(of=('self',)),
                                             pk=request.data.get('item_id'), order=order)
                    if action in ('pulled', 'pending'):
                        if item.pull_status == 'refunded':
                            return Response({'error': 'Already refunded -- cannot undo here.'}, status=400)
                        item.pull_status = action
                        if action == 'pulled':
                            item.pulled_qty = item.quantity
                        elif item.pull_status == 'pending' and request.data.get('reset', True):
                            item.pulled_qty = 0
                        item.save(update_fields=['pull_status', 'pulled_qty'])
                    elif action == 'count':
                        if item.pull_status in ('refunded', 'missing'):
                            return Response({'error': 'Line is already missing/refunded.'}, status=400)
                        try:
                            n = int(request.data.get('qty'))
                        except (TypeError, ValueError):
                            return Response({'error': 'Bad count'}, status=400)
                        item.pulled_qty = max(0, min(n, item.quantity))
                        item.pull_status = 'pulled' if item.pulled_qty >= item.quantity else 'pending'
                        item.save(update_fields=['pull_status', 'pulled_qty'])
                    elif action == 'missing':
                        if item.pull_status == 'refunded':
                            return Response({'error': 'Already refunded.'}, status=400)
                        if item.pull_status != 'missing' and item.product_id:
                            PokemonProduct.objects.filter(pk=item.product_id).update(stock=0)
                        item.pull_status = 'missing'
                        item.pull_note = note or item.pull_note
                        item.save(update_fields=['pull_status', 'pull_note'])
                    elif action == 'refund':
                        if item.pull_status == 'refunded':
                            return Response({'error': 'Already refunded.'}, status=400)
                        short = max(item.quantity - item.pulled_qty, 1)
                        value = (item.price_at_purchase or Decimal('0')) * short
                        if item.pull_status != 'missing' and item.product_id:
                            PokemonProduct.objects.filter(pk=item.product_id).update(stock=0)
                        paid = _order_is_paid(order)
                        order.total_price = max((order.total_price or Decimal('0')) - value, Decimal('0'))
                        order.internal_note = (order.internal_note + '\n' if order.internal_note else '') + \
                            f'Missing card refunded: {short}x {item.product_name or item.product_sku} (R{value})'
                        order.save(update_fields=['total_price', 'internal_note'])
                        if paid:
                            credit.adjust(order.user_id, value,
                                          note=f'Order #{order.id} missing card refund: {item.product_name or item.product_sku}',
                                          created_by=request.user)
                        elif order.store_credit_applied and order.store_credit_applied > order.total_price:
                            used = credit.set_order_credit(order, order.total_price)
                            Order.objects.filter(pk=order.pk).update(store_credit_applied=used)
                        item.pull_status = 'refunded'
                        item.refunded_amount = value
                        item.pull_note = note or item.pull_note
                        item.save(update_fields=['pull_status', 'refunded_amount', 'pull_note'])
                    else:
                        return Response({'error': 'Unknown action'}, status=400)
                _pull_auto_status(order, request.user)
        except Exception as e:  # StoreCreditError etc.
            return Response({'error': str(e)}, status=400)
        order = Order.objects.select_related('user').get(pk=order_id)
        data = _pull_sheet_data(order)
        data['refund_credited'] = bool(action == 'refund' and data['paid'])
        return Response(data)



# =============================================================================
# COUPONS API (2026-12-07)
# =============================================================================
class CouponValidateView(APIView):
    """Customer checkout: does this code work on my pile right now, and what does it take off?"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from . import coupons as _coupons
        cart, _ = Cart.objects.get_or_create(user=request.user)
        items = [i for i in cart.items.select_related('product').all() if i.product is not None]
        subtotal = sum((i.subtotal for i in items if not i.on_sale), Decimal('0.00'))  # sale items are excluded
        pct = community_discount_percent(request.user)
        community = (subtotal * pct / Decimal('100')).quantize(Decimal('0.01')) if pct else Decimal('0.00')
        q = _coupons.quote(request.user, request.data.get('code'), subtotal, community)
        if not q['valid']:
            return Response({'valid': False, 'error': q['error']})
        return Response({'valid': True, 'code': q['coupon'].code, 'amount': str(q['amount']),
                         'beats_community': q['beats_community'], 'message': q['message']})


def _coupon_row(c):
    return {
        'id': c.id, 'code': c.code, 'description': c.description, 'kind': c.kind, 'value': str(c.value),
        'min_spend': str(c.min_spend), 'max_uses': c.max_uses, 'per_customer': c.per_customer,
        'uses_count': c.uses_count, 'active': c.active,
        'customer': (c.user.get_full_name() or c.user.username) if c.user_id else '',
        'starts_at': c.starts_at.isoformat() if c.starts_at else None,
        'expires_at': c.expires_at.isoformat() if c.expires_at else None,
        'created_at': c.created_at.isoformat(),
    }


class AdminCouponView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = Coupon.objects.select_related('user').all()[:500]
        return Response({'results': [_coupon_row(c) for c in qs]})

    def post(self, request):
        """Create one coupon (custom code) or `count` random single-use prize codes."""
        from django.contrib.auth import get_user_model
        from django.utils.dateparse import parse_datetime, parse_date
        from django.utils import timezone as _tz
        from . import coupons as _coupons
        d = request.data
        kind = d.get('kind') if d.get('kind') in ('percent', 'amount') else 'percent'
        try:
            value = Decimal(str(d.get('value')))
            min_spend = Decimal(str(d.get('min_spend') or 0))
        except Exception:
            return Response({'error': 'Value must be a number.'}, status=400)
        if value <= 0 or (kind == 'percent' and value > 100):
            return Response({'error': 'Percent must be 1-100; amount must be above 0.'}, status=400)
        expires = None
        if d.get('expires_at'):
            dt = parse_datetime(str(d['expires_at']))
            if dt is None:
                day = parse_date(str(d['expires_at']))
                if day is None:
                    return Response({'error': 'Bad expiry date.'}, status=400)
                import datetime as _dt
                dt = _dt.datetime.combine(day, _dt.time(23, 59, 59))
            expires = _tz.make_aware(dt) if _tz.is_naive(dt) else dt
        customer = None
        if d.get('customer'):
            U = get_user_model()
            key = str(d['customer']).strip()
            customer = (U.objects.filter(username__iexact=key).first() or U.objects.filter(email__iexact=key).first())
            if customer is None:
                return Response({'error': f'No customer found for "{key}".'}, status=400)
        count = max(1, min(int(d.get('count') or 1), 200))
        max_uses = d.get('max_uses')
        max_uses = int(max_uses) if str(max_uses or '').strip() else None
        custom = _coupons.normalise(d.get('code'))
        if custom and count > 1:
            return Response({'error': 'Leave the code blank to generate several.'}, status=400)
        if custom and Coupon.objects.filter(code=custom).exists():
            return Response({'error': f'{custom} already exists.'}, status=400)
        if count > 1 and max_uses is None:
            max_uses = 1  # prize batch = single-use codes
        made = []
        for _ in range(count):
            made.append(Coupon.objects.create(
                code=custom or _coupons.unique_code(), description=(d.get('description') or '')[:200], kind=kind,
                value=value, min_spend=min_spend, max_uses=max_uses,
                per_customer=int(d.get('per_customer') or 1), user=customer, expires_at=expires,
                created_by=request.user))
        email_result = ''
        if str(d.get('send_email')).lower() in ('true', '1') or d.get('send_email') is True:
            to, nm = (customer.email, (customer.first_name or customer.username)) if customer else (str(d.get('email_to') or '').strip(), str(d.get('email_name') or '').strip())
            if not to:
                email_result = 'Coupon created, but no email sent: pick a customer or type an email address.'
            elif len(made) != 1:
                email_result = 'Coupon batch created. Emails are sent for single coupons only.'
            else:
                err = _coupons.send_coupon_email(made[0], to, nm, d.get('note') or '')
                email_result = f'Email sent to {to}.' if not err else f'Coupon created, but the email failed: {err}'
        return Response({'results': [_coupon_row(c) for c in made], 'email': email_result}, status=201)


class AdminCouponActionView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, pk):
        c = get_object_or_404(Coupon, pk=pk)
        action = request.data.get('action')
        if action == 'toggle':
            c.active = not c.active
            c.save(update_fields=['active'])
        elif action == 'email':
            from . import coupons as _coupons
            to = (c.user.email if c.user_id else '') or str(request.data.get('email_to') or '').strip()
            if not to:
                return Response({'error': 'No email address: this coupon has no customer. Type one in.'}, status=400)
            nm = (c.user.first_name or c.user.username) if c.user_id else str(request.data.get('email_name') or '').strip()
            err = _coupons.send_coupon_email(c, to, nm, request.data.get('note') or '')
            if err:
                return Response({'error': f'Email failed: {err}'}, status=400)
            return Response({**_coupon_row(c), 'email': f'Email sent to {to}.'})
        elif action == 'delete':
            if c.uses_count:
                return Response({'error': 'Already used -- deactivate it instead.'}, status=400)
            c.delete()
            return Response({'deleted': True})
        else:
            return Response({'error': 'Unknown action'}, status=400)
        return Response(_coupon_row(c))


# =============================================================================
# SALE EVENTS API (2026-12-07)
# =============================================================================
class ActiveSalesView(APIView):
    """Public: the sales running right now (for the site banner)."""
    permission_classes = []

    def get(self, request):
        from .sales import active_banners
        return Response({'sales': active_banners()})


def _sale_row(s):
    from django.utils import timezone as _tz
    now = _tz.now()
    state = 'off' if not s.active else ('live' if s.starts_at <= now <= s.ends_at else ('scheduled' if now < s.starts_at else 'ended'))
    return {
        'id': s.id, 'name': s.name, 'percent': format(s.percent.normalize(), 'f'), 'scope': s.scope, 'banner': s.banner,
        'include_sealed': s.include_sealed, 'include_accessories': s.include_accessories,
        'starts_at': s.starts_at.isoformat(), 'ends_at': s.ends_at.isoformat(), 'active': s.active, 'state': state,
        'sets': [{'id': c.pk, 'code': c.code, 'name': c.name} for c in s.card_sets.all()],
        'products': [{'id': p.pk, 'name': p.name, 'set_code': (p.card_set.code if p.card_set_id else ''),
                      'card_number': str(p.card_number or ''), 'variant': p.variant_override or 'N'}
                     for p in s.products.select_related('card_set').all()[:300]],
        'product_count': s.products.count(),
    }


class AdminSaleView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        qs = SaleEvent.objects.prefetch_related('card_sets').all()[:100]
        return Response({'results': [_sale_row(s) for s in qs]})

    def post(self, request):
        from django.utils.dateparse import parse_datetime
        from django.utils import timezone as _tz
        from products.models import CardSet
        d = request.data
        name = (d.get('name') or '').strip()
        if not name:
            return Response({'error': 'Give the sale a name.'}, status=400)
        try:
            pct = Decimal(str(d.get('percent')))
        except Exception:
            return Response({'error': 'Percent must be a number.'}, status=400)
        if pct <= 0 or pct >= 100:
            return Response({'error': 'Percent must be between 1 and 99.'}, status=400)
        scope = d.get('scope') if d.get('scope') in ('site', 'sets', 'cards') else 'site'

        def _dt(v):
            dt = parse_datetime(str(v or ''))
            if dt is None:
                return None
            return _tz.make_aware(dt) if _tz.is_naive(dt) else dt
        starts, ends = _dt(d.get('starts_at')), _dt(d.get('ends_at'))
        if not starts or not ends or ends <= starts:
            return Response({'error': 'Pick a start and an end date/time (end after start).'}, status=400)
        set_ids = [int(x) for x in (d.get('set_ids') or [])]
        prod_ids = [int(x) for x in (d.get('product_ids') or [])]
        if scope == 'sets' and not set_ids:
            return Response({'error': 'Pick at least one set.'}, status=400)
        if scope == 'cards' and not prod_ids:
            return Response({'error': 'Add at least one card or product.'}, status=400)
        with transaction.atomic():
            s = SaleEvent.objects.create(
                name=name[:120], percent=pct, scope=scope, starts_at=starts, ends_at=ends,
                include_sealed=bool(d.get('include_sealed', True)), include_accessories=bool(d.get('include_accessories', True)),
                banner=(d.get('banner') or '')[:200], created_by=request.user)
            if scope == 'sets':
                s.card_sets.set(CardSet.objects.filter(pk__in=set_ids))
            if scope == 'cards':
                s.products.set(PokemonProduct.objects.filter(pk__in=prod_ids))
        return Response(_sale_row(s), status=201)


class AdminSaleActionView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, pk):
        s = get_object_or_404(SaleEvent, pk=pk)
        action = request.data.get('action')
        if action == 'toggle':
            s.active = not s.active
            s.save(update_fields=['active'])
        elif action == 'end_now':
            from django.utils import timezone as _tz
            s.ends_at = _tz.now()
            s.save(update_fields=['ends_at'])
        elif action == 'delete':
            s.delete()
            return Response({'deleted': True})
        else:
            return Response({'error': 'Unknown action'}, status=400)
        return Response(_sale_row(s))
