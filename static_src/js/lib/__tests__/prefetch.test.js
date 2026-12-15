/**
 * Unit tests for prefetch-on-intent: which elements qualify and how the
 * in-memory response store ages and invalidates. The event wiring and
 * the swaps live in static/js/acta.js.
 */
import { describe, it, expect, beforeEach } from "vitest";
import {
  PREFETCH_TTL_MS,
  createPrefetchStore,
  firstSegment,
  prefetchTarget,
  withModalParam,
} from "../prefetch.js";

const LOC = { origin: "http://localhost:3000", pathname: "/acme/inbox/", search: "" };

function mount(html) {
  document.body.innerHTML = html;
}

describe("firstSegment", () => {
  it("returns the workspace slug of an app path", () => {
    expect(firstSegment("/acme/tasks/")).toBe("acme");
    expect(firstSegment("/acme/projects/web/?view=table")).toBe("acme");
  });

  it("is empty for the root", () => {
    expect(firstSegment("/")).toBe("");
  });
});

describe("withModalParam", () => {
  it("adds modal=1 with the right separator", () => {
    expect(withModalParam("/acme/projects/web/12/")).toBe("/acme/projects/web/12/?modal=1");
    expect(withModalParam("/acme/projects/web/12/?w=acme")).toBe("/acme/projects/web/12/?w=acme&modal=1");
  });
});

describe("prefetchTarget — sidebar pages", () => {
  beforeEach(() => {
    mount(`
      <aside hx-boost="true">
        <a id="work" href="/acme/my-work/"><span id="label">My Work</span></a>
        <a id="self" href="/acme/inbox/">Inbox</a>
        <a id="all" href="/acme/tasks/" data-preload="off">All Tasks</a>
        <a id="other" href="/globex/projects/x/">Other workspace</a>
        <a id="settings" href="/workspaces/acme/settings/">Settings</a>
        <a id="ext" href="https://example.com/changelog">Changelog</a>
        <a id="blank" href="/acme/my-work/" target="_blank">New tab</a>
        <a id="hash" href="#top">Top</a>
      </aside>
      <main><a id="plain" href="/acme/my-work/">Not boosted</a></main>
      <div hx-boost="false"><a id="unboosted" href="/acme/my-work/">Off</a></div>
    `);
  });

  it("prefetches a boosted link from an inner element", () => {
    expect(prefetchTarget(document.getElementById("label"), LOC)).toEqual({
      kind: "page",
      url: "/acme/my-work/",
    });
  });

  it("skips the page already shown", () => {
    expect(prefetchTarget(document.getElementById("self"), LOC)).toBeNull();
  });

  it("honours data-preload=off", () => {
    expect(prefetchTarget(document.getElementById("all"), LOC)).toBeNull();
  });

  it("never leaves the current workspace", () => {
    expect(prefetchTarget(document.getElementById("other"), LOC)).toBeNull();
    expect(prefetchTarget(document.getElementById("settings"), LOC)).toBeNull();
  });

  it("skips foreign origins, new tabs and fragments", () => {
    expect(prefetchTarget(document.getElementById("ext"), LOC)).toBeNull();
    expect(prefetchTarget(document.getElementById("blank"), LOC)).toBeNull();
    expect(prefetchTarget(document.getElementById("hash"), LOC)).toBeNull();
  });

  it("skips links outside a boosted region", () => {
    expect(prefetchTarget(document.getElementById("plain"), LOC)).toBeNull();
    expect(prefetchTarget(document.getElementById("unboosted"), LOC)).toBeNull();
  });

  it("ignores null and non-elements", () => {
    expect(prefetchTarget(null, LOC)).toBeNull();
    expect(prefetchTarget(document, LOC)).toBeNull();
  });
});

describe("prefetchTarget — task modal", () => {
  beforeEach(() => {
    mount(`
      <table><tbody>
        <tr id="row" data-task-modal data-task-url="/acme/projects/web/12/"><td id="cell">Fix it</td></tr>
      </tbody></table>
      <a id="link" href="/acme/projects/web/7/" data-task-modal>WEB-7</a>
      <a id="foreign" href="/globex/projects/web/7/" data-task-modal>GLX-7</a>
      <div data-preload="off"><a id="muted" href="/acme/projects/web/8/" data-task-modal>WEB-8</a></div>
    `);
  });

  it("uses data-task-url on rows and cards", () => {
    expect(prefetchTarget(document.getElementById("cell"), LOC)).toEqual({
      kind: "modal",
      url: "/acme/projects/web/12/?modal=1",
    });
  });

  it("uses href on links", () => {
    expect(prefetchTarget(document.getElementById("link"), LOC)).toEqual({
      kind: "modal",
      url: "/acme/projects/web/7/?modal=1",
    });
  });

  it("applies the workspace and opt-out rules too", () => {
    expect(prefetchTarget(document.getElementById("foreign"), LOC)).toBeNull();
    expect(prefetchTarget(document.getElementById("muted"), LOC)).toBeNull();
  });
});

describe("createPrefetchStore", () => {
  let clock;
  let store;

  beforeEach(() => {
    clock = 1000;
    store = createPrefetchStore({ now: () => clock });
  });

  it("returns a fresh record", () => {
    const rec = store.put("/a/", { promise: Promise.resolve("x") });
    expect(store.get("/a/")).toBe(rec);
    expect(rec.html).toBeNull();
    expect(rec.claimed).toBe(false);
  });

  it("expires records after the TTL", () => {
    store.put("/a/", {});
    clock += PREFETCH_TTL_MS + 1;
    expect(store.get("/a/")).toBeNull();
    expect(store.size).toBe(0);
  });

  it("clear makes every earlier record unusable", () => {
    const rec = store.put("/a/", {});
    store.clear();
    expect(store.get("/a/")).toBeNull();
    store.put("/b/", {});
    expect(store.get("/b/")).not.toBeNull();
    expect(rec.generation).not.toBe(store.get("/b/").generation);
  });

  it("drop only removes the record it was given", () => {
    const old = store.put("/a/", {});
    const fresh = store.put("/a/", {});
    store.drop("/a/", old);
    expect(store.get("/a/")).toBe(fresh);
    store.drop("/a/", fresh);
    expect(store.get("/a/")).toBeNull();
  });
});
