"""
send_sealed_stock_email.py -- 2026-11-30

"New sealed stock" announcement. Michael: after loading the new sealed products,
send a mail to customers with everything that just landed. The product list is
read straight from the DB (no hand-typed list): active, in-stock products with
supertype 'Sealed' created since --since.

    # 1. Preview -- lists what would be in the mail, sends nothing:
    python manage.py send_sealed_stock_email --since 2026-12-01 --preview

    # 2. Test -- ONE email, to Michael's own account only:
    python manage.py send_sealed_stock_email --since 2026-12-01

    # 3. Real send -- every active, non-unsubscribed customer (deduped by email),
    #    with a live progress line, a progress file and resume support:
    python manage.py send_sealed_stock_email --since 2026-12-01 --live

    python manage.py send_sealed_stock_email --status      # progress without sending

--since defaults to today (Johannesburg time). Run in the Railway shell
(MAILERSEND_API_KEY only exists there). Re-running --live skips anyone already
sent to, so a crash/closed laptop never double-mails.
"""
import json
import logging
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives
from django.core.management.base import BaseCommand
from django.utils import timezone
from django.utils.html import escape, strip_tags

from products.models import PokemonProduct
from users.management.commands.send_feature_update_email import FOOTER_LEGAL, TEST_RECIPIENT_EMAIL

logger = logging.getLogger(__name__)

SA = ZoneInfo("Africa/Johannesburg")
SUBJECT = "New sealed stock just landed at PokeBulk SA"
PROGRESS_TXT = "send_sealed_stock_email_progress.txt"
PROGRESS_JSON = "send_sealed_stock_email_progress.json"


def _fmt_price(p):
    return f"R{p:,.0f}" if float(p) == int(p) else f"R{p:,.2f}"


def _load_products(since):
    qs = (PokemonProduct.objects
          .filter(is_active=True, supertype__iexact="Sealed", stock__gt=0, created_at__gte=since)
          .order_by("sealed_set_name", "card_subtypes", "name"))
    groups = {}
    for p in qs:
        groups.setdefault(p.sealed_set_name or "Other sealed", []).append(p)
    return groups


def _section(set_name, products, bg, border):
    rows = ""
    for p in products:
        img = p.image_small_url or p.image_url
        thumb = (f'<img src="{escape(img)}" width="44" height="44" alt="" '
                 f'style="display:block;object-fit:contain;border-radius:4px">') if img else ""
        kind = f'<div style="font-size:11px;color:#999">{escape(p.card_subtypes)}</div>' if p.card_subtypes else ""
        rows += (
            f'<tr><td width="52" style="padding:6px 8px 6px 0;border-bottom:1px solid {border}">{thumb}</td>'
            f'<td style="font-size:13px;color:#444;padding:6px 0;border-bottom:1px solid {border}">{escape(p.name)}{kind}</td>'
            f'<td align="right" style="font-size:13px;font-weight:700;color:#1a1a2e;padding:6px 0 6px 12px;'
            f'border-bottom:1px solid {border};white-space:nowrap">{_fmt_price(p.price)}</td></tr>'
        )
    return f'''<tr><td style="padding:12px 32px 4px">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{bg};border:1px solid {border};border-radius:10px">
    <tr><td style="padding:18px 22px">
      <div style="font-size:16px;font-weight:700;color:#1a1a2e;margin-bottom:6px">{escape(set_name)}</div>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>
    </td></tr>
  </table>
</td></tr>'''


def _build_email_html(display_name, site_url, unsubscribe_url, groups, note=None):
    colours = [("#fff7f2", "#ffddc7"), ("#f5f7ff", "#d9e0ff"), ("#f2fbf5", "#cdeedd"), ("#fdf6ff", "#ecd5f7")]
    sections = "\n".join(_section(s, ps, *colours[i % len(colours)]) for i, (s, ps) in enumerate(groups.items()))
    total = sum(len(v) for v in groups.values())
    return f'''<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>New sealed stock at PokeBulk SA</title></head>
<body style="margin:0;padding:0;background:#f2efe9;font-family:Arial,Helvetica,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f2efe9;padding:24px 12px">
<tr><td align="center">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:12px;overflow:hidden">
<tr><td style="background:#ff6b35;height:5px;line-height:5px;font-size:0">&nbsp;</td></tr>
<tr><td style="padding:28px 32px 4px">
  <div style="font-size:22px;font-weight:800;color:#1a1a2e">PokeBulk <span style="color:#ff6b35">SA</span></div>
  <div style="font-size:12px;color:#999;margin-top:2px">pokebulk.co.za</div>
</td></tr>
<tr><td style="padding:16px 32px 0">
  <p style="font-size:16px;color:#1a1a2e;margin:0 0 12px">Hey {escape(display_name)}! 👋</p>
  <p style="font-size:14px;color:#444;line-height:1.6;margin:0 0 4px">
    Fresh <strong>sealed stock</strong> just hit the shelves: {total} new product{"s" if total != 1 else ""} below,
    all live on the site now. Sealed goes fast, so grab yours while it lasts.
  </p>
</td></tr>

{f'<tr><td style="padding:0 32px 4px"><p style="font-size:13px;color:#666;line-height:1.6;margin:0;padding:10px 14px;background:#f7f7fb;border-radius:8px">{escape(note)}</p></td></tr>' if note else ""}
{sections}
<tr><td style="padding:16px 32px 4px" align="center">
  <a href="{site_url}/sealed" style="display:inline-block;background:#ff6b35;color:#fff;text-decoration:none;font-size:14px;font-weight:700;padding:12px 28px;border-radius:8px">Shop Sealed &rarr;</a>
  <p style="font-size:12px;color:#999;margin:10px 0 0">Orders are packed and shipped within about a week. Need something sooner? Just ask us.</p>
</td></tr>
<tr><td style="padding:20px 32px 28px;border-top:1px solid #eee">
  <p style="font-size:11px;color:#999;line-height:1.7;text-align:center;margin:16px 0 0">
    You're getting this because you have a PokeBulk SA account.<br>
    <a href="{unsubscribe_url}" style="color:#999">Unsubscribe from update emails</a> &mdash; order and account emails will still reach you either way.<br>
    {FOOTER_LEGAL}
  </p>
</td></tr>
</table>
</td></tr>
</table>
</body></html>'''


class Command(BaseCommand):
    help = "Sends the 'new sealed stock' announcement (test mode unless --live)."

    def add_arguments(self, parser):
        parser.add_argument("--since", help="YYYY-MM-DD (Johannesburg). Sealed products created on/after this. Default: today.")
        parser.add_argument("--preview", action="store_true", help="List the products that would be in the mail; send nothing.")
        parser.add_argument("--live", action="store_true", help="Send to every real customer instead of the test address.")
        parser.add_argument("--status", action="store_true", help="Show progress of a live send and exit.")
        parser.add_argument("--restart", action="store_true", help="Ignore saved progress and start the live send over.")
        parser.add_argument("--note", help="Optional extra line of text shown above the product list (e.g. a restocking teaser).")

    def handle(self, *args, **o):
        if o["status"]:
            self.stdout.write(open(PROGRESS_TXT).read() if os.path.exists(PROGRESS_TXT) else "No send started yet.")
            return

        if o["since"]:
            d = datetime.strptime(o["since"], "%Y-%m-%d")
        else:
            d = datetime.now(SA).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
        since = timezone.make_aware(d, SA)
        groups = _load_products(since)
        total = sum(len(v) for v in groups.values())

        self.stdout.write(f"Sealed products created since {since:%Y-%m-%d %H:%M}, active and in stock: {total}")
        for s, ps in groups.items():
            self.stdout.write(f"  {s} ({len(ps)})")
            for p in ps:
                self.stdout.write(f"     {p.name}  {_fmt_price(p.price)}  stock {p.stock}")
        if not total:
            self.stdout.write(self.style.ERROR("Nothing to announce -- check --since, stock and is_active. Nothing sent."))
            return
        if o["preview"]:
            self.stdout.write("Preview only -- nothing sent.")
            return

        from users.views import make_unsubscribe_token
        User = get_user_model()
        site_url = getattr(settings, "SITE_URL", "https://pokebulk.co.za")
        api_url = getattr(settings, "API_URL", "https://pokemart-api-production.up.railway.app")

        if not o["live"]:
            self.stdout.write(self.style.WARNING(f"TEST MODE -- ONE email to {TEST_RECIPIENT_EMAIL}. Re-run with --live when it looks right."))
            try:
                user = User.objects.get(email__iexact=TEST_RECIPIENT_EMAIL)
            except User.DoesNotExist:
                self.stdout.write(self.style.ERROR(f"No account with email {TEST_RECIPIENT_EMAIL}."))
                return
            ok = self._send_one(user, site_url, api_url, make_unsubscribe_token, groups, o.get("note"))
            self.stdout.write(self.style.SUCCESS("Test email sent -- check inbox and spam.") if ok
                              else self.style.ERROR("Test send failed -- nothing went to customers."))
            return

        # LIVE: resumable
        state = {"sent": [], "failed": []}
        if os.path.exists(PROGRESS_JSON) and not o["restart"]:
            state = json.load(open(PROGRESS_JSON))
        done = set(state["sent"])
        qs = list(User.objects.filter(is_active=True, update_emails_opt_out=False).exclude(email="").order_by("id"))
        seen, todo = set(), []
        for u in qs:
            k = u.email.strip().lower()
            if k in seen:
                continue
            seen.add(k)
            if k not in done:
                todo.append(u)
        grand = len(seen)
        start = time.time()
        n0 = len(done)
        self.stdout.write(f"LIVE SEND -- {grand} unique recipients, {n0} already sent, {len(todo)} to go.")
        failed = []
        for i, u in enumerate(todo, 1):
            k = u.email.strip().lower()
            if self._send_one(u, site_url, api_url, make_unsubscribe_token, groups, o.get("note")):
                state["sent"].append(k)
            else:
                failed.append(k)
            state["failed"] = failed
            json.dump(state, open(PROGRESS_JSON, "w"))
            doneN = n0 + i
            el = time.time() - start
            eta = (el / i) * (len(todo) - i)
            line = (f"[{doneN}/{grand}] {doneN * 100 // grand}%  last: {k}  "
                    f"elapsed {int(el // 60)}m{int(el % 60):02d}s  ETA {int(eta // 60)}m{int(eta % 60):02d}s  failed {len(failed)}")
            self.stdout.write(line)
            open(PROGRESS_TXT, "w").write(line + "\n")
            time.sleep(0.2)  # MailerSend rate limit
        self.stdout.write(self.style.SUCCESS(
            f"Done. Sent: {len(state['sent'])}  Failed: {len(failed)}  (re-run --live to retry failures)"))

    def _send_one(self, user, site_url, api_url, make_unsubscribe_token, groups, note=None):
        name = (user.first_name or user.username or "Trainer").strip()
        unsub = f"{api_url}/api/auth/unsubscribe/{make_unsubscribe_token(user)}/"
        html = _build_email_html(name, site_url, unsub, groups, note)
        msg = EmailMultiAlternatives(subject=SUBJECT, body=strip_tags(html), to=[user.email])
        msg.attach_alternative(html, "text/html")
        for attempt in range(3):
            try:
                msg.send(fail_silently=False)
                return True
            except Exception:
                logger.exception("Sealed stock email failed for user %s (attempt %s)", user.id, attempt + 1)
                time.sleep(2 * (attempt + 1))
        return False
