"""Continuous college football totals calculations."""

import math
from collections import defaultdict


def mean(values):
    return sum(values) / len(values) if values else None


def efficiency_models(games, drives, normalize, cutoff):
    """Build opponent-adjusted season and last-four efficiencies from regulation drives."""
    completed = {str(g["id"]): g for g in games if g.get("completed") and g.get("start_date")
                 and normalize["timestamp"](g["start_date"]) <= cutoff}
    observations = defaultdict(lambda: {"drives": 0, "points": 0, "yards": 0, "plays": 0})
    for drive in drives:
        game = completed.get(str(drive.get("gameId")))
        if not game or (normalize["number"](drive.get("startPeriod"), 1) > 4):
            continue
        offense = normalize["key"](drive.get("offense", ""))
        defense = normalize["key"](drive.get("defense", ""))
        plays = normalize["number"](drive.get("plays"))
        yards = normalize["number"](drive.get("yards"))
        start = normalize["number"](drive.get("startOffenseScore"))
        end = normalize["number"](drive.get("endOffenseScore"))
        teams = {normalize["key"](game.get("home_team", "")), normalize["key"](game.get("away_team", ""))}
        if not offense or not defense or {offense, defense} != teams or None in (plays, yards, start, end):
            continue
        if plays <= 0 or end < start:
            continue
        item = observations[(str(drive["gameId"]), offense, defense)]
        item["drives"] += 1
        item["plays"] += plays
        item["yards"] += yards
        item["points"] += end - start
    records = []
    for (game_id, offense, defense), item in observations.items():
        records.append({"date": completed[game_id]["start_date"], "game_id": game_id, "team": offense,
                        "opponent": defense, "ppd": item["points"] / item["drives"],
                        "ypp": item["yards"] / item["plays"], "plays": item["plays"],
                        "drives": item["drives"]})
    if not records:
        return {}
    league = {field: mean([r[field] for r in records]) for field in ("ppd", "ypp", "plays", "drives")}
    if not league["ppd"] or not league["ypp"] or not league["plays"]:
        return {}
    offense, defense = defaultdict(list), defaultdict(list)
    for row in records:
        offense[row["team"]].append(row)
        defense[row["opponent"]].append(row)
    raw_off = {team: {f: mean([r[f] for r in rows]) for f in ("ppd", "ypp")}
               for team, rows in offense.items()}
    raw_def = {team: {f: mean([r[f] for r in rows]) for f in ("ppd", "ypp")}
               for team, rows in defense.items()}

    def adjusted(rows, opponents):
        result = []
        for r in sorted(rows, key=lambda x: x["date"]):
            other = opponents.get(r["opponent"])
            if not other or any(not other[f] for f in ("ppd", "ypp")):
                continue
            result.append({f: r[f] * league[f] / other[f] for f in ("ppd", "ypp")})
        if not result:
            return None
        return {f: .6 * mean([r[f] for r in result]) + .4 * mean([r[f] for r in result[-4:]])
                for f in ("ppd", "ypp")}

    result = {}
    for team in set(offense) & set(defense):
        own = adjusted(offense[team], raw_def)
        # Reverse each defensive observation so opponent identifies the offense.
        allowed = [dict(r, opponent=r["team"]) for r in defense[team]]
        opponent = adjusted(allowed, raw_off)
        if own and opponent:
            result[team] = {"offense": own, "defense": opponent,
                            "plays": mean([r["plays"] for r in offense[team]]),
                            "drives": mean([r["drives"] for r in offense[team]]),
                            "league": league}
    return result


def project(home, away, home_profile, away_profile):
    league = home["league"]
    pace = (home["plays"] + away["plays"]) / (2 * league["plays"])

    def score(offense, defense, profile, opposing):
        ppd = offense["offense"]["ppd"] * defense["defense"]["ppd"] / league["ppd"]
        ypp = offense["offense"]["ypp"] * defense["defense"]["ypp"] / league["ypp"]
        efficiency = ppd * (.5 + .5 * ypp / league["ypp"])
        explosive, allowed = profile.get("explosive"), opposing.get("explosive_allowed")
        # Both rates are relative to the 12% baseline when available.
        factor = 1 + ((explosive - .12) if explosive is not None else 0)
        factor += ((allowed - .12) if allowed is not None else 0)
        return efficiency * league["drives"] * pace * factor

    return (score(home, away, home_profile, away_profile),
            score(away, home, away_profile, home_profile))


def implied_probability(price):
    if price is None or price == 0:
        return None
    return -price / (-price + 100) if price < 0 else 100 / (price + 100)


def probabilities(projection, line, price):
    win = .5 * (1 + math.erf((projection - line) / (13.5 * math.sqrt(2))))
    implied = implied_probability(price)
    return win, None if implied is None else win - implied


def matchup_signal(home, away):
    """Bounded matchup signal; missing measurements contribute no adjustment."""
    def component(profile, field, baseline, scale):
        value = profile.get(field)
        return max(-1, min(1, (value - baseline) / scale)) if value is not None else 0

    def offense(profile, defense):
        return (component(profile, "explosive", .12, .08) * 2
                + component(defense, "explosive_allowed", .12, .08) * 2
                + component(profile, "ypa", 7, 3)
                + component(profile, "pass_ppa", .2, .4)
                + component(profile, "red_zone", .6, .25))
    return offense(home, away) + offense(away, home)


def composite(projection, main_total, home, away, weather, roster):
    # Projection already includes weather and roster; the smaller explicit
    # components give those signals additional weight in the ranking.
    score = (50 + 2 * (projection - (main_total - 3))
             + matchup_signal(home, away) + .5 * weather + .5 * roster)
    return max(0, min(100, score))


def tier(score):
    if score >= 70:
        return "TOP PRIORITY"
    if score >= 60:
        return "STRONG LEAN"
    if score >= 52:
        return "LEAN"
    return "PASS"
