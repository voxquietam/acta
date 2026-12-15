// Keep only what the browser loads from PowerSync's pre-bundled worker
// (ADR 0042): drop source maps and the encrypted (``mc-``) SQLite builds,
// which Acta never opens. Runs after ``powersync-web copy-assets``.
const fs = require("fs");
const path = require("path");

const tmp = path.join("static", "local_first", "tmp", "@powersync");
const out = path.join("static", "local_first", "worker");
fs.rmSync(out, { recursive: true, force: true });
fs.cpSync(tmp, out, {
  recursive: true,
  filter: (src) => !src.endsWith(".map") && !path.basename(src).startsWith("mc-"),
});
fs.rmSync(path.join("static", "local_first", "tmp"), { recursive: true, force: true });
