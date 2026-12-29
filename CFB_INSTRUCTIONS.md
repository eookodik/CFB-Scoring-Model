# College football totals pipeline

This is an experimental **paper-tracking** model, not betting advice. It is not
calibrated or backtested. No money or odds prices are tracked.

## Setup and operation

Create repository Actions secrets `CFBD_API_KEY` and `ODDS_API_KEY` from
[CollegeFootballData](https://collegefootballdata.com/) and
[The Odds API](https://the-odds-api.com/). Enable Actions write permissions.
`collect.yml` runs daily at 10:13 AM and 4:13 PM America/New_York (including DST),
and can be run manually with `workflow_dispatch`. Scheduled workflows run on
the default branch; the manual run writes to the selected branch. The Odds API
charges quota for both main markets and per-event alternate markets. Both
requests are restricted to FanDuel and DraftKings.

After successful publication on `main`, collection dispatches `model-updated`
to `eookodik/Cross-Sport-Parlay-Builder`, even when the report did not change.
Configure the `GH_PAT` Actions secret with access to that repository and
permission to dispatch workflows (fine-grained token: Contents read and write).
The automatically generated `GITHUB_TOKEN` is normally limited to this
repository; if no cross-repository token is available, dispatch failure is
reported as a warning. A configured `GH_PAT` that fails causes the step to fail.
Manual runs on other branches do not dispatch. GitHub may delay or drop
scheduled runs, even at off-peak minutes.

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
The projection is `0.75 * first observed total + 0.25 * (sum of team indices)
+ roster adjustment + style adjustment`, so availability and style changes
apply in full after blending. The raw total remains the baseline team indices
plus roster adjustment.
Main edge is projection minus the latest observed total, and the buy-down
comparison uses `current total - 3`. The buy-down is hypothetical unless the
same bookmaker offers that exact alternate over; pricing is not evaluated.

The complementary style adjustment uses CFBD play-by-play for each team's last
five completed games before the earlier of collection and kickoff, including
the previous season when necessary. Games starting less than six hours before
that cutoff are excluded. Scrimmage plays are CFBD's rush, pass reception,
incompletion, interception, sack and rushing/passing touchdown types; the
explosive rate is the fraction gaining at least 20 yards. Red-zone TD rate is
the fraction of offensive drives with a play at 1–20 yards to goal that
produce a rushing or passing touchdown; extra-point and two-point plays do not
count as entries. Pass-defense leakage is the fraction of opposing pass plays
gaining at least 20 yards.

For each offense against the opposing defense, compute
`score = ((explosive_rate - .10)/.05 + (red_zone_TD_rate - .60)/.20 +
(pass_explosives_allowed - .10)/.05) / 3`; clamp score to [-1, 1] and multiply
by 1.25. Sum both matchup scores for a maximum adjustment of ±2.5 points.
These are uncalibrated heuristic thresholds, not a backtested edge. The report
and log show the adjustment separately; if five games or their play-by-play
are unavailable, it is omitted and the report notes the missing data. CFBD
play-by-play requests consume API quota.

## Roster and guardrails

Maintain `data/roster_adjustments.csv` using exact CFBD team names and the
current season. Active statuses are `OUT`, `DOUBTFUL`, `OPT_OUT`, `TRANSFER`,
`PORTAL`, `INJURY`, and `COACH_OUT`; remove or change a row when no longer
active. Enter verified missing starters or significant contributors. Use `QB`
for quarterbacks; the optional `starting_qb` column defaults to `yes`, and must
be set to `no` for a missing co-QB or backup when the starting QB is active.
Set `point_adj` to -6 for a newly missing starting QB, typically
-1 to -1.5 for offensive skill/OL starters, and +0.75 to +1.5 for defensive
starters (including CB, EDGE, DL, LB and S). Values are explicit estimates,
not inferred from position; use a different estimate when warranted.
The optional `games_missed_prior` column defaults to zero. At three or more
prior missed games a player's listed adjustment is fully discounted, including
values already described as baked in; the starting-QB flag still applies. The
explicit high-upside QB replacement adjustment is not discounted.
`STARTER_OUT` is informational (including missing significant contributors) and the report shows the net roster
adjustment, including coaching. Use one `COACH`, `OC`, or `HC` row or a
`COACH_OUT` status per coaching change, with -1.5 for a departed play-caller or
-0.5 for an internally promoted offensive coordinator/QB coach. Do not enter
both the departure and replacement as separate coaching changes. Coaching
adjustments are not discounted by games missed. The total adjustment is capped
between -12 and +6. The collector reads ESPN's league injury JSON and joins it
to matched teams' rosters and depth charts. It merges a matching manual player
and adds another player only when the chart explicitly identifies the player
as a starter; otherwise it reports the uncertainty. If the league feed fails,
the collector tries structured game-summary injury arrays. ESPN may omit
opt-outs, transfers, starter designations, or injuries, so maintain verified
roster departures manually as well. A missing feed is reported and is not
evidence that all starters are available.

For a questionable QB, use status `QUESTIONABLE` and enter the desired
`point_adj`. The adjustment is applied without a blocking flag; an informational
`QB_QUESTIONABLE` flag is shown. Before applying it, the model checks ESPN's
game-specific roster during collection. It removes only that questionable
row's adjustment when a uniquely matched pregame event explicitly lists the
same named player as both active and a starter. A depth chart or season roster
alone does not confirm game availability. Unavailable, ambiguous, or incomplete
ESPN data leave the adjustment in place and generate a notice. Other statuses,
including confirmed `OUT` and `DOUBTFUL`, are never overridden. Because
collection runs only twice daily unless manually triggered, trigger it again
before kickoff for the latest available verification.

The model retrieves venue coordinates and indoor status from CFBD `/venues`.
For outdoor games it requests the Open-Meteo UTC kickoff-hour temperature,
wind, gusts and precipitation probability, with Fahrenheit and mph units.
Indoor games are exempt. Forecasts are not historical weather; past manual
games, missing venues, or unavailable/out-of-range forecasts are reported
as unavailable and receive no weather adjustment. CFBD venue coverage and roof
classification are not independently guaranteed. A missing spread cannot be
used to qualify for the explosive-secondary boost.

Blocking flags: `QB_OUT`, `ANTI_STEAM` (first-to-current drop
at least 1.5), `BLOWOUT` (absolute spread at least 21), and
`GAME_LOCK`. Outdoor weather subtracts 0.35 points per mph above 12, 1.5
points for precipitation probability of at least 50%, and 1 point below 30°F.
`COACH_OUT` and `STARTER_OUT` are
informational. Unblocked edges >=3.5, >=2.5, and >=1.5 are TOP PRIORITY,
STRONG LEAN, and LEAN respectively; otherwise PASS. When the exact buy-down
over is offered and the main edge is nonnegative, buy-down edges >=4.5 and
>=3.5 also qualify for TOP PRIORITY and STRONG LEAN respectively. A
`BUY-DOWN` flag marks tiers raised by the alternate line. Thresholds use
unrounded edges. Locking adds `GAME_LOCK` but preserves the original pregame tier.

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

## Matchup script filters

Live picks apply these before tiering; the live run has no backtest dependency, and
profile/filter failures are logged and skipped so `results/README.md` is always written.

- `BLOCKED_GRINDER`: both defenses <= 22.5 PPG (season or last 5) or <= 0.75 takeaways/game;
  or combined pace < 2.20 plays/min with average explosive rate < 11.0%.
- `BLOCKED_RUN_CLOCK`: spread >= 14 with an underdog success rate < 38% or an unqualified backup QB.
- For an absent starting QB, `repl_games_started`, `repl_pass_attempts` and
  `repl_td_int_ratio` (or `repl_tds`/`repl_ints`) define a verified starter at
  6 starts, 120 attempts and 1.20 TD/INT. A replacement with fewer than 6 starts
  qualifies as high upside with `skill_ol_intact_pct >= 75` and either
  `repl_stars >= 5`, `repl_recruit_rank <= 100`, or
  `repl_ypa >= 7.8`, `repl_completion_pct >= 62`, `repl_td_int_ratio >= 1.5`,
  and `repl_pass_attempts >= 25`. Enter these optional columns in
  `data/roster_adjustments.csv`; they are not supplied by ESPN injuries.
  Verified starters have no QB adjustment. High-upside backups are adjusted
  -1.5 points, or -3.0 if `starter_pass_ypg >= 275` or is unknown.
  Other replacements are blocked as `BLOCKED_LOW_CEILING_QB` (including
  unverified profiles) unless the opposing offense earns the boost below.
- `BLOCKED_TWO_SIDED`: a team projects below 17.5 points (14.0 is the floor when a chunk boost applies).
- `CHUNK_BOOST`: explosive rate >= 14.5% or >= 8.2 YPA vs a defense missing >= 2 starting DBs
  (roster rows with DB/CB/S/FS/SS positions) adds +2.5 to +4.0,
  requires a verified or high-upside replacement QB (or no recorded starting-QB absence)
  and spread < 17.5.

Tags appear beside the flags in the report. "Defenses allow <= 0.75 turnovers" is read as takeaways.
`results/daily_slate.json` contains the same visible slate, with numeric unavailable
values as `null`; unavailable over prices are not invented. The workflow commits it
alongside the Markdown report and paper log.
