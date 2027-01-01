import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import cfb_model as model
from scripts import continuous_model as continuous


def build_models():
    games, drives = [], []
    for i in range(5):
        games.append({"id": i, "completed": True, "start_date": f"2026-09-0{i+1}T12:00:00Z",
                      "home_team": "A", "away_team": "B"})
        for offense, defense, score in (("A", "B", 3 + i), ("B", "A", 3)):
            for n in range(10):
                drives.append({"gameId": i, "offense": offense, "defense": defense, "startPeriod": 1,
                               "plays": 7, "yards": 42, "startOffenseScore": 0, "endOffenseScore": score})
    return continuous.efficiency_models(
        games, drives, {"timestamp": model.timestamp, "number": model.number, "key": model.key},
        datetime(2026, 9, 8, tzinfo=timezone.utc))


def test_model_blends_season_and_last_four_and_responds_to_pace():
    models = build_models()
    assert set(models) == {"a", "b"}
    league = models["a"]["league"]
    # A's raw PPD is 5, while its last four average 5.5.
    expected = (.6 * 5 + .4 * 5.5) * league["ppd"] / 5
    assert abs(models["a"]["offense"]["ppd"] - expected) < 1e-12
    home, away = continuous.project(models["a"], models["b"], {}, {})
    faster = dict(models["a"], plays=models["a"]["plays"] * 1.1)
    home_fast, away_fast = continuous.project(faster, models["b"], {}, {})
    assert home_fast > home and away_fast > away
    explosive, _ = continuous.project(models["a"], models["b"], {"explosive": .20}, {})
    assert explosive > home


def test_composite_continuously_values_explosiveness_and_not_raw_scoring_defense():
    ordinary = {"explosive": .12, "ypa": 7, "pass_ppa": .2, "red_zone": .6}
    explosive = {"explosive": .21, "ypa": 8.5, "pass_ppa": .5, "red_zone": .8}
    defense = {"explosive_allowed": .10, "ppg_allowed_season": 18}
    base = continuous.composite(50, 50, ordinary, defense, 0, 0)
    improved = continuous.composite(50, 50, explosive, defense, 0, 0)
    assert improved > base
    assert improved == continuous.composite(50, 50, explosive,
                                            {**defense, "ppg_allowed_season": 35}, 0, 0)
    assert continuous.composite(51, 50, explosive, defense, 1, 0) > improved
    assert continuous.composite(50, 50, explosive, defense, 0, -2) < improved
    assert continuous.composite(-100, 50, {}, {}, 0, 0) == 0
    assert continuous.composite(200, 50, {}, {}, 0, 0) == 100


def test_recent_profile_reads_passing_ppa_and_red_zone_from_selected_games():
    game = {"id": 1, "season": 2026, "completed": True, "home_team": "A", "away_team": "B"}
    plays = {"1": [
        {"gameId": 1, "driveId": 1, "offense": "A", "defense": "B",
         "playType": "Passing Touchdown", "yardsGained": 20, "yardsToGoal": 20, "scoring": True},
        {"gameId": 1, "driveId": 2, "offense": "B", "defense": "A",
         "playType": "Rush", "yardsGained": 2},
    ]}
    advanced = [{"gameId": 1, "team": "A", "offense": {"passingPlays": {"ppa": .42}}},
                {"gameId": 2, "team": "A", "offense": {"passingPlays": {"ppa": 100}}}]
    profile = model.recent_profile("A", [game], plays, [game], advanced)
    assert profile["pass_ppa"] == .42
    assert profile["red_zone"] == 1
    assert profile["ypa"] == 20


@pytest.mark.parametrize("name", ["AT&T Stadium", "Mercedes-Benz Stadium", "Caesars Superdome",
                                 "State Farm Stadium"])
def test_named_domes_use_indoor_conditions_without_forecast(name):
    now = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)
    game = {"home_team": "A", "away_team": "B", "venueId": 42,
            "start_date": (now + timedelta(hours=4)).isoformat()}
    notices = []
    with patch.object(model, "fetch") as fetch:
        model.add_forecast_wind([game], [{"id": 42, "name": name, "dome": False}], now, notices)
    fetch.assert_not_called()
    assert game["roof_type"] == "INDOOR" and model.weather_adjustment(game) == 1
    assert not notices


def test_replacement_scoring_capacity_offsets_verified_losses():
    game = {"home_team": "A", "away_team": "B"}
    qb = {"team": "A", "position": "QB", "status": "OUT", "starter_ypa": 8, "repl_ypa": 9}
    wr = {"team": "A", "position": "WR", "status": "OUT", "target_share": .4}
    assert model.team_roster_adjustments(game, [qb], set())[0]["home"] == 2
    full_loss = model.team_roster_adjustments(game, [wr], set())[0]["home"]
    partial_loss = model.team_roster_adjustments(game, [{**wr, "repl_target_share": .2}], set())[0]["home"]
    assert partial_loss == pytest.approx(full_loss / 2)
    assert model.team_roster_adjustments(game, [{**wr, "repl_target_share": .4}], set())[0]["home"] == 0


def test_unpriced_composite_remains_ranked_but_not_actionable():
    now = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)
    game, event, alternate = live_fixture()
    priced = model.update_game(game, None, event, build_models(), [], now, alternate)
    unpriced = model.update_game(game, None, event, build_models(), [], now)
    assert priced["composite_score"] == unpriced["composite_score"]
    assert priced["tier"] == unpriced["tier"] != "PASS"
    assert unpriced["decision"] == "PASS" and unpriced["edge"] == ""
    assert "Alternate price unverified" in unpriced["reason"]


def test_explosive_slow_conference_matchup_is_not_a_defensive_grinder_block():
    now = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)
    game, event, alternate = live_fixture(50, ((47, -110),))
    profiles = {"home": {"explosive": .22, "ypa": 8.5, "pass_ppa": .5, "red_zone": .8},
                "away": {"ppg_allowed_season": 18, "explosive_allowed": .12}}
    with patch.object(continuous, "project", return_value=(29, 27)):
        row = model.update_game(game, None, event, build_models(), [], now, alternate, profiles=profiles)
        without = model.update_game(game, None, event, build_models(), [], now, alternate)
    assert row["composite_score"] > without["composite_score"]
    assert row["tier"] == "TOP PRIORITY" and row["decision"] == "PLAY"


def test_report_priorities_are_today_only_and_chronological_with_single_line_cells(tmp_path):
    now = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)
    base = {"year": 2026, "home_team": "Home", "side": "OVER", "flags": "", "win_pct": .6,
            "reason": "Indoor | No official report", "composite_score": 75}
    def row(name, kickoff, tier):
        return {**base, "game_id": name, "away_team": name, "kickoff": kickoff, "tier": tier}
    rows = [row("Late", "2026-12-30T04:30:00Z", "TOP PRIORITY"),
            row("Early", "2026-12-29T18:00:00Z", "TOP PRIORITY"),
            row("Strong", "2026-12-29T17:00:00Z", "STRONG LEAN"),
            row("Tomorrow", "2026-12-30T05:30:00Z", "TOP PRIORITY")]
    with patch.object(model, "REPORT", tmp_path / "README.md"), patch.object(model, "ROOT", tmp_path):
        model.report(rows, now, [])
        text = model.REPORT.read_text()
    assert text.index("Early at Home") < text.index("Late at Home") < text.index("Strong at Home")
    assert "Tomorrow at Home" not in text
    assert all("<br>" not in line and len(line.split("|")) == 14
               for line in text.splitlines() if " at Home " in line)


def test_history_schema_migration_preserves_existing_rows(tmp_path):
    history = tmp_path / "history_log.csv"
    history.write_text("game_id,updated_at,result,buydown_result\nold,then,W,W\n")
    row = {"game_id": "new", "updated_at": "now", "composite_score": 70}
    with patch.object(model, "REPORT", tmp_path / "README.md"):
        model.append_history([row])
    with history.open() as file:
        rows = list(csv.DictReader(file))
    assert [item["game_id"] for item in rows] == ["old", "new"]
    assert rows[0]["result"] == "W" and rows[1]["composite_score"] == "70"


def test_replacement_weather_roster_and_probability_boundaries():
    assert model.replacement_qb_tier({"repl_games_started": 5}) == "TIER_1"
    assert model.replacement_qb_tier({"repl_pass_attempts": 80, "repl_td_int_ratio": 1.25}) == "TIER_1"
    assert model.replacement_qb_tier({"repl_stars": 4}) == "TIER_2"
    assert model.replacement_qb_tier({"repl_recruit_rank": 150}) == "TIER_2"
    assert model.replacement_qb_tier({"repl_ypa": 7.5}) == "TIER_2"
    assert model.replacement_qb_tier({}) == "TIER_3"
    assert model.replacement_adjustment({}) == -5
    assert model.replacement_adjustment({"repl_stars": 4}) == -1.5
    assert model.weather_adjustment({"roof_type": "OUTDOOR", "wind_speed": 14,
                                     "temperature": 29, "precipitation_probability": 50}) == -3.2
    assert continuous.tier(70) == "TOP PRIORITY"
    assert continuous.tier(60) == "STRONG LEAN"
    assert continuous.tier(52) == "LEAN"
    assert continuous.tier(51.99) == "PASS"
    over, edge = continuous.probabilities(55, 52, -110)
    assert 0 < over < 1
    assert edge is not None


def test_projection_and_report_export_play_and_pass(tmp_path):
    models = build_models()
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    game = {"id": 100, "season": 2026, "start_date": (now + timedelta(hours=4)).isoformat(),
            "home_team": "A", "away_team": "B", "roof_type": "INDOOR"}
    event = {"home_team": "A", "bookmakers": [{"key": "fanduel", "markets": [
        {"key": "totals", "outcomes": [{"name": "Over", "point": 50}, {"name": "Under", "point": 50}]}]}]}
    alternate = {"bookmakers": [{"key": "fanduel", "markets": [{"key": "alternate_totals",
                  "outcomes": [{"name": "Over", "point": 47, "price": -110},
                               {"name": "Under", "point": 53, "price": -110}]}]}]}
    row = model.update_game(game, None, event, models, [], now, alternate)
    assert abs(row["home_projection"] + row["away_projection"] - row["projection"]) <= .01
    assert row["win_pct"] and row["odds"] == -110
    other = dict(row, game_id="101", away_team="C", tier="PASS", decision="PASS",
                 kickoff=(now + timedelta(days=1)).isoformat())
    with patch.object(model, "REPORT", tmp_path / "README.md"):
        model.report([other, row], now, [])
        text = model.REPORT.read_text()
        assert text.index("## TOP PRIORITY") < text.index("## STRONG LEAN") < text.index("## Other games")
        assert "C at A" not in text
        slate = json.loads((tmp_path / "daily_slate.json").read_text())
        assert len(slate) == 2
        assert {entry["decision"] for entry in slate} == {row["decision"], "PASS"}
        with (tmp_path / "history_log.csv").open() as file:
            assert len(list(csv.DictReader(file))) == 2
        model.report([other, row], now, [])
        with (tmp_path / "history_log.csv").open() as file:
            assert len(list(csv.DictReader(file))) == 2


def test_report_separates_eastern_dates_and_preserves_every_evaluated_row(tmp_path):
    now = datetime(2026, 12, 29, 17, tzinfo=timezone.utc)
    base = {"year": 2026, "home_team": "Home", "current_total": 50, "projection": 55,
            "home_projection": 28, "away_projection": 27, "buydown_total": 47,
            "side": "OVER", "tier": "TOP PRIORITY", "decision": "PLAY", "win_pct": .65,
            "edge": .08, "odds": -110, "updated_at": now.isoformat(), "reason": "one line", "flags": ""}
    def row(identifier, kickoff, **changes):
        return {**base, "game_id": identifier, "away_team": identifier, "kickoff": kickoff, **changes}
    rows = [
        row("later", "2026-12-29T23:00:00Z"),
        row("early", "2026-12-29T19:00:00Z", side="UNDER", buydown_total=53, tier="PASS", decision="PASS"),
        row("future", "2026-12-30T06:00:00Z"),
        row("outside", "2027-01-02T18:00:00Z"),
        row("manual", "2027-02-02T18:00:00Z"),
        row("legacy", "2026-12-29T20:00:00Z", side="", win_pct="", edge=-4, decision=""),
    ]
    with patch.object(model, "REPORT", tmp_path / "README.md"), patch.object(model, "ROOT", tmp_path):
        model.report(rows, now, [], evaluated_ids={"manual"})
        text = model.REPORT.read_text()
        over = text
        assert "Today's Under Totals" not in text
        assert "early at Home" in over
        assert "OVER 50.0 / —" in over and "prior Under evaluation" in over
        assert "future at Home" not in text and "outside at Home" not in text and "manual at Home" not in text
        assert "legacy projection; current model unavailable" in over
        exported = json.loads((tmp_path / "daily_slate.json").read_text())
        assert len(exported) == len(rows)
        early = next(item for item in exported if item["game_id"] == "early")
        assert (early["market"], early["buy_down_line"], early["tier"], early["decision"],
                early["edge"], early["win_pct"], early["odds"]) == ("over", None, "PASS", "PASS", None, None, None)
        legacy = next(item for item in exported if item["game_id"] == "legacy")
        assert (legacy["market"], legacy["tier"], legacy["decision"], legacy["edge"], legacy["odds"]) == (
            "over", "PASS", "PASS", None, None)
        with (tmp_path / "history_log.csv").open() as file:
            assert len(list(csv.DictReader(file))) == len(rows)


def test_report_omits_started_and_completed_but_preserves_exports(tmp_path):
    now = datetime(2026, 12, 29, 18, 7, tzinfo=timezone.utc)
    base = {"year": 2026, "home_team": "Home", "side": "OVER", "flags": "", "tier": "PASS"}
    rows = [
        {**base, "game_id": name, "away_team": name, "kickoff": kickoff, **extra}
        for name, kickoff, extra in [
            ("Past", "2026-12-29T17:00:00Z", {}),
            ("At kickoff", now.isoformat(), {}),
            ("Final", "2026-12-29T19:00:00Z", {"result": "W"}),
            ("Completed", "2026-12-29T20:00:00Z", {"flags": "COMPLETED"}),
            ("Locked", "2026-12-29T21:00:00Z", {"flags": "GAME_LOCK"}),
            ("Today", "2026-12-29T22:00:00Z", {"reason": "wind 15 mph | " + "long explanation " * 12}),
            ("Future", "2026-12-30T06:00:00Z", {}),
        ]
    ]
    with patch.object(model, "REPORT", tmp_path / "README.md"), patch.object(model, "ROOT", tmp_path):
        model.report(rows, now, ["ESPN injury data incomplete for 2 game(s); see collection log."])
        text = model.REPORT.read_text()
        for name in ("Past", "At kickoff", "Final", "Completed", "Locked"):
            assert f"{name} at Home" not in text
        assert "Today at Home" in text
        assert "Future at Home" not in text
        assert "ESPN injuries unavailable" not in text
        row = next(line for line in text.splitlines() if "Today at Home" in line)
        assert len(row.split("|")) == 14
        assert "<br>" not in row
        assert len(json.loads((tmp_path / "daily_slate.json").read_text())) == len(rows)
        with (tmp_path / "history_log.csv").open() as file:
            assert len(list(csv.DictReader(file))) == len(rows)


def test_qb_absence_adjusts_projection_without_disqualifying_play():
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    game = {"id": 100, "season": 2026, "start_date": (now + timedelta(hours=4)).isoformat(),
            "home_team": "A", "away_team": "B", "roof_type": "INDOOR"}
    event = {"home_team": "A", "bookmakers": [{"key": "fanduel", "markets": [
        {"key": "totals", "outcomes": [{"name": "Over", "point": 20}, {"name": "Under", "point": 20}]}]}]}
    alt = {"bookmakers": [{"key": "fanduel", "markets": [{"key": "alternate_totals",
             "outcomes": [{"name": "Over", "point": 17, "price": -110}]}]}]}
    roster = [{"team": "A", "position": "QB", "status": "OUT", "point_adj": -6},
              {"team": "A", "position": "CB", "status": "OUT"}]
    healthy = model.update_game(game, None, event, build_models(), [], now, alt)
    out = model.update_game(game, None, event, build_models(), roster, now, alt)
    assert abs(out["home_projection"] - healthy["home_projection"] + 5) < .02
    assert abs(out["away_projection"] - healthy["away_projection"] - 1.2) < .02
    assert out["decision"] == "PLAY"
    assert out["tier"] == continuous.tier(out["composite_score"])


def test_low_projection_is_only_evaluated_as_over_and_passes_without_over_price():
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    game = {"id": 5, "season": 2026, "start_date": (now + timedelta(hours=4)).isoformat(),
            "home_team": "A", "away_team": "B", "roof_type": "INDOOR"}
    event = {"home_team": "A", "bookmakers": [{"key": "x", "markets": [{"key": "totals", "outcomes": [
        {"name": "Over", "point": 120}, {"name": "Under", "point": 120}]}]}]}
    alt = {"bookmakers": [{"key": "x", "markets": [{"key": "alternate_totals",
             "outcomes": [{"name": "Under", "point": 123, "price": -110}]}]}]}
    row = model.update_game(game, None, event, build_models(), [], now, alt)
    assert (row["side"], row["buydown_total"], row["odds"], row["decision"]) == ("OVER", 117, "", "PASS")
    game.update(completed=True, home_points=50, away_points=50)
    locked = model.update_game(game, row, event, {}, [], now + timedelta(hours=5), alt)
    assert (locked["result"], locked["buydown_result"]) == ("L", "L")


def test_postponement_cancels_existing_play_without_new_market():
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    game = {"id": 5, "season": 2026, "start_date": (now + timedelta(hours=4)).isoformat(),
            "home_team": "A", "away_team": "B", "status": "postponed"}
    row = {"kickoff": game["start_date"], "flags": "", "tier": "TOP PRIORITY", "decision": "PLAY"}
    result = model.update_game(game, row, None, {}, [], now)
    assert (result["tier"], result["decision"]) == ("TOP PRIORITY", "PASS")
    assert "CANCELLED_OR_POSTPONED" in result["flags"]


def test_baseline_blends_team_market_points_before_symmetric_adjustments():
    game = {"home_team": "A", "away_team": "B"}
    scores = model.calibrated_scores(
        game, (40, 20), 54, -10, {"home": -3.5, "away": 1.5}, -2,
        {"home": (set(), 0), "away": (set(), 0)})
    assert scores == pytest.approx((.65 * 40 + .35 * 32 - 4.5,
                                    .65 * 20 + .35 * 22 + .5))
    no_spread = model.calibrated_scores(
        game, (40, 20), 54, None, {"home": 0, "away": 0}, 0,
        {"home": (set(), 0), "away": (set(), 0)})
    assert no_spread == pytest.approx((.65 * 40 + .35 * 36, .65 * 20 + .35 * 18))
    modest_market = model.calibrated_scores(
        {"home_team": "Texas", "away_team": "B"}, (14, 24), 50, 4,
        {"home": 0, "away": 0}, 0, {"home": (set(), 0), "away": (set(), 0)})
    assert modest_market[0] == pytest.approx(.65 * 14 + .35 * 23)


@pytest.mark.parametrize("team", ["SMU", "Texas", "USC", "Miami", "Utah", "Georgia"])
@pytest.mark.parametrize("side", ["home", "away"])
def test_offense_adjustments_do_not_depend_on_team_name_or_binary_out_combinations(team, side):
    game = {"home_team": "Opponent", "away_team": "Opponent", "seasonType": "postseason"}
    game[f"{side}_team"] = team
    index = 0 if side == "home" else 1
    spread = -16 if side == "home" else 16
    def projection(entries):
        adjustment, _ = model.team_roster_adjustments(game, entries, set())
        return model.calibrated_scores(
            game, (14, 14), 60, spread, adjustment, 0, model.key_outs(game, entries))[index]
    qb = {"team": team, "position": "QB", "status": "OUT"}
    wr = {"team": team, "position": "WR", "status": "QUESTIONABLE", "target_share": .3}
    baseline = projection([])
    assert projection([qb]) == pytest.approx(baseline - 3.5)
    assert projection([qb, wr]) == pytest.approx(baseline - 3.5)
    assert projection([qb, dict(wr, status="OUT")]) < projection([qb])
    assert projection([dict(qb, starting_qb="no"), dict(wr, status="OUT")]) > projection([qb])


def test_closest_real_alternate_and_compact_confirmed_out_reason():
    now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
    game = {"id": 100, "season": 2026, "start_date": (now + timedelta(hours=4)).isoformat(),
            "home_team": "A", "away_team": "B", "roof_type": "OUTDOOR",
            "temperature": 48, "wind_speed": 6}
    event = {"home_team": "A", "bookmakers": [{"key": "fanduel", "markets": [
        {"key": "totals", "outcomes": [{"name": "Over", "point": 50},
                                     {"name": "Under", "point": 50}]}]}]}
    alternate = {"bookmakers": [{"key": "fanduel", "markets": [{"key": "alternate_totals",
                 "outcomes": [{"name": "Over", "point": 48, "price": -110},
                              {"name": "Over", "point": 46.5, "price": -110},
                              {"name": "Over", "point": 47, "price": -190}]}]}]}
    roster = [{"team": "A", "position": "QB", "status": "OUT"},
              {"team": "A", "position": "RB", "status": "OUT", "touch_share": 30},
              {"team": "B", "position": "QB", "status": "QUESTIONABLE"}]
    row = model.update_game(game, None, event, build_models(), roster, now, alternate)
    assert (row["buydown_total"], row["odds"], row["alternate_available"]) == (46.5, -110, "yes")
    assert row["reason"] == "48F, 6 mph | OUT: A QB1, RB1"
    healthy = model.update_game(dict(game, roof_type="INDOOR"), None, event, build_models(), [], now)
    assert healthy["reason"] == "Indoor | No official report | Alternate price unverified"
    assert (healthy["buydown_total"], healthy["odds"], healthy["edge"],
            healthy["alternate_available"], healthy["decision"]) == (47, "", "", "unknown", "PASS")


def live_fixture(total=50, offers=((47, -110),)):
    game = {"id": 100, "season": 2026, "seasonType": "postseason",
            "start_date": "2026-12-29T23:00:00Z", "home_team": "A", "away_team": "B",
            "roof_type": "INDOOR"}
    event = {"home_team": "A", "bookmakers": [{"key": "fanduel", "markets": [
        {"key": "totals", "outcomes": [{"name": "Over", "point": total},
                                     {"name": "Under", "point": total}]}]}]}
    alternate = {"bookmakers": [{"key": "fanduel", "markets": [{"key": "alternate_totals",
                 "outcomes": [{"name": "Over", "point": point, "price": price}
                              for point, price in offers]}]}]}
    return game, event, alternate


def test_steam_steps_up_to_live_offer_and_keeps_original_entry(tmp_path):
    now = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)
    game, event, alternate = live_fixture()
    morning = model.update_game(game, None, event, build_models(), [], now, alternate)
    assert morning["decision"] == "PLAY"
    with patch.object(model, "LOG", tmp_path / "daily_market_log.csv"):
        model.save_daily_locks({"100": morning}, {}, now)
        original = model.read_daily_locks()["100"]
        game, event, alternate = live_fixture(53, ((50, -180), (50.5, -165)))
        afternoon = model.update_game(game, morning, event, build_models(), [],
                                      now + timedelta(hours=6), alternate)
        assert (afternoon["decision"], afternoon["buydown_total"], afternoon["odds"]) == ("PLAY", 50.5, -165)
        assert afternoon["current_total"] == 53
        model.save_daily_locks({"100": afternoon}, model.read_daily_locks(), now)
        assert model.read_daily_locks()["100"] == original
        with patch.object(model, "REPORT", tmp_path / "README.md"):
            model.report([afternoon], now, [])
            exported = json.loads((tmp_path / "daily_slate.json").read_text())[0]
            assert exported["original_entry"]["line"] == 47
            assert exported["buy_down_line"] == 50.5
            text = model.REPORT.read_text()
            assert "OVER 50.5 / -165; Entry 47 / -110" in text
            reason = next(line for line in text.splitlines() if "B at A" in line).split("|")[-3]
            assert "<br>" not in reason
            assert all(value not in reason for value in ("50.5", "-165", "47", "-110"))
        unavailable = model.update_game(game, afternoon, event, build_models(), [], now, None)
        assert unavailable["decision"] == "PASS"
        model.save_daily_locks({"100": unavailable}, model.read_daily_locks(), now)
        assert unavailable["_entry"] == original


def test_every_offer_gets_multifactor_evaluation_and_positive_edge_can_play():
    now = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)
    game, event, alternate = live_fixture(50, ((47, -165), (46.5, -160)))
    with patch.object(continuous, "project", return_value=(25.75, 25.75)):
        row = model.update_game(game, None, event, build_models(), [], now, alternate)
    assert row["buydown_total"] == 47
    assert row["decision"] == "PLAY"
    assert row["tier"] == continuous.tier(row["composite_score"])


@pytest.mark.parametrize("offers", [
    ((47, -166),), ((48, -110),), ((46, -110),), ((47, 99),),
])
def test_invalid_window_or_price_is_not_a_quoted_play(offers):
    game, event, alternate = live_fixture(50, offers)
    row = model.update_game(game, None, event, build_models(), [],
                            datetime(2026, 12, 29, 15, tzinfo=timezone.utc), alternate)
    assert (row["decision"], row["odds"], row["alternate_available"]) == ("PASS", "", "unknown")


def test_new_qb_out_and_severe_weather_refresh_projection_not_old_decision():
    game, event, alternate = live_fixture(50, ((47, -160),))
    now = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)
    with patch.object(continuous, "project", return_value=(26, 26)):
        healthy = model.update_game(game, None, event, build_models(), [], now, alternate)
        qb_out = model.update_game(game, healthy, event, build_models(),
                                  [{"team": "A", "position": "QB", "status": "OUT"}], now, alternate)
        storm = model.update_game(dict(game, roof_type="OUTDOOR", wind_speed=35,
                                        temperature=40, precipitation_probability=90),
                                  healthy, event, build_models(), [], now, alternate)
    assert healthy["decision"] == "PLAY"
    assert qb_out["projection"] < healthy["projection"] and qb_out["composite_score"] < healthy["composite_score"]
    assert storm["projection"] < healthy["projection"] and storm["composite_score"] < healthy["composite_score"]


@pytest.mark.parametrize("text,status", [
    ("John Smith opts out of the bowl.", "OPT_OUT"),
    ("John Smith has entered the transfer portal.", "TRANSFER"),
    ("John Smith is in the transfer portal.", "TRANSFER"),
    ("John Smith will miss the Las Vegas Bowl.", "OUT"),
    ("John Smith will not play in the bowl.", "OUT"),
    ("John Smith is out for the bowl.", "OUT"),
    ("John Smith out for the bowl.", "OUT"),
    ("John Smith ruled out with an injury.", "OUT"),
    ("John Smith does not opt out of the bowl.", None),
    ("John Smith may enter the transfer portal.", None),
    ("John Smith plans to enter the transfer portal after the bowl.", None),
    ("John Smith will enter the transfer portal after the bowl.", None),
    ("John Smith enters the transfer portal, will play in the bowl.", None),
    ("John Smith is expected to enter the transfer portal.", None),
    ("John Smith is not ruled out for the bowl.", None),
    ("John Smith is out of the transfer portal.", None),
    ("John Smith throws out a first pitch.", None),
    ("John Smith plays well. Other Player will not play.", None),
    ("John Smith returns but Other Player is out for the bowl.", None),
    ("John Smith says Other Player will not play in the bowl.", None),
])
def test_news_absence_requires_named_non_speculative_departure(text, status):
    assert model.news_absence(text, "John Smith") == status


def test_team_news_detects_portal_qb_and_starters_even_with_empty_injuries():
    game, event, alternate = live_fixture()
    scoreboard = {"events": [{"id": "espn", "date": game["start_date"], "competitions": [{
        "competitors": [{"homeAway": side, "team": {"id": side, "location": team}}
                        for side, team in (("home", "A"), ("away", "B"))]}]}]}
    payloads = {
        "/scoreboard": scoreboard,
        "/news/home": {"articles": [
            {"published": "2026-12-28T15:00:00Z",
             "headline": "A prepares for bowl", "description": "A starting quarterback Portal Passer enters the transfer portal."},
            {"headline": "Bowl updates", "summary": "Corner Cover will not play in the bowl."},
            {"headline": "B starting quarterback Other Passer enters the transfer portal."},
            {"headline": "Reserve Back opts out of bowl."},
            {"published": "2025-12-28T15:00:00Z", "headline": "Old Starter will not play."}]},
        "/news/away": {"articles": []},
        "/teams/home/roster": {"athletes": [{"items": [
            {"id": "1", "displayName": "Corner Cover", "position": {"abbreviation": "CB"}},
            {"id": "2", "displayName": "Reserve Back", "position": {"abbreviation": "RB"}},
            {"id": "3", "displayName": "Old Starter", "position": {"abbreviation": "QB"}}]}]},
        "/teams/home/depthcharts": {"depthcharts": [{"positions": [{"athletes": [
            {"rank": 1, "athlete": {"id": "1"}}, {"rank": 2, "athlete": {"id": "2"}},
            {"rank": 1, "athlete": {"id": "3"}}]}]}]},
    }
    rosters, notices = {}, []
    def fake_fetch(url, params):
        path = url.removeprefix(model.ESPN_SITE)
        return payloads[path + "/" + params["team"] if path == "/news" else path]
    with patch.object(model, "fetch", side_effect=fake_fetch):
        model.collect_espn_news([game], rosters, notices)
    assert {(row["player"], row["status"]) for row in rosters[2026]} == {
        ("Portal Passer", "TRANSFER"), ("Corner Cover", "OUT")}
    assert any("Reserve Back" in notice and "unverified" in notice for notice in notices)
    row = model.update_game(game, None, event, build_models(), rosters[2026],
                            datetime(2026, 12, 29, 15, tzinfo=timezone.utc), alternate)
    assert "A QB1" in row["reason"] and "DEF starters" in row["reason"]
    assert "Full starters" not in row["reason"]


def test_failed_news_is_visible_and_empty_reports_never_claim_full_starters():
    game, event, alternate = live_fixture()
    notices = []
    with patch.object(model, "fetch", side_effect=model.requests.ConnectionError):
        model.collect_espn_news([game], {}, notices)
    assert any("team news unavailable" in notice for notice in notices)
    row = model.update_game(game, None, event, build_models(), [],
                            datetime(2026, 12, 29, 15, tzinfo=timezone.utc), alternate)
    assert row["reason"] == "Indoor | No official report"


def test_legacy_full_starters_label_is_not_republished(tmp_path):
    game, event, alternate = live_fixture()
    now = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)
    row = model.update_game(game, None, event, build_models(), [], now, alternate)
    row["reason"] = "Indoor | Full starters"
    with patch.object(model, "REPORT", tmp_path / "README.md"):
        model.report([row], now, [])
        assert "Full starters" not in model.REPORT.read_text()
        assert json.loads((tmp_path / "daily_slate.json").read_text())[0]["reason"] == "Indoor | No official report"
