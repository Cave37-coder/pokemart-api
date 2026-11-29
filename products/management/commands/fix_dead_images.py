"""
fix_dead_images -- re-fetch card images that are missing or whose R2 file doesn't load (Michael, 2026-11-29: Pikachu
SM-P promos showed the card name instead of a picture; audit_card_images found them as DEAD_URL).

For each such card it downloads TCGplayer's image for the card's own tcgcsv_product_id and uploads it to R2
(images always live on R2), then points image_url at the new file.

    python manage.py fix_dead_images --pokedex 25                # DRY RUN: shows what it would re-fetch
    python manage.py fix_dead_images --pokedex 25 --apply
    python manage.py fix_dead_images --ids 400302,400303 --apply # just these product ids
    python manage.py fix_dead_images --set SMP --apply           # a whole set
    python manage.py fix_dead_images --status                    # progress of the last run

Safe to re-run: cards whose image already loads are skipped. One failure never stops the run.
Cards TCGplayer has no picture for are listed at the end (they need a manual image).
"""
import json
import os
import time

import requests
from django.core.management.base import BaseCommand
from django.db.models import Q

from products import card_info as info
from products.models import PokemonProduct

PROGRESS_TXT = "fix_dead_images_progress.txt"
PROGRESS_JSON = "fix_dead_images_progress.json"


def loads(url):
    for attempt in range(3):
        try:
            return requests.head(url, timeout=15, allow_redirects=True).status_code < 400
        except Exception:
            time.sleep(1 + attempt)
    return False


class Command(BaseCommand):
    help = "Re-fetch missing/dead card images from TCGplayer onto R2 (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--pokedex", type=int)
        parser.add_argument("--set", dest="set_code")
        parser.add_argument("--ids", help="comma-separated PokemonProduct ids")
        parser.add_argument("--from-csv", help="an audit_images_*.csv: fix every card it flags DEAD_URL or MISSING")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--status", action="store_true")

    def handle(self, *args, **o):
        if o["status"]:
            self.stdout.write(open(PROGRESS_TXT, encoding="utf-8").read() if os.path.exists(PROGRESS_TXT) else "No progress file yet.")
            return
        qs = PokemonProduct.objects.select_related("card_set").filter(is_active=True)
        if o["from_csv"]:
            import csv
            ids = []
            with open(o["from_csv"], encoding="utf-8-sig", newline="") as f:
                for r in csv.DictReader(f):
                    if "DEAD_URL" in (r.get("issues") or "") or "MISSING" in (r.get("issues") or ""):
                        ids.append(int(r["id"]))
            self.stdout.write(f"{len(ids)} card(s) flagged DEAD_URL/MISSING in {o['from_csv']}.")
            qs = qs.filter(pk__in=ids)
        elif o["ids"]:
            qs = qs.filter(pk__in=[int(x) for x in o["ids"].split(",") if x.strip()])
        elif o["pokedex"]:
            qs = qs.filter(condition="NM").filter(Q(pokedex_number=o["pokedex"]) | Q(pokedex_number_2=o["pokedex"]))
        elif o["set_code"]:
            qs = qs.filter(condition="NM", card_set__code=o["set_code"])
        else:
            self.stdout.write(self.style.ERROR("Give --pokedex N, --set CODE or --ids 1,2,3."))
            return
        rows = list(qs.order_by("card_set__code", "card_number"))
        total = len(rows)
        self.stdout.write(f"{total} card(s) to check{'' if o['apply'] else '  [DRY RUN]'}.")
        fixed, skipped, nopic = 0, 0, []
        t0 = time.time()
        for i, p in enumerate(rows, 1):
            if p.image_url and loads(p.image_url):
                skipped += 1
            else:
                new = ""
                if p.tcgcsv_product_id:
                    for size in ("400w", "200w"):
                        try:
                            if loads(info.tcgplayer_image(p.tcgcsv_product_id, size)):
                                if o["apply"]:
                                    new = info.rehost_card_image(p, info.tcgplayer_image(p.tcgcsv_product_id, size))
                                else:
                                    new = "(would fetch)"
                        except Exception as e:
                            self.stdout.write(self.style.WARNING(f"    {p.name}: {e}"))
                        if new:
                            break
                label = f"{p.card_set.code if p.card_set else '-'} #{p.card_number} {p.name[:44]} [{p.variant_override or 'N'}]"
                if new:
                    fixed += 1
                    self.stdout.write(f"  {'FIXED' if o['apply'] else 'WOULD FIX'}  {label}")
                    if o["apply"]:
                        PokemonProduct.objects.filter(pk=p.pk).update(image_url=new)
                else:
                    nopic.append(label)
                    self.stdout.write(self.style.WARNING(f"  NO PICTURE ON TCGPLAYER  {label}"))
            if i % 10 == 0 or i == total:
                el = time.time() - t0
                line = f"[{i}/{total}] {i * 100 // max(total, 1)}%  elapsed {int(el)}s  ETA {int(el / i * (total - i))}s  fixed {fixed}"
                self.stdout.write(line)
                with open(PROGRESS_TXT, "w", encoding="utf-8") as f:
                    f.write(line + "\n")
                with open(PROGRESS_JSON, "w", encoding="utf-8") as f:
                    json.dump({"done": i, "total": total, "fixed": fixed}, f)
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write(f"{total} checked | {'fixed' if o['apply'] else 'would fix'} {fixed} | already fine {skipped} | no picture {len(nopic)}")
        for line in nopic:
            self.stdout.write(f"  needs a manual image: {line}")
        if not o["apply"] and fixed:
            self.stdout.write(self.style.WARNING("Dry run -- nothing written. Add --apply to do it."))
