// Runs the extension's extractYouTubeTranscript() against a stubbed YouTube
// page. Usage: node youtube_page_harness.js <background.js> <scenario>
// Prints {"result": ..., "fetched": [...], "toggles": n} as JSON.
"use strict";

const fs = require("fs");
const vm = require("vm");

const [, , backgroundPath, scenarioName] = process.argv;
const VIDEO = "dQw4w9WgXcQ";
const OTHER = "aaaaaaaaaaa";
const ORIGIN = "https://www.youtube.com";

const json3 = (lines) => JSON.stringify({
  events: [
    { tStartMs: 0, dDurationMs: 1000 },
    ...lines.map((text, i) => ({
      tStartMs: i * 2000,
      dDurationMs: 2000,
      segs: text.split(" ").map((word, j) => ({ utf8: (j ? " " : "") + word })),
    })),
    { tStartMs: 9000, aAppend: 1, segs: [{ utf8: "\n" }] },
  ],
});

const track = (lang, kind, name) => ({
  baseUrl: `${ORIGIN}/api/timedtext?v=${VIDEO}&lang=${lang}${kind ? `&kind=${kind}` : ""}&signature=s`,
  languageCode: lang,
  ...(kind ? { kind } : {}),
  name: { simpleText: name || lang },
});

const playerResponse = (videoId, tracks, extra) => ({
  videoDetails: { videoId, title: "Keeping bees {in} \"cities\"", author: "Urban Apiary", lengthSeconds: "125" },
  playabilityStatus: { status: "OK" },
  microformat: { playerMicroformatRenderer: { publishDate: "2026-03-01" } },
  ...(tracks ? { captions: { playerCaptionsTracklistRenderer: { captionTracks: tracks } } } : {}),
  ...(extra || {}),
});

// The "Show transcript" button command as it appears in ytInitialData.
const panelData = (videoId) => ({
  currentVideoEndpoint: { watchEndpoint: { videoId } },
  engagementPanels: [{ engagementPanelSectionListRenderer: { panelIdentifier: "comments" } }],
  contents: { videoDescriptionTranscriptSectionRenderer: { primaryButton: { buttonRenderer: {
    command: { commandExecutorCommand: { commands: [
      { updateEngagementPanelContentCommand: {
        targetPanelIdentifier: { tag: "engagement-panel-timeline-view-consolidated" },
        contentSourcePanelIdentifier: { tag: "PAmodern_transcript_view" },
        globalConfiguration: { params: "PAGEPARAMS" },
      } },
    ] } },
  } } } },
});

// Shaped like a real youtubei/v1/get_panel answer for PAmodern_transcript_view.
const segment = (timestamp, simpleText) => ({
  timelineItemViewModel: {
    timestamp,
    contentItems: [{ transcriptSegmentViewModel: {
      simpleText, timestamp, style: "TIMELINE_VIEW_STYLE_MODERN_INLINE_TIMESTAMPS",
      timestampA11yLabel: `${timestamp} seconds`,
    } }],
  },
});
const panelResponse = JSON.stringify({
  responseContext: {},
  content: { sectionListRenderer: { contents: [
    { timelineChapterViewModel: { title: "Chapter 1: Intro", index: 0 } },
    segment("0:00", "Would you say anyone needs to learn a  specific language? Nah.  "),
    segment("0:41", "it's like what does that mean? I [music] would say"),
    segment("1:02:03", "late in the talk"),
  ] } },
  frameworkUpdates: {},
});
const BUILT_PARAMS = Buffer.from([0xaa, 0x09, 0x0f, 0x0a, 0x0b, ...Buffer.from(VIDEO), 0x18, 0x01])
  .toString("base64");
const isPanelRequest = (url, init, params) => {
  if (url.pathname !== "/youtubei/v1/get_panel") return false;
  const body = JSON.parse(init.body);
  return body.panelId === "PAmodern_transcript_view" && body.params === params &&
    body.context.client.clientName === "WEB" && init.headers["X-Youtube-Client-Name"] === "1";
};

// Each scenario: page state plus a fetch router (url, init) => body | null (404).
const scenarios = {
  direct: () => ({
    player: playerResponse(VIDEO, [track("de", null, "German"), track("en", "asr"), track("en-GB", null)]),
    route: (url) => url.pathname === "/api/timedtext" && url.searchParams.get("lang") === "en-GB" &&
      url.searchParams.get("fmt") === "json3" ? json3(["Hello there.", "Welcome   back."]) : null,
  }),
  asrOnly: () => ({
    player: playerResponse(VIDEO, [track("fr", null), track("es", "asr")]),
    route: (url) => url.pathname === "/api/timedtext" && url.searchParams.get("lang") === "es"
      ? json3(["hola a todos"]) : null,
  }),
  pot: () => ({
    player: playerResponse(VIDEO, [{ ...track("en", "asr"),
      baseUrl: `${ORIGIN}/api/timedtext?v=${VIDEO}&lang=en&kind=asr&exp=xpe&xosf=1&signature=s` }]),
    subtitlesOn: false,
    // The player's own request: another language, with a pot token.
    playerRequest: `${ORIGIN}/api/timedtext?v=${VIDEO}&lang=de&kind=asr&pot=TOKEN&potc=1&c=WEB&tlang=fr&signature=s`,
    route: (url) => {
      if (url.pathname !== "/api/timedtext") return null;
      return url.searchParams.get("pot") === "TOKEN" && url.searchParams.get("c") === "WEB" &&
        url.searchParams.get("lang") === "en" && !url.searchParams.has("tlang")
        ? json3(["token words"]) : "";
    },
  }),
  potEvicted: () => ({
    player: playerResponse(VIDEO, [track("en", "asr")]),
    subtitlesOn: true,
    playerRequest: `${ORIGIN}/api/timedtext?v=${VIDEO}&lang=en&kind=asr&pot=AGAIN&potc=1&c=WEB`,
    route: (url) => (url.pathname === "/api/timedtext" && url.searchParams.get("pot") === "AGAIN"
      ? json3(["reloaded token"]) : (url.pathname === "/api/timedtext" ? "" : null)),
  }),
  potAlreadyLoaded: () => ({
    player: playerResponse(VIDEO, [track("en", null)]),
    subtitlesOn: true,
    earlierEntries: [
      `${ORIGIN}/api/timedtext?v=${OTHER}&lang=en&pot=WRONG`,
      `${ORIGIN}/api/timedtext?v=${VIDEO}&lang=en&pot=EARLY&c=WEB`,
    ],
    route: (url) => url.pathname === "/api/timedtext" && url.searchParams.get("pot") === "EARLY"
      ? json3(["early token"]) : (url.pathname === "/api/timedtext" ? "" : null),
  }),
  panelData: () => ({
    player: playerResponse(VIDEO, [track("en", "asr")]),
    subtitlesOn: true,
    initialData: panelData(VIDEO),
    route: (url, init) => {
      if (url.pathname === "/api/timedtext") return "";
      return isPanelRequest(url, init, "PAGEPARAMS") ? panelResponse : null;
    },
  }),
  panelDataBuiltParams: () => ({
    player: playerResponse(VIDEO, [track("en", null), track("en", "asr")]),
    initialData: panelData(OTHER),
    route: (url, init) => {
      if (url.pathname === "/api/timedtext") return "";
      return isPanelRequest(url, init, BUILT_PARAMS) ? panelResponse : null;
    },
  }),
  panelDataSignedOut: () => ({
    player: playerResponse(VIDEO, [track("en", "asr")]),
    initialData: panelData(VIDEO),
    route: (url, init) => {
      if (url.pathname === "/api/timedtext") return "";
      if (!isPanelRequest(url, init, "PAGEPARAMS")) return null;
      return init.credentials === "omit" ? panelResponse : { status: 401 };
    },
  }),
  legacyRows: () => ({
    player: playerResponse(VIDEO, [track("en", "asr")]),
    subtitlesOn: true,
    route: (url) => (url.pathname === "/api/timedtext" ? "" : null),
    rows: "legacy",
    panel: [["0:00", "panel one"], ["1:02:03", "panel  two"]],
  }),
  modernRows: () => ({
    player: playerResponse(VIDEO, [track("en", "asr")]),
    subtitlesOn: true,
    route: (url) => (url.pathname === "/api/timedtext" ? "" : null),
    rows: "modern",
    panel: [["0:00", "modern one"], ["0:07", "modern  two"]],
  }),
  staleSpaPage: () => ({
    noPlayer: true,
    initialPlayer: playerResponse(OTHER, [track("en", null)]),
    route: (url) => {
      if (url.pathname === "/watch" && url.searchParams.get("v") === VIDEO) {
        return "<html><script>var ytInitialPlayerResponse = " +
          JSON.stringify(playerResponse(VIDEO, [track("en", null)])) +
          ";var meta = {};</script><script>var ytInitialData = {\"x\":1};</script></html>";
      }
      if (url.pathname === "/api/timedtext" && url.searchParams.get("v") === VIDEO) {
        return json3(["fetched from the watch page"]);
      }
      return null;
    },
  }),
  noCaptions: () => ({
    player: playerResponse(VIDEO, null),
    route: (url) => (url.pathname === "/watch"
      ? `<script>var ytInitialPlayerResponse = ${JSON.stringify(playerResponse(VIDEO, null))};</script>`
      : null),
  }),
  unplayable: () => ({
    player: playerResponse(VIDEO, null, { playabilityStatus: { status: "ERROR", reason: "Video unavailable" } }),
    route: () => null,
  }),
  nothingWorks: () => ({
    player: playerResponse(VIDEO, [track("en", "asr")]),
    subtitlesOn: true,
    route: (url) => (url.pathname === "/api/timedtext" ? "" : null),
  }),
  notAVideo: () => ({ path: "/feed/subscriptions", route: () => null }),
  shorts: () => ({
    path: `/shorts/${VIDEO}`,
    player: playerResponse(VIDEO, [track("en", null)]),
    route: (url) => (url.pathname === "/api/timedtext" ? json3(["short video"]) : null),
  }),
};

const scenario = scenarios[scenarioName]();
const fetched = [];
let toggles = 0;
const observers = [];
const entries = (scenario.earlierEntries || []).map((name) => ({ name }));
let subtitlesOn = Boolean(scenario.subtitlesOn);

function emitPlayerRequest() {
  if (!scenario.playerRequest) return;
  const entry = { name: scenario.playerRequest };
  entries.push(entry);
  for (const callback of observers) callback({ getEntries: () => [entry] });
}

const player = scenario.noPlayer ? null : {
  getPlayerResponse: () => scenario.player,
  isSubtitlesOn: () => subtitlesOn,
  toggleSubtitles: () => {
    toggles += 1;
    subtitlesOn = !subtitlesOn;
    if (subtitlesOn) emitPlayerRequest();
  },
};

// A tiny element stub: textContent, querySelector(All) by exact selector, contains.
function node(textContent, children = {}) {
  const self = {
    textContent,
    querySelector: (selector) => (children[selector] || [])[0] || null,
    querySelectorAll: (selector) => children[selector] || [],
    contains: (other) => other === self ||
      Object.values(children).some((list) => list.some((child) => child.contains(other))),
  };
  return self;
}

const ROWS = {
  legacy: { row: "ytd-transcript-segment-renderer", text: ".segment-text", time: ".segment-timestamp" },
  modern: {
    row: "transcript-segment-view-model",
    text: "span[role='text']",
    time: ".ytwTranscriptSegmentViewModelTimestamp",
  },
};
const panelNodes = [];
const layout = ROWS[scenario.rows];
const panelButton = scenario.panel ? {
  click: () => {
    for (const [time, text] of scenario.panel) {
      if (scenario.rows === "modern") {
        // The timestamp holds its own screen-reader span, which must be skipped.
        const label = node(`${time} seconds`);
        const stamp = node(time, { [layout.text]: [label] });
        panelNodes.push(node(`${time} ${time} seconds ${text}`, {
          [layout.time]: [stamp],
          [layout.text]: [label, node(text)],
        }));
      } else {
        panelNodes.push(node(`${time} ${text}`, {
          [layout.time]: [node(time)],
          [layout.text]: [node(text)],
        }));
      }
    }
  },
} : null;

const document = {
  title: "(3) Keeping bees - YouTube",
  getElementById: (id) => (id === "movie_player" ? player : null),
  querySelector: (selector) => {
    if (layout && selector === layout.row) return panelNodes[0] || null;
    if (selector.startsWith("ytd-video-description-transcript-section-renderer")) return panelButton;
    return null;
  },
  querySelectorAll: (selector) => (layout && selector === layout.row ? panelNodes : []),
};

const path = scenario.path || `/watch?v=${VIDEO}&t=42s`;

async function fakeFetch(input, init) {
  const url = new URL(input, ORIGIN);
  fetched.push(url.href);
  const body = scenario.route(url, init || {});
  const status = body === null ? 404 : typeof body === "object" ? body.status : 200;
  return {
    ok: status === 200,
    status,
    text: async () => (status === 200 ? body : ""),
  };
}

class FakeObserver {
  constructor(callback) {
    this.callback = (list) => callback(list);
  }
  observe() {
    observers.push(this.callback);
  }
  disconnect() {
    observers.splice(observers.indexOf(this.callback), 1);
  }
}

// The extension's service worker, only to read the function's source.
const extensionContext = vm.createContext({
  chrome: {
    action: { onClicked: { addListener() {} } },
    runtime: { onMessage: { addListener() {} } },
  },
  console,
});
vm.runInContext(fs.readFileSync(backgroundPath, "utf8"), extensionContext, { filename: backgroundPath });
const source = vm.runInContext("extractYouTubeTranscript.toString()", extensionContext);

// The page: chrome.scripting serializes the function and runs it here, so it
// fails if it depends on anything outside its own body.
const context = {
  console,
  URL,
  AbortController,
  JSON,
  Promise,
  Number,
  String,
  Array,
  Object,
  Boolean,
  Math,
  // Collapse the extractor's waits so the scenarios run quickly.
  setTimeout: (fn, ms) => setTimeout(fn, Math.min(ms || 0, 5)),
  clearTimeout,
  location: new URL(path, ORIGIN),
  btoa,
  document,
  navigator: { language: "en-US" },
  performance: { getEntriesByType: (type) => (type === "resource" ? entries.slice() : []) },
  PerformanceObserver: FakeObserver,
  fetch: fakeFetch,
  ytcfg: {
    get: (key) => ({
      INNERTUBE_CONTEXT: { client: { clientName: "WEB", clientVersion: "2.2026" } },
      INNERTUBE_API_KEY: "KEY",
      INNERTUBE_CONTEXT_CLIENT_NAME: 1,
      INNERTUBE_CONTEXT_CLIENT_VERSION: "2.2026",
    })[key],
  },
  ytInitialPlayerResponse: scenario.initialPlayer,
  ytInitialData: scenario.initialData,
};
context.window = context;
vm.createContext(context);
const isolated = vm.runInContext(`(${source})`, context);

isolated().then((result) => {
  process.stdout.write(JSON.stringify({ result, fetched, toggles }));
}, (error) => {
  process.stdout.write(JSON.stringify({ thrown: String(error && error.stack || error) }));
});
