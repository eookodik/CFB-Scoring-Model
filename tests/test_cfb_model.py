import csv
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import cfb_model as model


class ModelTests(unittest.TestCase):
    def test_season_rollover_in_eastern_time(self):
        self.assertEqual(model.season_year(datetime(2027, 8, 1, 3, 59, tzinfo=timezone.utc)), 2026)
        self.assertEqual(model.season_year(datetime(2027, 8, 1, 4, tzinfo=timezone.utc)), 2027)

    def test_blending_uses_cfbd_fields_and_last_four(self):
        games, advanced = [], []
        for i in range(5):
            games.append({"id": i, "completed": True, "start_date": f"2026-09-0{i+1}",
                          "home_team": "A", "away_team": "B"})
            advanced.append({"gameId": i, "team": "A", "opponent": "B",
                             "offense": {"ppa": i / 10, "successRate": .4, "explosiveness": 1.2, "plays": 70},
                             "defense": {"ppa": 0, "successRate": .4, "explosiveness": 1.2}})
        sp = [{"team": "A", "offense": {"rating": 20}, "defense": {"rating": 20}}]
        returning = [{"team": "A", "percentPPA": .6}]
        early = model.team_models(games[:2], advanced, sp, returning)["a"]
        self.assertAlmostEqual(early, .5 * 38.3 + .5 * 28.6)
        late = model.team_models(games, advanced, sp, returning)["a"]
        self.assertAlmostEqual(late, .65 * 30.4 + .35 * 31)
        self.assertNotIn("a", model.team_models(games, advanced[:3], sp, returning))

    def test_guardrails_and_roster(self):
        entries = [
            {"team": "A", "position": "QB", "point_adj": "-6"},
            {"team": "A", "position": "DEF", "point_adj": "0"},
            {"team": "A", "position": "DB", "point_adj": "0"},
            {"team": "A", "position": "COACH", "point_adj": "0"},
        ]
        adjustment, flags = model.roster_effect(["A", "B"], entries, [{"origin": "B"}])
        self.assertEqual(adjustment, -4.5)
        self.assertEqual(flags, {"QB_OUT", "COACH_OUT", "PORTAL_REVIEW"})
        for edge, expected in [(1.49, "PASS"), (1.5, "LEAN"), (2.5, "STRONG LEAN"), (3.5, "TOP PRIORITY")]:
            self.assertEqual(model.tier(edge, set()), expected)
            self.assertEqual(model.tier(edge, {"HIGH_WIND"}), "PASS")

    def test_lock_preserves_decision_and_grades(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B", "completed": False, "wind_speed": 18}
        event = {"home_team": "A Tigers", "away_team": "B Bears", "commence_time": game["start_date"],
                 "bookmakers": [{"key": "book", "markets": [
                     {"key": "totals", "outcomes": [{"name": "Over", "point": 50}, {"name": "Under", "point": 50}]},
                     {"key": "spreads", "outcomes": [{"name": "A Tigers", "point": -21}]}]}]}
        before = datetime(2026, 9, 1, 19, tzinfo=timezone.utc)
        self.assertEqual(model.match_event(game, [event]), event)
        row = model.update_game(game, None, event, {"a": 35, "b": 35}, [], [], before)
        self.assertEqual(row["projection"], 55)
        self.assertEqual(row["tier"], "PASS")
        self.assertIn("HIGH_WIND", row["flags"])
        self.assertIn("BLOWOUT", row["flags"])
        self.assertEqual(row["buydown_total"], 47)
        game.update(completed=True, home_points=24, away_points=26)
        event["bookmakers"][0]["markets"][0]["outcomes"][0]["point"] = 99
        after = datetime(2026, 9, 2, tzinfo=timezone.utc)
        locked = model.update_game(game, row, event, {}, [], [], after)
        self.assertEqual(locked["current_total"], 50)
        self.assertEqual(locked["close_total"], 50)
        self.assertEqual(locked["result"], "P")
        self.assertEqual(locked["buydown_result"], "W")
        self.assertIn("GAME_LOCK", locked["flags"])

    def test_market_steam_and_book_consistency(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        def event(total, book="x"):
            return {"home_team": "A", "bookmakers": [{"key": book, "markets": [
                {"key": "totals", "outcomes": [{"name": "Over", "point": total}, {"name": "Under", "point": total}]}]}]}
        now = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        row = model.update_game(game, None, event(55), {"a": 36, "b": 36}, [], [], now)
        same = model.update_game(game, row, event(50, "other"), {"a": 36, "b": 36}, [], [], now)
        self.assertEqual(same["current_total"], 55)
        changed = model.update_game(game, row, event(53.5), {"a": 36, "b": 36}, [], [], now)
        self.assertEqual(changed["open_total"], 55)
        self.assertIn("ANTI_STEAM", changed["flags"])
        self.assertEqual(changed["tier"], "PASS")

    def test_earlier_rescheduled_kickoff_locks_existing_snapshot(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "x", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50}, {"name": "Under", "point": 50}]}]}]}
        before = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        row = model.update_game(game, None, event, {"a": 35, "b": 35}, [], [], before)
        game["start_date"] = "2026-09-01T19:00:00Z"
        locked = model.update_game(game, row, event, {}, [], [], datetime(2026, 9, 1, 19, tzinfo=timezone.utc))
        self.assertIn("GAME_LOCK", locked["flags"])
        self.assertEqual(locked["close_total"], 50)

    def test_main_with_mocked_api_and_persistent_lock(self):
        game = {"id": 7, "season": 2026, "startDate": "2026-09-05T20:00:00Z",
                "homeTeam": "A", "awayTeam": "B", "homePoints": None, "awayPoints": None, "completed": False}
        event = {"id": "odds-id", "home_team": "A Tigers", "away_team": "B Bears",
                 "commence_time": game["startDate"], "bookmakers": [{"key": "x", "markets": [
                     {"key": "totals", "outcomes": [{"name": "Over", "point": 50}, {"name": "Under", "point": 50}]}]}]}
        sp = [{"team": team, "offense": {"rating": 20}, "defense": {"rating": 20}} for team in ("A", "B")]
        def cfbd(path, api_key, **params):
            return ([dict(game)] if path == "/games" and params["seasonType"] == "regular"
                    else sp if path == "/ratings/sp" else [])
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 9, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "test", "ODDS_API_KEY": "test"}), \
                 patch.object(model, "cfbd", side_effect=cfbd), \
                 patch.object(model, "odds", side_effect=lambda path, *a, **k: [event] if path == "/odds" else {}):
                model.main()
                with (path / "log.csv").open() as f:
                    row = next(csv.DictReader(f))
                self.assertEqual(row["home_team"], "A")
                self.assertEqual(row["projection"], "56.5")
                self.assertIn("TOP PRIORITY", (path / "report.md").read_text())


if __name__ == "__main__":
    unittest.main()
