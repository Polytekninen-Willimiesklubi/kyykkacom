import typing as t
from datetime import datetime

from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import path

from kyykka import models
from kyykka.admin_forms import MatchImportForm, SeasonAccoladeForm
from kyykka.match_import import (
    exclude_existing_match_rows,
    find_existing_match_lines,
    parse_match_file,
    summarize_match_rows,
)

# Register your models here.


class RegistrationDateFilter(admin.DateFieldListFilter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.title = "When registered"


class CustomUserAdmin(UserAdmin):
    list_display = (*UserAdmin.list_display, "date_joined")
    list_filter = (*UserAdmin.list_filter, ("date_joined", RegistrationDateFilter))


admin.site.unregister(User)
admin.site.register(User, CustomUserAdmin)


class PlayersInTeamInline(admin.TabularInline):
    """
    This is required to display PlayersInTeam at the admin panel,
    because the "through" attribute is used with the Team players ManyToManyField
    """

    model = models.PlayersInTeam
    extra = 1


class TeamsInSeasonInline(admin.TabularInline):
    model = models.TeamsInSeason
    extra = 1


class ThrowsInMatchInline(admin.TabularInline):
    model = models.Throw
    fields = ["player", "score_first", "score_second", "score_third", "score_fourth"]
    can_delete = False
    extra = 0

    def has_add_permission(self, request, obj) -> t.Literal[False]:
        return False


class TeamsInSeasonAdmin(admin.ModelAdmin):
    inlines = (TeamsInSeasonInline,)


class PlayersInTeamAdmin(admin.ModelAdmin):
    search_fields = ["current_abbreviation"]
    inlines = (PlayersInTeamInline,)


class PlayerSearchAdmin(admin.ModelAdmin):
    search_fields = [
        "team_season__current_abbreviation",
        "team_season__season__year",
        "player__first_name",
        "player__last_name",
    ]


class ThrowsAdmin(admin.ModelAdmin):
    search_fields = [
        "home_team__current_abbreviation",
        "away_team__current_abbreviation",
    ]
    inlines = (ThrowsInMatchInline,)


def season_end_accolades(request, season_id: int | None = None):
    season = None
    initial = {}
    if season_id is None:
        try:
            current_season = models.CurrentSeason.objects.first()
            if current_season is None:
                messages.error(request, "No current season set.")
                return redirect("admin:index")
            season = current_season.season
        except models.CurrentSeason.DoesNotExist:
            messages.error(request, "No current season set.")
            return redirect("admin:index")
    else:
        try:
            season = models.Season.objects.get(id=season_id)
        except models.Season.DoesNotExist:
            messages.error(request, f"Season '{season_id}' not found.")
            return redirect("admin:index")

    initial["season_id"] = season.pk

    # Mapping of form field names to their labels for accolade matching
    label_to_field = {
        "KCK Ahti": "kck_ahti",
        "Vuoden Kyykkääjä": "player_of_the_year",
        "Vuoden nais-/mieskyykkääjä": "opposite_genre_poy",
        "Vuoden Tulokas": "best_newcomer",
        "Vuoden Viimeistelijä": "best_finisher",
        "Pudotuspelien Paras": "best_playoff_player",
        "Runkosarjan Paras": "best_bracket_player",
        "Haukikuningas/-tar": "pike_king",
        "Vuoden MVP": "mvp",
        "Vuoden Kuusenkaataja": "evergreen_cutter",
        "Henkkari-Cupin Voittaja": "individual_tournament_winner",
        "Henkkari-Cupin Finalisti": "individual_tournament_finalist",
        "Liigamestari": "champion",
        "Hopea mitallisti": "runner_up",
        "Pronssi mitallisti": "third_place",
        "Neljäs sija": "fourth_place",
        "SuperWeekend-Cupin Voittaja": "super_weekend_winner",
        "SuperWeekend-Cupin Finalisti": "super_weekend_second",
        "Runkosarjan voittaja": "bracket_stage_winner",
    }
    player_accolades = models.PlayerAccolade.objects.filter(season=season)

    for player_accolade in player_accolades:
        if player_accolade.accolade.name == "Henkkari-Cup":
            if player_accolade.placement == 1:
                initial["individual_tournament_winner"] = player_accolade.player.pk
            elif player_accolade.placement == 2:
                initial["individual_tournament_finalist"] = player_accolade.player.pk
        elif player_accolade.accolade.name in label_to_field:
            initial[label_to_field[player_accolade.accolade.name]] = (
                player_accolade.player.pk
            )
        else:
            continue

    team_accolades = models.TeamAccolade.objects.filter(season=season)
    # Set the initial values if are accolades already setted for this season
    for team_accolade in team_accolades:
        if team_accolade.team is None:
            # Unknown team, skip
            continue
        if team_accolade.accolade.name == "Liigamestaruus":
            if team_accolade.placement == 1:
                initial["champion"] = team_accolade.team.pk
            elif team_accolade.placement == 2:
                initial["runner_up"] = team_accolade.team.pk
            elif team_accolade.placement == 3:
                initial["third_place"] = team_accolade.team.pk
            elif team_accolade.placement == 4:
                initial["fourth_place"] = team_accolade.team.pk

            elif team_accolade.placement == 8:
                if "top8" not in initial:
                    initial["top8"] = []
                initial["top8"].append(team_accolade.team.pk)
            elif team_accolade.placement == 16:
                if "top16" not in initial:
                    initial["top16"] = []
                initial["top16"].append(team_accolade.team.pk)
        elif team_accolade.accolade.name == "SuperWeekend-Cup":
            if team_accolade.placement == 1:
                initial["super_weekend_winner"] = team_accolade.team.pk
            elif team_accolade.placement == 2:
                initial["super_weekend_second"] = team_accolade.team.pk
        elif team_accolade.accolade.name == "Runkosarjamestaruus":
            if team_accolade.placement == 1:
                initial["bracket_stage_winner"] = team_accolade.team.pk

    form = SeasonAccoladeForm(request.POST or None, initial=initial)

    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            # Create reverse mapping from field names to accolade names
            field_to_label = {v: k for k, v in label_to_field.items()}

            # ===== PROCESS PLAYER ACCOLADES =====
            player_fields = [
                "kck_ahti",
                "player_of_the_year",
                "opposite_genre_poy",
                "best_newcomer",
                "best_finisher",
                "best_playoff_player",
                "best_bracket_player",
                "pike_king",
                "mvp",
                "evergreen_cutter",
                "individual_tournament_winner",
                "individual_tournament_finalist",
            ]

            for field_name in player_fields:
                posted_player = form.cleaned_data.get(field_name)
                accolade_name = field_to_label.get(field_name)

                if not accolade_name:
                    continue

                placement = None
                if accolade_name.startswith("Henkkari-Cupin"):
                    if accolade_name.endswith("Voittaja"):
                        placement = 1
                    elif accolade_name.endswith("Finalisti"):
                        placement = 2
                    accolade_name = "Henkkari-Cup"
                print(
                    "Processing field:",
                    field_name,
                    "Accolade:",
                    accolade_name,
                    "Placement:",
                    placement,
                )
                accolade = models.Accolade.objects.get(name=accolade_name)
                existing_accolade = models.PlayerAccolade.objects.filter(
                    season=season, accolade=accolade, placement=placement
                ).first()

                if posted_player:
                    # Data was posted - create or update

                    if existing_accolade:
                        # Update if player changed
                        if existing_accolade.player.pk != posted_player:
                            existing_accolade.player = posted_player
                            existing_accolade.save()
                    else:
                        # Create new
                        models.PlayerAccolade.objects.create(
                            season=season,
                            accolade=accolade,
                            player=posted_player,
                            placement=placement,
                        )
                else:
                    # No data posted - delete if exists
                    if existing_accolade:
                        existing_accolade.delete()

            # ===== PROCESS TEAM ACCOLADES =====
            # Handle single-selection team fields (champion, runner_up, etc.)
            single_team_fields = {
                "champion": (1, "Liigamestaruus"),
                "runner_up": (2, "Liigamestaruus"),
                "third_place": (3, "Liigamestaruus"),
                "fourth_place": (4, "Liigamestaruus"),
                "super_weekend_winner": (1, "SuperWeekend-Cup"),
                "super_weekend_second": (2, "SuperWeekend-Cup"),
                "bracket_stage_winner": (1, "Runkosarjamestaruus"),
            }

            for field_name, (placement, accolade_name) in single_team_fields.items():
                posted_team = form.cleaned_data.get(field_name)
                accolade = models.Accolade.objects.get(name=accolade_name)
                existing_accolade = models.TeamAccolade.objects.filter(
                    season=season, accolade=accolade, placement=placement
                ).first()

                if posted_team:
                    # Data was posted - create or update
                    if existing_accolade:
                        # Update if team changed
                        if (
                            not existing_accolade.team
                            or existing_accolade.team.pk != posted_team
                        ):
                            existing_accolade.team = posted_team
                            existing_accolade.save()
                    else:
                        models.TeamAccolade.objects.create(
                            season=season,
                            accolade=accolade,
                            team=posted_team,
                            placement=placement,
                        )
                else:
                    # No data posted - delete if exists
                    if existing_accolade:
                        existing_accolade.delete()

            # Handle multi-selection team fields (top8, top16)
            multi_team_fields = {
                "top8": (8, "Liigamestaruus"),
                "top16": (16, "Liigamestaruus"),
            }

            for field_name, (placement, accolade_name) in multi_team_fields.items():
                posted_teams = form.cleaned_data.get(field_name, [])
                accolade = models.Accolade.objects.get(name=accolade_name)
                existing_accolades = models.TeamAccolade.objects.filter(
                    season=season, accolade=accolade, placement=placement
                )

                # Convert to set of IDs for comparison
                posted_ids_set = set(int(team.pk) for team in posted_teams)
                existing_ids_set = set(
                    existing_accolades.values_list("team_id", flat=True)
                )

                # Delete accolades that are no longer in posted data
                to_delete = existing_ids_set - posted_ids_set
                if to_delete:
                    existing_accolades.filter(team_id__in=to_delete).delete()

                # Create new accolades
                to_create = posted_ids_set - existing_ids_set
                for team_id in to_create:
                    team = models.TeamsInSeason.objects.get(pk=team_id)
                    models.TeamAccolade.objects.create(
                        season=season, accolade=accolade, team=team, placement=placement
                    )

        messages.success(request, "Accolades saved successfully!")
        return redirect("admin:index")

    context = dict(
        admin.site.each_context(request),
        form=form,
        title=f"Kauden {season.year} Palkinnot ja Kunnianosoitukset",
    )
    return render(request, "admin/season_accolades_form.html", context)


MATCH_IMPORT_SESSION_KEY = "match_import_preview"


def match_bulk_import(request: HttpRequest) -> HttpResponse:
    form = MatchImportForm(request.POST or None, request.FILES or None)
    preview = None
    errors = []

    if request.method == "POST":
        action = request.POST.get("action", "preview")
        if action == "cancel":
            request.session.pop(MATCH_IMPORT_SESSION_KEY, None)
            messages.info(request, "Match import cancelled.")
            return redirect("admin:index")

        if action == "commit":
            staged = request.session.get(MATCH_IMPORT_SESSION_KEY)
            if not staged:
                messages.error(
                    request, "The preview expired. Please upload the file again."
                )
                return redirect("admin:match-bulk-import")

            try:
                season = models.Season.objects.get(pk=staged["season_id"])
            except models.Season.DoesNotExist:
                request.session.pop(MATCH_IMPORT_SESSION_KEY, None)
                messages.error(request, "The selected season no longer exists.")
                return redirect("admin:match-bulk-import")

            with transaction.atomic():
                existing_lines = set(find_existing_match_lines(staged["rows"], season))
                ignore_existing = staged.get("ignore_existing", False)
                rows_to_import = staged["rows"]
                if ignore_existing:
                    rows_to_import = [
                        row
                        for row in rows_to_import
                        if row["line"] not in existing_lines
                    ]
                season_teams = {
                    team.pk: team
                    for team in models.TeamsInSeason.objects.filter(season=season)
                }
                invalid_team_rows = [
                    row["line"]
                    for row in rows_to_import
                    if row["home_team_id"] not in season_teams
                    or row["away_team_id"] not in season_teams
                ]
                if (existing_lines and not ignore_existing) or invalid_team_rows:
                    errors.extend(
                        f"Row {line}: this match already exists in the selected season."
                        for line in sorted(existing_lines)
                        if not ignore_existing
                    )
                    errors.extend(
                        f"Row {line}: a team no longer belongs to the selected season."
                        for line in invalid_team_rows
                    )
                    preview = staged
                else:
                    if rows_to_import:
                        models.Match.objects.bulk_create(
                            [
                                models.Match(
                                    season=season,
                                    match_time=datetime.fromisoformat(
                                        row["match_time"]
                                    ),
                                    field=row["field"],
                                    home_team=season_teams[row["home_team_id"]],
                                    away_team=season_teams[row["away_team_id"]],
                                    match_type=models.MatchTypes.REGULAR_SEASON,
                                )
                                for row in rows_to_import
                            ]
                        )
                    request.session.pop(MATCH_IMPORT_SESSION_KEY, None)
                    skipped_count = staged.get("ignored_existing_count", 0)
                    if ignore_existing:
                        skipped_count += len(existing_lines)
                    if rows_to_import:
                        messages.success(
                            request,
                            f"Imported {len(rows_to_import)} matches. "
                            f"Skipped {skipped_count} existing matches.",
                        )
                    else:
                        messages.info(
                            request,
                            f"No new matches to import. "
                            f"Skipped {skipped_count} existing matches.",
                        )
                    return redirect("admin:index")
        elif form.is_valid():
            rows, errors = parse_match_file(
                request.FILES["file"],
                season=form.cleaned_data["season"],
                delimiter=form.cleaned_data["delimiter"],
                datetime_format=form.cleaned_data["datetime_format"],
                date_column=form.cleaned_data["date_column"],
                home_column=form.cleaned_data["home_column"],
                away_column=form.cleaned_data["away_column"],
                field_column=form.cleaned_data["field_column"],
                has_header=form.cleaned_data["has_header"],
                ignore_existing=form.cleaned_data["ignore_existing"],
            )
            if not errors:
                season = form.cleaned_data["season"]
                ignored_existing_count = 0
                if form.cleaned_data["ignore_existing"]:
                    rows, ignored_existing_count = exclude_existing_match_rows(
                        rows, season
                    )
                for row in rows:
                    row["display_time"] = datetime.fromisoformat(
                        row["match_time"]
                    ).strftime("%Y-%m-%d %H:%M:%S %Z")
                preview = {
                    "season": season.year,
                    "rows": rows,
                    "ignored_existing_count": ignored_existing_count,
                    "summary": summarize_match_rows(
                        rows,
                        models.TeamsInSeason.objects.filter(season=season).values_list(
                            "current_abbreviation", flat=True
                        ),
                    ),
                }
                request.session[MATCH_IMPORT_SESSION_KEY] = {
                    "season_id": season.pk,
                    "ignore_existing": form.cleaned_data["ignore_existing"],
                    **preview,
                }

    context = dict(
        admin.site.each_context(request),
        form=form,
        title="Bulk import matches",
        preview=preview,
        errors=errors,
    )
    return render(request, "admin/match_bulk_import.html", context)


admin.site.register(models.TeamsInSeason, PlayersInTeamAdmin)
admin.site.register(models.Team)
admin.site.register(models.Season, TeamsInSeasonAdmin)
admin.site.register(models.PlayersInTeam, PlayerSearchAdmin)
admin.site.register(models.Match, ThrowsAdmin)
admin.site.register(models.Throw)
admin.site.register(models.CurrentSeason)
admin.site.register(models.SuperWeekend)
admin.site.register(models.News)
admin.site.register(models.ExtraBracketStagePlacement)
admin.site.register(models.Accolade)
admin.site.register(models.TeamAccolade)
admin.site.register(models.PlayerAccolade)
admin.site.register(models.PairAccolade)


get_urls = admin.site.get_urls


def custom_get_urls():
    urls = get_urls()
    custom_urls = [
        path(
            "match-bulk-import/",
            admin.site.admin_view(match_bulk_import),
            name="match-bulk-import",
        ),
        path(
            "season-end-accolades/",
            admin.site.admin_view(season_end_accolades),
            name="season-end-accolades",
        ),
        path(
            "season-end-accolades/<int:season_id>/",
            admin.site.admin_view(season_end_accolades),
            name="season-end-accolades-with-id",
        ),
    ]
    return custom_urls + urls


admin.site.get_urls = custom_get_urls  # pyright: ignore[reportAttributeAccessIssue]
