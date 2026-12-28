import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from courriels.worker import tick


class Command(BaseCommand):
    help = "Synchroniser les boîtes autorisées sans dépendre du chat."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **kwargs):
        while True:
            close_old_connections()
            tick()
            if kwargs["once"]:
                return
            time.sleep(5)
