// Runs the extension's postSummary() and normalizeOrigin() with stubbed Chrome
// APIs and fetch. Usage: node extension_auth_harness.js <background.js>
// Prints a JSON object of scenario results.
"use strict";

const fs = require("fs");
const vm = require("vm");

const [, , backgroundPath] = process.argv;

function load(storage, response) {
  const calls = { fetch: [], permissions: [] };
  const context = vm.createContext({
    URL,
    AbortController,
    setTimeout,
    clearTimeout,
    console,
    chrome: {
      action: { onClicked: { addListener() {} } },
      runtime: { onMessage: { addListener() {} } },
      permissions: {
        async contains(query) {
          calls.permissions.push(query.origins[0]);
          return true;
        },
      },
      storage: {
        local: {
          async get(keys) {
            const wanted = Array.isArray(keys) ? keys : [keys];
            return Object.fromEntries(wanted.filter((k) => k in storage).map((k) => [k, storage[k]]));
          },
        },
      },
    },
    async fetch(url, init) {
      calls.fetch.push({ url, headers: init.headers });
      return {
        ok: response.status < 400,
        status: response.status,
        async text() { return JSON.stringify(response.body); },
      };
    },
  });
  vm.runInContext(fs.readFileSync(backgroundPath, "utf8"), context, { filename: backgroundPath });
  return { context, calls };
}

async function send(storage, response) {
  const { context, calls } = load(storage, response);
  let error = null;
  try {
    await context.postSummary({ text: "hello" });
  } catch (e) {
    error = e.message;
  }
  return { error, ...calls };
}

(async () => {
  const ok = { status: 202, body: { job_id: "j1" } };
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
  out.unauthorized = await send({ serverOrigin: "http://orca:8000" },
    { status: 401, body: { error: "Sign in to Wisdom Extractor first." } });
  const { context } = load({}, ok);
  out.normalized = [
    "http://orca:8000/", "https://box.ts.net/wisdom/", "https://box.ts.net/a/b",
    "https://box.ts.net/a b", "https://box.ts.net/x?y", "https://u:p@box.ts.net", "ftp://x",
  ].map((value) => context.normalizeOrigin(value));
  process.stdout.write(JSON.stringify(out));
})().catch((e) => {
  process.stdout.write(JSON.stringify({ thrown: String(e && e.stack || e) }));
});
