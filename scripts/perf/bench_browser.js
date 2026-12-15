#!/usr/bin/env node
/**
 * Browser bench (Playwright + Chromium): what a person actually waits for.
 *
 * For every page: TTFB, DOMContentLoaded, load, DOM node count and long
 * tasks (count, longest, total blocking time). On the All Tasks table it
 * also measures the response to a row-checkbox click and to "select all".
 *
 * Click latency is the Event Timing duration of the interaction (input to
 * next paint, the same thing INP reports). Chromium only reports
 * interactions of 16 ms or longer, so a faster click shows as "< 16 ms".
 * The handler time (click until the microtask queue drains) is reported
 * next to it for diagnosis.
 *
 * Usually started by scripts/perf/run.py, which supplies the arguments:
 *
 *   node scripts/perf/bench_browser.js --url http://127.0.0.1:8765 \
 *     --cookie sessionid=abc --pages '[{"key":"inbox","label":"Inbox","path":"/perf/inbox/"}]'
 *
 * Needs the `playwright` package and a Chromium it can launch
 * (`npm i --no-save playwright && npx playwright install chromium`).
 */

const { chromium } = require("playwright");

const ROW = "tr.acta-row";
const ROW_CHECKBOX = "input.acta-row-check";
const SELECT_ALL = "thead input.acta-checkbox";
const CLICK_PAGE = "all_tasks_table";
const SETTLE_MS = 1500;

/**
 * Parse `--name value` pairs from argv.
 *
 * @returns {Object<string, string>} Parsed options.
 */
function parseArgs() {
  const out = {};
  const argv = process.argv.slice(2);
  for (let i = 0; i < argv.length; i += 2) {
    out[argv[i].replace(/^--/, "")] = argv[i + 1];
  }
  return out;
}

/**
 * Installed before any page script: buffers long tasks and event timings.
 */
function initObservers() {
  window.__perf = { longTasks: [], events: [] };
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) window.__perf.longTasks.push(e.duration);
    }).observe({ type: "longtask", buffered: true });
  } catch (_) {}
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        if (e.interactionId) {
          window.__perf.events.push({ start: e.startTime, duration: e.duration, id: e.interactionId });
        }
      }
    }).observe({ type: "event", durationThreshold: 16, buffered: true });
  } catch (_) {}
}

/**
 * Return the median of a numeric array, or null when empty.
 *
 * @param {number[]} values Numbers to summarise.
 * @returns {number|null} The median.
 */
function median(values) {
  const v = values.filter((x) => x !== null && x !== undefined).sort((a, b) => a - b);
  if (!v.length) return null;
  const mid = Math.floor(v.length / 2);
  return v.length % 2 ? v[mid] : (v[mid - 1] + v[mid]) / 2;
}

/**
 * Load `url` once and read navigation timing, DOM size and long tasks.
 *
 * @param {import("playwright").Page} page Playwright page.
 * @param {string} url Absolute URL.
 * @returns {Promise<Object>} Raw metrics of this load.
 */
async function loadOnce(page, url) {
  const response = await page.goto(url, { waitUntil: "load", timeout: 180000 });
  await page.waitForTimeout(SETTLE_MS);
  const metrics = await page.evaluate(() => {
    const nav = performance.getEntriesByType("navigation")[0];
    const lt = window.__perf.longTasks;
    return {
      ttfb: nav.responseStart,
      dcl: nav.domContentLoadedEventEnd,
      load: nav.loadEventEnd,
      transfer: nav.transferSize,
      domNodes: document.getElementsByTagName("*").length,
      longTaskCount: lt.length,
      longTaskMax: lt.length ? Math.max(...lt) : 0,
      tbt: lt.reduce((sum, d) => sum + Math.max(0, d - 50), 0),
    };
  });
  metrics.status = response ? response.status() : null;
  return metrics;
}

/**
 * Click `locator` and measure both the interaction duration and the handler time.
 *
 * @param {import("playwright").Page} page Playwright page.
 * @param {import("playwright").Locator} locator Element to click.
 * @param {import("playwright").Locator} [hoverTarget] Element to hover before the trusted click.
 * @returns {Promise<{interaction: number|null, handler: number}>} Milliseconds.
 */
async function measureClick(page, locator, hoverTarget) {
  await locator.scrollIntoViewIfNeeded();
  const handle = await locator.elementHandle();
  const handler = await page.evaluate(async (el) => {
    const t0 = performance.now();
    el.click();
    await new Promise((r) => setTimeout(r, 0));
    return performance.now() - t0;
  }, handle);
  await page.waitForTimeout(300);
  // Row checkboxes are ``visibility: hidden`` until the row is hovered, as
  // for a real pointer; hover first so the trusted click lands on the box.
  if (hoverTarget) await hoverTarget.hover();
  const mark = await page.evaluate(() => performance.now());
  await locator.click();
  await page.waitForTimeout(500);
  const interaction = await page.evaluate((since) => {
    const hits = window.__perf.events.filter((e) => e.start >= since);
    return hits.length ? Math.max(...hits.map((e) => e.duration)) : null;
  }, mark);
  return { interaction, handler };
}

/**
 * Measure row-checkbox and select-all responsiveness on the current page.
 *
 * Each row is clicked twice (scripted, then trusted input), so it ends
 * where it started. Select-all is measured the same way.
 *
 * @param {import("playwright").Page} page Playwright page already on the table.
 * @returns {Promise<Object>} Median and raw click timings.
 */
async function measureClicks(page) {
  const rows = page.locator(`${ROW}:visible`);
  const count = Math.min(await rows.count(), 5);
  const rowRuns = [];
  for (let i = 0; i < count; i++) {
    const row = rows.nth(i);
    rowRuns.push(await measureClick(page, row.locator(ROW_CHECKBOX), row));
  }
  const selectAll = (await page.locator(SELECT_ALL).count())
    ? await measureClick(page, page.locator(SELECT_ALL).first())
    : null;
  return {
    rowInteraction: median(rowRuns.map((r) => r.interaction)),
    rowInteractionBelowThreshold: rowRuns.filter((r) => r.interaction === null).length,
    rowHandler: median(rowRuns.map((r) => r.handler)),
    selectAllInteraction: selectAll ? selectAll.interaction : null,
    selectAllHandler: selectAll ? selectAll.handler : null,
    rowsClicked: count,
  };
}

/**
 * Run the bench and print the raw results as JSON on stdout.
 */
async function main() {
  const args = parseArgs();
  const base = (args.url || "http://127.0.0.1:8765").replace(/\/$/, "");
  const runs = parseInt(args.runs || "3", 10);
  const pages = JSON.parse(args.pages || "[]");
  const [cookieName, ...rest] = (args.cookie || "").split("=");
  if (!pages.length || !cookieName) {
    console.error("usage: bench_browser.js --url URL --cookie name=value --pages JSON [--runs N]");
    process.exit(2);
  }
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await context.addCookies([{ name: cookieName, value: rest.join("="), url: base }]);
  await context.addInitScript(initObservers);
  const page = await context.newPage();

  const results = {};
  for (const { key, path } of pages) {
    const url = base + path;
    await loadOnce(page, url);
    const loads = [];
    for (let i = 0; i < runs; i++) loads.push(await loadOnce(page, url));
    const summary = { status: loads[loads.length - 1].status };
    for (const field of ["ttfb", "dcl", "load", "domNodes", "longTaskCount", "longTaskMax", "tbt", "transfer"]) {
      summary[field] = median(loads.map((l) => l[field]));
    }
    if (key === CLICK_PAGE) summary.clicks = await measureClicks(page);
    results[key] = summary;
    console.error(`browser: ${key} done`);
  }
  await browser.close();
  process.stdout.write(JSON.stringify(results, null, 2));
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
