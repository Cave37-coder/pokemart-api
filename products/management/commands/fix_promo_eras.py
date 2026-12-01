"""
fix_promo_eras -- move promo / filler sets out of the legacy "B1-B9" eras into their real era (2026-11-16).

Michael: the set pickers (Buying invoice, Manual invoice, weight counter...) show headings "B4", "B5", "B6" holding
PR-BLW, LTRRC, MCD11/12, GENRC, PR-XY, MCD14-16, MCD17-19, PR-SM ... because an old import (sync_tcgcsv /
rebuild_from_tcgcsv) filed them under a second, coarser era scheme (B1-B9) instead of the real one (BW, XY, SM ...).
Main numbered sets already carry the correct era codes; only these secondary sets are affected.

    python manage.py fix_promo_eras            # DRY RUN: shows every move
    python manage.py fix_promo_eras --apply    # does it
Safe to re-run. Prints [done/total] progress. Only changes CardSet.era; no cards are touched.
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from products.models import CardSet, Era

# Legacy era code -> real era code (the coarse scheme in sync_tcgcsv.ERA_CODES).
LEGACY_TO_REAL = {
    "B1": "WotC", "B2": "EX", "B3": "DP", "B4": "BW", "B5": "XY",
    "B6": "SM", "B7": "SWSH", "B8": "SV", "B9": "MEG",
}

# Sets whose real era differs from the coarse default (B3 mixes Diamond & Pearl with HeartGold SoulSilver).
EXPLICIT = {
    "PR-HS": "HGSS",
    "PR-DP": "DP", "CCP": "DP",
    "POP5": "DP", "POP6": "DP", "POP7": "DP", "POP8": "DP", "POP9": "DP",
    "POP1": "EX", "POP2": "EX", "POP3": "EX", "POP4": "EX", "PR-NB": "EX",
    "PR-WB": "WotC", "PR-BEST": "WotC",
}


class Command(BaseCommand):
    help = "Move promo/filler sets from legacy B1-B9 eras to their real era (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **o):
        apply = o["apply"]
        real = {e.code: e for e in Era.objects.all()}
        missing = [c for c in set(LEGACY_TO_REAL.values()) | set(EXPLICIT.values()) if c not in real]
        if missing:
            self.stdout.write(self.style.ERROR(f"Target era(s) not found in the database: {', '.join(sorted(missing))} -- those sets will be skipped."))

        sets = list(CardSet.objects.filter(era__code__in=list(LEGACY_TO_REAL)).select_related("era").order_by("era__code", "code"))
        self.stdout.write(f"{len(sets)} set(s) are filed under a legacy B-era.\n")
        moves, skipped = [], []
        for s in sets:
            target = EXPLICIT.get(s.code) or LEGACY_TO_REAL[s.era.code]
            if target not in real:
                skipped.append((s, target))
                continue
            moves.append((s, real[target]))

        total = len(moves)
        for i, (s, era) in enumerate(moves, 1):
            self.stdout.write(f"[{i}/{total}] {100 * i // max(total, 1):>3}%  {s.code:9} {s.name[:42]:42} {s.era.code} -> {era.code}")
        for s, target in skipped:
            self.stdout.write(self.style.WARNING(f"SKIP {s.code}: target era {target} does not exist"))

        if not apply:
            self.stdout.write(self.style.WARNING("\nDry run -- nothing written. Add --apply to move them."))
            return
        with transaction.atomic():
            for s, era in moves:
                s.era = era
                s.save(update_fields=["era"])
        self.stdout.write(self.style.SUCCESS(f"\nMoved {total} set(s)."))
        left = {e.code: e.sets.count() for e in Era.objects.filter(code__in=list(LEGACY_TO_REAL))}
        empty = [c for c, n in left.items() if n == 0]
        if empty:
            self.stdout.write(f"Legacy eras now empty (can be deleted in admin): {', '.join(sorted(empty))}")
