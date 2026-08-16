#!/usr/bin/env node
/**
 * run-automation.mjs -- CareerOps Automated Job Search Flow
 * 
 * Runs:
 *   1. scan-ats-full.mjs — Wide ATS scan (8,333+ companies on Greenhouse alone)
 *   2. scan.mjs — Supplementary company-tracked scan (portals.yml)
 *   3. Evaluate NEW pipeline items
 *   4. Email if new qualifying jobs (≥ 4.0)
 *
 * Only sends email when NEW jobs from THIS run pass evaluation threshold.
 */

import { readFileSync, writeFileSync, existsSync, appendFileSync } from 'fs';
import { fileURLToPath } from 'url';
import path from 'path';
import { spawn } from 'child_process';
import nodemailer from 'nodemailer';
import yaml from 'js-yaml';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const AUTO_LOG = `${__dirname}/data/automation-log.tsv`;
const PIPELINE = `${__dirname}/data/pipeline.md`;
const HERMES_CFG = path.join(process.env.HERMES_HOME || path.join(process.env.APPDATA || '~', '.hermes', 'profiles', 'careeropsjob'), 'config.yaml');

function loadEmailConfig() {
  try {
    if (existsSync(HERMES_CFG)) {
      const c = yaml.load(readFileSync(HERMES_CFG, 'utf-8')) || {};
      return {
        host: c.email_smtp_host || c.email?.smtp_host || 'smtp.gmail.com',
        port: parseInt(c.email_smtp_port || c.email?.smtp_port || '587'),
        user: c.email_address || c.email?.address || 'sidharthay74@gmail.com',
        pass: c.email_password || c.email?.password || ''
      };
    }
  } catch (e) {
    log(`Warning: Could not load config: ${e.message}`);
  }
  return { host: 'smtp.gmail.com', port: 587, user: 'sidharthay74@gmail.com', pass: '' };
}

const ECFG = loadEmailConfig();
const THRESHOLD = 3.5;
const HIGH_EMAIL_THRESHOLD = 4.0;
// Per-run eval cap. The pipeline used to cap at 50 (process-management safety)
// but the user wants every US-only pipeline item scored when budget allows.
// 300 covers the realistic worst case (3 boards each yielding ~100 fresh
// jobs per 48-hour window) while still bounding worst-case cost and time.
// Concurrency 3 keeps per-item wall time reasonable; 300 items finish in
// ~17 minutes at ~30s/item.
const MAX_EVAL_PER_RUN = 300;
// Per-ATS scan caps (companies per run). Big three (Greenhouse/Workday/
// BambooHR) full directories are ~8.3k / ~12.9k / ~11.3k; Lever ~4.4k and
// Ashby ~3.2k. At the measured ~1,000 boards/min, 5,000 + 1,500 ≈ 18 min of
// scanning per run, and the rotating cursor still covers every live board at
// least once a day across the 5 daily runs. Timeouts give each pass ~2x its
// expected runtime so a slow provider can't kill the run.
const BIG_ATS_LIMIT = 5000;
const SMALL_ATS_LIMIT = 1500;
const BIG_ATS_TIMEOUT_MS = 30 * 60_000;
const SMALL_ATS_TIMEOUT_MS = 10 * 60_000;
const EVAL_CONCURRENCY = 3; // Evaluate 3 jobs in parallel
const EVALS_FROM_THIS_RUN = [];
const ALL_EVALS = [];

function log(m) { console.log(`[${new Date().toISOString()}] ${m}`); }

function etScanStamp() {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
    hourCycle: 'h23', hour: '2-digit', minute: '2-digit',
  }).formatToParts(new Date());
  const get = (t) => parts.find(p => p.type === t)?.value || '';
  return `${get('year')}-${get('month')}-${get('day')}_${get('hour')}-${get('minute')}`;
}

function runCmd(cmd, args, opts = {}) {
  // acceptNonZero: when true, return the (possibly partial) output even if
  // the child exits with a non-zero status. Used for scan passes where one
  // tenant hitting HTTP 429 or a per-tenant truncation should not crash the
  // whole pipeline — we want to keep going to the next pass with whatever
  // matches the failing pass managed to collect.
  const acceptNonZero = opts.acceptNonZero === true;
  return new Promise((res, rej) => {
    const c = spawn(cmd, args, { cwd: __dirname, stdio: ['ignore', 'pipe', 'pipe'], ...opts });
    let o = '', e = '';
    c.stdout.on('data', d => o += d.toString());
    c.stderr.on('data', d => e += d.toString());
    const t = setTimeout(() => { c.kill('SIGTERM'); rej(new Error(`Timed out after ${opts.timeout||180000}ms`)); }, opts.timeout || 180000);
    c.on('close', code => {
      clearTimeout(t);
      if (code === 0 || acceptNonZero) res(o.trim());
      else rej(new Error(`Exited ${code}: ${e}`));
    });
    c.on('error', err => { clearTimeout(t); rej(err); });
  });
}

function getPipelineItems() {
  if (!existsSync(PIPELINE)) return [];
  return readFileSync(PIPELINE, 'utf-8').split('\n').filter(l => /^- \[ \] /.test(l)).map(l => {
    const p = l.replace(/^- \[ \] /, '').split(' | ');
    // Find the location column (4th positional when present, skipping $ /
    // posted: / note: markers).
    let location = '';
    for (let i = 3; i < p.length; i++) {
      const cell = (p[i] || '').trim();
      if (!cell) continue;
      if (cell.startsWith('$')) continue;
      if (cell.startsWith('posted:')) continue;
      if (cell.startsWith('note:')) continue;
      location = cell;
      break;
    }
    return { url: p[0]?.trim() || '', company: p[1]?.trim() || '?', role: p[2]?.trim() || '?', location };
  });
}

// Zero-cost Stage 1: prioritize the strongest title/source matches before
// spending evaluator time. This ranks; it does not replace formal scoring.
// Also applies the US-only location filter (same one scan-ats-full uses) so
// non-US legacy entries are dropped before the LLM sees them.
import { buildLocationFilter as _buildLocationFilter } from './scan.mjs';
function rankStageOne(items, cfg) {
  const positive = (cfg.title_filter?.positive || []).map(String).map(x => x.toLowerCase());
  const negative = (cfg.title_filter?.negative || []).map(String).map(x => x.toLowerCase());
  const highIntent = [
    'ai engineer', 'applied ai engineer', 'ai solutions architect',
    'ai solutions engineer', 'ai product engineer', 'llm engineer',
    'rag engineer', 'machine learning engineer', 'data scientist',
    'mlops engineer', 'llmops engineer', 'ai automation engineer',
    'voice ai engineer', 'conversational ai engineer',
  ];
  const directHosts = ['greenhouse.io', 'lever.co', 'ashbyhq.com', 'myworkdayjobs.com', 'bamboohr.com'];
  const locationFilter = _buildLocationFilter(cfg.location_filter);
  return items
    .filter(item => {
      const role = item.role.toLowerCase();
      if (negative.some(term => role.includes(term))) return false;
      if (positive.length && !positive.some(term => role.includes(term))) return false;
      if (item.location && !locationFilter(item.location)) return false;
      return true;
    })
    .map(item => {
      const role = item.role.toLowerCase();
      const url = item.url.toLowerCase();
      const exact = highIntent.reduce((n, term) => n + (role.includes(term) ? 1 : 0), 0);
      const source = directHosts.some(host => url.includes(host)) ? 2 : 0;
      const junior = /\b(junior|associate|i)\b/.test(role) ? 1 : 0;
      return { ...item, _stageOneScore: exact * 10 + source + junior };
    })
    .sort((a, b) => b._stageOneScore - a._stageOneScore);
}

function markDone(url) {
  if (!existsSync(PIPELINE)) return;
  const esc = url.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  writeFileSync(PIPELINE, readFileSync(PIPELINE, 'utf-8').replace(new RegExp(`^(- \\[ \\] ${esc}).*$`, 'm'), ln => ln.replace('- [ ]', '- [x]')));
}

function lastRun() {
  if (!existsSync(AUTO_LOG)) return '2000-01-01';
  const lines = readFileSync(AUTO_LOG, 'utf-8').trim().split('\n').filter(Boolean);
  return lines.length ? (lines[lines.length - 1].split('\t')[0] || '2000-01-01') : '2000-01-01';
}

function logRun(ts, scanOk, nEval, sent, jobs) {
  writeFileSync(AUTO_LOG, !existsSync(AUTO_LOG) ? 'timestamp\tstatus\tevaluations\temail\tjobs\n' : '', { flag: 'a' });
  appendFileSync(AUTO_LOG, [ts, scanOk ? 'ok' : 'fail', nEval, sent ? 'yes' : 'no', jobs.map(j => `${j.company}:${j.role}`).join('; ') || 'none'].join('\t') + '\n');
}

function parseScanSummary(stdout) {
  // Pulls the headline stats out of one scan-ats-full.mjs pass. Returns null
  // for passes that didn't complete (timeout / error) so the merged summary
  // can show a clear "missing" indicator instead of pretending it ran.
  const grab = (re) => { const m = stdout.match(re); return m ? m[1].trim() : null; };
  const sources = grab(/Reverse ATS scan — ats:\s*([^\n|]+)/);
  const scanned = grab(/Companies scanned:\s+([^\n]+)/);
  const unreachable = grab(/Unreachable boards:\s*([^\n]+)/);
  const newMatches = grab(/New matches:\s+([^\n]+)/);
  const undatedDropped = grab(/Undated dropped:\s*([^\n]+)/);
  const undatedAssumed = grab(/Workday undated assumed:\s*([^\n]+)/);
  const knownDeadSkipped = grab(/Known-dead boards skipped:\s*([^\n]+)/);
  return {
    sources, scanned, unreachable, newMatches,
    undatedDropped, undatedAssumed, knownDeadSkipped,
  };
}

function renderScanPanel(title, parsed) {
  if (!parsed || !parsed.sources) {
    return `<div style="background:#fff3f3;border-left:4px solid #c0392b;padding:10px 14px;margin:6px 0;color:#922">⚠ ${title} — did not complete (timed out or errored)</div>`;
  }
  const rows = [
    ['Sources', parsed.sources],
    ['Companies scanned', parsed.scanned],
    ['Unreachable boards', parsed.unreachable],
    ['New matches', parsed.newMatches],
  ];
  if (parsed.undatedDropped) rows.push(['Undated dropped', parsed.undatedDropped.split('.').slice(0, 1)[0]]);
  if (parsed.undatedAssumed) rows.push(['Workday undated → "posted yesterday"', parsed.undatedAssumed.split(' ')[0]]);
  if (parsed.knownDeadSkipped) rows.push(['Known-dead boards skipped', parsed.knownDeadSkipped.split(' ')[0]]);
  const body = rows.map(([k, v]) =>
    `<tr><td style="padding:3px 10px;color:#555">${k}</td><td style="padding:3px 10px"><code>${v}</code></td></tr>`
  ).join('');
  return `<div style="background:#f5f5f5;border-left:4px solid #1B4F72;padding:10px 14px;margin:6px 0">
    <div style="font-weight:bold;color:#1B4F72;margin-bottom:6px">${title}</div>
    <table style="border-collapse:collapse;font-size:12px">${body}</table>
  </div>`;
}

async function sendEmail(highJobs, midJobs, lowJobs, unevaluatedJobs, scanPanelsHtml) {
  if (!ECFG.pass) { log('EMAIL NOT CONFIGURED'); return false; }
  if (!highJobs.length && !midJobs.length && !lowJobs.length && !unevaluatedJobs.length) {
    log('No jobs to report - skipping email');
    return false;
  }
  const subj = `CareerOps: ${highJobs.length}H · ${midJobs.length}M · ${lowJobs.length}L · ${unevaluatedJobs.length}U — ${new Date().toISOString().slice(0,10)}`;

  // ── Table builders ──
  const rowFor = (j, i, scoreCell, extra) =>
    `<tr${i%2===1?' style="background:#f8f8f8"':''}>
      <td style="padding:6px 10px">${j.company}</td>
      <td style="padding:6px 10px">${j.role}</td>
      ${scoreCell}
      <td style="padding:6px 10px"><a href="${j.url}" target="_blank">🔗 Apply</a></td>
      ${extra || ''}
    </tr>`;

  // High matches — bold score, ✅ Resume Ready (auto-PDFed in eval-batch.mjs).
  // When auto-tailoring is paused, the badge flips to ⏸ Paused so the user
  // isn't misled into clicking a "Ready" link that has no PDF behind it.
  const resumeBadge = (extra) => process.env.CAREEROPS_TAILORING_PAUSED === '1'
    ? `<td style="padding:6px 10px;text-align:center;color:#7F6000">⏸ Paused</td>`
    : `<td style="padding:6px 10px;text-align:center">✅ Ready</td>`;
  const highRows = highJobs.map((j, i) => rowFor(j, i,
    `<td style="padding:6px 10px;text-align:center"><b>${j.score.toFixed(1)}</b></td>`,
    resumeBadge()
  )).join('');

  // Medium matches also have an auto-generated resume because the trigger is >= 3.5.
  const midRows = midJobs.map((j, i) => rowFor(j, i,
    `<td style="padding:6px 10px;text-align:center">${j.score.toFixed(1)}</td>`,
    resumeBadge()
  )).join('');

  // Low matches (0.0–2.4) — score shown, no resume, shows rejection visibility
  const lowRows = lowJobs.map((j, i) => rowFor(j, i,
    `<td style="padding:6px 10px;text-align:center;color:#a00">${j.score.toFixed(1)}</td>`,
    ''
  )).join('');

  // Une valuated (Stage 1 ranked but LLM never reached them) — no score, has
  // apply link so the user can manually decide
  const unevaluatedRows = unevaluatedJobs.map((j, i) => rowFor(j, i,
    `<td style="padding:6px 10px;text-align:center;color:#888">—</td>`,
    ''
  )).join('');

  try {
    const t = nodemailer.createTransport({ host: ECFG.host, port: ECFG.port, secure: false, auth: { user: ECFG.user, pass: ECFG.pass } });
    await t.sendMail({
      from: `"CareerOps" <${ECFG.user}>`,
      to: ECFG.user,
      subject: subj,
      html: `<html><body style="font-family:Arial,sans-serif;max-width:800px">
        <h2 style="color:#1B4F72">🎯 CareerOps — Job Matches</h2>
        <p style="color:#666">${new Date().toISOString().slice(0,10)} — Auto-scanned + evaluated (cap ${MAX_EVAL_PER_RUN})</p>

        <details open style="background:#f5f8fa;border-left:4px solid #1B4F72;padding:8px 14px;margin:8px 0;color:#333;font-size:13px">
          <summary style="cursor:pointer;font-weight:bold;color:#1B4F72">📖 What each score means</summary>
          <table style="margin-top:6px;font-size:12px;border-collapse:collapse">
            <tr><td style="padding:2px 8px;color:#1B4F72;font-weight:bold">5.0</td><td style="padding:2px 8px">Perfect fit — exact role, location, salary, visa.</td></tr>
            <tr><td style="padding:2px 8px;color:#1B4F72;font-weight:bold">4.5–4.9</td><td style="padding:2px 8px">Strong fit — role matches your core stack, location + visa work.</td></tr>
            <tr><td style="padding:2px 8px;color:#1B4F72;font-weight:bold">4.0–4.4</td><td style="padding:2px 8px">Good fit — title + stack overlap; apply within 24h.</td></tr>
            <tr><td style="padding:2px 8px;color:#7F6000;font-weight:bold">3.5–3.9</td><td style="padding:2px 8px">Stretch — partial overlap; consider if senior-aligned.</td></tr>
            <tr><td style="padding:2px 8px;color:#a00;font-weight:bold">2.5–3.4</td><td style="padding:2px 8px">Weak fit — wrong level, domain, or location.</td></tr>
            <tr><td style="padding:2px 8px;color:#a00;font-weight:bold">0.0–2.4</td><td style="padding:2px 8px">Rejected — clearance/citizenship requirement, or no match at all.</td></tr>
          </table>
        </details>

        ${highJobs.length ? `
        <h3 style="color:#1B4F72">✅ High Match (4.0 – 5.0) — Resumes Ready</h3>
        <table style="border-collapse:collapse;width:100%;margin-bottom:20px">
          <thead><tr style="background:#1B4F72;color:white">
            <th style="padding:8px 10px;text-align:left">Company</th>
            <th style="padding:8px 10px;text-align:left">Role</th>
            <th style="padding:8px 10px;text-align:center">Score</th>
            <th style="padding:8px 10px;text-align:center">Apply</th>
            <th style="padding:8px 10px;text-align:center">Resume</th>
          </tr></thead>
          <tbody>${highRows}</tbody>
        </table>` : ''}

        ${midJobs.length ? `
        <h3 style="color:#7F6000">📋 Medium Match (3.5 – 3.9) — Resumes Ready</h3>
        <table style="border-collapse:collapse;width:100%;margin-bottom:20px">
          <thead><tr style="background:#7F6000;color:white">
            <th style="padding:8px 10px;text-align:left">Company</th>
            <th style="padding:8px 10px;text-align:left">Role</th>
            <th style="padding:8px 10px;text-align:center">Score</th>
            <th style="padding:8px 10px;text-align:center">Apply</th>
            <th style="padding:8px 10px;text-align:center">Resume</th>
          </tr></thead>
          <tbody>${midRows}</tbody>
        </table>` : ''}

        ${lowJobs.length ? `
        <h3 style="color:#a00">⛔ Low Match (0.0 – 2.4) — evaluated but rejected</h3>
        <table style="border-collapse:collapse;width:100%;margin-bottom:20px">
          <thead><tr style="background:#a00;color:white">
            <th style="padding:8px 10px;text-align:left">Company</th>
            <th style="padding:8px 10px;text-align:left">Role</th>
            <th style="padding:8px 10px;text-align:center">Score</th>
            <th style="padding:8px 10px;text-align:center">Apply</th>
          </tr></thead>
          <tbody>${lowRows}</tbody>
        </table>` : ''}

        ${unevaluatedJobs.length ? `
        <h3 style="color:#666">📋 Unevaluated (Stage 1 only — apply manually if interested)</h3>
        <p style="color:#666;font-size:12px;margin-top:0">${unevaluatedJobs.length} job${unevaluatedJobs.length === 1 ? '' : 's'} passed Stage 1 ranking but exceeded the eval cap of ${MAX_EVAL_PER_RUN}. Use the Apply link if you want to consider them.</p>
        <table style="border-collapse:collapse;width:100%;margin-bottom:20px">
          <thead><tr style="background:#666;color:white">
            <th style="padding:8px 10px;text-align:left">Company</th>
            <th style="padding:8px 10px;text-align:left">Role</th>
            <th style="padding:8px 10px;text-align:center">Score</th>
            <th style="padding:8px 10px;text-align:center">Apply</th>
          </tr></thead>
          <tbody>${unevaluatedRows}</tbody>
        </table>` : ''}

        <p style="color:#999;font-size:12px;margin-top:20px">
          CareerOps Pipeline · Tailored resumes are generated automatically for every score of 3.5 or higher.
        </p>
        ${process.env.CAREEROPS_TAILORING_PAUSED === '1' ? `
        <div style="background:#fff8e1;border-left:4px solid #f0a000;padding:10px 14px;margin:8px 0;color:#7F6000">
          ⏸ <b>Auto-tailoring is paused</b> for spot-checking. No new tailored PDFs will be generated
          until you set <code>CAREEROPS_TAILORING_PAUSED=0</code> in the cron env. Run
          <code>node on-demand-tools/tailor-resume.mjs reports/&lt;report&gt;.md --company="&lt;Co&gt;"</code>
          manually to generate any specific resume.
        </div>` : ''}

        <h3 style="color:#1B4F72;margin-top:24px">📊 Scan Coverage — this run</h3>
        ${scanPanelsHtml}
      </body></html>`
    });
    log(`Email sent to ${ECFG.user}`); return true;
  } catch (e) { log(`Email failed: ${e.message}`); return false; }
}

async function main() {
  const ts = new Date().toISOString();
  log(`=== Automation Started === Last run: ${lastRun()}`);
  try {
    log('Scanning 8,333+ companies via ATS API (wide)...');
    // Big three ATS providers get a 5,000-company cap per run (full directory
    // every ~2 runs); Lever + Ashby get 1,500 (~2-3 runs). Sequential
    // invocations share the same persistent rotation cursor safely.
    // acceptNonZero so a per-tenant failure in one pass doesn't kill the
    // entire pipeline — we still want the eval stage + email to run with
    // whatever matches the failing pass managed to collect.
    const bigScan = await runCmd('node', ['scan-ats-full.mjs', '--since', '2', '--limit', String(BIG_ATS_LIMIT), '--rotate', '--ats', 'greenhouse,workday,bamboohr'], { timeout: BIG_ATS_TIMEOUT_MS, acceptNonZero: true });
    let smallScan = null;
    try {
      smallScan = await runCmd('node', ['scan-ats-full.mjs', '--since', '2', '--limit', String(SMALL_ATS_LIMIT), '--rotate', '--ats', 'lever,ashby'], { timeout: SMALL_ATS_TIMEOUT_MS, acceptNonZero: true });
    } catch (e) { log(`Lever/Ashby scan fallback: ${e.message}`); }
    // Also scan tracked companies (portals.yml) for custom/niche ATS sources
    try { await runCmd('node', ['scan.mjs'], { timeout: 120000 }); } catch(e) { log(`Tracked scan fallback: ${e.message}`); }
    // HiringCafe: server-side pre-filter (US, no clearance, YOE 0-8, mid-level)
    // + our filters on top (title families, location policy, salary floor,
    // clearance/visa rejects). Same pipeline dedup/cooldown as ATS sources.
    try {
      await runCmd('node', ['one-off-scripts/hiringcafe-daily-pull.mjs'], { timeout: 120000 });
      await runCmd('node', ['one-off-scripts/hiringcafe-ingest.mjs'], { timeout: 60000 });
    } catch (e) { log(`HiringCafe scan fallback: ${e.message}`); }
    log('Scan done');
    // Clean legacy junk from pipeline: re-apply current filter to remove items
    // that would now be blocked by updated negative keywords
    try {
      const { buildTitleFilter } = await import('./scan.mjs');
      const cfg = yaml.load(readFileSync('./portals.yml', 'utf-8'));
      const tf = buildTitleFilter(cfg?.title_filter);
      const pLines = String(readFileSync('./data/pipeline.md', 'utf-8')).split('\n');
      const [kept, removed] = [[], []];
      for (const line of pLines) {
        if (!/^- \[[ x]\] /.test(line)) { kept.push(line); continue; }
        const url = line.replace(/^- \[[ x]\] /, '').split(' | ')[0]?.trim();
        const role = line.split(' | ')[2]?.trim() || '';
        if (url && role && (!tf(role))) { removed.push(line); continue; }
        kept.push(line);
      }
      if (removed.length) {
        writeFileSync('./data/pipeline.md', kept.join('\n'));
        log(`Pipeline cleanup: removed ${removed.length} legacy items that no longer match filter`);
      }
    } catch(e) { log(`Pipeline cleanup skipped: ${e.message}`); }
    const cfg = yaml.load(readFileSync('./portals.yml', 'utf-8')) || {};
    const items = rankStageOne(getPipelineItems(), cfg).slice(0, MAX_EVAL_PER_RUN);
    // evaluatedUrls is declared OUTSIDE the if (items.length) block because
    // it's also read below it (line ~408) to compute the unevaluated list.
    // Keeping the const block-scoped to the if-block was a ReferenceError
    // waiting to happen — see git history for the 2026-08-11 incident.
    const evaluatedUrls = new Set();
    if (items.length) {
      log(`Evaluating ${items.length} pipeline items via Hermes agent...`);
      const scanStamp = etScanStamp();
      let evalOut = '';
      let evalErr = null;
      try {
        // TAILORING PAUSE GATE (2026-08-12): user requested a one-day pause on
        // auto-tailoring so they can spot-check the latest output. Set
        // CAREEROPS_TAILORING_PAUSED=0 in the cron env to resume.
        const tailorPaused = process.env.CAREEROPS_TAILORING_PAUSED === '1';
        log(`Tailoring auto-trigger: ${tailorPaused ? 'PAUSED (CAREEROPS_TAILORING_PAUSED=1)' : 'enabled'}`);
        const env = tailorPaused ? { ...process.env, CAREEROPS_TAILORING_PAUSED: '1' } : process.env;
        evalOut = await runCmd('node', ['eval-batch.mjs', '--max=' + MAX_EVAL_PER_RUN, `--stamp=${scanStamp}`], { timeout: 7200000, env }); // 2h
        log('Eval done');
      } catch(e) { evalErr = e; log(`Eval batch error: ${e.message}`); }

      // Parse eval output for scores — format: "Score: X.X/5 | company | role | summary | url"
      // Capture every evaluated URL so we can compute the une valuated list below.
      const scoreLines = evalOut.matchAll(/Score:\s*([\d.]+)\/5\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^\s]+)/g);
      for (const m of scoreLines) {
        const sc = parseFloat(m[1]);
        const url = m[5].trim();
        evaluatedUrls.add(url);
        if (!isNaN(sc)) {
          ALL_EVALS.push({ company: m[2].trim(), role: m[3].trim(), score: sc, url, ts: new Date().toISOString().slice(0,10) });
          if (sc >= THRESHOLD) {
            EVALS_FROM_THIS_RUN.push({ company: m[2].trim(), role: m[3].trim(), score: sc, url, ts: new Date().toISOString().slice(0,10) });
          }
        }
      }
      // Merge tracker additions into data/applications.md (required after each batch) — OUTSIDE try/catch
      try {
        await runCmd('node', ['merge-tracker.mjs'], { timeout: 120000 });
        log('Tracker merged');
      } catch(e) { log(`Tracker merge failed: ${e.message}`); }

      // Watchdog: log eval failure but still proceed with what completed
      if (evalErr) {
        logRun(ts, true, EVALS_FROM_THIS_RUN.length, false, EVALS_FROM_THIS_RUN); // scan ok, eval had error
      }
    } else {
      log('No pipeline items to evaluate');
    }
    const good = EVALS_FROM_THIS_RUN.filter(e => e.score >= HIGH_EMAIL_THRESHOLD && !isNaN(e.score));
    const mid = ALL_EVALS.filter(e => e.score >= THRESHOLD && e.score < HIGH_EMAIL_THRESHOLD && !isNaN(e.score));
    // Low scores (0.0–2.4): evaluated but not relevant. Show them so the user
    // can see what got rejected and why.
    const low = ALL_EVALS.filter(e => e.score < THRESHOLD && !isNaN(e.score));
    // Une valuated: items that passed Stage 1 ranking but exceeded MAX_EVAL_PER_RUN
    // or weren't in the ranking window (e.g., legacy entries without score yet).
    // Computed from the pre-eval ranking we already computed at line 304.
    const rankedUrls = new Set(items.map(i => i.url));
    const unevaluatedUrls = items.filter(i => !evaluatedUrls.has(i.url)).map(i => ({
      url: i.url, company: i.company, role: i.role, location: i.location || ''
    }));
    log(`Qualifying from this run: ${good.length} high (≥4.0) + ${mid.length} medium (3.5-3.9) + ${low.length} low (0-2.4) + ${unevaluatedUrls.length} unevaluated`);
    const scanPanelsHtml = [
      renderScanPanel('Big three (Greenhouse + Workday + BambooHR)', parseScanSummary(bigScan)),
      renderScanPanel('Lever + Ashby', parseScanSummary(smallScan)),
    ].join('');
    const sent = await sendEmail(good, mid, low, unevaluatedUrls, scanPanelsHtml);
    logRun(ts, true, items.length, sent, good);
    log(`Done. Evals: ${items.length}, High: ${good.length}, Medium: ${mid.length}, Low: ${low.length}, Unevaluated: ${unevaluatedUrls.length}, Email: ${sent}`);
  } catch(e) { log(`Failed: ${e.message}`); logRun(ts, false, 0, false, []); process.exit(1); }
}

main();