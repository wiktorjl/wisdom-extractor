/**
 * Wisdom Extractor Chrome extension.
 *
 * Clicking the toolbar icon reads the active tab, sends the page text to the
 * Wisdom Extractor server, and confirms the send with a toast and a toolbar
 * badge. It never navigates or redirects the tab. When only the Options page
 * can fix a problem (sign-in, server access), it opens that page.
 */

// The server URL: an origin plus an optional path prefix, such as
// https://orca.example.ts.net/wisdom. The served zip rewrites this line.
const SERVER_ORIGIN = "http://127.0.0.1:8000";
const STORAGE_KEY = "serverOrigin";
// A sign-in token from the server's /api/login, and the server URL it is for.
const TOKEN_KEY = "authToken";
const TOKEN_SERVER_KEY = "authServer";
// Tells the Options page why it was opened.
const NOTICE_KEY = "optionsNotice";
const REQUEST_TIMEOUT_MS = 30_000;
const BADGE_MS = 6_000;
const BADGE_ERROR_MS = 9_000;

const inFlight = new Set();
let badgeTimer = null;

chrome.action.onClicked.addListener((tab) => {
  void sendPage(tab).catch((error) => {
    console.error("Wisdom Extractor:", error);
  });
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || message.type !== "get-settings") {
    return false;
  }
  void getServerOrigin()
    .then((serverOrigin) => {
      sendResponse({ serverOrigin, defaultServerOrigin: SERVER_ORIGIN });
    })
    .catch(() => {
      sendResponse({ serverOrigin: SERVER_ORIGIN, defaultServerOrigin: SERVER_ORIGIN });
    });
  return true;
});

async function sendPage(tab) {
  if (!tab || typeof tab.id !== "number" || inFlight.has(tab.id)) {
    return;
  }

  inFlight.add(tab.id);
  try {
    await setTitle(tab.id, "");
    await setBadge("…", "#b85c38");
    const video = isYouTubeVideo(tab.url);
    await showToast(
      tab.id,
      video ? "Reading this video’s transcript…" : "Reading this page…",
      "pending",
    );

    let body;
    let title;
    if (video) {
      const transcript = await readYouTubeTranscript(tab.id);
      title = transcript.title;
      body = { youtube: transcript, title: transcript.title || "", url: tab.url };
    } else {
      const page = await readPage(tab.id);
      if (!page || !page.text || !page.text.trim()) {
        throw new Error("This page has no readable text.");
      }
      title = page.title;
      body = { text: page.text, title: page.title, url: page.url };
    }

    const result = await postSummary(body);
    const fallback = video ? "This video" : "This page";
    const label = title ? `“${truncate(title, 72)}”` : fallback;

    await setBadge("✓", "#2a9d8f");
    await showToast(
      tab.id,
      `${label} sent to Wisdom Extractor. Keep reading — the summary will appear in your history.`,
      "success",
    );
    scheduleBadgeClear(BADGE_MS);
    return result;
  } catch (error) {
    const message = describeError(error);
    await setBadge("!", "#9a3d22");
    // The toast cannot appear on every page, so the icon's tooltip has the reason too.
    await setTitle(tab.id, message);
    await showToast(tab.id, message, "error");
    scheduleBadgeClear(BADGE_ERROR_MS);
    if (error && error.optionsNotice) {
      await openOptions(error.optionsNotice);
    }
  } finally {
    inFlight.delete(tab.id);
  }
}

async function readPage(tabId) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func: extractPageText,
  });
  return (results && results[0] && results[0].result) || null;
}

/**
 * True for a YouTube video page. The server is usually on a VPS whose
 * datacenter IP YouTube blocks, so the transcript is read here, in the
 * reader's own browser session, and only the text is sent to the server.
 */
function isYouTubeVideo(url) {
  let parsed;
  try {
    parsed = new URL(url || "");
  } catch (_) {
    return false;
  }
  if (!/^(www\.|m\.)?youtube\.com$/.test(parsed.hostname)) {
    return false;
  }
  return (parsed.pathname === "/watch" && parsed.searchParams.has("v")) ||
    /^\/(shorts|live)\/[A-Za-z0-9_-]{11}/.test(parsed.pathname);
}

async function readYouTubeTranscript(tabId) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    world: "MAIN",
    func: extractYouTubeTranscript,
  });
  const result = results && results[0] && results[0].result;
  if (!result) {
    throw new Error("Could not read this video’s transcript. Reload the page and try again.");
  }
  if (result.error) {
    throw new Error(result.error);
  }
  if (!Array.isArray(result.cues) || !result.cues.length) {
    throw new Error("This video’s transcript is empty.");
  }
  return result;
}

/** An error that the reader fixes on the Options page: "access" or "sign-in". */
function optionsError(notice, message) {
  const error = new Error(message);
  error.optionsNotice = notice;
  return error;
}

/** Chrome shows the Options tab that is already open, if there is one. */
async function openOptions(notice) {
  try {
    await chrome.storage.session.set({ [NOTICE_KEY]: notice });
  } catch (_) {
    // The page still opens, without the explanation.
  }
  try {
    await chrome.runtime.openOptionsPage();
  } catch (_) {
    // The toast and the tooltip name the Options page.
  }
}

async function postSummary(body) {
  const origin = await getServerOrigin();
  let granted = false;
  try {
    granted = await chrome.permissions.contains({ origins: [`${new URL(origin).origin}/*`] });
  } catch (_) {
    granted = false;
  }
  if (!granted) {
    throw optionsError(
      "access",
      `The extension is not allowed to reach ${origin}. ` +
      "Open the extension's Options page and save the server address.",
    );
  }

  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);

  try {
    const headers = { "Content-Type": "application/json" };
    const token = await getAuthToken(origin);
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    const response = await fetch(`${origin}/api/summarize`, {
      method: "POST",
      headers,
      body: JSON.stringify(body),
      signal: controller.signal,
    });

    const raw = await response.text();
    let data = null;
    try {
      data = raw ? JSON.parse(raw) : null;
    } catch (_) {
      data = null;
    }

    if (response.status === 401) {
      throw optionsError(
        "sign-in",
        "Wisdom Extractor needs you to sign in. Open the extension's Options page " +
        "and enter your username and password.",
      );
    }
    if (!response.ok) {
      throw new Error(serverError(response.status, data));
    }
    if (!data || !data.job_id) {
      throw new Error(
        `The server at ${origin} did not answer like Wisdom Extractor. ` +
        "Check the server address in the extension's Options page.",
      );
    }
    return data;
  } finally {
    clearTimeout(timeout);
  }
}

/** The server's own message, or a plain sentence when a proxy answered instead. */
function serverError(status, data) {
  if (data && typeof data.error === "string" && data.error.trim()) {
    return data.error.trim();
  }
  if (status === 413) {
    return "This page is too long for the server to accept.";
  }
  if (status === 429) {
    return "The server is busy. Wait a minute, then try again.";
  }
  if (status === 502 || status === 503 || status === 504) {
    return "Wisdom Extractor is not running right now. Wait a minute, then try again.";
  }
  return `The server could not take this page (HTTP ${status}). Try again, or check the server ` +
    "address in the extension's Options page.";
}

/** Set the toolbar icon's tooltip for one tab; an empty message restores the default. */
async function setTitle(tabId, message) {
  const title = message
    ? `Wisdom Extractor: ${message}`
    : chrome.runtime.getManifest().action.default_title;
  try {
    await chrome.action.setTitle({ tabId, title });
  } catch (_) {
    // The tab was closed.
  }
}

async function setBadge(text, color) {
  clearTimeout(badgeTimer);
  badgeTimer = null;
  await chrome.action.setBadgeText({ text });
  if (color) {
    await chrome.action.setBadgeBackgroundColor({ color });
  }
}

function scheduleBadgeClear(delay) {
  clearTimeout(badgeTimer);
  badgeTimer = setTimeout(() => {
    badgeTimer = null;
    if (inFlight.size > 0) {
      return;
    }
    void chrome.action.setBadgeText({ text: "" });
  }, delay);
}

function normalizeOrigin(value) {
  if (typeof value !== "string") {
    return "";
  }
  const text = value.trim();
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

async function getServerOrigin() {
  try {
    const stored = await chrome.storage.local.get(STORAGE_KEY);
    return normalizeOrigin(stored[STORAGE_KEY]) || SERVER_ORIGIN;
  } catch (_) {
    return SERVER_ORIGIN;
  }
}

async function getAuthToken(origin) {
  try {
    const stored = await chrome.storage.local.get([TOKEN_KEY, TOKEN_SERVER_KEY]);
    // A token only goes to the server that issued it.
    return stored[TOKEN_SERVER_KEY] === origin ? stored[TOKEN_KEY] || "" : "";
  } catch (_) {
    return "";
  }
}

function truncate(value, limit) {
  if (!value || value.length <= limit) {
    return value;
  }
  // Do not leave half of an emoji or other surrogate pair at the cut.
  return `${value.slice(0, limit - 1).replace(/[\uD800-\uDBFF]$/, "")}…`;
}

function describeError(error) {
  const raw = error && error.message ? error.message : String(error || "Unknown error");

  if (error && error.name === "AbortError") {
    return "The web server took too long to answer. Try again with a shorter page.";
  }
  if (/failed to fetch|networkerror|load failed/i.test(raw)) {
    return "Could not reach Wisdom Extractor. Check the server address in the extension's " +
      "Options page and make sure the web server is running.";
  }
  // executeScript's refusals; the server's own access is checked before sending.
  if (/cannot access|cannot be scripted|missing host permission|chrome:\/\//i.test(raw)) {
    return "Chrome does not allow extensions to read this page.";
  }
  return raw;
}

/**
 * Runs in the page. Keep this function self-contained: chrome.scripting
 * serializes it and runs it in the tab's isolated world.
 */
function extractPageText() {
  const clean = (value) =>
    (value || "")
      .replace(/\u00a0/g, " ")
      .replace(/\r\n?/g, "\n")
      .replace(/[ \t]+\n/g, "\n")
      .replace(/\n{3,}/g, "\n\n")
      .trim();

  const bodyText = clean(document.body ? document.body.innerText : "");
  const articles = Array.from(document.querySelectorAll("article"))
    .filter((node) => !node.parentElement || !node.parentElement.closest("article"))
    .map((node) => clean(node.innerText))
    .filter((text) => text.length >= 800);

  let text = bodyText;

  if (articles.length === 1) {
    // A single article element is the page's content on most news and blog
    // pages. The server sanitizes any remaining decoration.
    text = articles[0];
  } else if (articles.length > 1) {
    // An index or feed page. Use one article only when it dominates the page;
    // otherwise send the whole page and let the server's sanitizer work.
    const longest = articles.reduce((a, b) => (a.length >= b.length ? a : b));
    if (longest.length >= bodyText.length * 0.6) {
      text = longest;
    }
  } else {
    const main = document.querySelector("main, [role='main']");
    const mainText = clean(main ? main.innerText : "");
    if (mainText.length >= 800) {
      text = mainText;
    }
  }

  return {
    text,
    title: document.title || "",
    url: location.href,
  };
}

/**
 * Runs in the YouTube page's main world: it needs the page's player and
 * config objects. Keep it self-contained, like extractPageText. Requests go
 * out from the reader's browser with their own session, which is what lets
 * this work while the server sits on a datacenter IP that YouTube blocks.
 *
 * Returns { video_id, title, channel, published, duration_seconds, language,
 * caption_kind, cues: [{ start_ms, duration_ms, text }] } or { error }. It
 * tries, in order:
 *   1. the chosen caption track's timedtext URL;
 *   2. the modern transcript panel's data (youtubei get_panel), which is what
 *      "Show transcript" loads and needs no proof-of-origin token;
 *   3. the timedtext URL with the proof-of-origin token the player itself
 *      uses (captions are switched on briefly to obtain it, then restored);
 *   4. the rows of the "Show transcript" panel in the page.
 * youtubei get_transcript is not used: YouTube answers it with
 * FAILED_PRECONDITION for every client.
 */
async function extractYouTubeTranscript() {
  const FETCH_TIMEOUT_MS = 15_000;
  const PLAYER_WAIT_MS = 6_000;
  const PANEL_WAIT_MS = 8_000;
  const MODERN_PANEL = "PAmodern_transcript_view";

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const languageBase = (code) => String(code || "").toLowerCase().split(/[-_]/)[0];
  const tried = [];

  // Resolves to { status, text }; status 0 means the request did not complete.
  async function request(url, init) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
    try {
      const response = await fetch(url, { ...(init || {}), signal: controller.signal });
      return { status: response.status, text: response.ok ? await response.text() : "" };
    } catch (_) {
      return { status: 0, text: "" };
    } finally {
      clearTimeout(timer);
    }
  }

  const describe = (response) => (response.status === 0 ? "no response"
    : response.status !== 200 ? `HTTP ${response.status}`
      : response.text ? "no captions in the response" : "empty response");

  function parseJson(text) {
    try {
      return text ? JSON.parse(text) : null;
    } catch (_) {
      return null;
    }
  }

  function currentVideoId() {
    const url = new URL(location.href);
    if (url.pathname === "/watch") {
      const id = url.searchParams.get("v") || "";
      return /^[A-Za-z0-9_-]{11}$/.test(id) ? id : "";
    }
    const match = url.pathname.match(/^\/(?:shorts|live)\/([A-Za-z0-9_-]{11})/);
    return match ? match[1] : "";
  }

  // The JSON object literal that follows `marker` in an HTML page.
  function jsonAfter(source, marker) {
    const at = source.indexOf(marker);
    const start = at < 0 ? -1 : source.indexOf("{", at + marker.length);
    if (start < 0) {
      return null;
    }
    let depth = 0;
    let inString = false;
    let escaped = false;
    for (let i = start; i < source.length; i += 1) {
      const ch = source[i];
      if (inString) {
        if (escaped) escaped = false;
        else if (ch === "\\") escaped = true;
        else if (ch === "\"") inString = false;
      } else if (ch === "\"") {
        inString = true;
      } else if (ch === "{") {
        depth += 1;
      } else if (ch === "}") {
        depth -= 1;
        if (depth === 0) {
          return parseJson(source.slice(start, i + 1));
        }
      }
    }
    return null;
  }

  // Values of every `key` in a nested object, depth first.
  function collect(node, key, out = [], depth = 0) {
    if (!node || typeof node !== "object" || depth > 80) {
      return out;
    }
    if (Array.isArray(node)) {
      for (const item of node) collect(item, key, out, depth + 1);
      return out;
    }
    for (const [name, value] of Object.entries(node)) {
      if (name === key) out.push(value);
      else collect(value, key, out, depth + 1);
    }
    return out;
  }

  let watchPage = null;
  async function loadWatchPage(videoId) {
    if (!watchPage) {
      const { text } = await request(`/watch?v=${encodeURIComponent(videoId)}`);
      watchPage = {
        player: jsonAfter(text, "ytInitialPlayerResponse = "),
        data: jsonAfter(text, "ytInitialData = "),
      };
    }
    return watchPage;
  }

  const isFor = (response, videoId) =>
    Boolean(response && response.videoDetails && response.videoDetails.videoId === videoId);

  const captionTracks = (response) => {
    const list = response && response.captions &&
      response.captions.playerCaptionsTracklistRenderer;
    const tracks = list && Array.isArray(list.captionTracks) ? list.captionTracks : [];
    return tracks.filter((track) => track && typeof track.baseUrl === "string");
  };

  // The page's own player response is current after in-app navigation;
  // window.ytInitialPlayerResponse only describes the first video loaded.
  async function playerResponse(videoId) {
    const player = document.getElementById("movie_player");
    let live = null;
    try {
      live = player && typeof player.getPlayerResponse === "function"
        ? player.getPlayerResponse()
        : null;
    } catch (_) {
      live = null;
    }
    const candidates = [live, window.ytInitialPlayerResponse]
      .filter((response) => isFor(response, videoId));
    const withCaptions = candidates.find((response) => captionTracks(response).length);
    if (withCaptions) {
      return withCaptions;
    }
    // The page's copy may lack captions; a fresh copy of the watch page is
    // authoritative. If that fails too, report what the player knows.
    const page = await loadWatchPage(videoId);
    return isFor(page.player, videoId) ? page.player : candidates[0] || null;
  }

  // Captions in the spoken language: a human-made track if there is one,
  // otherwise the automatic (ASR) track.
  function pickTrack(tracks) {
    const manual = tracks.filter((track) => track.kind !== "asr");
    const asr = tracks.find((track) => track.kind === "asr");
    if (asr) {
      const spoken = languageBase(asr.languageCode);
      return manual.find((track) => languageBase(track.languageCode) === spoken) || asr;
    }
    const preferred = languageBase(navigator.language);
    return manual.find((track) => languageBase(track.languageCode) === preferred) ||
      manual[0] || tracks[0];
  }

  function cuesFromJson3(text) {
    const data = parseJson(text);
    if (!data || !Array.isArray(data.events)) {
      return null;
    }
    const cues = [];
    for (const event of data.events) {
      if (!event || !Array.isArray(event.segs)) continue;
      const line = event.segs.map((seg) => (seg && seg.utf8) || "").join("")
        .replace(/\s+/g, " ").trim();
      if (!line) continue;
      cues.push({
        start_ms: Math.max(0, Number(event.tStartMs) || 0),
        duration_ms: Math.max(0, Number(event.dDurationMs) || 0),
        text: line,
      });
    }
    return cues.length ? cues : null;
  }

  function timestampMs(text) {
    const parts = String(text || "").trim().split(":");
    if (!parts.length || parts.some((part) => !/^\d+$/.test(part))) return 0;
    return parts.reduce((total, part) => total * 60 + Number(part), 0) * 1000;
  }

  // Panel rows carry only a start time; each lasts until the next one.
  function withDurations(cues) {
    cues.sort((a, b) => a.start_ms - b.start_ms);
    cues.forEach((cue, index) => {
      const next = cues[index + 1];
      cue.duration_ms = next ? Math.max(0, next.start_ms - cue.start_ms) : 0;
    });
    return cues.length ? cues : null;
  }

  function timedTextUrl(track, extraParams) {
    const url = new URL(track.baseUrl, location.origin);
    if (extraParams) {
      for (const [name, value] of extraParams) {
        if (!url.searchParams.has(name) && name !== "tlang" && name !== "fmt") {
          url.searchParams.set(name, value);
        }
      }
      // As yt-dlp does for tokened requests.
      url.searchParams.delete("xosf");
      if (!url.searchParams.has("potc")) url.searchParams.set("potc", "1");
      if (!url.searchParams.has("c")) url.searchParams.set("c", "WEB");
    }
    url.searchParams.set("fmt", "json3");
    return url.href;
  }

  async function fromTimedText(track, extraParams, label) {
    const response = await request(timedTextUrl(track, extraParams));
    const cues = response.status === 200 ? cuesFromJson3(response.text) : null;
    if (!cues) tried.push(`${label}: ${describe(response)}`);
    return cues;
  }

  function innertube() {
    const config = window.ytcfg && typeof window.ytcfg.get === "function" ? window.ytcfg : null;
    const context = config && config.get("INNERTUBE_CONTEXT");
    if (!context) {
      return null;
    }
    const headers = { "Content-Type": "application/json" };
    const clientName = config.get("INNERTUBE_CONTEXT_CLIENT_NAME");
    const clientVersion = config.get("INNERTUBE_CONTEXT_CLIENT_VERSION");
    if (clientName) headers["X-Youtube-Client-Name"] = String(clientName);
    if (clientVersion) headers["X-Youtube-Client-Version"] = String(clientVersion);
    return { context, headers };
  }

  // The "Show transcript" button's parameters, from the page data when it
  // has them, otherwise built the same way: field 149 { 1: videoId, 3: 1 }.
  async function modernPanelParams(videoId) {
    const fromData = (data) => {
      const commands = collect(data, "updateEngagementPanelContentCommand");
      const command = commands.find((item) => item && item.contentSourcePanelIdentifier &&
        item.contentSourcePanelIdentifier.tag === MODERN_PANEL && item.globalConfiguration &&
        typeof item.globalConfiguration.params === "string");
      return command ? command.globalConfiguration.params : null;
    };
    const initial = window.ytInitialData;
    const endpoint = initial && initial.currentVideoEndpoint &&
      initial.currentVideoEndpoint.watchEndpoint;
    let params = endpoint && endpoint.videoId === videoId ? fromData(initial) : null;
    if (!params) {
      params = fromData((await loadWatchPage(videoId)).data);
    }
    return params || btoa(String.fromCharCode(0xaa, 0x09, 0x0f, 0x0a, 0x0b) + videoId +
      String.fromCharCode(0x18, 0x01));
  }

  async function fromTranscriptPanelData(videoId) {
    const client = innertube();
    if (!client) {
      tried.push("transcript panel: no YouTube client config on the page");
      return null;
    }
    const body = JSON.stringify({
      context: client.context,
      panelId: MODERN_PANEL,
      params: await modernPanelParams(videoId),
    });
    const url = "/youtubei/v1/get_panel?prettyPrint=false";
    let response = await request(url, { method: "POST", headers: client.headers, body });
    if (response.status === 401 || response.status === 403) {
      // A signed-in session without YouTube's auth header can be refused;
      // the transcript of a public video does not need the session.
      response = await request(url, {
        method: "POST", headers: client.headers, body, credentials: "omit",
      });
    }
    const cues = collect(parseJson(response.text), "transcriptSegmentViewModel").map((segment) => ({
      start_ms: timestampMs(segment && segment.timestamp),
      duration_ms: 0,
      text: String((segment && segment.simpleText) || "").replace(/\s+/g, " ").trim(),
    })).filter((cue) => cue.text);
    if (!cues.length) {
      tried.push(`transcript panel: ${describe(response)}`);
      return null;
    }
    return withDurations(cues);
  }

  function tokenUrl(name, videoId) {
    if (typeof name !== "string" || !name.includes("/api/timedtext")) {
      return null;
    }
    try {
      const url = new URL(name);
      return url.searchParams.get("v") === videoId && url.searchParams.get("pot") ? url : null;
    } catch (_) {
      return null;
    }
  }

  // YouTube requires a proof-of-origin token ("pot") on most caption
  // requests. The player adds one when it loads captions itself, so watch for
  // that request and reuse its token for the track chosen above.
  async function playerCaptionRequest(videoId) {
    const earlier = performance.getEntriesByType("resource")
      .map((entry) => tokenUrl(entry.name, videoId)).filter(Boolean);
    if (earlier.length) {
      return earlier[earlier.length - 1];
    }
    if (typeof PerformanceObserver !== "function") {
      return null;
    }
    const player = document.getElementById("movie_player");
    const button = document.querySelector(".ytp-subtitles-button");
    const toggle = player && typeof player.toggleSubtitles === "function"
      ? () => player.toggleSubtitles()
      : button ? () => button.click() : null;
    const isOn = player && typeof player.isSubtitlesOn === "function"
      ? () => player.isSubtitlesOn()
      : button ? () => button.getAttribute("aria-pressed") === "true" : null;
    if (!toggle || !isOn) {
      return null;
    }
    let observer = null;
    let restore = false;
    try {
      const seen = new Promise((resolve) => {
        observer = new PerformanceObserver((list) => {
          for (const entry of list.getEntries()) {
            const url = tokenUrl(entry.name, videoId);
            if (url) resolve(url);
          }
        });
        observer.observe({ type: "resource", buffered: true });
        setTimeout(() => resolve(null), PLAYER_WAIT_MS);
      });
      if (isOn()) {
        // Captions are on but their request is no longer in the page's
        // resource buffer (it holds a few hundred entries): reload them.
        toggle();
        toggle();
      } else {
        toggle();
        restore = true;
      }
      return await seen;
    } finally {
      if (observer) observer.disconnect();
      if (restore) {
        try {
          toggle();
        } catch (_) {
          // Leaving captions on is harmless.
        }
      }
    }
  }

  // Last resort: open the description's "Show transcript" panel and read its
  // rows. Current YouTube renders transcript-segment-view-model rows; older
  // layouts used ytd-transcript-segment-renderer.
  async function fromTranscriptPanelRows() {
    const layouts = [
      {
        row: "transcript-segment-view-model",
        text: "span[role='text']",
        time: ".ytwTranscriptSegmentViewModelTimestamp",
      },
      { row: "ytd-transcript-segment-renderer", text: ".segment-text", time: ".segment-timestamp" },
    ];
    const present = () => layouts.find((layout) => document.querySelector(layout.row));
    if (!present()) {
      const button = document.querySelector(
        "ytd-video-description-transcript-section-renderer button",
      );
      if (!button) {
        tried.push("transcript rows: no Show transcript button");
        return null;
      }
      button.click();
      for (let waited = 0; waited < PANEL_WAIT_MS && !present(); waited += 250) {
        await sleep(250);
      }
    }
    const layout = present();
    if (!layout) {
      tried.push("transcript rows: the panel showed no rows");
      return null;
    }
    const cues = Array.from(document.querySelectorAll(layout.row)).map((row) => {
      const time = row.querySelector(layout.time);
      // The timestamp carries its own screen-reader text; skip it.
      const spans = Array.from(row.querySelectorAll(layout.text))
        .filter((span) => !time || !time.contains(span));
      return {
        start_ms: timestampMs(time && time.textContent),
        duration_ms: 0,
        text: spans.map((span) => span.textContent || "").join(" ").replace(/\s+/g, " ").trim(),
      };
    }).filter((cue) => cue.text);
    if (!cues.length) {
      tried.push("transcript rows: rows had no text");
      return null;
    }
    return withDurations(cues);
  }

  try {
    const videoId = currentVideoId();
    if (!videoId) {
      return { error: "Open a YouTube video first." };
    }
    const response = await playerResponse(videoId);
    if (!response) {
      return { error: "Could not read this video’s details. Reload the page and try again." };
    }
    const status = response.playabilityStatus || {};
    const tracks = captionTracks(response);
    if (!tracks.length) {
      if (status.status && status.status !== "OK") {
        return {
          error: `YouTube will not play this video${status.reason ? ` (${status.reason})` : ""}, ` +
            "so its transcript cannot be read.",
        };
      }
      return { error: "This video has no captions, so there is no transcript to summarize." };
    }

    const track = pickTrack(tracks);
    let language = track.languageCode || null;
    let captionKind = track.kind === "asr" ? "asr" : "manual";
    let cues = await fromTimedText(track, null, "caption file");
    if (!cues) {
      cues = await fromTranscriptPanelData(videoId);
      if (cues) {
        // The panel shows the video's default track, so describe the
        // captions only when every track agrees.
        const bases = new Set(tracks.map((item) => languageBase(item.languageCode)));
        language = bases.size === 1 ? track.languageCode || null : null;
        captionKind = tracks.every((item) => item.kind === "asr") ? "asr" : null;
      }
    }
    if (!cues) {
      const captured = await playerCaptionRequest(videoId);
      if (captured) {
        cues = await fromTimedText(track, captured.searchParams, "caption file with player token");
      } else {
        tried.push("player token: the player made no caption request");
      }
    }
    if (!cues) {
      language = null;
      captionKind = null;
      cues = await fromTranscriptPanelRows();
    }
    if (!cues) {
      return {
        error: "YouTube did not return this video’s captions. Reload the page and try again. " +
          `(Tried ${tried.join("; ")}.)`,
      };
    }

    const details = response.videoDetails || {};
    const micro = (response.microformat && response.microformat.playerMicroformatRenderer) || {};
    const length = Number(details.lengthSeconds);
    return {
      video_id: videoId,
      title: details.title || document.title.replace(/\s*-\s*YouTube$/, ""),
      channel: details.author || null,
      published: micro.publishDate || micro.uploadDate || null,
      duration_seconds: Number.isFinite(length) && length > 0 ? length : null,
      language,
      caption_kind: captionKind,
      cues,
    };
  } catch (error) {
    return {
      error: `Could not read this video’s transcript: ${(error && error.message) || error}`,
    };
  }
}

/**
 * Runs in the page, like extractPageText. This toast is the acknowledgement
 * that the content was sent; nothing here navigates the reader.
 */
function renderToast(message, tone) {
  const HOST_ID = "wisdom-extractor-toast";
  for (const previous of document.querySelectorAll("[data-wisdom-extractor-toast]")) {
    previous.remove();
  }

  const host = document.createElement("div");
  host.id = HOST_ID;
  host.dataset.wisdomExtractorToast = "true";
  host.style.position = "fixed";
  host.style.left = "50%";
  host.style.bottom = "24px";
  host.style.transform = "translateX(-50%)";
  host.style.zIndex = "2147483647";
  host.style.pointerEvents = "none";
  host.style.fontFamily =
    "ui-sans-serif, system-ui, -apple-system, 'Segoe UI', sans-serif";

  const shadow = host.attachShadow({ mode: "open" });
  const toast = document.createElement("div");
  toast.setAttribute("role", tone === "error" ? "alert" : "status");

  const palettes = {
    pending: {
      background: "#3d2a22",
      color: "#fff8ef",
      icon: "…",
      accent: "#b85c38",
    },
    success: {
      background: "#2f4a42",
      color: "#f4fffb",
      icon: "✓",
      accent: "#2a9d8f",
    },
    error: {
      background: "#4a2a21",
      color: "#fff4ef",
      icon: "!",
      accent: "#d26a4b",
    },
  };
  const palette = palettes[tone] || palettes.pending;

  Object.assign(toast.style, {
    display: "flex",
    alignItems: "center",
    gap: "11px",
    maxWidth: "min(560px, calc(100vw - 40px))",
    padding: "11px 16px 11px 11px",
    borderRadius: "13px",
    background: palette.background,
    color: palette.color,
    boxShadow: "0 16px 40px rgba(20, 10, 5, .28)",
    font: "14px/1.45 ui-sans-serif, system-ui, -apple-system, 'Segoe UI', sans-serif",
    letterSpacing: "0.005em",
    pointerEvents: "none",
  });

  const icon = document.createElement("span");
  icon.textContent = palette.icon;
  Object.assign(icon.style, {
    flex: "none",
    display: "grid",
    placeItems: "center",
    width: "25px",
    height: "25px",
    borderRadius: "8px",
    background: palette.accent,
    color: "#fff9f2",
    fontWeight: "700",
    fontSize: "15px",
  });

  const text = document.createElement("span");
  text.textContent = message;
  text.style.minWidth = "0";

  toast.append(icon, text);
  shadow.append(toast);
  document.documentElement.appendChild(host);

  if (typeof toast.animate === "function" &&
      !matchMedia("(prefers-reduced-motion: reduce)").matches) {
    toast.animate(
      [
        { opacity: 0, transform: "translateY(8px)" },
        { opacity: 1, transform: "translateY(0)" },
      ],
      { duration: 180, easing: "ease-out" },
    );
  }

  // The result's toast replaces a pending one. The limit only matters if the
  // extension stops before it can report; reading a video can take over a minute.
  const lifetimes = { pending: 150_000, success: 5_500, error: 10_000 };
  setTimeout(() => {
    host.remove();
  }, lifetimes[tone] || lifetimes.success);
}

async function showToast(tabId, message, tone) {
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      func: renderToast,
      args: [message, tone],
    });
  } catch (_) {
    // Some tabs cannot be scripted (chrome://, the Web Store, PDF viewers).
    // The toolbar badge and tooltip still report the result.
  }
}
