# College football totals pipeline

This is an experimental **paper-tracking** model, not betting advice. It is not
calibrated or backtested. No money or odds prices are tracked.

## Setup and operation

Create repository Actions secrets `CFBD_API_KEY` and `ODDS_API_KEY` from
[CollegeFootballData](https://collegefootballdata.com/) and
[The Odds API](https://the-odds-api.com/). Enable Actions write permissions.
`collect.yml` runs daily at 10 AM and 4 PM America/New_York (including DST),
and can be run manually with `workflow_dispatch`. Scheduled workflows run on
the default branch; the manual run writes to the selected branch. The Odds API
charges quota for both main markets and per-event alternate markets.

Locally: `pip install -r requirements.txt`, export both keys, and run
`python scripts/cfb_model.py`. `THE_ODDS_API_KEY` is also accepted locally as a
fallback when `ODDS_API_KEY` is unset or empty. The season is the calendar year
starting August 1 in Eastern time; January through July belongs to the preceding season.
Regular and postseason schedules are queried independently. Previous seasons
with ungraded logged games are also checked for finals.

The report contains observed games kicking off in the next 10 days and those
started in the last day, ordered by kickoff in Eastern time. Matched odds
events without a usable line or model are shown as NO LINE or NO MODEL but are
not added to the paper log until a projection is available. Matching uses
normalized team names, including bookmaker mascot suffixes, and kickoff
proximity; unmatched or ambiguous games are skipped. Games with an unconfirmed
kickoff time are also skipped. CFBD and
bookmakers sometimes use different school names, and API
access tiers, quotas, missing prices, or unavailable stats can reduce coverage.
Empty API responses and HTTP status codes are noted in the report without
exposing API keys.

An optional `data/manual_slate.csv` supplements missing Odds API events:

```csv
commence_time_et,away_team,home_team,open_total,close_total,spread
2026-12-19 15:30,Away Team,Home Team,52.5,51,-3.5
```

Use an ISO date and time in Eastern time (or include an explicit UTC offset to
disambiguate a DST transition). The spread is from the home team's perspective.
Open total is required; leave close total blank to use the open as the current
line, and leave spread blank if unknown. Rows must uniquely match a CFBD game
by teams and kickoff; ambiguous, invalid, and unmatched rows are reported and
skipped. A matching live Odds API event takes precedence. Manual games use the
same model, roster adjustments and guardrails; without usable team models they
appear as NO MODEL and are not logged. Manual games remain visible in the
report outside the normal slate window. Existing locked records and pregame
records from a different bookmaker are preserved, not replaced by manual lines.
Commit the CSV to the repository if the scheduled workflow should read it.

## Model

The raw model is a transparent heuristic, not official CFBD SP+ or EPA
predictions. For each completed game with advanced stats, the team index is:

```
28 + 12*(offensive PPA + defensive PPA allowed)
   + 10*(offensive success + defensive success allowed - 0.8)
   + 2*(offensive explosiveness + defensive explosiveness allowed - 2.4)
   + 0.08*(offensive plays - 70)
```

The last three terms are omitted when their inputs are unavailable. Each
observation is opponent-adjusted by subtracting 25% of the opponent's mean
index minus 28. The prior is `28 + 0.25*(previous season SP+ offense rating +
defense rating) + 3*(returning percent PPA - 0.5)`; the last term is omitted
if unavailable. Previous-season SP+ is a preseason proxy because the CFBD SP+
endpoint does not expose a preseason snapshot. Current-season returning
production supplies continuity. With fewer than four games played, use 50%
prior and 50% current index; with no observations use the prior.
If the prior is missing at this stage, no projection is made. At four or more,
use 65% full-season adjusted mean and 35% last-four adjusted mean; if fewer
than four advanced observations are available, do not project that team.
The model uses available per-game advanced team statistics (PPA, success,
explosiveness, plays as a pace proxy), not an official opponent-adjusted CFBD
rating. It sums the two team indices and the roster adjustment for raw total.
The projection is `0.75 * first observed total + 0.25 * raw total`.
Main edge is projection minus the latest observed total, and the buy-down
comparison uses `current total - 3`. The buy-down is hypothetical unless the
same bookmaker offers that exact alternate over; pricing is not evaluated.

## Roster and guardrails

Replace the example year 2099 rows in `data/roster_adjustments.csv`. Use exact
CFBD team names and the current season. Active statuses are `OUT`, `DOUBTFUL`,
`OPT_OUT`, `TRANSFER`, and `COACH_OUT`; remove or change a row when no longer
active. Set `point_adj` per player (for example -6 for a starting QB and -1.5
for WR1/RB1). Use `QB` only for a missing starting QB, `WR1` or `RB1` for key
skill players, and `DEF`, `DL`, `LB`, `DB`, `CB`, or `S` for defensive
starters. Two or more defensive starters out on a team automatically add 1.5
points. Use `COACH`, `OC`, or `HC` or status `COACH_OUT` for departed
play-callers. The total adjustment is capped between -12 and +6.

Portal entries from CFBD flag `PORTAL_REVIEW` for affected origin teams, but
do not establish a starter, current availability, or a point impact. Check
entries manually and add verified departures to the CSV. CFBD's documented
API does not provide an injury feed; manually maintain injuries in the CSV.
The model does not assume that missing weather means calm weather; weather
may be unavailable, and a missing spread cannot be checked.

Blocking flags: `QB_OUT`, `COACH_OUT`, `ANTI_STEAM` (first-to-current drop
at least 1.5), `BLOWOUT` (absolute spread at least 21), `HIGH_WIND` (outdoor
CFBD weather wind at least 18 mph), `GAME_LOCK`. `PORTAL_REVIEW` is
informational. Unblocked edges >=3.5, >=2.5, and >=1.5 are TOP PRIORITY,
STRONG LEAN, and LEAN respectively; otherwise PASS. Thresholds use unrounded
edge. Locking adds `GAME_LOCK` but preserves the original pregame tier.

## Paper log and limitations

The first observed pregame line is called open; the latest observed pregame
line is called close once locked. Neither is necessarily the true market open
or close. All observations for a game use the same bookmaker; if it vanishes,
the last observation is preserved. At the earlier of the recorded and current
scheduled kickoff, the projection, tier and lines are frozen. The final
score and W/L/P are filled when CFBD marks a game completed; ties push.
Manual entries first processed after kickoff are marked `RETROSPECTIVE` and
locked immediately. They use currently available CFBD statistics and roster
data, which may include information from after kickoff. Their results are
shown but excluded from the paper record. Otherwise, results count every locked
non-PASS selection against its frozen main and hypothetical buy-down lines.
They do not model execution, price, or stake. API outages
or missing secrets preserve existing records; a stale line may be shown until
the next successful refresh. Keep the CSV when deploying or paper history is
lost.

## ESPN performance report

Run `python grade_cfb.py` from a full Git checkout (use `git fetch --unshallow`
if necessary). It reconstructs published decisions from the first-parent
history of `results/README.md` and compatible CSV snapshots under `data/` and
`results/`. A publication must precede kickoff; later PASS decisions cancel
earlier picks, and retrospective entries are excluded. History before the
repository's first available snapshot cannot be recovered. The ledger
`data/cfb_settled_log.csv` includes pending selections as well as ESPN-graded
WIN, LOSS, and PUSH results. Only the main recommended total is graded, not
the hypothetical buy-down. A missing or ambiguous ESPN match remains pending;
an ESPN request failure stops the run instead of publishing partial results.

`results/CFB_PERFORMANCE.md` breaks down the current season (August 1 onward)
by tier. The latest slate is the Monday–Sunday week containing the most recent
graded game; the last seven days include today in Eastern time. Win percentage
is wins divided by wins plus losses, excluding pushes. Future, unfinished, and
unmatched selections do not count.

The `grade-cfb.yml` workflow can be run manually and runs at 8:35 AM Eastern.
Its 12:35 and 13:35 UTC schedules cover daylight and standard time; the
schedule for the other offset exits without grading. It needs no API keys and commits the
ledger and report to the checked-out branch. GitHub scheduled runs can be
delayed; Actions must be enabled with contents-write permission.
