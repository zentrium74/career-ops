# careerops-cron

LinkedIn Easy Apply + External ATS Report cron pipelines.

These scripts run from a Hermes `careeropsjob` profile via scheduled cron jobs.
Each script is a thin bash wrapper that probes the Kimi WebBridge daemon and
invokes a Python orchestrator. The Python scripts are pure UI automation — no LLM.

## Files

| File | Purpose |
|------|---------|
| `linkedin-easy-apply.sh` | Bash wrapper — checks WebBridge, runs the Python pipeline |
| `linkedin_easy_apply_run.py` | Navigates to LinkedIn Jobs search, applies to all Easy Apply jobs |
| `external-ats-report.sh` | Bash wrapper — checks WebBridge, runs the Python pipeline |
| `linkedin_external_ats_run.py` | Navigates to LinkedIn Jobs, writes external-ATS daily report |

## Pipelines

### 1. LinkedIn Easy Apply (`linkedin-easy-apply.sh`)

- Navigates to LinkedIn Jobs with **Easy Apply + Under 10 applicants + AI/ML keywords**
- For each match, opens the Easy Apply modal and walks Next → Review → Submit
- Uses the on-file resume already in your LinkedIn profile
- No resume tailoring

### 2. External ATS Report (`external-ats-report.sh`)

- Same search but captures jobs with non-LinkedIn Apply href
- Daily report appended to: `C:\Users\sid\career-ops\LinkedIn external ATS report\external-ats-YYYY-MM-DD.txt`
- Profile-matched via title families from `config/profile.yml`
- Only writes jobs worth applying to (user reviews manually later)

## Filters (both pipelines)

| Filter | Behavior |
|--------|----------|
| US citizen / Green card / sponsorship clause | **Skipped** — user is on STEM OPT |
| Staff / Principal / Director / VP / Head Of | **Skipped** — too senior for 5-yoe profile |
| Reposted X ago | **Skipped** — old re-listed job, not fresh |
| Non-US signal in JD body (e.g. EU-only, India, Czech, London) | **Skipped** (external ATS only) |

## Schedule

Both pipelines run **every hour from 5 AM to 2 PM ET** (10 cron jobs each).
That is **20 cron jobs total** in the Hermes `careeropsjob` profile.

Cron jobs are registered in:
`C:\Users\sid\AppData\Local\hermes\profiles\careeropsjob\cron\jobs.json`

Naming convention:
- `LinkedIn Easy Apply - 5 AM` ... `LinkedIn Easy Apply - 2 PM`
- `External ATS Report - 5 AM` ... `External ATS Report - 2 PM`

## Prerequisites

1. **Kimi WebBridge** daemon running at `http://127.0.0.1:10086`
   - Chrome extension connected to the daemon
   - You are logged into LinkedIn in Chrome
2. **Python 3.11+** on PATH (Hermes agent venv)
3. **Hermes cron scheduler** running with the `careeropsjob` profile

## Setup

```bash
# 1. Install WebBridge (PowerShell)
irm https://cdn.kimi.com/webbridge/install.ps1 | iex

# 2. Verify daemon is up
curl -s http://127.0.0.1:10086/status

# 3. Copy scripts to Hermes profile (or symlink)
cp careerops-cron/* \
   "C:\Users\sid\AppData\Local\hermes\profiles\careeropsjob\scripts\"

# 4. Cron jobs are pre-registered; verify with:
hermes --profile careeropsjob cron list
```

## Output

**Easy Apply:**
- `C:\Users\sid\AppData\Local\hermes\profiles\careeropsjob\cron\output\linkedin-easy-apply\<ts>.log`
- Per-tick screenshots in `shots_<ts>\` subfolder

**External ATS:**
- `C:\Users\sid\career-ops\LinkedIn external ATS report\external-ats-YYYY-MM-DD.txt`
- User-facing daily report with profile-matched external roles