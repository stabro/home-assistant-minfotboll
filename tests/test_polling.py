"""Offline polling regression tests with minimal Home Assistant boundary doubles.

Run with: python -m unittest discover -s tests -v
These exercise the real coordinator and mock only HA infrastructure and the API.
"""

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


class CoordinatorDouble:
    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, _hass, _logger, *, name, update_interval):
        self.update_interval = update_interval


def load_coordinator():
    """Load the real integration modules without running HA setup or networking."""
    package = ModuleType("polling_test_integration")
    package.__path__ = [str(ROOT / "custom_components" / "min_fotboll")]
    api = ModuleType(f"{package.__name__}.api")
    api.MinFotbollApi = object
    api.MinFotbollAuthError = type("MinFotbollAuthError", (Exception,), {})
    api.MinFotbollConnectionError = type("MinFotbollConnectionError", (Exception,), {})
    core = ModuleType("homeassistant.core")
    core.HomeAssistant = object
    updates = ModuleType("homeassistant.helpers.update_coordinator")
    updates.DataUpdateCoordinator = CoordinatorDouble
    updates.UpdateFailed = type("UpdateFailed", (Exception,), {})
    util = ModuleType("homeassistant.util")
    util.dt = SimpleNamespace(as_local=lambda value: value, now=lambda: NOW)
    modules = {
        package.__name__: package,
        api.__name__: api,
        "homeassistant": ModuleType("homeassistant"),
        "homeassistant.core": core,
        "homeassistant.helpers": ModuleType("homeassistant.helpers"),
        updates.__name__: updates,
        util.__name__: util,
    }
    with patch.dict(sys.modules, modules):
        name = f"{package.__name__}.coordinator"
        spec = importlib.util.spec_from_file_location(
            name, ROOT / "custom_components" / "min_fotboll" / "coordinator.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


coordinator = load_coordinator()


def game(status=1, **fields):
    return {
        "GameID": 10,
        "GameStatusID": status,
        "GameTime": (NOW + timedelta(days=1)).isoformat(),
        **fields,
    }


class PollingTests(unittest.TestCase):
    def setUp(self):
        clock = patch.object(coordinator, "datetime", FrozenDatetime)
        clock.start()
        self.addCleanup(clock.stop)

    def interval(self, status="SLUT", games=None):
        return coordinator._next_update_interval(
            {1: {"match": {"status": status}}}, games or []
        )

    def test_idle_finished_and_unknown_use_three_hours(self):
        for status in ("SLUT", "OKÄND", "INSTÄLLD", "UPPSKJUTEN", "AVBRUTEN"):
            with self.subTest(status=status):
                self.assertEqual(self.interval(status), timedelta(hours=3))
        self.assertEqual(coordinator._next_update_interval({}, []), timedelta(hours=3))

    def test_live_uses_ninety_seconds_even_with_upcoming_kickoff(self):
        self.assertEqual(
            self.interval("LIVE", [game(GameTime=(NOW + timedelta(seconds=10)).isoformat())]),
            timedelta(seconds=90),
        )

    def test_one_live_team_keeps_fast_polling(self):
        teams = {1: {"match": {"status": "SLUT"}}, 2: {"match": {"status": "LIVE"}}}
        self.assertEqual(coordinator._next_update_interval(teams, []), timedelta(seconds=90))

    def test_wakes_at_earliest_known_kickoff(self):
        games = [game(GameTime=(NOW + timedelta(hours=h)).isoformat()) for h in (2, 1, 4)]
        self.assertEqual(self.interval(games=games), timedelta(hours=1))

    def test_past_missing_and_far_future_kickoffs_do_not_create_fast_loop(self):
        for time in (NOW - timedelta(minutes=1), NOW, NOW + timedelta(hours=4)):
            self.assertEqual(self.interval(games=[game(GameTime=time.isoformat())]), timedelta(hours=3))
        self.assertEqual(self.interval(games=[game(GameTime="invalid")]), timedelta(hours=3))

    def test_cancelled_postponed_interrupted_finished_do_not_schedule_kickoff(self):
        kickoff = (NOW + timedelta(minutes=20)).isoformat()
        for flags in ({"Cancelled": True}, {"Postponed": True}, {"Interrupted": True}, {"GameStatusID": 3}):
            with self.subTest(flags=flags):
                self.assertEqual(self.interval(games=[game(GameTime=kickoff, **flags)]), timedelta(hours=3))

    def test_stale_running_clock_does_not_make_finished_or_cancelled_game_live(self):
        for flags in ({"GameStatusID": 3}, {"Cancelled": True}, {"Postponed": True}, {"Interrupted": True}):
            self.assertFalse(coordinator._is_live(game(ClockIsRunning=True, **flags)))
        self.assertTrue(coordinator._is_live(game(status=2, ClockIsRunning=False)))


class CoordinatorFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_switches_idle_live_finished_and_filters_unselected_teams(self):
        api = SimpleNamespace(
            async_get_my_teams=AsyncMock(return_value={
                "TeamsIFollow": [{"Name": "2026", "Items": [{"TeamID": 1}, {"TeamID": 2}]}]
            }),
            async_get_coming_team_games=AsyncMock(return_value=[game()]),
            async_get_previous_team_games=AsyncMock(return_value=[]),
            async_get_full_timeline=AsyncMock(return_value={}),
            async_get_timeline=AsyncMock(return_value={}),
        )
        instance = coordinator.MinFotbollCoordinator(None, api, [1])
        with patch.object(coordinator, "datetime", FrozenDatetime):
            await instance._async_update_data()
            self.assertEqual(instance.update_interval, timedelta(hours=3))
            api.async_get_coming_team_games.assert_awaited_once_with(1, 5)
            api.async_get_previous_team_games.assert_awaited_once_with(1)
            api.async_get_full_timeline.assert_not_awaited()

            api.async_get_coming_team_games.return_value = [game(status=2)]
            await instance._async_update_data()
            self.assertEqual(instance.update_interval, timedelta(seconds=90))
            api.async_get_full_timeline.assert_awaited_once_with(10)

            api.async_get_coming_team_games.return_value = []
            api.async_get_previous_team_games.return_value = [game(status=3, ClockIsRunning=True)]
            await instance._async_update_data()
            self.assertEqual(instance.update_interval, timedelta(hours=3))
            api.async_get_timeline.assert_awaited_once_with(10)

    async def test_timeline_final_whistle_overrides_stale_live_header(self):
        api = SimpleNamespace(
            async_get_my_teams=AsyncMock(return_value={
                "TeamsIFollow": [{"Name": "2026", "Items": [{"TeamID": 1}]}]
            }),
            async_get_coming_team_games=AsyncMock(return_value=[game(status=2)]),
            async_get_previous_team_games=AsyncMock(return_value=[]),
            async_get_full_timeline=AsyncMock(return_value={"TimelineBlurbs": [{
                "LiveTimeItemID": 1,
                "EREventInfo": {"EREventID": 1, "IsGameEnd": True},
            }]}),
        )
        instance = coordinator.MinFotbollCoordinator(None, api, [1])
        with patch.object(coordinator, "datetime", FrozenDatetime):
            result = await instance._async_update_data()
        self.assertEqual(result[1]["match"]["status"], "SLUT")
        self.assertEqual(instance.update_interval, timedelta(hours=3))


if __name__ == "__main__":
    unittest.main()
