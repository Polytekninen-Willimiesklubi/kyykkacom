import random
from datetime import datetime

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from kyykka.models import (
    Accolade,
    CurrentSeason,
    GameResult,
    Match,
    MatchTypes,
    PlacementOptions,
    Player,
    PlayerAccolade,
    PlayersInTeam,
    PlayoffFormat,
    Season,
    Team,
    TeamAccolade,
    TeamsInSeason,
    Throw,
)


class Command(BaseCommand):
    help = "Create a complete, synthetic multi-season dataset for local development."

    ROUND_START_POINTS = 80
    SCORES_TO_CLEAR = 40

    def add_arguments(self, parser):
        parser.add_argument("--seasons", type=int, default=3)
        parser.add_argument("--teams", type=int, default=12)
        parser.add_argument("--players-per-team", type=int, default=6)
        parser.add_argument(
            "--start-year", type=int, default=timezone.localdate().year - 2
        )
        parser.add_argument("--seed", type=int, default=2026)

    def handle(self, *args, **options):
        seasons_count = options["seasons"]
        team_count = options["teams"]
        roster_size = options["players_per_team"]
        first_year = options["start_year"]

        if seasons_count < 1:
            raise CommandError("--seasons must be at least 1.")
        if team_count < 8 or team_count % 2:
            raise CommandError("--teams must be an even number of at least 8.")
        if roster_size < 4:
            raise CommandError("--players-per-team must be at least 4.")
        if first_year < 1000 or first_year + seasons_count > 10000:
            raise CommandError(
                "--start-year and --seasons must produce four-digit years."
            )

        years = [str(year) for year in range(first_year, first_year + seasons_count)]
        team_names = [f"Demo Team {number:02d}" for number in range(1, team_count + 1)]
        usernames = [
            f"demo.player.{number:03d}"
            for number in range(1, team_count * roster_size + 1)
        ]

        with transaction.atomic():
            existing_years = list(
                Season.objects.filter(year__in=years).values_list("year", flat=True)
            )
            existing_teams = list(
                Team.objects.filter(name__in=team_names).values_list("name", flat=True)
            )
            existing_users = list(
                User.objects.filter(username__in=usernames).values_list(
                    "username", flat=True
                )
            )
            current_season_exists = CurrentSeason.objects.exists()
            if (
                existing_years
                or existing_teams
                or existing_users
                or current_season_exists
            ):
                conflicts = []
                if existing_years:
                    conflicts.append(f"season years: {', '.join(existing_years)}")
                if existing_teams:
                    conflicts.append(f"team names: {', '.join(existing_teams)}")
                if existing_users:
                    conflicts.append(f"usernames: {', '.join(existing_users)}")
                if current_season_exists:
                    conflicts.append("a current season is already configured")
                raise CommandError(
                    "Refusing to overwrite existing data ("
                    + "; ".join(conflicts)
                    + "). Choose a non-conflicting --start-year or remove the "
                    "conflicting demo data first."
                )

            rng = random.Random(options["seed"])
            users = self._create_users(team_count * roster_size)
            teams = self._create_teams(team_count)
            seasons = []

            for year in years:
                season = Season.objects.create(
                    year=year,
                    no_brackets=1,
                    playoff_format=PlayoffFormat.FIXED_8_TEAM_CUP,
                )
                seasons.append(season)
                team_seasons, rosters = self._create_season_teams(
                    season, teams, users, roster_size
                )
                ratings = {team.pk: rng.randint(0, 9) for team in team_seasons.values()}
                standings = self._play_regular_season(
                    season, team_seasons, rosters, ratings, rng
                )
                playoff_results = self._play_playoffs(
                    season,
                    team_seasons,
                    rosters,
                    ratings,
                    standings,
                    rng,
                )
                self._create_awards(season, team_seasons, rosters, rng, playoff_results)

            CurrentSeason.objects.create(season=seasons[-1])

        self.stdout.write(
            self.style.SUCCESS(
                f"Created {seasons_count} seasons ({years[0]}-{years[-1]}), "
                f"{team_count} teams per season, and "
                f"{seasons_count * (team_count * (team_count - 1) // 2 + 8)} matches."
            )
        )
        self.stdout.write(
            "Demo players can be viewed in the site; they use unusable passwords."
        )

    def _create_users(self, count):
        users = []
        for number in range(1, count + 1):
            username = f"demo.player.{number:03d}"
            user = User.objects.create_user(
                username=username,
                email=f"{username}@example.test",
                first_name="Demo",
                last_name=f"Player {number:03d}",
            )
            Player.objects.create(user=user, number=f"{(number - 1) % 99 + 1:02d}")
            users.append(user)
        return users

    def _create_teams(self, count):
        return [
            Team.objects.create(
                name=f"Demo Team {number:02d}",
                abbreviation=f"D{number:02d}",
            )
            for number in range(1, count + 1)
        ]

    def _create_season_teams(self, season, teams, users, roster_size):
        team_seasons = {}
        rosters = {}
        for index, team in enumerate(teams):
            team_season = TeamsInSeason.objects.create(
                season=season,
                team=team,
                current_name=team.name,
                current_abbreviation=team.abbreviation,
                bracket=1,
            )
            team_seasons[team_season.pk] = team_season
            start = index * roster_size
            roster = users[start : start + roster_size]
            rosters[team_season.pk] = roster
            PlayersInTeam.objects.bulk_create(
                [
                    PlayersInTeam(
                        team_season=team_season,
                        player=user,
                        is_captain=player_index == 0,
                    )
                    for player_index, user in enumerate(roster)
                ]
            )
        return team_seasons, rosters

    def _round_robin(self, team_ids):
        rotation = list(team_ids)
        fixtures = []
        for round_index in range(len(rotation) - 1):
            round_fixtures = []
            for pair_index in range(len(rotation) // 2):
                first = rotation[pair_index]
                second = rotation[-pair_index - 1]
                if (round_index + pair_index) % 2:
                    first, second = second, first
                round_fixtures.append((first, second))
            fixtures.append(round_fixtures)
            rotation = [rotation[0], rotation[-1], *rotation[1:-1]]
        return fixtures

    def _play_regular_season(self, season, team_seasons, rosters, ratings, rng):
        records = {
            team_id: {"points": 0, "score_difference": 0} for team_id in team_seasons
        }
        team_ids = list(team_seasons)
        for round_index, fixtures in enumerate(self._round_robin(team_ids)):
            for fixture_index, (home_id, away_id) in enumerate(fixtures):
                match_time = self._match_time(
                    season, month=1 + round_index % 8, day=1 + fixture_index * 3
                )
                result, home_total, away_total = self._create_match(
                    season=season,
                    home=team_seasons[home_id],
                    away=team_seasons[away_id],
                    home_roster=rosters[home_id],
                    away_roster=rosters[away_id],
                    home_rating=ratings[home_id],
                    away_rating=ratings[away_id],
                    match_type=MatchTypes.REGULAR_SEASON,
                    post_season=False,
                    match_time=match_time,
                    rng=rng,
                    prevent_draw=False,
                    field=fixture_index + 1,
                )
                self._record_result(
                    records, home_id, away_id, result, home_total, away_total
                )

        standings_ids = sorted(
            team_ids,
            key=lambda team_id: (
                -records[team_id]["points"],
                -records[team_id]["score_difference"],
                rng.random(),
            ),
        )
        for placement, team_id in enumerate(standings_ids, start=1):
            team_seasons[team_id].bracket_placement = placement
        TeamsInSeason.objects.bulk_update(team_seasons.values(), ["bracket_placement"])
        return standings_ids

    def _record_result(self, records, home_id, away_id, result, home_total, away_total):
        records[home_id]["score_difference"] += away_total - home_total
        records[away_id]["score_difference"] += home_total - away_total
        if result == GameResult.HOME_WIN:
            records[home_id]["points"] += 2
        elif result == GameResult.AWAY_WIN:
            records[away_id]["points"] += 2
        else:
            records[home_id]["points"] += 1
            records[away_id]["points"] += 1

    def _play_playoffs(self, season, team_seasons, rosters, ratings, standings, rng):
        seeds = standings[:8]
        quarterfinals = []
        for first_seed, second_seed in ((0, 7), (3, 4), (1, 6), (2, 5)):
            quarterfinals.append(
                self._playoff_match(
                    season,
                    team_seasons,
                    rosters,
                    ratings,
                    seeds[first_seed],
                    seeds[second_seed],
                    MatchTypes.QUARTERFINAL,
                    1,
                    rng,
                )
            )

        semifinals = []
        for first_winner, second_winner in (
            (quarterfinals[0][0], quarterfinals[1][0]),
            (quarterfinals[2][0], quarterfinals[3][0]),
        ):
            semifinals.append(
                self._playoff_match(
                    season,
                    team_seasons,
                    rosters,
                    ratings,
                    first_winner,
                    second_winner,
                    MatchTypes.SEMIFINAL,
                    2,
                    rng,
                )
            )

        champion, finalist = self._playoff_match(
            season,
            team_seasons,
            rosters,
            ratings,
            semifinals[0][0],
            semifinals[1][0],
            MatchTypes.FINAL,
            3,
            rng,
        )
        bronze_winner, bronze_finalist = self._playoff_match(
            season,
            team_seasons,
            rosters,
            ratings,
            semifinals[0][1],
            semifinals[1][1],
            MatchTypes.BRONZE,
            3,
            rng,
        )
        return champion, finalist, bronze_winner, bronze_finalist

    def _playoff_match(
        self,
        season,
        team_seasons,
        rosters,
        ratings,
        first_team_id,
        second_team_id,
        match_type,
        day,
        rng,
    ):
        home_id, away_id = first_team_id, second_team_id
        result, _, _ = self._create_match(
            season=season,
            home=team_seasons[home_id],
            away=team_seasons[away_id],
            home_roster=rosters[home_id],
            away_roster=rosters[away_id],
            home_rating=ratings[home_id],
            away_rating=ratings[away_id],
            match_type=match_type,
            post_season=True,
            match_time=self._match_time(season, month=10, day=day),
            rng=rng,
            prevent_draw=True,
            field=day,
        )
        winner = home_id if result == GameResult.HOME_WIN else away_id
        finalist = away_id if winner == home_id else home_id
        return winner, finalist

    def _create_match(
        self,
        season,
        home,
        away,
        home_roster,
        away_roster,
        home_rating,
        away_rating,
        match_type,
        post_season,
        match_time,
        rng,
        prevent_draw,
        field,
    ):
        home_turns = rng.sample(home_roster, 4)
        away_turns = rng.sample(away_roster, 4)
        for _ in range(100):
            throw_data = {}
            for team, roster, rating in (
                (home, home_turns, home_rating),
                (away, away_turns, away_rating),
            ):
                for throw_round in (1, 2):
                    throw_data.update(
                        self._generate_round_throws(
                            team, roster, rating, throw_round, rng
                        )
                    )

            home_first = self._round_points(home, 1, throw_data)
            home_second = self._round_points(home, 2, throw_data)
            away_first = self._round_points(away, 1, throw_data)
            away_second = self._round_points(away, 2, throw_data)
            home_total = home_first + home_second
            away_total = away_first + away_second
            if not prevent_draw or home_total != away_total:
                break
        else:
            raise CommandError("Could not generate non-tied playoff scores.")

        if home_total < away_total:
            result = GameResult.HOME_WIN
        elif home_total > away_total:
            result = GameResult.AWAY_WIN
        else:
            result = GameResult.DRAW

        match = Match.objects.create(
            season=season,
            match_time=match_time,
            field=field,
            home_team=home,
            away_team=away,
            home_first_round_score=home_first,
            home_second_round_score=home_second,
            away_first_round_score=away_first,
            away_second_round_score=away_second,
            result=result,
            is_validated=True,
            post_season=post_season,
            match_type=match_type,
        )

        throw_rows = list(Throw.objects.filter(match=match))
        for throw in throw_rows:
            data = throw_data[(throw.team.pk, throw.throw_round, throw.throw_turn)]
            throw.player = data["player"]
            (
                throw.score_first,
                throw.score_second,
                throw.score_third,
                throw.score_fourth,
            ) = data["scores"]
        Throw.objects.bulk_update(
            throw_rows,
            [
                "player",
                "score_first",
                "score_second",
                "score_third",
                "score_fourth",
            ],
        )
        return result, home_total, away_total

    def _generate_round_throws(self, team, roster, rating, throw_round, rng):
        remaining_scores = self.SCORES_TO_CLEAR
        generated = {}

        for throw_turn, player in enumerate(roster, start=1):
            scores = []
            skill = max(0, min(9, rating + rng.randint(-1, 1)))
            for _ in range(4):
                if remaining_scores == 0:
                    scores.append("e")
                    continue

                miss_chance = max(0.08, 0.35 - skill * 0.025)
                if rng.random() < miss_chance:
                    scores.append("h")
                elif rng.random() < 0.12:
                    scores.append("0")
                else:
                    score = min(remaining_scores, rng.randint(1, 6))
                    scores.append(str(score))
                    remaining_scores -= score

            generated[(team.pk, throw_round, throw_turn)] = {
                "player": player,
                "scores": scores,
            }

        return generated

    def _round_points(self, team, throw_round, throw_data):
        scores_made = 0
        extra_throws = 0
        for (team_id, round_number, _), row in throw_data.items():
            if team_id != team.pk or round_number != throw_round:
                continue
            scores_made += sum(int(score) for score in row["scores"] if score.isdigit())
            extra_throws += row["scores"].count("e")
        return self.ROUND_START_POINTS - 2 * scores_made - extra_throws

    def _match_time(self, season, month, day):
        return datetime(
            int(season.year),
            month,
            min(day, 28),
            18,
            0,
            tzinfo=timezone.get_default_timezone(),
        )

    def _create_awards(self, season, team_seasons, rosters, rng, playoff_results):
        championship, _ = Accolade.objects.get_or_create(
            name="Liigamestaruus",
            defaults={"icon": "mestari.ico"},
        )
        mvp, _ = Accolade.objects.get_or_create(
            name="Vuoden MVP",
            defaults={"icon": "mvp.png"},
        )
        champion, finalist, bronze_winner, bronze_finalist = playoff_results
        for team_id, placement in (
            (champion, PlacementOptions.FIRST),
            (finalist, PlacementOptions.SECOND),
            (bronze_winner, PlacementOptions.THIRD),
            (bronze_finalist, PlacementOptions.FOURTH),
        ):
            TeamAccolade.objects.create(
                accolade=championship,
                season=season,
                team=team_seasons[team_id],
                placement=placement,
            )
        winner_roster = rosters[champion]
        PlayerAccolade.objects.create(
            accolade=mvp,
            season=season,
            player=rng.choice(winner_roster),
            justification="Synthetic demo-data award.",
            placement=PlacementOptions.FIRST,
        )
