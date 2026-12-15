/**
 * Unit tests for the optimistic inline-edit helpers.
 *
 * Every field gets the same two checks: the change shows on the task's
 * surfaces at once, and a rejected request puts every touched node back.
 */
import { describe, it, expect, beforeEach } from "vitest";
import {
  beginEdit,
  createLedger,
  formatDue,
  rejectionMessage,
  restoreNode,
  snapshotNode,
  watchXhr,
} from "../optimistic.js";

const META = {
  me: 7,
  status: {
    "to-do": { label: "To do", badge: "bg-blue-100 text-blue-700", dot: "bg-blue-500", rank: "2" },
    "in-progress": { label: "In progress", badge: "bg-violet-100 text-violet-700", dot: "bg-violet-500", rank: "3" },
    done: { label: "Done", badge: "bg-emerald-100 text-emerald-700", dot: "bg-emerald-500", rank: "5" },
  },
  priority: {
    0: { label: "No priority", text: "text-zinc-600", icon: '<svg data-icon="none"></svg>' },
    1: { label: "Urgent", text: "text-red-400", icon: '<svg data-icon="urgent"></svg>' },
    3: { label: "Medium", text: "text-amber-400", icon: '<svg data-icon="medium"></svg>' },
  },
  priority_none_icon: '<svg data-icon="dashed"></svg>',
};

const TABLE_ROW = `
<table><tbody>
<tr class="acta-row" data-task-id="5" data-status="to-do" data-priority="3" data-size="" data-assignee-id=""
    data-assignee-me="0" data-label-ids="1 2" data-due-at="" data-sort-status="2" data-sort-priority="3">
  <td><span data-filter-name="priority" data-filter-value="3" class="acta-filter-chip text-amber-400"
            title="Filter by priority: Medium"><svg class="w-3.5 h-3.5" data-icon="medium"></svg></span></td>
  <td><a data-opt="title" class="truncate text-foreground">Fix it</a></td>
  <td><span data-filter-name="status" data-filter-value="to-do" class="px-1.5 bg-blue-100 text-blue-700"
            title="Filter by status: To do">To do</span></td>
  <td><span data-filter-name="size" data-filter-value="3" class="chip"><svg class="w-3 h-3"></svg>3</span></td>
  <td data-opt="due" class="text-xs text-placeholder-foreground">—</td>
</tr>
</tbody></table>`;

const KANBAN = `
<div id="board">
  <div class="kanban-column" data-status="to-do">
    <div class="empty-placeholder"></div>
    <div data-kanban-card data-task-id="5" data-status="to-do" data-priority="3" class="card">
      <span data-opt="priority" class="inline-flex text-amber-400" title="Medium"><svg data-icon="medium"></svg></span>
      <div data-kanban-card-title class="text-foreground">Fix it</div>
    </div>
  </div>
  <div class="kanban-column" data-status="done"><div class="empty-placeholder"></div></div>
</div>`;

const RAIL = `
<div id="status-cell">
  <button type="button" x-ref="trigger" @click="toggle()" data-optimistic-trigger="status"
          data-optimistic-task="5" class="badge bg-blue-100">To do</button>
</div>
<template data-optimistic-preview="status" data-optimistic-task="5" data-optimistic-value="done">
  <button type="button" class="badge bg-emerald-100">Done</button>
</template>`;

function fakeXhr() {
  const xhr = new EventTarget();
  xhr.status = 0;
  xhr.responseText = "";
  xhr.respond = (status, body = "") => {
    xhr.status = status;
    xhr.responseText = body;
    xhr.dispatchEvent(new Event("load"));
  };
  return xhr;
}

let ledger;
beforeEach(() => {
  ledger = createLedger();
  document.body.innerHTML = "";
});

function edit(field, value, taskId = 5) {
  return beginEdit({ field, taskId, value, meta: META, ledger });
}

function rejectAndCheckRevert(field, value) {
  document.body.innerHTML = TABLE_ROW;
  const before = document.body.innerHTML;
  const handle = edit(field, value);
  expect(handle).not.toBeNull();
  expect(document.body.innerHTML).not.toBe(before);
  const xhr = fakeXhr();
  const messages = [];
  watchXhr(handle, xhr, (msg) => messages.push(msg));
  xhr.respond(400, "invalid value");
  expect(document.body.innerHTML).toBe(before);
  expect(messages).toEqual(["invalid value"]);
}

describe("status", () => {
  it("restyles the badge, sort key and title at once", () => {
    document.body.innerHTML = TABLE_ROW;
    edit("status", "done");
    const row = document.querySelector("tr");
    const badge = row.querySelector('[data-filter-name="status"]');
    expect(row.dataset.status).toBe("done");
    expect(row.dataset.sortStatus).toBe("5");
    expect(badge.textContent).toBe("Done");
    expect(badge.classList.contains("bg-emerald-100")).toBe(true);
    expect(badge.classList.contains("bg-blue-100")).toBe(false);
    expect(badge.classList.contains("px-1.5")).toBe(true);
    expect(badge.getAttribute("title")).toBe("Filter by status: Done");
    expect(row.querySelector('[data-opt="title"]').classList.contains("line-through")).toBe(true);
  });

  it("moves a kanban card to its new column and back on rejection", () => {
    document.body.innerHTML = KANBAN;
    const card = document.querySelector("[data-kanban-card]");
    const handle = edit("status", "done");
    expect(card.closest(".kanban-column").dataset.status).toBe("done");
    expect(card.querySelector("[data-kanban-card-title]").classList.contains("line-through")).toBe(true);
    const xhr = fakeXhr();
    watchXhr(handle, xhr);
    xhr.respond(422, JSON.stringify({ detail: "Assignee is required", missing: ["assignee"] }));
    expect(card.closest(".kanban-column").dataset.status).toBe("to-do");
    expect(card.dataset.status).toBe("to-do");
    expect(card.querySelector("[data-kanban-card-title]").classList.contains("line-through")).toBe(false);
  });

  it("reverts on rejection", () => rejectAndCheckRevert("status", "in-progress"));

  it("shows the preview on the picker trigger and keeps its bindings", () => {
    document.body.innerHTML = RAIL;
    const trigger = document.querySelector("[x-ref=trigger]");
    const handle = edit("status", "done");
    expect(trigger.textContent.trim()).toBe("Done");
    expect(trigger.className).toBe("badge bg-emerald-100");
    expect(trigger.getAttribute("@click")).toBe("toggle()");
    handle.revert();
    expect(trigger.textContent.trim()).toBe("To do");
    expect(trigger.className).toBe("badge bg-blue-100");
  });

  it("returns null when the task is nowhere on screen", () => {
    document.body.innerHTML = TABLE_ROW;
    expect(edit("status", "done", 99)).toBeNull();
  });
});

describe("priority", () => {
  it("swaps colour and icon at once", () => {
    document.body.innerHTML = TABLE_ROW;
    edit("priority", "1");
    const row = document.querySelector("tr");
    const chip = row.querySelector('[data-filter-name="priority"]');
    expect(row.dataset.priority).toBe("1");
    expect(row.dataset.sortPriority).toBe("1");
    expect(chip.classList.contains("text-red-400")).toBe(true);
    expect(chip.classList.contains("text-amber-400")).toBe(false);
    expect(chip.querySelector("svg").dataset.icon).toBe("urgent");
    expect(chip.querySelector("svg").getAttribute("class")).toBe("w-3.5 h-3.5");
  });

  it("hides the chip off the table when cleared", () => {
    document.body.innerHTML = KANBAN;
    edit("priority", "0");
    expect(document.querySelector('[data-opt="priority"]').hidden).toBe(true);
  });

  it("shows the dashed icon in the table when cleared", () => {
    document.body.innerHTML = TABLE_ROW;
    edit("priority", "0");
    expect(document.querySelector('[data-filter-name="priority"] svg').dataset.icon).toBe("dashed");
    expect(document.querySelector("tr").dataset.sortPriority).toBe("99");
  });

  it("reverts on rejection", () => rejectAndCheckRevert("priority", "1"));
});

describe("size", () => {
  it("rewrites the chip value", () => {
    document.body.innerHTML = TABLE_ROW;
    edit("size", "8");
    const chip = document.querySelector('[data-filter-name="size"]');
    expect(chip.textContent).toBe("8");
    expect(chip.querySelector("svg")).not.toBeNull();
    expect(document.querySelector("tr").dataset.size).toBe("8");
  });

  it("hides the chip when cleared", () => {
    document.body.innerHTML = TABLE_ROW;
    edit("size", "");
    expect(document.querySelector('[data-filter-name="size"]').hidden).toBe(true);
  });

  it("reverts on rejection", () => rejectAndCheckRevert("size", "13"));
});

describe("due date", () => {
  it("prints the date and flags it overdue", () => {
    document.body.innerHTML = TABLE_ROW;
    edit("due", "2000-01-02");
    const cell = document.querySelector('[data-opt="due"]');
    expect(cell.textContent).toBe(formatDue("2000-01-02", document.documentElement.lang || "en"));
    expect(cell.classList.contains("text-rose-400")).toBe(true);
    expect(document.querySelector("tr").dataset.sortDue).toBe("2000-01-02");
  });

  it("reverts on rejection", () => rejectAndCheckRevert("due", "2999-01-01"));
});

describe("assignee", () => {
  it("switches the filter attributes", () => {
    document.body.innerHTML = TABLE_ROW;
    edit("assignee", "7");
    const row = document.querySelector("tr");
    expect(row.dataset.assigneeId).toBe("7");
    expect(row.dataset.assigneeMe).toBe("1");
  });

  it("reverts on rejection", () => rejectAndCheckRevert("assignee", "7"));
});

describe("labels", () => {
  it("toggles one id", () => {
    document.body.innerHTML = TABLE_ROW;
    edit("labels", "2");
    expect(document.querySelector("tr").dataset.labelIds).toBe("1");
    edit("labels", "3");
    expect(document.querySelector("tr").dataset.labelIds).toBe("1 3");
  });

  it("reverts on rejection", () => rejectAndCheckRevert("labels", "4"));
});

describe("task page pickers", () => {
  it("prints the new deadline on the trigger and reverts it", () => {
    document.body.innerHTML =
      '<button data-optimistic-trigger="due" data-optimistic-task="5" class="text-sm text-placeholder-foreground italic">Set deadline</button>';
    const trigger = document.querySelector("button");
    const handle = edit("due", "2030-03-04");
    expect(trigger.textContent).toBe(formatDue("2030-03-04", document.documentElement.lang || "en", true));
    expect(trigger.classList.contains("italic")).toBe(false);
    handle.revert();
    expect(trigger.textContent).toBe("Set deadline");
    expect(trigger.classList.contains("italic")).toBe(true);
  });

  it("ticks a label row, adds its pill and takes both back on rejection", () => {
    document.body.innerHTML = `
      <div id="labels-trigger-inner"><div class="flex flex-wrap gap-1">
        <span class="acta-label-pill"><span class="acta-label-pill-dot"></span><span>bug</span></span>
      </div></div>
      <button type="submit" data-label-name="ux" data-label-color="#123456" data-label-on="0"
              class="w-full text-muted-foreground hover:bg-muted"><span>ux</span></button>`;
    const option = document.querySelector("button");
    const before = document.body.innerHTML;
    const handle = beginEdit({ field: "labels", taskId: 5, value: "9", meta: META, ledger, option });
    expect(option.dataset.labelOn).toBe("1");
    expect(option.classList.contains("bg-brand-500/10")).toBe(true);
    expect(option.querySelector("[data-label-check]")).not.toBeNull();
    const pills = [...document.querySelectorAll(".acta-label-pill")].map((p) => p.textContent.trim());
    expect(pills).toEqual(["bug", "ux"]);
    const xhr = fakeXhr();
    watchXhr(handle, xhr);
    xhr.respond(400, "label not in this workspace");
    expect(document.body.innerHTML).toBe(before);
  });

  it("drops the pill of a label being detached", () => {
    document.body.innerHTML = `
      <div id="labels-trigger-inner"><div class="flex flex-wrap gap-1">
        <span class="acta-label-pill"><span class="acta-label-pill-dot"></span><span>bug</span></span>
      </div></div>
      <button type="submit" data-label-name="bug" data-label-color="#ff0000" data-label-on="1"
              class="w-full text-foreground bg-brand-500/10 hover:bg-brand-500/15"><span>bug</span><span data-label-check>✓</span></button>`;
    const option = document.querySelector("button");
    beginEdit({ field: "labels", taskId: 5, value: "1", meta: META, ledger, option });
    expect(document.querySelectorAll(".acta-label-pill").length).toBe(0);
    expect(option.querySelector("[data-label-check]")).toBeNull();
    expect(option.classList.contains("text-muted-foreground")).toBe(true);
  });
});

describe("ledger", () => {
  it("lets only the newest edit of a field revert", () => {
    document.body.innerHTML = TABLE_ROW;
    const first = edit("status", "in-progress");
    const second = edit("status", "done");
    const xhr1 = fakeXhr();
    const rejected = [];
    watchXhr(first, xhr1, (m) => rejected.push(m));
    xhr1.respond(500, "boom");
    expect(document.querySelector("tr").dataset.status).toBe("done");
    expect(rejected).toEqual([]);
    expect(second.isLatest()).toBe(true);
  });

  it("settles on success and leaves the new value", () => {
    document.body.innerHTML = TABLE_ROW;
    const handle = edit("status", "done");
    const xhr = fakeXhr();
    watchXhr(handle, xhr, () => {
      throw new Error("must not reject");
    });
    xhr.respond(200, "<div></div>");
    expect(document.querySelector("tr").dataset.status).toBe("done");
    expect(handle.revert()).toBe(false);
  });

  it("reverts on a network failure", () => {
    document.body.innerHTML = TABLE_ROW;
    const handle = edit("status", "done");
    const xhr = fakeXhr();
    const messages = [];
    watchXhr(handle, xhr, (m) => messages.push(m));
    xhr.dispatchEvent(new Event("error"));
    expect(document.querySelector("tr").dataset.status).toBe("to-do");
    expect(messages[0]).toMatch(/Network error/);
  });

  it("keeps the selection mark through a revert", () => {
    document.body.innerHTML = TABLE_ROW;
    const row = document.querySelector("tr");
    const snap = snapshotNode(row);
    row.setAttribute("data-selected", "1");
    row.setAttribute("data-status", "done");
    restoreNode(snap);
    expect(row.getAttribute("data-selected")).toBe("1");
    expect(row.getAttribute("data-status")).toBe("to-do");
  });
});

describe("rejectionMessage", () => {
  it("reads the JSON detail", () => {
    expect(rejectionMessage(422, '{"detail": "Fill the assignee", "missing": ["assignee"]}')).toBe("Fill the assignee");
  });

  it("does not echo an HTML error page", () => {
    expect(rejectionMessage(500, "<html>trace</html>")).toBe("Change not saved (500).");
  });
});
