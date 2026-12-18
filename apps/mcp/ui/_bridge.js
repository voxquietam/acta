// MCP Apps bridge (SEP-1865), written by hand: no SDK, no build step.
// The view talks JSON-RPC 2.0 to the host over postMessage. It renders
// the result of the tool call that opened it, and can call Acta's tools
// again through the host (which may ask the person first).
const Acta = (() => {
  let nextId = 1;
  const pending = new Map();
  const handlers = {};
  let toolInput = {};
  let hostContext = {};

  function send(message) {
    window.parent.postMessage({ jsonrpc: "2.0", ...message }, "*");
  }
  function request(method, params) {
    const id = nextId++;
    send({ id, method, params: params || {} });
    return new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
  }
  function notify(method, params) {
    send({ method, params: params || {} });
  }

  window.addEventListener("message", (event) => {
    const message = event.data;
    if (!message || message.jsonrpc !== "2.0") return;
    if (message.method === undefined && pending.has(message.id)) {
      const { resolve, reject } = pending.get(message.id);
      pending.delete(message.id);
      if (message.error) reject(new Error(message.error.message || "Request failed"));
      else resolve(message.result);
      return;
    }
    if (message.method === "ui/notifications/tool-input") toolInput = (message.params || {}).arguments || {};
    if (message.method === "ui/notifications/host-context-changed") applyContext(message.params || {});
    const handler = handlers[message.method];
    if (handler) handler(message.params || {});
    if (message.id !== undefined && message.method) send({ id: message.id, result: {} });
  });

  function applyContext(context) {
    hostContext = { ...hostContext, ...context };
    const variables = (hostContext.styles || {}).variables || {};
    for (const [name, value] of Object.entries(variables)) {
      if (value) document.documentElement.style.setProperty(name, value);
    }
    if (hostContext.theme) document.documentElement.style.colorScheme = hostContext.theme;
  }

  function payloadOf(result) {
    if (!result) return null;
    if (result.structuredContent) return result.structuredContent;
    const text = ((result.content || []).find((block) => block.type === "text") || {}).text;
    if (result.isError) return { error: text || "The call failed." };
    try {
      return JSON.parse(text);
    } catch (error) {
      return { error: text || "Unreadable result." };
    }
  }

  async function callTool(name, args) {
    const result = await request("tools/call", { name, arguments: args });
    const payload = payloadOf(result);
    if (payload && payload.error) throw new Error(payload.error);
    return payload;
  }

  function openLink(url) {
    if (url) request("ui/open-link", { url }).catch(() => {});
  }

  function say(text) {
    return request("ui/message", { role: "user", content: [{ type: "text", text }] });
  }

  function h(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") node.className = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? "" : value);
    }
    for (const child of children.flat(Infinity)) {
      if (child === undefined || child === null || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function mount(node) {
    const root = document.getElementById("root");
    root.replaceChildren(node);
  }

  function start(render) {
    handlers["ui/notifications/tool-result"] = (params) => {
      try {
        render(payloadOf(params), toolInput);
      } catch (error) {
        mount(h("div", { class: "card bad" }, String(error)));
      }
    };
    handlers["ui/notifications/tool-cancelled"] = () => mount(h("div", { class: "card muted" }, "Cancelled."));
    request("ui/initialize", {
      appInfo: { name: "Acta", version: "1" },
      appCapabilities: {},
      protocolVersion: "2026-01-26",
    })
      .then((result) => {
        applyContext((result || {}).hostContext || {});
        notify("ui/notifications/initialized", {});
      })
      .catch(() => notify("ui/notifications/initialized", {}));
    new ResizeObserver(() => {
      const box = document.documentElement.getBoundingClientRect();
      notify("ui/notifications/size-changed", { width: Math.ceil(box.width), height: Math.ceil(box.height) });
    }).observe(document.documentElement);
  }

  const STATUS = {
    planned: "Planned",
    ready: "Ready",
    "to-do": "To do",
    "in-progress": "In progress",
    "in-review": "In review",
    done: "Done",
    cancelled: "Cancelled",
  };
  const PRIORITY = { 0: "No priority", 1: "Urgent", 2: "High", 3: "Medium", 4: "Low" };

  function status(value) {
    return h("span", { class: "chip" }, h("span", { class: `dot s-${value}` }), STATUS[value] || value);
  }
  function priority(value) {
    if (!value) return null;
    return h("span", { class: `chip p-${value}` }, PRIORITY[value] || `P${value}`);
  }
  function key(slug, url) {
    return url ? h("a", { class: "mono", onclick: () => openLink(url) }, slug) : h("span", { class: "mono" }, slug);
  }
  function checklist(items) {
    if (!items || !items.length) return null;
    return h(
      "ul",
      { class: "plain" },
      items.map((item) =>
        h(
          "li",
          { class: "row" },
          h("span", { class: `check${item.done ? " on" : ""}` }, item.done ? "✓" : "○"),
          h("span", { class: item.done ? "done-text" : "" }, item.text),
        ),
      ),
    );
  }
  function progress(done, total) {
    if (!total) return null;
    return h("div", { class: "bar" }, h("span", { style: `width:${Math.round((done / total) * 100)}%` }));
  }

  return { start, callTool, openLink, say, h, mount, status, priority, key, checklist, progress, STATUS };
})();
