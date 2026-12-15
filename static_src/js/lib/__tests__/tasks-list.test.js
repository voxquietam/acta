import { describe, expect, it } from "vitest";

import { decodePayload } from "../tasks-model.js";
import { addDays, groupRecords, pluralForm, renderListRow, renderSectionHead } from "../tasks-list.js";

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

const NOW = Date.UTC(2026, 11, 15, 12) / 1000;

//                          id n  title  status  p  size asg proj epic ms  cyc  labels due updated flags
function row(id, over = {}) {
  const r = {
    status: "to-do",
    priority: 0,
    size: null,
    assignee: null,
    project: 3,
    epic: null,
    milestone: null,
    cycle: null,
    labels: [],
    due: "",
    updated: NOW - 3600,
    flags: 0,
    ...over,
  };
  return [id, id, `Task ${id}`, r.status, r.priority, r.size, r.assignee, r.project, r.epic, r.milestone, r.cycle, r.labels, r.due, r.updated, "", "", r.flags, ""];
}

function decode(rows) {
  const lookups = {};
  const recs = decodePayload(
    {
      v: 1,
      today: "2026-12-15",
      months: ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
      avatar_url: "/a/987654321/",
      placeholder: "987654321",
      cols: COLS,
      rows,
      users: { 7: ["Zed", "", "red"], 8: ["amy", "v1", "blue"] },
      projects: {
        3: ["Platform", "PLT", "Perf", "folder", "", "/t/PLT/987654321/", "/m/PLT/987654321/"],
        4: ["api", "API", "Perf", "folder", "", "/t/API/987654321/", "/m/API/987654321/"],
      },
      labels: { 1: ["bug", "#f00"] },
      epics: { 50: ["Zebra epic", "/e/50/"], 51: ["alpha epic", "/e/51/"] },
      milestones: { 9: ["Beta", "/ms/9/", "2026-12-20", false], 10: ["Alpha", "/ms/10/", "2026-12-01", true] },
      cycles: { 2: [4, "Cycle 4", "completed"], 3: [5, "Cycle 5", "active"] },
    },
    lookups,
    null,
  );
  return { recs, lookups };
}

const CFG = {
  strings: {
    overdue: "Overdue",
    today: "Today",
    week: "This week",
    later: "Later",
    noDeadline: "No deadline",
    recentlyDone: "Recently done",
    unassigned: "Unassigned",
    backlog: "Backlog",
    noMilestone: "No milestone",
    noEpic: "No epic",
    selectSection: "Select all",
    promoteTo: "Promote to %(label)s",
    filterStatus: "Filter by status",
    selectTask: "Select task",
    filterProject: "Filter by project",
    filterAssignee: "Filter by assignee",
    epic: "Epic",
    milestone: "Milestone",
  },
  statusOrder: ["planned", "ready", "to-do", "in-progress", "in-review", "done", "cancelled"],
  statusLabels: { planned: "Planned", ready: "Ready", "to-do": "To do", "in-progress": "In progress", done: "Done" },
  statusTones: { "to-do": "blue", done: "emerald" },
  priorityLabels: { 0: "No priority", 1: "Urgent" },
  priorityTones: { 1: "rose", 0: "zinc" },
  statusDotClasses: {},
  priorityClasses: {},
  nextStatus: { planned: "ready", ready: "to-do", "to-do": "in-progress" },
  past: { one: "%(counter)s past", other: "%(counter)s past" },
  lang: "en",
  sprite: "/s.svg",
  meId: 7,
};

const keys = (sections) => sections.map((s) => `${s.key}:${s.records.map((r) => r.id).join(",")}`);

describe("groupRecords", () => {
  it("buckets by deadline like grouping.py, dropping old done work", () => {
    const { recs, lookups } = decode([
      row(1, { due: "2026-12-01" }),
      row(2, { due: "2026-12-15" }),
      row(3, { due: "2026-12-21" }),
      row(4, { due: "2026-12-22" }),
      row(5),
      row(6, { status: "done" }),
      row(7, { status: "done", updated: NOW - 8 * 86400 }),
    ]);
    expect(keys(groupRecords(recs, "deadline", lookups, CFG, NOW))).toEqual([
      "overdue:1",
      "today:2",
      "week:3",
      "later:4",
      "no_deadline:5",
      "recently_done:6",
    ]);
  });

  it("keeps an empty section only when the config names it", () => {
    const { recs, lookups } = decode([row(1)]);
    expect(keys(groupRecords(recs, "deadline", lookups, CFG, NOW))).toEqual(["no_deadline:1"]);
    const kept = groupRecords(recs, "deadline", lookups, { ...CFG, keepEmpty: ["recently_done"] }, NOW);
    expect(keys(kept)).toEqual(["no_deadline:1", "recently_done:"]);
  });

  it("orders status sections by workflow and shows cancelled only when used", () => {
    const { recs, lookups } = decode([row(1, { status: "done" }), row(2)]);
    const sections = groupRecords(recs, "status", lookups, CFG, NOW);
    expect(sections.map((s) => s.key)).toEqual(["planned", "ready", "to-do", "in-progress", "in-review", "done"].filter((k) => ["to-do", "done"].includes(k)));
    expect(sections[0].tone).toBe("blue");
  });

  it("puts no-priority last", () => {
    const { recs, lookups } = decode([row(1, { priority: 0 }), row(2, { priority: 1 })]);
    expect(keys(groupRecords(recs, "priority", lookups, CFG, NOW))).toEqual(["1:2", "0:1"]);
  });

  it("sorts people and projects by name, case-blind, unassigned last", () => {
    const { recs, lookups } = decode([row(1, { assignee: 7, project: 3 }), row(2, { assignee: 8, project: 4 }), row(3)]);
    expect(keys(groupRecords(recs, "assignee", lookups, CFG, NOW))).toEqual(["8:2", "7:1", "unassigned:3"]);
    expect(keys(groupRecords(recs, "project", lookups, CFG, NOW))).toEqual(["4:2", "3:1,3"]);
  });

  it("runs cycles active first, milestones by date with risk, epics by title", () => {
    const { recs, lookups } = decode([
      row(1, { cycle: 2, milestone: 9, epic: 50, due: "2026-12-24" }),
      row(2, { cycle: 3, milestone: 10, epic: 51 }),
      row(3),
    ]);
    expect(keys(groupRecords(recs, "cycle", lookups, CFG, NOW))).toEqual(["3:2", "2:1", "backlog:3"]);
    const ms = groupRecords(recs, "milestone", lookups, CFG, NOW);
    expect(keys(ms)).toEqual(["10:2", "9:1", "none:3"]);
    expect(ms[1]).toMatchObject({ tone: "violet", sub: "Dec 20", risk: 1 });
    expect(ms[0].tone).toBe("zinc");
    expect(keys(groupRecords(recs, "epic", lookups, CFG, NOW))).toEqual(["51:2", "50:1", "none:3"]);
  });
});

describe("list markup", () => {
  it("renders a row with the promote chip only where the server did", () => {
    const { recs, lookups } = decode([row(1, { status: "planned", assignee: 7 }), row(2, { status: "to-do" })]);
    const planned = renderListRow(recs[0], lookups, CFG, { axis: "project", selected: true });
    expect(planned).toContain('data-promote-status="ready"');
    expect(planned).toContain('data-selected="true"');
    expect(planned).toContain('data-filter-value="me"');
    expect(planned).toContain('href="/t/PLT/1/"');
    expect(renderListRow(recs[1], lookups, CFG, { axis: "project", selected: false })).not.toContain("data-promote-status");
    expect(renderListRow(recs[1], lookups, CFG, { axis: "status", selected: false })).toContain('data-promote-status="in-progress"');
  });

  it("renders a section head with count, date and risk", () => {
    const html = renderSectionHead({ key: "9", label: "Beta <1>", tone: "violet", sub: "Dec 20", risk: 2, records: [1, 2, 3] }, CFG);
    expect(html).toContain("text-violet-400");
    expect(html).toContain("Beta &lt;1&gt;");
    expect(html).toContain('<span data-list-count class="text-xs text-placeholder-foreground">3</span>');
    expect(html).toContain("2 past");
  });

  it("picks plural forms and adds days", () => {
    const forms = { one: "{n} година", few: "{n} години", many: "{n} годин", other: "{n} годин" };
    expect(pluralForm(forms, 1, "uk")).toBe("{n} година");
    expect(pluralForm(forms, 3, "uk")).toBe("{n} години");
    expect(pluralForm(forms, 11, "uk")).toBe("{n} годин");
    expect(addDays("2026-12-30", 6)).toBe("2027-01-05");
  });
});
