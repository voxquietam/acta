import { describe, expect, it } from "vitest";

import { compareRows } from "../sort.js";
import { decodePayload, esc, mergeLookups, renderRow, shortDate, sortRecords } from "../tasks-model.js";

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

function payload(rows, extra = {}) {
  return {
    v: 1,
    today: "2026-12-15",
    months: ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    avatar_url: "/accounts/avatar/987654321/",
    placeholder: "987654321",
    cols: COLS,
    rows,
    users: { 7: ["Ada Lovelace", "", "hsl(10, 60%, 40%)"], 8: ["Bob", "abc", "hsl(20, 60%, 40%)"] },
    projects: {
      3: ["Platform", "PLT", "Perf", "folder", "text-blue-400", "/perf/projects/PLT/987654321/", "/projects/PLT/987654321/context-menu/"],
    },
    labels: { 1: ["bug", "#f00"], 2: ["ui", "#0f0"], 4: ["api", "#00f"], 5: ["db", "#ff0"] },
    epics: {},
    milestones: { 9: ["Launch", "/perf/milestones/9/"] },
    cycles: { 2: [4, "Cycle 4"] },
    ...extra,
  };
}

const CFG = {
  strings: {
    filterPriority: "Filter by priority",
    noPriority: "No priority",
    archived: "Archived",
    recurring: "Recurring task",
    blocked: "Blocked by open tasks",
    blocking: "Blocking other tasks",
    cycle: "Cycle",
    filterStatus: "Filter by status",
    filterSize: "Filter by size",
    filterAssignee: "Filter by assignee",
    unassigned: "Unassigned",
    filterProject: "Filter by project",
    empty: "No tasks.",
  },
  statusLabels: { "to-do": "To do", done: "Done" },
  statusClasses: { "to-do": "bg-blue-100", done: "bg-emerald-100" },
  priorityLabels: { 0: "No priority", 1: "Urgent" },
  priorityClasses: { 0: "text-zinc-600", 1: "text-red-400" },
  sprite: "/static/sprites/lucide.svg",
  showLabels: true,
  showProject: true,
  showEpic: false,
  showMilestone: true,
  colspan: 11,
  meId: 7,
};

//                id  n   title              status   p  size asg proj epic ms   cyc  labels      due           updated     created       completed flags text
const ROW_A = [11, 5, "Fix <login> & co", "to-do", 1, 3, 7, 3, null, 9, 2, [1, 2, 4, 5], "2026-12-01", 1765800000, "2026-11-01", "", 5, "the description"];
const ROW_B = [12, 40, "Write docs", "done", 0, null, null, 3, null, null, null, [], "", 1765000000, "2026-10-01", "2026-12-10", 0, ""];

describe("decodePayload", () => {
  it("builds records whose dataset matches a server row", () => {
    const lookups = {};
    const [a, b] = decodePayload(payload([ROW_A, ROW_B]), lookups, null);
    expect(a.id).toBe(11);
    expect(a.dataset).toMatchObject({
      taskId: "11",
      status: "to-do",
      priority: "1",
      size: "3",
      assigneeId: "7",
      projectId: "3",
      milestoneId: "9",
      labelIds: "1 2 4 5",
      archived: "1",
      dueAt: "2026-12-01",
      createdAt: "2026-11-01",
      sortId: "PLT-0000000005",
      sortStatus: "2",
      sortPriority: "1",
      sortAssignee: "ada lovelace",
      sortProject: "platform",
    });
    expect(a.dataset.searchHaystack).toBe("fix <login> & co the description");
    expect(b.dataset).toMatchObject({ priority: "0", size: "", assigneeId: "", archived: "0", sortPriority: "99", sortStatus: "5" });
    expect("milestoneId" in b.dataset).toBe(false);
  });

  it("refuses a payload of another version", () => {
    expect(() => decodePayload({ ...payload([]), v: 2 }, {}, null)).toThrow();
  });

  it("answers closest() from the table body it stands in for", () => {
    const scope = { closest: (sel) => (sel === ".x" ? "hit" : null) };
    const [a] = decodePayload(payload([ROW_A]), {}, scope);
    expect(a.closest(".x")).toBe("hit");
    expect(decodePayload(payload([ROW_A]), {}, null)[0].closest(".x")).toBe(null);
  });
});

describe("mergeLookups", () => {
  it("adds new entries and keeps the old ones", () => {
    const into = { users: { 1: ["A"] } };
    mergeLookups(into, { users: { 2: ["B"] }, today: "2027-01-01" });
    expect(Object.keys(into.users)).toEqual(["1", "2"]);
    expect(into.today).toBe("2027-01-01");
  });
});

describe("sortRecords", () => {
  it("sorts with the page comparator and stays stable", () => {
    const rows = [
      [1, 1, "b", "done", 0, null, null, 3, null, null, null, [], "", 1, "", "", 0, ""],
      [2, 2, "a", "to-do", 0, null, null, 3, null, null, null, [], "", 2, "", "", 0, ""],
      [3, 3, "a", "to-do", 0, null, null, 3, null, null, null, [], "", 3, "", "", 0, ""],
    ];
    const recs = decodePayload(payload(rows), {}, null);
    expect(sortRecords(recs, [{ key: "title", dir: "asc" }], compareRows).map((r) => r.id)).toEqual([2, 3, 1]);
    expect(sortRecords(recs, [{ key: "status", dir: "desc" }], compareRows).map((r) => r.id)).toEqual([1, 2, 3]);
    expect(recs.map((r) => r.id)).toEqual([1, 2, 3]);
  });
});

describe("renderRow", () => {
  function render(row, state = { selected: false, rowIndex: 2 }) {
    const lookups = {};
    const [rec] = decodePayload(payload([row]), lookups, null);
    const table = document.createElement("table");
    table.innerHTML = "<tbody>" + renderRow(rec, lookups, CFG, state) + "</tbody>";
    return table.querySelector("tr");
  }

  it("escapes the title and links the task", () => {
    const tr = render(ROW_A);
    expect(tr.dataset.taskTitle).toBe("Fix <login> & co");
    expect(tr.dataset.taskSlug).toBe("PLT-5");
    expect(tr.dataset.contextMenuUrl).toBe("/projects/PLT/5/context-menu/");
    const link = tr.querySelector("a[title]");
    expect(link.textContent).toBe("Fix <login> & co");
    expect(link.getAttribute("href")).toBe("/perf/projects/PLT/5/");
    expect(link.hasAttribute("data-task-modal")).toBe(true);
  });

  it("shows the flags, the cycle and three label dots plus a counter", () => {
    const tr = render(ROW_A);
    expect(tr.classList.contains("opacity-70")).toBe(true);
    expect(tr.querySelector('[title="Archived"]')).not.toBeNull();
    expect(tr.querySelector('[title="Blocked by open tasks"]')).not.toBeNull();
    expect(tr.querySelector('[data-filter-name="cycle"]').textContent).toBe("4");
    expect(tr.querySelectorAll('[data-filter-name="label"]').length).toBe(3);
    expect(JSON.parse(tr.querySelector("[data-labels-cluster]").dataset.labels)).toHaveLength(4);
    expect(tr.textContent).toContain("+1");
    expect(tr.querySelector('[data-filter-name="assignee"]').dataset.filterValue).toBe("me");
    expect(tr.querySelector('[data-col="milestone"] a').getAttribute("href")).toBe("/perf/milestones/9/");
    expect(tr.querySelector('[data-col="epic"]')).toBeNull();
  });

  it("prints an overdue date in rose and an empty assignee as Unassigned", () => {
    const due = render(ROW_A).lastElementChild.previousElementSibling;
    expect(due.className).toContain("text-rose-400");
    expect(due.textContent).toBe("Dec 1");
    const tr = render(ROW_B);
    expect(tr.querySelector('[data-filter-value="unassigned"]').textContent).toBe("Unassigned");
    expect(tr.querySelector("a[title]").className).toContain("line-through");
  });

  it("paints the selection it is told about", () => {
    const tr = render(ROW_B, { selected: true, rowIndex: 7 });
    expect(tr.getAttribute("data-selected")).toBe("true");
    expect(tr.querySelector(".acta-row-check").checked).toBe(true);
    expect(tr.getAttribute("aria-rowindex")).toBe("7");
  });
});

describe("helpers", () => {
  it("escapes HTML", () => {
    expect(esc(`<a href="x">'&`)).toBe("&lt;a href=&quot;x&quot;&gt;&#39;&amp;");
    expect(esc(null)).toBe("");
  });

  it("prints dates like Django's M j", () => {
    expect(shortDate("2026-03-05", ["Jan", "Feb", "Mar"])).toBe("Mar 5");
    expect(shortDate("", [])).toBe("");
  });
});
