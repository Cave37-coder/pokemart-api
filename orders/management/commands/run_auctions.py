"""Runs everything auction-related that is due: close ended auctions, 11th-hour payment reminders, payment
defaults -> next bidder. Run every 5 minutes by a Railway cron service (railway.auctions.toml). Safe to run any time."""
from django.core.management.base import BaseCommand

from orders import auctions


class Command(BaseCommand):
    help = "Close due auctions, send payment reminders, chase unpaid winners."

    def handle(self, *a, **o):
        auctions.tick(force=True)
        self.stdout.write("auctions tick done")
