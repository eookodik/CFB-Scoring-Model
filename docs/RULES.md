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

Baseline team scores blend 65% continuous efficiency projection with 35%
market-implied team points from the selected FanDuel/DraftKings total and home
spread: home `(total - spread) / 2`, away `(total + spread) / 2`.
Without a spread, the market total is split in the continuous model's scoring
proportions. Roster and weather adjustments are then applied symmetrically.
For SMU, Texas, USC, Miami, Utah, and Georgia with market-implied points of at
least 22, the final score is floored at the greater of 22 and implied points
minus 7.5. This heuristic guardrail is disabled only when that team's QB1
and a high-share RB/WR are both confirmed unavailable; questionable players
do not disable it. These weights and floors are not empirically validated.

## Availability and weather

An unavailable starting QB's replacement is tier 1 with at least five starts,
or at least 80 attempts and a TD/INT ratio of at least 1.25. In postseason
games its adjustment is -1.5 points. Tier 2 has at least four recruiting stars
or a top-150 rank; its -2.0 base receives +1.5 explosive upside. Other
replacements use -3.5. Recruiting data does not establish a player's class;
the model treats a blue-chip replacement as tier 2 when class data is absent;
when `repl_class` is supplied, bowl tier 2 requires freshman or sophomore
(including redshirt) class.
Regular-season adjustments remain -2.0, -3.0 plus 1.5, and -5.0 respectively;
relief YPA of at least 7.5 also qualifies for regular-season tier 2. Unknown replacement
information currently falls into tier 3; that is an assumption, not evidence
that the replacement lacks talent. Legacy `point_adj` values do not set QB
penalties, and a QB absence alone does not determine the decision.

For a ruled-out RB or WR with a touch or target share of at least 25%, the
offense loses 1.5 to 2.5 points based on share. Each missing starting
CB, S, EDGE, or LB adds 1.5 points to the opposing offense in postseason,
capped at 6.5; regular-season CB, S and EDGE absences add 1.2, capped at 5.5.
Manual defensive entries are assumed to be starters unless `starting_db` is
`no`; ESPN additions require a verified starter.
In postseason, a favorite of at least 14 points facing these defensive absences
receives an additional boost of 0.5 points per missing starter (up to four),
multiplied by one plus its above-average pace ratio and explosive rate above
12%, capped at 2.5. These are heuristic adjustments, not calibrated estimates.
Manual `INJURY` entries are treated as unavailable; questionable or doubtful
players are not treated as ruled out.

The collector joins ESPN's public league injury JSON to ESPN rosters and
explicitly ranked depth-chart starters. It falls back to event-summary
injuries for missing or incomplete team data or if the league feed fails.
Incomplete feed and roster data are reported in collection logs. ESPN does not reliably supply opt-outs,
starter status, replacement recruiting pedigree, career starts, or skill
shares; maintain verified manual data and check warnings. An empty feed is
not proof that all players are available.
The team news API's headlines, descriptions, and summaries are also scanned for
named opt-outs, transfer portal departures, missed bowls, and players who will
not play or are out. Reports must name the player in the same clause as the
absence; speculative and negated absences are ignored. Starter status must
come from the depth chart, an explicit starter description in the article, or
an existing manual entry. Players absent from the roster must also have explicit
team attribution in the starter description. Dated articles are limited to the 30 days before
kickoff. Unverified starter reports produce collection warnings, not invented
roster adjustments. A verified starter without a known skill share is flagged
but does not receive an invented high-share RB/WR penalty.

CFBD venue records provide coordinates and indoor/outdoor status. For known
outdoor venues, Open-Meteo's UTC kickoff-hour forecast reduces the total by
0.35 points for each mph above 12, 1.5 points when precipitation probability
is at least 50%, and 1 point below 30°F. Indoor games are exempt. Unknown
venues or unavailable forecasts are reported and receive no weather
adjustment; the available venue dataset is not a guarantee of complete bowl
or stadium coverage.

## Lines, grades, and tracking

Odds API requests are restricted to FanDuel and DraftKings. The event's
`/events/{event_id}/odds?markets=alternate_totals&bookmakers=fanduel,draftkings`
response must contain an Over 2.5 to 3.5 points below that same bookmaker's
paired main total, at -165 or better with a valid American price. Each offer
is evaluated with its own book's main total and spread, alongside the continuous
efficiency, pace, roster, and weather inputs. Qualifying PLAY offers take
precedence over PASS offers; otherwise the offer closest to a 3-point buy-down
is selected across the two books, with ties using the better price.
An old alternate becoming too expensive does not veto the game: another offered
line in the window can qualify. Market steam is not an independent veto.
If no qualifying offer has synced, main total
minus 3 is displayed as an unverified fallback and the decision is PASS.
No odds or price-based edge are invented for the fallback.
An unavailable or malformed response is marked unverified,
not as proof that no offer exists; stale pregame plays are invalidated.
When the current model cannot be refreshed, prior projections are retained in
the market log but hidden from the published slate.
Manual lines have no alternate price. Low projections remain
Over evaluations and can only be marked PASS, never Under picks.

Win probability is a normal probability with a 13.5-point standard deviation
around the final projection at the selected line (or fallback buy-down).
Edge is win probability
minus the price's implied probability. TOP PRIORITY requires at least 58%
win probability and 6 percentage points of edge; STRONG LEAN requires at
least 55% and 3.5 points. LEAN requires at least 55% and strictly positive
edge. All others are PASS. Cancelled or postponed games
are PASS. Missing data can prevent evaluation; it is not evidence that an
unreported player or venue has no effect.

Pregame snapshots freeze at kickoff. New-model results are graded against the
selected Over buy-down. `results/history_log.csv`
appends distinct observations and later outcomes; `results/daily_slate.json`
contains the observed slate and any additional games evaluated in that run.
`data/daily_locks.json` preserves each game's first verified pregame PLAY entry
line, price, bookmaker, main total, and timestamp. This is an immutable entry
record, not an unconditional decision override. Current decisions still require
a currently verified offer, positive edge, and at least 55% win probability;
new starter absences and weather are included in every refreshed projection.
Original entries remain separate from current evaluations in the JSON's
`original_entry` and beneath the current pick in the table. They survive
subsequent PASS decisions and unavailable market data.
The README shows only unstarted games, separating the Eastern calendar day's
games from future games within 72 hours. Its scorecard includes graded PLAY
and PASS observations, excludes retrospective entries, and seeds historical
plays from `data/cfb_settled_log.csv`. Legacy records were graded against
their original main totals and may not be directly comparable with new
buy-down decisions. Existing Under snapshots are shown as Over PASS entries
at the main line without carrying forward Under prices or edges. JSON
`buy_down_line` includes the fallback for current-model rows; check
`alternate_available` and `odds` before treating it as a quoted offer.
Reasons contain only a weather/indoor tag and confirmed key absences, or
`No official report` when no key absences are confirmed. Non-CFP bowls have
no mandatory official availability report; an empty injury feed never
establishes full starters. Missing-feed warnings remain in the collection log.
README reasons are limited to two compact lines and do not repeat projections,
lines, odds, probabilities, or edges already shown in their columns.
