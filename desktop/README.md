# ACTA desktop

A Tauri 2 shell around the hosted web app (ADR 0041). The window loads
`https://actaspace.com`; the app adds what a browser tab cannot:

| Feature | How |
|---|---|
| Unread count | Dock badge (macOS, Linux), window title and tray tooltip, read from the web app's inbox badge |
| Notifications | Native notifications for `notification.created` events while the window is not focused |
| Quick create | `Ctrl+Alt+N` (`Cmd+Option+N` on macOS) from anywhere opens the create-task modal |
| Tray | Open, New task, Launch at login, Check for updates, Quit. Closing the window keeps the app in the tray |
| Deep links | `acta://ksu24/projects/HRW/12` opens `https://actaspace.com/ksu24/projects/HRW/12` |
| Self-update | Polls `latest.json` on the `desktop-updater` GitHub release 15 s after start |

The server needs no desktop-specific code: `src-tauri/src/bridge.js` is
injected into every page of the server origin and talks to two Rust
commands (`set_unread`, `notify`). Only the server origin gets IPC, and
only those two commands.

## Develop

Needs Rust (stable), Node 22, and on Linux the WebKitGTK headers
(`libwebkit2gtk-4.1-dev libgtk-3-dev libayatana-appindicator3-dev librsvg2-dev libxdo-dev`).

```bash
cd desktop
npm ci
ACTA_SERVER_URL=http://localhost:8001 npm run dev   # against a local server
npm run build                                       # installers for this OS
cd src-tauri && cargo test && cargo clippy --all-targets -- -D warnings
```

`ACTA_SERVER_URL` also works at build time to bake in another server.
Icons are generated from `static/img/brand/logo-mark.svg` with `npm run icons`.

## Release

1. Bump `version` in `src-tauri/tauri.conf.json`, `src-tauri/Cargo.toml` and `package.json`.
2. Tag and push: `git tag desktop-v0.2.0 && git push origin desktop-v0.2.0`.
3. `.github/workflows/desktop.yml` builds macOS (universal dmg), Windows
   (NSIS + MSI) and Linux (AppImage + deb), publishes release
   `desktop-v0.2.0` and refreshes `latest.json` on `desktop-updater`.

Every push to `master`, `dev` or `perf/**` that touches `desktop/` builds
the same installers as workflow artifacts, without a release.

### One-time setup for self-update

```bash
npx tauri signer generate -w ~/.tauri/acta-updater.key
```

- Repository secret `TAURI_SIGNING_PRIVATE_KEY`: contents of `~/.tauri/acta-updater.key`
  (and `TAURI_SIGNING_PRIVATE_KEY_PASSWORD` if you set one).
- Repository variable `TAURI_UPDATER_PUBKEY`: contents of `~/.tauri/acta-updater.key.pub`.

Keep the private key safe: losing it means installed apps cannot be updated
and have to be reinstalled by hand.

### Code signing (not set up)

Builds are unsigned. macOS shows "unidentified developer" (right-click,
Open, once); Windows SmartScreen shows "More info, Run anyway". Signing
needs an Apple Developer account (99 USD a year, plus notarisation) and a
Windows code-signing certificate; both plug into the same workflow through
secrets once bought.
