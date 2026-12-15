/**
 * Unit tests for the task-selection helpers.
 *
 * The DOM side (the delegated checkbox handler, painting
 * ``data-selected`` on rows, the shared labels popover) lives in
 * static/js/acta.js; these pin down which rows a change touches.
 */
import { describe, it, expect } from "vitest";
import { selectionDiff, rangeIds, groupState, withIds } from "../selection.js";

describe("selectionDiff", () => {
  it("returns nothing for equal sets", () => {
    expect(selectionDiff(new Set([1, 2]), new Set([2, 1]))).toEqual([]);
  });

  it("returns removed and added ids", () => {
    const changed = selectionDiff(new Set([1, 2, 3]), new Set([2, 3, 4]));
    expect(changed.sort()).toEqual([1, 4]);
  });

  it("returns every id when the selection is cleared", () => {
    expect(selectionDiff(new Set([5, 6]), new Set()).sort()).toEqual([5, 6]);
  });
});

describe("rangeIds", () => {
  const ids = [10, 11, 12, 13, 14];

  it("returns the rows between anchor and target, both included", () => {
    expect(rangeIds(ids, 11, 13)).toEqual([11, 12, 13]);
  });

  it("works upwards", () => {
    expect(rangeIds(ids, 14, 12)).toEqual([12, 13, 14]);
  });

  it("falls back to the target without an anchor", () => {
    expect(rangeIds(ids, null, 12)).toEqual([12]);
  });

  it("falls back to the target when the anchor is no longer listed", () => {
    expect(rangeIds(ids, 99, 12)).toEqual([12]);
  });

  it("falls back to the target when the target is not listed", () => {
    expect(rangeIds(ids, 11, 99)).toEqual([99]);
  });
});

describe("groupState", () => {
  it("is none for an empty group", () => {
    expect(groupState([], new Set([1]))).toBe("none");
  });

  it("is none, some or all", () => {
    expect(groupState([1, 2], new Set())).toBe("none");
    expect(groupState([1, 2], new Set([2]))).toBe("some");
    expect(groupState([1, 2], new Set([1, 2, 3]))).toBe("all");
  });
});

describe("withIds", () => {
  it("adds ids without touching the input", () => {
    const before = new Set([1]);
    const after = withIds(before, [2, 3], true);
    expect([...after].sort()).toEqual([1, 2, 3]);
    expect([...before]).toEqual([1]);
  });

  it("removes ids", () => {
    expect([...withIds(new Set([1, 2, 3]), [1, 3], false)]).toEqual([2]);
  });
});
