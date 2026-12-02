"""
strip_name_prefix -- remove a stray code from the FRONT of names (Michael, 2026-12-02: "clean up Delta Reign, remove
ME06 from in front of the name across the whole site" -- the set shows as "ME06: Delta Reign").

    python manage.py strip_name_prefix --prefix ME06            # DRY RUN: before -> after
    python manage.py strip_name_prefix --prefix ME06 --apply

Checked fields: CardSet.name, PokemonProduct.name and PokemonProduct.sealed_set_name. Only the leading code (plus the
colon / dash / space after it) is removed. Order history keeps its purchase-time snapshot names untouched.
Safe to re-run; an empty result name is skipped.
"""
import re
import time

from django.core.management.base import BaseCommand
from django.db import connection
from django.db.utils import OperationalError

from products.models import CardSet, PokemonProduct

TARGETS = [(CardSet, "name"), (PokemonProduct, "name"), (PokemonProduct, "sealed_set_name")]


class Command(BaseCommand):
    help = "Strip a leading code (default ME06) from set / product names (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--prefix", default="ME06")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **o):
        pat = re.compile(rf"^\s*{re.escape(o['prefix'])}\s*[-:–]?\s*", re.I)
        total_changed = 0
        for model, field in TARGETS:
            rows = list(model.objects.filter(**{f"{field}__istartswith": o["prefix"]}))
            self.stdout.write(f"\n{model.__name__}.{field}: {len(rows)} start with {o['prefix']}"
                              f"{'' if o['apply'] else '  [DRY RUN]'}")
            changed, t0 = 0, time.time()
            for i, obj in enumerate(rows, 1):
                old = getattr(obj, field)
                new = pat.sub("", old).strip()
                if not new or new == old:
                    continue
                if changed < 8:
                    self.stdout.write(f"  {old!r} -> {new!r}")
                if o["apply"]:
                    for attempt in range(4):
                        try:
                            connection.close()
                            model.objects.filter(pk=obj.pk).update(**{field: new})
                            break
                        except OperationalError:
                            time.sleep(2 * (attempt + 1))
                changed += 1
                if i % 50 == 0 or i == len(rows):
                    self.stdout.write(f"  [{i}/{len(rows)}] {i * 100 // len(rows)}%  elapsed {int(time.time() - t0)}s")
            self.stdout.write(f"  {'renamed' if o['apply'] else 'would rename'} {changed}")
            total_changed += changed
        self.stdout.write("=" * 50)
        self.stdout.write(f"{'Renamed' if o['apply'] else 'Would rename'} {total_changed} value(s) in total.")
        if not o["apply"] and total_changed:
            self.stdout.write(self.style.WARNING("Dry run -- add --apply to write."))
