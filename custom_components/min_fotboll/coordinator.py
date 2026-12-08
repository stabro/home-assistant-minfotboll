"""Data coordinator for Min Fotboll."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import MinFotbollApi, MinFotbollAuthError, MinFotbollConnectionError
from .const import (
    DOMAIN,
    LIVE_UPDATE_INTERVAL,
    STATUS_CANCELLED,
    STATUS_FINISHED,
    STATUS_INTERRUPTED,
    STATUS_LIVE,
    STATUS_POSTPONED,
    STATUS_UNKNOWN,
    STATUS_UPCOMING,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


class MinFotbollCoordinator(DataUpdateCoordinator[dict[int, dict[str, Any]]]):
    """Coordinate selected Min Fotboll teams."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: MinFotbollApi,
        selected_team_ids: list[int] | None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.api = api
        self.selected_team_ids = (
            {int(team_id) for team_id in selected_team_ids}
            if selected_team_ids is not None
            else None
        )
        # Keep every timeline event seen for each game. The Min Fotboll
        # endpoint may return only a recent window while a match is live,
        # so merging across polls gives Home Assistant the full match log.
        self._timeline_event_cache: dict[int, dict[int, dict[str, Any]]] = {}
        self._timeline_history_loaded: set[int] = set()

    async def _async_update_data(self) -> dict[int, dict[str, Any]]:
        try:
            my_teams = await self.api.async_get_my_teams()
            teams = _current_season_teams(my_teams)

            if self.selected_team_ids is not None:
                teams = [
                    team
                    for team in teams
                    if int(team["TeamID"]) in self.selected_team_ids
                ]

            result: dict[int, dict[str, Any]] = {}
            upcoming_games: list[dict[str, Any]] = []
            for team in teams:
                team_id = int(team["TeamID"])

                coming_payload = await self.api.async_get_coming_team_games(team_id, 5)
                previous_payload = await self.api.async_get_previous_team_games(team_id)
                coming_games = _extract_games(coming_payload)
                upcoming_games.extend(coming_games)
                previous_games = _extract_games(previous_payload)

                current_game = _pick_current_game(coming_games, previous_games)
                next_game = _pick_next_game(coming_games)

                timeline: dict[str, Any] = {}
                if current_game and current_game.get("GameID") and _should_load_timeline(current_game):
                    try:
                        game_id = int(current_game["GameID"])
                        if game_id in self._timeline_history_loaded:
                            timeline = await self.api.async_get_timeline(game_id)
                        else:
                            timeline = await self.api.async_get_full_timeline(game_id)
                            self._timeline_history_loaded.add(game_id)
                    except MinFotbollConnectionError as err:
                        _LOGGER.debug(
                            "Timeline unavailable for game %s: %s",
                            current_game.get("GameID"),
                            err,
                        )
                    else:
                        timeline = _merge_timeline_events(
                            timeline,
                            self._timeline_event_cache.setdefault(
                                int(current_game["GameID"]), {}
                            ),
                        )
                        header = timeline.get("GameHeaderInfo")
                        if isinstance(header, dict):
                            current_game = header

                result[team_id] = _build_team_state(
                    team,
                    current_game,
                    next_game,
                    timeline,
                )

            self.update_interval = _next_update_interval(result, upcoming_games)
            _LOGGER.debug(
                "Next Min Fotboll update in %.0f seconds for %d selected teams",
                self.update_interval.total_seconds(),
                len(result),
            )
            return result
        except MinFotbollAuthError as err:
            raise UpdateFailed(f"Authentication failed: {err}") from err
        except MinFotbollConnectionError as err:
            raise UpdateFailed(f"Communication failed: {err}") from err
        except (KeyError, TypeError, ValueError) as err:
            raise UpdateFailed(f"Unexpected Min Fotboll response: {err}") from err


def _next_update_interval(
    teams: dict[int, dict[str, Any]],
    upcoming_games: list[dict[str, Any]],
) -> timedelta:
    """Poll slowly outside live matches, waking once at a known kickoff."""
    if any(team["match"]["status"] == STATUS_LIVE for team in teams.values()):
        return LIVE_UPDATE_INTERVAL

    now = datetime.now(timezone.utc)
    interval = UPDATE_INTERVAL
    for game in upcoming_games:
        if (
            _is_finished(game)
            or game.get("Cancelled")
            or game.get("Postponed")
            or game.get("Interrupted")
        ):
            continue
        until_kickoff = _parse_game_time(game) - now
        if timedelta(0) < until_kickoff < interval:
            interval = until_kickoff
    return interval


def _current_season_teams(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Merge current-season Roles and TeamsIFollow, deduplicated by TeamID."""
    current_year = str(datetime.now(timezone.utc).year)
    merged: dict[int, dict[str, Any]] = {}

    for group_name in ("Roles", "TeamsIFollow"):
        for season in payload.get(group_name, []):
            if not isinstance(season, dict) or str(season.get("Name")) != current_year:
                continue
            for team in season.get("Items", []):
                if not isinstance(team, dict) or not team.get("TeamID"):
                    continue
                if team.get("MemberFollowsTeam") is False:
                    continue
                merged[int(team["TeamID"])] = team

    return list(merged.values())


def _extract_games(payload: Any) -> list[dict[str, Any]]:
    """Extract game dictionaries from common Min Fotboll response shapes."""
    if isinstance(payload, list):
        return [
            item for item in payload
            if isinstance(item, dict) and item.get("GameID")
        ]
    if not isinstance(payload, dict):
        return []

    if payload.get("GameID"):
        return [payload]

    for key in (
        "Games",
        "ComingGames",
        "PreviousGames",
        "Items",
        "Result",
        "GameHeaderInfos",
    ):
        value = payload.get(key)
        if isinstance(value, list):
            games = [
                item for item in value
                if isinstance(item, dict) and item.get("GameID")
            ]
            if games:
                return games

    for value in payload.values():
        if isinstance(value, list):
            games = [
                item for item in value
                if isinstance(item, dict) and item.get("GameID")
            ]
            if games:
                return games
    return []


def _parse_game_time(game: dict[str, Any]) -> datetime:
    value = game.get("GameTime")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except ValueError:
            pass
    return datetime.min.replace(tzinfo=timezone.utc)


def _is_live(game: dict[str, Any]) -> bool:
    if (
        _is_finished(game)
        or game.get("Cancelled")
        or game.get("Postponed")
        or game.get("Interrupted")
    ):
        return False
    return bool(game.get("GameStatusID") == 2 or game.get("ClockIsRunning"))


def _is_finished(game: dict[str, Any]) -> bool:
    return bool(game.get("GameStatusID") == 3)


def _pick_current_game(
    coming_games: list[dict[str, Any]],
    previous_games: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Pick live game first, otherwise latest completed match."""
    all_games = coming_games + previous_games
    live = [game for game in all_games if _is_live(game)]
    if live:
        return max(live, key=_parse_game_time)

    finished = [game for game in previous_games if _is_finished(game)]
    if finished:
        return max(finished, key=_parse_game_time)

    if previous_games:
        return max(previous_games, key=_parse_game_time)

    return None


def _pick_next_game(games: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the nearest future/non-finished game."""
    now = datetime.now(timezone.utc)
    upcoming = [
        game
        for game in games
        if not _is_finished(game)
        and (_parse_game_time(game) >= now or _is_live(game))
    ]
    if not upcoming:
        return None
    return min(upcoming, key=_parse_game_time)


def _should_load_timeline(game: dict[str, Any]) -> bool:
    """A current/latest match should always be enriched from its timeline."""
    return bool(game.get("GameID"))


def _build_team_state(
    team: dict[str, Any],
    current_game: dict[str, Any] | None,
    next_game: dict[str, Any] | None,
    timeline: dict[str, Any],
) -> dict[str, Any]:
    club_name = team.get("ClubName") or ""
    team_name = (
        team.get("DisplayName")
        or team.get("TeamName")
        or team.get("Name")
        or ""
    )
    friendly_name = f"{club_name} {team_name}".strip()

    data: dict[str, Any] = {
        "team_id": team.get("TeamID"),
        "team_name": team_name,
        "club_name": club_name,
        "friendly_name": friendly_name,
        "logo_url": team.get("ClubLogoURL"),
        "match": _build_match(current_game, timeline),
        "next_match": _build_next_match(next_game, int(team["TeamID"])),
    }
    return data


def _build_match(
    game: dict[str, Any] | None,
    timeline: dict[str, Any],
) -> dict[str, Any]:
    if not game:
        return {
            "game_id": None,
            "score": None,
            "status": STATUS_UNKNOWN,
            "latest_event": None,
            "minute": None,
        }

    latest = _latest_event(timeline)
    status = _game_status(game, latest)
    latest_text_raw = latest.get("Text") if latest else None
    latest_short_raw = latest.get("ShortText") if latest else None
    latest_details_raw = latest.get("DetailsText") if latest else None
    finished_at = _finished_at(timeline)
    result_display_until = (
        finished_at + timedelta(hours=1) if finished_at is not None else None
    )
    recently_finished = bool(
        status == STATUS_FINISHED
        and result_display_until is not None
        and datetime.now(timezone.utc) <= result_display_until
    )
    show_result = status == STATUS_LIVE or recently_finished

    home_score = game.get("HomeTeamScore")
    away_score = game.get("AwayTeamScore")
    score = None
    if status in (STATUS_LIVE, STATUS_FINISHED):
        if home_score is not None and away_score is not None:
            score = f"{home_score}-{away_score}"

    return {
        "game_id": game.get("GameID"),
        "home_team": game.get("HomeTeamDisplayName"),
        "away_team": game.get("AwayTeamDisplayName"),
        "home_team_short": _short_team_name(game.get("HomeTeamDisplayName")),
        "away_team_short": _short_team_name(game.get("AwayTeamDisplayName")),
        "home_team_id": game.get("HomeTeamID"),
        "away_team_id": game.get("AwayTeamID"),
        "game_time": game.get("GameTime"),
        "arena": game.get("ArenaName"),
        "score": score,
        "home_score": home_score,
        "away_score": away_score,
        "status": status,
        "show_result": show_result,
        "recently_finished": recently_finished,
        "finished_at": finished_at.isoformat() if finished_at else None,
        "result_display_until": (
            result_display_until.isoformat() if result_display_until else None
        ),
        "latest_event": _translate_event_text(latest_text_raw),
        "latest_event_raw": latest_text_raw,
        "minute": latest.get("GameMinute") if latest else None,
        "latest_event_short": _translate_event_text(latest_short_raw),
        "latest_event_short_raw": latest_short_raw,
        "latest_event_details": _translate_event_text(latest_details_raw),
        "latest_event_details_raw": latest_details_raw,
        "events": _timeline_events(timeline),
        "event_count": len(_timeline_events(timeline)),
        "timeline_complete": bool(timeline),
    }


def _build_next_match(
    game: dict[str, Any] | None,
    team_id: int,
) -> dict[str, Any]:
    if not game:
        return {
            "game_id": None,
            "game_time": None,
            "status": STATUS_UNKNOWN,
            "relative": None,
            "days_until": None,
            "is_today": False,
        }

    home_team_id = game.get("HomeTeamID")
    away_team_id = game.get("AwayTeamID")
    is_home = home_team_id == team_id
    opponent = (
        game.get("AwayTeamDisplayName")
        if is_home
        else game.get("HomeTeamDisplayName")
    )

    game_dt = _parse_game_time(game)
    local_dt = dt_util.as_local(game_dt)
    today = dt_util.now().date()
    days_until = (local_dt.date() - today).days

    if days_until == 0:
        relative = f"Idag kl {local_dt:%H:%M}"
    elif days_until == 1:
        relative = f"Imorgon kl {local_dt:%H:%M}"
    elif days_until > 1:
        relative = f"Om {days_until} dagar kl {local_dt:%H:%M}"
    else:
        relative = f"{local_dt:%Y-%m-%d kl %H:%M}"

    return {
        "game_id": game.get("GameID"),
        "game_time": game.get("GameTime"),
        "home_team": game.get("HomeTeamDisplayName"),
        "away_team": game.get("AwayTeamDisplayName"),
        "home_team_short": _short_team_name(game.get("HomeTeamDisplayName")),
        "away_team_short": _short_team_name(game.get("AwayTeamDisplayName")),
        "home_team_id": home_team_id,
        "away_team_id": away_team_id,
        "opponent": opponent,
        "opponent_short": _short_team_name(opponent),
        "home_away": "hemma" if is_home else "borta",
        "arena": game.get("ArenaName"),
        "status": STATUS_LIVE if _is_live(game) else STATUS_UPCOMING,
        "days_until": days_until,
        "is_today": days_until == 0,
        "relative": relative,
    }


def _merge_timeline_events(
    timeline: dict[str, Any],
    cache: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """Merge the latest API timeline window into a per-game event cache."""
    if not isinstance(timeline, dict):
        return {}

    for item in timeline.get("TimelineBlurbs", []):
        if not isinstance(item, dict) or item.get("IsAd"):
            continue

        event = item.get("EREventInfo")
        if not isinstance(event, dict):
            continue

        event_id = event.get("EREventID") or item.get("LiveTimeItemID")
        if not event_id:
            continue

        try:
            key = int(event_id)
        except (TypeError, ValueError):
            continue

        if item.get("Deleted"):
            cache.pop(key, None)
            continue

        cache[key] = item

    merged = list(cache.values())
    merged.sort(
        key=lambda item: (
            (item.get("EREventInfo") or {}).get("InsertTime")
            or item.get("InsertTime")
            or ""
        ),
        reverse=True,
    )

    result = dict(timeline)
    result["TimelineBlurbs"] = merged
    return result


def _timeline_events(timeline: dict[str, Any]) -> list[dict[str, Any]]:
    """Return normalized match events from the Min Fotboll timeline."""
    if not isinstance(timeline, dict):
        return []

    events: list[dict[str, Any]] = []

    for item in timeline.get("TimelineBlurbs", []):
        if not isinstance(item, dict) or item.get("Deleted") or item.get("IsAd"):
            continue

        event = item.get("EREventInfo")
        if not isinstance(event, dict):
            continue

        event_type = _translate_event_text(event.get("ShortText"))
        text = _translate_event_text(event.get("Text"))
        details = event.get("DetailsText")

        player = None
        shirt_number = None
        if isinstance(details, str):
            details = details.strip()
            if details:
                parts = details.split(maxsplit=1)
                if parts and parts[0].isdigit():
                    shirt_number = int(parts[0])
                    player = parts[1].strip() if len(parts) > 1 else None
                else:
                    player = details

        events.append(
            {
                "event_id": event.get("EREventID"),
                "type_id": event.get("TypeID"),
                "subtype_id": event.get("SubTypeID"),
                "minute": event.get("GameMinute"),
                "type": event_type,
                "text": text,
                "score": event.get("Score"),
                "team": event.get("ClubDisplayName"),
                "is_away_team_action": event.get("IsAwayTeamAction"),
                "is_goal": bool(event.get("IsGoal")),
                "is_period_start": bool(event.get("IsPeriodStart")),
                "is_period_end": bool(event.get("IsPeriodEnd")),
                "is_game_end": bool(event.get("IsGameEnd")),
                "player": player,
                "shirt_number": shirt_number,
                "details": details or None,
                "comment": event.get("CommentText") or None,
                "insert_time": event.get("InsertTime"),
            }
        )

    return events


def _finished_at(timeline: dict[str, Any]) -> datetime | None:
    """Return the final-whistle timestamp from the live timeline."""
    if not isinstance(timeline, dict):
        return None

    for item in timeline.get("TimelineBlurbs", []):
        if not isinstance(item, dict) or item.get("Deleted") or item.get("IsAd"):
            continue
        event = item.get("EREventInfo")
        if not isinstance(event, dict) or not event.get("IsGameEnd"):
            continue

        value = event.get("InsertTime")
        if not isinstance(value, str):
            continue

        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    return None


def _latest_event(timeline: dict[str, Any]) -> dict[str, Any] | None:
    for item in timeline.get("TimelineBlurbs", []) if isinstance(timeline, dict) else []:
        if not isinstance(item, dict) or item.get("Deleted") or item.get("IsAd"):
            continue
        event = item.get("EREventInfo")
        if isinstance(event, dict):
            return event
    return None


def _game_status(game: dict[str, Any], latest: dict[str, Any] | None) -> str:
    if game.get("Cancelled"):
        return STATUS_CANCELLED
    if game.get("Postponed"):
        return STATUS_POSTPONED
    if game.get("Interrupted"):
        return STATUS_INTERRUPTED
    if latest and latest.get("IsGameEnd"):
        return STATUS_FINISHED
    if _is_finished(game):
        return STATUS_FINISHED
    if _is_live(game):
        return STATUS_LIVE
    return STATUS_UNKNOWN


_EVENT_TRANSLATIONS = {
    "Final whistle": "Matchen slut",
    "Kick off": "Avspark",
    "Kick-off": "Avspark",
    "Half time": "Halvtid",
    "Half-time": "Halvtid",
    "Goal": "Mål",
    "Own goal": "Självmål",
    "Yellow card": "Gult kort",
    "Red card": "Rött kort",
    "Substitution": "Byte",
    "Penalty": "Straff",
    "Penalty missed": "Missad straff",
}


def _translate_event_text(value: Any) -> Any:
    """Translate known Min Fotboll system event phrases to Swedish."""
    if not isinstance(value, str):
        return value

    translated = value
    for english, swedish in _EVENT_TRANSLATIONS.items():
        translated = translated.replace(english, swedish)
    return translated


def _short_team_name(value: Any) -> Any:
    """Return a compact display name without a duplicated club prefix.

    Example:
    "Sjuntorps IF Sjuntorp/Upphärad" -> "Sjuntorp/Upphärad"

    Names such as "Wargöns IK P2012" are kept unchanged because the
    team part does not repeat the club name.
    """
    if not isinstance(value, str):
        return value

    name = " ".join(value.split())
    parts = name.split()
    if len(parts) < 3:
        return name

    club_suffixes = {"IF", "IK", "FK", "BK", "SK", "FF"}
    suffix_index = next(
        (index for index, part in enumerate(parts[1:], start=1)
         if part.upper() in club_suffixes),
        None,
    )
    if suffix_index is None or suffix_index + 1 >= len(parts):
        return name

    club_word = parts[suffix_index - 1].casefold().rstrip("s")
    team_word = parts[suffix_index + 1].split("/", 1)[0].casefold().rstrip("s")

    if club_word and team_word and (
        club_word == team_word
        or club_word.startswith(team_word)
        or team_word.startswith(club_word)
    ):
        return " ".join(parts[suffix_index + 1:])

    return name
