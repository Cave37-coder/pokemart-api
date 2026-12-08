"""
backfill_bulk_bucks.py -- 2026-12-08

Launch bonus: credit Bulk Bucks for every order that was already handed over (Deposited at Pudo Locker / Complete)
before Bulk Bucks existed. Michael: everything since the site began, with a FRESH 12-month expiry from the day this
runs (so nobody's launch Bucks are already stale).

    python manage.py backfill_bulk_bucks            # DRY RUN: totals, Rand cost, top customers. Writes nothing.
    python manage.py backfill_bulk_bucks --apply    # really credit (resumable)
    python manage.py backfill_bulk_bucks --status   # progress without running
    python manage.py backfill_bulk_bucks --restart  # ignore saved progress (already-credited orders are still skipped)

Safe to re-run: an order that already earned Bucks is skipped (database rule: one earning per order).
Progress: live line per order, backfill_bulk_bucks_progress.txt + .json, retries on dropped DB connections.
"""
import json
import os
import time
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import connection
from django.db.utils import OperationalError

from orders import loyalty
from orders.models import LoyaltyTransaction, Order

PROGRESS_TXT = "backfill_bulk_bucks_progress.txt"
PROGRESS_JSON = "backfill_bulk_bucks_progress.json"


class Command(BaseCommand):
    help = "Credit Bulk Bucks for orders handed over before the programme launched."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--status", action="store_true")
        parser.add_argument("--restart", action="store_true")

    def handle(self, *args, **o):
        if o["status"]:
            self.stdout.write(open(PROGRESS_TXT).read() if os.path.exists(PROGRESS_TXT) else "No backfill started yet.")
            return

        s = loyalty.get_settings()
        done_orders = set(LoyaltyTransaction.objects.filter(kind="earn").values_list("order_id", flat=True))
        orders = list(Order.objects.filter(status__in=loyalty.EARN_STATUSES).select_related("user").order_by("id"))
        todo = [od for od in orders if od.id not in done_orders]
        plan = []
        for od in todo:
            pts = loyalty.points_for_order(od, s)
            if pts > 0:
                plan.append((od, pts))
        total_pts = sum(p for _, p in plan)
        per_cust = {}
        for od, pts in plan:
            per_cust[od.user_id] = per_cust.get(od.user_id, 0) + pts
        value = (Decimal(total_pts) / s.redeem_bucks * s.redeem_credit).quantize(Decimal("0.01")) if s.redeem_bucks else 0

        self.stdout.write(f"Handed-over orders: {len(orders)}  |  already credited: {len(done_orders)}  |  to credit: {len(plan)}")
        self.stdout.write(f"Customers: {len(per_cust)}  |  Bucks to issue: {total_pts:,}  |  worth up to R{value:,} in store credit if ALL redeemed")
        top = sorted(per_cust.items(), key=lambda kv: -kv[1])[:10]
        if top:
            from django.contrib.auth import get_user_model
            U = get_user_model()
            names = {u.pk: (u.get_full_name() or u.username) for u in U.objects.filter(pk__in=[k for k, _ in top])}
            self.stdout.write("Top customers: " + ", ".join(f"{names.get(k, k)} {v:,}" for k, v in top))
        if not o["apply"]:
            self.stdout.write(self.style.WARNING("DRY RUN -- nothing written. Re-run with --apply to credit."))
            return
        if not plan:
            self.stdout.write(self.style.SUCCESS("Nothing to do."))
            return

        state = {"done": [], "failed": []}
        if os.path.exists(PROGRESS_JSON) and not o["restart"]:
            state = json.load(open(PROGRESS_JSON))
        done = set(state["done"])
        run = [(od, p) for od, p in plan if od.id not in done]
        grand = len(plan)
        n0 = grand - len(run)
        start = time.time()
        failed = []
        issued = 0
        self.stdout.write(f"APPLYING -- {len(run)} orders to go ({n0} already done in an earlier run).")
        for i, (od, pts) in enumerate(run, 1):
            ok = False
            for attempt in range(3):
                try:
                    loyalty.award_for_order(od, note=f"Launch bonus: order #{od.pk}")
                    ok = True
                    break
                except OperationalError:
                    connection.close()
                    time.sleep(2 * (attempt + 1))
                except Exception as e:  # one bad order never stops the run
                    self.stderr.write(f"order {od.pk}: {e}")
                    break
            if ok:
                state["done"].append(od.id)
                issued += pts
            else:
                failed.append(od.id)
            state["failed"] = failed
            json.dump(state, open(PROGRESS_JSON, "w"))
            d = n0 + i
            el = time.time() - start
            eta = (el / i) * (len(run) - i)
            line = (f"[{d}/{grand}] {d * 100 // grand}%  order #{od.pk}  +{pts}  "
                    f"elapsed {int(el // 60)}m{int(el % 60):02d}s  ETA {int(eta // 60)}m{int(eta % 60):02d}s  failed {len(failed)}")
            self.stdout.write(line)
            open(PROGRESS_TXT, "w").write(line + "\n")
        self.stdout.write(self.style.SUCCESS(
            f"Done. Orders credited: {len(state['done'])}  Failed: {len(failed)}  Bucks issued this run: {issued:,}  "
            f"(re-run --apply to retry failures)"))
