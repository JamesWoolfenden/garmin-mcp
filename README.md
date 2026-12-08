# Fuel

A calorie and activity tracker for cyclists, powered by Claude and Garmin Connect.

Log food in plain English, get a calorie balance against your activity, and ask questions about your fitness data — all from a mobile-friendly web app.

<img src="docs/screenshot-app.png" alt="Fuel app — food log view" width="390" />

## Features

- **Food logging** — describe what you ate in plain English; Claude estimates calories and macros (protein, carbs, fat)
- **Activity balance** — live calorie in vs. burned, updated from Garmin
- **Conversational health advisor** — ask "how were my steps today?", "how did I sleep last night?", or "how much protein have I had today?" and get answers using your real data
- **Ride planner** — the Ride tab finds the best *hours* to ride this week, not just the best days: a wet morning with a dry afternoon still gives you a window. Pick road, gravel or MTB (a wet road ride is much worse than a wet MTB ride, and roads stay damp for a few hours after rain) and how long you want to ride; only daylight hours that are dry and calm enough for that ride type count
- **Push nudges** — scheduled notifications with time-aware advice (morning vs. evening)
- **Multi-user** — each user has their own data, secured with Firebase Auth

## How "balance" is calculated

`balance = kcal_in - kcal_burned`, where:

- `kcal_in` is the sum of logged food entries for the day.
- `kcal_burned` is Garmin's daily **net active kcal** (`activeKilocalories` from
  the day's stats) plus manually logged activities. `activeKilocalories`
  already covers the active portion of any recorded workout plus the rest of
  the day's movement (steps etc), so per-activity Garmin kcal is never added
  on top — doing so would double the BMR Garmin bundles into an activity's
  raw, gross `calories` figure. Per-activity kcal shown in the UI is net
  (`calories - bmrCalories`), for display only.
- `kcal_target` (set in your profile) is defined on the same net-active-kcal
  basis, so it's directly comparable to `kcal_burned`.
- A manually logged activity that looks like it duplicates a Garmin activity
  already synced for the same day is flagged (`possible_duplicate`) rather
  than excluded — it still counts towards `kcal_burned`, but the UI can warn
  you about it.

## Using the app

The hosted app is at **https://fuel.wlfdn.dev**

1. Sign in with Google or create an email/password account
2. Log food in the text box ("had porridge and a coffee")
3. Connect Garmin to enable activity data and the Ask tab (see below)
4. Tap **Ask** to chat with Claude about your health and nutrition data

## Connecting Garmin

Garmin uses session tokens that must be generated on your own machine (there is no public OAuth API). Setup takes about two minutes:

### 1. Install the CLI

```bash
pip install garmin-mcp-gt
```

### 2. Authenticate with Garmin

```bash
garmin-setup
```

Enter your Garmin Connect email and password when prompted. Tokens are saved to `~/.garmin_tokens/`.

### 3. Generate an upload token in the app

In the Fuel app, scroll to the bottom of the **Log** tab and tap **Connect Garmin**. This generates a 15-minute upload token.

### 4. Upload your tokens

**On any platform:**
```bash
garmin-upload-tokens --token "paste-token-here"
```

**On Windows (PowerShell), using the repo script:**
```powershell
.\garmin-upload-tokens.ps1 -UploadToken "paste-token-here"
```

That's it. Your Garmin data is now available in the app and the Ask tab will use it.

**Tokens expire** periodically (weeks to months). Re-run `garmin-setup` then `garmin-upload-tokens` when needed.

## Using as an MCP server (Claude Code / Claude Desktop)

`garmin-mcp-gt` is a standalone MCP server — no app account needed. After installing and authenticating, Claude can query your Garmin data directly in any conversation.

### Setup

```bash
pip install garmin-mcp-gt
garmin-setup        # authenticate with your Garmin Connect account once
```

Then add to `~/.claude/settings.json` (Claude Code) or your Claude Desktop config:

```json
{
  "mcpServers": {
    "garmin": {
      "command": "garmin-mcp"
    }
  }
}
```

### Hosted endpoint (no local install)

The app also serves MCP over streamable HTTP, so a client can reach your Garmin data without installing anything. The endpoint is `/api/mcp` on your app's URL (the backend mounts it at `/mcp`). Tools run against the Garmin tokens you uploaded to the app.

1. In the app, press **Generate MCP key** (it is shown once; **Replace key** invalidates the old one).
2. Send the key with every request as the `X-MCP-Key` header. Requests without a valid key get `401`.
3. The same `ALLOWED_EMAILS` allow-list applies, so removing a user also cuts off their key.

The hosted endpoint serves `get_today_stats`, `get_sedentary_analysis`, `get_power_curve` and `get_training_plan` (see the table below for what they return).

### Available tools

| Tool | Description |
|------|-------------|
| `get_today_stats` | Steps, distance, calories, active minutes, resting HR, body battery |
| `get_recent_activities` | Last N cycling/running activities with distance, duration, HR, power |
| `get_activity_detail` | Detailed metrics for one activity: HR/power zones, cadence, left/right power balance, power phase angles, platform centre offset |
| `get_activity_fit` | Downloads the raw FIT file and returns TSS, Intensity Factor, total work (kJ), device FTP, and a per-lap breakdown |
| `get_bike_fit_analysis` | Aggregate fit metrics across recent rides and surface actionable signals (cadence, L/R imbalance, power phase, platform offset). Pass `since=YYYY-MM-DD` to compare before/after a bike adjustment |
| `get_ride_fatigue_analysis` | Analyse per-lap FIT data to detect position breakdown under fatigue (PCO drift, cadence drop, power fade) |
| `compare_dual_recordings` | Compare HR and power between two recordings of the same ride on different devices (e.g. chest-strap vs. optical HR) |
| `get_sedentary_analysis` | How sedentary a day was — sedentary/light/moderate/active time breakdown |
| `get_sleep` | Sleep score, stages (deep/REM/light), SpO2, stress |
| `get_hrv` | Overnight HRV history — key recovery metric |
| `get_weekly_trends` | Weekly cycling summary: km, hours, average power, and climbing split into outdoor (real) vs virtual (Zwift/indoor) |
| `get_training_load` | Training load trend: fitness (CTL), fatigue (ATL) and form (TSB) estimated from recent rides — use it for overtraining and "should I go hard today" questions |
| `get_power_curve` | Best average power for 5 s, 1 min, 5 min, 20 min and 60 min over the last N days (default 90) with the ride each came from, the change versus the previous N days, W/kg from your latest weight, and an FTP estimate (95% of best 20 min) next to Garmin's FTP with a note when they differ by more than 5%. Zwift and other indoor rides are included (`indoor`: `all` (default), `indoor` or `outdoor`); rides without power are skipped and counted, and an effort spanning a power dropout or recording gap is not counted. Per-ride power comes from the original FIT file, so rides are analysed a few at a time: when `pending_rides` is above 0 the result is partial, call again. A ride that fails to download or decode is remembered and not retried for 24 hours (longer if it keeps failing), a ride whose FIT records span more than 36 hours (a bad timestamp) counts as failed, and Garmin rate limiting stops the run early with a note; the hosted app also limits uncached downloads to 200 an hour per user. The hosted app also serves it as `GET /api/power-curve?days=90&indoor=all` and in the Ask tab; per-ride results are cached |
| `get_training_plan` | Periodised plan toward your main (A) target event: base, build, peak and taper blocks laid out backwards from the event date with weekly hours and load targets (same estimated units as `get_training_load`), a long-ride target, a recovery week every 4th week, a ramp capped at about +8% a week (never above 2x your recent volume or 16 h), a two-week taper (-40% then -50%, intensity kept) and back-to-back long days (2-3 in a row, growing to up to 5 for a multi-day event) in the last build and peak weeks. For a multi-day event (a supported tour) it also returns `tour` (daily hours, km and climbing, sized from the event's distance and climbing at about 20 km/h plus 0.5 h per 1000 m, or from your own long rides), `readiness` (does the biggest block reach a tour day; the 2x cap is never raised to close a gap) and `event_block` (the tour dates, with the date as the start). The start is your own last 4 complete weeks, with conservative defaults and a note when there is little data. It compares finished weeks and the current week so far with the plan (`on_track`, `behind`, `ahead`) and sets `adjust` when form (TSB) is below -25 or the last 2 weeks were under 60% of plan, re-basing the plan on what you actually rode. Generic advice from a fixed formula, not coaching: every result lists its `assumptions`. Indoor rides without power are HR-based estimates, and only outdoor climbing is counted (Zwift/indoor elevation never is). The hosted app takes the event from your saved events (`GET/POST /api/events`, `DELETE /api/events/{id}`: name, date, priority A/B/C, optional `duration_days` 1-60, `distance_km` and `climbing_m`, at most 10, one A at a time, a second A is rejected with 409), falls back to your profile goal when no A event is stored, serves the plan as `GET /api/training-plan` and in the Ask tab. The local server has no stored events, so pass `event_name` and `event_date` (YYYY-MM-DD, the start date), and for a multi-day event `duration_days` and optionally `distance_km` and `climbing_m` |
| `get_cycling_ftp` | Current FTP and W/kg |
| `get_vo2max` | VO2max and lactate threshold history |
| `get_weight` | Weigh-in history: weight, body fat %, muscle mass |
| `get_weight_trend` | Weekly rolling weight averages to track fat loss without hydration noise |
| `get_weather` | Current conditions and cycling forecast via OpenMeteo (free, no API key) — includes a rideable flag and rule-based clothing/kit advice per day |
| `get_activity_weather` | Weather recorded by Garmin during a specific past activity |
| `get_courses` | Saved courses from Garmin Connect with distance and elevation |

### Example questions

- "How did I sleep last night?"
- "Am I sedentary today?"
- "Analyse my bike fit from my last 5 rides"
- "Compare my bike fit before and after the saddle change I made on 2025-03-01"
- "Did my position break down in the last hour of yesterday's ride?"
- "How does my HRV trend compare to my training load this week?"
- "What's my W/kg and how has my weight changed this month?"

## Architecture

- **Frontend** — React PWA, hosted on Firebase Hosting
- **Backend** — FastAPI on Cloud Run (europe-west1)
- **Database** — SQLite with Litestream replication to GCS (zero managed DB cost)
- **Garmin tokens** — encrypted at rest with Cloud KMS, per-user in SQLite
- **Auth** — Firebase Auth (Google Sign-In + email/password)
- **AI** — Claude API (Haiku for food parsing and recommendations; Sonnet for the Ask tab)

## Self-hosting

The backend is a standard Cloud Run service. To deploy your own instance:

1. Fork this repo
2. Create a GCP project and enable the required APIs
3. As a project owner, run `tofu apply` in `terraform/` locally. This creates the WIF pool/provider and the `garmin-terraform` / `github-actions-deploy` service accounts
4. As a project owner, run `tofu apply` in `iam/` to grant `garmin-terraform` its `fuel_terraform` role (never applied by CI; see `iam/README.md`)
5. Run `backend/setup-secrets.ps1` to store your secrets
6. Add GitHub Actions secrets from `tofu output` in `terraform/`: `WIF_PROVIDER` (`wif_provider`), `TERRAFORM_SA` (`terraform_sa`), `DEPLOY_SA` (`deploy_sa`)
7. Push to main — CI deploys everything automatically

Infrastructure is managed with OpenTofu — see `terraform/`.

## Development

```bash
# Python tests
python -m pytest

# Frontend tests
cd ui && npm test

# Run backend locally (refuses to start with an empty ALLOWED_EMAILS;
# use ALLOW_OPEN_ACCESS=1 instead for open dev access)
ALLOWED_EMAILS=you@example.com DB_PATH=./dev.db uvicorn backend.main:app --reload
```
