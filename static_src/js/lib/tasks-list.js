/**
 * Grouping and row markup for the JSON list view (ADR 0039).
 *
 * ``groupRecords`` is the browser twin of ``apps/web/grouping.py``: the
 * same axes, the same section order, keys and tones, so a section built
 * here is the section the server used to render. ``renderListRow`` is the
 * twin of ``templates/web/_task_row.html`` and ``renderSectionHead`` of the
 * header in ``_list_axis_section.html``. Keep each pair in step.
 *
 * Pure functions, no DOM: tested in ``__tests__/tasks-list.test.js``.
 */

import {
  FLAG_ARCHIVED,
  FLAG_BLOCKED,
  FLAG_BLOCKING,
  FLAG_RECURRING,
  FLAG_SIZE_AGENT,
  PRIORITY_ICONS,
  esc,
  icon,
  shortDate,
} from "./tasks-model.js";

const CYCLE_STATUS_RANK = { active: 0, planning: 1, completed: 2 };
const PRIORITY_ORDER = [1, 2, 3, 4, 0];
const DAY_MS = 86400000;

/** Header colour per section tone, as ``_list_axis_section.html`` maps it. */
const TONE_CLASSES = {
  rose: "text-rose-400",
  amber: "text-amber-400",
  violet: "text-violet-400",
  emerald: "text-emerald-400",
  blue: "text-blue-400",
  cyan: "text-cyan-400",
  orange: "text-orange-400",
  sky: "text-sky-400",
};

/**
 * Add ``days`` to an ISO date.
 *
 * @param {string} iso ``YYYY-MM-DD``.
 * @param {number} days Days to add.
 * @returns {string} The new ISO date.
 */
export function addDays(iso, days) {
  const d = new Date(`${iso}T00:00:00Z`);
  return new Date(d.getTime() + days * DAY_MS).toISOString().slice(0, 10);
}

/**
 * Bucket records by a key, keeping first-appearance order.
 *
 * @param {object[]} records Records.
 * @param {function(object): *} keyOf Bucket key of a record; null skips it.
 * @returns {{loose: object[], buckets: Map<*, object[]>}} Records with no
 *   key, and the keyed buckets.
 */
function bucket(records, keyOf) {
  const buckets = new Map();
  const loose = [];
  records.forEach((rec) => {
    const key = keyOf(rec);
    if (key === null || key === undefined) {
      loose.push(rec);
      return;
    }
    if (!buckets.has(key)) buckets.set(key, []);
    buckets.get(key).push(rec);
  });
  return { loose, buckets };
}

/**
 * Sort bucket entries by a key, ``sorted()``-stable like the server.
 *
 * @param {Map<*, object[]>} buckets Keyed buckets.
 * @param {function(*): Array} sortKey Sort tuple of a bucket key.
 * @returns {Array<[*, object[]]>} Sorted entries.
 */
function sortedEntries(buckets, sortKey) {
  const entries = [...buckets.entries()];
  const cmp = (a, b) => {
    const ka = sortKey(a[0]);
    const kb = sortKey(b[0]);
    for (let i = 0; i < ka.length; i++) {
      if (ka[i] < kb[i]) return -1;
      if (ka[i] > kb[i]) return 1;
    }
    return 0;
  };
  return entries.sort(cmp);
}

/**
 * Group records into list sections, like ``group_tasks`` on the server.
 *
 * @param {object[]} records Filtered records, in list order.
 * @param {string} axis One of the list axes.
 * @param {object} lookups The model's lookup tables.
 * @param {object} cfg List config (``list_config`` on the server).
 * @param {number} [nowSec] Current time in epoch seconds.
 * @returns {{key: string, label: string, tone: string, sub?: string,
 *   risk?: number, records: object[]}[]} Sections, empty ones dropped
 *   unless ``cfg.keepEmpty`` names them.
 */
export function groupRecords(records, axis, lookups, cfg, nowSec) {
  const s = cfg.strings || {};
  const now = nowSec === undefined ? Date.now() / 1000 : nowSec;
  let sections = [];
  if (axis === "deadline") {
    const today = lookups.today;
    const weekEnd = addDays(today, 6);
    const cutoff = now - 7 * 86400;
    const b = { overdue: [], today: [], week: [], later: [], no_deadline: [], recently_done: [] };
    records.forEach((rec) => {
      const t = rec.task;
      if (t.status === "done") {
        if (t.updated >= cutoff) b.recently_done.push(rec);
        return;
      }
      if (!t.due) b.no_deadline.push(rec);
      else if (t.due < today) b.overdue.push(rec);
      else if (t.due === today) b.today.push(rec);
      else if (t.due <= weekEnd) b.week.push(rec);
      else b.later.push(rec);
    });
    sections = [
      { key: "overdue", label: s.overdue, tone: "rose", records: b.overdue },
      { key: "today", label: s.today, tone: "amber", records: b.today },
      { key: "week", label: s.week, tone: "violet", records: b.week },
      { key: "later", label: s.later, tone: "zinc", records: b.later },
      { key: "no_deadline", label: s.noDeadline, tone: "zinc", records: b.no_deadline },
      { key: "recently_done", label: s.recentlyDone, tone: "emerald", records: b.recently_done },
    ];
  } else if (axis === "status") {
    const { buckets } = bucket(records, (rec) => rec.task.status);
    sections = (cfg.statusOrder || [])
      .filter((st) => st !== "cancelled" || (buckets.get(st) || []).length)
      .map((st) => ({
        key: st,
        label: (cfg.statusLabels || {})[st] || st,
        tone: (cfg.statusTones || {})[st] || "zinc",
        records: buckets.get(st) || [],
      }));
  } else if (axis === "priority") {
    const { buckets } = bucket(records, (rec) => rec.task.priority || 0);
    sections = PRIORITY_ORDER.map((p) => ({
      key: String(p),
      label: (cfg.priorityLabels || {})[p] || String(p),
      tone: (cfg.priorityTones || {})[p] || "zinc",
      records: buckets.get(p) || [],
    }));
  } else if (axis === "assignee") {
    const { loose, buckets } = bucket(records, (rec) => rec.task.assignee);
    const name = (id) => String((lookups.users[id] || [""])[0]).toLowerCase();
    sections = sortedEntries(buckets, (id) => [name(id)]).map(([id, recs]) => ({
      key: String(id),
      label: (lookups.users[id] || [""])[0],
      tone: "zinc",
      records: recs,
    }));
    sections.push({ key: "unassigned", label: s.unassigned, tone: "zinc", records: loose });
  } else if (axis === "project") {
    const { buckets } = bucket(records, (rec) => rec.task.project);
    const name = (id) => String((lookups.projects[id] || [""])[0]).toLowerCase();
    sections = sortedEntries(buckets, (id) => [name(id)]).map(([id, recs]) => ({
      key: String(id),
      label: (lookups.projects[id] || [""])[0],
      tone: "zinc",
      records: recs,
    }));
  } else if (axis === "cycle") {
    const { loose, buckets } = bucket(records, (rec) => rec.task.cycle);
    const cycle = (id) => lookups.cycles[id] || [0, "", ""];
    sections = sortedEntries(buckets, (id) => {
      const rank = CYCLE_STATUS_RANK[cycle(id)[2]];
      return [rank === undefined ? 9 : rank, Number(cycle(id)[0])];
    }).map(([id, recs]) => ({
      key: String(id),
      label: cycle(id)[1],
      tone: cycle(id)[2] === "active" ? "violet" : "zinc",
      records: recs,
    }));
    sections.push({ key: "backlog", label: s.backlog, tone: "zinc", records: loose });
  } else if (axis === "milestone") {
    const { loose, buckets } = bucket(records, (rec) => rec.task.milestone);
    const ms = (id) => lookups.milestones[id] || ["", "#", "", false];
    sections = sortedEntries(buckets, (id) => [ms(id)[2] || "", Number(id)]).map(([id, recs]) => {
      const target = ms(id)[2];
      return {
        key: String(id),
        label: ms(id)[0],
        tone: ms(id)[3] ? "zinc" : "violet",
        sub: shortDate(target, lookups.months || []),
        risk: recs.filter((rec) => rec.task.status !== "done" && rec.task.due && target && rec.task.due > target).length,
        records: recs,
      };
    });
    sections.push({ key: "none", label: s.noMilestone, tone: "zinc", records: loose });
  } else if (axis === "epic") {
    const { loose, buckets } = bucket(records, (rec) => rec.task.epic);
    const title = (id) => String((lookups.epics[id] || [""])[0]).toLowerCase();
    sections = sortedEntries(buckets, (id) => [title(id)]).map(([id, recs]) => ({
      key: String(id),
      label: (lookups.epics[id] || [""])[0],
      tone: "zinc",
      records: recs,
    }));
    sections.push({ key: "none", label: s.noEpic, tone: "zinc", records: loose });
  }
  const keep = new Set(cfg.keepEmpty || []);
  return sections.filter((sec) => sec.records.length || keep.has(sec.key));
}

/**
 * Pick the translation of a plural msgid for ``n``.
 *
 * @param {Object<string, string>} forms Translations by CLDR category.
 * @param {number} n The count.
 * @param {string} lang Language code.
 * @returns {string} The translation, unformatted.
 */
export function pluralForm(forms, n, lang) {
  let cat = n === 1 ? "one" : "other";
  try {
    cat = new Intl.PluralRules(lang).select(n);
  } catch (_) {
    /* keep the English fallback */
  }
  return forms[cat] || forms.other || "";
}

/**
 * Render a section header, the twin of the one in ``_list_axis_section.html``.
 *
 * @param {object} section A section from ``groupRecords``.
 * @param {object} cfg List config.
 * @returns {string} The header ``<div>``'s HTML.
 */
export function renderSectionHead(section, cfg) {
  const s = cfg.strings || {};
  let html =
    `<div class="flex items-center gap-2 mb-2 px-1 acta-section-head">` +
    `<input type="checkbox" class="acta-checkbox acta-section-check shrink-0" aria-label="${esc(s.selectSection)}">` +
    `<h2 class="text-xs uppercase tracking-wider font-medium ${TONE_CLASSES[section.tone] || "text-placeholder-foreground"}">${esc(section.label)}</h2>`;
  if (section.sub) html += `<span class="font-mono text-[11px] text-placeholder-foreground">${esc(section.sub)}</span>`;
  html += `<span data-list-count class="text-xs text-placeholder-foreground">${section.records.length}</span>`;
  if (section.risk) {
    const text = pluralForm(cfg.past || {}, section.risk, cfg.lang).replace("%(counter)s", String(section.risk));
    html += `<span class="inline-flex items-center gap-1 text-[11px] text-rose-400">${icon(cfg.sprite, "calendar-x", "w-3 h-3")}${esc(text)}</span>`;
  }
  const over = (cfg.wipOver || {})[section.key];
  if (over) {
    html +=
      `<span class="text-[11px] font-mono text-rose-400" title="${esc(s.overWip)}">` +
      `!! ${esc(over.count)}/${esc(over.limit)} ${esc(s.overWipShort)}</span>`;
  }
  return html + `</div>`;
}

/**
 * The assignee avatar of a list row, as ``_assignee_avatar.html`` prints it
 * with ``clickable=True``.
 *
 * @param {object} t Named task fields.
 * @param {object} lookups The model's lookup tables.
 * @param {object} cfg List config.
 * @returns {string} Avatar HTML.
 */
function listAvatar(t, lookups, cfg) {
  const s = cfg.strings;
  const ring = "shrink-0 cursor-pointer transition hover:ring-2 hover:ring-offset-1 hover:ring-offset-card";
  const user = t.assignee ? lookups.users[t.assignee] : null;
  if (!user) {
    return (
      `<span class=" w-[22px] h-[22px] text-[10px] rounded-full border border-dashed border-border-strong grid place-items-center text-placeholder-foreground ${ring} hover:ring-zinc-500/40"` +
      ` title="${esc(s.filterAssignee)}: ${esc(s.unassigned)}" data-filter-name="assignee" data-filter-value="unassigned">?</span>`
    );
  }
  const name = user[0];
  const token = String(t.assignee) === String(cfg.meId) ? "me" : String(t.assignee);
  const attrs = ` title="${esc(s.filterAssignee)}: ${esc(name)}" data-filter-name="assignee" data-filter-value="${token}"`;
  if (user[1]) {
    const src = `${lookups.avatar_url.replace(lookups.placeholder, String(t.assignee))}?v=${user[1]}&size=64`;
    return `<img src="${esc(src)}" alt="${esc(name)}" class=" w-[22px] h-[22px] rounded-full object-cover ${ring} hover:ring-brand-400/40"${attrs}>`;
  }
  return (
    `<span class=" w-[22px] h-[22px] text-[11px] rounded-full text-white grid place-items-center font-medium ${ring} hover:ring-brand-400/40"` +
    ` style="background-color: ${esc(user[2])};"${attrs}>${esc(String(name).slice(0, 1).toUpperCase())}</span>`
  );
}

/**
 * The epic › milestone chip, the twin of ``_plan_chip.html``.
 *
 * @param {object} t Named task fields.
 * @param {object} lookups The model's lookup tables.
 * @param {object} cfg Surface config (``strings``, ``sprite``).
 * @returns {string} Chip HTML, or "" when the task has neither.
 */
export function planChip(t, lookups, cfg) {
  const epic = t.epic ? lookups.epics[t.epic] : null;
  const ms = t.milestone ? lookups.milestones[t.milestone] : null;
  if (!epic && !ms) return "";
  const s = cfg.strings;
  let html = `<span class="hidden md:inline-flex items-center gap-1 text-[11px] text-placeholder-foreground min-w-0 shrink">`;
  if (epic) {
    html +=
      `<span data-col="epic" class="inline-flex items-center gap-1 min-w-0" title="${esc(s.epic)}: ${esc(epic[0])}">` +
      `${icon(cfg.sprite, "square-kanban", "w-3 h-3 shrink-0")}<span class="truncate max-w-[9rem]">${esc(epic[0])}</span></span>`;
  }
  if (epic && ms) html += `<span data-col="epic">${icon(cfg.sprite, "chevron-right", "w-3 h-3 shrink-0 opacity-50")}</span>`;
  if (ms) {
    html +=
      `<span data-col="milestone" class="inline-flex items-center gap-1 min-w-0" title="${esc(s.milestone)}: ${esc(ms[0])} · ${esc(shortDate(ms[2], lookups.months || []))}">` +
      `${icon(cfg.sprite, "milestone", "w-3 h-3 shrink-0")}<span class="truncate max-w-[9rem]">${esc(ms[0])}</span></span>`;
  }
  return html + `</span>`;
}

/**
 * Blocked / blocking badges, the twin of ``_task_link_badges.html``.
 *
 * @param {object} t Named task fields.
 * @param {object} cfg Surface config.
 * @returns {string} Badge HTML.
 */
export function linkBadges(t, cfg) {
  const s = cfg.strings;
  let html = "";
  if (t.flags & FLAG_BLOCKED) {
    html += `<span title="${esc(s.blocked)}" class="inline-flex items-center text-rose-400 shrink-0">${icon(cfg.sprite, "lock", "w-3 h-3")}</span>`;
  }
  if (t.flags & FLAG_BLOCKING) {
    html += `<span title="${esc(s.blocking)}" class="inline-flex items-center text-amber-400 shrink-0">${icon(cfg.sprite, "git-branch", "w-3 h-3")}</span>`;
  }
  return html;
}

/**
 * Render one list row, the twin of ``templates/web/_task_row.html``.
 *
 * @param {object} rec A record.
 * @param {object} lookups The model's lookup tables.
 * @param {object} cfg List config.
 * @param {{axis: string, selected: boolean}} state Active axis, selection.
 * @returns {string} One ``<li>`` of HTML.
 */
export function renderListRow(rec, lookups, cfg, state) {
  const t = rec.task;
  const s = cfg.strings;
  const sprite = cfg.sprite;
  const ph = lookups.placeholder;
  const project = lookups.projects[t.project] || ["", "", "", "folder", "", "#", "#"];
  const slug = `${project[1]}-${t.number}`;
  const url = project[5].replace(ph, String(t.number));
  const menuUrl = project[6].replace(ph, String(t.number));
  const archived = !!(t.flags & FLAG_ARCHIVED);
  const statusLabel = (cfg.statusLabels || {})[t.status] || t.status;
  const closed = t.status === "done" || t.status === "cancelled";
  const parts = [];

  parts.push(
    `<li data-vrow><a href="${esc(url)}" data-task-id="${t.id}" data-task-slug="${esc(slug)}" data-task-title="${esc(t.title)}"` +
      ` data-task-modal data-context-menu-url="${esc(menuUrl)}"${state.selected ? ' data-selected="true"' : ""}` +
      ` class="group acta-listrow flex items-center gap-2.5 px-3.5 py-2 text-[13px]${archived ? " opacity-70" : ""}">`,
  );
  parts.push(
    `<span class="relative shrink-0 grid place-items-center w-3.5 h-3.5">` +
      `<span class="acta-rowsel-dot w-[7px] h-[7px] rounded-full acta-filter-dot ${esc((cfg.statusDotClasses || {})[t.status] || "")}"` +
      ` title="${esc(s.filterStatus)}: ${esc(statusLabel)}" data-filter-name="status" data-filter-value="${esc(t.status)}"></span>` +
      `<input type="checkbox" class="acta-checkbox acta-rowsel-check absolute inset-0 m-auto" aria-label="${esc(s.selectTask)}"></span>`,
  );

  let slugCell = `<span class="font-mono text-[11px] text-placeholder-foreground shrink-0 inline-flex items-center gap-1">${esc(slug)}`;
  if (archived) slugCell += `<span class="text-placeholder-foreground" title="${esc(s.archived)}">${icon(sprite, "archive", "w-3 h-3")}</span>`;
  if (t.flags & FLAG_RECURRING) {
    slugCell += `<span class="text-placeholder-foreground" title="${esc(s.recurring)}">${icon(sprite, "repeat", "w-3 h-3")}</span>`;
  }
  if (t.priority) {
    slugCell +=
      `<span class="acta-filter-chip ${esc((cfg.priorityClasses || {})[t.priority] || "")}"` +
      ` title="${esc(s.filterPriority)}: ${esc((cfg.priorityLabels || {})[t.priority] || "")}" data-filter-name="priority" data-filter-value="${t.priority}">` +
      `${icon(sprite, PRIORITY_ICONS[t.priority], "w-3 h-3")}</span>`;
  }
  parts.push(slugCell + `</span>`);

  parts.push(
    `<span class="flex items-center gap-1.5 flex-1 min-w-0">${linkBadges(t, cfg)}` +
      `<span data-opt="title" class="truncate min-w-0 ${closed ? "line-through text-placeholder-foreground" : "text-foreground"}">${esc(t.title)}</span></span>`,
  );

  parts.push(`<div class="flex items-center gap-2 shrink-0 text-xs">`);
  const next = (cfg.nextStatus || {})[t.status];
  if (next && (t.status === "planned" || t.status === "ready" || state.axis === "status")) {
    const nextLabel = (cfg.statusLabels || {})[next] || next;
    parts.push(
      `<span data-promote-status="${esc(next)}" data-promote-prefix="${esc(project[1])}" data-promote-number="${t.number}" data-promote-task="${t.id}"` +
        ` class="hidden md:inline-flex opacity-0 group-hover:opacity-100 cursor-pointer items-center gap-1 px-1.5 py-0.5 rounded-md border border-border text-[11px] text-subtle-foreground hover:bg-muted hover:text-foreground transition"` +
        ` title="${esc(String(s.promoteTo || "").replace("%(label)s", nextLabel))}">${icon(sprite, "arrow-right", "w-3 h-3")}${esc(nextLabel)}</span>`,
    );
  }
  if (t.size) {
    parts.push(
      `<span class="hidden md:inline-flex text-subtle-foreground font-mono items-center gap-1 acta-filter-chip hover:ring-zinc-500/40"` +
        ` title="${esc(s.filterSize)}: ${t.size}" data-filter-name="size" data-filter-value="${t.size}">${icon(sprite, "gauge", "w-3 h-3")}${t.size}` +
        (t.flags & FLAG_SIZE_AGENT
          ? `<span class="text-placeholder-foreground" title="${esc(s.agentSize)}">${icon(sprite, "sparkles", "w-3 h-3")}</span>`
          : "") +
        `</span>`,
    );
  }
  parts.push(planChip(t, lookups, cfg));
  const cycle = t.cycle ? lookups.cycles[t.cycle] : null;
  if (cycle) {
    parts.push(
      `<span class="hidden md:inline-flex text-placeholder-foreground items-center gap-0.5 acta-filter-chip hover:ring-zinc-500/40"` +
        ` title="${esc(s.cycle)}: ${esc(cycle[1])}" data-filter-name="cycle" data-filter-value="${t.cycle}">` +
        `${icon(sprite, "iteration-cw", "w-3 h-3")}<span class="font-mono">${esc(cycle[0])}</span></span>`,
    );
  }
  const labels = t.labels.map((id) => [id, lookups.labels[id]]).filter((pair) => pair[1]);
  if (labels.length) {
    let dots = `<div class="md:hidden inline-flex items-center gap-0.5 shrink-0">`;
    let pills = `<div class="group/labels hidden md:flex items-center max-w-[240px] min-w-0 pl-1.5 pr-2 overflow-hidden">`;
    labels.slice(0, 3).forEach(([id, l]) => {
      dots += `<span class="w-2 h-2 rounded-full" style="background-color: ${esc(l[1])};" title="${esc(l[0])}"></span>`;
      pills +=
        `<span class="acta-label-pill -ml-2 first:ml-0 cursor-pointer group-hover/labels:ml-1 group-hover/labels:first:ml-0 transition-[margin] duration-200 hover:ring-1 hover:ring-offset-1 hover:ring-offset-card"` +
        ` style="--label-color: ${esc(l[1])};" data-filter-name="label" data-filter-value="${id}">` +
        `<span class="acta-label-pill-dot" style="background-color: ${esc(l[1])};"></span><span class="truncate max-w-[88px]">${esc(l[0])}</span></span>`;
    });
    if (labels.length > 3) {
      dots += `<span class="font-mono text-[10px] text-placeholder-foreground ml-0.5">+${labels.length - 3}</span>`;
      pills += `<span class="font-mono text-[10px] text-placeholder-foreground ml-1">+${labels.length - 3}</span>`;
    }
    parts.push(dots + `</div>` + pills + `</div>`);
  }
  parts.push(
    `<span class="hidden md:inline text-placeholder-foreground truncate max-w-[140px] cursor-pointer hover:text-foreground hover:underline transition"` +
      ` title="${esc(s.filterProject)}: ${esc(project[2])} / ${esc(project[0])}" data-filter-name="project" data-filter-value="${t.project}">${esc(project[0])}</span>`,
  );
  if (t.due) {
    const today = lookups.today;
    let tone = "text-placeholder-foreground";
    if (today && t.due < today && t.status !== "done") tone = "text-rose-400";
    else if (today && t.due === today && t.status !== "done") tone = "text-amber-400";
    parts.push(
      `<span data-opt="due" class="font-mono text-[11px] tabular-nums md:w-16 md:text-right ${tone}">${esc(shortDate(t.due, lookups.months || []))}</span>`,
    );
  }
  parts.push(listAvatar(t, lookups, cfg));
  parts.push(`</div></a></li>`);
  return parts.join("");
}
