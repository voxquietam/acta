// Desktop bridge, injected by the Tauri shell into every page it loads.
//
// It runs before the page's own scripts and does nothing outside the ACTA
// server origin, so a page the user navigates to elsewhere (Google sign-in)
// gets no access to the native commands. Everything here observes the web
// app from the outside: the server needs no desktop-specific code.
(function () {
  "use strict";
  const ORIGIN = "__ACTA_ORIGIN__";
  if (window.location.origin !== ORIGIN || window.__actaDesktop) return;

  const ipc = window.__TAURI_INTERNALS__;
  const invoke = (cmd, args) => (ipc ? ipc.invoke(cmd, args || {}).catch(() => {}) : Promise.resolve());

  // ``notification.created`` arrives on the page's single SSE stream, which
  // acta.js opens and owns. Wrapping EventSource lets the bridge see the same
  // events without a second connection to the server.
  const NativeEventSource = window.EventSource;
  if (NativeEventSource) {
    window.EventSource = function (url, init) {
      const source = new NativeEventSource(url, init);
      source.addEventListener("notification.created", onNotificationEvent);
      return source;
    };
    window.EventSource.prototype = NativeEventSource.prototype;
    Object.assign(window.EventSource, {
      CONNECTING: NativeEventSource.CONNECTING,
      OPEN: NativeEventSource.OPEN,
      CLOSED: NativeEventSource.CLOSED,
    });
  }

  function textOf(html) {
    const doc = new DOMParser().parseFromString(html || "", "text/html");
    return (doc.body.textContent || "").replace(/\s+/g, " ").trim();
  }

  function onNotificationEvent(e) {
    let d;
    try {
      d = JSON.parse(e.data);
    } catch (_) {
      return;
    }
    // Same filters acta.js applies to the sidebar badge: project updates live
    // in their own tab, and only the active workspace counts.
    if (!d || d.kind === "project_update") return;
    const app = document.getElementById("app-content");
    const activeWs = app && app.dataset.activeWorkspace;
    if (d.workspace_id != null && activeWs && String(d.workspace_id) !== String(activeWs)) return;
    if (typeof d.unread === "number") invoke("set_unread", { count: d.unread });
    const body = textOf(d.row_html).slice(0, 240);
    if (body && !document.hasFocus()) invoke("notify", { title: "ACTA", body: body });
  }

  function readBadge() {
    const badge = document.getElementById("inbox-badge");
    if (!badge) return null;
    const n = parseInt((badge.textContent || "").trim(), 10);
    return Number.isFinite(n) ? n : 0;
  }

  let lastCount = null;
  function syncBadge() {
    const n = readBadge();
    if (n === null || n === lastCount) return;
    lastCount = n;
    invoke("set_unread", { count: n });
  }

  function watchBadge() {
    syncBadge();
    // The badge node is swapped out-of-band by HTMX and by the SSE handler,
    // so watch the whole body rather than the node itself.
    new MutationObserver(syncBadge).observe(document.body, { childList: true, subtree: true, characterData: true });
  }

  function quickCreate() {
    const root = document.getElementById("modal-root");
    if (root && root.innerHTML.trim() !== "") return;
    if (document.activeElement && document.activeElement !== document.body) document.activeElement.blur();
    // acta.js binds the "c" hotkey to its create-task modal; firing the same
    // key keeps one code path for project/epic prefill.
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "c", bubbles: true, cancelable: true }));
  }

  window.__actaDesktop = { quickCreate: quickCreate };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", watchBadge);
  } else {
    watchBadge();
  }
})();
