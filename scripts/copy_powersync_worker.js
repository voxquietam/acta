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

// The maps are dropped above, so their trailing references must go too:
// collectstatic's manifest storage fails the whole deploy on a JS file
// whose ``sourceMappingURL`` points at a missing file.
const stripMapRefs = (dir) => {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const file = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      stripMapRefs(file);
    } else if (entry.name.endsWith(".js")) {
      const text = fs.readFileSync(file, "utf8");
      const stripped = text.replace(/\n?\/\/# sourceMappingURL=\S+\s*$/, "\n");
      if (stripped !== text) {
        fs.writeFileSync(file, stripped);
      }
    }
  }
};
stripMapRefs(out);
