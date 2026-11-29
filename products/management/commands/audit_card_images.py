"""
audit_card_images -- READ-ONLY check for wrong / missing card images (Michael, 2026-11-29: Pikachu collection showed a
Blanche card on "Pikachu - 227/S-P", a washed-out blank on SWSH145, and some cards with no picture at all).

    python manage.py audit_card_images --pokedex 25                  # one Pokemon (every print, every set)
    python manage.py audit_card_images --set SWSH                    # one set
    python manage.py audit_card_images --pokedex 25 --check-urls     # also HEAD-request every image (finds 404s)
    python manage.py audit_card_images --status                      # show progress of the last --check-urls run

Writes audit_images_<scope>.csv (open it in Excel) and prints a summary. Issues flagged per card:
  MISSING     no image_url at all
  EXTERNAL    image_url is not on our R2 host (rule: R2 only, never hotlinks)
  WRONG_PID   the TCGplayer product id inside the image file name differs from the card's own tcgcsv_product_id
  SHARED      the same image_url is used by cards with a different name or number (one of them is wrong)
  DEAD_URL    (--check-urls) the image URL does not load (404 etc.)
Nothing is changed -- fixing comes after we have looked at the list.
"""
import csv
import json
import os
import re
import time
from collections import defaultdict

import requests
from django.core.management.base import BaseCommand
from django.db.models import Q

from products.models import PokemonProduct

R2_HOST = "images.pokebulk.co.za"
PROGRESS_TXT = "audit_card_images_progress.txt"
PROGRESS_JSON = "audit_card_images_progress.json"


class Command(BaseCommand):
    help = "Read-only audit of missing / wrong card images for one Pokemon or one set."

    def add_arguments(self, parser):
        parser.add_argument("--pokedex", type=int, help="Pokedex number, e.g. 25")
        parser.add_argument("--set", dest="set_code", help="Set code, e.g. SWSH")
        parser.add_argument("--all", action="store_true", help="every active card on the site")
        parser.add_argument("--check-urls", action="store_true", help="HEAD-request each image URL (parallel, resumable)")
        parser.add_argument("--workers", type=int, default=16, help="parallel URL checks (default 16)")
        parser.add_argument("--restart", action="store_true", help="discard saved URL-check progress and start again")
        parser.add_argument("--status", action="store_true", help="show progress of the last --check-urls run and exit")

    def handle(self, *args, **o):
        if o["status"]:
            if os.path.exists(PROGRESS_TXT):
                self.stdout.write(open(PROGRESS_TXT, encoding="utf-8").read())
            else:
                self.stdout.write("No progress file yet.")
            return
        if not o["pokedex"] and not o["set_code"] and not o["all"]:
            self.stdout.write(self.style.ERROR("Give --pokedex N, --set CODE or --all."))
            return

        qs = PokemonProduct.objects.select_related("card_set").filter(is_active=True, condition="NM")
        if o["pokedex"]:
            qs = qs.filter(Q(pokedex_number=o["pokedex"]) | Q(pokedex_number_2=o["pokedex"]))
            scope = f"dex{o['pokedex']}"
        elif o["set_code"]:
            qs = qs.filter(card_set__code=o["set_code"])
            scope = f"set_{o['set_code']}"
        else:
            scope = "all"
        rows = list(qs.order_by("card_set__release_date", "card_set__code", "card_number", "variant_sort"))
        self.stdout.write(f"{len(rows)} card(s) to check ({scope}).")

        by_url = defaultdict(list)
        for p in rows:
            if p.image_url:
                by_url[p.image_url].append(p)

        issues = defaultdict(list)   # product id -> [issue codes]
        for p in rows:
            url = (p.image_url or "").strip()
            if not url:
                issues[p.id].append("MISSING")
                continue
            if R2_HOST not in url:
                issues[p.id].append("EXTERNAL")
            m = re.search(r"/(\d{5,8})(?:_|\.|-)", url.rsplit("/", 1)[-1] and "/" + url.rsplit("/", 1)[-1])
            if m and p.tcgcsv_product_id and int(m.group(1)) != int(p.tcgcsv_product_id):
                issues[p.id].append("WRONG_PID")
            sharers = by_url[url]
            if len(sharers) > 1:
                ident = {((x.name or "").split(" - ")[0].strip().lower(), x.card_number, x.card_set_id) for x in sharers}
                if len(ident) > 1:
                    issues[p.id].append("SHARED")

        if o["check_urls"]:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            # Resumable: results of every URL checked so far are saved, so re-running the same command carries on.
            state = {}
            if os.path.exists(PROGRESS_JSON) and not o["restart"]:
                try:
                    saved = json.load(open(PROGRESS_JSON, encoding="utf-8"))
                    if saved.get("scope") == scope:
                        state = {int(k): v for k, v in (saved.get("results") or {}).items()}
                except Exception:
                    state = {}

            def check(p):
                for attempt in range(3):   # flaky network: retry, never stop the run
                    try:
                        return p.id, requests.head(p.image_url, timeout=15, allow_redirects=True).status_code < 400
                    except Exception:
                        time.sleep(1 + attempt)
                return p.id, False

            todo = [p for p in rows if p.image_url and p.id not in state]
            total_all = len([p for p in rows if p.image_url])
            self.stdout.write(f"Checking {len(todo)} image URL(s) ({total_all - len(todo)} already done from an earlier run)...")
            t0 = time.time()
            done = total_all - len(todo)
            with ThreadPoolExecutor(max_workers=max(1, o["workers"])) as ex:
                futures = [ex.submit(check, p) for p in todo]
                for n, fut in enumerate(as_completed(futures), 1):
                    pid, ok = fut.result()
                    state[pid] = ok
                    done += 1
                    if n % 100 == 0 or n == len(todo):
                        el = time.time() - t0
                        eta = el / n * (len(todo) - n)
                        bad = sum(1 for v in state.values() if not v)
                        line = f"[{done}/{total_all}] {done * 100 // max(total_all, 1)}%  URL check  elapsed {int(el)}s  ETA {int(eta)}s  dead so far {bad}"
                        self.stdout.write(line)
                        with open(PROGRESS_TXT, "w", encoding="utf-8") as f:
                            f.write(line + "\n")
                        with open(PROGRESS_JSON, "w", encoding="utf-8") as f:
                            json.dump({"scope": scope, "results": state}, f)
            with open(PROGRESS_JSON, "w", encoding="utf-8") as f:
                json.dump({"scope": scope, "results": state}, f)
            for p in rows:
                if p.image_url and state.get(p.id) is False:
                    issues[p.id].append("DEAD_URL")

        path = f"audit_images_{scope}.csv"
        counts = defaultdict(int)
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["id", "set", "number", "name", "variant", "tcgcsv_id", "issues", "image_url"])
            for p in rows:
                iss = issues.get(p.id)
                if not iss:
                    continue
                for x in iss:
                    counts[x] += 1
                w.writerow([p.id, p.card_set.code if p.card_set else "", p.card_number, p.name,
                            p.variant_override or "N", p.tcgcsv_product_id or "", " ".join(iss), p.image_url or ""])
        flagged = sum(1 for p in rows if issues.get(p.id))
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write(f"{len(rows)} checked | {flagged} flagged | " +
                          (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "no problems found"))
        self.stdout.write(f"Full list: {path}")
        shown = 0
        for p in rows:
            if issues.get(p.id) and shown < 40:
                shown += 1
                self.stdout.write(f"  {','.join(issues[p.id]):18} {p.card_set.code if p.card_set else '-':8} "
                                  f"#{p.card_number} {p.name[:44]} [{p.variant_override or 'N'}]")
        if flagged > shown:
            self.stdout.write(f"  ... and {flagged - shown} more in the CSV")
