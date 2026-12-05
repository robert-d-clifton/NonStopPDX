from django.core.management.base import BaseCommand, CommandError

from routes.models import Route
from sync import swim_summary


class Command(BaseCommand):
    help = ("Summarize the SWIM collector's files in data/swim into the days, times and aircraft each route flew, "
            "and compare that with the active routes. Writes the full summary to data/raw/swim/.")

    def handle(self, *args, **options):
        listed = [
            {"iata": r.destination.iata, "airline": r.airline.name, "kind": r.kind,
             "begins": r.begins, "resumes": r.resumes}
            for r in Route.objects.filter(active=True).select_related("destination", "airline")
        ]
        if not listed:
            raise CommandError("No active routes in the database yet. Run sync_routes first.")
        try:
            summary = swim_summary.run(listed)
        except SystemExit as exc:  # the summary helpers exit with a readable message
            raise CommandError(str(exc)) from None
        self.stdout.write(swim_summary.report(summary))
        self.stdout.write(self.style.SUCCESS(f"\nWrote {summary['file']}"))
