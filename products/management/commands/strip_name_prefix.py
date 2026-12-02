"""
strip_name_prefix -- remove a stray code from the FRONT of product names (Michael, 2026-12-02: "clean up Delta Reign,
remove MEG06 from in front of the name across the whole site").

    python manage.py strip_name_prefix                  # DRY RUN for MEG06: shows before -> after
    python manage.py strip_name_prefix --apply
    python manage.py strip_name_prefix --prefix ME06 --apply

Only the leading code (plus any space / dash / colon after it) is removed, from every product row
(active or not, any set). Order history keeps its purchase-time snapshot names untouched.
Safe to re-run; an empty result name is skipped.
"""
import re
import time

from django.core.management.base import BaseCommand
from django.db import connection
from django.db.utils import OperationalError

from products.models import PokemonProduct


class Command(BaseCommand):
    help = "Strip a leading code (default MEG06) from product names (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--prefix", default="MEG06")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **o):
        pat = re.compile(rf"^\s*{re.escape(o['prefix'])}\s*[-:–]?\s*", re.I)
        rows = list(PokemonProduct.objects.filter(name__istartswith=o["prefix"]).select_related("card_set"))
        self.stdout.write(f"{len(rows)} product(s) start with {o['prefix']}{'' if o['apply'] else '  [DRY RUN]'}.")
        by_set, changed, skipped = {}, 0, 0
        t0 = time.time()
        for i, p in enumerate(rows, 1):
            new = pat.sub("", p.name).strip()
            if not new or new == p.name:
                skipped += 1
                continue
            code = p.card_set.code if p.card_set_id else "-"
            by_set[code] = by_set.get(code, 0) + 1
            if changed < 15:
                self.stdout.write(f"  {code}: {p.name!r} -> {new!r}")
            if o["apply"]:
                for attempt in range(4):
                    try:
                        connection.close()
                        PokemonProduct.objects.filter(pk=p.pk).update(name=new)
                        break
                    except OperationalError:
                        time.sleep(2 * (attempt + 1))
            changed += 1
            if i % 25 == 0 or i == len(rows):
                el = time.time() - t0
                self.stdout.write(f"[{i}/{len(rows)}] {i * 100 // len(rows)}%  elapsed {int(el)}s")
        self.stdout.write("=" * 50)
        self.stdout.write(f"{'renamed' if o['apply'] else 'would rename'} {changed} | skipped {skipped} | by set: {by_set}")
        if not o["apply"] and changed:
            self.stdout.write(self.style.WARNING("Dry run -- add --apply to write."))
