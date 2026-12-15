/**
 * Pure helpers for the task selection (bulk operations).
 *
 * Task rows carry no Alpine bindings of their own: a row used to hold
 * ``:checked`` / ``:data-selected`` / ``:class`` expressions on
 * ``$store.selection``, so every checkbox click re-evaluated thousands
 * of expressions (130 ms on 3000 tasks). The store now paints only the
 * rows whose state changed, and one delegated click handler serves every
 * row checkbox. What decides *which* rows change lives here so it can be
 * tested without a browser.
 *
 * Same sync caveat as static_src/js/lib/filter.js and sort.js — the
 * mirrored copy lives in static/js/acta.js and must be edited by hand
 * until acta becomes a proper bundle.
 *
 * Test coverage: static_src/js/lib/__tests__/selection.test.js.
 */

/**
 * Return the ids whose membership differs between two selections.
 *
 * @param {Set<number>} prev Selection before the change.
 * @param {Set<number>} next Selection after the change.
 * @returns {number[]} Ids present in exactly one of the two sets.
 */
export function selectionDiff(prev, next) {
  const changed = [];
  prev.forEach((id) => {
    if (!next.has(id)) changed.push(id);
  });
  next.forEach((id) => {
    if (!prev.has(id)) changed.push(id);
  });
  return changed;
}

/**
 * Return the ids between two rows of an ordered list, both included.
 *
 * Used by Shift+click: the anchor is the row clicked last, the target is
 * the row clicked now. Order follows the list, whichever end is first.
 *
 * @param {number[]} orderedIds Ids of the visible rows, top to bottom.
 * @param {number|null} anchorId Id clicked last, or ``null``.
 * @param {number} targetId Id clicked now.
 * @returns {number[]} The range, or ``[targetId]`` when the anchor is
 *     unknown or no longer listed.
 */
export function rangeIds(orderedIds, anchorId, targetId) {
  const to = orderedIds.indexOf(targetId);
  const from = anchorId == null ? -1 : orderedIds.indexOf(anchorId);
  if (to === -1 || from === -1) return [targetId];
  const lo = Math.min(from, to);
  const hi = Math.max(from, to);
  return orderedIds.slice(lo, hi + 1);
}

/**
 * Summarise how much of a group of rows is selected.
 *
 * @param {number[]} ids Ids of the group's visible rows.
 * @param {Set<number>} selected Current selection.
 * @returns {"none"|"some"|"all"} ``"none"`` for an empty group too.
 */
export function groupState(ids, selected) {
  let on = 0;
  for (let i = 0; i < ids.length; i++) {
    if (selected.has(ids[i])) on += 1;
  }
  if (on === 0) return "none";
  return on === ids.length ? "all" : "some";
}

/**
 * Return the selection after setting a group of ids on or off.
 *
 * @param {Set<number>} selected Current selection; not modified.
 * @param {number[]} ids Ids to change.
 * @param {boolean} on ``true`` to add them, ``false`` to remove them.
 * @returns {Set<number>} A new set.
 */
export function withIds(selected, ids, on) {
  const next = new Set(selected);
  ids.forEach((id) => {
    if (on) next.add(id);
    else next.delete(id);
  });
  return next;
}
