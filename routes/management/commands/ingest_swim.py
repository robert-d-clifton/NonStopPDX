from django.core.management.base import BaseCommand

from routes.flights import ingest


class Command(BaseCommand):
    help = ("Load the SWIM collector's day files in data/swim into Flight rows, match them to routes, "
            "flag unmatched ones for review and update each route's last flown date. Reads only the files "
            "changed since the last good run, unless --all.")

    def add_arguments(self, parser):
        parser.add_argument("--all", action="store_true", help="Reread every day file")

    def handle(self, *args, **options):
        run = ingest(everything=options["all"])
        self.stdout.write(run.message)
        for w in run.warnings:
            self.stderr.write(w)
