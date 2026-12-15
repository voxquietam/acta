/**
 * JSON kanban board (ADR 0039).
 *
 * The server renders the columns empty (``vboard`` in ``_kanban.html``);
 * the cards come from the same JSON rows as the table and the list. Card
 * heights vary, so instead of a fixed-pitch window each column renders a
 * page of cards and appends the next page as it scrolls near its end —
 * nobody scrolls a 900-card column to the bottom, so the DOM stays a few
 * screens deep. Column counts and the overdue / done-this-week / avatar
 * line come from the model, not from the cards in the DOM.
 *
 * Cards carry ``data-vcard``: acta.js's server-card handlers (SSE card
 * swaps, card inserts) leave them alone, and the board rebuilds them from
 * the model after a live event or a drop instead.
 */

import { boardCompare, columnStats, renderCard } from "./lib/tasks-board.js";
import { esc } from "./lib/tasks-model.js";
import { TaskSurface, readConfig } from "./task_surface.js";

/** Cards per column page. */
const PAGE = 30;
/** Load the next page when the column is this close to its end, in px. */
const NEAR_END = 600;

/**
 * Parse card HTML into elements.
 *
 * @param {string} html Concatenated card markup.
 * @returns {HTMLElement[]} The cards, detached.
 */
function parseCards(html) {
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  return Array.from(tpl.content.children);
}

/** A kanban board fed by the JSON rows. */
export class TaskBoard extends TaskSurface {
  /**
   * @param {HTMLElement} host The ``#kanban[data-vboard]`` element.
   */
  constructor(host) {
    super(host, readConfig(host, "[data-vboard-root]"));
    this.compare = boardCompare(this.cfg.statusOrder || []);
    this.cards = new Map();
    this.columns = new Map();
    host.querySelectorAll(".kanban-column[data-vboard-col]").forEach((body) => {
      this.columns.set(body.dataset.status, { body, shown: PAGE, records: [] });
    });
    this.onScroll = (e) => {
      const body = e.target;
      if (body && body.hasAttribute && body.hasAttribute("data-vboard-col")) this.more(body.dataset.status);
    };
    host.addEventListener("scroll", this.onScroll, { capture: true, passive: true });
  }

  /** Remove the scroll listener. */
  teardown() {
    this.host.removeEventListener("scroll", this.onScroll, { capture: true });
  }

  /**
   * Ask for the aging table when the board shows the aging bar.
   *
   * @returns {Object<string, string>} ``{aging: "1"}`` or nothing.
   */
  rowsParams() {
    return this.cfg.aging ? { aging: "1" } : {};
  }

  /** Cards have no selection; nothing to repaint. */
  repaintSelection() {}

  /** Ids of the cards the filters let through, column by column. */
  visibleIds() {
    const ids = [];
    this.columns.forEach((col) => col.records.forEach((r) => ids.push(r.id)));
    return ids;
  }

  /**
   * Bucket the filtered records into their columns and redraw.
   *
   * @param {boolean} _structural Always a full redraw for the board.
   */
  repaint(_structural) {
    if (!this.loaded) return;
    this.columns.forEach((col) => {
      col.records = [];
    });
    this.view
      .slice()
      .sort(this.compare)
      .forEach((rec) => {
        const col = this.columns.get(rec.task.status);
        if (col) col.records.push(rec);
      });
    const nowSec = Date.now() / 1000;
    const live = new Set();
    this.columns.forEach((col, status) => {
      this.paintColumn(col, nowSec).forEach((id) => live.add(id));
      this.paintHeader(col, status);
    });
    this.cards.forEach((_el, id) => {
      if (!live.has(id)) this.cards.delete(id);
    });
  }

  /**
   * Render the column's first ``col.shown`` cards, reusing card elements.
   *
   * @param {object} col Column state.
   * @param {number} nowSec Current time, for the cards' relative times.
   * @returns {number[]} Ids of the cards now in the column.
   */
  paintColumn(col, nowSec) {
    const wanted = col.records.slice(0, col.shown);
    const fresh = wanted.filter((rec) => {
      const el = this.cards.get(rec.id);
      return !el || el.__vversion !== rec.version;
    });
    if (fresh.length) {
      const html = fresh.map((rec) => renderCard(rec, this.lookups, this.cfg, nowSec)).join("");
      parseCards(html).forEach((el, k) => {
        el.__vversion = fresh[k].version;
        this.cards.set(fresh[k].id, el);
      });
    }
    const body = col.body;
    const placeholder = body.querySelector(":scope > .empty-placeholder");
    let cursor = placeholder ? placeholder.nextSibling : body.firstChild;
    wanted.forEach((rec) => {
      const el = this.cards.get(rec.id);
      if (el === cursor) cursor = cursor.nextSibling;
      else body.insertBefore(el, cursor);
    });
    while (cursor) {
      const next = cursor.nextSibling;
      if (cursor.nodeType !== 1 || cursor.hasAttribute("data-vcard") || cursor.hasAttribute("data-kanban-card")) cursor.remove();
      cursor = next;
    }
    return wanted.map((rec) => rec.id);
  }

  /**
   * Show the next page of a column once it is scrolled near its end.
   *
   * @param {string} status The column's status.
   */
  more(status) {
    const col = this.columns.get(status);
    if (!col || col.shown >= col.records.length) return;
    const body = col.body;
    if (body.scrollTop + body.clientHeight < body.scrollHeight - NEAR_END) return;
    col.shown += PAGE;
    this.paintColumn(col, Date.now() / 1000);
  }

  /**
   * Write the column's count and its overdue / done / avatar line.
   *
   * @param {object} col Column state.
   * @param {string} status The column's status.
   */
  paintHeader(col, status) {
    const column = col.body.closest("[data-kanban-column]");
    if (!column) return;
    const stats = columnStats(col.records, status, this.lookups.today || "");
    column.querySelectorAll("[data-column-count]").forEach((el) => {
      el.textContent = String(stats.count);
    });
    const row = column.querySelector(`[data-substatus-row="${status}"]`);
    if (!row) return;
    const overdueEl = row.querySelector("[data-substatus-overdue]");
    const doneEl = row.querySelector("[data-substatus-done-this-week]");
    const emptyEl = row.querySelector("[data-substatus-empty]");
    const avatarsEl = row.querySelector("[data-substatus-avatars]");
    const showOverdue = stats.overdue > 0;
    const showDone = status === "done" && stats.doneThisWeek > 0 && !showOverdue;
    if (overdueEl) {
      overdueEl.textContent = `!! ${stats.overdue} overdue`;
      overdueEl.classList.toggle("hidden", !showOverdue);
    }
    if (doneEl) {
      doneEl.textContent = `++ ${stats.doneThisWeek} this week`;
      doneEl.classList.toggle("hidden", !showDone);
    }
    if (emptyEl) emptyEl.classList.toggle("hidden", showOverdue || showDone);
    if (avatarsEl) avatarsEl.innerHTML = this.avatarStack(stats.assignees, status);
  }

  /**
   * The header's avatar stack, as ``_kanban.html`` renders it.
   *
   * @param {number[]} ids Up to four assignee ids.
   * @param {string} status The column's status, for the personal WIP ring.
   * @returns {string} Avatar HTML.
   */
  avatarStack(ids, status) {
    const over = (this.cfg.overMembers || {})[status] || {};
    const overLabel = (this.cfg.strings || {}).overWipLimit || "";
    return ids
      .map((id) => {
        const user = this.lookups.users[id];
        if (!user) return "";
        const n = over[String(id)];
        const ring = n ? "rgb(244 63 94)" : "rgb(var(--card))";
        const title = n ? `${user[0]} · ${n} (${overLabel})` : user[0];
        if (user[1]) {
          const src = `${this.lookups.avatar_url.replace(this.lookups.placeholder, String(id))}?v=${user[1]}&size=32`;
          return (
            `<img src="${esc(src)}" alt="${esc(user[0])}" class="w-3.5 h-3.5 rounded-full object-cover -ml-1 first:ml-0"` +
            ` style="box-shadow: 0 0 0 1.5px ${ring};" title="${esc(title)}">`
          );
        }
        return (
          `<span class="w-3.5 h-3.5 rounded-full text-white grid place-items-center text-[8px] font-medium -ml-1 first:ml-0"` +
          ` style="background-color: ${esc(user[2])}; box-shadow: 0 0 0 1.5px ${ring};" title="${esc(title)}">` +
          `${esc(String(user[0]).slice(0, 1).toUpperCase())}</span>`
        );
      })
      .join("");
  }
}
