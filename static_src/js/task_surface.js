/**
 * Shared model half of the JSON task surfaces (ADR 0039).
 *
 * The table, the list and the board all render from the same ``?panel=rows``
 * payload. This base class owns everything that is not drawing: fetching
 * the rows, filtering and sorting them with the page's rules, and patching
 * them after a live event. A surface subclass draws ``this.view`` in
 * ``repaint`` and cleans up its listeners in ``teardown``.
 */

import { datasetFor, decodePayload, mergeLookups, sortRecords } from "./lib/tasks-model.js";

/** Live-event ids are collected this long, then fetched in one request. */
const PATCH_DEBOUNCE_MS = 60;
/** Most ids one patch request asks for; the server caps at 500. */
const PATCH_MAX_IDS = 400;

/** Surfaces' last state kept for a revisit, by rows URL. */
const ROWS_CACHE_MAX = 6;
/** A snapshot older than this is not painted at all. */
const ROWS_CACHE_TTL_MS = 10 * 60 * 1000;
const rowsCache = new Map();

/** Forget every cached snapshot (tests). */
export function clearRowsCache() {
  rowsCache.clear();
}

/** The page's filter, sort and selection rules, handed in by acta.js. */
export const hooks = {
  matcher: () => null,
  compare: null,
  selected: () => new Set(),
};

/** Every mounted surface. */
export const surfaces = new Set();

/**
 * Build the ``?panel=rows`` URL of the page a surface belongs to.
 *
 * The address bar is the source while it names that page, so filters the
 * client pushed into the URL since are honoured. It is not on a boosted
 * htmx navigation: the surface mounts on ``htmx:afterSettle``, before
 * htmx pushes the new URL, so the shell's own ``base`` (rendered by the
 * server for that page) wins whenever the paths differ.
 *
 * @param {Object<string, string>} [extra] More query parameters.
 * @param {string} [base] The shell's ``?panel=rows`` URL.
 * @returns {string} Path and query.
 */
export function rowsUrl(extra, base) {
  let url = new URL(window.location.href);
  if (base) {
    const own = new URL(base, window.location.origin);
    if (own.pathname !== url.pathname) url = own;
  }
  url.searchParams.set("panel", "rows");
  Object.entries(extra || {}).forEach(([k, v]) => url.searchParams.set(k, v));
  return url.pathname + url.search;
}

/**
 * Wait for the local-first row source (ADR 0042) to register itself.
 *
 * ``local_first.bundle.js`` is a module loaded next to the surface; it may
 * run before or after this bundle mounts it, so it either is on ``window``
 * already or announces itself with an event.
 *
 * @returns {Promise<object>} The source: ``load(surface)`` and ``patch(surface, ids)``.
 */
function localSource() {
  if (window.ActaLocalSource) return Promise.resolve(window.ActaLocalSource);
  return new Promise((resolve) => {
    document.addEventListener("acta:local-source", () => resolve(window.ActaLocalSource), { once: true });
  });
}

/**
 * Read the config script of the shell around ``el``.
 *
 * @param {Element} el The surface's host element.
 * @param {string} rootSelector Selector of the shell that holds the script.
 * @returns {object} The parsed config, or a minimal default.
 */
export function readConfig(el, rootSelector) {
  const root = el.closest(rootSelector);
  const script = root && root.querySelector("script[data-vtable-config]");
  return script ? JSON.parse(script.textContent) : { strings: {} };
}

/** The model half of one surface. */
export class TaskSurface {
  /**
   * @param {Element} host The element the surface draws into.
   * @param {object} cfg The surface config.
   */
  constructor(host, cfg) {
    this.host = host;
    this.cfg = cfg;
    this.lookups = {};
    this.records = [];
    this.serverOrder = [];
    this.byId = new Map();
    this.view = [];
    this.clauses = null;
    this.loaded = false;
    this.pending = new Set();
    this.patchTimer = null;
    this.local = host.dataset.vtableSource === "local";
  }

  /** Whether the surface is still on the page. */
  get alive() {
    return this.host.isConnected;
  }

  /** Stop listening; called once the host has left the page. */
  destroy() {
    this.remember();
    this.teardown();
    surfaces.delete(this);
  }

  /** Remove the subclass's listeners. */
  teardown() {}

  /**
   * Extra query parameters of every rows request.
   *
   * @returns {Object<string, string>} Parameters; none by default.
   */
  rowsParams() {
    return {};
  }

  /**
   * Draw ``this.view``.
   *
   * @param {boolean} _structural True when the record set changed.
   */
  repaint(_structural) {}

  /**
   * Fetch the rows and paint.
   *
   * @returns {Promise<void>}
   */
  async load() {
    if (this.local) {
      const payload = await (await localSource()).load(this);
      if (!this.alive) return;
      this.adopt(payload);
      return;
    }
    // A revisit paints the state this URL was left in at once and replaces
    // it when the fresh rows land, so going back to a board does not wait
    // for the round trip.
    const url = rowsUrl(this.rowsParams(), this.cfg.rowsUrl);
    this.cacheKey = url;
    this.restore(url);
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    if (!resp.ok) throw new Error(`rows ${resp.status}`);
    const payload = await resp.json();
    if (!this.alive) return;
    this.adopt(payload);
    this.remember();
  }

  /** Keep the current records, live patches included, for a revisit. */
  remember() {
    if (!this.cacheKey || !this.loaded) return;
    rowsCache.delete(this.cacheKey);
    rowsCache.set(this.cacheKey, {
      tasks: this.serverOrder.map((r) => r.task),
      lookups: this.lookups,
      at: Date.now(),
    });
    while (rowsCache.size > ROWS_CACHE_MAX) rowsCache.delete(rowsCache.keys().next().value);
  }

  /**
   * Paint the snapshot a previous visit left for ``url``, if any.
   *
   * @param {string} url The rows URL.
   */
  restore(url) {
    const hit = rowsCache.get(url);
    if (!hit) return;
    if (Date.now() - hit.at > ROWS_CACHE_TTL_MS) {
      rowsCache.delete(url);
      return;
    }
    this.lookups = hit.lookups;
    const closest = (selector) => this.host.closest(selector);
    this.records = hit.tasks.map((t) => {
      const task = { ...t };
      return { id: task.id, task, dataset: datasetFor(task, this.lookups), version: 0, closest };
    });
    this.byId = new Map(this.records.map((r) => [r.id, r]));
    this.serverOrder = this.records.slice();
    this.loaded = true;
    this.refilter();
  }

  /**
   * Replace the records with ``payload`` and repaint.
   *
   * A record whose task changed since the previous paint gets a higher
   * version, so the board redraws its card; an unchanged one keeps its
   * version and its element.
   *
   * @param {object} payload Parsed ``?panel=rows`` JSON.
   */
  adopt(payload) {
    const previous = this.loaded ? this.byId : null;
    this.records = decodePayload(payload, this.lookups, this.host);
    if (previous) {
      this.records.forEach((rec) => {
        const old = previous.get(rec.id);
        if (!old) return;
        rec.version = JSON.stringify(old.task) === JSON.stringify(rec.task) ? old.version : old.version + 1;
      });
    }
    if (this.local && hooks.compare && this.cfg.defaultOrder) {
      // The server answers in the page's order; the local database does
      // not know it, so sort once here to start from the same place.
      this.records = sortRecords(this.records, this.cfg.defaultOrder, hooks.compare);
    }
    this.byId = new Map(this.records.map((r) => [r.id, r]));
    this.serverOrder = this.records.slice();
    this.loaded = true;
    this.refilter();
    if (window.performance && performance.mark) performance.mark("acta:rows-painted");
  }

  /** Re-run the page's matcher over every record and repaint. */
  refilter() {
    const match = hooks.matcher();
    const ordered = this.clauses && hooks.compare ? sortRecords(this.records, this.clauses, hooks.compare) : this.records;
    this.view = match ? ordered.filter((r) => match(r)) : ordered.slice();
    this.repaint(true);
  }

  /**
   * Sort by ``clauses`` (``[{key, dir}]``); an empty list restores server order.
   *
   * @param {{key: string, dir: string}[]} clauses Sort keys.
   */
  sort(clauses) {
    if (!hooks.compare) return;
    this.clauses = clauses && clauses.length ? clauses : null;
    if (!this.clauses) this.records = this.serverOrder.slice();
    else this.records = sortRecords(this.records, this.clauses, hooks.compare);
    this.refilter();
  }

  /** Ids of every record the filters let through, in display order. */
  visibleIds() {
    return this.view.map((r) => r.id);
  }

  /**
   * Queue tasks to be refetched and patched into the model.
   *
   * @param {number[]} ids Task ids a live event touched.
   */
  queuePatch(ids) {
    ids.forEach((id) => this.pending.add(Number(id)));
    if (this.patchTimer) clearTimeout(this.patchTimer);
    this.patchTimer = setTimeout(() => this.flushPatch(), PATCH_DEBOUNCE_MS);
  }

  /**
   * Fetch the queued tasks through the page's filters and patch them in.
   *
   * A task that comes back is updated or added; one that does not has
   * left the server-side scope (archived, moved, deleted) and is dropped.
   *
   * @returns {Promise<void>}
   */
  async flushPatch() {
    this.patchTimer = null;
    if (!this.loaded || !this.pending.size) return;
    const ids = [...this.pending].slice(0, PATCH_MAX_IDS);
    ids.forEach((id) => this.pending.delete(id));
    let payload;
    if (this.local) {
      // The sync stream brings the same change and the local source
      // patches it in itself; a live event only asks it to look again.
      payload = await (await localSource()).patch(this, ids);
      if (this.alive && payload) this.apply(payload, ids);
      return;
    }
    try {
      const resp = await fetch(rowsUrl({ ...this.rowsParams(), ids: ids.join(",") }, this.cfg.rowsUrl), {
        credentials: "same-origin",
      });
      if (!resp.ok) return;
      payload = await resp.json();
    } catch (_) {
      return;
    }
    if (!this.alive) return;
    this.apply(payload, ids);
    if (this.pending.size) this.queuePatch([]);
  }

  /**
   * Apply a partial payload: upsert what came back, drop what did not.
   *
   * @param {object} payload Parsed ``?panel=rows&ids=`` JSON.
   * @param {number[]} asked The ids that were asked for.
   */
  apply(payload, asked) {
    mergeLookups(this.lookups, payload);
    const incoming = decodePayload(payload, this.lookups, this.host);
    const byIncoming = new Map(incoming.map((r) => [r.id, r]));
    const gone = new Set(asked.filter((id) => !byIncoming.has(id)));
    const replace = (list) => {
      const out = [];
      list.forEach((rec) => {
        if (gone.has(rec.id)) return;
        const next = byIncoming.get(rec.id);
        out.push(next ? Object.assign(next, { version: rec.version + 1 }) : rec);
      });
      return out;
    };
    const added = incoming.filter((r) => !this.byId.has(r.id));
    this.records = replace(this.records).concat(added);
    this.serverOrder = replace(this.serverOrder).concat(added);
    this.byId = new Map(this.records.map((r) => [r.id, r]));
    if (this.clauses && hooks.compare) {
      this.records = sortRecords(this.records, this.clauses, hooks.compare);
    } else if (added.length && hooks.compare && this.cfg.defaultOrder) {
      this.serverOrder = sortRecords(this.serverOrder, this.cfg.defaultOrder, hooks.compare);
      this.records = this.serverOrder.slice();
    }
    this.refilter();
  }

  /**
   * Write a change the page made into the model before the server confirms it.
   *
   * A kanban drop moves the card in the DOM; until the refetch lands, any
   * repaint (a filter pass, a live event) would bucket the card by its old
   * status and flash it back into the column it left. The refetch then
   * overwrites the record with the server's truth.
   *
   * The version is left alone on purpose: the card element is the one the
   * drag library is still holding, so it must be moved, not replaced, or
   * the library loses it and the card can no longer be dragged.
   *
   * @param {number[]} ids Task ids.
   * @param {object} fields Task fields to overwrite, e.g. ``{status: "done"}``.
   */
  assume(ids, fields) {
    let changed = false;
    ids.forEach((id) => {
      const rec = this.byId.get(Number(id));
      if (!rec) return;
      Object.assign(rec.task, fields);
      rec.dataset = datasetFor(rec.task, this.lookups);
      changed = true;
    });
    if (changed) this.refilter();
  }

  /**
   * Drop tasks from the model at once (a delete needs no round-trip).
   *
   * @param {number[]} ids Task ids.
   */
  remove(ids) {
    const drop = new Set(ids.map(Number));
    this.records = this.records.filter((r) => !drop.has(r.id));
    this.serverOrder = this.serverOrder.filter((r) => !drop.has(r.id));
    drop.forEach((id) => this.byId.delete(id));
    this.refilter();
  }
}
