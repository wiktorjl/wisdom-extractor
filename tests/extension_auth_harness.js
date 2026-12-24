// Runs the extension's background.js and options.js with stubbed Chrome APIs,
// DOM and fetch.
// Usage: node extension_auth_harness.js <background.js> <options.js>
// Prints a JSON object of scenario results.
"use strict";

const fs = require("fs");
const vm = require("vm");

const [, , backgroundPath, optionsPath] = process.argv;
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));

// `response` is { status, body } (sent as JSON), { status, raw } or a list of
// them, one per request; the last one repeats.
function load(scriptPath, { storage = {}, session = {}, response, granted = true, page, extra = {} }) {
  const calls = {
    fetch: [], permissions: [], toasts: [], titles: [], badges: [], optionsOpened: 0,
  };
  const answers = [].concat(response || []);
  const area = (data) => ({
    async get(keys) {
      const wanted = Array.isArray(keys) ? keys : [keys];
      return Object.fromEntries(wanted.filter((k) => k in data).map((k) => [k, data[k]]));
    },
    async set(values) { Object.assign(data, values); },
    async remove(keys) { for (const key of [].concat(keys)) delete data[key]; },
  });
  const context = vm.createContext({
    URL,
    AbortController,
    setTimeout: (fn, ms) => setTimeout(fn, ms).unref(),
    clearTimeout,
    console,
    chrome: {
      action: {
        onClicked: { addListener() {} },
        async setBadgeText({ text }) { calls.badges.push(text); },
        async setBadgeBackgroundColor() {},
        async setTitle(details) { calls.titles.push(details); },
      },
      runtime: {
        onMessage: { addListener() {} },
        getManifest: () => ({ action: { default_title: "Default title" } }),
        async openOptionsPage() { calls.optionsOpened += 1; },
        async sendMessage() {
          return { serverOrigin: storage.serverOrigin, defaultServerOrigin: "http://127.0.0.1:8000" };
        },
      },
      scripting: {
        async executeScript({ func, args }) {
          if (!page) throw new Error("Cannot access a chrome:// URL");
          if (func.name === "renderToast") calls.toasts.push(args);
          return [{ result: func.name === "extractPageText" ? page : undefined }];
        },
      },
      permissions: {
        async contains(query) {
          calls.permissions.push(query.origins[0]);
          return granted;
        },
        async request() { return granted; },
      },
      storage: { local: area(storage), session: area(session), onChanged: { addListener() {} } },
    },
    async fetch(url, init) {
      calls.fetch.push({ url, method: init.method, headers: init.headers, body: init.body });
      const answer = answers.length > 1 ? answers.shift() : answers[0];
      if (answer.offline) throw new TypeError("Failed to fetch");
      const text = "raw" in answer ? answer.raw : JSON.stringify(answer.body);
      return {
        ok: answer.status < 400,
        status: answer.status,
        async text() { return text; },
        async json() { return JSON.parse(text); },
      };
    },
    ...extra,
  });
  vm.runInContext(fs.readFileSync(scriptPath, "utf8"), context, { filename: scriptPath });
  return { context, calls, storage, session };
}

async function send(storage, response) {
  const { context, calls } = load(backgroundPath, { storage, response });
  let error = null;
  try {
    await context.postSummary({ text: "hello" });
  } catch (e) {
    error = e.message;
  }
  return { error, ...calls };
}

/** A click on the toolbar icon. */
async function click(options) {
  const { context, calls, session } = load(backgroundPath, {
    storage: { serverOrigin: "http://orca:8000" },
    page: { text: "hello", title: "T", url: "http://x/" },
    ...options,
  });
  await context.sendPage({ id: 7, url: "http://x/" });
  return { ...calls, notice: session.optionsNotice || null };
}

/** The options page with a minimal DOM; `act` presses its buttons. */
async function options(settings, act) {
  const elements = {};
  const element = (id) => (elements[id] ||= {
    value: "", textContent: "", className: "", hidden: false, focused: false, on: {},
    addEventListener(type, fn) { this.on[type] = fn; },
    focus() { this.focused = true; },
  });
  const loaded = load(optionsPath, { ...settings, extra: { document: { getElementById: element } } });
  await settle();
  if (act) {
    await act(elements);
    await settle();
  }
  return {
    ...loaded.calls,
    storage: loaded.storage,
    session: loaded.session,
    status: elements.status.textContent,
    accountHidden: elements.account.hidden,
    usernameFocused: elements.username.focused,
  };
}

const save = (username, password) => (elements) => {
  elements.username.value = username;
  elements.password.value = password;
  elements.settings.on.submit({ preventDefault() {} });
};
const signOut = (elements) => elements["sign-out"].on.click();

(async () => {
  const ok = { status: 202, body: { job_id: "j1" } };
  const signInNeeded = { status: 401, body: { error: "Sign in to Wisdom Extractor first." } };
  const proxyError = { status: 502, raw: "<html>Bad gateway</html>" };
  const signedIn = () => ({
    serverOrigin: "https://box.ts.net/wisdom",
    authToken: "tok",
    authServer: "https://box.ts.net/wisdom",
    authUser: "me",
  });
  const out = {};
  out.prefixedWithToken = await send({
    serverOrigin: "https://box.tail.ts.net/wisdom/",
    authToken: "tok",
    authServer: "https://box.tail.ts.net/wisdom",
  }, ok);
  out.tokenForOtherServer = await send({
    serverOrigin: "https://box.tail.ts.net/wisdom",
    authToken: "tok",
    authServer: "https://elsewhere.example",
  }, ok);
  out.unauthorized = await send({ serverOrigin: "http://orca:8000" }, signInNeeded);
  const { context } = load(backgroundPath, { response: ok });
  out.normalized = [
    "http://orca:8000/", "https://box.ts.net/wisdom/", "https://box.ts.net/a/b",
    "https://box.ts.net/a b", "https://box.ts.net/x?y", "https://u:p@box.ts.net", "ftp://x",
  ].map((value) => context.normalizeOrigin(value));
  out.truncated = [
    context.truncate("abc", 5), context.truncate("abcdef", 5), context.truncate("abc\u{1F600}def", 5),
  ];

  out.clickSent = await click({ response: ok });
  out.clickUnauthorized = await click({ response: signInNeeded });
  out.clickNoAccess = await click({ response: ok, granted: false });
  out.clickNotScriptable = await click({ response: ok, page: null });
  out.clickBusy = await click({ response: { status: 429, body: { error: "Too many summaries." } } });
  out.clickProxyError = await click({ response: proxyError });
  out.clickProxyTooLarge = await click({ response: { status: 413, raw: "<html>" } });
  out.clickOtherApp = await click({ response: { status: 200, raw: "<html>" } });

  out.signOut = await options({ storage: signedIn(), response: { status: 200, body: {} } }, signOut);
  out.signOutOldServer = await options(
    { storage: signedIn(), response: { status: 404, body: { error: "Not found." } } }, signOut);
  out.signOutOffline = await options({ storage: signedIn(), response: { offline: true } }, signOut);
  out.signOutNoAccess = await options({ storage: signedIn(), granted: false }, signOut);
  out.signInNotice = await options({ storage: signedIn(), session: { optionsNotice: "sign-in" } });
  out.accessNotice = await options({ storage: signedIn(), session: { optionsNotice: "access" } });
  out.noNotice = await options({ storage: signedIn() });
  out.signIn = await options({
    storage: { serverOrigin: "http://orca:8000" },
    response: [{ status: 200, body: { token: "new" } }, { status: 200, body: { summarizer: "m" } }],
  }, save("me", "pw"));
  out.signInRefused = await options({
    storage: { serverOrigin: "http://orca:8000" },
    response: { status: 429, body: { error: "Too many failed sign-ins." } },
  }, save("me", "pw"));
  out.signInProxyError = await options(
    { storage: { serverOrigin: "http://orca:8000" }, response: proxyError }, save("me", "pw"));
  out.saveOtherApp = await options(
    { storage: { serverOrigin: "http://orca:8000" }, response: { status: 200, raw: "<html>" } },
    save("", ""));
  out.saveNoAccess = await options(
    { storage: { serverOrigin: "http://orca:8000" }, granted: false }, save("me", "pw"));
  process.stdout.write(JSON.stringify(out));
})().catch((e) => {
  process.stdout.write(JSON.stringify({ thrown: String(e && e.stack || e) }));
});
