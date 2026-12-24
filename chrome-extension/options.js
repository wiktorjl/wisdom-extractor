/**
 * Options page for the Wisdom Extractor extension.
 *
 * The server URL (an origin plus an optional path such as /wisdom) is stored
 * in chrome.storage.local. Saving requests an optional host permission for
 * that origin so the background worker can POST page text to it. When the
 * server requires sign-in, the username and password are exchanged for a
 * token at /api/login; only the token is stored, never the password. The
 * server sends no CORS headers, so every request needs that host permission.
 */

const STORAGE_KEY = "serverOrigin";
const TOKEN_KEY = "authToken";
const TOKEN_SERVER_KEY = "authServer";
const TOKEN_USER_KEY = "authUser";
// Set by background.js when it opens this page: "access" or "sign-in".
const NOTICE_KEY = "optionsNotice";
const FALLBACK_ORIGIN = "http://127.0.0.1:8000";
const TEST_TIMEOUT_MS = 8_000;

const form = document.getElementById("settings");
const input = document.getElementById("origin");
const usernameInput = document.getElementById("username");
const passwordInput = document.getElementById("password");
const status = document.getElementById("status");
const defaultLabel = document.getElementById("default-origin");
const resetButton = document.getElementById("reset");
const account = document.getElementById("account");
const accountLabel = document.getElementById("account-label");
const signOutButton = document.getElementById("sign-out");

let defaultOrigin = FALLBACK_ORIGIN;
let saveSeq = 0;

function setStatus(message, tone) {
  status.textContent = message || "";
  status.className = message ? `status ${tone || "ok"}` : "status";
}

function normalizeOrigin(value) {
  const text = (value || "").trim();
  if (!text || text.length > 200) {
    return "";
  }
  let parsed;
  try {
    parsed = new URL(text);
  } catch (_) {
    return "";
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return "";
  }
  if (parsed.username || parsed.password) {
    return "";
  }
  if (!/^(\/[A-Za-z0-9_-]+)*\/?$/.test(parsed.pathname) || parsed.search || parsed.hash) {
    return "";
  }
  return parsed.origin + parsed.pathname.replace(/\/$/, "");
}

async function hasAccess(origin) {
  try {
    return await chrome.permissions.contains({ origins: [`${new URL(origin).origin}/*`] });
  } catch (_) {
    return false;
  }
}

async function storedAuth() {
  try {
    return await chrome.storage.local.get([TOKEN_KEY, TOKEN_SERVER_KEY, TOKEN_USER_KEY]);
  } catch (_) {
    return {};
  }
}

async function tokenFor(origin) {
  const stored = await storedAuth();
  return stored[TOKEN_SERVER_KEY] === origin ? stored[TOKEN_KEY] || "" : "";
}

async function showAccount(origin) {
  const stored = await storedAuth();
  const signedIn = Boolean(stored[TOKEN_KEY]) && stored[TOKEN_SERVER_KEY] === origin;
  account.hidden = !signedIn;
  accountLabel.textContent = signedIn ? stored[TOKEN_USER_KEY] || "your account" : "";
}

async function loadSettings() {
  let settings = null;
  try {
    settings = await chrome.runtime.sendMessage({ type: "get-settings" });
  } catch (_) {
    settings = null;
  }

  if (!settings || !settings.serverOrigin) {
    try {
      const stored = await chrome.storage.local.get(STORAGE_KEY);
      settings = {
        serverOrigin: stored[STORAGE_KEY] || FALLBACK_ORIGIN,
        defaultServerOrigin: FALLBACK_ORIGIN,
      };
    } catch (_) {
      settings = {
        serverOrigin: FALLBACK_ORIGIN,
        defaultServerOrigin: FALLBACK_ORIGIN,
      };
    }
  }

  defaultOrigin = normalizeOrigin(settings.defaultServerOrigin) || FALLBACK_ORIGIN;
  input.value = normalizeOrigin(settings.serverOrigin) || defaultOrigin;
  defaultLabel.textContent = defaultOrigin;
  await showAccount(input.value);
}

/** Say why the toolbar icon opened this page, once. */
async function showNotice() {
  let notice = "";
  try {
    notice = (await chrome.storage.session.get(NOTICE_KEY))[NOTICE_KEY] || "";
    await chrome.storage.session.remove(NOTICE_KEY);
  } catch (_) {
    return;
  }
  if (notice === "sign-in") {
    setStatus(
      "The page was not sent: the server needs you to sign in. Enter your username and " +
      "password, save, then send the page again.",
      "warn",
    );
    // The saved sign-in, if any, no longer works.
    account.hidden = true;
    usernameInput.focus();
  } else if (notice === "access") {
    setStatus(
      "The page was not sent: Chrome has not allowed the extension to reach this server. " +
      "Click Save and allow access, then send the page again.",
      "warn",
    );
  }
}

async function fetchWithTimeout(url, init) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TEST_TIMEOUT_MS);
  try {
    return await fetch(url, { ...(init || {}), signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

function describeFetchError(error) {
  return error && error.name === "AbortError"
    ? "the request timed out"
    : (error && error.message) || "unknown error";
}

async function readJson(response) {
  try {
    return await response.json();
  } catch (_) {
    return null;
  }
}

/** The server's own message, or a plain sentence when a proxy answered instead. */
function serverError(status, data) {
  if (data && typeof data.error === "string" && data.error.trim()) {
    return data.error.trim();
  }
  if (status === 404) {
    return "Wisdom Extractor was not found at this address. Check it, including any path such as /wisdom.";
  }
  if (status === 429) {
    return "The server is busy. Wait a minute, then try again.";
  }
  if (status === 502 || status === 503 || status === 504) {
    return "Wisdom Extractor is not running right now. Wait a minute, then try again.";
  }
  return `The server gave an unexpected answer (HTTP ${status}). Check the address, then try again.`;
}

const NOT_WISDOM = "The server did not answer like Wisdom Extractor. Check the address, " +
  "including any path such as /wisdom.";

/** Exchange the username and password for a token; returns an error message or "". */
async function signIn(origin, username, password) {
  let response;
  try {
    response = await fetchWithTimeout(`${origin}/api/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
  } catch (error) {
    return `Could not reach ${origin} to sign in (${describeFetchError(error)}).`;
  }
  const data = await readJson(response);
  if (!response.ok) {
    return serverError(response.status, data);
  }
  if (!data) {
    return NOT_WISDOM;
  }
  if (!data.token) {
    // The server does not require sign-in; nothing to store.
    await chrome.storage.local.remove([TOKEN_KEY, TOKEN_SERVER_KEY, TOKEN_USER_KEY]);
    return "";
  }
  await chrome.storage.local.set({
    [TOKEN_KEY]: data.token,
    [TOKEN_SERVER_KEY]: origin,
    [TOKEN_USER_KEY]: username,
  });
  return "";
}

/** Ask the server to end a session. Best effort: older servers answer 404. */
async function revokeToken(server, token) {
  if (!server || !token || !(await hasAccess(server))) {
    return;
  }
  try {
    await fetchWithTimeout(`${server}/api/logout`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: "{}",
    });
  } catch (_) {
    // The token is already forgotten here, and it expires on the server.
  }
}

async function testConnection(origin, seq) {
  try {
    const token = await tokenFor(origin);
    const response = await fetchWithTimeout(`${origin}/api/config`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (seq !== saveSeq) {
      return;
    }
    if (response.status === 401) {
      setStatus(
        `Saved, but ${origin} requires sign-in. Enter your username and password, then save again.`,
        "warn",
      );
      return;
    }
    const data = await readJson(response);
    if (seq !== saveSeq) {
      return;
    }
    if (!response.ok || !data) {
      setStatus(
        `Saved, but the connection check failed. ${response.ok ? NOT_WISDOM : serverError(response.status, data)}`,
        "warn",
      );
      return;
    }
    setStatus(`Saved. Connected to ${origin}.`, "ok");
  } catch (error) {
    if (seq !== saveSeq) {
      return;
    }
    setStatus(
      `Saved, but could not reach ${origin}. Make sure the web server is running. ` +
      `(${describeFetchError(error)})`,
      "warn",
    );
  }
}

async function saveOrigin(value) {
  const seq = ++saveSeq;
  const origin = normalizeOrigin(value);
  if (!origin) {
    setStatus(
      "Enter the server address, including http:// or https:// — for example " +
      "http://orca:8000 or https://orca.example.ts.net/wisdom.",
      "error",
    );
    input.focus();
    return;
  }

  setStatus(`Saving ${origin}…`, "ok");

  const permissionOrigin = new URL(origin).origin;
  let granted = false;
  try {
    granted = await chrome.permissions.request({ origins: [`${permissionOrigin}/*`] });
  } catch (error) {
    if (seq !== saveSeq) {
      return;
    }
    setStatus(
      `Chrome could not request access to ${permissionOrigin}: ${(error && error.message) || error}`,
      "error",
    );
    return;
  }
  if (seq !== saveSeq) {
    return;
  }
  if (!granted) {
    setStatus(
      `Chrome did not grant access to ${permissionOrigin}. The extension needs permission to send pages there.`,
      "error",
    );
    return;
  }

  try {
    await chrome.storage.local.set({ [STORAGE_KEY]: origin });
  } catch (error) {
    if (seq !== saveSeq) {
      return;
    }
    setStatus(`Could not save the server address: ${(error && error.message) || error}`, "error");
    return;
  }
  if (seq !== saveSeq) {
    return;
  }
  input.value = origin;

  const username = usernameInput.value.trim();
  const password = passwordInput.value;
  if (username || password) {
    if (!username || !password) {
      setStatus("Enter both your username and password to sign in.", "error");
      return;
    }
    setStatus(`Signing in to ${origin}…`, "ok");
    const error = await signIn(origin, username, password);
    if (seq !== saveSeq) {
      return;
    }
    if (error) {
      setStatus(`Saved the address, but could not sign in: ${error}`, "error");
      return;
    }
    passwordInput.value = "";
  }

  await showAccount(origin);
  setStatus(`Saved. Sending pages to ${origin}.`, "ok");
  await testConnection(origin, seq);
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  void saveOrigin(input.value);
});

resetButton.addEventListener("click", () => {
  input.value = defaultOrigin;
  void saveOrigin(defaultOrigin);
});

signOutButton.addEventListener("click", async () => {
  saveSeq += 1;
  const stored = await storedAuth();
  await chrome.storage.local.remove([TOKEN_KEY, TOKEN_SERVER_KEY, TOKEN_USER_KEY]);
  await showAccount(normalizeOrigin(input.value));
  setStatus("Signed out. Pages will not be sent until you sign in again.", "ok");
  await revokeToken(stored[TOKEN_SERVER_KEY], stored[TOKEN_KEY]);
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "session" && changes[NOTICE_KEY] && changes[NOTICE_KEY].newValue) {
    void showNotice();
  }
});

void loadSettings().then(showNotice);
