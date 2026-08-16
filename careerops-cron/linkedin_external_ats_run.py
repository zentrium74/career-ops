#!/usr/bin/env python3
"""
linkedin_external_ats_run.py
For each non-Easy-Apply job in the LinkedIn search results:
  1. Open the job in LinkedIn (description pane)
  2. Read JD body
  3. Apply filters: senior exclude, US location, profile match, US-citizen gate
  4. If match: write to daily external-ats-YYYY-MM-DD.txt with timestamp + link
  5. Skip otherwise

Does NOT auto-apply to external portals. Just reports them.
"""

import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

WB_URL = "http://127.0.0.1:10086"
SESSION = "linkedin-easy-apply"
OUTPUT_DIR = "C:\\Users\\sid\\career-ops\\LinkedIn external ATS report"

# Search URL — broader (no Easy Apply, no Under-10-applicants) to surface external ATS jobs
SEARCH_URL = (
    "https://www.linkedin.com/jobs/search/?"
    "keywords=AI%20Engineer%20OR%20Generative%20AI%20Engineer%20OR%20LLM%20Engineer%20"
    "OR%20Machine%20Learning%20Engineer%20OR%20Agentic%20AI%20Engineer%20OR%20"
    "RAG%20Engineer%20OR%20AI%20Developer%20OR%20Applied%20AI%20Engineer%20OR%20"
    "MLOps%20Engineer%20OR%20Data%20Scientist%20OR%20NLP%20Engineer"
    "&f_TPR=r86400"
    "&f_WT=2"
    "&f_L=1"
    "&sortBy=DD"
    # No f_EA / f_AL — we want to see BOTH Easy Apply and external ATS openings,
    # and the script determines external-ness per-job from the detail page Apply button href.
)

# Title patterns from profile.yml target_roles
PRIMARY_TITLE_PATTERNS = [
    r"\bai engineer\b",
    r"\bapplied ai\b",
    r"\bgen(erative)?\s*ai\b",
    r"\bllm engineer\b",
    r"\brag engineer\b",
    r"\bagentic ai\b",
    r"\bmlops\b",
    r"\bllmops\b",
    r"\bai platform\b",
    r"\bai solutions\b",
    r"\bai workflow\b",
    r"\bai automation\b",
    r"\bautomation engineer\b",
    r"\bintegration engineer\b",
    r"\bvoice ai\b",
    r"\bnlp engineer\b",
    r"\bmachine learning engineer\b",
    r"\bdata scientist\b",
    r"\bai product manager\b",
    r"\btechnical product manager\b",
]

SENIOR_EXCLUDE = [
    r"\bstaff\b", r"\bprincipal\b", r"\bdirector\b", r"\bvice president\b",
    r"\bvp\b", r"\bhead of\b", r"\bmanager\b(?!\s+engineer)",
]

# Reposted jobs are old — skip them (only fresh postings count).
# LinkedIn shows "Reposted X ago" when a company re-lists an old role.
REPOSTED_RE = re.compile(r"\breposted\b", re.IGNORECASE)

US_CITIZEN_BLOCK = [
    r"us citizen", r"u\.s\. citizen", r"green card",
    r"permanent resident", r"security clearance", r"ts/sci",
    r"no sponsorship", r"unable to sponsor", r"cannot sponsor",
]

US_LOCATION_PATTERN = (
    r"\b(remote|united states|usa|\bus\b|new york|california|texas|maryland|boston|chicago|atlanta|seattle|austin|denver|san francisco|los angeles|washington dc|philadelphia|baltimore|virginia|new jersey|north carolina|florida|colorado|massachusetts|illinois|georgia|arizona|ohio|michigan|nashville|minneapolis|portland|raleigh|durham|pittsburgh|salt lake)\b"
)


def log(msg: str) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def wb_cmd(action: str, args: dict, timeout: int = 30) -> dict:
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
            return json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "error": str(e)}


def navigate(url: str) -> bool:
    return bool(wb_cmd("navigate", {"url": url, "newTab": False, "group_title": "External ATS Report"}).get("ok"))


def evaluate(js: str) -> dict:
    r = wb_cmd("evaluate", {"code": js})
    return r.get("data", {}) if r.get("ok") else {}


def extract_jobs() -> list:
    """Extract all visible jobs in current search results."""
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
        jobs.push({
          title: (titleEl.textContent || '').trim().split('\\n')[0].trim(),
          company: companyEl ? companyEl.textContent.trim() : '',
          time: timeEl ? timeEl.textContent.replace(/\\s+/g, ' ').trim() : '',
          easyApply: !!eaEl,
          applicants: applicantsEl ? applicantsEl.textContent.trim() : '',
          href: titleEl.href || ''
        });
      });
      return JSON.stringify(jobs);
    })()
    """
    out = evaluate(js)
    try:
        return json.loads(out.get("value", "[]") or "[]")
    except (json.JSONDecodeError, TypeError):
        return []


def is_external_apply(meta: dict) -> bool:
    """A job is 'external ATS' if it has an Apply button with non-LinkedIn href."""
    return bool(meta.get("external_url"))


def get_job_description() -> str:
    """Read JD body from current LinkedIn job page (right-pane)."""
    js = """
    (() => {
      const candidates = [
        '.jobs-search__job-details--desktop',
        '.jobs-box__html-content',
        '[data-test-modal-job-details]',
        '.jobs-description',
        '.jobs-details__main-content'
      ];
      for (const sel of candidates) {
        const el = document.querySelector(sel);
        if (el && el.textContent.length > 200) return el.textContent;
      }
      return document.body.innerText.substring(0, 8000);
    })()
    """
    out = evaluate(js)
    return (out.get("value") or "").strip()


def get_job_metadata() -> dict:
    """Extract company, location, posted-time from JD page using DOM probing."""
    js = """
    (() => {
      const out = {};

      // Helper: get text from first matching selector
      function firstText(selectors) {
        for (const sel of selectors) {
          const el = document.querySelector(sel);
          if (el && el.textContent.trim()) return el.textContent.trim();
        }
        return null;
      }

      // Title
      out.title = firstText([
        'h1',
        '.job-details-jobs-unified-top-card__job-title',
        '.jobs-unified-top-card__job-title',
        '[data-test-job-details-title]',
      ]);

      // Company — try multiple patterns, including generic anchor by data attributes
      out.company = firstText([
        '.job-details-jobs-unified-top-card__company-name a',
        '.jobs-unified-top-card__company-name a',
        '[data-test-job-details-company-name]',
        '.artdeco-entity-lockup__title a',
        '.job-details-jobs-unified-top-card__company-name',
        '.jobs-unified-top-card__company-name',
      ]);
      if (!out.company) {
        // Fallback: walk first 20 anchor spans, find first that looks like a company name (capitalized, short)
        const anchors = document.querySelectorAll('main a');
        for (const a of anchors) {
          const t = (a.textContent || '').trim();
          if (t && t.length >= 2 && t.length <= 40 && !/\\d/.test(t) && /^[A-Z]/.test(t) && !a.href.includes('/search/')) {
            out.company = t.split('\\n')[0].trim();
            break;
          }
        }
      }

      // Location + Posted time — parse from innerText of top card container
      const topCardSelectors = [
        '.job-details-jobs-unified-top-card',
        '.jobs-unified-top-card',
        '[data-test-job-details-top-card]',
        'main',
      ];
      let topText = '';
      for (const sel of topCardSelectors) {
        const el = document.querySelector(sel);
        if (el) { topText = el.innerText; break; }
      }

      // Look for a line containing city/state pattern
      const lines = topText.split('\\n').map(s => s.trim()).filter(Boolean);
      const locationLine = lines.find(l => /^([A-Z][a-zA-Z\\s]+,\\s*[A-Z]{2})(\\s+·.*)?$/.test(l));
      if (locationLine) {
        out.location = locationLine.split(' · ')[0].trim();
      }
      // Posted time: find a line containing 'ago' or 'today' or 'yesterday' or 'reposted'
      const postedLine = lines.find(l => /\\b(ago|today|yesterday|just|minute|hour|day|week|month|reposted)\\b/i.test(l));
      if (postedLine) {
        // Extract just the time phrase (e.g. "4 days ago" not the whole line)
        const m = postedLine.match(/(reposted\\s+)?(\\d+\\s+(minute|hour|day|week|month)s?\\s+ago|today|yesterday|just\\s+now)/i);
        out.posted = m ? m[0] : postedLine.substring(0, 50);
      }

      // External Apply link detection — non-LinkedIn href
      const applyBtns = Array.from(document.querySelectorAll('button, a'));
      for (const b of applyBtns) {
        const t = b.textContent.trim();
        const label = b.getAttribute('aria-label') || '';
        if (t === 'Apply' || label === 'Apply') {
          const href = b.href || '';
          if (href && !href.includes('linkedin.com/jobs/view') && !href.startsWith('javascript:')) {
            out.external_url = href;
            break;
          }
        }
      }
      return JSON.stringify(out);
    })()
    """
    out = evaluate(js)
    try:
        return json.loads(out.get("value", "{}") or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


def passes_filters(title: str, jd: str, location: str, posted: str = "") -> tuple[bool, str | None]:
    """Return (include, reason_if_excluded). posted may contain Reposted."""
    t = (title or "").lower()
    jd_lower = (jd or "").lower()
    loc = (location or "").lower()
    p_local = (posted or "").lower()

    # Senior exclude
    for pat in SENIOR_EXCLUDE:
        if re.search(pat, t):
            return False, f"senior title"

    # Reposted = old job being re-listed — skip
    if REPOSTED_RE.search(p_local):
        return False, "reposted (old)"

    # Title match
    matched = any(re.search(p, t) for p in PRIMARY_TITLE_PATTERNS)
    if not matched:
        return False, "title not in profile"

    # US location — broad allow list including "Remote (US)", state codes, major cities
    loc_pattern = (
        r"\b(remote|united states|usa|\bu\.?s\.?\b|new york|california|texas|maryland|boston|chicago|atlanta|seattle|austin|denver|san francisco|los angeles|washington dc|philadelphia|baltimore|virginia|new jersey|north carolina|florida|colorado|massachusetts|illinois|georgia|arizona|ohio|michigan|nashville|minneapolis|portland|raleigh|durham|pittsburgh|salt lake|oklahoma|tennessee|kentucky|alabama|maine|new hampshire|vermont|connecticut|rhode island|delaware|west virginia|south carolina|north dakota|south dakota|nebraska|kansas|mississippi|louisiana|arkansas|missouri|wisconsin|iowa|indiana|minnesota|hawaii|alaska|wyoming|montana|idaho|nevada|utah|or\b)"
    )
    # Allow if location matches OR if JD mentions "US-based" / "US only" / "anywhere in the US" / "Remote US"
    jd_us_signal = re.search(
        r"\b(us[- ]based|us[- ]only|us[- ]remote|anywhere in the (us|united states)|united states|us citizens? encouraged|open to (any|all) us|100% remote.*us|work from anywhere in the us|us time zone|us timezone)\b",
        jd_lower
    )
    # Block obvious non-US signals (safety check on JD body)
    non_us_signal = re.search(
        r"\b(eu only|emea only|apac only|india|bangalore|mumbai|london|berlin|paris|sydney|tel aviv|toronto|vancouver|amsterdam|dublin|barcelona|madrid|rome|milan|melbourne|auckland|hong kong|singapore|tokyo|seoul|beijing|shanghai|poland|czech|hungary|romania|bulgaria|greece|portugal|spain|italy|germany|france|netherlands|sweden|norway|denmark|finland|switzerland|austria|belgium)\b",
        jd_lower
    )
    if non_us_signal and not re.search(loc_pattern, loc):
        # JD body mentions non-US location and location doesn't say US
        return False, f"non-US signal in JD: {non_us_signal.group(0)}"
    if not (re.search(loc_pattern, loc) or jd_us_signal):
        return False, f"location: {location}"

    # US-citizen-only gate
    for pat in US_CITIZEN_BLOCK:
        if re.search(pat, jd_lower):
            return False, "us citizen only"

    return True, None


def ensure_dir(p: str) -> None:
    os.makedirs(p, exist_ok=True)


def write_report(matches: list, today_pretty: str, today: str):
    """Append to today's external-ats report (don't clobber; one line per job)."""
    ensure_dir(OUTPUT_DIR)
    output_file = os.path.join(OUTPUT_DIR, f"external-ats-{today}.txt")

    # Read existing content (so multiple ticks per day append, not overwrite)
    existing = ""
    if os.path.exists(output_file):
        with open(output_file, "r", encoding="utf-8") as f:
            existing = f.read()

    # Find already-listed URLs (to avoid duplicates from re-ticks)
    listed_urls = set(re.findall(r"<(https?://[^>]+)>", existing))

    new_lines = []
    new_count = 0
    for m in matches:
        url = m.get("external_url") or m.get("linkedin_url") or "?"
        if url in listed_urls:
            continue
        listed_urls.add(url)
        new_count += 1
        posted = m.get("posted", "?")
        company = m.get("company", "?")
        title = m.get("title", "?")
        location = m.get("location", "?")

        def safe(s):
            return str(s).replace("|", "\\|")

        new_lines.append(f"| {posted} | {safe(company)} | {safe(title)} | {safe(location)} | <{safe(url)}> |")

    if new_count == 0 and not existing:
        # First tick of the day, no matches — still create the file
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(f"# External ATS Openings — {today_pretty}\n")
            f.write(f"# Profile-matched (excludes Staff/Principal/Director/VP + non-US + citizen-only)\n")
            f.write(f"# Auto-applied separately via LinkedIn Easy Apply (different pipeline).\n")
            f.write(f"# Scan run: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
            f.write("| Posted | Company | Role | Location | Link |\n")
            f.write("|--------|---------|------|----------|------|\n")
            f.write("| (no matching external ATS jobs found yet today) | | | | |\n")
        return output_file, 0

    # First tick today — write header
    if not existing:
        existing = (
            f"# External ATS Openings — {today_pretty}\n"
            f"# Profile-matched (excludes Staff/Principal/Director/VP + non-US + citizen-only)\n"
            f"# Auto-applied separately via LinkedIn Easy Apply (different pipeline).\n"
            f"# Scan run: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            f"| Posted | Company | Role | Location | Link |\n"
            f"|--------|---------|------|----------|------|\n"
        )

    with open(output_file, "w", encoding="utf-8") as f:
        f.write(existing.rstrip() + "\n")
        for line in new_lines:
            f.write(line + "\n")

        # Add a plain copy/paste section if anything was added
        if new_count > 0:
            f.write("\n--- Plain copy/paste ---\n\n")
            for m in matches:
                url = m.get("external_url") or m.get("linkedin_url") or "?"
                if url in listed_urls and (m.get("external_url") or m.get("linkedin_url")):
                    posted = m.get("posted", "?")
                    company = m.get("company", "?")
                    title = m.get("title", "?")
                    f.write(f"[{posted}] {title} @ {company}\n  {url}\n\n")

    return output_file, new_count


def main():
    today = datetime.now().strftime("%Y-%m-%d")
    today_pretty = datetime.now().strftime("%B %d, %Y")
    log(f"=== External ATS scan for {today_pretty} ===")

    # 1. Navigate to search
    if not navigate(SEARCH_URL):
        log("FATAL: failed to navigate")
        return
    time.sleep(5)

    # 2. No additional filters — we want BOTH Easy Apply and external ATS jobs
    time.sleep(2)

    # 3. Extract jobs
    jobs = extract_jobs()
    log(f"jobs found: {len(jobs)}")
    # We'll examine ALL jobs (not just non-EA from card list, since that flag can be unreliable);
    # we'll determine "external" by checking the detail page's Apply button href.
    log(f"candidates to inspect: {len(jobs)}")

    if not jobs:
        log("no candidates this tick")
        write_report([], today_pretty, today)
        return

    # 4. For each job, open it, read JD, determine external vs Easy Apply, evaluate
    matches = []
    for i, job in enumerate(jobs, 1):
        log(f"[{i}/{len(jobs)}] {job['title'][:50]} @ {job['company'][:20]}")
        if not navigate(job["href"]):
            log(f"  skip: navigate failed")
            continue
        time.sleep(4)

        # Already applied?
        already = evaluate("return document.body.innerText.includes('Application submitted');")
        if already.get("value"):
            log(f"  skip: already applied")
            continue

        # Get JD + metadata
        jd = get_job_description()
        meta = get_job_metadata()

        title = meta.get("title") or job["title"]
        company = meta.get("company") or job["company"]
        location = meta.get("location") or "?"
        posted = meta.get("posted") or job["time"]
        external_url = meta.get("external_url") or job["href"]

        # Determine if this is an external ATS job OR pure Easy Apply.
        # Some jobs have BOTH — if there's a real external Apply link, treat as external.
        # If only Easy Apply (no external href), skip — handled by Easy Apply pipeline.
        if not external_url or "linkedin.com/jobs/view" in external_url:
            log(f"  skip: Easy Apply only (handled by separate pipeline)")
            continue

        # Apply filters
        ok, reason = passes_filters(title, jd, location, posted)
        if not ok:
            log(f"  skip: {reason}")
            continue

        log(f"  ✅ MATCH: {title[:50]} @ {company[:20]}")
        matches.append({
            "title": title,
            "company": company,
            "location": location,
            "posted": posted,
            "external_url": external_url,
            "linkedin_url": job["href"],
        })

    # 5. Write report
    output_file, n_new = write_report(matches, today_pretty, today)
    log(f"wrote: {output_file}")
    log(f"  new matches this tick: {n_new}")
    log(f"  total matches today: {len(matches) + 0}")  # current tick only


if __name__ == "__main__":
    main()