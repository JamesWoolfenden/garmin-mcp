# Sprint task: pro-cyclist features

**Goal:** make the app useful for planning and fuelling a long, structured build, with the London to Barcelona supported tour (starts 2 May 2027, about 1,400 km and 16,000 m) as the target.

**Why now:** the app already collects the data (Garmin power, HR, HRV, sleep, weight, food log, weather) and computes training load. What is missing is the analysis that turns it into decisions: how fit am I, what should I do this week, what should I eat on the bike.

**Starting point (already in the code):**
- FTP is read from Garmin (`backend/main.py`, `get_cycling_ftp`) and feeds the training-load series.
- Training load / form is exposed to the Ask tab as `get_training_load`.
- Weather, courses, HRV, weight, food log, ride fatigue and bike fit analysis exist (the last two are MCP-only).
- Training goal is stored on the profile (`goal_context`).

## Scope, in delivery order

### 1. Power curve and FTP tracking (do first)
Best average power for 5 s, 1 min, 5 min, 20 min and 60 min, from ride power data.

Acceptance criteria:
- [ ] A power-curve endpoint and an Ask-tab tool return best efforts per duration for a date range, with the ride each came from.
- [ ] Compares the current 90 days with the previous 90 days and reports the change per duration.
- [ ] Reports W/kg using the latest weight (falls back to watts only when there is no weight).
- [ ] FTP estimate from recent efforts (20 min x 0.95) shown next to the Garmin FTP, with a note when they differ by more than 5%.
- [ ] Rides without power data are skipped and counted, not treated as zero. Power dropouts are not averaged in as zeros (see commit `2215abd` for the same problem with heart rate).
- [ ] UI: a power-curve view in the app and the number in the Ask tab answers.
- [ ] Tests cover the real calculation with fixtures, including a ride with dropouts and a ride with no power.

### 2. Periodised plan toward the tour
Acceptance criteria:
- [ ] The profile accepts a list of target events (name, date, priority), not only the single goal.
- [ ] A plan of base, build, peak and taper blocks is generated backwards from the A event, with weekly hours and load targets.
- [ ] Weekly actual load is compared with the plan, and the Ask tab can say whether the week is on track.
- [ ] The plan adjusts when a week is missed or when load balance (form) says to back off.
- [ ] Includes back-to-back long days in the final build, since the tour is multi-day.

### 3. Per-ride fuelling
Acceptance criteria:
- [ ] For a planned or past ride, recommend carbohydrate per hour, fluid and sodium from duration, intensity and temperature.
- [ ] Compare with what was logged during the ride and say the shortfall.
- [ ] Scales with ride length (a 6 hour day is not a 1 hour day).

## Later (not this sprint)
Daily readiness call (sleep, HRV, resting HR, load balance in one go/back-off answer); workout builder pushing to the head unit; decoupling and variability index on long rides; heat and altitude acclimation; component mileage; coach read-only share link.

## Out of scope
New data sources beyond Garmin; coach accounts; native mobile app.

## Risks and open questions
- **Data quality:** power dropouts and missing power meters. Mitigation: skip and count, as above.
- **Garmin API limits:** the power curve needs per-second data for each ride. Check how much this costs per request against Cloud Run's 60 s proxy limit and cache results per ride.
- **Plan realism:** generated plans are advice, not coaching. State the assumptions in the answer.
- **Model drift:** the Ask tab follows the newest Claude model automatically (`latest_model`), so answers about plans can change when a new model ships. Pin with `MODEL_SONNET` if that matters.

## Definition of done
Tests pass in CI, the feature works in the deployed app, the README documents the new tools and endpoints, and each item has been used on real ride data.
