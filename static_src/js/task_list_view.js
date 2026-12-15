/**
 * JSON list view (ADR 0039).
 *
 * A ``[data-vlist]`` starts empty. The rows arrive as the same JSON the
 * table uses; this surface groups them into sections in the browser
 * (``groupRecords``, the twin of ``apps/web/grouping.py``) and keeps only
 * the rows in view in the DOM. Every section header is rendered — there
 * are few of them — and each section's ``<ul>`` holds a spacer above and
 * below its rendered rows, sized from the row pitch, so the page is as
 * tall as the full list. An axis switch regroups the model with no
 * round-trip.
 */

import { groupRecords, renderListRow, renderSectionHead } from "./lib/tasks-list.js";
import { TaskSurface, hooks, readConfig } from "./task_surface.js";

/** Rows rendered before the row pitch is known. */
const FIRST_PAINT_ROWS = 40;
/** One year, for the axis preference cookie. */
const COOKIE_MAX_AGE = 60 * 60 * 24 * 365;

const AXIS_ON = ["bg-muted", "text-foreground"];
const AXIS_OFF = ["text-subtle-foreground", "hover:text-foreground", "hover:bg-muted/60"];

/**
 * The element that scrolls the list: a marked scroll region, the nearest
 * scrolling ancestor, or null for the window.
 *
 * @param {Element} el The list host.
 * @returns {Element|null} The scroller.
 */
function findScroller(el) {
  const marked = el.closest("[data-scroll-target]");
  if (marked) return marked;
  for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
    const oy = getComputedStyle(node).overflowY;
    if (oy === "auto" || oy === "scroll") return node;
  }
  return null;
}

/**
 * Parse ``<li>`` HTML into elements.
 *
 * @param {string} html Concatenated ``<li>`` markup.
 * @returns {HTMLLIElement[]} The items, detached.
 */
function parseItems(html) {
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  return Array.from(tpl.content.children);
}

/**
 * Mark a row selected or not, the way acta.js's ``paintRow`` does.
 *
 * @param {HTMLLIElement} li The row's ``<li>``.
 * @param {boolean} on Selected.
 */
function paintRowSelection(li, on) {
  const row = li.firstElementChild;
  if (!row || on === row.hasAttribute("data-selected")) return;
  if (on) row.setAttribute("data-selected", "true");
  else row.removeAttribute("data-selected");
  const box = row.querySelector(".acta-rowsel-check");
  if (box) box.checked = on;
}

/** A grouped, virtualised task list. */
export class VirtualList extends TaskSurface {
  /**
   * @param {HTMLElement} host The ``[data-vlist]`` element.
   */
  constructor(host) {
    super(host, readConfig(host, "[data-vlist-root]"));
    this.root = host.closest("[data-vlist-root]") || host.parentElement;
    this.axis = this.cfg.axis || "project";
    this.sections = [];
    this.entries = new Map();
    this.rowHeight = 0;
    this.frame = 0;
    this.scroller = findScroller(host);
    this.onScroll = () => this.schedule();
    (this.scroller || window).addEventListener("scroll", this.onScroll, { passive: true });
    if (this.scroller) this.scroller.style.overflowAnchor = "none";
    this.onAxisClick = (e) => {
      const btn = e.target.closest && e.target.closest("[data-vlist-axis]");
      if (!btn || !this.root.contains(btn)) return;
      e.preventDefault();
      this.setAxis(btn.dataset.vlistAxis);
    };
    this.root.addEventListener("click", this.onAxisClick);
    if (window.ResizeObserver) {
      // The host too: a list behind a disclosure is shown without its
      // scroller changing size.
      this.ro = new ResizeObserver(() => this.render(true));
      this.ro.observe(host);
      if (this.scroller) this.ro.observe(this.scroller);
    }
  }

  /** Remove the scroll, click and resize listeners. */
  teardown() {
    (this.scroller || window).removeEventListener("scroll", this.onScroll);
    this.root.removeEventListener("click", this.onAxisClick);
    if (this.ro) this.ro.disconnect();
  }

  /**
   * Regroup by another axis, remembering it the way the server-rendered
   * picker did (``?axis=`` in the address bar, ``acta_list_axis`` cookie).
   *
   * @param {string} axis Axis key.
   */
  setAxis(axis) {
    if (!axis || axis === this.axis) return;
    this.axis = axis;
    this.root.querySelectorAll("[data-vlist-axis]").forEach((btn) => {
      const on = btn.dataset.vlistAxis === axis;
      AXIS_ON.forEach((c) => btn.classList.toggle(c, on));
      AXIS_OFF.forEach((c) => btn.classList.toggle(c, !on));
    });
    const url = new URL(window.location.href);
    url.searchParams.set("axis", axis);
    window.history.pushState(window.history.state, "", url);
    document.cookie = `acta_list_axis=${axis}; path=/; max-age=${COOKIE_MAX_AGE}; samesite=Lax`;
    if (this.scroller) this.scroller.scrollTop = 0;
    this.repaint(true);
  }

  /** Ids of every row the filters let through, section by section. */
  visibleIds() {
    const ids = [];
    this.sections.forEach((sec) => sec.records.forEach((r) => ids.push(r.id)));
    return ids;
  }

  /**
   * Ids of one section's rows.
   *
   * @param {string} key Section key.
   * @returns {number[]} The ids.
   */
  sectionIds(key) {
    const sec = this.sections.find((s) => s.key === key);
    return sec ? sec.records.map((r) => r.id) : [];
  }

  /**
   * Regroup ``this.view`` and rebuild the section skeleton.
   *
   * @param {boolean} _structural Always a regroup for the list.
   */
  repaint(_structural) {
    if (!this.loaded) return;
    this.sections = groupRecords(this.view, this.axis, this.lookups, this.cfg);
    if (!this.sections.length) {
      this.paintEmpty();
      return;
    }
    const empty = this.host.querySelector(":scope > [data-vlist-empty]");
    if (empty) empty.remove();
    const wanted = new Set(this.sections.map((s) => s.key));
    this.entries.forEach((entry, key) => {
      if (!wanted.has(key)) {
        entry.el.remove();
        this.entries.delete(key);
      }
    });
    let cursor = this.host.firstElementChild;
    this.sections.forEach((sec) => {
      let entry = this.entries.get(sec.key);
      if (!entry) entry = this.makeEntry(sec.key);
      entry.records = sec.records;
      entry.start = -1;
      entry.end = -1;
      const head = renderSectionHead(sec, this.cfg);
      if (head !== entry.headHtml) {
        entry.headHtml = head;
        entry.head.innerHTML = head;
      }
      if (entry.el === cursor) cursor = cursor.nextElementSibling;
      else this.host.insertBefore(entry.el, cursor);
    });
    this.render(true);
    this.paintSectionChecks();
  }

  /**
   * Build an empty section shell, the twin of ``_list_axis_section.html``.
   *
   * @param {string} key Section key.
   * @returns {object} The entry: elements plus window state.
   */
  makeEntry(key) {
    const el = document.createElement("section");
    el.setAttribute("data-list-section", "");
    el.dataset.sectionKey = key;
    const head = document.createElement("div");
    head.style.display = "contents";
    const ul = document.createElement("ul");
    ul.className = "bg-card border border-border rounded-lg overflow-hidden divide-y divide-border";
    el.append(head, ul);
    const entry = { el, head, ul, headHtml: "", records: [], rendered: new Map(), start: -1, end: -1 };
    this.entries.set(key, entry);
    return entry;
  }

  /** Show the "No tasks match these filters" block. */
  paintEmpty() {
    this.entries.forEach((entry) => entry.el.remove());
    this.entries.clear();
    if (this.host.querySelector(":scope > [data-vlist-empty]")) return;
    const s = this.cfg.strings || {};
    const box = document.createElement("div");
    box.setAttribute("data-vlist-empty", "");
    box.className = "grid place-items-center text-center py-20";
    box.innerHTML =
      `<div><div class="w-12 h-12 rounded-full border border-dashed border-border-strong grid place-items-center text-placeholder-foreground mx-auto mb-3">` +
      `<svg class="w-5 h-5" viewBox="0 0 24 24" aria-hidden="true"><use href="${this.cfg.sprite}#lu-list"/></svg></div>` +
      `<h2 class="text-lg font-medium text-muted-foreground"></h2><p class="text-sm text-placeholder-foreground mt-1"></p></div>`;
    box.querySelector("h2").textContent = s.emptyTitle || "";
    box.querySelector("p").textContent = s.emptyHint || "";
    this.host.appendChild(box);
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
   * Measure the row pitch over the rendered rows of the first section.
   *
   * @returns {number} Row pitch in px, or 0 when nothing is laid out.
   */
  measure() {
    for (const entry of this.entries.values()) {
      const rows = entry.ul.querySelectorAll(":scope > li[data-vrow]");
      if (rows.length >= 3) {
        const sample = Array.from(rows).slice(1, 13);
        const span = sample[sample.length - 1].getBoundingClientRect().top - sample[0].getBoundingClientRect().top;
        if (span > 0) return span / (sample.length - 1);
      } else if (rows.length) {
        const h = rows[0].getBoundingClientRect().height;
        if (h > 0) return h + 1;
      }
    }
    return 0;
  }

  /**
   * Put each section's rows in view into the DOM.
   *
   * Reads every section's position first, then writes: a section's height
   * does not depend on which of its rows are rendered, so the writes do
   * not move the sections below.
   *
   * @param {boolean} structural True when the rows or the layout changed.
   */
  render(structural) {
    if (!this.alive) {
      this.destroy();
      return;
    }
    if (!this.loaded || !this.sections.length) return;
    const viewport = this.scroller ? this.scroller.clientHeight : window.innerHeight;
    if (!viewport || !this.host.getClientRects().length) return;
    if (!this.rowHeight) {
      const first = this.entries.get(this.sections[0].key);
      this.paintSection(first, 0, Math.min(first.records.length, FIRST_PAINT_ROWS));
      this.rowHeight = this.measure();
      if (!this.rowHeight) return;
      structural = true;
    }
    const top0 = this.scroller ? this.scroller.getBoundingClientRect().top : 0;
    const entries = this.sections.map((sec) => this.entries.get(sec.key));
    const tops = entries.map((entry) => entry.ul.getBoundingClientRect().top - top0);
    const lo = -viewport;
    const hi = viewport * 2;
    const rh = this.rowHeight;
    entries.forEach((entry, i) => {
      const n = entry.records.length;
      const start = Math.max(0, Math.min(n, Math.floor((lo - tops[i]) / rh)));
      const end = Math.max(start, Math.min(n, Math.ceil((hi - tops[i]) / rh)));
      if (!structural && entry.start === start && entry.end === end) return;
      this.paintSection(entry, start, end);
    });
  }

  /**
   * A spacer ``<li>`` standing in for rows outside the window.
   *
   * @param {object} entry Section entry.
   * @param {string} where ``top`` or ``bottom``.
   * @param {number} height Height in px.
   * @returns {HTMLLIElement} The spacer.
   */
  spacer(entry, where, height) {
    const key = where === "top" ? "spTop" : "spBottom";
    let li = entry[key];
    if (!li) {
      li = document.createElement("li");
      li.setAttribute("data-vspacer", where);
      li.setAttribute("aria-hidden", "true");
      li.style.borderTopWidth = "0";
      entry[key] = li;
    }
    li.style.height = height + "px";
    li.style.display = height > 0 ? "" : "none";
    return li;
  }

  /**
   * Render rows ``[start, end)`` of one section, reusing rendered rows.
   *
   * @param {object} entry Section entry.
   * @param {number} start First row, inclusive.
   * @param {number} end Last row, exclusive.
   */
  paintSection(entry, start, end) {
    const selected = hooks.selected();
    const wanted = entry.records.slice(start, end);
    const keep = new Map();
    const fresh = [];
    wanted.forEach((rec) => {
      const li = entry.rendered.get(rec.id);
      if (li && li.__vversion === rec.version && li.__vaxis === this.axis) keep.set(rec.id, li);
      else fresh.push(rec);
    });
    if (fresh.length) {
      const html = fresh
        .map((rec) => renderListRow(rec, this.lookups, this.cfg, { axis: this.axis, selected: selected.has(rec.id) }))
        .join("");
      parseItems(html).forEach((li, k) => {
        li.__vversion = fresh[k].version;
        li.__vaxis = this.axis;
        keep.set(fresh[k].id, li);
      });
    }
    keep.forEach((li, id) => paintRowSelection(li, selected.has(id)));
    const rh = this.rowHeight;
    const n = entry.records.length;
    const sequence = [
      this.spacer(entry, "top", rh ? start * rh : 0),
      ...wanted.map((rec) => keep.get(rec.id)),
      this.spacer(entry, "bottom", rh ? (n - end) * rh : 0),
    ];
    let cursor = entry.ul.firstChild;
    sequence.forEach((node) => {
      if (node === cursor) cursor = cursor.nextSibling;
      else entry.ul.insertBefore(node, cursor);
    });
    while (cursor) {
      const next = cursor.nextSibling;
      cursor.remove();
      cursor = next;
    }
    entry.rendered = new Map(wanted.map((rec) => [rec.id, keep.get(rec.id)]));
    entry.start = start;
    entry.end = end;
  }

  /** Repaint the rendered rows' and the section boxes' selection state. */
  repaintSelection() {
    const selected = hooks.selected();
    this.entries.forEach((entry) => entry.rendered.forEach((li, id) => paintRowSelection(li, selected.has(id))));
    this.paintSectionChecks();
  }

  /** Tick, half-tick or clear each section's "select all" box. */
  paintSectionChecks() {
    const selected = hooks.selected();
    this.sections.forEach((sec) => {
      const entry = this.entries.get(sec.key);
      const box = entry && entry.head.querySelector(".acta-section-check");
      if (!box) return;
      const n = sec.records.filter((r) => selected.has(r.id)).length;
      const all = n > 0 && n === sec.records.length;
      box.classList.toggle("is-on", all);
      box.classList.toggle("is-indet", n > 0 && !all);
      box.checked = all;
    });
  }
}
