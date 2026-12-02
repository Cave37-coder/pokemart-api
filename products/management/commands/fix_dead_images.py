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
import re
import time

import requests
from django.core.management.base import BaseCommand
from django.db import connection
from django.db.utils import OperationalError
from django.db.models import Q

from products import card_info as info
from products.models import PokemonProduct

PROGRESS_TXT = "fix_dead_images_progress.txt"
PROGRESS_JSON = "fix_dead_images_progress.json"


TCGDEX = "https://api.tcgdex.net/v2/en"
_PROMO_CODE = re.compile(r"\b((?:BW|XY|SM|SWSH|HGSS|DP|SVP|SV)\d+)\b", re.I)
_NUM_DENOM = re.compile(r"\b(\d{1,3})\s*/\s*(\d{1,3})\b")
_name_cache = {}
_card_cache = {}


def _get_json(url):
    for attempt in range(3):
        try:
            r = requests.get(url, timeout=20)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            time.sleep(0.25)  # be polite to the free API
            return r.json()
        except Exception:
            time.sleep(1 + attempt)
    return None


def tcgdex_lookup(p):
    """Best-effort TCGdex match for a card TCGplayer has no picture for.
    Match = same name AND (promo code like XY27/SM231, or card number + the set's printed total).
    Ambiguous or no match -> None (we never guess a wrong picture). Returns (image_url, note) or None."""
    if not p.card_set_id:
        return None  # sealed products: TCGdex only has cards
    base = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", p.name)
    base = re.split(r"\s+-\s+", base)[0].strip()
    if not base:
        return None
    m = _PROMO_CODE.search(p.name)
    code = m.group(1).upper() if m else None
    num = denom = None
    cn = str(p.card_number or "").strip()
    if not code:
        # promo sets: PR-XY #91 -> XY91 (name often has no code)
        prefix = {"PR-XY": "XY", "PR-BLW": "BW", "PR-HS": "HGSS", "PR-SWSH": "SWSH", "PR-DP": "DP"}.get(p.card_set.code)
        m = _NUM_DENOM.search(p.name)
        if prefix and cn.isdigit() and not m:
            code = f"{prefix}{int(cn)}"
        elif m:
            num, denom = int(m.group(1)), int(m.group(2))
        elif cn.isdigit() and p.card_set.total_cards:
            num, denom = int(cn), int(p.card_set.total_cards)
        else:
            return None
    if base not in _name_cache:
        _name_cache[base] = _get_json(f"{TCGDEX}/cards?name={requests.utils.quote(base)}") or []
    hits = []
    for c in _name_cache[base]:
        local = str(c.get("localId", "")).upper()
        if code:
            if local == code:
                hits.append(c)
        elif local.lstrip("0") == str(num):
            if c["id"] not in _card_cache:
                _card_cache[c["id"]] = _get_json(f"{TCGDEX}/cards/{c['id']}") or {}
            official = ((_card_cache[c["id"]].get("set") or {}).get("cardCount") or {}).get("official")
            if official == denom:
                hits.append(c)
    hits = [h for h in hits if h.get("image")]
    if len(hits) != 1:
        return None
    img = hits[0]["image"]
    for q in ("high.png", "low.png"):
        if loads(f"{img}/{q}"):
            stamped = bool(re.search(r"prerelease|staff|finalist|champion|top (sixteen|thirty)|quarter|semi|pattern|world", p.name, re.I))
            return f"{img}/{q}", ("base card art, no stamp/pattern" if stamped else "exact card")
    return None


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
        parser.add_argument("--tcgdex", action="store_true",
                            help="when TCGplayer has no picture, try TCGdex (exact card match only; rehosted to R2)")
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
                via = ""
                if not new and o["tcgdex"]:
                    try:
                        hit = tcgdex_lookup(p)
                        if hit:
                            src, note = hit
                            new = info.rehost_card_image(p, src) if o["apply"] else "(would fetch)"
                            via = f" via TCGdex ({note})"
                    except Exception as e:
                        self.stdout.write(self.style.WARNING(f"    {p.name}: TCGdex {e}"))
                if new:
                    fixed += 1
                    self.stdout.write(f"  {'FIXED' if o['apply'] else 'WOULD FIX'}{via}  {label}")
                    if o["apply"]:
                        # Railway drops idle DB connections during the slow image downloads: reconnect + retry
                        for attempt in range(4):
                            try:
                                connection.close()
                                PokemonProduct.objects.filter(pk=p.pk).update(image_url=new)
                                break
                            except OperationalError:
                                if attempt == 3:
                                    self.stdout.write(self.style.ERROR(f"    could not save {label}; re-run to retry"))
                                time.sleep(2 * (attempt + 1))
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
