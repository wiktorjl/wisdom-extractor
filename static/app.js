(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var current = null;
  var allHistoryItems = [];
  var starredOnly = false;
  var tagFilterExpanded = false;
  var tagSavesInFlight = 0;
  var tagSavesDone = 0;
  var tagQueue = Promise.resolve();
  var historySignature = "";
  var historyEtag = "";
  var historyLimit = 0;
  var historyRequests = 0;
  var historyShown = 0;
  var historyLoaded = false;
  var historyLoadError = false;
  var libraryQuery = "";
  var libraryStarred = false;
  var libraryGenre = "all";
  var librarySort = "newest";
  var libraryTag = "";
  var libraryEmptyMode = "create";
  var listEditsInFlight = 0;
  var listEditsDone = 0;
  var pollTimer = null;
  var elapsedTimer = null;
  var viewToken = 0;
  var activeController = null;
  var startedAt = 0;
  var modelReady = true;
  var configLoaded = false;
  var DEFAULT_ESTIMATE_SECONDS = 30;
  var timing = { average_seconds: DEFAULT_ESTIMATE_SECONDS, samples: 0, by_genre: {} };
  var currentGenre = null;
  var chatToken = 0;
  var chatTimer = null;
  var chatSignature = "";
  var HISTORY_GROUPS = ["Today", "Yesterday", "This week", "Last week", "Past 30 days", "Older"];
  var DETAIL_LABELS = { brief: "Brief", detailed: "Detailed" };
  // Keep in step with history.MAX_TAG_LENGTH and history.MAX_TAGS.
  var TAG_MAX_LENGTH = 40;
  var TAG_MAX_COUNT = 20;
  var TAG_FILTER_ROWS = 2;
  var POLL_RETRY_LIMIT = 5;
  // Asking again cannot help with these: the request itself has to change.
  var FINAL_STATUSES = [400, 403, 404, 409, 413];
  var DRAFT_KEY = "wisdom-draft";
  var SUBMISSIONS_KEY = "wisdom-submissions";
  var AUTO_HINT = "Picks the type that fits the article.";
  var VIEW_HEADINGS = {
    compose: "compose-title", library: "library-title", failed: "failed-title",
    loading: "loading-title", result: "result-title"
  };
  var CHAT_LEVEL_LABELS = JSON.parse($("chat-level").dataset.labels || "{}");
  var CHAT_LEVEL_KEY = "wisdom-chat-level";
  var chatLevels = [];  // the levels this server offers, from api/config
  var chatLevel = null;  // the open chat's level
  var defaultTemplate = "auto";
  var defaultChatLevel = null;
  var templateTouched = false;
  var GENRE_LABELS = {};
  // What the pickers call them, for a type the reader chose rather than one that was detected.
  var TEMPLATE_NAMES = {};
  Array.prototype.forEach.call($("template").options, function (option) {
    if (!option.dataset.label) return;
    GENRE_LABELS[option.value] = option.dataset.label;
    TEMPLATE_NAMES[option.value] = option.textContent;
  });
  var maxChars = Number($("text").dataset.maxChars) || Infinity;
  var narrow = window.matchMedia("(max-width: 860px)");
  var view = "";
  var viewKey = "";
  var followFocus = false;
  var shownId = null;
  var urlId = "";
  var urlLibrary = false;
  var settingsReturnFocus = null;
  var settingsPreviousInert = null;
  var stageText = "";
  var announceTimer = null;
  var draftTimer = null;
  var clearedText = "";
  var submissions = {};  // history entry id -> fingerprint of the text sent for it
  var chatDrafts = {};
  var resumers = {};

  // -- server calls --

  function apiError(message, status, transient) {
    var err = new Error(message);
    err.status = status;
    err.transient = !!transient;
    return err;
  }

  // Resolves to {status, data, etag}. Rejects with an apiError whose message can be
  // shown as it is; status 0 means that the server could not be reached.
  function request(path, options) {
    return fetch(path, options).then(function (r) {
      return r.text().then(function (body) { return { response: r, body: body }; });
    }).catch(function (err) {
      if (err && err.name === "AbortError") throw err;
      throw apiError("Could not reach the server. Check your connection and try again.", 0, true);
    }).then(function (reply) {
      var status = reply.response.status;
      if (status === 401) {
        configLoaded = false;
        $("session-banner").hidden = false;
        throw apiError("Your session has ended. Sign in, then try again.", 401);
      }
      if (status === 304) {
        serverAnswered();
        return { status: status, data: null, etag: "" };
      }
      var data = null;
      try { data = JSON.parse(reply.body); } catch (e) {}
      if (!data || typeof data !== "object") {
        // A proxy answered with its own page.
        if (status === 413) throw apiError("The text is too large for the server. Shorten it and try again.", 413);
        throw apiError("The server is not answering properly (status " + status + "). Try again in a moment.", status, true);
      }
      if (!reply.response.ok) {
        throw apiError(data.error || "The server refused the request (status " + status + ").",
          status, status >= 500 || status === 429);
      }
      serverAnswered();
      return { status: status, data: data, etag: reply.response.headers.get("ETag") || "" };
    });
  }

  function api(path, options) {
    return request(path, options).then(function (reply) { return reply.data; });
  }

  function post(path, body, signal) {
    return api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: signal
    });
  }

  function entryPath(id, action) {
    return "api/history/" + encodeURIComponent(id) + (action ? "/" + action : "");
  }

  // The session and the connection are fine again: continue whatever was waiting for them.
  function serverAnswered() {
    $("session-banner").hidden = true;
    var waiting = resumers;
    resumers = {};
    Object.keys(waiting).forEach(function (key) { setTimeout(waiting[key], 0); });
  }

  function retryDelay(failures) {
    return Math.min(10000, 1000 * Math.pow(2, failures - 1));
  }

  function canRetry(err) {
    return FINAL_STATUSES.indexOf(err.status) === -1;
  }

  // -- preferences --

  function prefValue(key, fallback) {
    try {
      if (window.WisdomPrefs && typeof window.WisdomPrefs.get === "function") {
        var value = window.WisdomPrefs.get(key);
        if (value !== undefined && value !== null) return value;
      }
    } catch (e) {}
    var root = document.documentElement;
    if (root && root.dataset) {
      var raw = root.dataset[key];
      if (raw === "true") return true;
      if (raw === "false") return false;
      if (typeof raw === "string" && raw && raw !== "undefined") return raw;
    }
    return fallback;
  }

  function setPrefs(patch) {
    try {
      if (window.WisdomPrefs && typeof window.WisdomPrefs.set === "function") {
        window.WisdomPrefs.set(patch);
        return;
      }
    } catch (e) {}
    var root = document.documentElement;
    if (!root) return;
    Object.keys(patch).forEach(function (key) {
      var value = patch[key];
      root.dataset[key] = typeof value === "boolean" ? (value ? "true" : "false") : String(value);
    });
    applyPrefsToUI();
    if (settingsOpen()) syncSettings();
  }

  function sidebarCollapsedPref() { return prefValue("sidebarCollapsed", false) === true; }
  function chatPromptsEnabled() { return prefValue("chatPrompts", true) !== false; }
  function libraryMode() { return prefValue("libraryView", "grid") === "list" ? "list" : "grid"; }
  function preferredTemplate() {
    var key = prefValue("defaultTemplate", "auto");
    if (key === "auto") key = defaultTemplate;
    return key !== "auto" && GENRE_LABELS[key] ? key : "auto";
  }

  // -- messages, views, and the address --

  // For screen readers: what the visible page shows without moving focus.
  function announce(text) {
    clearTimeout(announceTimer);
    $("status").textContent = "";
    announceTimer = setTimeout(function () { $("status").textContent = text; }, 60);
  }

  // A message that is visible in every view, also above the open sidebar.
  function showNotice(message, retry) {
    $("notice-text").textContent = message || "";
    $("notice-action").textContent = "Retry";
    $("notice-action").hidden = !retry;
    $("notice-action").onclick = retry ? function () { showNotice(""); retry(); } : null;
    $("notice").hidden = !message;
  }

  function showError(message, inResult, retry) {
    var box = $(inResult ? "result-error" : "error");
    box.textContent = message || "";
    box.style.display = message ? "block" : "none";
    var button = $(inResult ? "result-retry" : "retry");
    button.onclick = retry || null;
    button.hidden = !retry;
  }

  function updateNavActive(next) {
    var topLib = $("topbar-library");
    if (topLib) topLib.setAttribute("aria-pressed", next === "library" ? "true" : "false");
  }

  function setView(next) {
    Object.keys(VIEW_HEADINGS).forEach(function (id) { $(id).hidden = id !== next; });
    view = next;
    $("content").dataset.view = next;
    updateNavActive(next);
    var name = $("topbar-title").textContent;
    document.title = (next === "result" ? name + " · " : next === "library" ? "Library · " :
      next === "failed" ? "Failed: " + name + " · " :
      next === "loading" ? "Summarizing… · " : "") + "Wisdom Extractor";
    var key = next + ":" + ((current && current.id) || "");
    var changed = key !== viewKey;
    var first = !viewKey;
    viewKey = key;
    if (changed && !first) focusView();
    followFocus = false;
  }

  // Focus follows to the new view unless the reader is busy somewhere else.
  function focusView() {
    var active = document.activeElement;
    if (active && active !== document.body && active.getClientRects().length) {
      if (active.matches("input, textarea, select")) return;
      if (!followFocus && !$("content").contains(active)) return;
    }
    $(VIEW_HEADINGS[view]).focus({ preventScroll: true });
  }

  function scrollToTop() {
    var still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    window.scrollTo({ top: 0, behavior: still ? "auto" : "smooth" });
  }

  function idFromUrl() {
    var match = /^#s\/([\w-]+)$/.exec(window.location.hash);
    return match ? match[1] : "";
  }

  function isLibraryHash() {
    return window.location.hash === "#library";
  }

  // Shows the open entry as #s/<id>, so that reload, Back, and bookmarks work.
  function setUrl(id, replace) {
    id = id || "";
    if (id === urlId && !urlLibrary) return;
    urlId = id;
    urlLibrary = false;
    // Spelled out because a bare "#…" would resolve against <base>.
    var url = window.location.pathname + window.location.search + (id ? "#s/" + id : "");
    window.history[replace ? "replaceState" : "pushState"](null, "", url);
  }

  function setLibraryUrl(replace) {
    if (urlLibrary && !urlId) return;
    urlId = "";
    urlLibrary = true;
    var url = window.location.pathname + window.location.search + "#library";
    window.history[replace ? "replaceState" : "pushState"](null, "", url);
  }

  function followUrl() {
    var id = idFromUrl();
    var library = isLibraryHash();
    if (id === urlId && library === urlLibrary) return;
    urlId = id;
    urlLibrary = library;
    followFocus = true;
    if (id) openEntry(id);
    else if (library) activateLibrary();
    else showCompose();
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function icon(pathData, className) {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    if (className) svg.setAttribute("class", className);
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", pathData);
    svg.appendChild(path);
    return svg;
  }

  var ICON = {
    arrowRight: "M5 12h14M13 5l7 7-7 7",
    sparkle: "M12 3l2 4.5L18.5 9.5 14 11.5 12 16l-2-4.5-4.5-2L10 7.5 12 3z",
    user: "M20 21v-2a4 4 0 00-4-4H8a4 4 0 00-4 4v2M12 11a4 4 0 100-8 4 4 0 000 8z",
    check: "M20 6L9 17l-5-5",
    download: "M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4M7 10l5 5 5-5M12 15V3",
    plus: "M12 5v14M5 12h14"
  };

  function starIcon(filled) {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", filled ? "currentColor" : "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    var poly = document.createElementNS(ns, "polygon");
    poly.setAttribute("points", "12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2");
    svg.appendChild(poly);
    return svg;
  }

  function startOfLocalDay(date) {
    return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  }

  function historyGroupLabel(iso, now) {
    if (!iso) return "Older";
    var parsed = new Date(iso);
    if (isNaN(parsed.getTime())) return "Older";
    var ref = now || new Date();
    var todayStart = startOfLocalDay(ref);
    var yesterdayStart = new Date(ref.getFullYear(), ref.getMonth(), ref.getDate() - 1).getTime();
    var mondayOffset = (ref.getDay() + 6) % 7;
    var thisWeekStart = new Date(ref.getFullYear(), ref.getMonth(), ref.getDate() - mondayOffset).getTime();
    var lastWeekStart = new Date(ref.getFullYear(), ref.getMonth(), ref.getDate() - mondayOffset - 7).getTime();
    var past30Start = new Date(ref.getFullYear(), ref.getMonth(), ref.getDate() - 30).getTime();
    var itemDay = startOfLocalDay(parsed);
    if (itemDay >= todayStart) return "Today";
    if (itemDay >= yesterdayStart) return "Yesterday";
    if (itemDay >= thisWeekStart) return "This week";
    if (itemDay >= lastWeekStart) return "Last week";
    if (itemDay >= past30Start) return "Past 30 days";
    return "Older";
  }

  function delIcon() {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("aria-hidden", "true");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M18 6L6 18M6 6l12 12");
    svg.appendChild(path);
    return svg;
  }

  function words(text) {
    return text.trim() ? text.trim().split(/\s+/).length : 0;
  }

  function fmtDate(iso) {
    if (!iso) return "";
    try {
      return new Date(iso).toLocaleString(undefined, {
        month: "short", day: "numeric", hour: "numeric", minute: "2-digit"
      });
    } catch (e) { return ""; }
  }

  function fmtSeconds(value) {
    var seconds = Math.max(0, Math.round(value || 0));
    if (seconds < 60) return seconds + "s";
    var minutes = Math.floor(seconds / 60);
    var rest = seconds % 60;
    return minutes + "m" + (rest ? " " + rest + "s" : "");
  }

  function money(value) {
    if (typeof value !== "number" || !isFinite(value)) return "";
    if (value === 0) return "$0";
    if (value < 0.01) return "~$" + value.toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
    return "~$" + value.toFixed(4);
  }

  function safeHttpUrl(value) {
    if (typeof value !== "string") return "";
    try {
      var parsed = new URL(value);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") return parsed.href;
    } catch (e) {}
    return "";
  }

  function sidebarOpen() {
    return $("sidebar").classList.contains("open");
  }

  function closeSidebar() {
    if (!sidebarOpen()) return;
    var hadFocus = $("sidebar").contains(document.activeElement);
    $("sidebar").classList.remove("open");
    $("overlay").hidden = true;
    $("main").inert = false;
    $("menu").setAttribute("aria-expanded", "false");
    if (hadFocus) $("menu").focus({ preventScroll: true });
  }

  function openSidebar() {
    $("sidebar").classList.add("open");
    $("overlay").hidden = false;
    $("main").inert = true;
    $("menu").setAttribute("aria-expanded", "true");
    $("close-menu").focus();
  }

  function setModelStatus(ready, label, detail) {
    var host = $("model-status");
    host.textContent = "";
    var dot = el("span", "status-dot " + (ready ? "ready" : "warn"));
    dot.setAttribute("aria-hidden", "true");
    var copy = el("span", "status-copy");
    copy.appendChild(el("strong", "", label));
    var modelNode = el("span", "status-model", detail || "");
    if (detail) modelNode.title = detail;
    copy.appendChild(modelNode);
    host.appendChild(dot);
    host.appendChild(copy);
  }

  function loadConfig() {
    api("api/config").then(function (cfg) {
      configLoaded = true;
      var s = cfg.summarizer || {};
      var model = s.model;
      timing = cfg.timing || timing;
      if (!timing.average_seconds) timing.average_seconds = DEFAULT_ESTIMATE_SECONDS;
      var defaults = cfg.defaults || {};
      defaultTemplate = GENRE_LABELS[defaults.template] ? defaults.template : "auto";
      defaultChatLevel = CHAT_LEVEL_LABELS[defaults.chat_level] ? defaults.chat_level : null;
      if (!templateTouched && view === "compose" && !$("text").value.trim()) {
        setTemplate("template", preferredTemplate());
      }
      chatLevels = cfg.chat_levels || [];
      renderChatLevel();
      historyLimit = cfg.history_limit || 0;
      renderHistoryUsage();
      modelReady = !!s.available;
      updateChatForm();
      setModelStatus(
        modelReady,
        modelReady ? "Model ready" : "Model not configured",
        model || (modelReady ? "Ready" : "Configure in Settings or .env")
      );
      if (!modelReady) {
        $("summarize").disabled = true;
        if (!$("error").textContent) {
          showError(s.message || "Configure an API key in Settings or .env.");
        }
      } else if (view !== "loading") {
        $("summarize").disabled = false;
      }
    }).catch(function (err) {
      if (err.status === 401) setModelStatus(false, "Signed out", "Sign in to continue");
      else setModelStatus(false, "Server unavailable", "Trying again…");
    });
  }

  function updateStarButton() {
    var btn = $("star-btn");
    btn.hidden = !(current && current.id && current.status !== "processing");
    btn.setAttribute("aria-pressed", current && current.starred ? "true" : "false");
  }

  function setLocalStar(id, starred) {
    allHistoryItems.forEach(function (item) {
      if (item.id === id) item.starred = starred;
    });
    if (current && current.id === id) {
      current.starred = starred;
      updateStarButton();
    }
    historySignature = "";
    renderHistoryList();
    if (view === "library") renderLibrary();
  }

  function toggleStar(id, starred) {
    showNotice("");
    setLocalStar(id, starred);
    listEditsInFlight += 1;
    post(entryPath(id, "star"), { starred: starred }).then(function (data) {
      setLocalStar(id, !!data.starred);
    }).catch(function (err) {
      setLocalStar(id, !starred);
      showNotice("Could not change the star. " + err.message);
    }).then(finishListEdit);
  }

  function finishListEdit() {
    listEditsInFlight -= 1;
    listEditsDone += 1;
  }

  function renderTagSuggestions() {
    var list = $("tag-suggestions");
    var own = (current && current.tags) || [];
    list.textContent = "";
    tagCounts(allHistoryItems).forEach(function (entry) {
      if (own.indexOf(entry.tag) !== -1) return;
      var option = document.createElement("option");
      option.value = entry.tag;
      list.appendChild(option);
    });
    var hint = $("tag-hint");
    var status = current && current.tag_status;
    hint.textContent = "";
    if (!own.length && status === "unavailable") {
      hint.textContent = "Jev couldn’t pick a tag. You can add one here.";
    } else if (!own.length && status === "no_tags" && !list.options.length) {
      hint.textContent = "Add your first tag here so Jev can use it for future summaries.";
    }
    hint.hidden = !hint.textContent;
  }

  function renderTagEditor() {
    var editor = $("tag-editor");
    var input = $("tag-input");
    var tags = (current && current.tags) || [];
    editor.hidden = !(current && current.id && current.status !== "processing" && current.status !== "error");
    var refocus = false;
    Array.prototype.slice.call(editor.querySelectorAll(".tag-pill")).forEach(function (pill) {
      if (pill.contains(document.activeElement)) refocus = true;
      pill.remove();
    });
    tags.forEach(function (tag) {
      var pill = el("span", "tag-pill");
      var name = el("button", "tag-pill-name", "#" + tag);
      name.type = "button";
      name.title = "Show summaries tagged #" + tag;
      name.addEventListener("click", function () { showTag(tag); });
      var remove = el("button", "tag-pill-remove");
      remove.type = "button";
      remove.title = "Remove tag";
      remove.setAttribute("aria-label", "Remove tag " + tag);
      remove.appendChild(delIcon());
      remove.addEventListener("click", function () { removeTag(tag); });
      [name, remove].forEach(function (button) {
        // Keep focus in the tag box: its blur would save and redraw the pills mid-click.
        button.addEventListener("mousedown", function (event) { event.preventDefault(); });
      });
      pill.appendChild(name);
      pill.appendChild(remove);
      editor.insertBefore(pill, input);
    });
    input.placeholder = tags.length ? "Add tag" : "Add tags";
    // A removed pill took the keyboard focus with it.
    if (refocus) input.focus();
    renderTagSuggestions();
  }

  function setLocalTags(id, tags) {
    allHistoryItems.forEach(function (item) {
      if (item.id === id) item.tags = tags.slice();
    });
    if (current && current.id === id) {
      current.tags = tags.slice();
      delete current.tag_status;
      renderTagEditor();
    }
    historySignature = "";
    renderHistoryList();
    if (view === "library") renderLibrary();
  }

  // Saves run one at a time so the last change the reader made wins.
  function saveTags(id, tags) {
    setLocalTags(id, tags);
    tagSavesInFlight += 1;
    tagQueue = tagQueue.then(function () {
      return post(entryPath(id, "tags"), { tags: tags });
    }).then(function (data) {
      tagSavesInFlight -= 1;
      tagSavesDone += 1;
      if (!tagSavesInFlight) setLocalTags(id, data.tags || []);
    }, function (err) {
      tagSavesInFlight -= 1;
      tagSavesDone += 1;
      var message = "Could not save tags. " + err.message;
      if (view === "result" && current && current.id === id) showError(message, true);
      else showNotice(message);
      if (!tagSavesInFlight) loadHistory(true);
    });
  }

  // Adds comma-separated tags to the open summary; false if they are invalid.
  function addTags(text) {
    if (!current || !current.id) return false;
    var tags = (current.tags || []).slice();
    var added = String(text).split(",").map(normalizeTag).filter(Boolean);
    if (added.some(function (tag) { return Array.from(tag).length > TAG_MAX_LENGTH; })) {
      showError("A tag can be at most " + TAG_MAX_LENGTH + " characters.", true);
      return false;
    }
    added.forEach(function (tag) {
      if (tags.indexOf(tag) === -1) tags.push(tag);
    });
    if (tags.length > TAG_MAX_COUNT) {
      showError("A summary can have at most " + TAG_MAX_COUNT + " tags.", true);
      return false;
    }
    showError("", true);
    if (!sameTags(tags, current.tags)) saveTags(current.id, tags);
    return true;
  }

  function commitTagInput() {
    var input = $("tag-input");
    if (input.value.trim() && addTags(input.value)) input.value = "";
  }

  function removeTag(tag) {
    if (!current || !current.id) return;
    showError("", true);
    saveTags(current.id, (current.tags || []).filter(function (item) { return item !== tag; }));
    $("tag-input").focus();
  }

  // The stored form of a tag, as history.normalize_tags makes it.
  function normalizeTag(value) {
    return String(value || "").trim().replace(/^#+/, "").trim()
      .split(/\s+/).filter(Boolean).join("-").toLowerCase();
  }

  function sameTags(a, b) {
    return JSON.stringify(a || []) === JSON.stringify(b || []);
  }

  // "#ai policy" matches entries tagged ai whose text contains "policy".
  function parseHistoryQuery(raw) {
    var tags = [];
    var words = [];
    String(raw || "").trim().split(/\s+/).forEach(function (token) {
      if (!token) return;
      if (token.charAt(0) !== "#") {
        words.push(token);
        return;
      }
      var tag = normalizeTag(token);
      if (tag && tags.indexOf(tag) === -1) tags.push(tag);
    });
    return { tags: tags, text: words.join(" ").toLowerCase() };
  }

  // Every tag in use with its number of entries, most used first.
  function tagCounts(items) {
    var counts = new Map();
    items.forEach(function (item) {
      (item.tags || []).forEach(function (tag) { counts.set(tag, (counts.get(tag) || 0) + 1); });
    });
    return Array.from(counts, function (pair) { return { tag: pair[0], count: pair[1] }; })
      .sort(function (a, b) { return b.count - a.count || (a.tag < b.tag ? -1 : a.tag > b.tag ? 1 : 0); });
  }

  function renderTagFilter(items, query) {
    var host = $("tag-filter");
    var focused = host.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    host.textContent = "";
    var counts = tagCounts(items);
    host.hidden = !counts.length || (items.length < 2 && !query.tags.length);
    if (host.hidden) return;
    var isActive = function (tag) { return query.tags.indexOf(tag) !== -1; };
    if (!tagFilterExpanded) {
      // Tags in the search come first, so they stay in view when the chips fold.
      counts.sort(function (a, b) { return isActive(b.tag) - isActive(a.tag); });
    }
    var chips = counts.map(function (entry) {
      var chip = el("button", "tag-filter-chip");
      chip.type = "button";
      chip.dataset.key = "tag:" + entry.tag;
      chip.setAttribute("aria-pressed", isActive(entry.tag) ? "true" : "false");
      chip.title = (isActive(entry.tag) ? "Stop filtering by #" : "Show summaries tagged #") + entry.tag;
      chip.appendChild(el("span", "tag-filter-name", "#" + entry.tag));
      chip.appendChild(el("span", "tag-filter-count", String(entry.count)));
      chip.addEventListener("click", function () { toggleTagFilter(entry.tag); });
      host.appendChild(chip);
      return chip;
    });
    // Fold the chips to a few rows so the history list keeps its room.
    var rows = [];
    chips.forEach(function (chip) {
      if (rows.indexOf(chip.offsetTop) === -1) rows.push(chip.offsetTop);
    });
    if (rows.length > TAG_FILTER_ROWS) {
      var toggle = el("button", "tag-filter-chip tag-filter-more");
      toggle.type = "button";
      toggle.dataset.key = "more";
      toggle.setAttribute("aria-expanded", tagFilterExpanded ? "true" : "false");
      toggle.addEventListener("click", function () {
        tagFilterExpanded = !tagFilterExpanded;
        renderHistoryList();
      });
      host.appendChild(toggle);
      if (tagFilterExpanded) {
        toggle.textContent = "Show fewer";
      } else {
        var lastRow = rows[TAG_FILTER_ROWS - 1];
        var shown = chips.filter(function (chip) {
          chip.hidden = chip.offsetTop > lastRow;
          return !chip.hidden;
        });
        var label = function () { toggle.textContent = "+" + (chips.length - shown.length) + " more"; };
        label();
        while (toggle.offsetTop > lastRow && shown.length > 1) {
          shown.pop().hidden = true;
          label();
        }
      }
    }
    // Re-rendering replaces the chips; keep keyboard focus on the same one.
    if (focused) {
      Array.prototype.forEach.call(host.children, function (chip) {
        if (chip.dataset.key === focused && !chip.hidden) chip.focus();
      });
    }
  }

  // Add or remove a #tag token in the history search, which drives the filter.
  function toggleTagFilter(tag) {
    var input = $("history-search");
    var tokens = input.value.trim().split(/\s+/).filter(Boolean);
    var kept = tokens.filter(function (token) {
      return !(token.charAt(0) === "#" && normalizeTag(token) === tag);
    });
    if (kept.length === tokens.length) kept.push("#" + tag);
    input.value = kept.join(" ");
    renderHistoryList();
  }

  // List every summary with this tag, from a tag on the summary card.
  function showTag(tag) {
    $("history-search").value = "#" + tag;
    starredOnly = false;
    renderHistoryList();
    $("history-list").scrollTop = 0;
    if (narrow.matches) openSidebar();
  }

  function historyRows() {
    return Array.prototype.slice.call($("history-list").querySelectorAll(".history-item"));
  }

  // The entry and control in the list that has the focus, to find it again after a redraw.
  function listFocus() {
    var active = document.activeElement;
    var row = $("history-list").contains(active) ? active.closest(".history-item") : null;
    return row && { id: row.dataset.id, control: active.dataset.control, index: historyRows().indexOf(row) };
  }

  function restoreListFocus(saved) {
    if (!saved) return;
    var rows = historyRows();
    var row = rows.find(function (item) { return item.dataset.id === saved.id; });
    var next = row || rows[Math.min(saved.index, rows.length - 1)];
    var target = next && (row && row.querySelector('[data-control="' + saved.control + '"]') ||
      next.querySelector(".hi-open"));
    (target || $("new")).focus({ preventScroll: !!row });
  }

  function renderHistoryUsage() {
    var saved = allHistoryItems.filter(function (item) { return item.status !== "processing"; }).length;
    var near = historyLimit > 0 && saved >= historyLimit * .9;
    $("history-usage").hidden = !near;
    $("history-usage").textContent = near ? saved + " of " + historyLimit + " saved · star to keep" : "";
    $("history-usage").title = near ? "At the limit, the oldest summaries without a star are removed." : "";
  }

  function renderHistoryList() {
    var focused = listFocus();
    drawHistoryList();
    renderHistoryUsage();
    restoreListFocus(focused);
  }

  function drawHistoryList() {
    var rawQuery = $("history-search").value || "";
    var query = parseHistoryQuery(rawQuery);
    var items = allHistoryItems;
    var starredTotal = items.filter(function (item) { return !!item.starred; }).length;
    var filterBtn = $("filter-starred");
    filterBtn.setAttribute("aria-pressed", starredOnly ? "true" : "false");
    filterBtn.setAttribute("aria-label", "Starred only" + (starredTotal ? " (" + starredTotal + ")" : ""));
    $("starred-count").textContent = starredTotal ? String(starredTotal) : "Starred";

    $("history-search-wrap").hidden = items.length < 2 && !rawQuery.trim();
    renderTagFilter(items, query);
    var filtered = items.filter(function (item) {
      if (starredOnly && !item.starred) return false;
      var itemTags = item.tags || [];
      if (query.tags.some(function (tag) { return itemTags.indexOf(tag) === -1; })) return false;
      if (!query.text) return true;
      var hay = ((item.title || "") + " " + (item.genre_label || "") + " " + (item.source_type || "") + " " + (item.source_url || "") + " " + itemTags.join(" ")).toLowerCase();
      return hay.indexOf(query.text) !== -1;
    });
    var list = $("history-list");
    list.textContent = "";
    $("history-count").textContent = items.length ? String(items.length) : "";
    if (!items.length) {
      list.appendChild(el("div", "history-empty", "Your summaries will appear here."));
      return;
    }
    if (!filtered.length) {
      list.appendChild(el("div", "history-empty", starredOnly && !rawQuery.trim() ? "No starred summaries yet." : "No matching summaries."));
      return;
    }
    var now = new Date();
    var buckets = {};
    HISTORY_GROUPS.forEach(function (label) { buckets[label] = []; });
    filtered.forEach(function (item) {
      var label = historyGroupLabel(item.created_at, now);
      buckets[label].push(item);
    });
    HISTORY_GROUPS.forEach(function (groupLabel) {
      var groupItems = buckets[groupLabel];
      if (!groupItems.length) return;
      var group = el("div", "history-group");
      group.appendChild(el("div", "history-group-label", groupLabel));
      groupItems.forEach(function (item) {
        var row = el("div", "history-item");
        row.dataset.id = item.id;
        var name = "“" + (item.title || "Summary") + "”";
        if (item.status === "processing") row.classList.add("processing");
        if (item.status === "error") row.classList.add("failed");
        var open = el("button", "hi-open");
        open.type = "button";
        open.dataset.control = "open";
        if (current && current.id === item.id) {
          row.classList.add("active");
          open.setAttribute("aria-current", "true");
        }
        if (item.source_url) open.title = item.source_url;
        open.appendChild(el("span", "hi-title", item.title || "Summary"));
        var meta = "";
        if (item.status === "processing") {
          meta = "Processing · " + (item.stage || "working…");
        } else if (item.status === "error") {
          meta = "Failed · " + fmtDate(item.created_at);
        } else {
          meta = fmtDate(item.created_at) + (item.genre_label ? " · " + item.genre_label : "");
          if (item.source_type === "youtube") meta = "YouTube · " + meta;
          if (typeof item.cost_usd === "number") meta += " · " + money(item.cost_usd);
        }
        if (DETAIL_LABELS[item.detail]) meta = DETAIL_LABELS[item.detail] + " · " + meta;
        var metaNode = el("span", "hi-meta", meta);
        if (item.status === "processing") {
          metaNode.insertBefore(el("span", "hi-dot"), metaNode.firstChild);
        }
        open.appendChild(metaNode);
        if (item.tags && item.tags.length) {
          open.appendChild(el("span", "hi-tags", item.tags.map(function (tag) { return "#" + tag; }).join(" ")));
        }
        open.addEventListener("click", function () { openEntry(item.id); });
        row.appendChild(open);
        if (item.status !== "processing") {
          var actions = el("div", "hi-actions");
          var star = el("button", "hi-star" + (item.starred ? " starred" : ""));
          star.type = "button";
          star.dataset.control = "star";
          star.title = item.starred ? "Remove star" : "Star";
          star.setAttribute("aria-label", "Star " + name);
          star.setAttribute("aria-pressed", item.starred ? "true" : "false");
          star.appendChild(starIcon(!!item.starred));
          star.addEventListener("click", function (event) {
            event.stopPropagation();
            toggleStar(item.id, !item.starred);
          });
          actions.appendChild(star);

          var del = el("button", "hi-del");
          del.type = "button";
          del.dataset.control = "delete";
          del.title = "Delete";
          del.setAttribute("aria-label", "Delete " + name);
          del.appendChild(delIcon());
          del.addEventListener("click", function (event) {
            event.stopPropagation();
            deleteEntry(item);
          });
          actions.appendChild(del);
          row.appendChild(actions);
        }
        group.appendChild(row);
      });
      list.appendChild(group);
    });
  }

  // -- library view --

  function toneFor(item) {
    var key = String(item.genre || item.id || "x");
    var hash = 0;
    for (var i = 0; i < key.length; i += 1) hash = (hash * 31 + key.charCodeAt(i)) % 997;
    return (hash % 4) + 1;
  }

  function renderLibraryOverview() {
    var host = $("library-overview");
    host.textContent = "";
    if (!historyLoaded) return;
    var done = allHistoryItems.filter(function (item) {
      return item.status !== "processing" && item.status !== "error";
    });
    var starredCount = allHistoryItems.filter(function (item) { return !!item.starred; }).length;
    var tags = tagCounts(allHistoryItems).length;
    var words = done.reduce(function (sum, item) { return sum + (Number(item.word_count) || 0); }, 0);
    var minutes = words ? Math.max(1, Math.round(words / 230)) : 0;
    function addStat(value, label) {
      var stat = el("span", "lib-stat");
      stat.appendChild(el("strong", "", String(value)));
      stat.appendChild(el("span", "", label));
      host.appendChild(stat);
    }
    addStat(allHistoryItems.length, allHistoryItems.length === 1 ? "summary" : "summaries");
    addStat(starredCount, "starred");
    addStat(tags, tags === 1 ? "tag" : "tags");
    if (minutes) addStat(minutes + " min", "of reading");
  }

  function renderLibraryGenreSelect() {
    var select = $("library-genre");
    var genres = {};
    allHistoryItems.forEach(function (item) {
      var key = item.genre || item.genre_label || "other";
      if (!genres[key]) genres[key] = item.genre_label || key;
    });
    var keys = Object.keys(genres).sort(function (a, b) {
      return genres[a].localeCompare(genres[b]);
    });
    select.textContent = "";
    var all = el("option", "", "All types");
    all.value = "all";
    select.appendChild(all);
    keys.forEach(function (key) {
      var option = el("option", "", genres[key]);
      option.value = key;
      select.appendChild(option);
    });
    if (libraryGenre !== "all" && !genres[libraryGenre]) libraryGenre = "all";
    select.value = libraryGenre;
  }

  function renderLibraryTags() {
    var host = $("library-tags");
    host.textContent = "";
    var counts = tagCounts(allHistoryItems);
    if (libraryTag && !counts.some(function (entry) { return entry.tag === libraryTag; })) libraryTag = "";
    host.hidden = !counts.length;
    counts.forEach(function (entry) {
      var chip = el("button", "library-tag" + (libraryTag === entry.tag ? " active" : ""));
      chip.type = "button";
      chip.setAttribute("aria-pressed", libraryTag === entry.tag ? "true" : "false");
      chip.title = libraryTag === entry.tag ? "Clear tag filter" : "Filter by #" + entry.tag;
      chip.appendChild(el("span", "", "#" + entry.tag));
      chip.appendChild(el("span", "library-tag-count", String(entry.count)));
      chip.addEventListener("click", function () {
        libraryTag = libraryTag === entry.tag ? "" : entry.tag;
        renderLibrary();
      });
      host.appendChild(chip);
    });
  }

  function libraryTime(item) {
    var parsed = item.created_at ? Date.parse(item.created_at) : NaN;
    return isFinite(parsed) ? parsed : 0;
  }

  function libraryFilteredItems() {
    var query = String(libraryQuery || "").trim().toLowerCase();
    var items = allHistoryItems.filter(function (item) {
      if (libraryStarred && !item.starred) return false;
      if (libraryGenre !== "all" && (item.genre || item.genre_label || "other") !== libraryGenre) return false;
      if (libraryTag && (item.tags || []).indexOf(libraryTag) === -1) return false;
      if (!query) return true;
      var hay = ((item.title || "") + " " + (item.genre_label || "") + " " +
        (item.source_type || "") + " " + (item.source_url || "") + " " +
        (item.tags || []).join(" ")).toLowerCase();
      return hay.indexOf(query) !== -1;
    });
    return items.slice().sort(function (a, b) {
      if (librarySort === "oldest") return libraryTime(a) - libraryTime(b);
      if (librarySort === "title") {
        return String(a.title || "").localeCompare(String(b.title || ""), undefined, { sensitivity: "base" });
      }
      if (librarySort === "longest") return (Number(b.word_count) || 0) - (Number(a.word_count) || 0);
      return libraryTime(b) - libraryTime(a);
    });
  }

  function libraryCard(item) {
    var card = el("article", "library-card");
    card.classList.add("tone-" + toneFor(item));
    card.dataset.id = item.id;
    if (item.status === "processing") card.classList.add("processing");
    if (item.status === "error") card.classList.add("failed");
    if (item.starred) card.classList.add("starred");

    var top = el("div", "lc-top");
    top.appendChild(el("span", "lc-badge",
      item.genre_label || (item.status === "error" ? "Failed" : item.status === "processing" ? "Processing" : "Summary")));
    if (item.source_type === "youtube") top.appendChild(el("span", "lc-source", "YouTube"));
    var star = el("button", "lc-icon-btn lc-star" + (item.starred ? " starred" : ""));
    star.type = "button";
    star.title = item.starred ? "Remove star" : "Star";
    star.setAttribute("aria-pressed", item.starred ? "true" : "false");
    star.setAttribute("aria-label", "Star “" + (item.title || "Summary") + "”");
    star.appendChild(starIcon(!!item.starred));
    if (item.status === "processing") star.disabled = true;
    else star.addEventListener("click", function (event) {
      if (event && typeof event.stopPropagation === "function") event.stopPropagation();
      toggleStar(item.id, !item.starred);
    });
    top.appendChild(star);
    card.appendChild(top);

    var title = el("h3", "lc-title");
    var open = el("button", "lc-open", item.title || "Summary");
    open.type = "button";
    open.title = item.title || "Summary";
    open.addEventListener("click", function () { openEntry(item.id); });
    title.appendChild(open);
    card.appendChild(title);

    var metaBits = [];
    if (item.status === "processing") {
      metaBits.push("Working…");
    } else if (item.status === "error") {
      metaBits.push("Failed");
      if (item.created_at) metaBits.push(fmtDate(item.created_at));
    } else {
      if (item.created_at) metaBits.push(fmtDate(item.created_at));
      if (item.word_count) metaBits.push(Number(item.word_count).toLocaleString() + " words");
      if (item.detail && DETAIL_LABELS[item.detail]) metaBits.push(DETAIL_LABELS[item.detail]);
      if (typeof item.cost_usd === "number") metaBits.push(money(item.cost_usd));
    }
    card.appendChild(el("p", "lc-meta", metaBits.join(" · ")));

    if (item.tags && item.tags.length) {
      var tags = el("div", "lc-tags");
      item.tags.forEach(function (tag) {
        var chip = el("button", "lc-tag", "#" + tag);
        chip.type = "button";
        chip.title = "Filter by #" + tag;
        chip.addEventListener("click", function () {
          libraryTag = libraryTag === tag ? "" : tag;
          renderLibrary();
        });
        tags.appendChild(chip);
      });
      card.appendChild(tags);
    }

    var foot = el("div", "lc-foot");
    var read = el("button", "lc-read");
    read.type = "button";
    read.appendChild(el("span", "", "Read summary"));
    read.appendChild(icon(ICON.arrowRight));
    read.addEventListener("click", function () { openEntry(item.id); });
    foot.appendChild(read);
    var href = safeHttpUrl(item.source_url);
    if (href) {
      var link = el("a", "lc-source-link", "Source ↗");
      link.href = href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      foot.appendChild(link);
    }
    if (item.status !== "processing") {
      var del = el("button", "lc-icon-btn lc-del");
      del.type = "button";
      del.title = "Delete";
      del.setAttribute("aria-label", "Delete “" + (item.title || "Summary") + "”");
      del.appendChild(delIcon());
      del.addEventListener("click", function (event) {
        if (event && typeof event.stopPropagation === "function") event.stopPropagation();
        deleteEntry(item);
      });
      foot.appendChild(del);
    }
    card.appendChild(foot);
    return card;
  }

  function renderLibrary() {
    if (!$("library")) return;
    var mode = libraryMode();
    var cards = $("library-cards");
    var empty = $("library-empty");
    var overview = $("library-overview");
    var metaHost = $("library-meta");
    var gridBtn = $("library-view-grid");
    var listBtn = $("library-view-list");
    if (gridBtn) gridBtn.setAttribute("aria-pressed", mode === "grid" ? "true" : "false");
    if (listBtn) listBtn.setAttribute("aria-pressed", mode === "list" ? "true" : "false");
    cards.className = "library-cards" + (mode === "list" ? " is-list" : "");
    if (!historyLoaded) {
      cards.textContent = "";
      overview.textContent = "";
      metaHost.textContent = "";
      empty.hidden = false;
      if (historyLoadError) {
        libraryEmptyMode = "retry";
        $("library-empty-title").textContent = "Could not load your library";
        $("library-empty-text").textContent = "The server could not be reached. Check your connection and try again.";
        $("library-empty-action").hidden = false;
        $("library-empty-action").textContent = "Try again";
      } else {
        libraryEmptyMode = "loading";
        $("library-empty-title").textContent = "Loading your library…";
        $("library-empty-text").textContent = "Fetching your saved summaries.";
        $("library-empty-action").hidden = true;
      }
      renderLibraryGenreSelect();
      renderLibraryTags();
      return;
    }
    renderLibraryOverview();
    renderLibraryGenreSelect();
    renderLibraryTags();
    var items = libraryFilteredItems();
    var total = allHistoryItems.length;
    cards.textContent = "";
    metaHost.textContent = total
      ? (items.length === total
        ? total + (total === 1 ? " summary" : " summaries")
        : "Showing " + items.length + " of " + total + (total === 1 ? " summary" : " summaries"))
      : "";
    if (!total) {
      libraryEmptyMode = "create";
      $("library-empty-title").textContent = "Your library is empty";
      $("library-empty-text").textContent = "Summarize your first article and it will appear here, ready to revisit.";
      $("library-empty-action").hidden = false;
      $("library-empty-action").textContent = "New summary";
      empty.hidden = false;
      return;
    }
    if (!items.length) {
      libraryEmptyMode = "clear";
      $("library-empty-title").textContent = "No matching summaries";
      $("library-empty-text").textContent = "Try a different search, type, tag, or turn off the starred filter.";
      $("library-empty-action").hidden = false;
      $("library-empty-action").textContent = "Clear filters";
      empty.hidden = false;
      return;
    }
    empty.hidden = true;
    items.forEach(function (item) { cards.appendChild(libraryCard(item)); });
  }

  function resetLibraryFilters() {
    libraryQuery = "";
    libraryStarred = false;
    libraryGenre = "all";
    librarySort = "newest";
    libraryTag = "";
    $("library-search").value = "";
    $("library-starred").setAttribute("aria-pressed", "false");
    $("library-sort").value = "newest";
    renderLibrary();
  }

  function libraryEmptyAction() {
    if (libraryEmptyMode === "clear") resetLibraryFilters();
    else if (libraryEmptyMode === "create") newSummary();
    else if (libraryEmptyMode === "retry") {
      historyLoadError = false;
      renderLibrary();
      loadHistory(true);
    }
  }

  function activateLibrary() {
    closeSidebar();
    viewToken += 1;
    stopLoading();
    current = null;
    settleSubmissions();
    $("topbar-title").textContent = "Library";
    showError("");
    showError("", true);
    setView("library");
    renderLibrary();
    loadHistory();
  }

  function showLibrary() {
    activateLibrary();
    setLibraryUrl(false);
    scrollToTop();
  }

  // What the list shows besides the entries themselves.
  function listContext() {
    return JSON.stringify([current && current.id, new Date().toDateString()]);
  }

  function loadHistory(force) {
    var savesBefore = tagSavesDone + listEditsDone;
    var number = ++historyRequests;
    var context = listContext();
    var redraw = force || !historyEtag || historySignature.slice(0, context.length) !== context;
    request("api/history", redraw ? undefined : { headers: { "If-None-Match": historyEtag } }).then(function (reply) {
      if (!configLoaded) loadConfig();
      if (reply.status === 304 || number < historyShown) return;
      // A listing that overlapped a change may predate it; the next poll will be current.
      if (tagSavesInFlight || listEditsInFlight || savesBefore !== tagSavesDone + listEditsDone) {
        historySignature = "";
        return;
      }
      var items = reply.data.entries || [];
      // The running time changes on every poll but is not shown in the list.
      var signature = listContext() + JSON.stringify(items, function (key, value) {
        return key === "elapsed" ? undefined : value;
      });
      historyEtag = reply.etag;
      historyShown = number;
      if (!force && signature === historySignature) return;
      historySignature = signature;
      allHistoryItems = items;
      historyLoaded = true;
      historyLoadError = false;
      if (view !== "compose") settleSubmissions();
      if (current && current.id) {
        var match = items.find(function (item) { return item.id === current.id; });
        if (match && typeof match.starred === "boolean") {
          current.starred = match.starred;
          updateStarButton();
        }
        if (match && match.status !== "processing" && Array.isArray(match.tags) &&
            !sameTags(match.tags, current.tags)) {
          current.tags = match.tags.slice();
          delete current.tag_status;
          renderTagEditor();
        }
      }
      renderHistoryList();
      renderTagSuggestions();
      renderLibrary();
    }).catch(function (err) {
      if (err && err.name === "AbortError") return;
      if (!historyLoaded) {
        historyLoadError = true;
        renderLibrary();
      }
    });
  }

  function renderMeta(host, bits, url) {
    host.textContent = bits.join(" · ");
    var href = safeHttpUrl(url);
    if (!href) return;
    if (bits.length) host.appendChild(document.createTextNode(" · "));
    var link = el("a", "meta-source", "Original source ↗");
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    host.appendChild(link);
  }

  // -- templates --

  function showTemplateHint(id) {
    var option = $(id).selectedOptions[0];
    $(id + "-hint").textContent = (option && option.dataset.technique) || AUTO_HINT;
  }

  function setTemplate(id, key) {
    $(id).value = GENRE_LABELS[key] ? key : "auto";
    showTemplateHint(id);
  }

  // Whether this choice would give anything other than what the open summary used.
  function canRegenerate(choice) {
    if (choice === "auto") {
      return !!current.template || !!current.unclassified || !GENRE_LABELS[current.genre];
    }
    return choice !== current.genre;
  }

  function updateRegenerate() {
    var choice = $("redo-template").value;
    var allowed = !!current && canRegenerate(choice);
    $("regenerate").disabled = !allowed;
    $("redo-hint").textContent = choice === "auto" && !allowed
      ? "Auto-detect already chose this summary’s type."
      : "Creates a new version; this one stays in History.";
  }

  function renderRedo() {
    var options = current.redo_options || {};
    var possible = !!(options.more || options.less || options.template);
    $("redo-actions").hidden = !current.id || !possible;
    $("more-detail").hidden = !options.more;
    $("less-detail").hidden = !options.less;
    $("redo-template-field").hidden = !options.template;
    $("redo-template").value = GENRE_LABELS[current.genre] ? current.genre : "auto";
    updateRegenerate();
    if (!possible) {
      $("redo-hint").textContent = "To change the detail or template, summarize the original source again.";
    }
    $("redo-hint").hidden = !current.id;
  }

  function templateReason(data) {
    if (data.unclassified) return "The article type could not be identified, so a general summary was written.";
    if (!data.template) return "";
    var reason = "You chose the “" + (TEMPLATE_NAMES[data.template] || data.genre_label) + "” template.";
    if (data.detected_genre && data.detected_genre !== data.template) {
      reason += " The classifier detected “" + (GENRE_LABELS[data.detected_genre] || data.detected_genre) + "”.";
    }
    return reason;
  }

  function renderResult(data) {
    current = data;
    if (!current.id && current.history_id) current.id = current.history_id;
    var changed = (current.id || "") !== shownId;
    shownId = current.id || "";
    current.starred = !!current.starred;
    current.tags = Array.isArray(current.tags) ? current.tags : [];
    updateStarButton();
    if (changed) $("tag-input").value = "";
    renderTagEditor();
    openChat(changed);
    var summary = data.summary || {};
    var verification = data.verification || null;
    var checks = data.checks || (verification && verification.checks) || {};
    $("topbar-title").textContent = summary.title || "Summary";
    $("result-genre").textContent = data.genre_label || "Summary";
    $("result-title").textContent = summary.title || "Summary";
    $("save-warning").hidden = !data.save_failed;
    renderRedo();
    showError("", true);

    var bits = [];
    if (DETAIL_LABELS[data.detail]) bits.push(DETAIL_LABELS[data.detail]);
    if (data.technique) bits.push(data.technique);
    if (checks.word_count) bits.push(checks.word_count + " words");
    if (data.duration_seconds) bits.push(fmtSeconds(data.duration_seconds));
    if (typeof data.cost_usd === "number") bits.push(money(data.cost_usd));
    if (data.model) bits.push(data.model);
    if (data.created_at) bits.push(fmtDate(data.created_at));
    renderMeta($("result-meta"), bits, data.source_url);

    var badge = $("result-badge");
    var quotes = checks.quotes || [];
    var unquoted = checks.unquoted || [];
    if (verification) {
      var verdict = verification.verdict || "PASS";
      var ok = verdict === "PASS" || verdict === "FIXED";
      badge.className = "badge " + (ok ? "ok" : "warn");
      badge.textContent = verdict === "PASS" ? "Verified" :
        verdict === "FIXED" ? "Verified after fixes" : "Needs review";
    } else if (unquoted.length) {
      badge.className = "badge warn";
      badge.textContent = "Quote reworded";
    } else if (quotes.length) {
      badge.className = "badge ok";
      badge.textContent = "Quotes match source";
    } else {
      badge.className = "badge";
      badge.textContent = "";
    }
    badge.hidden = !badge.textContent;

    renderSections($("result-sections"), summary.sections);

    var details = $("result-details");
    details.textContent = "";
    var reason = templateReason(data);
    if (reason) details.appendChild(el("p", "", reason));
    if (data.rationale) details.appendChild(el("p", "", "Classifier: " + data.rationale));
    if (!verification) {
      details.appendChild(el("p", "", quotes.length
        ? quotes.length + (quotes.length === 1 ? " quote matches" : " quotes match") + " the source word for word."
        : "The summary has no direct quotes."));
      if (unquoted.length) {
        details.appendChild(el("p", "", "Not found in the source, so the quotation marks were removed:"));
        var missing = el("ul");
        unquoted.forEach(function (quote) { missing.appendChild(el("li", "", quote)); });
        details.appendChild(missing);
      }
      showResult();
      return;
    }
    var issues = verification.issues_found || [];
    details.appendChild(el("p", "", issues.length
      ? "Issues found" + (verification.revised ? " (summary revised once)" : "") + ":"
      : "The verifier found no issues."));
    if (issues.length) {
      var list = el("ul");
      issues.forEach(function (issue) {
        list.appendChild(el("li", "", (issue.claim || "") + " — " + (issue.problem || "")));
      });
      details.appendChild(list);
    }
    if ((verification.remaining_issues || []).length) {
      details.appendChild(el("p", "", "Still unresolved:"));
      var left = el("ul");
      verification.remaining_issues.forEach(function (issue) {
        left.appendChild(el("li", "", (issue.claim || "") + " — " + (issue.problem || "")));
      });
      details.appendChild(left);
    }
    showResult();
  }

  function showResult() {
    $("result-why").open = false;
    setView("result");
    scrollToTop();
    loadHistory();
  }

  function renderSections(host, list) {
    host.textContent = "";
    (list || []).forEach(function (section) {
      var block = el("div", "section");
      if (section.heading) block.appendChild(el("h3", "", section.heading));
      block.appendChild(el("p", "", section.body || ""));
      host.appendChild(block);
    });
  }

  // -- chat --

  // Starts showing the open summary's conversation, resuming an unfinished answer.
  function openChat(changed) {
    chatToken += 1;
    if (changed) {
      $("chat-input").value = chatDrafts[current.id] || "";
      sizeChatInput();
      resetChatLevel(current.chat);
    }
    $("chat").hidden = !current.id;
    $("result").classList.toggle("with-chat", !!current.id);
    chatSignature = "";
    syncChatPrompts();
    applyChat(current.id, chatToken, current.chat || { messages: [], pending: null, has_source: true });
  }

  // A chat continues at the level it last used. A new one starts at the latest level picked.
  function resetChatLevel(state) {
    var used = state && ((state.pending && [state.pending]) || state.messages || []).filter(function (item) {
      return CHAT_LEVEL_LABELS[item.level];
    }).pop();
    var latest = null;
    try { latest = localStorage.getItem(CHAT_LEVEL_KEY); } catch (e) {}
    chatLevel = used ? used.level : CHAT_LEVEL_LABELS[latest] ? latest : defaultChatLevel;
    renderChatLevel();
  }

  // The level to send: the open chat's, or the first one offered if it is not available.
  function activeChatLevel() {
    return chatLevels.find(function (level) { return level.id === chatLevel; }) || chatLevels[0] || null;
  }

  function renderChatLevel() {
    var select = $("chat-level");
    var active = activeChatLevel();
    // With a single level there is nothing to choose.
    $("chat-level-row").hidden = chatLevels.length < 2;
    select.textContent = "";
    chatLevels.forEach(function (level) {
      var option = el("option", "", CHAT_LEVEL_LABELS[level.id] || level.id);
      option.value = level.id;
      select.appendChild(option);
    });
    if (active) select.value = active.id;
    $("chat-level-hint").textContent = active ? active.hint : "";
    select.title = active ? active.model : "";
  }

  function pickChatLevel(id) {
    chatLevel = id;
    try { localStorage.setItem(CHAT_LEVEL_KEY, id); } catch (e) {}
    renderChatLevel();
  }

  function chatIsCurrent(id, token) {
    return token === chatToken && !!current && current.id === id;
  }

  function chatBusy() {
    var pending = current && current.chat && current.chat.pending;
    return !!pending && pending.status === "running";
  }

  function updateChatForm() {
    $("chat-send").disabled = !modelReady || chatBusy() || !$("chat-input").value.trim();
  }

  function sizeChatInput() {
    var input = $("chat-input");
    input.style.height = "auto";
    if (input.scrollHeight) input.style.height = Math.min(input.scrollHeight, 180) + "px";
  }

  function syncChatPrompts() {
    var prompts = $("chat-prompts");
    if (prompts) prompts.hidden = !chatPromptsEnabled();
  }

  function updateChatJump() {
    var log = $("chat-log");
    var jump = $("chat-jump");
    if (!jump) return;
    var above = typeof log.scrollHeight === "number" &&
      log.scrollHeight - log.scrollTop - log.clientHeight > 120;
    jump.hidden = log.hidden || !above;
  }

  function copyChatText(text, button) {
    copyText(text).then(function () {
      button.textContent = "Copied";
      announce("Copied answer");
      setTimeout(function () { button.textContent = "Copy"; }, 1400);
    }).catch(function () {
      button.textContent = "Copy failed";
      setTimeout(function () { button.textContent = "Copy"; }, 1800);
    });
  }

  function setChatInputValue(text) {
    var input = $("chat-input");
    input.value = text;
    if (current && current.id) chatDrafts[current.id] = text;
    sizeChatInput();
    updateChatForm();
    input.focus();
    if (typeof input.setSelectionRange === "function") {
      input.setSelectionRange(text.length, text.length);
    }
  }

  function chatBubble(role, text, message, waiting) {
    var row = el("div", "chat-row " + role);
    var avatar = el("div", "chat-avatar " + role);
    avatar.setAttribute("aria-hidden", "true");
    avatar.appendChild(icon(role === "assistant" ? ICON.sparkle : ICON.user));
    var wrap = el("div", "chat-bubble-wrap");
    var bubble = el("div", "chat-msg " + role, text);
    var bits = [];
    if (message && CHAT_LEVEL_LABELS[message.level]) bits.push(CHAT_LEVEL_LABELS[message.level]);
    if (message && typeof message.cost_usd === "number") bits.push(money(message.cost_usd));
    if (bits.length) bubble.appendChild(el("span", "chat-meta", bits.join(" · ")));
    wrap.appendChild(bubble);
    if (role === "assistant" && text && !waiting) {
      var copy = el("button", "chat-copy", "Copy");
      copy.type = "button";
      copy.title = "Copy answer";
      copy.setAttribute("aria-label", "Copy answer");
      copy.addEventListener("click", function () { copyChatText(text, copy); });
      wrap.appendChild(copy);
    }
    row.appendChild(avatar);
    row.appendChild(wrap);
    return row;
  }

  function showChatNote(text) {
    var note = $("chat-pending").querySelector(".chat-note");
    if (note) note.remove();
    if (text) {
      $("chat-pending").appendChild(el("div", "chat-msg assistant waiting chat-note", text));
      announce(text);
    }
  }

  function showChatError(message, retry, label) {
    $("chat-error").textContent = message || "";
    $("chat-error").style.display = message ? "block" : "none";
    $("chat-retry").textContent = label || "Try again";
    $("chat-retry").hidden = !retry;
    $("chat-retry").onclick = retry || null;
  }

  function applyChat(id, token, state) {
    if (!chatIsCurrent(id, token)) return;
    clearTimeout(chatTimer);
    var wasRunning = chatBusy();
    current.chat = state;
    var messages = state.messages || [];
    var pending = state.pending;
    var running = !!pending && pending.status === "running";
    var log = $("chat-log");
    var wrap = $("chat-log-wrap");
    var wasHidden = log.hidden;
    // Follow the answer unless the reader scrolled up to an earlier one.
    var follow = wasHidden || log.scrollHeight - log.scrollTop - log.clientHeight < 60;
    var hasConversation = !!(messages.length || pending);
    log.hidden = !hasConversation;
    wrap.hidden = !hasConversation;
    log.setAttribute("aria-busy", running ? "true" : "false");
    $("chat-clear").hidden = !hasConversation;
    $("chat-empty").hidden = hasConversation;
    syncChatPrompts();
    $("chat-hint").textContent = state.has_source === false
      ? "This summary was saved without its source, so answers draw on the summary alone."
      : "Answers draw on the summary and the full original source.";

    var signature = JSON.stringify(messages);
    if (signature !== chatSignature) {
      chatSignature = signature;
      $("chat-messages").textContent = "";
      messages.forEach(function (message) {
        $("chat-messages").appendChild(chatBubble(message.role, message.content, message));
      });
      follow = true;
    }
    var host = $("chat-pending");
    host.textContent = "";
    if (pending) {
      host.appendChild(chatBubble("user", pending.question));
      if (running) {
        host.appendChild(chatBubble(
          pending.draft ? "assistant" : "assistant waiting",
          pending.draft || "Thinking…", null, true));
      }
    }
    showChatError(pending && pending.status === "error" ? pending.error : "",
      pending && pending.status === "error" ? function () { sendChat(pending.question); } : null);
    if (follow) log.scrollTop = log.scrollHeight;
    updateChatJump();
    updateChatForm();
    if (running) chatTimer = setTimeout(function () { pollChat(id, token, 0); }, pending.draft ? 400 : 700);
    if (wasRunning && !pending && messages.length) announce("Answer ready");
  }

  function pollChat(id, token, failures) {
    // Reopening the summary resumes the conversation.
    if (!chatIsCurrent(id, token) || view !== "result") return;
    api(entryPath(id, "chat")).then(function (state) {
      applyChat(id, token, state);
    }, function (err) {
      if (!chatIsCurrent(id, token)) return;
      var again = function () {
        if (!chatIsCurrent(id, token)) return;
        showChatError("");
        showChatNote("");
        pollChat(id, token, 0);
      };
      if (err.status === 401) {
        showChatNote("Sign in to see the answer.");
        resumers.chat = again;
        return;
      }
      if (err.transient && failures < POLL_RETRY_LIMIT) {
        if (!failures) showChatNote("Reconnecting…");
        chatTimer = setTimeout(function () { pollChat(id, token, failures + 1); }, retryDelay(failures + 1));
        return;
      }
      showChatNote("");
      if (!err.status) resumers.chat = again;
      showChatError(err.transient
        ? "The connection to the server was lost. The answer will appear here if it was finished."
        : "Could not load the answer. " + err.message, again, "Check again");
    });
  }

  function sendChat(question) {
    if (!current || !current.id || !modelReady || chatBusy()) return false;
    var id = current.id;
    var token = ++chatToken;
    var before = current.chat || { messages: [], has_source: true };
    var active = activeChatLevel();
    var level = active ? active.id : chatLevel;
    var show = function (pending) {
      applyChat(id, token, { messages: before.messages, has_source: before.has_source, pending: pending });
    };
    show({ status: "running", question: question, level: level, draft: "" });
    clearTimeout(chatTimer);  // Nothing to poll for until the server accepts the question.
    $("chat-log").scrollTop = $("chat-log").scrollHeight;
    post(entryPath(id, "chat"), { message: question, level: level }).then(function (state) {
      applyChat(id, token, state);
    }).catch(function (err) {
      show({ status: "error", question: question, level: level, error: err.message });
    });
    return true;
  }

  function submitChat() {
    var question = $("chat-input").value.trim();
    if (!question || !sendChat(question)) return;
    $("chat-input").value = "";
    delete chatDrafts[current.id];
    sizeChatInput();
    updateChatForm();
    $("chat-input").focus();
  }

  function clearChat() {
    if (!current || !current.id || !window.confirm("Clear this chat?")) return;
    var id = current.id;
    var hasSource = !current.chat || current.chat.has_source;
    var token = ++chatToken;
    clearTimeout(chatTimer);
    api(entryPath(id, "chat"), { method: "DELETE" }).then(function () {
      applyChat(id, token, { messages: [], pending: null, has_source: hasSource });
      if (!chatIsCurrent(id, token)) return;
      resetChatLevel(null);
      $("chat-input").focus();
    }).catch(function (err) {
      if (!chatIsCurrent(id, token)) return;
      applyChat(id, token, current.chat || { messages: [], pending: null, has_source: hasSource });
      showChatError("Could not clear the chat. " + err.message);
    });
  }

  function renderDraft(draft) {
    var sections = (draft && draft.sections) || [];
    if (!draft || (!draft.title && !sections.length)) {
      $("draft").hidden = true;
      return;
    }
    $("draft").hidden = false;
    $("draft-title").textContent = draft.title || "";
    renderSections($("draft-sections"), sections);
  }

  function beginRequest() {
    viewToken += 1;
    stopLoading();
    showError("");
    showError("", true);
    showNotice("");
    followFocus = true;
    activeController = new AbortController();
    return { token: viewToken, signal: activeController.signal };
  }

  function openEntry(id) {
    closeSidebar();
    var showing = view === "result" || view === "failed";
    var req = beginRequest();
    setUrl(id);
    api(entryPath(id), { signal: req.signal }).then(function (data) {
      if (req.token !== viewToken) return;
      if (data.status === "processing") openPending(data, req.token);
      else if (data.status === "error") renderFailure(data);
      else renderResult(data);
    }, function (err) {
      if (req.token !== viewToken || err.name === "AbortError") return;
      var retry = canRetry(err) ? function () { openEntry(id); } : null;
      var message = err.message;
      if (err.status === 404) {
        message = "This summary is no longer in History.";
        loadHistory(true);
      }
      if (showing) {
        // Keep what the reader has on the screen.
        followFocus = false;
        setUrl(current.id, true);
        showNotice(err.status === 404 ? message : "Could not open the summary. " + message, retry);
        return;
      }
      if (err.status === 404) setUrl("", true);
      showCompose();
      showError(message, false, retry);
    });
  }

  function openPending(data, token) {
    current = { id: data.id, title: data.title || "Processing…", status: "processing" };
    $("topbar-title").textContent = current.title;
    var elapsed = typeof data.elapsed === "number" && isFinite(data.elapsed) ? data.elapsed : 0;
    if (!elapsed && data.created_at) {
      var parsed = Date.parse(data.created_at);
      if (isFinite(parsed)) elapsed = Math.max(0, (Date.now() - parsed) / 1000);
    }
    startLoading(elapsed, "", data.template);
    showProgress(data);
    if (data.job_id) pollJob({ id: data.job_id, historyId: data.id }, token);
    else recoverJob({ historyId: data.id }, token);
    loadHistory(true);
  }

  // A failed entry has its own view: its error is not about the text in the compose box.
  function renderFailure(data) {
    current = data;
    $("topbar-title").textContent = data.title || "Summary failed";
    $("failed-title").textContent = data.title || "Summary failed";
    var bits = [];
    if (DETAIL_LABELS[data.detail]) bits.push(DETAIL_LABELS[data.detail]);
    if (data.created_at) bits.push(fmtDate(data.created_at));
    renderMeta($("failed-meta"), bits, data.source_url);
    $("failed-error").textContent = data.error || "Summarization failed.";
    $("failed-hint").hidden = !!data.can_retry;
    $("failed-template-field").hidden = !data.can_retry;
    $("failed-template-hint").hidden = !data.can_retry;
    $("failed-retry").hidden = !data.can_retry;
    setTemplate("failed-template", data.template);
    setView("failed");
    scrollToTop();
    loadHistory(true);
  }

  function deleteEntry(item) {
    var name = item.title ? "“" + item.title + "”" : "this summary";
    if (!window.confirm("Delete " + name + "? Its chat and saved source are deleted too.")) return;
    showNotice("");
    var id = item.id;
    var index = historyRows().findIndex(function (row) { return row.dataset.id === id; });
    listEditsInFlight += 1;
    api(entryPath(id), { method: "DELETE" }).catch(function (err) {
      if (err.status !== 404) throw err;  // Already deleted somewhere else.
    }).then(function () {
      delete chatDrafts[id];
      allHistoryItems = allHistoryItems.filter(function (other) { return other.id !== id; });
      if (current && current.id === id) {
        setUrl("", true);
        showCompose();
      }
      var active = document.activeElement;
      var free = !active || active === document.body || $("history-list").contains(active);
      historySignature = "";
      renderHistoryList();
      if (view === "library") renderLibrary();
      if (free) restoreListFocus({ id: id, index: index });
      announce("Summary deleted");
    }).catch(function (err) {
      showNotice("Could not delete the summary. " + err.message);
    }).then(function () {
      finishListEdit();
      loadHistory();
    });
  }

  function tickElapsed() {
    var seconds = Math.max(0, Math.round((Date.now() - startedAt) / 1000));
    var average = (currentGenre && timing.by_genre && timing.by_genre[currentGenre]) ||
      timing.average_seconds || DEFAULT_ESTIMATE_SECONDS;
    average = Math.max(15, average);
    var percent = Math.min(97, Math.round((seconds / average) * 100));
    $("progress-bar").style.width = percent + "%";
    $("progress").setAttribute("aria-valuenow", String(percent));
    var estimate = timing.samples ? "avg " + fmtSeconds(average) : "est. " + fmtSeconds(average);
    $("elapsed").textContent = fmtSeconds(seconds) + " · " + estimate +
      (seconds > average ? " · taking longer than usual" : "");
  }

  function setStage(text) {
    if (text === stageText) return;
    stageText = text;
    $("stage").textContent = text;
    announce(text);
  }

  // Shows what a running job, or its pending history entry, reports.
  function showProgress(data) {
    if (data.genre) currentGenre = data.genre;
    var chosen = TEMPLATE_NAMES[data.template];
    var detected = GENRE_LABELS[data.genre];
    if (data.stage) {
      // With a chosen template the classifier still reads the article, but not to pick a type.
      setStage(chosen ? "Using " + chosen + " template · " + (data.genre ? data.stage : "Reading the article…")
        : (detected ? "Detected " + detected + " · " : "") + data.stage);
    }
    if (typeof data.cost_usd === "number") $("cost").textContent = money(data.cost_usd) + " so far";
    renderDraft(data.draft);
  }

  function showLoadingError(message, again) {
    $("loading-error").textContent = message || "";
    $("loading-error").style.display = message ? "block" : "none";
    $("loading-retry").hidden = !message;
    $("loading-retry").onclick = again || null;
  }

  function startLoading(initialElapsedSeconds, title, template) {
    $("summarize").disabled = true;
    var offsetMs = typeof initialElapsedSeconds === "number" && isFinite(initialElapsedSeconds) && initialElapsedSeconds > 0
      ? initialElapsedSeconds * 1000 : 0;
    startedAt = Date.now() - offsetMs;
    currentGenre = null;
    $("loading-title").textContent = title || "Working on it";
    stageText = "";
    setStage(TEMPLATE_NAMES[template] ? "Using " + TEMPLATE_NAMES[template] + " template · Reading the article…"
      : "Identifying the article type…");
    showLoadingError("");
    $("cost").textContent = "";
    renderDraft(null);
    $("progress-bar").style.width = "0%";
    tickElapsed();
    setView("loading");
    scrollToTop();
    clearInterval(elapsedTimer);
    elapsedTimer = setInterval(tickElapsed, 1000);
  }

  function stopLoading() {
    clearInterval(elapsedTimer);
    clearTimeout(pollTimer);
    elapsedTimer = pollTimer = null;
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
    $("summarize").disabled = !modelReady;
  }

  // Goes back to where the job was started, with the reason it failed.
  function jobFailed(err, job) {
    stopLoading();
    var retry = canRetry(err) ? job.restart : null;
    if (job.previous) {
      setUrl(job.previous.id, true);
      if (job.previous.status === "error") {
        renderFailure(Object.assign({}, job.previous, { error: err.message, template: job.payload.template }));
        return;
      }
      renderResult(job.previous);
      if (job.payload.template) {
        $("redo-template").value = job.payload.template;
        updateRegenerate();
      }
      showError(err.message, true, retry);
    } else if (job.payload) {
      forgetSubmission(job.historyId);
      setUrl("", true);
      showCompose();
      showError(err.message, false, retry);
    } else {
      // Opened from History: the failure is saved there.
      openEntry(job.historyId);
    }
  }

  // The server no longer knows the job; its outcome may still be in History.
  function recoverJob(job, token) {
    var lost = function () {
      if (job.payload) {
        jobFailed(apiError("The summary was interrupted, probably because the server restarted. Try again.", 0), job);
        return;
      }
      setUrl("", true);
      showCompose();
      showError("This summary was interrupted and not saved. Summarize the article again.");
    };
    if (!job.historyId) {
      lost();
      return;
    }
    api(entryPath(job.historyId), { signal: activeController.signal }).then(function (data) {
      if (token !== viewToken) return;
      if (data.status === "processing") lost();
      else if (data.status === "error") jobFailed(apiError(data.error || "Summarization failed.", 0), job);
      else finishJob(data, job);
    }, function (err) {
      if (token !== viewToken || err.name === "AbortError") return;
      if (err.status === 404) lost();
      else jobStalled(err, job, token);
    });
  }

  // Waits for the server; the job goes on without this page.
  function jobStalled(err, job, token) {
    var again = function () {
      if (token !== viewToken) return;
      job.failures = 0;
      showLoadingError("");
      setStage("Reconnecting…");
      pollJob(job, token);
    };
    if (err.status === 401) {
      setStage("Sign in to keep following this summary. It is still running.");
      resumers.job = again;
      return;
    }
    job.failures = (job.failures || 0) + 1;
    if (err.transient && job.failures <= POLL_RETRY_LIMIT) {
      setStage("Reconnecting…");
      pollTimer = setTimeout(function () { pollJob(job, token); }, retryDelay(job.failures));
      return;
    }
    setStage("Waiting for the server");
    showLoadingError("The connection to the server was lost. The summary is still running and will appear in History.", again);
    if (!err.status) resumers.job = again;
  }

  function finishJob(result, job) {
    stopLoading();
    // Text that is saved nowhere else stays in the box.
    if (!result.save_failed) settleSubmission(job.historyId || "");
    renderResult(result);
    setUrl(current.id, true);
    announce(result.save_failed ? "Summary ready, but it could not be saved to History." : "Summary ready");
    loadConfig();
  }

  function pollJob(job, token) {
    if (token !== viewToken) return;
    api("api/jobs/" + encodeURIComponent(job.id), { signal: activeController.signal }).then(function (data) {
      if (token !== viewToken) return;
      job.failures = 0;
      if (typeof data.elapsed === "number" && isFinite(data.elapsed) && data.elapsed >= 0) {
        startedAt = Date.now() - data.elapsed * 1000;
      }
      if (data.status === "running") {
        showProgress(data);
        pollTimer = setTimeout(function () { pollJob(job, token); }, data.draft ? 400 : 800);
      } else if (data.status === "done" && data.result) {
        finishJob(data.result, job);
      } else {
        jobFailed(apiError(data.error || "The server did not return a summary.", 0), job);
      }
    }, function (err) {
      if (token !== viewToken || err.name === "AbortError") return;
      if (err.status === 404) recoverJob(job, token);
      else jobStalled(err, job, token);
    });
  }

  function summarize() {
    if ($("summarize").disabled) return;
    var text = $("text").value;
    showError("");
    if (!text.trim()) { showError("Paste an article first."); return; }
    var size = charCount(text);
    if (size > maxChars) {
      showError("This article has " + size.toLocaleString() + " characters. The limit is " +
        maxChars.toLocaleString() + ". Shorten it and try again.");
      return;
    }
    startSummaryJob("api/summarize", { text: text, template: $("template").value }, { restart: summarize });
  }

  function redoSummary(payload, title) {
    if (view !== "result" || !current || !current.id) return;
    startSummaryJob(entryPath(current.id, "redo"), payload, { previous: current, title: title });
  }

  function regenerate() {
    var key = $("redo-template").value;
    if (!canRegenerate(key)) return;
    redoSummary({ template: key }, TEMPLATE_NAMES[key]
      ? "Applying the " + TEMPLATE_NAMES[key] + " template" : "Choosing the type again");
  }

  function retryFailed() {
    if (view !== "failed" || !current) return;
    startSummaryJob(entryPath(current.id, "retry"), { template: $("failed-template").value },
      { previous: current, title: "Trying again" });
  }

  // options: previous (the entry to go back to if this fails), title, restart.
  async function startSummaryJob(path, payload, options) {
    var job = { payload: payload, previous: options.previous };
    job.restart = options.restart || function () { startSummaryJob(path, payload, options); };
    var req = beginRequest();
    if (!job.previous) {
      current = null;
      $("topbar-title").textContent = "New summary";
    }
    startLoading(0, options.title, payload.template);
    // A new version inherits the saved tags, including a just-cleared default.
    if (job.previous && tagSavesInFlight) {
      await tagQueue;
      if (req.token !== viewToken) return;
    }
    post(path, payload, req.signal).then(function (data) {
      if (req.token !== viewToken) return;
      if (!data.job_id) throw apiError("The server did not start the summary. Try again.", 0);
      job.id = data.job_id;
      job.historyId = data.history_id;
      if (job.historyId) {
        if (!job.previous) rememberSubmission(job.historyId, payload.text);
        current = { id: job.historyId, status: "processing" };
        setUrl(job.historyId);
      }
      pollJob(job, req.token);
      loadHistory();
    }).catch(function (err) {
      if (req.token !== viewToken || err.name === "AbortError") return;
      jobFailed(err, job);
    });
  }

  // -- settings panel --

  function settingsOpen() {
    var drawer = $("settings-drawer");
    return !!(drawer && !drawer.hidden);
  }

  function eachNode(selector, fn) {
    if (typeof document.querySelectorAll !== "function") return;
    Array.prototype.forEach.call(document.querySelectorAll(selector), fn);
  }

  function currentPrefs() {
    if (window.WisdomPrefs && typeof window.WisdomPrefs.getAll === "function") {
      try { return window.WisdomPrefs.getAll(); } catch (e) {}
    }
    return {
      readingFont: prefValue("readingFont", "sans"),
      readingSize: prefValue("readingSize", "standard"),
      readingWidth: prefValue("readingWidth", "comfortable"),
      sidebarDensity: prefValue("sidebarDensity", "comfortable"),
      chatLayout: prefValue("chatLayout", "split"),
      libraryView: prefValue("libraryView", "grid"),
      chatPrompts: prefValue("chatPrompts", true),
      sidebarCollapsed: prefValue("sidebarCollapsed", false),
      defaultTemplate: prefValue("defaultTemplate", "auto")
    };
  }

  function buildSettingsThemes() {
    var host = $("settings-themes");
    if (!host || !window.WisdomTheme || !window.WisdomTheme.themes) return;
    if (host.children && host.children.length) return;
    host.textContent = "";
    window.WisdomTheme.themes.forEach(function (t) {
      var btn = el("button", "settings-theme-card");
      btn.type = "button";
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-checked", "false");
      btn.dataset.themeChoice = t.id;
      var preview = el("span", "stc-preview");
      preview.style.background = t.bg;
      var card = el("span", "stc-card");
      card.style.background = t.card || "linear-gradient(135deg,#ffffff 50%,#171b27 50%)";
      var accent = el("span", "stc-accent");
      accent.style.background = t.accent;
      preview.appendChild(card);
      preview.appendChild(accent);
      var meta = el("span", "stc-meta");
      meta.appendChild(el("span", "stc-name", t.label));
      meta.appendChild(el("span", "stc-desc", t.desc));
      btn.appendChild(preview);
      btn.appendChild(meta);
      btn.appendChild(icon(ICON.check, "stc-check"));
      btn.addEventListener("click", function () {
        if (window.WisdomTheme) window.WisdomTheme.setTheme(t.id);
        syncSettingsThemes();
      });
      host.appendChild(btn);
    });
  }

  function syncSettingsThemes() {
    var host = $("settings-themes");
    if (!host || !window.WisdomTheme) return;
    var pref = window.WisdomTheme.getPreference();
    var children = host.children || [];
    Array.prototype.forEach.call(children, function (child) {
      if (!child || !child.dataset || !child.dataset.themeChoice) return;
      child.setAttribute("aria-checked", child.dataset.themeChoice === pref ? "true" : "false");
    });
  }

  function syncSettings() {
    var prefs = currentPrefs();
    eachNode("#settings-drawer [data-pref]", function (btn) {
      btn.setAttribute("aria-checked", prefs[btn.dataset.pref] === btn.dataset.value ? "true" : "false");
    });
    eachNode("#settings-drawer [data-pref-bool]", function (input) {
      input.checked = !!prefs[input.dataset.prefBool];
    });
    var select = $("pref-default-template");
    if (select) select.value = prefs.defaultTemplate || "auto";
    syncSettingsThemes();
  }

  function syncSidebarToggle() {
    var collapsed = sidebarCollapsedPref();
    var btn = $("sidebar-collapse");
    if (!btn) return;
    btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
    var label = collapsed ? "Expand sidebar" : "Collapse sidebar";
    btn.setAttribute("aria-label", label);
    btn.title = label;
  }

  function syncLibraryViewButtons() {
    var mode = libraryMode();
    var grid = $("library-view-grid");
    var list = $("library-view-list");
    if (grid) grid.setAttribute("aria-pressed", mode === "grid" ? "true" : "false");
    if (list) list.setAttribute("aria-pressed", mode === "list" ? "true" : "false");
  }

  function applyPrefsToUI() {
    syncSidebarToggle();
    syncChatPrompts();
    syncLibraryViewButtons();
    if (view === "library") renderLibrary();
    if (view === "compose" && !$("text").value) setTemplate("template", preferredTemplate());
    if (settingsOpen()) syncSettings();
  }

  function openSettings() {
    if (settingsOpen()) return;
    settingsReturnFocus = document.activeElement;
    settingsPreviousInert = { main: !!$("main").inert, sidebar: !!$("sidebar").inert };
    $("main").inert = true;
    $("sidebar").inert = true;
    $("settings-backdrop").hidden = false;
    $("settings-drawer").hidden = false;
    document.body.classList.add("settings-open");
    syncSettings();
    var close = $("settings-close");
    if (close && typeof close.focus === "function") close.focus();
  }

  function closeSettings() {
    if (!settingsOpen()) return;
    $("settings-drawer").hidden = true;
    $("settings-backdrop").hidden = true;
    var inert = settingsPreviousInert || { main: false, sidebar: false };
    settingsPreviousInert = null;
    $("main").inert = inert.main;
    $("sidebar").inert = inert.sidebar;
    document.body.classList.remove("settings-open");
    var target = settingsReturnFocus;
    settingsReturnFocus = null;
    var canFocus = target && typeof target.focus === "function" &&
      (typeof document.contains !== "function" || document.contains(target));
    if (canFocus) target.focus();
    else {
      var opener = $("topbar-settings");
      if (opener && typeof opener.focus === "function") opener.focus();
    }
  }

  function resetAllPreferences() {
    try {
      if (window.WisdomPrefs && typeof window.WisdomPrefs.reset === "function") {
        window.WisdomPrefs.reset();
      } else {
        var root = document.documentElement;
        if (root) {
          root.dataset.readingFont = "sans";
          root.dataset.readingSize = "standard";
          root.dataset.readingWidth = "comfortable";
          root.dataset.sidebarDensity = "comfortable";
          root.dataset.chatLayout = "split";
          root.dataset.libraryView = "grid";
          root.dataset.sidebarCollapsed = "false";
          root.dataset.chatPrompts = "true";
          root.dataset.defaultTemplate = "auto";
        }
      }
    } catch (e) {}
    applyPrefsToUI();
    syncSettings();
    announce("Preferences reset to defaults");
  }

  function bindSettingsControls() {
    buildSettingsThemes();
    eachNode("#settings-drawer [data-pref]", function (btn) {
      btn.addEventListener("click", function () {
        var patch = {};
        patch[btn.dataset.pref] = btn.dataset.value;
        setPrefs(patch);
        syncSettings();
      });
    });
    eachNode("#settings-drawer [data-pref-bool]", function (input) {
      input.addEventListener("change", function () {
        var patch = {};
        patch[input.dataset.prefBool] = !!input.checked;
        setPrefs(patch);
        syncSettings();
      });
    });
    eachNode(".chat-prompt", function (btn) {
      btn.addEventListener("click", function () {
        var text = btn.dataset.prompt || btn.textContent;
        if (text) setChatInputValue(text);
      });
    });
    var drawer = $("settings-drawer");
    if (drawer) {
      drawer.addEventListener("keydown", function (event) {
        if (event.key !== "Tab" || typeof drawer.querySelectorAll !== "function") return;
        var focusable = Array.prototype.filter.call(
          drawer.querySelectorAll("button, input, select, a[href]"),
          function (node) { return !node.disabled && !node.hidden; });
        if (!focusable.length) return;
        var first = focusable[0];
        var last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      });
    }
  }

  // -- the compose box --

  // Tells texts apart without keeping a copy of each.
  function fingerprint(text) {
    var hash = 5381;
    for (var i = 0; i < text.length; i += 1) hash = (hash * 33 + text.charCodeAt(i)) % 9007199254740;
    return text.length + ":" + hash;
  }

  function rememberSubmission(id, text) {
    submissions[id] = fingerprint(text);
    saveSubmissions();
  }

  function forgetSubmission(id) {
    delete submissions[id];
    saveSubmissions();
  }

  // Kept beside the draft, so that a reload does not turn a sent text into a new one.
  function saveSubmissions() {
    try { sessionStorage.setItem(SUBMISSIONS_KEY, JSON.stringify(submissions)); } catch (e) {}
  }

  // Forgets the text of a finished summary, unless it was edited since.
  function settleSubmission(id) {
    if (submissions[id] !== undefined && fingerprint($("text").value) === submissions[id]) {
      setText("");
      templateTouched = false;
      setTemplate("template", preferredTemplate());
    }
    forgetSubmission(id);
  }

  // Whether the box still holds a text that was sent and accepted. The server has it.
  function textWasSent() {
    var print = fingerprint($("text").value);
    return Object.keys(submissions).some(function (id) { return submissions[id] === print; });
  }

  // The same for summaries that finished while the reader looked at something else.
  function settleSubmissions() {
    allHistoryItems.forEach(function (item) {
      if (submissions[item.id] === undefined || item.status === "processing") return;
      if (item.status === "error") forgetSubmission(item.id);
      else settleSubmission(item.id);
    });
  }

  function setText(value) {
    $("text").value = value;
    textChanged();
    saveDraft();
  }

  function saveDraft() {
    clearTimeout(draftTimer);
    try {
      if ($("text").value) sessionStorage.setItem(DRAFT_KEY, $("text").value);
      else sessionStorage.removeItem(DRAFT_KEY);
    } catch (e) {}  // Storage is off or full; the text is still in the box.
  }

  function restoreDraft() {
    try {
      if (!$("text").value) $("text").value = sessionStorage.getItem(DRAFT_KEY) || "";
      submissions = JSON.parse(sessionStorage.getItem(SUBMISSIONS_KEY)) || {};
    } catch (e) {}
  }

  function textChanged() {
    updateCount();
    $("undo-clear").hidden = true;
    clearTimeout(draftTimer);
    draftTimer = setTimeout(saveDraft, 300);
  }

  function clearText() {
    showError("");
    if ($("text").value) {
      clearedText = $("text").value;
      setText("");
      $("undo-clear").hidden = false;
      announce("Text cleared. Undo is available.");
    }
    $("text").focus();
  }

  // Characters as the server counts them, not UTF-16 units.
  function charCount(text) {
    return text.length - (text.match(/[\uD800-\uDBFF][\uDC00-\uDFFF]/g) || []).length;
  }

  function updateCount() {
    var n = words($("text").value);
    var text = n.toLocaleString() + (n === 1 ? " word" : " words");
    if (n >= 100) text += " · ~" + Math.max(1, Math.round(n / 230)) + " min read";
    var size = $("text").value.length > maxChars * .8 ? charCount($("text").value) : 0;
    if (size > maxChars * .8) {
      text += " · " + size.toLocaleString() + " of " + maxChars.toLocaleString() + " characters";
    }
    $("count").textContent = text;
    $("count").classList.toggle("over", size > maxChars);
  }

  function showCompose() {
    viewToken += 1;
    stopLoading();
    current = null;
    settleSubmissions();
    $("topbar-title").textContent = "New summary";
    showError("");
    setView("compose");
    loadHistory();
  }

  function newSummary() {
    closeSidebar();
    setUrl("");
    if (textWasSent()) setText("");  // Or the next paste would be added to it.
    showCompose();
    templateTouched = false;
    setTemplate("template", preferredTemplate());
    $("text").focus();
  }

  function copyText(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      try {
        if (document.execCommand("copy")) resolve();
        else reject(new Error("Copy failed"));
      } catch (err) {
        reject(err);
      } finally {
        area.remove();
      }
    });
  }

  function slug(text) {
    return (text || "summary").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 60) || "summary";
  }

  $("summarize").addEventListener("click", summarize);
  $("template").addEventListener("change", function () {
    templateTouched = true;
    showTemplateHint("template");
  });
  $("clear").addEventListener("click", clearText);
  $("undo-clear").addEventListener("click", function () {
    setText(clearedText);
    clearedText = "";
    $("text").focus();
  });
  $("new").addEventListener("click", newSummary);
  $("again").addEventListener("click", newSummary);
  $("library-new").addEventListener("click", newSummary);
  $("library-empty-action").addEventListener("click", libraryEmptyAction);
  $("topbar-library").addEventListener("click", showLibrary);
  $("brand-home").addEventListener("click", function (event) {
    event.preventDefault();
    showLibrary();
  });
  $("sidebar-collapse").addEventListener("click", function () {
    setPrefs({ sidebarCollapsed: !sidebarCollapsedPref() });
    syncSidebarToggle();
  });
  $("open-settings").addEventListener("click", openSettings);
  $("topbar-settings").addEventListener("click", openSettings);
  $("settings-close").addEventListener("click", closeSettings);
  $("settings-done").addEventListener("click", closeSettings);
  $("settings-backdrop").addEventListener("click", closeSettings);
  $("settings-reset").addEventListener("click", resetAllPreferences);
  $("pref-default-template").addEventListener("change", function () {
    setPrefs({ defaultTemplate: this.value });
    syncSettings();
  });
  $("library-search").addEventListener("input", function () {
    libraryQuery = this.value;
    renderLibrary();
  });
  $("library-starred").addEventListener("click", function () {
    libraryStarred = !libraryStarred;
    this.setAttribute("aria-pressed", libraryStarred ? "true" : "false");
    renderLibrary();
  });
  $("library-genre").addEventListener("change", function () {
    libraryGenre = this.value;
    renderLibrary();
  });
  $("library-sort").addEventListener("change", function () {
    librarySort = this.value;
    renderLibrary();
  });
  $("library-view-grid").addEventListener("click", function () {
    setPrefs({ libraryView: "grid" });
    syncLibraryViewButtons();
    renderLibrary();
  });
  $("library-view-list").addEventListener("click", function () {
    setPrefs({ libraryView: "list" });
    syncLibraryViewButtons();
    renderLibrary();
  });
  $("more-detail").addEventListener("click", function () { redoSummary({ direction: "more" }, "Adding detail"); });
  $("less-detail").addEventListener("click", function () { redoSummary({ direction: "less" }, "Condensing the summary"); });
  $("redo-template").addEventListener("change", updateRegenerate);
  $("regenerate").addEventListener("click", regenerate);
  $("failed-template").addEventListener("change", function () { showTemplateHint("failed-template"); });
  $("failed-retry").addEventListener("click", retryFailed);
  $("failed-new").addEventListener("click", newSummary);
  $("notice-close").addEventListener("click", function () { showNotice(""); });
  $("menu").addEventListener("click", openSidebar);
  $("close-menu").addEventListener("click", closeSidebar);
  $("overlay").addEventListener("click", closeSidebar);
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && !event.defaultPrevented) {
      if (settingsOpen()) closeSettings();
      else closeSidebar();
    } else if ((event.ctrlKey || event.metaKey) && event.key === ",") {
      event.preventDefault();
      openSettings();
    }
  });
  narrow.addEventListener("change", closeSidebar);
  $("history-search").addEventListener("input", renderHistoryList);
  $("filter-starred").addEventListener("click", function () {
    starredOnly = !starredOnly;
    renderHistoryList();
  });
  $("tag-input").addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      commitTagInput();
    } else if (event.key === "Escape") {
      this.value = "";
      this.blur();
    }
  });
  $("tag-input").addEventListener("input", function (event) {
    var value = this.value;
    var cut = value.lastIndexOf(",");
    if (cut !== -1) {
      // A comma finishes the tags before it.
      if (addTags(value.slice(0, cut))) this.value = value.slice(cut + 1).replace(/^\s+/, "");
    } else if (event.inputType === "insertReplacementText" &&
               Array.prototype.some.call($("tag-suggestions").options, function (option) {
                 return option.value === value;
               })) {
      // Picking a suggestion adds it straight away.
      commitTagInput();
    }
  });
  $("tag-input").addEventListener("blur", function () {
    // Switching windows keeps the half-typed tag in the box for later.
    if (document.hasFocus()) commitTagInput();
  });
  $("star-btn").addEventListener("click", function () {
    if (!current || !current.id) return;
    toggleStar(current.id, !current.starred);
  });
  $("text").addEventListener("input", textChanged);
  $("text").addEventListener("keydown", function (event) {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") summarize();
  });
  $("chat-form").addEventListener("submit", function (event) {
    event.preventDefault();
    submitChat();
  });
  $("chat-input").addEventListener("input", function () {
    if (current && current.id) chatDrafts[current.id] = this.value;
    sizeChatInput();
    updateChatForm();
  });
  $("chat-input").addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      submitChat();
    }
  });
  $("chat-clear").addEventListener("click", clearChat);
  $("chat-level").addEventListener("change", function () { pickChatLevel(this.value); });
  $("chat-log").addEventListener("scroll", updateChatJump);
  $("chat-jump").addEventListener("click", function () {
    var log = $("chat-log");
    log.scrollTop = log.scrollHeight;
    updateChatJump();
  });
  $("copy").addEventListener("click", function () {
    if (!current) return;
    copyText(current.markdown || "").then(function () {
      $("copy").textContent = "Copied";
      announce("Copied");
      setTimeout(function () { $("copy").textContent = "Copy summary"; }, 1400);
    }).catch(function () {
      $("copy").textContent = "Copy failed";
      announce("Copy failed");
      setTimeout(function () { $("copy").textContent = "Copy summary"; }, 1800);
    });
  });
  $("download").addEventListener("click", function () {
    if (!current) return;
    var blob = new Blob([current.markdown || ""], { type: "text/markdown;charset=utf-8" });
    var link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = slug(current.summary && current.summary.title) + ".md";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () { URL.revokeObjectURL(link.href); }, 1000);
  });

  window.addEventListener("popstate", followUrl);
  window.addEventListener("hashchange", followUrl);
  window.addEventListener("pagehide", saveDraft);
  document.addEventListener("submit", function (event) {
    // Signing out leaves nothing behind in this tab.
    if (event.target.classList.contains("signout-form")) setText("");
  });
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) loadHistory();
  });

  restoreDraft();
  updateCount();
  bindSettingsControls();
  if (window.WisdomPrefs && typeof window.WisdomPrefs.onChange === "function") {
    window.WisdomPrefs.onChange(function () {
      applyPrefsToUI();
      if (settingsOpen()) syncSettings();
    });
  }
  if (window.WisdomTheme && typeof window.WisdomTheme.onChange === "function") {
    window.WisdomTheme.onChange(function () { syncSettingsThemes(); });
  }
  applyPrefsToUI();
  setTemplate("template", preferredTemplate());
  urlId = idFromUrl();
  urlLibrary = isLibraryHash();
  if (urlLibrary && !urlId) $("topbar-title").textContent = "Library";
  setView(urlId ? "" : (urlLibrary ? "library" : "compose"));
  loadConfig();
  loadHistory();
  setInterval(function () { if (!document.hidden) loadHistory(); }, 5000);
  if (urlId) openEntry(urlId);
  else if (urlLibrary) renderLibrary();
})();
