// Cross-cutting helpers for the Acta frontend.
// See docs/decisions/0014-frontend-architecture.md.
//
// Public window surface (every entry below is a load-order anchor for
// templates that reference it; renames break inline scripts that this
// file is the SSR-time peer of):
//
//   window.acta.csrfToken()                 cookie reader, fetch() helper
//   window.acta.loadRecents()               command-palette "Recents" backing store
//   window.acta.recordRecentTask(entry)     command-palette write side
//   window.acta.promoteTask(slugPrefix, n, status, taskId)  status PATCH from inline list-view chip
//   window.acta.exportQuery()               URL builder for CSV/JSON export buttons
//   window.acta.removeFilter(name, value)   filter-strip chip ✕
//   window.acta.toggleFilter(name, value)   filter-strip chip toggle
//   window.acta.clearFilter(name)           filter-strip clear-all
//   window.acta.updateStickyStack(container) z-index recompute for sticky-pinned rows
//   window.acta.updateStripCounters(strip)  +N off-screen chip counter
//   window.acta.updateScrollFades(target)   data-overflow-* attribute toggle
//   window.acta.createTaskFromText(text)    hotkey + selection-bubble create
//   window.acta.actaLightbox(img)           image preview opener (templates use inline onclick)
//   window.actaLoadPanels(basePath)         lazy-fetch [data-panel-slot]
//   window.actaApplyFilters({force})        re-run client-side filter pass
//                                           (force: no server refetch is coming)
//   window.actaToast(msg, level, ms)        global toast queue; safe before alpine:init
//   window.actaBulkPatch(updates, opts)     bulk action bar PATCH driver
//   window.actaBulkDelete()                 bulk action bar DELETE driver
//   window.actaBulkArchive()                bulk action bar archive driver
//   window.actaOpenBulkMenu(x, y)           context-menu opener (multi-select mode)
//   window.actaForceApplySelfEvent(id)      opt task into self-SSE replay (ADR 0015 self-filter bypass)
//   window.actaOptimisticEdit(field, id, v) show an inline edit before the POST answers (S4); {revert, settle}
//   window.__actaInvalidatePageCache()      clear nav-router page cache (ADR 0024); fired on writes + SSE
//   window.__actaForceApplySelf             Set<taskId>; consulted by SSE handler's self-filter
//   window.__tlAfterFilter                  filter -> timeline today-line redraw callback
//   window.__tlRanAt                        diagnostic timestamp; debug only
//
// Anything not in this list is private to the IIFE. When adding a new
// window.* export, update this map AND audit/wave3/01-acta-js.md §4.

(function () {
  // Append ``modal=1`` to a task URL, whatever it already carries.
  //
  // Task links now include a ``?w=<workspace>`` hint (a slug prefix is
  // unique per workspace, not globally, so a bare URL can name two
  // tasks). Blind ``url + "?modal=1"`` turned those into
  // ``…?w=ksu24?modal=1`` — a second "?" the server reads as part of the
  // first value, so the hint silently stopped working.
  function withModalParam(url) {
    return url + (url.indexOf("?") === -1 ? "?" : "&") + "modal=1";
  }

  // CSRF token retrieval for fetch() calls outside HTMX.
  function getCookie(name) {
    const value = `; ${document.cookie}`;
    const parts = value.split(`; ${name}=`);
    if (parts.length === 2) return parts.pop().split(";").shift();
    return null;
  }

  // Command-palette "Recents" storage. Lives here so ``acta.js`` (which
  // owns ``window.acta``) is the single source of truth — the palette
  // template's inline script just reads via ``window.acta.loadRecents``.
  // Loading order matters: acta.js is included at the *end* of base.html
  // and overwrites ``window.acta = {...}`` wholesale, so anything the
  // palette template assigned earlier (it runs in the body block above)
  // would be wiped. Define the recents helpers here and the palette
  // becomes a pure consumer.
  const RECENTS_KEY = "acta:recent-tasks";
  const RECENTS_CAP = 6;

  function loadRecents() {
    try {
      const raw = window.localStorage.getItem(RECENTS_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.slice(0, RECENTS_CAP) : [];
    } catch (e) {
      return [];
    }
  }

  function recordRecentTask(entry) {
    if (!entry || !entry.slug || !entry.url) return;
    const remaining = loadRecents().filter((r) => r.slug !== entry.slug);
    remaining.unshift({
      slug: entry.slug,
      title: entry.title || "",
      project: entry.project || "",
      url: entry.url,
    });
    try {
      window.localStorage.setItem(RECENTS_KEY, JSON.stringify(remaining.slice(0, RECENTS_CAP)));
    } catch (e) {
      // Quota exceeded / privacy mode — recents silently skip.
    }
  }

  // ``Object.assign`` instead of wholesale assignment: any earlier inline
  // script (currently only the command palette in ``_command_palette.html``)
  // that touched ``window.acta`` before this bundle loaded keeps its
  // properties intact, and a future late-loaded peer can't accidentally
  // clobber our exports.
  // Style note: helpers defined as named functions earlier in the file
  // (loadRecents, recordRecentTask) are exported by reference; helpers
  // that read template-only context (promoteTask, exportQuery, the
  // filter helpers) are defined inline because they don't need to be
  // callable from other places in this file. Either pattern is fine —
  // don't refactor for symmetry alone.
  window.acta = Object.assign(window.acta || {}, {
    csrfToken: () => getCookie("csrftoken"),
    updateStickyStack: null, // assigned below once defined
    loadRecents,
    recordRecentTask,

    // Quick-promote a backlog task one stage (planned → ready → to-do)
    // from any list row. Posts to the same ``set_task_status`` endpoint
    // the status cell uses; the server's SSE broadcast carries
    // ``row_html_list`` + ``section_keys_list`` so ``applyRowHtmlList``
    // re-anchors the row in place. We opt this task's id into the self-
    // event force-apply set so our own broadcast survives the self-
    // filter (normally suppressed to avoid kanban double-flash on drag).
    promoteTask(slugPrefix, number, status, taskId) {
      // ``fetch`` (not HTMX) — the global ``htmx:responseError`` toast
      // skips this path, so surface failures manually otherwise the
      // chip click is silent and the user can't tell whether the
      // server rejected or just hasn't applied yet.
      if (taskId && window.actaForceApplySelfEvent) {
        window.actaForceApplySelfEvent(taskId);
      }
      const edit = taskId && window.actaOptimisticEdit ? window.actaOptimisticEdit("status", taskId, status) : null;
      fetch(`/projects/${slugPrefix}/${number}/status/`, {
        method: "POST",
        headers: {
          "X-CSRFToken": getCookie("csrftoken"),
          "Content-Type": "application/x-www-form-urlencoded",
          Accept: "application/json",
        },
        body: "status=" + encodeURIComponent(status),
      })
        .then(async (r) => {
          if (r.ok) {
            if (edit) edit.settle();
            return;
          }
          if (edit) edit.revert();
          // Required-on-transition rejection arrives as 422 with
          // ``{detail, missing}`` JSON — open the task modal and pop the
          // first missing field's picker so the user can fix it inline
          // instead of staring at a toast. Same flow the kanban DnD uses
          // (see ``handleKanbanDrop``).
          let missing = [];
          let detail = "";
          try {
            const data = await r.json();
            if (Array.isArray(data?.missing)) missing = data.missing;
            if (typeof data?.detail === "string") detail = data.detail;
          } catch (_) { /* non-JSON body */ }
          if (missing.length && window.htmx) {
            window.htmx
              .ajax("GET", `/projects/${slugPrefix}/${number}/?modal=1`, {
                target: "#modal-root",
                swap: "innerHTML",
              })
              .then(() => {
                requestAnimationFrame(() => {
                  requestAnimationFrame(() => {
                    window.dispatchEvent(
                      new CustomEvent("acta:open-task-field", { detail: { field: missing[0] } }),
                    );
                  });
                });
              });
            if (window.actaToast) window.actaToast(detail || "Fill required fields to promote.", "warning");
            return;
          }
          if (window.actaToast) {
            window.actaToast(detail || `Couldn't promote task (${r.status}).`, "error");
          }
        })
        .catch(() => {
          if (edit) edit.revert();
          if (window.actaToast) window.actaToast("Network error — task not promoted.", "error");
        });
    },

    // Querystring for the "Export filtered tasks" button. Most filters are
    // mirrored into the URL by ``applyClientFilters``, so the export already
    // matches the view — except ``show_backlog`` (deliberately not mirrored,
    // see applyClientFilters). Append its current toggle state so the export
    // reflects whether the backlog is showing.
    exportQuery() {
      const params = new URLSearchParams(window.location.search);
      const cb = document.querySelector('input[name="show_backlog"][value="1"]');
      if (cb) {
        params.delete("show_backlog");
        params.set("show_backlog", cb.checked ? "1" : "0");
      }
      const qs = params.toString();
      return qs ? "?" + qs : "";
    },


    // Untoggle one filter value (e.g. ``status=to-do``) inside the
    // sidebar form and re-submit so HTMX refreshes the result list.
    // Dispatches a real ``change`` event so per-row Alpine handlers
    // (assignee / project sticky-stack rows) update their state.
    removeFilter(name, value) {
      const form = document.getElementById("filter-form");
      if (!form) return;
      const inp = form.querySelector(
        `input[name="${name}"][value="${CSS.escape(value)}"]`,
      );
      if (!inp) return;
      inp.checked = false;
      inp.dispatchEvent(new Event("change", { bubbles: true }));
    },

    // Click-cell-to-filter helper. Each filterable cell in the task
    // table / list rows calls this with the filter ``name`` and value;
    // we find the matching label by stable ``data-filter-name`` /
    // ``data-filter-value`` attrs and dispatch a click. The input's
    // own ``name`` attribute is reactive on the chip's tri-state
    // Alpine, so a direct ``name=`` selector is fragile.
    //
    // Search is document-wide on purpose: status / priority / project
    // / label chips live inside ``#filter-form``, but the assignee
    // strip sits ABOVE the form (its inputs are associated via
    // ``form="filter-form"`` instead of nesting). One helper covers
    // both surfaces.
    //
    // Native ``<label>`` click → checkbox toggle → existing
    // ``@change`` handler runs and submits the form. Toggling an
    // already-active value clicks the label a second time, flipping
    // it off — same UX as clicking the sidebar chip twice.
    toggleFilter(name, value) {
      const label = document.querySelector(
        `label[data-filter-name="${name}"][data-filter-value="${CSS.escape(String(value))}"]`,
      );
      if (!label) return;
      label.click();
    },

    // Clear a non-value filter input (search ``q`` or the lone
    // ``show_done`` toggle) and re-submit.
    clearFilter(name) {
      const form = document.getElementById("filter-form");
      if (!form) return;
      const inp = form.querySelector(`input[name="${name}"]`);
      if (!inp) return;
      if (inp.type === "checkbox" || inp.type === "radio") {
        inp.checked = false;
        inp.dispatchEvent(new Event("change", { bubbles: true }));
      } else {
        inp.value = "";
        form.requestSubmit();
      }
    },
  });

  // Lazy-load a single panel body on demand. Server renders only the
  // active view (table / kanban / list / backlog / archive / timeline)
  // inline and leaves empty ``[data-panel-slot]`` placeholders for the
  // rest. We do **not** prefetch the inactive panels in the background
  // any more — on a populated workspace with chip filters in URL each
  // panel's ``?panel=<key>`` lazy request walks the same queryset and
  // can ship multi-MB of HTML; preloading six of them in parallel was
  // burning cold-load time for views the user never looked at. Instead,
  // each panel loads exactly when the user lands on its tab
  // (``viewMode.set`` → ``actaLoadPanels``) and again whenever filter
  // chips change (``schedulePanelRefresh`` invalidates the cached slots
  // so the next switch refetches with the new URL).
  // Reference-counted top-of-viewport progress bar. Any call that takes
  // long enough to feel slow (panel refetch, lazy panel first-load) wraps
  // its fetch in ``progressStart()`` / ``progressEnd()``; the CSS keys off
  // ``<html data-acta-loading="1">`` so multiple parallel calls don't
  // flicker the bar on and off — it stays until the last in-flight one
  // settles.
  let __progressCount = 0;
  let __progressWatchdog = null;
  // Hard ceiling on how long the bar may stay visible. If a ``progressEnd``
  // is ever missed (a fetch that never settles, a superseded request, an
  // error path that skips ``.finally``), the bar would otherwise spin
  // forever — observed on prod as "create task → loader hangs" with the
  // server already idle. The watchdog force-clears the bar and warns so a
  // dropped counter degrades to a stale-but-usable page, never a silent
  // infinite spinner. (Won't fire if the main thread is genuinely blocked —
  // that's a different bug — but covers the ref-count-leak case.)
  const __PROGRESS_MAX_MS = 15000;
  function progressStart() {
    __progressCount += 1;
    if (__progressCount === 1) document.documentElement.dataset.actaLoading = "1";
    if (__progressWatchdog) clearTimeout(__progressWatchdog);
    __progressWatchdog = setTimeout(() => {
      __progressWatchdog = null;
      if (__progressCount !== 0) {
        __progressCount = 0;
        delete document.documentElement.dataset.actaLoading;
        if (window.actaToast) {
          window.actaToast("Still loading — the page may be out of date, try refreshing.", "warning");
        }
      }
    }, __PROGRESS_MAX_MS);
  }
  function progressEnd() {
    if (__progressCount > 0) __progressCount -= 1;
    if (__progressCount === 0) {
      delete document.documentElement.dataset.actaLoading;
      if (__progressWatchdog) {
        clearTimeout(__progressWatchdog);
        __progressWatchdog = null;
      }
    }
  }

  function loadPanel(key) {
    if (!key || !window.htmx) return;
    const slot = document.querySelector(`[data-panel-slot="${key}"]`);
    if (!slot) return;
    if (slot.children.length > 0) return; // already filled
    if (slot.dataset.panelLoading === "true") return; // request in flight
    const url = new URL(window.location.href);
    url.searchParams.set("panel", key);
    slot.dataset.panelLoading = "true";
    progressStart();
    Promise.resolve(
      window.htmx.ajax("GET", url.pathname + url.search, {
        target: slot,
        swap: "innerHTML",
      }),
    ).finally(() => {
      slot.dataset.panelLoading = "false";
      progressEnd();
    });
  }
  // Exposed for ``viewMode.set`` to call when the user lands on a tab
  // whose slot is still empty.
  window.actaLoadPanels = function () {
    const active = window.Alpine && window.Alpine.store && window.Alpine.store("viewMode");
    if (active && active.current) loadPanel(active.current);
  };

  // Chip-toggle handling. The sidebar / strip filter pass updates the
  // URL via ``replaceState``; the rendered panels in the DOM still
  // reflect the previous URL params and need to refetch. We bypass
  // ``htmx.ajax`` for the active panel — its ``swap: "innerHTML"``
  // pipeline clears the target then inserts the parsed fragment in
  // separate microtasks, which let the browser paint a blank frame
  // between them (visible as "one row briefly disappears then reappears"
  // when chips change). Native ``replaceChildren`` swaps in one
  // operation, so the panel stays populated until the new HTML lands.
  // Inactive slots are emptied so the next view-switch re-lazy-loads.
  // Debounced 50 ms so bursts of chip clicks coalesce into one request
  // without adding visible single-click latency.
  // Apply a freshly-fetched ``_facets.html`` payload. Each top-level element
  // is a self-identified facet container (``#filter-project-rows``,
  // ``#assignee-strip-chips``, …) — morph it into the matching DOM node by
  // id. Wholesale ``replaceChildren`` (NOT idiomorph) + an explicit
  // ``initTree`` per fresh child: each row/chip is its own Alpine component,
  // and morphing brand-new nodes in leaves them un-initialised — ``x-show``
  // stops hiding the extra check glyphs (rows sprout 3 checkboxes) and chip
  // single-pick stops working. The container stays mounted, so its own Alpine
  // + the project search input's focus survive.
  function applyFacets(html) {
    if (html == null) return;
    const tmpl = document.createElement("template");
    tmpl.innerHTML = html.trim();
    Array.from(tmpl.content.children).forEach((fresh) => {
      if (!fresh.id) return;
      const target = document.getElementById(fresh.id);
      if (!target) return;
      target.replaceChildren(...fresh.children);
      if (window.Alpine && window.Alpine.initTree) {
        Array.from(target.children).forEach((child) => window.Alpine.initTree(child));
      }
      if (window.htmx) window.htmx.process(target);
    });
    window.dispatchEvent(new CustomEvent("sticky-row-toggled"));
  }

  // Refresh the active panel AND the project facet rows as ONE coordinated
  // update: both are fetched in parallel and applied together (Promise.all)
  // so the task list and the filtered project list never paint at different
  // times. Project facets are server-computed (count per project under the
  // current filters, project axis excluded) so they need the round-trip;
  // folding them into this fetch keeps them in lock-step with the panel.
  // Debounced 50 ms so chip bursts coalesce into one round-trip.
  let panelRefreshTimer = null;
  function schedulePanelRefresh() {
    if (panelRefreshTimer) clearTimeout(panelRefreshTimer);
    panelRefreshTimer = setTimeout(() => {
      panelRefreshTimer = null;
      const store = window.Alpine && window.Alpine.store && window.Alpine.store("viewMode");
      const activeKey = store && store.current;
      // Resolve the active slot; bail entirely if it's mid-load so the
      // panel and facets never apply out of step (the next change re-fires).
      let activeSlot = null;
      let loading = false;
      document.querySelectorAll("[data-panel-slot]").forEach((slot) => {
        if (!slot.dataset.panelSlot) return;
        if (slot.dataset.panelSlot === activeKey) {
          activeSlot = slot;
          if (slot.dataset.panelLoading === "true") loading = true;
        } else {
          slot.innerHTML = ""; // drop stale; next view-switch re-lazy-loads
        }
      });
      if (loading) return;

      const search = new URL(window.location.href).search;
      const facetForm = document.getElementById("filter-form");
      const facetUrl = facetForm && facetForm.dataset.facetUrl;
      // ``null`` on anything but a 2xx: both applies below are gated on it,
      // so a failed refresh leaves what's on screen alone. Without the
      // ``r.ok`` guard a 500's error page ("Server Error (500)") was read as
      // HTML and swapped straight into the panel — the kanban board vanished
      // and, with it, the columns Sortable was bound to, so dragging silently
      // stopped working until something re-rendered the board.
      const okText = (r) => (r.ok ? r.text() : null);
      const facetFetch = facetUrl
        ? fetch(facetUrl + search, { headers: { "HX-Request": "true" }, credentials: "same-origin" })
            .then(okText)
            .catch(() => null)
        : Promise.resolve(null);

      let panelFetch = Promise.resolve(null);
      if (activeSlot) {
        const url = new URL(window.location.href);
        url.searchParams.set("panel", activeSlot.dataset.panelSlot);
        activeSlot.dataset.panelLoading = "true";
        panelFetch = fetch(url.pathname + url.search, {
          headers: { "HX-Request": "true" },
          credentials: "same-origin",
        })
          .then(okText)
          .catch(() => null);
      }

      progressStart();
      Promise.all([panelFetch, facetFetch])
        .then(([panelHtml, facetHtml]) => {
          // Apply both in the same tick so they paint together.
          if (activeSlot && panelHtml != null) {
            const tmpl = document.createElement("template");
            tmpl.innerHTML = panelHtml;
            activeSlot.replaceChildren(...tmpl.content.childNodes);
            if (window.htmx) window.htmx.process(activeSlot);
          }
          applyFacets(facetHtml);
          if (window.renderIcons) window.renderIcons();
          // ``fetch`` bypasses HTMX, so NONE of the ``htmx:afterSettle``
          // listeners fire — and the panel we just replaced is where most of
          // them do their work. Hand-listing them is what went wrong before:
          // only the filter pass was re-run, so a refreshed board came back
          // with its columns unbound from Sortable (cards would not drag
          // until some other swap re-bound them) and a refreshed table came
          // back with no scroll listener (the virtual window froze at its
          // first position, so scrolling past it showed blank space).
          // Dispatching the event itself keeps every present and future
          // listener in step. Safe to synthesise: no template subscribes to
          // it, and the one listener that reads ``detail`` bails out when
          // there is no ``requestConfig``.
          document.body.dispatchEvent(new CustomEvent("htmx:afterSettle", { bubbles: true, detail: {} }));
        })
        .finally(() => {
          if (activeSlot) activeSlot.dataset.panelLoading = "false";
          progressEnd();
        });
    }, 50);
  }
  window.actaSchedulePanelRefresh = schedulePanelRefresh;

  // Sidebar active-nav highlight. The sidebar element survives HTMX
  // boost navigation (only ``#app-content`` swaps), so Django's
  // template-time ``{% if current == "..." %}`` branch can't repaint
  // the active link — we toggle ``.acta-rail-active`` here based on
  // ``window.location.pathname`` instead. Runs on first paint and
  // after every HTMX swap (``htmx:afterSettle``); also runs on
  // ``popstate`` for browser back/forward.
  function refreshSidebarActive() {
    const path = window.location.pathname;
    document.querySelectorAll(".acta-rail-link[href]").forEach((a) => {
      let linkPath = "";
      try {
        linkPath = new URL(a.href, window.location.origin).pathname;
      } catch (_) {
        return;
      }
      // Default: exact match (top-level nav links — My Work, All Tasks,
      // Dashboard, Projects). Links marked ``data-nav-prefix`` (project
      // detail entries in the sidebar list) keep the highlight when the
      // user drills into a task inside the same project.
      const isPrefix = a.hasAttribute("data-nav-prefix");
      const active = isPrefix ? path.startsWith(linkPath) : linkPath === path;
      a.classList.toggle("acta-rail-active", active);
    });
  }
  refreshSidebarActive();
  document.body.addEventListener("htmx:afterSettle", refreshSidebarActive);
  window.addEventListener("popstate", refreshSidebarActive);

  // ---- Own the history navigation (boost + Back/Forward) ----------------
  //
  // htmx's built-in history is disabled (``historyEnabled: false`` in the
  // base.html htmx-config). Its async restore-on-miss couldn't keep up with
  // rapid Back/Forward — it dropped the last restore and left ``#app-content``
  // showing a page that didn't match the URL (Projects under ``/tasks/``). We
  // drive navigation ourselves:
  //
  //   * ``pageCache`` (keyed by URL) makes Back/Forward instant. We snapshot
  //     the page we're *leaving* synchronously, paired with the exact URL it
  //     was shown under (``lastUrl``) — so unlike htmx's debounced save there
  //     is no way to pair content with the wrong URL.
  //   * ``navToken`` keeps the fetch path (cache miss) latest-wins: an
  //     in-flight load is aborted and any late response ignored.
  //
  // hx-boost still swaps ``#app-content`` for forward clicks; we own the URL
  // push, the leave-snapshot, and the Back/Forward restore.
  let navToken = 0;
  let navAbort = null;
  let lastUrl = window.location.pathname + window.location.search;
  const pageCache = new Map();
  const PAGE_CACHE_MAX = 20;

  function currentUrl() {
    return window.location.pathname + window.location.search;
  }

  function snapshotInto(url) {
    const el = document.getElementById("app-content");
    if (!el || !url) return;
    pageCache.delete(url); // re-insert to refresh LRU order
    pageCache.set(url, el.innerHTML);
    while (pageCache.size > PAGE_CACHE_MAX) {
      pageCache.delete(pageCache.keys().next().value);
    }
  }

  // ``htmx.swap`` runs the full afterSwap/afterSettle lifecycle, so lazy
  // panels, SSE binding, icon render and active-nav all re-run on restore.
  function swapAppContent(html) {
    window.htmx.swap("#app-content", html, { swapStyle: "innerHTML" });
  }

  // Freshness guarantee: a cached snapshot is only safe to restore while the
  // underlying data hasn't changed. Any data mutation — an incoming SSE event
  // (someone else's edit, wired in ``bindWorkspaceHandlers``) or our own write
  // request below — drops the whole cache, so the next Back/Forward refetches
  // instead of showing a stale snapshot. Whole-cache clear is intentional: a
  // single task can appear on many pages and we can't cheaply tell which.
  function invalidatePageCache() {
    pageCache.clear();
    prefetchStore.clear(); // prefetched responses follow the same rule
  }
  window.__actaInvalidatePageCache = invalidatePageCache;

  // Our own writes (PATCH/POST/DELETE via htmx) → invalidate. SSE self-events
  // are dropped for DOM updates, so this is what catches edits that touch
  // pages other than the one we're on.
  document.body.addEventListener("htmx:afterRequest", (evt) => {
    const cfg = evt.detail && evt.detail.requestConfig;
    const verb = cfg && cfg.verb;
    const ok = evt.detail && evt.detail.successful;
    if (ok && verb && verb.toLowerCase() !== "get") invalidatePageCache();
  });

  function restorePage(url, token) {
    if (navAbort) navAbort.abort(); // cancel any earlier in-flight load
    // Instant path: we cached this page when we left it.
    if (pageCache.has(url)) {
      swapAppContent(pageCache.get(url));
      lastUrl = url;
      refreshSidebarActive();
      return;
    }
    // Miss: fetch fresh; ignore the response if a newer nav supersedes us.
    navAbort = new AbortController();
    fetch(url, {
      headers: { "HX-Request": "true", "HX-History-Restore-Request": "true" },
      credentials: "same-origin",
      signal: navAbort.signal,
    })
      .then((resp) => resp.text())
      .then((html) => {
        if (token !== navToken) return; // superseded
        const doc = new DOMParser().parseFromString(html, "text/html");
        const fresh = doc.getElementById("app-content");
        if (!fresh || !window.htmx) {
          window.location.assign(url); // can't extract → hard navigate
          return;
        }
        if (doc.title) document.title = doc.title;
        swapAppContent(fresh.innerHTML);
        lastUrl = url;
        snapshotInto(url);
        refreshSidebarActive();
      })
      .catch((err) => {
        if (err && err.name === "AbortError") return; // superseded → ignore
        window.location.assign(url); // network error → hard navigate
      });
  }

  // Browser Back/Forward.
  window.addEventListener("popstate", () => {
    snapshotInto(lastUrl); // save the page we're leaving (correct URL pairing)
    restorePage(currentUrl(), ++navToken);
  });

  // Forward navigation via hx-boost: snapshot the outgoing page just before
  // htmx replaces it. A boosted nav carries a ``requestConfig`` and targets
  // ``#app-content``; our own ``htmx.swap`` (no ``requestConfig``) and
  // lazy-panel swaps (target a slot) never trip this.
  document.body.addEventListener("htmx:beforeSwap", (evt) => {
    const d = evt.detail;
    if (d && d.requestConfig && d.target && d.target.id === "app-content") {
      snapshotInto(lastUrl);
    }
  });

  // After a boosted swap settles, push the new URL ourselves (htmx history is
  // off) and update ``lastUrl``.
  document.body.addEventListener("htmx:afterSettle", (evt) => {
    const cfg = evt.detail && evt.detail.requestConfig;
    const target = evt.detail && evt.detail.target;
    if (!cfg || !target || target.id !== "app-content") return;
    const url = cfg.path || (evt.detail.pathInfo && evt.detail.pathInfo.requestPath);
    if (!url) return;
    if (url !== currentUrl()) {
      navToken++; // forward nav supersedes any pending popstate load
      window.history.pushState({ acta: true }, "", url);
    }
    lastUrl = url;
    refreshSidebarActive();
  });

  // ---- Prefetch on intent (sidebar pages + task modal) ------------------
  //
  // Resting the pointer on a sidebar link or a task link for
  // ``PREFETCH_HOVER_MS``, or pressing it (mousedown / touchstart), starts
  // loading its response. When the click lands, ``htmx:confirm`` finds the
  // response in ``prefetchStore`` and swaps it in from memory instead of
  // letting htmx send the request again; a prefetch still in flight is
  // awaited, which still saves the time since it started.
  //
  // Responses stay in memory, never in the HTTP cache, so the freshness
  // rule of the page cache above applies to them: any SSE event or own
  // write clears both (``invalidatePageCache``), and a record older than
  // ``PREFETCH_TTL_MS`` is never used. See ADR 0024, "Prefetch on intent".
  //
  // The target rules and the store are mirrored from
  // static_src/js/lib/prefetch.js (tests in its ``__tests__``) — change
  // one, change the other.
  const PREFETCH_HOVER_MS = 120;
  const PREFETCH_TTL_MS = 15000;

  function firstSegment(path) {
    return (path || "").split("?")[0].split("/")[1] || "";
  }

  function prefetchTarget(el, loc) {
    if (!el || !el.closest) return null;
    const modalEl = el.closest("[data-task-modal]");
    const anchor = el.closest("a[href]");
    let kind;
    let raw;
    if (modalEl) {
      kind = "modal";
      raw = modalEl.getAttribute("href") || (modalEl.dataset && modalEl.dataset.taskUrl);
    } else if (anchor) {
      const boost = anchor.closest("[hx-boost]");
      if (!boost || boost.getAttribute("hx-boost") !== "true") return null;
      if (anchor.target && anchor.target !== "_self") return null;
      if (anchor.hasAttribute("download")) return null;
      kind = "page";
      raw = anchor.getAttribute("href");
    } else {
      return null;
    }
    const source = kind === "modal" ? modalEl : anchor;
    if (source.closest('[data-preload="off"]')) return null;
    if (!raw || raw.charAt(0) === "#") return null;
    let parsed;
    try {
      parsed = new URL(raw, loc.origin + loc.pathname + loc.search);
    } catch (_) {
      return null;
    }
    if (parsed.origin !== loc.origin) return null;
    // Opening a project of another workspace switches the active one on
    // the server — a side effect a hover must never cause.
    if (firstSegment(parsed.pathname) !== firstSegment(loc.pathname)) return null;
    const path = parsed.pathname + parsed.search;
    if (kind === "page") {
      if (path === loc.pathname + loc.search) return null;
      return { kind, url: path };
    }
    return { kind, url: withModalParam(path) };
  }

  function createPrefetchStore() {
    const records = new Map();
    let generation = 0;
    return {
      get(url) {
        const rec = records.get(url);
        if (!rec) return null;
        if (rec.generation !== generation || Date.now() - rec.at > PREFETCH_TTL_MS) {
          records.delete(url);
          return null;
        }
        return rec;
      },
      put(url, rec) {
        const stored = Object.assign({ html: null, claimed: false }, rec, { at: Date.now(), generation });
        records.set(url, stored);
        return stored;
      },
      drop(url, rec) {
        if (records.get(url) === rec) records.delete(url);
      },
      clear() {
        generation += 1;
        records.clear();
      },
    };
  }

  const prefetchStore = createPrefetchStore();
  let hoverPrefetch = null; // { url, rec } of the one hover-started load in flight
  let hoverTimer = null;
  let hoverEl = null;

  function prefetchAllowed() {
    const conn = navigator.connection;
    return !(conn && conn.saveData) && !!window.htmx;
  }

  function startPrefetch(target, fromHover) {
    if (prefetchStore.get(target.url)) return;
    if (fromHover && hoverPrefetch && !hoverPrefetch.rec.claimed && hoverPrefetch.rec.html === null) {
      // One speculative load at a time: the pointer has moved on, so the
      // previous hover's response is no longer likely to be used.
      hoverPrefetch.rec.abort.abort();
      prefetchStore.drop(hoverPrefetch.url, hoverPrefetch.rec);
    }
    const abort = new AbortController();
    const headers = {
      "HX-Request": "true",
      "HX-Current-URL": window.location.href,
      "HX-Preloaded": "true",
    };
    if (target.kind === "page") headers["HX-Boosted"] = "true";
    else headers["HX-Target"] = "modal-root";
    const rec = prefetchStore.put(target.url, { abort });
    rec.promise = fetch(target.url, {
      headers,
      credentials: "same-origin",
      signal: abort.signal,
    })
      .then((resp) => {
        // A redirect (login, canonical URL) or an error goes through htmx
        // as usual, so its own handling applies.
        if (!resp.ok || resp.redirected) throw new Error("not prefetchable");
        return resp.text();
      })
      .then((html) => {
        rec.html = html;
        return html;
      })
      .catch(() => {
        prefetchStore.drop(target.url, rec);
        return null;
      });
    if (fromHover) hoverPrefetch = { url: target.url, rec };
  }

  function currentLoc() {
    return {
      origin: window.location.origin,
      pathname: window.location.pathname,
      search: window.location.search,
    };
  }

  document.addEventListener(
    "mouseover",
    (evt) => {
      const el = evt.target.closest && evt.target.closest("[data-task-modal], a[href]");
      if (el === hoverEl) return;
      hoverEl = el;
      if (hoverTimer) clearTimeout(hoverTimer);
      hoverTimer = null;
      if (!el || !prefetchAllowed()) return;
      const target = prefetchTarget(el, currentLoc());
      if (!target) return;
      hoverTimer = setTimeout(() => {
        hoverTimer = null;
        if (hoverEl === el) startPrefetch(target, true);
      }, PREFETCH_HOVER_MS);
    },
    { passive: true },
  );

  function prefetchOnPress(evt) {
    if (evt.type === "mousedown" && (evt.button !== 0 || evt.ctrlKey || evt.metaKey || evt.shiftKey)) return;
    if (!prefetchAllowed()) return;
    const target = prefetchTarget(evt.target, currentLoc());
    if (target) startPrefetch(target, false);
  }
  document.addEventListener("mousedown", prefetchOnPress, { passive: true });
  document.addEventListener("touchstart", prefetchOnPress, { passive: true });

  function swapPrefetchedPage(url, html) {
    snapshotInto(lastUrl);
    window.htmx.swap(
      "#app-content",
      html,
      { swapStyle: "outerHTML", show: "top" },
      { select: "#app-content" },
    );
    if (url !== currentUrl()) window.history.pushState({ acta: true }, "", url);
    lastUrl = url;
    refreshSidebarActive();
  }

  // Serve a boosted sidebar click or a task-modal open from the prefetch
  // store. ``htmx:confirm`` fires before htmx builds the request, so
  // cancelling it here sends nothing; if the prefetch fails we hand the
  // request back to htmx via ``issueRequest``.
  document.body.addEventListener("htmx:confirm", (evt) => {
    const d = evt.detail;
    if (!d || !d.verb || d.verb.toLowerCase() !== "get" || !d.target) return;
    let kind = null;
    if (d.target.id === "modal-root") kind = "modal";
    else if (d.target.id === "app-content" && d.elt && d.elt.tagName === "A" && d.elt.closest('[hx-boost="true"]')) {
      kind = "page";
    }
    if (!kind) return;
    const rec = prefetchStore.get(d.path);
    if (!rec) return;
    evt.preventDefault();
    rec.claimed = true;
    if (kind === "page") {
      if (window.Alpine && window.Alpine.store && window.Alpine.store("mobileDrawer")) {
        window.Alpine.store("mobileDrawer").close();
      }
    }
    const apply = (html) => {
      prefetchStore.drop(d.path, rec);
      if (html === null) {
        d.issueRequest(true);
        return;
      }
      if (kind === "page") swapPrefetchedPage(d.path, html);
      else window.htmx.swap("#modal-root", html, { swapStyle: "innerHTML" });
    };
    if (rec.html !== null) {
      apply(rec.html);
      return;
    }
    const token = kind === "page" ? ++navToken : null;
    const bar = document.getElementById("acta-progress-bar");
    if (bar) bar.classList.add("htmx-request");
    rec.promise.then((html) => {
      if (bar) bar.classList.remove("htmx-request");
      if (token !== null && token !== navToken) return; // a newer navigation won
      apply(html);
    });
  });

  // Sidebar icon-rail tooltips. CSS gives them visual chrome only —
  // we set ``top`` / ``left`` here on mouseenter so the tip lines up
  // with the link regardless of scroll position or parent overflow.
  // Delegated on document so links added by HTMX swaps work too.
  document.addEventListener("mouseover", function (evt) {
    const link = evt.target.closest(".acta-rail-link");
    if (!link) return;
    if (window.Alpine && window.Alpine.store && window.Alpine.store("sidebar")?.open) {
      // Sidebar is expanded — labels are inline, no tooltip needed.
      return;
    }
    const tip = link.querySelector(".acta-rail-tip");
    if (!tip) return;
    const rect = link.getBoundingClientRect();
    tip.style.left = rect.right + 10 + "px";
    tip.style.top = rect.top + rect.height / 2 + "px";
    tip.classList.add("is-visible");
  });
  document.addEventListener("mouseout", function (evt) {
    const link = evt.target.closest(".acta-rail-link");
    if (!link) return;
    const tip = link.querySelector(".acta-rail-tip");
    if (tip) tip.classList.remove("is-visible");
  });

  // ---- Client-side filter ------------------------------------------------
  //
  // Filter form (``#filter-form``) writes its state into per-row
  // ``data-*`` attributes via the ``task_filter_attrs`` template tag.
  // On any change we walk every ``[data-task-id]`` element on the page
  // (kanban cards, table rows, list rows all share the marker) and
  // toggle a ``hidden`` attribute. No HTTP round-trip; the server side
  // still handles cold loads + reset + future SSE refreshes.
  //
  // The mirror of ``apply_task_filters`` in apps/web/filters.py — keep
  // the two in sync when adding a new filter dimension.
  function readFilterState(form) {
    if (!form) return null;
    const fd = new FormData(form);
    const multi = (name) => fd.getAll(name).map((v) => String(v));
    // ``show_archived`` / ``show_backlog`` each carry a hidden ``0`` + the
    // checkbox ``1`` when on — "trailing 1 wins", same as the server parse.
    //
    // Archive view forces ``showArchived=true`` for the duration of the tab
    // without touching the form state — the toggle stays whatever the user
    // had set, so switching back to List / Kanban honours their preference.
    const viewMode = window.Alpine?.store?.("viewMode")?.current;
    const showArchived = viewMode === "archive" || fd.getAll("show_archived").includes("1");
    const showBacklog = fd.getAll("show_backlog").includes("1");
    const showEpic = fd.getAll("show_epic").includes("1");
    const showMilestone = fd.getAll("show_milestone").includes("1");
    // The Plan tree's own columns: one repeated input, read back as the
    // list of the ones still wanted.
    const planColumns = fd.getAll("plan_col");
    // "Show my projects" — client-side hide of rows whose project the
    // user isn't a member of (or doesn't lead). ``my-project-ids`` is
    // stamped on the form as a CSV by the server. Default ON: when the
    // toggle isn't in the form at all (e.g. project detail) the flag
    // stays false so nothing gets hidden.
    const hasMyToggle = form.querySelector('input[name="show_my_projects"][type="checkbox"]') !== null;
    const showMyProjects = hasMyToggle && fd.getAll("show_my_projects").includes("1");
    const myProjectIds = new Set((form.dataset.myProjectIds || "").split(",").filter(Boolean));
    return {
      status: new Set(multi("status")),
      xstatus: new Set(multi("xstatus")),
      priority: new Set(multi("priority")),
      xpriority: new Set(multi("xpriority")),
      size: new Set(multi("size")),
      xsize: new Set(multi("xsize")),
      milestone: new Set(multi("milestone")),
      assignee: new Set(multi("assignee")),
      xassignee: new Set(multi("xassignee")),
      project: new Set(multi("project")),
      xproject: new Set(multi("xproject")),
      label: new Set(multi("label")),
      xlabel: new Set(multi("xlabel")),
      q: (fd.get("q") || "").toString().trim().toLowerCase(),
      dateField: (fd.get("date_field") || "completed").toString().trim(),
      dateAfter: (fd.get("date_after") || "").toString().trim(),
      dateBefore: (fd.get("date_before") || "").toString().trim(),
      showArchived,
      showBacklog,
      showEpic,
      showMilestone,
      planColumns,
      showMyProjects,
      myProjectIds,
    };
  }

  // The viewer's own user id (``data-current-user-id`` on the app shell),
  // for resolving the ``me`` assignee token client-side. Cached once found.
  let __actaMeId = "";
  function actaMeId() {
    if (!__actaMeId) {
      const el = document.querySelector("[data-current-user-id]");
      __actaMeId = (el && el.getAttribute("data-current-user-id")) || "";
    }
    return __actaMeId;
  }

  function rowMatches(row, state) {
    const s = row.dataset.status || "";
    // Archived — hidden unless show_archived is on.
    if (!state.showArchived && row.dataset.archived === "1") return false;
    // My projects — hide rows whose project the user isn't a member of
    // (or doesn't lead). Default ON; the server stamps the user's
    // project ids on ``#filter-form[data-my-project-ids]``.
    if (state.showMyProjects && state.myProjectIds.size && !state.myProjectIds.has(row.dataset.projectId || "")) {
      return false;
    }
    // Backlog — planned / ready hidden unless show_backlog is on, except when
    // the status filter explicitly selects them (mirrors server _filter_backlog)
    // OR the row is on the Backlog tab, which always shows planned / ready
    // regardless of the toggle (that's the tab's whole purpose).
    // ``[data-filter-ignore-backlog]`` is the same opt-out for a list whose
    // rows are not work in a status: an epic stores ``planned`` and shows a
    // status derived from its tasks, so the backlog toggle would empty the
    // Epics tab for a reason no one could see.
    if (
      !state.showBacklog &&
      (s === "planned" || s === "ready") &&
      !state.status.has(s) &&
      !row.closest('[data-panel-slot="backlog"], [data-filter-ignore-backlog]')
    ) {
      return false;
    }
    // Cancelled — terminal "won't do", hidden from default lists / table
    // (ADR 0004, mirrors server ``_filter_status``) unless the Cancelled
    // status chip explicitly selects it. Without this a status→cancelled
    // SSE morph left the struck-through row visible until a reload.
    if (s === "cancelled" && !state.status.has("cancelled")) return false;
    // Status
    if (state.status.size && !state.status.has(s)) return false;
    if (state.xstatus.size && state.xstatus.has(s)) return false;
    // Priority — DOM carries integer string.
    const p = row.dataset.priority || "0";
    if (state.priority.size && !state.priority.has(p)) return false;
    if (state.xpriority.size && state.xpriority.has(p)) return false;
    // Size — DOM carries the Fibonacci estimate, empty string for no size.
    const sz = row.dataset.size || "";
    if (state.size.size && !state.size.has(sz)) return false;
    if (state.xsize.size && state.xsize.has(sz)) return false;
    // Assignee — server-side tokens ``me`` / ``unassigned`` join numeric
    // user ids. We match by intersecting the requested set with the row's
    // possible tokens (numeric id, ``me``, ``unassigned``).
    const aid = row.dataset.assigneeId || "";
    const aTokens = new Set();
    if (aid) {
      aTokens.add(aid);
      // Resolve "me" against the VIEWER (``actaMeId``), not the
      // server-rendered ``data-assignee-me`` flag: SSE-pushed cards are
      // rendered with the CREATOR's request, so their flag would be the
      // creator's "me". Matching the viewer's id is render-context-proof.
      if (aid === actaMeId()) aTokens.add("me");
    } else {
      aTokens.add("unassigned");
    }
    if (state.assignee.size) {
      let ok = false;
      for (const t of state.assignee) if (aTokens.has(t)) { ok = true; break; }
      if (!ok) return false;
    }
    if (state.xassignee.size) {
      for (const t of state.xassignee) if (aTokens.has(t)) return false;
    }
    // Milestone — the row carries an id only when it is committed to
    // one, so a missing attribute IS the "no milestone" bucket and
    // matches the ``none`` token the dock writes. No exclude side: the
    // dock offers this axis as include-only, like Cycle.
    if (state.milestone && state.milestone.size) {
      if (!state.milestone.has(row.dataset.milestoneId || "none")) return false;
    }
    // Project
    const proj = row.dataset.projectId || "";
    if (state.project.size && !state.project.has(proj)) return false;
    if (state.xproject.size && state.xproject.has(proj)) return false;
    // Labels — ``data-label-ids`` is space-separated.
    if (state.label.size || state.xlabel.size) {
      const rowLabels = new Set((row.dataset.labelIds || "").split(/\s+/).filter(Boolean));
      if (state.label.size) {
        let any = false;
        for (const id of state.label) if (rowLabels.has(id)) { any = true; break; }
        if (!any) return false;
      }
      if (state.xlabel.size) {
        for (const id of state.xlabel) if (rowLabels.has(id)) return false;
      }
    }
    // Date range — applies to whichever field ``date_field`` selects.
    // Each ``data-*-at`` is a ``YYYY-MM-DD`` (empty when unset); ISO dates
    // compare correctly as strings. A set bound drops rows missing that date.
    if (state.dateAfter || state.dateBefore) {
      const attr = { created: "createdAt", updated: "updatedAt", completed: "completedAt", due: "dueAt" }[state.dateField] || "completedAt";
      const d = row.dataset[attr] || "";
      if (!d) return false;
      if (state.dateAfter && d < state.dateAfter) return false;
      if (state.dateBefore && d > state.dateBefore) return false;
    }
    // Search — substring against title + first 160 chars of description.
    if (state.q) {
      const hay = row.dataset.searchHaystack || "";
      if (!hay.includes(state.q)) return false;
    }
    return true;
  }

  function activeFilterCount(state) {
    return (
      state.status.size +
      state.xstatus.size +
      state.priority.size +
      state.xpriority.size +
      state.size.size +
      state.xsize.size +
      state.assignee.size +
      state.xassignee.size +
      state.project.size +
      state.xproject.size +
      state.label.size +
      state.xlabel.size +
      (state.q ? 1 : 0) +
      (state.dateAfter || state.dateBefore ? 1 : 0)
    );
  }

  function refreshFilterCountBadges(count) {
    // Server sets the count via OOB swap on full HTMX response; for the
    // local-only path we recompute and toggle the visibility classes
    // directly to keep the badge in sync without a round-trip.
    const visibleHide = (el) => {
      if (!el) return;
      if (count > 0) {
        el.classList.remove("hidden");
        el.textContent = String(count);
      } else {
        el.classList.add("hidden");
        el.textContent = "";
      }
    };
    visibleHide(document.getElementById("filter-count-collapsed"));
    visibleHide(document.getElementById("filter-count-expanded"));
  }

  // Build the chip-filter querystring from the form, preserving non-filter
  // params (sort / view / axis). ``show_backlog`` is deliberately NOT
  // mirrored (it's a client-only toggle — see the cookie note below).
  const FILTER_URL_KEYS = ["status", "xstatus", "priority", "xpriority", "assignee",
    "xassignee", "project", "xproject", "label", "xlabel", "q", "show_archived"];
  function buildFilterSearch(form) {
    const params = new URLSearchParams(window.location.search);
    FILTER_URL_KEYS.forEach((k) => params.delete(k));
    const fd = new FormData(form);
    for (const [k, v] of fd.entries()) {
      if (!FILTER_URL_KEYS.includes(k)) continue;
      if (k === "show_archived") {
        if (v === "1") params.set(k, "1"); // hidden 0 + checkbox 1 → keep the 1
        continue;
      }
      if (v) params.append(k, v.toString());
    }
    const qs = params.toString();
    return qs ? "?" + qs : "";
  }

  // ``opts.force`` skips the "a refetch is coming, don't bother" shortcut.
  // Pass it from every path that injected rows on its own — an SSE push has
  // no server response on the way, so deferring to one hides nothing and a
  // peer's row stays on a filtered board.
  //: The Plan tree's optional columns, mirroring ``apps.web.plan.COLUMNS``.
  const PLAN_COLUMNS = ["date", "progress", "risk", "scope"];

  function applyClientFilters(opts) {
    const force = !!(opts && opts.force);
    const form = document.getElementById("filter-form");
    if (!form) return;
    // Inbox filters server-side (see ``bindFilterForm``) — never hide
    // rows client-side there.
    if (form.dataset.serverFilter === "true") return;
    const state = readFilterState(form);
    if (!state) return;
    // The optional columns and the plan chip are hidden here, not
    // server-side: this pass is all the toggle gets, because the dock
    // cancels its own request. Everything is already in the DOM.
    document.querySelectorAll("[data-plan-scope]").forEach((scope) => {
      scope.classList.toggle("is-hide-epic", !state.showEpic);
      scope.classList.toggle("is-hide-milestone", !state.showMilestone);
      PLAN_COLUMNS.forEach((key) => {
        scope.classList.toggle(`is-hide-plan-${key}`, !state.planColumns.includes(key));
      });
    });
    // A chip-filter change round-trips to the server, which replaces the
    // active panel with the correctly-filtered rows. Pre-hiding the
    // non-matching rows here first makes the task list visibly blink (rows
    // vanish, then the response re-renders) — the project facet rows avoid
    // this by only swapping on the response. Mirror that: when a server
    // refetch is imminent (the chip querystring is about to change), skip
    // the per-row hide and let the panel swap apply it. Client-only toggles
    // (show_backlog — not mirrored to the URL) still hide instantly, and the
    // post-swap pass (same querystring → no refetch) hides the fresh rows.
    const nextSearch = buildFilterSearch(form);
    const serverWillRefetch =
      !force && !!(window.history && window.history.replaceState) && nextSearch !== window.location.search;
    const rows = serverWillRefetch ? [] : document.querySelectorAll("[data-task-id]");
    let visible = 0;
    rows.forEach((row) => {
      // Skip elements that don't carry filter attrs (some
      // ``data-task-id`` markers live on activity rows etc.).
      if (!row.hasAttribute("data-status")) return;
      // For the list view the task element is an ``<a data-task-id>``
      // wrapped in a ``<li>`` — hiding only the ``<a>`` leaves the
      // ``<li>`` taking row height. Walk up to the closest ``<li>``
      // (or ``<tr>`` for tables) and toggle ``hidden`` on that.
      const target = row.closest("li") || row.closest("tr") || row;
      const match = rowMatches(row, state);
      if (match) {
        target.removeAttribute("hidden");
        // ``display`` may not be ours to clear: on the Plan tab Alpine
        // folds whole lanes with ``x-show``, which writes the same
        // property. Clearing it here unfolded every collapsed lane on
        // the next filter pass. Alpine marks what it owns with
        // ``_x_isShown``; leave those to it and only lift ``hidden``.
        if (target._x_isShown === undefined) target.style.display = "";
        visible += 1;
      } else {
        // ``[hidden]`` attribute has UA specificity 0,1,0 — equal to
        // Tailwind ``.block`` on kanban cards, so source order decides.
        // Inline ``display:none`` has the highest specificity and wins
        // unconditionally. Belt + suspenders: keep the attribute too so
        // ``:not([hidden])`` selectors (Tailwind ``space-y-*``) still
        // skip the row correctly when computing sibling spacing.
        target.setAttribute("hidden", "");
        target.style.display = "none";
      }
    });
    refreshFilterCountBadges(activeFilterCount(state));
    // Per-section count badges (the "N" next to STATUS / PRIORITY / …).
    // Server-rendered on cold load; recompute here so they track the
    // client-side chip state. Each badge carries ``data-filter-section-
    // count="<key>"``; the count is include + exclude for that section.
    const sectionCounts = {
      status: state.status.size + state.xstatus.size,
      priority: state.priority.size + state.xpriority.size,
      project: state.project.size + state.xproject.size,
      label: state.label.size + state.xlabel.size,
      date: state.dateAfter || state.dateBefore ? 1 : 0,
    };
    document.querySelectorAll("[data-filter-section-count]").forEach((el) => {
      const n = sectionCounts[el.dataset.filterSectionCount] || 0;
      el.textContent = String(n);
      el.classList.toggle("hidden", n === 0);
    });
    // Kanban column counts reflect visible cards, not the server-side
    // total — match the same logic the drag-and-drop handler uses
    // after a successful drop.
    document.querySelectorAll(".kanban-column").forEach((c) => {
      const visible = c.querySelectorAll("[data-task-id]:not([hidden])").length;
      const counter = c.parentElement?.querySelector("[data-column-count]");
      if (counter) counter.textContent = String(visible);
    });
    // Backlog grooming sections: recompute the per-status count + hide a
    // section whose rows are all filtered out (count is server-rendered).
    document.querySelectorAll("[data-backlog-section]").forEach((sec) => {
      const visible = Array.from(sec.querySelectorAll("[data-task-id]")).filter(
        (row) => !(row.closest("li") || row).hasAttribute("hidden"),
      ).length;
      const counter = sec.querySelector("[data-backlog-count]");
      if (counter) counter.textContent = String(visible);
      sec.classList.toggle("hidden", visible === 0);
    });
    // List-view grouped sections (every axis is pre-rendered): recompute
    // each section's header count from visible rows + hide emptied ones.
    document.querySelectorAll("[data-list-section]").forEach((sec) => {
      const visible = sec.querySelectorAll("li:not([hidden])").length;
      const counter = sec.querySelector("[data-list-count]");
      if (counter) counter.textContent = String(visible);
      sec.classList.toggle("hidden", visible === 0);
    });
    // WIP warnings are computed server-side over the FULL board, so they
    // go stale (false alarms) under a client-side filter — e.g. "4 members
    // over WIP" on a column the filter emptied. Hide them while a filter
    // is active; un-hide (server-accurate again) once filters clear.
    const filtersActive = activeFilterCount(state) > 0;
    document.querySelectorAll("[data-wip-warning]").forEach((el) => {
      el.classList.toggle("hidden", filtersActive);
    });
    // A sliced board's lanes are groups, so an emptied one leaves — the
    // same rule as a list section. Its ``done/total`` is recounted from
    // the cards still standing; its "N past" cannot be, because lateness
    // is measured against the milestone server-side, so that one hides
    // while a filter is active like the WIP cues above.
    document.querySelectorAll("[data-kanban-lane]").forEach((lane) => {
      const cards = [...lane.querySelectorAll("[data-kanban-card]:not([hidden])")];
      const done = cards.filter((card) => card.dataset.status === "done").length;
      const progress = lane.querySelector("[data-lane-progress]");
      if (progress) progress.textContent = `${done}/${cards.length}`;
      const bar = lane.querySelector("[data-lane-bar]");
      if (bar) bar.style.width = `${cards.length ? Math.round((done / cards.length) * 100) : 0}%`;
      const risk = lane.querySelector("[data-lane-risk]");
      if (risk) risk.classList.toggle("hidden", filtersActive);
      lane.classList.toggle("hidden", cards.length === 0);
    });
    recomputeKanbanSubstatus();
    // Backlog off → hide the planned / ready kanban COLUMNS entirely (not just
    // their cards), so an empty column doesn't linger. The column wrapper
    // carries ``data-kanban-column``.
    document.querySelectorAll("[data-kanban-column]").forEach((col) => {
      const k = col.dataset.kanbanColumn;
      if (k === "planned" || k === "ready") col.classList.toggle("hidden", !state.showBacklog);
    });
    // Persist the structural toggles so a reload / cold load restores them
    // (the server reads these cookies to render the checkboxes checked).
    const oneYear = 60 * 60 * 24 * 365;
    document.cookie = `acta_show_archived=${state.showArchived ? "1" : "0"}; path=/; max-age=${oneYear}; samesite=Lax`;
    document.cookie = `acta_show_backlog=${state.showBacklog ? "1" : "0"}; path=/; max-age=${oneYear}; samesite=Lax`;
    // Show-my-projects only persists when the toggle exists on this
    // page — pages without it (project detail) must not write the
    // cookie because their FormData has no show_my_projects key and
    // would mistakenly stamp "0".
    // The Epic column is a column, not a scope: it needs the cookie so a
    // reload keeps it, but nothing here hides a row because of it — the
    // server renders the cell or does not.
    const hasEpicToggle = document.querySelector('#filter-form input[name="show_epic"][type="checkbox"]') !== null;
    if (hasEpicToggle) {
      document.cookie = `acta_show_epic=${state.showEpic ? "1" : "0"}; path=/; max-age=${oneYear}; samesite=Lax`;
    }
    const hasMilestoneToggle =
      document.querySelector('#filter-form input[name="show_milestone"][type="checkbox"]') !== null;
    if (hasMilestoneToggle) {
      document.cookie = `acta_show_milestone=${state.showMilestone ? "1" : "0"}; path=/; max-age=${oneYear}; samesite=Lax`;
    }
    // One cookie for the four Plan columns: they are one decision, taken
    // in one menu, and four cookies would be four chances to half-apply.
    if (document.querySelector('#filter-form input[name="plan_col"]')) {
      document.cookie = `acta_plan_cols=${state.planColumns.join(",")}; path=/; max-age=${oneYear}; samesite=Lax`;
    }
    const hasMyToggle = document.querySelector('#filter-form input[name="show_my_projects"][type="checkbox"]') !== null;
    if (hasMyToggle) {
      document.cookie = `acta_show_my_projects=${state.showMyProjects ? "1" : "0"}; path=/; max-age=${oneYear}; samesite=Lax`;
    }
    // Mirror URL params so refresh / share carry the same filter
    // state — Django filter view re-renders identically on cold load.
    if (window.history && window.history.replaceState) {
      // ``newSearch`` was computed up top (``buildFilterSearch``) and gated
      // the pre-hide skip. ``show_backlog`` is deliberately NOT mirrored to
      // the URL — it's a client-only toggle (the lazy ``?panel=`` fetches
      // build their URL from the current location, and a mirrored
      // ``show_backlog=0`` would make the server drop planned/ready from a
      // freshly-loaded panel); the cookie above persists it instead.
      const beforeSearch = window.location.search;
      const newSearch = nextSearch;
      window.history.replaceState({}, "", window.location.pathname + newSearch);
      // Server applies chip filters in ``apply_task_filters``, so any
      // change to the chip-bearing querystring means the rendered panels
      // are now stale. Refetch the active panel and invalidate the rest
      // so the next view-switch re-lazy-loads with fresh params. Skipped
      // when the URL didn't actually move (microtask passes triggered by
      // an SSE row morph, for example, recompute display state without
      // changing chip values).
      if (beforeSearch !== newSearch && window.actaSchedulePanelRefresh) {
        window.actaSchedulePanelRefresh();
      }
      // ``show_backlog`` is the sidebar toggle that decides whether the
      // server-rendered queryset includes planned / ready. It's
      // deliberately kept out of the URL mirror (see the ``keys`` array
      // above) so the cookie is the only signal — but the cookie write
      // happened seconds ago and ``schedulePanelRefresh`` keys off URL
      // diff, which missed it. Track the last value explicitly so
      // flipping the toggle ON refetches the active panel and the user
      // sees the freshly-included backlog rows without a page reload.
      if (window.__actaLastShowBacklog !== undefined
          && window.__actaLastShowBacklog !== state.showBacklog
          && window.actaSchedulePanelRefresh) {
        window.actaSchedulePanelRefresh();
      }
      window.__actaLastShowBacklog = state.showBacklog;
    }
    // Timeline view keeps a two-pane layout the generic row loop already
    // hid (both left + gantt rows carry the filter attrs). Let it
    // recompute the today-line height against the now-visible row count.
    if (window.__tlAfterFilter) window.__tlAfterFilter();
    // The set of scrollable rows just changed, so the table's virtual
    // window is indexing the wrong positions — re-slice it.
    refreshTableVirtualisation({ structural: true });
    return visible;
  }
  window.actaApplyFilters = applyClientFilters;

  // Kanban drag-and-drop. Lives here (not in the swapped board partial)
  // so it re-binds on every navigation: an inline <script> in content
  // restored via ``htmx.swap`` doesn't reliably re-run, which left cards
  // undraggable (text just selected) after a Back/Forward or boosted nav
  // until a full reload. ``Sortable.get`` keeps the bind idempotent.

  // Local fall-back for the visual "done / cancelled" treatment on a
  // kanban card. The SSE-replace path (``actaForceApplySelfEvent`` +
  // ``applyCardMove``) is faithful — it swaps in a fresh server-rendered
  // card — but it only fires when the dropper is subscribed to the
  // task's workspace SSE channel. On the cross-workspace All Tasks page
  // the SSE wrapper subscribes to the active workspace only; tasks
  // from other workspaces never get the broadcast. This delta covers
  // that case (and is a harmless no-op when the SSE swap arrives and
  // overwrites the card outright).
  function applyKanbanCardStatusStyle(card, newStatus) {
    if (!card) return;
    const muted = newStatus === "done" || newStatus === "cancelled";
    card.classList.toggle("opacity-90", newStatus === "done");
    const title = card.querySelector("[data-kanban-card-title]");
    if (title) {
      title.classList.toggle("line-through", muted);
      title.classList.toggle("text-placeholder-foreground", muted);
      title.classList.toggle("text-foreground", !muted);
    }
    // Due-date highlight (rose = overdue, amber = today) only applies
    // to non-done cards per the template; drop both on entry to done so
    // the card doesn't shout "overdue!" while sitting in Done.
    if (newStatus === "done") {
      card
        .querySelectorAll("[title^='Due'], [title^=Due]")
        .forEach((el) => el.classList.remove("text-rose-400", "text-amber-400"));
    }
  }

  function handleKanbanDrop(evt) {
    const card = evt.item;
    const newStatus = evt.to.dataset.status;
    const oldStatus = evt.from.dataset.status;
    const taskId = card.dataset.taskId;
    if (!taskId || !newStatus) return;
    const rollback = () => {
      evt.from.insertBefore(card, evt.from.children[evt.oldIndex] || null);
      applyKanbanCardStatusStyle(card, oldStatus);
    };
    // Optimistic style update — applied synchronously in onAdd so the
    // greying / strike-through lands the moment the card lands in the
    // column, with no PATCH round-trip wait. If the PATCH fails we
    // revert it inside ``rollback`` together with the position. The
    // SSE swap (if it arrives) will overwrite the card outright; this
    // delta is also the only fix on the cross-workspace All Tasks page
    // where the SSE event goes to a channel we don't subscribe to.
    applyKanbanCardStatusStyle(card, newStatus);
    // Opt this card into self-SSE replay BEFORE firing the PATCH. The
    // server-side ``task.status_changed`` broadcast carries a freshly
    // rendered ``card_html`` that picks up the done/cancelled
    // ``line-through`` + ``text-placeholder-foreground`` classes (and the
    // ``opacity-90`` on the root). Without the opt-in, the SSE handler
    // drops the event as self-actor, so the visually-moved card keeps its
    // pre-drop classes until the next page nav. With it, ``applyCardMove``
    // replaces the card in place + re-anchors it to the server-sorted
    // position (priority desc, updated_at desc), matching what peers see.
    if (window.actaForceApplySelfEvent) window.actaForceApplySelfEvent(taskId);
    // Raw ``fetch`` (not HTMX) so the global ``htmx:responseError`` toast
    // never sees this failure. Without a manual toast a silent rollback
    // reads as "the card snapped back, no idea why" — surface the
    // status code on a server reject and a generic message on a
    // network drop, then roll back the DOM in both branches.
    fetch(`/api/v1/tasks/${taskId}/`, {
      method: "PATCH",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": window.acta.csrfToken(),
        Accept: "application/json",
      },
      body: JSON.stringify({ status: newStatus }),
    })
      .then(async (r) => {
        if (!r.ok) {
          rollback();
          // Pull the first server-supplied error message out of the DRF
          // ValidationError envelope (``{"field": ["msg"]}`` or
          // ``{"field": "msg"}``) so toasts read "Assignee is required for
          // this transition" instead of a bare "400". When the rejection is
          // the workspace required-on-transition policy, skip the toast and
          // open the task modal instead so the user can fill the missing
          // fields right there (inline pickers + description editor) and
          // drag again — the toast on its own gave them no path forward.
          let detail = "";
          let missing = [];
          try {
            const data = await r.json();
            // Pull the first user-facing message and the structured
            // missing-field list the server adds for required-on-transition
            // rejections (``{"status": ["msg"], "missing": ["assignee", ...]}``).
            if (Array.isArray(data?.missing)) missing = data.missing;
            for (const [k, v] of Object.entries(data || {})) {
              if (k === "missing") continue;
              if (Array.isArray(v) && v.length) { detail = String(v[0]); break; }
              if (typeof v === "string" && v) { detail = v; break; }
            }
          } catch (_) { /* fall through to status code */ }
          const isRequiredBlock = missing.length > 0 || /required for this transition/i.test(detail);
          if (isRequiredBlock && card.dataset.taskUrl && window.htmx) {
            // Open the task modal so the user can fix the gating field
            // inline — and ping the picker for the first missing field
            // so it pops open automatically after the modal settles.
            window.htmx
              .ajax("GET", withModalParam(card.dataset.taskUrl), {
                target: "#modal-root",
                swap: "innerHTML",
              })
              .then(() => {
                if (missing.length) {
                  // Two ticks: one for the modal swap + Alpine init, one
                  // extra to make sure the listener bindings have actually
                  // attached before we dispatch.
                  requestAnimationFrame(() => {
                    requestAnimationFrame(() => {
                      window.dispatchEvent(
                        new CustomEvent("acta:open-task-field", { detail: { field: missing[0] } }),
                      );
                    });
                  });
                }
              });
            if (window.actaToast) window.actaToast(detail, "warning");
          } else {
            const msg = detail ? detail : `Couldn't move card (${r.status}).`;
            if (window.actaToast) window.actaToast(msg, "error");
          }
          return;
        }
        document.querySelectorAll(".kanban-column").forEach((c) => {
          const counter = c.parentElement && c.parentElement.querySelector("[data-column-count]");
          if (counter) counter.textContent = c.querySelectorAll("[data-task-id]").length;
        });
      })
      .catch(() => {
        rollback();
        if (window.actaToast) window.actaToast("Network error — card not moved.", "error");
      });
  }

  // Touch devices have no native HTML5 DnD to drive Sortable, so they get its
  // pointer-driven fallback ghost plus a hold-to-drag delay that leaves plain
  // swipes free to scroll the column. Mouse and trackpad keep the NATIVE
  // path: it draws a smooth ghost that tracks the cursor exactly, and it
  // suppresses the trailing ``click`` that would otherwise open the task
  // modal the moment a card is dropped. Forcing the fallback everywhere
  // regressed both — a laggy ghost lagging behind the cursor, and a modal
  // popping open after every drop.
  //
  // What actually broke dragging in Safari was text selection, not the DnD
  // backend: Sortable only flips ``el.draggable = true`` on pointerdown, by
  // which point the browser had already begun selecting the card's text, so
  // ``dragstart`` never fired. In Chrome the second attempt usually worked
  // (the flag lingered from the first); in Safari — including the "Add to
  // Dock" PWA — it never did. The fix is ``select-none`` on the card itself
  // (see ``_task_card.html``): it removes the race and leaves native DnD
  // untouched.
  const COARSE_POINTER =
    !!window.matchMedia && window.matchMedia("(hover: none) and (pointer: coarse)").matches;
  const DND_TOUCH_OPTS = COARSE_POINTER
    ? {
        forceFallback: true,
        fallbackOnBody: true,
        fallbackTolerance: 4,
        delay: 150,
        delayOnTouchOnly: true,
        touchStartThreshold: 4,
      }
    : {};

  function initKanbanDnD() {
    if (!window.Sortable) return;
    document.querySelectorAll(".kanban-column").forEach((col) => {
      if (window.Sortable.get(col)) return; // already bound on this element
      new window.Sortable(col, {
        // A sliced board gives every lane its own group, so a card can be
        // dragged sideways (its status) but never downwards into another
        // milestone or epic. Attaching work to a date is a deliberate act
        // — the rail, the bulk bar, the milestone's own page — not
        // something a mouse should do on the way past.
        group: col.dataset.lane ? `tasks-lane-${col.dataset.lane}` : "tasks",
        animation: 150,
        ghostClass: "opacity-30",
        onAdd: handleKanbanDrop,
        ...DND_TOUCH_OPTS,
      });
    });
  }

  // A filter that redraws a list in place still has to move the URL, or
  // the narrowed list dies on refresh and Back walks straight past it.
  // htmx's own history is off app-wide (ADR 0024 — the router below owns
  // it), so ``hx-push-url`` is a no-op and the push is ours to make.
  //
  // Keyed on the SWAP TARGET, not on the link: a link inside a container
  // that carries its own ``hx-get`` is reported with that container as
  // ``detail.elt``, so reading the href off the trigger finds a div with
  // no href and silently does nothing. The requested path is on the
  // request either way.
  document.body.addEventListener("htmx:afterRequest", (e) => {
    const detail = e.detail || {};
    const target = detail.target;
    if (!detail.successful || !target || !target.hasAttribute) return;
    if (!target.hasAttribute("data-push-href")) return;
    const info = detail.pathInfo || {};
    const path = info.finalRequestPath || info.requestPath;
    if (!path) return;
    window.history.pushState({ acta: true }, "", new URL(path, window.location.href).href);
  });

  // And the other half of pushing a URL: Back has to undo the filter, not
  // just the address bar. The page router restores ``#app-content`` from
  // its own cache, which never saw this swap, so the region refetches
  // itself for whatever the restored URL asks for.
  window.addEventListener("popstate", () => {
    const region = document.querySelector("[data-push-href]");
    if (!region || !region.id || !window.htmx) return;
    window.htmx.ajax("GET", window.location.href, {
      target: region,
      select: "#" + region.id,
      swap: "outerHTML",
    });
  });

  // Open-in-new-tab for kanban cards (plain divs, no href): middle-click
  // or Ctrl/Cmd-click. Delegated on document so it survives board swaps.
  function kanbanCardNewTab(e) {
    const card = e.target.closest && e.target.closest("[data-kanban-card]");
    if (!card || !card.dataset.taskUrl) return;
    const middle = e.type === "auxclick" && e.button === 1;
    const modified = e.type === "click" && (e.ctrlKey || e.metaKey);
    if (!middle && !modified) return;
    e.preventDefault();
    window.open(card.dataset.taskUrl, "_blank", "noopener");
  }
  document.addEventListener("click", kanbanCardNewTab);
  document.addEventListener("auxclick", kanbanCardNewTab);
  document.body.addEventListener("htmx:afterSettle", initKanbanDnD);

  // Labels-management drag-drop: any ``<ul data-sortable-labels>`` inside
  // the settings labels card becomes a Sortable, all wired into the same
  // ``"labels"`` group so labels can cross-drop between groups. On drop we
  // collect the slice's current order and POST to ``reorder_labels``; the
  // endpoint returns 204 because the client already moved the DOM. Re-runs
  // on ``htmx:afterSettle`` so the binding survives a card-swap (every
  // CRUD endpoint refreshes the whole ``#workspace-labels`` partial).
  function initLabelsDnD() {
    if (!window.Sortable) return;
    document.querySelectorAll("[data-sortable-labels]").forEach((ul) => {
      if (window.Sortable.get(ul)) return;
      new window.Sortable(ul, {
        group: "labels",
        animation: 150,
        ghostClass: "opacity-30",
        handle: "[data-label]",
        onEnd: persistLabelOrder,
        ...DND_TOUCH_OPTS,
      });
    });
  }

  function persistLabelOrder(evt) {
    const ul = evt.to;
    const groupId = ul.dataset.groupId || "";
    const ids = Array.from(ul.querySelectorAll("[data-label-id]")).map((li) => li.dataset.labelId);
    const section = ul.closest("[data-labels-section]");
    if (!section) return;
    const slug = section.dataset.workspaceSlug;
    const form = new FormData();
    form.append("group", groupId);
    ids.forEach((id) => form.append("label_ids", id));
    const token = document.querySelector("[name=csrfmiddlewaretoken]");
    if (token) form.append("csrfmiddlewaretoken", token.value);
    fetch(`/workspaces/${slug}/labels/reorder/`, {
      method: "POST",
      body: form,
      credentials: "same-origin",
      headers: token ? { "X-CSRFToken": token.value } : {},
    });
  }

  document.body.addEventListener("htmx:afterSettle", initLabelsDnD);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initKanbanDnD);
    document.addEventListener("DOMContentLoaded", initLabelsDnD);
  } else {
    initKanbanDnD();
    initLabelsDnD();
  }

  // Recount the per-column ``[data-column-count]`` after a card is inserted
  // (the ``acta:card-insert`` handler from ``_create_task_post`` appends a
  // card but doesn't touch the header counter; the same recount runs on
  // filter-apply and sortable-end already). ``acta:card-insert`` is fired
  // before ``acta:task-created`` in the same trigger batch, so by the time
  // this runs the new card is already in the DOM and the count picks it up.
  function recountKanbanColumns() {
    document.querySelectorAll(".kanban-column").forEach((c) => {
      const visible = c.querySelectorAll("[data-task-id]:not([hidden])").length;
      const counter = c.parentElement?.querySelector("[data-column-count]");
      if (counter) counter.textContent = String(visible);
    });
  }
  // Both the local create (``acta:task-created``) and a peer's SSE insert
  // (``acta:task-created-remote``) change the column membership — recount
  // either way. Only the LOCAL event closes the create modal (wired in the
  // modal template); the remote one must NOT, or a coworker creating a task
  // would slam shut the modal you're typing in. See the SSE handler.
  ["acta:task-created", "acta:task-created-remote"].forEach((name) => {
    document.body.addEventListener(name, () => {
      recountKanbanColumns();
      recomputeKanbanSubstatus();
    });
  });

  // Cross-view freshness: any newly created task only inserts into the
  // *active* view (kanban + table run ``acta:card-insert``, list runs
  // ``acta:list-insert-row``). The sibling
  // ``data-panel-slot`` panels already in the DOM hold stale data — they
  // don't know about the new task. Clear them so the next view-switch
  // re-fetches via ``lazyLoadPanels`` (the active slot we leave alone —
  // it just got its inline insert, no point refetching). For an SSE peer
  // who isn't on kanban, the same rule applies: their active slot stays,
  // others get invalidated.
  const invalidateSiblingPanels = () => {
    const active = window.Alpine && window.Alpine.store && window.Alpine.store("viewMode")
      ? window.Alpine.store("viewMode").current
      : null;
    // Views for which ``_task_card_insert_response`` injects the new task
    // inline (kanban card / table row / list row): leave the active slot
    // alone, the create POST already updated it.
    //
    // Views it skips (backlog, timeline — see the docstring): the active
    // panel is stale until we refetch it. Drop its children too so
    // ``actaLoadPanels`` will lazy-load the fresh HTML below.
    const ACTIVE_NEEDS_REFETCH = new Set(["backlog", "timeline"]);
    document.querySelectorAll("[data-panel-slot]").forEach((slot) => {
      const key = slot.dataset.panelSlot;
      if (key === active && !ACTIVE_NEEDS_REFETCH.has(key)) return;
      slot.innerHTML = "";
      slot.dataset.panelLoading = "false";
    });
    // Trigger an immediate background refetch so panels stay warm — a
    // user who switches tabs right after a create doesn't sit on a
    // spinner. ``actaLoadPanels`` only loads the active slot now, and
    // it's a no-op if the slot already has children, so this is safe
    // to call eagerly.
    if (window.actaLoadPanels) window.actaLoadPanels();
  };
  ["acta:task-created", "acta:task-created-remote"].forEach((name) =>
    document.body.addEventListener(name, invalidateSiblingPanels),
  );

  // Live-insert a freshly-created task into the list view without a panel
  // refetch. Payload from ``_task_card_insert_response`` carries the row
  // HTML once plus a ``{axis: section_key}`` map (server-computed via
  // ``group_tasks``). For each axis pre-rendered in the panel, find the
  // matching ``<section data-section-key>`` and append a fresh ``<li>``
  // to its ``<ul>`` — also bump the per-section ``[data-list-count]``.
  //
  // If a section doesn't exist yet (first task of its kind in an axis
  // that builds sections on-demand, e.g. assignee/project/cycle) we skip
  // it silently — toast already confirmed the create. Next filter change
  // or nav rebuilds the panel from scratch.
  // Live-insert a freshly-created kanban card / table row without an HTMX
  // swap. The create POST returns ``204`` + ``acta:card-insert`` instead of
  // retargeting the form's own request at the column / table body — that
  // swap silently dropped (hanging the modal with a spinner) whenever its
  // target wasn't in the current DOM (wrong lazy panel, a status column
  // hidden by a filter), and closing the modal could detach the form
  // mid-swap. Inserting here is best-effort: a missing target is a no-op
  // (the toast already confirmed the create; the panel refetch on
  // ``acta:task-created`` keeps siblings fresh). ``htmx.swap`` is used
  // rather than hand-rolled DOM so table rows (``<tr>``) get the correct
  // foster-parenting wrapper and the inserted node runs the full
  // afterSwap/afterSettle lifecycle (Alpine init, kanban DnD re-bind).
  document.body.addEventListener("acta:card-insert", (evt) => {
    const detail = evt.detail || {};
    const html = detail.html;
    const target = detail.target;
    if (!html || !target || !window.htmx) return;
    const dest = document.querySelector(target);
    if (!dest) return;
    window.htmx.swap(dest, html, { swapStyle: detail.position || "beforeend" });
  });

  document.body.addEventListener("acta:list-insert-row", (evt) => {
    const detail = evt.detail || {};
    const html = detail.row_html;
    const keys = detail.section_keys || {};
    if (!html) return;
    Object.entries(keys).forEach(([axis, key]) => {
      const wrap = document.querySelector(`[data-list-axis="${axis}"]`);
      if (!wrap) return;
      const section = wrap.querySelector(`section[data-section-key="${CSS.escape(key)}"]`);
      if (!section) return;
      const ul = section.querySelector("ul");
      if (!ul) return;
      const li = document.createElement("li");
      li.innerHTML = html;
      // List view has no per-section sort control — it always uses the
      // default Task ordering (``-updated_at``). A freshly-created task
      // has the freshest timestamp, so it belongs at the top of the
      // section, not the bottom.
      ul.prepend(li);
      if (window.htmx) window.htmx.process(li);
      const counter = section.querySelector("[data-list-count]");
      if (counter) {
        const visible = ul.querySelectorAll("li").length;
        counter.textContent = String(visible);
      }
    });
  });

  // ── Timeline (Gantt) ───────────────────────────────────────────────
  // Ported out of an inline <script> in ``_timeline.html``. The timeline is
  // a lazy panel (``?panel=timeline``); HTMX + idiomorph DON'T re-execute
  // inline scripts on swap/morph, so the Gantt was dead after a tab-switch
  // or a wrapper refetch — drag + bar redraw never re-bound (only a full
  // boosted nav re-ran the script). Living here it re-inits on every
  // ``htmx:afterSettle`` against the fresh DOM, exactly like
  // ``initKanbanDnD``. The per-element ``tlInit`` flag on ``#tl-gantt`` keeps
  // it idempotent: a fresh swap clears it (re-init), an unrelated swap that
  // leaves the same gantt in place skips. i18n strings can't use template
  // tags here — they ride in on ``#tl-gantt`` ``data-i18n-*`` attributes.
  // ``root`` is the element carrying ``data-tl="gantt"``. Everything the
  // chart needs hangs under its ``[data-timeline]`` wrapper and is found
  // by ``data-tl`` marker, never by id: the Plan tab draws a second
  // timeline on the same page, and two elements cannot share an id.
  function initTimeline(gantt) {
    if (!gantt) return;
    const scope = gantt.closest("[data-timeline]") || document;
    const q = (name) => scope.querySelector(`[data-tl="${name}"]`);
    const qa = (selector) => scope.querySelectorAll(selector);
    if (gantt.dataset.tlInit === "1") return; // already bound on this element
    gantt.dataset.tlInit = "1";

    // Diagnostic marker — detect whether init re-ran after an HTMX swap.
    window.__tlRanAt = Date.now();

    // i18n labels handed over from the template (static JS can't run
    // ``{% trans %}``); fall back to English if an attribute is missing.
    const L = {
      withoutDeadline: gantt.dataset.i18nWithoutDeadline || "without deadline",
      start: gantt.dataset.i18nStart || "Start",
      end: gantt.dataset.i18nEnd || "End",
      due: gantt.dataset.i18nDue || "Due",
      overdue: gantt.dataset.i18nOverdue || "overdue",
      startAfterEnd: gantt.dataset.i18nStartAfterEnd || "start after end",
      endAfterDue: gantt.dataset.i18nEndAfterDue || "ends after deadline",
      pastMilestone: gantt.dataset.i18nPastMilestone || "past milestone",
      milestones: gantt.dataset.i18nMilestones || "milestones",
      sharedDate: gantt.dataset.i18nSharedDate || "shared date",
      sharedDates: gantt.dataset.i18nSharedDates || "shared dates",
      outsideWindow: gantt.dataset.i18nOutsideWindow || "outside this window",
    };

    const MONTHS = ["January", "February", "March", "April", "May", "June",
      "July", "August", "September", "October", "November", "December"];
    // The window a zoom shows, and what one press of ‹ › moves it by: six
    // months stepping a quarter, twelve ISO weeks stepping four, three weeks
    // stepping one. The chart is a window onto the plan, not a canvas with
    // the whole plan painted on it — a day's width falls out of the window
    // and the room the track has, instead of being fixed per zoom.
    const WINDOW = {
      day: { days: 21, step: 7 },
      week: { days: 84, step: 28 },
      month: { months: 6, step: 3 },
    };
    // Below this the track stops shrinking and the chart scrolls sideways
    // instead, so a narrow pane still gets readable columns.
    const MIN_TRACK_W = 680;
    // A bar never thinner than this, however short the work or wide the
    // window: at month zoom a day is about five pixels.
    const MIN_BAR_W = 10;
    const LS_KEY = "acta_timeline_zoom";
    const STATUS_COLOR = {
      "planned": "rgb(82 82 91)",
      "ready": "rgb(6 182 212)",
      "to-do": "rgb(37 99 235)",
      "in-progress": "rgb(124 58 237)",
      "in-review": "rgb(217 119 6)",
      "done": "rgb(5 150 105)",
    };

    // Live CSS-var references so JS-built header cells track theme switches.
    const CSS_BORDER = "rgb(var(--border))";
    const CSS_SFGD = "rgb(var(--subtle-foreground))";
    const CSS_PFGD = "rgb(var(--placeholder-foreground))";
    const CSS_BRAND_A = "rgb(108 126 251)"; // brand-400

    const tlEsc = (s) =>
      s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

    const parseDate = (s) => (s ? new Date(s + "T00:00:00") : null);
    const addDays = (d, n) => { const r = new Date(d); r.setDate(r.getDate() + n); return r; };
    const diffDays = (a, b) => Math.round((b - a) / 86400000);
    const toISO = (d) => d.toISOString().slice(0, 10);
    const fmtDate = (d) => (d ? `${MONTHS[d.getMonth()].slice(0, 3)} ${d.getDate()}` : "—");

    function weekNum(date) {
      const d = new Date(Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()));
      const dn = d.getUTCDay() || 7;
      d.setUTCDate(d.getUTCDate() + 4 - dn);
      const y0 = new Date(Date.UTC(d.getUTCFullYear(), 0, 1));
      return Math.ceil((((d - y0) / 86400000) + 1) / 7);
    }

    const today = parseDate(gantt.dataset.today);

    let zoom = localStorage.getItem(LS_KEY) || "week";
    // How many windows away from the one holding today. Per chart and never
    // stored: a window is where you are looking right now, not a preference,
    // and the Plan tab can draw a second chart that pages on its own.
    let off = 0;
    // The window itself — ``measure`` fills these before anything draws.
    let viewStart = today;
    let viewEnd = today;
    let viewDays = 1;
    let curDayW = 1;

    // Where the window starts for the current zoom and offset. Every zoom
    // keeps today a little in from the left edge: the past worth showing is
    // the recent past, the rest of the width is what is being planned.
    function windowStart() {
      if (zoom === "month") {
        return new Date(today.getFullYear(), today.getMonth() - 2 + off * WINDOW.month.step, 1);
      }
      if (zoom === "week") {
        const monday = addDays(today, -((today.getDay() + 6) % 7));
        return addDays(monday, -14 + off * WINDOW.week.step);
      }
      return addDays(today, -5 + off * WINDOW.day.step);
    }

    // A month window is counted in months, not days, so six months always
    // land on the 1st however long those months happen to be.
    function windowEnd(start) {
      if (zoom === "month") {
        return new Date(start.getFullYear(), start.getMonth() + WINDOW.month.months, 1);
      }
      return addDays(start, WINDOW[zoom].days);
    }

    // The window, plus the pixels one day gets inside it. The track fills
    // whatever the sticky task column leaves.
    function measure() {
      viewStart = windowStart();
      viewEnd = windowEnd(viewStart);
      viewDays = diffDays(viewStart, viewEnd);
      // One pixel of slack: a fractional total would hand the scroller a
      // horizontal scrollbar it has nothing to scroll.
      const room = scrollContainer ? Math.floor(scrollContainer.clientWidth - STICKY_LEFT_W) - 1 : 0;
      curDayW = Math.max(room, MIN_TRACK_W) / viewDays;
    }

    const inWindow = (date) => date >= viewStart && date < viewEnd;
    // A date's x inside the window, and that x held inside it.
    const xOf = (date) => diffDays(viewStart, date) * curDayW;
    const clampX = (x) => Math.min(Math.max(x, 0), viewDays * curDayW);

    function setZoom(z) {
      zoom = z;
      // The window length just changed, so "two windows back" no longer
      // names the same place — start again from the one holding today.
      off = 0;
      localStorage.setItem(LS_KEY, z);
      // Scoped to this chart, not the document: with a second timeline on
      // the page a global query had each init binding the other one's
      // buttons too.
      qa(".tl-zoom-btn").forEach((btn) => {
        const on = btn.dataset.zoom === z;
        btn.classList.toggle("bg-brand-500/15", on);
        btn.classList.toggle("text-brand-300", on);
        btn.classList.toggle("text-subtle-foreground", !on);
      });
      render();
    }

    qa(".tl-zoom-btn").forEach((btn) =>
      btn.addEventListener("click", () => setZoom(btn.dataset.zoom)),
    );

    // ‹ › move the window by its own step.
    function step(by) {
      off += by;
      render();
    }

    function renderHeader(dayW) {
      const monthsEl = q("months");
      const unitsEl = q("units");
      monthsEl.innerHTML = "";
      unitsEl.innerHTML = "";

      const renderDays = viewDays;

      let curMonth = -1, mEl = null;
      for (let i = 0; i < renderDays; i++) {
        const d = addDays(viewStart, i);
        if (d.getMonth() !== curMonth) {
          curMonth = d.getMonth();
          mEl = document.createElement("div");
          mEl.style.cssText = "flex-shrink:0;display:flex;align-items:center;padding:0 8px;" +
            "font-size:10px;font-family:ui-monospace,monospace;font-weight:700;" +
            `text-transform:uppercase;letter-spacing:.06em;color:${CSS_SFGD};` +
            `border-right:1px solid ${CSS_BORDER};overflow:hidden;width:0px;`;
          mEl.textContent = `${MONTHS[curMonth]} ${d.getFullYear()}`;
          monthsEl.appendChild(mEl);
        }
        mEl.style.width = (parseFloat(mEl.style.width) + dayW) + "px";
      }

      if (zoom === "week") {
        for (let i = 0; i < renderDays; i += 7) {
          const d = addDays(viewStart, i);
          const now = diffDays(viewStart, today) >= i && diffDays(viewStart, today) < i + 7;
          const el = document.createElement("div");
          el.style.cssText = "flex-shrink:0;display:flex;align-items:center;justify-content:center;" +
            `font-size:10px;font-family:ui-monospace,monospace;font-weight:${now ? "700" : "500"};` +
            `color:${now ? CSS_BRAND_A : CSS_SFGD};` +
            `border-right:1px solid ${CSS_BORDER};width:${7 * dayW}px;`;
          el.textContent = `W${weekNum(d)}`;
          unitsEl.appendChild(el);
        }
      } else if (zoom === "month") {
        let prevM = -1, el = null;
        for (let i = 0; i < viewDays; i++) {
          const d = addDays(viewStart, i);
          if (d.getMonth() !== prevM) {
            prevM = d.getMonth();
            const now = d.getMonth() === today.getMonth() && d.getFullYear() === today.getFullYear();
            el = document.createElement("div");
            el.style.cssText = "flex-shrink:0;display:flex;align-items:center;justify-content:center;" +
              `font-size:10px;font-family:ui-monospace,monospace;font-weight:${now ? "700" : "500"};` +
              `color:${now ? CSS_BRAND_A : CSS_SFGD};` +
              `border-right:1px solid ${CSS_BORDER};width:0px;`;
            el.textContent = MONTHS[d.getMonth()].slice(0, 3);
            unitsEl.appendChild(el);
          }
          el.style.width = (parseFloat(el.style.width) + dayW) + "px";
        }
      } else {
        for (let i = 0; i < viewDays; i++) {
          const d = addDays(viewStart, i);
          const now = diffDays(viewStart, today) === i;
          const we = d.getDay() === 0 || d.getDay() === 6;
          const el = document.createElement("div");
          el.style.cssText = "flex-shrink:0;display:flex;align-items:center;justify-content:center;" +
            `font-size:10px;font-family:ui-monospace,monospace;font-weight:${now ? "700" : "500"};` +
            `color:${now ? CSS_BRAND_A : we ? CSS_PFGD : CSS_SFGD};` +
            `background:${we ? "rgb(var(--muted) / .3)" : "transparent"};` +
            `border-right:1px solid ${CSS_BORDER};width:${dayW}px;`;
          el.textContent = d.getDate();
          unitsEl.appendChild(el);
        }
      }

      const fullW = (renderDays * dayW) + "px";
      gantt.style.minWidth = fullW;
      q("body").style.minWidth = fullW;
    }

    // How much of the bar is filled, by status: the design's reading of
    // "how far along is this one piece of work" — done is the whole bar,
    // in review most of it, in progress not yet half.
    const BAR_FILL = {
      "done": "100%",
      "in-review": "75%",
      "in-progress": "45%",
    };
    function barClass(status, overdue) {
      return overdue ? "tl-overdue" : "";
    }

    // The part of a bar that runs past the date it was committed to.
    // Rose from the line on, with the overrun spelled out after the bar:
    // a plan that contradicts itself should say so where it happens, not
    // only in a column at the far right.
    function renderOverrun(row, dayW) {
      const msDate = parseDate(row.dataset.msDate);
      // Measured against the deadline, not the work bar: "late" here is
      // the milestone rule the rest of the product states — unfinished
      // and due after the date it was committed to (ADR 0037). An open
      // task usually has no end date at all.
      const limit = parseDate(row.dataset.due) || parseDate(row.dataset.end);
      if (!msDate || !limit || limit <= msDate) return;
      if (row.dataset.status === "done") return;
      // The overrun starts the day after the milestone; outside the window
      // there is nothing to draw it against.
      if (limit < viewStart || msDate >= viewEnd) return;
      const left = clampX(xOf(msDate) + dayW);
      const width = Math.max(clampX(xOf(limit) + dayW) - left, MIN_BAR_W);
      const over = document.createElement("div");
      over.className = "tl-gwrap tl-overrun";
      over.style.cssText = `left:${left}px;width:${width}px;pointer-events:none;`;
      over.innerHTML =
        '<div style="width:100%;height:100%;border-radius:0 5px 5px 0;' +
        'background:rgb(244 63 94 / .15);border:1px solid rgb(244 63 94 / .5);border-left:0;"></div>' +
        `<span style="position:absolute;left:100%;top:0;height:100%;display:flex;align-items:center;` +
        `margin-left:8px;font-family:ui-monospace,monospace;font-size:10px;white-space:nowrap;` +
        `color:rgb(251 113 133);">+${diffDays(msDate, limit)}d ${L.pastMilestone}</span>`;
      row.appendChild(over);
    }

    // Work the window does not reach: an arrow pinned to the edge it fell
    // off, carrying the date it would be found at. A bar clamped to the
    // boundary instead would claim this window holds work that is months
    // away. Returns true when it drew one, so the bars skip the row.
    function renderOffWindow(row, start, end, due) {
      const last = due || end || start;
      const first = start || due || end;
      if (!first || !last) return false;
      const before = last < viewStart;
      const after = first >= viewEnd;
      if (!before && !after) return false;
      const sprite = gantt.dataset.sprite || "";
      const icon = before ? "chevron-left" : "chevron-right";
      const chip = document.createElement("span");
      chip.className = "tl-offwin " + (before ? "l" : "r");
      chip.innerHTML =
        `<svg width="12" height="12" viewBox="0 0 24 24" style="flex:none"><use href="${sprite}#lu-${icon}"/></svg>` +
        `<span>${before ? L.due : L.start} ${fmtDate(before ? last : first)}</span>`;
      row.appendChild(chip);
      return true;
    }

    function renderBars(dayW) {
      qa(".tl-row").forEach((row) => {
        row.querySelectorAll(".tl-gwrap,.tl-nodate,.tl-deadline,.tl-overrun,.tl-offwin")
          .forEach((el) => el.remove());

        const start = parseDate(row.dataset.start);
        const end = parseDate(row.dataset.end);
        const due = parseDate(row.dataset.due);
        const status = row.dataset.status;

        if (renderOffWindow(row, start, end, due)) return;
        renderOverrun(row, dayW);
        // "overdue" tracks the DEADLINE (due_date), not the bar: not done and
        // the hard deadline has passed.
        const overdue = due && due < today && status !== "done";
        const title = row.dataset.title || "";

        // ── the work bar (start → end), DISPLAY-ONLY ──────────────────
        // start/end are automatic (set on in-progress / done); the bar just
        // shows the actual span. Nothing about the bar is draggable — the only
        // draggable thing on the timeline is the deadline (below). Corrections
        // to start/end go through the rail / modal date cells.
        if (start && end) {
          // start after end → a data error: render across the real span,
          // semi-transparent + rose-dashed (``tl-invalid``). Fixed in the modal.
          const inverted = start > end;
          const lo = inverted ? end : start;
          const hi = inverted ? start : end;
          const left = clampX(xOf(lo));
          const width = Math.max(clampX(xOf(hi) + dayW) - left, MIN_BAR_W);
          const cls = inverted
            ? barClass(status, false) + " tl-invalid"
            : barClass(status, overdue) + (overdue ? " tl-overdue" : "");

          const wrap = document.createElement("div");
          wrap.className = "tl-gwrap";
          wrap.style.left = left + "px";
          wrap.style.width = width + "px";
          wrap.innerHTML =
            `<div class="tl-gbar ${cls}">` +
            `<span class="tl-gfill" style="width:${BAR_FILL[status] || "0%"}"></span>` +
            "</div>";
          wrap.addEventListener("mouseenter", (e) => showTip(e, row));
          wrap.addEventListener("mousemove", moveTip);
          wrap.addEventListener("mouseleave", hideTip);
          wrap.addEventListener("click", (e) => openModal(e, row));
          row.appendChild(wrap);
        } else if (start || end) {
          // Open-ended: only one of start / end is set (e.g. in-progress with
          // a start but not yet done). Solid edge on the known date, fading
          // toward the unknown side. Display-only.
          const color = STATUS_COLOR[status] || STATUS_COLOR["planned"];
          const fadeW = Math.max(dayW * 6, 96);
          const wrap = document.createElement("div");
          wrap.className = "tl-gwrap";

          if (start) {
            const left = clampX(xOf(start));
            const width = Math.min(fadeW, viewDays * dayW - left);
            wrap.style.cssText = `left:${left}px;width:${width}px;`;
            wrap.innerHTML =
              `<div class="tl-fadebar" style="background:linear-gradient(to right, ${color} 0%, ${color} 45%, transparent 100%);">` +
                `<span class="tl-label">${tlEsc(title)}</span>` +
              "</div>";
          } else {
            const right = clampX(xOf(end) + dayW);
            const left = Math.max(0, right - fadeW);
            wrap.style.cssText = `left:${left}px;width:${right - left}px;`;
            wrap.innerHTML =
              `<div class="tl-fadebar" style="justify-content:flex-end;background:linear-gradient(to left, ${color} 0%, ${color} 45%, transparent 100%);">` +
                `<span class="tl-label">${tlEsc(title)}</span>` +
              "</div>";
          }
          wrap.addEventListener("mouseenter", (e) => showTip(e, row));
          wrap.addEventListener("mousemove", moveTip);
          wrap.addEventListener("mouseleave", hideTip);
          wrap.addEventListener("click", (e) => openModal(e, row));
          row.appendChild(wrap);
        }

        // ── the deadline ◆ — the ONLY draggable element ──────────────
        // Solid when a deadline is set; a faint "ghost" at today when not
        // (drag it to set the deadline; a plain click opens the task). Rose
        // when breached (overdue, or the plan ends after it).
        const breached = due && (overdue || (end && end > due && status !== "done"));
        // No diamond for a date the window does not cover: pinned to the
        // edge it would read as a deadline today, and dragging it would set
        // one.
        const anchor = due || today;
        if (!inWindow(anchor)) return;
        const x = xOf(anchor) + dayW / 2;
        const mark = document.createElement("div");
        mark.className =
          "tl-deadline" + (breached ? " tl-deadline-late" : "") + (due ? "" : " tl-deadline-ghost");
        mark.style.left = (x - 6) + "px";
        mark.innerHTML = '<span class="tl-diamond"></span>';
        mark.addEventListener("mouseenter", (e) => showTip(e, row));
        mark.addEventListener("mousemove", moveTip);
        mark.addEventListener("mouseleave", hideTip);
        attachDeadlineDrag(mark, row, dayW);
        row.appendChild(mark);
      });

      updateMissingCount();
    }

    function updateMissingCount() {
      // Flag tasks with no deadline — the one date you plan ahead here.
      let missing = 0;
      qa(".tl-row:not([hidden])").forEach((row) => {
        if (!row.dataset.due) missing++;
      });
      const badge = q("missing");
      badge.textContent = missing > 0 ? `${missing} ${L.withoutDeadline}` : "";
    }

    const tip = q("tip");
    const tipTitle = q("tip-title");
    const tipStart = q("tip-start");
    const tipEnd = q("tip-end");
    const tipDue = q("tip-due");
    const ICO_CLOCK = '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>';
    const ICO_FLAG = '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z"/><line x1="4" y1="22" x2="4" y2="15"/></svg>';
    const ICO_CAL = '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>';
    const WARN = (txt) => ` <span style="color:rgb(248 113 113);font-weight:700;"> — ${txt}</span>`;

    function showTip(e, row) {
      if (_tlDragging) return;
      const start = parseDate(row.dataset.start);
      const end = parseDate(row.dataset.end);
      const due = parseDate(row.dataset.due);
      const status = row.dataset.status;
      tipTitle.textContent = `${row.dataset.slug} — ${row.dataset.title || ""}`;
      tipStart.innerHTML = `${ICO_CLOCK} ${L.start}: ${fmtDate(start)}`;

      let endHtml = `${ICO_FLAG} ${L.end}: ${fmtDate(end)}`;
      if (start && end && start > end) endHtml += WARN(L.startAfterEnd);
      tipEnd.innerHTML = endHtml;

      let dueHtml = `${ICO_CAL} ${L.due}: ${fmtDate(due)}`;
      if (due && status !== "done") {
        if (due < today) dueHtml += WARN(`${diffDays(due, today)}d ${L.overdue}`);
        else if (end && end > due) dueHtml += WARN(L.endAfterDue);
      }
      tipDue.innerHTML = dueHtml;

      tip.classList.add("tl-tip-on");
      moveTip(e);
    }

    function openModal(e, row) {
      if (_tlDragging) return;
      const url = row.dataset.url;
      if (!url || typeof htmx === "undefined") return;
      htmx.ajax("GET", withModalParam(url), { target: "#modal-root", swap: "innerHTML" });
    }

    function moveTip(e) {
      const x = e.clientX + 14;
      const y = e.clientY - tip.offsetHeight / 2;
      tip.style.left = Math.min(x, window.innerWidth - tip.offsetWidth - 8) + "px";
      tip.style.top = Math.max(8, Math.min(y, window.innerHeight - tip.offsetHeight - 8)) + "px";
    }

    function hideTip() {
      tip.classList.remove("tl-tip-on");
    }

    // Shared flag — suppresses the click→modal that fires after a deadline
    // drag gesture, and the hover tooltip mid-drag.
    let _tlDragging = false;

    // Drag the deadline diamond ◆ horizontally to set ``due_date`` inline.
    // A move (not a resize): the marker tracks the cursor day-by-day; on
    // release it POSTs ``set_task_due_date``. Past dates allowed. Tapping it
    // (no move) opens the task modal.
    function attachDeadlineDrag(mark, row, dayW) {
      const csrf = row.dataset.csrf;
      let dragging = false, startX = 0, origL = 0, moved = false;

      mark.addEventListener("pointerdown", (e) => {
        dragging = true;
        moved = false;
        _tlDragging = false;
        startX = e.clientX;
        origL = parseInt(mark.style.left, 10);
        mark.setPointerCapture(e.pointerId);
        mark.classList.add("tl-deadline-active");
        hideTip();
        e.preventDefault();
        e.stopPropagation();
      });

      mark.addEventListener("pointermove", (e) => {
        if (!dragging) return;
        const dx = e.clientX - startX;
        if (Math.abs(dx) > 3) { moved = true; _tlDragging = true; }
        const snapDx = Math.round(dx / dayW) * dayW;
        mark.style.left = Math.max(0, origL + snapDx) + "px";
        const snap = q("snap");
        snap.style.display = "block";
        snap.style.left = (parseInt(mark.style.left, 10) + 6) + "px";
      });

      mark.addEventListener("pointerup", (e) => {
        if (!dragging) return;
        dragging = false;
        mark.classList.remove("tl-deadline-active");
        q("snap").style.display = "none";
        setTimeout(() => { _tlDragging = false; }, 0);
        if (!moved) {
          openModal(e, row);
          return;
        }
        // Marker centre sits at ``left + 6`` → recover the day under it.
        const centerX = parseInt(mark.style.left, 10) + 6;
        const newDue = addDays(viewStart, Math.round((centerX - dayW / 2) / dayW));
        row.dataset.due = toISO(newDue);
        patchDate(row.dataset.dueUrl, { due_date: toISO(newDue) }, csrf);
        renderBars(dayW);
      });
    }

    function patchDate(url, data, csrf) {
      // Network errors reject (caught below). HTTP 4xx/5xx resolve normally
      // with res.ok=false, so we toast both paths so the user gets feedback
      // instead of silently "snapping back" deadline / start / end without
      // explanation. Matches the kanban drop + promote chip behaviour.
      fetch(url, {
        method: "POST",
        headers: { "X-CSRFToken": csrf, "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams(data),
      })
        .then((res) => {
          if (!res.ok) {
            console.error("[timeline] patch failed:", res.status, res.statusText);
            if (window.actaToast) window.actaToast("Date update failed — please retry.", "error");
          }
        })
        .catch((err) => {
          console.error("[timeline] patch failed:", err);
          if (window.actaToast) window.actaToast("Network error — date not updated.", "error");
        });
    }

    // Milestones as markers, the way MS Project, Linear and Asana draw
    // them: a line down the chart and a chip at the top, never a band.
    // A milestone is a point — it has no duration to fill (ADR 0037).
    // Chips that would overlap drop to a second lane and keep their line;
    // the strip grows to fit, and collapses to nothing when there is
    // nothing to mark.
    const MS_LANE_H = 22;
    const MS_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    const shortDate = (d) => MS_MONTHS[d.getMonth()] + " " + d.getDate();
    const escapeHtml = (text) => String(text).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[ch]);

    // Milestones as markers, the way MS Project, Linear and Asana draw
    // them: a line down the chart and a chip in the lane at the top,
    // never a band — a milestone is a point and has no duration to fill
    // (ADR 0037). Dates that fall on the same day merge into one chip
    // that says how many, because two chips on one line cannot both be
    // read. Chips that would still overlap drop to a second row and keep
    // their line; the lane grows to fit and collapses to nothing when
    // there is nothing to mark.
    function renderMilestones(dayW) {
      const strip = q("ms-strip");
      const lines = q("ms-lines");
      const data = q("ms-data");
      const leftCell = q("ms-left");
      const note = q("ms-note");
      if (!strip || !lines || !data) return;
      strip.innerHTML = "";
      lines.innerHTML = "";
      const hide = () => {
        strip.style.height = "0px";
        if (leftCell) leftCell.style.display = "none";
      };
      const marks = [...data.children];
      if (!marks.length) return hide();

      // One entry per date, however many milestones share it.
      const byDate = new Map();
      marks.forEach((mark) => {
        const key = mark.dataset.msDate;
        if (!key) return;
        if (!byDate.has(key)) byDate.set(key, []);
        byDate.get(key).push(mark);
      });
      if (!byDate.size) return hide();

      const body = q("body");
      const height = body ? body.scrollHeight : 0;
      const sprite = gantt.dataset.sprite || "";
      const lanes = [];
      let shared = 0;
      // Dates the window has paged past still deserve a mention: a lane that
      // simply empties reads as "nothing is committed here".
      let outside = 0;
      [...byDate.entries()].sort().forEach(([iso, group]) => {
        const date = parseDate(iso);
        if (!date) return;
        if (!inWindow(date)) {
          outside += group.length;
          return;
        }
        const x = xOf(date);
        const closed = group.every((m) => m.dataset.msClosed === "1");
        const overdue = !closed && date < today;
        const colour = closed ? CSS_PFGD : overdue ? "rgb(251 113 133)" : CSS_BRAND_A;
        if (group.length > 1) shared += 1;

        const line = document.createElement("div");
        line.style.cssText = "position:absolute;top:0;width:0;pointer-events:none;" +
          `height:${height}px;left:${x}px;border-left:1px ${closed ? "dotted" : "dashed"} ${colour};`;
        lines.appendChild(line);

        const label = group.length > 1
          ? `${group.length} ${L.milestones}`
          : group[0].dataset.msName;
        const chip = document.createElement(group.length > 1 ? "span" : "a");
        if (group.length === 1) chip.href = group[0].dataset.msUrl;
        chip.title = group.map((m) => `${m.dataset.msName} · ${m.dataset.msDate}`).join("\n");
        chip.innerHTML =
          `<svg width="10" height="10" viewBox="0 0 24 24" style="flex:none;color:${colour}">` +
          `<use href="${sprite}#lu-diamond"/></svg>` +
          `<span style="overflow:hidden;text-overflow:ellipsis">${escapeHtml(label)}</span>` +
          `<span style="font-family:ui-monospace,monospace;color:${CSS_PFGD}">${shortDate(date)}</span>`;
        chip.style.cssText = "position:absolute;display:inline-flex;align-items:center;gap:4px;" +
          "height:18px;padding:0 6px;border-radius:5px;font-size:10px;white-space:nowrap;z-index:10;" +
          `background:rgb(var(--card));border:1px solid ${colour};color:rgb(var(--foreground));` +
          "max-width:220px;overflow:hidden;";
        strip.appendChild(chip);

        const w = chip.getBoundingClientRect().width || 90;
        // Near the right edge the chip hangs off the chart, so it flips
        // to the other side of its own line rather than being cut.
        const flip = x + w > strip.scrollWidth - 8;
        const left = flip ? Math.max(0, x - w) : x;
        let lane = lanes.findIndex((edge) => left > edge + 6);
        if (lane === -1) {
          lane = lanes.length;
          lanes.push(0);
        }
        lanes[lane] = left + w;
        chip.style.left = left + "px";
        chip.style.top = (lane * MS_LANE_H + 3) + "px";
      });

      // One empty row when every date is out of the window, so the note
      // below has somewhere to sit.
      const stripH = lanes.length ? lanes.length * MS_LANE_H + 6 : outside ? MS_LANE_H + 6 : 0;
      strip.style.height = stripH + "px";
      if (leftCell) {
        leftCell.style.display = stripH ? "flex" : "none";
        leftCell.style.height = stripH + "px";
      }
      if (note) {
        note.textContent = shared
          ? `${shared} ${shared === 1 ? L.sharedDate : L.sharedDates}`
          : outside
            ? `${outside} ${L.outsideWindow}`
            : "";
      }
    }

    // A group row on the Plan tab. A milestone is a point, so it draws
    // as a diamond on its date and nothing else — no band, no duration
    // (ADR 0037). An epic or a status row draws nothing at all: those
    // are readings of the work, not commitments, and the design leaves
    // their track empty for exactly that reason.
    const MS_STATE_COLOUR = {
      overdue: "rgb(251 113 133)",
      complete: "rgb(16 185 129)",
      closed: CSS_PFGD,
    };
    function renderLanes(dayW) {
      qa(".tl-lane").forEach((lane) => {
        lane.querySelectorAll(".tl-lane-mark").forEach((el) => el.remove());
        const date = parseDate(lane.dataset.laneDate);
        if (!date || !inWindow(date)) return;
        const mark = document.createElement("span");
        mark.className = "tl-lane-mark";
        mark.title = lane.dataset.laneLabel || "";
        mark.style.cssText = "position:absolute;top:50%;width:10px;height:10px;border-radius:2px;" +
          `left:${xOf(date)}px;transform:translate(-50%,-50%) rotate(45deg);` +
          `background:${MS_STATE_COLOUR[lane.dataset.laneState] || CSS_BRAND_A};`;
        lane.appendChild(mark);
      });
    }

    function renderTodayLine(dayW) {
      const line = q("today-line");
      const snap = q("snap");
      // The body's own height, not a row count: the Plan's rows are not
      // all 40px (its note lines are shorter), and a counted height left
      // the lines short by one note each.
      const body = q("body");
      const height = body ? body.scrollHeight : 0;
      line.style.left = xOf(today) + "px";
      line.style.height = height + "px";
      line.style.display = inWindow(today) ? "block" : "none";
      snap.style.height = (height + 56) + "px";
    }

    // Saturdays and Sundays, shaded the full height of the chart — day zoom
    // only, where a column is wide enough for the break to read. The bands
    // share the today line's layer (see the template's style block) so they
    // cover the row striping and still pass under the bars.
    function renderWeekends() {
      const strip = q("weekends");
      if (!strip) return;
      strip.innerHTML = "";
      if (zoom !== "day") return;
      const body = q("body");
      const height = body ? body.scrollHeight : 0;
      for (let i = 0; i < viewDays; i++) {
        const d = addDays(viewStart, i);
        if (d.getDay() % 6) continue; // 0 Sunday, 6 Saturday
        const band = document.createElement("div");
        band.style.cssText = "position:absolute;top:0;background:rgb(var(--muted) / .3);" +
          `left:${i * curDayW}px;width:${curDayW}px;height:${height}px;`;
        strip.appendChild(band);
      }
    }

    // Re-run by acta.js applyClientFilters after a client-side filter pass.
    window.__tlAfterFilter = () => {
      renderTodayLine(curDayW);
      renderWeekends();
      renderMilestones(curDayW);
      updateMissingCount();
    };

    // Single scroller (#tl-scroll) handles both axes; sticky left column +
    // sticky date header are CSS-only. No JS scroll sync — eliminates the
    // trackpad lag the previous two-pane setup couldn't dodge.
    const scrollContainer = q("scroll");
    const STICKY_LEFT_W = 260;

    // Today no longer scrolls the chart — it brings the window back to the
    // one holding today, which is the same gesture the arrows perform.
    const prevBtn = q("prev");
    const nextBtn = q("next");
    const todayBtn = q("today-btn");
    todayBtn.addEventListener("click", () => {
      off = 0;
      render();
    });
    if (prevBtn) prevBtn.addEventListener("click", () => step(-1));
    if (nextBtn) nextBtn.addEventListener("click", () => step(1));

    // What the window is called, and whether it is the one holding today.
    function renderWindowLabel() {
      const range = q("range");
      if (range) range.textContent = `${fmtDate(viewStart)} – ${fmtDate(addDays(viewEnd, -1))}`;
      todayBtn.classList.toggle("text-brand-300", off !== 0);
      todayBtn.classList.toggle("text-subtle-foreground", off === 0);
    }

    function render() {
      measure();
      renderWindowLabel();
      renderHeader(curDayW);
      renderBars(curDayW);
      renderTodayLine(curDayW);
      renderWeekends();
      renderLanes(curDayW);
      renderMilestones(curDayW);
    }

    // The room the track has decides a day's width, so a resized pane is a
    // re-render. Guarded on a real width change: the render writes
    // ``minWidth`` inside the scroller, and an unguarded observer would feed
    // itself its own output.
    if (scrollContainer) {
      if (scrollContainer._tlRO) scrollContainer._tlRO.disconnect();
      let lastW = scrollContainer.clientWidth;
      scrollContainer._tlRO = new ResizeObserver(() => {
        const w = scrollContainer.clientWidth;
        if (Math.abs(w - lastW) < 2) return;
        lastW = w;
        render();
      });
      scrollContainer._tlRO.observe(scrollContainer);
    }

    setZoom(zoom);

    // Re-run today-line when Alpine un-hides the panel (bars/line computed
    // while ``display:none`` resolve against a 0-width box). The ``[x-show]``
    // wrapper is the persistent panel slot — it survives lazy re-fetches —
    // so disconnect any observer a prior init left on it before attaching a
    // fresh one bound to the current render closure (else observers stack
    // and the callback points at detached elements).
    const panel = scrollContainer.closest("[x-show]");
    if (panel) {
      if (panel._tlObs) panel._tlObs.disconnect();
      panel._tlObs = new MutationObserver(() => {
        // A full render, not just the lines: everything was measured against
        // a zero-width track while the panel was hidden.
        if (panel.style.display !== "none") render();
      });
      panel._tlObs.observe(panel, { attributes: true, attributeFilter: ["style"] });
    }
  }

  function initTimelines() {
    document.querySelectorAll('[data-tl="gantt"]').forEach(initTimeline);
  }

  document.body.addEventListener("htmx:afterSettle", initTimelines);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initTimelines);
  } else {
    initTimelines();
  }

  // Walk every kanban column, look at the *visible* cards inside,
  // and refresh the substatus row (overdue count / "++ N this week" /
  // avatar stack) so the header doesn't carry stale numbers after a
  // client-side filter hides cards. Matches the logic the server
  // applies in ``_build_kanban_columns`` (apps/web/views_list_context.py) but
  // re-runs in pure DOM after every filter pass.
  function recomputeKanbanSubstatus() {
    document.querySelectorAll(".kanban-column").forEach((body) => {
      const status = body.dataset.status;
      if (!status) return;
      // The substatus row sits in the column header (sibling of the
      // ``.kanban-column`` body). Walk up to the column container
      // and find the row by its data-attr.
      const column = body.closest("[x-data]");
      if (!column) return;
      const row = column.querySelector(`[data-substatus-row="${status}"]`);
      if (!row) return;

      const visibleCards = body.querySelectorAll("[data-task-id]:not([hidden])");
      let overdueCount = 0;
      let doneThisWeekCount = 0;
      const seenAssignees = new Set();
      const avatarSources = [];

      visibleCards.forEach((card) => {
        if (card.dataset.overdue === "1") overdueCount += 1;
        if (card.dataset.doneThisWeek === "1") doneThisWeekCount += 1;

        const assigneeId = card.dataset.assigneeId;
        if (assigneeId && !seenAssignees.has(assigneeId) && avatarSources.length < 4) {
          seenAssignees.add(assigneeId);
          const av = card.querySelector("[data-task-assignee-avatar]");
          if (av) {
            avatarSources.push({
              bg: av.dataset.avatarBg || av.style.backgroundColor,
              initial: av.dataset.avatarInitial || av.textContent.trim(),
              name: av.dataset.avatarName || av.getAttribute("title") || "",
              url: av.dataset.avatarUrl || "",
            });
          }
        }
      });

      const overdueEl = row.querySelector("[data-substatus-overdue]");
      const doneEl = row.querySelector("[data-substatus-done-this-week]");
      const emptyEl = row.querySelector("[data-substatus-empty]");
      const avatarsEl = row.querySelector("[data-substatus-avatars]");

      const showOverdue = overdueCount > 0;
      const showDoneThisWeek = status === "done" && doneThisWeekCount > 0 && !showOverdue;

      if (overdueEl) {
        overdueEl.textContent = `!! ${overdueCount} overdue`;
        overdueEl.classList.toggle("hidden", !showOverdue);
      }
      if (doneEl) {
        doneEl.textContent = `++ ${doneThisWeekCount} this week`;
        doneEl.classList.toggle("hidden", !showDoneThisWeek);
      }
      if (emptyEl) {
        emptyEl.classList.toggle("hidden", showOverdue || showDoneThisWeek);
      }

      if (avatarsEl) {
        avatarsEl.innerHTML = "";
        avatarSources.forEach((src, i) => {
          let el;
          if (src.url) {
            el = document.createElement("img");
            el.src = src.url;
            el.className = "w-3.5 h-3.5 rounded-full object-cover" + (i > 0 ? " -ml-1" : "");
          } else {
            el = document.createElement("span");
            el.className =
              "w-3.5 h-3.5 rounded-full text-white grid place-items-center text-[8px] font-medium" +
              (i > 0 ? " -ml-1" : "");
            el.style.backgroundColor = src.bg;
            el.textContent = src.initial;
          }
          el.style.boxShadow = "0 0 0 1.5px rgb(var(--card))";
          el.setAttribute("title", src.name);
          avatarsEl.appendChild(el);
        });
      }

      // Collapse the whole substatus row when a filter leaves it with
      // nothing to show (no overdue / done-trend / avatars), so it stops
      // reserving a blank 14px band under the header.
      const hasContent = showOverdue || showDoneThisWeek || avatarSources.length > 0;
      row.classList.toggle("hidden", !hasContent);
    });
  }

  function bindFilterForm() {
    const form = document.getElementById("filter-form");
    if (!form || form.dataset.clientFiltersBound === "true") return;
    // The inbox reuses ``#filter-form`` for its project strip but filters
    // server-side (notifications / updates aren't task rows), so leave
    // HTMX's normal round-trip alone — don't hijack it with the
    // client-side task filter below.
    if (form.dataset.serverFilter === "true") return;
    form.dataset.clientFiltersBound = "true";
    // The filter chips in ``_filters_sidebar.html`` use Alpine
    // ``@change.stop`` — that stops the change event from bubbling to
    // the form, so we can't hang ``change`` listeners on the form
    // itself. They DO call ``form.requestSubmit()`` though, which
    // routes through HTMX → ``htmx:beforeRequest`` fires on the
    // form. We hijack that hook: cancel the request and run our
    // client-side filter instead. ``htmx:beforeRequest`` survives
    // ``.stop`` because it's dispatched by HTMX itself on the form
    // node, not bubbled up from the chip.
    form.addEventListener("htmx:beforeRequest", (evt) => {
      evt.preventDefault();
      applyClientFilters();
    });
    // Search input doesn't go through ``requestSubmit`` (no
    // ``hx-trigger`` on it), so we drive it directly with a debounced
    // input listener.
    const q = form.querySelector('input[name="q"]');
    if (q) {
      let qTimer = null;
      q.addEventListener("input", () => {
        if (qTimer) clearTimeout(qTimer);
        qTimer = setTimeout(applyClientFilters, 150);
      });
    }
  }
  bindFilterForm();
  // Cold-load: server renders every kanban column + every chip-matched
  // row, so the page starts in a state that matches "all toggles cleared".
  // If the user's persisted state (cookie ``show_backlog`` / ``show_archived``
  // / show-my-projects) differs, applyClientFilters needs to run once to
  // hide the planned/ready columns, archived rows, etc. ``htmx:afterSettle``
  // only fires after an HTMX swap, so without this initial call the toggle
  // state visibly mismatches the DOM until the user triggers any HTMX
  // request.
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => applyClientFilters());
  } else {
    applyClientFilters();
  }
  document.body.addEventListener("htmx:afterSettle", () => {
    // Re-bind in case the form was swapped (panel re-render) and
    // re-apply filters so freshly server-rendered rows pick up the
    // current client state. Skipped when our own ``schedulePanelRefresh``
    // just landed — the server response already applied the current
    // chips, so a second pass would only waste reflow time (and was
    // visibly flickering one stale row during the gap).
    bindFilterForm();
    // Always re-run the client filter pass after a swap. An earlier
    // ``__actaSkipNextFilterPass`` flag tried to skip this when our own
    // ``schedulePanelRefresh`` was the trigger (the server response was
    // already chip-filtered), but skipping also dropped the
    // column-hide / section-hide bookkeeping that doesn't depend on
    // chips — toggling ``show_backlog`` off left the now-empty
    // planned/ready kanban columns visible because the post-swap pass
    // never ran. The 30ish ms it takes on a 1500-row board is worth
    // the consistency.
    applyClientFilters();
  });
  // Reset button broadcasts ``acta:filter-reset`` — chips reset
  // themselves via @acta:filter-reset.window listeners. After they've
  // settled, re-apply (empty state → everything visible).
  window.addEventListener("acta:filter-reset", () => {
    setTimeout(applyClientFilters, 0);
  });

  // Client-side table sort. Each ``<tr>`` carries ``data-sort-*``
  // attributes pre-rendered by the server (see _table.html). On a
  // sort-header click we reshuffle rows in-place — no HTTP round-trip,
  // no DOM replacement — so sort is instant up to a few thousand
  // rows. URL still updates via ``history.pushState`` so a refresh
  // or shared link picks the same order back up on the server.
  //
  // Comparators mirror ``apply_task_ordering`` in apps/web/filters.py:
  // status uses workflow order (encoded as 0-4 in data-sort-status),
  // priority sinks "no priority" via the rank 99, assignee / due /
  // size are NULLS LAST regardless of direction.
  const SORT_BLANK_LAST_KEYS = new Set(["size", "due", "assignee"]);
  const SORT_NUMERIC_KEYS = new Set(["status", "priority", "size"]);
  // ``title`` has no ``data-sort-title``: the row already carries
  // ``data-task-title`` and printing a lowercased copy beside it cost 55
  // bytes a row for nothing. Lowercase here instead.
  function sortValue(el, key, prop) {
    if (key === "title") {
      return (el.dataset.sortTitle || el.dataset.taskTitle || "").toLowerCase();
    }
    return el.dataset[prop] || "";
  }

  function compareRows(a, b, key, dir) {
    const prop = "sort" + key.charAt(0).toUpperCase() + key.slice(1);
    const av = sortValue(a, key, prop);
    const bv = sortValue(b, key, prop);
    if (SORT_BLANK_LAST_KEYS.has(key)) {
      if (av === "" && bv === "") return 0;
      if (av === "") return 1;
      if (bv === "") return -1;
    }
    let cmp;
    if (SORT_NUMERIC_KEYS.has(key)) {
      cmp = parseFloat(av) - parseFloat(bv);
    } else {
      cmp = av < bv ? -1 : av > bv ? 1 : 0;
    }
    return dir === "desc" ? -cmp : cmp;
  }

  function applyClientSort(tbody, clauses) {
    // ``clauses`` is an array of ``{key, dir}`` evaluated in order
    // (lexicographic on the first column, ties broken by the next,
    // and so on) — matches Django's multi-key ``order_by``.
    // Any row carrying an id: ``<tr>`` in the task table, ``<a>`` in a
    // grid list like the Epics tab. Same comparators either way.
    const rows = Array.from(tbody.querySelectorAll("[data-task-id]"));
    rows.sort((a, b) => {
      for (const { key, dir } of clauses) {
        const c = compareRows(a, b, key, dir);
        if (c !== 0) return c;
      }
      return 0;
    });
    const frag = document.createDocumentFragment();
    rows.forEach((r) => frag.appendChild(r));
    tbody.appendChild(frag);
  }

  function parseClauses(str) {
    // ``"status,-priority,-updated"`` → list of ``{key, dir}``.
    return (str || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean)
      .map((token) => {
        const dir = token.startsWith("-") ? "desc" : "asc";
        return { key: token.replace(/^-/, ""), dir };
      });
  }

  function parseOrder(orderParam) {
    const raw = (orderParam || "").trim();
    if (!raw) return { key: "", dir: "asc" };
    const dir = raw.startsWith("-") ? "desc" : "asc";
    const key = raw.replace(/^-/, "");
    return { key, dir };
  }

  function nextSortState(currentKey, currentDir, clickedKey) {
    // Three-state cycle on the same column: none → asc → desc → none.
    // Clicking a different column resets to asc on the new column.
    // ``key === ""`` represents the "none" / default state.
    if (clickedKey !== currentKey) return { key: clickedKey, dir: "asc" };
    if (currentDir === "asc") return { key: clickedKey, dir: "desc" };
    return { key: "", dir: "asc" }; // cleared
  }

  function buildUrl(currentSearch, nextKey, nextDir) {
    const params = new URLSearchParams(currentSearch);
    if (nextKey) {
      params.set("order", nextDir === "desc" ? "-" + nextKey : nextKey);
    } else {
      params.delete("order");
    }
    const qs = params.toString();
    return window.location.pathname + (qs ? "?" + qs : "");
  }

  function refreshSortIndicators(table, activeKey, activeDir) {
    // Update the trailing arrow span in each header link. Server-side
    // ``sort_indicator`` filter rendered it on cold load; from there
    // we own it.
    table.querySelectorAll("a[data-sort-key]").forEach((a) => {
      const span = a.querySelector("span.text-brand-400");
      if (!span) return;
      const linkKey = a.getAttribute("data-sort-key");
      if (linkKey === activeKey) {
        span.textContent = activeDir === "desc" ? "↓" : "↑";
      } else {
        span.textContent = "";
      }
    });
  }

  document.addEventListener("click", function onSortLinkClick(evt) {
    // Modified clicks should still open in a new tab as usual.
    if (evt.metaKey || evt.ctrlKey || evt.shiftKey || evt.altKey) return;
    if (evt.button !== 0) return;
    const a = evt.target.closest("a[data-sort-key]");
    if (!a) return;
    // ``[data-sort-root]`` is the same contract without the task table:
    // a list that sorts but has no <table> (and must not inherit the
    // task root's SSE refetch) marks its rows container instead.
    const root = a.closest("[data-task-list-root], [data-sort-root]");
    if (!root) return;
    const table = root.querySelector("table");
    // The rows container may BE the root (a grid list holds its rows
    // directly), so match self before descendants.
    const tbody =
      (table && table.querySelector("tbody")) ||
      (root.matches("[data-sort-rows]") ? root : root.querySelector("[data-sort-rows]"));
    if (!tbody) return;
    const clickedKey = a.getAttribute("data-sort-key");
    if (!clickedKey) return;
    evt.preventDefault();
    // The next state is derived from the **current URL**, not from the
    // server-rendered ``href`` — the href is set once at render time
    // and goes stale after the first click. Reading the live URL each
    // time keeps the three-state cycle (none → asc → desc → none)
    // working across repeated clicks on the same column.
    const current = parseOrder(new URL(window.location.href).searchParams.get("order"));
    const next = nextSortState(current.key, current.dir, clickedKey);
    const nextUrl = buildUrl(window.location.search, next.key, next.dir);
    if (next.key) {
      applyClientSort(tbody, [{ key: next.key, dir: next.dir }]);
      refreshSortIndicators(table || root, next.key, next.dir);
    } else {
      // Cleared sort — re-apply the page's default ordering entirely
      // client-side. The server exposes it via
      // ``data-default-order`` on ``#task-table-root`` so we don't
      // have to round-trip just to undo a sort.
      const tableRoot = root.querySelector("#task-table-root") || root;
      const defaultClauses = parseClauses(tableRoot && tableRoot.getAttribute("data-default-order"));
      if (defaultClauses.length) {
        applyClientSort(tbody, defaultClauses);
      }
      refreshSortIndicators(table || root, "", "asc");
    }
    // Row order changed under the virtualiser — the window indexes
    // positions, not identities, so it has to re-slice from scratch
    // (and re-seat the spacers ``applyClientSort`` just shuffled past).
    refreshTableVirtualisation({ structural: true });
    if (window.history && window.history.pushState) {
      window.history.pushState({}, "", nextUrl);
    }
  });

  // ---- Table row virtualisation ------------------------------------------
  //
  // Hovering the task table went quadratic with row count: 381 rows
  // produced 15 long tasks of 50-150 ms against real mouse events, 30
  // rows produced none. Neither Alpine nor the CSS transitions were
  // involved (both were disabled to check) — the cost is the size of
  // the render tree the hover invalidation walks.
  //
  // We can't detach the rows: client-side sort, the filter pass and the
  // selection store all read the FULL row set, and that's what makes
  // them instant. So the rows stay in the DOM and only leave layout,
  // via ``display: none`` (``tr[data-vrow-hidden]`` in main.css), with
  // two spacer rows standing in for their height so the scrollbar and
  // ``scrollTop`` keep meaning what they meant.
  //
  // ``content-visibility: auto`` would be the one-liner version of this
  // and does NOT work — containment doesn't apply to ``<tr>``, so the
  // property is ignored on table rows.
  //
  // Two properties keep SCROLLING smooth, both learned from Safari
  // (Firefox never showed either): the overscan is a full viewport of
  // rows, because Safari runs momentum scrolling on the compositor and
  // delivers ``scroll`` to the main thread well behind the pixels; and
  // the window is block-quantised, because every window move relayouts
  // the whole table (the spacers change height) and a per-row window
  // meant doing that on nearly every frame.
  //
  // The window maths is mirrored from static_src/js/lib/virtual.js
  // (tests in its ``__tests__``) — change one, change the other.
  const VIRTUAL_MIN_ROWS = 60;
  const VIRTUAL_OVERSCAN = 12;
  const VIRTUAL_BLOCK = 8;

  function overscanFor(viewportHeight, rowHeight) {
    if (!Number.isFinite(viewportHeight) || !Number.isFinite(rowHeight) || rowHeight <= 0) {
      return VIRTUAL_OVERSCAN;
    }
    return Math.max(VIRTUAL_OVERSCAN, Math.ceil(viewportHeight / rowHeight));
  }

  function computeWindow({
    total,
    rowHeight,
    scrollTop,
    viewportHeight,
    overscan,
    block = VIRTUAL_BLOCK,
    minRows = VIRTUAL_MIN_ROWS,
  }) {
    const off = { active: false, start: 0, end: total > 0 ? total : 0, padTop: 0, padBottom: 0 };
    if (!Number.isFinite(total) || total < minRows) return off;
    if (!Number.isFinite(rowHeight) || rowHeight <= 0) return off;
    if (!Number.isFinite(viewportHeight) || viewportHeight <= 0) return off;
    const pad = Number.isFinite(overscan) ? overscan : overscanFor(viewportHeight, rowHeight);
    const step = Number.isFinite(block) && block >= 1 ? Math.floor(block) : 1;
    const top = Number.isFinite(scrollTop) && scrollTop > 0 ? scrollTop : 0;
    const first = Math.floor(top / rowHeight);
    const span = Math.ceil(viewportHeight / rowHeight) + 1;
    const anchor = Math.floor(first / step) * step;
    const start = Math.min(total, Math.max(0, anchor - pad));
    const end = Math.min(total, Math.max(start, anchor + step + span + pad));
    return { active: true, start, end, padTop: start * rowHeight, padBottom: (total - end) * rowHeight };
  }

  function sameWindow(a, b) {
    if (!a || !b) return false;
    return (
      a.active === b.active && a.start === b.start && a.end === b.end && a.padTop === b.padTop && a.padBottom === b.padBottom
    );
  }

  const __actaVWindows = new WeakMap();

  // Rows are uniform: ``table-fixed`` plus ``truncate`` on every cell
  // means no row can grow taller than its neighbours. One measurement
  // therefore drives the whole window. Structural passes re-measure so
  // a zoom or font-size change lands without explicit invalidation;
  // scroll passes reuse the cache and never touch layout.
  //
  // Measured as a top-to-top delta over a run of rendered rows, not as
  // one row's own height. ``offsetHeight`` rounds to whole pixels, and
  // a real row is 38.5px at dpr 2 — the 0.5px error compounds into a
  // ~120px scrollbar drift over 270 rows. The table's first row is
  // dropped from the sample when it's in the run: ``divide-y`` gives it
  // no border, so it is a pixel shorter than every other row.
  function virtualRowHeight(tbody, rows, remeasure) {
    const cached = parseFloat(tbody.dataset.vrowHeight || "");
    const haveCache = Number.isFinite(cached) && cached > 0;
    if (!remeasure && haveCache) return cached;
    // Rows hidden by the window are display:none, so the ones left are
    // a contiguous run and their tops are directly comparable. (Rows
    // hidden by a filter never entered ``rows`` in the first place.)
    const laid = [];
    for (let i = 0; i < rows.length && laid.length < 12; i += 1) {
      if (!rows[i].hasAttribute("data-vrow-hidden")) laid.push(rows[i]);
    }
    if (laid.length >= 3 && laid[0] === rows[0]) laid.shift();
    let measured = 0;
    if (laid.length >= 2) {
      const span = laid[laid.length - 1].getBoundingClientRect().top - laid[0].getBoundingClientRect().top;
      measured = span / (laid.length - 1);
    } else if (laid.length === 1) {
      measured = laid[0].getBoundingClientRect().height;
    }
    if (measured > 0) {
      tbody.dataset.vrowHeight = String(measured);
      return measured;
    }
    return haveCache ? cached : 0;
  }

  // Spacers carry ``border-top-width: 0`` because the tbody's
  // ``divide-y`` would otherwise paint a hairline on them, and they're
  // dropped entirely at zero height so an unscrolled table renders
  // byte-identical to the unvirtualised one (a zero-height spacer as
  // first child would hand the first real row a border it never had).
  function virtualSpacer(tbody, where, colspan) {
    let tr = tbody.querySelector(`tr[data-vspacer="${where}"]`);
    if (!tr) {
      tr = document.createElement("tr");
      tr.setAttribute("data-vspacer", where);
      tr.setAttribute("aria-hidden", "true");
      tr.style.borderTopWidth = "0";
      const td = document.createElement("td");
      td.style.padding = "0";
      td.style.border = "0";
      tr.appendChild(td);
    }
    const td = tr.firstElementChild;
    if (td.colSpan !== colspan) td.colSpan = colspan;
    return tr;
  }

  function placeVirtualSpacer(tbody, where, colspan, height) {
    const existing = tbody.querySelector(`tr[data-vspacer="${where}"]`);
    if (height <= 0) {
      if (existing) existing.remove();
      return;
    }
    const tr = virtualSpacer(tbody, where, colspan);
    const px = height + "px";
    if (tr.style.height !== px) {
      tr.style.height = px;
      tr.firstElementChild.style.height = px;
    }
    // ``applyClientSort`` appends every ``tr[data-task-id]`` to the
    // tbody, which drifts the spacers out of position — re-seat them
    // whenever they aren't where they belong.
    if (where === "top") {
      if (tbody.firstElementChild !== tr) tbody.insertBefore(tr, tbody.firstElementChild);
    } else if (tbody.lastElementChild !== tr) {
      tbody.appendChild(tr);
    }
  }

  function virtualiseTable(tbody, opts) {
    const structural = !!(opts && opts.structural);
    const scroller = tbody.closest("[data-scroll-target]");
    if (!scroller) return;
    const all = tbody.querySelectorAll("tr[data-task-id]");
    if (!all.length) return;
    // Filter-hidden rows sit outside the window entirely — it indexes
    // the rows the user can actually reach by scrolling. Clear our
    // marker off them while we're here: the next filter pass restores
    // their ``display``, and a stale ``!important`` rule would override
    // it until the following recompute.
    const rows = [];
    for (let i = 0; i < all.length; i += 1) {
      if (all[i].hasAttribute("hidden")) all[i].removeAttribute("data-vrow-hidden");
      else rows.push(all[i]);
    }
    const win = computeWindow({
      total: rows.length,
      rowHeight: virtualRowHeight(tbody, rows, structural),
      scrollTop: scroller.scrollTop,
      viewportHeight: scroller.clientHeight,
    });
    // Scroll fires far more often than the window moves; a sub-row
    // scroll must not cost a DOM pass. Structural callers bypass the
    // cache because the row set itself changed underneath it.
    if (!structural && sameWindow(__actaVWindows.get(tbody), win)) return;
    __actaVWindows.set(tbody, win);

    for (let i = 0; i < rows.length; i += 1) {
      const shouldHide = win.active && (i < win.start || i >= win.end);
      if (shouldHide === rows[i].hasAttribute("data-vrow-hidden")) continue;
      if (shouldHide) rows[i].setAttribute("data-vrow-hidden", "");
      else rows[i].removeAttribute("data-vrow-hidden");
    }

    if (win.active) {
      const head = tbody.parentElement && tbody.parentElement.querySelector("thead tr");
      const colspan = head ? head.children.length : 1;
      placeVirtualSpacer(tbody, "top", colspan, win.padTop);
      placeVirtualSpacer(tbody, "bottom", colspan, win.padBottom);
      // Scroll anchoring picks an element near the top edge and keeps it
      // put; ours vanishes from layout every window step, which reads as
      // scroll drift. Total height is spacer-preserved, so we don't need
      // the browser's help here.
      scroller.style.overflowAnchor = "none";
    } else {
      tbody.querySelectorAll("tr[data-vspacer]").forEach((tr) => tr.remove());
      scroller.style.overflowAnchor = "";
    }
  }

  function refreshTableVirtualisation(opts) {
    document.querySelectorAll("tbody#task-table-body").forEach((tbody) => virtualiseTable(tbody, opts));
  }

  let __actaVFrame = 0;
  function scheduleVirtualise() {
    if (__actaVFrame) return;
    __actaVFrame = requestAnimationFrame(() => {
      __actaVFrame = 0;
      refreshTableVirtualisation();
    });
  }

  function bindTableVirtualisation() {
    document.querySelectorAll("tbody#task-table-body").forEach((tbody) => {
      const scroller = tbody.closest("[data-scroll-target]");
      if (!scroller || scroller.dataset.vscrollBound === "true") return;
      scroller.dataset.vscrollBound = "true";
      scroller.addEventListener("scroll", scheduleVirtualise, { passive: true });
      // A view-tab switch reveals the panel by flipping ``x-show``, which
      // fires no event — but the scroll container goes from 0 to full
      // height, and ResizeObserver sees that. Same hook covers window
      // resize and the sidebar collapse. It also fires once on observe,
      // which is the initial pass. Parked on the element so it lives
      // exactly as long as the scroller does.
      if (window.ResizeObserver) {
        const ro = new ResizeObserver(() => refreshTableVirtualisation({ structural: true }));
        ro.observe(scroller);
        scroller.__actaVirtualObserver = ro;
      }
    });
    refreshTableVirtualisation({ structural: true });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindTableVirtualisation);
  } else {
    bindTableVirtualisation();
  }
  document.body.addEventListener("htmx:afterSettle", bindTableVirtualisation);

  // Global ``c`` hotkey — opens the Create Task modal. Lives in JS so
  // it survives HTMX swaps without re-binding, and reliably ignores
  // keys typed into inputs / textareas / contenteditable surfaces.
  // Reads the endpoint URL from a ``data-create-task-url`` attribute
  // on the root app shell so the Django {% url %} reverse is rendered
  // exactly once on the page and the JS stays template-agnostic.
  function isTypingTarget(el) {
    if (!el) return false;
    if (el.isContentEditable) return true;
    const tag = el.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
  }
  // Open the Create Task modal, pre-selecting the project the user is
  // currently inside. The slug is derived from the URL
  // (``/projects/<slug>/…`` — covers the project detail page and a full
  // task page) so there's one source of truth; the create-task GET view
  // reads ``?project=<slug>`` and marks that option ``selected`` (still
  // changeable). Pages with no project context (All Tasks, My Work,
  // Inbox, the projects list) open the picker with no prefill.
  function openCreateTaskModal() {
    const root = document.getElementById("modal-root");
    if (!root || root.innerHTML.trim() !== "") return; // a modal is already open
    const shell = document.querySelector("[data-create-task-url]");
    if (!shell || !window.htmx) return;
    let url = shell.dataset.createTaskUrl;
    const add = (key, value) => {
      url += (url.includes("?") ? "&" : "?") + key + "=" + encodeURIComponent(value);
    };
    // ``/projects/<slug>/…`` with or without the workspace segment in
    // front of it — both shapes reach the same pages.
    const m = window.location.pathname.match(/^(?:\/[^/]+)?\/projects\/([^/]+)\//);
    if (m) add("project", m[1]);
    // Inside an epic, a new task belongs to that epic: the page carries
    // its slug on the marker the recents tracker already ships.
    const epic = document.querySelector("[data-acta-epic]");
    if (epic && epic.dataset.actaEpic) add("epic", epic.dataset.actaEpic);
    // Object form is the documented htmx 2.x signature for target+swap;
    // bare-string target works in practice but the explicit form is
    // less surprising when you read the code later.
    window.htmx.ajax("GET", url, { target: "#modal-root", swap: "innerHTML" });
  }
  document.addEventListener("keydown", function onCreateTaskHotkey(evt) {
    if (evt.key !== "c" && evt.key !== "C") return;
    if (evt.metaKey || evt.ctrlKey || evt.altKey) return;
    if (isTypingTarget(evt.target)) return;
    evt.preventDefault();
    openCreateTaskModal();
  });

  // Global command palette toggle. Works from anywhere — including
  // inputs / contenteditable — because Cmd/Ctrl+K isn't an editor
  // shortcut in any of our surfaces (TipTap doesn't bind it). Browsers
  // map ⌘+K / Ctrl+K to the URL bar in Chromium/Safari, but only when
  // the page hasn't preventDefault'd — we do, so the palette wins.
  document.addEventListener("keydown", function onPaletteHotkey(evt) {
    const isMod = evt.metaKey || evt.ctrlKey;
    if (!isMod) return;
    if (evt.key !== "k" && evt.key !== "K") return;
    evt.preventDefault();
    window.dispatchEvent(new CustomEvent("acta:palette-toggle"));
  });

  // Recents tracking: the task-detail template ships a hidden
  // ``[data-acta-track-recent]`` marker with slug / title / project /
  // url so we don't have to parse ``document.title`` or guess. Every
  // initial load and every htmx swap into ``#app-content`` re-runs the
  // scan — if the marker is present, push to localStorage via the
  // palette's exported recorder.
  function scanRecentMarker() {
    const node = document.querySelector("[data-acta-track-recent]");
    if (!node) return;
    if (!window.acta || typeof window.acta.recordRecentTask !== "function") return;
    window.acta.recordRecentTask({
      slug: node.dataset.taskSlug || "",
      title: node.dataset.taskTitle || "",
      project: node.dataset.taskProject || "",
      url: node.dataset.taskUrl || window.location.pathname,
    });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", scanRecentMarker);
  } else {
    scanRecentMarker();
  }
  // Any swap might bring a fresh task-detail body into view. Re-scanning
  // unconditionally is cheap: the marker only exists on task-detail
  // pages, and ``recordRecentTask`` dedupes by slug — so a fragment
  // swap (status pill, comment list) just promotes the already-top
  // entry. We can't filter by ``evt.detail.target ⊂ #app-content``
  // because ``outerHTML`` swaps replace the element, leaving the
  // pre-swap target detached and the new ``#app-content`` a different
  // object — the containment check then always fails.
  document.addEventListener("htmx:afterSettle", scanRecentMarker);
  // Topbar global ``+`` button (declarative hx-get would skip the
  // project prefill, so it routes through the opener instead).
  document.addEventListener("click", function onCreateTaskClick(evt) {
    const trigger = evt.target.closest && evt.target.closest("[data-create-task-trigger]");
    if (!trigger) return;
    evt.preventDefault();
    openCreateTaskModal();
  });

  // ── Create task from selected text ────────────────────────────────
  // Open the create modal prefilled with ``text`` as the title. On a
  // task detail page (``/projects/<slug>/<n>/``) the new task auto-links
  // (related) to the current task via ``link_related`` — the server
  // wires the link. Shared by the rendered-selection bubble below and
  // the description editor's "Create task" toolbar button.
  function createTaskFromText(text) {
    const title = (text || "").replace(/\s+/g, " ").trim().slice(0, 200);
    if (!title) return;
    const root = document.getElementById("modal-root");
    const shell = document.querySelector("[data-create-task-url]");
    if (!root || root.innerHTML.trim() !== "" || !shell || !window.htmx) return;
    const params = { title };
    const m = window.location.pathname.match(/^\/projects\/([^/]+)\/(\d+)\//);
    if (m) {
      params.project = m[1];
      params.link_related = `${m[1]}-${m[2]}`;
    }
    const qs = new URLSearchParams(params).toString();
    window.htmx.ajax("GET", shell.dataset.createTaskUrl + "?" + qs, { target: "#modal-root", swap: "innerHTML" });
  }
  window.acta.createTaskFromText = createTaskFromText;

  // Floating "Create task" affordance on a text selection inside any
  // ``[data-create-from-selection]`` region (rendered comment bodies).
  (function initSelectionCreateBubble() {
    let bubble = null;
    const shell = document.querySelector("[data-create-task-url]");
    const label = (shell && shell.dataset.createTaskLabel) || "Create task";
    function hide() {
      if (bubble) bubble.style.display = "none";
    }
    function getBubble() {
      if (bubble) return bubble;
      bubble = document.createElement("button");
      bubble.type = "button";
      bubble.id = "acta-selection-create";
      bubble.textContent = label;
      bubble.className =
        "fixed z-30 items-center gap-1 px-2 py-1 rounded-md bg-card border border-border shadow-lg text-xs text-foreground hover:bg-muted";
      bubble.style.display = "none";
      // Keep the selection alive: a plain click would collapse it first.
      bubble.addEventListener("mousedown", (e) => e.preventDefault());
      bubble.addEventListener("click", () => {
        const sel = window.getSelection();
        const text = sel ? sel.toString() : "";
        hide();
        if (sel) sel.removeAllRanges();
        createTaskFromText(text);
      });
      document.body.appendChild(bubble);
      return bubble;
    }
    function maybeShow() {
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed || !sel.toString().trim()) return hide();
      const node = sel.anchorNode;
      const el = node && (node.nodeType === 1 ? node : node.parentElement);
      if (!el || !el.closest("[data-create-from-selection]")) return hide();
      const rect = sel.getRangeAt(0).getBoundingClientRect();
      const b = getBubble();
      b.style.display = "inline-flex";
      let top = rect.top - b.offsetHeight - 6;
      if (top < 4) top = rect.bottom + 6;
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - b.offsetWidth - 8));
      b.style.top = `${top}px`;
      b.style.left = `${left}px`;
    }
    document.addEventListener("mouseup", () => window.setTimeout(maybeShow, 0));
    document.addEventListener("selectionchange", () => {
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed) hide();
    });
    document.addEventListener("scroll", hide, true);
  })();

  // Lucide icons used to be ``<i data-lucide="...">`` placeholders
  // hydrated client-side by ``lucide.min.js`` on load + every HTMX
  // swap. Server now renders inline SVG via the ``{% lucide %}``
  // template tag (apps/web/templatetags/lucide.py), so no JS pass is
  // needed — icons land with the first paint and survive DOM swaps
  // without the empty-frame flicker the JS replacement caused.
  // Kept ``renderIcons`` as a no-op shim so external call sites
  // (existing ``applyCardReplace``, etc.) don't have to be edited;
  // remove once those call sites are gone.
  function renderIcons() {}

  // Sticky-row stacking for filter lists (project / assignee). When
  // multiple selected rows pin to the same edge of a scroll container,
  // default z-index makes the *furthest scrolled past* row visible
  // (last on top), which feels wrong — the user expects the one
  // *closest to the viewport* to be on top. We bump z-index per row
  // based on whether its natural position is above / inside / below
  // the visible window:
  //   - naturally above viewport (sticking to top:0) → later DOM wins
  //   - naturally below viewport (sticking to bottom:0) → earlier DOM wins
  //   - currently in view → plain z, no override
  // Pure CSS can't express that; ~20 lines of JS does it cleanly.
  function updateStickyStack(container) {
    const viewTop = container.scrollTop;
    const viewBottom = viewTop + container.clientHeight;
    const rows = container.querySelectorAll("[data-sticky-row]");
    const total = rows.length;
    rows.forEach((el, idx) => {
      // Read the live checkbox state — avoids racing with Alpine's
      // ``:data-selected`` reactivity which can lag a microtask behind.
      const input = el.querySelector("input[type=checkbox]");
      const isSelected = !!(input && input.checked);
      if (!isSelected) {
        el.style.zIndex = "";
        return;
      }
      // Classify by which sticky edge the browser is actually pinning
      // the row at — covers partial overlaps (row half in view, half
      // below). Among rows stuck at the top edge the *last* one to
      // leave wins z (highest idx); among bottom-pinned the *last*
      // one to leave also wins (lowest idx, since the one closest to
      // the visible area is the most recent to scroll past).
      const natTop = el.offsetTop;
      const natBottom = natTop + el.offsetHeight;
      const pinnedTop = natTop < viewTop;
      const pinnedBottom = natBottom > viewBottom;
      let z;
      if (pinnedTop && !pinnedBottom) z = 10 + idx;
      else if (pinnedBottom && !pinnedTop) z = 10 + (total - idx);
      else z = 10;
      el.style.zIndex = String(z);
    });
  }
  window.acta.updateStickyStack = updateStickyStack;

  function initStickyStacks() {
    document.querySelectorAll("[data-sticky-stack]").forEach((container) => {
      if (container.dataset.stickyBound === "true") return;
      container.dataset.stickyBound = "true";
      updateStickyStack(container);
      container.addEventListener("scroll", () => updateStickyStack(container), {
        passive: true,
      });
    });
  }

  // Page-top assignee / project strip: counts off-screen chips on
  // each edge, sets ``data-overflow-left`` / ``data-overflow-right``
  // on the wrapper, and updates the ``+N`` text inside the counter
  // overlays. CSS handles the actual fade-in / fade-out via opacity
  // transitions tied to those attributes — keeps the overlays in the
  // DOM (and out of flex flow, via ``absolute`` positioning) so the
  // strip never shifts when off-screen counts change.
  function updateStripCounters(strip) {
    const scrollLeft = strip.scrollLeft;
    const viewRight = scrollLeft + strip.clientWidth;
    const chips = [...strip.querySelectorAll("[data-strip-chip]")];
    let leftCount = 0;
    let rightCount = 0;
    chips.forEach((chip) => {
      const natLeft = chip.offsetLeft;
      const natRight = natLeft + chip.offsetWidth;
      if (natRight <= scrollLeft) leftCount += 1;
      else if (natLeft >= viewRight) rightCount += 1;
    });
    const wrap = strip.parentElement;
    wrap.toggleAttribute("data-overflow-left", leftCount > 0);
    wrap.toggleAttribute("data-overflow-right", rightCount > 0);
    const leftCountEl = wrap.querySelector("[data-strip-left-counter] [data-count]");
    const rightCountEl = wrap.querySelector("[data-strip-right-counter] [data-count]");
    if (leftCountEl) leftCountEl.textContent = leftCount;
    if (rightCountEl) rightCountEl.textContent = rightCount;
  }
  window.acta.updateStripCounters = updateStripCounters;

  function initStrips() {
    document.querySelectorAll("[data-strip]").forEach((strip) => {
      if (strip.dataset.stripBound === "true") return;
      strip.dataset.stripBound = "true";
      updateStripCounters(strip);
      // Clamp scrollLeft to the actual content extent after every
      // scroll event. Belt-and-braces against browsers that allow
      // a strip to settle past ``scrollWidth - clientWidth`` (touchpad
      // inertia / elastic-overscroll on macOS); without this the strip
      // would park itself with visible empty space to the right of the
      // last chip, which read as a layout bug to the user.
      // Hard scroll limit via wheel intercept. ``scrollWidth`` on this
      // strip overshoots the actual content extent by ~280px (browser
      // quirk on ``flex`` + ``scrollbar-width: none``), so the
      // browser's native scroll allows parking past the last chip
      // into empty space. Earlier debounced snap-back caused either a
      // jerk (during scroll) or a delayed animation (after release)
      // — both irritating. The wheel handler computes the real chip
      // max and clamps deltaX *before* the browser applies it, so the
      // strip simply never scrolls past the last chip in the first
      // place. ``preventDefault`` is needed for the clamp to win over
      // native scroll, hence ``passive: false``.
      const chipMax = () => {
        const chips = strip.querySelectorAll("[data-strip-chip]");
        const lastChip = chips[chips.length - 1];
        if (!lastChip) return Infinity;
        return Math.max(0, lastChip.offsetLeft + lastChip.offsetWidth - strip.clientWidth);
      };
      strip.addEventListener(
        "wheel",
        (e) => {
          // Treat trackpad horizontal swipe (deltaX) and shift+wheel
          // (deltaY with shift) as horizontal intent. Plain vertical
          // wheel falls through so the page can scroll.
          const dx = e.deltaX !== 0 ? e.deltaX : e.shiftKey ? e.deltaY : 0;
          if (dx === 0) return;
          const max = chipMax();
          const next = Math.max(0, Math.min(max, strip.scrollLeft + dx));
          if (next === strip.scrollLeft) {
            // Already at edge in the intended direction — let the
            // browser do nothing too (preventDefault stops page scroll
            // from also reacting to the gesture).
            e.preventDefault();
            return;
          }
          e.preventDefault();
          strip.scrollLeft = next;
        },
        { passive: false },
      );
      strip.addEventListener("scroll", () => updateStripCounters(strip), {
        passive: true,
      });
    });
  }

  // Generic scroll-fade visibility: an element with ``data-scroll-target``
  // tells JS to watch its scroll position. Whenever there's more content
  // past either edge, the corresponding ``data-overflow-*`` attribute
  // pops onto the **parent** wrapper; CSS rules tie fade overlays to
  // those attributes (so they fade in only when there's actually more
  // to scroll to).
  function updateScrollFades(target) {
    const wrap = target.parentElement;
    if (!wrap) return;
    const maxX = target.scrollWidth - target.clientWidth;
    const maxY = target.scrollHeight - target.clientHeight;
    wrap.toggleAttribute("data-overflow-left", target.scrollLeft > 0);
    wrap.toggleAttribute("data-overflow-right", target.scrollLeft < maxX - 1);
    wrap.toggleAttribute("data-overflow-top", target.scrollTop > 0);
    wrap.toggleAttribute("data-overflow-bottom", target.scrollTop < maxY - 1);
  }
  window.acta.updateScrollFades = updateScrollFades;

  function initScrollFades() {
    document.querySelectorAll("[data-scroll-target]").forEach((target) => {
      if (target.dataset.scrollFadesBound === "true") return;
      target.dataset.scrollFadesBound = "true";
      updateScrollFades(target);
      target.addEventListener("scroll", () => updateScrollFades(target), {
        passive: true,
      });
    });
  }

  // Single delegated resize handler. Earlier ``initStrips`` and
  // ``initScrollFades`` each added a per-element listener on ``window``
  // closing over the element, so every HTMX swap that produced fresh
  // strips/targets piled new listeners on window (and the closures
  // kept the detached elements alive). One global listener that walks
  // the current bound elements keeps the per-swap cost flat and lets
  // detached elements GC normally.
  function recomputeOverflowOnResize() {
    document.querySelectorAll('[data-strip][data-strip-bound="true"]').forEach(updateStripCounters);
    document
      .querySelectorAll('[data-scroll-target][data-scroll-fades-bound="true"]')
      .forEach(updateScrollFades);
  }
  window.addEventListener("resize", recomputeOverflowOnResize, { passive: true });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      initStickyStacks();
      initStrips();
      initScrollFades();
    });
  } else {
    initStickyStacks();
    initStrips();
    initScrollFades();
  }
  document.body.addEventListener("htmx:afterSwap", () => {
    initStickyStacks();
    initStrips();
    initScrollFades();
  });

  // Workspace SSE — opens a single EventSource per page on the
  // ``[data-sse-channels]`` markers and dispatches typed events to
  // DOM updaters. Server pre-renders the affected ``_task_card.html``
  // and puts it in ``data.card_html``; the client just swaps the
  // existing card (or moves it to a different kanban column for
  // status changes). Actor exclusion is client-side via
  // ``data.actor_id`` vs ``data-current-user-id`` on the wrapper —
  // skip our own change since the originating HTTP response already
  // refreshed the UI.
  // Kanban-card selector. The card is a ``<div data-kanban-card>``
  // rendered by ``_task_card.html`` (a plain div, not an anchor, so
  // native drag doesn't race the browser's link-drag). ``data-kanban-
  // card`` deliberately excludes other ``data-task-id`` carriers — the
  // list-view ``<a data-task-id>`` rows, table ``<tr data-task-id>``,
  // and activity rows (which use ``data-activity-for-task``).
  const KANBAN_CARD = (id) => `[data-kanban-card][data-task-id="${id}"]`;

  function applyCardReplace(taskId, cardHtml) {
    if (!cardHtml) return;
    const existing = document.querySelector(KANBAN_CARD(taskId));
    if (!existing) return;
    const tmp = document.createElement("div");
    tmp.innerHTML = cardHtml.trim();
    const fresh = tmp.firstElementChild;
    if (!fresh) return;
    existing.replaceWith(fresh);
    // ``replaceWith`` swaps the DOM node — HTMX has not scanned the fresh
    // element's ``hx-get`` / ``hx-trigger`` attrs yet, so click-to-open-modal
    // is dead until something else processes the subtree. Without this the
    // card silently swallows clicks after any non-status mutation (priority,
    // assignee, due, labels, etc.) on the same-tab actor. Status changes go
    // through ``applyCardMove`` below — same fix.
    if (window.htmx) window.htmx.process(fresh);
    renderIcons();
  }
  // On a sliced board every status column exists once PER LANE, so the
  // destination is a pair — the status and the lane the card belongs to.
  // Asking only for the status returns the first lane's column, which is
  // how a task in no milestone landed at the top of some other
  // milestone's Done. A status change never moves a card between lanes,
  // so the lane it is already in is the lane it stays in.
  function kanbanDropColumn(taskId, newStatus, staleCard) {
    const sliced = document.querySelector("[data-kanban-lanes]");
    const pick = (key) =>
      document.querySelector(
        `[data-kanban-lane="${window.CSS && CSS.escape ? CSS.escape(key) : key}"] ` +
          `.kanban-column[data-status="${newStatus}"]`,
      );
    if (!sliced) return document.querySelector(`.kanban-column[data-status="${newStatus}"]`);
    const lane = staleCard && staleCard.closest("[data-kanban-lane]");
    if (lane) return pick(lane.dataset.kanbanLane);
    // No card on the board to read the lane off — a peer's event for work
    // this viewer has not got rendered. The milestone axis can still name
    // the lane from the card's own data; the epic axis cannot, and
    // guessing would reproduce the very bug this function exists to fix.
    const axis = sliced.dataset.laneAxis;
    if (axis !== "milestone") return null;
    const msId = staleCard && staleCard.dataset.milestoneId;
    return pick(msId ? `ms-${msId}` : "none");
  }

  function applyCardMove(taskId, newStatus, cardHtml) {
    if (!cardHtml) return;
    const column = kanbanDropColumn(taskId, newStatus, document.querySelector(KANBAN_CARD(taskId)));
    // Drop the stale card up front. When the new status has no column on
    // the board — ``cancelled`` is terminal and hidden from the kanban
    // (ADR 0004) — the card must simply LEAVE the board, so bail after the
    // removal instead of before it (the old bug stranded the card in its
    // previous column until a reload).
    document.querySelectorAll(KANBAN_CARD(taskId)).forEach((el) => el.remove());
    if (!column) return;
    const tmp = document.createElement("div");
    tmp.innerHTML = cardHtml.trim();
    const fresh = tmp.firstElementChild;
    if (!fresh) return;
    // Server sorts each column by ``-priority, -updated_at`` (see
    // ProjectDetailView.get_context_data) — a freshly moved card has the
    // newest ``updated_at`` so on reload it lands at the top of its
    // priority bucket. Insert just after the ``.empty-placeholder`` so
    // peers see the same order without a refresh.
    const placeholder = column.querySelector(".empty-placeholder");
    if (placeholder && placeholder.nextSibling) {
      column.insertBefore(fresh, placeholder.nextSibling);
    } else if (placeholder) {
      column.appendChild(fresh);
    } else {
      column.insertBefore(fresh, column.firstChild);
    }
    // Same as applyCardReplace: HTMX needs to scan the fresh element so
    // click-to-open-modal works on the moved card.
    if (window.htmx) window.htmx.process(fresh);
    renderIcons();
  }
  function applyCardRemove(taskId) {
    document.querySelectorAll(KANBAN_CARD(taskId)).forEach((el) => el.remove());
  }

  // ONE EventSource per tab. Every surface that wants live events stamps a
  // ``data-sse-channels`` marker holding comma-separated channel names —
  // the app shell contributes the active workspace plus the viewer's
  // private ``user-<id>`` feed, project / task detail add their own
  // workspace — and this opens a single stream for the union.
  //
  // It used to be two streams (board events and notifications), each with
  // its own EventSource. That spent two of the browser's ~6 connections
  // per host and, worse, pinned two database connections for the life of
  // the tab: a streaming request never finishes, so Django never returns
  // its connection (see the CONN_MAX_AGE note in settings/prod.py, and the
  // outage it caused). The channel list travels in the querystring but is
  // authorised per channel by ``WorkspaceChannelManager.can_read_channel``,
  // so asking for a channel you may not read is refused, not trusted.
  let actaSseSource = null;
  let actaSseUrl = "";
  let actaSseUnload = null;

  function actaSseChannels() {
    const channels = new Set();
    document.querySelectorAll("[data-sse-channels]").forEach((el) => {
      (el.getAttribute("data-sse-channels") || "")
        .split(",")
        .map((c) => c.trim())
        .filter(Boolean)
        .forEach((c) => channels.add(c));
    });
    // Sorted so the same set always produces the same URL — that equality
    // is what keeps a re-init from reopening an identical stream.
    return [...channels].sort();
  }

  function initActaSse() {
    const channels = actaSseChannels();
    if (!channels.length) return;
    const url = "/events/stream?" + channels.map((c) => "channel=" + encodeURIComponent(c)).join("&");
    if (actaSseSource && url === actaSseUrl) return;
    // Navigating into a different workspace changes the set. Replace the
    // stream rather than accumulating one per workspace visited — and take
    // its unload listeners with it, or every navigation leaves a pair
    // behind holding a dead EventSource.
    if (actaSseSource) {
      try {
        actaSseSource.close();
      } catch (_) {
        /* already closed */
      }
    }
    if (actaSseUnload) {
      window.removeEventListener("pagehide", actaSseUnload);
      window.removeEventListener("beforeunload", actaSseUnload);
      actaSseUnload = null;
    }
    const meEl = document.querySelector("[data-current-user-id]");
    const meId = (meEl && meEl.getAttribute("data-current-user-id")) || "";
    actaSseUrl = url;
    const source = new EventSource(url);
    actaSseSource = source;
    // Close the stream cleanly on navigation/reload. Without this the
    // browser keeps the TCP connection half-open until the OS times it
    // out, which makes the next request to the same origin wait — most
    // visibly in dev where uvicorn's graceful reload pauses on every
    // open stream ("Waiting for connections to close.").
    const closeStream = () => {
      try {
        source.close();
      } catch (_) {
        /* already closed */
      }
    };
    actaSseUnload = closeStream;
    window.addEventListener("pagehide", closeStream);
    window.addEventListener("beforeunload", closeStream);
    bindWorkspaceHandlers(source, meId);
    bindUserHandlers(source);
  }

  function bindWorkspaceHandlers(source, meId) {
    // ``stream-reset`` is the server saying it cannot tell us what we
    // missed: our last seen id is older than the events it still holds,
    // so the size of the gap is unknowable. It is sent on reconnect,
    // never on a first connect — a client with no ``Last-Event-ID`` is
    // given the current position instead — so answering it by reloading
    // cannot loop.
    //
    // Nothing listened for it before, and that was the worst kind of
    // staleness: the tab went on believing it was in sync, the board
    // showed the state it had at the moment of the break, and there was
    // no symptom until somebody noticed the numbers were wrong. The
    // only honest answer is to stop trusting the DOM and fetch the page
    // again — the same fetch a navigation does, so the chrome, the
    // scroll container and the open sidebar survive it.
    //
    // Debounced, because a flapping connection resets several channels
    // in a row and each one would otherwise start its own fetch of the
    // same page. And then held down until the stream proves it is
    // delivering again: a connection that drops repeatedly reconnects
    // stale every time, and a second reset before a single real event
    // has arrived carries nothing the first one did not — answering it
    // would refetch the page on every retry.
    let streamResetTimer = null;
    let awaitingFirstEventAfterReset = false;
    source.addEventListener("stream-reset", () => {
      invalidatePageCache();
      if (awaitingFirstEventAfterReset) return;
      if (streamResetTimer) clearTimeout(streamResetTimer);
      streamResetTimer = setTimeout(() => {
        streamResetTimer = null;
        awaitingFirstEventAfterReset = true;
        restorePage(currentUrl(), ++navToken);
        // Plain English like every other toast in this file — there is
        // no i18n path into JS, and inventing one for a single string
        // would be the odd thing here.
        if (window.actaToast) {
          window.actaToast("Reconnected — this page was out of date and has been refreshed.", "info");
        }
      }, 250);
    });

    const handle = (eventName, fn) => {
      source.addEventListener(eventName, (e) => {
        // The stream is delivering again, so a future reset is news.
        awaitingFirstEventAfterReset = false;
        let data;
        try {
          data = JSON.parse(e.data);
        } catch (_) {
          return;
        }
        // Any event means data changed somewhere — drop the page cache so a
        // Back/Forward to another page refetches instead of restoring a stale
        // snapshot. Done before the self-event filter on purpose: our own
        // edits can affect pages we're not currently looking at.
        invalidatePageCache();
        // Drop self-events to avoid double-rendering (kanban drag,
        // inline edits etc.) — *except* when the event came in via MCP
        // (Claude Desktop, Cursor, curl): those write through a different
        // client process the local tab doesn't know about, so the local
        // tab must apply the SSE swap to stay in sync. The context menu
        // also opts a task in (``actaForceApplySelfEvents``) because it
        // posts with ``hx-swap="none"`` — the HTTP response doesn't touch
        // the row, so the SSE swap is the only thing that updates it.
        //
        // The opt-in entry stays in the set until its TTL expires (see
        // ``actaForceApplySelfEvent``) rather than being consumed on first
        // match: multiple ``handle(...)`` wrappers exist for the same
        // event type (one for board/row morph, one for task-detail panel
        // refresh), and consuming on the first wrapper would drop the
        // event for every subsequent listener — leaving open task-detail
        // panels stale on a same-tab inline edit.
        if (String(data.actor_id) === meId && !data.via_mcp) {
          const tid = Number(data.target_id);
          if (!(window.__actaForceApplySelf && window.__actaForceApplySelf.has(tid))) {
            return;
          }
        }
        fn(data);
      });
    };

    // ----- SSE peer-edit handling --------------------------------
    //
    // Every task-mutation event arrives with pre-rendered HTML for
    // each surface the task can appear on — see
    // ``broadcast_task_events`` in apps/tasks/events.py. The client
    // applies whatever HTML the payload carries; no extra HTTP
    // round-trips, no fragment endpoint dance.
    //
    // ``morph:outerHTML`` (idiomorph) patches the existing DOM node
    // in place instead of remove + reinsert — keeps focus, Alpine
    // state, and avoids the empty-frame flicker that a naive
    // outerHTML swap produces.
    //
    // List view groups by axis with section headers + counts; a
    // peer's edit can move a task between sections, and an in-place
    // row swap would leave it in the old section with stale section
    // count. So list is the one surface that still refetches its
    // whole panel (one HTMX request, debounced).
    let listPanelRefetchTimer = null;
    function refreshListPanel() {
      if (!window.htmx) return;
      if (listPanelRefetchTimer) clearTimeout(listPanelRefetchTimer);
      listPanelRefetchTimer = setTimeout(() => {
        document.querySelectorAll('[data-panel-slot="list"]').forEach((slot) => {
          const url = new URL(window.location.href);
          url.searchParams.set("panel", "list");
          window.htmx.ajax("GET", url.pathname + url.search, {
            target: slot,
            swap: "innerHTML",
          });
        });
        // My Work renders its list straight inside ``[data-task-list-root]``
        // with NO ``[data-panel-slot]`` wrapper, so the slot refetch above
        // misses it: a status change that moves a task into a section not yet
        // present in the list can't be placed by ``applyRowHtmlList`` and had
        // no fallback here — the row only appeared after a manual reload.
        // Refetch those slot-less roots too (All Tasks' root contains a slot,
        // so it's skipped — no double refetch).
        document.querySelectorAll("[data-task-list-root]").forEach((root) => {
          if (root.querySelector("[data-panel-slot]")) return;
          const url = new URL(window.location.href);
          window.htmx.ajax("GET", url.pathname + url.search, {
            target: root,
            swap: "innerHTML",
          });
        });
        listPanelRefetchTimer = null;
      }, 250);
    }

    // One bulk operation broadcasts one event per task, so a fifteen-task
    // change arrives as fifteen messages. The per-task DOM swaps are cheap
    // and targeted — a card for a card. The tail after each one is not:
    // recount every column, then walk every visible card again to rebuild
    // the substatus row. Fifteen events ran that fifteen times, and that
    // is what reads as the whole board churning rather than a few cards
    // changing. The answer is the same whether it runs once or fifteen
    // times, so it runs once, after the burst has landed. Debounced like
    // the two panel refetches above, for the same reason.
    // The events of one bulk operation carry the same ``bulk_id`` — the
    // server already knows they are one act, so the client stops
    // pretending they are fifteen. They are held until the burst stops
    // arriving and then applied in a single pass, which is one visible
    // change instead of fifteen in a row. Keyed by task, so a bulk that
    // touches a task twice paints the last state, not both.
    //
    // Events without a ``bulk_id`` are somebody editing one task, and
    // those still apply the moment they land: holding a single edit back
    // for a debounce would trade a flicker nobody sees for a lag
    // everybody does.
    const pendingBulkApplies = new Map();
    let bulkApplyTimer = null;
    function applyMaybeBatched(d, apply) {
      if (!d || !d.bulk_id) {
        apply(d);
        return;
      }
      pendingBulkApplies.set(`${d.bulk_id}:${d.target_id}`, () => apply(d));
      if (bulkApplyTimer) clearTimeout(bulkApplyTimer);
      bulkApplyTimer = setTimeout(() => {
        bulkApplyTimer = null;
        const batch = [...pendingBulkApplies.values()];
        pendingBulkApplies.clear();
        batch.forEach((run) => run());
      }, 40);
    }

    let boardSettleTimer = null;
    function settleBoard() {
      if (boardSettleTimer) clearTimeout(boardSettleTimer);
      boardSettleTimer = setTimeout(() => {
        boardSettleTimer = null;
        // A peer's card arrives rendered for the ACTOR and knows nothing
        // about the viewer's chips, and ``applyCardReplace`` /
        // ``applyCardMove`` swap in a FRESH node — so a card the filter had
        // hidden came back visible (a coworker's task popping into "In
        // progress" on a board filtered to ``assignee=me``, gone again on
        // reload). Re-run the pass before the recounts, forced: no server
        // response is on the way to sort it out. The table / list paths do
        // the same after their own swaps.
        if (window.actaApplyFilters) window.actaApplyFilters({ force: true });
        recountKanbanColumns();
        recomputeKanbanSubstatus();
      }, 60);
    }

    // Backlog panel has no in-place row-swap path — sections are
    // status-grouped (planned / ready) and the promote chip moves a row
    // out of the backlog entirely once it crosses into to-do. Refetch the
    // whole panel on every status change so the section + counter stay in
    // sync. Debounced like the list one so bursty SSE events coalesce.
    let backlogPanelRefetchTimer = null;
    function refreshBacklogPanel() {
      if (!window.htmx) return;
      if (backlogPanelRefetchTimer) clearTimeout(backlogPanelRefetchTimer);
      backlogPanelRefetchTimer = setTimeout(() => {
        document.querySelectorAll('[data-panel-slot="backlog"]').forEach((slot) => {
          if (!slot.children.length) return; // panel not opened yet
          const url = new URL(window.location.href);
          url.searchParams.set("panel", "backlog");
          window.htmx.ajax("GET", url.pathname + url.search, {
            target: slot,
            swap: "innerHTML",
          });
        });
        backlogPanelRefetchTimer = null;
      }, 250);
    }

    function morphFromString(targetEl, html) {
      if (!targetEl || !html) return;
      const tpl = document.createElement("template");
      tpl.innerHTML = html.trim();
      const fresh = tpl.content.firstElementChild;
      if (!fresh) return;
      if (window.Idiomorph) {
        window.Idiomorph.morph(targetEl, fresh, { morphStyle: "outerHTML" });
      } else {
        targetEl.replaceWith(fresh);
      }
    }

    function applyRowHtmlTable(taskId, html) {
      if (!html) return;
      document.querySelectorAll(`tr[data-task-id="${taskId}"]`).forEach((tr) => {
        morphFromString(tr, reconcileTableRowCols(tr, html));
      });
      // idiomorph rewrites the row's ``data-*`` (status / priority / …), so
      // re-run the client filter pass: a row morphing into a now-hidden
      // state (cancelled, or a chip that no longer matches) must drop out
      // without waiting for a reload. The list path does the same after its
      // swap; Table-only pages have no list axis to trigger it otherwise.
      if (window.actaApplyFilters) queueMicrotask(() => window.actaApplyFilters({ force: true }));
    }

    // The SSE broadcast pre-renders the table row with the MAXIMAL column
    // set (``show_project`` + ``show_labels`` both on — see
    // ``broadcast_task_events``), because one payload fans out to every
    // page at once. But a project-detail table hides the Project column
    // (you're already inside one project), so morphing the broadcast row
    // straight in would inject an extra ``<td>`` the colgroup has no
    // ``<col>`` for — table-fixed then spawns a phantom column and the
    // last one balloons. Strip any optional ``data-col`` cell the
    // destination row doesn't itself render before morphing.
    function reconcileTableRowCols(targetTr, html) {
      if (html.indexOf("data-col=") === -1) return html;
      try {
        const present = new Set(
          Array.from(targetTr.querySelectorAll("td[data-col]")).map((td) => td.dataset.col),
        );
        // If the destination already carries every optional column the
        // payload could have, there's nothing to strip — skip the parse.
        if (present.has("project") && present.has("labels") && present.has("epic")) return html;
        // Parse the row inside a real <table> so the <tr>/<td> survive
        // (a detached <tbody>/<template> context is unreliable for bare
        // table rows across engines).
        const tbl = document.createElement("table");
        tbl.innerHTML = "<tbody>" + html.trim() + "</tbody>";
        const incoming = tbl.querySelector("tr");
        if (!incoming) return html;
        let stripped = false;
        incoming.querySelectorAll("td[data-col]").forEach((td) => {
          if (!present.has(td.dataset.col)) {
            td.remove();
            stripped = true;
          }
        });
        return stripped ? incoming.outerHTML : html;
      } catch (_) {
        // A reconcile failure must never abort the morph — fall back to
        // the raw payload (worst case the column-shift cosmetic returns).
        return html;
      }
    }

    // List-view in-place row swap. Replaces the old "any mutation = full
    // panel refetch" behaviour for the three common events (update,
    // status, delete). The 5-axis list panel is the heaviest server-
    // render surface on All Tasks, so dodging the refetch turns a ~2 s
    // promote-chip click + every peer's mutation into an instant swap.
    //
    // For each rendered axis wrapper (lazy placeholders skipped — they
    // load fresh on view-switch anyway), the task's ``<li>`` is located
    // by ``a[data-task-id]``, the target section is read from the
    // payload's ``section_keys_list[axis]`` map, and the row is either
    // morphed in place (same section), removed + prepended into the
    // target (cross-section move), or freshly prepended (was hidden by
    // a filter and is now matching again).
    //
    // Returns ``true`` if every rendered axis was handled cleanly.
    // Returns ``false`` when an axis has no DOM section matching the
    // payload's key (e.g. a task moving into an assignee bucket whose
    // section the page hadn't materialised yet) — caller falls back to
    // ``refreshListPanel`` which re-renders the panel including any
    // brand-new sections.
    function applyRowHtmlList(taskId, rowHtml, sectionKeys) {
      if (!rowHtml || !sectionKeys) return false;
      const axisRoots = document.querySelectorAll(
        "[data-list-axis]:not([data-axis-pending])",
      );
      if (!axisRoots.length) return true; // list view not rendered on this page
      const touchedSections = new Set();
      for (const axisRoot of axisRoots) {
        const axisKey = axisRoot.dataset.listAxis;
        const targetKey = sectionKeys[axisKey];
        if (targetKey === undefined) return false;
        const targetSection = axisRoot.querySelector(
          `[data-list-section][data-section-key="${CSS.escape(targetKey)}"]`,
        );
        const existingAnchor = axisRoot.querySelector(`a[data-task-id="${taskId}"]`);
        const existingLi = existingAnchor ? existingAnchor.closest("li") : null;
        if (!targetSection) {
          // Task should land in a section we haven't rendered yet (axes
          // like assignee / project / cycle build sections on demand).
          // Bail to a full refetch so the section appears.
          return false;
        }
        const targetUl = targetSection.querySelector("ul");
        if (!targetUl) return false;
        if (existingLi && existingLi.parentElement === targetUl) {
          // Same section — in-place content swap via idiomorph keeps
          // Alpine bindings and avoids a flicker.
          morphFromString(existingAnchor, rowHtml);
          touchedSections.add(targetSection);
        } else {
          if (existingLi) {
            const oldSection = existingLi.closest("[data-list-section]");
            existingLi.remove();
            if (oldSection) touchedSections.add(oldSection);
          }
          const li = document.createElement("li");
          li.innerHTML = rowHtml;
          targetUl.prepend(li);
          if (window.htmx) window.htmx.process(li);
          touchedSections.add(targetSection);
        }
      }
      // Recompute per-section counts + hide drained sections — same
      // logic as the filter-apply pass at line ~704.
      for (const section of touchedSections) {
        const ul = section.querySelector("ul");
        const visible = ul ? ul.querySelectorAll("li").length : 0;
        const counter = section.querySelector("[data-list-count]");
        if (counter) counter.textContent = String(visible);
        section.classList.toggle("hidden", visible === 0);
      }
      // Re-run the client-side filter pass: idiomorph rewrites the row's
      // ``data-*`` attrs and Alpine state, so any filter chip that was
      // hiding this row now needs to re-evaluate against the fresh attrs.
      // Without this, edits that should keep the row visible left it
      // marked ``hidden`` from the previous chip state and the row
      // silently disappeared from the list.
      if (window.actaApplyFilters) {
        queueMicrotask(() => window.actaApplyFilters({ force: true }));
      }
      return true;
    }

    // Remove the row for ``taskId`` from every rendered list axis. Used
    // by ``task.deleted`` so peer-deletes leave list view in sync
    // without a panel refetch. Lazy axis placeholders are skipped (they
    // re-fetch on switch). Drained sections hide themselves.
    function applyRowRemoveList(taskId) {
      const axisRoots = document.querySelectorAll(
        "[data-list-axis]:not([data-axis-pending])",
      );
      if (!axisRoots.length) return;
      const touchedSections = new Set();
      for (const axisRoot of axisRoots) {
        axisRoot.querySelectorAll(`a[data-task-id="${taskId}"]`).forEach((a) => {
          const li = a.closest("li");
          if (!li) return;
          const section = li.closest("[data-list-section]");
          li.remove();
          if (section) touchedSections.add(section);
        });
      }
      for (const section of touchedSections) {
        const ul = section.querySelector("ul");
        const visible = ul ? ul.querySelectorAll("li").length : 0;
        const counter = section.querySelector("[data-list-count]");
        if (counter) counter.textContent = String(visible);
        section.classList.toggle("hidden", visible === 0);
      }
    }

    // Single dispatcher used by every per-task update event.
    function applyTaskUpdate(d) {
      if (d.card_html) {
        applyCardReplace(d.target_id, d.card_html);
      }
      if (d.row_html_table) {
        applyRowHtmlTable(d.target_id, d.row_html_table);
      }
      // List view: try in-place row swap; fall back to a full panel
      // refetch if a target section is missing (new assignee bucket etc.)
      // or the payload didn't carry the list surface.
      const ok = applyRowHtmlList(d.target_id, d.row_html_list, d.section_keys_list);
      if (!ok) refreshListPanel();
      // Backlog has no per-row swap path — refetch whenever a status
      // change might have moved a row in / out of planned-ready. Cheap
      // (one debounced HTMX call) and only fires when the panel is
      // actually open (refreshBacklogPanel skips empty slots).
      refreshBacklogPanel();
      // Kanban header substatus row (overdue / done-this-week / avatar
      // stack) reads visible cards' data-attrs, so it has to re-run after
      // the card replace pulls in fresh values. No-op when no kanban panel
      // is rendered.
      settleBoard();
    }

    handle("task.status_changed", (d) =>
      applyMaybeBatched(d, (d) => {
      // Status change is the one event that *moves* the kanban card
      // between columns — applyCardMove handles that; everything else
      // (table / list) goes through the in-place row helpers, falling
      // back to a panel refetch only when the list payload can't anchor.
      applyCardMove(d.target_id, d.to, d.card_html);
      if (d.row_html_table) applyRowHtmlTable(d.target_id, d.row_html_table);
      const ok = applyRowHtmlList(d.target_id, d.row_html_list, d.section_keys_list);
      if (!ok) refreshListPanel();
      // Backlog has no per-row swap path — a status change always shifts
      // backlog membership (planned → ready, ready → to-do), so refetch
      // the panel when it's open. ``refreshBacklogPanel`` no-ops on
      // pages without an active backlog slot.
      refreshBacklogPanel();
      // Both source and target kanban columns changed cardinality + maybe
      // avatar stack / overdue count. Recount + recompute walk every
      // column so one call covers both.
      settleBoard();
      }),
    );
    const batchedTaskUpdate = (d) => applyMaybeBatched(d, applyTaskUpdate);
    handle("task.assigned", batchedTaskUpdate);
    handle("task.priority_changed", batchedTaskUpdate);
    handle("task.due_changed", batchedTaskUpdate);
    handle("task.labels_changed", batchedTaskUpdate);
    handle("task.updated", batchedTaskUpdate);
    handle("task.archived", batchedTaskUpdate);
    handle("task.unarchived", batchedTaskUpdate);

    handle("task.project_changed", (d) => {
      // A move changes which project a task belongs to (and its slug).
      // Drop the now-stale card / table row immediately so a peer never
      // sees a foreign slug sitting in the old project's board, then let
      // the board panel refetch itself (``data-task-list-root`` listens
      // for ``acta:task-moved``). The refetch re-renders for whatever
      // scope this page is: the old project loses the task, the new one
      // gains it, and the cross-project All Tasks view shows the updated
      // project + slug. List view re-syncs via its own panel refetch.
      applyCardRemove(d.target_id);
      document.querySelectorAll(`tr[data-task-id="${d.target_id}"]`).forEach((el) => el.remove());
      document.body.dispatchEvent(new CustomEvent("acta:task-moved", { bubbles: true }));
      refreshListPanel();
    });

    // Link events bypass the self-filter on purpose: adding a link only
    // swapped the rail panel (#task-links), so the board card / table row
    // for this task — and the linked task — are still stale and need the
    // SSE refresh even when the acting user is the one looking at them.
    ["task.link_added", "task.link_removed"].forEach((name) => {
      source.addEventListener(name, (e) => {
        let d;
        try {
          d = JSON.parse(e.data);
        } catch (_) {
          return;
        }
        invalidatePageCache();
        applyTaskUpdate(d);
      });
    });
    handle("task.deleted", (d) => {
      applyCardRemove(d.target_id);
      document.querySelectorAll(`tr[data-task-id="${d.target_id}"]`).forEach((el) => el.remove());
      applyRowRemoveList(d.target_id);
      // Card gone → source column count drops, substatus row may need to
      // drop an avatar / overdue tick.
      settleBoard();
    });

    // Stuck-popover guard (UI-20). The table's hover labels popover
    // (``labelsPopover``) closes only on pointer moves, which the browser
    // does NOT fire reliably when rows shift under a stationary cursor (a
    // burst of SSE inserts from a peer / MCP bulk-create) or when the list
    // scrolls. Broadcast ``acta:dismiss-popovers`` on those moments — the
    // shared popover listens on ``window`` and closes.
    // rAF-throttled so a scroll storm collapses into one dispatch per frame.
    let _dismissScheduled = false;
    function dismissPopovers() {
      if (_dismissScheduled) return;
      _dismissScheduled = true;
      requestAnimationFrame(() => {
        _dismissScheduled = false;
        window.dispatchEvent(new CustomEvent("acta:dismiss-popovers"));
      });
    }
    // Capture phase: ``scroll`` doesn't bubble, so a window-level capture
    // listener is what catches scrolls inside the inner table/list scroller.
    window.addEventListener("scroll", dismissPopovers, true);

    // New task from another user — server's ``task.created`` broadcast
    // includes the pre-rendered kanban card in ``broadcast_extras``
    // (see ``log_event`` + ``_create_task_post``). If the peer is on
    // the kanban view, insert the card straight into the matching
    // ``#kanban-col-<status>`` column — same target the local create
    // flow's ``acta:card-insert`` hits — and run ``htmx.process`` so
    // click-to-open wires up. ``acta:task-created-remote`` then fires for
    // the column-count recount + sibling-panel invalidation (the ``-remote``
    // variant so it doesn't close the viewer's open create modal).
    //
    // Non-kanban peers (table / list / timeline) won't have a target
    // — they'll see the new task on next nav. Extending to table-row
    // / list-row inserts is a follow-up (needs view detection +
    // per-view HTML in the broadcast).
    handle("task.created", (data) => {
      if (!data) return;
      // Kanban — append the card to its status column.
      if (data.html_kanban && data.status) {
        const col = document.getElementById("kanban-col-" + data.status);
        if (col) {
          col.insertAdjacentHTML("beforeend", data.html_kanban);
          const card = col.lastElementChild;
          if (card && window.htmx) window.htmx.process(card);
        }
      }
      // Table — append the row, stripping any column this table doesn't show
      // (the broadcast row carries the full set). Reconcile against an
      // existing row so project-detail tables (no project column) line up.
      if (data.row_html_table) {
        const tbody = document.getElementById("task-table-body");
        if (tbody) {
          const ref = tbody.querySelector("tr[data-task-id]");
          const rowHtml = ref ? reconcileTableRowCols(ref, data.row_html_table) : data.row_html_table;
          tbody.insertAdjacentHTML("beforeend", rowHtml);
          const tr = tbody.lastElementChild;
          if (tr && window.htmx) window.htmx.process(tr);
        }
      }
      // List — drop the row into its matching axis section; fall back to a
      // panel refetch if that section isn't materialised yet.
      if (data.row_html_list && data.section_keys_list) {
        const ok = applyRowHtmlList(data.target_id, data.row_html_list, data.section_keys_list);
        if (ok === false) refreshListPanel();
      }
      // A peer's new card/row ignores the viewer's active filter — re-run the
      // client pass so anything not matching the chips (e.g. a different
      // assignee) hides instead of popping onto a filtered board, and the
      // column / section counts settle. Forced: nobody asked the server for
      // anything here, so the "a refetch will sort it out" shortcut would
      // leave the card on screen.
      if (window.actaApplyFilters) queueMicrotask(() => window.actaApplyFilters({ force: true }));
      // ``-remote`` (NOT ``acta:task-created``): a peer's create must recount
      // columns + invalidate sibling panels, but must NOT trip the create
      // modal's ``@acta:task-created.window`` close — otherwise a coworker
      // creating a task slams shut the modal the viewer is typing in.
      document.body.dispatchEvent(new CustomEvent("acta:task-created-remote", { bubbles: true }));
      // Rows just shifted under the cursor — close any hover popover that
      // the missing ``mouseleave`` would otherwise leave stuck open.
      dismissPopovers();
    });

    // Live refresh on the task detail page. Each section wrapper
    // carries a ``data-*-for-task`` attribute + ``hx-trigger="refresh"``
    // + ``hx-get`` so we just dispatch the ``refresh`` event on the
    // wrapper whose ``data-*-for-task`` matches the SSE event's task.
    //
    // ``querySelectorAll`` (not ``querySelector``) is intentional —
    // when a task is open in modal-mode, the *same* task can also be
    // visible in the underlying page (e.g. as a kanban card or table
    // row). Each occurrence has its own wrapper; refreshing all of
    // them is harmless and keeps every surface in sync.
    const refreshIf = (selector, attr, taskId) => {
      document.querySelectorAll(selector).forEach((el) => {
        if (String(el.dataset[attr]) !== String(taskId)) return;
        el.dispatchEvent(new CustomEvent("refresh"));
      });
    };
    const refreshTimeline = (taskId) => refreshIf("#task-timeline-wrap", "timelineForTask", taskId);
    const refreshMeta = (taskId) => {
      refreshIf("#task-meta", "metaForTask", taskId);
      refreshIf("#task-meta-compact", "metaForTask", taskId);
    };
    const refreshTitle = (taskId) => {
      refreshIf("#title-section", "titleForTask", taskId);
      refreshIf("#topbar-task-title", "titleTopbarForTask", taskId);
    };
    const refreshDescription = (taskId) => refreshIf("#description", "descriptionForTask", taskId);

    const taskEvents = [
      "task.status_changed",
      "task.assigned",
      "task.priority_changed",
      "task.due_changed",
      "task.end_changed",
      "task.labels_changed",
      "task.deleted",
    ];
    taskEvents.forEach((t) =>
      handle(t, (d) => {
        refreshTimeline(d.target_id);
        refreshMeta(d.target_id);
      }),
    );
    // ``task.updated`` is the catch-all for title / description / size
    // edits. Inspect ``payload.changes`` so we only refresh the cells
    // that actually changed rather than retemplating the whole page
    // on a stray rename.
    handle("task.updated", (d) => {
      refreshTimeline(d.target_id);
      refreshMeta(d.target_id);
      const changes = d.changes || {};
      if (changes.title) refreshTitle(d.target_id);
      if (changes.description) refreshDescription(d.target_id);
    });
    // Comment events bypass the self-event filter on purpose. The filter
    // keys on ``actor_id`` (the USER), but the same user can have the task
    // open in two tabs: the posting tab updated its own timeline via the
    // HTTP response, while the OTHER tab only learns about the comment
    // through SSE. Dropping it as a "self" event left that second tab
    // stale. Refreshing the timeline is idempotent (a full fragment
    // reload), so re-running it on the posting tab is harmless.
    const commentEvents = ["comment.created", "comment.updated", "comment.deleted"];
    commentEvents.forEach((name) => {
      source.addEventListener(name, (e) => {
        let d;
        try {
          d = JSON.parse(e.data);
        } catch (_) {
          return;
        }
        invalidatePageCache();
        refreshTimeline(d.task_id);
      });
    });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initActaSse);
  } else {
    initActaSse();
  }
  document.body.addEventListener("htmx:afterSwap", initActaSse);

  // ----- Per-user notifications (live inbox) ----------------------
  //
  // Rides the shared stream on the private ``user-<id>`` channel. No
  // self-filter here: the server never delivers a notification to its
  // own actor, so anything arriving on this channel is genuinely for
  // me. Each ``notification.created`` event carries pre-rendered row +
  // badge HTML (see ``apps.notifications.services._broadcast_notification``).
  const INBOX_KIND_FILTER = { mentions: "mention", assigned: "assigned", due: "due", comments: "comment" };

  function onNotificationCreated(d) {
    // Project updates surface only in the Updates tab, not Notifications,
    // so skip the live badge bump + row injection here. The server's
    // unread count already excludes them, so the badge HTML in this very
    // event carries the unchanged number — ignoring it keeps them in sync.
    if (d && d.kind === "project_update") return;
    // The inbox is scoped to the active workspace; a notification for a
    // workspace the user isn't currently in must not bump the badge or
    // inject a row. ``#app-content`` carries the active workspace id.
    const appEl = document.getElementById("app-content");
    const activeWs = appEl && appEl.dataset.activeWorkspace;
    if (d && d.workspace_id != null && activeWs && String(d.workspace_id) !== String(activeWs)) return;
    // 1) Sidebar unread badge — replace its node, then pulse once.
    const badge = document.getElementById("inbox-badge");
    if (badge && d.badge_html) {
      const tpl = document.createElement("template");
      tpl.innerHTML = d.badge_html.trim();
      const fresh = tpl.content.firstElementChild;
      if (fresh) {
        // Drop ``x-cloak`` on the live-injected node — it's only needed
        // to prevent a flash before Alpine binds on first page paint;
        // here keeping it would hide the badge for a frame and twitch
        // the sidebar row as the digit appears.
        fresh.removeAttribute("x-cloak");
        badge.replaceWith(fresh);
        fresh.classList.add("inbox-pulse");
        setTimeout(() => fresh.classList.remove("inbox-pulse"), 3400);
      }
    }
    // 2) Inbox list — prepend the new row when the inbox is open and the
    // active filter would include it (new rows are always unread). For
    // non-matching filters the badge still bumps; the row shows on the
    // next list fetch.
    const list = document.getElementById("inbox-list");
    if (list && d.row_html) {
      const f = list.getAttribute("data-inbox-filter") || "all";
      const include = f === "all" || f === "unread" || INBOX_KIND_FILTER[f] === d.kind;
      const rows = list.querySelector("[data-inbox-rows]");
      if (include && rows) {
        const tpl = document.createElement("template");
        tpl.innerHTML = d.row_html.trim();
        const row = tpl.content.firstElementChild;
        if (row) {
          row.classList.add("inbox-newly");
          rows.prepend(row);
          if (window.htmx) window.htmx.process(row);
        }
      }
    }
  }

  // Declared here but called from ``initActaSse`` above (hoisted), which
  // owns the single stream both handler sets attach to.
  function bindUserHandlers(source) {
    source.addEventListener("notification.created", (e) => {
      let d;
      try {
        d = JSON.parse(e.data);
      } catch (_) {
        return;
      }
      onNotificationCreated(d);
    });
  }

  // Themed tooltips — convert every ``title="…"`` to ``data-tooltip``
  // (+ ``aria-label`` if unset) so the CSS rule in ``main.css`` renders
  // a card-coloured pop on hover instead of the OS's default black /
  // yellow chrome. Run on initial load and after every HTMX swap so
  // fragments fetched on demand (modal body, cell partials, comments)
  // pick it up too. Idempotent — skips elements already converted.
  function themeTooltips(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll("[title]:not([data-tooltip])").forEach((el) => {
      const t = el.getAttribute("title");
      if (!t) return;
      // Leave native ``title`` on anything inside a kanban card: the card
      // is ``overflow-hidden`` and sits in a scrolling column, so a CSS
      // ``::after`` pop clips whichever way it points. The OS tooltip
      // renders un-clipped. Matches the intent in ``_task_link_badges.html``.
      if (el.closest("[data-kanban-card]")) return;
      el.setAttribute("data-tooltip", t);
      if (!el.getAttribute("aria-label")) el.setAttribute("aria-label", t);
      el.removeAttribute("title");
    });
  }
  themeTooltips(document.body);
  document.body.addEventListener("htmx:afterSwap", () => themeTooltips(document.body));
  // Alpine x-teleport / x-show toggles can insert nodes outside the
  // HTMX swap path. Cheap belt: re-scan whenever Alpine processes a
  // tree (event fires after each Alpine ``x-init`` / DOM change).
  document.addEventListener("alpine:initialized", () => themeTooltips(document.body));

  // ----- Image lightbox (delegated) -------------------------------
  // Open ``img`` in the shared lightbox as a gallery: the siblings in its
  // nearest gallery root (an explicit ``[data-image-gallery]`` — attachment
  // panels — else the rendered ``.prose`` block, else the parent) become
  // the prev/next set, starting at the clicked image. Exposed globally so
  // the per-thumbnail ``onclick`` handlers can reuse it.
  window.actaLightbox = function (img) {
    const root = img.closest("[data-image-gallery]") || img.closest(".prose") || img.parentElement;
    const imgs = root ? Array.from(root.querySelectorAll("img")) : [img];
    const images = imgs.map((el) => ({ src: el.currentSrc || el.src, alt: el.alt || "" }));
    let index = imgs.indexOf(img);
    if (index < 0) index = 0;
    window.dispatchEvent(new CustomEvent("lightbox:open", { detail: { images, index } }));
  };
  // Rendered markdown images (comment bodies, etc.) are plain ``<img>`` with
  // no per-element handler — bleach strips any ``onclick``. Delegate a
  // click. Skip images inside the TipTap editor (``.ProseMirror`` /
  // contenteditable — there a click edits, not previews) and any image that
  // already carries its own trigger.
  document.addEventListener("click", (evt) => {
    const img = evt.target.closest("img");
    if (!img || !img.closest(".prose")) return;
    if (img.closest(".ProseMirror, [contenteditable='true']")) return;
    if (img.hasAttribute("onclick")) return;
    evt.preventDefault();
    window.actaLightbox(img);
  });
  // Inside the TipTap editor (descriptions) a single click selects the
  // image for editing, so previewing is bound to DOUBLE-click instead —
  // that doesn't fight node selection / deletion.
  document.addEventListener("dblclick", (evt) => {
    const img = evt.target.closest(".ProseMirror img");
    if (!img) return;
    evt.preventDefault();
    window.actaLightbox(img);
  });


  // ----- @-mention hover cards ------------------------------------
  // A user-mention chip (``.acta-mention[data-user-id]``) shows a small
  // card with avatar + full name on hover. The chip itself only carries
  // the id (the markdown render is context-free), so the card is fetched
  // from the page's ``mention-search`` endpoint (``?id=``) and cached.
  const MENTION_CARD_CACHE = {};
  let mentionCardEl = null;
  function hideMentionCard() {
    if (mentionCardEl) {
      mentionCardEl.remove();
      mentionCardEl = null;
    }
  }
  function placeMentionCard(chip, user) {
    hideMentionCard();
    const rect = chip.getBoundingClientRect();
    const initial = (user.name || user.username || "?").slice(0, 1).toUpperCase();
    mentionCardEl = document.createElement("div");
    mentionCardEl.className = "acta-mention-card";
    mentionCardEl.innerHTML =
      `<span class="av" style="background:${user.avatar_color || "#3f3f46"}">${initial}</span>` +
      `<span><span class="nm">${user.name || user.username}</span><br>` +
      `<span class="un">@${user.username}</span></span>`;
    document.body.appendChild(mentionCardEl);
    mentionCardEl.style.top = rect.bottom + 6 + "px";
    mentionCardEl.style.left = rect.left + "px";
  }
  function showMentionCard(chip) {
    const id = chip.getAttribute("data-user-id");
    if (!id) return;
    if (MENTION_CARD_CACHE[id]) {
      placeMentionCard(chip, MENTION_CARD_CACHE[id]);
      return;
    }
    const ep = document.querySelector("[data-mention-url]");
    if (!ep) return;
    fetch(ep.getAttribute("data-mention-url") + "?id=" + encodeURIComponent(id), {
      headers: { "X-Requested-With": "XMLHttpRequest" },
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d && d.user) {
          MENTION_CARD_CACHE[id] = d.user;
          placeMentionCard(chip, d.user);
        }
      })
      .catch(() => {});
  }
  document.addEventListener("mouseover", (e) => {
    const chip = e.target.closest && e.target.closest(".acta-mention[data-user-id]");
    if (chip) showMentionCard(chip);
  });
  document.addEventListener("mouseout", (e) => {
    const chip = e.target.closest && e.target.closest(".acta-mention[data-user-id]");
    if (chip) hideMentionCard();
  });

  // ----- Task-mention hover cards ---------------------------------
  // A task chip shows a richer popover (status / priority / assignee /
  // due / labels) fetched from ``mention-search?task_id=`` and cached.
  const TASK_STATUS_COLOR = {
    planned: "#71717a",
    "to-do": "#3b82f6",
    "in-progress": "#8b5cf6",
    "in-review": "#f59e0b",
    done: "#10b981",
  };
  const TASK_PRIORITY_COLOR = { 1: "#f43f5e", 2: "#fb923c", 3: "#fbbf24", 4: "#38bdf8", 5: "#71717a" };
  const TASK_CARD_CACHE = {};
  let taskCardEl = null;
  function hideTaskCard() {
    if (taskCardEl) {
      taskCardEl.remove();
      taskCardEl = null;
    }
  }
  function esc(s) {
    const d = document.createElement("div");
    d.textContent = s == null ? "" : String(s);
    return d.innerHTML;
  }
  function placeTaskCard(chip, t) {
    hideTaskCard();
    const rect = chip.getBoundingClientRect();
    const sColor = TASK_STATUS_COLOR[t.status] || "#71717a";
    const pColor = TASK_PRIORITY_COLOR[t.priority] || "#71717a";
    let html =
      `<div class="t-meta">` +
      `<span class="t-meta-left">` +
      `<span class="t-chip"><span class="t-dot" style="background:${sColor}"></span>${esc(t.status_label)}</span>` +
      `<span class="t-chip" style="color:${pColor}">${esc(t.priority_label)}</span>` +
      `</span>` +
      `<span class="t-due">${t.due_date ? esc(t.due_date) : "—"}</span>` +
      `</div>`;
    if (t.assignee) {
      html +=
        `<div class="t-line"><span class="t-av" style="background:${t.assignee.avatar_color}">` +
        `${esc(t.assignee.initial)}</span>${esc(t.assignee.name)}</div>`;
    } else {
      html += '<div class="t-line t-muted">Unassigned</div>';
    }
    if (t.labels && t.labels.length) {
      html +=
        '<div class="t-labels">' +
        t.labels
          .map(
            (l) =>
              `<span class="acta-label-pill" style="--label-color:${esc(l.color)}">` +
              `<span class="acta-label-pill-dot" style="background-color:${esc(l.color)}"></span>${esc(l.name)}</span>`,
          )
          .join("") +
        "</div>";
    }
    taskCardEl = document.createElement("div");
    taskCardEl.className = "acta-task-card";
    taskCardEl.innerHTML = html;
    document.body.appendChild(taskCardEl);
    const ch = taskCardEl.offsetHeight;
    const below = window.innerHeight - rect.bottom - 8;
    const top = below < ch && rect.top > below ? rect.top - ch - 6 : rect.bottom + 6;
    let left = rect.left;
    const cw = taskCardEl.offsetWidth;
    if (left + cw > window.innerWidth - 8) left = window.innerWidth - cw - 8;
    taskCardEl.style.top = top + "px";
    taskCardEl.style.left = Math.max(8, left) + "px";
  }
  function showTaskCard(chip) {
    const id = chip.getAttribute("data-task-id");
    if (!id) return;
    if (TASK_CARD_CACHE[id]) {
      placeTaskCard(chip, TASK_CARD_CACHE[id]);
      return;
    }
    const ep = document.querySelector("[data-mention-url]");
    if (!ep) return;
    fetch(ep.getAttribute("data-mention-url") + "?task_id=" + encodeURIComponent(id), {
      headers: { "X-Requested-With": "XMLHttpRequest" },
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d && d.task) {
          TASK_CARD_CACHE[id] = d.task;
          placeTaskCard(chip, d.task);
        }
      })
      .catch(() => {});
  }
  document.addEventListener("mouseover", (e) => {
    const chip = e.target.closest && e.target.closest(".acta-task-mention[data-task-id]");
    if (chip) showTaskCard(chip);
  });
  document.addEventListener("mouseout", (e) => {
    const chip = e.target.closest && e.target.closest(".acta-task-mention[data-task-id]");
    if (chip) hideTaskCard();
  });

  // Dismiss any open hover card on navigation / scroll / Escape. A
  // ``mouseout`` doesn't always fire when the hovered chip is covered or
  // removed (e.g. opening the task modal), which otherwise leaves the
  // card stranded on top of the new view.
  function hideAllHoverCards() {
    hideMentionCard();
    hideTaskCard();
  }
  document.body.addEventListener("htmx:beforeSwap", hideAllHoverCards);
  document.addEventListener("scroll", hideAllHoverCards, true);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") hideAllHoverCards();
  });

  // ----- Comment deep-link highlight ------------------------------
  // Scroll to a comment and pulse a brand ring so the user spots it.
  // Used both by a ``#comment-<id>`` hash (full-page deep link) and by
  // the My Activity "added a comment" row which opens the task modal.
  function highlightCommentById(id) {
    const el = document.getElementById("comment-" + id);
    if (!el) return false;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("acta-comment-highlight");
    setTimeout(() => el.classList.remove("acta-comment-highlight"), 2500);
    return true;
  }
  function highlightHashComment() {
    const h = window.location.hash;
    if (!h || !/^#comment-\d+$/.test(h)) return;
    highlightCommentById(h.slice(9));
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", highlightHashComment);
  } else {
    highlightHashComment();
  }
  document.body.addEventListener("htmx:afterSettle", highlightHashComment);
  window.addEventListener("hashchange", highlightHashComment);

  // "added a comment" (My Activity) → open the task in the modal, then
  // scroll to + highlight that comment inside it. ``htmx.ajax`` resolves
  // after the swap settles, so we highlight in the promise callback. The
  // modal is a pure overlay — we don't touch the address bar. Modifier /
  // middle clicks fall through to the native deep link.
  document.addEventListener("click", (e) => {
    const link = e.target.closest && e.target.closest("a.acta-comment-link");
    if (!link) return;
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return;
    const taskUrl = link.getAttribute("data-task-url");
    const commentId = link.getAttribute("data-comment-id");
    if (!taskUrl || !window.htmx) return;
    e.preventDefault();
    window.htmx
      .ajax("GET", withModalParam(taskUrl), { target: "#modal-root", swap: "innerHTML" })
      .then(() => {
        setTimeout(() => highlightCommentById(commentId), 60);
      });
  });

  // Task-mention chip → open the task in the modal instead of a full
  // page nav. The chip is rendered server-side through bleach (which
  // strips ``hx-*``), so we intercept the click here and drive the same
  // ``?modal=1`` → ``#modal-root`` overlay flow the kanban cards use (no
  // address-bar change). Modifier / middle clicks fall through to the
  // native link (open in new tab).
  document.addEventListener("click", (e) => {
    const chip = e.target.closest && e.target.closest("a.acta-task-mention");
    if (!chip) return;
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return;
    const href = chip.getAttribute("href");
    if (!href || href === "#" || !window.htmx) return;
    e.preventDefault();
    window.htmx.ajax("GET", withModalParam(href), { target: "#modal-root", swap: "innerHTML" });
  });

  // Open a task in the modal overlay. Elements marked ``data-task-modal``
  // (task-detail ``<a>`` links + kanban cards, via ``open_task_modal_attrs``)
  // open ``?modal=1`` into ``#modal-root`` on a plain left-click — one
  // delegated listener replaces four ``hx-*`` attributes per element. URL is
  // the element's ``href`` (links) or ``data-task-url`` (cards). Modifier /
  // middle clicks fall through to the native href / new-tab handler. The
  // filter capture listener below already stops filter-cell clicks before
  // they reach the card/link, so those never open the modal.
  document.addEventListener("click", (e) => {
    if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey) return;
    const el = e.target.closest && e.target.closest("[data-task-modal]");
    if (!el || !window.htmx) return;
    const url = el.getAttribute("href") || el.dataset.taskUrl;
    if (!url) return;
    e.preventDefault();
    window.htmx.ajax("GET", withModalParam(url), { target: "#modal-root", swap: "innerHTML" });
  });

  // Click-to-filter on task rows/cards. Each filterable cell (status,
  // priority, size, assignee, project, label dot, cycle) carries
  // ``data-filter-name`` + ``data-filter-value`` instead of an inline
  // Alpine ``@click`` — one delegated listener replaces ~7 per-row bindings
  // (a real init cost on a few-hundred-row table). Scoped to elements
  // INSIDE a ``[data-task-id]`` row so it never collides with the sidebar
  // chips (which share the attr names but ``@click.stop`` their own clicks
  // and live outside any task row).
  //
  // CAPTURE phase on purpose: the modal-open trigger lives on an ancestor
  // (the kanban card / list-row link via ``open_task_modal_attrs``). The
  // old inline ``@click.stop`` killed propagation at the cell; a bubble-phase
  // document listener fires AFTER that ancestor's htmx handler, so the modal
  // would open too. Capturing at the document lets us ``stopPropagation``
  // before the event ever reaches the ancestor.
  document.addEventListener(
    "click",
    (e) => {
      if (e.button !== 0) return;
      const cell = e.target.closest && e.target.closest("[data-filter-name][data-filter-value]");
      if (!cell || !cell.closest("[data-task-id]")) return;
      e.preventDefault();
      e.stopPropagation();
      if (window.acta && window.acta.toggleFilter) {
        window.acta.toggleFilter(cell.dataset.filterName, cell.dataset.filterValue);
      }
    },
    true,
  );

  // Right-click context menu on task rows / cards. One global menu lives
  // in ``#context-menu-root``; the per-task fragment is fetched on demand
  // (server-rendered with every submenu pre-populated) and positioned at
  // the cursor with viewport edge-flipping. Actions inside post to the
  // ``set_task_*`` endpoints and the menu fires ``acta:task-changed`` so
  // the board panel refetches.
  // Tasks whose next self-event the SSE handler should apply rather than
  // drop — populated by the context menu (which posts ``hx-swap="none"``,
  // so only the SSE swap updates the row). Entries auto-expire so a stale
  // id never force-applies an unrelated later edit.
  window.__actaForceApplySelf = window.__actaForceApplySelf || new Set();
  window.actaForceApplySelfEvent = function (id) {
    const n = Number(id);
    window.__actaForceApplySelf.add(n);
    // 30 s window — comfortably covers a slow activity-log fanout or a
    // queued Telegram callback that delays the SSE broadcast beyond the
    // raw HTTP round-trip. Was 4 s; observed in audit (docs/audit/05-nav-router.md
    // §4.5) as too tight under heavy peer activity, where the id would
    // expire before the SSE event landed and the row stayed stale.
    setTimeout(() => window.__actaForceApplySelf.delete(n), 30000);
  };

  (function initTaskContextMenu() {
    const root = document.getElementById("context-menu-root");
    if (!root) return;

    function closeMenu() {
      if (root.style.display === "none") return;
      root.style.display = "none";
      root.innerHTML = "";
    }

    function positionMenu(clientX, clientY) {
      const menu = root.firstElementChild;
      root.style.left = "0px";
      root.style.top = "0px";
      root.style.display = "block";
      const mw = menu ? menu.offsetWidth : 240;
      const mh = menu ? menu.offsetHeight : 360;
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      // Submenus swap in place (no right cascade), so we only clamp the
      // single card to the viewport — flip left / up when it would spill.
      let left = clientX;
      if (clientX + mw > vw) left = clientX - mw;
      left = Math.max(8, Math.min(left, vw - mw - 8));
      let top = clientY;
      if (clientY + mh > vh) top = vh - mh - 8;
      top = Math.max(8, top);
      root.style.left = left + "px";
      root.style.top = top + "px";
    }

    function openMenu(url, x, y) {
      if (!url || !window.htmx) return;
      window.htmx.ajax("GET", url, { target: "#context-menu-root", swap: "innerHTML" }).then(() => positionMenu(x, y));
    }
    // Bulk bar's "Actions" button opens the same selection menu anchored
    // above it (positionMenu flips up since the bar sits at the bottom).
    window.actaOpenBulkMenu = (x, y) => openMenu("/tasks/bulk-menu/", x, y);

    document.addEventListener("contextmenu", (e) => {
      // Leave the native menu alone inside text inputs / editors.
      if (e.target.closest && e.target.closest("input, textarea, [contenteditable], .ProseMirror")) return;
      const row = e.target.closest && e.target.closest("[data-task-id][data-context-menu-url]");
      if (!row || !window.htmx) return;
      e.preventDefault();
      // Selection-aware: right-clicking a task that's part of a 2+
      // selection acts on the WHOLE selection (bulk menu); otherwise it's
      // the single-task menu. Right-clicking an unselected task never
      // touches the current selection.
      const taskId = Number(row.dataset.taskId);
      const store = window.Alpine && window.Alpine.store("selection");
      const bulk = store && store.size >= 2 && store.has(taskId);
      const url = bulk ? "/tasks/bulk-menu/" : row.getAttribute("data-context-menu-url");
      openMenu(url, e.clientX, e.clientY);
    });

    document.body.addEventListener("acta:close-context-menu", closeMenu);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeMenu();
    });
    document.addEventListener("mousedown", (e) => {
      if (root.style.display === "none") return;
      if (!root.contains(e.target)) closeMenu();
    });
    // Capture-phase scroll fires for the menu's own scrollable submenus
    // too — only close when the scroll happened OUTSIDE the menu (i.e. the
    // page scrolled under it), never when scrolling a submenu list.
    window.addEventListener(
      "scroll",
      (e) => {
        if (root.style.display === "none") return;
        if (e.target && root.contains(e.target)) return;
        closeMenu();
      },
      true,
    );
    window.addEventListener("resize", closeMenu);
    window.addEventListener("popstate", closeMenu);
  })();

  // Shared Alpine store for the filter sidebar's open / collapsed state.
  // Drives both the sidebar itself (collapsed button vs full form) and
  // the page-content wrapper that needs to reserve right padding for the
  // floating sidebar at ``lg+`` widths. Persisted in localStorage so it
  // survives page navigations.
  // Toast helper exposed before Alpine boots — used by the global
   // HTMX error listeners (which fire on the very first request, may
   // be before ``alpine:init``). The store registration below adds
   // the proper Alpine-reactive queue; this fallback keeps the call
   // sites simple (``window.actaToast(...)`` always works).
  const pendingToasts = [];
  window.actaToast = function actaToast(message, level = "error", timeoutMs = 5000) {
    if (window.Alpine && window.Alpine.store("toasts")) {
      window.Alpine.store("toasts").push(message, level, timeoutMs);
    } else {
      pendingToasts.push({ message, level, timeoutMs });
    }
  };

  // Global HTMX error surfacing. ``htmx:responseError`` fires when the
  // server returns 4xx/5xx; ``htmx:sendError`` fires on network /
  // connection failures (offline, DNS, TLS errors). Both used to drop
  // silently and leave the user staring at stale DOM — toasts make
  // the failure visible. Body of the response is preferred for the
  // message because Django HttpResponseBadRequest carries a short
  // human-readable string in ``responseText``.
  document.body.addEventListener("htmx:responseError", (evt) => {
    const xhr = evt.detail && evt.detail.xhr;
    if (!xhr) return;
    let msg = `Request failed (${xhr.status})`;
    const body = (xhr.responseText || "").trim();
    if (body) {
      try {
        const data = JSON.parse(body);
        if (data && (data.detail || data.message)) {
          msg = data.detail || data.message;
        } else if (body.length < 200) {
          msg = body;
        }
      } catch (_) {
        if (body.length < 200) msg = body;
      }
    }
    window.actaToast(msg, "error");
  });
  document.body.addEventListener("htmx:sendError", () => {
    window.actaToast("Network error — check your connection.", "error");
  });

  // Server-side success toasts ride the ``HX-Trigger`` header on HTMX
  // responses. The view returns ``HX-Trigger: {"acta:toast": {"message":
  // "...", "level": "success"}}``; HTMX dispatches an ``acta:toast``
  // event on ``<body>`` and we pipe it through ``window.actaToast``.
  document.body.addEventListener("acta:toast", (evt) => {
    const detail = evt.detail || {};
    const message = detail.message || "";
    const level = detail.level || "success";
    if (message) window.actaToast(message, level);
  });

  // ---- Optimistic inline edits (S4) ------------------------------------
  //
  // A status / priority / size / due date / assignee / label pick shows on
  // every row, card and picker trigger of the task at once; the POST runs
  // in the background. A rejection (4xx / 5xx / network) puts every touched
  // node back and toasts why. On success the server stays the source of
  // truth: HTMX swaps the cell, the self-event SSE replay swaps the rows.
  //
  // Opt in per form: ``data-optimistic="<field>"`` +
  // ``data-optimistic-task="<id>"``; the new value is the form's field
  // input (``FIELD_INPUTS``). Picker triggers carry
  // ``data-optimistic-trigger`` and each option a
  // ``<template data-optimistic-preview>``. Rows are rebuilt from
  // ``#acta-optimistic-meta`` (``{% optimistic_meta %}`` in base.html).
  //
  // The helpers are mirrored from static_src/js/lib/optimistic.js (tests
  // in its ``__tests__``) — change one, change the other.
  (function initOptimisticEdits() {
    /** Form input that carries the new value, per optimistic field. */
    const FIELD_INPUTS = {
      status: "status",
      priority: "priority",
      size: "size",
      due: "due_date",
      assignee: "assignee_id",
      labels: "label_id",
    };

    /** Attributes a revert must never roll back (owned by the selection store). */
    const KEEP_ATTRS = new Set(["data-selected"]);

    /**
     * Record what ``restoreNode`` needs to put a node back.
     *
     * @param {Element} node Node about to be patched.
     * @returns {Object} Snapshot of attributes, contents and position.
     */
    function snapshotNode(node) {
      return {
        node,
        parent: node.parentNode,
        next: node.nextSibling,
        html: node.innerHTML,
        attrs: Array.from(node.attributes, (a) => [a.name, a.value]),
      };
    }

    /**
     * Put a node back the way ``snapshotNode`` found it.
     *
     * @param {Object} snap Snapshot from ``snapshotNode``.
     */
    function restoreNode(snap) {
      const node = snap.node;
      const saved = new Map(snap.attrs);
      Array.from(node.attributes).forEach((a) => {
        if (!saved.has(a.name) && !KEEP_ATTRS.has(a.name)) node.removeAttribute(a.name);
      });
      saved.forEach((value, name) => {
        if (KEEP_ATTRS.has(name)) return;
        if (node.getAttribute(name) !== value) node.setAttribute(name, value);
      });
      if (node.innerHTML !== snap.html) node.innerHTML = snap.html;
      if (snap.parent && node.parentNode !== snap.parent) {
        const next = snap.next && snap.next.parentNode === snap.parent ? snap.next : null;
        snap.parent.insertBefore(node, next);
      }
    }

    /**
     * Track the newest edit per (task, field) so an old failure cannot undo a newer pick.
     *
     * Picking "In progress" and then "Done" before the first answer lands:
     * if the first POST fails, rolling back to the pre-"In progress" snapshot
     * would wipe the "Done" the person can see and whose own POST is still in
     * flight. Only the newest edit of a key may revert.
     *
     * @returns {{begin: Function, pending: Function}} The ledger.
     */
    function createLedger() {
      const latest = new Map();
      let seq = 0;
      return {
        /**
         * Snapshot ``nodes``, run ``apply`` and return the edit handle.
         *
         * @param {string} key ``<taskId>:<field>``.
         * @param {Element[]} nodes Nodes ``apply`` may change.
         * @param {Function} apply Patches the DOM.
         * @returns {{revert: Function, settle: Function, isLatest: Function}} Handle.
         */
        begin(key, nodes, apply) {
          const id = ++seq;
          const snaps = nodes.filter(Boolean).map(snapshotNode);
          latest.set(key, id);
          try {
            apply();
          } catch (err) {
            snaps.forEach(restoreNode);
            latest.delete(key);
            throw err;
          }
          return {
            isLatest: () => latest.get(key) === id,
            revert() {
              if (latest.get(key) !== id) return false;
              latest.delete(key);
              snaps.forEach(restoreNode);
              return true;
            },
            settle() {
              if (latest.get(key) === id) latest.delete(key);
            },
          };
        },
        /**
         * Whether an edit of ``key`` is still waiting for its answer.
         *
         * @param {string} key ``<taskId>:<field>``.
         * @returns {boolean} True while in flight.
         */
        pending: (key) => latest.has(key),
      };
    }

    /**
     * Replace every token of ``allTokens`` on ``el`` with ``tokens``.
     *
     * @param {Element} el Element to restyle.
     * @param {string[]} allTokens Every class any value of the field may use.
     * @param {string} tokens Class string of the new value.
     */
    function swapClasses(el, allTokens, tokens) {
      allTokens.forEach((t) => el.classList.remove(t));
      (tokens || "")
        .split(/\s+/)
        .filter(Boolean)
        .forEach((t) => el.classList.add(t));
    }

    /**
     * Collect the class tokens of one key over every value of a meta table.
     *
     * @param {Object} table ``meta.status`` or ``meta.priority``.
     * @param {string} prop Property holding the class string.
     * @param {string[]} [extra] Tokens a template uses outside the meta.
     * @returns {string[]} Unique tokens.
     */
    function tokensOf(table, prop, extra = []) {
      const out = new Set(extra);
      Object.values(table || {}).forEach((entry) =>
        (entry[prop] || "")
          .split(/\s+/)
          .filter(Boolean)
          .forEach((t) => out.add(t)),
      );
      return [...out];
    }

    /**
     * Parse an SVG string into an element that keeps ``like``'s classes.
     *
     * @param {string} svg Markup of the icon.
     * @param {Element|null} like Icon being replaced, for its size classes.
     * @returns {Element|null} The new icon.
     */
    function iconLike(svg, like) {
      if (!svg) return null;
      const tpl = document.createElement("template");
      tpl.innerHTML = svg.trim();
      const el = tpl.content.firstElementChild;
      if (el && like && like.getAttribute("class")) el.setAttribute("class", like.getAttribute("class"));
      return el;
    }

    /**
     * Elements of a task surface that show one field.
     *
     * @param {Element} row Table row, list row or kanban card.
     * @param {string} field Field name.
     * @returns {Element[]} Matching elements.
     */
    function fieldEls(row, field) {
      return Array.from(row.querySelectorAll(`[data-filter-name="${field}"], [data-opt="${field}"]`));
    }

    /**
     * Format an ISO date the way the rows print it (``M j``, plus the year when asked).
     *
     * @param {string} iso ``YYYY-MM-DD``.
     * @param {string} [lang] Document language.
     * @param {boolean} [withYear] Append the year (``M j, Y``).
     * @returns {string} Human date.
     */
    function formatDue(iso, lang = "en", withYear = false) {
      const [y, m, d] = iso.split("-").map(Number);
      const date = new Date(y, m - 1, d);
      const opts = withYear ? { month: "short", day: "numeric", year: "numeric" } : { month: "short", day: "numeric" };
      try {
        return new Intl.DateTimeFormat(lang || "en", opts).format(date);
      } catch (_) {
        return iso;
      }
    }

    /**
     * Return today's local date as ``YYYY-MM-DD``.
     *
     * @param {Date} [now] Clock override for tests.
     * @returns {string} Today.
     */
    function todayIso(now = new Date()) {
      const p = (n) => String(n).padStart(2, "0");
      return `${now.getFullYear()}-${p(now.getMonth() + 1)}-${p(now.getDate())}`;
    }

    /**
     * Restyle a task surface for a new status.
     *
     * @param {Element} row Task surface.
     * @param {string} status New status key.
     * @param {Object} meta Page meta.
     */
    function patchRowStatus(row, status, meta) {
      const entry = meta.status[status];
      if (!entry) return;
      row.setAttribute("data-status", status);
      if (row.hasAttribute("data-sort-status")) row.setAttribute("data-sort-status", entry.rank);
      const badgeTokens = tokensOf(meta.status, "badge");
      const dotTokens = tokensOf(meta.status, "dot");
      fieldEls(row, "status").forEach((el) => {
        el.setAttribute("data-filter-value", status);
        if (el.textContent.trim()) {
          swapClasses(el, badgeTokens, entry.badge);
          el.textContent = entry.label;
        } else {
          swapClasses(el, dotTokens, entry.dot);
        }
        const title = el.getAttribute("title");
        if (title && title.includes(":")) el.setAttribute("title", `${title.split(":")[0]}: ${entry.label}`);
      });
      const muted = status === "done" || status === "cancelled";
      row.querySelectorAll('[data-opt="title"], [data-kanban-card-title]').forEach((t) => {
        t.classList.toggle("line-through", muted);
        t.classList.toggle("text-placeholder-foreground", muted);
        t.classList.toggle("text-foreground", !muted);
      });
      if (row.hasAttribute("data-kanban-card")) {
        row.classList.toggle("opacity-90", status === "done" && !row.classList.contains("opacity-70"));
        moveCard(row, status);
      }
    }

    /**
     * Move a kanban card into the column of ``status`` in the same board or lane.
     *
     * @param {Element} card Kanban card.
     * @param {string} status Target column key.
     */
    function moveCard(card, status) {
      const column = card.closest(".kanban-column");
      if (!column || column.getAttribute("data-status") === status) return;
      let scope = column.parentElement;
      while (scope) {
        const target = scope.querySelector(`.kanban-column[data-status="${status}"]`);
        if (target) {
          const placeholder = target.querySelector(".empty-placeholder");
          target.insertBefore(card, placeholder ? placeholder.nextSibling : target.firstChild);
          return;
        }
        scope = scope.parentElement;
      }
    }

    /**
     * Restyle a task surface for a new priority.
     *
     * @param {Element} row Task surface.
     * @param {string|number} priority New priority, ``0`` for none.
     * @param {Object} meta Page meta.
     */
    function patchRowPriority(row, priority, meta) {
      const key = String(priority);
      const entry = meta.priority[key];
      if (!entry) return;
      row.setAttribute("data-priority", key);
      if (row.hasAttribute("data-sort-priority")) row.setAttribute("data-sort-priority", key === "0" ? "99" : key);
      const tokens = tokensOf(meta.priority, "text", ["text-placeholder-foreground"]);
      fieldEls(row, "priority").forEach((el) => {
        const inTable = !!el.closest("tr");
        el.setAttribute("data-filter-value", key);
        if (key === "0" && !inTable) {
          el.hidden = true;
          return;
        }
        el.hidden = false;
        swapClasses(el, tokens, entry.text);
        const old = el.querySelector("svg");
        const icon = iconLike(key === "0" ? meta.priority_none_icon : entry.icon, old);
        if (old && icon) old.replaceWith(icon);
        else if (icon) el.prepend(icon);
        const title = el.getAttribute("title");
        if (title) el.setAttribute("title", title.includes(":") ? `${title.split(":")[0]}: ${entry.label}` : entry.label);
      });
    }

    /**
     * Show a new size on a task surface.
     *
     * A row whose size chip is not rendered (no size yet) keeps showing
     * nothing until the SSE replay brings the server's row.
     *
     * @param {Element} row Task surface.
     * @param {string} size New size, ``""`` for none.
     */
    function patchRowSize(row, size) {
      row.setAttribute("data-size", size);
      if (row.hasAttribute("data-sort-size") || size) row.setAttribute("data-sort-size", size);
      fieldEls(row, "size").forEach((el) => {
        if (!size) {
          el.hidden = true;
          return;
        }
        el.hidden = false;
        el.setAttribute("data-filter-value", size);
        const icon = el.querySelector("svg");
        el.textContent = "";
        if (icon) el.appendChild(icon);
        el.appendChild(document.createTextNode(size));
      });
    }

    /**
     * Show a new due date on a task surface.
     *
     * @param {Element} row Task surface.
     * @param {string} iso New due date ``YYYY-MM-DD``, ``""`` for none.
     * @param {Object} [opts] ``today`` and ``lang`` overrides.
     */
    function patchRowDue(row, iso, opts = {}) {
      const today = opts.today || todayIso();
      const lang = opts.lang || (typeof document !== "undefined" && document.documentElement.lang) || "en";
      row.setAttribute("data-due-at", iso);
      if (iso) row.setAttribute("data-sort-due", iso);
      else row.removeAttribute("data-sort-due");
      const open = row.getAttribute("data-status") !== "done";
      row.querySelectorAll('[data-opt="due"]').forEach((el) => {
        el.classList.remove("text-rose-400", "text-amber-400", "text-placeholder-foreground");
        const isCell = el.tagName === "TD";
        if (!iso) {
          if (isCell) {
            el.textContent = "—";
            el.classList.add("text-placeholder-foreground");
          } else {
            el.hidden = true;
          }
          return;
        }
        el.hidden = false;
        if (open && iso < today) el.classList.add("text-rose-400");
        else if (open && iso === today) el.classList.add("text-amber-400");
        else el.classList.add("text-placeholder-foreground");
        const icon = el.querySelector("svg");
        el.textContent = "";
        if (icon) el.appendChild(icon);
        el.appendChild(document.createTextNode(formatDue(iso, lang)));
      });
    }

    /**
     * Record a new assignee on a task surface's filter attributes.
     *
     * The avatar markup differs per surface and is left to the SSE replay;
     * the filter attributes switch now so a client-side filter pass agrees.
     *
     * @param {Element} row Task surface.
     * @param {string} userId New assignee id, ``""`` to unassign.
     * @param {string|number} meId Current user id.
     */
    function patchRowAssignee(row, userId, meId) {
      row.setAttribute("data-assignee-id", userId);
      row.setAttribute("data-assignee-me", userId && String(userId) === String(meId) ? "1" : "0");
    }

    /**
     * Toggle one label in a task surface's ``data-label-ids``.
     *
     * @param {Element} row Task surface.
     * @param {string} labelId Label toggled.
     */
    function patchRowLabels(row, labelId) {
      const ids = (row.getAttribute("data-label-ids") || "").split(/\s+/).filter(Boolean);
      const at = ids.indexOf(String(labelId));
      if (at === -1) ids.push(String(labelId));
      else ids.splice(at, 1);
      row.setAttribute("data-label-ids", ids.join(" "));
    }

    /**
     * Give a picker trigger the look of its preview template.
     *
     * @param {Element} trigger The trigger button.
     * @param {HTMLTemplateElement} tpl ``template[data-optimistic-preview]``.
     */
    function applyPreview(trigger, tpl) {
      const src = tpl.content.firstElementChild;
      if (!src) return;
      if (src.hasAttribute("class")) trigger.setAttribute("class", src.getAttribute("class"));
      trigger.innerHTML = src.innerHTML;
    }

    /**
     * Show a new due date on the task page's deadline trigger.
     *
     * @param {Element} trigger The deadline button.
     * @param {string} iso New date ``YYYY-MM-DD``, ``""`` to clear.
     * @param {Object} meta Page meta (unused; the trigger carries its empty text).
     */
    function patchDueTrigger(trigger, iso, meta) {
      const lang = (typeof document !== "undefined" && document.documentElement.lang) || "en";
      trigger.classList.toggle("text-muted-foreground", !!iso);
      trigger.classList.toggle("text-placeholder-foreground", !iso);
      trigger.classList.toggle("italic", !iso);
      trigger.textContent = iso ? formatDue(iso, lang, true) : trigger.getAttribute("data-optimistic-empty") || "";
    }

    const LABEL_ON = ["text-foreground", "bg-brand-500/10", "hover:bg-brand-500/15"];
    const LABEL_OFF = ["text-muted-foreground", "hover:bg-muted"];

    /**
     * Flip a label picker row between attached and not, and add or drop its pill.
     *
     * The row carries ``data-label-name`` / ``data-label-color`` /
     * ``data-label-on``. The pill goes to the end of the last chip group of
     * ``#labels-trigger-inner``; the server's answer regroups it.
     *
     * @param {Element} option The row's submit button.
     * @param {Element|null} chips ``#labels-trigger-inner``.
     */
    function toggleLabelOption(option, chips) {
      const on = option.getAttribute("data-label-on") !== "1";
      option.setAttribute("data-label-on", on ? "1" : "0");
      (on ? LABEL_OFF : LABEL_ON).forEach((t) => option.classList.remove(t));
      (on ? LABEL_ON : LABEL_OFF).forEach((t) => option.classList.add(t));
      const mark = option.querySelector("[data-label-check]");
      if (on && !mark) {
        const span = document.createElement("span");
        span.setAttribute("data-label-check", "");
        span.className = "text-brand-400 shrink-0 font-medium";
        span.textContent = "✓";
        option.appendChild(span);
      } else if (!on && mark) {
        mark.remove();
      }
      if (!chips) return;
      const name = option.getAttribute("data-label-name") || "";
      const pills = Array.from(chips.querySelectorAll(".acta-label-pill"));
      if (!on) {
        pills.filter((p) => p.textContent.trim() === name).forEach((p) => p.remove());
        return;
      }
      const color = option.getAttribute("data-label-color") || "";
      const pill = document.createElement("span");
      pill.className = "acta-label-pill";
      pill.style.setProperty("--label-color", color);
      const dot = document.createElement("span");
      dot.className = "acta-label-pill-dot";
      dot.style.backgroundColor = color;
      const text = document.createElement("span");
      text.textContent = name;
      pill.append(dot, text);
      if (pills.length) {
        pills[pills.length - 1].parentElement.appendChild(pill);
      } else {
        const wrap = document.createElement("div");
        wrap.className = "flex flex-wrap gap-1";
        wrap.appendChild(pill);
        chips.replaceChildren(wrap);
      }
    }

    /**
     * Patch one surface for one field.
     *
     * @param {Element} row Task surface.
     * @param {string} field Field name.
     * @param {string} value New value (form value).
     * @param {Object} meta Page meta.
     */
    function patchRow(row, field, value, meta) {
      if (field === "status") patchRowStatus(row, value, meta);
      else if (field === "priority") patchRowPriority(row, value, meta);
      else if (field === "size") patchRowSize(row, value);
      else if (field === "due") patchRowDue(row, value);
      else if (field === "assignee") patchRowAssignee(row, value, meta.me);
      else if (field === "labels") patchRowLabels(row, value);
    }

    /**
     * Show an edit everywhere the task is on screen and return its handle.
     *
     * @param {Object} edit ``{field, taskId, value, root, meta, ledger}``;
     *   ``root`` defaults to ``document``.
     * @returns {Object|null} Ledger handle, or null when nothing showed the task.
     */
    function beginEdit({ field, taskId, value, root, meta, ledger, option }) {
      const doc = root || document;
      const rows = Array.from(doc.querySelectorAll(`[data-task-id="${taskId}"][data-status]`));
      const triggers = Array.from(
        doc.querySelectorAll(`[data-optimistic-trigger="${field}"][data-optimistic-task="${taskId}"]`),
      );
      const preview = doc.querySelector(
        `template[data-optimistic-preview="${field}"][data-optimistic-task="${taskId}"][data-optimistic-value="${String(value).replace(/["\\]/g, "\\$&")}"]`,
      );
      const shownTriggers = preview || field === "due" ? triggers : [];
      const labelOption = field === "labels" && option && option.hasAttribute("data-label-name") ? option : null;
      const chips = labelOption ? doc.querySelector("#labels-trigger-inner") : null;
      const nodes = [...rows, ...shownTriggers, labelOption, chips];
      if (!nodes.some(Boolean)) return null;
      // Labels toggle one id each, so two quick toggles of different labels
      // are separate edits rather than a newer value of the same one.
      const key = field === "labels" ? `${taskId}:labels:${value}` : `${taskId}:${field}`;
      return ledger.begin(key, nodes, () => {
        rows.forEach((row) => patchRow(row, field, value, meta));
        shownTriggers.forEach((t) => (preview ? applyPreview(t, preview) : patchDueTrigger(t, value, meta)));
        if (labelOption) toggleLabelOption(labelOption, chips);
      });
    }

    /**
     * Pull the human message out of a rejection body.
     *
     * @param {number} status HTTP status (0 for a network failure).
     * @param {string} body Response text.
     * @returns {string} Message for the toast.
     */
    function rejectionMessage(status, body) {
      if (!status) return "Network error — change not saved.";
      const text = (body || "").trim();
      if (text) {
        try {
          const data = JSON.parse(text);
          if (data && (data.detail || data.message)) return data.detail || data.message;
        } catch (_) {
          if (text.length < 200 && !text.startsWith("<")) return text;
        }
      }
      return `Change not saved (${status}).`;
    }

    /**
     * Settle or revert an edit when its XHR finishes.
     *
     * @param {Object} handle Ledger handle from ``beginEdit``.
     * @param {XMLHttpRequest} xhr The request carrying the edit.
     * @param {Function} [onReject] Called with ``(message, status, body)`` after a revert.
     */
    function watchXhr(handle, xhr, onReject) {
      let done = false;
      const finish = (ok) => {
        if (done) return;
        done = true;
        if (ok) {
          handle.settle();
          return;
        }
        const reverted = handle.revert();
        if (reverted && onReject) {
          const status = xhr.status || 0;
          onReject(rejectionMessage(status, xhr.responseText), status, xhr.responseText || "");
        }
      };
      xhr.addEventListener("load", () => finish(xhr.status >= 200 && xhr.status < 400));
      ["error", "abort", "timeout"].forEach((t) => xhr.addEventListener(t, () => finish(false)));
    }

    const ledger = createLedger();
    let meta = null;

    /**
     * Read the row palette once; it only depends on the viewer and language.
     *
     * @returns {Object|null} Parsed ``#acta-optimistic-meta``.
     */
    function readMeta() {
      if (meta) return meta;
      const el = document.getElementById("acta-optimistic-meta");
      if (!el) return null;
      try {
        meta = JSON.parse(el.textContent);
      } catch (_) {
        meta = null;
      }
      return meta;
    }

    /**
     * Show an edit now; for callers that post with ``fetch``.
     *
     * @param {string} field Field name (see ``FIELD_INPUTS``).
     * @param {number|string} taskId Task id.
     * @param {string} value New value as the form would post it.
     * @returns {Object|null} Handle with ``revert()`` / ``settle()``.
     */
    window.actaOptimisticEdit = function (field, taskId, value) {
      const m = readMeta();
      if (!m) return null;
      try {
        return beginEdit({ field, taskId, value: String(value), meta: m, ledger });
      } catch (_) {
        return null;
      }
    };

    document.body.addEventListener("htmx:beforeRequest", (evt) => {
      const d = evt.detail || {};
      const form = d.elt && d.elt.closest ? d.elt.closest("form[data-optimistic]") : null;
      if (!form || !d.xhr) return;
      const field = form.dataset.optimistic;
      const taskId = form.dataset.optimisticTask;
      const input = form.querySelector(`[name="${FIELD_INPUTS[field]}"]`);
      const m = readMeta();
      if (!input || !taskId || !m) return;
      let handle = null;
      try {
        handle = beginEdit({
          field,
          taskId,
          value: input.value,
          meta: m,
          ledger,
          option: form.querySelector("button[type=submit]"),
        });
      } catch (_) {
        return;
      }
      if (!handle) return;
      // A picker that closed on pick (the context menu) is detached by the
      // time the answer lands, so the global ``htmx:responseError`` toast
      // and the ``HX-Trigger`` toast never bubble to <body>: say it here.
      watchXhr(handle, d.xhr, (message) => {
        if (!form.isConnected) window.actaToast(message, "error");
      });
    });
  })();

  // ---- Task selection without per-row reactivity (S3) -------------------
  //
  // Rows used to bind ``:checked`` / ``:data-selected`` / ``:class`` to
  // ``$store.selection``, and the list rows sat inside a per-section
  // Alpine component. Every checkbox click then re-evaluated thousands of
  // expressions: 100-130 ms on 3000 tasks. Now rows are plain HTML. The
  // store paints only the rows whose state changed (``data-selected`` on
  // the row, ``checked`` on its box), ``<html>.acta-selmode`` mirrors
  // ``size > 0`` for the reveal-on-selection CSS, and one delegated click
  // handler serves every row and section checkbox.
  //
  // The pure helpers are mirrored from static_src/js/lib/selection.js
  // (tests in its ``__tests__``) — change one, change the other.
  function selectionDiff(prev, next) {
    const changed = [];
    prev.forEach((id) => {
      if (!next.has(id)) changed.push(id);
    });
    next.forEach((id) => {
      if (!prev.has(id)) changed.push(id);
    });
    return changed;
  }

  function rangeIds(orderedIds, anchorId, targetId) {
    const to = orderedIds.indexOf(targetId);
    const from = anchorId == null ? -1 : orderedIds.indexOf(anchorId);
    if (to === -1 || from === -1) return [targetId];
    const lo = Math.min(from, to);
    const hi = Math.max(from, to);
    return orderedIds.slice(lo, hi + 1);
  }

  function groupState(ids, selected) {
    let on = 0;
    for (let i = 0; i < ids.length; i++) {
      if (selected.has(ids[i])) on += 1;
    }
    if (on === 0) return "none";
    return on === ids.length ? "all" : "some";
  }

  function withIds(selected, ids, on) {
    const next = new Set(selected);
    ids.forEach((id) => {
      if (on) next.add(id);
      else next.delete(id);
    });
    return next;
  }

  const SELECTABLE_ROW = ".acta-row[data-task-id], .acta-listrow[data-task-id]";
  const ROW_CHECKBOX = ".acta-row-check, .acta-rowsel-check";

  function rowTaskId(row) {
    return Number(row.dataset.taskId);
  }

  // A filter hides the ``<li>`` around a list row, or the ``<tr>`` itself.
  // Rows parked by the table virtualiser (``data-vrow-hidden``) still count.
  function rowFilteredOut(row) {
    return (row.closest("li") || row).hasAttribute("hidden");
  }

  function paintRow(row, on) {
    if (on) row.setAttribute("data-selected", "true");
    else row.removeAttribute("data-selected");
    const box = row.querySelector(ROW_CHECKBOX);
    if (box) box.checked = on;
  }

  function sectionIds(section) {
    const ids = [];
    section.querySelectorAll(".acta-listrow[data-task-id]").forEach((row) => {
      if (!rowFilteredOut(row)) ids.push(rowTaskId(row));
    });
    return ids;
  }

  function paintSection(section, selected) {
    const box = section.querySelector(".acta-section-check");
    if (!box) return;
    const state = groupState(sectionIds(section), selected);
    box.classList.toggle("is-on", state === "all");
    box.classList.toggle("is-indet", state === "some");
    box.checked = state === "all";
  }

  // Selectable rows, as live collections. Walking them and reading one
  // attribute is ~1-6 ms on 3000 rows (the collections re-walk the 84k-node
  // page after any DOM change), so a click looks its row up in ``rowIndex``
  // instead: id -> rows, built on first use and dropped when rows are
  // added (see ``watchSelectionRows``) or when an entry has gone stale.
  const tableRows = document.getElementsByClassName("acta-row");
  const listRows = document.getElementsByClassName("acta-listrow");
  const ROW_INDEX_LIMIT = 64;
  let rowIndex = null;

  function buildRowIndex() {
    const index = new Map();
    [tableRows, listRows].forEach((rows) => {
      for (let i = 0; i < rows.length; i++) {
        const id = rows[i].getAttribute("data-task-id");
        if (id === null) continue;
        const list = index.get(id);
        if (list) list.push(rows[i]);
        else index.set(id, [rows[i]]);
      }
    });
    return index;
  }

  // Build the index while the page is idle, so the first click after a
  // load or a panel swap doesn't pay for it.
  let rowIndexWarmScheduled = false;
  function warmRowIndex() {
    if (rowIndexWarmScheduled) return;
    rowIndexWarmScheduled = true;
    const idle = window.requestIdleCallback || ((fn) => setTimeout(fn, 200));
    idle(() => {
      rowIndexWarmScheduled = false;
      if (!rowIndex) rowIndex = buildRowIndex();
    });
  }

  function indexedRows(id) {
    if (!rowIndex) rowIndex = buildRowIndex();
    const rows = rowIndex.get(id);
    if (rows && rows.every((row) => row.isConnected && row.getAttribute("data-task-id") === id)) return rows;
    rowIndex = buildRowIndex();
    return rowIndex.get(id) || [];
  }

  function paintOne(row, selected, sections) {
    const on = selected.has(rowTaskId(row));
    if (on === row.hasAttribute("data-selected")) return;
    paintRow(row, on);
    const section = row.closest("[data-list-section]");
    if (section) sections.add(section);
  }

  // Paint the rows for ``changed`` ids, or every row when ``changed`` is
  // null, then the section checkboxes above the rows that changed.
  function paintSelection(selected, changed) {
    document.documentElement.classList.toggle("acta-selmode", selected.size > 0);
    const sections = new Set();
    if (changed && changed.length <= ROW_INDEX_LIMIT) {
      changed.forEach((id) => indexedRows(String(id)).forEach((row) => paintOne(row, selected, sections)));
    } else {
      [tableRows, listRows].forEach((rows) => {
        for (let i = 0; i < rows.length; i++) {
          if (rows[i].hasAttribute("data-task-id")) paintOne(rows[i], selected, sections);
        }
      });
    }
    sections.forEach((section) => paintSection(section, selected));
  }

  function selectionStore() {
    return window.Alpine && window.Alpine.store("selection");
  }

  // Ids of the selectable rows a Shift+click ranges over: the visible rows
  // of the same table body, or of every section of the same list.
  function rangeScopeIds(row) {
    const scope = row.closest("tbody, [data-list-sections], ul");
    if (!scope) return [rowTaskId(row)];
    const ids = [];
    scope.querySelectorAll(SELECTABLE_ROW).forEach((r) => {
      if (!rowFilteredOut(r)) ids.push(rowTaskId(r));
    });
    return ids;
  }

  // Capture phase on ``document`` so the click never reaches the row: the
  // list row is an ``<a>`` with HTMX modal attributes, the table row has
  // delegated filter-chip handlers. The list boxes also prevent the default
  // (navigation); Chromium then reverts their native ``checked``, which is
  // why the list box's look keys on the row's ``data-selected`` in CSS.
  document.addEventListener(
    "click",
    (e) => {
      const box = e.target.closest && e.target.closest(".acta-row-check, .acta-rowsel-check, .acta-section-check");
      if (!box) return;
      const store = selectionStore();
      if (!store) return;
      e.stopPropagation();
      if (!box.classList.contains("acta-row-check")) e.preventDefault();
      if (box.classList.contains("acta-section-check")) {
        const section = box.closest("[data-list-section]");
        if (!section) return;
        const ids = sectionIds(section);
        store.setMany(ids, groupState(ids, store.ids) !== "all");
        return;
      }
      const row = box.closest(SELECTABLE_ROW);
      if (!row) return;
      const id = rowTaskId(row);
      if (e.shiftKey && store.anchor != null) {
        store.setMany(rangeIds(rangeScopeIds(row), store.anchor, id), !store.has(id));
      } else {
        store.toggle(id);
      }
      store.anchor = id;
    },
    true,
  );

  // Rows that arrive after the fact (HTMX panel swaps, SSE inserts) render
  // unselected, and an SSE idiomorph of a row drops ``data-selected``
  // because the server HTML has none. Re-paint both from the store.
  function watchSelectionRows() {
    const holdsRows = (node) =>
      node.nodeType === 1 &&
      (node.matches(SELECTABLE_ROW) ||
        node.getElementsByClassName("acta-row").length > 0 ||
        node.getElementsByClassName("acta-listrow").length > 0);
    const observer = new MutationObserver((records) => {
      if (rowIndex && records.some((rec) => Array.prototype.some.call(rec.addedNodes, holdsRows))) {
        rowIndex = null;
        warmRowIndex();
      }
      const store = selectionStore();
      if (!store || store.size === 0) return;
      const selected = store.ids;
      const sections = new Set();
      const repaint = (row) => {
        const on = selected.has(rowTaskId(row));
        if (on !== row.hasAttribute("data-selected")) paintRow(row, on);
        const section = row.closest("[data-list-section]");
        if (section) sections.add(section);
      };
      records.forEach((rec) => {
        if (rec.type === "attributes") {
          if (rec.target.matches && rec.target.matches(SELECTABLE_ROW)) repaint(rec.target);
          return;
        }
        rec.addedNodes.forEach((node) => {
          if (node.nodeType !== 1) return;
          if (node.matches(SELECTABLE_ROW)) repaint(node);
          else node.querySelectorAll(SELECTABLE_ROW).forEach(repaint);
        });
      });
      sections.forEach((section) => paintSection(section, selected));
    });
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["data-selected"],
    });
  }
  watchSelectionRows();
  warmRowIndex();

  // Promote chip on list rows (planned → ready → to-do …). Delegated for
  // the same reason as the checkboxes: no Alpine directive per row.
  document.addEventListener(
    "click",
    (e) => {
      const chip = e.target.closest && e.target.closest("[data-promote-status]");
      if (!chip) return;
      e.preventDefault();
      e.stopPropagation();
      window.acta.promoteTask(
        chip.dataset.promotePrefix,
        Number(chip.dataset.promoteNumber),
        chip.dataset.promoteStatus,
        Number(chip.dataset.promoteTask),
      );
    },
    true,
  );

  // One labels popover per page for the table's label-dot clusters. Each
  // cluster used to be its own Alpine component with its own hidden
  // popover; now a delegated ``mouseover`` fills and places this one
  // element from the hovered cluster's ``data-labels``. Pills are built
  // with DOM APIs, not innerHTML: a label name is whatever a person typed.
  const labelsPopover = (() => {
    let pop = null;
    let current = null;

    function element() {
      if (pop && pop.isConnected) return pop;
      pop = document.createElement("div");
      pop.className =
        "fixed z-50 max-w-xs flex flex-wrap gap-1 p-2 bg-card border border-border rounded-lg shadow-lg pointer-events-none";
      pop.hidden = true;
      document.body.appendChild(pop);
      return pop;
    }

    function fill(target, cluster) {
      let rows = [];
      try {
        rows = JSON.parse(cluster.dataset.labels || "[]");
      } catch (_) {
        rows = [];
      }
      const frag = document.createDocumentFragment();
      rows.forEach((label) => {
        const pill = document.createElement("span");
        pill.className = "acta-label-pill";
        pill.style.setProperty("--label-color", label.c);
        const dot = document.createElement("span");
        dot.className = "acta-label-pill-dot";
        dot.style.backgroundColor = label.c;
        const name = document.createElement("span");
        name.textContent = label.n;
        pill.append(dot, name);
        frag.append(pill);
      });
      target.replaceChildren(frag);
    }

    function show(cluster) {
      const el = element();
      fill(el, cluster);
      // Placement flips BELOW near the viewport top so the first rows'
      // popover doesn't clip past the sticky table header.
      const r = cluster.getBoundingClientRect();
      const above = r.top > 120;
      el.style.top = `${above ? r.top - 8 : r.bottom + 8}px`;
      el.style.left = `${r.left + r.width / 2}px`;
      el.style.transform = `translate(-50%, ${above ? "-100%" : "0"})`;
      el.hidden = false;
      current = cluster;
    }

    function hide() {
      if (pop) pop.hidden = true;
      current = null;
    }

    document.addEventListener("mouseover", (e) => {
      const cluster = e.target.closest && e.target.closest("[data-labels-cluster]");
      if (cluster === current) return;
      if (cluster) show(cluster);
      else hide();
    });
    document.addEventListener("mouseout", (e) => {
      if (current && !e.relatedTarget) hide();
    });
    window.addEventListener("acta:dismiss-popovers", hide);
    return { hide };
  })();
  window.acta.hideLabelsPopover = labelsPopover.hide;

  document.addEventListener("alpine:init", () => {
    window.Alpine.store("toasts", {
      items: [],
      push(message, level = "error", timeoutMs = 5000) {
        const id = Date.now() + Math.random();
        this.items = [...this.items, { id, message: String(message || ""), level }];
        if (timeoutMs > 0) {
          setTimeout(() => this.dismiss(id), timeoutMs);
        }
      },
      dismiss(id) {
        this.items = this.items.filter((t) => t.id !== id);
      },
      clear() {
        this.items = [];
      },
    });
    // Drain anything queued before Alpine booted.
    while (pendingToasts.length) {
      const t = pendingToasts.shift();
      window.Alpine.store("toasts").push(t.message, t.level, t.timeoutMs);
    }

    // The filter rail and its 512px panel are gone (the dock replaced
    // them), and with them every piece of state they needed: a layout
    // mode, an open section, a mobile sheet. What is left is the one
    // flag the page layout still reads.
    window.Alpine.store("filters", {
      open: true,
    });

    // Theme — four of them, picked from a menu rather than cycled:
    // light, paper, dark, midnight. Each variant rides on the base
    // theme it belongs to so Tailwind's ``dark:*`` utilities fire for
    // exactly the dark ones — ``midnight`` keeps ``dark`` on,
    // ``paper`` keeps ``light`` on, and the variant class then
    // overrides the surface CSS vars in main.css.
    // Six themes on a 2 x 3 grid: brightness x tint. The order is the
    // order the picker draws them in, light row first.
    //
    // This list and the pre-paint script in base.html are two copies of
    // the same rule, and they have to agree: the inline one runs before
    // any stylesheet so a dark-theme user never sees a white flash, and
    // this one takes over once Alpine is up. A theme added to one and
    // not the other boots in the wrong colours and corrects itself a
    // frame later, which is the flash the inline script exists to stop.
    const LIGHT_THEMES = ["light", "paper", "ash"];
    const DARK_THEMES = ["dark", "midnight", "dusk"];
    const THEMES = [...LIGHT_THEMES, ...DARK_THEMES];
    //: Themes tried and dropped, mapped to what replaced them. Someone
    //: who picked one still has it in ``localStorage``.
    const RETIRED_THEMES = { mist: "ash", sage: "ash", lilac: "ash" };
    function currentThemeFromDom() {
      const cls = document.documentElement.classList;
      // Variants before their base: each one also carries ``light`` or
      // ``dark``, so testing the base first would always win.
      const variant = THEMES.find((t) => t !== "light" && t !== "dark" && cls.contains(t));
      if (variant) return variant;
      return cls.contains("light") ? "light" : "dark";
    }
    function applyTheme(theme) {
      const cls = document.documentElement.classList;
      cls.remove(...THEMES);
      // The base class stays on for the variants: ``dark:*`` utilities
      // (badge backgrounds, status pills) key off it, and the variant
      // class only re-declares surface tokens on top.
      cls.add(LIGHT_THEMES.includes(theme) ? "light" : "dark");
      if (theme !== "light" && theme !== "dark") cls.add(theme);
    }
    window.Alpine.store("theme", {
      current: currentThemeFromDom(),
      options: THEMES,
      lightThemes: LIGHT_THEMES,
      darkThemes: DARK_THEMES,
      set(theme) {
        theme = RETIRED_THEMES[theme] || theme;
        if (!THEMES.includes(theme)) return;
        this.current = theme;
        applyTheme(theme);
        localStorage.setItem("acta:theme", theme);
      },
      // Kept so a keyboard path or an old binding still advances the
      // list; the topbar uses the menu and calls ``set`` directly.
      toggle() {
        const idx = THEMES.indexOf(this.current);
        this.set(THEMES[(idx + 1) % THEMES.length]);
      },
    });

    // Main app sidebar (left nav). Stored as a single boolean —
    // ``acta:sidebar_open=false`` collapses the sidebar into a thin
    // re-open button in the topbar; default true.
    window.Alpine.store("sidebar", {
      open: localStorage.getItem("acta:sidebar_open") !== "false",
      toggle() {
        this.open = !this.open;
        localStorage.setItem("acta:sidebar_open", this.open);
      },
    });

    // Mobile slide-in drawer for the sidebar nav on viewports below
    // ``md:`` (< 768 px). The desktop sidebar (``$store.sidebar``)
    // is hidden by the responsive transform; this drawer overlays
    // the same aside as a fixed left panel with a backdrop. State
    // is NOT persisted — the drawer always starts closed on load
    // and on every navigation (htmx swap or full reload closes it).
    window.Alpine.store("mobileDrawer", {
      open: false,
      close() {
        this.open = false;
      },
    });

    // Kanban-column collapsed/expanded state. Each entry is a status
    // key (``planned`` / ``to-do`` / …) the user has chosen to fold
    // into a narrow vertical strip. Persisted as a JSON array so the
    // preference survives navigations and project switches. First-
    // time visitors get ``planned`` folded by default — it's typically
    // a long tail of speculative tasks that distracts from active work.
    const rawCollapsed = localStorage.getItem("acta:kanban_collapsed");
    let collapsed;
    if (rawCollapsed === null) {
      collapsed = ["planned"];
    } else {
      try {
        const parsed = JSON.parse(rawCollapsed);
        collapsed = Array.isArray(parsed) ? parsed : [];
      } catch (_) {
        collapsed = [];
      }
    }
    // Current view mode (kanban / table). Read from the
    // ``acta_view_mode`` cookie which the server resets on every
    // page-level render of AllTasksView / ProjectDetailView. The
    // view toggle in ``_view_panel.html`` calls ``set(...)`` so the
    // sidebar (Status section in particular) re-evaluates without
    // waiting for a full page reload.
    const VIEW_MODES = new Set(["overview", "kanban", "table", "list", "timeline", "plan", "graph", "backlog", "archive"]);
    function readViewModeCookie() {
      const m = document.cookie.match(/(?:^|;\s*)acta_view_mode=([^;]+)/);
      const value = m ? m[1] : "";
      return VIEW_MODES.has(value) ? value : "kanban";
    }
    window.Alpine.store("viewMode", {
      current: readViewModeCookie(),
      set(value) {
        if (!VIEW_MODES.has(value)) return;
        this.current = value;
        // Client-side tab toggles ``history.pushState`` instead of
        // hitting the server, so we mirror the cookie write the server
        // would have made on a full render. Without it, navigating to
        // another project after toggling here would fall back to the
        // previously-server-rendered view.
        const oneYear = 60 * 60 * 24 * 365;
        document.cookie = `acta_view_mode=${value}; path=/; max-age=${oneYear}; samesite=Lax`;
        // Entering kanban: drop any active status filter (BOARD-10). Kanban
        // columns already ARE the statuses, so a status filter would leave
        // most columns empty — and the Status sidebar section is hidden here,
        // so the user couldn't clear it. Only status/xstatus reset; every
        // other active filter stays. Done SYNCHRONOUSLY (no requestSubmit):
        // ``loadPanel`` below reads ``window.location`` to fetch the kanban
        // slot, so the URL must already be status-free or the panel loads
        // filtered and the other-status cards go missing until a reload.
        if (value === "kanban") {
          const form = document.getElementById("filter-form");
          const fd = form ? new FormData(form) : null;
          if (fd && fd.getAll("status").length + fd.getAll("xstatus").length > 0) {
            window.dispatchEvent(new CustomEvent("acta:filter-reset-status"));
            const u = new URL(window.location.href);
            u.searchParams.delete("status");
            u.searchParams.delete("xstatus");
            history.replaceState({}, "", u.pathname + u.search);
            // Force a clean reload of the kanban slot (it may be cached from a
            // prior, status-filtered visit).
            const slot = document.querySelector('[data-panel-slot="kanban"]');
            if (slot) slot.replaceChildren();
          }
        }
        // Lazy panels (list / timeline) fill on first paint, but a slow
        // or missed initial fetch can leave the slot empty — the user
        // then switches to that tab and sees nothing. Retrigger the load
        // for any still-empty slot now that they're looking at it.
        if (window.actaLoadPanels) window.actaLoadPanels();
        // The "Show archived" toggle is pinned ON in archive mode and
        // reverts to the user's choice outside it — both transitions
        // change ``show_archived`` in the form, so re-run the client-side
        // filter pass on the next tick (Alpine binds the new value first).
        if (window.actaApplyFilters) {
          queueMicrotask(window.actaApplyFilters);
        }
      },
      // Re-read the server-set cookie after every HTMX boost. The
      // sidebar persists across navigations, so this store survives —
      // but the cookie was reset by AllTasksView / MyWorkView (which
      // disallow ``overview``). Without this sync the store keeps the
      // pre-navigation value (e.g. ``overview`` from a project page),
      // every tab's ``x-show`` resolves false, and the user lands on
      // an empty page.
      syncFromCookie() {
        this.current = readViewModeCookie();
      },
    });
    document.body.addEventListener("htmx:afterSettle", () => {
      window.Alpine.store("viewMode").syncFromCookie();
    });

    // Cross-page task selection for bulk operations. Holds task ids
    // currently selected via the row checkboxes. Reset on every full-page
    // navigation (Alpine boots fresh) — this is deliberate: the selection
    // is a transient editing intent, not a persisted preference. The
    // action bar renders when ``size > 0``.
    //
    // Only page-level widgets (bulk bar, bulk menu, the table's master
    // checkbox) bind to this store. Rows don't: every change goes through
    // ``_commit``, which paints just the rows that changed (see
    // ``paintSelection`` above). Sets are not reactive in Alpine 3, so
    // ``_commit`` also swaps the reference for the ``size`` bindings.
    window.Alpine.store("selection", {
      ids: new Set(),
      anchor: null,
      has(id) {
        return this.ids.has(id);
      },
      toggle(id) {
        this.setMany([id], !this.ids.has(id));
      },
      add(id) {
        this.setMany([id], true);
      },
      setMany(ids, on) {
        this._commit(withIds(window.Alpine.raw(this.ids), ids, on));
      },
      clear() {
        this.anchor = null;
        this._commit(new Set());
      },
      get size() {
        return this.ids.size;
      },
      // Toggle every row under ``container``. If all are already selected,
      // clear them; otherwise add the missing ones.
      toggleAll(container) {
        const rows = container ? container.querySelectorAll("[data-task-id]") : [];
        if (!rows.length) return;
        const ids = [...rows].map((r) => Number(r.dataset.taskId)).filter(Number.isFinite);
        this.setMany(ids, groupState(ids, window.Alpine.raw(this.ids)) !== "all");
      },
      // Kept for callers that mutate ``ids`` in place: repaint every row.
      _tick() {
        const next = new Set(window.Alpine.raw(this.ids));
        this.ids = next;
        paintSelection(next, null);
      },
      _commit(next) {
        const prev = window.Alpine.raw(this.ids);
        const changed = selectionDiff(prev, next);
        if (!changed.length) return;
        this.ids = next;
        paintSelection(next, changed);
      },
    });

    // Bulk drivers hitting ``/api/v1/tasks/bulk/`` for every selected id.
    // Used by the floating action bar AND the bulk context menu (right-
    // click on a selected task). The endpoint contract is in
    // docs/decisions/0012-bulk-operations.md. On success we clear the
    // selection and fire ``acta:bulk-changed``; page panels listen via
    // ``hx-trigger`` and refetch their fragment, so the board reflects the
    // change without a full reload / SSE reconnect. A single event only —
    // panels that also listened for the legacy ``acta:bulk-archived`` were
    // refetching twice (one bulk action → two fragment swaps → visible
    // double flicker).
    function csrfToken() {
      const m = document.cookie.match(/csrftoken=([^;]+)/);
      return m ? decodeURIComponent(m[1]) : "";
    }
    async function bulkRequest(method, body, failLabel, opts) {
      const store = window.Alpine.store("selection");
      if (!store || store.size === 0) return false;
      const ids = [...store.ids];
      const resp = await fetch("/api/v1/tasks/bulk/", {
        method,
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken() },
        body: JSON.stringify({ ids, ...body }),
      });
      if (resp.ok) {
        // Keep the selection for repeatable actions (e.g. toggling several
        // labels in a row); otherwise the operation is terminal and we
        // clear it so the bulk bar / menu dismiss.
        if (!(opts && opts.keepSelection)) store.clear();
        document.body.dispatchEvent(new CustomEvent("acta:bulk-changed", { bubbles: true }));
        return true;
      }
      let detail = "";
      try {
        const data = await resp.json();
        detail = data.detail || JSON.stringify(data);
      } catch (_) {
        detail = resp.statusText;
      }
      window.actaToast(failLabel + ": " + detail, "error");
      return false;
    }
    // Apply a field map (e.g. ``{status: 'done'}``, ``{archived: true}``,
    // ``{labels_add: [3]}``) to every selected task. Pass
    // ``{keepSelection: true}`` to leave the selection intact (labels).
    window.actaBulkPatch = (updates, opts) => bulkRequest("PATCH", { updates }, "Bulk update failed", opts);
    // Hard-delete every selected task.
    window.actaBulkDelete = () => bulkRequest("DELETE", {}, "Bulk delete failed");
    window.actaBulkArchive = () => window.actaBulkPatch({ archived: true });

    // ``collapsed`` is a plain object keyed by status, not a ``Set``.
    // Alpine 3's reactivity tracks plain-property reads + writes through
    // its Proxy reliably; ``Set`` methods (``.has`` / ``.add`` / ``.delete``)
    // are NOT reliably reactive — the same gotcha the ``selection`` store
    // works around by swapping the reference in ``_commit``. With a Set, the
    // column body's ``x-show="!$store.kanban.isCollapsed(...)"`` re-
    // evaluated transiently with stale state after card SSE swaps,
    // unhiding collapsed columns until the next event corrected it.
    window.Alpine.store("kanban", {
      collapsed: Object.fromEntries(collapsed.map((k) => [k, true])),
      isCollapsed(key) {
        return this.collapsed[key] === true;
      },
      toggle(key) {
        if (this.collapsed[key]) {
          delete this.collapsed[key];
        } else {
          this.collapsed[key] = true;
        }
        try {
          localStorage.setItem(
            "acta:kanban_collapsed",
            JSON.stringify(Object.keys(this.collapsed)),
          );
        } catch (_) {
          /* localStorage full / disabled — preference is session-only */
        }
      },
    });
  });
})();

/**
 * Filter dock — the floating bar that replaced the rail and the panel.
 *
 * Holds the whole filter state and projects it into hidden inputs under
 * the old names, so everything that reads ``#filter-form`` — the query
 * string, ``readFilterState`` below, the relationship graph, the facet
 * endpoint — keeps reading what it always read. See
 * ``templates/web/_filter_dock.html``.
 */
window.actaFilterDock = function actaFilterDock() {
  return {
    fields: [],
    q: "",
    date: { field: "", after: "", before: "" },
    toggles: {},
    open: null,
    search: "",
    op: "in",
    expanded: false,
    sprite: "",
    popLeft: 0,
    CHIP_LIMIT: 4,

    init() {
      // Captured here because ``$el`` inside an ``x-for`` is the row, not
      // the component root that carries the attribute.
      this.sprite = this.$el.dataset.sprite || "";
      const payload = document.getElementById("filter-dock-data");
      const data = payload ? JSON.parse(payload.textContent) : null;
      if (!data) return;
      this.fields = data.fields || [];
      this.q = data.q || "";
      this.date = data.date || this.date;
      this.toggles = data.toggles || {};
      // A date preset is stored as the field/after/before triple, so the
      // chip has to be recognised on the way back in.
      // ``date_field`` alone means nothing — it is a select that always
      // has a value. Only an actual range is an active filter.
      const preset = this.fields.find((f) => f.key === "date");
      if (preset && this.date.field && (this.date.after || this.date.before)) {
        const match = preset.options.find((o) => o.field === this.date.field);
        if (match) match.in = true;
      }
      // Reset wipes the chips without a reload, same event the old
      // sidebar listened for.
      window.addEventListener("acta:filter-reset", () => this.clearAll({ submit: false }));
      window.addEventListener("keydown", (e) => this.hotkey(e));
    },

    icon(name) {
      return `<svg viewBox="0 0 24 24" aria-hidden="true"><use href="${this.sprite}#lu-${name}"></use></svg>`;
    },

    // ---- chips ----------------------------------------------------------

    get chips() {
      const out = [];
      this.fields.forEach((f) => {
        ["in", "ex"].forEach((side) => {
          const picked = f.options.filter((o) => o[side]);
          if (!picked.length) return;
          out.push({
            key: `${f.key}:${side}`,
            field: f.key,
            icon: f.icon,
            ex: side === "ex",
            label: f.name + (side === "ex" ? " ✕" : ""),
            text: picked.map((o) => o.n).join(", "),
            side: side,
          });
        });
      });
      Object.entries({
        show_backlog: "Backlog",
        show_archived: "Archived",
        show_my_projects: "My projects",
      }).forEach(([key, name]) => {
        if (!this.toggles[key]) return;
        out.push({ key: key, field: null, scope: key, icon: "eye", ex: false, label: name, text: "shown" });
      });
      return out;
    },

    get shownChips() {
      return this.expanded ? this.chips : this.chips.slice(0, this.CHIP_LIMIT);
    },

    get hiddenCount() {
      return this.expanded ? 0 : Math.max(0, this.chips.length - this.CHIP_LIMIT);
    },

    // Any scope switch that is on, so the Display button can say so
    // without opening it.
    get scopeOn() {
      return ["show_backlog", "show_archived", "show_my_projects"].some((k) => this.toggles[k]);
    },

    get countText() {
      // Same markers the row matcher walks: a task element carries both
      // ``data-task-id`` and the filter attrs.
      const rows = document.querySelectorAll("[data-task-id][data-status]");
      let shown = 0;
      rows.forEach((row) => {
        const target = row.closest("li") || row.closest("tr") || row;
        if (!target.hasAttribute("hidden")) shown += 1;
      });
      const total = rows.length;
      if (!total) return "";
      // The Epics tab filters epics, not tasks; the noun rides on the
      // dock element so the count does not misname what it counted.
      const noun = this.$root.dataset.dockNoun || "tasks";
      // "N of M" whenever anything is hidden, not only when a chip did
      // the hiding: the scope toggles hide rows too, and the epic board
      // renders its archived members for exactly that reason.
      return shown === total ? `${total} ${noun}` : `${shown} of ${total}`;
    },

    get suggestions() {
      if (this.chips.length) return [];
      return [
        { key: "not-done", icon: "circle-dashed", name: "Not done", field: "status", exclude: ["done", "cancelled"] },
        { key: "due-week", icon: "calendar-clock", name: "Due this week", field: "date", value: "due-week" },
        { key: "urgent", icon: "chevrons-up", name: "Urgent", field: "priority", value: "1" },
        // Only for axes this page actually offers: the Epics tab drops
        // status, priority and date, and a shortcut to a filter that does
        // not exist there would do nothing twice over.
      ].filter((s) => this.fields.some((f) => f.key === s.field));
    },

    // ---- popovers -------------------------------------------------------

    get openedField() {
      return this.fields.find((f) => f.key === this.open) || null;
    },

    get matchingFields() {
      const q = this.search.trim().toLowerCase();
      return this.visibleFields.filter((f) => !q || f.name.toLowerCase().includes(q));
    },

    // Kanban columns already group by status, so offering it here would
    // be a filter that empties the board people are looking at.
    get visibleFields() {
      const kanban = window.Alpine && window.Alpine.store("viewMode")
        ? window.Alpine.store("viewMode").current === "kanban"
        : false;
      return this.fields.filter((f) => !(kanban && f.key === "status"));
    },

    get matchingOptions() {
      const field = this.openedField;
      if (!field) return [];
      const q = this.search.trim().toLowerCase();
      let options = field.options;
      // Backlog statuses are not on the board unless the scope toggle is
      // on, so filtering by them would quietly match nothing.
      if (field.key === "status" && !this.toggles.show_backlog) {
        options = options.filter((o) => !o.backlog);
      }
      return options.filter((o) => !q || o.n.toLowerCase().includes(q));
    },

    openFields(anchor) {
      this.open = "fields";
      this.search = "";
      this.anchorAt(anchor, 240);
      this.$nextTick(() => this.$refs.fieldSearch && this.$refs.fieldSearch.focus());
    },

    openField(key, anchor) {
      if (!key) return;
      this.open = key;
      this.search = "";
      this.op = "in";
      this.anchorAt(anchor, 260);
    },

    // A menu belongs over the thing that opened it. Measured against the
    // dock rather than the page, because that is what the popover is
    // positioned inside, and clamped so a chip near the right edge does
    // not push its menu off the screen.
    anchorAt(el, width) {
      if (!el || window.innerWidth < 768) {
        this.popLeft = 0;
        return;
      }
      const wrap = this.$root.getBoundingClientRect();
      const rect = el.getBoundingClientRect();
      const min = 8 - wrap.left;
      const max = window.innerWidth - width - 8 - wrap.left;
      this.popLeft = Math.round(Math.max(min, Math.min(rect.left - wrap.left, max)));
    },

    close() {
      this.open = null;
      this.search = "";
    },

    pickFirstField() {
      const first = this.matchingFields[0];
      if (first) this.openField(first.key);
    },

    // ---- writing --------------------------------------------------------

    pick(field, option, side) {
      if (field.key === "date") {
        this.applyDate(field, option);
        return;
      }
      const other = side === "in" ? "ex" : "in";
      const was = option[side];
      if (field.single) field.options.forEach((o) => { o.in = false; o.ex = false; });
      option[side] = !was;
      if (option[side]) option[other] = false;
      this.submit();
    },

    applyDate(field, option) {
      const was = option.in;
      field.options.forEach((o) => { o.in = false; });
      if (was) {
        this.date = { field: "", after: "", before: "" };
      } else {
        option.in = true;
        const today = new Date();
        const iso = (d) => d.toISOString().slice(0, 10);
        const shift = (days) => { const d = new Date(today); d.setDate(d.getDate() + days); return iso(d); };
        this.date = { field: option.field, after: "", before: "" };
        if (option.days == null) this.date.before = iso(today);
        else if (option.ahead) { this.date.after = iso(today); this.date.before = shift(option.days); }
        else this.date.after = shift(-option.days);
      }
      this.submit();
    },

    applySuggestion(s) {
      const field = this.fields.find((f) => f.key === s.field);
      if (!field) return;
      if (s.exclude) s.exclude.forEach((v) => { const o = field.options.find((x) => x.v === v); if (o) o.ex = true; });
      else {
        const o = field.options.find((x) => x.v === s.value);
        if (!o) return;
        if (field.key === "date") { this.applyDate(field, o); return; }
        o.in = true;
      }
      this.submit();
    },

    dropChip(chip) {
      if (chip.scope) {
        this.toggles[chip.scope] = false;
        this.submit();
        return;
      }
      const field = this.fields.find((f) => f.key === chip.field);
      if (!field) return;
      field.options.forEach((o) => { o[chip.side] = false; });
      if (field.key === "date") this.date = { field: "", after: "", before: "" };
      this.submit();
    },

    clearField(field) {
      field.options.forEach((o) => { o.in = false; o.ex = false; });
      if (field.key === "date") this.date = { field: "", after: "", before: "" };
      this.submit();
    },

    fieldActive(field) {
      return field.options.some((o) => o.in || o.ex);
    },

    toggleScope(key) {
      this.toggles[key] = !this.toggles[key];
      this.submit();
    },

    // The Plan tree's columns live under one key, so they get their own
    // toggle rather than a second meaning for ``toggleScope``.
    togglePlanColumn(key) {
      this.toggles.plan_columns[key] = !this.toggles.plan_columns[key];
      this.submit();
    },

    clearAll(options) {
      this.fields.forEach((f) => f.options.forEach((o) => { o.in = false; o.ex = false; }));
      this.date = { field: "", after: "", before: "" };
      this.q = "";
      Object.keys(this.toggles).forEach((k) => {
        if (k.startsWith("show_")) this.toggles[k] = false;
      });
      this.expanded = false;
      if (!options || options.submit !== false) this.submit();
    },

    // The inputs are a projection of the state above, so they have to be
    // in the DOM before the form is read — hence the tick.
    submit() {
      this.$nextTick(() => {
        const form = document.getElementById("filter-form");
        if (form) form.requestSubmit();
      });
    },

    get inputs() {
      const out = [];
      this.fields.forEach((f) => {
        if (f.key === "date") return;
        f.options.forEach((o) => {
          if (o.in) out.push({ key: `${f.key}:${o.v}`, name: f.key, value: o.v, field: f.key });
          else if (o.ex) out.push({ key: `x${f.key}:${o.v}`, name: `x${f.key}`, value: o.v, field: f.key });
        });
      });
      return out;
    },

    hotkey(e) {
      const tag = (e.target.tagName || "").toLowerCase();
      const typing = tag === "input" || tag === "textarea" || e.target.isContentEditable;
      if (e.key === "Escape" && this.open) {
        this.close();
        return;
      }
      if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "F") {
        e.preventDefault();
        this.clearAll();
      } else if (e.key === "f") {
        e.preventDefault();
        this.openFields();
      }
    },
  };
};

// The epic page's details panel. A store rather than component state
// because the toggle lives in the topbar and the panel in the main
// column, which are siblings in the page shell, not in one subtree.
document.addEventListener("alpine:init", () => {
  window.Alpine.store("epicPanel", {
    open: false,
  });

  // The Epics tab's drawer: the same panel, reached from the list. The
  // fragment is fetched on open rather than rendered with the page — a
  // panel is a whole task payload, and a list of forty epics must not
  // pay for forty of them to show one.
  window.Alpine.store("epicDrawer", {
    url: "",
    open(url) {
      this.url = url;
      const body = document.querySelector("[data-epic-drawer-body]");
      if (!body || !window.htmx) return;
      window.htmx.ajax("GET", url, { target: body, swap: "innerHTML" });
    },
    close() {
      this.url = "";
    },
  });
});

/**
 * Create-task dialog — two columns, content left and a property rail
 * right (design "Create Task Rethink", artboard 1a), so the dialog and
 * the task page read as one interface.
 *
 * Holds every field's state and projects it into hidden inputs under the
 * names the POST handler already parses, the same way the filter dock
 * sits over ``#filter-form``. Nothing server-side knows the selects are
 * gone. The options come from ``build_create_task_data`` as one JSON
 * payload — eleven rows of members and labels as markup would be most of
 * the dialog's weight, nearly all of it never opened.
 *
 * Lives on the modal root, which the shell requires to expose
 * ``close()``, and survives the no-projects guard panel (empty payload,
 * close still works).
 */
window.actaCreateTask = function actaCreateTask() {
  return {
    fields: [],
    projects: [],
    project: null,
    sprite: "",
    url: "",
    open: null,
    search: "",
    coords: { top: 0, left: 0, width: 0 },
    dropUp: false,
    files: [],
    openAfter: false,
    again: false,
    text: {},
    searchUrl: "",
    linkKind: "blocked_by",
    results: [],
    searching: false,
    searchSeq: 0,

    init() {
      this.openAfter = localStorage.getItem("acta:open_after_create") === "1";
      const payload = document.getElementById("create-task-data");
      const data = payload ? JSON.parse(payload.textContent) : null;
      if (data) {
        this.fields = data.fields || [];
        this.projects = data.projects || [];
        this.project = data.project || null;
        this.sprite = data.sprite || "";
        this.url = data.url || "";
        this.text = data.text || {};
        this.searchUrl = data.search_url || "";
      }
      // A ``File`` does not fit in a querystring, so the picked files are
      // parked on ``window`` for the duration of the project-change swap
      // and picked back up here. Only that swap stashes them: on submit
      // the dialog closes for good and a leftover stash would resurface
      // in the next task's form.
      this.files = window.__actaCreateTaskFiles || [];
      delete window.__actaCreateTaskFiles;
      this.$nextTick(() => this.syncFiles());
      this.onKey = (e) => this.hotkey(e);
      window.addEventListener("keydown", this.onKey);
      this.onScroll = (e) => {
        if (!this.open) return;
        if (this.$refs.pop && this.$refs.pop.contains(e.target)) return;
        this.closePop();
      };
      document.addEventListener("scroll", this.onScroll, true);
    },

    destroy() {
      window.removeEventListener("keydown", this.onKey);
      document.removeEventListener("scroll", this.onScroll, true);
    },

    // The shell's × button and its Escape handler both call ``close()``,
    // so it means "back out of one thing": the open popover if there is
    // one, otherwise the dialog itself.
    close() {
      if (this.open) {
        this.closePop();
        return;
      }
      this.dismiss();
    },

    closePop() {
      this.open = null;
      this.search = "";
    },

    dismiss() {
      const root = document.getElementById("modal-root");
      if (root) root.innerHTML = "";
    },

    icon(name) {
      return `<svg viewBox="0 0 24 24" aria-hidden="true"><use href="${this.sprite}#lu-${name}"></use></svg>`;
    },

    // ---- rail rows ------------------------------------------------------

    field(key) {
      return this.fields.find((f) => f.key === key) || null;
    },

    get openedField() {
      return this.fields.find((f) => f.key === this.open) || null;
    },

    // The "empty" option is the one that means nothing is picked ("No
    // size", "Unassigned"), so a field holding it reads as unset and the
    // row says "Add" rather than naming the absence.
    picked(field) {
      return field.options ? field.options.filter((o) => o.on && !o.empty) : [];
    },

    isSet(field) {
      if (field.date) return !!field.value;
      if (field.task) return !!field.value;
      if (field.links) return (field.value || []).length > 0;
      return this.picked(field).length > 0;
    },

    valueText(field) {
      if (field.date) return field.value ? this.dateLabel(field.value) : "";
      if (field.task) return field.value ? `${field.value.slug} ${field.value.n}` : "";
      // The row names the kinds rather than the tasks: three slugs do not
      // fit, and "blocked by 2 · related 1" is what a person is checking.
      if (field.links) {
        const links = field.value || [];
        // One link reads better as itself; several only fit as counts.
        if (links.length === 1) return `${this.kindName(field, links[0].kind).toLowerCase()} ${links[0].slug}`;
        const by = {};
        links.forEach((l) => { by[l.kind] = (by[l.kind] || 0) + 1; });
        return (field.kinds || [])
          .filter((k) => by[k.v])
          .map((k) => `${k.n.toLowerCase()} ${by[k.v]}`)
          .join(" · ");
      }
      const on = this.picked(field);
      return on.map((o) => o.n).join(", ");
    },

    // Whatever marker the first picked option carries — a status dot, a
    // label colour, an avatar — so the row looks like the task page's.
    marker(field) {
      // A frozen row states a rule rather than a value, so it shows no
      // dot or avatar for a pick that will not survive the save.
      if (this.frozen(field)) return null;
      if (field.task) return field.value || null;
      if (field.links) return null;
      return this.picked(field)[0] || null;
    },

    // A task born in the backlog carries no cycle whatever the form says
    // (``apply_cycle_policy`` has the last word), so the row states the
    // rule instead of offering a pick that would be silently dropped.
    get inBacklog() {
      const status = this.field("status");
      const on = status ? status.options.find((o) => o.on) : null;
      return !!on && (on.v === "planned" || on.v === "ready");
    },

    frozen(field) {
      return field.key === "cycle" && this.inBacklog;
    },

    // ---- popovers -------------------------------------------------------

    // ``position: fixed`` from the trigger rect, so neither the left
    // column's own scroll container nor the rail can clip the popover.
    openAt(key, el, width) {
      if (this.open === key) {
        this.closePop();
        return;
      }
      this.open = key;
      this.search = "";
      if (el) {
        const w = width || 300;
        const r = el.getBoundingClientRect();
        this.dropUp = window.innerHeight - r.bottom < 340;
        // Phone: the popover spans the viewport minus a gutter, so there
        // is nothing to anchor and nothing to clamp.
        const left = window.innerWidth < 640 ? 8 : Math.max(8, Math.min(r.left, window.innerWidth - w - 8));
        this.coords = {
          left: Math.round(left),
          top: Math.round(r.bottom + 4),
          bottom: Math.round(window.innerHeight - r.top + 4),
          width: Math.round(r.width),
        };
      }
      // Queried rather than taken from ``$refs``: the popovers are
      // teleported to <body>, and a ref inside a teleport does not come
      // back on the component that owns it. The frame is not optional
      // either — ``x-show`` on the teleported layer has not written
      // ``display`` yet at ``$nextTick``, and focus on a hidden input is
      // a silent no-op.
      const which = key === "project" ? "project" : "field";
      this.$nextTick(() => requestAnimationFrame(() => {
        const box = document.querySelector(`[data-ctm-search="${which}"]`);
        if (box && box.offsetParent) box.focus();
      }));
    },

    openField(field, el) {
      if (this.frozen(field)) return;
      this.openAt(field.key, el, field.task || field.links ? 360 : 300);
      if (field.task || field.links) {
        this.results = [];
        // The first kind in the payload is the default, so the order the
        // server lists them in is the only place that decides.
        if (field.links && field.kinds && field.kinds.length) this.linkKind = field.kinds[0].v;
        this.searchTasks(field);
      }
    },

    get matchingOptions() {
      const field = this.openedField;
      if (!field || !field.options) return [];
      const q = this.search.trim().toLowerCase();
      return field.options.filter((o) => !q || o.n.toLowerCase().includes(q));
    },

    get matchingProjects() {
      const q = this.search.trim().toLowerCase();
      return this.projects
        .map((g) => ({
          n: g.n,
          items: g.items.filter(
            (p) => !q || p.n.toLowerCase().includes(q) || p.slug.toLowerCase().includes(q),
          ),
        }))
        .filter((g) => g.items.length);
    },

    // ---- writing --------------------------------------------------------

    pick(field, option) {
      if (field.multi) {
        option.on = !option.on;
        return;
      }
      const was = option.on;
      const empty = field.options.find((o) => o.empty);
      field.options.forEach((o) => { o.on = false; });
      // Clicking the current pick clears a field that has an empty state;
      // status has none, so it keeps what it had.
      if (was && empty && !option.empty) empty.on = true;
      else option.on = true;
      this.closePop();
    },

    // The suggestion chips under the title apply a value through the rail
    // rather than writing a field of their own, so one writer stays one
    // writer and the chip can read its own state back.
    pickValue(key, value) {
      const field = this.field(key);
      if (!field || !field.options) return;
      const option = field.options.find((o) => o.v === String(value));
      if (option) this.pick(field, option);
    },

    isPicked(key, value) {
      const field = this.field(key);
      if (!field || !field.options) return false;
      const option = field.options.find((o) => o.v === String(value));
      return !!(option && option.on);
    },

    clearField(field) {
      if (field.date) {
        field.value = "";
        this.closePop();
        return;
      }
      if (field.task) {
        field.value = null;
        this.closePop();
        return;
      }
      if (field.links) {
        field.value = [];
        this.closePop();
        return;
      }
      field.options.forEach((o) => { o.on = !!o.empty; });
      this.closePop();
    },

    clearable(field) {
      if (field.clear === false) return false;
      return this.isSet(field);
    },

    // A label group is a header on the first of its labels, so the
    // filtered list carries one header per run rather than one per row.
    groupHead(i) {
      const list = this.matchingOptions;
      const g = list[i] && list[i].g;
      if (!g) return "";
      const prev = i > 0 ? list[i - 1].g : "";
      return g === prev ? "" : g;
    },

    // ---- task pickers ---------------------------------------------------

    // Parent and Links search the server: a project holds more tasks than
    // a payload should carry. An empty box asks for the tasks that read
    // like the title being typed, so the picker opens with candidates.
    async searchTasks(field) {
      if (!this.searchUrl) return;
      const seq = ++this.searchSeq;
      const title = document.querySelector("#create-task-form [name=title]");
      const params = new URLSearchParams({
        project: this.project ? this.project.v : "",
        kind: field.key,
        q: this.search.trim(),
        title: title ? title.value : "",
      });
      this.searching = true;
      try {
        const resp = await fetch(`${this.searchUrl}?${params}`, {
          headers: { "X-Requested-With": "XMLHttpRequest" },
          credentials: "same-origin",
        });
        const data = await resp.json();
        if (seq !== this.searchSeq) return; // a later keystroke won
        this.results = data.results || [];
      } catch (err) {
        if (seq === this.searchSeq) this.results = [];
      } finally {
        if (seq === this.searchSeq) this.searching = false;
      }
    },

    // Already picked, or the parent — either way it is not a candidate.
    takenSlugs(field) {
      if (field.task) return field.value ? [field.value.v] : [];
      return (field.value || []).map((l) => l.v);
    },

    get openResults() {
      const field = this.openedField;
      if (!field) return [];
      const taken = this.takenSlugs(field);
      return this.results.filter((r) => !taken.includes(r.v));
    },

    pickTask(field, row) {
      if (field.task) {
        field.value = row;
        this.closePop();
        return;
      }
      field.value = [...(field.value || []), { ...row, kind: this.linkKind }];
      // The box stays open: adding links comes in runs, and the search
      // term that found one usually finds the next.
      this.search = "";
      this.searchTasks(field);
    },

    dropLink(field, row) {
      field.value = (field.value || []).filter((l) => l.v !== row.v);
    },

    kindName(field, kind) {
      const found = (field.kinds || []).find((k) => k.v === kind);
      return found ? found.n : kind;
    },

    // ---- dates ----------------------------------------------------------

    iso(d) {
      const m = String(d.getMonth() + 1).padStart(2, "0");
      const day = String(d.getDate()).padStart(2, "0");
      return `${d.getFullYear()}-${m}-${day}`;
    },

    dateLabel(value) {
      const [y, m, d] = String(value).split("-").map(Number);
      if (!y || !m || !d) return value;
      return new Date(y, m - 1, d).toLocaleDateString(undefined, {
        month: "short",
        day: "numeric",
        year: "numeric",
      });
    },

    setDue(value) {
      const field = this.field("due");
      if (field) field.value = value;
    },

    duePreset(key) {
      if (key === "clear") {
        this.setDue("");
        this.closePop();
        return;
      }
      const d = new Date();
      if (key === "tomorrow") d.setDate(d.getDate() + 1);
      else if (key === "friday") d.setDate(d.getDate() + ((5 - d.getDay() + 7) % 7 || 7));
      else if (key === "week") d.setDate(d.getDate() + 7);
      this.setDue(this.iso(d));
      this.closePop();
    },

    // ---- project --------------------------------------------------------

    // Members, labels and cycles all belong to the picked project's
    // workspace, so a switch re-renders the whole dialog server-side.
    // The hidden element with ``hx-include`` carries every other field
    // through that round trip, exactly as the old ``<select>`` did.
    chooseProject(item) {
      this.project = item;
      this.closePop();
      window.__actaCreateTaskFiles = this.files;
      this.$nextTick(() => {
        document.body.dispatchEvent(new CustomEvent("acta:reproject", { bubbles: true }));
      });
    },

    // ---- files ----------------------------------------------------------

    addFiles(list) {
      for (const f of list) this.files.push(f);
      this.syncFiles();
    },

    removeFile(i) {
      this.files.splice(i, 1);
      this.syncFiles();
    },

    // A file input's own FileList is read-only, so the chips are the
    // source of truth and get written back through a DataTransfer.
    syncFiles() {
      if (!this.$refs.fileInput) return;
      const dt = new DataTransfer();
      this.files.forEach((f) => dt.items.add(f));
      this.$refs.fileInput.files = dt.files;
    },

    // ---- submit ---------------------------------------------------------

    toggleOpenAfter() {
      this.openAfter = !this.openAfter;
      localStorage.setItem("acta:open_after_create", this.openAfter ? "1" : "0");
    },

    create(next) {
      const form = document.getElementById("create-task-form");
      if (!form) return;
      this.again = !!next;
      // ``open_after_create`` is bound to ``again``, so the input has to
      // be written before the form is read.
      this.$nextTick(() => form.requestSubmit());
    },

    // ``acta:task-created`` fires once the POST reports success. Normally
    // that closes the dialog; after ⌘⇧↵ it reopens a fresh one on the
    // same project instead, so a batch of tasks is one keystroke apart.
    created() {
      if (!this.again) {
        this.dismiss();
        return;
      }
      this.again = false;
      const slug = this.project ? this.project.v : "";
      if (!window.htmx || !this.url) {
        this.dismiss();
        return;
      }
      window.htmx.ajax("GET", this.url + (slug ? `?project=${encodeURIComponent(slug)}` : ""), {
        target: "#modal-root",
        swap: "innerHTML",
      });
    },

    focusDescription() {
      const mount = document.querySelector("#create-task-form .description-editor-mount [contenteditable]");
      if (mount) mount.focus();
    },

    get inputs() {
      const out = [];
      this.fields.forEach((f) => {
        // Links are the one row whose picks name different inputs: each
        // task is submitted under the kind it was linked as.
        if (f.links) {
          (f.value || []).forEach((l) => out.push({ key: `${l.kind}:${l.v}`, name: l.kind, value: l.v }));
          return;
        }
        if (!f.input) return;
        if (f.task) {
          out.push({ key: f.input, name: f.input, value: f.value ? f.value.v : "" });
          return;
        }
        if (f.date) {
          out.push({ key: f.input, name: f.input, value: f.value || "" });
          return;
        }
        if (this.frozen(f)) return;
        if (f.multi) {
          this.picked(f).forEach((o) => out.push({ key: `${f.input}:${o.v}`, name: f.input, value: o.v }));
          return;
        }
        const on = f.options.find((o) => o.on);
        out.push({ key: f.input, name: f.input, value: on ? on.v : "" });
      });
      return out;
    },

    hotkey(e) {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        this.create(e.shiftKey);
        return;
      }
      // Escape is the shell's: ``close()`` backs out of the popover
      // first and the dialog on a second press.
      const tag = (e.target.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || e.target.isContentEditable) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      // A hotkey carries its own modifier: "⇧P" is shift-p, "P" is plain.
      const field = this.fields.find((f) => {
        if (!f.hotkey) return false;
        const shift = f.hotkey.includes("⇧");
        return shift === e.shiftKey && f.hotkey.replace("⇧", "").toLowerCase() === e.key.toLowerCase();
      });
      if (!field || this.frozen(field)) return;
      e.preventDefault();
      const trigger = document.querySelector(`[data-ctm-row="${field.key}"]`);
      this.openAt(field.key, trigger);
    },
  };
};
