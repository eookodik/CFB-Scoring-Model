# College football totals pipeline

This is an experimental paper model, not betting advice. See
[`docs/RULES.md`](docs/RULES.md) for the calculation, output definitions, and
data limitations.

## Operation

Set repository Actions secrets `CFBD_API_KEY` and `ODDS_API_KEY` from
[CollegeFootballData](https://collegefootballdata.com/) and
[The Odds API](https://the-odds-api.com/). Enable Actions write permissions.
The collection workflow runs at 10:13 AM and 4:13 PM Eastern and can also be
started manually. The grading workflow uses ESPN finals and requires a full
Git history. GitHub may delay scheduled runs.

Locally, install `requirements.txt`, set the keys, and run
`python scripts/cfb_model.py`. `THE_ODDS_API_KEY` is a fallback for
`ODDS_API_KEY`. Run `python grade_cfb.py` to reconstruct and grade published
plays. `python -m pytest` runs the offline tests when pytest is installed.

The collector writes `results/README.md`, `results/daily_slate.json`,
`results/history_log.csv`, and `data/daily_market_log.csv`. It
also persists first verified PLAY entries in `data/daily_locks.json`, separately
from continuously re-evaluated current decisions and offers. The slate JSON
exposes `original_entry`; the table shows entry line/odds beneath the current pick.
Its workflow dispatches `model-updated` to `eookodik/Cross-Sport-Parlay-Builder` after
publishing on `main`; set `GH_PAT` with access to that repository if the
default token cannot dispatch there.

## Manual data

`data/manual_slate.csv` can supplement unavailable Odds API games:

```csv
commence_time_et,away_team,home_team,open_total,close_total,spread
2026-12-19 15:30,Away Team,Home Team,52.5,51,-3.5
```

Times are Eastern unless an explicit offset is included. Manual entries have
no quoted alternate price and therefore cannot be graded as plays.
Retrospective entries are excluded from performance.

Maintain verified player departures in `data/roster_adjustments.csv`. Optional
columns include `starting_qb`, `starting_db`, `touch_share`, `target_share`,
`repl_games_started`, `repl_pass_attempts`, `repl_td_int_ratio`, `repl_tds`,
`repl_ints`, `repl_stars`, `repl_recruit_rank`, `repl_class`, `starter_ypa`, `repl_ypa`, `repl_touch_share`, and
`repl_target_share`. Supply comparable verified starter and replacement data;
shares may be
fractions or percentages. Set `starting_db` to `no` for a nonstarting
defensive player; manual defensive entries otherwise count as starters.
ESPN's incomplete public feed is not proof that
unlisted players are available; review the collection logs for missing data.
Team news supplements the injury feed with named starter opt-outs, portal
departures, and bowl absences. Empty feeds display `No official report`.
