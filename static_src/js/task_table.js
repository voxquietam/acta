/**
 * Virtualised task table (ADR 0039).
 *
 * A ``<tbody data-vtable>`` starts empty. This module fetches the table's
 * rows as JSON (``?panel=rows`` on the page URL), keeps them in a model
 * (``lib/tasks-model.js``) and puts only the rows in view into the DOM —
 * one screen above and below as overscan, everything else is a spacer.
 * On a 3000-task workspace that is ~100 rows instead of 3000, and the
 * page HTML no longer carries the rows at all.
 *
 * Filter, sort and selection rules stay where they were, in acta.js:
 * acta.js hands them in through ``ActaTaskTable.configure`` and calls
 * back in when the filter form, the sort header or the live stream
 * changes something. Records carry the same ``dataset`` a server row had,
 * so those rules run on them unchanged.
 *
 * Built by esbuild into ``static/js/task_table.bundle.js`` (``npm run
 * build:js``); loaded before acta.js.
 */

import { computeWindow, sameWindow } from "./lib/virtual.js";
import { decodePayload, mergeLookups, renderRow, sortRecords } from "./lib/tasks-model.js";

/** Rows rendered before the row height is known. */
const FIRST_PAINT_ROWS = 40;
/** Viewport assumed while the panel is hidden (zero height). */
const HIDDEN_VIEWPORT = 1200;
/** Live-event ids are collected this long, then fetched in one request. */
const PATCH_DEBOUNCE_MS = 60;
/** Most ids one patch request asks for; the server caps at 500. */
const PATCH_MAX_IDS = 400;

const hooks = {
  matcher: () => null,
  compare: null,
  selected: () => new Set(),
};

const tables = new Set();

/**
 * Build the ``?panel=rows`` URL for the page currently in the address bar.
 *
 * @param {Object<string, string>} [extra] More query parameters.
 * @returns {string} Path and query.
 */
function rowsUrl(extra) {
  const url = new URL(window.location.href);
  url.searchParams.set("panel", "rows");
  Object.entries(extra || {}).forEach(([k, v]) => url.searchParams.set(k, v));
  return url.pathname + url.search;
}

/**
 * Parse a block of ``<tr>`` HTML into row elements.
 *
 * @param {string} html Concatenated ``<tr>`` markup.
 * @returns {HTMLTableRowElement[]} The rows, detached.
 */
function parseRows(html) {
  const table = document.createElement("table");
  table.innerHTML = "<tbody>" + html + "</tbody>";
  return Array.from(table.tBodies[0].rows);
}

/** One virtualised table body and its model. */
class VirtualTable {
  /**
   * @param {HTMLTableSectionElement} tbody The ``tbody[data-vtable]``.
   */
  constructor(tbody) {
    this.tbody = tbody;
    this.table = tbody.closest("table");
    this.scroller = tbody.closest("[data-scroll-target]");
    const root = tbody.closest("#task-table-root");
    const cfgEl = root && root.querySelector("script[data-vtable-config]");
    this.cfg = cfgEl ? JSON.parse(cfgEl.textContent) : { strings: {} };
    this.lookups = {};
    this.records = [];
    this.byId = new Map();
    this.view = [];
    this.clauses = null;
    this.rendered = new Map();
    this.rowHeight = 0;
    this.win = null;
    this.frame = 0;
    this.loaded = false;
    this.pending = new Set();
    this.patchTimer = null;
    this.onScroll = () => this.schedule();
    if (this.scroller) {
      this.scroller.addEventListener("scroll", this.onScroll, { passive: true });
      this.scroller.style.overflowAnchor = "none";
      if (window.ResizeObserver) {
        this.ro = new ResizeObserver(() => this.render(true));
        this.ro.observe(this.scroller);
      }
    }
  }

  /** Whether the table is still on the page. */
  get alive() {
    return this.tbody.isConnected;
  }

  /** Stop listening; called once the body has left the page. */
  destroy() {
    if (this.scroller) this.scroller.removeEventListener("scroll", this.onScroll);
    if (this.ro) this.ro.disconnect();
    tables.delete(this);
  }

  /**
   * Fetch the rows and paint the first window.
   *
   * @returns {Promise<void>}
   */
  async load() {
    const resp = await fetch(rowsUrl(), { credentials: "same-origin", headers: { Accept: "application/json" } });
    if (!resp.ok) throw new Error(`rows ${resp.status}`);
    const payload = await resp.json();
    if (!this.alive) return;
    this.records = decodePayload(payload, this.lookups, this.tbody);
    this.byId = new Map(this.records.map((r) => [r.id, r]));
    this.serverOrder = this.records.slice();
    this.loaded = true;
    this.tbody.textContent = "";
    this.rendered.clear();
    this.refilter();
    if (window.performance && performance.mark) performance.mark("acta:rows-painted");
  }

  /** Re-run the page's matcher over every record and repaint. */
  refilter() {
    const match = hooks.matcher();
    const ordered = this.clauses && hooks.compare ? sortRecords(this.records, this.clauses, hooks.compare) : this.records;
    this.view = match ? ordered.filter((r) => match(r)) : ordered.slice();
    if (this.table) this.table.setAttribute("aria-rowcount", String(this.view.length + 1));
    this.win = null;
    this.render(true);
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

  /** Ids of every row the filters let through, in view order. */
  visibleIds() {
    return this.view.map((r) => r.id);
  }

  /** Coalesce scroll ticks into one window pass per frame. */
  schedule() {
    if (this.frame) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      this.render(false);
    });
  }

  /**
   * Measure the row pitch as a top-to-top delta over rendered rows.
   *
   * ``offsetHeight`` rounds to whole pixels and a row is 38.5 px at dpr 2;
   * the error compounds into scrollbar drift (see ADR 0032).
   *
   * @returns {number} Row height in px, or 0 when nothing is laid out.
   */
  measure() {
    const rows = this.tbody.querySelectorAll("tr[data-vrow]");
    if (rows.length < 3) return rows.length ? rows[0].getBoundingClientRect().height : 0;
    const sample = Array.from(rows).slice(1, 13);
    const span = sample[sample.length - 1].getBoundingClientRect().top - sample[0].getBoundingClientRect().top;
    return span > 0 ? span / (sample.length - 1) : 0;
  }

  /**
   * Make the DOM match the window for the current scroll position.
   *
   * @param {boolean} structural True when the row set or the layout changed,
   *   so the cached window and row height cannot be trusted.
   */
  render(structural) {
    if (!this.alive) {
      this.destroy();
      return;
    }
    if (!this.loaded) return;
    if (!this.view.length) {
      this.paintEmpty();
      return;
    }
    const viewport = this.scroller && this.scroller.clientHeight > 0 ? this.scroller.clientHeight : HIDDEN_VIEWPORT;
    if (structural || !this.rowHeight) {
      if (!this.rowHeight) this.paint(0, Math.min(this.view.length, FIRST_PAINT_ROWS), 0, 0);
      const h = this.measure();
      if (h > 0) this.rowHeight = h;
    }
    if (!this.rowHeight) return;
    const win = computeWindow({
      total: this.view.length,
      rowHeight: this.rowHeight,
      scrollTop: this.scroller ? this.scroller.scrollTop : 0,
      viewportHeight: viewport,
      minRows: 0,
    });
    if (!structural && sameWindow(this.win, win)) return;
    this.win = win;
    this.paint(win.start, win.end, win.padTop, win.padBottom);
  }

  /** Show the "No tasks." row. */
  paintEmpty() {
    this.rendered.clear();
    const colspan = this.cfg.colspan || 1;
    this.tbody.innerHTML =
      `<tr><td colspan="${colspan}" class="px-3 py-8 text-center text-sm text-placeholder-foreground italic"></td></tr>`;
    this.tbody.querySelector("td").textContent = this.cfg.strings.empty || "";
  }

  /**
   * Spacer row standing in for rows outside the window.
   *
   * @param {string} where ``top`` or ``bottom``.
   * @param {number} height Height in px.
   * @returns {HTMLTableRowElement} The spacer.
   */
  spacer(where, height) {
    let tr = this.tbody.querySelector(`:scope > tr[data-vspacer="${where}"]`);
    if (!tr) {
      tr = document.createElement("tr");
      tr.setAttribute("data-vspacer", where);
      tr.setAttribute("aria-hidden", "true");
      tr.style.borderTopWidth = "0";
      const td = document.createElement("td");
      td.style.padding = "0";
      td.style.border = "0";
      tr.appendChild(td);
    }
    const td = tr.firstElementChild;
    const colspan = this.cfg.colspan || 1;
    if (td.colSpan !== colspan) td.colSpan = colspan;
    const px = height + "px";
    if (tr.style.height !== px) {
      tr.style.height = px;
      td.style.height = px;
    }
    tr.style.display = height > 0 ? "" : "none";
    return tr;
  }

  /**
   * Render rows ``[start, end)`` of the view, reusing rows already in the DOM.
   *
   * @param {number} start First view index, inclusive.
   * @param {number} end Last view index, exclusive.
   * @param {number} padTop Height of the rows above the window.
   * @param {number} padBottom Height of the rows below the window.
   */
  paint(start, end, padTop, padBottom) {
    const selected = hooks.selected();
    const wanted = this.view.slice(start, end);
    const keep = new Map();
    const fresh = [];
    wanted.forEach((rec, i) => {
      const tr = this.rendered.get(rec.id);
      if (tr && tr.__vversion === rec.version && tr.__vindex === start + i) keep.set(rec.id, tr);
      else fresh.push([rec, start + i]);
    });
    if (fresh.length) {
      const html = fresh
        .map(([rec, i]) => renderRow(rec, this.lookups, this.cfg, { selected: selected.has(rec.id), rowIndex: i + 2 }))
        .join("");
      parseRows(html).forEach((tr, k) => {
        const [rec, i] = fresh[k];
        tr.__vversion = rec.version;
        tr.__vindex = i;
        keep.set(rec.id, tr);
      });
    }
    keep.forEach((tr, id) => {
      const on = selected.has(id);
      if (on !== tr.hasAttribute("data-selected")) {
        if (on) tr.setAttribute("data-selected", "true");
        else tr.removeAttribute("data-selected");
        const box = tr.querySelector(".acta-row-check");
        if (box) box.checked = on;
      }
    });
    const top = this.spacer("top", padTop);
    const bottom = this.spacer("bottom", padBottom);
    const sequence = [top, ...wanted.map((rec) => keep.get(rec.id)), bottom];
    let cursor = this.tbody.firstChild;
    sequence.forEach((node) => {
      if (node === cursor) {
        cursor = cursor.nextSibling;
      } else {
        this.tbody.insertBefore(node, cursor);
      }
    });
    while (cursor) {
      const next = cursor.nextSibling;
      cursor.remove();
      cursor = next;
    }
    this.rendered = new Map(wanted.map((rec) => [rec.id, keep.get(rec.id)]));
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
    try {
      const resp = await fetch(rowsUrl({ ids: ids.join(",") }), { credentials: "same-origin" });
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
    const incoming = decodePayload(payload, this.lookups, this.tbody);
    const got = new Set(incoming.map((r) => r.id));
    const gone = new Set(asked.filter((id) => !got.has(id)));
    const replace = (list) => {
      const out = [];
      list.forEach((rec) => {
        if (gone.has(rec.id)) return;
        const next = incoming.find((r) => r.id === rec.id);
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

/**
 * Find the table a DOM node belongs to.
 *
 * @param {Element|null} el Any element inside (or the body itself).
 * @returns {VirtualTable|null} The table, or null.
 */
function tableFor(el) {
  if (!el) return null;
  const tbody = el.matches && el.matches("tbody[data-vtable]") ? el : el.querySelector && el.querySelector("tbody[data-vtable]");
  const host = tbody || (el.closest && el.closest("tbody[data-vtable]"));
  return host && host.__vtable ? host.__vtable : null;
}

/** Mount every unmounted ``tbody[data-vtable]`` on the page. */
function mountAll() {
  tables.forEach((t) => {
    if (!t.alive) t.destroy();
  });
  document.querySelectorAll("tbody[data-vtable]").forEach((tbody) => {
    if (tbody.__vtable) return;
    const table = new VirtualTable(tbody);
    tbody.__vtable = table;
    tables.add(table);
    table.load().catch(() => {
      if (window.actaToast) window.actaToast("Could not load the task list. Reload the page to try again.", "error");
    });
  });
}

const api = {
  /**
   * Hand in the page's filter, sort and selection rules.
   *
   * @param {object} opts ``{matcher, compare, selected}``: ``matcher()``
   *   returns a record predicate (or null for "show all"), ``compare`` is
   *   ``compareRows``, ``selected()`` returns the selected id set.
   */
  configure(opts) {
    Object.assign(hooks, opts);
  },
  mountAll,
  tableFor,
  /** Re-filter every table (the filter form changed). */
  refilterAll() {
    tables.forEach((t) => (t.alive ? t.refilter() : t.destroy()));
  },
  /** Repaint selection on the rendered rows of every table. */
  repaintAll() {
    tables.forEach((t) => {
      if (t.alive && t.loaded) {
        t.win = null;
        t.render(true);
      }
    });
  },
  /**
   * React to a live task event.
   *
   * @param {string} name Event name, e.g. ``task.status_changed``.
   * @param {object} data Event payload (``target_id`` is the task).
   */
  onTaskEvent(name, data) {
    const id = Number(data && data.target_id);
    if (!id) return;
    tables.forEach((t) => {
      if (!t.alive) {
        t.destroy();
        return;
      }
      if (name === "task.deleted") t.remove([id]);
      else t.queuePatch([id]);
    });
  },
  /** Whether any virtual table is on the page. */
  get active() {
    return tables.size > 0;
  },
};

window.ActaTaskTable = api;

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", mountAll);
} else {
  mountAll();
}
document.addEventListener("htmx:afterSettle", mountAll);
