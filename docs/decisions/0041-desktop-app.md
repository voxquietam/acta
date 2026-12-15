# 0041 — Desktop app: a Tauri 2 shell over the hosted web app

**Status:** accepted · 2026-12-15 (stream S9 of the UI speed-up plan)

## Context

Users asked for an installable app instead of the PWA (ADR 0029): a real
installer, a tray icon with the unread count, a global hotkey to create a
task, native notifications, launch at login and `acta://` links. The web
app itself is server-rendered (ADR 0014) and is getting faster through
S1-S8; a second client codebase would double the UI work.

## Decision

- **Tauri 2**, not Electron: the installer is a few MB instead of ~100 MB
  because it uses the OS webview (WebView2, WKWebView, WebKitGTK), and the
  Rust core gives tray, hotkey, notification, autostart, deep-link,
  single-instance and updater plugins out of the box.
- **Thin shell.** The window loads the production URL (`ACTA_SERVER_URL`
  overrides it) and keeps the session cookie in the webview's own store.
  No HTML, CSS or JS of the app ships in the installer, so every deploy
  reaches desktop users at once and the server needs no changes.
- **Bridge from the outside.** `desktop/src-tauri/src/bridge.js` is an
  initialisation script that runs before the page's scripts, only on the
  server origin. It wraps `EventSource` to see `notification.created` on
  the page's existing SSE stream (no second connection), watches
  `#inbox-badge` for the count, and reuses the `c` hotkey for quick create.
- **Least IPC.** The server origin gets a runtime capability for exactly
  two app commands, `set_unread` and `notify`; no shell, file system or
  updater access from web content. Links to other origins open in the
  system browser; Google sign-in stays in the window.
- **Releases on GitHub.** `desktop-v*` tags build macOS universal, Windows
  x64 and Linux x64 installers in `.github/workflows/desktop.yml` and
  publish a release that is never marked "latest" (web releases keep that).
  The updater polls `latest.json` on a fixed `desktop-updater` release,
  signed with a Tauri minisign key whose public half comes from a repo
  variable at build time.

## Consequences

- On macOS the app runs in WebKit, not Chromium. After S3/S6 the heavy
  pages are virtualised, which is why S9 waited for S6.
- Builds are not OS-signed until certificates are bought; users confirm
  the first launch. Self-update keeps working without OS signing.
- Google may refuse OAuth in embedded webviews; e-mail/password login
  works. If that bites, move Google sign-in to the system browser with a
  one-time token handed back through an `acta://` link.
- When S8 (local-first) lands, its SQLite can live in the app data folder
  for instant start and offline use; that is a later change.
