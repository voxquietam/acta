import { describe, expect, it } from "vitest";

import { agingBar, boardCompare, columnStats, renderCard, timesince } from "../tasks-board.js";
import { decodePayload } from "../tasks-model.js";

const UNITS = {
  units: {
    year: { one: "{n} year", other: "{n} years" },
    month: { one: "{n} month", other: "{n} months" },
    week: { one: "{n} week", other: "{n} weeks" },
    day: { one: "{n} day", other: "{n} days" },
    hour: { one: "{n} hour", other: "{n} hours" },
    minute: { one: "{n} minute", other: "{n} minutes" },
  },
  sep: ", ",
};

const NB = (s) => s.replace(/ /g, " ").replace(/, /g, ", ");

describe("timesince", () => {
  // Expected values come from django.utils.timesince.timesince in UTC.
  const now = 1797336000;
  it.each([
    [1797335970, "0 minutes"],
    [1797335700, "5 minutes"],
    [1797308160, "7 hours, 44 minutes"],
    [1797238800, "1 day, 3 hours"],
    [1795694400, "2 weeks, 5 days"],
    [1793448000, "1 month, 2 weeks"],
    [1761987600, "1 year, 1 month"],
  ])("matches Django for %i", (from, expected) => {
    expect(timesince(from, now, UNITS, "en")).toBe(NB(expected));
  });
});

const COLS = ["id", "number", "title", "status", "priority", "size", "assignee", "project", "epic", "milestone", "cycle", "labels", "due", "updated", "created", "completed", "flags", "text"];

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
      users: { 7: ["Ada", "v1", "red"], 8: ["Bob", "", "blue"] },
      projects: { 3: ["Platform", "PLT", "Perf", "layers", "text-blue-500", "/t/987654321/", "/m/987654321/"] },
      labels: { 1: ["bug", "#f00"] },
      epics: {},
      milestones: {},
      cycles: { 2: [4, "Cycle 4", "active"] },
    },
    lookups,
    null,
  );
  return { recs, lookups };
}

const r = (id, status, priority, updated, extra = {}) => [
  id, id, `T${id}`, status, priority, extra.size || null, extra.assignee || null, 3, null, null, extra.cycle || null,
  extra.labels || [], extra.due || "", updated, "", "", extra.flags || 0, "",
];

describe("board model", () => {
  it("orders by status, then priority descending, then newest", () => {
    const { recs } = decode([r(1, "done", 1, 10), r(2, "to-do", 1, 10), r(3, "to-do", 4, 5), r(4, "to-do", 1, 20)]);
    const order = recs.slice().sort(boardCompare(["to-do", "done"])).map((x) => x.id);
    expect(order).toEqual([3, 4, 2, 1]);
  });

  it("counts overdue, done this week and the first four assignees", () => {
    const { recs } = decode([
      r(1, "to-do", 0, 1797336000, { due: "2026-12-01", assignee: 7 }),
      r(2, "to-do", 0, 1797336000, { assignee: 8 }),
      r(3, "to-do", 0, 1797336000, { assignee: 7 }),
    ]);
    expect(columnStats(recs, "to-do", "2026-12-15")).toEqual({ count: 3, overdue: 1, doneThisWeek: 0, assignees: [7, 8] });
  });

  it("renders a card that acta.js's server-card handlers skip", () => {
    const { recs, lookups } = decode([r(1, "to-do", 1, 1797300000, { assignee: 7, size: 3, flags: 16, cycle: 2, labels: [1], due: "2026-12-01" })]);
    const cfg = { strings: { due: "Due", unassigned: "Unassigned" }, sprite: "/s.svg", showProject: true, priorityLabels: { 1: "Urgent" }, timesince: UNITS, lang: "en" };
    const html = renderCard(recs[0], lookups, cfg, 1797336000);
    expect(html).toContain("data-kanban-card data-vcard");
    expect(html).toContain('data-task-url="/t/1/"');
    expect(html).toContain("text-rose-400");
    expect(html).toContain("lu-sparkles");
    expect(html).toContain("Cycle 4");
    expect(html).toContain(`data-avatar-url="/a/7/?v=v1&amp;size=64"`);
    expect(html).toContain(NB("10 hours"));
  });
});

describe("agingBar", () => {
  const cfg = {
    lang: "en",
    aging: { one: "%(days)s day in this column", other: "%(days)s days in this column" },
  };
  const lookups = { today: "2026-12-15", since: { 1: "2026-12-14", 2: "2026-12-11", 3: "2026-12-05", 4: "2026-12-15" } };
  const t = (id, status = "todo") => ({ id, status });

  it("draws nothing without the aging config or the since day", () => {
    expect(agingBar(t(1), lookups, { lang: "en" })).toBe("");
    expect(agingBar(t(9), lookups, cfg)).toBe("");
  });

  it("draws nothing on a Done card or one moved today", () => {
    expect(agingBar(t(3, "done"), lookups, cfg)).toBe("");
    expect(agingBar(t(4), lookups, cfg)).toBe("");
  });

  it("matches the server's tones and tooltip thresholds", () => {
    expect(agingBar(t(1), lookups, cfg)).toBe('<span class="absolute left-0 top-0 bottom-0 w-0.5 bg-transparent"></span>');
    expect(agingBar(t(2), lookups, cfg)).toContain('bg-amber-500/60" data-tooltip="4 days in this column"');
    expect(agingBar(t(3), lookups, cfg)).toContain('bg-rose-500/70" data-tooltip="10 days in this column"');
  });
});
