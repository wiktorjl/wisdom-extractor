(function () {
  "use strict";
  var STORAGE_KEY = "wisdom-theme";
  var THEMES = [
    { id: "system", label: "Auto", desc: "Match system", bg: "linear-gradient(135deg,#f7f8fb 50%,#090a0f 50%)", card: "", accent: "#6366f1" },
    { id: "paper", label: "Paper", desc: "Crisp light", bg: "#f7f8fb", card: "#ffffff", accent: "#4f46e5" },
    { id: "obsidian", label: "Obsidian", desc: "Sleek dark", bg: "#090a0f", card: "#171a25", accent: "#6366f1" },
    { id: "midnight", label: "Midnight", desc: "Nordic slate", bg: "#0b111a", card: "#172334", accent: "#38bdf8" },
    { id: "forest", label: "Forest", desc: "Deep emerald", bg: "#08110e", card: "#152520", accent: "#34d399" },
    { id: "sandstone", label: "Sandstone", desc: "Warm editorial", bg: "#faf5ee", card: "#fffdf9", accent: "#b8522e" }
  ];
  var VALID = {};
  THEMES.forEach(function (t) { VALID[t.id] = t; });

  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  var pickers = [];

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
    try {
      window.dispatchEvent(new CustomEvent("wisdom-theme-change", { detail: { pref: chosen, applied: applied } }));
    } catch (e) {}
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
    setTheme: function (id) { applyTheme(id, true); }
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
