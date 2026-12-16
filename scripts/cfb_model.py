#!/usr/bin/env python3
"""Collect a pregame-only college football totals paper portfolio."""

import csv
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
REPORT = ROOT / "results" / "README.md"
ET = pytz.timezone("America/New_York")
COLUMNS = [
    "game_id", "year", "kickoff", "home_team", "away_team", "open_total",
    "current_total", "close_total", "bookmaker", "spread", "raw_total", "projection", "edge",
    "buydown_total", "buydown_edge", "alternate_available", "roster_adjustment",
    "flags", "tier", "home_score", "away_score", "result", "buydown_result",
    "updated_at",
]
BLOCKING = {"QB_OUT", "ANTI_STEAM", "BLOWOUT", "HIGH_WIND", "GAME_LOCK", "COACH_OUT"}
ACTIVE = {"OUT", "OPT_OUT", "TRANSFER", "DOUBTFUL", "COACH_OUT"}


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
                 {"apiKey": api_key, **params})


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
                if row.get("year") == str(year) and row.get("status", "").upper() in ACTIVE]


def roster_effect(teams, entries, portal):
    adjustment, flags, defenders = 0.0, set(), defaultdict(int)
    selected = {key(team) for team in teams}
    for row in entries:
        team = key(row.get("team", ""))
        if team not in selected:
            continue
        position = row.get("position", "").upper()
        if position == "QB":
            flags.add("QB_OUT")
        if position in {"COACH", "OC", "HC"} or row.get("status", "").upper() == "COACH_OUT":
            flags.add("COACH_OUT")
        if position in {"DEF", "DL", "LB", "DB", "CB", "S"}:
            defenders[team] += 1
        adjustment += number(row.get("point_adj"), 0)
    adjustment += 1.5 * sum(count >= 2 for count in defenders.values())
    # Portal participation alone does not establish a starter or current availability.
    for player in portal:
        if key(player.get("origin", "")) in selected:
            flags.add("PORTAL_REVIEW")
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


def tier(edge, flags):
    if BLOCKING.intersection(flags) or edge < 1.5:
        return "PASS"
    if edge >= 3.5:
        return "TOP PRIORITY"
    if edge >= 2.5:
        return "STRONG LEAN"
    return "LEAN"


def grade(total, home, away):
    total = number(total)
    if total is None or home is None or away is None:
        return ""
    score = home + away
    return "W" if score > total else "L" if score < total else "P"


def update_game(game, row, event, models, roster, portal, now, alternate=None):
    kickoff = timestamp(game["start_date"])
    # Existing lines and decisions are immutable once the original kickoff has passed.
    locked = row and (now >= kickoff or now >= timestamp(row["kickoff"])
                      or "GAME_LOCK" in row.get("flags", "").split("|"))
    if locked:
        row["flags"] = "|".join(sorted(set(filter(None, row["flags"].split("|"))) | {"GAME_LOCK"}))
        if not row.get("close_total"):
            row["close_total"] = row.get("current_total", "")
    elif now < kickoff and event:
        total, spread, book = market(event, row.get("bookmaker", "") if row else "")
        home, away = key(game["home_team"]), key(game["away_team"])
        if total is not None and home in models and away in models:
            opening = number(row.get("open_total")) if row else None
            opening = total if opening is None else opening
            adjustment, flags = roster_effect([game["home_team"], game["away_team"]], roster, portal)
            if opening - total >= 1.5:
                flags.add("ANTI_STEAM")
            if spread is not None and abs(spread) >= 21:
                flags.add("BLOWOUT")
            wind = number(game.get("wind_speed"))
            if wind is not None and wind >= 18:
                flags.add("HIGH_WIND")
            raw = models[home] + models[away] + adjustment
            projection = 0.75 * opening + 0.25 * raw
            edge = projection - total
            target = total - 3
            row = {
                "game_id": str(game["id"]), "year": str(game["season"]),
                "kickoff": row["kickoff"] if row and timestamp(row["kickoff"]) < kickoff else game["start_date"],
                "home_team": game["home_team"], "away_team": game["away_team"],
                "open_total": opening, "current_total": total, "close_total": "", "bookmaker": book,
                "spread": "" if spread is None else spread, "raw_total": round(raw, 2),
                "projection": round(projection, 2), "edge": round(edge, 2),
                "buydown_total": target, "buydown_edge": round(projection - target, 2),
                "alternate_available": ("unknown" if alternate is None else
                                        "yes" if alternate_available(alternate, book, target) else "no"),
                "roster_adjustment": adjustment, "flags": "|".join(sorted(flags)),
                "tier": tier(edge, flags), "home_score": "", "away_score": "", "result": "",
                "buydown_result": "", "updated_at": now.isoformat(),
            }
    if row and game.get("completed"):
        home_score, away_score = number(game.get("home_points")), number(game.get("away_points"))
        if home_score is not None and away_score is not None:
            row["home_score"], row["away_score"] = home_score, away_score
            row["result"] = grade(row.get("close_total") or row.get("current_total"), home_score, away_score)
            row["buydown_result"] = grade(row.get("buydown_total"), home_score, away_score)
    return row


def record(rows, result_field):
    results = [row.get(result_field) for row in rows
               if row.get("tier") in {"TOP PRIORITY", "STRONG LEAN", "LEAN"}]
    return f"{results.count('W')}-{results.count('L')}-{results.count('P')}"


def report(rows, now, notices):
    lines = ["# College football totals", "", f"Updated: {now.astimezone(ET):%Y-%m-%d %I:%M %p %Z}", "",
             "Paper record (W-L-P; all non-PASS picks): "
             f"main **{record(rows, 'result')}**; hypothetical buy-down **{record(rows, 'buydown_result')}**.", "",
             "Open = first observed pregame line; close = last observed pregame line, not necessarily the actual market open/close.", ""]
    lines.extend(f"- {notice}" for notice in notices)
    if notices:
        lines.append("")
    slate = [row for row in rows if now - timedelta(days=1) < timestamp(row["kickoff"])
             <= now + timedelta(days=10)]
    slate.sort(key=lambda row: timestamp(row["kickoff"]))
    if not slate:
        lines.append("No games currently available for the slate.")
    else:
        lines.extend(["| Kickoff (ET) | Game | Open / current | Projection | Edge | Buy-down / edge | Alt offered | Tier | Flags |",
                      "|---|---|---:|---:|---:|---:|---|---|---|"])
        for row in slate:
            kickoff = timestamp(row["kickoff"]).astimezone(ET).strftime("%a %b %d %I:%M %p %Z")
            flags = row.get("flags", "").replace("|", ", ") or "—"
            lines.append(f"| {kickoff} | {row['away_team']} at {row['home_team']} | "
                         f"{row['open_total']} / {row['current_total']} | {row['projection']} | {row['edge']} | "
                         f"{row['buydown_total']} / {row['buydown_edge']} | {row['alternate_available']} | "
                         f"{row['tier']} | {flags} |")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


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
    for season in sorted(upcoming_seasons | {int(row["year"]) for row in rows.values()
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
    events, models_by_season, portal_by_season = [], {}, {}
    if upcoming and odds_key:
        try:
            events = odds("/odds", odds_key, regions="us", markets="totals,spreads", oddsFormat="american")
            if events == []:
                notices.append("Odds returned an empty list; existing lines preserved.")
        except (requests.RequestException, ValueError) as exc:
            reason = failure_reason(exc)
            logging.warning("Odds unavailable: %s", reason)
            notices.append(f"Odds unavailable ({reason}); existing lines preserved.")
        if events:
            for season in sorted({game["season"] for game in upcoming}):
                current = [game for game in games if game.get("season") == season]
                advanced = []
                for kind in ("regular", "postseason"):
                    advanced.extend(optional_cfbd("/stats/game/advanced", cfbd_key, notices,
                                                  year=season, seasonType=kind))
                sp = optional_cfbd("/ratings/sp", cfbd_key, notices, year=season - 1)
                returning = optional_cfbd("/player/returning", cfbd_key, notices, year=season)
                portal_by_season[season] = optional_cfbd("/player/portal", cfbd_key, notices, year=season)
                models_by_season[season] = team_models(current, advanced, sp, returning)
                for kind in ("regular", "postseason"):
                    weather = optional_cfbd("/games/weather", cfbd_key, notices, year=season, seasonType=kind)
                    by_id = {str(item["id"]): item for item in weather}
                    for game in current:
                        item = by_id.get(str(game["id"]), {})
                        if not item.get("gameIndoors"):
                            game["wind_speed"] = item.get("windSpeed")
    elif not odds_key:
        notices.append("ODDS_API_KEY or THE_ODDS_API_KEY missing; existing lines preserved.")
    rosters = {season: read_roster(season) for season in upcoming_seasons}
    unprojected = []
    for game in games:
        if not game.get("start_date"):
            continue
        game_id = str(game["id"])
        existing = rows.get(game_id)
        event = match_event(game, events) if game in upcoming else None
        models = models_by_season.get(game.get("season"), {})
        portal = portal_by_season.get(game.get("season"), [])
        roster = rosters.get(game.get("season"), [])
        alternate = None
        if event and market(event, existing.get("bookmaker", "") if existing else "")[0] is not None and key(game["home_team"]) in models and key(game["away_team"]) in models:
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
        updated = update_game(game, existing, event, models, roster, portal, now, alternate)
        if updated:
            rows[game_id] = updated
        elif event:
            total, _, _ = market(event)
            unprojected.append({
                "kickoff": game["start_date"], "home_team": game["home_team"], "away_team": game["away_team"],
                "open_total": "—", "current_total": total if total is not None else "—",
                "projection": "—", "edge": "—", "buydown_total": "—", "buydown_edge": "—",
                "alternate_available": "unknown", "tier": "NO MODEL" if total is not None else "NO LINE",
                "flags": "",
            })
    # Lock recorded games even when CFBD omits them from a transient response.
    lock_rows(rows, now)
    save_log(rows)
    report(list(rows.values()) + unprojected, now, notices)


if __name__ == "__main__":
    main()
