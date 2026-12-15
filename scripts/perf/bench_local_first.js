#!/usr/bin/env node
/**
 * Local-first All Tasks bench (S8, ADR 0042): the same table fed from the
 * server (``?beta=0``, ADR 0039) and from the browser's synced database
 * (``?beta=1``), measured side by side in one Chromium profile.
 *
 * For each mode it reports:
 *
 * - reload: full page load until the table's rows are on screen
 *   (``acta:rows-painted``), repeated, after one warm-up visit;
 * - nav: a click on the sidebar's All Tasks link from Inbox (htmx-boosted)
 *   until the rows are on screen;
 * - remote: another user changes a visible task's status through
 *   ``PATCH /api/v1/tasks/<id>/``; time from send until the table's model
 *   holds the new status.
 *
 * Then it checks that both modes give the same records: every field of
 * every record the server sends matches the local one, and the visible
 * set is the same. Finally ``--cold`` measures a first visit on a device
 * with an empty profile (initial sync included).
 *
 * Needs Django on --url with ``POWERSYNC_JWT_PRIVATE_KEY`` set and PowerSync
 * running (docs/operations.md, "Local-first sync spike"), plus a session
 * cookie for the viewer and an API token for the other user:
 *
 *   node scripts/perf/bench_local_first.js --url http://127.0.0.1:8765 \
 *     --workspace perf --session <sessionid> --token <api token> --runs 5 --cold
 */

const fs = require("fs");
const os = require("os");
const path = require("path");
const { chromium } = require("playwright");

const PAINTED = "acta:rows-painted";

/**
 * Parse ``--key value`` arguments.
 *
 * @returns {object} Options.
 */
function parseArgs() {
  const out = { url: "http://127.0.0.1:8765", workspace: "perf", runs: 5, cold: false };
  const argv = process.argv.slice(2);
  for (let i = 0; i < argv.length; i++) {
    const key = argv[i].replace(/^--/, "");
    if (key === "cold") out.cold = true;
    else out[key] = argv[++i];
  }
  out.runs = Number(out.runs);
  return out;
}

/**
 * Median of a list of numbers.
 *
 * @param {number[]} values Samples.
 * @returns {number} The median, or NaN for none.
 */
function median(values) {
  const s = values.filter((v) => v >= 0).sort((a, b) => a - b);
  return s.length ? s[Math.floor(s.length / 2)] : NaN;
}

/**
 * Open a persistent Chromium profile signed in as the viewer.
 *
 * @param {object} opts Options.
 * @param {string} dir Profile directory.
 * @returns {Promise<object>} ``{ctx, page}``.
 */
async function open(opts, dir) {
  const host = new URL(opts.url).hostname;
  const ctx = await chromium.launchPersistentContext(dir, { viewport: { width: 1440, height: 900 } });
  await ctx.addCookies([
    { name: "sessionid", value: opts.session, domain: host, path: "/" },
    { name: "acta_view_mode", value: "table", domain: host, path: "/" },
  ]);
  return { ctx, page: await ctx.newPage() };
}

/**
 * Wait until the table has painted rows.
 *
 * @param {object} page Playwright page.
 */
async function waitPainted(page) {
  await page.waitForFunction((m) => performance.getEntriesByName(m).length > 0, PAINTED, { timeout: 120000 });
}

/**
 * Full reloads until rows are on screen.
 *
 * @param {object} page Playwright page.
 * @param {string} url All Tasks URL with ``?beta=``.
 * @param {number} runs Repetitions.
 * @returns {Promise<number[]>} Milliseconds per run.
 */
async function reloads(page, url, runs) {
  const out = [];
  for (let i = 0; i < runs; i++) {
    await page.goto(url, { waitUntil: "load" });
    await waitPainted(page);
    out.push(await page.evaluate((m) => performance.getEntriesByName(m)[0].startTime, PAINTED));
    await page.waitForTimeout(1500);
  }
  return out;
}

/**
 * Sidebar click from Inbox to All Tasks.
 *
 * A run whose rows never appear (15 s) counts as -1 and is left out of
 * the median.
 *
 * @param {object} page Playwright page.
 * @param {object} opts Options.
 * @returns {Promise<number[]>} Milliseconds per run.
 */
async function navigations(page, opts) {
  const out = [];
  const link = `a[href="/${opts.workspace}/tasks/"]`;
  for (let i = 0; i < opts.runs; i++) {
    await page.goto(`${opts.url}/${opts.workspace}/inbox/`, { waitUntil: "load" });
    await page.waitForTimeout(1000);
    await page.evaluate(() => performance.clearMarks());
    const t0 = await page.evaluate(() => performance.now());
    await page.click(link);
    try {
      await page.waitForFunction((m) => performance.getEntriesByName(m).length > 0, PAINTED, { timeout: 15000 });
    } catch (_) {
      out.push(-1);
      continue;
    }
    out.push(await page.evaluate(({ m, t0 }) => performance.getEntriesByName(m)[0].startTime - t0, { m: PAINTED, t0 }));
  }
  return out;
}

/**
 * Another user's status change, until the table's model has it.
 *
 * @param {object} page Playwright page, on All Tasks.
 * @param {object} opts Options.
 * @returns {Promise<number[]>} Milliseconds per run (-1 when not seen in 10 s).
 */
async function remoteChanges(page, opts) {
  const statuses = ["in-progress", "in-review", "to-do"];
  const out = [];
  await page.waitForTimeout(2000);
  for (let i = 0; i < opts.runs * 2; i++) {
    const { id, current } = await page.evaluate(() => {
      const t = window.ActaTaskTable.tableFor(document.querySelector("tbody[data-vtable]"));
      const rec = t.view[5];
      return { id: rec.id, current: rec.task.status };
    });
    const target = statuses[(statuses.indexOf(current) + 1) % statuses.length];
    const seen = page.evaluate(
      ({ id, target }) =>
        new Promise((resolve) => {
          const t0 = performance.now();
          const tick = () => {
            const t = window.ActaTaskTable.tableFor(document.querySelector("tbody[data-vtable]"));
            const rec = t && t.byId.get(id);
            if (rec && rec.task.status === target) resolve(performance.now() - t0);
            else if (performance.now() - t0 > 10000) resolve(-1);
            else requestAnimationFrame(tick);
          };
          tick();
        }),
      { id, target },
    );
    const resp = await fetch(`${opts.url}/api/v1/tasks/${id}/`, {
      method: "PATCH",
      headers: { Authorization: `Token ${opts.token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ status: target }),
    });
    if (!resp.ok) throw new Error(`PATCH ${resp.status}`);
    out.push(await seen);
    await page.waitForTimeout(400);
  }
  return out;
}

/**
 * Records of the table currently on the page.
 *
 * @param {object} page Playwright page.
 * @returns {Promise<object>} ``{view, recs}``.
 */
async function dumpRecords(page) {
  await page.waitForTimeout(2000);
  return page.evaluate(() => {
    const t = window.ActaTaskTable.tableFor(document.querySelector("tbody[data-vtable]"));
    return {
      view: t.view.map((r) => r.id),
      recs: Object.fromEntries(t.records.map((r) => [r.id, { ds: r.dataset, task: r.task }])),
    };
  });
}

/**
 * Compare the server's records with the local ones.
 *
 * @param {object} server Dump of ``?beta=0``.
 * @param {object} local Dump of ``?beta=1``.
 * @returns {object} Counts and the first difference per field.
 */
function compare(server, local) {
  const out = { serverRecords: Object.keys(server.recs).length, localRecords: Object.keys(local.recs).length, fieldDiffs: 0, first: {} };
  Object.entries(server.recs).forEach(([id, a]) => {
    const b = local.recs[id];
    if (!b) {
      out.missingLocally = (out.missingLocally || 0) + 1;
      return;
    }
    ["ds", "task"].forEach((part) => {
      new Set([...Object.keys(a[part]), ...Object.keys(b[part])]).forEach((k) => {
        if (JSON.stringify(a[part][k]) !== JSON.stringify(b[part][k])) {
          out.fieldDiffs += 1;
          out.first[`${part}.${k}`] = out.first[`${part}.${k}`] || [id, a[part][k], b[part][k]];
        }
      });
    });
  });
  const sv = new Set(server.view);
  const lv = new Set(local.view);
  out.visible = [server.view.length, local.view.length];
  out.visibleOnlyServer = [...sv].filter((id) => !lv.has(id)).length;
  out.visibleOnlyLocal = [...lv].filter((id) => !sv.has(id)).length;
  out.sameOrder = JSON.stringify(server.view) === JSON.stringify(local.view);
  return out;
}

(async () => {
  const opts = parseArgs();
  const base = `${opts.url}/${opts.workspace}/tasks/`;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "acta-lf-"));
  const result = { workspace: opts.workspace, runs: opts.runs };
  const { ctx, page } = await open(opts, dir);
  const firstStart = Date.now();
  await page.goto(`${base}?beta=1`, { waitUntil: "load" });
  await waitPainted(page);
  result.warmupFirstVisitMs = Date.now() - firstStart;
  await page.waitForTimeout(3000);
  for (const mode of ["server", "local"]) {
    const url = `${base}?beta=${mode === "local" ? 1 : 0}`;
    const reload = await reloads(page, url, opts.runs);
    const nav = await navigations(page, opts);
    await page.goto(url, { waitUntil: "load" });
    await waitPainted(page);
    const remote = await remoteChanges(page, opts);
    result[mode] = { reload, nav, remote, medians: { reload: median(reload), nav: median(nav), remote: median(remote) } };
  }
  await page.goto(`${base}?beta=0`, { waitUntil: "load" });
  await waitPainted(page);
  const server = await dumpRecords(page);
  await page.goto(`${base}?beta=1`, { waitUntil: "load" });
  await waitPainted(page);
  const local = await dumpRecords(page);
  result.equivalence = compare(server, local);
  await ctx.close();
  fs.rmSync(dir, { recursive: true, force: true });
  if (opts.cold) {
    const coldDir = fs.mkdtempSync(path.join(os.tmpdir(), "acta-lf-cold-"));
    const cold = await open(opts, coldDir);
    await cold.page.goto(`${base}?beta=1`, { waitUntil: "load" });
    await waitPainted(cold.page);
    result.coldFirstVisit = await cold.page.evaluate((m) => ({
      paintedMs: performance.getEntriesByName(m)[0].startTime,
      stats: window.ActaLocalFirst.stats,
    }), PAINTED);
    await cold.ctx.close();
    fs.rmSync(coldDir, { recursive: true, force: true });
  }
  console.log(JSON.stringify(result, null, 2));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
