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
