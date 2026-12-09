from decimal import Decimal

from django.db import models
from django.conf import settings
from django.db.models import F
from django.db.models.functions import Greatest
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver
from products.models import PokemonProduct


# Michael, 2026-08-11: "add a 5% discount on all products to anyone that is
# part of the community!" -- "part of the community" = opted into the public
# community profile (User.community_profile_public), same opt-in that
# already drives the Community directory/Most Wanted/friends features.
# Centralized here as the one source of truth so Cart, CheckoutView, and
# Order all agree on the exact same eligibility rule and rate -- nothing
# else should hardcode "5" or re-derive eligibility separately.
COMMUNITY_DISCOUNT_PERCENT = Decimal("5.00")


def community_discount_percent(user):
    """Returns the discount percentage (e.g. Decimal('5.00')) this user
    currently qualifies for, or Decimal('0') if not logged in / not opted
    into the community profile."""
    if user is None or not getattr(user, "is_authenticated", False):
        return Decimal("0")
    if getattr(user, "community_profile_public", False):
        return COMMUNITY_DISCOUNT_PERCENT
    return Decimal("0")


def _choice_label(instance, field_name):
    """Same result as Django's auto get_FOO_display(). Needed because Django
    does NOT generate get_status_display() on a class that defines its own,
    so super().get_status_display() doesn't exist."""
    field = instance._meta.get_field(field_name)
    value = getattr(instance, field_name)
    return str(dict(field.flatchoices).get(value, value))


def pending_status_label(status, payment_method, delivery_method="", shipping_method=""):
    """Returns the method-specific label for status 'pending', else None."""
    if status != "pending":
        return None
    return "Order Received"  # 2026-12-09: one wording for every payment method


class Cart(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="cart")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Cart({self.user.username})"

    @property
    def subtotal(self):
        return sum(item.subtotal for item in self.items.all())

    @property
    def eligible_subtotal(self):
        """Cards NOT on sale -- the community discount and coupons only apply to these (best single discount wins)."""
        return sum((item.subtotal for item in self.items.all() if not item.on_sale), Decimal("0.00"))

    @property
    def discount_percent(self):
        return community_discount_percent(self.user)

    @property
    def discount_amount(self):
        pct = self.discount_percent
        if not pct:
            return Decimal("0.00")
        return (self.eligible_subtotal * pct / Decimal("100")).quantize(Decimal("0.01"))

    @property
    def total(self):
        """Post-discount total -- this is what checkout actually charges.
        Deliberately keeps the name `total` (rather than adding a new field)
        since every existing caller (CartSerializer, pile/checkout pages)
        already treats this as "the amount due"; it should always mean
        that, discount included."""
        return self.subtotal - self.discount_amount


class CartItem(models.Model):
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(PokemonProduct, on_delete=models.SET_NULL, null=True, blank=True)
    quantity = models.PositiveIntegerField(default=1)

    def __str__(self):
        name = self.product.name if self.product else "[deleted product]"
        return f"{self.quantity}x {name}"

    @property
    def subtotal(self):
        if self.product is None:
            return Decimal("0")
        from .sales import effective_price
        return effective_price(self.product) * self.quantity

    @property
    def on_sale(self):
        from .sales import is_on_sale
        return self.product is not None and is_on_sale(self.product)


class Order(models.Model):
    STATUS_CHOICES = [
        # Relabelled 2026-10-06 from Michael's handwritten status list. Stored
        # codes are unchanged (labels only, no data migration). 'pending' is
        # the shared "payment done / order confirmed" state for every payment
        # method, so its customer-facing wording varies -- see
        # get_status_display() below.
        # 2026-12-09 (Michael): cleaned up to the 9 real steps. Automatic moves:
        #   pending -> packed   when the Live Pull Sheet confirms the first card
        #   packed  -> booked   when the pull sheet is complete (courier orders)
        #   packed  -> ready    when the pull sheet is complete (collection orders -> Collection Orders tab)
        # 'collected' (Deposited) was merged into 'invoiced' (data migration 0048): one final status.
        ("pending",         "Order Received"),
        ("awaiting_payment", "Awaiting PayFast Payment"),
        ("pending_eft",     "Awaiting EFT Payment (PoP)"),
        ("printed",         "Order Processed to Pack"),
        ("packed",          "Order Being Packed"),
        ("booked",          "Courier to be Booked"),
        ("ready",           "Ready for Collection"),
        ("invoiced",        "Completed - Deposited / Collected"),
        ("cancelled",       "Cancelled"),
    ]

    DELIVERY_CHOICES = [
        ("courier",    "Courier"),
        ("collection", "Collection"),
    ]

    PAYMENT_CHOICES = [
        ("payfast",    "PayFast"),
        ("eft",        "EFT / Bank Transfer"),
        ("coc",        "Cash on Collection"),
        # 2026-10-27: whole order paid from the customer's store credit.
        ("credit",     "Store Credit"),
    ]

    SHIPPING_CHOICES = [
        ("collection",  "Cash on Collection"),
        ("pudo_locker", "Pudo Locker-to-Locker"),
        ("pudo_kiosk",  "Pudo Locker-to-Kiosk"),
        ("pudo_medium", "Pudo Medium/Tins Kiosk"),
        ("pudo_door",   "Pudo Locker-to-Door"),
        ("pudo_door",   "Pudo Door-to-Door"),
        # "postnet" removed 2026-09-18 per Michael -- no longer offered at
        # checkout. Left OUT of choices going forward, but NOT scrubbed from
        # any existing Order rows that already used it -- CharField choices
        # aren't DB-enforced, so historical orders keep displaying correctly
        # via get_shipping_method_display() (falls back to the raw stored
        # value for a choice no longer listed).
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="orders")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    total_price = models.DecimalField(max_digits=10, decimal_places=2)
    stripe_payment_intent = models.CharField(max_length=200, blank=True)

    # Community discount (2026-08-11) — snapshotted at checkout, same reasoning
    # as OrderItem.price_at_purchase: if Michael changes the discount rate later,
    # or the customer's community_profile_public status changes, past orders
    # must keep showing what was actually charged at the time, not a
    # recalculated value. discount_amount is already subtracted into total_price
    # (see CheckoutView) -- these two fields exist purely for display/audit.
    discount_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text="Community discount percentage applied at checkout (snapshot), e.g. 5 for 5%."
    )
    discount_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text="Community discount amount applied at checkout (snapshot). Already subtracted from Total price."
    )
    # Store credit (2026-10-27) used towards this order. NOT subtracted from
    # total_price (that stays the full order value, for sales figures);
    # what the customer still has to pay is amount_due. The credit itself
    # lives in store_credit.StoreCreditTransaction -- this is the snapshot
    # shown on invoices. Cancelling the order returns the credit (save()).
    store_credit_applied = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text="Store credit used towards this order. Amount due = Total price - this."
    )
    # Coupon (2026-12-07): snapshot of the coupon used. coupon_amount is already subtracted from total_price.
    coupon_code = models.CharField(max_length=40, blank=True)
    coupon_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    # Payment
    payment_method = models.CharField(max_length=20, choices=PAYMENT_CHOICES, default="payfast", blank=True)
    eft_confirmed = models.BooleanField(default=False, help_text="Tick when EFT payment received in bank account")

    # Manual admin payment verification — one boolean per payment_method that
    # actually needs a human check. PayFast is confirmed automatically (the
    # ITN webhook elsewhere moves status off "awaiting_payment" on success);
    # eft_confirmed above covers EFT; cash_confirmed covers Cash on Collection.
    # payment_confirmed_method was dropped — payment_method already says which
    # of the three this order used, so a second dropdown was redundant.
    # See OrderAdmin.payment_status_display() for how these combine into one
    # "Paid" indicator.
    cash_confirmed = models.BooleanField(
        default=False,
        help_text="Cash on Collection only — tick once you've personally verified payment was received in person."
    )

    # Shipping
    shipping_method = models.CharField(max_length=20, choices=SHIPPING_CHOICES, default="pudo_locker", blank=True)
    shipping_cost = models.DecimalField(max_digits=8, decimal_places=2, default=0)

    # Delivery
    delivery_method = models.CharField(max_length=20, choices=DELIVERY_CHOICES, default="courier", blank=True)
    delivery_address_line1 = models.CharField(max_length=255, blank=True)
    delivery_address_line2 = models.CharField(max_length=255, blank=True)
    delivery_city = models.CharField(max_length=100, blank=True)
    delivery_province = models.CharField(max_length=100, blank=True)
    delivery_postal_code = models.CharField(max_length=20, blank=True)
    pudo_locker_name = models.CharField(max_length=255, blank=True)
    pudo_locker_address = models.CharField(max_length=255, blank=True)
    # Pudo API (2026-10-28): the locker's code (e.g. "CG54") is what a booking needs; the name/address
    # above stay as the human-readable text. Booking results are written back here.
    pudo_locker_code = models.CharField(max_length=50, blank=True)
    pudo_shipment_id = models.CharField(max_length=50, blank=True)
    pudo_pin = models.CharField(max_length=20, blank=True, help_text="Drop-off PIN returned by Pudo for the sender.")
    pudo_booked_at = models.DateTimeField(null=True, blank=True)
    pudo_booking_error = models.CharField(max_length=300, blank=True)

    # Courier
    waybill_number = models.CharField(max_length=100, blank=True)
    courier_name = models.CharField(max_length=100, blank=True)
    courier_tracking_url = models.URLField(blank=True)

    # Collection scheduling (2026-10-30, see orders/schedule.py): the day the
    # customer chose at checkout, or no_rush = "ready whenever it suits you".
    collection_date = models.DateField(null=True, blank=True,
        help_text="Collection day the customer booked at checkout.")
    no_rush = models.BooleanField(default=False,
        help_text="Customer ticked 'No Rush' -- collect whenever it suits. Left out of the prep-time figure.")

    # Notes
    customer_note = models.TextField(blank=True)  # submitted BY the customer at checkout -- staff shouldn't overwrite this
    # Staff-writable, shown to the customer on the printed/emailed invoice --
    # same split as ManualInvoice.delivery_note and BuyOrder.seller_note.
    # Deliberately separate from customer_note above (which the customer
    # wrote, not staff) and internal_note below (which is private).
    invoice_note = models.TextField(
        blank=True,
        help_text="Shown to the customer on the printed/emailed invoice. For your own notes, use Internal Note instead."
    )
    internal_note = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Order #{self.id} - {self.user.username} [{self.get_status_display()}]"

    @property
    def amount_due(self):
        """What the customer pays by PayFast/EFT/cash after store credit."""
        due = (self.total_price or Decimal('0')) - (self.store_credit_applied or Decimal('0'))
        return max(due, Decimal('0.00'))

    @property
    def paid_by_credit(self):
        """True when store credit covers the whole order."""
        return bool(self.store_credit_applied) and self.store_credit_applied >= (self.total_price or 0)

    def get_status_display(self):
        """Payment-method-aware label for the shared 'pending' state
        (Michael, 2026-10-06): PayFast -> "Order Confirmed"; EFT -> "EFT
        Received / Order Confirmed"; collection/cash -> "Order Confirmed (24
        hours minimum notice for pickup)". Every other status uses its
        normal choices label. All serializers, emails, push notifications
        and admin badges call get_status_display(), so this one override
        updates them all."""
        return pending_status_label(self.status, self.payment_method, self.delivery_method, self.shipping_method) \
            or _choice_label(self, 'status')

    def save(self, *args, **kwargs):
        """
        Automatic stock restoration on cancellation, and re-decrement if an
        order is un-cancelled. Fires no matter which path triggered the save
        — Django admin or the API's OrderStatusUpdateView — since both end
        up calling this same save() method. Stock decrement on order
        creation is handled separately in CheckoutView (this only reacts to
        a STATUS CHANGE on an existing order, never on initial creation).
        """
        restore_stock = False
        redecrement_stock = False
        _old_status = None

        if self.pk:
            old_status = Order.objects.filter(pk=self.pk).values_list('status', flat=True).first()
            _old_status = old_status
            if old_status is not None and old_status != self.status:
                if self.status == 'cancelled' and old_status != 'cancelled':
                    restore_stock = True
                elif old_status == 'cancelled' and self.status != 'cancelled':
                    redecrement_stock = True

        super().save(*args, **kwargs)

        # Bulk Bucks (2026-12-08): earned when the order is handed over (Deposited / Complete); taken back if it is
        # cancelled afterwards. Never allowed to break saving the order.
        if _old_status is not None and _old_status != self.status:
            try:
                from . import loyalty
                if self.status in loyalty.EARN_STATUSES and _old_status not in loyalty.EARN_STATUSES:
                    loyalty.award_for_order(self)
                elif self.status == 'cancelled':
                    loyalty.reverse_for_order(self)
            except Exception:
                import logging
                logging.getLogger(__name__).exception('Bulk Bucks hook failed for order %s', self.pk)

        if restore_stock:
            self._adjust_stock(direction=1)
            if self.coupon_code:
                from .coupons import release_coupon
                release_coupon(self)
        elif redecrement_stock:
            self._adjust_stock(direction=-1)

        # Store credit follows the same rule as stock: cancelling gives it
        # back to the customer; un-cancelling takes it again (as much as
        # they still have). store_credit_applied keeps the original figure
        # on a cancelled order as a record of what had been used.
        if (restore_stock or redecrement_stock) and self.store_credit_applied:
            from store_credit import services as credit
            if restore_stock:
                credit.set_order_credit(self, 0)
            else:
                used = credit.set_order_credit(self, self.store_credit_applied, cap_to_balance=True)
                if used != self.store_credit_applied:
                    Order.objects.filter(pk=self.pk).update(store_credit_applied=used)
                    self.store_credit_applied = used

    def _adjust_stock(self, direction):
        """direction=+1 restores stock (order cancelled), direction=-1
        re-reserves it (order un-cancelled back to an active status)."""
        for item in self.items.select_related('product').all():
            if item.product is None:
                continue
            item.product.stock = max(0, item.product.stock + (direction * item.quantity))
            item.product.save(update_fields=['stock'])


class OrderTracking(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="tracking")
    status = models.CharField(max_length=20, choices=Order.STATUS_CHOICES)
    note = models.TextField(blank=True)
    waybill_number = models.CharField(max_length=100, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="tracking_updates"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def get_status_display(self):
        o = self.order
        return pending_status_label(self.status, o.payment_method, o.delivery_method, o.shipping_method) \
            or _choice_label(self, 'status')

    def __str__(self):
        return f"Order #{self.order.id} -> {self.get_status_display()} @ {self.created_at:%Y-%m-%d %H:%M}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(PokemonProduct, on_delete=models.SET_NULL, null=True, blank=True)
    product_name = models.CharField(max_length=500, blank=True)  # snapshot at purchase
    product_sku = models.CharField(max_length=200, blank=True)   # snapshot at purchase
    quantity = models.PositiveIntegerField()
    price_at_purchase = models.DecimalField(max_digits=10, decimal_places=2)
    # What the units cost us (weighted average at the time of sale) -- see
    # products/costing.py. None = no costed stock existed. Profit = price - unit_cost.
    unit_cost = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True, editable=False)

    # Live Pull Sheet (2026-12-07): per-line pull state, ticked on screen instead of on paper.
    PULL_CHOICES = [("pending", "To pull"), ("pulled", "Pulled"), ("missing", "Missing"), ("refunded", "Refunded")]
    pull_status = models.CharField(max_length=10, choices=PULL_CHOICES, default="pending")
    pull_note = models.CharField(max_length=300, blank=True)
    pulled_qty = models.PositiveIntegerField(default=0)  # how many copies actually counted out
    was_on_sale = models.BooleanField(default=False)  # sale event price was charged (Bulk Bucks exclusion option)
    # Snapshot of the regular price + sale % at purchase, so invoices can say "was R4.30, -90%". Null = not on sale.
    regular_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    sale_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    refunded_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    def __str__(self):
        name = self.product_name or (self.product.name if self.product else "Deleted product")
        return f"{self.quantity}x {name}"

    @property
    def subtotal(self):
        return (self.price_at_purchase or 0) * self.quantity


# =============================================================================
# MANUAL INVOICE — standalone admin-only invoicing tool. No connection to
# Cart/Order. No longer EFT-only (see payment_received/payment_method).
# Supports an optional percentage discount applied to the item subtotal
# (before shipping). UNLIKE BuyOrder, items here DO decrement real website
# stock on creation and restore it on deletion -- see ManualInvoiceItem
# below for the actual logic.
# =============================================================================

class ManualInvoice(models.Model):
    invoice_number = models.CharField(max_length=20, unique=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="manual_invoices"
    )

    customer_name = models.CharField(max_length=255)
    customer_email = models.EmailField(blank=True)
    customer_phone = models.CharField(max_length=50, blank=True)

    # Link to an existing site account (2026-08-12) -- Michael: "wire in the
    # site users to the manual invoicing side, so i can add the user name to
    # the manual invoice, if i know they exist, new walk in customer will
    # just have name and email." Optional and separate from created_by
    # (which is always the STAFF member who rang it up) -- this is the
    # CUSTOMER the invoice is for, when they happen to have an account.
    # customer_name/customer_email/customer_phone stay as free-text fields
    # regardless (a real walk-in with no account still needs them), but the
    # POS screen auto-fills them from this user once picked, which is what
    # solves "not having email address to manual invoicing" -- the user's
    # account email gets used even if the customer doesn't rattle it off at
    # the till. on_delete=SET_NULL: deleting the account should never delete
    # invoice history.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="manual_invoices_as_customer",
        help_text="Link to this customer's site account, if they have one and you know it. Leave blank for a walk-in with no account."
    )

    # Fulfillment status (2026-08-12): Michael, "Manual Invoicing can we do
    # a status too? Created / Payment confirmed / Packed / Complete /
    # Cancelled" -- mirrors the real Order model's own status workflow, but
    # deliberately a much shorter list since Manual Invoice has no courier/
    # waybill tracking of its own (see delivery_note free-text field
    # instead). Defaults to 'created' since that's what pos_save_view
    # already means the moment an invoice exists.
    #
    # ORDER FIX 2026-08-12 (Michael: "most clients make payment when
    # collecting, so when order is marked 'Packed' the payment is
    # automatically tick as received, which is wrong!"): Packed now comes
    # BEFORE Payment Confirmed in the workflow -- packing an order for
    # collection doesn't mean it's been paid for yet. The values themselves
    # ('packed'/'payment_confirmed') are unchanged, only the ORDER staff
    # move through them and the save() auto-sync below.
    # 2026-09-04, Michael: "structure manual invoicing the same as normal
    # order -- give me the statuses so we can decide which to apply" --
    # added Awaiting EFT Payment / Order Printed / Ready for Collection to
    # mirror Order's own pipeline (courier-only steps like Courier Booking/
    # Courier Collected still don't apply -- Manual Invoice has no courier
    # leg of its own). 'packed' relabelled Packed -> Preparing to match
    # Order's own Packed -> Preparing rename, same underlying code value.
    STATUS_CHOICES = [
        ('created', 'Created'),
        ('pending_eft', 'Awaiting EFT Payment'),
        ('printed', 'Order Printed'),
        ('packed', 'Preparing'),
        ('ready', 'Ready for Collection'),
        ('payment_confirmed', 'Payment Confirmed'),
        ('complete', 'Complete'),
        ('cancelled', 'Cancelled'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='created')

    delivery_note = models.TextField(
        blank=True,
        help_text="Free-text delivery/collection info — address, Pudo locker, 'collection', etc."
    )
    internal_note = models.TextField(blank=True, help_text="Not shown on the invoice — your own notes only.")

    shipping_cost = models.DecimalField(max_digits=8, decimal_places=2, default=0)

    discount_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text="Percentage discount applied to the item subtotal (before shipping), e.g. 10 for 10%. Leave 0 for no discount."
    )

    # 'trade' added 2026-08-12 (Michael: "Add additional payment method to
    # all 'Trade/Credit'") -- covers card-value trades / store credit used
    # to settle an invoice instead of real money changing hands. Short code
    # ('trade' not 'trade_credit') to fit the existing max_length=10 without
    # a column-size migration.
    # 2026-09-04, Michael: reordered + relabelled to Cash / EFT / Card
    # (Payfast) / Trade-In -- "Card" here is the in-person Payfast card
    # machine, same processor as online checkout, hence the label.
    PAYMENT_METHOD_CHOICES = [
        ('cash', 'Cash'),
        ('eft', 'EFT'),
        ('card', 'Card (Payfast)'),
        ('trade', 'Trade-In'),
        # 2026-10-27: whole invoice settled from the customer's store credit.
        ('credit', 'Store Credit'),
    ]

    # Single yes/no plus a single method -- not independent tick boxes.
    # Nothing automated reads either of these; purely Michael's own record
    # of whether and how this invoice was paid.
    payment_received = models.BooleanField(
        default=False,
        help_text="Tick once you've personally verified payment came in."
    )
    payment_method = models.CharField(
        max_length=10, choices=PAYMENT_METHOD_CHOICES, blank=True,
        help_text="Which method was used, if payment has been received."
    )
    # Store credit (2026-10-27) used towards this invoice -- applied from the
    # POS screen for a linked customer account. Amount due = total - this.
    store_credit_applied = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text="Store credit used towards this invoice (set from the invoice screen)."
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.invoice_number or 'DRAFT'} - {self.customer_name}"

    @property
    def amount_due(self):
        due = self.total - (self.store_credit_applied or Decimal('0'))
        return max(due, Decimal('0.00'))

    def save(self, *args, **kwargs):
        if not self.invoice_number:
            last = ManualInvoice.objects.order_by('-id').first()
            next_num = (last.id + 1) if last else 1
            self.invoice_number = f"MINV-{next_num:05d}"

        # Status-change email (2026-08-12) -- Michael: "Do we have the same
        # emailing setup for manual invoicing status update?" We didn't;
        # this stashes whether status actually changed (same "fetch old
        # value before super().save()" trick _adjust_stock above uses) as a
        # plain, never-persisted attribute, so orders/signals.py's post_save
        # receiver -- the single place this email actually sends, covering
        # every path that can change status (this DRF view, Django admin's
        # normal edit form, anywhere else that ever calls .save()) -- can
        # tell a real transition apart from an unrelated field edit. Not set
        # on first creation (self.pk is None then, old_status stays None) --
        # a brand new invoice already gets its own, separate creation email
        # from pos_save_view, so this would otherwise double up.
        old_status = None
        if self.pk:
            old_status = ManualInvoice.objects.filter(pk=self.pk).values_list('status', flat=True).first()
        self._status_just_changed = old_status is not None and old_status != self.status

        # Keep payment_received in sync with status -- once status has moved
        # to "Payment Confirmed" or "Complete", the payment obviously came
        # in, regardless of which of the two fields staff actually clicked.
        # Never flips it back off automatically (e.g. Cancelled doesn't
        # un-confirm a payment that really happened).
        #
        # BUG FIX 2026-08-12 (Michael: "most clients make payment when
        # collecting, so when order is marked 'Packed' the payment is
        # automatically tick as received, which is wrong!"): 'packed' used
        # to be in this list too -- packing an order ready for collection
        # says nothing about whether it's been paid for, especially for
        # collection customers who pay when they arrive. Only actually
        # confirming payment (or completing the order) should auto-tick
        # this now.
        if self.status in ('payment_confirmed', 'complete'):
            self.payment_received = True
        super().save(*args, **kwargs)

        # Store credit: cancelling returns it, un-cancelling takes it again
        # (capped at what the customer still has). See Order.save().
        if self._status_just_changed and self.store_credit_applied and 'cancelled' in (old_status, self.status):
            from store_credit import services as credit
            if self.status == 'cancelled':
                credit.set_invoice_credit(self, 0)
            else:
                used = credit.set_invoice_credit(self, self.store_credit_applied, cap_to_balance=True)
                if used != self.store_credit_applied:
                    ManualInvoice.objects.filter(pk=self.pk).update(store_credit_applied=used)
                    self.store_credit_applied = used

    @property
    def subtotal(self):
        return sum((item.line_total for item in self.items.all()), Decimal('0.00'))

    @property
    def discount_amount(self):
        pct = self.discount_percent or Decimal('0')
        if not pct:
            return Decimal('0.00')
        return (self.subtotal * pct / Decimal('100')).quantize(Decimal('0.01'))

    @property
    def total(self):
        return self.subtotal - self.discount_amount + (self.shipping_cost or Decimal('0.00'))

    @property
    def item_count(self):
        return sum(item.quantity for item in self.items.all())


class ManualInvoiceItem(models.Model):
    invoice = models.ForeignKey(ManualInvoice, on_delete=models.CASCADE, related_name="items")

    # Link to a real catalog product to auto-pull its current price/details.
    # SET_NULL (never CASCADE) so deleting a product never deletes invoice
    # history. UNLIKE BuyOrderItem, this DOES adjust product.stock -- selling
    # via Manual Invoice pulls from real website stock, decremented here on
    # creation and restored via the post_delete signal below (which fires
    # even when the parent ManualInvoice is deleted and this item is
    # removed as part of that cascade -- Django sends post_delete signals
    # for every cascaded row, even though it skips calling each instance's
    # own .delete() method during a cascade).
    product = models.ForeignKey(
        PokemonProduct, on_delete=models.SET_NULL, null=True, blank=True,
        help_text="Link a real catalog product to auto-pull its current price. Leave blank for off-site stock."
    )

    # Snapshot fields. Auto-filled from `product` on save if left blank —
    # or type them in by hand for stock that isn't on the site at all.
    description = models.CharField(max_length=500, blank=True, help_text="Card/item name.")
    set_name = models.CharField(max_length=255, blank=True)
    card_number = models.CharField(max_length=20, blank=True)
    variant = models.CharField(max_length=10, blank=True)

    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Auto-filled from the linked product's current price on save. Editable at any time."
    )
    unit_cost = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True, editable=False)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        name = self.description or (self.product.name if self.product else "Item")
        return f"{self.quantity}x {name}"

    @property
    def line_total(self):
        return (self.unit_price or Decimal('0.00')) * self.quantity

    def save(self, *args, **kwargs):
        if self.product:
            if not self.description:
                self.description = self.product.name
            if not self.set_name and self.product.card_set:
                self.set_name = self.product.card_set.name
            if not self.card_number:
                self.card_number = self.product.card_number or ''
            if not self.variant:
                self.variant = self.product.variant_override or 'N'
            if self.unit_price is None:
                self.unit_price = self.product.price or Decimal('0.00')

        is_new = self.pk is None
        old_quantity = 0
        old_product_id = None
        old_unit_cost = None
        if not is_new:
            old = ManualInvoiceItem.objects.filter(pk=self.pk).values('quantity', 'product_id', 'unit_cost').first()
            if old:
                old_quantity = old['quantity']
                old_product_id = old['product_id']
                old_unit_cost = old['unit_cost']
                if self.unit_cost is None:
                    self.unit_cost = old_unit_cost
        else:
            old_unit_cost = None

        super().save(*args, **kwargs)

        from products.costing import consume_cost, restore_cost
        cost_now = self.unit_cost

        # Keep real website stock in sync with what's actually been sold.
        # Clamped at 0 (Greatest) so a typo'd quantity can never push stock
        # negative -- an oversell shows up as 0, not a negative number.
        # Cost tracking (products/costing.py) mirrors every stock movement.
        if is_new:
            if self.product_id:
                PokemonProduct.objects.filter(pk=self.product_id).update(
                    stock=Greatest(F('stock') - self.quantity, 0)
                )
                cost_now = consume_cost(self.product_id, self.quantity)
        elif old_product_id == self.product_id:
            delta = self.quantity - old_quantity
            if self.product_id and delta != 0:
                PokemonProduct.objects.filter(pk=self.product_id).update(
                    stock=Greatest(F('stock') - delta, 0)
                )
                if delta > 0:
                    got = consume_cost(self.product_id, delta)
                    if cost_now is None:
                        cost_now = got
                else:
                    restore_cost(self.product_id, -delta, cost_now)
        else:
            # The linked product itself was changed on an existing item --
            # give the old product its stock back, then decrement the new one.
            if old_product_id:
                PokemonProduct.objects.filter(pk=old_product_id).update(stock=F('stock') + old_quantity)
                restore_cost(old_product_id, old_quantity, old_unit_cost)
            cost_now = None
            if self.product_id:
                PokemonProduct.objects.filter(pk=self.product_id).update(
                    stock=Greatest(F('stock') - self.quantity, 0)
                )
                cost_now = consume_cost(self.product_id, self.quantity)
        if cost_now != self.unit_cost:
            self.unit_cost = cost_now
            ManualInvoiceItem.objects.filter(pk=self.pk).update(unit_cost=cost_now)


@receiver(post_delete, sender=ManualInvoiceItem)
def restore_stock_on_manual_invoice_item_delete(sender, instance, **kwargs):
    """Deleting a sold item (or the whole invoice it belongs to) puts the
    stock back. Fires on direct deletes AND on cascade deletes triggered by
    deleting the parent ManualInvoice."""
    if instance.product_id:
        PokemonProduct.objects.filter(pk=instance.product_id).update(stock=F('stock') + instance.quantity)
        from products.costing import restore_cost
        restore_cost(instance.product_id, instance.quantity, instance.unit_cost)


# =============================================================================
# BUY ORDER — the reverse of ManualInvoice: recording cards *bought from* a
# customer/seller rather than sold to one. Deliberately a separate model,
# not a repurposed ManualInvoice, since the two flows track opposite money
# movement and different fields (a seller, not a customer; a price paid,
# not charged). Like ManualInvoice, this has ZERO connection to
# PokemonProduct.stock, Cart, or Order -- buying a card here does not
# currently add it to website stock (a deliberate scope decision; can be
# revisited later).
# =============================================================================

class BuyOrder(models.Model):
    PAYMENT_METHOD_CHOICES = [
        ('eft', 'EFT'),
        ('cash', 'Cash'),
        ('card', 'Card'),
        # 2026-10-27: the whole payout went to the seller's store credit.
        ('credit', 'Store Credit'),
    ]

    buy_number = models.CharField(max_length=20, unique=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="buy_orders"
    )

    seller_name = models.CharField(max_length=255)
    seller_email = models.EmailField(blank=True)
    seller_phone = models.CharField(max_length=50, blank=True)

    # Visible to the seller -- shown on the printed/emailed receipt.
    # Deliberately separate from internal_note below, same split
    # ManualInvoice already uses (delivery_note visible / internal_note
    # hidden). Use this for anything the seller should actually see --
    # e.g. "thanks for bringing these in, let us know if you have more"
    # -- not for your own bookkeeping remarks.
    seller_note = models.TextField(
        blank=True,
        help_text="Shown to the seller on the printed/emailed receipt. For your own notes, use Internal Note instead."
    )

    internal_note = models.TextField(blank=True, help_text="Your own notes only -- not shown to the seller.")

    payment_made = models.BooleanField(
        default=False,
        help_text="Tick once you've personally paid the seller."
    )
    payment_method = models.CharField(
        max_length=10, choices=PAYMENT_METHOD_CHOICES, blank=True,
        help_text="Which method was used, if payment has been made."
    )

    # --- Buying invoices on the staff dashboard (2026-10-13) --------------
    # Michael: "create a buying invoice from customer, which can add the stock
    # to the site once i complete the invoice." Draft -> Paid -> Complete
    # (Complete adds each catalogue line's quantity to LIVE website stock, once).
    #
    # stock_mode keeps the two worlds apart: 'pos' = the legacy standalone-POS
    # buy orders (items bump pos_stock the moment they're saved, no status flow;
    # all pre-existing rows are migrated to pos/complete). 'site' = invoices
    # built on the staff page: items touch NOTHING until complete().
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('paid', 'Paid'),
        ('complete', 'Complete'),
        ('cancelled', 'Cancelled'),
    ]
    STOCK_MODE_CHOICES = [
        ('pos', 'POS (unsorted pos_stock)'),
        ('site', 'Live website stock on completion'),
    ]
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='draft')
    stock_mode = models.CharField(max_length=4, choices=STOCK_MODE_CHOICES, default='site')
    # 2026-10-28 (Michael): a quick "Bulk Buy-in" -- register how many Commons / Holos /
    # Reverse Holos were bought and what was paid (e.g. paid out as store credit), and
    # sort the exact cards into stock LATER. A bulk invoice adds no stock when paid;
    # stock + real cost are added per batch of sorted cards (BulkSortEntry).
    KIND_CHOICES = [
        ('standard', 'Standard buying invoice'),
        ('bulk', 'Bulk buy-in (sorted later)'),
    ]
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default='standard')
    stock_applied = models.BooleanField(
        default=False, editable=False,
        help_text="True once completing this invoice has added its stock (guards against double-adding)."
    )
    completed_at = models.DateTimeField(null=True, blank=True, editable=False)
    # Physical storage box for the cards bought on this invoice (2026-10-15,
    # Michael: "Add a Box # automatically to each invoice so we can track where
    # the stock is put"). Auto-numbered on creation of site invoices; staff can
    # overwrite it (e.g. to put a small buy into an existing box).
    box_number = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Storage box the stock from this invoice is put in. Auto-assigned; can be changed."
    )
    # What was ACTUALLY paid to the seller in total (2026-10-16, Michael: "BUY-
    # 00003 I only paid R3400, not the invoice total"). Blank = the invoice
    # total. Each line's real cost is its price scaled by amount_paid / total
    # (pro-rata, i.e. a % of the bundle).
    amount_paid = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="What was actually paid to the seller in total (blank = the invoice total). Line costs are scaled pro-rata to this."
    )
    cost_applied = models.BooleanField(default=False, editable=False)
    # "Premium accepted" (2026-10-17): paid above the invoice on purpose (e.g. to
    # secure stock from a regular supplier). Only changes how the Cost panel
    # reports it -- neutral note instead of red "overpaid" flags. No effect on cost maths.
    # Store credit payout (2026-10-27, Michael: "using the Buy-in to select
    # input to 'Store Credit'"). How much of what the seller is owed goes to
    # their site account as store credit instead of cash/EFT/card. 0 = none,
    # the full amount = all credit. Issued when the invoice is marked Paid,
    # reversed on Back to draft / Cancel (store_credit.services). No bonus:
    # R1 owed = R1 credit.
    store_credit_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Part of the payout given as store credit (needs a linked site account).',
    )
    premium_accepted = models.BooleanField(
        default=False,
        help_text='Paid above the invoice on purpose (e.g. to secure stock). Only changes how the Cost panel reports it.',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="buy_orders_as_seller",
        help_text="Linked site account of the seller, if they have one."
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.buy_number or 'DRAFT'} - {self.seller_name}"

    @property
    def amount_owed(self):
        """What the seller is paid in total (actual amount if entered)."""
        return self.amount_paid if self.amount_paid is not None else self.total

    @property
    def cash_portion(self):
        """Part of the payout paid by cash/EFT/card (owed minus store credit)."""
        return max(Decimal(self.amount_owed) - (self.store_credit_amount or Decimal('0')), Decimal('0.00'))

    @property
    def allocation_factor(self):
        """actual paid / invoice total (1 when no actual amount was entered)."""
        total = self.total
        if self.amount_paid is None or not total:
            return Decimal('1')
        return Decimal(self.amount_paid) / Decimal(total)

    def effective_unit_cost(self, item):
        """Real cost of one unit of `item`: its price scaled to the actual paid."""
        return (Decimal(item.unit_price or 0) * self.allocation_factor).quantize(Decimal('0.0001'))

    def reapply_costs(self):
        """The actual amount paid changed after cost was recorded: shift each
        costed line's total by the difference (unit counts stay as they were)."""
        from products.costing import adjust_cost_total
        for item in self.items.all():
            if not item.cost_units_applied or item.cost_unit_applied is None:
                continue
            new_unit = self.effective_unit_cost(item)
            diff = (new_unit - item.cost_unit_applied) * item.cost_units_applied
            adjust_cost_total(item.stock_product_id or item.product_id, diff)
            BuyOrderItem.objects.filter(pk=item.pk).update(cost_unit_applied=new_unit)
        # Bulk buy-in: cards already sorted into stock get re-priced the same way.
        for entry in BulkSortEntry.objects.filter(item__buy_order=self).select_related('item'):
            new_unit = self.effective_unit_cost(entry.item)
            diff = (new_unit - entry.unit_cost) * entry.quantity
            adjust_cost_total(entry.stock_product_id, diff)
            BulkSortEntry.objects.filter(pk=entry.pk).update(unit_cost=new_unit)

    def apply_cost_retroactively(self):
        """For invoices completed BEFORE cost tracking existed: record their cost
        against the stock still on hand (capped at the units not yet costed),
        so older buys can be traced too. Returns the number of units costed."""
        from django.db import transaction
        from products.costing import add_cost
        done = 0
        with transaction.atomic():
            locked = BuyOrder.objects.select_for_update().get(pk=self.pk)
            if locked.status != 'complete' or locked.cost_applied:
                raise ValueError('Cost can only be recorded once, on a completed invoice.')
            for item in locked.items.select_related('product'):
                if not item.product_id:
                    continue
                prod = item.product
                if item.condition and item.condition != 'NM' and prod.condition == 'NM':
                    prod = _find_played_copy(prod, item.condition)
                    if prod is None:
                        continue
                prod = PokemonProduct.objects.get(pk=prod.pk)
                room = max(prod.stock - prod.cost_units, 0)
                units = min(item.quantity, room)
                if units <= 0:
                    continue
                unit = locked.effective_unit_cost(item)
                add_cost(prod.pk, units, unit)
                BuyOrderItem.objects.filter(pk=item.pk).update(
                    cost_unit_applied=unit, cost_units_applied=units, stock_product=prod)
                done += units
            locked.cost_applied = True
            locked.save(update_fields=['cost_applied', 'updated_at'])
        return done

    def complete(self, completed_by=None):
        """Add this invoice's catalogue lines to live website stock and lock it.
        Returns (units_added, units_not_added_off_catalogue). Raises ValueError
        with a user-facing message when it can't be completed. Atomic and
        guarded by stock_applied so a double click / retry can never add twice."""
        from django.db import transaction
        from django.utils import timezone
        from products.models import log_stock_movement
        from products.costing import add_cost

        with transaction.atomic():
            locked = BuyOrder.objects.select_for_update().get(pk=self.pk)
            if locked.stock_applied or locked.status == 'complete':
                raise ValueError('This buying invoice is already complete.')
            if locked.status == 'cancelled':
                raise ValueError('A cancelled buying invoice cannot be completed.')
            if locked.stock_mode != 'site':
                raise ValueError('This is a legacy POS buy order -- it has no completion step.')
            if locked.status != 'paid':
                raise ValueError('Mark the invoice as paid before completing it.')
            items = list(locked.items.all())
            if not items:
                raise ValueError('The invoice has no lines.')

            added = skipped = 0
            for item in items:
                if item.bundle_type:
                    continue  # unsorted bulk bundle: recorded on the invoice, adds no stock yet
                if item.accessory_id and not item.product_id:
                    added += self._complete_accessory_line(locked, item)
                    continue
                if not item.product_id:
                    skipped += item.quantity
                    continue
                prod = PokemonProduct.objects.select_for_update().filter(pk=item.product_id).first()
                if prod is None:
                    skipped += item.quantity
                    continue
                # Non-NM lines add to (or create) the played copy of the card.
                if item.condition and item.condition != 'NM' and prod.condition == 'NM':
                    prod = _played_copy_for(prod, item.condition, item.sell_price)
                old = prod.stock
                new = old + item.quantity
                fields = {'stock': new}
                if item.sell_price is not None and item.sell_price > 0:
                    # Selling price: list at it now; with a % saved, the nightly sync
                    # keeps re-deriving it from live TCG x rate (fluid pricing).
                    fields['price'] = max(item.sell_price, PokemonProduct.MINIMUM_PRICE)
                    if item.sell_pct is not None and item.sell_pct > 0:
                        fields['sell_pct'] = item.sell_pct
                        fields['price_locked'] = False
                    else:
                        fields['price_locked'] = True  # fixed R price (no % available)
                if item.no_store_credit:
                    fields['no_store_credit'] = True   # never switched OFF by a buy-in; clear it by hand in admin
                PokemonProduct.objects.filter(pk=prod.pk).update(**fields)
                log_stock_movement(prod.pk, old, new, source='buyin', user=completed_by)
                added += item.quantity
                # Cost tracking: what this unit really cost (pro-rata to the actual paid).
                unit_cost = locked.effective_unit_cost(item)
                add_cost(prod.pk, item.quantity, unit_cost)
                BuyOrderItem.objects.filter(pk=item.pk).update(
                    cost_unit_applied=unit_cost, cost_units_applied=item.quantity, stock_product=prod)

            locked.status = 'complete'
            locked.stock_applied = True
            locked.cost_applied = True
            locked.completed_at = timezone.now()
            locked.save(update_fields=['status', 'stock_applied', 'cost_applied', 'completed_at', 'updated_at'])
            return added, skipped

    @staticmethod
    def _complete_accessory_line(locked, item):
        """Add an accessory/sealed line to live Accessory.stock (called inside
        complete()'s transaction). A sell price on the line becomes the site
        price and is locked so the TCGCSV accessory sync keeps it. The real
        unit cost is recorded on the line (accessories have no running
        average-cost ledger like cards). Returns units added (0 if the
        accessory was deleted meanwhile)."""
        from accessories.models import Accessory
        acc = Accessory.objects.select_for_update().filter(pk=item.accessory_id).first()
        if acc is None:
            return 0
        # Bought-in stock is meant to be sold -- make sure it's listed.
        fields = {'stock': F('stock') + item.quantity, 'is_active': True}
        if item.sell_price is not None and item.sell_price > 0:
            fields['price'] = item.sell_price
            fields['price_locked'] = True
        Accessory.objects.filter(pk=acc.pk).update(**fields)
        # Same stock + price onto the product row the Pile sells (accessories/cart_link.py).
        from accessories.cart_link import push_to_product
        acc.refresh_from_db()
        push_to_product(acc, stock_delta=item.quantity)
        unit_cost = locked.effective_unit_cost(item)
        BuyOrderItem.objects.filter(pk=item.pk).update(
            cost_unit_applied=unit_cost, cost_units_applied=item.quantity)
        return item.quantity

    def save(self, *args, **kwargs):
        if self.box_number is None and self.stock_mode == 'site':
            from django.db.models import Max
            self.box_number = (BuyOrder.objects.aggregate(m=Max('box_number'))['m'] or 0) + 1
        if not self.buy_number:
            last = BuyOrder.objects.order_by('-id').first()
            next_num = (last.id + 1) if last else 1
            prefix = 'BULK' if self.kind == 'bulk' else 'BUY'
            self.buy_number = f"{prefix}-{next_num:05d}"
        super().save(*args, **kwargs)

    @property
    def total(self):
        return sum((item.line_total for item in self.items.all()), Decimal('0.00'))

    @property
    def item_count(self):
        return sum(item.quantity for item in self.items.all())


def _buy_order_stock_mode(buy_order_id):
    """'pos' (legacy, pos_stock tracking) or 'site'. Unknown parent -> 'pos'
    (safe default: keeps the pre-existing behaviour)."""
    return BuyOrder.objects.filter(pk=buy_order_id).values_list('stock_mode', flat=True).first() or 'pos'


def _find_played_copy(nm, condition):
    """Existing played copy of NM product `nm` (never creates one)."""
    q = PokemonProduct.objects.filter(condition=condition, variant_override=nm.variant_override)
    if nm.tcgcsv_product_id:
        q = q.filter(tcgcsv_product_id=nm.tcgcsv_product_id)
    else:
        q = q.filter(card_set=nm.card_set, card_number=nm.card_number, name=nm.name)
    return q.exclude(pk=nm.pk).first()


def _played_copy_for(nm, condition, sell_price=None):
    """Return the played-condition copy of NM product `nm` (creating it when
    missing, same field set as products.views.stock_add_played). New copies are
    priced at the sell price, else NM price x the condition multiplier."""
    q = PokemonProduct.objects.filter(condition=condition, variant_override=nm.variant_override)
    if nm.tcgcsv_product_id:
        q = q.filter(tcgcsv_product_id=nm.tcgcsv_product_id)
    else:
        q = q.filter(card_set=nm.card_set, card_number=nm.card_number, name=nm.name)
    existing = q.exclude(pk=nm.pk).first()
    if existing:
        return existing
    mult = Decimal(str(PokemonProduct.CONDITION_MULTIPLIERS.get(condition, 1.0)))
    price = sell_price if sell_price and sell_price > 0 else (nm.price * mult).quantize(Decimal('0.10'))
    played = PokemonProduct(
        name=nm.name, name_japanese=nm.name_japanese, card_set=nm.card_set, category=nm.category,
        rarity=nm.rarity, condition=condition, variant_override=nm.variant_override,
        variant_sort=nm.variant_sort, card_number=nm.card_number, number=nm.number,
        pokedex_number=nm.pokedex_number, supertype=nm.supertype, card_subtypes=nm.card_subtypes,
        image_url=nm.image_url, image_small_url=nm.image_small_url,
        tcgcsv_product_id=nm.tcgcsv_product_id, price=max(price, PokemonProduct.MINIMUM_PRICE), stock=0,
        is_active=True, legal_standard=nm.legal_standard, legal_expanded=nm.legal_expanded,
        legal_unlimited=nm.legal_unlimited,
    )
    played.save()
    if nm.pokemon_types.exists():
        played.pokemon_types.set(nm.pokemon_types.all())
    return played


class BuyOrderItem(models.Model):
    buy_order = models.ForeignKey(BuyOrder, on_delete=models.CASCADE, related_name="items")

    # SET_NULL, same reasoning as ManualInvoiceItem -- deleting a catalog
    # product should never delete purchase history. Increments
    # product.pos_stock (a separate counter from the real, live website
    # `stock` field) on creation, and restores it via the post_delete
    # signal below -- deliberately never touches the real `stock` field
    # that drives what's purchasable on the website. See PokemonProduct's
    # pos_stock field docstring for the full reasoning.
    product = models.ForeignKey(
        PokemonProduct, on_delete=models.SET_NULL, null=True, blank=True,
        help_text="Link a real catalog product if it matches one. Leave blank for anything off-catalog."
    )
    # 2026-10-26: accessories & sealed product on buying invoices (Michael:
    # "Can we add a Buy-in sheet for Accessories? Also ... other products
    # too"). Same hold-then-confirm flow as cards: nothing happens to stock
    # until BuyOrder.complete() adds the quantity to Accessory.stock. A line
    # links EITHER a card (product) OR an accessory, never both.
    accessory = models.ForeignKey(
        "accessories.Accessory", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="buy_items",
        help_text="Accessory / sealed product this line is for (instead of a card).",
    )

    description = models.CharField(max_length=500, blank=True)
    set_name = models.CharField(max_length=255, blank=True)
    card_number = models.CharField(max_length=20, blank=True)
    variant = models.CharField(max_length=10, blank=True)

    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal('0.00'),
        help_text="What you actually paid per card/item."
    )
    CONDITION_CHOICES = [
        ('NM', 'Near Mint'), ('LP', 'Lightly Played'), ('MP', 'Moderately Played'),
        ('HP', 'Heavily Played'), ('DMG', 'Damaged'),
    ]
    condition = models.CharField(
        max_length=3, choices=CONDITION_CHOICES, default='NM',
        help_text="Condition of the cards bought. Non-NM stock goes to the played copy of the card."
    )
    # Michael, 2026-11-22: tick on a Buy-in line = this card can never be paid for with store credit. Applied to the
    # card (PokemonProduct.no_store_credit) when the invoice is completed.
    no_store_credit = models.BooleanField(
        default=False,
        help_text="Mark the card 'no store credit' on the site when this invoice completes (high-value card)."
    )
    # 2026-10-28 (Michael): "Bulk Bundle buy-in -- only Common / Holo / Reverse Holo ... I am
    # getting big bundles, not going to break all of them up straight away, but need to
    # show bundle purchased." A line with bundle_type set is an unsorted bulk bundle:
    # it counts toward the invoice total / cost, but adds NO stock on Complete (the
    # cards are added later, once sorted). Blank = a normal line.
    # 2026-11-14 (Michael): Energies (common + holo, per era) and Deck Exclusives (common,
    # holo, Cosmos holo) added as bundle types.
    BUNDLE_TYPE_CHOICES = [
        ('common', 'Commons'),
        ('holo', 'Holos'),
        ('reverse', 'Reverse Holos'),
        ('cosmos', 'Cosmos Holo'),
        ('energy', 'Energy - Common'),
        ('energy_holo', 'Energy - Holo'),
        ('deck', 'Deck Exclusive - Common'),
        ('deck_holo', 'Deck Exclusive - Holo'),
        ('deck_cosmos', 'Deck Exclusive - Cosmos Holo'),
    ]
    bundle_type = models.CharField(
        max_length=20, choices=BUNDLE_TYPE_CHOICES, blank=True, default='',
        help_text="Set for an unsorted bulk bundle line (adds no stock until it is sorted).",
    )
    sell_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Optional: price to sell at on the site. Set (and locked) when the invoice is completed."
    )
    tcg_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Site/TCG price of the card when this line was saved (snapshot, for the buy-in rate shown on the client receipt)."
    )
    sell_pct = models.DecimalField(
        max_digits=7, decimal_places=2, null=True, blank=True,
        help_text="Selling price as a % of the (condition-adjusted) TCG price. Saved on the product so the nightly sync keeps it fluid."
    )
    # Filled when the invoice is completed (cost tracking): the real unit cost
    # recorded, how many units it was recorded for, and which product row got
    # the stock (the played copy for non-NM lines).
    cost_unit_applied = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True, editable=False)
    cost_units_applied = models.PositiveIntegerField(default=0, editable=False)
    stock_product = models.ForeignKey(
        PokemonProduct, on_delete=models.SET_NULL, null=True, blank=True, editable=False, related_name="+",
        help_text="The product row that actually received the stock (the played copy for non-NM lines)."
    )

    class Meta:
        ordering = ["id"]

    def __str__(self):
        name = self.description or (self.product.name if self.product else "Item")
        return f"{self.quantity}x {name}"

    @property
    def line_total(self):
        return (self.unit_price or Decimal('0.00')) * self.quantity

    @property
    def sorted_qty(self):
        """Bulk bundle line: how many of its cards have been sorted into stock so far."""
        return sum(s.quantity for s in self.sorts.all())

    @property
    def remaining_qty(self):
        return max(self.quantity - self.sorted_qty, 0)

    def save(self, *args, **kwargs):
        if self.accessory_id and not self.product_id:
            if not self.description:
                self.description = self.accessory.name
            if not self.set_name:
                self.set_name = self.accessory.get_category_display()
        if self.product:
            if not self.description:
                self.description = self.product.name
            if not self.set_name and self.product.card_set:
                self.set_name = self.product.card_set.name
            if not self.card_number:
                self.card_number = self.product.card_number or ''
            if not self.variant:
                self.variant = self.product.variant_override or 'N'

        is_new = self.pk is None
        old_quantity = 0
        old_product_id = None
        if not is_new:
            old = BuyOrderItem.objects.filter(pk=self.pk).values('quantity', 'product_id').first()
            if old:
                old_quantity = old['quantity']
                old_product_id = old['product_id']

        super().save(*args, **kwargs)

        # Site-built buying invoices (stock_mode='site') never touch pos_stock;
        # their stock is added to live stock once, by BuyOrder.complete().
        if _buy_order_stock_mode(self.buy_order_id) != 'pos':
            return

        # Track physical stock bought at the counter separately from real
        # website stock -- see pos_stock field docstring on PokemonProduct.
        if is_new:
            if self.product_id:
                PokemonProduct.objects.filter(pk=self.product_id).update(
                    pos_stock=F('pos_stock') + self.quantity
                )
        elif old_product_id == self.product_id:
            delta = self.quantity - old_quantity
            if self.product_id and delta != 0:
                PokemonProduct.objects.filter(pk=self.product_id).update(
                    pos_stock=Greatest(F('pos_stock') + delta, 0)
                )
        else:
            if old_product_id:
                PokemonProduct.objects.filter(pk=old_product_id).update(
                    pos_stock=Greatest(F('pos_stock') - old_quantity, 0)
                )
            if self.product_id:
                PokemonProduct.objects.filter(pk=self.product_id).update(
                    pos_stock=F('pos_stock') + self.quantity
                )


class BulkSortEntry(models.Model):
    """One batch line of cards sorted OUT of a bulk bundle INTO live stock (2026-10-28).
    The stock was added, and its real cost recorded (the bundle's price per card, scaled to
    what was actually paid), at the moment this row was created."""
    item = models.ForeignKey(BuyOrderItem, on_delete=models.CASCADE, related_name='sorts')
    product = models.ForeignKey(PokemonProduct, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    stock_product = models.ForeignKey(
        PokemonProduct, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text='The product row that received the stock (the played copy for non-NM cards).',
    )
    quantity = models.PositiveIntegerField()
    condition = models.CharField(max_length=3, default='NM')
    unit_cost = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('0'))
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.quantity}x {self.product} from {self.item}"


@receiver(post_delete, sender=BuyOrderItem)
def restore_pos_stock_on_buy_order_item_delete(sender, instance, **kwargs):
    """Deleting a bought item (or the whole buy order) takes it back out of
    pos_stock. Fires on direct deletes AND on cascade deletes triggered by
    deleting the parent BuyOrder. Clamped at 0 so this can never go negative."""
    if instance.product_id and _buy_order_stock_mode(instance.buy_order_id) == 'pos':
        PokemonProduct.objects.filter(pk=instance.product_id).update(
            pos_stock=Greatest(F('pos_stock') - instance.quantity, 0)
        )


# Store credit safety nets (2026-10-27): deleting a document must not leave
# its credit stranded. A deleted order / manual invoice gives the credit it
# used back to the customer; a deleted buying invoice takes back the credit
# it issued if the customer still has it (otherwise the credit stays with
# them and the ledger row simply loses its link).
@receiver(pre_delete, sender=Order)
def _refund_credit_on_order_delete(sender, instance, **kwargs):
    from store_credit import services as credit
    if credit.linked_total(order=instance):
        credit.set_order_credit(instance, 0)


@receiver(pre_delete, sender=ManualInvoice)
def _refund_credit_on_invoice_delete(sender, instance, **kwargs):
    from store_credit import services as credit
    if credit.linked_total(manual_invoice=instance):
        credit.set_invoice_credit(instance, 0)


@receiver(pre_delete, sender=BuyOrder)
def _reverse_credit_on_buy_order_delete(sender, instance, **kwargs):
    from store_credit import services as credit
    if credit.linked_total(buy_order=instance):
        try:
            credit.set_buyin_credit(instance, 0)
        except credit.StoreCreditError:
            import logging
            logging.getLogger(__name__).warning(
                'BuyOrder %s deleted but its store credit was already spent -- left with the customer.',
                instance.buy_number)


class PrepTimeEstimate(models.Model):
    """Single row: the order preparation time shown on the landing and
    checkout pages (2026-10-30). Numbers are filled by orders/prep_time.py
    (daily cron `update_prep_time`); the override fields are for Michael to
    set by hand in admin on event weekends / when away, and win while set."""
    low_days = models.PositiveSmallIntegerField(default=2)
    high_days = models.PositiveSmallIntegerField(default=4)
    median_days = models.FloatField(null=True, blank=True)
    p80_days = models.FloatField(null=True, blank=True)
    sample_size = models.PositiveIntegerField(default=0)
    open_orders = models.PositiveIntegerField(default=0)
    oldest_open_days = models.FloatField(default=0)
    source = models.CharField(max_length=20, default='default', editable=False)
    computed_at = models.DateTimeField(null=True, blank=True, editable=False)

    override_low_days = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text="Set both override days to replace the calculated range (e.g. event weekend).")
    override_high_days = models.PositiveSmallIntegerField(null=True, blank=True)
    override_message = models.CharField(
        max_length=200, blank=True,
        help_text="Optional note shown with the time, e.g. 'At Collect-a-Con this weekend - orders resume Monday.'")
    override_until = models.DateField(
        null=True, blank=True,
        help_text="Override (days and message) switches itself off after this date. Leave blank to keep it on.")

    class Meta:
        verbose_name = "Order preparation time"
        verbose_name_plural = "Order preparation time"

    def __str__(self):
        lo, hi = self.display_range()
        return f"Order prep time: {lo}-{hi} days"

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def override_active(self):
        from django.utils import timezone
        if self.override_until and timezone.localdate() > self.override_until:
            return False
        return bool(self.override_message) or (
            self.override_low_days is not None and self.override_high_days is not None)

    def display_range(self):
        if self.override_active() and self.override_low_days is not None and self.override_high_days is not None:
            return self.override_low_days, max(self.override_low_days, self.override_high_days)
        return self.low_days, self.high_days



class CalendarEvent(models.Model):
    """Days Michael is away / at an event / hosting at Gengar Games
    (2026-10-30). Shown on the public calendar page, and days with
    blocks_collection ticked can't be picked as a collection date."""
    KIND_CHOICES = [
        ("event", "Event (away)"),
        ("gengar", "Gengar Games"),
        ("closed", "Closed / unavailable"),
    ]
    title = models.CharField(max_length=120, help_text="e.g. Collect-a-Con, League Challenge")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default="event")
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True, help_text="Leave blank for a one-day event.")
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    venue = models.CharField(max_length=200, blank=True, help_text="e.g. Gengar Games, Benoni")
    details = models.TextField(blank=True, help_text="Shown on the public calendar.")
    blocks_collection = models.BooleanField(default=True,
        help_text="No collections from home on these days.")
    public = models.BooleanField(default=True, help_text="Show on the website calendar.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["start_date", "start_time"]
        verbose_name = "Calendar event"

    def __str__(self):
        end = f" – {self.end_date:%d %b}" if self.end_date and self.end_date != self.start_date else ""
        return f"{self.title} ({self.start_date:%d %b %Y}{end})"


class WeightCalibration(models.Model):
    """Average weight of one card, per era (or per specific set) and card type -- used by the Bulk Buy-in
    weight counter to turn a pile's weight into a card count (2026-11-05, Michael: weigh by era/set and type
    because print runs differ). A set-specific row beats the era row."""
    SCOPE_CHOICES = [('era', 'Era'), ('set', 'Specific set')]
    TYPE_CHOICES = [
        ('common', 'Commons'), ('uncommon', 'Uncommons'), ('holo', 'Holos'),
        ('reverse', 'Reverse Holos'), ('cosmos', 'Cosmos Holo'), ('energy', 'Energy - Common'), ('energy_holo', 'Energy - Holo'),
        ('deck', 'Deck Exclusive - Common'), ('deck_holo', 'Deck Exclusive - Holo'),
        ('deck_cosmos', 'Deck Exclusive - Cosmos Holo'),
    ]
    scope = models.CharField(max_length=3, choices=SCOPE_CHOICES)
    scope_key = models.CharField(max_length=20, help_text="Era code (SV, SWSH...) or set code")
    card_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    grams_per_card = models.DecimalField(max_digits=7, decimal_places=4)
    sample_cards = models.PositiveIntegerField(default=0, help_text="Hand-counted cards behind this average")
    sample_grams = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['scope', 'scope_key', 'card_type'], name='unique_weight_calibration')]
        ordering = ['scope', 'scope_key', 'card_type']

    def __str__(self):
        return f"{self.scope_key} {self.card_type}: {self.grams_per_card} g"


class TradeDayItem(models.Model):
    """A card taken off the site to carry to a trade day (Michael, 2026-12-03). While status is 'out' its stock is
    HELD (taken off the site, so nobody can buy it online). Resolving it:
      sold_cash / sold_eft -> held stock is put back, then a completed Manual Invoice sells it (which takes the stock
                              and cost the normal way, so totals and sales history stay right);
      traded               -> the card is gone (stock stays off); you load what you got via normal buying/stock entry;
      returned             -> held stock goes back on the site."""
    STATUS_CHOICES = [
        ('out', 'In the bag'),
        ('sold_cash', 'Sold - Cash'),
        ('sold_eft', 'Sold - EFT'),
        ('traded', 'Traded'),
        ('returned', 'Returned to site'),
    ]
    product = models.ForeignKey(PokemonProduct, on_delete=models.SET_NULL, null=True, blank=True, related_name='trade_day_items')
    name = models.CharField(max_length=500)
    set_name = models.CharField(max_length=255, blank=True)
    card_number = models.CharField(max_length=20, blank=True)
    variant = models.CharField(max_length=10, blank=True)
    condition = models.CharField(max_length=10, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='out', db_index=True)
    note = models.CharField(max_length=300, blank=True, help_text="e.g. what you got in a trade")
    invoice = models.ForeignKey(ManualInvoice, on_delete=models.SET_NULL, null=True, blank=True, related_name='trade_day_items')
    stock_held = models.BooleanField(default=True, help_text="True while this card's stock is held off the site.")
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['-created_at', '-id']

    @property
    def code(self):
        return f"TD-{self.pk:04d}"

    def __str__(self):
        return f"{self.code} {self.quantity}x {self.name} [{self.status}]"



# =============================================================================
# COUPONS (2026-12-07) -- % off / R off / single-use prize codes. See orders/coupons.py.
# Best single discount wins against the community discount (never stacked).
# =============================================================================
class Coupon(models.Model):
    KIND_CHOICES = [("percent", "% off the order"), ("amount", "R amount off the order")]

    code = models.CharField(max_length=40, unique=True)
    description = models.CharField(max_length=200, blank=True, help_text="Internal: who/what this is for (prize, thank-you...).")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default="percent")
    value = models.DecimalField(max_digits=10, decimal_places=2, help_text="Percent (e.g. 10) or Rand amount.")
    min_spend = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Minimum card subtotal.")
    max_uses = models.PositiveIntegerField(null=True, blank=True, help_text="Total uses allowed (1 = single-use prize). Blank = unlimited.")
    per_customer = models.PositiveIntegerField(default=1, help_text="Uses allowed per customer.")
    uses_count = models.PositiveIntegerField(default=0)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="coupons", help_text="If set, only this customer can use it.")
    starts_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.code} ({'%s%%' % self.value if self.kind == 'percent' else 'R%s' % self.value})"


class CouponRedemption(models.Model):
    coupon = models.ForeignKey(Coupon, on_delete=models.CASCADE, related_name="redemptions")
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="coupon_redemptions")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    created_at = models.DateTimeField(auto_now_add=True)


# =============================================================================
# SALE EVENTS (2026-12-07) -- % off the whole site, chosen sets, or chosen cards, between two dates.
# The sale price is worked out live (orders/sales.py); product.price itself is never changed.
# =============================================================================
class SaleEvent(models.Model):
    SCOPE_CHOICES = [("site", "Whole site"), ("sets", "Chosen sets"), ("cards", "Chosen cards / products")]

    name = models.CharField(max_length=120)
    percent = models.DecimalField(max_digits=5, decimal_places=2, help_text="Percent off, e.g. 10.")
    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES, default="site")
    card_sets = models.ManyToManyField("products.CardSet", blank=True, related_name="+")
    products = models.ManyToManyField(PokemonProduct, blank=True, related_name="+")
    include_sealed = models.BooleanField(default=True, help_text="Whole-site / set sales also cover sealed products.")
    include_accessories = models.BooleanField(default=True, help_text="Whole-site / set sales also cover accessories.")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    active = models.BooleanField(default=True)
    banner = models.CharField(max_length=200, blank=True, help_text="Short line for the site banner.")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-starts_at"]

    def __str__(self):
        return f"{self.name} ({self.percent}% off, {self.get_scope_display()})"


from django.db.models.signals import post_save, m2m_changed  # noqa: E402


@receiver(post_save, sender=SaleEvent)
@receiver(post_delete, sender=SaleEvent)
def _sale_changed(sender, **kwargs):
    from .sales import clear_cache
    clear_cache()


@receiver(m2m_changed, sender=SaleEvent.card_sets.through)
@receiver(m2m_changed, sender=SaleEvent.products.through)
def _sale_m2m_changed(sender, **kwargs):
    from .sales import clear_cache
    clear_cache()


# =============================================================================
# BULK BUCKS (2026-12-08) -- loyalty points. Earned on handed-over orders, redeemed as store credit.
# =============================================================================
class LoyaltySettings(models.Model):
    """Single row (pk=1). Edited from Staff -> Bulk Bucks."""
    enabled = models.BooleanField(default=True)
    rand_per_buck = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("10.00"), help_text="Spend this many Rand to earn 1 Buck.")
    redeem_bucks = models.PositiveIntegerField(default=100, help_text="Bucks needed per redemption step.")
    redeem_credit = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("10.00"), help_text="Store credit given per step.")
    expiry_months = models.PositiveIntegerField(default=12, help_text="Months until earned Bucks expire (0 = never).")
    # Exclusions -- built in but all OFF for now (Michael, 2026-12-08).
    exclude_sale_items = models.BooleanField(default=False)
    exclude_credit_portion = models.BooleanField(default=False)
    exclude_no_credit_cards = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class LoyaltyTransaction(models.Model):
    KIND_CHOICES = [("earn", "Earned"), ("redeem", "Redeemed"), ("expire", "Expired"), ("reversal", "Order cancelled"), ("adjust", "Adjustment")]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="loyalty_transactions")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    points = models.IntegerField(help_text="+ earned / - spent.")
    remaining = models.PositiveIntegerField(default=0, help_text="Earned/adjusted rows: Bucks still unspent (FIFO).")
    expires_at = models.DateTimeField(null=True, blank=True)
    order = models.ForeignKey(Order, null=True, blank=True, on_delete=models.SET_NULL, related_name="loyalty_transactions")
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["order"], condition=models.Q(kind="earn"), name="one_earn_per_order"),
        ]


# =============================================================================
# AUCTIONS (2026-12-08) -- timed auctions with proxy (max) bidding, reserve, buy-it-now, anti-sniping and a
# pay-within-12-hours rule with second-chance offers. Logic lives in orders/auctions.py.
# =============================================================================
class Auction(models.Model):
    STATUS_CHOICES = [
        ("draft", "Draft"), ("live", "Live"), ("closed_reserve", "Ended - reserve not met"),
        ("awaiting_payment", "Awaiting payment"), ("sold", "Sold"), ("unsold", "Unsold"), ("cancelled", "Cancelled"),
    ]

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    product = models.ForeignKey(PokemonProduct, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
                                help_text="Optional site card: 1 copy is held off the shop while the auction is live.")
    stock_held = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="draft")
    start_price = models.DecimalField(max_digits=10, decimal_places=2)
    bid_step = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("5.00"))
    reserve_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    buy_now_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    current_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    high_bidder = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    bid_count = models.PositiveIntegerField(default=0)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    anti_snipe_minutes = models.PositiveIntegerField(default=3)
    payment_hours = models.PositiveIntegerField(default=12)
    winner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    winning_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-ends_at"]

    def __str__(self):
        return f"#{self.pk} {self.title} [{self.status}]"


class AuctionMedia(models.Model):
    KIND_CHOICES = [("front", "Card front"), ("back", "Card back"), ("photo", "Extra photo"), ("video", "Video")]
    auction = models.ForeignKey(Auction, on_delete=models.CASCADE, related_name="media")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    url = models.URLField(max_length=500)  # always an R2 URL (images.pokebulk.co.za)
    sort = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort", "id"]


class AuctionMaxBid(models.Model):
    """A bidder's secret maximum. The site bids for them in steps up to this (proxy bidding)."""
    auction = models.ForeignKey(Auction, on_delete=models.CASCADE, related_name="max_bids")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    max_amount = models.DecimalField(max_digits=10, decimal_places=2)
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["auction", "user"], name="one_max_bid_per_user")]


class AuctionBid(models.Model):
    """The visible bid history."""
    KIND_CHOICES = [("bid", "Bid"), ("auto", "Auto-bid"), ("buynow", "Buy it now")]
    auction = models.ForeignKey(Auction, on_delete=models.CASCADE, related_name="bids")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    kind = models.CharField(max_length=8, choices=KIND_CHOICES, default="bid")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class AuctionOffer(models.Model):
    """Who currently has to pay. The winner first; if they miss the deadline, the next-highest bidder, and so on."""
    STATUS_CHOICES = [("offered", "Awaiting payment"), ("paid", "Paid"), ("defaulted", "Did not pay"), ("cancelled", "Cancelled")]
    auction = models.ForeignKey(Auction, on_delete=models.CASCADE, related_name="offers")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="offered")
    is_second_chance = models.BooleanField(default=False)
    offered_at = models.DateTimeField(auto_now_add=True)
    due_at = models.DateTimeField()
    reminder_sent = models.BooleanField(default=False)
    order = models.ForeignKey(Order, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    payment_method = models.CharField(max_length=10, blank=True)

    class Meta:
        ordering = ["id"]
