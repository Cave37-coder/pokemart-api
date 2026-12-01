"""
enrich_all_tracked -- the full enrichment, but resumable and with a live progress tracker (2026-11-16).

Michael: "give me a restart of the enrichment, but with a progress tracker -- I had to close the laptop".
It runs exactly what `enrich_mega --era-from WotC` runs, but as one small task per set so that:
  * every finished task is saved to enrich_progress.json -- close the laptop / lose connection / Ctrl+C and just run the
    same command again: it carries on where it stopped (finished tasks are skipped, failed ones are retried);
  * every task prints "[done/total] %  | what | elapsed | ETA" and rewrites enrich_progress.txt (open it any time);
  * pokemontcg.io timeouts are retried 3 times before a set is marked failed;
  * one bad set never stops the run;
  * on Windows the PC is asked not to idle-sleep while it runs.

    python manage.py enrich_all_tracked                 # start, or resume where it stopped
    python manage.py enrich_all_tracked --status        # just show progress, run nothing
    python manage.py enrich_all_tracked --restart       # throw the saved progress away and begin again
    python manage.py enrich_all_tracked --era-from BW   # narrower run
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from io import StringIO

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connection, OperationalError, InterfaceError
from django.db.models import Count

from products.models import PokemonProduct, CardSet
from products.management.commands.enrich_only import SET_ID_MAP
from products.management.commands.enrich_bulbapedia import BULBA_SETS
from products.management.commands.enrich_serebii import SEREBII_SLUGS
from products.management.commands import enrich_mega as em

STATE_FILE = "enrich_progress.json"
TEXT_FILE = "enrich_progress.txt"
PTCGIO_TRIES = 3
PTCGIO_WAIT = 20  # seconds between tries


def ascii_safe(s):
    return (s or "").encode("ascii", "replace").decode()


def fmt_td(seconds):
    return str(timedelta(seconds=int(max(seconds, 0))))


def blank_artists():
    qs = PokemonProduct.objects.exclude(supertype="Sealed")
    return qs.filter(artist="").count(), qs.count()


class Command(BaseCommand):
    help = "Full enrichment with a progress tracker; resumable (see module docstring)."

    def add_arguments(self, parser):
        parser.add_argument("--era-from", default="WotC")
        parser.add_argument("--status", action="store_true", help="Show saved progress and exit.")
        parser.add_argument("--restart", action="store_true", help="Discard saved progress and start again.")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--skip-ptcgio", action="store_true")
        parser.add_argument("--skip-bulbapedia", action="store_true")
        parser.add_argument("--skip-serebii", action="store_true")
        parser.add_argument("--overwrite-fields", default="pokedex_number,ability_type")

    # -- state ------------------------------------------------------------
    def load_state(self):
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"started": datetime.now().isoformat(timespec="seconds"), "tasks": {}}

    def save_state(self):
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=1)

    def write_text(self, plan, current=""):
        done = sum(1 for k in plan if self.state["tasks"].get(k, {}).get("status") == "ok")
        failed = [k for k in plan if self.state["tasks"].get(k, {}).get("status") == "failed"]
        total = len(plan)
        lines = [
            f"Enrichment progress  (updated {datetime.now():%Y-%m-%d %H:%M:%S})",
            f"Done {done}/{total}  ({100 * done // max(total, 1)}%)   Failed {len(failed)}",
            f"Now: {current or '-'}",
            "",
        ]
        if failed:
            lines.append("Failed (will be retried next run): " + ", ".join(failed))
        with open(TEXT_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    # -- keep Windows awake -------------------------------------------------
    def keep_awake(self, on):
        if sys.platform != "win32":
            return
        try:
            import ctypes
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED if on else ES_CONTINUOUS)
        except Exception:
            pass

    # -- plan -------------------------------------------------------------
    def build_plan(self, o):
        ef = o["era_from"]
        if ef not in em.ERA_CODES_NEW_TO_OLD:
            raise SystemExit(f"--era-from must be one of {em.ERA_CODES_NEW_TO_OLD}")
        eras = em.ERA_CODES_NEW_TO_OLD[:em.ERA_CODES_NEW_TO_OLD.index(ef) + 1]
        sets = list(CardSet.objects.filter(era__code__in=eras).values_list("code", flat=True))
        plan = []  # ordered task keys
        if not o["skip_ptcgio"]:
            plan += [f"ptcgio:{c}" for c in sets if c in SET_ID_MAP]
        if not o["skip_bulbapedia"]:
            plan += [f"bulba:{c}" for c in sets if c in BULBA_SETS]
        if not o["skip_serebii"]:
            plan += [f"serebii:{c}" for c in sets if c in SEREBII_SLUGS]
        plan += ["twins", "evolves_to"]
        return sets, plan

    # -- one task -----------------------------------------------------------
    def run_task(self, key, sets, o):
        kind, _, code = key.partition(":")
        dry = o["dry_run"]
        buf = StringIO()
        if kind == "ptcgio":
            for attempt in range(1, PTCGIO_TRIES + 1):
                buf = StringIO()
                call_command("enrich_only", code, dry_run=dry, stdout=buf)
                if "No cards returned or timeout" not in buf.getvalue():
                    break
                if attempt < PTCGIO_TRIES:
                    self.stdout.write(f"    pokemontcg.io timed out for {code} (try {attempt}/{PTCGIO_TRIES}); waiting {PTCGIO_WAIT}s...")
                    time.sleep(PTCGIO_WAIT)
            out = buf.getvalue()
            if "No cards returned or timeout" in out:
                raise RuntimeError("pokemontcg.io timed out 3 times")
        elif kind == "bulba":
            call_command("enrich_bulbapedia", code, dry_run=dry, overwrite_fields=o["overwrite_fields"], stdout=buf)
        elif kind == "serebii":
            call_command("enrich_serebii", code, dry_run=dry, stdout=buf)
        elif kind == "twins":
            m = em.Command(); m.stdout = buf
            m.fill_from_twins(sets, dry)
        elif kind == "evolves_to":
            m = em.Command(); m.stdout = buf
            m.fill_evolves_to(sets, dry)
        out = buf.getvalue()
        # Keep only the useful summary lines.
        keep = [ln.strip() for ln in out.splitlines()
                if re.search(r"Match:|Updated:|Cards to enrich|filled|Not found|MAPPING FAILED|No DB", ln)]
        return " | ".join(keep[:3])

    # -- main ---------------------------------------------------------------
    def handle(self, *args, **o):
        if o["restart"] and os.path.exists(STATE_FILE):
            os.remove(STATE_FILE)
            self.stdout.write("Saved progress cleared.")
        self.state = self.load_state()
        sets, plan = self.build_plan(o)
        tasks = self.state["tasks"]
        done = sum(1 for k in plan if tasks.get(k, {}).get("status") == "ok")
        failed = [k for k in plan if tasks.get(k, {}).get("status") == "failed"]

        if o["status"]:
            self.stdout.write(f"Started {self.state['started']}")
            self.stdout.write(f"Done {done}/{len(plan)} ({100 * done // max(len(plan), 1)}%), failed {len(failed)}")
            if failed:
                self.stdout.write("Failed: " + ", ".join(failed))
            b, t = blank_artists()
            self.stdout.write(f"Blank artists now: {b} of {t}")
            return

        b0, t0 = blank_artists()
        self.stdout.write(f"{len(sets)} sets, {len(plan)} tasks. Already done: {done}. Blank artists now: {b0} of {t0}.")
        if done:
            self.stdout.write("Resuming -- finished tasks are skipped.")
        self.stdout.write(f"Progress is also written to {TEXT_FILE}\n")

        self.keep_awake(True)
        t_start = time.time()
        ran = 0
        try:
            for key in plan:
                if tasks.get(key, {}).get("status") == "ok":
                    continue
                elapsed = time.time() - t_start
                remaining = sum(1 for k in plan if tasks.get(k, {}).get("status") != "ok")
                eta = (elapsed / ran) * remaining if ran else 0
                done_now = len(plan) - remaining
                self.stdout.write(
                    f"[{done_now + 1}/{len(plan)}] {100 * done_now // len(plan):>3}%  {key:<18} "
                    f"elapsed {fmt_td(elapsed)}  ETA ~{fmt_td(eta) if ran else '...'}")
                self.write_text(plan, current=key)
                t0_task = time.time()
                try:
                    # The DB connection dies when the laptop sleeps / the network blips ("server closed the
                    # connection unexpectedly"). Drop it before every task so Django reconnects fresh, and retry
                    # once more on a connection error.
                    connection.close()
                    try:
                        summary = self.run_task(key, sets, o)
                    except (OperationalError, InterfaceError):
                        self.stdout.write("    database connection dropped -- reconnecting and retrying...")
                        connection.close()
                        time.sleep(10)
                        summary = self.run_task(key, sets, o)
                    tasks[key] = {"status": "ok", "at": datetime.now().isoformat(timespec="seconds"), "info": ascii_safe(summary)}
                    if summary:
                        self.stdout.write("    " + ascii_safe(summary))
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    tasks[key] = {"status": "failed", "at": datetime.now().isoformat(timespec="seconds"), "info": ascii_safe(str(e))[:200]}
                    self.stdout.write(self.style.WARNING(f"    FAILED: {ascii_safe(str(e))[:150]} (will retry on next run)"))
                ran += 1
                self.save_state()
        except KeyboardInterrupt:
            self.save_state()
            self.stdout.write(self.style.WARNING("\nStopped. Progress saved -- run the same command to resume."))
            self.keep_awake(False)
            return
        finally:
            self.keep_awake(False)

        self.write_text(plan, current="finished")
        connection.close()
        b1, t1 = blank_artists()
        failed = [k for k in plan if tasks.get(k, {}).get("status") == "failed"]
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write(self.style.SUCCESS(f"FINISHED in {fmt_td(time.time() - t_start)} (this session)."))
        self.stdout.write(f"Blank artists: {b0} -> {b1} (of {t1})")
        if failed:
            self.stdout.write(f"{len(failed)} task(s) failed: {', '.join(failed)}")
            self.stdout.write("Run the same command again to retry just those.")
