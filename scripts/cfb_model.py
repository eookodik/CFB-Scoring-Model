#!/usr/bin/env python3
"""Collect a pregame-only college football totals paper portfolio."""

import csv
import json
import logging
import math
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import pytz

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "data" / "daily_market_log.csv"
ROSTER = ROOT / "data" / "roster_adjustments.csv"
MANUAL_SLATE = ROOT / "data" / "manual_slate.csv"
REPORT = ROOT / "results" / "README.md"
ET = pytz.timezone("America/New_York")
COLUMNS = [
    "game_id", "year", "kickoff", "home_team", "away_team", "open_total",
    "current_total", "close_total", "bookmaker", "spread", "raw_total", "projection", "edge",
    "buydown_total", "buydown_edge", "alternate_available", "roster_adjustment", "style_adjustment", "chunk_adjustment",
    "flags", "reason_tags", "tier", "home_score", "away_score", "result", "buydown_result",
    "reason", "odds", "updated_at",
]
BLOCKING = {"QB_OUT", "ANTI_STEAM", "BLOWOUT", "GAME_LOCK",
            "BLOCKED_GRINDER", "BLOCKED_UNPROVEN_QB", "BLOCKED_LOW_CEILING_QB",
            "BLOCKED_RUN_CLOCK", "BLOCKED_TWO_SIDED"}
DB_POSITIONS = {"DB", "CB", "S", "FS", "SS", "SAF", "NB", "NICKEL"}
MIN_STARTS, MIN_ATTEMPTS, MIN_TD_INT = 6, 120, 1.20
TURNOVER_PLAYS = ("interception", "fumble recovery (opponent)")
ACTIVE = {"OUT", "OPT_OUT", "TRANSFER", "PORTAL", "INJURY", "DOUBTFUL", "COACH_OUT", "QUESTIONABLE"}
PASS_PLAYS = {"Pass Reception", "Pass Incompletion", "Pass Interception", "Passing Touchdown", "Sack"}
RUSH_PLAYS = {"Rush", "Rushing Touchdown"}
ESPN_SITE = "https://site.api.espn.com/apis/site/v2/sports/football/college-football"
ESPN_CORE = "https://sports.core.api.espn.com/v2/sports/football/leagues/college-football"


def season_year(now):
    local = now.astimezone(ET)
    return local.year if local.month >= 8 else local.year - 1


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def number(value, default=None):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def key(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def fetch(url, params, headers=None):
    response = requests.get(url, params=params, headers=headers, timeout=30)
    if response.status_code != 200:
        raise requests.HTTPError(response=response)
    return response.json()


def failure_reason(exc):
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def cfbd(path, api_key, **params):
    return fetch("https://api.collegefootballdata.com" + path, params,
                 {"Authorization": "Bearer " + api_key, "Accept": "application/json"})


def odds(path, api_key, **params):
    return fetch("https://api.the-odds-api.com/v4/sports/americanfootball_ncaaf" + path,
                 {"apiKey": api_key, **params, "bookmakers": "fanduel,draftkings"})


def read_log():
    if not LOG.exists():
        return {}
    with LOG.open(newline="", encoding="utf-8") as file:
        return {row["game_id"]: row for row in csv.DictReader(file)}


def save_log(rows):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(sorted(rows.values(), key=lambda row: row["kickoff"]))


def read_roster(year):
    if not ROSTER.exists():
        return []
    with ROSTER.open(newline="", encoding="utf-8-sig") as file:
        return [row for row in csv.DictReader(file)
                if row.get("year") == str(year) and row.get("status", "").upper() in ACTIVE
                and (row.get("status", "").upper() != "QUESTIONABLE"
                     or row.get("position", "").strip().upper() == "QB")]


def read_manual_slate(notices):
    if not MANUAL_SLATE.exists():
        return []
    events = []
    with MANUAL_SLATE.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        required = {"commence_time_et", "away_team", "home_team", "open_total", "close_total", "spread"}
        if not required.issubset(reader.fieldnames or []):
            notices.append("Manual slate has missing columns; no manual games processed.")
            return []
        for line, row in enumerate(reader, 2):
            try:
                start = datetime.fromisoformat(row["commence_time_et"].strip().replace("Z", "+00:00"))
                if start.tzinfo is None:
                    start = ET.localize(start, is_dst=None)
                home, away = row["home_team"].strip(), row["away_team"].strip()
                opening = number(row["open_total"])
                closing = number(row["close_total"]) if row["close_total"].strip() else opening
                spread = number(row["spread"]) if row["spread"].strip() else None
                if not home or not away or opening is None or closing is None or (
                        row["spread"].strip() and spread is None):
                    raise ValueError("invalid fields")
            except (ValueError, AttributeError, pytz.InvalidTimeError):
                notices.append(f"Manual slate line {line} has invalid fields or kickoff time; skipped.")
                continue
            markets = [{"key": "totals", "outcomes": [{"name": "Over", "point": closing},
                                                       {"name": "Under", "point": closing}]}]
            if spread is not None:
                markets.append({"key": "spreads", "outcomes": [{"name": home, "point": spread}]})
            events.append({"home_team": home, "away_team": away, "commence_time": start.isoformat(),
                           "manual_open_total": opening, "bookmakers": [{"key": "manual", "markets": markets}],
                           "manual_line": line})
    return events


def replacement_ratio(row):
    ratio = number(row.get("repl_td_int_ratio"))
    if ratio is None:
        tds, ints = number(row.get("repl_tds")), number(row.get("repl_ints"))
        if tds is not None and ints is not None:
            ratio = math.inf if ints == 0 and tds > 0 else (tds / ints if ints else None)
    return ratio


def replacement_qb_verified(row):
    """A replacement is a starter only with true starts, volume and a clean TD/INT ratio."""
    starts = number(row.get("repl_games_started"))
    attempts = number(row.get("repl_pass_attempts"))
    ratio = replacement_ratio(row)
    return (starts is not None and starts >= MIN_STARTS and attempts is not None
            and attempts >= MIN_ATTEMPTS and ratio is not None and ratio >= MIN_TD_INT)


def replacement_qb_tier(row):
    if replacement_qb_verified(row):
        return "VERIFIED_STARTER"
    starts = number(row.get("repl_games_started"))
    if starts is None or starts >= 6:
        return "UNKNOWN_QB"
    stars = number(row.get("repl_stars"))
    rank = number(row.get("repl_recruit_rank"))
    ypa = number(row.get("repl_ypa"))
    completion = number(row.get("repl_completion_pct"))
    ratio = replacement_ratio(row)
    attempts = number(row.get("repl_pass_attempts"))
    intact = number(row.get("skill_ol_intact_pct"))
    pedigree = (stars is not None and stars >= 5) or (rank is not None and 0 < rank <= 100)
    efficiency = (ypa is not None and ypa >= 7.8 and completion is not None and completion >= 62
                  and ratio is not None and ratio >= 1.5 and attempts is not None and attempts >= 25)
    if (pedigree or efficiency) and intact is not None and intact >= 75:
        return "HIGH_UPSIDE_BACKUP"
    if not pedigree and ((ypa is not None and ypa < 6.2) or (ratio is not None and ratio < 1)):
        return "BLOCKED_LOW_CEILING_QB"
    return "UNKNOWN_QB"


def replacement_adjustment(row):
    qb_tier = replacement_qb_tier(row)
    if qb_tier == "VERIFIED_STARTER":
        return 0.0
    if qb_tier == "HIGH_UPSIDE_BACKUP":
        starter_ypg = number(row.get("starter_pass_ypg"))
        if starter_ypg is None:
            return -3.0
        return -3.0 if starter_ypg >= 275 else -1.5
    return number(row.get("point_adj"), 0)


def roster_effect(teams, entries, confirmed_qbs=None):
    adjustment, flags = 0.0, set()
    confirmed_qbs = confirmed_qbs or set()
    selected = {key(team) for team in teams}
    for row in entries:
        team = key(row.get("team", ""))
        if team not in selected:
            continue
        position = row.get("position", "").strip().upper()
        questionable = row.get("status", "").strip().upper() == "QUESTIONABLE"
        if questionable and position == "QB" and (team, key(row.get("player", ""))) in confirmed_qbs:
            continue
        if questionable and position == "QB":
            flags.add("QB_QUESTIONABLE")
            missed = number(row.get("games_missed_prior"), 0)
            adjustment += number(row.get("point_adj"), 0) * (0 if missed >= 3 else 1)
            continue
        if position in {"COACH", "OC", "HC"} or row.get("status", "").upper() == "COACH_OUT":
            flags.add("COACH_OUT")
            adjustment += number(row.get("point_adj"), -1.5)
        else:
            flags.add("STARTER_OUT")
            if position == "QB":
                starting = (row.get("starting_qb") or "").strip().lower()
                if starting not in {"", "yes", "no"}:
                    raise ValueError(f"Invalid starting_qb value for {row.get('player', 'QB')}: {starting}")
                if starting != "no":
                    qb_tier = replacement_qb_tier(row)
                    flags.add({"VERIFIED_STARTER": "QB_REPLACEMENT_VERIFIED",
                               "HIGH_UPSIDE_BACKUP": "HIGH_UPSIDE_BACKUP"}.get(qb_tier, "QB_OUT"))
            points = (replacement_adjustment(row) if position == "QB" and starting != "no"
                      else number(row.get("point_adj"), 0))
            missed = number(row.get("games_missed_prior"), 0)
            high_upside = position == "QB" and starting != "no" and qb_tier == "HIGH_UPSIDE_BACKUP"
            adjustment += points * (0 if missed >= 3 and not high_upside else 1)
    return max(-12.0, min(6.0, adjustment)), flags


def stat_value(obj, *path):
    for part in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return number(obj)


def game_metric(team):
    """Translate CFBD per-game advanced metrics into a points-scale index."""
    offense = team.get("offense") or {}
    defense = team.get("defense") or {}
    off_ppa = stat_value(offense, "ppa")
    def_ppa = stat_value(defense, "ppa")
    if off_ppa is None or def_ppa is None:
        return None
    off_success = stat_value(offense, "successRate")
    def_success = stat_value(defense, "successRate")
    off_explosive = stat_value(offense, "explosiveness")
    def_explosive = stat_value(defense, "explosiveness")
    plays = number(offense.get("plays"))
    value = 28 + 12 * (off_ppa + def_ppa)
    if off_success is not None and def_success is not None:
        value += 10 * (off_success + def_success - 0.8)
    if off_explosive is not None and def_explosive is not None:
        value += 2 * (off_explosive + def_explosive - 2.4)
    if plays is not None:
        value += 0.08 * (plays - 70)
    return value


def team_models(games, advanced, sp, returning):
    """Use only completed game observations; adjust each metric for its opponent."""
    completed = {str(g["id"]): g for g in games if g.get("completed")}
    played = defaultdict(int)
    for game in completed.values():
        for side in ("home_team", "away_team"):
            if game.get(side):
                played[key(game[side])] += 1
    observations = defaultdict(list)
    for team in advanced:
        game = completed.get(str(team.get("gameId")))
        metric = game_metric(team)
        if not game or metric is None:
            continue
        name = team.get("team")
        opponent = team.get("opponent")
        if not name or not opponent:
            continue
        observations[key(name)].append((game.get("start_date", ""), metric, key(opponent)))
    raw_means = {team: sum(item[1] for item in values) / len(values)
                 for team, values in observations.items()}
    priors = {}
    production = {key(r.get("team", "")): r for r in returning}
    for row in sp:
        team = key(row.get("team", ""))
        off = stat_value(row, "offense", "rating")
        defense = stat_value(row, "defense", "rating")
        if off is None or defense is None:
            continue
        prod = production.get(team, {})
        offense_pct = number(prod.get("percentPPA"))
        priors[team] = 28 + 0.25 * (off + defense) + (
            3 * (offense_pct - 0.5) if offense_pct is not None else 0)
    models = {}
    for team in set(observations) | set(priors):
        values = sorted(observations.get(team, []))
        adjusted = [metric - 0.25 * (raw_means.get(opponent, 28) - 28)
                    for _, metric, opponent in values]
        current = sum(adjusted) / len(adjusted) if adjusted else None
        prior = priors.get(team)
        if played[team] < 4:
            if prior is not None and current is not None:
                models[team] = 0.5 * prior + 0.5 * current
            elif prior is not None:
                models[team] = prior
            # A missing preseason prior must not silently become a full-strength model.
        elif len(adjusted) >= 4:
            models[team] = 0.65 * current + 0.35 * sum(adjusted[-4:]) / 4
    return models


def recent_games(game, history, team, now):
    cutoff = min(now, timestamp(game["start_date"]))
    candidates = [item for item in history if item.get("completed") and item.get("start_date")
                  and timestamp(item["start_date"]) <= cutoff - timedelta(hours=6)
                  and key(team) in {key(item.get("home_team", "")), key(item.get("away_team", ""))}]
    unique = {str(item["id"]): item for item in candidates}
    return sorted(unique.values(), key=lambda item: timestamp(item["start_date"]), reverse=True)[:5]


def recent_style(team, games, plays):
    """Aggregate scrimmage plays and red-zone drives across the selected games."""
    offense, defense = [], []
    for game in games:
        game_plays = plays.get(str(game["id"]), [])
        own = [play for play in game_plays if key(play.get("offense", "")) == key(team)]
        allowed = [play for play in game_plays if key(play.get("defense", "")) == key(team)]
        if not own or not allowed:
            return None
        offense.extend(own)
        defense.extend(allowed)
    if len(games) != 5:
        return None
    scrimmage = [p for p in offense if p.get("playType") in PASS_PLAYS | RUSH_PLAYS
                 and number(p.get("yardsGained")) is not None]
    passes = [p for p in defense if p.get("playType") in PASS_PLAYS
              and number(p.get("yardsGained")) is not None]
    drives = defaultdict(list)
    for play in offense:
        if play.get("driveId") is not None:
            drives[(str(play.get("gameId")), str(play["driveId"]))].append(play)
    red_zone = [drive for drive in drives.values()
                if any(number(p.get("yardsToGoal")) is not None and
                       1 <= number(p.get("yardsToGoal")) <= 20 and
                       not p.get("playType", "").startswith(("Extra Point", "Two Point"))
                       for p in drive)]
    if not scrimmage or not passes or not red_zone:
        return None
    touchdowns = sum(any(p.get("playType") in {"Passing Touchdown", "Rushing Touchdown"}
                         and p.get("scoring") is True for p in drive) for drive in red_zone)
    return {
        "explosive": sum(number(p["yardsGained"]) >= 20 for p in scrimmage) / len(scrimmage),
        "red_zone": touchdowns / len(red_zone),
        "pass_allowed": sum(number(p["yardsGained"]) >= 20 for p in passes) / len(passes),
    }


def style_adjustment(home, away):
    if home is None or away is None:
        return None
    def matchup(offense, defense):
        # Heuristic centered at 10% explosives, 60% red-zone TDs and 10% pass explosives allowed.
        score = ((offense["explosive"] - .10) / .05 +
                 (offense["red_zone"] - .60) / .20 +
                 (defense["pass_allowed"] - .10) / .05) / 3
        return 1.25 * max(-1, min(1, score))
    return matchup(home, away) + matchup(away, home)


def _points(game, side):
    return number(game.get(f"{side}_points", game.get(f"{side}Points")))


def _allowed(team, game):
    home = key(game.get("home_team") or game.get("homeTeam") or "") == key(team)
    return _points(game, "away" if home else "home")


def _mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def scoring_defense_ranks(history, season):
    allowed = defaultdict(list)
    for game in history:
        if game.get("season") != season or not game.get("completed"):
            continue
        for side, other in (("home_team", "away_team"), ("away_team", "home_team")):
            team = game.get(side) or game.get(side.replace("_t", "T"))
            if team:
                allowed[key(team)].append(_allowed(team, game))
    averages = {t: _mean(v) for t, v in allowed.items() if _mean(v) is not None}
    return {t: i + 1 for i, t in enumerate(sorted(averages, key=averages.get))}


def recent_profile(team, games, plays, history, advanced=(), ranks=None):
    """Tolerant per-team scripting metrics; any unavailable metric stays None."""
    offense, defense, used = [], [], []
    for game in games:
        game_plays = plays.get(str(game["id"]), [])
        own = [p for p in game_plays if key(p.get("offense", "")) == key(team)]
        allowed = [p for p in game_plays if key(p.get("defense", "")) == key(team)]
        if own and allowed:
            offense.extend(own)
            defense.extend(allowed)
            used.append(game)
    profile = {"ppg_allowed_season": None, "ppg_allowed_l5": _mean([_allowed(team, g) for g in games]),
               "takeaways_pg": None, "plays_pg": None, "explosive": None, "ypa": None,
               "ypa_allowed_l4": None, "success": None, "def_rank": (ranks or {}).get(key(team))}
    season = games[0].get("season") if games else None
    season_games = [g for g in history if g.get("season") == season and g.get("completed")
                    and key(team) in {key(g.get("home_team") or ""), key(g.get("away_team") or "")}]
    profile["ppg_allowed_season"] = _mean([_allowed(team, g) for g in season_games])
    ids = {str(g["id"]) for g in games}
    profile["success"] = _mean([number(a.get("offense", {}).get("successRate")) for a in advanced
                                if key(a.get("team", "")) == key(team) and str(a.get("gameId")) in ids])
    if used:
        scrimmage = [p for p in offense if p.get("playType") in PASS_PLAYS | RUSH_PLAYS
                     and number(p.get("yardsGained")) is not None]
        profile["plays_pg"] = len(scrimmage) / len(used) if scrimmage else None
        if scrimmage:
            big = sum(number(p["yardsGained"]) >= (20 if p["playType"] in PASS_PLAYS else 10)
                      for p in scrimmage)
            profile["explosive"] = big / len(scrimmage)
        attempts = [p for p in offense if p.get("playType") in PASS_PLAYS - {"Sack"}
                    and number(p.get("yardsGained")) is not None]
        if attempts:
            profile["ypa"] = sum(number(p["yardsGained"]) for p in attempts) / len(attempts)
        recent_ids = {str(g["id"]) for g in used[:4]}
        allowed_passes = [p for p in defense if str(p.get("gameId")) in recent_ids
                          and p.get("playType") in PASS_PLAYS - {"Sack"}
                          and number(p.get("yardsGained")) is not None]
        if allowed_passes and len(used) >= 4:
            profile["ypa_allowed_l4"] = (sum(number(p["yardsGained"]) for p in allowed_passes)
                                         / len(allowed_passes))
        profile["takeaways_pg"] = sum(
            any(t in str(p.get("playType", "")).lower() for t in TURNOVER_PLAYS)
            for p in defense) / len(used)
    return profile


def missing_dbs(team, entries):
    return sum(key(row.get("team", "")) == key(team)
               and row.get("position", "").strip().upper() in DB_POSITIONS
               and str(row.get("starting_db", "")).strip().lower() != "no"
               for row in entries)


def chunk_boost(offense, defense, dbs_out, qb_ok, spread):
    """Explosive offense vs depleted secondary: +2.5 to +4.0 points, else 0."""
    if not qb_ok or spread is None or abs(spread) >= 17.5:
        return 0.0
    explosive = (offense.get("explosive") or 0) >= .145
    passing = (offense.get("ypa") or 0) >= 8.2
    thin = dbs_out >= 2
    leaky = (defense.get("ypa_allowed_l4") or 0) >= 8.0
    if not ((explosive or passing) and thin):
        return 0.0
    signals = explosive + passing + thin + leaky
    return min(4.0, 2.5 + 0.75 * (signals - 2))


def grinder_tag(home, away, spread, unproven):
    """Return a reason tag when a slow-game script blocks Overs, else None."""
    def slow_defense(p):
        values = [p.get("ppg_allowed_season"), p.get("ppg_allowed_l5")]
        return any(v is not None and v <= 22.5 for v in values)
    if slow_defense(home) and slow_defense(away):
        return "[BLOCKED: Slow Grinder both defenses <=22.5 PPG]"
    takeaways = [home.get("takeaways_pg"), away.get("takeaways_pg")]
    if all(v is not None and v <= 0.75 for v in takeaways):
        return "[BLOCKED: Slow Grinder <=0.75 turnovers/game]"
    plays = [home.get("plays_pg"), away.get("plays_pg")]
    rates = [home.get("explosive"), away.get("explosive")]
    if None not in plays + rates:
        pace = sum(plays) / 60
        if pace < 2.20 and sum(rates) / 2 < 0.11:
            return f"[BLOCKED: Slow Grinder <2.20 plays/min ({pace:.2f}) and <11.0% explosive]"
    return run_clock_tag(home, away, spread, unproven)


def run_clock_tag(home, away, spread, unproven):
    if spread is not None and abs(spread) >= 14:
        underdog, key_name = (away, "away") if spread < 0 else (home, "home")
        success = underdog.get("success")
        if (success is not None and success < 0.38) or key_name in unproven:
            return "[BLOCKED: Slow Grinder heavy-favorite run-out-the-clock script]"
    return None


def matchup_filters(game, spread, projection, profiles, roster, confirmed_qbs):
    """Return (chunk adjustment, flags, reason tags) for script, QB and two-sided scoring checks."""
    home_t, away_t = game["home_team"], game["away_team"]
    home, away = profiles.get("home") or {}, profiles.get("away") or {}
    unproven = {side for side, team in (("home", home_t), ("away", away_t))
                if "QB_OUT" in roster_effect([team], roster, confirmed_qbs)[1]}
    dbs = {"home": missing_dbs(home_t, roster), "away": missing_dbs(away_t, roster)}
    boosts = {"home": chunk_boost(home, away, dbs["away"], "home" not in unproven, spread),
              "away": chunk_boost(away, home, dbs["home"], "away" not in unproven, spread)}
    boost = min(4.0, sum(boosts.values()))
    flags, tags = set(), []
    if boost:
        flags.add("CHUNK_BOOST")
        names = [n for n, b in (("Explosive Pass", boosts["home"]), ("Explosive Pass", boosts["away"])) if b]
        tags.append(f"[BOOST: {names[0]} vs Depleted Secondary +{boost:.1f}]")
    adjusted = projection + boost
    margin = -spread if spread is not None else 0.0
    points = {"home": (adjusted + margin) / 2, "away": (adjusted - margin) / 2}
    blocks = []
    tag = grinder_tag(home, away, None, unproven)
    if tag:
        blocks.append(("BLOCKED_GRINDER", tag))
    tag = run_clock_tag(home, away, spread, unproven)
    if tag:
        blocks.append(("BLOCKED_RUN_CLOCK", tag))
    for side in unproven:
        other = "away" if side == "home" else "home"
        if boosts[other] == 0:
            blocks.append(("BLOCKED_LOW_CEILING_QB", "[BLOCKED: Backup QB profile unverified or low ceiling]"))
            break
    low = min(points.values())
    if low < 17.5 and not (boost and low >= 14.0):
        blocks.append(("BLOCKED_TWO_SIDED", f"[BLOCKED: Two-Sided Floor {low:.1f} <17.5 team points]"))
    return boost, flags, tags, blocks, bool(unproven)


def collect_style(model_games, history, api_key, now, notices, profiles=None, advanced=()):
    selections = {}
    requests_by_week = set()
    for game in model_games:
        for team in (game["home_team"], game["away_team"]):
            recent = recent_games(game, history, team, now)
            selections[(str(game["id"]), key(team))] = recent
            for previous in recent:
                if previous.get("week") is not None and previous.get("seasonType") in {"regular", "postseason"}:
                    requests_by_week.add((previous["season"], previous["week"], previous["seasonType"]))
    plays = defaultdict(dict)
    for season, week, kind in sorted(requests_by_week):
        for play in optional_cfbd("/plays", api_key, notices, year=season, week=week,
                                  seasonType=kind, classification="fbs"):
            if play.get("gameId") is not None and play.get("id") is not None:
                plays[str(play["gameId"])][str(play["id"])] = play
    games_plays = {game_id: list(items.values()) for game_id, items in plays.items()}
    result = {}
    for game in model_games:
        game_id = str(game["id"])
        metrics = [recent_style(team, selections[(game_id, key(team))], games_plays)
                   for team in (game["home_team"], game["away_team"])]
        result[game_id] = style_adjustment(*metrics)
        if profiles is not None:
            try:
                ranks = scoring_defense_ranks(history, game.get("season"))
                for side in ("home_team", "away_team"):
                    profiles[(game_id, side)] = recent_profile(
                        game[side], selections[(game_id, key(game[side]))], games_plays, history,
                        advanced, ranks)
            except Exception as exc:  # live picks must never depend on this enrichment
                logging.warning("Matchup profile unavailable for %s: %s", game_id, type(exc).__name__)
        if result[game_id] is None:
            notices.append(f"Recent style adjustment unavailable for {game['away_team']} at "
                           f"{game['home_team']}: incomplete play-by-play.")
    return result


def confirmed_starting_qbs(game, roster, now, notices):
    candidates = [row for row in roster if row.get("status", "").strip().upper() == "QUESTIONABLE"
                  and row.get("position", "").strip().upper() == "QB"
                  and (row.get("starting_qb") or "").strip().lower() != "no"
                  and key(row.get("team", "")) in {key(game["home_team"]), key(game["away_team"])}]
    if not candidates or now >= timestamp(game["start_date"]):
        return set()
    label = f"{game['away_team']} at {game['home_team']}"
    try:
        date = timestamp(game["start_date"]).astimezone(ET).strftime("%Y%m%d")
        scoreboard = fetch(ESPN_SITE + "/scoreboard", {"dates": date, "groups": 80, "limit": 1000})
        matches = []
        for event in scoreboard.get("events", []):
            for competition in event.get("competitions", []):
                competitors = competition.get("competitors", [])
                by_side = {c.get("homeAway"): c for c in competitors}
                if (set(by_side) == {"home", "away"} and
                        all(key(game[f"{side}_team"]) in {
                            key(by_side[side].get("team", {}).get(field, ""))
                            for field in ("location", "displayName", "shortDisplayName")}
                            for side in ("home", "away")) and
                        abs((timestamp(event["date"]) - timestamp(game["start_date"])).total_seconds()) < 43200 and
                        competition.get("status", {}).get("type", {}).get("state") == "pre"):
                    matches.append((event, competition, by_side))
        if len(matches) != 1:
            raise ValueError("no unique pregame ESPN match")
        event, competition, sides = matches[0]
        confirmed = set()
        for row in candidates:
            side = "home" if key(row["team"]) == key(game["home_team"]) else "away"
            team_id = sides[side]["team"]["id"]
            url = (f"{ESPN_CORE}/events/{event['id']}/competitions/{competition['id']}"
                   f"/competitors/{team_id}/roster")
            data = fetch(url, {})
            for entry in data.get("entries", []):
                if (entry.get("active") is not True or entry.get("starter") is not True
                        or entry.get("didNotPlay") is True or entry.get("valid") is False):
                    continue
                player_id = entry.get("playerId")
                if player_id is None:
                    continue
                player = fetch(f"{ESPN_CORE}/athletes/{player_id}", {})
                if key(player.get("fullName", "")) == key(row.get("player", "")):
                    confirmed.add((key(row["team"]), key(row["player"])))
        if datetime.now(timezone.utc) >= timestamp(game["start_date"]):
            raise ValueError("verification finished after kickoff")
        if len(confirmed) < len(candidates):
            notices.append(f"Starting QB status not confirmed for {label}; questionable adjustment retained.")
        return confirmed
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        reason = failure_reason(exc)
        logging.warning("ESPN QB verification unavailable for %s: %s", label, reason)
        notices.append(f"ESPN QB verification unavailable for {label} ({reason}); questionable adjustment retained.")
        return set()


def collect_espn_event_injuries(games, rosters, notices):
    """Merge ESPN's structured injury lists without inferring starter status."""
    scoreboards = {}
    for game in games:
        if game.get("completed"):
            continue
        label = f"{game['away_team']} at {game['home_team']}"
        date = timestamp(game["start_date"]).astimezone(ET).strftime("%Y%m%d")
        try:
            if date not in scoreboards:
                scoreboards[date] = fetch(ESPN_SITE + "/scoreboard", {"dates": date, "groups": 80, "limit": 1000})
            events = []
            for event in scoreboards[date].get("events", []):
                for competition in event.get("competitions", []):
                    sides = {c.get("homeAway"): c.get("team", {}) for c in competition.get("competitors", [])}
                    if (set(sides) == {"home", "away"} and all(
                            key(game[f"{side}_team"]) in {key(sides[side].get(field, "")) for field in
                                                          ("location", "displayName", "shortDisplayName")}
                            for side in sides) and
                            abs((timestamp(event["date"]) - timestamp(game["start_date"])).total_seconds()) < 43200):
                        events.append((event, sides))
            if len(events) != 1:
                raise ValueError("no unique event")
            event, sides = events[0]
            summary = fetch(ESPN_SITE + "/summary", {"event": event["id"]})
            groups = summary.get("injuries")
            if not isinstance(groups, list):
                raise ValueError("injuries array unavailable")
            roster = rosters.setdefault(game["season"], [])
            for group in groups:
                team_info = group.get("team") or {}
                matched = [side for side, team in sides.items() if (
                    team_info.get("id") is not None and str(team_info["id"]) == str(team.get("id"))) or (
                    team_info.get("abbreviation") and key(team_info["abbreviation"]) ==
                    key(team.get("abbreviation", "")))]
                if len(matched) != 1 or not isinstance(group.get("injuries"), list):
                    raise ValueError("invalid injury team or entries")
                team = game[f"{matched[0]}_team"]
                for injury in group["injuries"]:
                    athlete = injury.get("athlete") or {}
                    name = athlete.get("displayName")
                    position = athlete.get("position") or injury.get("position") or {}
                    position = position.get("abbreviation", "") if isinstance(position, dict) else position
                    status = str(injury.get("status", "")).upper().replace(" ", "_").replace("-", "_")
                    if status not in {"OUT", "OPT_OUT", "OPTED_OUT", "TRANSFER", "TRANSFERRED"} or not name:
                        continue
                    existing = next((r for r in roster if key(r.get("team", "")) == key(team) and
                                     key(r.get("player", "")) == key(name)), None)
                    if existing:
                        existing["status"] = status
                    elif injury.get("starter") is True or athlete.get("starter") is True:
                        roster.append({"team": team, "player": name, "position": position, "status": status,
                                       "point_adj": "-6" if position == "QB" else "0"})
                    else:
                        notices.append(f"ESPN reports {team} {name} {status.lower().replace('_', ' ')}; "
                                       "starter status unverified.")
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            logging.warning("ESPN injuries unavailable for %s: %s", label, failure_reason(exc))
            notices.append(f"ESPN injuries unavailable for {label} ({failure_reason(exc)}).")


def depth_chart_starters(payload):
    """Extract explicitly ranked starters from ESPN depth-chart position groups."""
    starters = set()
    charts = payload.get("depthcharts", [])
    for chart in charts if isinstance(charts, list) else []:
        for position in chart.get("positions", []):
            for entry in position.get("athletes", []):
                if number(entry.get("rank", entry.get("order"))) != 1 and entry.get("starter") is not True:
                    continue
                athlete = entry.get("athlete") or {}
                athlete_id = athlete.get("id")
                if athlete_id is None and athlete.get("$ref"):
                    athlete_id = athlete["$ref"].split("?")[0].rstrip("/").split("/")[-1]
                if athlete_id is not None:
                    starters.add(str(athlete_id))
    return starters


def collect_espn_injuries(games, rosters, notices):
    """Join ESPN league injury reports to scoreboard teams, rosters and starters."""
    if not games:
        return
    try:
        payload = fetch(ESPN_SITE + "/injuries", {})
        groups = payload["injuries"]
        if not isinstance(groups, list):
            raise ValueError("invalid injury groups")
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        notices.append(f"ESPN league injuries unavailable ({failure_reason(exc)}); trying event summaries.")
        collect_espn_event_injuries(games, rosters, notices)
        return
    by_id = {str(group.get("id")): group for group in groups if group.get("id") is not None}
    scoreboards, team_data = {}, {}
    for game in games:
        if game.get("completed"):
            continue
        label = f"{game['away_team']} at {game['home_team']}"
        try:
            day = timestamp(game["start_date"]).astimezone(ET).strftime("%Y%m%d")
            if day not in scoreboards:
                scoreboards[day] = fetch(ESPN_SITE + "/scoreboard", {"dates": day, "groups": 80, "limit": 1000})
            matches = []
            for event in scoreboards[day].get("events", []):
                for competition in event.get("competitions", []):
                    sides = {c.get("homeAway"): c.get("team", {}) for c in competition.get("competitors", [])}
                    if (set(sides) == {"home", "away"} and all(
                            key(game[f"{side}_team"]) in {key(sides[side].get(field, "")) for field in
                                                          ("location", "displayName", "shortDisplayName")}
                            for side in sides) and
                            abs((timestamp(event["date"]) - timestamp(game["start_date"])).total_seconds()) < 43200):
                        matches.append(sides)
            if len(matches) != 1:
                raise ValueError("no unique event")
            for side, team in matches[0].items():
                team_id = str(team["id"])
                group = by_id.get(team_id)
                if not group:
                    continue
                injuries = group.get("injuries")
                if not isinstance(injuries, list):
                    raise ValueError("invalid injury list")
                if team_id not in team_data:
                    roster = fetch(f"{ESPN_SITE}/teams/{team_id}/roster", {})
                    chart = fetch(f"{ESPN_SITE}/teams/{team_id}/depthcharts", {})
                    athletes = {}
                    for section in roster.get("athletes", []):
                        for athlete in section.get("items", []):
                            athletes[key(athlete.get("displayName", ""))] = athlete
                    team_data[team_id] = (athletes, depth_chart_starters(chart))
                athletes, starters = team_data[team_id]
                roster = rosters.setdefault(game["season"], [])
                for injury in injuries:
                    athlete = injury.get("athlete") or {}
                    name = athlete.get("displayName", "")
                    status = str(injury.get("status", "")).upper().replace(" ", "_").replace("-", "_")
                    if not name or status not in {"OUT", "OPT_OUT", "OPTED_OUT", "TRANSFER", "TRANSFERRED"}:
                        continue
                    if injury.get("date") and season_year(timestamp(injury["date"])) != game["season"]:
                        notices.append(f"ESPN injury report for {name} is outside this season; not applied.")
                        continue
                    team_name = game[f"{side}_team"]
                    existing = next((r for r in roster if key(r.get("team", "")) == key(team_name)
                                     and key(r.get("player", "")) == key(name)), None)
                    if existing:
                        existing["status"] = status
                        continue
                    profile = athletes.get(key(name), {})
                    if str(profile.get("id", "")) not in starters:
                        notices.append(f"ESPN reports {team_name} {name} {status.lower().replace('_', ' ')}; "
                                       "starter status unverified.")
                        continue
                    position = profile.get("position") or athlete.get("position") or {}
                    position = position.get("abbreviation", "") if isinstance(position, dict) else position
                    roster.append({"team": team_name, "player": name, "position": position, "status": status,
                                   "point_adj": "-6" if position == "QB" else "0"})
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            notices.append(f"ESPN injuries unavailable for {label} ({failure_reason(exc)}).")


def market(event, preferred=""):
    """Choose one bookmaker's paired over/under total and its spread."""
    for book in event.get("bookmakers", []):
        if preferred and book.get("key") != preferred:
            continue
        markets = {m["key"]: m for m in book.get("markets", [])}
        totals = markets.get("totals", {}).get("outcomes", [])
        overs = [number(x.get("point")) for x in totals if x.get("name") == "Over"]
        unders = [number(x.get("point")) for x in totals if x.get("name") == "Under"]
        common = [x for x in overs if x is not None and x in unders]
        if not common:
            continue
        spreads = markets.get("spreads", {}).get("outcomes", [])
        spread = next((number(x.get("point")) for x in spreads
                       if x.get("name") == event.get("home_team")), None)
        return common[0], spread, book.get("key", "")
    return None, None, ""


def alternate_available(event, book, target):
    for bookmaker in event.get("bookmakers", []):
        if bookmaker.get("key") != book:
            continue
        for item in bookmaker.get("markets", []):
            if item.get("key") == "alternate_totals":
                return any(x.get("name") == "Over" and number(x.get("point")) == target
                           for x in item.get("outcomes", []))
    return False


def over_price(event, book, total):
    for bookmaker in event.get("bookmakers", []):
        if bookmaker.get("key") == book:
            for item in bookmaker.get("markets", []):
                if item.get("key") == "totals":
                    for outcome in item.get("outcomes", []):
                        if outcome.get("name") == "Over" and number(outcome.get("point")) == total:
                            return outcome.get("price", "")
    return ""


def weather_adjustment(game):
    """Return the total-points weather adjustment for a known outdoor venue."""
    if game.get("roof_type") != "OUTDOOR":
        return 0.0
    wind = number(game.get("wind_speed"))
    rain = number(game.get("precipitation_probability"))
    temperature = number(game.get("temperature"))
    return (-0.35 * max(0, wind - 12) if wind is not None else 0.0) \
        - (1.5 if rain is not None and rain >= 50 else 0.0) \
        - (1.0 if temperature is not None and temperature < 30 else 0.0)


def game_reason(game, row, roster, confirmed_qbs):
    if game.get("roof_type") == "INDOOR":
        weather = "Indoor dome"
    elif all(number(game.get(field)) is not None for field in
             ("temperature", "wind_speed", "precipitation_probability")):
        venue = game.get("venue_name") or "Outdoor venue"
        rain = game["precipitation_probability"]
        weather = (f"{venue} outdoor: {game['temperature']:.0f}°F, {game['wind_speed']:.0f} mph wind, "
                   f"{rain:.0f}% precipitation chance")
    else:
        weather = "Weather unavailable"
    qb_rows = [entry for entry in roster
               if key(entry.get("team", "")) in {key(game["home_team"]), key(game["away_team"])}
               and entry.get("position", "").strip().upper() == "QB"
               and (entry.get("starting_qb") or "").strip().lower() != "no"
               and (key(entry.get("team", "")), key(entry.get("player", ""))) not in (confirmed_qbs or set())]
    if qb_rows:
        qb = "; ".join(
            f"{r.get('team', 'Team')} QB questionable (status unconfirmed)"
            if r.get("status", "").upper() == "QUESTIONABLE" else
            f"{r.get('team', 'Team')} QB {r.get('status', 'out').lower().replace('_', ' ')}: "
            f"{replacement_qb_tier(r).lower().replace('_', ' ')} ({replacement_adjustment(r):+.1f} pt adj)"
            for r in qb_rows)
    else:
        qb = "No starting QB absence recorded (feed may be incomplete)"
    flags = set(row.get("flags", "").split("|"))
    reasons = {
        "BLOCKED_GRINDER": "slow-grinder matchup",
        "BLOCKED_RUN_CLOCK": "heavy-favorite run-clock matchup",
        "BLOCKED_LOW_CEILING_QB": "replacement QB profile unverified or low ceiling",
        "QB_OUT": "starting QB out, replacement unverified",
        "BLOCKED_TWO_SIDED": "low projected team scoring",
        "BLOWOUT": "large spread",
        "ANTI_STEAM": "total moved down",
    }
    if row["tier"] == "PASS":
        driver = next((text for flag, text in reasons.items() if flag in flags), "edge below play threshold")
        decision = f"Pass: {driver}"
    else:
        decision = f"Play: {float(row['edge']):+.1f} edge"
        if "CHUNK_BOOST" in flags:
            decision += ", explosive offense vs depleted secondary"
    if "WEATHER_PENALTY" in flags:
        decision += f", weather {weather_adjustment(game):+.1f} pts"
    return f"{weather}; {qb}; {decision}"


def match_event(game, events):
    def matches_team(team, odds_team):
        team, odds_team = key(team), key(odds_team)
        return bool(team) and (team == odds_team or odds_team.startswith(team))

    start = timestamp(game["start_date"])
    matches = [event for event in events
               if matches_team(game.get("home_team", ""), event.get("home_team", ""))
               and matches_team(game.get("away_team", ""), event.get("away_team", ""))
               and abs((timestamp(event["commence_time"]) - start).total_seconds()) < 43200]
    return matches[0] if len(matches) == 1 else None


def tier(edge, flags, alt_offered=False, buy_down_edge=None):
    if BLOCKING.intersection(flags):
        return "PASS"
    if edge >= 3.5 or (alt_offered and edge >= 0 and buy_down_edge is not None
                       and buy_down_edge >= 4.5):
        return "TOP PRIORITY"
    if edge >= 2.5 or (alt_offered and edge >= 0 and buy_down_edge is not None
                       and buy_down_edge >= 3.5):
        return "STRONG LEAN"
    return "LEAN" if edge >= 1.5 else "PASS"


def grade(total, home, away):
    total = number(total)
    if total is None or home is None or away is None:
        return ""
    score = home + away
    return "W" if score > total else "L" if score < total else "P"


def update_game(game, row, event, models, roster, now, alternate=None, style=None, confirmed_qbs=None,
                profiles=None):
    kickoff = timestamp(game["start_date"])
    # Existing lines and decisions are immutable once the original kickoff has passed.
    locked = row and (now >= kickoff or now >= timestamp(row["kickoff"])
                      or "GAME_LOCK" in row.get("flags", "").split("|"))
    if locked:
        row["flags"] = "|".join(sorted(set(filter(None, row["flags"].split("|"))) | {"GAME_LOCK"}))
        if not row.get("close_total"):
            row["close_total"] = row.get("current_total", "")
    elif event and (now < kickoff or (not row and "manual_open_total" in event)):
        total, spread, book = market(event, row.get("bookmaker", "") if row else "")
        home, away = key(game["home_team"]), key(game["away_team"])
        if total is not None and home in models and away in models:
            opening = number(row.get("open_total")) if row else None
            opening = event.get("manual_open_total", total) if opening is None else opening
            adjustment, flags = roster_effect([game["home_team"], game["away_team"]], roster, confirmed_qbs)
            if "manual_open_total" in event:
                flags.add("MANUAL")
                if now >= kickoff:
                    flags.add("RETROSPECTIVE")
            if opening - total >= 1.5:
                flags.add("ANTI_STEAM")
            if spread is not None and abs(spread) >= 21:
                flags.add("BLOWOUT")
            weather_penalty = weather_adjustment(game)
            if weather_penalty:
                flags.add("WEATHER_PENALTY")
            if game.get("weather_unavailable"):
                flags.add("WEATHER_UNAVAILABLE")
            raw = models[home] + models[away] + adjustment
            projection = (0.75 * opening + 0.25 * (raw - adjustment) + adjustment +
                          (style if style is not None else 0) + weather_penalty)
            boost, tags, blocks, extra_flags = 0.0, [], [], set()
            if profiles:
                try:
                    boost, extra_flags, tags, blocks, _ = matchup_filters(
                        game, spread, projection, profiles, roster, confirmed_qbs)
                except Exception as exc:  # script filters are advisory enrichment
                    logging.warning("Matchup filters unavailable for %s: %s", game["id"], type(exc).__name__)
                    boost, extra_flags, tags, blocks = 0.0, set(), [], []
            projection += boost
            edge = projection - total
            if edge > 0:
                flags.update(name for name, _ in blocks)
                tags.extend(text for _, text in blocks)
            else:
                tags = [t for t in tags if t.startswith("[BOOST")]
            flags.update(extra_flags)
            if "QB_OUT" in flags and boost and not any(n == "BLOCKED_LOW_CEILING_QB" for n, _ in blocks):
                gate_flags = flags - {"QB_OUT"}
            else:
                gate_flags = flags
            target = total - 3
            buy_down_edge = projection - target
            alt_offered = alternate is not None and alternate_available(alternate, book, target)
            selected_tier = tier(edge, gate_flags, alt_offered, buy_down_edge)
            if selected_tier != tier(edge, gate_flags):
                flags.add("BUY-DOWN")
            row = {
                "game_id": str(game["id"]), "year": str(game["season"]),
                "kickoff": row["kickoff"] if row and timestamp(row["kickoff"]) < kickoff else game["start_date"],
                "home_team": game["home_team"], "away_team": game["away_team"],
                "open_total": opening, "current_total": total, "close_total": "", "bookmaker": book,
                "spread": "" if spread is None else spread, "raw_total": round(raw, 2),
                "projection": round(projection, 2), "edge": round(edge, 2),
                "buydown_total": target, "buydown_edge": round(buy_down_edge, 2),
                "alternate_available": ("unknown" if alternate is None else
                                        "yes" if alt_offered else "no"),
                "roster_adjustment": adjustment, "style_adjustment": "" if style is None else round(style, 2),
                "chunk_adjustment": round(boost, 2) if boost else "",
                "flags": "|".join(sorted(flags)), "reason_tags": "; ".join(dict.fromkeys(tags)),
                "tier": selected_tier, "home_score": "", "away_score": "", "result": "",
                "buydown_result": "", "updated_at": now.isoformat(),
            }
            row["odds"] = over_price(event, book, total)
            row["reason"] = game_reason(game, row, roster, confirmed_qbs)
    if row and game.get("completed"):
        home_score, away_score = number(game.get("home_points")), number(game.get("away_points"))
        if home_score is not None and away_score is not None:
            row["home_score"], row["away_score"] = home_score, away_score
            row["result"] = grade(row.get("close_total") or row.get("current_total"), home_score, away_score)
            row["buydown_result"] = grade(row.get("buydown_total"), home_score, away_score)
    return row


def record(rows, result_field):
    results = [row.get(result_field) for row in rows
               if row.get("tier") in {"TOP PRIORITY", "STRONG LEAN", "LEAN"}
               and "RETROSPECTIVE" not in row.get("flags", "").split("|")]
    return f"{results.count('W')}-{results.count('L')}-{results.count('P')}"


def report(rows, now, notices):
    lines = ["# College football totals", "", f"Updated: {now.astimezone(ET):%Y-%m-%d %I:%M %p %Z}", "",
             "Paper record (W-L-P; non-PASS picks excluding retrospective entries): "
             f"main **{record(rows, 'result')}**; hypothetical buy-down **{record(rows, 'buydown_result')}**.", "",
             "Open / current are observed or manually supplied lines; they may not be the actual market open/close.", ""]
    lines.extend(f"- {notice}" for notice in notices)
    if notices:
        lines.append("")
    slate = [row for row in rows if "MANUAL" in row.get("flags", "").split("|") or
             now - timedelta(days=1) < timestamp(row["kickoff"]) <= now + timedelta(days=10)]
    slate.sort(key=lambda row: timestamp(row["kickoff"]))
    if not slate:
        lines.append("No games currently available for the slate.")
    else:
        lines.extend(["| Kickoff (ET) | Game | Open / current | Projection | Edge | Buy-down / edge | Alt offered | Tier | Flags | Roster adj. | Style adj. | Reason |",
                      "|---|---|---:|---:|---:|---:|---|---|---|---:|---:|---|"])
        for row in slate:
            kickoff = timestamp(row["kickoff"]).astimezone(ET).strftime("%a %b %d %I:%M %p %Z")
            flags = row.get("flags", "").replace("|", ", ") or "—"
            if row.get("reason_tags"):
                flags += " " + row["reason_tags"]
            lines.append(f"| {kickoff} | {row['away_team']} at {row['home_team']} | "
                         f"{row['open_total']} / {row['current_total']} | {row['projection']} | {row['edge']} | "
                         f"{row['buydown_total']} / {row['buydown_edge']} | {row['alternate_available']} | "
                         f"{row['tier']} | {flags} | {row.get('roster_adjustment', '—')} | "
                         f"{row.get('style_adjustment') if row.get('style_adjustment') not in ('', None) else '—'} | "
                         f"{(row.get('reason') or fallback_reason(row)).replace('|', '/')} |")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    export_slate(slate, now)


def fallback_reason(row):
    tier_name = row.get("tier", "PASS")
    decision = "Play" if tier_name in {"LEAN", "STRONG LEAN", "TOP PRIORITY"} else "Pass"
    flags = set(row.get("flags", "").split("|"))
    prior_blocks = {"BLOCKED_GRINDER": "slow-grinder matchup", "BLOCKED_RUN_CLOCK": "run-clock matchup",
                    "QB_OUT": "starting QB out", "HIGH_WIND": "high wind", "ANTI_STEAM": "total moved down",
                    "BLOWOUT": "large spread", "BLOCKED_TWO_SIDED": "low projected team scoring"}
    edge = number(row.get("edge"))
    driver = (f"{edge:+.1f} prior edge" if decision == "Play" and edge is not None else
              next((text for flag, text in prior_blocks.items() if flag in flags),
                   "edge below play threshold" if tier_name == "PASS" else tier_name.lower().replace("_", " ")))
    return f"Weather and QB status unavailable; {decision}: {driver}"


def export_slate(slate, now):
    def numeric(value):
        return number(value)
    items = []
    for row in slate:
        selected = row.get("tier", "PASS")
        items.append({
            "sport": "CFB", "start_et": timestamp(row["kickoff"]).astimezone(ET).isoformat(),
            "matchup": f"{row['away_team']} at {row['home_team']}", "market": "over",
            "main_line": numeric(row.get("current_total")), "buy_down_line": numeric(row.get("buydown_total")),
            "projection": numeric(row.get("projection")), "edge": numeric(row.get("edge")),
            "odds": numeric(row.get("odds")), "decision": "PLAY" if selected in
            {"LEAN", "STRONG LEAN", "TOP PRIORITY"} else "PASS", "tier": selected,
            "reason": row.get("reason") or fallback_reason(row),
            "updated_at": row.get("updated_at") or now.isoformat(),
        })
    (REPORT.parent / "daily_slate.json").write_text(json.dumps(items, indent=2) + "\n", encoding="utf-8")


def optional_cfbd(path, api_key, notices, **params):
    try:
        result = cfbd(path, api_key, **params)
        if result == []:
            notices.append(f"CFBD {path} returned an empty list; affected signals may be incomplete.")
        return result
    except (requests.RequestException, ValueError) as exc:
        reason = failure_reason(exc)
        logging.warning("CFBD %s unavailable: %s", path, reason)
        notices.append(f"CFBD {path} unavailable ({reason}); affected signals may be incomplete.")
        return []


def add_forecast_wind(games, venues, now, notices):
    venues_by_id = {str(venue["id"]): venue for venue in venues if venue.get("id") is not None}
    forecasts = {}
    for game in games:
        label = f"{game['away_team']} at {game['home_team']}"
        game["weather_unavailable"] = True
        if timestamp(game["start_date"]) <= now:
            notices.append(f"Forecast weather unavailable for {label}: kickoff has passed.")
            continue
        venue = venues_by_id.get(str(game.get("venueId")))
        if not venue or not isinstance(venue.get("dome"), bool):
            notices.append(f"Forecast weather unavailable for {label}: venue or indoor status unknown.")
            continue
        game["venue_name"] = venue.get("city") or venue.get("name") or "Outdoor venue"
        game["roof_type"] = "INDOOR" if venue["dome"] else "OUTDOOR"
        if venue["dome"]:
            game.pop("weather_unavailable")
            continue
        latitude, longitude = number(venue.get("latitude")), number(venue.get("longitude"))
        if latitude is None or longitude is None or not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            notices.append(f"Forecast weather unavailable for {label}: venue coordinates missing or invalid.")
            continue
        venue_id = str(venue["id"])
        if venue_id not in forecasts:
            try:
                data = fetch("https://api.open-meteo.com/v1/forecast",
                             {"latitude": latitude, "longitude": longitude,
                              "hourly": "temperature_2m,wind_speed_10m,wind_gusts_10m,precipitation_probability",
                              "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
                              "timezone": "UTC", "forecast_days": 16})
                hourly = data["hourly"]
                times = hourly["time"]
                fields = ("temperature_2m", "wind_speed_10m", "wind_gusts_10m", "precipitation_probability")
                if (not isinstance(times, list) or any(not isinstance(hourly.get(f), list) or
                                                       len(hourly[f]) != len(times) for f in fields)):
                    raise ValueError("invalid hourly forecast")
                forecasts[venue_id] = {timestamp(t + "Z"): [number(hourly[f][i]) for f in fields]
                                       for i, t in enumerate(times)}
            except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
                reason = failure_reason(exc)
                logging.warning("Open-Meteo forecast unavailable for venue %s: %s", venue_id, reason)
                forecasts[venue_id] = reason
        forecast = forecasts[venue_id]
        if isinstance(forecast, str):
            notices.append(f"Forecast weather unavailable for {label}: Open-Meteo {forecast}.")
            continue
        kickoff_hour = timestamp(game["start_date"]).replace(minute=0, second=0, microsecond=0)
        values = forecast.get(kickoff_hour)
        if values and all(value is not None for value in values):
            game.update(zip(("temperature", "wind_speed", "wind_gusts", "precipitation_probability"), values))
            game.pop("weather_unavailable")
            continue
        notices.append(f"Forecast weather unavailable for {label}: Open-Meteo data missing or out of range.")


def lock_rows(rows, now):
    for row in rows.values():
        if now >= timestamp(row["kickoff"]):
            row["flags"] = "|".join(sorted(set(filter(None, row.get("flags", "").split("|"))) | {"GAME_LOCK"}))
            if not row.get("close_total"):
                row["close_total"] = row.get("current_total", "")


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    now = datetime.now(timezone.utc)
    year = season_year(now)
    rows = read_log()
    notices = []
    manual_events = read_manual_slate(notices)
    cfbd_key = os.getenv("CFBD_API_KEY")
    odds_key = (os.getenv("ODDS_API_KEY") or "").strip() or (os.getenv("THE_ODDS_API_KEY") or "").strip()
    if not cfbd_key:
        notices.append("CFBD_API_KEY missing; existing records preserved, no games collected or graded.")
        lock_rows(rows, now)
        save_log(rows)
        report(list(rows.values()), now, notices)
        return
    games = []
    upcoming_seasons = {year, season_year(now + timedelta(days=10))}
    manual_seasons = {season_year(timestamp(event["commence_time"])) for event in manual_events}
    for season in sorted(upcoming_seasons | manual_seasons | {int(row["year"]) for row in rows.values()
                                                               if not row.get("result") and row.get("year")}):
        for kind in ("regular", "postseason"):
            try:
                fetched = cfbd("/games", cfbd_key, year=season, seasonType=kind, classification="fbs")
                if fetched == []:
                    notices.append(f"CFBD {season} {kind} games returned an empty list.")
                for game in fetched:
                    for field in ("start_date", "home_team", "away_team", "home_points", "away_points"):
                        parts = field.split("_")
                        game[field] = game.get(parts[0] + "".join(p.title() for p in parts[1:]))
                    games.append(game)
            except (requests.RequestException, ValueError) as exc:
                reason = failure_reason(exc)
                logging.warning("CFBD games unavailable: %s", reason)
                notices.append(f"CFBD {season} {kind} games unavailable ({reason}); existing records preserved.")
    if not games:
        notices.append("No CFBD games available.")
    upcoming = [game for game in games if game.get("season") in upcoming_seasons
                and game.get("start_date") and not game.get("startTimeTBD")
                and not game.get("completed")
                and now < timestamp(game["start_date"]) <= now + timedelta(days=10)]
    events, models_by_season, styles = [], {}, {}
    profiles, advanced_all = {}, []
    if (upcoming or manual_events) and odds_key:
        try:
            events = odds("/odds", odds_key, regions="us", markets="totals,spreads", oddsFormat="american")
            if events == []:
                notices.append("Odds returned an empty list; existing lines preserved.")
        except (requests.RequestException, ValueError) as exc:
            reason = failure_reason(exc)
            logging.warning("Odds unavailable: %s", reason)
            notices.append(f"Odds unavailable ({reason}); existing lines preserved.")
    elif not odds_key:
        notices.append("ODDS_API_KEY or THE_ODDS_API_KEY missing; existing lines preserved.")
    manual_matches = {}
    for event in manual_events:
        matches = [game for game in games if game.get("start_date") and match_event(game, [event])]
        if len(matches) != 1:
            notices.append(f"Manual slate line {event['manual_line']} has no unique CFBD match; skipped.")
            continue
        game_id = str(matches[0]["id"])
        manual_matches.setdefault(game_id, []).append(event)
    for game_id, matched in list(manual_matches.items()):
        if len(matched) != 1:
            notices.append(f"Manual slate has duplicate entries for CFBD game {game_id}; skipped.")
            del manual_matches[game_id]
        else:
            manual_matches[game_id] = matched[0]
    model_games = [game for game in games if
                   (game in upcoming and match_event(game, events)) or
                   (str(game["id"]) in manual_matches and
                    not any(match_event(game, [event]) for event in events))]
    if model_games:
        for season in sorted({game["season"] for game in model_games}):
            current = [game for game in games if game.get("season") == season]
            advanced = []
            for kind in ("regular", "postseason"):
                advanced.extend(optional_cfbd("/stats/game/advanced", cfbd_key, notices,
                                              year=season, seasonType=kind))
            sp = optional_cfbd("/ratings/sp", cfbd_key, notices, year=season - 1)
            returning = optional_cfbd("/player/returning", cfbd_key, notices, year=season)
            advanced_all.extend(advanced)
            models_by_season[season] = team_models(current, advanced, sp, returning)
        history = list(games)
        prior_seasons = {game["season"] - 1 for game in model_games
                         if any(len(recent_games(game, history, team, now)) < 5
                                for team in (game["home_team"], game["away_team"]))}
        for season in sorted(prior_seasons):
            for kind in ("regular", "postseason"):
                previous = optional_cfbd("/games", cfbd_key, notices, year=season,
                                         seasonType=kind, classification="fbs")
                for item in previous:
                    item["start_date"] = item.get("startDate")
                    item["home_team"] = item.get("homeTeam")
                    item["away_team"] = item.get("awayTeam")
                    history.append(item)
        try:
            styles = collect_style(model_games, history, cfbd_key, now, notices, profiles, advanced_all)
        except Exception as exc:  # style/profile enrichment must not block live picks or the report
            logging.warning("Style collection failed: %s", type(exc).__name__)
            notices.append(f"Style and matchup signals unavailable ({type(exc).__name__}).")
        venues = optional_cfbd("/venues", cfbd_key, notices)
        add_forecast_wind(model_games, venues, now, notices)
    rosters = {season: read_roster(season) for season in upcoming_seasons | manual_seasons}
    collect_espn_injuries(model_games, rosters, notices)
    unprojected = []
    for game in games:
        if not game.get("start_date"):
            continue
        game_id = str(game["id"])
        existing = rows.get(game_id)
        live_event = match_event(game, events)
        event = live_event if game in upcoming else None
        if not any(match_event(game, [item]) for item in events) and game_id in manual_matches:
            event = manual_matches[game_id]
        models = models_by_season.get(game.get("season"), {})
        roster = rosters.get(game.get("season"), [])
        if (event and "manual_open_total" in event and existing and now < timestamp(game["start_date"])
                and existing.get("bookmaker") not in ("", "manual")):
            notices.append(f"Manual slate line {event['manual_line']} cannot replace an existing "
                           "different bookmaker; existing line preserved.")
        alternate = None
        if event and "manual_open_total" not in event and market(event, existing.get("bookmaker", "") if existing else "")[0] is not None and key(game["home_team"]) in models and key(game["away_team"]) in models:
            try:
                alternate = odds(f"/events/{event['id']}/odds", odds_key, regions="us",
                                 markets="alternate_totals", oddsFormat="american")
            except (requests.RequestException, ValueError) as exc:
                reason = failure_reason(exc)
                logging.warning("Alternate totals unavailable: %s", reason)
                notices.append(f"Alternate totals unavailable for {game['away_team']} at "
                               f"{game['home_team']} ({reason}).")
            else:
                if alternate == []:
                    notices.append(f"Alternate totals for {game['away_team']} at "
                                   f"{game['home_team']} returned an empty list.")
                    alternate = None
        current_time = datetime.now(timezone.utc)
        confirmed = (confirmed_starting_qbs(game, roster, current_time, notices)
                     if event and current_time < timestamp(game["start_date"]) else set())
        current_time = datetime.now(timezone.utc)
        updated = update_game(game, existing, event, models, roster, current_time, alternate,
                              styles.get(game_id), confirmed,
                              {"home": profiles.get((game_id, "home_team")),
                               "away": profiles.get((game_id, "away_team"))}
                              if (game_id, "home_team") in profiles else None)
        if updated:
            rows[game_id] = updated
        elif event:
            total, _, _ = market(event)
            manual = "manual_open_total" in event
            if manual:
                notices.append(f"Manual slate line {event['manual_line']} has no usable model; not logged.")
            unprojected.append({
                "kickoff": game["start_date"], "home_team": game["home_team"], "away_team": game["away_team"],
                "open_total": event["manual_open_total"] if manual else "—",
                "current_total": total if total is not None else "—",
                "projection": "—", "edge": "—", "buydown_total": "—", "buydown_edge": "—",
                "alternate_available": "unknown", "tier": "NO MODEL" if total is not None else "NO LINE",
                "flags": "MANUAL" if manual else "",
            })
    # Lock recorded games even when CFBD omits them from a transient response.
    lock_rows(rows, now)
    save_log(rows)
    report(list(rows.values()) + unprojected, now, notices)


if __name__ == "__main__":
    main()
