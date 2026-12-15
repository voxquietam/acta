import { beforeEach, describe, expect, it, vi } from "vitest";

import { compareRows } from "../sort.js";

const COLS = [
  "id",
  "number",
  "title",
  "status",
  "priority",
  "size",
  "assignee",
  "project",
  "epic",
  "milestone",
  "cycle",
  "labels",
  "due",
  "updated",
  "created",
  "completed",
  "flags",
  "text",
];

function row(id, status = "to-do", title = `Task ${id}`) {
  return [id, id, title, status, 0, null, null, 3, null, null, null, [], "", 1765000000 + id, "", "", 0, ""];
}

function payload(rows) {
  return {
    v: 1,
    today: "2026-12-15",
    months: ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    avatar_url: "/a/987654321/",
    placeholder: "987654321",
    cols: COLS,
    rows,
    users: {},
    projects: { 3: ["Platform", "PLT", "Perf", "folder", "", "/p/987654321/", "/m/987654321/"] },
    labels: {},
    epics: {},
    milestones: {},
    cycles: {},
  };
}

const CONFIG = {
  strings: { empty: "No tasks.", unassigned: "Unassigned" },
  statusLabels: {},
  statusClasses: {},
  priorityLabels: {},
  priorityClasses: { 0: "" },
  sprite: "/s.svg",
  colspan: 9,
  defaultOrder: [{ key: "updated", dir: "desc" }],
};

function shell() {
  document.body.innerHTML = `
    <div id="task-table-root">
      <script type="application/json" data-vtable-config>${JSON.stringify(CONFIG)}</script>
      <div data-scroll-target><table><thead><tr><th></th></tr></thead><tbody data-vtable></tbody></table></div>
    </div>`;
  return document.querySelector("tbody[data-vtable]");
}

async function flush() {
  for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0));
}

let api;
let responses;

beforeEach(async () => {
  responses = [];
  global.fetch = vi.fn(async (url) => {
    const next = responses.shift();
    return { ok: true, json: async () => next(url) };
  });
  vi.resetModules();
  window.ActaTaskTable = undefined;
  await import("../../task_table.js");
  api = window.ActaTaskTable;
  api.configure({ matcher: () => null, compare: compareRows, selected: () => new Set([2]) });
});

describe("ActaTaskTable", () => {
  it("fetches the rows and renders a first window, not all of them", async () => {
    const tbody = shell();
    responses.push(() => payload(Array.from({ length: 300 }, (_, i) => row(i + 1))));
    api.mountAll();
    await flush();
    expect(String(global.fetch.mock.calls[0][0])).toContain("panel=rows");
    const table = api.tableFor(tbody);
    expect(table.visibleIds()).toHaveLength(300);
    const rendered = tbody.querySelectorAll("tr[data-vrow]");
    expect(rendered.length).toBe(40);
    expect(tbody.querySelector('tr[data-task-id="2"]').getAttribute("data-selected")).toBe("true");
  });

  it("filters, sorts and restores the server order", async () => {
    const tbody = shell();
    responses.push(() => payload([row(1, "done", "b"), row(2, "to-do", "a"), row(3, "done", "c")]));
    api.mountAll();
    await flush();
    const table = api.tableFor(tbody);
    api.configure({ matcher: () => (rec) => rec.dataset.status === "done" });
    api.refilterAll();
    expect(table.visibleIds()).toEqual([1, 3]);
    table.sort([{ key: "title", dir: "desc" }]);
    expect(table.visibleIds()).toEqual([3, 1]);
    table.sort([]);
    expect(table.visibleIds()).toEqual([1, 3]);
  });

  it("patches a live change in and drops a task the server no longer returns", async () => {
    const tbody = shell();
    responses.push(() => payload([row(1), row(2), row(3)]));
    api.mountAll();
    await flush();
    const table = api.tableFor(tbody);
    responses.push((url) => {
      expect(url).toContain("ids=");
      return payload([row(1, "done", "Renamed"), row(9, "to-do", "New one")]);
    });
    table.queuePatch([1, 2, 9]);
    await table.flushPatch();
    expect(table.visibleIds()).toEqual(expect.arrayContaining([1, 3, 9]));
    expect(table.visibleIds()).not.toContain(2);
    expect(tbody.querySelector('tr[data-task-id="1"]').dataset.taskTitle).toBe("Renamed");
  });

  it("paints a revisited page from the last state, then from the fresh rows", async () => {
    shell();
    responses.push(() => payload([row(1), row(2)]));
    api.mountAll();
    await flush();

    const tbody = shell();
    let release;
    responses.push(() => new Promise((r) => (release = r)));
    api.mountAll();
    await flush();
    expect(tbody.querySelectorAll("tr[data-vrow]")).toHaveLength(2);

    release(payload([row(1), row(2), row(3, "to-do", "Added meanwhile")]));
    await flush();
    expect(tbody.querySelectorAll("tr[data-vrow]")).toHaveLength(3);
  });

  it("removes a deleted task without a request and shows the empty row", async () => {
    const tbody = shell();
    responses.push(() => payload([row(1)]));
    api.mountAll();
    await flush();
    api.onTaskEvent("task.deleted", { target_id: 1 });
    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(tbody.textContent).toContain("No tasks.");
  });
});

describe("JSON list and board surfaces", () => {
  it("groups the list in the browser and switches axis without a request", async () => {
    document.body.innerHTML = `
      <div data-vlist-root>
        <script type="application/json" data-vtable-config>${JSON.stringify({
          ...CONFIG,
          axis: "status",
          statusOrder: ["to-do", "done"],
          strings: { noDeadline: "No deadline", emptyTitle: "Nothing" },
        })}</script>
        <button data-vlist-axis="status"></button><button data-vlist-axis="deadline"></button>
        <div data-scroll-target><div data-vlist></div></div>
      </div>`;
    responses.push(() => payload([row(1, "done"), row(2), row(3)]));
    api.mountAll();
    await flush();
    const host = document.querySelector("[data-vlist]");
    const list = api.surfaceFor(host);
    expect([...host.querySelectorAll("[data-list-section]")].map((s) => s.dataset.sectionKey)).toEqual(["to-do", "done"]);
    expect(list.visibleIds()).toEqual([2, 3, 1]);
    expect(api.sectionIds(host.querySelector('[data-section-key="done"]'))).toEqual([1]);
    document.querySelector('[data-vlist-axis="deadline"]').click();
    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(window.location.search).toContain("axis=deadline");
    expect([...host.querySelectorAll("[data-list-section]")].map((s) => s.dataset.sectionKey)).toEqual(["no_deadline"]);
    api.configure({ matcher: () => () => false });
    api.refilterAll();
    expect(host.textContent).toContain("Nothing");
  });

  it("buckets board cards into their columns, a page at a time", async () => {
    document.body.innerHTML = `
      <div data-vboard-root>
        <script type="application/json" data-vtable-config>${JSON.stringify({ ...CONFIG, statusOrder: ["to-do", "done"] })}</script>
        <div id="kanban" data-vboard>
          <div data-kanban-column="to-do"><span data-column-count>0</span>
            <div class="kanban-column" data-vboard-col data-status="to-do"><div class="empty-placeholder"></div></div></div>
          <div data-kanban-column="done"><span data-column-count>0</span>
            <div class="kanban-column" data-vboard-col data-status="done"><div class="empty-placeholder"></div></div></div>
        </div>
      </div>`;
    responses.push(() => payload([...Array.from({ length: 45 }, (_, i) => row(i + 1)), row(100, "done")]));
    api.mountAll();
    await flush();
    const todo = document.querySelector('[data-status="to-do"]');
    expect(todo.querySelectorAll("[data-vcard]").length).toBe(30);
    expect(document.querySelector('[data-kanban-column="to-do"] [data-column-count]').textContent).toBe("45");
    expect(document.querySelector('[data-status="done"] [data-vcard]').dataset.taskId).toBe("100");
    responses.push(() => payload([row(5, "done")]));
    api.onTaskEvent("task.status_changed", { target_id: 5 });
    await new Promise((res) => setTimeout(res, 80));
    await flush();
    expect(document.querySelector('[data-kanban-column="done"] [data-column-count]').textContent).toBe("2");
    expect(document.querySelectorAll('[data-task-id="5"]').length).toBe(1);
    expect(document.querySelector('[data-task-id="5"]').closest(".kanban-column").dataset.status).toBe("done");
  });

  it("keeps a dropped card in its new column while the refetch is in flight", async () => {
    document.body.innerHTML = `
      <div data-vboard-root>
        <script type="application/json" data-vtable-config>${JSON.stringify({ ...CONFIG, statusOrder: ["to-do", "done"] })}</script>
        <div id="kanban" data-vboard>
          <div data-kanban-column="to-do"><span data-column-count>0</span>
            <div class="kanban-column" data-vboard-col data-status="to-do"><div class="empty-placeholder"></div></div></div>
          <div data-kanban-column="done"><span data-column-count>0</span>
            <div class="kanban-column" data-vboard-col data-status="done"><div class="empty-placeholder"></div></div></div>
        </div>
      </div>`;
    responses.push(() => payload([row(1), row(2)]));
    api.mountAll();
    await flush();
    const todo = document.querySelector('[data-status="to-do"]');
    const done = document.querySelector('[data-status="done"]');
    const dragged = todo.querySelector('[data-task-id="1"]');
    done.appendChild(dragged);
    api.assume([1], { status: "done" });
    api.refilterAll();
    expect(done.querySelectorAll('[data-task-id="1"]').length).toBe(1);
    expect(todo.querySelector('[data-task-id="1"]')).toBeNull();
    expect(document.querySelector('[data-kanban-column="done"] [data-column-count]').textContent).toBe("1");
    expect(done.querySelector('[data-task-id="1"]')).toBe(dragged);
    api.assume([1], { status: "to-do" });
    expect(todo.querySelectorAll('[data-task-id="1"]').length).toBe(1);
    expect(done.querySelector('[data-task-id="1"]')).toBeNull();
  });
});

describe("rowsUrl", () => {
  it("prefers the shell's URL while the address bar still names another page", async () => {
    const { rowsUrl } = await import("../../task_surface.js");
    window.history.replaceState(null, "", "/perf/inbox/?tab=all");
    expect(rowsUrl({ ids: "1" }, "/perf/tasks/?view=kanban&panel=rows")).toBe("/perf/tasks/?view=kanban&panel=rows&ids=1");
  });

  it("follows the address bar on the shell's own page", async () => {
    const { rowsUrl } = await import("../../task_surface.js");
    window.history.replaceState(null, "", "/perf/tasks/?view=list&priority=1");
    expect(rowsUrl({}, "/perf/tasks/?view=list&panel=rows")).toBe("/perf/tasks/?view=list&priority=1&panel=rows");
  });
});
