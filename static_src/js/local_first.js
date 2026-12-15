/**
 * Local-first row source for the All Tasks table (S8, ADR 0042).
 *
 * PowerSync keeps every workspace the user belongs to in a SQLite database
 * inside the browser (ADR 0040). This module opens that database, keeps it
 * syncing, and builds the same columnar payload ``?panel=rows`` answers
 * with (``apps/web/task_rows.py``), so the virtual table of ADR 0039 renders
 * it unchanged. What it buys:
 *
 * - a second visit renders from the device before the network answers;
 * - a change by anyone, the viewer included, arrives as a row through the
 *   sync stream and is patched in without a request to Django.
 *
 * Writes do not go through here. Inline edits still post to Django, which
 * logs them (``request.user`` stays the actor, ADR 0011); the new row then
 * comes back through the stream.
 *
 * Loaded as an ES module only on the opted-in page (``?beta=1``); built by
 * esbuild into ``static/js/local_first.bundle.js``, with PowerSync's worker
 * and WebAssembly copied to ``static/local_first/worker/`` (``npm run
 * build:js:local``).
 */

import { PowerSyncDatabase, Schema, Table, column } from "@powersync/web";

const TABLES = {
  tasks_task: new Table(
    {
      project_id: column.integer,
      number: column.integer,
      kind: column.text,
      title: column.text,
      status: column.text,
      priority: column.integer,
      size: column.integer,
      due_date: column.text,
      assignee_id: column.integer,
      epic_id: column.integer,
      cycle_id: column.integer,
      milestone_id: column.integer,
      archived_at: column.text,
      created_at: column.text,
      updated_at: column.text,
      completed_at: column.text,
      recurrence_id: column.integer,
      search_text: column.text,
    },
    { indexes: { project: ["project_id"] } },
  ),
  tasks_task_labels: new Table({ task_id: column.integer, label_id: column.integer }, { indexes: { task: ["task_id"] } }),
  labels_label: new Table({
    workspace_id: column.integer,
    group_id: column.integer,
    name: column.text,
    color: column.text,
    position: column.integer,
  }),
  projects_project: new Table({
    workspace_id: column.integer,
    name: column.text,
    slug_prefix: column.text,
    icon: column.text,
    icon_color: column.text,
    archived: column.integer,
    lead_id: column.integer,
  }),
  workspaces_workspace: new Table({ name: column.text, slug: column.text }),
  workspaces_workspacemember: new Table({ workspace_id: column.integer, user_id: column.integer, role: column.text }),
  milestones_milestone: new Table({
    workspace_id: column.integer,
    name: column.text,
    target_date: column.text,
    closed_at: column.text,
  }),
  cycles_cycle: new Table({
    workspace_id: column.integer,
    number: column.integer,
    name: column.text,
    start_date: column.text,
    end_date: column.text,
    status: column.text,
  }),
  accounts_publicprofile: new Table({
    display_name: column.text,
    username: column.text,
    avatar_color: column.text,
    avatar_version: column.text,
    is_active: column.integer,
  }),
};

/** Tables a row only points into; a change there re-reads everything. */
const LOOKUP_TABLES = Object.keys(TABLES).filter((name) => name !== "tasks_task" && name !== "tasks_task_labels");
const ALL_OPERATIONS = { INSERT: "TRUE", UPDATE: "TRUE", DELETE: "TRUE" };
/** Most often the database is re-read after changes, in ms. */
const CHANGE_THROTTLE_MS = 30;

/** IndexedDB database holding the last payload per user and workspace. */
const SNAPSHOT_DB = "acta-local-first";
/** Wait this long after a change before rewriting the snapshot. */
const SNAPSHOT_DELAY_MS = 500;

const FLAG_ARCHIVED = 1;
const FLAG_RECURRING = 2;

let db = null;
let dbUser = null;
let disposeWatch = null;
let disposeTriggers = null;
/** Last payload row per task id, as JSON, to tell which rows changed. */
let lastRows = new Map();
let lastLookupsKey = "";
let lastPayload = null;
let lastPayloadWorkspace = null;
const tables = new Set();

export const stats = {
  openMs: 0,
  firstSyncMs: 0,
  lastBuildMs: 0,
  builds: 0,
  patches: 0,
  startedFromCache: false,
  fromSnapshot: false,
};

/**
 * The key of a user's snapshot of one workspace.
 *
 * @param {object} cfg Page config.
 * @returns {string} The key.
 */
function snapshotKey(cfg) {
  return `${cfg.userId}:${cfg.workspaceId}`;
}

let snapshotDb = null;

/**
 * Open the IndexedDB store that keeps snapshots.
 *
 * IndexedDB, not localStorage: a 30,000-task payload is ~6 MB, past
 * localStorage's quota, and one string read from IndexedDB stays in the
 * tens of milliseconds.
 *
 * @returns {Promise<IDBDatabase>} The database.
 */
function openSnapshots() {
  if (!snapshotDb) {
    snapshotDb = new Promise((resolve, reject) => {
      const req = indexedDB.open(SNAPSHOT_DB, 1);
      req.onupgradeneeded = () => req.result.createObjectStore("payloads");
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }
  return snapshotDb;
}

/**
 * Run one request against the snapshot store.
 *
 * @param {string} mode ``readonly`` or ``readwrite``.
 * @param {function(IDBObjectStore): IDBRequest} fn Builds the request.
 * @returns {Promise<*>} The request's result.
 */
async function snapshotRequest(mode, fn) {
  const store = (await openSnapshots()).transaction("payloads", mode).objectStore("payloads");
  return new Promise((resolve, reject) => {
    const req = fn(store);
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

/**
 * The last payload built for this user and workspace, if one is kept.
 *
 * Opening SQLite and reading a cold 3000-task table costs 300-500 ms on a
 * slow machine, 2.5 s at 30,000; parsing the same rows from one string
 * costs a few per cent of that. The snapshot paints the table at once, and
 * the first read of the database then patches whatever changed since
 * (``pushChanges``).
 *
 * @param {object} cfg Page config.
 * @returns {Promise<object|null>} The payload, or null.
 */
async function readSnapshot(cfg) {
  try {
    const raw = await snapshotRequest("readonly", (store) => store.get(snapshotKey(cfg)));
    if (!raw) return null;
    const payload = JSON.parse(raw);
    return payload && payload.v === cfg.payload.v ? { ...payload, today: cfg.payload.today, months: cfg.payload.months } : null;
  } catch (_) {
    return null;
  }
}

let snapshotTimer = null;
let pendingSnapshot = null;
/** Set while signing out, so no late change writes the snapshot back. */
let signingOut = false;

/**
 * Keep a payload as the snapshot, soon but off the critical path.
 *
 * @param {object} cfg Page config.
 * @param {object} payload A full payload.
 */
function writeSnapshot(cfg, payload) {
  if (signingOut) return;
  pendingSnapshot = () => {
    snapshotRequest("readwrite", (store) => store.put(JSON.stringify(payload), snapshotKey(cfg))).catch(() => {
      // Quota or private mode: the database alone still works.
    });
  };
  if (snapshotTimer) clearTimeout(snapshotTimer);
  snapshotTimer = setTimeout(flushSnapshot, SNAPSHOT_DELAY_MS);
}

/** Write the pending snapshot now (also on page hide, so a quick reload finds it). */
function flushSnapshot() {
  if (snapshotTimer) clearTimeout(snapshotTimer);
  snapshotTimer = null;
  const write = pendingSnapshot;
  pendingSnapshot = null;
  if (write) write();
}

window.addEventListener("pagehide", flushSnapshot);

/**
 * Forget every snapshot this browser keeps.
 *
 * @returns {Promise<void>}
 */
async function clearSnapshots() {
  try {
    await snapshotRequest("readwrite", (store) => store.clear());
  } catch (_) {
    // Nothing to clear.
  }
}

/**
 * Read the page's config (``apps/sync/local_first.py:client_config``).
 *
 * Read on every load: an HTMX swap may have replaced it with another
 * workspace's.
 *
 * @returns {object|null} The config, or null when the page has none.
 */
function readConfig() {
  const el = document.getElementById("local-first-config");
  return el ? JSON.parse(el.textContent) : null;
}

/**
 * Turn a Postgres timestamp as PowerSync sends it into epoch milliseconds.
 *
 * @param {string|null} value ``2026-12-15 10:00:00.123456Z`` or similar.
 * @returns {number} Milliseconds, or 0 when unset or unreadable.
 */
export function parseTimestamp(value) {
  if (!value) return 0;
  let iso = String(value).replace(" ", "T");
  iso = iso.replace(/(\.\d{3})\d+/, "$1").replace(/([+-]\d{2})$/, "$1:00");
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? 0 : ms;
}

/**
 * The viewer's local ``YYYY-MM-DD`` of a timestamp.
 *
 * @param {string|null} value A Postgres timestamp.
 * @returns {string} The local day, or "".
 */
export function localDay(value) {
  const ms = parseTimestamp(value);
  if (!ms) return "";
  const d = new Date(ms);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/**
 * Fill a URL template from ``client_config``.
 *
 * @param {string} template URL with placeholders.
 * @param {object} urls ``cfg.urls`` (placeholder names).
 * @param {object} values ``{workspace, prefix, number}``; missing keys stay as placeholders.
 * @returns {string} The URL.
 */
function fillUrl(template, urls, values, numberPlaceholder) {
  let out = template;
  if (values.workspace !== undefined) out = out.split(urls.workspace).join(values.workspace);
  if (values.prefix !== undefined) out = out.split(urls.prefix).join(values.prefix);
  if (values.number !== undefined) out = out.split(numberPlaceholder).join(String(values.number));
  return out;
}

/**
 * Open (once per signed-in user) the local database and start syncing.
 *
 * The file is named after the user, so a shared browser never shows one
 * person's rows to another who signs in after them.
 *
 * @param {object} cfg Page config.
 * @returns {PowerSyncDatabase} The database.
 */
function openDatabase(cfg) {
  if (db && dbUser === cfg.userId) return db;
  const started = performance.now();
  db = new PowerSyncDatabase({
    schema: new Schema(TABLES),
    // IndexedDB is the SDK default and reads a cold 3000-task table in
    // ~400 ms; OPFS with synchronous handles reads it in ~50 ms.
    database: { dbFilename: `acta-${cfg.userId}.sqlite`, worker: cfg.workerUrl, vfs: "auto" },
    sync: { worker: cfg.workerUrl },
  });
  dbUser = cfg.userId;
  db.init().then(() => {
    stats.openMs = performance.now() - started;
    stats.startedFromCache = !!db.currentStatus.hasSynced;
  });
  disposeWatch = db.onChange({ onChange: () => pushChanges() }, { tables: LOOKUP_TABLES, throttleMs: CHANGE_THROTTLE_MS });
  // Triggers only after the first complete sync: during it every one of
  // thousands of inserts would also write a diff row, and nothing is on
  // screen yet to patch.
  db.waitForFirstSync()
    .then(() => watchTasks(db))
    .catch(() => {});
  return db;
}

/**
 * Report which tasks the sync stream touched, row by row.
 *
 * Re-reading the whole workspace after every change costs ~70 ms at 3000
 * tasks and ~1 s at 33,000; SQLite triggers on the two task tables name
 * the rows instead, and only those are read back (``pushTaskIds``). Uses
 * the SDK's trigger manager, marked experimental in 2.x.
 *
 * @param {PowerSyncDatabase} database The open database.
 * @returns {Promise<void>}
 */
async function watchTasks(database) {
  const disposers = await Promise.all([
    database.triggers.trackTableDiff({
      source: "tasks_task",
      columns: [],
      when: ALL_OPERATIONS,
      useStorage: true,
      throttleMs: 0,
      onChange: async (ctx) => {
        const rows = await ctx.withDiff("SELECT DISTINCT id FROM DIFF");
        queueTaskIds(rows.map((r) => Number(r.id)));
      },
    }),
    database.triggers.trackTableDiff({
      source: "tasks_task_labels",
      columns: ["task_id"],
      when: ALL_OPERATIONS,
      useStorage: true,
      throttleMs: 0,
      onChange: async (ctx) => {
        const rows = await ctx.withDiff("SELECT DISTINCT json_extract(value, '$.task_id') AS task_id FROM DIFF");
        queueTaskIds(rows.map((r) => Number(r.task_id)));
      },
    }),
  ]);
  disposeTriggers = () => disposers.forEach((dispose) => dispose());
}

let queuedIds = new Set();
let queueTimer = null;

/**
 * Collect task ids from both triggers and read them back in one pass.
 *
 * @param {number[]} ids Task ids a sync batch changed.
 */
function queueTaskIds(ids) {
  ids.forEach((id) => id && queuedIds.add(id));
  if (queueTimer || !queuedIds.size) return;
  queueTimer = setTimeout(() => {
    queueTimer = null;
    const batch = [...queuedIds];
    queuedIds = new Set();
    pushTaskIds(batch);
  }, 0);
}

let connecting = null;

/**
 * Start the sync stream, once per database.
 *
 * Kept apart from opening: on a device that has synced before, the first
 * read runs before the stream connects, because the stream's first
 * checkpoint takes the database's only connection for a few hundred
 * milliseconds and the read would queue behind it.
 *
 * @param {object} cfg Page config.
 */
function startSync(cfg) {
  if (connecting) return;
  const started = performance.now();
  connecting = db.connect({
    async fetchCredentials() {
      const resp = await fetch(cfg.tokenUrl, { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!resp.ok) throw new Error(`sync token ${resp.status}`);
      const body = await resp.json();
      return { endpoint: body.endpoint, token: body.token };
    },
    async uploadData(database) {
      // Nothing writes to the local database; writes go to Django.
      const tx = await database.getNextCrudTransaction();
      if (tx) await tx.complete();
    },
  });
  db.waitForFirstSync().then(() => {
    stats.firstSyncMs = performance.now() - started;
    if (performance.mark) performance.mark("acta:local-first-synced");
  });
}

/**
 * Read the active workspace out of the local database into a rows payload.
 *
 * Same shape as ``build_payload`` on the server: rows in ``cols`` order and
 * the lookup tables they point into. Rows come out in the server's default
 * order; the table sorts them by the page's order.
 *
 * @param {object} cfg Page config.
 * @param {number[]} [ids] Read only these tasks (lookups stay whole).
 * @returns {Promise<object>} The payload.
 */
export async function buildPayload(cfg, ids) {
  const started = performance.now();
  const ws = cfg.workspaceId;
  const base = cfg.payload;
  const numberPh = base.placeholder;
  const only = ids ? JSON.stringify(ids.map(String)) : null;
  const taskFilter = only ? "AND id IN (SELECT value FROM json_each(?))" : "";
  const pairFilter = only ? "AND CAST(tl.task_id AS TEXT) IN (SELECT value FROM json_each(?))" : "";
  const withOnly = (params) => (only ? params.concat([only]) : params);
  const [wsRows, projects, taskJson, epics, pairJson, labels, people, milestones, cycles] = await Promise.all([
    db.getAll("SELECT id, name, slug FROM workspaces_workspace"),
    db.getAll("SELECT id, name, slug_prefix, icon, icon_color, workspace_id FROM projects_project WHERE workspace_id = ?", [ws]),
    // One JSON string instead of 3000 row objects: crossing from the
    // database worker is most of the cost of a read this size.
    db.get(
      `SELECT json_group_array(json_array(t.id, t.number, t.title, t.status, t.priority, t.size, t.assignee_id,
              t.project_id, t.epic_id, t.milestone_id, t.cycle_id, t.due_date, t.updated_at, t.created_at,
              t.completed_at, t.archived_at, t.recurrence_id, t.search_text)) AS rows
         FROM (SELECT * FROM tasks_task
                WHERE project_id IN (SELECT CAST(id AS INTEGER) FROM projects_project WHERE workspace_id = ?)
                  AND kind != 'epic' ${taskFilter}
                -- The server's default order. The table re-sorts by the
                -- page's order, whose "updated" key is whole seconds, so
                -- this settles ties the way the server does.
                ORDER BY updated_at DESC) t`,
      withOnly([ws]),
    ),
    db.getAll(
      `SELECT id, title, number, project_id FROM tasks_task
        WHERE kind = 'epic' AND project_id IN (SELECT CAST(id AS INTEGER) FROM projects_project WHERE workspace_id = ?)`,
      [ws],
    ),
    db.get(
      `SELECT json_group_array(json_array(task_id, label_id)) AS pairs FROM (
         SELECT tl.task_id, tl.label_id FROM tasks_task_labels tl
           JOIN labels_label l ON l.id = CAST(tl.label_id AS TEXT)
          WHERE l.workspace_id = ? ${pairFilter}
          ORDER BY l.position, l.name)`,
      withOnly([ws]),
    ),
    db.getAll("SELECT id, name, color FROM labels_label WHERE workspace_id = ?", [ws]),
    db.getAll("SELECT id, display_name, avatar_version, avatar_color FROM accounts_publicprofile"),
    db.getAll("SELECT id, name, workspace_id FROM milestones_milestone WHERE workspace_id = ?", [ws]),
    db.getAll("SELECT id, number, name FROM cycles_cycle WHERE workspace_id = ?", [ws]),
  ]);
  const wsById = new Map(wsRows.map((w) => [Number(w.id), w]));
  const projectLookup = {};
  const prefixById = new Map();
  projects.forEach((p) => {
    const w = wsById.get(Number(p.workspace_id)) || {};
    prefixById.set(Number(p.id), p.slug_prefix);
    projectLookup[p.id] = [
      p.name,
      p.slug_prefix,
      w.name || "",
      p.icon || "folder",
      cfg.iconClasses[p.icon_color || ""] || cfg.iconClasses[""],
      fillUrl(cfg.urls.task, cfg.urls, { workspace: w.slug, prefix: p.slug_prefix }, numberPh),
      fillUrl(cfg.urls.menu, cfg.urls, { prefix: p.slug_prefix }, numberPh),
    ];
  });
  const wsSlug = (wsById.get(Number(ws)) || {}).slug;
  const labelsOf = new Map();
  JSON.parse(pairJson.pairs).forEach(([taskId, labelId]) => {
    if (!labelsOf.has(taskId)) labelsOf.set(taskId, []);
    labelsOf.get(taskId).push(labelId);
  });
  const rows = JSON.parse(taskJson.rows).map((t) => {
    const id = Number(t[0]);
    const flags = (t[15] ? FLAG_ARCHIVED : 0) | (t[16] ? FLAG_RECURRING : 0);
    return [
      id,
      t[1],
      t[2] || "",
      t[3] || "",
      t[4] || 0,
      t[5],
      t[6],
      t[7],
      t[8],
      t[9],
      t[10],
      labelsOf.get(id) || [],
      t[11] || "",
      Math.floor(parseTimestamp(t[12]) / 1000),
      localDay(t[13]),
      localDay(t[14]),
      flags,
      t[17] || "",
    ];
  });
  const payload = {
    ...base,
    rows,
    users: Object.fromEntries(people.map((u) => [u.id, [u.display_name, u.avatar_version || "", u.avatar_color]])),
    projects: projectLookup,
    labels: Object.fromEntries(labels.map((l) => [l.id, [l.name, l.color]])),
    epics: Object.fromEntries(
      epics.map((e) => [
        e.id,
        [
          e.title,
          fillUrl(cfg.urls.task, cfg.urls, { workspace: wsSlug, prefix: prefixById.get(Number(e.project_id)), number: e.number }, numberPh),
        ],
      ]),
    ),
    milestones: Object.fromEntries(
      milestones.map((m) => [m.id, [m.name, fillUrl(cfg.urls.milestone, cfg.urls, { workspace: wsSlug, number: m.id }, numberPh)]]),
    ),
    cycles: Object.fromEntries(
      cycles.map((c) => [c.id, [c.number, c.name || cfg.cycleName.replace("%(number)s", String(c.number))]]),
    ),
  };
  stats.lastBuildMs = performance.now() - started;
  stats.builds += 1;
  return payload;
}

/**
 * Remember a payload as the baseline later changes are compared against.
 *
 * @param {object} cfg Page config the payload was built for.
 * @param {object} payload A full payload.
 */
function rememberPayload(cfg, payload) {
  lastRows = new Map(payload.rows.map((r) => [r[0], r]));
  lastLookupsKey = lookupsKey(payload);
  lastPayload = payload;
  lastPayloadWorkspace = cfg.workspaceId;
}

/**
 * The full payload as it stands after the patches since the last full read.
 *
 * @returns {object|null} The payload, or null before the first read.
 */
function currentPayload() {
  return lastPayload ? { ...lastPayload, rows: [...lastRows.values()] } : null;
}

/**
 * A string that changes whenever any lookup table changes.
 *
 * @param {object} payload A full payload.
 * @returns {string} The key.
 */
function lookupsKey(payload) {
  return JSON.stringify([payload.users, payload.projects, payload.labels, payload.epics, payload.milestones, payload.cycles]);
}

/**
 * Hand a partial payload to every open table and keep the snapshot current.
 *
 * @param {object} cfg Page config.
 * @param {object} partial Payload holding the changed and new rows.
 * @param {number[]} asked Every id the change concerns; asked-for ids
 *   missing from ``partial`` are dropped by the table.
 * @param {object[]} live The tables to patch.
 */
function deliver(cfg, partial, asked, live) {
  const got = new Set(partial.rows.map((r) => r[0]));
  partial.rows.forEach((r) => lastRows.set(r[0], r));
  asked.filter((id) => !got.has(id)).forEach((id) => lastRows.delete(id));
  stats.patches += 1;
  live.forEach((t) => t.apply(partial, asked));
  writeSnapshot(cfg, currentPayload());
  if (performance.mark) performance.mark("acta:local-first-patched");
}

/**
 * Read back the tasks the triggers named and patch them in.
 *
 * Lookup tables are read whole every time (a few dozen rows); if they
 * changed too, the full pass of ``pushChanges`` takes over.
 *
 * @param {number[]} ids Changed task ids.
 * @returns {Promise<void>}
 */
async function pushTaskIds(ids) {
  const live = [...tables].filter((t) => t.alive && t.loaded);
  const cfg = readConfig();
  if (!live.length || !cfg || !lastPayload) return;
  const partial = await buildPayload(cfg, ids);
  if (lookupsKey(partial) !== lastLookupsKey) {
    pushChanges();
    return;
  }
  deliver(cfg, partial, ids, live);
}

let pushing = null;
let pushAgain = false;

/**
 * Re-read the whole workspace and patch every open table.
 *
 * Runs after a lookup table changed and once after painting from the
 * snapshot. Only rows that differ from the last read are handed to the table
 * (``VirtualTable.apply``): changed and new rows come in the payload,
 * removed ones are asked for and missing, which drops them. A renamed
 * person, label or project changes rows the table already has, so it
 * reloads the tables instead.
 *
 * @returns {Promise<void>}
 */
async function pushChanges() {
  if (pushing) {
    pushAgain = true;
    return pushing;
  }
  const live = [...tables].filter((t) => t.alive && t.loaded);
  if (!live.length) return undefined;
  const cfg = readConfig();
  if (!cfg) return undefined;
  pushing = (async () => {
    const payload = await buildPayload(cfg);
    if (lookupsKey(payload) !== lastLookupsKey) {
      rememberPayload(cfg, payload);
      writeSnapshot(cfg, payload);
      live.forEach((t) => t.load());
      return;
    }
    const seen = new Set();
    const changed = [];
    payload.rows.forEach((row) => {
      seen.add(row[0]);
      const before = lastRows.get(row[0]);
      if (!before || JSON.stringify(before) !== JSON.stringify(row)) changed.push(row);
    });
    const removed = [...lastRows.keys()].filter((id) => !seen.has(id));
    if (!changed.length && !removed.length) return;
    deliver(cfg, { ...payload, rows: changed }, changed.map((r) => r[0]).concat(removed), live);
  })().finally(() => {
    pushing = null;
    if (pushAgain) {
      pushAgain = false;
      pushChanges();
    }
  });
  return pushing;
}

const source = {
  /**
   * Payload for a freshly mounted table.
   *
   * Waits for the first complete sync only on a device that has never
   * synced; afterwards it answers from the local copy at once and the
   * stream catches up behind it.
   *
   * @param {object} table The ``VirtualTable`` asking.
   * @returns {Promise<object>} A full payload.
   */
  async load(table) {
    const cfg = readConfig();
    if (!cfg) throw new Error("local-first config missing");
    tables.add(table);
    const database = openDatabase(cfg);
    const current = lastPayloadWorkspace === cfg.workspaceId ? currentPayload() : null;
    if (current) {
      // Same tab, table re-mounted (an HTMX swap): the model in memory is
      // already up to date with the stream.
      return current;
    }
    const snapshot = await readSnapshot(cfg);
    if (snapshot) {
      stats.fromSnapshot = true;
      rememberPayload(cfg, snapshot);
      database.init().then(() => {
        startSync(cfg);
        pushChanges();
      });
      return snapshot;
    }
    await database.init();
    if (!database.currentStatus.hasSynced) {
      startSync(cfg);
      await database.waitForFirstSync();
    }
    const payload = await buildPayload(cfg);
    rememberPayload(cfg, payload);
    writeSnapshot(cfg, payload);
    startSync(cfg);
    return payload;
  },
  /**
   * Answer a live event's patch request.
   *
   * The sync stream delivers the same change and the task triggers patch
   * it in (``watchTasks``), so a server event needs no read here.
   *
   * @returns {Promise<null>}
   */
  async patch() {
    return null;
  },
};

window.ActaLocalSource = source;
window.ActaLocalFirst = {
  stats,
  get db() {
    return db;
  },
  /** Close the database and forget the device copy (used on sign-out and by the bench). */
  async reset() {
    if (disposeWatch) disposeWatch();
    if (disposeTriggers) disposeTriggers();
    signingOut = true;
    if (snapshotTimer) clearTimeout(snapshotTimer);
    snapshotTimer = null;
    pendingSnapshot = null;
    await clearSnapshots();
    if (db) await db.disconnectAndClear();
    lastRows = new Map();
    connecting = null;
  },
};

// Signing out wipes this device's copy: the database, its triggers and the
// snapshots. Only tabs that loaded this module see the submit; a device
// signed out elsewhere keeps its copy until the next sign-out here.
document.addEventListener(
  "submit",
  (e) => {
    const form = e.target;
    const cfg = readConfig();
    if (!db || !cfg || !(form instanceof HTMLFormElement)) return;
    if (new URL(form.action, window.location.href).pathname !== cfg.logoutUrl) return;
    // Stop htmx's boosted submit too: the wipe must finish first.
    e.preventDefault();
    e.stopImmediatePropagation();
    window.ActaLocalFirst.reset().finally(() => form.submit());
  },
  true,
);

document.dispatchEvent(new Event("acta:local-source"));
