#!/usr/bin/env bash
# external-ats-report.sh
# Cron-driven: scan LinkedIn non-Easy-Apply jobs, filter by profile, write daily text report.

set -u

SCRIPTS_DIR_WIN="C:\\Users\\sid\\AppData\\Local\\hermes\\profiles\\careeropsjob\\scripts"
LOG_DIR="C:\\Users\\sid\\AppData\\Local\\hermes\\profiles\\careeropsjob\\cron\\output\\external-ats"
mkdir -p "$LOG_DIR" 2>/dev/null || true
TS="$(date +%Y-%m-%d_%H%M%S)"
LOGFILE="${LOG_DIR}\\${TS}.log"

# Ensure the user-facing report folder exists
REPORT_DIR="C:\\Users\\sid\\career-ops\\LinkedIn external ATS report"
mkdir -p "$(cygpath -w "$REPORT_DIR")" 2>/dev/null || true

PY_WIN=""
for cand in "C:\\Python311\\python.exe" "C:\\Users\\sid\\AppData\\Local\\hermes\\hermes-agent\\venv\\Scripts\\python.exe" "C:\\Users\\sid\\AppData\\Roaming\\uv\\python\\cpython-3.11-windows-x86_64-none\\python.exe"; do
  if [ -f "$cand" ]; then PY_WIN="$cand"; break; fi
done
if [ -z "$PY_WIN" ]; then PY_WIN="$(command -v python.exe || command -v python)"; fi

# --- Probe WebBridge daemon ---
WB_URL="http://127.0.0.1:10086"
DAEMON_OK="0"
curl.exe -s --max-time 3 "$WB_URL/status" >/dev/null 2>&1 && DAEMON_OK="1"

{
  echo "[$(date -Iseconds)] external-ats tick"
  echo "  daemon_ok=$DAEMON_OK"
  echo "  python=$PY_WIN"
  if [ "$DAEMON_OK" != "1" ]; then
    echo "  WebBridge daemon unreachable -- skipping tick"
    echo "[$(date -Iseconds)] done (skipped)"
    exit 0
  fi

  "$PY_WIN" "${SCRIPTS_DIR_WIN}\\linkedin_external_ats_run.py" 2>&1
  RC=$?
  echo "  exit_code=$RC"
  echo "[$(date -Iseconds)] done"
} | tee -a "$(cygpath -w "$LOGFILE")"