"""
send_collection_reminders.py -- 2026-12-01

Weekly reminder to customers whose order is 'Ready for Collection' (Michael:
"automatic email send weekly on Wednesday to remind customers that their order
is waiting for them to collect").

    python manage.py send_collection_reminders --dry-run          # list who would get one, send nothing
    python manage.py send_collection_reminders --test             # ONE sample email to Michael only
    python manage.py send_collection_reminders --weekly-day wed   # cron: only acts on Wednesdays (SAST)
    python manage.py send_collection_reminders                    # send now, any day

One email per customer (listing all their waiting orders). This is an order
email, not marketing, so it ignores the update-emails unsubscribe flag, like
the other order status emails. Failures are retried and never stop the run.
"""
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.management.base import BaseCommand
from django.utils.html import escape, strip_tags

from orders.models import Order

logger = logging.getLogger(__name__)

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
SA = ZoneInfo("Africa/Johannesburg")
TEST_EMAIL = "pokebulk77@gmail.com"
SUBJECT = "Your PokeBulk SA order is waiting for you!"
WHATSAPP = "https://wa.me/27744886919"


def _ready_since(order):
    t = order.tracking.filter(status="ready").order_by("-created_at").first()
    return (t.created_at if t else order.updated_at).astimezone(SA)


def _build_html(name, orders, site_url):
    rows = ""
    for o in orders:
        since = _ready_since(o)
        rows += (
            f'<tr><td style="font-size:13px;color:#444;padding:6px 0;border-bottom:1px solid #ffddc7">'
            f'Order #{o.id}<div style="font-size:11px;color:#999">Ready since {since:%d %b %Y}</div></td>'
            f'<td align="right" style="font-size:13px;font-weight:700;color:#1a1a2e;padding:6px 0;'
            f'border-bottom:1px solid #ffddc7;white-space:nowrap">R{o.total_price:,.2f}</td></tr>'
        )
    plural = len(orders) != 1
    return f'''<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Your order is ready</title></head>
<body style="margin:0;padding:0;background:#f2efe9;font-family:Arial,Helvetica,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f2efe9;padding:24px 12px">
<tr><td align="center">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:12px;overflow:hidden">
<tr><td style="background:#ff6b35;height:5px;line-height:5px;font-size:0">&nbsp;</td></tr>
<tr><td style="padding:28px 32px 4px">
  <div style="font-size:22px;font-weight:800;color:#1a1a2e">PokeBulk <span style="color:#ff6b35">SA</span></div>
</td></tr>
<tr><td style="padding:16px 32px 0">
  <p style="font-size:16px;color:#1a1a2e;margin:0 0 12px">Hey {escape(name)}! 👋</p>
  <p style="font-size:14px;color:#444;line-height:1.6;margin:0 0 12px">
    Just a friendly nudge: your order{"s are" if plural else " is"} packed, ready and
    <strong>waiting for you to collect</strong>. Your cards are getting lonely! 😄
  </p>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#fff7f2;border:1px solid #ffddc7;border-radius:10px">
    <tr><td style="padding:14px 20px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table></td></tr>
  </table>
  <p style="font-size:14px;color:#444;line-height:1.6;margin:16px 0 4px">
    Need to arrange a collection time, or can't make it this week? Just message us on
    <a href="{WHATSAPP}" style="color:#ff6b35;font-weight:700">WhatsApp (074 488 6919)</a> or call, and we'll sort it out.
  </p>
</td></tr>
<tr><td style="padding:16px 32px 4px" align="center">
  <a href="{site_url}/orders" style="display:inline-block;background:#ff6b35;color:#fff;text-decoration:none;font-size:14px;font-weight:700;padding:12px 28px;border-radius:8px">View my orders &rarr;</a>
</td></tr>
<tr><td style="padding:20px 32px 28px;border-top:1px solid #eee">
  <p style="font-size:11px;color:#999;line-height:1.7;text-align:center;margin:16px 0 0">
    You're getting this because you have an order waiting for collection at PokeBulk SA.<br>
    Already collected? Please ignore this, or let us know so we can update your order.
  </p>
</td></tr>
</table>
</td></tr>
</table>
</body></html>'''


class Command(BaseCommand):
    help = "Weekly 'your order is waiting for collection' reminder."

    def add_arguments(self, parser):
        parser.add_argument("--weekly-day", choices=list(WEEKDAYS))
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--test", action="store_true", help="Send ONE sample email to Michael only.")

    def handle(self, *args, **o):
        if o["weekly_day"] and datetime.now(SA).weekday() != WEEKDAYS[o["weekly_day"]]:
            self.stdout.write(f"send_collection_reminders: not {o['weekly_day']} (SAST) -- skipping.")
            return

        site_url = getattr(settings, "SITE_URL", "https://pokebulk.co.za")
        orders = (Order.objects.filter(status="ready").select_related("user")
                  .order_by("user_id", "created_at"))
        by_email = {}
        for od in orders:
            email = (od.user.email if od.user_id else "").strip().lower()
            if not email:
                continue
            by_email.setdefault(email, []).append(od)

        total = len(by_email)
        self.stdout.write(f"Orders Ready for Collection: {orders.count()}  customers to remind: {total}")
        if o["dry_run"]:
            for email, ods in by_email.items():
                self.stdout.write(f"  {email}: " + ", ".join(f"#{x.id}" for x in ods))
            self.stdout.write("Dry run -- nothing sent.")
            return
        if not total:
            return

        if o["test"]:
            email, ods = next(iter(by_email.items()))
            ok = self._send(TEST_EMAIL, ods[0].user, ods, site_url)
            self.stdout.write(self.style.SUCCESS(f"Sample (customer {email}'s orders) sent to {TEST_EMAIL}.") if ok
                              else self.style.ERROR("Sample send failed."))
            return

        sent = failed = 0
        start = time.time()
        for i, (email, ods) in enumerate(by_email.items(), 1):
            if self._send(email, ods[0].user, ods, site_url):
                sent += 1
            else:
                failed += 1
            el = time.time() - start
            self.stdout.write(f"[{i}/{total}] {i * 100 // total}%  {email}  elapsed {int(el)}s  failed {failed}")
            time.sleep(0.2)
        self.stdout.write(self.style.SUCCESS(f"Done. Sent: {sent}  Failed: {failed}"))

    def _send(self, to_email, user, orders, site_url):
        name = (user.first_name or user.username or "Trainer").strip()
        html = _build_html(name, orders, site_url)
        for attempt in range(3):
            try:
                msg = EmailMultiAlternatives(subject=SUBJECT, body=strip_tags(html), to=[to_email])
                msg.attach_alternative(html, "text/html")
                msg.send(fail_silently=False)
                return True
            except Exception:
                logger.exception("Collection reminder failed for %s (attempt %s)", to_email, attempt + 1)
                time.sleep(2 * (attempt + 1))
        return False
