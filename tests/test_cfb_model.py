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


def models_for(*teams, points=28):
    league = {"ppd": 2.5, "ypp": 6.0, "plays": 70.0, "drives": 12.0}
    return {model.key(team): {"offense": {"ppd": points / 12, "ypp": 6.0},
                              "defense": {"ppd": 2.5, "ypp": 6.0},
                              "plays": 70.0, "drives": 12.0, "league": league}
            for team in teams}


def fixture_models(games, drives, normalize, cutoff):
    teams = {game[side] for game in games for side in ("home_team", "away_team") if game.get(side)}
    return models_for(*teams)


class ModelTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(model, "collect_espn_injuries")
        patcher.start()
        self.addCleanup(patcher.stop)
        news = patch.object(model, "collect_espn_news")
        news.start()
        self.addCleanup(news.stop)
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
            if path == "/drives" and params["seasonType"] == "regular":
                return [{"gameId": i, "offense": team, "defense": other, "startPeriod": 1,
                         "plays": 7, "yards": 42, "startOffenseScore": 0, "endOffenseScore": 3}
                        for i in range(1, 6) for team, other in [("A", "B"), ("B", "A")]
                        for _ in range(10)]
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
            self.assertGreater(float(row["projection"]), 60)
            self.assertEqual((row["style_adjustment"], row["roster_adjustment"]), ("", "0.0"))
            self.assertNotIn("[BOOST:", row["reason_tags"])
            self.assertNotIn("QB_QUESTIONABLE", row["flags"])

    def test_explosive_scaling_is_frozen_at_kickoff(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "x", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                            {"name": "Under", "point": 50}]}]}]}
        before = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        profiles = {"home": {"explosive": .20}, "away": {"explosive_allowed": .20}}
        row = model.update_game(game, None, event, models_for("A", "B"), [], before, profiles=profiles)
        baseline = model.update_game(game, None, event, models_for("A", "B"), [], before)
        self.assertGreater(row["projection"], baseline["projection"])
        locked = model.update_game(game, row, event, {}, [], datetime(2026, 9, 1, 20, tzinfo=timezone.utc),
                                   profiles={"home": {"explosive": 0}})
        self.assertEqual(locked["projection"], row["projection"])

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
        self.assertEqual(model.team_roster_adjustments(game, roster, confirmed)[0], {"home": 0, "away": 0})
        for item, name in [(entry, "Other Player"),
                           ({"playerId": 10, "active": False, "starter": True}, "John Smith"),
                           ({"playerId": 10, "active": True, "starter": False}, "John Smith")]:
            self.assertEqual(verify(item, name), set())
        self.assertEqual(model.team_roster_adjustments(game, roster, set())[0], {"home": 0, "away": 0})
        out = dict(roster[0], status="OUT")
        self.assertEqual(model.team_roster_adjustments(game, [out], confirmed)[0]["home"], -5)
        notices = []
        with patch.object(model, "fetch", side_effect=requests.ConnectionError):
            self.assertEqual(model.confirmed_starting_qbs(game, roster, now, notices), set())
        self.assertTrue(any("questionable adjustment retained" in notice for notice in notices))

    def test_replacement_qb_can_qualify_by_starts_or_passing_stats(self):
        self.assertTrue(model.replacement_qb_verified({"repl_games_started": "5"}))
        self.assertTrue(model.replacement_qb_verified({"repl_pass_attempts": "80", "repl_td_int_ratio": "1.25"}))
        self.assertFalse(model.replacement_qb_verified({"repl_games_started": "4", "repl_pass_attempts": "79",
                                                        "repl_td_int_ratio": "1.25"}))
        self.assertFalse(model.replacement_qb_verified({}))
        self.assertEqual(model.replacement_qb_tier({"repl_stars": 4}), "TIER_2")

    def test_slow_pace_and_explosiveness_scale_without_blocking(self):
        slow = models_for("A", "B")
        slow["a"]["plays"] = slow["b"]["plays"] = 65
        faster = models_for("A", "B")
        faster["a"]["plays"] = faster["b"]["plays"] = 66
        low = {"explosive": .10, "explosive_allowed": .10}
        high = {"explosive": .11, "explosive_allowed": .11}
        a = model.continuous.project(slow["a"], slow["b"], low, low)
        b = model.continuous.project(faster["a"], faster["b"], high, high)
        self.assertLess(sum(a), sum(b))
        self.assertLess(sum(b) - sum(a), 3)

    def test_defensive_attrition_boosts_opponent_and_caps(self):
        game = {"home_team": "A", "away_team": "B"}
        missing = [{"team": "B", "position": p, "status": "OUT"}
                   for p in ("CB", "S", "EDGE", "CB", "S")]
        adjustments, _ = model.team_roster_adjustments(game, missing, set())
        self.assertEqual(adjustments["home"], 5.5)
        self.assertEqual(adjustments["away"], 0)

    def test_unproven_qb_reduces_own_projection_without_block(self):
        game = {"home_team": "A", "away_team": "B"}
        roster = [{"team": "B", "position": "QB", "status": "OUT"}]
        self.assertEqual(model.team_roster_adjustments(game, roster, set())[0]["away"], -5)

    def test_season_rollover_in_eastern_time(self):
        self.assertEqual(model.season_year(datetime(2027, 8, 1, 3, 59, tzinfo=timezone.utc)), 2026)
        self.assertEqual(model.season_year(datetime(2027, 8, 1, 4, tzinfo=timezone.utc)), 2027)

    def test_roster_adjustments_are_team_specific(self):
        game = {"home_team": "A", "away_team": "B"}
        entries = [
            {"team": "A", "position": "QB", "status": "OUT", "repl_stars": 4},
            {"team": "A", "position": "CB", "status": "OUT"},
            {"team": "A", "position": "WR", "status": "OUT", "touch_share": "", "target_share": ".25"},
            {"team": "A", "position": "RB", "status": "OUT", "touch_share": ".20"},
            {"team": "C", "position": "QB", "status": "OUT"},
        ]
        adjustment, _ = model.team_roster_adjustments(game, entries, set())
        self.assertEqual(adjustment, {"home": -3.0, "away": 1.2})

    def test_roster_statuses_and_optional_missed_column(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "roster.csv"
            path.write_text("year,team,position,status,point_adj\n"
                            "2026,A,QB,PORTAL,-6\n2026,A,EDGE,INJURY,1.25\n"
                            "2026,A,WR,ACTIVE,-1\n")
            with patch.object(model, "ROSTER", path):
                roster = model.read_roster(2026)
            self.assertEqual([r["status"] for r in roster], ["PORTAL", "INJURY"])
            adjustment, _ = model.team_roster_adjustments({"home_team": "A", "away_team": "B"}, roster, set())
            self.assertEqual(adjustment, {"home": -5, "away": 1.2})

    def test_qb_adjustment_uses_replacement_tiers_not_legacy_penalty(self):
        self.assertEqual(model.replacement_adjustment({"repl_games_started": 4, "point_adj": -6}), -5)
        self.assertEqual(model.replacement_adjustment({"repl_games_started": 5, "point_adj": -6}), -2)

    def test_buy_down_tier_thresholds_and_guardrails(self):
        cases = [(70, "TOP PRIORITY"), (69.99, "STRONG LEAN"), (60, "STRONG LEAN"),
                 (59.99, "LEAN"), (52, "LEAN"), (51.99, "PASS")]
        for score, expected in cases:
            with self.subTest(score=score):
                self.assertEqual(model.continuous.tier(score), expected)

    def test_buy_down_requires_qualifying_alternate_from_same_book(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "fanduel", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                            {"name": "Under", "point": 50}]}]}]}
        now = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        def alternate(book, point, price=-110, side="Over"):
            return {"bookmakers": [{"key": book, "markets": [
                {"key": "alternate_totals", "outcomes": [{"name": side, "point": point, "price": price}]}]}]}

        for alt, availability, target in [
                (None, "unknown", 47), ({"bookmakers": None}, "unknown", 47),
                ({"bookmakers": [{"key": "fanduel", "markets": None}]}, "unknown", 47),
                (alternate("draftkings", 47), "unknown", 47),
                (alternate("fanduel", 46, -110), "unknown", 47),
                (alternate("fanduel", 48, -110), "unknown", 47),
                (alternate("fanduel", 47.5, -165), "yes", 47.5),
                (alternate("fanduel", 46.5, -110), "yes", 46.5),
                (alternate("fanduel", 47, 100), "yes", 47),
                (alternate("fanduel", 47, -166), "unknown", 47),
                (alternate("fanduel", 47, -110, "Under"), "unknown", 47),
                (alternate("fanduel", 47, -110), "yes", 47)]:
            with self.subTest(alt=alt):
                row = model.update_game(game, None, event, models_for("A", "B", points=40), [], now, alt)
                self.assertEqual(row["buydown_total"], target)
                self.assertEqual(row["alternate_available"], availability)
                if availability == "yes":
                    self.assertEqual(row["odds"], alt["bookmakers"][0]["markets"][0]["outcomes"][0]["price"])
                    self.assertEqual(row["tier"], "TOP PRIORITY")
                else:
                    self.assertEqual(row["tier"], "TOP PRIORITY")
                    self.assertEqual(row["decision"], "PASS")
                    self.assertEqual(row["edge"], "")

    def test_roster_adjustments_apply_before_probability_grading(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "x", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                            {"name": "Under", "point": 50}]}]}]}
        now = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        base = model.update_game(game, None, event, models_for("A", "B"), [], now)
        roster = [{"team": "A", "position": "WR", "status": "OUT", "target_share": ".25"}]
        row = model.update_game(game, None, event, models_for("A", "B"), roster, now)
        self.assertEqual(row["home_projection"], base["home_projection"] - 1.5)
        self.assertEqual(row["away_projection"], base["away_projection"])
        self.assertLess(row["win_pct"], base["win_pct"])

    def test_bowl_replacements_and_defensive_absences_are_symmetric(self):
        game = {"home_team": "A", "away_team": "B", "seasonType": "postseason"}
        self.assertEqual(model.replacement_adjustment({"repl_games_started": 5}, True), -1.5)
        self.assertEqual(model.replacement_adjustment({"repl_stars": 4}, True), -.5)
        self.assertEqual(model.replacement_adjustment({"repl_recruit_rank": 150}, True), -.5)
        self.assertEqual(model.replacement_adjustment({"repl_stars": 5, "repl_class": "junior"}, True), -3.5)
        self.assertEqual(model.replacement_adjustment({"repl_stars": 5, "repl_class": "RS FR"}, True), -.5)
        self.assertEqual(model.replacement_adjustment({"repl_ypa": 8}, True), -3.5)
        missing = [{"team": "B", "position": p, "status": "OUT"}
                   for p in ("CB", "S", "EDGE", "LB", "CB")]
        missing += [{"team": "B", "position": "LB", "status": "QUESTIONABLE"},
                    {"team": "B", "position": "CB", "status": "OUT", "starting_db": "no"},
                    {"team": "A", "position": "QB", "status": "OUT"}]
        adjustment, _ = model.team_roster_adjustments(game, missing, set())
        self.assertEqual(adjustment, {"home": 3.0, "away": 0.0})

    def test_bowl_heavy_favorite_boost_requires_depleted_opposing_defense(self):
        game = {"home_team": "A", "away_team": "B", "seasonType": "postseason"}
        roster = [{"team": "B", "position": "LB", "status": "OPT_OUT"}]
        models = models_for("A", "B")
        favorite, boost = model.bowl_favorite_boost(game, -14, models, {"home": {"explosive": .2}}, roster)
        self.assertEqual(favorite, "home")
        self.assertAlmostEqual(boost, .54)
        self.assertEqual(model.bowl_favorite_boost(game, -13.5, models, {}, roster), (None, 0))
        self.assertEqual(model.bowl_favorite_boost(game, 14, models, {}, roster), (None, 0))
        self.assertEqual(model.bowl_favorite_boost({**game, "seasonType": "regular"}, -20, models, {}, roster),
                         (None, 0))

    def test_draftkings_offer_uses_its_own_main_line(self):
        game = {"id": 1, "season": 2026, "seasonType": "postseason", "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        def book(name, total):
            return {"key": name, "markets": [{"key": "totals", "outcomes": [
                {"name": "Over", "point": total}, {"name": "Under", "point": total}]}]}
        event = {"home_team": "A", "bookmakers": [book("fanduel", 50), book("draftkings", 52)]}
        alt = {"bookmakers": [{"key": "draftkings", "markets": [{"key": "alternate_totals",
               "outcomes": [{"name": "Over", "point": 49, "price": -165}]}]}]}
        row = model.update_game(game, None, event, models_for("A", "B", points=40), [],
                                datetime(2026, 9, 1, 18, tzinfo=timezone.utc), alt)
        self.assertEqual((row["bookmaker"], row["current_total"], row["buydown_total"], row["decision"]),
                         ("draftkings", 52, 49, "PLAY"))

    def test_unsynced_offer_renders_fallback_line_and_pass(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "fanduel", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                            {"name": "Under", "point": 50}]}]}]}
        alt = {"bookmakers": [{"key": "fanduel", "markets": [{"key": "alternate_totals",
               "outcomes": [{"name": "Over", "point": 45, "price": -166}]}]}]}
        now = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        row = model.update_game(game, None, event, models_for("A", "B", points=40), [], now, alt)
        with tempfile.TemporaryDirectory() as temp, patch.object(model, "REPORT", Path(temp) / "README.md"):
            model.report([row], now, [])
            report = model.REPORT.read_text()
            self.assertIn("OVER 47.0 / —", report)
            self.assertNotIn("No 3-pt alt offered", report)
            self.assertNotIn("TOP PRIORITY:", report)
            slate = json.loads((Path(temp) / "daily_slate.json").read_text())
            self.assertEqual(slate[0]["buy_down_line"], 47)
            self.assertEqual(slate[0]["decision"], "PASS")

    def test_unverified_pregame_play_is_invalidated_but_locked_history_is_preserved(self):
        now = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        rows = {"future": {"kickoff": "2026-09-01T20:00:00Z", "flags": "", "tier": "TOP PRIORITY",
                           "decision": "PLAY", "current_total": 50, "buydown_total": 47,
                           "odds": -110, "edge": .2, "win_pct": .8},
                "past": {"kickoff": "2026-09-01T17:00:00Z", "flags": "GAME_LOCK",
                         "decision": "PLAY"}}
        model.invalidate_unverified(rows, now)
        self.assertEqual((rows["future"]["decision"], rows["future"]["buydown_total"],
                          rows["future"]["odds"], rows["future"]["alternate_available"]),
                         ("PASS", 50, "", "unknown"))
        self.assertEqual(rows["past"]["decision"], "PLAY")
        self.assertIn("MODEL_STALE", rows["future"]["flags"])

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
        row = model.update_game(game, None, event, models_for("A", "B", points=35), [], before)
        self.assertEqual(row["projection"], 60.9)
        self.assertEqual(row["decision"], "PASS")
        self.assertNotIn("BLOWOUT", row["flags"])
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
        row = model.update_game(game, None, event(55), models_for("A", "B", points=36), [], now)
        same = model.update_game(game, row, event(50, "other"), models_for("A", "B", points=36), [], now)
        self.assertEqual(same["current_total"], 50)
        changed = model.update_game(game, row, event(53.5), models_for("A", "B", points=36), [], now)
        self.assertEqual(changed["open_total"], 55)
        self.assertNotIn("ANTI_STEAM", changed["flags"])
        self.assertEqual(changed["decision"], "PASS")

    def test_earlier_rescheduled_kickoff_locks_existing_snapshot(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-01T20:00:00Z",
                "home_team": "A", "away_team": "B"}
        event = {"home_team": "A", "bookmakers": [{"key": "fanduel", "markets": [
            {"key": "totals", "outcomes": [{"name": "Over", "point": 50}, {"name": "Under", "point": 50}]}]}]}
        before = datetime(2026, 9, 1, 18, tzinfo=timezone.utc)
        row = model.update_game(game, None, event, models_for("A", "B", points=35), [], before)
        game["start_date"] = "2026-09-01T19:00:00Z"
        locked = model.update_game(game, row, event, {}, [], datetime(2026, 9, 1, 19, tzinfo=timezone.utc))
        self.assertIn("GAME_LOCK", locked["flags"])
        self.assertEqual(locked["close_total"], 50)

    def test_main_with_mocked_api_and_persistent_lock(self):
        game = {"id": 7, "season": 2026, "startDate": "2026-09-05T20:00:00Z",
                "homeTeam": "A", "awayTeam": "B", "homePoints": None, "awayPoints": None,
                "venueId": 10, "completed": False}
        event = {"id": "odds-id", "home_team": "A Tigers", "away_team": "B Bears",
                 "commence_time": game["startDate"], "bookmakers": [{"key": "fanduel", "markets": [
                     {"key": "totals", "outcomes": [{"name": "Over", "point": 50}, {"name": "Under", "point": 50}]}]}]}
        sp = [{"team": team, "offense": {"rating": 20}, "defense": {"rating": 20}} for team in ("A", "B")]
        alternate = {"bookmakers": [{"key": "fanduel", "markets": [{"key": "alternate_totals",
                     "outcomes": [{"name": "Over", "point": 47, "price": -110}]}]}]}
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
                 patch.object(model.continuous, "efficiency_models", side_effect=fixture_models), \
                 patch.object(model, "fetch", return_value={"hourly": {
                     "time": ["2026-09-05T20:00"], "wind_speed_10m": [18], "wind_gusts_10m": [25],
                     "temperature_2m": [70], "precipitation_probability": [0]}}) as forecast, \
                 patch.object(model, "odds", side_effect=lambda path, *a, **k: [event] if path == "/odds" else alternate) as odds_mock:
                model.main()
                with (path / "log.csv").open() as f:
                    row = next(csv.DictReader(f))
                self.assertEqual(row["home_team"], "A")
                self.assertEqual(row["projection"], "51.8")
                odds_mock.assert_any_call("/events/odds-id/odds", "test",
                                          markets="alternate_totals", oddsFormat="american")
                self.assertEqual((row["tier"], row["decision"]), ("LEAN", "PLAY"))
                self.assertNotIn("ALT_PRICE_UNAVAILABLE", row["flags"])
                entry = json.loads((path / "daily_locks.json").read_text())["7"]
                self.assertEqual((entry["line"], entry["odds"]), (47, -110))
                exported = json.loads((path / "daily_slate.json").read_text())[0]
                self.assertEqual(exported["original_entry"], entry)
                parsed = grade_cfb.csv_rows((path / "log.csv").read_text(),
                                            datetime(2026, 9, 1, tzinfo=timezone.utc), "test")
                self.assertEqual(parsed[0]["tier"], "LEAN")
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
        adjustment, _ = model.team_roster_adjustments(
            {"home_team": "Alabama", "away_team": "Cincinnati"}, roster, set())
        self.assertEqual(adjustment, {"home": 0, "away": 2.4})

    def test_cfp_roster_including_nonstarting_qb(self):
        roster = model.read_roster(2026)
        adjustment, _ = model.team_roster_adjustments({"home_team": "BYU", "away_team": "Indiana"}, roster, set())
        self.assertEqual(adjustment, {"home": 1.2, "away": 1.2})
        adjustment, _ = model.team_roster_adjustments({"home_team": "Tennessee", "away_team": "Iowa"}, roster, set())
        self.assertEqual(adjustment, {"home": 0, "away": 1.2})
        with self.assertRaises(ValueError):
            model.team_roster_adjustments({"home_team": "A", "away_team": "B"},
                                          [{"team": "A", "position": "QB", "status": "OUT",
                                            "starting_qb": "maybe"}], set())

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
                                ROSTER=path / "roster.csv", MANUAL_SLATE=path / "none.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd", "ODDS_API_KEY": " ",
                                         "THE_ODDS_API_KEY": " fallback "}, clear=True), \
                 patch.object(model, "cfbd", side_effect=cfbd), \
                 patch.object(model.continuous, "efficiency_models", side_effect=fixture_models), \
                 patch.object(model, "odds", side_effect=lambda path, *a, **k: events if path == "/odds" else {}) as odds:
                model.main()
                with (path / "log.csv").open() as f:
                    self.assertEqual({row["game_id"] for row in csv.DictReader(f)}, {"0", "1", "2"})
                report = (path / "report.md").read_text()
                self.assertNotIn("| Away 1 at Home 1 |", report)
                self.assertNotIn("| Away 0 at Home 0 |", report)
                self.assertNotIn("| Away 2 at Home 2 |", report)
                self.assertNotIn("Away 3 at Home 3", report)
                slate = json.loads((path / "daily_slate.json").read_text())
                self.assertEqual([r["game_id"] for r in slate], ["1", "0", "2"])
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
                with self.assertLogs(level="WARNING") as logs:
                    model.main()
                report = (path / "report.md").read_text()
                self.assertTrue(any("Odds unavailable (HTTP 401)" in line for line in logs.output))
                self.assertNotIn("secret", report)
                self.assertNotIn("secret", str(logs.output))
                self.assertEqual(model.read_log()["1"]["current_total"], "50")
                self.assertEqual(odds.call_args.args[1], "secret-odds")
                with self.assertLogs(level="WARNING") as logs:
                    model.main()
                self.assertTrue(any("Odds returned an empty list" in line for line in logs.output))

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
                                ROSTER=path / "roster.csv", MANUAL_SLATE=path / "none.csv", datetime=Clock), \
                 patch.dict(os.environ, {"CFBD_API_KEY": "cfbd", "ODDS_API_KEY": "odds"}, clear=True), \
                 patch.object(model, "cfbd", side_effect=cfbd), \
                 patch.object(model.continuous, "efficiency_models", side_effect=fixture_models), \
                 patch.object(model, "odds", side_effect=lambda path, *a, **k: [event] if path == "/odds" else {}):
                model.main()
                self.assertEqual(model.read_log()["8"]["year"], "2027")
                self.assertNotIn("B at A", (path / "report.md").read_text())
                self.assertEqual(json.loads((path / "daily_slate.json").read_text())[0]["matchup"], "B at A")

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
                self.assertNotIn("Away 0 at Home 0", report)
                self.assertNotIn("Away 1 at Home 1", report)
                self.assertNotIn("model or paired total unavailable.", report)
                self.assertEqual(model.read_log(), {})
                slate = json.loads((path / "daily_slate.json").read_text())
                self.assertEqual([row["main_line"] for row in slate], [50, None])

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
                 patch.object(model.continuous, "efficiency_models", side_effect=fixture_models), \
                 patch.object(model, "odds", side_effect=lambda path, *a, **k: [live] if path == "/odds" else {}):
                model.main()
                rows = model.read_log()
                self.assertEqual(set(rows), {"1", "2", "3", "4"})
                self.assertEqual(rows["1"]["bookmaker"], "x")
                self.assertEqual(rows["1"]["open_total"], "50.0")
                row = rows["2"]
                self.assertEqual((row["open_total"], row["current_total"], row["close_total"]),
                                 ("60.0", "58.0", "58.0"))
                self.assertEqual((row["raw_total"], row["projection"], row["edge"]), ("56.0", "51.7", ""))
                self.assertEqual(row["decision"], "PASS")
                self.assertTrue({"MANUAL", "RETROSPECTIVE", "GAME_LOCK", "ALT_PRICE_UNAVAILABLE"}
                                .issubset(set(row["flags"].split("|"))))
                self.assertEqual(row["side"], "OVER")
                self.assertEqual(row["result"], "W")
                self.assertEqual(rows["3"]["decision"], "PASS")
                self.assertEqual(rows["3"]["result"], "W")
                self.assertEqual(model.record(list(rows.values()), "result"), "0-0-0")
                self.assertEqual(rows["4"]["current_total"], "55.0")
                report = (path / "report.md").read_text()
                self.assertNotIn("D at C", report)
                self.assertNotIn("H at G", report)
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
                 patch.object(model.continuous, "efficiency_models", side_effect=fixture_models), \
                 patch.object(model, "odds") as odds:
                with self.assertLogs(level="WARNING") as logs:
                    model.main()
                odds.assert_not_called()
                row = model.read_log()["2"]
                self.assertEqual((row["bookmaker"], row["open_total"], row["current_total"]),
                                 ("manual", "50.0", "51.0"))
                self.assertNotIn("RETROSPECTIVE", row["flags"])
                self.assertTrue(any("line 3 has invalid" in line for line in logs.output))
                self.assertTrue(any("line 4 has no unique CFBD match" in line for line in logs.output))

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
                 patch.object(model.continuous, "efficiency_models", side_effect=fixture_models), \
                 patch.object(model, "odds", side_effect=requests.ConnectionError):
                with self.assertLogs(level="WARNING") as logs:
                    model.main()
                self.assertEqual(model.read_log()["2"]["bookmaker"], "manual")
                self.assertTrue(any("Odds unavailable (ConnectionError)" in line for line in logs.output))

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
                with self.assertLogs(level="WARNING") as logs:
                    model.main()
                self.assertEqual(model.read_log(), {})
                self.assertTrue(any("duplicate entries for CFBD game 2" in line for line in logs.output))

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
                with self.assertLogs(level="WARNING") as logs:
                    model.main()
                self.assertEqual(model.read_log(), {})
                report = (path / "report.md").read_text()
                self.assertNotIn("D at C", report)
                with (path / "history_log.csv").open() as file:
                    self.assertEqual(next(csv.DictReader(file))["tier"], "NO MODEL")
                self.assertTrue(any("no usable model; not logged" in line for line in logs.output))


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
                                                    "precipitation_probability": 90}), 1)
        self.assertEqual(model.weather_adjustment({"roof_type": "OUTDOOR"}), 0)

    def test_replacement_tiers_and_dropoff_thresholds(self):
        recruit = {"repl_games_started": 2, "repl_stars": 5, "skill_ol_intact_pct": 75,
                   "starter_pass_ypg": 274}
        self.assertEqual(model.replacement_qb_tier(recruit), "TIER_2")
        self.assertAlmostEqual(model.replacement_adjustment(recruit), -1.5)
        self.assertEqual(model.replacement_qb_tier({**recruit, "skill_ol_intact_pct": 74}), "TIER_2")
        efficient = {"repl_games_started": 0, "repl_pass_attempts": 25, "repl_ypa": 7.8,
                     "repl_completion_pct": 62, "repl_td_int_ratio": 1.5, "skill_ol_intact_pct": 75}
        self.assertEqual(model.replacement_qb_tier(efficient), "TIER_2")
        self.assertEqual(model.replacement_qb_tier({**efficient, "repl_pass_attempts": 24}), "TIER_2")
        self.assertEqual(model.replacement_qb_tier({"repl_games_started": 3, "repl_ypa": 6.1}),
                         "TIER_3")
        verified = {"repl_games_started": 6, "repl_pass_attempts": 120, "repl_td_int_ratio": 1.2,
                    "point_adj": -6}
        self.assertAlmostEqual(model.replacement_adjustment(verified), -2.0)
        roster = [{**recruit, "team": "A", "position": "QB", "status": "OUT", "point_adj": -6}]
        adjustments, _ = model.team_roster_adjustments({"home_team": "A", "away_team": "B"}, roster, set())
        self.assertAlmostEqual(adjustments["home"], -1.5)

    def test_espn_injuries_require_explicit_starter_and_merge_manual(self):
        game = {"season": 2026, "start_date": "2026-09-05T20:00:00Z", "home_team": "A", "away_team": "B"}
        sides = [{"homeAway": "home", "team": {"id": "1", "location": "A"}},
                 {"homeAway": "away", "team": {"id": "2", "location": "B"}}]
        scoreboard = {"events": [{"id": "7", "date": game["start_date"], "competitions": [{"competitors": sides}]}]}
        injuries = {"injuries": [{"id": "1", "injuries": [
            {"status": "Out", "athlete": {"displayName": "Starter"}},
            {"status": "Out", "date": "2020-11-21T18:31Z", "athlete": {"displayName": "Stale"}},
            {"status": "Out", "athlete": {"displayName": "Unknown", "position": {"abbreviation": "CB"}}},
            {"status": "Out", "athlete": {"displayName": "Known", "position": {"abbreviation": "S"}}}]},
            {"id": "2", "injuries": []}]}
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
        adjustments, _ = model.team_roster_adjustments(game, roster[2026], set())
        self.assertEqual(adjustments, {"home": -5, "away": 1.2})
        self.assertTrue(any("starter status unverified" in notice for notice in notices))
        self.assertTrue(any("outside this season" in notice for notice in notices))

    def test_league_injury_failure_uses_event_fallback(self):
        notices = []
        with patch.object(model, "fetch", side_effect=requests.ConnectionError), \
             patch.object(model, "collect_espn_event_injuries") as fallback:
            model.collect_espn_injuries([{"season": 2026}], {}, notices)
        fallback.assert_called_once()
        self.assertIn("league injuries unavailable", notices[0])

    def test_nested_partial_injuries_use_summary_and_roster_fallback(self):
        game = {"season": 2026, "start_date": "2026-09-05T20:00:00Z", "home_team": "A", "away_team": "B"}
        sides = [{"homeAway": "home", "team": {"id": "1", "location": "A"}},
                 {"homeAway": "away", "team": {"id": "2", "location": "B"}}]
        scoreboard = {"events": [{"id": "7", "date": game["start_date"], "competitions": [{"competitors": sides}]}]}
        league = {"injuries": {"items": [
            None, {"team": {"id": "1"}, "injuries": {"items": [
                {"status": {"name": "Out"}, "starter": True,
                 "athlete": {"displayName": "Home QB", "position": {"abbreviation": "QB"}}},
                {"status": "Out", "date": "invalid", "athlete": {"displayName": "Bad date"}}]}},
            {"team": {"id": "2"}, "injuries": None}]}}
        summary = {"injuries": [
            {"team": {"id": "1"}, "injuries": [{"status": "Out", "starter": True,
             "athlete": {"displayName": "Home QB", "position": {"abbreviation": "QB"}}}]},
            {"team": {"id": "2"}, "injuries": [{"status": "Out",
             "athlete": {"displayName": "Away CB"}}]}]}
        team_roster = {"athletes": [{"id": "20", "displayName": "Away CB",
                                     "position": {"abbreviation": "CB"}}]}
        chart = {"depthcharts": [{"positions": [{"athletes": [{"rank": 1, "athlete": {"id": "20"}}]}]}]}
        payloads = {"/injuries": league, "/scoreboard": scoreboard, "/summary": summary,
                    "/teams/2/roster": team_roster, "/teams/2/depthcharts": chart}

        def fake_fetch(url, params):
            return payloads[url.removeprefix(model.ESPN_SITE)]

        roster, notices = {}, []
        with patch.object(model, "fetch", side_effect=fake_fetch):
            model.collect_espn_injuries([game], roster, notices)
        self.assertEqual([(r["player"], r["position"]) for r in roster[2026]],
                         [("Home QB", "QB"), ("Away CB", "CB")])
        self.assertEqual(model.team_roster_adjustments(game, roster[2026], set())[0],
                         {"home": -3.8, "away": 0})
        self.assertFalse(any("unavailable" in notice for notice in notices))

    def test_partial_summary_failures_are_aggregated_and_logged(self):
        games = [{"season": 2026, "start_date": "2026-09-05T20:00:00Z",
                  "home_team": home, "away_team": away} for home, away in [("A", "B"), ("C", "D")]]
        events = [{"id": str(i), "date": game["start_date"], "competitions": [{"competitors": [
            {"homeAway": side, "team": {"id": f"{i}{side}", "location": game[f"{side}_team"]}}
            for side in ("home", "away")]}]} for i, game in enumerate(games)]
        def fake_fetch(url, params):
            if url.endswith("/injuries"):
                return {"injuries": []}
            if url.endswith("/scoreboard"):
                return {"events": events}
            return {"injuries": [{"team": {"id": "0home"}, "injuries": None}]}
        notices = []
        with patch.object(model, "fetch", side_effect=fake_fetch), self.assertLogs(level="WARNING") as logs:
            model.collect_espn_injuries(games, {}, notices)
        self.assertEqual(len([n for n in notices if n.startswith("ESPN injury data incomplete")]), 1)
        self.assertIn("2 game(s)", notices[0])
        self.assertEqual(sum("ESPN injuries unavailable" in line for line in logs.output), 2)

    def test_missing_depth_chart_does_not_discard_explicit_starter(self):
        game = {"season": 2026, "start_date": "2026-09-05T20:00:00Z", "home_team": "A", "away_team": "B"}
        sides = [{"homeAway": side, "team": {"id": str(i), "location": game[f"{side}_team"]}}
                 for i, side in enumerate(("home", "away"), 1)]
        scoreboard = {"events": [{"id": "7", "date": game["start_date"], "competitions": [{"competitors": sides}]}]}
        groups = [{"team": {"id": "1"}, "injuries": [
            {"status": "Out", "athlete": {"displayName": "Unknown"}},
            {"status": "Out", "starter": True,
             "athlete": {"displayName": "Starter", "position": {"abbreviation": "QB"}}}]},
            {"team": {"id": "2"}, "injuries": []}]

        def fake_fetch(url, params):
            if url.endswith("/injuries") or url.endswith("/summary"):
                return {"injuries": groups}
            if url.endswith("/scoreboard"):
                return scoreboard
            return {}

        roster, notices = {}, []
        with patch.object(model, "fetch", side_effect=fake_fetch):
            model.collect_espn_injuries([game], roster, notices)
        self.assertEqual([r["player"] for r in roster[2026]], ["Starter"])
        self.assertTrue(any("injury data incomplete" in notice for notice in notices))

    def test_explicit_starter_missing_position_uses_team_roster(self):
        game = {"season": 2026, "home_team": "A", "away_team": "B"}
        group = {"injuries": [{"status": "Out", "starter": True, "athlete": {"displayName": "Starter"}}]}
        team_roster = {"athletes": [{"items": [
            {"id": "10", "displayName": "Starter", "position": {"abbreviation": "QB"}}]}]}
        roster = {}
        with patch.object(model, "fetch", side_effect=[team_roster, {"depthcharts": []}]):
            complete = model.merge_espn_injuries(game, "home", {"id": "1"}, group, roster, [], {})
        self.assertTrue(complete)
        self.assertEqual(roster[2026][0]["position"], "QB")

    def test_weather_penalty_report_export_and_missing_weather(self):
        game = {"id": 1, "season": 2026, "start_date": "2026-09-05T20:30:00Z",
                "home_team": "A", "away_team": "B", "venueId": 1}
        event = {"home_team": "A", "bookmakers": [{"key": "fanduel", "markets": [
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
        alt = {"bookmakers": [{"key": "fanduel", "markets": [{"key": "alternate_totals",
                 "outcomes": [{"name": "Over", "point": 47, "price": -110}]}]}]}
        row = model.update_game(game, None, event, models_for("A", "B", points=38), [], now, alt)
        self.assertEqual(row["projection"], 65.4)
        self.assertIn("46F, 8 mph", row["reason"])
        with tempfile.TemporaryDirectory() as temp, patch.object(model, "REPORT", Path(temp) / "README.md"):
            model.report([row], now, [])
            exported = json.loads((Path(temp) / "daily_slate.json").read_text())
            self.assertEqual(exported[0]["odds"], -110)
            self.assertEqual(exported[0]["decision"], "PLAY")
            self.assertEqual(exported[0]["reason"], row["reason"])
            self.assertIn("| Reason |", model.REPORT.read_text())
        game["weather_unavailable"] = True
        self.assertEqual(model.update_game(game, None, event, models_for("A", "B", points=38), [], now, alt)["tier"],
                         row["tier"])


if __name__ == "__main__":
    unittest.main()
