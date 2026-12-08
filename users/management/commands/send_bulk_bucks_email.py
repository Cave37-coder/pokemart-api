"""
send_bulk_bucks_email.py -- 2026-12-08

Launch email for Bulk Bucks (PokeBulk's loyalty points). Each customer sees THEIR own balance after the backfill
(run backfill_bulk_bucks --apply FIRST).

    python manage.py send_bulk_bucks_email            # TEST: one email to Michael's own account
    python manage.py send_bulk_bucks_email --live     # every active, non-unsubscribed customer (resumable)
    python manage.py send_bulk_bucks_email --status   # progress without sending
    python manage.py send_bulk_bucks_email --restart  # start the live send over
    python manage.py send_bulk_bucks_email --note "text"   # optional extra line above the how-it-works box

Re-running --live skips anyone already sent to. Run in the Railway shell (mail keys live there).
"""
import json
import logging
import os
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives
from django.core.management.base import BaseCommand
from django.utils.html import escape, strip_tags

from orders import loyalty
from users.management.commands.send_feature_update_email import FOOTER_LEGAL, TEST_RECIPIENT_EMAIL

logger = logging.getLogger(__name__)
SUBJECT = "Introducing Bulk Bucks: PokeBulk SA now rewards every order ⭐"
PROGRESS_TXT = "send_bulk_bucks_email_progress.txt"
PROGRESS_JSON = "send_bulk_bucks_email_progress.json"
WHATSAPP = "https://wa.me/27744886919"


def _build_html(name, balance, s, site_url, unsubscribe_url, note=None):
    credit_value = (balance // s.redeem_bucks) * s.redeem_credit if s.redeem_bucks else 0
    if balance > 0:
        box = f'''<div style="font-size:13px;color:#a0a0b0;letter-spacing:1px">YOUR STARTING BALANCE</div>
      <div style="font-size:38px;font-weight:800;color:#fbbf24;margin:6px 0">{balance:,} <span style="font-size:16px">Bulk Bucks</span></div>
      <div style="font-size:14px;color:#ffffff">{"That's R%s of store credit ready to redeem!" % f"{credit_value:,.0f}" if credit_value else "We've credited your past orders. Keep collecting!"}</div>'''
        lead = "Thank you for shopping with us! To say thanks, we've credited <strong>every order you've already had with us</strong> into your new Bulk Bucks balance."
    else:
        box = f'''<div style="font-size:13px;color:#a0a0b0;letter-spacing:1px">YOUR BULK BUCKS</div>
      <div style="font-size:30px;font-weight:800;color:#fbbf24;margin:6px 0">Start collecting today</div>
      <div style="font-size:14px;color:#ffffff">Every order you place earns you Bucks.</div>'''
        lead = "We've just launched <strong>Bulk Bucks</strong>, our way of rewarding every order, and you're already in."
    note_html = (f'<p style="font-size:13px;color:#666;line-height:1.6;margin:0 0 16px;padding:10px 14px;background:#f7f7fb;border-radius:8px">{escape(note)}</p>'
                 if note else "")
    return f'''<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Introducing Bulk Bucks</title></head>
<body style="margin:0;padding:0;background:#f2efe9;font-family:Arial,Helvetica,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f2efe9;padding:24px 12px">
<tr><td align="center">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:12px;overflow:hidden">
<tr><td style="background:#ff6b35;height:5px;line-height:5px;font-size:0">&nbsp;</td></tr>
<tr><td style="padding:28px 32px 4px"><div style="font-size:22px;font-weight:800;color:#1a1a2e">PokeBulk <span style="color:#ff6b35">SA</span></div></td></tr>
<tr><td style="padding:16px 32px 0">
  <p style="font-size:16px;color:#1a1a2e;margin:0 0 12px">Hey {escape(name)}! ⭐</p>
  <p style="font-size:20px;font-weight:800;color:#1a1a2e;margin:0 0 10px">Say hello to Bulk Bucks</p>
  <p style="font-size:14px;color:#444;line-height:1.6;margin:0 0 16px">{lead}</p>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#1a1a2e;border-radius:12px;margin:0 0 16px">
    <tr><td align="center" style="padding:22px 16px">{box}</td></tr>
  </table>
  {note_html}
  <p style="font-size:14px;color:#1a1a2e;font-weight:700;margin:0 0 6px">How it works</p>
  <ul style="font-size:14px;color:#444;line-height:1.7;margin:0 0 16px;padding-left:20px">
    <li><strong>Earn:</strong> 1 Buck for every R{s.rand_per_buck:,.0f} you spend, on everything in the shop</li>
    <li><strong>Redeem:</strong> every {s.redeem_bucks} Bucks turns into R{s.redeem_credit:,.0f} store credit, from your profile page</li>
    <li><strong>Spend it:</strong> use your credit at checkout or in store</li>
    <li><strong>Expiry:</strong> Bucks last {s.expiry_months} months from the day they're earned</li>
  </ul>
  <p style="font-size:14px;color:#444;line-height:1.6;margin:0 0 4px">New cards and sealed stock land all the time, so it's a great moment to come and have another look.</p>
</td></tr>
<tr><td style="padding:16px 32px 4px" align="center">
  <a href="{site_url}/profile" style="display:inline-block;background:#fbbf24;color:#1a1a2e;text-decoration:none;font-size:14px;font-weight:800;padding:12px 24px;border-radius:8px;margin:0 4px 8px">See my Bulk Bucks</a>
  <a href="{site_url}" style="display:inline-block;background:#ff6b35;color:#fff;text-decoration:none;font-size:14px;font-weight:700;padding:12px 24px;border-radius:8px;margin:0 4px 8px">Shop now &rarr;</a>
</td></tr>
<tr><td style="padding:20px 32px 28px;border-top:1px solid #eee">
  <p style="font-size:11px;color:#999;line-height:1.7;text-align:center;margin:16px 0 0">
    Questions? <a href="{WHATSAPP}" style="color:#ff6b35">WhatsApp 074 488 6919</a><br>
    You're getting this because you have a PokeBulk SA account.<br>
    <a href="{unsubscribe_url}" style="color:#999">Unsubscribe from update emails</a> &mdash; order and account emails will still reach you either way.<br>
    {FOOTER_LEGAL}
  </p>
</td></tr>
</table></td></tr></table></body></html>'''


class Command(BaseCommand):
    help = "Bulk Bucks launch email (test mode unless --live)."

    def add_arguments(self, parser):
        parser.add_argument("--live", action="store_true")
        parser.add_argument("--status", action="store_true")
        parser.add_argument("--restart", action="store_true")
        parser.add_argument("--note")

    def handle(self, *args, **o):
        if o["status"]:
            self.stdout.write(open(PROGRESS_TXT).read() if os.path.exists(PROGRESS_TXT) else "No send started yet.")
            return
        from users.views import make_unsubscribe_token
        User = get_user_model()
        s = loyalty.get_settings()
        site_url = getattr(settings, "SITE_URL", "https://pokebulk.co.za")
        api_url = getattr(settings, "API_URL", "https://pokemart-api-production.up.railway.app")

        if not o["live"]:
            self.stdout.write(self.style.WARNING(f"TEST MODE -- ONE email to {TEST_RECIPIENT_EMAIL}. Re-run with --live when it looks right."))
            try:
                user = User.objects.get(email__iexact=TEST_RECIPIENT_EMAIL)
            except User.DoesNotExist:
                self.stdout.write(self.style.ERROR(f"No account with email {TEST_RECIPIENT_EMAIL}."))
                return
            ok = self._send(user, s, site_url, api_url, make_unsubscribe_token, o.get("note"))
            self.stdout.write(self.style.SUCCESS("Test email sent -- check inbox and spam.") if ok else self.style.ERROR("Test send failed."))
            return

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
        grand, n0, start, failed = len(seen), len(done), time.time(), []
        self.stdout.write(f"LIVE SEND -- {grand} unique recipients, {n0} already sent, {len(todo)} to go.")
        for i, u in enumerate(todo, 1):
            k = u.email.strip().lower()
            if self._send(u, s, site_url, api_url, make_unsubscribe_token, o.get("note")):
                state["sent"].append(k)
            else:
                failed.append(k)
            state["failed"] = failed
            json.dump(state, open(PROGRESS_JSON, "w"))
            d = n0 + i
            el = time.time() - start
            eta = (el / i) * (len(todo) - i)
            line = (f"[{d}/{grand}] {d * 100 // grand}%  last: {k}  elapsed {int(el // 60)}m{int(el % 60):02d}s  "
                    f"ETA {int(eta // 60)}m{int(eta % 60):02d}s  failed {len(failed)}")
            self.stdout.write(line)
            open(PROGRESS_TXT, "w").write(line + "\n")
            time.sleep(0.2)
        self.stdout.write(self.style.SUCCESS(f"Done. Sent: {len(state['sent'])}  Failed: {len(failed)}  (re-run --live to retry failures)"))

    def _send(self, user, s, site_url, api_url, make_unsubscribe_token, note=None):
        name = (user.first_name or user.username or "Trainer").strip()
        unsub = f"{api_url}/api/auth/unsubscribe/{make_unsubscribe_token(user)}/"
        html = _build_html(name, loyalty.balance(user), s, site_url, unsub, note)
        msg = EmailMultiAlternatives(subject=SUBJECT, body=strip_tags(html), to=[user.email])
        msg.attach_alternative(html, "text/html")
        for attempt in range(3):
            try:
                msg.send(fail_silently=False)
                return True
            except Exception:
                logger.exception("Bulk Bucks email failed for user %s (attempt %s)", user.id, attempt + 1)
                time.sleep(2 * (attempt + 1))
        return False
