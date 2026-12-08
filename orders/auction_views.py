"""Auction API (2026-12-08).
Public: GET auctions/, GET auctions/<id>/, POST auctions/<id>/bid|buy-now|pay/
Staff:  /orders/admin/auctions/ (+ <id>/, <id>/media/, <id>/action/)"""
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import auctions as svc
from .models import Auction, AuctionMedia, AuctionOffer

R2_CDN = "https://images.pokebulk.co.za"
MAX_IMAGE = 10 * 1024 * 1024
MAX_VIDEO = 40 * 1024 * 1024


def _mask(u):
    n = (u.first_name or u.username or "Bidder").strip()
    return (n[:1] + "***" + n[-1:]) if len(n) > 2 else (n[:1] + "***")


def _media(a):
    return [{"id": m.id, "kind": m.kind, "url": m.url} for m in a.media.all()]


def _card(a, now=None):
    media = list(a.media.all())
    thumb = next((m.url for m in media if m.kind == "front"), None) or next((m.url for m in media if m.kind != "video"), None)
    return {
        "id": a.id, "title": a.title, "state": svc.state_of(a, now), "thumb": thumb,
        "current_price": str(a.current_price if a.bid_count else a.start_price), "start_price": str(a.start_price),
        "bid_count": a.bid_count, "buy_now_price": str(a.buy_now_price) if a.buy_now_price else None,
        "starts_at": a.starts_at.isoformat(), "ends_at": a.ends_at.isoformat(),
    }


def _dec(v, name, required=True):
    if v in (None, ""):
        if required:
            raise ValueError(f"{name} is required.")
        return None
    try:
        d = Decimal(str(v)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} must be a number.")
    if d < 0:
        raise ValueError(f"{name} can't be negative.")
    return d


def _my_offer(a, user):
    if not user.is_authenticated:
        return None
    o = a.offers.filter(user=user, status="offered").select_related("order").first()
    if not o:
        return None
    return {"id": o.id, "amount": str(o.amount), "due_at": o.due_at.isoformat(), "is_second_chance": o.is_second_chance,
            "payment_method": o.payment_method, "order_id": o.order_id,
            "expired": o.due_at <= timezone.now()}


def _detail(a, user):
    now = timezone.now()
    d = _card(a, now)
    d.update({
        "description": a.description, "media": _media(a), "bid_step": str(a.bid_step),
        "next_min_bid": str(svc.next_min_bid(a)), "has_reserve": a.reserve_price is not None,
        "reserve_met": svc.reserve_met(a), "anti_snipe_minutes": a.anti_snipe_minutes, "payment_hours": a.payment_hours,
        "server_now": now.isoformat(), "whatsapp": svc.WHATSAPP_NUMBER,
        "bids": [{"bidder": _mask(b.user), "amount": str(b.amount), "kind": b.kind, "at": b.created_at.isoformat()}
                 for b in a.bids.select_related("user")[:30]],
        "mine": None, "my_offer": None, "you_won": False,
    })
    if user.is_authenticated:
        mb = a.max_bids.filter(user=user).first()
        if mb:
            d["mine"] = {"max": str(mb.max_amount), "leading": a.high_bidder_id == user.pk}
        d["my_offer"] = _my_offer(a, user)
        d["you_won"] = a.status in ("sold", "awaiting_payment") and a.winner_id == user.pk
    return d


class AuctionListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        svc.tick()
        now = timezone.now()
        qs = Auction.objects.exclude(status__in=["draft", "cancelled"]).prefetch_related("media")
        live = [a for a in qs.filter(status="live").order_by("ends_at")]
        ended = qs.exclude(status="live").filter(closed_at__gte=now - timedelta(days=14)).order_by("-closed_at")[:12]
        return Response({"live": [_card(a, now) for a in live], "ended": [_card(a, now) for a in ended]})


class AuctionDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, pk):
        svc.tick()
        a = get_object_or_404(Auction.objects.prefetch_related("media"), pk=pk)
        if a.status in ("draft", "cancelled") and not request.user.is_staff:
            return Response({"detail": "Not found."}, status=404)
        return Response(_detail(a, request.user))


class AuctionBidView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        try:
            res = svc.place_bid(request.user, pk, request.data.get("max"))
        except svc.AuctionError as e:
            return Response({"detail": str(e)}, status=400)
        except Auction.DoesNotExist:
            return Response({"detail": "Not found."}, status=404)
        return Response(res)


class AuctionBuyNowView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        try:
            svc.buy_now(request.user, pk)
        except svc.AuctionError as e:
            return Response({"detail": str(e)}, status=400)
        except Auction.DoesNotExist:
            return Response({"detail": "Not found."}, status=404)
        return Response({"ok": True})


class AuctionPayView(APIView):
    """Winner picks PayFast or EFT. Creates the order; frontend then sends them to /orders/<id> (PayFast button / EFT details)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        offer = AuctionOffer.objects.filter(auction_id=pk, user=request.user, status="offered").first()
        if not offer:
            return Response({"detail": "You have nothing to pay on this auction."}, status=400)
        try:
            order = svc.create_order_for_offer(offer, request.data.get("method"))
        except svc.AuctionError as e:
            return Response({"detail": str(e)}, status=400)
        return Response({"order_id": order.id, "method": order.payment_method})


# ------------------------------------------------------------------ staff

def _staff_row(a):
    d = _card(a)
    top = a.offers.filter(status="offered").select_related("user", "order").first()
    d.update({
        "status": a.status, "status_display": a.get_status_display(), "reserve_price": str(a.reserve_price) if a.reserve_price else None,
        "reserve_met": svc.reserve_met(a), "bid_step": str(a.bid_step), "description": a.description,
        "product_id": a.product_id, "anti_snipe_minutes": a.anti_snipe_minutes, "payment_hours": a.payment_hours,
        "high_bidder": (a.high_bidder.get_full_name() or a.high_bidder.username) if a.high_bidder_id else None,
        "high_bidder_email": a.high_bidder.email if a.high_bidder_id else None,
        "media": _media(a), "stock_held": a.stock_held,
        "offers": [{"id": o.id, "user": o.user.get_full_name() or o.user.username, "email": o.user.email,
                    "amount": str(o.amount), "status": o.status, "status_display": o.get_status_display(),
                    "second_chance": o.is_second_chance, "due_at": o.due_at.isoformat(), "order_id": o.order_id,
                    "method": o.payment_method} for o in a.offers.select_related("user")],
        "bids": [{"bidder": b.user.get_full_name() or b.user.username, "amount": str(b.amount), "kind": b.kind,
                  "at": b.created_at.isoformat()} for b in a.bids.select_related("user")[:20]],
    })
    return d


def _apply(a, data, creating):
    if "title" in data:
        a.title = (data["title"] or "").strip()[:200]
        if not a.title:
            raise ValueError("Title is required.")
    if "description" in data:
        a.description = data["description"] or ""
    editable_money = creating or a.status == "draft"
    if editable_money:
        if "start_price" in data:
            a.start_price = _dec(data["start_price"], "Start price")
        if "reserve_price" in data:
            a.reserve_price = _dec(data["reserve_price"], "Reserve", False)
        if "buy_now_price" in data:
            a.buy_now_price = _dec(data["buy_now_price"], "Buy-it-now", False)
        if "bid_step" in data:
            a.bid_step = _dec(data["bid_step"], "Bid step")
        if "product_id" in data:
            a.product_id = int(data["product_id"]) if data["product_id"] else None
        if "starts_at" in data:
            dt = parse_datetime(str(data["starts_at"]))
            if not dt:
                raise ValueError("Bad start time.")
            a.starts_at = dt
        if "anti_snipe_minutes" in data:
            a.anti_snipe_minutes = int(data["anti_snipe_minutes"])
        if "payment_hours" in data:
            a.payment_hours = int(data["payment_hours"])
    if "ends_at" in data and (a.status in ("draft", "live")):
        dt = parse_datetime(str(data["ends_at"]))
        if not dt:
            raise ValueError("Bad end time.")
        a.ends_at = dt
    if a.start_price is None or a.bid_step is None or a.starts_at is None or a.ends_at is None:
        raise ValueError("Start price, bid step, start and end time are required.")
    if a.bid_step <= 0:
        raise ValueError("Bid step must be more than 0.")
    if a.ends_at <= a.starts_at:
        raise ValueError("End must be after start.")
    if a.reserve_price is not None and a.buy_now_price is not None and a.buy_now_price < a.reserve_price:
        raise ValueError("Buy-it-now can't be below the reserve.")
    if a.buy_now_price is not None and a.buy_now_price <= a.start_price:
        raise ValueError("Buy-it-now must be above the start price.")


class AdminAuctionListView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request):
        svc.tick(force=True)
        qs = Auction.objects.select_related("high_bidder").prefetch_related("media", "offers__user", "bids__user")
        return Response({"results": [_staff_row(a) for a in qs.order_by("-id")[:100]]})

    def post(self, request):
        a = Auction(created_by=request.user)
        try:
            _apply(a, request.data, True)
        except (ValueError, TypeError) as e:
            return Response({"detail": str(e)}, status=400)
        a.save()
        return Response(_staff_row(a), status=201)


class AdminAuctionDetailView(APIView):
    permission_classes = [IsAdminUser]

    def patch(self, request, pk):
        a = get_object_or_404(Auction, pk=pk)
        try:
            _apply(a, request.data, False)
        except (ValueError, TypeError) as e:
            return Response({"detail": str(e)}, status=400)
        a.save()
        return Response(_staff_row(a))

    def delete(self, request, pk):
        a = get_object_or_404(Auction, pk=pk)
        if a.status != "draft":
            return Response({"detail": "Only drafts can be deleted. Cancel it instead."}, status=400)
        a.delete()
        return Response({"ok": True})


class AdminAuctionMediaView(APIView):
    """POST multipart: kind=front|back|photo|video, file=<file>. Uploads to R2 (auctions/<id>/...). DELETE ?media_id=."""
    permission_classes = [IsAdminUser]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request, pk):
        a = get_object_or_404(Auction, pk=pk)
        kind = request.data.get("kind")
        f = request.FILES.get("file")
        if kind not in ("front", "back", "photo", "video") or not f:
            return Response({"detail": "Choose a type and a file."}, status=400)
        ctype = (f.content_type or "").lower()
        if kind == "video":
            if not ctype.startswith("video/"):
                return Response({"detail": "That isn't a video file."}, status=400)
            if f.size > MAX_VIDEO:
                return Response({"detail": "Video is over 40MB. Please trim or compress it."}, status=400)
        else:
            if not ctype.startswith("image/"):
                return Response({"detail": "That isn't an image file."}, status=400)
            if f.size > MAX_IMAGE:
                return Response({"detail": "Image is over 10MB."}, status=400)
        ext = (f.name.rsplit(".", 1)[-1].lower() if "." in f.name else ("mp4" if kind == "video" else "jpg"))[:5]
        key = f"auctions/{a.pk}/{kind}_{uuid.uuid4().hex[:10]}.{ext}"
        try:
            from products.admin import _r2_client
            _r2_client().upload_fileobj(f, "pokebulkcards", key, ExtraArgs={"ContentType": ctype or "application/octet-stream"})
        except Exception as e:
            return Response({"detail": f"Upload failed: {e}"}, status=502)
        if kind in ("front", "back"):
            a.media.filter(kind=kind).delete()  # one front, one back
        order = {"front": 0, "back": 1, "photo": 2, "video": 3}[kind]
        m = AuctionMedia.objects.create(auction=a, kind=kind, url=f"{R2_CDN}/{key}", sort=order)
        return Response({"id": m.id, "kind": m.kind, "url": m.url}, status=201)

    def delete(self, request, pk):
        get_object_or_404(AuctionMedia, pk=request.query_params.get("media_id"), auction_id=pk).delete()
        return Response({"ok": True})


class AdminAuctionActionView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, pk):
        a = get_object_or_404(Auction, pk=pk)
        act = request.data.get("action")
        try:
            if act == "publish":
                svc.publish(a)
            elif act == "cancel":
                svc.cancel(a)
            elif act == "end_now":
                if a.status != "live":
                    raise svc.AuctionError("Not live.")
                a.ends_at = timezone.now()
                a.save(update_fields=["ends_at"])
                svc.finalize_due()
            elif act == "accept_reserve":
                svc.accept_below_reserve(a)
            elif act == "extend_payment":
                offer = a.offers.filter(status="offered").first()
                if not offer:
                    raise svc.AuctionError("No open offer.")
                svc.extend_payment(offer, int(request.data.get("hours") or 12))
            elif act == "mark_paid":
                offer = a.offers.filter(status="offered").first()
                if not offer:
                    raise svc.AuctionError("No open offer.")
                if not offer.order_id:
                    raise svc.AuctionError("The winner hasn't picked a payment method yet.")
                o = offer.order
                if o.payment_method == "eft":
                    o.eft_confirmed = True
                    o.save()
                svc.detect_paid()
            elif act == "skip_to_next":
                offer = a.offers.filter(status="offered").first()
                if not offer:
                    raise svc.AuctionError("No open offer.")
                offer.due_at = timezone.now() - timedelta(seconds=1)
                offer.save(update_fields=["due_at"])
                svc.default_due()
            else:
                raise svc.AuctionError("Unknown action.")
        except svc.AuctionError as e:
            return Response({"detail": str(e)}, status=400)
        a.refresh_from_db()
        return Response(_staff_row(a))
