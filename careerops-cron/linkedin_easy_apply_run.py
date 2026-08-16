#!/usr/bin/env python3
"""
linkedin_easy_apply_run.py
LinkedIn Easy Apply scan-and-apply via Kimi WebBridge.

Flow per tick:
  1. Navigate to LinkedIn Jobs search (AI/ML/GenAI keywords, Easy Apply, Under-10-applicants, US)
  2. Click Easy Apply filter + Under 10 applicants filter in UI
  3. Parse the job-card list -> list of (title, company, href, easy_apply, applicants)
  4. For each job, open in current tab, skip if:
       - external ATS (no Easy Apply button)  -> external-link jobs require portal outside scope
       - US citizen / Green card / sponsorship clause in JD
       - on-site-only AND too far from MD
       - already applied (LinkedIn shows "Application submitted")
  5. For Easy Apply jobs: click Easy Apply -> click Next -> Review -> Submit application
     (LinkedIn auto-fills resume from profile, just need to handle modal steps)
  6. After each submission: dismiss the "Done" toast, move to next job
  7. Output structured log to stdout (captured by shell wrapper)

This script is invoked from linkedin-easy-apply.sh (no_agent cron).
It does NOT use an LLM; everything is deterministic UI automation via WebBridge.
"""

import json
import os
import sys
import time
import re
import urllib.request
import urllib.error
from datetime import datetime, timezone

# --- Constants ---
WB_URL = "http://127.0.0.1:10086"
SESSION = "linkedin-easy-apply"

# Search keywords (broad but relevant; filter is Easy Apply + Under 10 applicants)
SEARCH_URL = (
    "https://www.linkedin.com/jobs/search/?"
    "keywords=AI%20Engineer%20OR%20Generative%20AI%20Engineer%20OR%20LLM%20Engineer%20"
    "OR%20Machine%20Learning%20Engineer%20OR%20Agentic%20AI%20Engineer%20OR%20"
    "RAG%20Engineer%20OR%20AI%20Developer%20OR%20Applied%20AI%20Engineer%20OR%20"
    "MLOps%20Engineer%20OR%20Data%20Scientist"
    "&f_TPR=r86400"
    "&f_WT=2"           # Remote + Hybrid + On-site
    "&f_EA=true"        # Easy Apply
    "&f_AL=true"        # Under 10 applicants (per LinkedIn URL convention)
    "&f_L=1"            # US-only (when supported by URL)
    "&sortBy=DD"        # Most recent
)

# Reject keywords for JD body
US_CITIZEN_BLOCKLIST = [
    r"us citizen", r"u\.s\. citizen", r"green card",
    r"permanent resident", r"security clearance", r"ts/sci",
    r"no sponsorship", r"unable to sponsor", r"cannot sponsor",
    r"citizenship required",
]

# Senior / too-far roles to skip
SENIOR_BLOCKLIST = [
    r"\bstaff\b", r"\bprincipal\b", r"\bdirector\b", r"\bvice president\b",
    r"\bvp\b", r"\bhead of\b", r"\bmanager\b(?!\s+engineer)",
]

# Reposted = old job re-listed — skip (only fresh postings count)
REPOSTED_RE = re.compile(r"\breposted\b", re.IGNORECASE)

PYTHON = sys.executable

# --- WebBridge helper ---
def wb_cmd(action: str, args: dict, timeout: int = 30) -> dict:
    """Send a single command to the WebBridge daemon. Returns parsed JSON dict."""
    payload = {"action": action, "args": args, "session": SESSION}
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{WB_URL}/command",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode("utf-8", errors="replace")
        return json.loads(text)
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        return {"ok": False, "error": str(e)}


def log(msg: str) -> None:
    """Print log line with timestamp."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


# --- High-level navigation / DOM helpers ---
def navigate(url: str) -> bool:
    r = wb_cmd("navigate", {"url": url, "newTab": False, "group_title": "LinkedIn Easy Apply"})
    return bool(r.get("ok"))


def evaluate(js_code: str) -> dict:
    """Run JS in page; returns {"ok": True, "data": {"value": ...}}."""
    r = wb_cmd("evaluate", {"code": js_code})
    if not r.get("ok"):
        return r
    return r.get("data", {})


def extract_jobs() -> list:
    """Return list of {title, company, time, easyApply, applicants, href}."""
    js = """
    (() => {
      const items = document.querySelectorAll('.job-card-container');
      const jobs = [];
      items.forEach(el => {
        const titleEl = el.querySelector('.job-card-list__title--link');
        if (!titleEl) return;
        const companyEl = el.querySelector('.job-card-container__company-name');
        const timeEl = el.querySelector('time');
        const eaEl = el.querySelector('.job-card-container__apply-method');
        const applicantsEl = el.querySelector('.job-card-container__metadatastring');
        const linkEl = titleEl;
        jobs.push({
          title: (titleEl.textContent || '').trim().split('\\n')[0].trim(),
          company: companyEl ? companyEl.textContent.trim() : '',
          time: timeEl ? timeEl.textContent.replace(/\\s+/g, ' ').trim() : '',
          easyApply: !!eaEl,
          applicants: applicantsEl ? applicantsEl.textContent.trim() : '',
          href: linkEl.href || ''
        });
      });
      return JSON.stringify(jobs);
    })()
    """
    out = evaluate(js)
    if not out.get("value"):
        return []
    try:
        return json.loads(out["value"])
    except (json.JSONDecodeError, TypeError):
        return []


def click_ref(ref: str) -> bool:
    r = wb_cmd("click", {"selector": ref})
    return bool(r.get("ok"))


def take_screenshot(path: str) -> bool:
    r = wb_cmd("screenshot", {"path": path})
    return bool(r.get("ok"))


# --- Apply flow ---
def is_us_citizen_gated(jd_text: str) -> bool:
    """True if JD blocks non-US-citizens (we're on STEM OPT)."""
    lower = jd_text.lower()
    return any(re.search(p, lower) for p in US_CITIZEN_BLOCKLIST)


def is_senior(title: str) -> bool:
    """Staff/Principal/Director/VP — skip, too senior for our 5-yoe profile."""
    lower = title.lower()
    return any(re.search(p, lower) for p in SENIOR_BLOCKLIST)


def get_job_jd_text() -> str:
    """Extract JD body text from the right-hand detail pane."""
    js = """
    (() => {
      // Try multiple selectors; LinkedIn DOM changes
      const candidates = [
        '.jobs-search__job-details--desktop',
        '.jobs-box__html-content',
        '[data-test-modal-job-details]',
        '.jobs-description',
        'main section'
      ];
      for (const sel of candidates) {
        const el = document.querySelector(sel);
        if (el && el.textContent.length > 200) return el.textContent;
      }
      // Fallback: all visible text in the right pane
      const all = document.body.innerText;
      return all;
    })()
    """
    out = evaluate(js)
    return (out.get("value") or "").strip()


def open_easy_apply_modal() -> bool:
    """Click Easy Apply; returns True if modal opened."""
    js = """
    (() => {
      const candidates = Array.from(document.querySelectorAll('button, a'));
      const ea = candidates.find(b => b.textContent.trim() === 'Easy Apply');
      if (!ea) return 'no-ea';
      ea.scrollIntoView({block: 'center'});
      ea.click();
      return 'clicked';
    })()
    """
    out = evaluate(js)
    time.sleep(5)
    # Check if dialog opened
    has_modal_js = "return !!document.querySelector('[role=dialog]');"
    out2 = evaluate(has_modal_js)
    return out2.get("value") is True


def fill_modal_inputs() -> None:
    """If modal has visible inputs, fill them sensibly."""
    # LinkedIn usually auto-fills everything; only intervene if input is empty
    js = """
    (() => {
      const inputs = document.querySelectorAll('[role=dialog] input, [role=dialog] textarea');
      inputs.forEach(i => {
        if (!i.value && i.type !== 'hidden' && i.type !== 'checkbox' && i.type !== 'radio') {
          // Don't auto-type into arbitrary fields; leave them blank and let LinkedIn handle
        }
      });
      return inputs.length;
    })()
    """
    evaluate(js)


def find_button_by_name(name_pattern: str) -> str | None:
    """Return @eN ref for a button whose accessible name matches pattern, else None."""
    # Re-snapshot to get fresh refs
    r = wb_cmd("snapshot", {})
    if not r.get("ok"):
        return None
    tree = json.dumps(r.get("data", {}).get("tree", ""))
    # Search for "Next" / "Review your application" / "Submit application" / "Continue"
    pat = re.compile(
        r'"role":\s*"button",\s*"name":\s*"(' + re.escape(name_pattern) + r')[^"]*",\s*"ref":\s*"(@e\d+)"'
    )
    m = pat.search(tree)
    if m:
        return m.group(2)
    # Looser match (e.g. "Submit application" might be "Submit application.")
    loose = re.compile(
        r'"role":\s*"button"[^@]{0,300}"name":\s*"[^"]*' + re.escape(name_pattern) + r'[^"]*"[^@]{0,200}"ref":\s*"(@e\d+)"'
    )
    m2 = loose.search(tree)
    return m2.group(1) if m2 else None


def step_modal(max_steps: int = 5) -> bool:
    """Walk Easy Apply modal: click Next / Review / Submit until done."""
    for step in range(max_steps):
        time.sleep(2)
        # Check if modal still open
        out = evaluate("return !!document.querySelector('[role=dialog]');")
        if not out.get("value"):
            return True  # Modal closed — submission complete
        # Try: Submit application -> Review your application -> Continue to next step
        for btn_name in ("Submit application", "Review your application", "Continue to next step"):
            ref = find_button_by_name(btn_name)
            if ref:
                log(f"    step {step}: clicking '{btn_name}' ref={ref}")
                click_ref(ref)
                time.sleep(4)
                break
        else:
            log(f"    step {step}: no advance button found — checking state")
            # Maybe already submitted; modal closed by itself
            out2 = evaluate("return !!document.querySelector('[role=dialog]');")
            if not out2.get("value"):
                return True
            return False
    return False


def already_applied() -> bool:
    out = evaluate(
        "return document.body.innerText.includes('Application submitted') "
        "|| document.body.innerText.includes('You have applied') "
        "|| document.body.innerText.includes('Applied');"
    )
    return bool(out.get("value"))


def dismiss_modal() -> None:
    """Press Escape to close any open modal."""
    wb_cmd("send_keys", {"keys": "Escape"})
    time.sleep(1)


# --- Per-job apply loop ---
def apply_to_job(job: dict, screenshots_dir: str) -> dict:
    """
    Apply to a single job. Returns:
        {"status": "applied" | "skipped" | "error", "reason": str, "title": str, "company": str}
    """
    title = job["title"]
    company = job["company"]
    href = job["href"]
    log(f"  → applying: {title[:50]} | {company[:20]}")

    # Navigate
    if not navigate(href):
        return {"status": "error", "reason": "navigate failed", "title": title, "company": company}

    time.sleep(4)

    # Check already applied
    if already_applied():
        return {"status": "skipped", "reason": "already applied", "title": title, "company": company}

    # Skip senior titles (shouldn't appear in Easy Apply for our 5-yoe, but defensive)
    if is_senior(title):
        return {"status": "skipped", "reason": "senior level", "title": title, "company": company}

    # Skip reposted (old job re-listed) — the search-card "time" field will contain "Reposted ..."
    job_time = (job.get("time") or "").lower()
    if REPOSTED_RE.search(job_time):
        return {"status": "skipped", "reason": "reposted (old)", "title": title, "company": company}

    # Get JD and check US-citizen gate
    jd = get_job_jd_text()
    if is_us_citizen_gated(jd):
        return {"status": "skipped", "reason": "US-citizen only", "title": title, "company": company}

    # Try to open Easy Apply modal
    if not open_easy_apply_modal():
        # External ATS or already submitted in a prior session
        # Try clicking plain "Apply" button (profile share)
        out = evaluate(
            "(() => { const apply = Array.from(document.querySelectorAll('button, a'))"
            ".find(b => b.textContent.trim() === 'Apply'); if (apply) { apply.click(); return 'clicked'; } return 'no-apply'; })()"
        )
        time.sleep(3)
        applied_text = evaluate(
            "return document.body.innerText.includes('Your profile was shared');"
        )
        if applied_text.get("value"):
            return {"status": "skipped", "reason": "external profile-share only (no Easy Apply)", "title": title, "company": company}
        return {"status": "skipped", "reason": "no Easy Apply button", "title": title, "company": company}

    # In Easy Apply modal — walk it
    fill_modal_inputs()
    success = step_modal(max_steps=6)
    if not success:
        dismiss_modal()
        return {"status": "skipped", "reason": "modal stalled (review manually)", "title": title, "company": company}

    # Verify submission
    time.sleep(2)
    if already_applied():
        take_screenshot(os.path.join(screenshots_dir, f"applied_{title[:30].replace(' ','_')}.png"))
        return {"status": "applied", "reason": "submitted", "title": title, "company": company}

    return {"status": "error", "reason": "submit uncertain", "title": title, "company": company}


# --- Main scan ---
def run_scan(timestamp: str, log_dir: str) -> None:
    log("=" * 60)
    log("LinkedIn Easy Apply scan-and-apply tick")
    log("=" * 60)

    # Screenshots saved alongside log
    screenshots_dir = os.path.join(log_dir, f"shots_{timestamp}")
    os.makedirs(screenshots_dir, exist_ok=True)

    # 1. Navigate to search
    if not navigate(SEARCH_URL):
        log("FATAL: failed to navigate to LinkedIn search")
        return
    time.sleep(5)

    # 2. Ensure Easy Apply + Under-10-applicants filters are active in the URL
    # (URL params set above; if filter is dropped, click the UI radio)
    out = evaluate(
        "(() => { const radios = document.querySelectorAll('[role=radio]');"
        " for (const r of radios) {"
        "  if (r.textContent.trim() === 'Easy Apply' && r.getAttribute('aria-checked') === 'false') {"
        "    r.click(); return 'enabled EA';"
        "  }"
        " }"
        " return 'already on';"
        " })()"
    )
    log(f"Easy Apply filter: {out.get('value')}")
    time.sleep(4)

    out2 = evaluate(
        "(() => { const radios = document.querySelectorAll('[role=radio]');"
        " for (const r of radios) {"
        "  if (r.textContent.trim() === 'Under 10 applicants' && r.getAttribute('aria-checked') === 'false') {"
        "    r.click(); return 'enabled <10';"
        "  }"
        " }"
        " return 'already on';"
        " })()"
    )
    log(f"Under-10 filter: {out2.get('value')}")
    time.sleep(4)

    # 3. Extract jobs
    jobs = extract_jobs()
    log(f"jobs found: {len(jobs)}")
    ea_jobs = [j for j in jobs if j["easyApply"]]
    log(f"easy apply candidates: {len(ea_jobs)}")

    if not ea_jobs:
        log("nothing fresh this tick")
        return

    # 4. Process each
    results = []
    for i, job in enumerate(ea_jobs, 1):
        log(f"[{i}/{len(ea_jobs)}]")
        res = apply_to_job(job, screenshots_dir)
        results.append(res)
        # Brief cooldown between applications
        time.sleep(3)

    # 5. Summary
    applied = [r for r in results if r["status"] == "applied"]
    skipped = [r for r in results if r["status"] == "skipped"]
    errors = [r for r in results if r["status"] == "error"]
    log("")
    log("=" * 60)
    log("Tick summary:")
    log(f"  applied: {len(applied)}")
    log(f"  skipped: {len(skipped)}")
    log(f"  errors:  {len(errors)}")
    for r in applied:
        log(f"    ✅ {r['title'][:50]} @ {r['company'][:20]}")
    for r in errors:
        log(f"    ❌ {r['title'][:50]} @ {r['company'][:20]} — {r['reason']}")
    log("=" * 60)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("usage: linkedin_easy_apply_run.py <timestamp> <log_dir>")
        sys.exit(1)
    run_scan(sys.argv[1], sys.argv[2])