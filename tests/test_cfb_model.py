import csv
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import requests

import grade_cfb
from scripts import cfb_model as model


class ModelTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(model, "collect_espn_injuries")
        patcher.start()
        self.addCleanup(patcher.stop)
        network = patch.object(model.requests, "get", side_effect=AssertionError("unexpected network request"))
        network.start()
        self.addCleanup(network.stop)

    def test_odds_requests_always_restrict_bookmakers(self):
        with patch.object(model, "fetch", return_value={}) as fetch:
            model.odds("/odds", "key", regions="us", markets="totals")
            model.odds("/events/123/odds", "key", markets="alternate_totals",
                       bookmakers="other")
        for call in fetch.call_args_list:
            self.assertEqual(call.args[1]["bookmakers"], "fanduel,draftkings")
        self.assertEqual(fetch.call_args_list[0].args[1]["markets"], "totals")
        self.assertEqual(fetch.call_args_list[1].args[1]["markets"], "alternate_totals")

    def test_recent_style_uses_last_five_completed_games_and_both_sides(self):
        target = {"id": 99, "start_date": "2026-09-10T20:00:00Z"}
        history, plays = [], {}
        for i in range(6):
            history.append({"id": i, "completed": True, "start_date": f"2026-09-0{i+1}T12:00:00Z",
                            "home_team": "A", "away_team": "B"})
            plays[str(i)] = [
                {"gameId": i, "driveId": "a", "offense": "A", "defense": "B",
                 "playType": "Pass Reception", "yardsGained": 25, "yardsToGoal": 20},
                {"gameId": i, "driveId": "a", "offense": "A", "defense": "B",
                 "playType": "Passing Touchdown", "yardsGained": 10, "yardsToGoal": 10, "scoring": True},
                {"gameId": i, "driveId": "b", "offense": "B", "defense": "A",
                 "playType": "Pass Incompletion", "yardsGained": 0, "yardsToGoal": 10},
            ]
        now = datetime(2026, 9, 9, tzinfo=timezone.utc)
        recent = model.recent_games(target, history, "A", now)
        self.assertEqual([g["id"] for g in recent], [5, 4, 3, 2, 1])
        a = model.recent_style("A", recent, plays)
        b = model.recent_style("B", recent, plays)
        self.assertEqual(a, {"explosive": .5, "red_zone": 1.0, "pass_allowed": 0.0})
        self.assertEqual(b, {"explosive": 0.0, "red_zone": 0.0, "pass_allowed": .5})
        self.assertIsNone(model.recent_style("A", recent, {k: v for k, v in plays.items() if k != "5"}))
        self.assertIsNone(model.style_adjustment(a, None))
        high = {"explosive": .4, "red_zone": 1, "pass_allowed": .4}
        low = {"explosive": 0, "red_zone": 0, "pass_allowed": 0}
        self.assertEqual(model.style_adjustment(high, high), 2.5)
        self.assertEqual(model.style_adjustment(low, low), -2.5)

    def test_style_collection_fetches_only_selected_weeks_and_reports_missing_plays(self):
        target = {"id": 99, "season": 2026, "start_date": "2026-09-10T20:00:00Z",
                  "home_team": "A", "away_team": "B"}
        history = [{"id": i, "season": 2026, "week": i, "seasonType": "regular", "completed": True,
                    "start_date": f"2026-09-0{i}T12:00:00Z", "home_team": "A", "away_team": "B"}
                   for i in range(1, 7)]
        def plays(path, api_key, **params):
            i = params["week"]
            return [{"id": f"{i}-a", "gameId": i, "driveId": "a", "offense": "A", "defense": "B",
                     "playType": "Passing Touchdown", "yardsGained": 20, "yardsToGoal": 20, "scoring": True},
                    {"id": f"{i}-b", "gameId": i, "driveId": "b", "offense": "B", "defense": "A",
                     "playType": "Pass Incompletion", "yardsGained": 0, "yardsToGoal": 10}]
        now = datetime(2026, 9, 9, tzinfo=timezone.utc)
        with patch.object(model, "cfbd", side_effect=plays) as fetch:
            notices = []
            result = model.collect_style([target], history, "test", now, notices)
        self.assertIsNotNone(result["99"])
        self.assertEqual({call.kwargs["week"] for call in fetch.call_args_list}, {2, 3, 4, 5, 6})
        self.assertEqual(fetch.call_count, 5)
        self.assertEqual(notices, [])
        with patch.object(model, "cfbd", return_value=[]):
            notices = []
            self.assertIsNone(model.collect_style([target], history, "test", now, notices)["99"])
            self.assertTrue(any("incomplete play-by-play" in notice for notice in notices))

    def test_extra_point_after_long_touchdown_is_not_red_zone_entry(self):
        games, plays = [], {}
        for i in range(5):
            games.append({"id": i})
            plays[str(i)] = [
                {"gameId": i, "driveId": "a", "offense": "A", "defense": "B",
                 "playType": "Passing Touchdown", "yardsGained": 30, "yardsToGoal": 30, "scoring": True},
                {"gameId": i, "driveId": "a", "offense": "A", "defense": "B",
                 "playType": "Extra Point Good", "yardsGained": 0, "yardsToGoal": 3},
                {"gameId": i, "driveId": "b", "offense": "A", "defense": "B",
                 "playType": "Rush", "yardsGained": 0, "yardsToGoal": 10},
                {"gameId": i, "driveId": "c", "offense": "B", "defense": "A",
                 "playType": "Pass Incompletion", "yardsGained": 0, "yardsToGoal": 40}]
        self.assertEqual(model.recent_style("A", games, plays)["red_zone"], 0)

    def test_main_applies_style_and_confirmed_qb_to_pregame_projection(self):
        games = [{"id": i, "season": 2026, "week": i, "seasonType": "regular",
                  "startDate": f"2026-09-0{i}T12:00:00Z", "homeTeam": "A", "awayTeam": "B",
                  "completed": True} for i in range(1, 6)]
        games.append({"id": 99, "season": 2026, "week": 6, "seasonType": "regular",
                      "startDate": "2026-09-10T20:00:00Z", "homeTeam": "A", "awayTeam": "B",
                      "completed": False, "venueId": 10})
        odds_event = {"id": "odds", "home_team": "A", "away_team": "B",
                      "commence_time": games[-1]["startDate"], "bookmakers": [{"key": "x", "markets": [
                          {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                                          {"name": "Under", "point": 50}]}]}]}
        espn_event = {"id": "123", "date": games[-1]["startDate"], "competitions": [{
            "id": "123", "status": {"type": {"state": "pre"}}, "competitors": [
                {"homeAway": "home", "team": {"id": "1", "location": "A"}},
                {"homeAway": "away", "team": {"id": "2", "location": "B"}}]}]}
        def cfbd(path, api_key, **params):
            if path == "/games":
                return [dict(game) for game in games] if params["seasonType"] == "regular" else []
            if path == "/plays":
                i = params["week"]
                return [{"id": f"{i}-{team}", "gameId": i, "driveId": team, "offense": team,
                         "defense": other, "playType": "Passing Touchdown", "yardsGained": 20,
                         "yardsToGoal": 20, "scoring": True} for team, other in [("A", "B"), ("B", "A")]]
            if path == "/ratings/sp":
                return [{"team": team, "offense": {"rating": 20}, "defense": {"rating": 20}}
                        for team in ("A", "B")]
            if path == "/stats/game/advanced":
                return ([{"gameId": i, "team": team, "opponent": other,
                          "offense": {"ppa": 0}, "defense": {"ppa": 0}}
                         for i in range(1, 6) for team, other in [("A", "B"), ("B", "A")]]
                        if params["seasonType"] == "regular" else [])
            if path == "/venues":
                return [{"id": 10, "dome": True}]
            return []
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 9, 9, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "roster.csv").write_text("year,team,player,position,status,point_adj\n"
                                             "2026,A,John Smith,QB,QUESTIONABLE,-3\n")
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", MANUAL_SLATE=path / "slate.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "test", "ODDS_API_KEY": "test"}), \
                 patch.object(model, "cfbd", side_effect=cfbd), \
                 patch.object(model, "odds", side_effect=lambda url, *a, **k: [odds_event] if url == "/odds" else {}), \
                 patch.object(model, "fetch", side_effect=[
                     {"events": [espn_event]}, {"entries": [{"playerId": 10, "active": True, "starter": True}]},
                     {"fullName": "John Smith"}]):
                model.main()
            with (path / "log.csv").open() as file:
                row = next(csv.DictReader(file))
            self.assertEqual((row["projection"], row["style_adjustment"], row["roster_adjustment"],
                              row["chunk_adjustment"]), ("54.0", "2.5", "0.0", ""))
            self.assertNotIn("[BOOST:", row["reason_tags"])
            self.assertNotIn("QB_QUESTIONABLE", row["flags"])

    def test_style_applies_after_baseline_and_is_frozen_at_kickoff(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "x", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                            {"name": "Under", "point": 50}]}]}]}
        before = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        row = model.update_game(game, None, event, {"a": 28, "b": 28}, [], before, style=2.5)
        self.assertEqual((row["raw_total"], row["projection"], row["style_adjustment"]), (56, 54, 2.5))
        locked = model.update_game(game, row, event, {}, [], datetime(2026, 9, 1, 20, tzinfo=timezone.utc),
                                   style=-2.5)
        self.assertEqual((locked["projection"], locked["style_adjustment"]), (54, 2.5))

    def test_questionable_qb_only_overridden_by_same_confirmed_active_starter(self):
        game = {"id": 1, "start_date": "2026-09-05T20:00:00Z", "home_team": "A", "away_team": "B"}
        roster = [{"team": "A", "player": "John Smith", "position": "QB", "status": "QUESTIONABLE",
                   "point_adj": "-3"}]
        event = {"id": "123", "date": game["start_date"], "competitions": [{
            "id": "123", "status": {"type": {"state": "pre"}}, "competitors": [
                {"homeAway": "home", "team": {"id": "1", "location": "A"}},
                {"homeAway": "away", "team": {"id": "2", "location": "B"}}]}]}
        entry = {"playerId": 10, "active": True, "starter": True}
        now = datetime(2026, 9, 5, 19, tzinfo=timezone.utc)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now
        def verify(item, player="John Smith"):
            with patch.object(model, "datetime", Clock), patch.object(model, "fetch", side_effect=[
                    {"events": [event]}, {"entries": [item]}, {"fullName": player}] if item.get("active")
                    and item.get("starter") else [{"events": [event]}, {"entries": [item]}]):
                return model.confirmed_starting_qbs(game, roster, now, [])
        confirmed = verify(entry)
        self.assertEqual(confirmed, {("a", "johnsmith")})
        self.assertEqual(model.roster_effect(["A", "B"], roster, confirmed), (0, set()))
        for item, name in [(entry, "Other Player"),
                           ({"playerId": 10, "active": False, "starter": True}, "John Smith"),
                           ({"playerId": 10, "active": True, "starter": False}, "John Smith")]:
            self.assertEqual(verify(item, name), set())
        self.assertEqual(model.roster_effect(["A", "B"], roster), (-3, {"QB_QUESTIONABLE"}))
        self.assertEqual(model.tier(4, {"QB_QUESTIONABLE"}), "TOP PRIORITY")
        out = dict(roster[0], status="OUT")
        self.assertIn("QB_OUT", model.roster_effect(["A"], [out], confirmed)[1])
        notices = []
        with patch.object(model, "fetch", side_effect=requests.ConnectionError):
            self.assertEqual(model.confirmed_starting_qbs(game, roster, now, notices), set())
        self.assertTrue(any("questionable adjustment retained" in notice for notice in notices))

    def test_replacement_qb_requires_starts_attempts_and_td_int_ratio(self):
        good = {"repl_games_started": "6", "repl_pass_attempts": "120", "repl_td_int_ratio": "1.2"}
        self.assertTrue(model.replacement_qb_verified(good))
        for field, bad in (("repl_games_started", "5"), ("repl_pass_attempts", "119"),
                           ("repl_td_int_ratio", "1.1")):
            self.assertFalse(model.replacement_qb_verified({**good, field: bad}))
        self.assertFalse(model.replacement_qb_verified({}))
        row = {"team": "A", "player": "Q", "position": "QB", "status": "OUT", "point_adj": "-6"}
        self.assertIn("QB_OUT", model.roster_effect(["A"], [row])[1])
        flags = model.roster_effect(["A"], [{**row, **good}])[1]
        self.assertNotIn("QB_OUT", flags)

    def test_grinder_blocks_and_thresholds(self):
        slow = {"ppg_allowed_season": 20, "plays_pg": 65, "explosive": .09}
        fast = {"ppg_allowed_season": 30, "plays_pg": 70, "explosive": .15, "success": .5}
        self.assertIn("Slow Grinder", model.grinder_tag(slow, slow, -3, set()))
        self.assertIsNone(model.grinder_tag(fast, fast, -3, set()))
        paced = {"ppg_allowed_season": 30, "plays_pg": 65, "explosive": .10}
        self.assertIn("plays/min", model.grinder_tag(paced, paced, None, set()))
        trap = {**fast, "success": .37}
        self.assertIn("run-out", model.grinder_tag(fast, trap, -14, set()))
        self.assertIsNone(model.grinder_tag(fast, trap, -13.5, set()))
        self.assertIn("run-out", model.grinder_tag(fast, fast, -14, {"away"}))

    def test_chunk_boost_and_matchup_filters(self):
        offense = {"explosive": .15, "ypa": 8.5, "ppg_allowed_season": 30}
        weak = {"explosive": .12, "ypa": 6.0, "ypa_allowed_l4": 8.5, "ppg_allowed_season": 30,
                "plays_pg": 75}
        self.assertEqual(model.chunk_boost(offense, weak, 0, True, -7), 0)
        self.assertEqual(model.chunk_boost(offense, weak, 2, True, -7), 4.0)
        self.assertEqual(model.chunk_boost(offense, weak, 0, False, -7), 0)
        self.assertEqual(model.chunk_boost(offense, weak, 0, True, -17.5), 0)
        game = {"home_team": "A", "away_team": "B"}
        # A ~14.6 point underdog is allowed only because the favorite's chunk boost overrides the floor.
        boost, _, tags, blocks, _ = model.matchup_filters(
            game, -10, 36, {"home": offense, "away": weak},
            [{"team": "B", "position": "CB"}, {"team": "B", "position": "S"}], None)
        self.assertTrue(boost and not blocks)
        _, _, _, blocks, _ = model.matchup_filters(
            game, -10, 36, {"home": weak, "away": weak}, [], None)
        self.assertEqual([b[0] for b in blocks], ["BLOCKED_TWO_SIDED"])

    def test_unproven_backup_blocked_unless_opponent_boosted(self):
        game = {"home_team": "A", "away_team": "B"}
        out = [{"team": "B", "player": "Q", "position": "QB", "status": "OUT", "point_adj": "-6"}]
        offense = {"explosive": .15, "ypa": 8.5, "ppg_allowed_season": 30, "def_rank": 80}
        plain = {"explosive": .12, "ypa": 6.0, "ppg_allowed_season": 30, "def_rank": 80}
        _, _, _, blocks, _ = model.matchup_filters(game, -3, 56, {"home": plain, "away": plain}, out, None)
        self.assertIn("BLOCKED_LOW_CEILING_QB", [b[0] for b in blocks])
        leaky = {**plain, "ypa_allowed_l4": 8.5}
        out += [{"team": "B", "position": "CB"}, {"team": "B", "position": "S"}]
        _, _, _, blocks, _ = model.matchup_filters(game, -3, 56, {"home": offense, "away": leaky}, out, None)
        self.assertEqual(blocks, [])
        top = {**offense, "def_rank": 10}
        _, _, _, blocks, _ = model.matchup_filters(game, -3, 56, {"home": top, "away": leaky}, out, None)
        self.assertEqual(blocks, [])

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
            {"team": "A", "position": "CB", "point_adj": "1.25"},
            {"team": "A", "position": "EDGE", "point_adj": "1", "games_missed_prior": "3"},
            {"team": "A", "position": "WR", "point_adj": "-1.5", "games_missed_prior": "2"},
            {"team": "A", "position": "COACH", "point_adj": "-0.5"},
            {"team": "C", "position": "QB", "point_adj": "-6"},
        ]
        adjustment, flags = model.roster_effect(["A", "B"], entries)
        self.assertEqual(adjustment, -6.75)
        self.assertEqual(flags, {"QB_OUT", "COACH_OUT", "STARTER_OUT"})
        for edge, expected in [(1.49, "PASS"), (1.5, "LEAN"), (2.5, "STRONG LEAN"), (3.5, "TOP PRIORITY")]:
            self.assertEqual(model.tier(edge, set()), expected)
            self.assertEqual(model.tier(edge, {"COACH_OUT", "STARTER_OUT"}), expected)
            self.assertEqual(model.tier(edge, {"HIGH_WIND"}), expected)
            self.assertEqual(model.tier(edge, {"QB_OUT"}), "PASS")

    def test_roster_statuses_and_optional_missed_column(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "roster.csv"
            path.write_text("year,team,position,status,point_adj\n"
                            "2026,A,QB,PORTAL,-6\n2026,A,EDGE,INJURY,1.25\n"
                            "2026,A,WR,ACTIVE,-1\n")
            with patch.object(model, "ROSTER", path):
                adjustment, flags = model.roster_effect(["A"], model.read_roster(2026))
            self.assertEqual(adjustment, -4.75)
            self.assertEqual(flags, {"STARTER_OUT", "QB_OUT"})

    def test_long_absence_is_discounted_but_still_blocks_for_starting_qb(self):
        roster = [{"team": "A", "position": "QB", "point_adj": "-6", "games_missed_prior": "3"},
                  {"team": "A", "position": "HC", "point_adj": "-1.5", "games_missed_prior": "3"}]
        adjustment, flags = model.roster_effect(["A"], roster)
        self.assertEqual(adjustment, -1.5)
        self.assertEqual(flags, {"STARTER_OUT", "QB_OUT", "COACH_OUT"})

    def test_buy_down_tier_thresholds_and_guardrails(self):
        cases = [
            (-0.01, 4.5, "PASS"), (0.0, 3.49, "PASS"),
            (0.0, 3.5, "STRONG LEAN"), (1.49, 4.49, "STRONG LEAN"),
            (1.5, 4.5, "TOP PRIORITY"), (2.5, 3.0, "STRONG LEAN"),
            (3.5, 3.0, "TOP PRIORITY"),
        ]
        for edge, buy_down_edge, expected in cases:
            with self.subTest(edge=edge, buy_down_edge=buy_down_edge):
                self.assertEqual(model.tier(edge, set(), True, buy_down_edge), expected)
        for flag in model.BLOCKING:
            self.assertEqual(model.tier(5, {flag}, True, 8), "PASS")
        self.assertEqual(model.tier(1.5, set(), False, 4.5), "LEAN")

    def test_buy_down_requires_exact_alternate_from_same_book(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "x", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                            {"name": "Under", "point": 50}]}]}]}
        now = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        def alternate(book, point):
            return {"bookmakers": [{"key": book, "markets": [
                {"key": "alternate_totals", "outcomes": [{"name": "Over", "point": point}]}]}]}

        for alt, availability, expected, flags in [
                (None, "unknown", "LEAN", ""),
                (alternate("y", 47), "no", "LEAN", ""),
                (alternate("x", 46.5), "no", "LEAN", ""),
                (alternate("x", 47), "yes", "TOP PRIORITY", "BUY-DOWN")]:
            with self.subTest(alt=alt):
                row = model.update_game(game, None, event, {"a": 28, "b": 28}, [], now, alt)
                self.assertEqual((row["edge"], row["buydown_edge"]), (1.5, 4.5))
                self.assertEqual((row["alternate_available"], row["tier"], row["flags"]),
                                 (availability, expected, flags))
        row = model.update_game(game, None, event, {"a": 26, "b": 26}, [], now, alternate("x", 47))
        self.assertEqual((row["edge"], row["tier"], row["flags"]), (0.5, "STRONG LEAN", "BUY-DOWN"))
        row = model.update_game(game, None, event, {"a": 32, "b": 32}, [], now, alternate("x", 47))
        self.assertEqual((row["tier"], row["flags"]), ("TOP PRIORITY", ""))

    def test_coach_and_starters_adjust_projection_before_tiering(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "x", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                            {"name": "Under", "point": 50}]}]}]}
        now = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        for points, expected_tier, projection in [("-1.5", "STRONG LEAN", 53.4),
                                                  ("-0.5", "TOP PRIORITY", 54.4)]:
            roster = [{"team": "A", "position": "HC", "point_adj": points}]
            row = model.update_game(game, None, event, {"a": 34.8, "b": 34.8}, roster, now)
            self.assertEqual((row["projection"], row["tier"]), (projection, expected_tier))
            self.assertEqual(row["flags"], "COACH_OUT")
        roster = [{"team": "A", "position": "WR", "point_adj": "-1", "games_missed_prior": "3"}]
        row = model.update_game(game, None, event, {"a": 34.8, "b": 34.8}, roster, now)
        self.assertEqual(row["projection"], 54.9)
        self.assertEqual(row["roster_adjustment"], 0)
        self.assertEqual(row["flags"], "STARTER_OUT")

    def test_lock_preserves_decision_and_grades(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B", "completed": False,
                "roof_type": "OUTDOOR", "wind_speed": 18}
        event = {"home_team": "A Tigers", "away_team": "B Bears", "commence_time": game["start_date"],
                 "bookmakers": [{"key": "book", "markets": [
                     {"key": "totals", "outcomes": [{"name": "Over", "point": 50}, {"name": "Under", "point": 50}]},
                     {"key": "spreads", "outcomes": [{"name": "A Tigers", "point": -21}]}]}]}
        before = datetime(2026, 9, 1, 19, tzinfo=timezone.utc)
        self.assertEqual(model.match_event(game, [event]), event)
        row = model.update_game(game, None, event, {"a": 35, "b": 35}, [], before)
        self.assertEqual(row["projection"], 52.9)
        self.assertEqual(row["tier"], "PASS")
        self.assertIn("WEATHER_PENALTY", row["flags"])
        self.assertIn("BLOWOUT", row["flags"])
        self.assertEqual(row["buydown_total"], 47)
        game.update(completed=True, home_points=24, away_points=26)
        event["bookmakers"][0]["markets"][0]["outcomes"][0]["point"] = 99
        after = datetime(2026, 9, 2, tzinfo=timezone.utc)
        locked = model.update_game(game, row, event, {}, [], after)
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
        row = model.update_game(game, None, event(55), {"a": 36, "b": 36}, [], now)
        same = model.update_game(game, row, event(50, "other"), {"a": 36, "b": 36}, [], now)
        self.assertEqual(same["current_total"], 55)
        changed = model.update_game(game, row, event(53.5), {"a": 36, "b": 36}, [], now)
        self.assertEqual(changed["open_total"], 55)
        self.assertIn("ANTI_STEAM", changed["flags"])
        self.assertEqual(changed["tier"], "PASS")

    def test_earlier_rescheduled_kickoff_locks_existing_snapshot(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "x", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50}, {"name": "Under", "point": 50}]}]}]}
        before = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        row = model.update_game(game, None, event, {"a": 35, "b": 35}, [], before)
        game["start_date"] = "2026-09-01T19:00:00Z"
        locked = model.update_game(game, row, event, {}, [], datetime(2026, 9, 1, 19, tzinfo=timezone.utc))
        self.assertIn("GAME_LOCK", locked["flags"])
        self.assertEqual(locked["close_total"], 50)

    def test_main_with_mocked_api_and_persistent_lock(self):
        game = {"id": 7, "season": 2026, "startDate": "2026-09-05T20:00:00Z",
                "homeTeam": "A", "awayTeam": "B", "homePoints": None, "awayPoints": None,
                "venueId": 10, "completed": False}
        event = {"id": "odds-id", "home_team": "A Tigers", "away_team": "B Bears",
                 "commence_time": game["startDate"], "bookmakers": [{"key": "x", "markets": [
                     {"key": "totals", "outcomes": [{"name": "Over", "point": 50}, {"name": "Under", "point": 50}]}]}]}
        sp = [{"team": team, "offense": {"rating": 20}, "defense": {"rating": 20}} for team in ("A", "B")]
        def cfbd(path, api_key, **params):
            return ([dict(game)] if path == "/games" and params["seasonType"] == "regular"
                    else sp if path == "/ratings/sp"
                    else [{"id": 10, "latitude": 30, "longitude": -90, "dome": False}]
                    if path == "/venues" else [])
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 9, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "test", "ODDS_API_KEY": "test"}), \
                 patch.object(model, "cfbd", side_effect=cfbd) as cfbd_mock, \
                 patch.object(model, "fetch", return_value={"hourly": {
                     "time": ["2026-09-05T20:00"], "wind_speed_10m": [18], "wind_gusts_10m": [25],
                     "temperature_2m": [70], "precipitation_probability": [0]}}) as forecast, \
                 patch.object(model, "odds", side_effect=lambda path, *a, **k: [event] if path == "/odds" else {}):
                model.main()
                with (path / "log.csv").open() as f:
                    row = next(csv.DictReader(f))
                self.assertEqual(row["home_team"], "A")
                self.assertEqual(row["projection"], "54.4")
                self.assertEqual(row["tier"], "TOP PRIORITY")
                self.assertIn("WEATHER_PENALTY", row["flags"])
                parsed = grade_cfb.report_rows((path / "report.md").read_text(),
                                               datetime(2026, 9, 1, tzinfo=timezone.utc), "test")
                self.assertEqual(parsed[0]["tier"], "TOP PRIORITY")
                self.assertEqual(forecast.call_args.args[1]["wind_speed_unit"], "mph")
                self.assertTrue(all(call.args[0] not in {"/games/weather", "/player/portal"}
                                    for call in cfbd_mock.call_args_list))

    def test_forecast_selection_indoor_missing_and_out_of_range(self):
        now = datetime(2026, 9, 1, tzinfo=timezone.utc)
        def game(venue, start="2026-09-05T20:20:00Z"):
            return {"home_team": "A", "away_team": "B", "start_date": start, "venueId": venue}
        outdoor, reused, indoor, unknown, past, far = (
            game(1), game(1, "2026-09-05T21:00:00Z"), game(2), game(3),
            game(1, "2026-08-31T20:00:00Z"), game(1, "2026-10-05T20:00:00Z"))
        venues = [{"id": 1, "latitude": 30, "longitude": -90, "dome": False},
                  {"id": 2, "dome": True}, {"id": 3, "dome": None}]
        notices = []
        with patch.object(model, "fetch", return_value={"hourly": {
                "time": ["2026-09-05T20:00", "2026-09-05T21:00"],
                "wind_speed_10m": [17.9, 18], "wind_gusts_10m": [20, 21],
                "temperature_2m": [70, 71], "precipitation_probability": [0, 10]}}) as fetch:
            model.add_forecast_wind([outdoor, reused, indoor, unknown, past, far], venues, now, notices)
        self.assertEqual(outdoor["wind_speed"], 17.9)
        self.assertEqual(reused["wind_speed"], 18)
        self.assertTrue(all("wind_speed" not in item for item in (indoor, unknown, past, far)))
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(len(notices), 3)

    def test_forecast_errors_are_reported(self):
        now = datetime(2026, 9, 1, tzinfo=timezone.utc)
        game = {"home_team": "A", "away_team": "B", "start_date": "2026-09-05T20:00:00Z", "venueId": 1}
        venues = [{"id": 1, "latitude": 30, "longitude": -90, "dome": False}]
        notices = []
        with patch.object(model, "fetch", side_effect=requests.ConnectionError):
            model.add_forecast_wind([game], venues, now, notices)
        self.assertNotIn("wind_speed", game)
        self.assertIn("Open-Meteo ConnectionError", notices[0])

    def test_gasparilla_roster_adjustment(self):
        roster = model.read_roster(2026)
        entries = {row["player"]: row for row in roster if row["team"] == "Alabama"}
        for player, position, points in [("Zabien Brown", "CB", 1.25),
                                         ("Yhonzae Pierre", "EDGE", 1.0)]:
            row = entries[player]
            self.assertEqual((row["position"], float(row["point_adj"]), row["games_missed_prior"]),
                             (position, points, "0"))
        adjustment, flags = model.roster_effect(["Alabama", "Cincinnati"], roster)
        self.assertEqual(adjustment, -1.25)
        self.assertEqual(flags, {"STARTER_OUT", "COACH_OUT"})

    def test_cfp_roster_including_nonstarting_qb(self):
        roster = model.read_roster(2026)
        adjustment, flags = model.roster_effect(["BYU", "Indiana"], roster)
        self.assertEqual(adjustment, 2.0)
        self.assertEqual(flags, {"STARTER_OUT"})
        adjustment, flags = model.roster_effect(["Tennessee", "Iowa"], roster)
        self.assertEqual(adjustment, -2.75)
        self.assertEqual(flags, {"STARTER_OUT"})
        self.assertEqual(model.tier(2.5, flags), "STRONG LEAN")
        with self.assertRaises(ValueError):
            model.roster_effect(["A"], [{"team": "A", "position": "QB", "starting_qb": "maybe"}])

    def test_upcoming_window_and_chronological_report(self):
        starts = ["2026-12-24T05:00:00Z", "2026-12-16T05:00:00Z",
                  "2026-12-25T05:00:00Z", "2026-12-25T05:00:01Z",
                  "2026-12-15T05:00:00Z"]
        games = [{"id": i, "season": 2026, "startDate": start,
                  "homeTeam": f"Home {i}", "awayTeam": f"Away {i}", "completed": False}
                 for i, start in enumerate(starts)]
        events = [{"id": str(i), "home_team": game["homeTeam"], "away_team": game["awayTeam"],
                   "commence_time": game["startDate"], "bookmakers": [{"key": "x", "markets": [
                       {"key": "totals", "outcomes": [{"name": "Over", "point": 50 + i},
                                                       {"name": "Under", "point": 50 + i}]}]}]}
                  for i, game in enumerate(games)]
        sp = [{"team": game[side], "offense": {"rating": 20}, "defense": {"rating": 20}}
              for game in games for side in ("homeTeam", "awayTeam")]

        def cfbd(path, api_key, **params):
            return ([dict(game) for game in games] if path == "/games" and params["seasonType"] == "postseason"
                    else sp if path == "/ratings/sp" else [])

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 15, 5, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd", "ODDS_API_KEY": " ",
                                         "THE_ODDS_API_KEY": " fallback "}, clear=True), \
                 patch.object(model, "cfbd", side_effect=cfbd), \
                 patch.object(model, "odds", side_effect=lambda path, *a, **k: events if path == "/odds" else {}) as odds:
                model.main()
                with (path / "log.csv").open() as f:
                    self.assertEqual({row["game_id"] for row in csv.DictReader(f)}, {"0", "1", "2"})
                report = (path / "report.md").read_text()
                self.assertLess(report.index("| Away 1 at Home 1 |"), report.index("| Away 0 at Home 0 |"))
                self.assertLess(report.index("| Away 0 at Home 0 |"), report.index("| Away 2 at Home 2 |"))
                self.assertNotIn("Away 3 at Home 3", report)
                self.assertEqual(odds.call_args_list[0].args[1], "fallback")

    def test_api_status_reasons_preserve_lines_without_exposing_keys(self):
        game = {"id": 1, "season": 2026, "startDate": "2026-12-17T05:00:00Z",
                "homeTeam": "A", "awayTeam": "B", "completed": False}

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 15, 5, tzinfo=timezone.utc)

        response = requests.Response()
        response.status_code = 401
        error = requests.HTTPError("secret-in-error", response=response)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "secret-cfbd", "ODDS_API_KEY": "secret-odds",
                                         "THE_ODDS_API_KEY": "other-key"}, clear=True), \
                 patch.object(model, "cfbd", side_effect=lambda *a, **k: [dict(game)]), \
                 patch.object(model, "odds", side_effect=[error, []]) as odds:
                model.save_log({"1": {"game_id": "1", "year": "2026", "kickoff": game["startDate"],
                                      "home_team": "A", "away_team": "B", "current_total": "50",
                                      "flags": ""}})
                model.main()
                report = (path / "report.md").read_text()
                self.assertIn("Odds unavailable (HTTP 401); existing lines preserved.", report)
                self.assertNotIn("secret", report)
                self.assertEqual(model.read_log()["1"]["current_total"], "50")
                self.assertEqual(odds.call_args.args[1], "secret-odds")
                model.main()
                self.assertIn("Odds returned an empty list; existing lines preserved.",
                              (path / "report.md").read_text())

    def test_upcoming_window_crosses_season_boundary(self):
        game = {"id": 8, "season": 2027, "startDate": "2027-08-02T20:00:00Z",
                "homeTeam": "A", "awayTeam": "B", "completed": False}
        event = {"id": "8", "home_team": "A", "away_team": "B",
                 "commence_time": game["startDate"], "bookmakers": [{"key": "x", "markets": [
                     {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                                     {"name": "Under", "point": 50}]}]}]}
        sp = [{"team": team, "offense": {"rating": 20}, "defense": {"rating": 20}}
              for team in ("A", "B")]

        def cfbd(path, api_key, **params):
            return ([dict(game)] if path == "/games" and params["year"] == 2027
                    and params["seasonType"] == "regular" else sp if path == "/ratings/sp" else [])

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2027, 7, 30, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd", "ODDS_API_KEY": "odds"}, clear=True), \
                 patch.object(model, "cfbd", side_effect=cfbd), \
                 patch.object(model, "odds", side_effect=lambda path, *a, **k: [event] if path == "/odds" else {}):
                model.main()
                self.assertEqual(model.read_log()["8"]["year"], "2027")
                self.assertIn("B at A", (path / "report.md").read_text())

    def test_posted_games_without_models_or_lines_are_visible_but_not_logged(self):
        games = [{"id": i, "season": 2026, "startDate": f"2026-12-{16 + i}T20:00:00Z",
                  "homeTeam": f"Home {i}", "awayTeam": f"Away {i}", "completed": False}
                 for i in range(2)]
        events = [{"id": str(i), "home_team": game["homeTeam"], "away_team": game["awayTeam"],
                   "commence_time": game["startDate"], "bookmakers": []}
                  for i, game in enumerate(games)]
        events[0]["bookmakers"] = [{"key": "x", "markets": [{"key": "totals", "outcomes": [
            {"name": "Over", "point": 50}, {"name": "Under", "point": 50}]}]}]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 15, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd", "ODDS_API_KEY": "odds"}, clear=True), \
                 patch.object(model, "cfbd", side_effect=lambda path, *a, **k:
                              [dict(game) for game in games] if path == "/games" and k["seasonType"] == "postseason" else []), \
                 patch.object(model, "odds", return_value=events):
                model.main()
                report = (path / "report.md").read_text()
                self.assertIn("Away 0 at Home 0 | — / 50.0", report)
                self.assertIn("NO MODEL", report)
                self.assertIn("Away 1 at Home 1 | — / —", report)
                self.assertIn("NO LINE", report)
                self.assertEqual(model.read_log(), {})

    def test_fetch_and_optional_cfbd_report_non_200_and_empty(self):
        response = requests.Response()
        response.status_code = 302
        with patch.object(model.requests, "get", return_value=response):
            with self.assertRaises(requests.HTTPError) as error:
                model.fetch("https://example.com", {"apiKey": "secret"})
        self.assertEqual(model.failure_reason(error.exception), "HTTP 302")
        notices = []
        with patch.object(model, "cfbd", side_effect=[error.exception, []]):
            self.assertEqual(model.optional_cfbd("/test", "secret", notices), [])
            self.assertEqual(model.optional_cfbd("/test", "secret", notices), [])
        self.assertIn("HTTP 302", notices[0])
        self.assertIn("empty list", notices[1])
        self.assertNotIn("secret", str(notices))

    def test_manual_slate_supplements_live_and_backfills_completed_games(self):
        games = [
            {"id": 1, "startDate": "2026-12-17T17:00:00Z", "homeTeam": "A", "awayTeam": "B"},
            {"id": 2, "startDate": "2026-12-13T17:00:00Z", "homeTeam": "C", "awayTeam": "D"},
            {"id": 3, "startDate": "2026-12-14T17:00:00Z", "homeTeam": "E", "awayTeam": "F"},
            {"id": 4, "startDate": "2026-12-18T17:00:00Z", "homeTeam": "G", "awayTeam": "H"},
        ]
        for game in games:
            game.update(season=2026, completed=game["id"] in (2, 3),
                        homePoints=40, awayPoints=30)
        live = {"id": "live", "home_team": "A", "away_team": "B",
                "commence_time": games[0]["startDate"], "bookmakers": [{"key": "x", "markets": [
                    {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                                    {"name": "Under", "point": 50}]}]}]}
        sp = [{"team": team, "offense": {"rating": 20}, "defense": {"rating": 20}}
              for team in "ABCDEFGH"]

        def cfbd(path, api_key, **params):
            return ([dict(game) for game in games] if path == "/games" and params["seasonType"] == "regular"
                    else sp if path == "/ratings/sp" else [])

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 16, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "manual.csv").write_text(
                "commence_time_et,away_team,home_team,open_total,close_total,spread\n"
                "2026-12-17 12:00,B,A,90,90,0\n"
                "2026-12-13 12:00,D,C,60,58,-22\n"
                "2026-12-14 12:00,F,E,50,50,0\n"
                "2026-12-18 12:00,H,G,55,,\n")
            (path / "roster.csv").write_text(
                "year,team,position,status,point_adj\n2026,C,QB,OUT,-6\n")
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", MANUAL_SLATE=path / "manual.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd", "ODDS_API_KEY": "odds"}, clear=True), \
                 patch.object(model, "cfbd", side_effect=cfbd), \
                 patch.object(model, "odds", side_effect=lambda path, *a, **k: [live] if path == "/odds" else {}):
                model.main()
                rows = model.read_log()
                self.assertEqual(set(rows), {"1", "2", "3", "4"})
                self.assertEqual(rows["1"]["bookmaker"], "x")
                self.assertEqual(rows["1"]["open_total"], "50.0")
                row = rows["2"]
                self.assertEqual((row["open_total"], row["current_total"], row["close_total"]),
                                 ("60.0", "58.0", "58.0"))
                self.assertEqual((row["raw_total"], row["projection"], row["edge"]), ("70.0", "58.0", "0.0"))
                self.assertEqual(row["tier"], "PASS")
                self.assertTrue({"MANUAL", "RETROSPECTIVE", "GAME_LOCK", "QB_OUT", "ANTI_STEAM",
                                 "BLOWOUT"}
                                .issubset(set(row["flags"].split("|"))))
                self.assertEqual(rows["3"]["tier"], "TOP PRIORITY")
                self.assertEqual(rows["3"]["result"], "W")
                self.assertEqual(model.record(list(rows.values()), "result"), "0-0-0")
                self.assertEqual(rows["4"]["current_total"], "55.0")
                report = (path / "report.md").read_text()
                self.assertIn("D at C", report)
                self.assertIn("RETROSPECTIVE", report)
                model.main()
                self.assertEqual(model.read_log()["2"], row)

    def test_manual_slate_fallback_without_odds_and_invalid_rows(self):
        game = {"id": 2, "season": 2026, "startDate": "2026-12-17T17:00:00Z",
                "homeTeam": "C", "awayTeam": "D", "completed": False}
        sp = [{"team": team, "offense": {"rating": 20}, "defense": {"rating": 20}}
              for team in ("C", "D")]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 16, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "manual.csv").write_text(
                "commence_time_et,away_team,home_team,open_total,close_total,spread\n"
                "2026-12-17 12:00,D,C,50,51,-3\n"
                "2026-11-01 01:30,X,Y,50,50,0\n"
                "2026-12-17 12:00,Z,Y,50,50,0\n")
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", MANUAL_SLATE=path / "manual.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd"}, clear=True), \
                 patch.object(model, "cfbd", side_effect=lambda path, *a, **k:
                              [dict(game)] if path == "/games" and k["seasonType"] == "regular"
                              else sp if path == "/ratings/sp" else []), \
                 patch.object(model, "odds") as odds:
                model.main()
                odds.assert_not_called()
                row = model.read_log()["2"]
                self.assertEqual((row["bookmaker"], row["open_total"], row["current_total"]),
                                 ("manual", "50.0", "51.0"))
                self.assertNotIn("RETROSPECTIVE", row["flags"])
                report = (path / "report.md").read_text()
                self.assertIn("line 3 has invalid", report)
                self.assertIn("line 4 has no unique CFBD match", report)

    def test_manual_slate_used_when_odds_request_fails(self):
        game = {"id": 2, "season": 2026, "startDate": "2026-12-17T17:00:00Z",
                "homeTeam": "C", "awayTeam": "D", "completed": False}
        sp = [{"team": team, "offense": {"rating": 20}, "defense": {"rating": 20}}
              for team in ("C", "D")]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 16, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "manual.csv").write_text(
                "commence_time_et,away_team,home_team,open_total,close_total,spread\n"
                "2026-12-17T12:00:00-05:00,D,C,50,51,-3\n")
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", MANUAL_SLATE=path / "manual.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd", "ODDS_API_KEY": "odds"}, clear=True), \
                 patch.object(model, "cfbd", side_effect=lambda path, *a, **k:
                              [dict(game)] if path == "/games" and k["seasonType"] == "regular"
                              else sp if path == "/ratings/sp" else []), \
                 patch.object(model, "odds", side_effect=requests.ConnectionError):
                model.main()
                self.assertEqual(model.read_log()["2"]["bookmaker"], "manual")
                self.assertIn("Odds unavailable (ConnectionError)", (path / "report.md").read_text())

    def test_manual_slate_duplicates_are_rejected(self):
        game = {"id": 2, "season": 2026, "startDate": "2026-12-17T17:00:00Z",
                "homeTeam": "C", "awayTeam": "D", "completed": False}

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 16, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "manual.csv").write_text(
                "commence_time_et,away_team,home_team,open_total,close_total,spread\n"
                "2026-12-17 12:00,D,C,50,51,-3\n"
                "2026-12-17 12:00,D,C,55,56,-3\n")
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", MANUAL_SLATE=path / "manual.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd"}, clear=True), \
                 patch.object(model, "cfbd", side_effect=lambda path, *a, **k:
                              [dict(game)] if path == "/games" and k["seasonType"] == "regular" else []):
                model.main()
                self.assertEqual(model.read_log(), {})
                self.assertIn("duplicate entries for CFBD game 2", (path / "report.md").read_text())

    def test_manual_slate_without_stats_shows_no_model(self):
        game = {"id": 2, "season": 2026, "startDate": "2026-12-10T17:00:00Z",
                "homeTeam": "C", "awayTeam": "D", "completed": True}

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 16, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / "manual.csv").write_text(
                "commence_time_et,away_team,home_team,open_total,close_total,spread\n"
                "2026-12-10 12:00,D,C,50,51,-3\n")
            with patch.multiple(model, LOG=path / "log.csv", REPORT=path / "report.md",
                                ROSTER=path / "roster.csv", MANUAL_SLATE=path / "manual.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd"}, clear=True), \
                 patch.object(model, "cfbd", side_effect=lambda path, *a, **k:
                              [dict(game)] if path == "/games" and k["seasonType"] == "regular" else []):
                model.main()
                self.assertEqual(model.read_log(), {})
                report = (path / "report.md").read_text()
                self.assertIn("D at C", report)
                self.assertIn("NO MODEL", report)
                self.assertIn("no usable model; not logged", report)


class NewFeedAndDecisionTests(unittest.TestCase):
    def test_outdoor_weather_curve_and_indoor_exemption(self):
        outdoor = {"roof_type": "OUTDOOR", "wind_speed": 12,
                   "temperature": 30, "precipitation_probability": 49}
        self.assertEqual(model.weather_adjustment(outdoor), 0)
        self.assertAlmostEqual(model.weather_adjustment({**outdoor, "wind_speed": 13}), -.35)
        self.assertAlmostEqual(model.weather_adjustment({**outdoor, "wind_speed": 18,
                                                          "temperature": 29,
                                                          "precipitation_probability": 50}), -4.6)
        self.assertEqual(model.weather_adjustment({**outdoor, "roof_type": "INDOOR",
                                                    "wind_speed": 30, "temperature": 20,
                                                    "precipitation_probability": 90}), 0)
        self.assertEqual(model.weather_adjustment({"roof_type": "OUTDOOR"}), 0)

    def test_replacement_tiers_and_dropoff_thresholds(self):
        recruit = {"repl_games_started": 2, "repl_stars": 5, "skill_ol_intact_pct": 75,
                   "starter_pass_ypg": 274}
        self.assertEqual(model.replacement_qb_tier(recruit), "HIGH_UPSIDE_BACKUP")
        self.assertEqual(model.replacement_adjustment(recruit), -1.5)
        self.assertEqual(model.replacement_adjustment({**recruit, "starter_pass_ypg": 275}), -3)
        self.assertEqual(model.replacement_qb_tier({**recruit, "skill_ol_intact_pct": 74}), "UNKNOWN_QB")
        efficient = {"repl_games_started": 0, "repl_pass_attempts": 25, "repl_ypa": 7.8,
                     "repl_completion_pct": 62, "repl_td_int_ratio": 1.5, "skill_ol_intact_pct": 75}
        self.assertEqual(model.replacement_qb_tier(efficient), "HIGH_UPSIDE_BACKUP")
        self.assertEqual(model.replacement_qb_tier({**efficient, "repl_pass_attempts": 24}), "UNKNOWN_QB")
        self.assertEqual(model.replacement_qb_tier({"repl_games_started": 3, "repl_ypa": 6.1}),
                         "BLOCKED_LOW_CEILING_QB")
        verified = {"repl_games_started": 6, "repl_pass_attempts": 120, "repl_td_int_ratio": 1.2,
                    "point_adj": -6}
        self.assertEqual(model.replacement_adjustment(verified), 0)
        roster = [{**recruit, "team": "A", "position": "QB", "status": "OUT", "point_adj": -6}]
        self.assertEqual(model.roster_effect(["A"], roster)[0], -1.5)
        self.assertNotIn("QB_OUT", model.roster_effect(["A"], roster)[1])
        self.assertEqual(model.roster_effect(["A"], [{**roster[0], "games_missed_prior": 3}])[0], -1.5)

    def test_espn_injuries_require_explicit_starter_and_merge_manual(self):
        game = {"season": 2026, "start_date": "2026-09-05T20:00:00Z", "home_team": "A", "away_team": "B"}
        sides = [{"homeAway": "home", "team": {"id": "1", "location": "A"}},
                 {"homeAway": "away", "team": {"id": "2", "location": "B"}}]
        scoreboard = {"events": [{"id": "7", "date": game["start_date"], "competitions": [{"competitors": sides}]}]}
        injuries = {"injuries": [{"id": "1", "injuries": [
            {"status": "Out", "athlete": {"displayName": "Starter"}},
            {"status": "Out", "date": "2020-11-21T18:31Z", "athlete": {"displayName": "Stale"}},
            {"status": "Out", "athlete": {"displayName": "Unknown", "position": {"abbreviation": "CB"}}},
            {"status": "Out", "athlete": {"displayName": "Known", "position": {"abbreviation": "S"}}}]}]}
        team_roster = {"athletes": [{"items": [
            {"id": "10", "displayName": "Starter", "position": {"abbreviation": "QB"}},
            {"id": "11", "displayName": "Unknown", "position": {"abbreviation": "CB"}}]}]}
        depth = {"depthcharts": [{"positions": [{"athletes": [
            {"rank": 1, "athlete": {"$ref": "https://sports.core.api.espn.com/v2/athletes/10?lang=en"}},
            {"rank": 2, "athlete": {"id": "11"}}]}]}]}
        roster = {2026: [{"team": "A", "player": "Known", "position": "S", "status": "INJURY"}]}
        notices = []
        with patch.object(model, "fetch", side_effect=[injuries, scoreboard, team_roster, depth]) as fetch:
            model.collect_espn_injuries([game], roster, notices)
        self.assertTrue(fetch.call_args_list[0].args[0].endswith("/injuries"))
        self.assertTrue(fetch.call_args_list[2].args[0].endswith("/teams/1/roster"))
        self.assertTrue(fetch.call_args_list[3].args[0].endswith("/teams/1/depthcharts"))
        self.assertEqual(len(roster[2026]), 2)
        self.assertEqual(model.missing_dbs("A", roster[2026]), 1)
        self.assertIn("QB_OUT", model.roster_effect(["A"], roster[2026])[1])
        self.assertTrue(any("starter status unverified" in notice for notice in notices))
        self.assertTrue(any("outside this season" in notice for notice in notices))

    def test_league_injury_failure_uses_event_fallback(self):
        notices = []
        with patch.object(model, "fetch", side_effect=requests.ConnectionError), \
             patch.object(model, "collect_espn_event_injuries") as fallback:
            model.collect_espn_injuries([{"season": 2026}], {}, notices)
        fallback.assert_called_once()
        self.assertIn("league injuries unavailable", notices[0])

    def test_weather_penalty_report_export_and_missing_weather(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-05T20:30:00Z",
                "home_team": "A", "away_team": "B", "venueId": 1}
        event = {"home_team": "A", "bookmakers": [{"key": "x", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50, "price": -110},
                                            {"name": "Under", "point": 50}]}]}]}
        now = datetime(2026, 9, 5, 18, tzinfo=timezone.utc)
        hourly = {"time": ["2026-09-05T20:00", "2026-09-05T21:00"],
                  "temperature_2m": [46, 99], "wind_speed_10m": [8, 30],
                  "wind_gusts_10m": [12, 40], "precipitation_probability": [60, 0]}
        with patch.object(model, "fetch", return_value={"hourly": hourly}):
            model.add_forecast_wind([game], [{"id": 1, "city": "Annapolis", "dome": False,
                                               "latitude": 38.98, "longitude": -76.51}], now, [])
        self.assertEqual((game["temperature"], game["wind_speed"]), (46, 8))
        row = model.update_game(game, None, event, {"a": 38, "b": 38}, [], now)
        self.assertEqual(row["projection"], 55.0)
        self.assertIn("weather -1.5 pts", row["reason"])
        self.assertIn("Annapolis outdoor", row["reason"])
        with tempfile.TemporaryDirectory() as temp, patch.object(model, "REPORT", Path(temp) / "README.md"):
            model.report([row], now, [])
            exported = json.loads((Path(temp) / "daily_slate.json").read_text())
            self.assertEqual(exported[0]["odds"], -110)
            self.assertEqual(exported[0]["decision"], "PLAY")
            self.assertEqual(exported[0]["reason"], row["reason"])
            self.assertIn("| Reason |", model.REPORT.read_text())
        game["weather_unavailable"] = True
        self.assertEqual(model.update_game(game, None, event, {"a": 38, "b": 38}, [], now)["tier"],
                         row["tier"])


if __name__ == "__main__":
    unittest.main()
