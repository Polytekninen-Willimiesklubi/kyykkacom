# Create your tests here.
from io import StringIO

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import TestCase

from kyykka.match_import import parse_match_file
from kyykka.models import (
    Accolade,
    CurrentSeason,
    GameResult,
    Match,
    MatchTypes,
    Season,
    TeamAccolade,
    TeamsInSeason,
    Throw,
)


class SeedDemoDataCommandTests(TestCase):
    def test_creates_complete_season_and_refuses_to_overwrite_it(self):
        output = StringIO()
        call_command(
            "seed_demo_data",
            seasons=1,
            teams=8,
            players_per_team=4,
            start_year=2098,
            seed=15,
            stdout=output,
        )

        season = Season.objects.get(year="2098")
        matches = Match.objects.filter(season=season)
        regular_matches = matches.filter(match_type=MatchTypes.REGULAR_SEASON)
        playoff_matches = matches.filter(post_season=True)

        self.assertEqual(TeamsInSeason.objects.filter(season=season).count(), 8)
        self.assertEqual(regular_matches.count(), 28)
        self.assertEqual(playoff_matches.count(), 8)
        self.assertEqual(
            playoff_matches.filter(match_type=MatchTypes.QUARTERFINAL).count(), 4
        )
        self.assertEqual(
            playoff_matches.filter(match_type=MatchTypes.SEMIFINAL).count(), 2
        )
        self.assertEqual(playoff_matches.filter(match_type=MatchTypes.FINAL).count(), 1)
        self.assertEqual(
            playoff_matches.filter(match_type=MatchTypes.BRONZE).count(), 1
        )
        self.assertFalse(matches.filter(is_validated=False).exists())
        self.assertFalse(matches.filter(result=GameResult.NOT_PLAYED).exists())
        self.assertEqual(Throw.objects.filter(match__season=season).count(), 36 * 16)
        self.assertFalse(
            Throw.objects.filter(match__season=season, player__isnull=True).exists()
        )
        self.assertEqual(
            TeamsInSeason.objects.filter(
                season=season, bracket_placement__isnull=False
            ).count(),
            8,
        )
        self.assertTrue(CurrentSeason.objects.filter(season=season).exists())

        championship = Accolade.objects.get(name="Liigamestaruus")
        self.assertEqual(
            TeamAccolade.objects.filter(
                season=season, accolade=championship, placement=1
            ).count(),
            1,
        )
        self.assertEqual(
            TeamAccolade.objects.filter(season=season, accolade=championship).count(),
            4,
        )

        seen_throw_values = set()
        for match in matches:
            for team, first_score, second_score in (
                (
                    match.home_team,
                    match.home_first_round_score,
                    match.home_second_round_score,
                ),
                (
                    match.away_team,
                    match.away_first_round_score,
                    match.away_second_round_score,
                ),
            ):
                for round_number, match_score in ((1, first_score), (2, second_score)):
                    throws = Throw.objects.filter(
                        match=match, team=team, throw_round=round_number
                    ).order_by("throw_turn")
                    scores_made = 0
                    extra_throws = 0
                    all_scores_cleared = False
                    for throw in throws:
                        for value in (
                            throw.score_first,
                            throw.score_second,
                            throw.score_third,
                            throw.score_fourth,
                        ):
                            assert value is not None
                            seen_throw_values.add(value)
                            if all_scores_cleared:
                                self.assertEqual(value, "e")
                            elif value == "e":
                                self.fail("Extra throws must follow 40 made scores.")
                            elif value.isdigit():
                                scores_made += int(value)
                                if scores_made == 40:
                                    all_scores_cleared = True
                                self.assertLessEqual(scores_made, 40)
                            elif value not in ("h",):
                                self.fail(f"Unexpected throw score: {value!r}")

                            if value == "e":
                                extra_throws += 1

                    self.assertEqual(match_score, 80 - scores_made * 2 - extra_throws)

            assert match.home_first_round_score is not None
            assert match.home_second_round_score is not None
            assert match.away_first_round_score is not None
            assert match.away_second_round_score is not None
            home_total = match.home_first_round_score + match.home_second_round_score
            away_total = match.away_first_round_score + match.away_second_round_score
            expected_result = (
                GameResult.HOME_WIN
                if home_total < away_total
                else GameResult.AWAY_WIN
                if home_total > away_total
                else GameResult.DRAW
            )
            self.assertEqual(match.result, expected_result)

        self.assertTrue({"0", "h", "e"}.issubset(seen_throw_values))

        match_count = matches.count()
        with self.assertRaises(CommandError):
            call_command(
                "seed_demo_data",
                seasons=1,
                teams=8,
                players_per_team=4,
                start_year=2098,
                seed=15,
                stdout=StringIO(),
            )
        self.assertEqual(Match.objects.filter(season=season).count(), match_count)


class CreateDemoAdminCommandTests(TestCase):
    def test_creates_admin_user_with_development_credentials(self):
        call_command("create_demo_admin")

        admin = User.objects.get(username="admin")
        self.assertTrue(admin.is_superuser)
        self.assertTrue(admin.is_staff)
        self.assertTrue(admin.check_password("admin"))

    def test_refuses_to_change_an_existing_user(self):
        existing_user = User.objects.create_user("admin", password="original")

        with self.assertRaises(CommandError):
            call_command("create_demo_admin")

        existing_user.refresh_from_db()
        self.assertFalse(existing_user.is_superuser)
        self.assertTrue(existing_user.check_password("original"))


class MatchImportTests(TestCase):
    def setUp(self):
        self.season = models.Season.objects.create(year="2023")
        self.home_team = models.Team.objects.create(name="Home team", abbreviation="H")
        self.away_team = models.Team.objects.create(name="Away team", abbreviation="A")
        models.TeamsInSeason.objects.create(
            season=self.season,
            team=self.home_team,
            current_name="Home team",
            current_abbreviation="H",
        )
        models.TeamsInSeason.objects.create(
            season=self.season,
            team=self.away_team,
            current_name="Away team",
            current_abbreviation="A",
        )

    def parse(self, content, **overrides):
        options = {
            "season": self.season,
            "delimiter": ",",
            "datetime_format": "%Y-%m-%d %H:%M:%S",
            "date_column": 0,
            "home_column": 1,
            "away_column": 2,
            "field_column": 3,
            "has_header": False,
        }
        options.update(overrides)
        uploaded_file = SimpleUploadedFile("matches.csv", content.encode("utf-8"))
        return parse_match_file(uploaded_file, **options)

    def test_parses_rows_with_custom_delimiter_and_column_mapping(self):
        rows, errors = self.parse(
            "H;2023-02-22 17:00;A;2\n",
            delimiter=";",
            datetime_format="%Y-%m-%d %H:%M",
            date_column=1,
            home_column=0,
            away_column=2,
            field_column=3,
        )

        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["home_abbreviation"], "H")
        self.assertEqual(rows[0]["away_abbreviation"], "A")
        self.assertEqual(rows[0]["field"], 2)

    def test_rejects_year_mismatch_and_unknown_team(self):
        rows, errors = self.parse("2024-02-22 17:00:00,H,missing,2\n")

        self.assertEqual(rows, [])
        self.assertTrue(
            any("does not match selected season" in error for error in errors)
        )

    def test_rejects_match_that_already_exists(self):
        home_team = models.TeamsInSeason.objects.get(current_abbreviation="H")
        away_team = models.TeamsInSeason.objects.get(current_abbreviation="A")
        models.Match.objects.create(
            season=self.season,
            match_time="2023-02-22T17:00:00+02:00",
            home_team=home_team,
            away_team=away_team,
            field=2,
        )

        rows, errors = self.parse("2023-02-22 17:00:00,H,A,2\n")

        self.assertEqual(len(rows), 1)
        self.assertTrue(any("already exists" in error for error in errors))


from kyykka import models


class MatchImportTests(TestCase):
    def setUp(self):
        self.season = models.Season.objects.create(year="2023")
        self.home_team = models.Team.objects.create(name="Home team", abbreviation="H")
        self.away_team = models.Team.objects.create(name="Away team", abbreviation="A")
        models.TeamsInSeason.objects.create(
            season=self.season,
            team=self.home_team,
            current_name="Home team",
            current_abbreviation="H",
        )
        models.TeamsInSeason.objects.create(
            season=self.season,
            team=self.away_team,
            current_name="Away team",
            current_abbreviation="A",
        )

    def parse(self, content, **overrides):
        options = {
            "season": self.season,
            "delimiter": ",",
            "datetime_format": "%Y-%m-%d %H:%M:%S",
            "date_column": 0,
            "home_column": 1,
            "away_column": 2,
            "field_column": 3,
            "has_header": False,
        }
        options.update(overrides)
        uploaded_file = SimpleUploadedFile("matches.csv", content.encode("utf-8"))
        return parse_match_file(uploaded_file, **options)

    def test_parses_rows_with_custom_delimiter_and_column_mapping(self):
        rows, errors = self.parse(
            "H;2023-02-22 17:00;A;2\n",
            delimiter=";",
            datetime_format="%Y-%m-%d %H:%M",
            date_column=1,
            home_column=0,
            away_column=2,
            field_column=3,
        )

        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["home_abbreviation"], "H")
        self.assertEqual(rows[0]["away_abbreviation"], "A")
        self.assertEqual(rows[0]["field"], 2)

    def test_rejects_year_mismatch_and_unknown_team(self):
        rows, errors = self.parse("2024-02-22 17:00:00,H,missing,2\n")

        self.assertEqual(rows, [])
        self.assertTrue(
            any("does not match selected season" in error for error in errors)
        )

    def test_rejects_match_that_already_exists(self):
        home_team = models.TeamsInSeason.objects.get(current_abbreviation="H")
        away_team = models.TeamsInSeason.objects.get(current_abbreviation="A")
        models.Match.objects.create(
            season=self.season,
            match_time="2023-02-22T17:00:00+02:00",
            home_team=home_team,
            away_team=away_team,
            field=2,
        )

        rows, errors = self.parse("2023-02-22 17:00:00,H,A,2\n")

        self.assertEqual(len(rows), 1)
        self.assertTrue(any("already exists" in error for error in errors))
