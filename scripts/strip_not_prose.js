/**
 * Drop the ``not-prose`` escape hatch from ``static/css/prose.bundle.css``.
 *
 * ``@tailwindcss/typography`` wraps every rule in
 * ``:not(:where([class~="not-prose"],[class~="not-prose"] *))``. The
 * ``[class~=…] *`` half makes Chromium invalidate the whole subtree on ANY
 * class change of ANY element: toggling one class on ``<html>`` cost a
 * 20 ms full-page style recalc on All Tasks (84k nodes), which alone broke
 * the 16 ms budget for a row-checkbox click. Acta never uses
 * ``not-prose``, so the guard is stripped after the build. The ``:where()``
 * wrapper stays, so specificity — and the look — is unchanged.
 *
 * Run by ``npm run build:css:prose`` right after Tailwind.
 *
 * Usage: node scripts/strip_not_prose.js static/css/prose.bundle.css
 */
const fs = require("fs");

/**
 * Remove every ``not-prose`` guard from the stylesheet at ``path``.
 *
 * @param {string} path Path of the built CSS file, rewritten in place.
 * @returns {number} How many guards were removed.
 */
function stripNotProse(path) {
  const css = fs.readFileSync(path, "utf8");
  const guard = /:not\(:where\(\[class~=["']?not-prose["']?\],\[class~=["']?not-prose["']?\] \*\)\)/g;
  const count = (css.match(guard) || []).length;
  fs.writeFileSync(path, css.replace(guard, ""));
  return count;
}

const target = process.argv[2];
if (!target) {
  console.error("usage: node scripts/strip_not_prose.js <prose.bundle.css>");
  process.exit(2);
}
const removed = stripNotProse(target);
if (fs.readFileSync(target, "utf8").includes("not-prose")) {
  console.error(`strip_not_prose: a not-prose selector survived in ${target}; the typography output changed shape`);
  process.exit(1);
}
console.log(`strip_not_prose: removed ${removed} not-prose guards from ${target}`);
