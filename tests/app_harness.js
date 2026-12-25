// Runs static/app.js against a small stand-in for the page and a scripted server.
// Usage: node app_harness.js <app.js> <rendered index page>
// Prints a JSON object of scenario results.
"use strict";

const fs = require("fs");
const vm = require("vm");

const [, , appPath, pagePath] = process.argv;
const source = fs.readFileSync(appPath, "utf8");
const page = fs.readFileSync(pagePath, "utf8");

class Element {
  constructor(tag, document) {
    Object.assign(this, {
      tagName: tag.toUpperCase(), document, id: "", className: "", value: "", hidden: false,
      disabled: false, dataset: {}, style: {}, attributes: {}, children: [], options: [],
      parent: null, listeners: {}, text: "",
    });
    this.classList = {
      contains: (name) => this.className.split(/\s+/).includes(name),
      add: (name) => { if (!this.classList.contains(name)) this.className += " " + name; },
      remove: (name) => { this.className = this.className.split(/\s+/).filter((n) => n !== name).join(" "); },
      toggle: (name, on) => (on ? this.classList.add(name) : this.classList.remove(name)),
    };
  }
  get textContent() { return this.text + this.children.map((c) => c.textContent).join(""); }
  set textContent(value) { this.children = []; this.text = String(value); }
  get selectedOptions() { return this.options.filter((o) => o.value === this.value); }
  get firstChild() { return this.children[0] || null; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; }
  appendChild(child) { child.parent = this; this.children.push(child); return child; }
  insertBefore(child) { return this.appendChild(child); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this); }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  querySelectorAll(selector) {
    return this.all().filter((c) => selector[0] === "." && c.classList.contains(selector.slice(1)));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  contains(other) { return other === this || this.all().includes(other); }
  closest() { return null; }
  matches(selector) { return selector.split(", ").includes(this.tagName.toLowerCase()); }
  getClientRects() { return this.hidden ? [] : [1]; }
  focus() { this.document.activeElement = this; }
  addEventListener(type, listener) { (this.listeners[type] = this.listeners[type] || []).push(listener); }
  fire(type, event = {}) {
    if (type === "click" && this.disabled) return;
    if (type === "click" && this.onclick) this.onclick(event);
    (this.listeners[type] || []).forEach((l) => l.call(this, { target: this, preventDefault() {}, ...event }));
  }
}

function buildDocument() {
  const document = { listeners: {}, title: "", hidden: false };
  document.body = document.activeElement = new Element("body", document);
  document.createElement = (tag) => new Element(tag, document);
  document.createElementNS = (_ns, tag) => new Element(tag, document);
  document.createTextNode = (text) => Object.assign(new Element("#text", document), { text });
  document.addEventListener = Element.prototype.addEventListener;
  document.hasFocus = () => true;
  const byId = {};
  for (const [, tag, attrs, rest] of page.matchAll(/<([a-z0-9]+)\b([^>]*)>([^<]*)/g)) {
    const id = /\bid="([^"]+)"/.exec(attrs);
    if (!id) continue;
    const element = new Element(tag, document);
    element.id = id[1];
    element.hidden = /\shidden\b/.test(attrs);
    element.disabled = /\sdisabled\b/.test(attrs);
    element.text = rest.trim();
    byId[element.id] = element;
    const maxChars = /data-max-chars="(\d+)"/.exec(attrs);
    if (maxChars) element.dataset.maxChars = maxChars[1];
    const labels = /data-labels="([^"]+)"/.exec(attrs);
    if (labels) element.dataset.labels = labels[1].replaceAll("&quot;", '"');
  }
  for (const [, id, body] of page.matchAll(/<select[^>]*\bid="([^"]+)"[^>]*>([\s\S]*?)<\/select>/g)) {
    byId[id].options = [...body.matchAll(/<option value="([^"]+)"([^>]*)>([^<]*)</g)].map(([, value, attrs, text]) => ({
      value,
      textContent: text,
      dataset: Object.fromEntries([...attrs.matchAll(/data-([a-z]+)="([^"]*)"/g)].map((m) => [m[1], m[2]])),
    }));
    byId[id].value = byId[id].options.length ? byId[id].options[0].value : "";
  }
  // An id that the page lacks is null here too, so the script fails as it would in a browser.
  document.getElementById = (id) => byId[id] || null;
  return document;
}

// `server(path, init)` returns [status, body], or null for a lost connection.
function start(server, hash = "") {
  const document = buildDocument();
  const calls = [];
  const delays = [];
  const location = { hash, pathname: "/", search: "" };
  const window = {
    location,
    history: {
      pushState(_s, _t, url) { location.hash = url.includes("#") ? url.slice(url.indexOf("#")) : ""; },
      replaceState(_s, _t, url) { this.pushState(_s, _t, url); },
    },
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    scrollTo() {},
    confirm: () => true,
    addEventListener() {},
  };
  const stored = {};
  const local = {};
  vm.runInNewContext(source, {
    window, document, console, URL, Promise, AbortController,
    navigator: {},
    sessionStorage: {
      getItem: (key) => (key in stored ? stored[key] : null),
      setItem: (key, value) => { stored[key] = value; },
      removeItem: (key) => { delete stored[key]; },
    },
    localStorage: { getItem: (key) => local[key] || null, setItem: (key, value) => { local[key] = value; } },
    // Waits are recorded and cut short; the 5 s history poll does not run.
    setTimeout: (fn, ms) => { delays.push(ms); return setTimeout(fn, 0); },
    clearTimeout, setInterval: () => 0, clearInterval() {},
    async fetch(path, init = {}) {
      if (init.method) calls.push([init.method, path, init.body ? JSON.parse(init.body) : null]);
      const reply = server(path, init) || [0];
      if (!reply[0]) throw new TypeError("Failed to fetch");
      const body = typeof reply[1] === "string" ? reply[1] : JSON.stringify(reply[1]);
      return {
        status: reply[0], ok: reply[0] < 400, headers: { get: () => null }, text: async () => body,
      };
    },
  }, { filename: appPath });
  const $ = document.getElementById;
  return {
    $, local, calls, delays, document, location,
    type(id, value) { $(id).value = value; $(id).fire("input"); },
    pick(id, value) { $(id).value = value; $(id).fire("change"); },
    view: () => ["compose", "failed", "loading", "result"].filter((id) => !$(id).hidden).join(),
  };
}

async function until(check) {
  for (let i = 0; i < 400; i++) {
    if (check()) return true;
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
  return false;
}

// Long enough for a request that should not happen to show up.
const pause = () => new Promise((resolve) => setTimeout(resolve, 20));

const CONFIG = { summarizer: { available: true, model: "m" }, timing: {}, history_limit: 100 };
const entry = (extra) => ({
  id: "a1", status: "done", title: "T", genre: "news_report", genre_label: "News report", template: null,
  summary: { title: "T", sections: [] }, tags: [], redo_options: { more: "detailed", template: true }, ...extra,
});

function basics(path) {
  if (path === "api/config") return [200, CONFIG];
  if (path === "api/history") return [200, { entries: [] }];
  return null;
}

const scenarios = {
  async summarize() {
    let status = "error";
    const app = start((path) => basics(path) ||
      (path === "api/summarize" ? [202, { job_id: "j", history_id: "h1" }]
        : [200, status === "error" ? { status, error: "Boom" }
          : { status, result: entry({ history_id: "h1", id: undefined }) }]));
    app.type("text", "First text");
    app.pick("template", "opinion");
    await pause();
    const callsAfterChange = app.calls.length;
    app.$("summarize").fire("click");
    await until(() => app.$("error").textContent);
    const failed = { view: app.view(), text: app.$("text").value, template: app.$("template").value };
    app.type("text", "Second text");
    status = "done";
    app.$("retry").fire("click");
    await until(() => app.view() === "result");
    return {
      callsAfterChange, failed, calls: app.calls, hash: app.location.hash,
      after: { text: app.$("text").value, template: app.$("template").value },
    };
  },

  async tooLarge() {
    const app = start((path) => basics(path) || [413, { error: "Too large." }]);
    app.type("text", "Text");
    app.$("summarize").fire("click");
    await until(() => app.$("error").textContent);
    return { error: app.$("error").textContent, retryHidden: app.$("retry").hidden };
  },

  async redo() {
    const app = start((path) => basics(path) || (path === "api/history/a1" ? [200, entry()]
      : path === "api/history/a1/redo" ? [202, { job_id: "j", history_id: "b2" }]
        : [200, { status: "done", result: entry({ history_id: "b2", id: undefined, genre: "review", template: "review" }) }]), "#s/a1");
    await until(() => app.view() === "result");
    const preset = [app.$("redo-template").value, app.$("regenerate").disabled];
    app.pick("redo-template", "auto");
    const auto = app.$("regenerate").disabled;
    app.pick("redo-template", "review");
    await pause();
    const callsAfterChange = app.calls.length;
    app.$("regenerate").fire("click");
    const title = app.$("loading-title").textContent;
    await until(() => app.view() === "result" && app.location.hash === "#s/b2");
    app.pick("redo-template", "auto");
    return { preset, auto, callsAfterChange, title, calls: app.calls, autoAfterChoice: app.$("regenerate").disabled };
  },

  async retry() {
    const app = start((path) => basics(path) || (path === "api/history/a1"
      ? [200, entry({ status: "error", error: "Boom", summary: null, template: "opinion", can_retry: true })]
      : path === "api/history/a1/retry" ? [429, { error: "Too many summaries are running." }] : [404, {}]), "#s/a1");
    await until(() => app.view() === "failed");
    const preset = app.$("failed-template").value;
    app.pick("failed-template", "how_to");
    app.$("failed-retry").fire("click");
    await until(() => app.view() === "failed");
    return { preset, calls: app.calls, error: app.$("failed-error").textContent, kept: app.$("failed-template").value };
  },

  async newSummary() {
    const app = start((path) => basics(path) || (path === "api/summarize" ? [202, { job_id: "j", history_id: "h1" }]
      : [200, { status: "running", stage: "Working", elapsed: 1 }]));
    app.type("text", "Article A");
    app.$("summarize").fire("click");
    await until(() => app.location.hash === "#s/h1");
    app.$("new").fire("click");
    const sent = app.$("text").value;
    app.type("text", "Not sent yet");
    app.$("new").fire("click");
    return { sent, unsent: app.$("text").value };
  },

  async chatLevel() {
    const levels = [{ id: "fast", hint: "Now", model: "m" }, { id: "smart", hint: "Later", model: "big" }];
    const messages = [{ role: "user", content: "Q" }, { role: "assistant", content: "A", level: "smart", cost_usd: 0.5 }];
    const app = start((path) => path === "api/config" ? [200, { ...CONFIG, chat_levels: levels }]
      : basics(path) || (path === "api/history/a1" ? [200, entry({ chat: { messages, pending: null, has_source: true } })]
        : [200, { messages, pending: null, has_source: true }]), "#s/a1");
    await until(() => app.view() === "result" && !app.$("chat-level-row").hidden);
    const reopened = [app.$("chat-level").value, app.$("chat-level-hint").textContent];
    const shown = app.$("chat-messages").querySelector(".chat-meta").textContent;
    app.pick("chat-level", "fast");
    app.type("chat-input", "Why?");
    app.$("chat-form").fire("submit");
    await pause();
    return { reopened, shown, calls: app.calls, saved: app.local["wisdom-chat-level"] };
  },

  async library() {
    const entries = [
      entry({ id: "a1", title: "Alpha article", genre: "opinion", genre_label: "Opinion", tags: ["ai", "policy"],
        starred: true, created_at: "2026-12-24T10:00:00Z", word_count: 300, source_url: "https://example.com/a" }),
      entry({ id: "a2", title: "Beta article", genre: "research", genre_label: "Research paper", tags: ["health"],
        starred: false, created_at: "2026-12-23T10:00:00Z", word_count: 500 }),
    ];
    const app = start((path) => (path === "api/config" ? [200, CONFIG]
      : path === "api/history" ? [200, { entries }]
        : path === "api/history/a1" ? [200, entry({ ...entries[0], redo_options: { more: "detailed", template: true } })]
          : [200, { messages: [], pending: null, has_source: true }]), "#library");
    await until(() => app.$("library-cards").querySelectorAll(".library-card").length === 2);
    const cards = () => app.$("library-cards").querySelectorAll(".library-card").length;
    const initial = { cards: cards(), meta: app.$("library-meta").textContent, overview: app.$("library-overview").textContent };
    app.type("library-search", "beta");
    const searched = { cards: cards(), meta: app.$("library-meta").textContent };
    app.type("library-search", "");
    app.$("library-starred").fire("click");
    const starred = cards();
    app.$("library-starred").fire("click");
    app.$("library-tags").querySelectorAll(".library-tag")[0].fire("click");
    const tagged = cards();
    app.$("library-tags").querySelectorAll(".library-tag")[0].fire("click");
    const cardList = app.$("library-cards").querySelectorAll(".library-card");
    cardList[0].querySelector(".lc-open").fire("click");
    await until(() => app.view() === "result");
    return { initial, searched, starred, tagged, opened: { view: app.view(), hash: app.location.hash } };
  },

  async settingsPanel() {
    const app = start((path) => basics(path) || (path === "api/history/a1"
      ? [200, entry({ id: "a1", chat: { messages: [], pending: null, has_source: false } })]
      : [200, { messages: [], pending: null, has_source: true }]), "#s/a1");
    await until(() => app.view() === "result");
    const emptyChat = {
      emptyVisible: !app.$("chat-empty").hidden,
      logHidden: app.$("chat-log").hidden,
      promptsVisible: !app.$("chat-prompts").hidden,
      clearHidden: app.$("chat-clear").hidden,
      hint: app.$("chat-hint").textContent,
    };
    app.$("topbar-settings").fire("click");
    const opened = {
      drawer: !app.$("settings-drawer").hidden,
      backdrop: !app.$("settings-backdrop").hidden,
      focused: app.document.activeElement.id,
    };
    app.$("settings-close").fire("click");
    const closed = app.$("settings-drawer").hidden && app.$("settings-backdrop").hidden;
    return { emptyChat, opened, closed };
  },

  async pollRecovers() {
    let polls = 0;
    const app = start((path) => basics(path) || (path === "api/summarize" ? [202, { job_id: "j", history_id: "h1" }]
      : ++polls === 1 ? null : polls === 2 ? [502, "<html>Bad gateway</html>"]
        : [200, { status: "done", result: entry({ history_id: "h1", id: undefined }) }]));
    app.type("text", "Text");
    app.$("summarize").fire("click");
    const recovered = await until(() => app.view() === "result");
    return { recovered, polls, waits: app.delays.filter((ms) => ms >= 1000) };
  },

  async pollGivesUp() {
    let polls = 0;
    const app = start((path) => basics(path) || (path === "api/summarize" ? [202, { job_id: "j", history_id: "h1" }]
      : (polls++, [502, "<html>Bad gateway</html>"])));
    app.type("text", "Text");
    app.$("summarize").fire("click");
    await until(() => app.$("loading-error").textContent);
    return { polls, view: app.view(), message: app.$("loading-error").textContent, text: app.$("text").value,
      retryHidden: app.$("loading-retry").hidden };
  },

  async sessionEnded() {
    let ended = false;
    const app = start((path) => !ended && basics(path) || [401, { error: "Sign in.", sign_in_required: true }]);
    await pause();
    ended = true;
    app.type("text", "Text");
    app.$("summarize").fire("click");
    await until(() => app.$("error").textContent);
    return { banner: !app.$("session-banner").hidden, text: app.$("text").value };
  },
};

(async () => {
  const out = {};
  for (const [name, run] of Object.entries(scenarios)) out[name] = await run();
  process.stdout.write(JSON.stringify(out));
  process.exit(0);
})().catch((e) => {
  process.stdout.write(JSON.stringify({ thrown: String((e && e.stack) || e) }));
  process.exit(0);
});
