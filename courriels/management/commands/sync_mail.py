import logging
from threading import Event, Thread

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connections

from courriels.worker import tick


def run_loop(stop):
    log = logging.getLogger(__name__)
    log.info("Mail sync started")
    try:
        while not stop.is_set():
            try:
                close_old_connections()
                tick()
            except Exception as exc:
                log.error("Mail sync cycle failed (%s)", type(exc).__name__)
            stop.wait(5)
    finally:
        connections.close_all()


def start_background(stop):
    # A dedicated thread has its own ORM connection and never blocks DBOS admission.
    thread = Thread(target=run_loop, args=(stop,), name="planner-mail", daemon=True)
    thread.start()
    return thread


class Command(BaseCommand):
    help = "Synchroniser les boîtes autorisées sans dépendre du chat."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **kwargs):
        if kwargs["once"]:
            close_old_connections()
            tick()
            return
        run_loop(Event())
