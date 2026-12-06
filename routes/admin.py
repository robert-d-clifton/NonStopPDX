from django.contrib import admin

from .flights import check_for, coverage_start, load_aircraft, portland_today
from .models import Airline, Airport, Flight, FlightToReview, Override, Route, SyncRun, WeeklySnapshot
from sync.swim_summary import load_checks


class RouteInline(admin.TabularInline):
    model = Route
    extra = 0
    fields = ["airline", "kind", "begins", "resumes", "ends", "source", "kind_source", "active"]
    autocomplete_fields = ["airline"]


@admin.register(Airport)
class AirportAdmin(admin.ModelAdmin):
    list_display = ["iata", "city", "country", "region", "distance_mi", "is_destination"]
    list_filter = ["is_destination", "country"]
    search_fields = ["iata", "city", "name"]
    inlines = [RouteInline]


@admin.register(Airline)
class AirlineAdmin(admin.ModelAdmin):
    search_fields = ["name"]


@admin.register(Route)
class RouteAdmin(admin.ModelAdmin):
    list_display = ["destination", "airline", "kind", "begins", "resumes", "source", "kind_source", "active", "last_seen",
                    "last_flown_on", "flight_check"]
    list_filter = ["active", "kind", "source", "airline"]

    def get_queryset(self, request):
        self._today, self._since = portland_today(), coverage_start()
        self._not_visible = load_checks()["not_visible"]
        return super().get_queryset(request).select_related("destination", "airline__parent")

    @admin.display(description="Flight tracking")
    def flight_check(self, route):
        c = check_for(route, self._today, self._since, self._not_visible)
        return f"{c.text} (flagged for review)" if c.state == "stale" else c.text
    search_fields = ["destination__iata", "destination__city", "airline__name"]
    autocomplete_fields = ["destination", "airline"]


@admin.register(Override)
class OverrideAdmin(admin.ModelAdmin):
    list_display = ["action", "iata", "airline", "kind", "resumes", "review_by", "reason"]
    list_filter = ["action"]
    search_fields = ["iata", "airline", "reason"]
    fieldsets = [
        (None, {
            "fields": ["action", "iata", "city", "airline", "kind", "resumes", "reason", "added", "review_by", "note"],
            "description": "data/overrides.json is the source of truth. After changing overrides here, "
                           "run manage.py export_overrides and commit the file, or the next import will undo the change.",
        }),
    ]


@admin.register(SyncRun)
class SyncRunAdmin(admin.ModelAdmin):
    list_display = ["kind", "started_at", "ok", "revision", "destinations", "routes", "dropped"]
    list_filter = ["kind", "ok"]
    readonly_fields = [f.name for f in SyncRun._meta.fields]


@admin.register(WeeklySnapshot)
class WeeklySnapshotAdmin(admin.ModelAdmin):
    list_display = ["airport", "week_start", "departures", "source"]
    list_filter = ["week_start"]
    search_fields = ["airport__iata", "airport__city"]


class MatchedFilter(admin.SimpleListFilter):
    title = "matched"
    parameter_name = "matched"

    def lookups(self, request, model_admin):
        return [("yes", "Matches a route"), ("no", "No route")]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(route__isnull=False)
        if self.value() == "no":
            return queryset.filter(route__isnull=True)
        return queryset


class FlightAdminBase(admin.ModelAdmin):
    list_display = ["local_date", "callsign", "direction", "airport_code", "airline", "aircraft_name", "departed_at",
                    "cancelled", "route", "review"]
    list_filter = ["direction", "review", "cancelled", "airline"]
    search_fields = ["callsign", "airport_code", "source_ref"]
    date_hierarchy = "local_date"
    readonly_fields = [f.name for f in Flight._meta.fields]
    list_select_related = ["airline", "route__destination", "route__airline"]

    def has_add_permission(self, request):
        return False

    @admin.display(description="Aircraft")
    def aircraft_name(self, flight):
        known = getattr(self, "_aircraft", None)
        if known is None:
            known = self._aircraft = load_aircraft()
        return known.get(flight.aircraft, {}).get("name", flight.aircraft)


@admin.register(Flight)
class FlightAdmin(FlightAdminBase):
    list_filter = [MatchedFilter, *FlightAdminBase.list_filter]


@admin.register(FlightToReview)
class FlightToReviewAdmin(FlightAdminBase):
    """The review list: nothing here reaches the site on its own."""

    def get_queryset(self, request):
        return super().get_queryset(request).filter(route__isnull=True)
