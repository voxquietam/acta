#!/usr/bin/env node
/**
 * Inline-edit bench (Playwright + Chromium): how long a person waits for
 * the value they picked to show up.
 *
 * Each scenario clicks a picker option and timestamps two moments with
 * ``performance.now()``:
 *
 * - ``visible``: the first animation frame on which the new value is on
 *   screen (the cell trigger or the task row reads the new value).
 * - ``server``: the moment the POST answered.
 *
 * Without an optimistic UI ``visible`` trails ``server``; with it
 * ``visible`` lands within one frame of the click and ``server`` only
 * confirms. Scenarios:
 *
 * - ``rail_status`` / ``rail_priority``: the pickers on the task page rail.
 * - ``menu_status`` / ``menu_priority``: the right-click menu on a row of
 *   the project table.
 *
 * Usage (a server must already run with the bench settings)::
 *
 *   node scripts/perf/bench_optimistic.js --url http://127.0.0.1:8765 \
 *     --cookie sessionid=abc --project /perf/projects/PLT --number 42
 */

const { chromium } = require("playwright");

const RUNS = 6;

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
 * Installed before any page script: timestamps every finished XHR / fetch POST.
 */
function initProbe() {
  window.__opt = { posts: [] };
  const origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    if (String(method).toUpperCase() === "POST") {
      this.addEventListener("loadend", () => window.__opt.posts.push({ url: String(url), at: performance.now() }));
    }
    return origOpen.call(this, method, url, ...rest);
  };
}

/**
 * Click ``optionSelector`` and time the first frame where ``probe`` holds.
 *
 * Runs inside the page. ``probe`` is the source of a function body that
 * returns true once the new value is on screen.
 *
 * @param {import("playwright").Page} page Playwright page.
 * @param {string} optionSelector CSS selector of the button to click.
 * @param {string} probe Function body evaluated every frame.
 * @param {string} urlPart Substring of the POST URL to wait for.
 * @returns {Promise<{visible: number|null, server: number|null}>} Milliseconds since the click.
 */
async function timeClick(page, optionSelector, probe, urlPart) {
  return page.evaluate(
    async ({ optionSelector, probe, urlPart }) => {
      const btn = document.querySelector(optionSelector);
      if (!btn) return { visible: null, server: null, error: "no option " + optionSelector };
      const check = new Function(probe);
      const since = window.__opt.posts.length;
      const t0 = performance.now();
      btn.click();
      let visible = null;
      const deadline = t0 + 15000;
      while (performance.now() < deadline) {
        await new Promise((r) => requestAnimationFrame(r));
        if (visible === null && check()) visible = performance.now() - t0;
        const done = window.__opt.posts.slice(since).find((p) => p.url.includes(urlPart));
        if (visible !== null && done) return { visible, server: done.at - t0 };
      }
      const done = window.__opt.posts.slice(since).find((p) => p.url.includes(urlPart));
      return { visible, server: done ? done.at - t0 : null };
    },
    { optionSelector, probe, urlPart },
  );
}

/**
 * Time the rail pickers on the task page.
 *
 * @param {import("playwright").Page} page Playwright page.
 * @param {string} url Task page URL.
 * @param {string} field ``status`` or ``priority``.
 * @param {string[]} values Two values to alternate between.
 * @returns {Promise<Object[]>} One timing per run.
 */
async function railRuns(page, url, field, values) {
  await page.goto(url, { waitUntil: "load" });
  await page.waitForTimeout(800);
  const out = [];
  for (let i = 0; i < RUNS; i++) {
    const value = values[i % 2];
    await page.locator(`#${field}-cell [x-ref=trigger]`).click();
    await page.waitForTimeout(250);
    const opt = `form[hx-post$="/${field}/"] input[name="${field}"][value="${value}"]`;
    const selector = await page.evaluate((opt) => {
      const input = [...document.querySelectorAll(opt)].find((el) => el.closest("[x-ref=panel]"));
      if (!input) return null;
      const btn = input.form.querySelector("button[type=submit]");
      btn.setAttribute("data-bench-target", "1");
      return "[data-bench-target]";
    }, opt);
    if (!selector) throw new Error(`no ${field} option ${value}`);
    const label = await page.evaluate(
      (sel) => document.querySelector(sel).textContent.replace(/\s+/g, " ").trim().replace(/\s*\d$/, ""),
      selector,
    );
    const probe =
      field === "status"
        ? `const t = document.querySelector('#status-cell [x-ref=trigger]'); return !!t && t.textContent.trim().toLowerCase() === ${JSON.stringify(label.toLowerCase())};`
        : `const t = document.querySelector('#priority-cell [x-ref=trigger]'); return !!t && t.textContent.replace(/\\s+/g,' ').trim().toLowerCase() === ${JSON.stringify(label.toLowerCase())};`;
    const r = await timeClick(page, selector, probe, `/${field}/`);
    await page.evaluate(() => document.querySelectorAll("[data-bench-target]").forEach((el) => el.removeAttribute("data-bench-target")));
    out.push(r);
    await page.waitForTimeout(600);
  }
  return out;
}

/**
 * Time the right-click menu on the first visible row of the project table.
 *
 * @param {import("playwright").Page} page Playwright page.
 * @param {string} url Project table URL.
 * @param {string} field ``status`` or ``priority``.
 * @param {string[]} values Two values to alternate between.
 * @returns {Promise<Object[]>} One timing per run.
 */
async function menuRuns(page, url, field, values) {
  await page.goto(url, { waitUntil: "load", timeout: 120000 });
  await page.waitForTimeout(1500);
  const row = page.locator("tr.acta-row:visible").first();
  const taskId = await row.getAttribute("data-task-id");
  const out = [];
  for (let i = 0; i < RUNS; i++) {
    const value = values[i % 2];
    await row.locator("td").nth(2).click({ button: "right" });
    await page.waitForSelector(`#context-menu-root input[name="${field}"]`, { state: "attached" });
    await page.waitForTimeout(250);
    const selector = `#context-menu-root [data-bench-target]`;
    await page.evaluate(
      ({ field, value }) => {
        const input = document.querySelector(`#context-menu-root input[name="${field}"][value="${value}"]`);
        input.form.querySelector("button[type=submit]").setAttribute("data-bench-target", "1");
      },
      { field, value },
    );
    const probe = `const r = document.querySelector('tr.acta-row[data-task-id="${taskId}"] [data-filter-name="${field}"]'); return !!r && r.getAttribute('data-filter-value') === ${JSON.stringify(value)};`;
    out.push(await timeClick(page, selector, probe, `/${field}/`));
    await page.waitForTimeout(800);
  }
  return out;
}

/**
 * Run every scenario and print the results as JSON on stdout.
 */
async function main() {
  const args = parseArgs();
  const base = (args.url || "http://127.0.0.1:8765").replace(/\/$/, "");
  const project = args.project || "/perf/projects/PLT";
  const number = args.number || "42";
  const [cookieName, cookieValue] = (args.cookie || "").split("=");
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
  await context.addCookies([{ name: cookieName, value: cookieValue, url: base }]);
  await context.addInitScript(initProbe);
  const page = await context.newPage();
  const scenarios = {
    rail_status: () => railRuns(page, `${base}${project}/${number}/`, "status", ["in-progress", "to-do"]),
    rail_priority: () => railRuns(page, `${base}${project}/${number}/`, "priority", ["1", "3"]),
    menu_status: () => menuRuns(page, `${base}${project}/?view=table`, "status", ["in-progress", "to-do"]),
    menu_priority: () => menuRuns(page, `${base}${project}/?view=table`, "priority", ["1", "3"]),
  };
  const results = {};
  for (const [key, run] of Object.entries(scenarios)) {
    const raw = await run();
    results[key] = {
      visible: median(raw.map((r) => r.visible)),
      server: median(raw.map((r) => r.server)),
      raw,
    };
  }
  await browser.close();
  process.stdout.write(JSON.stringify(results, null, 2) + "\n");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
