# Zwift integration ideas

Status: proposal (business-analyst view), not a commitment. Nothing here is implemented.
Written 2026-12-06 against `main` at `dd41d70`.

Rider goal (from `docs/sprint-pro-cyclist-features.md`): London to Barcelona supported tour, starts 2 May 2027, about 1,400 km and 16,000 m. Winter indoor riding is where most of the base and build blocks will happen, so indoor/Zwift rides must be first-class in load, power curve, plan and fuelling.

## 1. What we can and cannot get from Zwift

### Verified facts (with sources)

| Fact | Source |
|---|---|
| Zwift has no public developer API. Access is partner-only (for example TrainingPeaks, TriDot, WTRL); small developers report partner requests going unanswered. Zwift staff said a developer API was "being considered". | [Zwift forum: request for semi-public API](https://forums.zwift.com/t/request-to-release-zwift-semi-public-api/575162), [forum: partnership request, no reply](https://forums.zwift.com/t/training-api-partnership-request-fit-pa-survey-submitted-7-oct-no-reply/672347), [ZwiftInsider on TriDot API](https://zwiftinsider.com/?p=108349) |
| Zwift's Training API (structured workouts) is application-only for approved partners. | [apis.io Zwift entry](https://apis.io/providers/zwift/) (third-party summary, treat as indicative) |
| Zwift's Terms of Service and EULA forbid reverse engineering the platform or bypassing access controls. Bots need written permission from Zwift. | [Zwift ToS](https://www.zwift.com/ca/p/terms), [EULA](https://support.zwift.com/en_us/end-user-license-agreement-rymuiTZr), [ToS FAQ](https://support.zwift.com/en_us/zwift-terms-of-service-faq-S11VRRTV.md) |
| Zwift natively links to Garmin (post activities) and Strava (post activities); past activities may import on connect, otherwise upload the `.fit` manually. | [Zwift and Third-party Platforms](https://support.zwift.com/en_us/zwift-and-third-party-platforms-SypU0LdVr.md) |
| Garmin imports Zwift rides as a "virtual cycling" type. The Zwift FIT carries power and HR. Zwift's virtual elevation is not what a watch records. | [Zwift forum: activity type](https://forums.zwift.com/t/zwift-workout-to-garmin-change-activity-type/592296) |
| Zwift to Garmin sync is intermittent; some users see zeroed speed/NP/energy in ERG rides, and have to upload by hand. | [Zwift forum: sync issues](https://forums.zwift.com/t/new-garmin-synching-issues/637909?page=2), [Garmin forum](https://forums.garmin.com/apps-software/mobile-apps-web/f/garmin-connect-web/242639/zwift-sync-failed-occasionally) |
| Users who also have Garmin push to Strava get duplicate activities. | [Garmin forum](https://forums.garmin.com/apps-software/mobile-apps-web/f/garmin-connect-mobile-ios/270710/my-garmin-connect-account-is-failing-to-share-my-zwift-activities-with-strava-despite-my-connect-staying-it-is-connected) |
| Third-party tools that read Zwift directly (for example Sauce) use reverse-engineered private endpoints. | apis.io entry above (secondary source) |

### Assumptions (not verified, check before building)

- Garmin's activity JSON for a synced Zwift ride has `typeKey == "virtual_ride"`. The repo already assumes this (`garmin_core.py:51`, `backend/main.py:582`), but `tests/test_balance_kcal_basis.py:108` uses `"virtual_cycling"`. Confirm against one real ride.
- Whether the Garmin copy keeps Zwift's route name, workout name, ERG flag, or virtual elevation. I could not find a source. The real FIT file (`get_activity_fit`) is the way to find out.
- Whether Zwift FIT files expose route or workout in developer messages. Unverified; inspect a file.
- Whether the user's Zwift is linked to Garmin automatically or by manual upload. Ask (section 4).

### What this means

We cannot legitimately get anything from Zwift directly. No public API, ToS forbids unofficial access, and partner access is not realistic for a one-person app. Legitimate routes are: (a) the Zwift ride as Garmin already syncs it, (b) a manual FIT upload by the user, (c) Strava as a second source (the user has Strava MCP access; Strava is an official partner API).

### Key insight: most value is already in Garmin sync

How the app treats Zwift rides today (read from code and tests):

| Concern | Today | Verdict |
|---|---|---|
| Activity type | `_is_cycling_activity` (`backend/main.py:582`) and `_training_load_series` (`garmin_core.py:676`) explicitly accept `virtual_ride`. `get_weekly_trends` counts it (tests/test_weekly_trends.py). | Handled |
| Training load (CTL/ATL/TSB) | Zwift rides count, power-based when avg power and FTP exist (`tests/test_training_load.py:57`). | Handled |
| Calorie balance double counting | Balance uses Garmin daily `activeKilocalories`, never per-activity kcal, so a Zwift ride is not added twice. Manual entries get a `possible_duplicate` flag. | Handled |
| Watch recording plus Zwift upload of the same session | `_dedup` (`garmin_core.py:12`) merges overlapping activities by time interval. | Handled, but picks one record; which one wins is worth checking (HR-from-watch vs power-from-Zwift) |
| Elevation | Elevation gain from a Zwift ride is virtual or absent. Nothing in the app distinguishes it. It would pollute any "metres climbed toward 16,000 m" figure. | Gap |
| GPS | No GPS on indoor rides; weather/route features presumably skip. Not explicitly handled. | Gap (minor) |
| Power curve (sprint item 1) | Not built yet. Zwift rides are the best source of clean, controlled power. If the curve filters on cycling type markers like `get_bike_fit_analysis` does (`garmin_mcp.py:687`, which excludes `virtual_ride`), it would silently drop them. | Risk to plan now |
| Bike fit analysis | Excludes `virtual_ride` (`garmin_mcp.py:687`). Probably right: indoor position differs. Undocumented. | Document |
| HR dropouts | Zwift ride already hit the avg-HR dropout bug (`tests/test_hr_dropout.py:63`). Fixed. | Handled |
| Indoor/ERG awareness | Nothing knows a ride was ERG or indoor. Fuelling (temperature) and fatigue (position drift) would mis-model it. | Gap |

Conclusion: roughly 80% of the value (load, weekly volume, power for the curve, FTP) comes from Garmin-synced Zwift rides and needs no Zwift connection. The work is making indoor rides a first-class citizen, not building a connector.

## 2. Candidate features

Effort S/M/L; risk is delivery or compliance risk. "Zwift connection" = needs any link to Zwift itself.

| # | Story | User value for the tour | Data needed | Effort | Risk | Zwift connection? |
|---|---|---|---|---|---|---|
| 1 | As a rider, I want indoor/virtual rides flagged (`indoor: true`) in every ride list and tool so answers do not treat them as outdoor rides. | Ask tab can say "3 of your 5 rides this week were indoor". | `typeKey == virtual_ride` (and `indoor_cycling`) already in activity JSON | S | Low | No (Garmin handling) |
| 2 | As a rider, I want virtual elevation excluded from my climbing total so my progress toward 16,000 m is honest. | Tour is climb-heavy; inflated climbing hides a real deficit. Zwift climbing is still useful as separate "virtual climbing". | `elevationGain` plus type | S | Low | No |
| 3 | As a rider, I want Zwift rides included in the power curve and FTP estimate, with an option to filter indoor-only vs outdoor-only. | Indoor efforts are cleaner and repeatable, so FTP trend over winter is most trustworthy. Pairs with sprint item 1. | Ride power streams via FIT (already used by `get_activity_fit`) | S on top of the power-curve sprint (design decision, not new code) | Low (but see ERG caveat in 4) | No |
| 4 | As a rider, I want structured/ERG sessions recognised so a flat-power ERG block is not read as a poor 20-minute test or as fatigue drift. | Avoids false FTP drops and false "fade" findings. | FIT file fields (sub_sport, workout name or step data) if present; otherwise infer from power variability | M (needs a real FIT inspection first) | Medium: depends on what Zwift writes (unverified) | No, if the Garmin copy preserves the data; otherwise a FIT upload |
| 5 | As a rider, I want an indoor-aware fuelling recommendation (no wind, hotter, higher sweat rate, no carry limit). | Winter base block has long indoor sessions; fluid and sodium needs differ from outdoors. | Indoor flag plus duration, intensity; temperature unknown indoors, use a fixed indoor assumption | S-M, pairs with sprint item 3 | Low | No |
| 6 | As a rider, I want the plan to say how many indoor vs outdoor hours to do each week (and a back-to-back weekend of long outdoor rides before the tour). | Long indoor rides do not train the saddle time, hands, and position the tour needs. | Plan (sprint item 2) plus indoor flag | M | Low | No |
| 7 | As a rider, I want to upload a Zwift FIT file directly when Garmin sync fails. | Sync is known to be flaky, so a missed ride means wrong load. | New upload endpoint, FIT parsing (code exists in `garmin_core`) | M | Medium: it duplicates Garmin if sync later succeeds, so needs dedup and per-user storage | Manual file only (no Zwift API) |
| 8 | As a rider, I want to see my Zwift rides via Strava when Garmin is missing them. | Same gap as 7, with an official API. | Strava API (official, OAuth) | L | Medium: new auth flow, new data source (sprint doc lists new data sources as out of scope), third dedup layer | Indirectly (Strava gets Zwift directly) |
| 9 | As a rider, I want workouts pushed to Zwift (workout builder). | Would let the plan produce rideable sessions. | Zwift Training API | L, blocked | High: partner-only, no process for small developers | Yes, not available |
| 10 | As a rider, I want an automatic pull of Zwift rides from Zwift itself. | Removes dependency on sync. | Unofficial endpoints | L | Very high: ToS breach, account ban risk, breakage when endpoints change | Yes, do not build |

## 3. Recommendation

Ranked by value for this rider divided by effort and risk:

1. **Feature 1 plus 2: indoor flag and honest climbing.** Small, no new data, removes silent distortions and makes every later feature indoor-aware.
2. **Feature 3: make the power curve include virtual rides by design.** No extra code, only a decision and a test, but it avoids repeating the type-marker pitfall already present in `garmin_mcp.py:687`.
3. **Feature 5: indoor-aware fuelling** (together with sprint item 3).
4. Feature 6 (indoor/outdoor mix in the plan), then 4 (ERG recognition) once a real Zwift FIT has been inspected.
5. Feature 7 only if the user reports missed rides. Feature 8 only if the sprint doc's "no new data sources" scope changes.

### Suggested first sprint (3 items, all Garmin-side)

1. Inspect one real Zwift ride's Garmin JSON and FIT (`get_recent_activities`, `get_activity_fit`) and record what is present: `typeKey`, elevation, route, workout and ERG markers, GPS. Write the finding into this doc. Fixes the assumptions list above. (S)
2. Add `indoor` flag to ride lists, Ask-tab tools, and weekly trends, and split climbing into outdoor vs virtual. Test with a `virtual_ride` fixture and fix the `virtual_cycling` test fixture to match reality. (S)
3. In the power-curve work, include `virtual_ride` explicitly, add an `indoor`/`outdoor` filter, and add a fixture with a Zwift ride. (S)

### Do NOT do

- Do not scrape or call Zwift's private endpoints, or log in with the user's Zwift password. It breaches the ToS and EULA, risks the user's Zwift account, and breaks without notice.
- Do not ship a zwift-offline style proxy or any reverse-engineered client in a hosted multi-user app.
- Do not apply to Zwift's partner programme as part of this sprint. Low odds, long wait, and it serves workout push (feature 9), which is not needed for the goal.
- Do not add per-activity kcal from Zwift rides to the balance. The current net-active basis already covers them (see README "How balance is calculated").
- Do not treat Zwift virtual elevation as real climbing in plan or tour-readiness numbers.

## 4. Open questions for the user

1. How do your Zwift rides reach Garmin today: Zwift's Garmin connection (automatic), manual FIT import, or via Strava? How often do they fail to appear?
2. Do you wear the watch during Zwift rides as well (two recordings), or only use Zwift's recording? This decides whether `_dedup` picks the right record.
3. Do you ride Zwift in ERG mode or structured workouts, or mostly free ride and races? That determines whether feature 4 is worth doing.
4. Roughly what share of your pre-tour training will be indoor (winter, to May 2027)? If it is more than half, features 5 and 6 move up.
5. Is the "new data sources out of scope" rule in the pro-cyclist sprint firm, or would Strava as a second source (feature 8) be acceptable later?
6. Do you want virtual climbing counted anywhere (for example as a motivational figure), or excluded entirely from tour-readiness numbers?
7. Is a Zwift power meter or smart trainer your primary FTP source? If yes, is it the same device you use outdoors (power meter vs trainer-reported power can differ by several percent)?

## Inspection of real Zwift rides (6 Dec 2026)

Two original FIT files were downloaded from Garmin (a 2x20 FTP workout and a free ride) and decoded with garmin_fit_sdk. Findings:

- Garmin files them as `virtual_ride`; the FIT says manufacturer `zwift`, `sport: cycling`, `sub_sport: virtual_activity`. Any of the three is a reliable indoor flag.
- 1 Hz records with power, cadence, heart_rate, distance, altitude. A power curve can be computed straight from the records (one 9 s pause gap seen: handle gaps, do not treat as 0 W).
- Session has NO normalized_power, threshold_power, TSS or intensity_factor: compute them ourselves from records. `get_activity_fit` returns nulls for these on Zwift rides today.
- No workout / workout_step / ERG messages. A structured workout survives only as lap boundaries (the FTP ride: 10, 5, 20, 10, 20, 15 min laps, the 20 min laps averaging 199 W) plus the activity name.
- GPS is fake (Watopia, about -11.6, 166.9) and Garmin still reports a polyline. Anything using location (weather, maps) must skip indoor rides. Elevation is virtual.
- Heart rate can be 0 for a whole ride when no strap was worn: treat 0 as missing.
- The user moved from Garmin-only spin classes (`indoor_cycling`, no power) to Zwift around 22 Nov 2026, so power history starts 24 Nov 2026.
