"""Daily: expire Bulk Bucks past their 12-month date. Safe to re-run (only touches rows still holding Bucks).
Run from Railway cron (see railway.cron.toml). --dry-run shows what WOULD expire."""
from django.core.management.base import BaseCommand
from django.db import connection
from django.db.utils import OperationalError
from django.utils import timezone

from orders import loyalty
from orders.models import LoyaltyTransaction


class Command(BaseCommand):
    help = "Expire unspent Bulk Bucks past their expiry date."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **o):
        qs = LoyaltyTransaction.objects.filter(remaining__gt=0, expires_at__isnull=False, expires_at__lte=timezone.now())
        if o["dry_run"]:
            rows = list(qs)
            self.stdout.write(f"Would expire {sum(r.remaining for r in rows)} Bucks across {len(rows)} earning(s).")
            return
        for attempt in range(3):
            try:
                n, total = loyalty.expire_due()
                self.stdout.write(self.style.SUCCESS(f"Expired {total} Bucks across {n} earning(s)."))
                return
            except OperationalError:
                connection.close()
                if attempt == 2:
                    raise
