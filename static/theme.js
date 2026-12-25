(function () {
  "use strict";
  var STORAGE_KEY = "wisdom-theme";
  var PREFS_KEY = "wisdom-prefs";
  var THEMES = [
    { id: "system", label: "Auto", desc: "Match system", bg: "linear-gradient(135deg,#f6f7fb 50%,#090a10 50%)", card: "", accent: "#6366f1" },
    { id: "paper", label: "Paper", desc: "Crisp light", bg: "#f6f7fb", card: "#ffffff", accent: "#4f46e5" },
    { id: "obsidian", label: "Obsidian", desc: "Sleek dark", bg: "#090a10", card: "#171b27", accent: "#6366f1" },
    { id: "midnight", label: "Midnight", desc: "Nordic slate", bg: "#0b111a", card: "#172334", accent: "#38bdf8" },
    { id: "forest", label: "Forest", desc: "Deep emerald", bg: "#08110e", card: "#152520", accent: "#34d399" },
    { id: "sandstone", label: "Sandstone", desc: "Warm editorial", bg: "#faf5ee", card: "#fffdf9", accent: "#b8522e" }
  ];
  var VALID = {};
  THEMES.forEach(function (t) { VALID[t.id] = t; });

  var PREF_DEFAULTS = {
    readingFont: "sans",
    readingSize: "standard",
    readingWidth: "comfortable",
    sidebarDensity: "comfortable",
    chatLayout: "split",
    chatPrompts: true,
    defaultTemplate: "auto",
    sidebarCollapsed: false,
    libraryView: "grid"
  };

  var PREF_ALLOWED = {
    readingFont: { sans: 1, serif: 1 },
    readingSize: { compact: 1, standard: 1, large: 1 },
    readingWidth: { focused: 1, comfortable: 1, wide: 1 },
    sidebarDensity: { comfortable: 1, compact: 1 },
    chatLayout: { split: 1, stacked: 1 },
    libraryView: { grid: 1, list: 1 }
  };

  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  var pickers = [];
  var themeListeners = [];
  var prefListeners = [];

  function readPref() {
    try {
      var saved = localStorage.getItem(STORAGE_KEY);
      if (saved && Object.prototype.hasOwnProperty.call(VALID, saved)) return saved;
    } catch (e) {}
    return "system";
  }

  function resolveTheme(pref) {
    if (pref === "system") return media && media.matches ? "obsidian" : "paper";
    return Object.prototype.hasOwnProperty.call(VALID, pref) ? pref : "paper";
  }

  function applyTheme(pref, persist) {
    var chosen = Object.prototype.hasOwnProperty.call(VALID, pref) ? pref : "system";
    var applied = resolveTheme(chosen);
    document.documentElement.dataset.themePref = chosen;
    document.documentElement.dataset.theme = applied;
    if (persist) {
      try { localStorage.setItem(STORAGE_KEY, chosen); } catch (e) {}
    }
    syncPickers(chosen, applied);
    themeListeners.forEach(function (fn) {
      try { fn(chosen, applied); } catch (e) {}
    });
    try {
      window.dispatchEvent(new CustomEvent("wisdom-theme-change", { detail: { pref: chosen, applied: applied } }));
    } catch (e) {}
  }

  function sanitizePrefs(raw) {
    var out = Object.assign({}, PREF_DEFAULTS);
    if (!raw || typeof raw !== "object") return out;
    Object.keys(PREF_ALLOWED).forEach(function (key) {
      if (typeof raw[key] === "string" && Object.prototype.hasOwnProperty.call(PREF_ALLOWED[key], raw[key])) {
        out[key] = raw[key];
      }
    });
    if (typeof raw.chatPrompts === "boolean") out.chatPrompts = raw.chatPrompts;
    if (typeof raw.sidebarCollapsed === "boolean") out.sidebarCollapsed = raw.sidebarCollapsed;
    if (typeof raw.defaultTemplate === "string" && /^[a-z0-9_]{1,40}$/.test(raw.defaultTemplate)) {
      out.defaultTemplate = raw.defaultTemplate;
    }
    return out;
  }

  function readAllPrefs() {
    try {
      var raw = localStorage.getItem(PREFS_KEY);
      return sanitizePrefs(raw ? JSON.parse(raw) : null);
    } catch (e) {
      return Object.assign({}, PREF_DEFAULTS);
    }
  }

  function applyPrefs(prefs, persist) {
    var clean = sanitizePrefs(prefs);
    var root = document.documentElement;
    root.dataset.readingFont = clean.readingFont;
    root.dataset.readingSize = clean.readingSize;
    root.dataset.readingWidth = clean.readingWidth;
    root.dataset.sidebarDensity = clean.sidebarDensity;
    root.dataset.chatLayout = clean.chatLayout;
    root.dataset.libraryView = clean.libraryView;
    root.dataset.sidebarCollapsed = clean.sidebarCollapsed ? "true" : "false";
    root.dataset.chatPrompts = clean.chatPrompts ? "true" : "false";
    root.dataset.defaultTemplate = clean.defaultTemplate;
    if (persist) {
      try { localStorage.setItem(PREFS_KEY, JSON.stringify(clean)); } catch (e) {}
    }
    prefListeners.forEach(function (fn) {
      try { fn(clean); } catch (e) {}
    });
    return clean;
  }

  function svgEl(pathData, className) {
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

  function syncPickers(pref, applied) {
    var info = VALID[pref] || VALID.system;
    var appliedInfo = VALID[applied] || VALID.paper;
    pickers.forEach(function (p) {
      p.label.textContent = info.label;
      p.dot.style.background = pref === "system"
        ? "linear-gradient(135deg, " + appliedInfo.accent + " 0%, " + appliedInfo.bg + " 100%)"
        : info.accent;
      p.options.forEach(function (btn) {
        btn.setAttribute("aria-checked", btn.dataset.themeOption === pref ? "true" : "false");
      });
    });
  }

  function closeAll(except) {
    pickers.forEach(function (p) {
      if (p === except) return;
      p.menu.hidden = true;
      p.trigger.setAttribute("aria-expanded", "false");
    });
  }

  function mountPicker(host) {
    host.classList.add("theme-picker");
    host.textContent = "";

    var trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "theme-trigger";
    trigger.setAttribute("aria-haspopup", "menu");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-label", "Change theme");

    var dot = document.createElement("span");
    dot.className = "theme-trigger-dot";
    var label = document.createElement("span");
    label.className = "theme-trigger-label";
    var chevron = svgEl("M6 9l6 6 6-6", "theme-trigger-chevron");
    trigger.appendChild(dot);
    trigger.appendChild(label);
    trigger.appendChild(chevron);

    var menu = document.createElement("div");
    menu.className = "theme-menu";
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-label", "Color themes");
    menu.hidden = true;

    var head = document.createElement("div");
    head.className = "theme-menu-head";
    head.textContent = "Appearance";
    menu.appendChild(head);

    var options = [];
    THEMES.forEach(function (t) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "theme-option";
      btn.setAttribute("role", "menuitemradio");
      btn.setAttribute("aria-checked", "false");
      btn.dataset.themeOption = t.id;

      var swatch = document.createElement("span");
      swatch.className = "theme-swatch";
      swatch.style.background = t.bg;
      if (t.card) {
        var card = document.createElement("span");
        card.className = "theme-swatch-card";
        card.style.background = t.card;
        swatch.appendChild(card);
      }
      var accent = document.createElement("span");
      accent.className = "theme-swatch-accent";
      accent.style.background = t.accent;
      swatch.appendChild(accent);

      var text = document.createElement("span");
      text.className = "theme-option-text";
      var name = document.createElement("span");
      name.className = "theme-option-name";
      name.textContent = t.label;
      var desc = document.createElement("span");
      desc.className = "theme-option-desc";
      desc.textContent = t.desc;
      text.appendChild(name);
      text.appendChild(desc);

      var check = svgEl("M20 6L9 17l-5-5", "theme-option-check");
      btn.appendChild(swatch);
      btn.appendChild(text);
      btn.appendChild(check);

      btn.addEventListener("click", function () {
        applyTheme(t.id, true);
        menu.hidden = true;
        trigger.setAttribute("aria-expanded", "false");
        trigger.focus();
      });

      options.push(btn);
      menu.appendChild(btn);
    });

    var picker = { host: host, trigger: trigger, dot: dot, label: label, menu: menu, options: options };
    pickers.push(picker);

    trigger.addEventListener("click", function (event) {
      event.stopPropagation();
      var opening = menu.hidden;
      closeAll(picker);
      menu.hidden = !opening;
      trigger.setAttribute("aria-expanded", opening ? "true" : "false");
      if (opening) {
        var active = options.find(function (o) { return o.getAttribute("aria-checked") === "true"; }) || options[0];
        if (active) active.focus();
      }
    });

    menu.addEventListener("keydown", function (event) {
      var idx = options.indexOf(document.activeElement);
      if (event.key === "Escape") {
        menu.hidden = true;
        trigger.setAttribute("aria-expanded", "false");
        trigger.focus();
      } else if (event.key === "ArrowDown") {
        event.preventDefault();
        options[(idx + 1) % options.length].focus();
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        options[(idx - 1 + options.length) % options.length].focus();
      } else if (event.key === "Home") {
        event.preventDefault();
        options[0].focus();
      } else if (event.key === "End") {
        event.preventDefault();
        options[options.length - 1].focus();
      }
    });

    host.appendChild(trigger);
    host.appendChild(menu);
  }

  function init() {
    document.querySelectorAll("[data-theme-picker]").forEach(mountPicker);
    applyTheme(readPref(), false);
    applyPrefs(readAllPrefs(), false);
    document.addEventListener("click", function (event) {
      pickers.forEach(function (p) {
        if (!p.menu.hidden && !p.host.contains(event.target)) {
          p.menu.hidden = true;
          p.trigger.setAttribute("aria-expanded", "false");
        }
      });
    });
    if (media && typeof media.addEventListener === "function") {
      media.addEventListener("change", function () {
        if (readPref() === "system") applyTheme("system", false);
      });
    }
    window.addEventListener("storage", function (event) {
      if (event.key === STORAGE_KEY) applyTheme(readPref(), false);
      if (event.key === PREFS_KEY) applyPrefs(readAllPrefs(), false);
    });
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(function () {
        document.documentElement.classList.add("theme-ready");
      });
    }
  }

  window.WisdomTheme = {
    themes: THEMES.map(function (t) {
      return { id: t.id, label: t.label, desc: t.desc, bg: t.bg, card: t.card, accent: t.accent };
    }),
    getPreference: readPref,
    getApplied: function () { return document.documentElement.dataset.theme || resolveTheme(readPref()); },
    setTheme: function (id) { applyTheme(id, true); },
    onChange: function (fn) { if (typeof fn === "function") themeListeners.push(fn); }
  };

  window.WisdomPrefs = {
    defaults: Object.assign({}, PREF_DEFAULTS),
    getAll: readAllPrefs,
    get: function (key) { return readAllPrefs()[key]; },
    set: function (patch) { return applyPrefs(Object.assign(readAllPrefs(), patch), true); },
    reset: function () {
      try { localStorage.removeItem(PREFS_KEY); } catch (e) {}
      return applyPrefs(PREF_DEFAULTS, false);
    },
    onChange: function (fn) { if (typeof fn === "function") prefListeners.push(fn); }
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
