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

if __package__:
    from . import continuous_model as continuous
else:
    import continuous_model as continuous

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
    "home_projection", "away_projection", "side", "win_pct", "decision", "composite_score",
]
DB_POSITIONS = {"DB", "CB", "S", "FS", "SS", "SAF", "NB", "NICKEL"}
TURNOVER_PLAYS = ("interception", "fumble recovery (opponent)")
ACTIVE = {"OUT", "OPT_OUT", "OPTED_OUT", "TRANSFER", "TRANSFERRED", "PORTAL", "INJURY", "DOUBTFUL", "COACH_OUT", "QUESTIONABLE"}
UNAVAILABLE = {"OUT", "OPT_OUT", "OPTED_OUT", "TRANSFER", "TRANSFERRED", "PORTAL", "INJURY"}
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


def read_daily_locks():
    path = LOG.with_name("daily_locks.json")
    if not path.exists():
        return {}
    locks = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(locks, dict) or any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("line"), (int, float)) or number(entry["line"]) is None
            or not isinstance(entry.get("odds"), (int, float)) or number(entry["odds"]) is None
            or not entry.get("locked_at")
            for entry in locks.values()):
        raise ValueError("Invalid daily_locks.json; original entries cannot be recovered")
    return locks


def save_daily_locks(rows, locks, now):
    """Preserve first verified PLAY entries without overriding current evaluations."""
    for game_id, row in rows.items():
        if (game_id not in locks and row.get("decision") == "PLAY"
                and row.get("side") == "OVER" and row.get("alternate_available") == "yes"
                and number(row.get("win_pct")) is not None
                and number(row.get("buydown_total")) is not None
                and number(row.get("odds")) is not None
                and now < timestamp(row["kickoff"])
                and "RETROSPECTIVE" not in row.get("flags", "").split("|")):
            locks[game_id] = {
                "kickoff": row["kickoff"], "locked_at": row.get("updated_at") or now.isoformat(),
                "main_line": number(row.get("current_total")), "line": number(row["buydown_total"]),
                "odds": number(row["odds"]), "bookmaker": row.get("bookmaker", ""),
            }
        if game_id in locks:
            row["_entry"] = locks[game_id]
    path = LOG.with_name("daily_locks.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(locks, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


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
    starts = number(row.get("repl_games_started"))
    attempts = number(row.get("repl_pass_attempts"))
    ratio = replacement_ratio(row)
    return ((starts is not None and starts >= 5) or
            (attempts is not None and attempts >= 80 and ratio is not None and ratio >= 1.25))


def replacement_qb_tier(row, bowl=False):
    if replacement_qb_verified(row):
        return "TIER_1"
    stars = number(row.get("repl_stars"))
    rank = number(row.get("repl_recruit_rank"))
    ypa = number(row.get("repl_ypa"))
    year = key(row.get("repl_class", ""))
    eligible_class = not year or year in {"fr", "freshman", "rsfr", "redshirtfreshman",
                                          "so", "sophomore", "rsso", "redshirtsophomore"}
    if (((not bowl or eligible_class) and
         ((stars is not None and stars >= 4 and (not bowl or stars <= 5))
          or (rank is not None and 0 < rank <= 150)))
            or (not bowl and ypa is not None and ypa >= 7.5)):
        return "TIER_2"
    return "TIER_3"


def replacement_adjustment(row, bowl=False):
    starter_ypa, replacement_ypa = number(row.get("starter_ypa")), number(row.get("repl_ypa"))
    if starter_ypa is not None and replacement_ypa is not None:
        return max(-5.0, min(3.0, 2 * (replacement_ypa - starter_ypa)))
    qb_tier = replacement_qb_tier(row, bowl)
    if qb_tier == "TIER_1":
        return -1.5 if bowl else -2.0
    if qb_tier == "TIER_2":
        return (-2.0 if bowl else -3.0) + 1.5
    return -3.5 if bowl else -5.0


def is_bowl(game):
    return str(game.get("seasonType", game.get("season_type", ""))).lower() == "postseason"


def defensive_absences(team, entries, bowl):
    positions = DB_POSITIONS | {"EDGE"} | ({"LB"} if bowl else set())
    return sum(1 for row in entries if key(row.get("team", "")) == key(team)
               and row.get("position", "").strip().upper() in positions
               and row.get("status", "").strip().upper() in UNAVAILABLE
               and (row.get("starting_db") or "").strip().lower() != "no")


def offensive_absence(row):
    if row.get("status", "").strip().upper() not in UNAVAILABLE:
        return None
    position = row.get("position", "").strip().upper()
    if position == "QB":
        starting = (row.get("starting_qb") or "").strip().lower()
        if starting not in {"", "yes", "no"}:
            raise ValueError(f"Invalid starting_qb value for {row.get('player', 'QB')}: {starting}")
        return "QB1" if starting != "no" else None
    if position in {"RB", "WR"}:
        share = number(row.get("touch_share") or row.get("target_share"))
        if share is not None and (share / 100 if share > 1 else share) >= .25:
            return position + "1"
    if row.get("verified_starter") is True and position not in DB_POSITIONS | {"EDGE", "LB"}:
        return position + " starter"
    return None


def key_outs(game, entries):
    outs = {}
    for side in ("home", "away"):
        team = game[f"{side}_team"]
        roles = {role for row in entries if key(row.get("team", "")) == key(team)
                 and (role := offensive_absence(row))}
        missing = defensive_absences(team, entries, is_bowl(game))
        outs[side] = (roles, missing)
    return outs


def calibrated_scores(game, scores, total, spread, adjustment, weather, outs):
    home, away = scores
    if spread is not None:
        market_home = (total - spread) / 2
    else:
        market_home = total * home / (home + away) if home + away > 0 else total / 2
    market_scores = (market_home, total - market_home)
    result = []
    for side, raw, implied in zip(("home", "away"), scores, market_scores):
        result.append(.65 * raw + .35 * implied + adjustment[side] + weather / 2)
    return tuple(result)


def team_roster_adjustments(game, entries, confirmed_qbs):
    adjustments = {"home": 0.0, "away": 0.0}
    descriptions = []
    bowl = is_bowl(game)
    for side, other in (("home", "away"), ("away", "home")):
        team = game[f"{side}_team"]
        defense_out = defensive_absences(team, entries, bowl)
        for row in entries:
            if key(row.get("team", "")) != key(team):
                continue
            position = row.get("position", "").strip().upper()
            status = row.get("status", "").strip().upper()
            if status not in UNAVAILABLE:
                continue
            role = offensive_absence(row)
            if role == "QB1":
                adjustment = replacement_adjustment(row, bowl)
                adjustments[side] += adjustment
                descriptions.append(f"{team} QB {replacement_qb_tier(row, bowl)} {adjustment:+.1f}")
            elif role in {"RB1", "WR1"}:
                share = number(row.get("touch_share") or row.get("target_share"))
                if share is not None and share > 1:
                    share /= 100
                if share is not None and share >= .25:
                    replacement_share = number(row.get("repl_touch_share") or row.get("repl_target_share"))
                    if replacement_share is not None:
                        replacement_share = replacement_share / 100 if replacement_share > 1 else replacement_share
                        replacement_share = max(0, min(1, replacement_share))
                    adjustment = (-1.5 - min(1, (share - .25) * 4)) * (
                        max(0, share - replacement_share) / share if replacement_share is not None else 1)
                    adjustments[side] += adjustment
                    descriptions.append(f"{team} {position} {adjustment:+.1f}")
        if defense_out:
            boost = min(6.5, 1.5 * defense_out) if bowl else min(5.5, 1.2 * defense_out)
            adjustments[other] += boost
            descriptions.append(f"{team} defense {boost:+.1f} opponent")
    return adjustments, descriptions


def bowl_favorite_boost(game, spread, models, profiles, roster):
    if not is_bowl(game) or spread is None or abs(spread) < 14:
        return None, 0.0
    favorite, opponent = ("home", "away") if spread < 0 else ("away", "home")
    missing = defensive_absences(game[f"{opponent}_team"], roster, True)
    if not missing:
        return None, 0.0
    offense = models[key(game[f"{favorite}_team"])]
    pace = offense["plays"] / offense["league"]["plays"]
    explosive = number((profiles.get(favorite) or {}).get("explosive"), .12)
    factor = 1 + max(0, pace - 1) + max(0, explosive - .12)
    return favorite, min(2.5, .5 * min(missing, 4) * factor)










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
    games = games[:4]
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
               "takeaways_pg": None, "plays_pg": None, "explosive": None, "explosive_allowed": None, "ypa": None,
               "ypa_allowed_l4": None, "success": None, "pass_ppa": None, "red_zone": None,
               "def_rank": (ranks or {}).get(key(team))}
    season = games[0].get("season") if games else None
    season_games = [g for g in history if g.get("season") == season and g.get("completed")
                    and key(team) in {key(g.get("home_team") or ""), key(g.get("away_team") or "")}]
    profile["ppg_allowed_season"] = _mean([_allowed(team, g) for g in season_games])
    ids = {str(g["id"]) for g in games}
    profile["success"] = _mean([number(a.get("offense", {}).get("successRate")) for a in advanced
                                if key(a.get("team", "")) == key(team) and str(a.get("gameId")) in ids])
    profile["pass_ppa"] = _mean([number(a.get("offense", {}).get("passingPlays", {}).get("ppa"))
                                 for a in advanced if key(a.get("team", "")) == key(team)
                                 and str(a.get("gameId")) in ids])
    if used:
        scrimmage = [p for p in offense if p.get("playType") in PASS_PLAYS | RUSH_PLAYS
                     and number(p.get("yardsGained")) is not None]
        profile["plays_pg"] = len(scrimmage) / len(used) if scrimmage else None
        if scrimmage:
            big = sum(number(p["yardsGained"]) >= (20 if p["playType"] in PASS_PLAYS else 10)
                      for p in scrimmage)
            profile["explosive"] = big / len(scrimmage)
        drives = defaultdict(list)
        for play in offense:
            if play.get("driveId") is not None:
                drives[(str(play.get("gameId")), str(play["driveId"]))].append(play)
        red_zone = [drive for drive in drives.values()
                    if any(number(p.get("yardsToGoal")) is not None
                           and 1 <= number(p["yardsToGoal"]) <= 20
                           and not p.get("playType", "").startswith(("Extra Point", "Two Point"))
                           for p in drive)]
        if red_zone:
            profile["red_zone"] = sum(any(p.get("playType") in {"Passing Touchdown", "Rushing Touchdown"}
                                          and p.get("scoring") is True for p in drive)
                                      for drive in red_zone) / len(red_zone)
        allowed_scrimmage = [p for p in defense if p.get("playType") in PASS_PLAYS | RUSH_PLAYS
                             and number(p.get("yardsGained")) is not None]
        if allowed_scrimmage:
            profile["explosive_allowed"] = sum(
                number(p["yardsGained"]) >= (20 if p["playType"] in PASS_PLAYS else 10)
                for p in allowed_scrimmage) / len(allowed_scrimmage)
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


def espn_list(value):
    if isinstance(value, dict):
        value = value.get("items")
    return value if isinstance(value, list) else None


def espn_event(game, scoreboards):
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
                matches.append((event, sides))
    if len(matches) != 1:
        raise ValueError("no unique ESPN event")
    return matches[0]


def espn_group_side(group, sides):
    if not isinstance(group, dict):
        return None
    info = group.get("team")
    info = info if isinstance(info, dict) else {}
    team_id = info.get("id") or group.get("id")
    matched = [side for side, team in sides.items() if
               (team_id is not None and str(team_id) == str(team.get("id"))) or
               (info.get("abbreviation") and key(info["abbreviation"]) == key(team.get("abbreviation", "")))]
    return matched[0] if len(matched) == 1 else None


def espn_team_players(team_id, team_name, team_data):
    if team_id not in team_data:
        athletes = {}
        try:
            data = fetch(f"{ESPN_SITE}/teams/{team_id}/roster", {})
            sections = espn_list(data.get("athletes"))
            if sections is None:
                raise ValueError("roster missing")
            for section in sections:
                if not isinstance(section, dict):
                    continue
                for profile in espn_list(section.get("items")) or [section]:
                    if isinstance(profile, dict) and profile.get("displayName"):
                        athletes[key(profile["displayName"])] = profile
            chart = fetch(f"{ESPN_SITE}/teams/{team_id}/depthcharts", {})
            if espn_list(chart.get("depthcharts")) is None:
                raise ValueError("depth chart missing")
            team_data[team_id] = (athletes, depth_chart_starters(chart), True)
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            logging.warning("ESPN roster/depth chart unavailable for %s: %s", team_name, failure_reason(exc))
            team_data[team_id] = (athletes, set(), False)
    return team_data[team_id]


def merge_espn_injuries(game, side, team, group, rosters, notices, team_data):
    injuries = espn_list(group.get("injuries"))
    if injuries is None:
        return False
    roster = rosters.setdefault(game["season"], [])
    team_name = game[f"{side}_team"]
    complete = True
    for injury in injuries:
        if not isinstance(injury, dict):
            complete = False
            continue
        athlete = injury.get("athlete")
        athlete = athlete if isinstance(athlete, dict) else {}
        name = athlete.get("displayName") or athlete.get("fullName")
        raw_status = injury.get("status", "")
        if isinstance(raw_status, dict):
            raw_status = raw_status.get("name") or raw_status.get("type") or raw_status.get("description") or ""
        status = str(raw_status).upper().replace(" ", "_").replace("-", "_")
        if status not in {"OUT", "OPT_OUT", "OPTED_OUT", "TRANSFER", "TRANSFERRED"}:
            continue
        if not name:
            complete = False
            continue
        if injury.get("date"):
            try:
                if season_year(timestamp(injury["date"])) != game["season"]:
                    notices.append(f"ESPN injury report for {name} is outside this season; not applied.")
                    continue
            except (ValueError, TypeError, AttributeError):
                logging.warning("Invalid ESPN injury date for %s; report not applied", name)
                complete = False
                continue
        existing = next((r for r in roster if key(r.get("team", "")) == key(team_name)
                         and key(r.get("player", "")) == key(name)), None)
        if existing:
            existing["status"] = status
            continue
        explicit_starter = injury.get("starter") is True or athlete.get("starter") is True
        position = athlete.get("position") or injury.get("position") or {}
        position = position.get("abbreviation", "") if isinstance(position, dict) else position
        team_id = str(team.get("id", ""))
        if not explicit_starter or not isinstance(position, str) or not position.strip():
            espn_team_players(team_id, team_name, team_data)
        profiles, starters, verified = team_data.get(team_id, ({}, set(), False))
        if (not explicit_starter or not isinstance(position, str) or not position.strip()) and not verified:
            complete = False
        profile = profiles.get(key(name), {})
        if not explicit_starter and str(profile.get("id", athlete.get("id", ""))) not in starters:
            notices.append(f"ESPN reports {team_name} {name} {status.lower().replace('_', ' ')}; "
                           "starter status unverified.")
            continue
        position = profile.get("position") or position
        position = position.get("abbreviation", "") if isinstance(position, dict) else position
        if not isinstance(position, str) or not position.strip():
            logging.warning("ESPN position unavailable for %s %s", team_name, name)
            complete = False
            continue
        roster.append({"team": team_name, "player": name, "position": position, "status": status,
                       "verified_starter": True})
    return complete


def news_absence(text, player):
    """Require the named player's absence in the same clause, not a bare 'out'."""
    name = re.escape(player)
    absence = (r"(?:opts?[\s-]+out|opt(?:ed|ing)[\s-]+out|(?:enter(?:s|ed|ing)?|in|join(?:s|ed)?)\s+"
               r"(?:the\s+)?transfer\s+portal|(?:will\s+)?miss\s+(?:[\w'-]+\s+){0,4}bowl\b"
               r"|will\s+not\s+play|(?:ruled\s+)?out(?:\s+of|\s+for)?\b)")
    for clause in re.split(r"[.!?;\n]|\bbut\b", text, flags=re.IGNORECASE):
        match = re.search(r"\b" + name + r"\b(.{0,100}?)\b(" + absence + r")", clause, re.IGNORECASE)
        if not match:
            continue
        prefix, signal = match.group(1).lower(), match.group(2).lower()
        if re.search(r"\b(?:not|no|never|may|might|could|considering|expected|plans?|intends?|"
                     r"questionable|doubtful|whether)\b|n't", prefix):
            continue
        if re.search(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b", match.group(1)):
            continue
        if "portal" in signal and re.search(
                r"\b(?:will|plans to|expected to)\s+play\b|"
                r"\bafter\s+(?:[\w'-]+\s+){0,4}bowl\b", clause[match.end():], re.IGNORECASE):
            continue
        if signal.startswith("out"):
            if prefix.strip() and not re.search(r"(?:is|ruled|remain(?:s)?|sidelined)\s*$|:\s*$", prefix):
                continue
            if not re.match(r"\s*(?:$|(?:the\s+)?(?:\w+\s+)?bowl\b|"
                            r"(?:the\s+)?(?:game|season|lineup|injury|knee|ankle|shoulder)\b|with\b)",
                            clause[match.end():], re.IGNORECASE):
                continue
        return "TRANSFER" if "portal" in signal else "OPT_OUT" if signal.startswith("opt") else "OUT"
    return None


NEWS_POSITIONS = {
    "qb": "QB", "quarterback": "QB", "rb": "RB", "running back": "RB",
    "wr": "WR", "wide receiver": "WR", "cb": "CB", "cornerback": "CB",
    "s": "S", "safety": "S", "lb": "LB", "linebacker": "LB",
    "edge": "EDGE", "defensive end": "EDGE", "offensive lineman": "OL",
}


def news_starters(text, team_names=()):
    """Extract explicit starter descriptions, including players removed from rosters."""
    positions = "|".join(re.escape(position) for position in NEWS_POSITIONS)
    pattern = (r"\b(?i:starting|star|key)\s+(?i:(" + positions + r"))\s+"
               r"([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){1,3}?)"
               r"(?=\s+(?i:has|is|will|enters?|entered|opts?|opted|to|ruled|out|misses)\b|[,;:])")
    players = []
    for match in re.finditer(pattern, text):
        if team_names and not any(re.search(
                r"\b" + re.escape(name) + r"(?:'s|')?\s+$", text[:match.start()], re.IGNORECASE)
                for name in team_names if name):
            continue
        players.append({"displayName": match[2], "position": {"abbreviation": NEWS_POSITIONS[match[1].lower()]},
                        "starter": True})
    return players


def collect_espn_news(games, rosters, notices):
    """Supplement incomplete injury feeds with named, verified starter departures."""
    scoreboards, team_data, news = {}, {}, {}
    for game in games:
        if game.get("completed"):
            continue
        label = f"{game['away_team']} at {game['home_team']}"
        try:
            _, sides = espn_event(game, scoreboards)
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            logging.warning("ESPN news lookup unavailable for %s: %s", label, failure_reason(exc))
            notices.append(f"ESPN team news unavailable for {label}; verify bowl opt-outs/portal.")
            continue
        for side, team in sides.items():
            team_id, team_name = str(team["id"]), game[f"{side}_team"]
            try:
                if team_id not in news:
                    articles = espn_list(fetch(f"{ESPN_SITE}/news", {"team": team_id, "limit": 50}).get("articles"))
                    if articles is None:
                        raise ValueError("news articles unavailable")
                    news[team_id] = articles
                relevant = []
                for article in news[team_id]:
                    if not isinstance(article, dict):
                        continue
                    if article.get("published"):
                        published = timestamp(article["published"])
                        if not (timestamp(game["start_date"]) - timedelta(days=30)
                                <= published < timestamp(game["start_date"])):
                            continue
                    text = " ".join(str(article.get(field) or "") for field in ("headline", "description", "summary"))
                    if re.search(r"\b(?:opts?[\s-]+out|opt(?:ed|ing)[\s-]+out|transfer portal|miss\b.*\bbowl|"
                                 r"will not play|out)\b", text, re.IGNORECASE):
                        relevant.append(text)
                if not relevant:
                    continue
                players, _, verified = espn_team_players(team_id, team_name, team_data)
                roster = rosters.setdefault(game["season"], [])
                for text in relevant:
                    candidates = dict(players)
                    for row in roster:
                        if key(row.get("team", "")) == key(team_name) and row.get("player"):
                            candidates.setdefault(key(row["player"]), {"displayName": row["player"]})
                    team_names = [team_name] + [team.get(field, "") for field in
                                               ("location", "displayName", "shortDisplayName", "abbreviation")]
                    attributed = {key(profile["displayName"]) for profile in news_starters(text, team_names)}
                    for profile in news_starters(text):
                        player_key = key(profile["displayName"])
                        if player_key in candidates or player_key in attributed:
                            candidates[player_key] = profile
                    for profile in candidates.values():
                        status = news_absence(text, profile["displayName"])
                        if status:
                            merge_espn_injuries(game, side, team, {"injuries": [{
                                "status": status, "athlete": profile}]}, rosters, notices, team_data)
                if not verified:
                    notices.append(f"ESPN news starter verification incomplete for {team_name}; verify bowl opt-outs/portal.")
            except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
                logging.warning("ESPN team news unavailable for %s: %s", team_name, failure_reason(exc))
                notices.append(f"ESPN team news unavailable for {team_name}; verify bowl opt-outs/portal.")


def collect_espn_event_injuries(games, rosters, notices, missing_sides=None, scoreboards=None, team_data=None):
    """Use event summaries for teams missing a usable league injury list."""
    scoreboards = {} if scoreboards is None else scoreboards
    team_data = {} if team_data is None else team_data
    unavailable = 0
    for game in games:
        if game.get("completed"):
            continue
        label = f"{game['away_team']} at {game['home_team']}"
        try:
            event, sides = espn_event(game, scoreboards)
            groups = espn_list(fetch(ESPN_SITE + "/summary", {"event": event["id"]}).get("injuries"))
            if groups is None:
                raise ValueError("injury groups unavailable")
            needed = set(missing_sides.get(id(game), ())) if missing_sides is not None else set(sides)
            requested = set(needed)
            failed = set()
            for group in groups:
                side = espn_group_side(group, sides)
                if side in requested:
                    if merge_espn_injuries(game, side, sides[side], group, rosters, notices, team_data):
                        needed.discard(side)
                    else:
                        failed.add(side)
            if needed or failed:
                raise ValueError("partial injury groups")
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            unavailable += 1
            logging.warning("ESPN injuries unavailable for %s: %s", label, failure_reason(exc))
    if unavailable:
        notices.append(f"ESPN injury data incomplete for {unavailable} game(s); see collection log.")


def depth_chart_starters(payload):
    """Extract explicitly ranked starters from ESPN depth-chart position groups."""
    starters = set()
    charts = espn_list(payload.get("depthcharts")) or []
    for chart in charts:
        if not isinstance(chart, dict):
            continue
        for position in espn_list(chart.get("positions")) or []:
            if not isinstance(position, dict):
                continue
            for entry in espn_list(position.get("athletes")) or []:
                if not isinstance(entry, dict):
                    continue
                if number(entry.get("rank", entry.get("order"))) != 1 and entry.get("starter") is not True:
                    continue
                athlete = entry.get("athlete") or {}
                if not isinstance(athlete, dict):
                    continue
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
        groups = espn_list(payload.get("injuries"))
        if groups is None:
            raise ValueError("invalid injury groups")
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        notices.append(f"ESPN league injuries unavailable ({failure_reason(exc)}); trying event summaries.")
        collect_espn_event_injuries(games, rosters, notices)
        return
    scoreboards, team_data = {}, {}
    fallback_games, missing_sides = [], {}
    for game in games:
        if game.get("completed"):
            continue
        label = f"{game['away_team']} at {game['home_team']}"
        try:
            _, sides = espn_event(game, scoreboards)
            needed = set(sides)
            failed = set()
            for group in groups:
                side = espn_group_side(group, sides)
                if side:
                    if merge_espn_injuries(game, side, sides[side], group, rosters, notices, team_data):
                        needed.discard(side)
                    else:
                        failed.add(side)
            needed.update(failed)
            if needed:
                fallback_games.append(game)
                missing_sides[id(game)] = needed
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            logging.warning("ESPN league injury lookup failed for %s: %s", label, failure_reason(exc))
            fallback_games.append(game)
            missing_sides[id(game)] = {"home", "away"}
    if fallback_games:
        collect_espn_event_injuries(fallback_games, rosters, notices, missing_sides, scoreboards, team_data)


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






def valid_alternate_response(alternate):
    if not isinstance(alternate, dict) or not isinstance(alternate.get("bookmakers"), list):
        return False
    for book in alternate["bookmakers"]:
        if not isinstance(book, dict) or not isinstance(book.get("markets"), list):
            return False
        for item in book["markets"]:
            if (not isinstance(item, dict) or not isinstance(item.get("outcomes"), list)
                    or not all(isinstance(outcome, dict) for outcome in item["outcomes"])):
                return False
    return True


def offered_alternates(event, alternate):
    if not valid_alternate_response(alternate):
        return []
    offers = []
    for book in alternate.get("bookmakers", []):
        name = book.get("key")
        if name not in {"fanduel", "draftkings"}:
            continue
        total, spread, _ = market(event, name)
        if total is None:
            continue
        for item in book.get("markets", []):
            if item.get("key") != "alternate_totals":
                continue
            for outcome in item.get("outcomes", []):
                point, price = number(outcome.get("point")), number(outcome.get("price"))
                if (outcome.get("name", "").upper() == "OVER" and point is not None
                        and 2.5 <= total - point <= 3.5 and price is not None
                        and (price >= 100 or -165 <= price <= -100)):
                    offers.append((total, spread, name, point, price))
    return offers


def indoor(game):
    return game.get("roof_type") == "INDOOR" or key(game.get("venue_name", "")) in {
        "attstadium", "mercedesbenzstadium", "caesarssuperdome", "statefarmstadium"}


def weather_adjustment(game):
    """Return total-points adjustment for indoor or known outdoor conditions."""
    if indoor(game):
        return 1.0
    if game.get("roof_type") != "OUTDOOR":
        return 0.0
    wind = number(game.get("wind_speed"))
    rain = number(game.get("precipitation_probability"))
    temperature = number(game.get("temperature"))
    return (-0.35 * max(0, wind - 12) if wind is not None else 0.0) \
        - (1.5 if rain is not None and rain >= 50 else 0.0) \
        - (1.0 if temperature is not None and temperature < 30 else 0.0)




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




def grade(total, home, away):
    total = number(total)
    if total is None or home is None or away is None:
        return ""
    score = home + away
    return "W" if score > total else "L" if score < total else "P"




def update_game(game, row, event, models, roster, now, alternate=None, style=None, confirmed_qbs=None,
                profiles=None):
    kickoff = timestamp(game["start_date"])
    status = str(game.get("status", "")).lower()
    cancelled = "cancel" in status or "postpon" in status
    locked = row and (now >= kickoff or now >= timestamp(row["kickoff"])
                      or "GAME_LOCK" in row.get("flags", "").split("|"))
    if locked:
        row["flags"] = "|".join(sorted(set(filter(None, row.get("flags", "").split("|"))) | {"GAME_LOCK"}))
        if not row.get("close_total"):
            row["close_total"] = row.get("current_total", "")
    elif event and (now < kickoff or (not row and "manual_open_total" in event)):
        total, spread, book = market(event, row.get("bookmaker", "") if row else "")
        if total is None:
            total, spread, book = market(event)
        home, away = key(game["home_team"]), key(game["away_team"])
        if total is not None and home in models and away in models:
            profiles = profiles or {}
            home_profile, away_profile = profiles.get("home") or {}, profiles.get("away") or {}
            home_proj, away_proj = continuous.project(models[home], models[away], home_profile, away_profile)
            raw = home_proj + away_proj
            adjustment, _ = team_roster_adjustments(game, roster, confirmed_qbs)
            weather = weather_adjustment(game)
            outs = key_outs(game, roster)
            offers = offered_alternates(event, alternate)
            evaluations = []
            for offer in offers or [(total, spread, book, total - 3, None)]:
                main, offered_spread, _, target, price = offer
                adjusted = dict(adjustment)
                favorite, boost = bowl_favorite_boost(game, offered_spread, models, profiles, roster)
                if favorite:
                    adjusted[favorite] += boost
                scores = calibrated_scores(
                    game, (home_proj, away_proj), main, offered_spread, adjusted, weather, outs)
                win, edge = continuous.probabilities(sum(scores), target, price)
                score = round(continuous.composite(sum(scores), main, home_profile, away_profile,
                                                   weather, sum(adjusted.values())), 2)
                evaluations.append((offer, scores, adjusted, win, edge, score))
            offer, scores, adjustment, win, edge, score = min(
                evaluations, key=lambda item: (
                    continuous.tier(item[5]) == "PASS",
                    abs(item[0][0] - item[0][3] - 3),
                    continuous.implied_probability(item[0][4]) if item[0][4] is not None else 1))
            total, spread, book, target, price = offer
            home_proj, away_proj = scores
            projection = sum(scores)
            side = "OVER"
            chosen = continuous.tier(score)
            flags = []
            if cancelled:
                flags.append("CANCELLED_OR_POSTPONED")
            if game.get("weather_unavailable"):
                flags.append("WEATHER_UNAVAILABLE")
            if "manual_open_total" in event:
                flags.append("MANUAL")
                if now >= kickoff:
                    flags.extend(("RETROSPECTIVE", "GAME_LOCK"))
            if price is None:
                flags.append("ALT_PRICE_UNAVAILABLE")
            weather_text = ("Indoor" if indoor(game) else
                            f"{game['temperature']:.0f}F, {game['wind_speed']:.0f} mph"
                            if number(game.get("temperature")) is not None and number(game.get("wind_speed")) is not None
                            else "Weather unavailable")
            if not indoor(game) and game.get("roof_type") == "OUTDOOR" and number(game.get("precipitation_probability"), 0) >= 50:
                weather_text += ", rain"
            out_tags = []
            for team_side, (roles, missing) in outs.items():
                labels = sorted(roles)
                if missing:
                    labels.append(f"{missing} DEF starters")
                if labels:
                    out_tags.append(f"{game[f'{team_side}_team']} {', '.join(labels)}")
            reason = f"{weather_text} | " + ("OUT: " + "; ".join(out_tags) if out_tags else "No official report")
            if price is None:
                reason += " | Alternate price unverified"
            row = {
                "game_id": str(game["id"]), "year": str(game["season"]), "kickoff": game["start_date"],
                "home_team": game["home_team"], "away_team": game["away_team"],
                "open_total": (number(row.get("open_total"), total) if row and row.get("bookmaker") == book else
                               event.get("manual_open_total", total)),
                "current_total": total, "close_total": total if now >= kickoff else "", "bookmaker": book,
                "spread": "" if spread is None else spread, "raw_total": round(raw, 2),
                "home_projection": round(home_proj, 2), "away_projection": round(away_proj, 2),
                "projection": round(projection, 2), "side": side,
                "edge": "" if edge is None else round(edge, 6), "win_pct": round(win, 6),
                "buydown_total": target, "buydown_edge": "",
                "alternate_available": "yes" if price is not None else "unknown",
                "roster_adjustment": round(sum(adjustment.values()), 2), "style_adjustment": "",
                "chunk_adjustment": "", "flags": "|".join(flags), "reason_tags": "",
                "tier": chosen, "composite_score": score,
                "decision": "PLAY" if chosen != "PASS" and price is not None and not cancelled else "PASS",
                "home_score": "", "away_score": "", "result": "", "buydown_result": "",
                "updated_at": now.isoformat(), "odds": "" if price is None else price, "reason": reason,
            }
    if row and cancelled:
        flags = set(filter(None, row.get("flags", "").split("|")))
        flags.add("CANCELLED_OR_POSTPONED")
        row.update(decision="PASS", flags="|".join(sorted(flags)),
                   reason="Pass: game cancelled or postponed.", updated_at=now.isoformat())
    if row and game.get("completed"):
        flags = set(filter(None, row.get("flags", "").split("|")))
        flags.add("COMPLETED")
        row["flags"] = "|".join(sorted(flags))
        home_score, away_score = number(game.get("home_points")), number(game.get("away_points"))
        if home_score is not None and away_score is not None:
            row["home_score"], row["away_score"] = home_score, away_score
            for field, line in (("result", row.get("current_total")), ("buydown_result", row.get("buydown_total"))):
                result = grade(line, home_score, away_score)
                if row.get("side") == "UNDER":
                    result = {"W": "L", "L": "W", "P": "P", "": ""}[result]
                row[field] = result
    return row


def record(rows, result_field):
    results = [row.get(result_field) for row in rows
               if row.get("tier") in {"TOP PRIORITY", "STRONG LEAN", "LEAN"}
               and row.get("decision", "PLAY") != "PASS"
               and "RETROSPECTIVE" not in row.get("flags", "").split("|")]
    return f"{results.count('W')}-{results.count('L')}-{results.count('P')}"




def fallback_reason(row):
    return "Pass: model or price unavailable."


def availability_reason(row):
    return re.sub(r"\bFull starters\b", "No official report", str(row.get("reason") or fallback_reason(row)),
                  flags=re.IGNORECASE)




def append_history(rows):
    path = REPORT.parent / "history_log.csv"
    previous = []
    if path.exists():
        with path.open(newline="", encoding="utf-8") as file:
            previous = list(csv.DictReader(file))
    signatures = {(r.get("game_id"), r.get("updated_at"), r.get("result"), r.get("buydown_result"))
                  for r in previous}
    new = [r for r in rows if r.get("game_id") and
           (str(r.get("game_id")), str(r.get("updated_at", "")), str(r.get("result", "")),
            str(r.get("buydown_result", ""))) not in signatures]
    if path.exists() and path.stat().st_size:
        with path.open(newline="", encoding="utf-8") as file:
            old_columns = next(csv.reader(file), [])
        if old_columns != COLUMNS:
            temporary = path.with_suffix(".csv.tmp")
            with temporary.open("w", newline="", encoding="utf-8") as file:
                writer = csv.DictWriter(file, fieldnames=COLUMNS, extrasaction="ignore", lineterminator="\n")
                writer.writeheader()
                writer.writerows(previous)
            temporary.replace(path)
    with path.open("a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=COLUMNS, extrasaction="ignore", lineterminator="\n")
        if not previous and file.tell() == 0:
            writer.writeheader()
        writer.writerows(new)
    return previous + new


def performance(history, rows):
    settled = ROOT / "data" / "cfb_settled_log.csv"
    decisions = {}
    if settled.exists():
        with settled.open(newline="", encoding="utf-8") as file:
            for row in csv.DictReader(file):
                if row.get("result") in {"WIN", "LOSS", "PUSH"}:
                    identity = (row["date"], key(row["away_team"]), key(row["home_team"]))
                    decisions[identity] = ("PLAY", {"WIN": "W", "LOSS": "L", "PUSH": "P"}[row["result"]])
    for row in list(history) + list(rows):
        if not row.get("kickoff") or "RETROSPECTIVE" in row.get("flags", "").split("|"):
            continue
        outcome = row.get("buydown_result") if row.get("win_pct") else row.get("result")
        if outcome not in {"W", "L", "P"}:
            continue
        identity = (timestamp(row["kickoff"]).astimezone(ET).date().isoformat(),
                    key(row.get("away_team", "")), key(row.get("home_team", "")))
        decision = row.get("decision") or ("PLAY" if row.get("tier") in {"LEAN", "STRONG LEAN", "TOP PRIORITY"}
                                           else "PASS")
        decisions[identity] = (decision, outcome)
    result = {}
    for choice in ("PLAY", "PASS"):
        outcomes = [outcome for decision, outcome in decisions.values() if decision == choice]
        wins, losses, pushes = (outcomes.count(value) for value in ("W", "L", "P"))
        result[choice] = (wins, losses, pushes, wins / (wins + losses) if wins + losses else None)
    return result


def over_only_snapshot(row):
    if row.get("side") != "UNDER":
        return row
    total = number(row.get("current_total"))
    return {
        **row, "side": "OVER", "buydown_total": total if total is not None else "",
        "alternate_available": "unknown",
        "edge": "", "win_pct": "", "odds": "", "tier": "PASS", "decision": "PASS",
        "composite_score": "",
        "reason": "Pass: prior Under evaluation is not valid for the Over-only model.",
    }


def export_slate(slate, now):
    items = []
    for row in slate:
        row = over_only_snapshot(row)
        selected = row.get("tier", "PASS")
        stale = "MODEL_STALE" in row.get("flags", "").split("|")
        current_model = number(row.get("win_pct")) is not None
        decision = row.get("decision") or ("PLAY" if selected in {"LEAN", "STRONG LEAN", "TOP PRIORITY"} else "PASS")
        if not current_model:
            selected, decision = "PASS", "PASS"
        side = row.get("side") or ("OVER" if number(row.get("projection")) is not None else "")
        reason = availability_reason(row)
        if (not current_model and number(row.get("projection")) is not None
                and row.get("alternate_available") != "unknown"
                and not str(row.get("reason", "")).startswith("Pass: prior Under evaluation")):
            reason = "Pass: legacy projection; current model unavailable."
        items.append({
            "game_id": row.get("game_id", ""), "sport": "CFB",
            "start_et": timestamp(row["kickoff"]).astimezone(ET).isoformat(),
            "matchup": f"{row['away_team']} at {row['home_team']}",
            "market": side.lower() or None, "main_line": number(row.get("current_total")),
            "buy_down_line": (number(row.get("buydown_total"))
                              if current_model or row.get("alternate_available") == "yes" else None),
            "alternate_available": row.get("alternate_available") or "unknown",
            "away_projection": None if stale else number(row.get("away_projection")),
            "home_projection": None if stale else number(row.get("home_projection")),
            "projection": None if stale else number(row.get("projection")),
            "edge": number(row.get("edge")) if current_model else None,
            "win_pct": number(row.get("win_pct")), "odds": number(row.get("odds")) if current_model else None,
            "decision": decision, "tier": selected, "reason": reason,
            "composite_score": None if stale else number(row.get("composite_score")),
            "original_entry": row.get("_entry"),
            "updated_at": row.get("updated_at") or now.isoformat(),
        })
    (REPORT.parent / "daily_slate.json").write_text(json.dumps(items, indent=2) + "\n", encoding="utf-8")


def report(rows, now, notices, evaluated_ids=None):
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    slate = sorted((over_only_snapshot(r) for r in rows if r.get("kickoff") and
                    now - timedelta(days=1) < timestamp(r["kickoff"]) <= now + timedelta(days=10)),
                   key=lambda r: timestamp(r["kickoff"]))
    history = append_history(rows)
    scorecard = performance(history, rows)
    lines = ["# College football totals", "", f"Updated: {now.astimezone(ET):%Y-%m-%d %I:%M %p %Z}"]
    if notices:
        lines.extend(["", f"Data notices: {len(notices)} (see collection log)."])
        if any(notice.startswith("CFBD_API_KEY missing") for notice in notices):
            lines.append("Live collection unavailable; showing existing records.")
        for notice in notices:
            logging.warning("%s", notice)
    header = ["| Start ET | Matchup | Away | Home | Total | Pick / Odds | Edge | Win % | Tier | Decision | Reason | Score |",
              "|---|---|---:|---:|---:|---|---:|---:|---|---|---|---:|"]

    def render(group):
        lines.extend(header)
        for row in group:
            def value(field):
                if field in {"projection", "away_projection", "home_projection", "composite_score"} and (
                        "MODEL_STALE" in row.get("flags", "").split("|")):
                    return "—"
                item = number(row.get(field))
                return f"{item:.2f}" if field == "composite_score" and item is not None else (
                    f"{item:.1f}" if item is not None else "—")
            pct = number(row.get("win_pct"))
            edge = number(row.get("edge")) if pct is not None else None
            side = row.get("side") or ("OVER" if number(row.get("projection")) is not None else "")
            price = number(row.get("odds")) if pct is not None else None
            stale = "MODEL_STALE" in row.get("flags", "").split("|")
            pick = ("—" if stale else f"{side} {value('buydown_total')} / {price:+g}" if price is not None else
                    f"{side} {value('buydown_total')} / —" if side else "—")
            entry = row.get("_entry")
            if entry:
                pick += f"; Entry {entry['line']:g} / {entry['odds']:+g}"
            reason = availability_reason(row).replace("|", "/")
            decision = row.get("decision") or ("PLAY" if row.get("tier") in {"LEAN", "STRONG LEAN", "TOP PRIORITY"}
                                               else "PASS")
            selected = row.get("tier") or "PASS"
            if pct is None:
                decision, selected = "PASS", "PASS"
                if (number(row.get("projection")) is not None
                        and row.get("alternate_available") != "unknown"
                        and not str(row.get("reason", "")).startswith("Pass: prior Under evaluation")):
                    reason = "Pass: legacy projection; current model unavailable."
            reason = re.sub(r"^pass:\s*", "", reason, flags=re.IGNORECASE)
            reason = re.sub(r";\s*(?:TOP PRIORITY|STRONG LEAN|PASS):.*$", "", reason)
            reason = " ".join(reason.split())
            lines.append(f"| {timestamp(row['kickoff']).astimezone(ET):%b %d %-I:%M %p} | "
                         f"{row['away_team']} at {row['home_team']} | {value('away_projection')} | "
                         f"{value('home_projection')} | {value('projection')} | {pick} | "
                         f"{f'{edge:+.1%}' if edge is not None else '—'} | "
                         f"{f'{pct:.1%}' if pct is not None else '—'} | {selected} | "
                         f"{decision} | {reason} | {value('composite_score')} |")
        if not group:
            lines.append("| — | No games | — | — | — | — | — | — | — | — | — | — |")

    today = now.astimezone(ET).date()
    unstarted = [r for r in slate if timestamp(r["kickoff"]) > now
                 and not r.get("completed") and not r.get("result") and not r.get("buydown_result")
                 and not {"GAME_LOCK", "COMPLETED"} & set(r.get("flags", "").split("|"))]
    today_rows = [r for r in unstarted if timestamp(r["kickoff"]).astimezone(ET).date() == today]
    for title, tiers in (("TOP PRIORITY", {"TOP PRIORITY"}), ("STRONG LEAN", {"STRONG LEAN"}),
                         ("Other games", {"LEAN", "PASS", "NO MODEL", "NO LINE", ""})):
        lines.extend(["", f"## {title}", ""])
        render([r for r in today_rows if (r.get("side") or "OVER") == "OVER"
                and ((r.get("tier") or "") if number(r.get("win_pct")) is not None
                     else "PASS") in tiers])
    lines.extend(["", "## PLAY vs. PASS Performance Scorecard", "", "| Decision | W-L-P | Win % |",
                  "|---|---:|---:|"])
    for decision, (wins, losses, pushes, rate) in scorecard.items():
        lines.append(f"| {decision} | {wins}-{losses}-{pushes} | "
                     f"{f'{rate:.1%}' if rate is not None else '—'} |")
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    evaluated_ids = evaluated_ids or set()
    export_rows = sorted((over_only_snapshot(r) for r in rows if r.get("kickoff") and (
        now - timedelta(days=1) < timestamp(r["kickoff"]) <= now + timedelta(days=10)
        or str(r.get("game_id", "")) in evaluated_ids)), key=lambda r: timestamp(r["kickoff"]))
    export_slate(export_rows, now)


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
        name = (venue or {}).get("name") or game.get("venue_name") or game.get("venue") or ""
        known_dome = key(name) in {"attstadium", "mercedesbenzstadium", "caesarssuperdome", "statefarmstadium"}
        if known_dome:
            game.update(venue_name=name, roof_type="INDOOR")
            game.pop("weather_unavailable")
            continue
        if not venue or not isinstance(venue.get("dome"), bool):
            notices.append(f"Forecast weather unavailable for {label}: venue or indoor status unknown.")
            continue
        game["venue_name"] = venue.get("name") or venue.get("city") or "Outdoor venue"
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


def invalidate_unverified(rows, now, evaluated=()):
    for game_id, row in rows.items():
        if (game_id in evaluated or not row.get("kickoff") or now >= timestamp(row["kickoff"])
                or "GAME_LOCK" in row.get("flags", "").split("|")):
            continue
        flags = set(filter(None, row.get("flags", "").split("|")))
        updated_at = row.get("updated_at") if "MODEL_STALE" in flags else now.isoformat()
        flags.update(("ALT_PRICE_UNAVAILABLE", "MODEL_STALE"))
        row.update(tier="PASS", decision="PASS", alternate_available="unknown",
                   buydown_total=row.get("current_total", ""), odds="", edge="", win_pct="",
                   side="OVER" if number(row.get("current_total")) is not None else row.get("side", ""),
                   flags="|".join(sorted(flags)), reason="Pass: current model and alternate verification unavailable.",
                   updated_at=updated_at or now.isoformat())


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    now = datetime.now(timezone.utc)
    year = season_year(now)
    rows = read_log()
    daily_locks = read_daily_locks()
    save_daily_locks(rows, daily_locks, now)
    invalidate_unverified(rows, now)
    notices = []
    manual_events = read_manual_slate(notices)
    cfbd_key = os.getenv("CFBD_API_KEY")
    odds_key = (os.getenv("ODDS_API_KEY") or "").strip() or (os.getenv("THE_ODDS_API_KEY") or "").strip()
    if not cfbd_key:
        notices.append("CFBD_API_KEY missing; existing records preserved, no games collected or graded.")
        invalidate_unverified(rows, now)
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
                    game.setdefault("seasonType", kind)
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
            advanced, drives = [], []
            for kind in ("regular", "postseason"):
                advanced.extend(optional_cfbd("/stats/game/advanced", cfbd_key, notices,
                                              year=season, seasonType=kind))
                drives.extend(optional_cfbd("/drives", cfbd_key, notices, year=season, seasonType=kind))
            advanced_all.extend(advanced)
            models_by_season[season] = continuous.efficiency_models(
                current, drives, {"timestamp": timestamp, "number": number, "key": key}, now - timedelta(hours=6))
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
    collect_espn_news(model_games, rosters, notices)
    unprojected = []
    evaluated = set()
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
        if event and "manual_open_total" not in event and market(event)[0] is not None and key(game["home_team"]) in models and key(game["away_team"]) in models:
            try:
                alternate = odds(f"/events/{event['id']}/odds", odds_key,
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
                elif not valid_alternate_response(alternate):
                    notices.append(f"Alternate totals for {game['away_team']} at "
                                   f"{game['home_team']} returned an invalid response.")
                    alternate = None
                elif not offered_alternates(event, alternate):
                    notices.append(f"Alternate totals not synced for {game['away_team']} at "
                                   f"{game['home_team']}; using main total minus 3 without a quoted price.")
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
            if updated is not existing:
                evaluated.add(game_id)
        elif event:
            total, _, _ = market(event)
            manual = "manual_open_total" in event
            if manual:
                notices.append(f"Manual slate line {event['manual_line']} has no usable model; not logged.")
            unprojected.append({
                "game_id": game_id, "year": str(game["season"]), "updated_at": current_time.isoformat(),
                "kickoff": game["start_date"], "home_team": game["home_team"], "away_team": game["away_team"],
                "open_total": event["manual_open_total"] if manual else "—",
                "current_total": total if total is not None else "—",
                "projection": "—", "edge": "—", "buydown_total": total - 3 if total is not None else "—",
                "side": "OVER" if total is not None else "", "buydown_edge": "—",
                "alternate_available": "unknown", "tier": "NO MODEL" if total is not None else "NO LINE",
                "decision": "PASS", "flags": "MANUAL" if manual else "",
                "reason": "Pass: model or paired total unavailable.",
            })
    # Lock recorded games even when CFBD omits them from a transient response.
    invalidate_unverified(rows, datetime.now(timezone.utc), evaluated)
    lock_rows(rows, now)
    save_daily_locks(rows, daily_locks, now)
    save_log(rows)
    report(list(rows.values()) + unprojected, now, notices, {str(game["id"]) for game in model_games})


if __name__ == "__main__":
    main()
