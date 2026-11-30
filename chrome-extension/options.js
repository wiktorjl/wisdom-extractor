/**
 * Options page for the Wisdom Extractor extension.
 *
 * The server address is stored in chrome.storage.local. Saving requests an
 * optional host permission for exactly that origin so the background worker
 * can POST page text to it.
 */

const STORAGE_KEY = "serverOrigin";
const FALLBACK_ORIGIN = "http://127.0.0.1:8000";
const TEST_TIMEOUT_MS = 8_000;

const form = document.getElementById("settings");
const input = document.getElementById("origin");
const status = document.getElementById("status");
const defaultLabel = document.getElementById("default-origin");
const resetButton = document.getElementById("reset");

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
  if (parsed.pathname !== "/" || parsed.search || parsed.hash) {
    return "";
  }
  return parsed.origin;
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
}

async function testConnection(origin, seq) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TEST_TIMEOUT_MS);
  try {
    const response = await fetch(`${origin}/api/config`, { signal: controller.signal });
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }
    await response.json();
    if (seq !== saveSeq) {
      return;
    }
    setStatus(`Saved. Connected to ${origin}.`, "ok");
  } catch (error) {
    if (seq !== saveSeq) {
      return;
    }
    const message = error && error.name === "AbortError"
      ? "the request timed out"
      : (error && error.message) || "unknown error";
    setStatus(
      `Saved, but could not reach ${origin}. Make sure the web server is running. (${message})`,
      "warn",
    );
  } finally {
    clearTimeout(timer);
  }
}

async function saveOrigin(value) {
  const seq = ++saveSeq;
  const origin = normalizeOrigin(value);
  if (!origin) {
    setStatus(
      "Enter just the server address, including http:// or https:// — for example http://orca:8000.",
      "error",
    );
    input.focus();
    return;
  }

  setStatus(`Saving ${origin}…`, "ok");

  let granted = false;
  try {
    granted = await chrome.permissions.request({ origins: [`${origin}/*`] });
  } catch (error) {
    if (seq !== saveSeq) {
      return;
    }
    setStatus(
      `Chrome could not request access to ${origin}: ${(error && error.message) || error}`,
      "error",
    );
    return;
  }
  if (seq !== saveSeq) {
    return;
  }
  if (!granted) {
    setStatus(
      `Chrome did not grant access to ${origin}. The extension needs permission to send pages there.`,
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

void loadSettings();
