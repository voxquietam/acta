/**
 * Card markup, ordering and column stats for the JSON board (ADR 0039).
 *
 * ``renderCard`` is the twin of ``templates/web/projects/_task_card.html``
 * (the All Tasks variant: no aging bar), ``boardCompare`` of the sort in
 * ``AllTasksView._kanban_columns_ctx`` and ``columnStats`` of the header
 * numbers ``_build_kanban_columns`` computes. ``timesince`` ports
 * ``django.utils.timesince.timesince`` with Django's own unit strings.
 *
 * Pure functions, no DOM: tested in ``__tests__/tasks-board.test.js``.
 */

import { FLAG_ARCHIVED, FLAG_SIZE_AGENT, PRIORITY_ICONS, esc, icon, shortDate } from "./tasks-model.js";
import { linkBadges, planChip, pluralForm } from "./tasks-list.js";

const CARD_PRIORITY_CLASSES = {
  1: "text-red-400",
  2: "text-orange-400",
  3: "text-amber-400",
  4: "text-[#a5b4d9]",
};

const UNIT_KEYS = ["year", "month", "week", "day", "hour", "minute"];
const CHUNKS = [604800, 86400, 3600, 60];

/**
 * Order cards within the board the way the server did: status, then
 * priority descending, then most recently updated first.
 *
 * @param {string[]} statusOrder Workflow order of statuses.
 * @returns {function(object, object): number} A record comparator.
 */
export function boardCompare(statusOrder) {
  const rank = (st) => {
    const i = statusOrder.indexOf(st);
    return i < 0 ? 99 : i;
  };
  return (a, b) =>
    rank(a.task.status) - rank(b.task.status) ||
    (b.task.priority || 0) - (a.task.priority || 0) ||
    b.task.updated - a.task.updated;
}

/**
 * Port of Django's ``timesince(d, now)`` at depth 2.
 *
 * @param {number} fromSec Start, epoch seconds.
 * @param {number} nowSec Now, epoch seconds.
 * @param {object} strings ``{units: {unit: forms}, sep}`` from the config.
 * @param {string} lang Language code.
 * @returns {string} E.g. ``7 hours, 44 minutes`` with no-break spaces.
 */
export function timesince(fromSec, nowSec, strings, lang) {
  const fmt = (unit, n) =>
    pluralForm((strings.units || {})[unit] || {}, n, lang)
      .replace("{n}", String(n))
      .replace(/ /g, " ");
  if (!fromSec || nowSec - fromSec <= 0) return fmt("minute", 0);
  const d = new Date(fromSec * 1000);
  const now = new Date(nowSec * 1000);
  let months = (now.getFullYear() - d.getFullYear()) * 12 + (now.getMonth() - d.getMonth());
  const dTime = d.getHours() * 3600 + d.getMinutes() * 60 + d.getSeconds();
  const nowTime = now.getHours() * 3600 + now.getMinutes() * 60 + now.getSeconds();
  if (d.getDate() > now.getDate() || (d.getDate() === now.getDate() && dTime > nowTime)) months -= 1;
  const years = Math.floor(months / 12);
  const restMonths = months - years * 12;
  let pivot = d;
  if (months > 0) {
    const y = d.getFullYear() + Math.floor((d.getMonth() + months) / 12);
    const m = (d.getMonth() + months) % 12;
    const lastDay = new Date(y, m + 1, 0).getDate();
    pivot = new Date(y, m, Math.min(d.getDate(), lastDay), d.getHours(), d.getMinutes(), d.getSeconds());
  }
  let remaining = Math.floor((now.getTime() - pivot.getTime()) / 1000);
  const partials = [years, restMonths];
  CHUNKS.forEach((chunk) => {
    const count = Math.floor(remaining / chunk);
    partials.push(count);
    remaining -= chunk * count;
  });
  let i = partials.findIndex((v) => v !== 0);
  if (i < 0) return fmt("minute", 0);
  const out = [];
  while (i < UNIT_KEYS.length && out.length < 2 && partials[i] !== 0) {
    out.push(fmt(UNIT_KEYS[i], partials[i]));
    i += 1;
  }
  return out.join(strings.sep || ", ");
}

/**
 * Print an epoch time the way Django prints ``M j Y H:i``.
 *
 * @param {number} sec Epoch seconds.
 * @param {string[]} months Short month names.
 * @returns {string} E.g. ``Dec 15 2026 14:05``.
 */
export function longStamp(sec, months) {
  const d = new Date(sec * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${months[d.getMonth()]} ${d.getDate()} ${d.getFullYear()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/**
 * Header numbers of one column, like ``_build_kanban_columns``.
 *
 * @param {object[]} records The column's records, in board order.
 * @param {string} status The column's status.
 * @param {string} today Server's ISO date.
 * @returns {{count: number, overdue: number, doneThisWeek: number,
 *   assignees: number[]}} Count, overdue cards, done in the last week
 *   (Done column only) and up to four distinct assignees.
 */
export function columnStats(records, status, today) {
  const weekAgo = new Date(`${today}T00:00:00Z`).getTime() / 1000 - 7 * 86400;
  let overdue = 0;
  let doneThisWeek = 0;
  const assignees = [];
  records.forEach((rec) => {
    const t = rec.task;
    if (t.due && t.due < today && status !== "done") overdue += 1;
    if (t.assignee && assignees.length < 4 && !assignees.includes(t.assignee)) assignees.push(t.assignee);
    if (status === "done" && t.updatedDay && t.updatedDay >= isoOf(weekAgo)) doneThisWeek += 1;
  });
  return { count: records.length, overdue, doneThisWeek, assignees };
}

/**
 * ISO date of an epoch time, in UTC.
 *
 * @param {number} sec Epoch seconds.
 * @returns {string} ``YYYY-MM-DD``.
 */
function isoOf(sec) {
  return new Date(sec * 1000).toISOString().slice(0, 10);
}

/**
 * The card's assignee avatar, as ``_assignee_avatar.html`` prints it for a
 * kanban card (not clickable, with the substatus ``data-avatar-*`` attrs).
 *
 * @param {object} t Named task fields.
 * @param {object} lookups The model's lookup tables.
 * @param {object} cfg Board config.
 * @returns {string} Avatar HTML.
 */
function cardAvatar(t, lookups, cfg) {
  const user = t.assignee ? lookups.users[t.assignee] : null;
  const shadow = "box-shadow: 0 0 0 1.5px rgb(var(--card));";
  if (!user) {
    return (
      `<span class="ml-auto w-[18px] h-[18px] text-[9px] rounded-full border border-dashed border-border-strong grid place-items-center text-placeholder-foreground italic"` +
      ` title="${esc(cfg.strings.unassigned)}">?</span>`
    );
  }
  const name = user[0];
  const initial = String(name).slice(0, 1).toUpperCase();
  const data = ` data-task-assignee-avatar data-avatar-initial="${esc(initial)}" data-avatar-bg="${esc(user[2])}" data-avatar-name="${esc(name)}"`;
  if (user[1]) {
    const src = `${lookups.avatar_url.replace(lookups.placeholder, String(t.assignee))}?v=${user[1]}&size=64`;
    return (
      `<img src="${esc(src)}" alt="${esc(name)}" class="ml-auto w-[18px] h-[18px] rounded-full object-cover" style="${shadow}"` +
      ` title="${esc(name)}"${data} data-avatar-url="${esc(src)}">`
    );
  }
  return (
    `<span class="ml-auto w-[18px] h-[18px] text-[9px] rounded-full text-white grid place-items-center font-medium"` +
    ` style="background-color: ${esc(user[2])}; ${shadow}" title="${esc(name)}"${data}>${esc(initial)}</span>`
  );
}

/**
 * The aging bar of a project's board: days a card has sat in its column.
 *
 * Twin of the ``age_days`` bar in ``_task_card.html``: only on a board
 * that asked for the ``since`` table, never on a Done card, amber from
 * three days and rose from seven, with a tooltip from three.
 *
 * @param {object} t Named task fields.
 * @param {object} lookups The model's lookup tables (``since``, ``today``).
 * @param {object} cfg Board config (``aging`` plural forms, ``lang``).
 * @returns {string} The bar's HTML, or ``""``.
 */
export function agingBar(t, lookups, cfg) {
  if (!cfg.aging || t.status === "done") return "";
  const since = (lookups.since || {})[t.id];
  if (!since || !lookups.today) return "";
  const days = Math.round((Date.parse(`${lookups.today}T00:00:00Z`) - Date.parse(`${since}T00:00:00Z`)) / 86400000);
  if (!days) return "";
  const tone = days >= 7 ? "bg-rose-500/70" : days >= 3 ? "bg-amber-500/60" : "bg-transparent";
  const tip =
    days >= 3 ? ` data-tooltip="${esc(pluralForm(cfg.aging, days, cfg.lang).replace("%(days)s", String(days)))}"` : "";
  return `<span class="absolute left-0 top-0 bottom-0 w-0.5 ${tone}"${tip}></span>`;
}

/**
 * Render one kanban card, the twin of ``_task_card.html``.
 *
 * ``data-vcard`` keeps the server-rendered card handlers in acta.js away:
 * the board owns these cards and rebuilds them from the model.
 *
 * @param {object} rec A record.
 * @param {object} lookups The model's lookup tables.
 * @param {object} cfg Board config.
 * @param {number} nowSec Current time, epoch seconds.
 * @returns {string} The card's HTML.
 */
export function renderCard(rec, lookups, cfg, nowSec) {
  const t = rec.task;
  const s = cfg.strings;
  const sprite = cfg.sprite;
  const months = lookups.months || [];
  const ph = lookups.placeholder;
  const project = lookups.projects[t.project] || ["", "", "", "folder", "", "#", "#"];
  const slug = `${project[1]}-${t.number}`;
  const url = project[5].replace(ph, String(t.number));
  const menuUrl = project[6].replace(ph, String(t.number));
  const archived = !!(t.flags & FLAG_ARCHIVED);
  const closed = t.status === "done" || t.status === "cancelled";
  const muted = archived ? " opacity-70" : t.status === "done" ? " opacity-90" : "";
  const parts = [];
  parts.push(
    `<div data-kanban-card data-vcard data-task-id="${t.id}" data-task-slug="${esc(slug)}" data-task-title="${esc(t.title)}"` +
      ` data-task-url="${esc(url)}" data-task-modal data-context-menu-url="${esc(menuUrl)}"` +
      ` class="relative block select-none bg-card border border-border rounded-lg p-2.5 overflow-hidden hover:border-border-strong transition group cursor-grab active:cursor-grabbing${muted}">`,
  );
  parts.push(agingBar(t, lookups, cfg));
  parts.push(`<div class="absolute top-1.5 right-1.5 flex items-center gap-1">${linkBadges(t, cfg)}</div>`);
  let top = `<div class="flex items-center gap-1.5 text-[11px] text-placeholder-foreground min-w-0">`;
  if (cfg.showProject) {
    top += `<span class="shrink-0 ${esc(project[4])}" title="${esc(project[0])}">${icon(sprite, project[3] || "folder", "w-3 h-3")}</span>`;
  }
  top += `<span class="font-mono">${esc(slug)}</span>`;
  if (archived) top += `<span class="text-placeholder-foreground" title="${esc(s.archived)}">${icon(sprite, "archive", "w-3 h-3")}</span>`;
  if (t.priority) {
    top +=
      `<span data-opt="priority" class="inline-flex items-center ${CARD_PRIORITY_CLASSES[t.priority] || "text-placeholder-foreground"}"` +
      ` title="${esc((cfg.priorityLabels || {})[t.priority] || "")}">${icon(sprite, PRIORITY_ICONS[t.priority] || "circle-dashed", "w-3.5 h-3.5")}</span>`;
  }
  if (t.size) {
    top +=
      `<span data-opt="size" class="px-1.5 py-0.5 rounded bg-muted text-subtle-foreground font-mono inline-flex items-center gap-1" title="${esc(s.sizeEstimate)}">` +
      `${icon(sprite, "gauge", "w-3 h-3")}${t.size}` +
      (t.flags & FLAG_SIZE_AGENT
        ? `<span class="text-placeholder-foreground" title="${esc(s.agentSize)}">${icon(sprite, "sparkles", "w-3 h-3")}</span>`
        : "") +
      `</span>`;
  }
  const cycle = t.cycle ? lookups.cycles[t.cycle] : null;
  if (cycle) {
    top +=
      `<span class="px-1.5 py-0.5 rounded bg-muted inline-flex items-center gap-1 ${cycle[2] === "active" ? "text-subtle-foreground" : "text-placeholder-foreground"}"` +
      ` title="${esc(cycle[1])}">${icon(sprite, "iteration-cw", "w-3 h-3")}<span class="font-mono">${esc(cycle[0])}</span></span>`;
  }
  parts.push(top + `</div>`);
  parts.push(
    `<div data-kanban-card-title class="text-sm leading-snug mt-1.5 line-clamp-3 ${closed ? "line-through text-placeholder-foreground" : "text-foreground"}">${esc(t.title)}</div>`,
  );
  parts.push(`<div class="mt-1.5 min-w-0">${planChip(t, lookups, cfg)}</div>`);
  const labels = t.labels.map((id) => lookups.labels[id]).filter(Boolean);
  if (labels.length) {
    let row = `<div class="flex flex-wrap items-center gap-1 mt-2 min-w-0">`;
    labels.slice(0, 3).forEach((l) => {
      row +=
        `<span class="acta-label-pill" style="--label-color: ${esc(l[1])};"><span class="acta-label-pill-dot" style="background-color: ${esc(l[1])};"></span>` +
        `<span>${esc(l[0])}</span></span>`;
    });
    if (labels.length > 3) row += `<span class="text-[10px] text-placeholder-foreground font-mono">+${labels.length - 3}</span>`;
    parts.push(row + `</div>`);
  }
  let foot = `<div class="flex items-center gap-2 mt-2 pt-2 border-t border-border text-[11px] text-placeholder-foreground min-w-0">`;
  if (t.due) {
    const today = lookups.today;
    let tone = "";
    if (today && t.due < today && t.status !== "done") tone = " text-rose-400";
    else if (today && t.due === today && t.status !== "done") tone = " text-amber-400";
    const year = t.due.slice(0, 4);
    foot +=
      `<span data-opt="due" class="inline-flex items-center gap-1 font-mono shrink-0 whitespace-nowrap${tone}" title="${esc(s.due)}: ${esc(shortDate(t.due, months))} ${year}">` +
      `${icon(sprite, "calendar", "w-3 h-3")}${esc(shortDate(t.due, months))}</span>`;
  }
  foot +=
    `<span class="font-mono text-[10px] opacity-70 min-w-0 truncate" title="${esc(longStamp(t.updated, months))}">` +
    `${esc(timesince(t.updated, nowSec, cfg.timesince || {}, cfg.lang))}</span>`;
  foot += cardAvatar(t, lookups, cfg);
  parts.push(foot + `</div></div>`);
  return parts.join("");
}
