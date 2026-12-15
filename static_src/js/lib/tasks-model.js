/**
 * Client-side model of the task table (ADR 0039).
 *
 * The server sends the table as a compact, columnar JSON payload
 * (``apps/web/task_rows.py``). This module turns it into records, keeps
 * them sorted and filtered, and renders a single row to HTML. Nothing
 * here touches the live DOM: the window that decides which rows exist is
 * in ``static_src/js/task_table.js``.
 *
 * A record carries the same ``dataset`` keys a server-rendered row
 * carried as ``data-*`` attributes, so the page's existing matcher
 * (``rowMatches``) and comparator (``compareRows``) in acta.js run on
 * records unchanged — one filter and one sort implementation for the DOM
 * surfaces and the model alike.
 *
 * Test coverage: static_src/js/lib/__tests__/tasks-model.test.js.
 */

/** Payload shape this client understands (``PAYLOAD_VERSION`` on the server). */
export const PAYLOAD_VERSION = 1;

export const FLAG_ARCHIVED = 1;
export const FLAG_RECURRING = 2;
export const FLAG_BLOCKED = 4;
export const FLAG_BLOCKING = 8;
export const FLAG_SIZE_AGENT = 16;

/** Workflow rank used by the status sort, as ``status_sort_rank`` on the server. */
const STATUS_SORT_RANK = {
  planned: "0",
  ready: "1",
  "to-do": "2",
  "in-progress": "3",
  "in-review": "4",
  done: "5",
};

/**
 * Escape text for use inside HTML text or a double-quoted attribute.
 *
 * @param {*} value Anything; ``null`` and ``undefined`` become "".
 * @returns {string} The escaped string.
 */
export function esc(value) {
  if (value === null || value === undefined) return "";
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/**
 * Merge the lookup tables of a payload into ``into``.
 *
 * @param {object} into Lookups kept by the model; changed in place.
 * @param {object} payload A decoded payload.
 * @returns {object} ``into``.
 */
export function mergeLookups(into, payload) {
  ["users", "projects", "labels", "epics", "milestones", "cycles", "since"].forEach((key) => {
    into[key] = Object.assign(into[key] || {}, payload[key] || {});
  });
  ["today", "months", "avatar_url", "placeholder"].forEach((key) => {
    if (payload[key] !== undefined) into[key] = payload[key];
  });
  return into;
}

/**
 * Build the ``dataset`` a server-rendered row used to carry.
 *
 * @param {object} t Named task fields (see ``rowToTask``).
 * @param {object} lookups The model's lookup tables.
 * @returns {Object<string, string>} Filter and sort keys, all strings.
 */
export function datasetFor(t, lookups) {
  const project = lookups.projects[t.project] || [];
  const user = t.assignee ? lookups.users[t.assignee] : null;
  const epic = t.epic ? lookups.epics[t.epic] : null;
  const milestone = t.milestone ? lookups.milestones[t.milestone] : null;
  const ds = {
    taskId: String(t.id),
    taskTitle: t.title,
    status: t.status || "",
    priority: String(t.priority || 0),
    size: t.size ? String(t.size) : "",
    assigneeId: t.assignee ? String(t.assignee) : "",
    projectId: String(t.project),
    labelIds: t.labels.join(" "),
    archived: t.flags & FLAG_ARCHIVED ? "1" : "0",
    completedAt: t.completed || "",
    createdAt: t.created || "",
    updatedAt: t.updatedDay || "",
    dueAt: t.due || "",
    searchHaystack: ((t.title || "") + " " + (t.text || "")).toLowerCase(),
    sortId: `${project[1] || ""}-${String(t.number).padStart(10, "0")}`,
    sortStatus: STATUS_SORT_RANK[t.status] || "99",
    sortPriority: t.priority ? String(t.priority) : "99",
    sortSize: t.size ? String(t.size) : "",
    sortAssignee: user ? String(user[0]).toLowerCase() : "",
    sortProject: String(project[0] || "").toLowerCase(),
    sortEpic: epic ? String(epic[0]).toLowerCase() : "",
    sortMilestone: milestone ? String(milestone[0]).toLowerCase() : "",
    sortDue: t.due || "",
    sortUpdated: String(t.updated),
  };
  if (t.milestone) ds.milestoneId = String(t.milestone);
  return ds;
}

/**
 * The local ``YYYY-MM-DD`` of an epoch-seconds timestamp.
 *
 * @param {number} epoch Seconds since the epoch.
 * @returns {string} The date, or "" for 0.
 */
function epochDay(epoch) {
  if (!epoch) return "";
  const d = new Date(epoch * 1000);
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${mm}-${dd}`;
}

/**
 * Turn one columnar row into named fields.
 *
 * @param {Array} row One entry of ``payload.rows``.
 * @param {Object<string, number>} index Column name to position.
 * @returns {object} Named task fields.
 */
export function rowToTask(row, index) {
  const get = (name) => row[index[name]];
  const updated = get("updated") || 0;
  return {
    id: get("id"),
    number: get("number"),
    title: get("title") || "",
    status: get("status") || "",
    priority: get("priority") || 0,
    size: get("size") || null,
    assignee: get("assignee") || null,
    project: get("project"),
    epic: get("epic") || null,
    milestone: get("milestone") || null,
    cycle: get("cycle") || null,
    labels: get("labels") || [],
    due: get("due") || "",
    updated,
    updatedDay: epochDay(updated),
    created: get("created") || "",
    completed: get("completed") || "",
    flags: get("flags") || 0,
    text: get("text") || "",
  };
}

/**
 * Decode a payload into records, in the order the server sent them.
 *
 * Each record is ``{id, task, dataset, version, closest}``. ``closest``
 * answers like ``Element.closest`` on the table body, so a matcher that
 * asks where the row sits gets the table's answer.
 *
 * @param {object} payload Parsed JSON from ``?panel=rows``.
 * @param {object} lookups The model's lookup tables; merged in place.
 * @param {Element|null} scope The table body records stand in for.
 * @returns {object[]} Records.
 * @throws {Error} When the payload has a shape this client does not know.
 */
export function decodePayload(payload, lookups, scope) {
  if (!payload || payload.v !== PAYLOAD_VERSION) {
    throw new Error("Unsupported task rows payload");
  }
  mergeLookups(lookups, payload);
  const index = {};
  payload.cols.forEach((name, i) => {
    index[name] = i;
  });
  const closest = (selector) => (scope ? scope.closest(selector) : null);
  return payload.rows.map((row) => {
    const task = rowToTask(row, index);
    return {
      id: task.id,
      task,
      dataset: datasetFor(task, lookups),
      version: 0,
      closest,
    };
  });
}

/**
 * Stable sort of records by ``clauses`` with an injected comparator.
 *
 * @param {object[]} records Records to sort; not changed.
 * @param {{key: string, dir: string}[]} clauses Sort keys, most significant first.
 * @param {function(object, object, string, string): number} compare
 *   The page's row comparator (``compareRows``).
 * @returns {object[]} A new, sorted array.
 */
export function sortRecords(records, clauses, compare) {
  const indexed = records.map((rec, i) => [rec, i]);
  indexed.sort((a, b) => {
    for (const { key, dir } of clauses) {
      const c = compare(a[0], b[0], key, dir);
      if (c !== 0) return c;
    }
    return a[1] - b[1];
  });
  return indexed.map((pair) => pair[0]);
}

/**
 * Print a ``YYYY-MM-DD`` date the way Django prints ``M j``.
 *
 * @param {string} iso An ISO date, or "".
 * @param {string[]} months Short month names, January first.
 * @returns {string} ``Dec 15``, or "" for no date.
 */
export function shortDate(iso, months) {
  if (!iso) return "";
  const [, m, d] = iso.split("-");
  return `${months[Number(m) - 1]} ${Number(d)}`;
}

/**
 * A sprite-backed Lucide icon, as the ``{% lucide %}`` tag prints it.
 *
 * @param {string} sprite URL of the sprite.
 * @param {string} name Icon slug.
 * @param {string} cls Classes for the ``<svg>``.
 * @returns {string} SVG markup.
 */
export function icon(sprite, name, cls) {
  return `<svg class="${esc(cls)}" viewBox="0 0 24 24" aria-hidden="true"><use href="${esc(sprite)}#lu-${esc(name)}"/></svg>`;
}

export const PRIORITY_ICONS = { 1: "chevrons-up", 2: "chevron-up", 3: "minus", 4: "chevron-down" };

/**
 * Render one table row, the twin of ``templates/web/projects/_table_row.html``.
 *
 * Keep the two in step: the server template still renders rows for
 * surfaces that have not moved to the model.
 *
 * @param {object} rec A record from ``decodePayload``.
 * @param {object} lookups The model's lookup tables.
 * @param {object} cfg Table config (``task_table_config`` on the server).
 * @param {object} state ``{selected: boolean, rowIndex: number}``.
 * @returns {string} One ``<tr>`` of HTML.
 */
export function renderRow(rec, lookups, cfg, state) {
  const t = rec.task;
  const s = cfg.strings;
  const sprite = cfg.sprite;
  const ph = lookups.placeholder;
  const project = lookups.projects[t.project] || ["", "", "", "folder", "", "#", "#"];
  const slug = `${project[1]}-${t.number}`;
  const url = project[5].replace(ph, String(t.number));
  const menuUrl = project[6].replace(ph, String(t.number));
  const archived = !!(t.flags & FLAG_ARCHIVED);
  const priorityLabel = cfg.priorityLabels[t.priority] || s.noPriority;
  const statusLabel = cfg.statusLabels[t.status] || t.status;
  const closed = t.status === "done" || t.status === "cancelled";
  const today = lookups.today;
  const parts = [];

  parts.push(
    `<tr class="acta-row group${archived ? " opacity-70" : ""}" data-task-id="${t.id}" data-task-slug="${esc(slug)}"` +
      ` data-task-title="${esc(t.title)}" data-context-menu-url="${esc(menuUrl)}" data-vrow` +
      ` aria-rowindex="${state.rowIndex}"${state.selected ? ' data-selected="true"' : ""}>`,
  );
  parts.push(
    `<td class="px-2 py-2 text-center"><input type="checkbox" class="acta-checkbox acta-row-check"${state.selected ? " checked" : ""}></td>`,
  );

  let idCell =
    `<td class="px-2 py-2 font-mono text-xs whitespace-nowrap text-placeholder-foreground"><span class="inline-flex items-center gap-1">` +
    `<span class="acta-filter-chip ${esc(cfg.priorityClasses[t.priority] || cfg.priorityClasses[0])}"` +
    ` title="${esc(s.filterPriority)}: ${esc(priorityLabel)}" data-filter-name="priority" data-filter-value="${t.priority || 0}">` +
    icon(sprite, PRIORITY_ICONS[t.priority] || "circle-dashed", "w-3.5 h-3.5") +
    `</span><a href="${esc(url)}" data-task-modal class="hover:text-foreground transition">${esc(slug)}</a>`;
  if (archived) {
    idCell += `<span class="text-placeholder-foreground inline-flex" title="${esc(s.archived)}">${icon(sprite, "archive", "w-3 h-3")}</span>`;
  }
  if (t.flags & FLAG_RECURRING) {
    idCell += `<span class="text-placeholder-foreground inline-flex" title="${esc(s.recurring)}">${icon(sprite, "repeat", "w-3 h-3")}</span>`;
  }
  parts.push(idCell + "</span></td>");

  let title = `<td class="px-3 py-2 max-w-md"><span class="flex items-center gap-1.5 min-w-0">`;
  if (t.flags & FLAG_BLOCKED) {
    title += `<span title="${esc(s.blocked)}" class="inline-flex items-center text-rose-400 shrink-0">${icon(sprite, "lock", "w-3 h-3")}</span>`;
  }
  if (t.flags & FLAG_BLOCKING) {
    title += `<span title="${esc(s.blocking)}" class="inline-flex items-center text-amber-400 shrink-0">${icon(sprite, "git-branch", "w-3 h-3")}</span>`;
  }
  title +=
    `<a href="${esc(url)}" data-task-modal data-opt="title" class="block hover:text-brand-400 truncate min-w-0 ` +
    `${closed ? "line-through text-placeholder-foreground" : "text-foreground"}" title="${esc(t.title)}">${esc(t.title)}</a>`;
  const cycle = t.cycle ? lookups.cycles[t.cycle] : null;
  if (cycle) {
    title +=
      `<span class="shrink-0 inline-flex items-center gap-0.5 text-[10px] text-placeholder-foreground cursor-pointer transition hover:text-foreground"` +
      ` title="${esc(s.cycle)}: ${esc(cycle[1])}" data-filter-name="cycle" data-filter-value="${t.cycle}">` +
      `${icon(sprite, "iteration-cw", "w-3 h-3")}${esc(cycle[0])}</span>`;
  }
  parts.push(title + "</span></td>");

  parts.push(
    `<td class="px-3 py-2 whitespace-nowrap"><span class="text-[10px] uppercase tracking-wider px-1.5 py-0.5 acta-filter-chip ${esc(cfg.statusClasses[t.status] || "")}"` +
      ` title="${esc(s.filterStatus)}: ${esc(statusLabel)}" data-filter-name="status" data-filter-value="${esc(t.status)}">${esc(statusLabel)}</span></td>`,
  );

  parts.push(
    `<td class="px-3 py-2 text-xs text-subtle-foreground whitespace-nowrap">` +
      (t.size
        ? `<span class="inline-flex items-center gap-1 acta-filter-chip hover:ring-zinc-500/40" title="${esc(s.filterSize)}: ${t.size}"` +
          ` data-filter-name="size" data-filter-value="${t.size}">${icon(sprite, "gauge", "w-3 h-3")}${t.size}</span>`
        : "—") +
      `</td>`,
  );

  if (cfg.showLabels) {
    const labels = t.labels.map((id) => lookups.labels[id]).filter(Boolean);
    let cell = `<td data-col="labels" class="px-3 py-2">`;
    if (labels.length) {
      const payload = JSON.stringify(labels.map((l) => ({ n: l[0], c: l[1] })));
      cell +=
        `<div data-labels-cluster data-labels="${esc(payload)}" aria-label="${esc(labels.map((l) => l[0]).join(", "))}"` +
        ` class="inline-flex items-center gap-1.5 whitespace-nowrap">`;
      t.labels.slice(0, 3).forEach((id) => {
        const l = lookups.labels[id];
        if (!l) return;
        cell +=
          `<span class="block w-2.5 h-2.5 rounded-full shrink-0 acta-filter-dot" style="background-color: ${esc(l[1])};"` +
          ` data-filter-name="label" data-filter-value="${id}"></span>`;
      });
      if (labels.length > 3) {
        cell += `<span class="text-placeholder-foreground text-[10px] leading-none shrink-0 font-mono">+${labels.length - 3}</span>`;
      }
      cell += `</div>`;
    } else {
      cell += `<span class="text-placeholder-foreground">—</span>`;
    }
    parts.push(cell + `</td>`);
  }

  const user = t.assignee ? lookups.users[t.assignee] : null;
  if (user) {
    const name = user[0];
    const token = String(t.assignee) === String(cfg.meId) ? "me" : String(t.assignee);
    const ring =
      "w-5 h-5 shrink-0 transition group-hover/asg:ring-2 group-hover/asg:ring-offset-1 group-hover/asg:ring-offset-card group-hover/asg:ring-brand-400/40";
    const avatar = user[1]
      ? `<img src="${esc(lookups.avatar_url.replace(ph, String(t.assignee)))}?v=${esc(user[1])}&amp;size=64" alt="${esc(name)}" class="${ring} rounded-full object-cover">`
      : `<span class="${ring} text-[10px] rounded-full text-white grid place-items-center font-medium" style="background-color: ${esc(user[2])};">${esc(String(name).slice(0, 1).toUpperCase())}</span>`;
    parts.push(
      `<td class="px-3 py-2 text-xs overflow-hidden"><span class="flex items-center gap-1.5 min-w-0 cursor-pointer group/asg"` +
        ` title="${esc(s.filterAssignee)}: ${esc(name)}" data-filter-name="assignee" data-filter-value="${token}">` +
        `${avatar}<span class="text-muted-foreground truncate group-hover/asg:text-foreground group-hover/asg:underline">${esc(name)}</span></span></td>`,
    );
  } else {
    parts.push(
      `<td class="px-3 py-2 text-xs overflow-hidden"><span class="text-placeholder-foreground cursor-pointer hover:text-foreground hover:underline transition"` +
        ` title="${esc(s.filterAssignee)}: ${esc(s.unassigned)}" data-filter-name="assignee" data-filter-value="unassigned">${esc(s.unassigned)}</span></td>`,
    );
  }

  if (cfg.showProject) {
    parts.push(
      `<td data-col="project" class="px-3 py-2 text-xs text-muted-foreground overflow-hidden">` +
        `<div class="flex items-center gap-1.5 min-w-0 cursor-pointer hover:text-foreground transition group/proj"` +
        ` title="${esc(s.filterProject)}: ${esc(project[2])} / ${esc(project[0])}" data-filter-name="project" data-filter-value="${t.project}">` +
        `<span class="shrink-0 ${esc(project[4])}">${icon(sprite, project[3] || "folder", "w-3.5 h-3.5")}</span>` +
        `<span class="truncate group-hover/proj:underline">${esc(project[0])}</span></div></td>`,
    );
  }

  if (cfg.showEpic) {
    const epic = t.epic ? lookups.epics[t.epic] : null;
    parts.push(
      `<td data-col="epic" class="px-3 py-2 text-xs text-subtle-foreground overflow-hidden">` +
        (epic
          ? `<a href="${esc(epic[1])}" class="flex items-center gap-1.5 min-w-0 hover:text-foreground transition">` +
            `${icon(sprite, "square-kanban", "w-3 h-3 shrink-0 text-placeholder-foreground")}<span class="truncate">${esc(epic[0])}</span></a>`
          : `<span class="text-placeholder-foreground">—</span>`) +
        `</td>`,
    );
  }

  if (cfg.showMilestone) {
    const ms = t.milestone ? lookups.milestones[t.milestone] : null;
    parts.push(
      `<td data-col="milestone" class="px-3 py-2 text-xs text-subtle-foreground overflow-hidden">` +
        (ms
          ? `<a href="${esc(ms[1])}" class="flex items-center gap-1.5 min-w-0 hover:text-foreground transition">` +
            `${icon(sprite, "diamond", "w-3 h-3 shrink-0 text-placeholder-foreground")}<span class="truncate">${esc(ms[0])}</span></a>`
          : `<span class="text-placeholder-foreground">—</span>`) +
        `</td>`,
    );
  }

  let dueTone = "text-placeholder-foreground";
  if (today && t.due && t.status !== "done") {
    if (t.due < today) dueTone = "text-rose-400";
    else if (t.due === today) dueTone = "text-amber-400";
  }
  parts.push(
    `<td data-opt="due" class="px-3 py-2 text-xs tabular-nums whitespace-nowrap ${dueTone}">${t.due ? esc(shortDate(t.due, lookups.months)) : "—"}</td>`,
  );
  parts.push(
    `<td class="px-3 py-2 text-xs text-placeholder-foreground whitespace-nowrap">${esc(shortDate(t.updatedDay, lookups.months))}</td>`,
  );
  parts.push("</tr>");
  return parts.join("");
}
