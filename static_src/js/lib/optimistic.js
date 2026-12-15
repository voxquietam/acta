/**
 * Optimistic inline edits (plan stream S4).
 *
 * A status / priority / size / due date / assignee / label change shows on
 * screen the moment it is picked; the POST runs in the background. On a
 * rejection (4xx / 5xx, network drop) every node the edit touched goes back
 * to what it was, and the caller shows a toast. On success nothing more is
 * done here: the server's answer stays the source of truth — the cell is
 * swapped by HTMX and the rows by the self-event SSE replay
 * (``actaForceApplySelfEvent``), which overwrite whatever was guessed.
 *
 * Two kinds of surfaces are patched:
 *
 * - Task rows and cards (``[data-task-id][data-status]``: table row, list
 *   row, kanban card). Their markup is rebuilt from the page's
 *   ``#acta-optimistic-meta`` JSON (labels, class sets and icons rendered
 *   by the same template filters the rows use), so the palette never
 *   drifts from the server's.
 * - Picker triggers on the task page / modal
 *   (``[data-optimistic-trigger=<field>][data-optimistic-task=<id>]``).
 *   Each picker option ships a ``<template data-optimistic-preview>``
 *   rendered by the same include as the real trigger; the trigger takes
 *   that template's class and contents.
 *
 * Revert restores attributes and contents in place rather than swapping
 * in a clone, so node identity survives (the selection index, Alpine's
 * bindings on picker triggers). Attributes whose value did not change are
 * left untouched: re-setting ``@click`` would make Alpine bind it twice.
 *
 * Same sync caveat as static_src/js/lib/selection.js — the mirrored copy
 * lives in static/js/acta.js and must be edited by hand until acta becomes
 * a proper bundle.
 *
 * Test coverage: static_src/js/lib/__tests__/optimistic.test.js.
 */

/** Form input that carries the new value, per optimistic field. */
export const FIELD_INPUTS = {
  status: "status",
  priority: "priority",
  size: "size",
  due: "due_date",
  assignee: "assignee_id",
  labels: "label_id",
};

/** Attributes a revert must never roll back (owned by the selection store). */
const KEEP_ATTRS = new Set(["data-selected"]);

/**
 * Record what ``restoreNode`` needs to put a node back.
 *
 * @param {Element} node Node about to be patched.
 * @returns {Object} Snapshot of attributes, contents and position.
 */
export function snapshotNode(node) {
  return {
    node,
    parent: node.parentNode,
    next: node.nextSibling,
    html: node.innerHTML,
    attrs: Array.from(node.attributes, (a) => [a.name, a.value]),
  };
}

/**
 * Put a node back the way ``snapshotNode`` found it.
 *
 * @param {Object} snap Snapshot from ``snapshotNode``.
 */
export function restoreNode(snap) {
  const node = snap.node;
  const saved = new Map(snap.attrs);
  Array.from(node.attributes).forEach((a) => {
    if (!saved.has(a.name) && !KEEP_ATTRS.has(a.name)) node.removeAttribute(a.name);
  });
  saved.forEach((value, name) => {
    if (KEEP_ATTRS.has(name)) return;
    if (node.getAttribute(name) !== value) node.setAttribute(name, value);
  });
  if (node.innerHTML !== snap.html) node.innerHTML = snap.html;
  if (snap.parent && node.parentNode !== snap.parent) {
    const next = snap.next && snap.next.parentNode === snap.parent ? snap.next : null;
    snap.parent.insertBefore(node, next);
  }
}

/**
 * Track the newest edit per (task, field) so an old failure cannot undo a newer pick.
 *
 * Picking "In progress" and then "Done" before the first answer lands:
 * if the first POST fails, rolling back to the pre-"In progress" snapshot
 * would wipe the "Done" the person can see and whose own POST is still in
 * flight. Only the newest edit of a key may revert.
 *
 * @returns {{begin: Function, pending: Function}} The ledger.
 */
export function createLedger() {
  const latest = new Map();
  let seq = 0;
  return {
    /**
     * Snapshot ``nodes``, run ``apply`` and return the edit handle.
     *
     * @param {string} key ``<taskId>:<field>``.
     * @param {Element[]} nodes Nodes ``apply`` may change.
     * @param {Function} apply Patches the DOM.
     * @returns {{revert: Function, settle: Function, isLatest: Function}} Handle.
     */
    begin(key, nodes, apply) {
      const id = ++seq;
      const snaps = nodes.filter(Boolean).map(snapshotNode);
      latest.set(key, id);
      try {
        apply();
      } catch (err) {
        snaps.forEach(restoreNode);
        latest.delete(key);
        throw err;
      }
      return {
        isLatest: () => latest.get(key) === id,
        revert() {
          if (latest.get(key) !== id) return false;
          latest.delete(key);
          snaps.forEach(restoreNode);
          return true;
        },
        settle() {
          if (latest.get(key) === id) latest.delete(key);
        },
      };
    },
    /**
     * Whether an edit of ``key`` is still waiting for its answer.
     *
     * @param {string} key ``<taskId>:<field>``.
     * @returns {boolean} True while in flight.
     */
    pending: (key) => latest.has(key),
  };
}

/**
 * Replace every token of ``allTokens`` on ``el`` with ``tokens``.
 *
 * @param {Element} el Element to restyle.
 * @param {string[]} allTokens Every class any value of the field may use.
 * @param {string} tokens Class string of the new value.
 */
export function swapClasses(el, allTokens, tokens) {
  allTokens.forEach((t) => el.classList.remove(t));
  (tokens || "")
    .split(/\s+/)
    .filter(Boolean)
    .forEach((t) => el.classList.add(t));
}

/**
 * Collect the class tokens of one key over every value of a meta table.
 *
 * @param {Object} table ``meta.status`` or ``meta.priority``.
 * @param {string} prop Property holding the class string.
 * @param {string[]} [extra] Tokens a template uses outside the meta.
 * @returns {string[]} Unique tokens.
 */
export function tokensOf(table, prop, extra = []) {
  const out = new Set(extra);
  Object.values(table || {}).forEach((entry) =>
    (entry[prop] || "")
      .split(/\s+/)
      .filter(Boolean)
      .forEach((t) => out.add(t)),
  );
  return [...out];
}

/**
 * Parse an SVG string into an element that keeps ``like``'s classes.
 *
 * @param {string} svg Markup of the icon.
 * @param {Element|null} like Icon being replaced, for its size classes.
 * @returns {Element|null} The new icon.
 */
function iconLike(svg, like) {
  if (!svg) return null;
  const tpl = document.createElement("template");
  tpl.innerHTML = svg.trim();
  const el = tpl.content.firstElementChild;
  if (el && like && like.getAttribute("class")) el.setAttribute("class", like.getAttribute("class"));
  return el;
}

/**
 * Elements of a task surface that show one field.
 *
 * @param {Element} row Table row, list row or kanban card.
 * @param {string} field Field name.
 * @returns {Element[]} Matching elements.
 */
function fieldEls(row, field) {
  return Array.from(row.querySelectorAll(`[data-filter-name="${field}"], [data-opt="${field}"]`));
}

/**
 * Format an ISO date the way the rows print it (``M j``, plus the year when asked).
 *
 * @param {string} iso ``YYYY-MM-DD``.
 * @param {string} [lang] Document language.
 * @param {boolean} [withYear] Append the year (``M j, Y``).
 * @returns {string} Human date.
 */
export function formatDue(iso, lang = "en", withYear = false) {
  const [y, m, d] = iso.split("-").map(Number);
  const date = new Date(y, m - 1, d);
  const opts = withYear ? { month: "short", day: "numeric", year: "numeric" } : { month: "short", day: "numeric" };
  try {
    return new Intl.DateTimeFormat(lang || "en", opts).format(date);
  } catch (_) {
    return iso;
  }
}

/**
 * Return today's local date as ``YYYY-MM-DD``.
 *
 * @param {Date} [now] Clock override for tests.
 * @returns {string} Today.
 */
export function todayIso(now = new Date()) {
  const p = (n) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${p(now.getMonth() + 1)}-${p(now.getDate())}`;
}

/**
 * Restyle a task surface for a new status.
 *
 * @param {Element} row Task surface.
 * @param {string} status New status key.
 * @param {Object} meta Page meta.
 */
export function patchRowStatus(row, status, meta) {
  const entry = meta.status[status];
  if (!entry) return;
  row.setAttribute("data-status", status);
  if (row.hasAttribute("data-sort-status")) row.setAttribute("data-sort-status", entry.rank);
  const badgeTokens = tokensOf(meta.status, "badge");
  const dotTokens = tokensOf(meta.status, "dot");
  fieldEls(row, "status").forEach((el) => {
    el.setAttribute("data-filter-value", status);
    if (el.textContent.trim()) {
      swapClasses(el, badgeTokens, entry.badge);
      el.textContent = entry.label;
    } else {
      swapClasses(el, dotTokens, entry.dot);
    }
    const title = el.getAttribute("title");
    if (title && title.includes(":")) el.setAttribute("title", `${title.split(":")[0]}: ${entry.label}`);
  });
  const muted = status === "done" || status === "cancelled";
  row.querySelectorAll('[data-opt="title"], [data-kanban-card-title]').forEach((t) => {
    t.classList.toggle("line-through", muted);
    t.classList.toggle("text-placeholder-foreground", muted);
    t.classList.toggle("text-foreground", !muted);
  });
  if (row.hasAttribute("data-kanban-card")) {
    row.classList.toggle("opacity-90", status === "done" && !row.classList.contains("opacity-70"));
    moveCard(row, status);
  }
}

/**
 * Move a kanban card into the column of ``status`` in the same board or lane.
 *
 * @param {Element} card Kanban card.
 * @param {string} status Target column key.
 */
export function moveCard(card, status) {
  const column = card.closest(".kanban-column");
  if (!column || column.getAttribute("data-status") === status) return;
  let scope = column.parentElement;
  while (scope) {
    const target = scope.querySelector(`.kanban-column[data-status="${status}"]`);
    if (target) {
      const placeholder = target.querySelector(".empty-placeholder");
      target.insertBefore(card, placeholder ? placeholder.nextSibling : target.firstChild);
      return;
    }
    scope = scope.parentElement;
  }
}

/**
 * Restyle a task surface for a new priority.
 *
 * @param {Element} row Task surface.
 * @param {string|number} priority New priority, ``0`` for none.
 * @param {Object} meta Page meta.
 */
export function patchRowPriority(row, priority, meta) {
  const key = String(priority);
  const entry = meta.priority[key];
  if (!entry) return;
  row.setAttribute("data-priority", key);
  if (row.hasAttribute("data-sort-priority")) row.setAttribute("data-sort-priority", key === "0" ? "99" : key);
  const tokens = tokensOf(meta.priority, "text", ["text-placeholder-foreground"]);
  fieldEls(row, "priority").forEach((el) => {
    const inTable = !!el.closest("tr");
    el.setAttribute("data-filter-value", key);
    if (key === "0" && !inTable) {
      el.hidden = true;
      return;
    }
    el.hidden = false;
    swapClasses(el, tokens, entry.text);
    const old = el.querySelector("svg");
    const icon = iconLike(key === "0" ? meta.priority_none_icon : entry.icon, old);
    if (old && icon) old.replaceWith(icon);
    else if (icon) el.prepend(icon);
    const title = el.getAttribute("title");
    if (title) el.setAttribute("title", title.includes(":") ? `${title.split(":")[0]}: ${entry.label}` : entry.label);
  });
}

/**
 * Show a new size on a task surface.
 *
 * A row whose size chip is not rendered (no size yet) keeps showing
 * nothing until the SSE replay brings the server's row.
 *
 * @param {Element} row Task surface.
 * @param {string} size New size, ``""`` for none.
 */
export function patchRowSize(row, size) {
  row.setAttribute("data-size", size);
  if (row.hasAttribute("data-sort-size") || size) row.setAttribute("data-sort-size", size);
  fieldEls(row, "size").forEach((el) => {
    if (!size) {
      el.hidden = true;
      return;
    }
    el.hidden = false;
    el.setAttribute("data-filter-value", size);
    const icon = el.querySelector("svg");
    el.textContent = "";
    if (icon) el.appendChild(icon);
    el.appendChild(document.createTextNode(size));
  });
}

/**
 * Show a new due date on a task surface.
 *
 * @param {Element} row Task surface.
 * @param {string} iso New due date ``YYYY-MM-DD``, ``""`` for none.
 * @param {Object} [opts] ``today`` and ``lang`` overrides.
 */
export function patchRowDue(row, iso, opts = {}) {
  const today = opts.today || todayIso();
  const lang = opts.lang || (typeof document !== "undefined" && document.documentElement.lang) || "en";
  row.setAttribute("data-due-at", iso);
  if (iso) row.setAttribute("data-sort-due", iso);
  else row.removeAttribute("data-sort-due");
  const open = row.getAttribute("data-status") !== "done";
  row.querySelectorAll('[data-opt="due"]').forEach((el) => {
    el.classList.remove("text-rose-400", "text-amber-400", "text-placeholder-foreground");
    const isCell = el.tagName === "TD";
    if (!iso) {
      if (isCell) {
        el.textContent = "—";
        el.classList.add("text-placeholder-foreground");
      } else {
        el.hidden = true;
      }
      return;
    }
    el.hidden = false;
    if (open && iso < today) el.classList.add("text-rose-400");
    else if (open && iso === today) el.classList.add("text-amber-400");
    else el.classList.add("text-placeholder-foreground");
    const icon = el.querySelector("svg");
    el.textContent = "";
    if (icon) el.appendChild(icon);
    el.appendChild(document.createTextNode(formatDue(iso, lang)));
  });
}

/**
 * Record a new assignee on a task surface's filter attributes.
 *
 * The avatar markup differs per surface and is left to the SSE replay;
 * the filter attributes switch now so a client-side filter pass agrees.
 *
 * @param {Element} row Task surface.
 * @param {string} userId New assignee id, ``""`` to unassign.
 * @param {string|number} meId Current user id.
 */
export function patchRowAssignee(row, userId, meId) {
  row.setAttribute("data-assignee-id", userId);
  row.setAttribute("data-assignee-me", userId && String(userId) === String(meId) ? "1" : "0");
}

/**
 * Toggle one label in a task surface's ``data-label-ids``.
 *
 * @param {Element} row Task surface.
 * @param {string} labelId Label toggled.
 */
export function patchRowLabels(row, labelId) {
  const ids = (row.getAttribute("data-label-ids") || "").split(/\s+/).filter(Boolean);
  const at = ids.indexOf(String(labelId));
  if (at === -1) ids.push(String(labelId));
  else ids.splice(at, 1);
  row.setAttribute("data-label-ids", ids.join(" "));
}

/**
 * Give a picker trigger the look of its preview template.
 *
 * @param {Element} trigger The trigger button.
 * @param {HTMLTemplateElement} tpl ``template[data-optimistic-preview]``.
 */
export function applyPreview(trigger, tpl) {
  const src = tpl.content.firstElementChild;
  if (!src) return;
  if (src.hasAttribute("class")) trigger.setAttribute("class", src.getAttribute("class"));
  trigger.innerHTML = src.innerHTML;
}

/**
 * Show a new due date on the task page's deadline trigger.
 *
 * @param {Element} trigger The deadline button.
 * @param {string} iso New date ``YYYY-MM-DD``, ``""`` to clear.
 * @param {Object} meta Page meta (unused; the trigger carries its empty text).
 */
export function patchDueTrigger(trigger, iso, meta) {
  const lang = (typeof document !== "undefined" && document.documentElement.lang) || "en";
  trigger.classList.toggle("text-muted-foreground", !!iso);
  trigger.classList.toggle("text-placeholder-foreground", !iso);
  trigger.classList.toggle("italic", !iso);
  trigger.textContent = iso ? formatDue(iso, lang, true) : trigger.getAttribute("data-optimistic-empty") || "";
}

const LABEL_ON = ["text-foreground", "bg-brand-500/10", "hover:bg-brand-500/15"];
const LABEL_OFF = ["text-muted-foreground", "hover:bg-muted"];

/**
 * Flip a label picker row between attached and not, and add or drop its pill.
 *
 * The row carries ``data-label-name`` / ``data-label-color`` /
 * ``data-label-on``. The pill goes to the end of the last chip group of
 * ``#labels-trigger-inner``; the server's answer regroups it.
 *
 * @param {Element} option The row's submit button.
 * @param {Element|null} chips ``#labels-trigger-inner``.
 */
export function toggleLabelOption(option, chips) {
  const on = option.getAttribute("data-label-on") !== "1";
  option.setAttribute("data-label-on", on ? "1" : "0");
  (on ? LABEL_OFF : LABEL_ON).forEach((t) => option.classList.remove(t));
  (on ? LABEL_ON : LABEL_OFF).forEach((t) => option.classList.add(t));
  const mark = option.querySelector("[data-label-check]");
  if (on && !mark) {
    const span = document.createElement("span");
    span.setAttribute("data-label-check", "");
    span.className = "text-brand-400 shrink-0 font-medium";
    span.textContent = "✓";
    option.appendChild(span);
  } else if (!on && mark) {
    mark.remove();
  }
  if (!chips) return;
  const name = option.getAttribute("data-label-name") || "";
  const pills = Array.from(chips.querySelectorAll(".acta-label-pill"));
  if (!on) {
    pills.filter((p) => p.textContent.trim() === name).forEach((p) => p.remove());
    return;
  }
  const color = option.getAttribute("data-label-color") || "";
  const pill = document.createElement("span");
  pill.className = "acta-label-pill";
  pill.style.setProperty("--label-color", color);
  const dot = document.createElement("span");
  dot.className = "acta-label-pill-dot";
  dot.style.backgroundColor = color;
  const text = document.createElement("span");
  text.textContent = name;
  pill.append(dot, text);
  if (pills.length) {
    pills[pills.length - 1].parentElement.appendChild(pill);
  } else {
    const wrap = document.createElement("div");
    wrap.className = "flex flex-wrap gap-1";
    wrap.appendChild(pill);
    chips.replaceChildren(wrap);
  }
}

/**
 * Patch one surface for one field.
 *
 * @param {Element} row Task surface.
 * @param {string} field Field name.
 * @param {string} value New value (form value).
 * @param {Object} meta Page meta.
 */
export function patchRow(row, field, value, meta) {
  if (field === "status") patchRowStatus(row, value, meta);
  else if (field === "priority") patchRowPriority(row, value, meta);
  else if (field === "size") patchRowSize(row, value);
  else if (field === "due") patchRowDue(row, value);
  else if (field === "assignee") patchRowAssignee(row, value, meta.me);
  else if (field === "labels") patchRowLabels(row, value);
}

/**
 * Show an edit everywhere the task is on screen and return its handle.
 *
 * @param {Object} edit ``{field, taskId, value, root, meta, ledger}``;
 *   ``root`` defaults to ``document``.
 * @returns {Object|null} Ledger handle, or null when nothing showed the task.
 */
export function beginEdit({ field, taskId, value, root, meta, ledger, option }) {
  const doc = root || document;
  const rows = Array.from(doc.querySelectorAll(`[data-task-id="${taskId}"][data-status]`));
  const triggers = Array.from(
    doc.querySelectorAll(`[data-optimistic-trigger="${field}"][data-optimistic-task="${taskId}"]`),
  );
  const preview = doc.querySelector(
    `template[data-optimistic-preview="${field}"][data-optimistic-task="${taskId}"][data-optimistic-value="${String(value).replace(/["\\]/g, "\\$&")}"]`,
  );
  const shownTriggers = preview || field === "due" ? triggers : [];
  const labelOption = field === "labels" && option && option.hasAttribute("data-label-name") ? option : null;
  const chips = labelOption ? doc.querySelector("#labels-trigger-inner") : null;
  const nodes = [...rows, ...shownTriggers, labelOption, chips];
  if (!nodes.some(Boolean)) return null;
  // Labels toggle one id each, so two quick toggles of different labels
  // are separate edits rather than a newer value of the same one.
  const key = field === "labels" ? `${taskId}:labels:${value}` : `${taskId}:${field}`;
  return ledger.begin(key, nodes, () => {
    rows.forEach((row) => patchRow(row, field, value, meta));
    shownTriggers.forEach((t) => (preview ? applyPreview(t, preview) : patchDueTrigger(t, value, meta)));
    if (labelOption) toggleLabelOption(labelOption, chips);
  });
}

/**
 * Pull the human message out of a rejection body.
 *
 * @param {number} status HTTP status (0 for a network failure).
 * @param {string} body Response text.
 * @returns {string} Message for the toast.
 */
export function rejectionMessage(status, body) {
  if (!status) return "Network error — change not saved.";
  const text = (body || "").trim();
  if (text) {
    try {
      const data = JSON.parse(text);
      if (data && (data.detail || data.message)) return data.detail || data.message;
    } catch (_) {
      if (text.length < 200 && !text.startsWith("<")) return text;
    }
  }
  return `Change not saved (${status}).`;
}

/**
 * Settle or revert an edit when its XHR finishes.
 *
 * @param {Object} handle Ledger handle from ``beginEdit``.
 * @param {XMLHttpRequest} xhr The request carrying the edit.
 * @param {Function} [onReject] Called with ``(message, status, body)`` after a revert.
 */
export function watchXhr(handle, xhr, onReject) {
  let done = false;
  const finish = (ok) => {
    if (done) return;
    done = true;
    if (ok) {
      handle.settle();
      return;
    }
    const reverted = handle.revert();
    if (reverted && onReject) {
      const status = xhr.status || 0;
      onReject(rejectionMessage(status, xhr.responseText), status, xhr.responseText || "");
    }
  };
  xhr.addEventListener("load", () => finish(xhr.status >= 200 && xhr.status < 400));
  ["error", "abort", "timeout"].forEach((t) => xhr.addEventListener(t, () => finish(false)));
}
