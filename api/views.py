import json
import typing as t

from django.contrib.auth import login, logout
from django.core.cache import cache
from django.db.models import (
    Case,
    CharField,
    Count,
    F,
    FloatField,
    IntegerField,
    Max,
    Min,
    Q,
    SmallIntegerField,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Concat, Least, Round
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import ensure_csrf_cookie
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import generics, mixins, permissions, status, views, viewsets
from rest_framework.request import Request
from rest_framework.response import Response

from kyykka import serializers
from kyykka.models import (
    CurrentSeason,
    ExtraBracketStagePlacement,
    Match,
    MatchTypes,
    News,
    PairAccolade,
    PlayerAccolade,
    PlayersInTeam,
    Season,
    SuperWeekend,
    Team,
    TeamAccolade,
    TeamsInSeason,
    Throw,
    User,
    UserProxy,
)
from utils.caching import (
    cache_reset_key,
    getFromCache,
    reset_match_cache,
    reset_player_cache,
    setToCache,
)

from .query_utils import (
    count_field_total,
    count_non_throws,
    get_correct_match_score,
    get_correct_round_score,
    rounded_divison,
    scaled_points,
    scores_casted_to_int,
)


def get_current_season() -> Season:
    cache_value = None  # cache.get("current_season", None)
    if cache_value is not None:
        return cache_value
    current = CurrentSeason.objects.first()
    if current is None:
        raise CurrentSeason.DoesNotExist
    cache.set("current_season", current.season, 60 * 60 * 12)
    return current.season


def get_season(request: Request, required: bool = False) -> Season | None:
    """Get the current season from the request query parameters or cache.

    Raises:
        `Http404` if the season ID does not exist or not provided and required.
    """
    try:
        season_id = request.query_params.get("season", None)
        if season_id is None:
            if required:
                raise Http404(
                    "Season ID was not provided in the request, but was required."
                )
            return None
        season = cache.get(f"season_{season_id}", None)
        if season is not None:
            return season
        season = Season.objects.get(id=season_id)
        cache.set(f"season_{season_id}", season, 60 * 60 * 12)
        return season
    except (Season.DoesNotExist, ValueError):
        raise Http404("Season with the provided ID does not exist.")


def get_post_season(request: Request) -> bool | None:
    try:
        req_post_season = request.query_params.get("post_season", None)
        if req_post_season is None:
            return None
        return bool(int(req_post_season))
    except (ValueError, TypeError):
        return None


def getRole(user: User) -> t.Literal[0, 1, 2]:
    """
    Returns:
        "0": Not a captain
        "1": Captain
        "2": Super user
    """
    try:
        if user.is_superuser:
            return 2
        player_in_team = user.playersinteam_set.get(
            team_season__season=get_current_season()
        )  # pyright: ignore
        assert isinstance(player_in_team, PlayersInTeam)
        if player_in_team.is_captain:
            return 1
        return 0
    except PlayersInTeam.DoesNotExist:
        return 0


def get_super(request: Request) -> bool | None:
    try:
        request_param = request.query_params.get("super_weekend", None)
        if request_param is None:
            return None
        return bool(int(request_param))
    except (ValueError, TypeError):
        return None


@ensure_csrf_cookie
def csrf(request):
    return HttpResponse(status=status.HTTP_200_OK)


def ping(request):
    return JsonResponse({"result:": "pong"})


@extend_schema(
    tags=["search"],
    description="Search players and teams by name.",
    parameters=[
        OpenApiParameter(
            name="q",
            type=OpenApiTypes.STR,
            location=OpenApiParameter.QUERY,
            required=True,
            description="Name or partial name to search for",
        )
    ],
)
class SearchAPI(views.APIView):
    def get(self, request: Request):
        query = request.query_params.get("q", "").strip()
        if not query:
            return Response(
                {"detail": "A non-empty 'q' query parameter is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        players = (
            PlayersInTeam.objects.annotate(
                full_name=Concat(
                    "player__first_name",
                    Value(" "),
                    "player__last_name",
                    output_field=CharField(),
                )
            )
            .filter(
                Q(player__first_name__icontains=query)
                | Q(player__last_name__icontains=query)
                | Q(full_name__icontains=query)
            )
            .values("player_id", "full_name")
            .distinct()
            .order_by("player__first_name", "player__last_name")[:25]
        )
        teams = (
            Team.objects.filter(
                Q(name__icontains=query)
                | Q(abbreviation__icontains=query)
                | Q(teamsinseason__current_name__icontains=query)
                | Q(teamsinseason__current_abbreviation__icontains=query)
            )
            .values("id", "name", "abbreviation")
            .distinct()
            .order_by("name")[:25]
        )

        return Response(
            {
                "players": [
                    {"id": player["player_id"], "name": player["full_name"].strip()}
                    for player in players
                ],
                "teams": list(teams),
            }
        )


score_fields = ["score_first", "score_second", "score_third", "score_fourth"]
casted_score_fields = ["st", "nd", "rd", "th"]


class IsCaptain(permissions.BasePermission):
    """
    Permission check to verify that user is captain in the right team.
    """

    def has_permission(self, request: Request, view):
        try:
            if request.user.is_superuser:
                return True
            return request.user.playersinteam_set.get(
                team_season__season=get_current_season()
            ).is_captain
        except PlayersInTeam.DoesNotExist:
            return False


class IsCaptainForThrow(permissions.BasePermission):
    """
    Permission check to verify if user is captain in the right team for updating throws

    Home team captain is only one allowed to modify the throws
    """

    def has_object_permission(self, request: Request, view, obj: Throw):
        try:
            if request.user.is_superuser:
                return True

            player = request.user.playersinteam_set.get(
                team_season__season=get_current_season()
            )
            if player is None or not player.is_captain:
                return False

            return player.team_season == obj.match.home_team

        except AttributeError:
            print("has_object_permission", request.user.id, obj)
            return False


class IsCaptainForTeam(permissions.BasePermission):
    """Permission check to verify if user is captain in the right team for reserving players"""

    def has_permission(self, request: Request, view):
        if request.user.is_superuser:
            return True
        try:
            current = CurrentSeason.objects.first()
            assert current is not None
            user_proxy = UserProxy.objects.get(pk=request.user.pk)
            player = PlayersInTeam.objects.filter(
                team_season__season=current.season, player=user_proxy
            ).first()
            if player is None:
                return None
            team_id = None
            try:
                team_id = request.query_params.get("team", None)
                if team_id is None:
                    team_id = request.data.get("orgId", None)  # type: ignore
                team_id = int(team_id)  # type: ignore
            except TypeError:
                return False
            return player.is_captain and player.team_season.team.pk == team_id
        except (ValueError, TypeError):
            return None
        except AttributeError:
            print("has_permission", request.user.id)
            return False


class MatchDetailPermission(permissions.BasePermission):
    """
    If patching is_validated, user needs to be captain of the away_team
    Else user needs to be captain of the away_team (patchin round scores)
    """

    def has_object_permission(self, request: Request, view, obj: Match):
        if request.user.is_superuser:
            return True
        player = request.user.playersinteam_set.get(
            team_season__season=get_current_season()
        )
        if player is None or not player.is_captain:
            return False

        if "is_validated" in request.data:  # type: ignore
            return player.team_season == obj.away_team
        else:
            return player.team_season == obj.home_team


class IsSuperUserOrAdmin(permissions.BasePermission):
    def has_object_permission(self, request, view, obj):
        return request.user.is_superuser or request.user.is_staff


@extend_schema_view(
    post=extend_schema(
        tags=["auth"],
        description="Creates a session for user upon successful login. This is per instance based. "
        "Logout in other browser does not end login session in other one.",
        responses={200: serializers.LoginUserSerializer},
    )
)
class LoginAPI(generics.GenericAPIView):
    serializer_class = serializers.LoginUserSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data
        login(request, user)
        team_id = None
        team_season_id = None
        current = CurrentSeason.objects.first()
        if current is not None:
            player_in_team = PlayersInTeam.objects.filter(
                player=user, team_season__season=current.season
            ).first()
            if player_in_team is not None:
                team_id = player_in_team.team_season.team.id
                team_season_id = player_in_team.team_season.id

        try:
            role = getRole(user)
        except CurrentSeason.DoesNotExist:
            role = 2 if user.is_superuser else 0

        response = Response(
            {
                "success": True,
                "user": serializers.UserSerializer(user).data,
                "role": role,
                "team_id": team_id,
                "team_season_id": team_season_id,
            }
        )
        return response


@extend_schema_view(
    post=extend_schema(
        tags=["auth"],
        description="Logs out the current user. Removes the session and CSRF token.",
        responses={
            200: {"type": "object", "properties": {"success": {"type": "boolean"}}}
        },
    )
)
class LogoutAPI(views.APIView):
    def post(self, request, *args, **kwargs):
        logout(request)
        response = HttpResponse(json.dumps({"success": True}))
        # response.delete_cookie('role')
        response.delete_cookie("csrftoken")
        return response


@extend_schema_view(
    post=extend_schema(
        tags=["auth"],
        description="Register a new user account and automatically log them in.",
        request=serializers.CreateUserSerializer,
        responses={
            200: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "message": {"type": "string"},
                    "user": {"$ref": "#/components/schemas/User"},
                    "role": {"type": "string", "enum": ["0", "1", "2"]},
                },
            }
        },
    )
)
class RegistrationAPI(generics.GenericAPIView):
    serializer_class = serializers.CreateUserSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        success, message, user = serializer.save()
        login(request, user)
        return Response(
            {
                "success": success,
                "message": message,
                "user": serializers.UserSerializer(user).data,
                "role": "0",
            }
        )


@extend_schema_view(
    get=extend_schema(
        tags=["players"],
        description="List all players that are not currently assigned to any team in the current season.",
        responses={
            200: {"type": "array", "items": {"$ref": "#/components/schemas/User"}}
        },
    ),
    post=extend_schema(
        tags=["players"],
        description="Reserve a player for a team. Only team captains can reserve players.",
        request=serializers.ReserveCreateSerializer,
        responses={
            200: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "message": {"type": "string"},
                },
            },
            400: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "message": {"type": "string"},
                },
            },
        },
    ),
)
class ReservePlayerAPI(generics.GenericAPIView):
    serializer_class = serializers.ReserveCreateSerializer
    queryset = User.objects.all()
    permission_classes = [permissions.IsAuthenticated, IsCaptainForTeam]

    def get(self, request):
        current_season = CurrentSeason.objects.first()
        assert current_season is not None
        unreserved_players = self.queryset.exclude(
            # Filtter out people that have team
            Q(playersinteam__team_season__season=current_season.season)
            | Q(is_superuser=True)
            | Q(is_staff=True)
        ).order_by("first_name")

        serializer = serializers.UserSerializer(unreserved_players, many=True)
        return Response(serializer.data)

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        success, message = serializer.save()
        if success is False:
            return Response(
                {
                    "success": success,
                    "message": message,
                },
                status=400,
            )
        else:  # Success 200
            return Response(
                {
                    "success": success,
                    "message": message,
                }
            )


@extend_schema_view(
    list=extend_schema(
        tags=["players"],
        description="List all players that are in a team for the season being queried. Returns three lists: total, bracket, and playoff stats.",
        parameters=[
            OpenApiParameter(
                name="season",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Season ID to filter players by",
            )
        ],
        responses={200: serializers.PlayerListAllPositionSerializer(many=True)},
    ),
    retrieve=extend_schema(
        tags=["players"],
        description="Get detailed player stats for a specific player",
        responses={200: serializers.PlayerAllDetailSerializer},
    ),
)
class PlayerViewSet(viewsets.ReadOnlyModelViewSet):
    """
    List all players that are in a team for the season being queried.
    """

    queryset = PlayersInTeam.objects.all()

    def list(self, request, format=None):
        season = get_season(request)
        key = "all_players_" + str(season.year)
        all_data = getFromCache(key)
        if all_data is None:
            self.queryset = self.queryset.filter(team_season__season=season)
            total = serializers.PlayerListAllPositionSerializer(
                self.queryset, many=True, context={"season": season}
            ).data
            bracket = serializers.PlayerListAllPositionSerializer(
                self.queryset,
                many=True,
                context={"season": season, "post_season": False},
            ).data
            playoff = serializers.PlayerListAllPositionSerializer(
                self.queryset,
                many=True,
                context={"season": season, "post_season": True},
            ).data

            all_data = {
                "total": total,
                "bracket": bracket,
                "playoff": playoff,
            }
            setToCache(key, all_data)
        return Response(all_data)

    def retrieve(self, request, pk=None):
        # season = getSeason(request)
        user = get_object_or_404(self.queryset, pk=pk)
        serializer = serializers.PlayerAllDetailSerializer(user)
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        tags=["teams"],
        description="List all teams with their stats. Returns team performance metrics including matches won/lost, scores, etc.",
        parameters=[
            OpenApiParameter(
                name="season",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Season ID to filter teams by",
            ),
            OpenApiParameter(
                name="post_season",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter teams by post-season status",
            ),
            OpenApiParameter(
                name="super_weekend",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter teams by super weekend status",
            ),
        ],
        responses={200: serializers.TeamsInSeasonSerializer},
    ),
    retrieve=extend_schema(
        tags=["teams"],
        description="Get detailed stats for a specific team including all-time stats, player stats, and match history.",
        responses={200: serializers.TeamsInSeasonSerializer},
    ),
)
class TeamViewSet(viewsets.ReadOnlyModelViewSet):
    """
    This viewset automatically provides `list` and `detail` actions.
    """

    queryset = TeamsInSeason.objects.select_related("team").all()

    def list(self, request):
        season = get_season(request)

        allow_zero_played = False
        if season is not None:
            self.queryset = self.queryset.filter(season=season)
            allow_zero_played = True

        single_results = self._get_single_results(season, allow_zero_played)

        single_results = {
            "all": list(single_results["all"].values()),
            "bracket": list(single_results["bracket"].values()),
            "playoff": list(single_results["playoff"].values()),
            "first_stage": list(single_results["first_stage"].values()),
            "accolades": single_results["accolades"],
        }

        return Response(single_results)

    def retrieve(self, request, pk: int | str | None = None):
        if pk is None:
            return Response(status=400)
        all_time_stats: dict[str, int | float | t.Any] = {
            "score_total": 0,
            "match_count": 0,
            "pikes_total": 0,
            "zeros_total": 0,
            "throws_total": 0,
            "gteSix_total": 0,
            "zero_or_pike_first_throw_total": 0,
            "clearances": 0,
            "best_round": "NaN",
            "best_match": "NaN",
            "weighted_total": 0,
            "match_average": "NaN",
            "pike_percentage": "NaN",
        }

        throws = (
            Throw.objects.select_related("team", "match", "season")
            .filter(match__is_validated=True, team__team=pk, match__match_type__lt=31)
            .alias(
                # Cast the scores to integers for >= 6 counting
                **scores_casted_to_int(),
                non_throws=count_non_throws(),
                weighted_throw_count=F("throw_turn") * (4 - F("non_throws")),
                _scaled_points=scaled_points(),
                round_score=get_correct_round_score(),
                match_score=get_correct_match_score(),
            )
            .values("season__year")
            .annotate(
                score_total=Sum("st") + Sum("nd") + Sum("rd") + Sum("th"),
                match_count=Count("match", distinct=True),
                pikes_total=count_field_total("h", *score_fields),
                zeros_total=count_field_total("0", *score_fields),
                throws_total=4 * Count("pk") - Sum("non_throws"),
                gteSix_total=count_field_total(6, *casted_score_fields, gte=True),
                zero_or_pike_first_throw_total=Count(
                    "pk",
                    filter=Q(throw_turn=1) & (Q(score_first="0") | Q(score_first="h")),
                ),
                zero_percentage=rounded_divison("zeros_total", "throws_total", True),
                pike_percentage=rounded_divison("pikes_total", "throws_total", True),
                match_average=Round(
                    Sum("round_score") / (F("match_count") * 4),
                    precision=2,
                    output_field=FloatField(),
                ),
                weighted_total=F("match_count") * F("match_average"),
                clearances=Count("pk", filter=Q(round_score__lte=0)) / 4,
                best_round=Min("round_score"),
                best_match=Min("match_score"),
            )
        )

        data = {}
        # If no matches have not been played in the season yet find it through TeamInSeason.
        seasons = TeamsInSeason.objects.filter(team=pk).values(
            "season__year", "current_name", "current_abbreviation"
        )
        for season in seasons:
            data[season["season__year"]] = season
            for key, value in all_time_stats.items():
                data[season["season__year"]][key] = value
            del season["season__year"]

        for season in throws:
            for key in season:
                if key != "season__year":
                    if key == "score_total" and season[key] is None:
                        # FIXME score_total should be 0 instead, but is None
                        # because Sum("st") etc. is None
                        season[key] = 0
                    if key == "match_average" and season[key] is None:
                        season[key] = "NaN"
                    if key == "best_round" and season[key] is None:
                        season[key] = "NaN"
                    if key == "best_match" and season[key] is None:
                        season[key] = "NaN"
                    data[season["season__year"]][key] = season[key]
            for key in all_time_stats:
                if key in ("match_average", "pike_percentage"):
                    continue
                elif key not in ("best_round", "best_match"):
                    all_time_stats[key] += season[key] if season[key] is not None else 0
                else:
                    if season[key] is None:
                        continue
                    if all_time_stats[key] == "NaN":
                        all_time_stats[key] = season[key]
                    else:
                        # FIXME Same fixme as previously
                        if season[key] == "NaN":
                            continue
                        all_time_stats[key] = min(all_time_stats[key], season[key])

        all_time_stats["zero_percentage"] = (
            round(
                all_time_stats["zeros_total"] / all_time_stats["throws_total"] * 100, 2
            )
            if all_time_stats["throws_total"]
            else "NaN"
        )

        all_time_stats["pike_percentage"] = (
            round(
                all_time_stats["pikes_total"] / all_time_stats["throws_total"] * 100, 2
            )
            if all_time_stats["throws_total"]
            else "NaN"
        )

        all_time_stats["match_average"] = (
            round(all_time_stats["weighted_total"] / all_time_stats["match_count"], 2)
            if all_time_stats["match_count"]
            and all_time_stats["weighted_total"] is not None
            else "NaN"
        )

        del all_time_stats["weighted_total"]
        data["all_time"] = all_time_stats

        # This below is for adding in players that have not played any rounds
        not_played_players = (
            PlayersInTeam.objects.filter(team_season__team=pk)
            .annotate(
                _id=F("player__id"),
                player_name=Concat(
                    "player__first_name",
                    Value(" "),
                    "player__last_name",
                    output_field=CharField(),
                ),
            )
            .values(
                "team_season__season__year",
                "_id",
                "player_name",
            )
        )
        per_season_non_played = {}
        for player in not_played_players:
            if player["team_season__season__year"] not in per_season_non_played:
                per_season_non_played[player["team_season__season__year"]] = []
            per_season_non_played[player["team_season__season__year"]].append(player)
            del player["team_season__season__year"]

        players = (
            Throw.objects.select_related("team", "match", "season")
            .filter(match__is_validated=True, team__team=pk, match__match_type__lt=31)
            .alias(
                # Cast the scores to integers for >= 6 counting
                **scores_casted_to_int(),
                non_throws=count_non_throws(),
                weighted_throw_count=F("throw_turn") * (4 - F("non_throws")),
                _scaled_points=scaled_points(),
                round_score=get_correct_round_score(),
            )
            .alias(
                clearence=Case(
                    When(round_score__lte=0, then=1),
                    default=0,
                    output_field=SmallIntegerField(),
                ),
                clearence_throws=Case(
                    When(Q(throw_turn=1) & Q(round_score__in=[-7, -6]), then=1),
                    When(Q(throw_turn=2) & Q(round_score__in=[-5, -4]), then=1),
                    When(Q(throw_turn=3) & Q(round_score__in=[-3, -2]), then=1),
                    When(Q(throw_turn=4) & Q(round_score__in=[-1, 0]), then=1),
                    default=0,
                    type=SmallIntegerField(),
                ),
            )
            .values("season__year", "player")
            .annotate(
                throws_total=4 * Count("pk") - Sum("non_throws"),
                player_name=Concat(
                    "player__first_name",
                    Value(" "),
                    "player__last_name",
                    output_field=CharField(),
                ),
                rounds_total=Count("match"),
                clearence_count=Sum("clearence"),
                clearence_throws_total=Sum("clearence_throws"),
                score_total=Sum("st") + Sum("nd") + Sum("rd") + Sum("th"),
                score_per_throw=rounded_divison("score_total", "throws_total"),
                scaled_points=Sum("_scaled_points"),
                scaled_points_per_throw=rounded_divison(
                    "scaled_points", "throws_total"
                ),
                weighted_throw_count=Sum("weighted_throw_count"),
                pikes_total=count_field_total("h", *score_fields),
                zeros_total=count_field_total("0", *score_fields),
                gteSix_total=count_field_total(6, *casted_score_fields, gte=True),
                pike_percentage=rounded_divison("pikes_total", "throws_total", True),
                avg_throw_turn=rounded_divison("weighted_throw_count", "throws_total"),
            )
            .exclude(Q(player_name=" ") | Q(player_name=None))
        )
        all_time_player_stats = {}
        for player in players:
            if player["player"] not in all_time_player_stats:
                all_time_player_stats[player["player"]] = {
                    "player_name": player["player_name"],
                    "player": player["player"],
                    "score_total": 0,
                    "rounds_total": 0,
                    "pikes_total": 0,
                    "zeros_total": 0,
                    "throws_total": 0,
                    "scaled_points": 0,
                    "gteSix_total": 0,
                    "clearence_count": 0,
                    "clearence_throws_total": 0,
                    "weighted_throw_count": 0,
                }
            for key in all_time_player_stats[player["player"]]:
                if key in ("player_name", "player", "weighted_throw_count"):
                    continue

                all_time_player_stats[player["player"]][key] += (
                    player[key] if player[key] is not None else 0
                )
            if player["avg_throw_turn"] != "NaN":
                all_time_player_stats[player["player"]]["weighted_throw_count"] += (
                    player["avg_throw_turn"] * player["throws_total"]
                )

            if "players" not in data[player["season__year"]]:
                data[player["season__year"]]["players"] = []
            data[player["season__year"]]["players"].append(player)
            del player["season__year"]

        for season in per_season_non_played:
            if season not in data:
                data[season] = {}
            if "players" not in data[season]:
                data[season]["players"] = []

            season_player_ids = [p["player"] for p in data[season]["players"]]
            for player in per_season_non_played[season]:
                if player["_id"] not in season_player_ids:
                    player["player"] = player["_id"]
                    del player["_id"]
                    player["score_total"] = 0
                    player["rounds_total"] = 0
                    player["pikes_total"] = 0
                    player["zeros_total"] = 0
                    player["throws_total"] = 0
                    player["clearence_count"] = 0
                    player["clearence_throws_total"] = 0
                    player["scaled_points"] = 0
                    player["gteSix_total"] = 0
                    player["weighted_throw_count"] = 0
                    player["pike_percentage"] = "NaN"
                    player["avg_throw_turn"] = "NaN"
                    player["score_per_throw"] = "NaN"
                    player["scaled_points_per_throw"] = "NaN"
                    data[season]["players"].append(player)

                    if player["player"] not in all_time_player_stats:
                        all_time_player_stats[player["player"]] = player

        for player in all_time_player_stats.values():
            player["score_per_throw"] = (
                round(player["score_total"] / player["throws_total"], 2)
                if player["throws_total"]
                else "NaN"
            )
            player["scaled_points_per_throw"] = (
                round(player["scaled_points"] / player["throws_total"], 2)
                if player["throws_total"]
                else "NaN"
            )
            player["pike_percentage"] = (
                round(player["pikes_total"] / player["throws_total"] * 100, 2)
                if player["throws_total"]
                else "NaN"
            )
            player["avg_throw_turn"] = (
                round(player["weighted_throw_count"] / player["throws_total"], 2)
                if player["throws_total"]
                else "NaN"
            )
            del player["weighted_throw_count"]

        data["all_time"]["players"] = list(all_time_player_stats.values())

        matches = Match.objects.select_related(
            "home_team__team", "away_team__team", "season"
        ).filter(
            Q(home_team__team=pk) | Q(away_team__team=pk),
            is_validated=True,
            match_type__lt=31,
        )
        data["all_time"]["matches"] = []
        for match in matches:
            if "matches" not in data[match.season.year]:
                data[match.season.year]["matches"] = []
            if isinstance(pk, str):
                pk = int(pk)

            own_scores = match.get_team_score_data(pk)
            opponent_team = match.get_opponent_team(pk)
            opp_scores = match.get_team_score_data(opponent_team.team.pk)

            if match.match_type is None:
                match.match_type = 0  # Default to 0 if None
            m = {
                "id": match.pk,
                "match_time": match.match_time.strftime("%Y-%m-%d %H:%M"),
                "match_type": MatchTypes(match.match_type).label,
                "opposite_team": opponent_team.current_abbreviation,
                "own_first": own_scores["first_round_score"],
                "own_second": own_scores["second_round_score"],
                "opp_first": opp_scores["first_round_score"],
                "opp_second": opp_scores["second_round_score"],
                "own_team_total": own_scores["total"],
                "opposite_team_total": opp_scores["total"],
            }
            data[match.season.year]["matches"].append(m)
            data["all_time"]["matches"].append(m)

        return Response(data)

    def list_all(self, request):
        # All-Time stats
        # TeamInSeasons is order by in the model

        # Add results together
        single_results = self._get_single_results()

        all_time_results = {
            "all": {},
            "bracket": {},
            "playoff": {},
        }
        for key in ("bracket", "playoff"):
            for result in single_results[key].values():
                result["match_average"] = (
                    round(result["weighted_sum"] / result["matches_played"], 2)
                    if result["matches_played"]
                    else "NaN"
                )

                team_id = result["team_id"]
                if team_id not in all_time_results[key]:
                    all_time_results[key][team_id] = result.copy()
                    all_time_results[key][team_id]["season_count"] = 1
                    continue
                team_all_time = all_time_results[key][team_id]
                team_all_time["season_count"] += 1
                if team_all_time["season"] < result["season"]:
                    team_all_time["season"] = result["season"]
                    team_all_time["current_name"] = result["current_name"]
                    team_all_time["current_abbreviation"] = result[
                        "current_abbreviation"
                    ]

                team_all_time["matches_lost"] += result["matches_lost"]
                team_all_time["matches_won"] += result["matches_won"]
                team_all_time["matches_tie"] += result["matches_tie"]
                team_all_time["matches_played"] += result["matches_played"]
                team_all_time["clearences"] += result["clearences"]
                if (
                    team_all_time["weighted_sum"] is not None
                    and result["weighted_sum"] is not None
                ):
                    team_all_time["weighted_sum"] += result["weighted_sum"]
                    if (
                        team_all_time["best_round"] is None
                        and result["best_round"] is not None
                    ):
                        team_all_time["best_round"] = result["best_round"]
                    elif result["best_round"] is None:
                        pass

                    else:
                        team_all_time["best_round"] = min(
                            result["best_round"], team_all_time["best_round"]
                        )
                    if (
                        team_all_time["best_match"] is None
                        and result["best_match"] is not None
                    ):
                        team_all_time["best_match"] = result["best_match"]
                    elif result["best_round"] is None:
                        pass
                    else:
                        team_all_time["best_match"] = min(
                            result["best_match"], team_all_time["best_match"]
                        )
                elif (
                    team_all_time["weighted_sum"] is None
                    and result["weighted_sum"] is not None
                ):
                    team_all_time["weighted_sum"] = result["weighted_sum"]
                    team_all_time["best_round"] = result["best_round"]
                    team_all_time["best_match"] = result["best_match"]

        for key in ("bracket", "playoff"):
            for result in all_time_results[key].values():
                result["match_average"] = (
                    round(result["weighted_sum"] / result["matches_played"], 2)
                    if result["matches_played"]
                    else "NaN"
                )

                a_t_results_combined = all_time_results["all"]
                if result["team_id"] not in a_t_results_combined:
                    a_t_results_combined[result["team_id"]] = result.copy()
                    continue
                team_season_a_t_results = a_t_results_combined[result["team_id"]]
                team_season_a_t_results["matches_lost"] += result["matches_lost"]
                team_season_a_t_results["matches_won"] += result["matches_won"]
                team_season_a_t_results["matches_tie"] += result["matches_tie"]
                team_season_a_t_results["matches_played"] += result["matches_played"]
                team_season_a_t_results["clearences"] += result["clearences"]

                if (
                    team_season_a_t_results["weighted_sum"] is not None
                    and result["weighted_sum"] is not None
                ):
                    team_season_a_t_results["weighted_sum"] += result["weighted_sum"]
                    team_season_a_t_results["best_round"] = min(
                        result["best_round"], team_season_a_t_results["best_round"]
                    )
                    team_season_a_t_results["best_match"] = min(
                        result["best_match"], team_season_a_t_results["best_match"]
                    )
                elif (
                    team_season_a_t_results["weighted_sum"] is None
                    and result["weighted_sum"] is not None
                ):
                    team_season_a_t_results["weighted_sum"] = result["weighted_sum"]
                    team_season_a_t_results["best_round"] = result["best_round"]
                    team_season_a_t_results["best_match"] = result["best_match"]

        for result in all_time_results["all"].values():
            result["match_average"] = (
                round(result["weighted_sum"] / result["matches_played"], 2)
                if result["matches_played"]
                else "NaN"
            )

        single_results = {
            "all": list(single_results["all"].values()),
            "bracket": list(single_results["bracket"].values()),
            "playoff": list(single_results["playoff"].values()),
        }

        all_time_results = {
            "all": list(all_time_results["all"].values()),
            "bracket": list(all_time_results["bracket"].values()),
            "playoff": list(all_time_results["playoff"].values()),
        }
        return Response((single_results, all_time_results))

    def _get_single_results(
        self, season: Season | None = None, allow_zero_played: bool = False
    ):
        home_results = (
            self.queryset.alias(
                home_score=F("home_matches__home_first_round_score")
                + F("home_matches__home_second_round_score"),
                home_opp_score=F("home_matches__away_first_round_score")
                + F("home_matches__away_second_round_score"),
                home_id=F("home_matches__pk"),
                best_round_match=Case(
                    When(
                        home_matches__home_first_round_score__lt=F(
                            "home_matches__home_second_round_score"
                        ),
                        then=F("home_matches__home_first_round_score"),
                    ),
                    default=F("home_matches__home_second_round_score"),
                ),
                points=Case(
                    When(home_matches__result__exact=Value("home_win"), then=2),
                    When(
                        home_matches__result__exact=Value("home_win_by_forfeit"), then=2
                    ),
                    When(home_matches__result__exact=Value("draw"), then=1),
                    default=0,
                ),
                won=Case(
                    When(home_matches__result__exact=Value("home_win"), then=1),
                    When(
                        home_matches__result__exact=Value("home_win_by_forfeit"), then=1
                    ),
                    default=0,
                ),
                lost=Case(
                    When(home_matches__result__exact=Value("away_win"), then=1),
                    When(
                        home_matches__result__exact=Value("away_win_by_forfeit"),
                        then=1,
                    ),
                    default=0,
                ),
                draw=Case(
                    When(home_matches__result__exact=Value("draw"), then=1),
                    default=0,
                ),
            )
            .values(
                "id",
                "current_name",
                "current_abbreviation",
                "team_id",
                "bracket",
                "season__year",
                "home_matches__post_season",
                "bracket_placement",
                "home_matches__match_type",
                "second_stage_bracket",
            )
            .annotate(
                season=F("season__year"),
                playoff=F("home_matches__post_season"),
                matches_lost=Sum("lost"),
                matches_won=Sum("won"),
                matches_tie=Sum("draw"),
                matches_played=F("matches_lost") + F("matches_won") + F("matches_tie"),
                weighted_sum=Sum("home_score"),
                best_round=Min("best_round_match"),
                best_match=Min("home_score"),
                clearences=(
                    Count(
                        "home_id", filter=Q(home_matches__home_first_round_score__lte=0)
                    )
                    + Count(
                        "home_id",
                        filter=Q(home_matches__home_second_round_score__lte=0),
                    )
                ),
                points_total=Sum("points"),
                match_type=F("home_matches__match_type"),
            )
        )

        away_results = (
            self.queryset.alias(
                away_score=F("away_matches__away_first_round_score")
                + F("away_matches__away_second_round_score"),
                away_opp_score=F("away_matches__home_first_round_score")
                + F("away_matches__home_second_round_score"),
                away_id=F("away_matches__pk"),
                playoff=F("away_matches__post_season"),
                best_round_match=Case(
                    When(
                        away_matches__away_first_round_score__lt=F(
                            "away_matches__away_second_round_score"
                        ),
                        then=F("away_matches__away_first_round_score"),
                    ),
                    default=F("away_matches__away_second_round_score"),
                ),
                points=Case(
                    When(away_matches__result__exact=Value("away_win"), then=2),
                    When(
                        away_matches__result__exact=Value("away_win_by_forfeit"), then=2
                    ),
                    When(away_matches__result__exact=Value("draw"), then=1),
                    default=0,
                ),
                won=Case(
                    When(away_matches__result__exact=Value("away_win"), then=1),
                    When(
                        away_matches__result__exact=Value("away_win_by_forfeit"), then=1
                    ),
                    default=0,
                ),
                lost=Case(
                    When(away_matches__result__exact=Value("home_win"), then=1),
                    When(
                        away_matches__result__exact=Value("home_win_by_forfeit"),
                        then=1,
                    ),
                    default=0,
                ),
                draw=Case(
                    When(away_matches__result__exact=Value("draw"), then=1),
                    default=0,
                ),
            )
            .values(
                "id",
                "team_id",
                "season__year",
                "away_matches__post_season",
                "current_name",
                "current_abbreviation",
                "bracket",
                "bracket_placement",
                "away_matches__match_type",
                "second_stage_bracket",
            )
            .annotate(
                season=F("season__year"),
                playoff=F("away_matches__post_season"),
                matches_lost=Sum("lost"),
                matches_won=Sum("won"),
                matches_tie=Sum("draw"),
                matches_played=F("matches_lost") + F("matches_won") + F("matches_tie"),
                weighted_sum=Sum("away_score"),
                best_round=Min("best_round_match"),
                best_match=Min("away_score"),
                clearences=(
                    Count(
                        "away_id", filter=Q(away_matches__away_first_round_score__lte=0)
                    )
                    + Count(
                        "away_id",
                        filter=Q(away_matches__away_second_round_score__lte=0),
                    )
                ),
                points_total=Sum("points"),
                match_type=F("away_matches__match_type"),
            )
        )

        single_results = {
            "all": {},
            "bracket": {},
            "first_stage": {},
            "playoff": {},
        }

        for result_set in (home_results, away_results):
            for result in result_set:
                # Ignore teams that have not played any matches
                if result["matches_played"] == 0 and allow_zero_played is False:
                    continue
                # Ignore superweekend games
                if result["match_type"] and result["match_type"] > 30:
                    continue
                index = result["id"]
                if result["playoff"] and index not in single_results["playoff"]:
                    single_results["playoff"][index] = result.copy()
                    continue
                elif not result["playoff"] and index not in single_results["bracket"]:
                    single_results["bracket"][index] = result.copy()
                    if (
                        str(result["match_type"]) == "1"
                        and index not in single_results["first_stage"]
                    ):
                        single_results["first_stage"][index] = result.copy()
                    continue

                if (
                    str(result["match_type"]) == "1"
                    and index not in single_results["first_stage"]
                ):
                    single_results["first_stage"][index] = result.copy()

                stage_key = "playoff" if result["playoff"] else "bracket"
                if index not in single_results[stage_key]:
                    single_results[stage_key][index] = result.copy()
                    continue

                if stage_key == "bracket" and str(result["match_type"]) == "1":
                    if index not in single_results["first_stage"]:
                        single_results["first_stage"][index] = result.copy()
                    team_stats_first_stage = single_results["first_stage"][index]
                    team_stats_first_stage["matches_lost"] += result["matches_lost"]
                    team_stats_first_stage["matches_won"] += result["matches_won"]
                    team_stats_first_stage["matches_tie"] += result["matches_tie"]
                    team_stats_first_stage["matches_played"] += result["matches_played"]
                    team_stats_first_stage["clearences"] += result["clearences"]
                    team_stats_first_stage["points_total"] += result["points_total"]

                    if (
                        team_stats_first_stage["weighted_sum"] is not None
                        and result["weighted_sum"] is not None
                    ):
                        team_stats_first_stage["weighted_sum"] += result["weighted_sum"]
                        team_stats_first_stage["best_round"] = min(
                            result["best_round"], team_stats_first_stage["best_round"]
                        )
                        team_stats_first_stage["best_match"] = min(
                            result["best_match"], team_stats_first_stage["best_match"]
                        )
                    elif (
                        team_stats_first_stage["weighted_sum"] is None
                        and result["weighted_sum"] is not None
                    ):
                        team_stats_first_stage["weighted_sum"] = result["weighted_sum"]
                        team_stats_first_stage["best_round"] = result["best_round"]
                        team_stats_first_stage["best_match"] = result["best_match"]

                team_stats = single_results[stage_key][index]
                team_stats["matches_lost"] += result["matches_lost"]
                team_stats["matches_won"] += result["matches_won"]
                team_stats["matches_tie"] += result["matches_tie"]
                team_stats["matches_played"] += result["matches_played"]
                team_stats["clearences"] += result["clearences"]
                team_stats["points_total"] += result["points_total"]

                if (
                    team_stats["weighted_sum"] is not None
                    and result["weighted_sum"] is not None
                ):
                    team_stats["weighted_sum"] += result["weighted_sum"]
                    team_stats["best_round"] = min(
                        result["best_round"], team_stats["best_round"]
                    )
                    team_stats["best_match"] = min(
                        result["best_match"], team_stats["best_match"]
                    )
                elif (
                    team_stats["weighted_sum"] is None
                    and result["weighted_sum"] is not None
                ):
                    team_stats["weighted_sum"] = result["weighted_sum"]
                    team_stats["best_round"] = result["best_round"]
                    team_stats["best_match"] = result["best_match"]

        single_results_all = single_results["all"]
        for key in ("bracket", "playoff"):
            for result in single_results[key].values():
                if result["id"] not in single_results_all:
                    single_results_all[result["id"]] = result.copy()
                    continue
                team_season_all_results = single_results_all[result["id"]]
                team_season_all_results["matches_lost"] += result["matches_lost"]
                team_season_all_results["matches_won"] += result["matches_won"]
                team_season_all_results["matches_tie"] += result["matches_tie"]
                team_season_all_results["matches_played"] += result["matches_played"]
                team_season_all_results["clearences"] += result["clearences"]
                team_season_all_results["points_total"] += result["points_total"]

                if (
                    team_season_all_results["weighted_sum"] is not None
                    and result["weighted_sum"] is not None
                ):
                    team_season_all_results["weighted_sum"] += result["weighted_sum"]
                    team_season_all_results["best_round"] = min(
                        result["best_round"], team_season_all_results["best_round"]
                    )
                    team_season_all_results["best_match"] = min(
                        result["best_match"], team_season_all_results["best_match"]
                    )
                elif (
                    team_season_all_results["weighted_sum"] is None
                    and result["weighted_sum"] is not None
                ):
                    team_season_all_results["weighted_sum"] = result["weighted_sum"]
                    team_season_all_results["best_round"] = result["best_round"]
                    team_season_all_results["best_match"] = result["best_match"]

        for result in single_results["all"].values():
            if result.get("weighted_sum") is None:
                result["weighted_sum"] = 0
            result["match_average"] = (
                round(result["weighted_sum"] / result["matches_played"], 2)
                if result["matches_played"]
                else "NaN"
            )

        for result in single_results["bracket"].values():
            if result.get("weighted_sum") is None:
                result["weighted_sum"] = 0
            result["match_average"] = (
                round(result["weighted_sum"] / result["matches_played"], 2)
                if result["matches_played"]
                else "NaN"
            )
            result["points_average"] = (
                round(result["points_total"] / result["matches_played"], 2)
                if result["matches_played"]
                else "NaN"
            )
            if result["matches_played"] == 0:
                single_results["first_stage"][result["id"]] = result.copy()

        for result in single_results["first_stage"].values():
            if result.get("weighted_sum") is None:
                result["weighted_sum"] = 0
            result["points_average"] = (
                round(result["points_total"] / result["matches_played"], 2)
                if result["matches_played"]
                else "NaN"
            )
            result["match_average"] = (
                round(result["weighted_sum"] / result["matches_played"], 2)
                if result["matches_played"]
                else "NaN"
            )
            if str(result["season"]) in ["2025", "2026"]:
                seq = ExtraBracketStagePlacement.objects.filter(
                    team_in_season=result["id"], stage=1
                ).order_by()
                if len(seq):
                    result["bracket_placement"] = seq[0].placement

        single_results["accolades"] = {}
        accolades = TeamAccolade.objects.filter(status="resolved").select_related(
            "team", "accolade", "season"
        )
        if season is not None:
            accolades = accolades.filter(season=season)
        all_team_ids = [team["id"] for team in single_results["all"].values()]
        accolades = accolades.filter(team__in=all_team_ids)
        for accolade in accolades:
            if accolade.team is None:
                continue
            elif accolade.team.pk not in single_results["accolades"]:
                single_results["accolades"][accolade.team.pk] = []

            single_results["accolades"][accolade.team.pk].append(
                {
                    "name": accolade.accolade.name,
                    "season": accolade.season.year,
                    "placement": accolade.placement,
                    "icon": accolade.accolade.icon,
                }
            )

        return single_results


@extend_schema(
    tags=["matches"],
    description="List all matches filtered by season and optional parameters (post_season and super_weekend)",
    parameters=[
        OpenApiParameter(
            name="season",
            type=OpenApiTypes.INT,
            location=OpenApiParameter.QUERY,
            required=False,
            description="Season ID to filter matches by",
        ),
        OpenApiParameter(
            name="super_weekend",
            type=OpenApiTypes.BOOL,
            location=OpenApiParameter.QUERY,
            required=False,
            description="Filter matches by super weekend status",
        ),
        OpenApiParameter(
            name="post_season",
            type=OpenApiTypes.BOOL,
            location=OpenApiParameter.QUERY,
            required=False,
            description="Filter matches by post-season status. Only used if super_weekend is false",
        ),
    ],
    responses={200: serializers.MatchListSerializer(many=True)},
)
class MatchList(views.APIView):
    """
    List all matches
    """

    # throttle_classes = [AnonRateThrottle]
    queryset = (
        Match.objects.select_related(
            "home_team__team",
            "away_team__team",
            "season",
        )
        .prefetch_related("home_team__players", "away_team__players")
        .all()
    )

    def get(self, request):
        season = get_season(request)
        super_weekend = get_super(request)
        if not super_weekend:
            post_season = get_post_season(request)
            key = "all_matches_" + str(season.year)
            if post_season is not None:
                key += "_post_season" if post_season else "_regular_season"
            # TODO The season list will expand every season, so we don't cache current
            # season matches as the cache invalidation is right now an headache.
            if get_current_season() == season:
                all_matches = None
            else:
                all_matches = getFromCache(key)
            if all_matches is None:
                if post_season is None:
                    self.queryset = self.queryset.filter(season=season)
                else:
                    self.queryset = self.queryset.filter(
                        season=season, post_season=post_season, match_type__lte=29
                    )
                serializer = serializers.MatchListSerializer(
                    self.queryset, many=True, context={"season": season}
                )
                all_matches = serializer.data
                if get_current_season() != season:
                    setToCache(key, all_matches)
        else:
            key = "all_matches_super_weekend" + str(season.year)
            all_matches = getFromCache(key)
            if all_matches is None:
                self.queryset = self.queryset.filter(
                    season=season, match_type__gte=32
                ).filter(match_type__lte=39)
                serializer = serializers.MatchListSerializer(
                    self.queryset, many=True, context={"season": season}
                )
                all_matches = serializer.data
                setToCache(key, all_matches)

        return Response(all_matches)


@extend_schema_view(
    get=extend_schema(
        tags=["matches"],
        description="Get detailed information for a specific match",
        responses={200: serializers.MatchDetailSerializer},
    ),
    patch=extend_schema(
        tags=["matches"],
        description="Update match scores or validation status. Home team captain can update scores, away team captain can validate.",
        request=serializers.MatchScoreSerializer,
        responses={
            200: serializers.MatchScoreSerializer,
            400: {"type": "object", "properties": {"detail": {"type": "string"}}},
        },
    ),
)
class MatchDetail(views.APIView):
    """
    Retrieve or update a Match instance
    """

    # throttle_classes = [AnonRateThrottle]
    queryset = Match.objects.all()
    permission_classes = [MatchDetailPermission]

    def get(self, request, pk):
        match = get_object_or_404(self.queryset, pk=pk)
        serializer = serializers.MatchDetailSerializer(match)
        return Response(serializer.data)

    def patch(self, request, pk, format=None):
        match = get_object_or_404(self.queryset, pk=pk)
        season = match.season
        self.check_object_permissions(request, match)
        # Update user session (so that it wont expire..)
        request.session.modified = True
        serializer = serializers.MatchScoreSerializer(
            match, data=request.data, partial=True
        )
        if serializer.is_valid():
            serializer.save()
            player_ids = (
                match.throw_set.all().values_list("player__id", flat=True).distinct()  # type: ignore
            )
            for id in player_ids:
                reset_player_cache(id, str(season.year))
            reset_match_cache(match, season_year=str(season.year))
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@extend_schema_view(
    patch=extend_schema(
        tags=["throws"],
        description="Update throw scores. Only home team captain can modify throws.",
        request=serializers.ThrowSerializer,
        responses={
            200: serializers.ThrowSerializer,
            400: {"type": "object", "properties": {"detail": {"type": "string"}}},
        },
    ),
)
class ThrowAPI(generics.GenericAPIView, mixins.UpdateModelMixin):
    serializer_class = serializers.ThrowSerializer
    queryset = Throw.objects.all()
    permission_classes = [permissions.IsAuthenticated, IsCaptain, IsCaptainForThrow]

    def patch(self, request, *args, **kwargs):
        throw = self.get_object()
        response = self.partial_update(request, *args, **kwargs)
        if response.status_code < 400:
            season_year = str(throw.season.year)
            reset_match_cache(throw.match, season_year=season_year)
            if throw.player_id is not None:
                reset_player_cache(throw.player_id, season_year)
        return response


@extend_schema_view(
    get=extend_schema(
        tags=["seasons"],
        description="Get list of all seasons and the current season",
        responses={
            200: {
                "type": "array",
                "items": {"type": "array", "items": serializers.SeasonSerializer},
            }
        },
    ),
)
class SeasonsAPI(generics.GenericAPIView):
    queryset = Season.objects.all()

    def get(self, request):
        key = "all_seasons"
        all_seasons = None  # getFromCache(key)
        if all_seasons is None:
            all_seasons = serializers.SeasonSerializer(
                self.queryset.all(), many=True
            ).data
            setToCache(key, all_seasons)

        current_season = get_current_season()
        # TODO this serialzer maybe should be cached instead, but that's not that big deal IMO.
        current = serializers.SeasonSerializer(current_season).data

        return Response((all_seasons, current))


@extend_schema_view(
    get=extend_schema(
        tags=["super-weekends"],
        description="Get list of super weekends, optionally filtered by season",
        parameters=[
            OpenApiParameter(
                name="season",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Season ID to filter super weekends by",
            ),
        ],
        responses={200: serializers.SuperWeekendSerializer(many=True)},
    ),
)
class SuperWeekendAPI(generics.GenericAPIView):
    queryset = SuperWeekend.objects.all()

    def get(self, request):
        try:
            season_id = request.query_params.get("season")
            if season_id:
                season = Season.objects.get(id=season_id)
            else:
                raise Season.DoesNotExist
        except (Season.DoesNotExist, ValueError):
            season = None
        if season is None:
            key = "all_superweekends"
            super_weekends = getFromCache(key)

            if super_weekends is None:
                super_weekends = serializers.SuperWeekendSerializer(
                    self.queryset, many=True
                ).data
                setToCache(key, super_weekends)
        else:
            key = f"superweekend_{season.year!s}"
            super_weekends = getFromCache(key)

            if super_weekends is None:
                self.queryset = self.queryset.filter(season=season)
                super_weekends = serializers.SuperWeekendSerializer(self.queryset).data
                setToCache(key, super_weekends)
        return Response(super_weekends)


@extend_schema_view(
    patch=extend_schema(
        tags=["admin"],
        description="Admin endpoint to update team information for a season",
        request=serializers.TeamsInSeasonSerializer,
        responses={
            200: serializers.TeamsInSeasonSerializer,
            400: {"type": "object", "properties": {"detail": {"type": "string"}}},
        },
        auth=["IsAdminUser"],
    ),
)
class KyykkaAdminViewSet(generics.GenericAPIView, mixins.UpdateModelMixin):
    serializer_class = serializers.TeamsInSeasonSerializer
    queryset = TeamsInSeason.objects.all()
    permission_classes = [IsSuperUserOrAdmin]

    def patch(self, request, *args, **kwargs):
        cache_reset_key("all_teams")
        return self.partial_update(request, *args, **kwargs)


@extend_schema_view(
    post=extend_schema(
        tags=["admin"],
        description="Admin endpoint to create new matches",
        request=serializers.AdminMatchSerializer,
        responses={
            200: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "message": {"type": "string"},
                },
            },
            400: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "message": {"type": "string"},
                },
            },
        },
        auth=["IsAdminUser"],
    ),
)
class KyykkaAdminMatchViewSet(generics.GenericAPIView):
    serializer_class = serializers.AdminMatchSerializer
    permission_classes = [IsSuperUserOrAdmin]

    def post(self, request, *args, **kwargs):
        try:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response({"success": True, "message": ""})
        except Exception as e:
            return Response(
                {
                    "success": False,
                    "message": f"Something failed: {e}",
                },
                status=400,
            )


@extend_schema_view(
    patch=extend_schema(
        tags=["admin"],
        description="Admin endpoint to update super weekend information",
        request=serializers.SuperWeekendSerializer,
        responses={
            200: serializers.SuperWeekendSerializer,
            400: {"type": "object", "properties": {"detail": {"type": "string"}}},
        },
        auth=["IsAdminUser"],
    ),
)
class KyykkaAdminSuperViewSet(generics.GenericAPIView, mixins.UpdateModelMixin):
    serializer_class = serializers.SuperWeekendSerializer
    queryset = SuperWeekend.objects.all()
    permission_classes = [IsSuperUserOrAdmin]

    def patch(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)


@extend_schema_view(
    get=extend_schema(
        tags=["news"],
        description="Get list of news articles",
        responses={200: serializers.NewsSerializer(many=True)},
    ),
    post=extend_schema(
        tags=["news"],
        description="Create a new news article",
        request=serializers.NewsSerializer,
        responses={
            200: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "message": {"type": "string"},
                },
            },
            400: {
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "message": {"type": "string"},
                },
            },
        },
    ),
    patch=extend_schema(
        tags=["news"],
        description="Update an existing news article",
        request=serializers.NewsSerializer,
        responses={200: serializers.NewsSerializer},
    ),
)
class NewsAPI(generics.GenericAPIView, mixins.UpdateModelMixin):
    serializer_class = serializers.NewsSerializer
    queryset = News.objects.all()

    def get(self, request):
        serializer = serializers.NewsSerializer(self.queryset.all(), many=True)
        return Response(serializer.data)

    def patch(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    def post(self, request):
        try:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(
                {"success": True, "message": "Uusi uutinen onnistuneesti tehty!"}
            )
        except Exception as e:
            return Response(
                {
                    "success": False,
                    "message": f"Something failed: {e}",
                },
                status=400,
            )


@extend_schema_view(
    list=extend_schema(
        tags=["throws"],
        description="List all throws with player stats, optionally filtered by season",
        parameters=[
            OpenApiParameter(
                name="season",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Season ID to filter throws by",
            ),
        ],
        responses={200: serializers.PlayerListSerializer(many=True)},
    ),
    retrieve=extend_schema(
        tags=["throws"],
        description="Get detailed throw statistics for a specific player",
        responses={
            200: {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "player_name": {"type": "string"},
                    "stats_per_seasons": {"type": "array", "items": {"type": "object"}},
                    "all_time_stats": {"type": "object"},
                    "matches_per_period": {
                        "type": "array",
                        "items": {"type": "object"},
                    },
                    "matches_both_periods": {
                        "type": "array",
                        "items": {"type": "object"},
                    },
                },
            }
        },
    ),
)
class ThrowsAPI(viewsets.ReadOnlyModelViewSet):
    queryset = Throw.objects.select_related("season", "team", "match").exclude(
        player__isnull=True
    )
    serializer_class = serializers.PlayerListSerializer

    def list(self, request: Request, format=None) -> Response:
        season_id = request.query_params.get("season", None)
        season: Season | None = None

        # Prefilter by season if provided
        if season_id is not None:
            season = get_season(request)
            self.queryset = self.queryset.filter(season=season)
        # TODO cache this bitch if already calculated once
        throws = (
            self.queryset.filter(match__match_type__lt=31, match__is_validated=True)
            .alias(
                # Cast the scores to integers for >= 6 counting
                **scores_casted_to_int(),
                non_throws=count_non_throws(),
                weighted_throw_count=F("throw_turn") * (4 - F("non_throws")),
                _scaled_points=scaled_points(),
                round_score=get_correct_round_score(),
            )
            .alias(
                clearence=Case(
                    When(round_score__lte=0, then=1),
                    default=0,
                    output_field=SmallIntegerField(),
                ),
                clearence_throws=Case(
                    When(Q(throw_turn=1) & Q(round_score__in=[-7, -6]), then=1),
                    When(Q(throw_turn=2) & Q(round_score__in=[-5, -4]), then=1),
                    When(Q(throw_turn=3) & Q(round_score__in=[-3, -2]), then=1),
                    When(Q(throw_turn=4) & Q(round_score__in=[-1, 0]), then=1),
                    default=0,
                    type=SmallIntegerField(),
                ),
            )
            .values("player")
            .annotate(
                player_name=Concat(
                    "player__first_name", Value(" "), "player__last_name"
                ),
                team_name=F("team__current_abbreviation"),
                throw_turn=F("throw_turn"),
                playoff=F("match__post_season"),
                score_total=Sum("st") + Sum("nd") + Sum("rd") + Sum("th"),
                pikes_total=count_field_total("h", *score_fields),
                zeros_total=count_field_total("0", *score_fields),
                gte_six_total=count_field_total(6, *casted_score_fields, gte=True),
                match_count=Count("match", distinct=True),
                rounds_total=Count("pk"),
                throws_total=Count("pk") * 4 - Sum("non_throws"),
                clearence_count=Sum("clearence"),
                clearence_throws_total=Sum("clearence_throws"),
                scaled_points=Sum("_scaled_points"),
                weighted_throw_total=Sum("weighted_throw_count"),
                season=F("season__year"),
            )
        )
        ids = set([result["player"] for result in throws])

        # Add the players that haven't thrown at all
        players = PlayersInTeam.objects.select_related(
            "team_season__season", "player", "team_season"
        )

        throws = list(throws)

        if season is not None:
            players = players.filter(team_season__season=season)
        players = players.exclude(player__in=ids)

        throws.extend(
            [
                {
                    "player": player.player.pk,
                    "player_name": player.player.full_name,
                    "team_name": player.team_season.current_abbreviation,
                    "season": player.team_season.season.year,
                    "playoff": False,
                }
                for player in players
            ]
        )

        # Add player accolades to data
        accolades_qs = (
            PlayerAccolade.objects.filter(season=season)
            .annotate(
                name=F("accolade__name"),
                description=F("accolade__description"),
                icon=F("accolade__icon"),
            )
            .values()
        )
        accolades_by_player: dict[int, list] = {}
        for accolade in accolades_qs:
            _id = accolade["player_id"]
            if accolade["name"] == "Henkkari-Cup":
                if accolade["placement"] == 1:
                    accolade["name"] = "Henkkari-Cupin Mestari"
                else:
                    continue

            if _id not in accolades_by_player:
                accolades_by_player[_id] = []

            accolades_by_player[_id].append(accolade)

        for player_data in throws:
            if (_id := player_data["player"]) in accolades_by_player:
                player_data["accolades"] = accolades_by_player[_id]

        return Response(throws)

    def retrieve(self, request: Request, pk=None) -> Response | None:
        assert pk is not None
        players_data = (
            self.queryset.filter(
                player=pk, match__match_type__lt=31, match__is_validated=True
            )
            .alias(
                # Cast the scores to integers for >= 6 counting
                **scores_casted_to_int(),
                non_throws=count_non_throws(),
                weighted_throw_count=F("throw_turn") * (4 - F("non_throws")),
                _scaled_points=scaled_points(),
                _score_total=F("st") + F("nd") + F("rd") + F("th"),
                _avg_round_score=F("_score_total") / (4 - F("non_throws")),
                round_score=get_correct_round_score(),
            )
            .alias(
                clearence=Case(
                    When(round_score__lte=0, then=1),
                    default=0,
                    output_field=SmallIntegerField(),
                ),
                clearence_throws=Case(
                    When(Q(throw_turn=1) & Q(round_score__in=[-7, -6]), then=1),
                    When(Q(throw_turn=2) & Q(round_score__in=[-5, -4]), then=1),
                    When(Q(throw_turn=3) & Q(round_score__in=[-3, -2]), then=1),
                    When(Q(throw_turn=4) & Q(round_score__in=[-1, 0]), then=1),
                    default=0,
                    type=SmallIntegerField(),
                ),
            )
        )

        season_data = (
            players_data.values("player")
            .annotate(
                team_name=F("team__current_abbreviation"),
                score_total=Sum("_score_total"),
                pikes_total=count_field_total("h", *score_fields),
                zeros_total=count_field_total("0", *score_fields),
                ones_total=count_field_total("1", *score_fields),
                twos_total=count_field_total("2", *score_fields),
                threes_total=count_field_total("3", *score_fields),
                fours_total=count_field_total("4", *score_fields),
                fives_total=count_field_total("5", *score_fields),
                gte_six_total=count_field_total(6, *casted_score_fields, gte=True),
                match_count=Count("match", distinct=True),
                rounds_total=Count("pk"),
                throws_total=Count("pk") * 4 - Sum("non_throws"),
                scaled_points=Sum("_scaled_points"),
                weighted_throw_total=Sum("weighted_throw_count"),
                season=F("season__year"),
                clearence_count=Sum("clearence"),
                clearence_throws_total=Sum("clearence_throws"),
                position_one_throws=(
                    4 * Count("pk", filter=Q(throw_turn=1))
                    - Sum("non_throws", filter=Q(throw_turn=1))
                ),
                position_two_throws=(
                    4 * Count("pk", filter=Q(throw_turn=2))
                    - Sum("non_throws", filter=Q(throw_turn=2))
                ),
                position_three_throws=(
                    4 * Count("pk", filter=Q(throw_turn=3))
                    - Sum("non_throws", filter=Q(throw_turn=3))
                ),
                position_four_throws=(
                    4 * Count("pk", filter=Q(throw_turn=4))
                    - Sum("non_throws", filter=Q(throw_turn=4))
                ),
                avg_score=rounded_divison("score_total", "throws_total"),
                avg_scaled_points=rounded_divison("scaled_points", "throws_total"),
                avg_position=rounded_divison("weighted_throw_total", "throws_total"),
                pike_percentage=rounded_divison("pikes_total", "throws_total", True),
                avg_score_position_one=Round(
                    Sum("_score_total", filter=Q(throw_turn=1))
                    / F("position_one_throws"),
                    precision=2,
                    output_field=FloatField(),
                )
                if F("position_one_throws")
                else Value("NaN"),
                avg_score_position_two=Round(
                    Sum("_score_total", filter=Q(throw_turn=2))
                    / F("position_two_throws"),
                    precision=2,
                    output_field=FloatField(),
                )
                if F("position_two_throws")
                else Value("NaN"),
                avg_score_position_three=Round(
                    Sum("_score_total", filter=Q(throw_turn=3))
                    / F("position_three_throws"),
                    precision=2,
                    output_field=FloatField(),
                )
                if F("position_three_throws")
                else Value("NaN"),
                avg_score_position_four=Round(
                    Sum("_score_total", filter=Q(throw_turn=4))
                    / F("position_four_throws"),
                    precision=2,
                    output_field=FloatField(),
                )
                if F("position_four_throws")
                else Value("NaN"),
            )
            .order_by("season")
        )

        all_time_stats = season_data.aggregate(
            season_count=Count("season"),
            matches=Sum("match_count"),
            rounds=Sum("rounds_total"),
            throws=Sum("throws_total"),
            pikes=Sum("pikes_total"),
            zeros=Sum("zeros_total"),
            scores=Sum("score_total"),
            gte_six=Sum("gte_six_total"),
            clearences=Sum("clearence_count"),
            scaled_points_total=Sum("scaled_points"),
            avg_score=rounded_divison("scores", "throws"),
            avg_scaled_points=rounded_divison("scaled_points_total", "throws"),
            avg_position=Round(
                Sum("weighted_throw_total") / F("throws"),
                precision=2,
                output_field=FloatField(),
            )
            if F("throws")
            else Value("NaN"),
            pike_percentage=rounded_divison("pikes", "throws", True),
        )
        user = UserProxy.objects.get(pk=pk)

        matches_per_period = players_data.annotate(
            own_team_score=Case(
                When(
                    match__home_team=F("team"),
                    then=Case(
                        When(throw_round=1, then=F("match__home_first_round_score")),
                        default=F("match__home_second_round_score"),
                    ),
                ),
                When(
                    match__away_team=F("team"),
                    then=Case(
                        When(throw_round=1, then=F("match__away_first_round_score")),
                        default=F("match__away_second_round_score"),
                    ),
                ),
                output_field=SmallIntegerField(),
            ),
            opponent_score=Case(
                When(
                    match__home_team=F("team"),
                    then=Case(
                        When(throw_round=1, then=F("match__away_first_round_score")),
                        default=F("match__away_second_round_score"),
                    ),
                ),
                When(
                    match__away_team=F("team"),
                    then=Case(
                        When(throw_round=1, then=F("match__home_first_round_score")),
                        default=F("match__home_second_round_score"),
                    ),
                ),
                output_field=SmallIntegerField(),
            ),
            score=F("_score_total"),
            oppenent_name=Case(
                When(
                    match__home_team=F("team"),
                    then=F("match__away_team__current_abbreviation"),
                ),
                default=F("match__home_team__current_abbreviation"),
                output_field=CharField(),
            ),
            time=F("match__match_time"),
            avg_round_score=Round(
                F("_avg_round_score"), precision=2, output_field=FloatField()
            ),
            season_name=F("season__year"),
        )

        matches_both_periods = (
            players_data.alias(
                first=Case(
                    When(throw_round=1, then=F("score_first")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
                second=Case(
                    When(throw_round=1, then=F("score_second")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
                third=Case(
                    When(throw_round=1, then=F("score_third")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
                fourth=Case(
                    When(throw_round=1, then=F("score_fourth")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
                fifth=Case(
                    When(throw_round=2, then=F("score_first")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
                sixth=Case(
                    When(throw_round=2, then=F("score_second")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
                seventh=Case(
                    When(throw_round=2, then=F("score_third")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
                eighth=Case(
                    When(throw_round=2, then=F("score_fourth")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
                position_one=Case(
                    When(throw_round=1, then=F("throw_turn")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
                position_two=Case(
                    When(throw_round=2, then=F("throw_turn")),
                    default=Value("-"),
                    output_field=CharField(),
                ),
            )
            .values("match", "season")
            .annotate(
                time=F("match__match_time"),
                opponent_name=Case(
                    When(
                        match__home_team=F("team"),
                        then=F("match__away_team__current_abbreviation"),
                    ),
                    default=F("match__home_team__current_abbreviation"),
                    output_field=CharField(),
                ),
                position_one=Max("position_one"),
                position_two=Max("position_two"),
                score=Sum("_score_total"),
                first=Max("first"),
                second=Max("second"),
                third=Max("third"),
                fourth=Max("fourth"),
                fifth=Max("fifth"),
                sixth=Max("sixth"),
                seventh=Max("seventh"),
                eighth=Max("eighth"),
                score_per_throw=Round(
                    F("score") / (4 * Count("pk") - Sum("non_throws")),
                    precision=2,
                    output_field=FloatField(),
                ),
                own_team_score=Case(
                    When(
                        match__home_team=F("team"),
                        then=F("match__home_first_round_score")
                        + F("match__home_second_round_score"),
                    ),
                    default=F("match__away_first_round_score")
                    + F("match__away_second_round_score"),
                    output_field=SmallIntegerField(),
                ),
                opponent_score=Case(
                    When(
                        match__home_team=F("team"),
                        then=F("match__away_first_round_score")
                        + F("match__away_second_round_score"),
                    ),
                    default=F("match__home_first_round_score")
                    + F("match__home_second_round_score"),
                    output_field=SmallIntegerField(),
                ),
                season_name=F("season__year"),
            )
        )

        return Response(
            {
                "id": user.pk,
                "player_name": user.full_name,
                "stats_per_seasons": season_data,
                "all_time_stats": all_time_stats,
                # .values() needed, as the query doesn't have one yet.
                "matches_per_period": matches_per_period.values(),
                "matches_both_periods": matches_both_periods,
            }
        )


class AllcoladeViewSet(viewsets.ViewSet):
    """ViewSet for retrieving player and team accolades."""

    def list(self, request: Request) -> Response:
        """Retrieve all player and team accolades from all seasons."""

        season_id = request.query_params.get("seasonId")
        player_id = request.query_params.get("playerId")
        team_id = request.query_params.get("teamId")

        player_accolades = PlayerAccolade.objects.select_related(
            "accolade", "season", "player"
        )
        team_accolades = TeamAccolade.objects.select_related(
            "accolade", "season", "team"
        )
        pair_accolades = PairAccolade.objects.select_related(
            "accolade", "season", "player1", "player2"
        )

        if season_id is not None:
            player_accolades = player_accolades.filter(season=season_id)
            team_accolades = team_accolades.filter(season=season_id)
            pair_accolades = pair_accolades.filter(season=season_id)
        if player_id is not None:
            player_accolades = player_accolades.filter(player=player_id)
            player_teams = TeamsInSeason.objects.filter(
                playersinteam__player=player_id
            ).distinct()
            team_accolades = team_accolades.filter(team__in=player_teams)
            pair_accolades = pair_accolades.filter(
                Q(player1=player_id) | Q(player2=player_id)
            )
        if team_id is not None:
            team_accolades = team_accolades.filter(team__team=team_id)

            accetable_players = set(
                PlayersInTeam.objects.filter(team_season__team=team_id)
                .annotate(season=F("team_season__season"))
                .values_list("player", "season")
            )

            player_accolades = [
                player_accolade
                for player_accolade in player_accolades
                if (player_accolade.player_id, player_accolade.season_id)
                in accetable_players
            ]

        player_data = serializers.PlayerAccoladeSerializer(
            player_accolades, many=True
        ).data
        team_data = serializers.TeamAccoladeSerializer(team_accolades, many=True).data
        pair_data = serializers.PairAccoladeSerializer(pair_accolades, many=True).data

        if team_id is not None:
            # Add bracket stage accolades if team didn't won
            bracket_placements = (
                TeamsInSeason.objects.filter(team=team_id)
                .annotate(
                    org_name=F("team__abbreviation"), season_year=F("season__year")
                )
                .values()
            )
            # HACK Id that is likely be outside of reachable ids
            _id = 10_000
            for team_placement in bracket_placements:
                placement = team_placement["bracket_placement"]
                name = team_placement["current_abbreviation"]

                _id += 1
                if team_placement["season_year"] in ("2021", "2023", "2024"):
                    # This is always a winner as MaHaLasKu is the only loser finalist
                    if placement == 1 and name != "MaHaLasKu":
                        continue
                    name = f"Runkosarjan lohkon {placement}. sija"
                    if placement == 1:
                        icon = "hopea.ico"
                    else:
                        icon = None
                else:
                    if placement == 1:
                        continue
                    elif placement == 2:
                        icon = "hopea.ico"
                    elif placement == 3:
                        icon = "pronssi.ico"
                    else:
                        icon = None
                    name = f"Runkosarja {placement}. sija"
                team_data.append(
                    {
                        "id": _id,
                        "accolade": {
                            "name": name,
                            "description": "",
                            "icon": icon,
                        },
                        "season": team_placement["season_id"],
                        "season_year": team_placement["season_year"],
                        "team": team_placement["id"],
                        "team_id": team_placement["team_id"],
                        "placement": placement,
                        "non_team_name": "",
                        "org_name": team_placement["org_name"],
                    }
                )

        # Get player accolades that come from team accolades
        player_team_accolades: list[dict[str, t.Any]] = []
        majors = ["Runkosarjamestaruus", "Liigamestaruus", "SuperWeekend-Cup"]
        for team_accolade in team_accolades:
            if team_accolade.accolade.name not in majors:
                continue
            if team_accolade.placement is None or team_accolade is None:
                continue
            if (
                team_accolade.accolade.name != "Liigamestaruus"
                and team_accolade.placement != 1
            ):
                continue
            if (
                team_accolade.accolade.name == "Liigamestaruus"
                and team_accolade.placement > 3
            ):
                continue

            players = PlayersInTeam.objects.filter(team_season=team_accolade.team)
            player_user_ids = {player.player.pk for player in players}
            matches_per_player = (
                Throw.objects.filter(
                    player__in=player_user_ids, team=team_accolade.team
                )
                .values("player")
                .annotate(total_matches=Count("match", distinct=True))
                .filter(total_matches__gte=2)
            )
            trophy_players = {player["player"] for player in matches_per_player}

            def add_accolade(player: PlayersInTeam, accolade: TeamAccolade):
                player_team_accolades.append(
                    {
                        "id": player.player.pk,
                        "name": player.player.full_name,
                        "season": accolade.season.year,
                        "accolade_name": accolade.accolade.name,
                        "placement": accolade.placement,
                    }
                )

            for player in players:
                if team_accolade.accolade.name == "SuperWeekend-Cup" or (
                    team_accolade.accolade.name
                    in ["Liigamestaruus", "Runkosarjamestaruus"]
                    and player.player.pk in trophy_players
                ):
                    add_accolade(player, team_accolade)

        return Response(
            {
                "player_accolades": player_data,
                "team_accolades": team_data,
                "player_team_accolades": player_team_accolades,
                "pair_accolades": pair_data,
            }
        )

    def retrieve(self, request: Request, pk: int | None = None) -> Response:
        """Retrieve all accolades for the given season index (pk)."""
        try:
            season = Season.objects.get(id=pk)
        except Season.DoesNotExist:
            return Response(
                {"detail": "Season not found."}, status=status.HTTP_404_NOT_FOUND
            )

        player_accolades = PlayerAccolade.objects.filter(season=season).select_related(
            "accolade", "season", "player"
        )
        team_accolades = TeamAccolade.objects.filter(season=season).select_related(
            "accolade", "season", "team"
        )
        # pair_accolades = PairAccolade.objects.filter(season=season).select_related(
        #     "accolade", "season", "player1", "player2"
        # )

        player_data = serializers.PlayerAccoladeSerializer(
            player_accolades, many=True
        ).data
        team_data = serializers.TeamAccoladeSerializer(team_accolades, many=True).data
        # pair_data = serializers.PairAccoladeSerializer(pair_accolades, many=True).data

        return Response(
            {
                "season_id": season.pk,
                "season_year": season.year,
                "player_accolades": player_data,
                "team_accolades": team_data,
            }
        )


class RecordViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Throw.objects.select_related("match", "player").all()

    def list(self, request: Request) -> Response:
        """List all records."""

        # Get all the best scores (up to 3) and all the throwers

        throw_records: list[list[dict[str, t.Any]] | None] = [None, None, None]
        current_records = [-999, -999, -999]

        loop_order = [
            ("score_first", "st"),
            ("score_second", "nd"),
            ("score_third", "rd"),
            ("score_fourth", "th"),
        ]

        pre_filttered_throws = (
            self.queryset.filter(match__is_validated=True)
            .annotate(
                st=Cast(F("score_first"), IntegerField()),
                nd=Cast(F("score_second"), IntegerField()),
                rd=Cast(F("score_third"), IntegerField()),
                th=Cast(F("score_fourth"), IntegerField()),
            )
            .filter(Q(st__gt=6) | Q(nd__gt=6) | Q(rd__gt=6) | Q(th__gt=6))
            .annotate(
                name=Concat(
                    "player__first_name",
                    Value(" "),
                    "player__last_name",
                ),
                time=F("match__match_time"),
            )
        )

        for throw_order, new_field in enumerate(["st", "nd", "rd", "th"], 1):
            throws = pre_filttered_throws.order_by(
                f"-{new_field}", "match__match_time"
            ).values(
                new_field,
                "name",
                "player",
                "time",
                "match",
                "match__match_type",
                "throw_round",
                "throw_turn",
            )

            for throw in throws:
                score = throw[new_field]
                if score < current_records[2]:
                    break
                record = {
                    "score": score,
                    "player_name": throw["name"],
                    "player_id": throw["player"],
                    "match_time": throw["time"],
                    "match_id": throw["match"],
                    "match_type": MatchTypes(throw["match__match_type"]).label,
                    "throw_order": throw_order,
                    "throw_round": throw["throw_round"],
                    "throw_turn": throw["throw_turn"],
                }

                if score > current_records[0]:
                    current_records[2] = current_records[1]
                    current_records[1] = current_records[0]
                    current_records[0] = score

                    throw_records[2] = throw_records[1]
                    throw_records[1] = throw_records[0]
                    throw_records[0] = [record]
                elif score == current_records[0]:
                    assert isinstance(throw_records[0], list)
                    throw_records[0].append(record)
                # Second
                elif score > current_records[1]:
                    current_records[2] = current_records[1]
                    current_records[1] = score

                    throw_records[2] = throw_records[1]
                    throw_records[1] = [record]
                elif score == current_records[1]:
                    assert isinstance(throw_records[1], list)
                    throw_records[1].append(record)
                # Third
                elif score > current_records[2]:
                    current_records[2] = score
                    throw_records[2] = [record]
                elif score == current_records[2]:
                    assert isinstance(throw_records[2], list)
                    throw_records[2].append(record)

        # Count all the throws that are >= 6
        last_shown_score = current_records[2]
        counts = {score: 0 for score in range(6, last_shown_score)}
        for field, new_field in loop_order:
            throws = (
                Throw.objects.filter(match__is_validated=True)
                .annotate(
                    **{new_field: Cast(F(field), IntegerField())},
                    name=Concat(
                        "player__first_name",
                        Value(" "),
                        "player__last_name",
                    ),
                )
                .aggregate(
                    **{
                        f"count_{score}": Count(
                            new_field, filter=Q(**{f"{new_field}": score})
                        )
                        for score in range(6, last_shown_score)
                    }
                )
            )

            for score in range(6, last_shown_score):
                counts[score] += throws.get(f"count_{score}", 0)

        throw_records_flatten = []
        for group in throw_records:
            if group is not None:
                throw_records_flatten.extend(group)
        throw_records_flatten.sort(key=lambda x: (-x["score"], x["match_time"]))

        # Top 10 round results
        top_matches_all = (
            Match.objects.select_related("home_team", "away_team")
            .filter(is_validated=True)
            .values(
                "id",
                "home_first_round_score",
                "home_second_round_score",
                "away_first_round_score",
                "away_second_round_score",
                "match_time",
                "match_type",
                "home_team__current_abbreviation",
                "away_team__current_abbreviation",
                "home_team__team",
                "away_team__team",
                "video_link",
                "stream_link",
            )
        )

        all_round_scores = []
        for match in top_matches_all:
            for team in ["home", "away"]:
                for _round in ["first", "second"]:
                    score = match[f"{team}_{_round}_round_score"]
                    r = 1 if _round == "first" else 2
                    if score is not None:
                        all_round_scores.append(
                            {
                                "score": score,
                                "match_id": match["id"],
                                "match_time": match["match_time"],
                                "match_type": MatchTypes(match["match_type"]).label,
                                "team_name": match[
                                    f"{team}_team__current_abbreviation"
                                ],
                                "team_id": match[f"{team}_team__team"],
                                "round": r,
                                "video_link": match["video_link"],
                                "stream_link": match["stream_link"],
                            }
                        )

        # Sort ONCE globally
        all_round_scores.sort(key=lambda x: (x["score"], x["match_time"]))

        # Take top 10 + ties
        tenth_score = all_round_scores[9]["score"]
        round_results = [s for s in all_round_scores if s["score"] <= tenth_score]

        # Top 10 match results
        top_matches = (
            Match.objects.select_related("home_team", "away_team")
            .filter(is_validated=True)
            .annotate(
                home_result=F("home_first_round_score") + F("home_second_round_score"),
                away_result=F("away_first_round_score") + F("away_second_round_score"),
                max_score=Least(
                    F("home_result"),
                    F("away_result"),
                    output_field=SmallIntegerField(),
                ),
            )
            .order_by("max_score", "match_time")
            .values(
                "id",
                "home_result",
                "home_first_round_score",
                "home_second_round_score",
                "away_result",
                "away_first_round_score",
                "away_second_round_score",
                "match_time",
                "match_type",
                "home_team__current_abbreviation",
                "away_team__current_abbreviation",
                "home_team__team",
                "away_team__team",
                "video_link",
                "stream_link",
            )[:50]
        )  # Get little buffer
        top_matches = list(top_matches)

        match_results: list[dict[str, t.Any]] = []
        worst_current_score = None
        for team in ["home", "away"]:
            # remove null values
            filtered_matches = [
                match for match in top_matches if match[f"{team}_result"] is not None
            ]

            filtered_matches.sort(key=lambda x: (x[f"{team}_result"], x["match_time"]))

            for match in filtered_matches:
                score = match[f"{team}_result"]
                if len(match_results) >= 10 and score > worst_current_score:
                    break
                elif len(match_results) >= 10 and score < worst_current_score:
                    # remove the worst score(s)
                    i = 0
                    new_worst = -20
                    while i < len(match_results):
                        if match_results[i]["score"] == worst_current_score:
                            match_results.pop(i)
                            continue
                        new_worst = max(new_worst, match_results[i]["score"])
                        i += 1
                    worst_current_score = new_worst
                elif len(match_results) < 10:
                    if worst_current_score is None or score > worst_current_score:
                        worst_current_score = score

                result = {
                    "score": score,
                    "match_id": match["id"],
                    "match_time": match["match_time"],
                    "match_type": MatchTypes(match["match_type"]).label,
                    "team_name": match[f"{team}_team__current_abbreviation"],
                    "team_id": match[f"{team}_team__team"],
                    "first_round": match[f"{team}_first_round_score"],
                    "second_round": match[f"{team}_second_round_score"],
                    "video_link": match["video_link"],
                    "stream_link": match["stream_link"],
                }
                match_results.append(result)

        # Top 10 most points earned per round
        top_round_points = (
            self.queryset.filter(match__is_validated=True)
            .annotate(
                st=Cast(F("score_first"), IntegerField()),
                nd=Cast(F("score_second"), IntegerField()),
                rd=Cast(F("score_third"), IntegerField()),
                th=Cast(F("score_fourth"), IntegerField()),
                score=F("st") + F("nd") + F("rd") + F("th"),
                match_time=F("match__match_time"),
                match_type=F("match__match_type"),
                player_name=Concat(
                    "player__first_name",
                    Value(" "),
                    "player__last_name",
                ),
                video_link=F("match__video_link"),
                stream_link=F("match__stream_link"),
            )
            .order_by("-score", "match_time")
            .values(
                "score",
                "player_name",
                "player",
                "match_time",
                "match",
                "match_type",
                "throw_round",
                "throw_turn",
                "video_link",
                "stream_link",
            )[:100]
        )
        top_round_points = list(top_round_points)

        # Include only all that are tied with the tenth best result
        tenth_score = top_round_points[9]["score"]
        i = 10
        while i < len(top_round_points):
            if top_round_points[i]["score"] < tenth_score:
                break
            i += 1
        player_round_records = top_round_points[:i]

        # Top 10 most points earned in a match
        top_match_points = (
            self.queryset.filter(match__is_validated=True)
            .annotate(
                st=Cast(F("score_first"), IntegerField()),
                nd=Cast(F("score_second"), IntegerField()),
                rd=Cast(F("score_third"), IntegerField()),
                th=Cast(F("score_fourth"), IntegerField()),
            )
            .values("match", "player")
            .annotate(
                score=Sum(F("st") + F("nd") + F("rd") + F("th")),
                match_time=Max(F("match__match_time")),
                player_name=Concat(
                    "player__first_name",
                    Value(" "),
                    "player__last_name",
                ),
                match_type=Max(F("match__match_type")),
                video_link=Max(F("match__video_link")),
                stream_link=Max(F("match__stream_link")),
            )
            .order_by("-score", "match_time")
            .values(
                "score",
                "player_name",
                "player",
                "match_time",
                "match",
                "match_type",
                "video_link",
                "stream_link",
            )[:50]
        )
        top_match_points = list(top_match_points)

        # Include only all that are tied with the tenth best result
        tenth_score = top_match_points[9]["score"]
        i = 10
        while i < len(top_match_points):
            if top_match_points[i]["score"] < tenth_score:
                break
            i += 1
        player_match_records = top_match_points[:i]

        # Convert to actual match type strings
        for _round in player_round_records:
            _round["match_type"] = MatchTypes(_round["match_type"]).label

        for _match in player_match_records:
            _match["match_type"] = MatchTypes(_match["match_type"]).label

        # Get all individual throw records ordered by time, filtered by match_type < 30
        all_throws = (
            self.queryset.filter(match__is_validated=True, match__match_type__lt=30)
            .annotate(
                player_name=Concat(
                    "player__first_name",
                    Value(" "),
                    "player__last_name",
                ),
                match_time=F("match__match_time"),
            )
            .order_by("player", "match_time", "throw_round")
            .values(
                "player",
                "player_name",
                "match_time",
                "score_first",
                "score_second",
                "score_third",
                "score_fourth",
            )
        )

        # Process each player's throws to find longest streak
        all_streaks = []
        current_streak = None
        for throw_record in all_throws:
            player_id = throw_record["player"]
            if current_streak is None:
                current_streak = {
                    "player_id": player_id,
                    "player_name": throw_record["player_name"],
                    "streak": 0,
                    "start_time": None,
                    "end_time": None,
                }

            elif current_streak["player_id"] != player_id:
                # Save the completed streak for the previous player
                if current_streak["streak"] > 0:
                    all_streaks.append(current_streak)

                # Start a new streak for the new player
                current_streak = {
                    "player_id": player_id,
                    "player_name": throw_record["player_name"],
                    "streak": 0,
                    "start_time": throw_record["match_time"],
                    "end_time": None,
                }

            # Check each of the 4 throws
            for score_field in [
                "score_first",
                "score_second",
                "score_third",
                "score_fourth",
            ]:
                score_str = throw_record[score_field]
                if score_str is None:
                    continue

                score_str = score_str.strip().lower()
                # Skip if score is empty or None
                if score_str is None or score_str == "" or score_str == "e":
                    continue
                elif score_str == "h" or score_str == "0" or score_str.startswith("−"):
                    if current_streak["streak"] > 0:
                        current_streak["end_time"] = throw_record["match_time"]
                        all_streaks.append(current_streak)

                    # Start a new streak for the new player
                    current_streak = {
                        "player_id": player_id,
                        "player_name": throw_record["player_name"],
                        "streak": 0,
                        "start_time": throw_record["match_time"],
                        "end_time": None,
                    }
                else:
                    current_streak["streak"] += 1
        if current_streak is not None and current_streak["streak"] > 0:
            all_streaks.append(current_streak)

        all_streaks.sort(key=lambda x: (-x["streak"], x["player_name"]))
        # Include all others that are tied with the tenth best result
        tenth_streak = all_streaks[9]["streak"]
        i = 10
        while i < len(all_streaks):
            if all_streaks[i]["streak"] < tenth_streak:
                break
            i += 1
        player_streak_records = all_streaks[:i]

        # Longest current streak of non-zero with current players
        current_players = (
            PlayersInTeam.objects.filter(team_season__season=get_current_season())
            .values("player", "player__first_name", "player__last_name")
            .distinct()
        )
        # for player in current_players:
        current_player_ids = [player["player"] for player in current_players]

        longest_current_streaks = [
            streak
            for streak in all_streaks
            if streak["player_id"] in current_player_ids and streak["end_time"] is None
        ]
        longest_current_streaks.sort(key=lambda x: (-x["streak"], x["player_name"]))
        # Include all others that are tied with the tenth best result
        if len(longest_current_streaks) > 10:
            tenth_streak = longest_current_streaks[9]["streak"]
            i = 10
            while i < len(longest_current_streaks):
                if longest_current_streaks[i]["streak"] < tenth_streak:
                    break
                i += 1
            longest_current_streaks = longest_current_streaks[:i]

        longest_streak_per_position = {}
        longest_current_streak_per_position = {}
        for throw_turn in range(1, 5):
            filtered_query = (
                self.queryset.filter(match__is_validated=True, throw_turn=throw_turn)
                .annotate(
                    score=Cast(F(field), IntegerField()),
                    player_name=Concat(
                        "player__first_name",
                        Value(" "),
                        "player__last_name",
                    ),
                    match_time=F("match__match_time"),
                )
                .order_by("player", "match_time", "throw_round")
                .values(
                    "score_first",
                    "score_second",
                    "score_third",
                    "score_fourth",
                    "player_name",
                    "player",
                    "match_time",
                )
            )

            # Process each player's throws to find longest streak
            count = 0
            all_streaks = []
            current_streak = None
            for throw_record in filtered_query:
                player_id = throw_record["player"]
                if current_streak is None:
                    current_streak = {
                        "player_id": player_id,
                        "player_name": throw_record["player_name"],
                        "streak": 0,
                        "start_time": None,
                        "end_time": None,
                    }

                elif current_streak["player_id"] != player_id:
                    # Save the completed streak for the previous player
                    if current_streak["streak"] > 0:
                        count += 1
                        all_streaks.append(current_streak)

                    # Start a new streak for the new player
                    current_streak = {
                        "player_id": player_id,
                        "player_name": throw_record["player_name"],
                        "streak": 0,
                        "start_time": throw_record["match_time"],
                        "end_time": None,
                    }

                # Check each of the 4 throws
                for score_field in [
                    "score_first",
                    "score_second",
                    "score_third",
                    "score_fourth",
                ]:
                    score_str = throw_record[score_field]
                    if score_str is None:
                        continue

                    score_str = score_str.strip().lower()
                    # Skip if score is empty or 'e'
                    if score_str == "" or score_str == "e":
                        continue
                    elif (
                        score_str == "h"
                        or score_str == "0"
                        or score_str.startswith("−")
                    ):
                        if current_streak["streak"] > 0:
                            current_streak["end_time"] = throw_record["match_time"]
                            all_streaks.append(current_streak)

                        # Start a new streak for the new player
                        current_streak = {
                            "player_id": player_id,
                            "player_name": throw_record["player_name"],
                            "streak": 0,
                            "start_time": throw_record["match_time"],
                            "end_time": None,
                        }
                    else:
                        current_streak["streak"] += 1
            if current_streak is not None and current_streak["streak"] > 0:
                all_streaks.append(current_streak)

            all_streaks.sort(key=lambda x: (-x["streak"], x["player_name"]))
            # Include all others that are tied with the tenth best result
            if len(all_streaks) > 10:
                tenth_streak = all_streaks[9]["streak"]
                i = 10
                while i < len(all_streaks):
                    if all_streaks[i]["streak"] < tenth_streak:
                        break
                    i += 1
                longest_streak_per_position[throw_turn] = all_streaks[:i]
            else:
                longest_streak_per_position[throw_turn] = all_streaks

            # Current streaks
            longest_current_streaks_pos = [
                streak
                for streak in all_streaks
                if streak["player_id"] in current_player_ids
                and streak["end_time"] is None
            ]
            longest_current_streaks_pos.sort(
                key=lambda x: (-x["streak"], x["player_name"])
            )
            # Include all others that are tied with the tenth best result
            if len(longest_current_streaks_pos) > 10:
                tenth_streak = longest_current_streaks_pos[9]["streak"]
                i = 10
                while i < len(longest_current_streaks_pos):
                    if longest_current_streaks_pos[i]["streak"] < tenth_streak:
                        break
                    i += 1
                longest_current_streaks_pos = longest_current_streaks_pos[:i]
            longest_current_streak_per_position[throw_turn] = (
                longest_current_streaks_pos
            )

        def add_placements(
            results: list[dict[str, t.Any]],
            field: str,
            time_field: str,
            order: bool = True,
        ) -> None:

            results.sort(
                key=lambda x: (
                    (-x[field], x[time_field]) if order else (x[field], x[time_field])
                )
            )
            latest = -100
            for i, result in enumerate(results, 1):
                if result[field] != latest:
                    latest = result[field]
                    result["placement"] = f"{i}."
                else:
                    result["placement"] = None

        add_placements(round_results, "score", "match_time", order=False)
        add_placements(match_results, "score", "match_time", order=False)
        add_placements(player_round_records, "score", "match_time")
        add_placements(player_match_records, "score", "match_time")
        add_placements(player_streak_records, "streak", "start_time")
        add_placements(longest_current_streaks, "streak", "start_time")
        for pos in range(1, 5):
            add_placements(longest_streak_per_position[pos], "streak", "start_time")
            add_placements(
                longest_current_streak_per_position[pos], "streak", "start_time"
            )

        player_positon_streaks = {
            "all": player_streak_records,
            **longest_streak_per_position,
        }
        current_position_streaks = {
            "all": longest_current_streaks,
            **longest_current_streak_per_position,
        }

        # Longest streak of each result (h, 0-8)
        all_throws_for_score = (
            self.queryset.filter(match__is_validated=True, match__match_type__lt=30)
            .annotate(
                player_name=Concat(
                    "player__first_name",
                    Value(" "),
                    "player__last_name",
                ),
                match_time=F("match__match_time"),
            )
            .order_by("player", "match_time", "throw_round")
            .values(
                "player",
                "player_name",
                "match_time",
                "match",
                "score_first",
                "score_second",
                "score_third",
                "score_fourth",
            )
        )

        score_types = ["h", "0", "1", "2", "3", "4", "5", "6", "7", "8"]
        score_streaks = {}

        for score_type in score_types:
            all_streaks = []
            current_streak = None

            for throw_record in all_throws_for_score:
                player_id = throw_record["player"]
                if player_id is None:
                    continue
                if current_streak is None:
                    current_streak = {
                        "player_id": player_id,
                        "player_name": throw_record["player_name"],
                        "streak": 0,
                        "start_match": throw_record["match"],
                        "start_time": None,
                        "end_time": None,
                    }
                elif current_streak["player_id"] != player_id:
                    # Save the completed streak for the previous player
                    if current_streak["streak"] > 0:
                        all_streaks.append(current_streak)

                    # Start a new streak for the new player
                    current_streak = {
                        "player_id": player_id,
                        "player_name": throw_record["player_name"],
                        "streak": 0,
                        "start_match": None,
                        "start_time": throw_record["match_time"],
                        "end_time": None,
                    }

                # Check each of the 4 throws for the target score
                for score_field in [
                    "score_first",
                    "score_second",
                    "score_third",
                    "score_fourth",
                ]:
                    score_str = throw_record[score_field]
                    if score_str is None:
                        continue

                    score_str = score_str.strip().lower()

                    if score_str == score_type:
                        # Matching score - continue streak
                        if current_streak["start_time"] is None:
                            current_streak["start_time"] = throw_record["match_time"]
                            current_streak["start_match"] = throw_record["match"]

                        current_streak["streak"] += 1
                    else:
                        # Non-matching score - reset streak
                        if current_streak["streak"] > 0:
                            current_streak["end_time"] = throw_record["match_time"]
                            all_streaks.append(current_streak)

                        # Start a new streak for the new player
                        current_streak = {
                            "player_id": player_id,
                            "player_name": throw_record["player_name"],
                            "streak": 0,
                            "start_match": throw_record["match"],
                            "start_time": None,
                            "end_time": None,
                        }

            # Don't forget the last streak
            if current_streak is not None and current_streak["streak"] > 0:
                all_streaks.append(current_streak)

            all_streaks.sort(key=lambda x: (-x["streak"], x["player_name"]))

            # Include all that are tied with the tenth best result
            if len(all_streaks) > 1:
                first_streak = all_streaks[0]["streak"]
                i = 1
                while i < len(all_streaks):
                    if all_streaks[i]["streak"] < first_streak:
                        break
                    i += 1
                score_streaks[score_type] = all_streaks[:i]
            else:
                score_streaks[score_type] = all_streaks

            # Add placements for this score type
            add_placements(score_streaks[score_type], "streak", "start_time")

        return Response(
            {
                "throw_records": throw_records_flatten,
                "counts": counts,
                "round_records": round_results,
                "match_records": match_results,
                "player_round_records": player_round_records,
                "player_match_records": player_match_records,
                "player_positions_streak": player_positon_streaks,
                "player_positions_streak_current": current_position_streaks,
                "score_type_streaks": score_streaks,
            }
        )
