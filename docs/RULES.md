# College football totals methodology

The model is an uncalibrated heuristic for paper tracking, not betting advice.
Its probabilities are not validated forecasts.

## Efficiency and pace

CFBD completed regulation drives supply per-game offensive points per drive
(the change in the offense's score during its drives), yards per play, plays,
and drives. Each game's PPD and YPP are adjusted for the opponent's season
defensive or offensive average relative to the league average. Each team's
offensive and defensive indices blend 60% of the season average with 40% of
the latest four available games. Games within six hours of collection are
excluded. Missing or unusable drive data can leave a team without a model.

For each matchup, the offensive and opposing defensive indices are multiplied
relative to their league means. Expected team points are matchup PPD times
league drives, times `0.5 + 0.5 * matchup YPP / league YPP`. Both scores are
then scaled by combined team plays per game divided by twice the league
average team plays per game. Recent explosive rates are computed from
scrimmage plays in up to four games: passes of at least 20 yards and runs of
at least 10 yards. The score multiplier adds the offense's explosive rate
and opponent's rate allowed, each relative to a 12% baseline; missing rates
contribute no adjustment.

## Availability and weather

An unavailable starting QB's replacement is tier 1 with at least five starts,
or at least 80 attempts and a TD/INT ratio of at least 1.25; its adjustment is
-2.0 points. Tier 2 has at least four recruiting stars, a top-150 rank, or
relief YPA of at least 7.5. Its -3.0 adjustment receives a separate +1.5
explosive-upside adjustment. Other replacements use -5.0. Unknown replacement
information currently falls into tier 3; that is an assumption, not evidence
that the replacement lacks talent. Legacy `point_adj` values do not set QB
penalties, and a QB absence alone does not determine the decision.

For a ruled-out RB or WR with a touch or target share of at least 25%, the
offense loses 1.5 to 2.5 points based on share. Each missing starting
CB, S, or EDGE adds 1.2 points to the opposing offense, capped at 5.5.
Manual `INJURY` entries are treated as unavailable; questionable or doubtful
players are not treated as ruled out.

The collector joins ESPN's public league injury JSON to ESPN rosters and
explicitly ranked depth-chart starters. It falls back to event-summary
injuries for missing or incomplete team data or if the league feed fails.
Incomplete feed and roster data are reported in collection logs. ESPN does not reliably supply opt-outs,
starter status, replacement recruiting pedigree, career starts, or skill
shares; maintain verified manual data and check warnings. An empty feed is
not proof that all players are available.

CFBD venue records provide coordinates and indoor/outdoor status. For known
outdoor venues, Open-Meteo's UTC kickoff-hour forecast reduces the total by
0.35 points for each mph above 12, 1.5 points when precipitation probability
is at least 50%, and 1 point below 30°F. Indoor games are exempt. Unknown
venues or unavailable forecasts are reported and receive no weather
adjustment; the available venue dataset is not a guarantee of complete bowl
or stadium coverage.

## Lines, grades, and tracking

Odds API requests are restricted to FanDuel and DraftKings. Every game is
evaluated only as an over at the main total minus 3 points, regardless of the
projection. The exact over alternate and its American price must be available
from the same bookmaker; otherwise the price and edge are unavailable and the
decision is PASS. Manual lines have no alternate price. Low projections remain
Over evaluations and can only be marked PASS, never Under picks.

Win probability is a normal probability with a 13.5-point standard deviation
around the final projection at the target line. Edge is win probability
minus the price's implied probability. TOP PRIORITY requires at least 58%
win probability and 6 percentage points of edge; STRONG LEAN requires at
least 55% and 3.5 points. All others are PASS. Cancelled or postponed games
are PASS. Missing data can prevent evaluation; it is not evidence that an
unreported player or venue has no effect.

Pregame snapshots freeze at kickoff. New-model results are graded against the
selected Over buy-down. `results/history_log.csv`
appends distinct observations and later outcomes; `results/daily_slate.json`
contains the observed slate and any additional games evaluated in that run.
The README shows only unstarted games, separating the Eastern calendar day's
games from future games within 72 hours. Its scorecard includes graded PLAY
and PASS observations, excludes retrospective entries, and seeds historical
plays from `data/cfb_settled_log.csv`. Legacy records were graded against
their original main totals and may not be directly comparable with new
buy-down decisions. Existing Under snapshots are shown as Over PASS entries
with the Over target and without carrying forward Under prices or edges.
