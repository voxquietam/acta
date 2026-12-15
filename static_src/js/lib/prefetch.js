/**
 * Pure helpers for prefetch-on-intent navigation (speed-up stream S5).
 *
 * A sidebar link or a task row starts loading when the pointer rests on
 * it for ``PREFETCH_HOVER_MS`` or presses it (``mousedown`` /
 * ``touchstart``). By the time the click lands the response is already
 * in memory, so the page or the task modal swaps in without a round
 * trip. See docs/decisions/0024-client-history-navigation.md, "Prefetch
 * on intent".
 *
 * Responses live in an in-memory store, never in the HTTP cache: the
 * store is dropped together with the Back/Forward page cache on every
 * data change (SSE event or our own write), which the browser cache
 * cannot do. A short TTL bounds what a quiet tab can show.
 *
 * Same sync caveat as filter.js, sort.js and virtual.js — the mirrored
 * copy lives in static/js/acta.js and must be edited by hand until acta
 * becomes a proper bundle.
 *
 * Test coverage: static_src/js/lib/__tests__/prefetch.test.js.
 */

/** Hover dwell before a prefetch starts; shorter dwells are passing movement. */
export const PREFETCH_HOVER_MS = 120;

/** How long a prefetched response may be used after it was requested. */
export const PREFETCH_TTL_MS = 15000;

/**
 * Append ``modal=1`` to a task URL, the way the modal opener does.
 *
 * @param {string} url Task URL, with or without a query string.
 * @returns {string} The modal variant of the URL.
 */
export function withModalParam(url) {
  return url + (url.indexOf("?") === -1 ? "?" : "&") + "modal=1";
}

/**
 * First path segment of a URL path: the workspace slug for app pages.
 *
 * @param {string} path Absolute path, e.g. ``/acme/tasks/``.
 * @returns {string} The first segment, or ``""`` for ``/``.
 */
export function firstSegment(path) {
  return (path || "").split("?")[0].split("/")[1] || "";
}

/**
 * Decide whether the element under the pointer should be prefetched.
 *
 * Two kinds of target qualify:
 *
 * * ``page`` — an ``<a href>`` inside an ``hx-boost="true"`` region (the
 *   sidebar), swapped into ``#app-content`` on click.
 * * ``modal`` — an element marked ``data-task-modal`` (task rows, cards
 *   and links), opened as ``?modal=1`` into ``#modal-root``.
 *
 * Links are skipped when they leave the current workspace (viewing a
 * project of another workspace switches the active one on the server,
 * a side effect a hover must not cause), open elsewhere, point at the
 * page already shown, or opt out with ``data-preload="off"`` on the
 * link or an ancestor (All Tasks until it renders from JSON).
 *
 * @param {Element|null} el Element the event landed on.
 * @param {{origin: string, pathname: string, search: string}} loc Current location.
 * @returns {{kind: "page"|"modal", url: string}|null} What to prefetch.
 */
export function prefetchTarget(el, loc) {
  if (!el || !el.closest) return null;
  const modalEl = el.closest("[data-task-modal]");
  const anchor = el.closest("a[href]");
  let kind;
  let raw;
  if (modalEl) {
    kind = "modal";
    raw = modalEl.getAttribute("href") || (modalEl.dataset && modalEl.dataset.taskUrl);
  } else if (anchor) {
    const boost = anchor.closest("[hx-boost]");
    if (!boost || boost.getAttribute("hx-boost") !== "true") return null;
    if (anchor.target && anchor.target !== "_self") return null;
    if (anchor.hasAttribute("download")) return null;
    kind = "page";
    raw = anchor.getAttribute("href");
  } else {
    return null;
  }
  const source = kind === "modal" ? modalEl : anchor;
  if (source.closest('[data-preload="off"]')) return null;
  if (!raw || raw.charAt(0) === "#") return null;
  let parsed;
  try {
    parsed = new URL(raw, loc.origin + loc.pathname + loc.search);
  } catch (_) {
    return null;
  }
  if (parsed.origin !== loc.origin) return null;
  if (firstSegment(parsed.pathname) !== firstSegment(loc.pathname)) return null;
  const path = parsed.pathname + parsed.search;
  if (kind === "page") {
    if (path === loc.pathname + loc.search) return null;
    return { kind, url: path };
  }
  return { kind, url: withModalParam(path) };
}

/**
 * In-memory store of prefetched responses, keyed by request URL.
 *
 * Each record is ``{ promise, html, at, generation, abort }``. ``clear``
 * bumps the generation, so a request that was already in flight when the
 * data changed can never be served afterwards.
 *
 * @param {{ttl?: number, now?: () => number}} [opts] TTL and clock (tests).
 * @returns {Object} The store.
 */
export function createPrefetchStore(opts = {}) {
  const ttl = opts.ttl === undefined ? PREFETCH_TTL_MS : opts.ttl;
  const now = opts.now || (() => Date.now());
  const records = new Map();
  let generation = 0;

  return {
    /**
     * Return a usable record for ``url``, dropping it when stale.
     *
     * @param {string} url Request URL.
     * @returns {Object|null} The record, or null.
     */
    get(url) {
      const rec = records.get(url);
      if (!rec) return null;
      if (rec.generation !== generation || now() - rec.at > ttl) {
        records.delete(url);
        return null;
      }
      return rec;
    },

    /**
     * Store a new record for ``url`` stamped with the current generation.
     *
     * @param {string} url Request URL.
     * @param {Object} rec Record fields (``promise``, ``abort``...).
     * @returns {Object} The stored record.
     */
    put(url, rec) {
      const stored = Object.assign({ html: null, claimed: false }, rec, { at: now(), generation });
      records.set(url, stored);
      return stored;
    },

    /**
     * Remove ``url`` if it still holds ``rec`` (a newer one is kept).
     *
     * @param {string} url Request URL.
     * @param {Object} rec The record to drop.
     */
    drop(url, rec) {
      if (records.get(url) === rec) records.delete(url);
    },

    /** Forget everything; in-flight requests become unusable. */
    clear() {
      generation += 1;
      records.clear();
    },

    /** Number of stored records (tests and diagnostics). */
    get size() {
      return records.size;
    },
  };
}
