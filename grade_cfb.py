#!/usr/bin/env python3
"""Reconstruct published pregame totals and grade them against ESPN finals."""

import csv
import io
import json
import logging
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
ET = ZoneInfo("America/New_York")
TIERS = ("TOP PRIORITY", "PLAY", "STRONG LEAN", "LEAN")
LEDGER = ROOT / "data" / "cfb_settled_log.csv"
REPORT = ROOT / "results" / "CFB_PERFORMANCE.md"
API = "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard"
FIELDS = ("date", "kickoff", "away_team", "home_team", "game_id", "tier",
          "side", "total", "decision_at", "source", "espn_id",
          "away_score", "home_score", "result")


def instant(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError(f"Timestamp has no timezone: {value}")
    return result.astimezone(timezone.utc)


def team_key(name):
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def matchup(row):
    return (row["date"], *sorted((team_key(row["away_team"]), team_key(row["home_team"]))))


def decimal(value):
    try:
        result = Decimal(str(value).strip())
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def decision(row, observed, source, published=None):
    kickoff = instant(row["kickoff"])
    tier = row["tier"].strip().upper()
    if row.get("decision", "").strip().upper() == "PASS":
        tier = "PASS"
    if max(observed, published or observed) >= kickoff or "RETROSPECTIVE" in row.get("flags", "").upper():
        return None
    away, home = row["away_team"].strip(), row["home_team"].strip()
    if not away or not home or team_key(away) == team_key(home):
        raise ValueError(f"Invalid teams in {source}")
    # PASS and other non-selections are retained until deduplication so a later
    # no-play decision cancels an earlier recommendation.
    total = decimal(row.get("buydown_total", "")) if row.get("win_pct") else decimal(row.get("current_total", ""))
    side = row.get("side", "").strip().upper()
    if not side and total is not None:
        edge = decimal(row.get("edge", ""))
        side = "OVER" if edge is not None and edge > 0 else "UNDER" if edge is not None and edge < 0 else ""
    if tier in TIERS and (total is None or side not in {"OVER", "UNDER"}):
        raise ValueError(f"Missing total or side for {away} at {home} in {source}")
    return {
        "date": kickoff.astimezone(ET).date().isoformat(),
        "kickoff": kickoff.isoformat(), "away_team": away, "home_team": home,
        "game_id": row.get("game_id", ""), "tier": tier, "side": side,
        "total": str(total) if total is not None else "",
        "decision_at": observed.isoformat(), "source": source,
        "espn_id": "", "away_score": "", "home_score": "", "result": "PENDING",
    }


def report_rows(content, published, source):
    updated = re.search(r"^Updated:\s*(\d{4}-\d\d-\d\d \d\d:\d\d [AP]M) (EST|EDT)", content, re.M)
    if not updated:
        return []
    offset = timezone(timedelta(hours=-5 if updated[2] == "EST" else -4))
    report_time = datetime.strptime(updated[1], "%Y-%m-%d %I:%M %p").replace(tzinfo=offset)
    observed = report_time.astimezone(timezone.utc)
    rows = []
    for line in content.splitlines():
        if not line.startswith("|") or " at " not in line:
            continue
        columns = [cell.strip() for cell in line.strip("|").split("|")]
        if len(columns) < 9:
            continue
        try:
            if len(columns) >= 11 and columns[9] in {"PLAY", "PASS"}:
                # Current reports, including unpriced/unmodelled rows, are
                # reconstructed from their canonical CSV snapshots.
                continue
            kickoff_text, zone = columns[0].rsplit(" ", 1)
            if zone not in {"EST", "EDT"}:
                raise ValueError("Missing ET timezone")
            tz = timezone(timedelta(hours=-5 if zone == "EST" else -4))
            options = []
            for year in (report_time.year - 1, report_time.year, report_time.year + 1):
                try:
                    options.append(datetime.strptime(f"{kickoff_text} {year}",
                                                     "%a %b %d %I:%M %p %Y").replace(tzinfo=tz))
                except ValueError:
                    continue
            if not options:
                raise ValueError("Invalid kickoff date")
            kickoff = min(options, key=lambda dt: abs(dt - report_time))
            away, home = columns[1].split(" at ", 1)
            if len(columns) >= 11 and re.match(r"^(OVER|UNDER)\s", columns[5]):
                # The CSV is the canonical source for priced continuous-model decisions.
                continue
            row = {"kickoff": kickoff.isoformat(), "away_team": away, "home_team": home,
                   "current_total": columns[2].split("/")[-1].strip(), "edge": columns[4],
                   "tier": columns[7], "flags": columns[8]}
            result = decision(row, observed, source, published)
            if result:
                rows.append(result)
        except ValueError as exc:
            raise ValueError(f"Invalid report row in {source}: {line}") from exc
    return rows


def csv_rows(content, published, source):
    reader = csv.DictReader(io.StringIO(content))
    required = {"kickoff", "home_team", "away_team", "tier", "current_total"}
    if not required.issubset(reader.fieldnames or []):
        return []
    rows = []
    for row in reader:
        observed = instant(row["updated_at"]) if row.get("updated_at") else published
        result = decision(row, observed, source, published)
        if result:
            rows.append(result)
    return rows


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, check=True, text=True,
                          stdout=subprocess.PIPE).stdout


def history():
    if git("rev-parse", "--is-shallow-repository").strip() == "true":
        raise RuntimeError("Full Git history is required; fetch with --unshallow or checkout fetch-depth: 0")
    log = git("log", "--first-parent", "--diff-merges=first-parent",
              "--format=COMMIT%x09%H%x09%cI", "--name-only", "--", "data", "results")
    snapshots = []
    commit = published = None
    for line in log.splitlines():
        if line.startswith("COMMIT\t"):
            _, commit, stamp = line.split("\t")
            published = instant(stamp)
        elif line and commit and (line == "results/README.md" or
                                  (line.endswith(".csv") and
                                   (line.startswith("results/") or
                                    (line.startswith("data/") and line != "data/cfb_settled_log.csv")))):
            snapshots.append((commit, published, line))
    latest = {}
    for commit, published, path in snapshots:
        # A deletion has no content in that commit.
        exists = subprocess.run(["git", "cat-file", "-e", f"{commit}:{path}"],
                                cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if exists.returncode:
            continue
        content = git("show", f"{commit}:{path}")
        source = f"{commit[:12]}:{path}"
        rows = report_rows(content, published, source) if path.endswith(".md") else csv_rows(content, published, source)
        for row in rows:
            key = matchup(row)
            # CSV retains the precise kickoff and game ID when the same
            # publication contains both representations.
            rank = (instant(row["decision_at"]), path.endswith(".csv"), commit, path)
            if key not in latest or rank > latest[key][0]:
                latest[key] = (rank, row)
    return sorted((entry[1] for entry in latest.values() if entry[1]["tier"] in TIERS),
                  key=lambda row: (row["kickoff"], row["away_team"], row["home_team"]))


def scoreboard(day):
    params = urllib.parse.urlencode({"groups": 80, "dates": day.strftime("%Y%m%d"), "limit": 1000})
    request = urllib.request.Request(f"{API}?{params}", headers={"User-Agent": "CFB-Scoring-Model/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if not isinstance(payload.get("events"), list):
        raise ValueError(f"ESPN response for {day} has no events list")
    return payload["events"]


def event_teams(event):
    competitions = event.get("competitions", [])
    if len(competitions) != 1:
        return {}
    result = {}
    for competitor in competitions[0].get("competitors", []):
        team = competitor.get("team", {})
        names = {team_key(team.get(field, "")) for field in
                 ("displayName", "shortDisplayName", "location", "name", "abbreviation")}
        result[competitor.get("homeAway")] = (names - {""}, competitor.get("score"))
    return result


def grade_rows(rows, now, fetch=scoreboard):
    cache = {}
    for row in rows:
        if instant(row["kickoff"]) > now:
            continue
        game_day = date.fromisoformat(row["date"])
        events = {}
        for delta in (-1, 0, 1):
            day = game_day + timedelta(days=delta)
            if day not in cache:
                cache[day] = fetch(day)
            events.update({str(event["id"]): event for event in cache[day]})
        matches = []
        for event in events.values():
            teams = event_teams(event)
            if set(teams) != {"home", "away"}:
                continue
            if abs((instant(event["date"]) - instant(row["kickoff"])).total_seconds()) > 36 * 3600:
                continue
            same_teams = (team_key(row["home_team"]) in teams["home"][0] and
                          team_key(row["away_team"]) in teams["away"][0])
            if same_teams:
                matches.append(event)
        if len(matches) != 1:
            logging.warning("%s at %s on %s: %s ESPN matches; left pending",
                            row["away_team"], row["home_team"], row["date"], len(matches))
            continue
        event = matches[0]
        row["espn_id"] = str(event["id"])
        status = event.get("status", {}).get("type", {})
        if not status.get("completed") or status.get("name") != "STATUS_FINAL":
            continue
        teams = event_teams(event)
        try:
            home, away = int(teams["home"][1]), int(teams["away"][1])
            if home < 0 or away < 0:
                raise ValueError("negative score")
        except (TypeError, ValueError):
            raise ValueError(f"Invalid final scores in ESPN event {event['id']}")
        difference = Decimal(home + away) - Decimal(row["total"])
        if row["side"] == "UNDER":
            difference = -difference
        row.update(home_score=str(home), away_score=str(away),
                   result="WIN" if difference > 0 else "LOSS" if difference < 0 else "PUSH")
    return rows


def season_start(now):
    today = now.astimezone(ET).date()
    return date(today.year if today.month >= 8 else today.year - 1, 8, 1)


def table(rows):
    lines = ["| Tier | W-L-P | Win % |", "|---|---:|---:|"]
    for tier in TIERS:
        results = [row["result"] for row in rows if row["tier"] == tier]
        wins, losses, pushes = (results.count(item) for item in ("WIN", "LOSS", "PUSH"))
        percent = f"{100 * wins / (wins + losses):.1f}%" if wins + losses else "—"
        lines.append(f"| {tier} | {wins}-{losses}-{pushes} | {percent} |")
    return lines


def render(rows, now):
    today = now.astimezone(ET).date()
    start = season_start(now)
    season = [row for row in rows if start <= date.fromisoformat(row["date"]) <= today]
    graded = [row for row in season if row["result"] in {"WIN", "LOSS", "PUSH"}]
    latest = max((date.fromisoformat(row["date"]) for row in graded), default=None)
    slate_start = latest - timedelta(days=latest.weekday()) if latest else None
    slate = [row for row in graded if slate_start <= date.fromisoformat(row["date"]) <= latest] if latest else []
    week = [row for row in graded if today - timedelta(days=6) <= date.fromisoformat(row["date"]) <= today]
    lines = ["# College football performance", "",
             f"As of {now.astimezone(ET):%Y-%m-%d %I:%M %p %Z}. Paper picks only; "
             "win % excludes pushes. Unmatched, unfinished, and retrospective games are excluded.", "",
             "## Most Recent Bowl/Weekend Slate", "",
             (f"Monday–Sunday slate containing the latest graded game: {slate_start} to "
              f"{slate_start + timedelta(days=6)}." if latest else "No graded games this season."), ""]
    lines.extend(table(slate))
    if slate:
        lines.extend(["", "| Date (ET) | Matchup | Pick | Tier | Score (away–home) | Result |",
                      "|---|---|---|---|---|---|"])
        for row in slate:
            lines.append(f"| {row['date']} | {row['away_team']} at {row['home_team']} | "
                         f"{row['side']} {row['total']} | {row['tier']} | "
                         f"{row['away_score']}–{row['home_score']} | {row['result']} |")
    lines.extend(["", "## Last 7 Days", "", f"{today - timedelta(days=6)} through {today} (ET).", ""])
    lines.extend(table(week))
    lines.extend(["", "## Season-to-Date", "", f"Since {start} (ET).", ""])
    lines.extend(table(graded))
    future = [row for row in rows if date.fromisoformat(row["date"]) > today]
    lines.extend(["", f"Pending or unmatched season picks through today: {sum(row['result'] == 'PENDING' for row in season)}.",
                  f"Upcoming picks: {len(future)}.",
                  "History is limited to snapshots committed to this repository; a latest pre-kickoff "
                  "PASS cancels an earlier pick.", ""])
    return "\n".join(lines)


def main():
    now = datetime.now(timezone.utc)
    rows = grade_rows(history(), now)
    report = render(rows, now)
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    REPORT.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        logging.error("Grading failed: %s", exc)
        sys.exit(1)
