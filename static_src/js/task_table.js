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
 * The same payload feeds the All Tasks list (``task_list_view.js``) and
 * board (``task_board_view.js``); this entry mounts all three kinds and
 * exposes them as ``window.ActaTaskTable``. The model half they share is
 * ``task_surface.js``.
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
import { renderRow } from "./lib/tasks-model.js";
import { TaskSurface, hooks, readConfig, surfaces } from "./task_surface.js";
import { VirtualList } from "./task_list_view.js";
import { TaskBoard } from "./task_board_view.js";

/** Rows rendered before the row height is known. */
const FIRST_PAINT_ROWS = 40;
/** Viewport assumed while the panel is hidden (zero height). */
const HIDDEN_VIEWPORT = 1200;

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
class VirtualTable extends TaskSurface {
  /**
   * @param {HTMLTableSectionElement} tbody The ``tbody[data-vtable]``.
   */
  constructor(tbody) {
    super(tbody, readConfig(tbody, "#task-table-root"));
    this.tbody = tbody;
    this.table = tbody.closest("table");
    this.scroller = tbody.closest("[data-scroll-target]");
    this.rendered = new Map();
    this.rowHeight = 0;
    this.win = null;
    this.frame = 0;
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

  /** Repaint the rendered rows' selection state. */
  repaintSelection() {
    this.win = null;
    this.render(true);
  }

  /** Remove the scroll and resize listeners. */
  teardown() {
    if (this.scroller) this.scroller.removeEventListener("scroll", this.onScroll);
    if (this.ro) this.ro.disconnect();
  }

  /**
   * Draw the filtered rows from scratch.
   *
   * @param {boolean} _structural Always a full window pass for the table.
   */
  repaint(_structural) {
    if (this.table) this.table.setAttribute("aria-rowcount", String(this.view.length + 1));
    if (!this.rendered.size && this.tbody.firstChild) this.tbody.textContent = "";
    this.win = null;
    this.render(true);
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
}

/** Host selector and surface class of every JSON surface kind. */
const KINDS = [
  ["tbody[data-vtable]", (el) => new VirtualTable(el)],
  ["[data-vlist]", (el) => new VirtualList(el)],
  ["[data-vboard]", (el) => new TaskBoard(el)],
];
const HOSTS = KINDS.map((kind) => kind[0]).join(", ");

/**
 * Find the surface a DOM node belongs to: the host itself, its closest
 * host ancestor, or the first host inside it.
 *
 * @param {Element|null} el Any element.
 * @returns {TaskSurface|null} The surface, or null.
 */
function surfaceFor(el) {
  if (!el || !el.matches) return null;
  const host = el.matches(HOSTS) ? el : el.closest(HOSTS) || el.querySelector(HOSTS);
  return host && host.__vsurface ? host.__vsurface : null;
}

/** Drop surfaces whose host has left the page. */
function prune() {
  surfaces.forEach((s) => {
    if (!s.alive) s.destroy();
  });
}

/** Mount every unmounted surface host on the page. */
function mountAll() {
  prune();
  KINDS.forEach(([selector, make]) => {
    document.querySelectorAll(selector).forEach((host) => {
      if (host.__vsurface) return;
      const surface = make(host);
      host.__vsurface = surface;
      surfaces.add(surface);
      surface.load().catch(() => {
        if (window.actaToast) window.actaToast("Could not load the task list. Reload the page to try again.", "error");
      });
    });
  });
}

/**
 * Run ``fn`` on every live surface.
 *
 * @param {function(TaskSurface): void} fn Callback.
 */
function each(fn) {
  surfaces.forEach((s) => (s.alive ? fn(s) : s.destroy()));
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
  surfaceFor,
  /** Kept for callers written against the table alone. */
  tableFor: surfaceFor,
  /** Re-filter every surface (the filter form changed). */
  refilterAll() {
    each((s) => s.refilter());
  },
  /** Repaint selection on the rendered rows of every surface. */
  repaintAll() {
    each((s) => {
      if (s.loaded) s.repaintSelection();
    });
  },
  /**
   * Ids of the tasks a list section holds, filters applied.
   *
   * @param {Element} section A ``[data-list-section]`` of a JSON list.
   * @returns {number[]|null} The ids, or null for a server-rendered section.
   */
  sectionIds(section) {
    const surface = surfaceFor(section);
    return surface && surface.sectionIds ? surface.sectionIds(section.dataset.sectionKey) : null;
  },
  /**
   * Refetch tasks on every surface (a create or a drop the page made).
   *
   * @param {number[]} ids Task ids.
   */
  patch(ids) {
    each((s) => s.queuePatch(ids));
  },
  /**
   * Take a change the page made as done until the refetch confirms it.
   *
   * @param {number[]} ids Task ids.
   * @param {object} fields Task fields, e.g. ``{status: "done"}``.
   */
  assume(ids, fields) {
    each((s) => {
      if (s.loaded) s.assume(ids, fields);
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
    each((s) => {
      if (name === "task.deleted") s.remove([id]);
      else s.queuePatch([id]);
    });
  },
  /** Whether any JSON surface is on the page. */
  get active() {
    prune();
    return surfaces.size > 0;
  },
};

window.ActaTaskTable = api;

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", mountAll);
} else {
  mountAll();
}
document.addEventListener("htmx:afterSettle", mountAll);
