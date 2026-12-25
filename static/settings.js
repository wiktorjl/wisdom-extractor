(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var state = null;
  var selectedDetail = "standard";
  var saving = false;
  var dirty = false;

  var TEXT_FIELDS = [
    "summarizer_model",
    "summarizer_base_url",
    "chat_model_fast",
    "chat_model_balanced",
    "chat_model_smart"
  ];
  var NUMBER_FIELDS = [
    "chat_context_messages",
    "history_limit",
    "max_jobs",
    "summarizer_timeout",
    "summarizer_retries",
    "summarizer_deadline",
    "summarizer_job_timeout"
  ];
  var AUTO_HINT = "Picks the type that fits the article.";
  var KEY_MASK = "********";
  var INHERITED_DISPLAY = ["summarizer_model", "summarizer_base_url"];

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function svgCheck() {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2.2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("class", "theme-card-check");
    svg.setAttribute("aria-hidden", "true");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M20 6L9 17l-5-5");
    svg.appendChild(path);
    return svg;
  }

  // -- Theme cards (client-side) --

  function renderThemes() {
    var host = $("theme-grid");
    if (!host || !window.WisdomTheme) return;
    var current = window.WisdomTheme.getPreference();
    host.textContent = "";
    window.WisdomTheme.themes.forEach(function (theme) {
      var btn = el("button", "theme-card");
      btn.type = "button";
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-checked", theme.id === current ? "true" : "false");
      btn.dataset.themeId = theme.id;

      var swatch = el("span", "theme-swatch");
      swatch.style.background = theme.bg || "";
      if (theme.card) {
        var card = el("span", "theme-swatch-card");
        card.style.background = theme.card;
        swatch.appendChild(card);
      }
      var accent = el("span", "theme-swatch-accent");
      accent.style.background = theme.accent || "";
      swatch.appendChild(accent);

      var text = el("span");
      text.appendChild(el("span", "theme-card-name", theme.label));
      text.appendChild(el("span", "theme-card-desc", theme.desc));

      btn.appendChild(swatch);
      btn.appendChild(text);
      btn.appendChild(svgCheck());
      btn.addEventListener("click", function () {
        window.WisdomTheme.setTheme(theme.id);
      });
      host.appendChild(btn);
    });
  }

  function syncThemeCards() {
    if (!window.WisdomTheme) return;
    var pref = window.WisdomTheme.getPreference();
    Array.prototype.forEach.call($("theme-grid").querySelectorAll(".theme-card"), function (btn) {
      btn.setAttribute("aria-checked", btn.dataset.themeId === pref ? "true" : "false");
    });
  }

  // -- API helpers --

  function request(path, options) {
    return fetch(path, options).then(function (r) {
      return r.text().then(function (body) { return { response: r, body: body }; });
    }).catch(function () {
      var err = new Error("Could not reach the server. Check your connection and try again.");
      err.status = 0;
      throw err;
    }).then(function (reply) {
      var status = reply.response.status;
      if (status === 401) {
        $("session-banner").hidden = false;
        var err = new Error("Your session has ended. Sign in and try again.");
        err.status = 401;
        throw err;
      }
      var data = null;
      try { data = JSON.parse(reply.body); } catch (e) {}
      if (!data || typeof data !== "object") {
        var bad = new Error("The server returned an unexpected response (status " + status + ").");
        bad.status = status;
        throw bad;
      }
      if (!reply.response.ok) {
        var fail = new Error(data.error || "Request failed (status " + status + ").");
        fail.status = status;
        throw fail;
      }
      $("session-banner").hidden = true;
      return data;
    });
  }

  function post(path, payload) {
    return request(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {})
    });
  }

  function showFeedback(message, tone) {
    var box = $("feedback");
    if (!message) {
      box.hidden = true;
      box.textContent = "";
      box.className = "feedback";
      return;
    }
    box.hidden = false;
    box.textContent = message;
    box.className = "feedback " + (tone === "error" ? "error" : "ok");
    box.setAttribute("role", tone === "error" ? "alert" : "status");
  }

  // -- Form state & rendering --

  function updateTemplateHint() {
    var option = $("default_template").selectedOptions[0];
    $("hint-default_template").textContent = (option && option.dataset.technique) || AUTO_HINT;
  }

  function setDetailSelection(value) {
    selectedDetail = value || "standard";
    Array.prototype.forEach.call($("detail-group").querySelectorAll("[data-detail]"), function (btn) {
      btn.setAttribute("aria-checked", btn.dataset.detail === selectedDetail ? "true" : "false");
    });
  }

  function setTagVisibility(key, isCustom) {
    var tag = $("tag-" + key);
    if (tag) tag.hidden = !isCustom;
  }

  function renderKeyStatus(badgeId, clearBtnId, info, kind) {
    var badge = $(badgeId);
    var clearBtn = $(clearBtnId);
    var mask = info.masked || (info.configured ? KEY_MASK : "");
    badge.title = "";
    if (info.source === "settings") {
      badge.className = "badge accent";
      badge.textContent = "Saved in Settings · " + mask;
      clearBtn.hidden = false;
    } else if (info.source === "env") {
      badge.className = "badge ok";
      badge.textContent = "Configured · " + mask;
      badge.title = info.env_provider ? "Provided by the server environment (" + info.env_provider + ")" : "Provided by the server environment";
      clearBtn.hidden = true;
    } else {
      badge.className = "badge warn";
      badge.textContent = "Not configured";
      clearBtn.hidden = true;
    }
    var input = $(kind === "llm" ? "summarizer_api_key" : "jev_api_key");
    var configured = !!info.configured;
    input.dataset.configured = configured ? "true" : "false";
    input.dataset.masked = configured ? "true" : "false";
    input.type = configured ? "text" : "password";
    input.value = configured ? mask : "";
    input.placeholder = configured ? "Leave blank to keep current key" : "Enter API key";
  }

  function bindSecretInput(id) {
    var input = $(id);
    input.addEventListener("focus", function () {
      if (input.dataset.masked !== "true") return;
      input.dataset.masked = "false";
      input.type = "password";
      input.value = "";
      input.placeholder = "Leave blank to keep current key";
    });
    input.addEventListener("blur", function () {
      if (input.value.trim() || input.dataset.configured !== "true") return;
      input.dataset.masked = "true";
      input.type = "text";
      input.value = KEY_MASK;
    });
  }

  function hasOverride(key) {
    var values = (state && state.values) || {};
    return values[key] !== null && values[key] !== undefined && values[key] !== "";
  }

  function inheritedDisplay(key, data) {
    var values = data.values || {};
    if (values[key] !== null && values[key] !== undefined && values[key] !== "") return "";
    var effective = data.effective || {};
    var defaults = data.defaults || {};
    return effective[key] || defaults[key] || "";
  }

  function populateForm(data) {
    state = data;
    var values = data.values || {};
    var defaults = data.defaults || {};
    var effective = data.effective || {};
    var secrets = data.secrets || {};
    var status = data.status || {};

    TEXT_FIELDS.forEach(function (key) {
      var input = $(key);
      var custom = values[key] !== null && values[key] !== undefined && values[key] !== "";
      var shown = custom ? values[key] : (INHERITED_DISPLAY.indexOf(key) !== -1 ? inheritedDisplay(key, data) : "");
      input.value = shown || "";
      if (key.indexOf("chat_model_") === 0) {
        input.placeholder = defaults[key] ? "Env: " + defaults[key] : "Same as summarizer model";
      } else {
        input.placeholder = defaults[key] ? "Default: " + defaults[key] : "";
      }
      input.title = INHERITED_DISPLAY.indexOf(key) !== -1 && !custom
        ? "Currently inherited from the server environment or default"
        : "";
      setTagVisibility(key, custom);
    });

    NUMBER_FIELDS.forEach(function (key) {
      var input = $(key);
      input.value = values[key] !== null && values[key] !== undefined ? String(values[key]) : "";
      input.placeholder = defaults[key] !== undefined ? "Default: " + defaults[key] : "";
      setTagVisibility(key, values[key] !== null && values[key] !== undefined);
    });

    $("summarizer_reasoning").value = values.summarizer_reasoning || "";
    $("summarizer_reasoning").options[0].textContent =
      "Inherit default (" + (defaults.summarizer_reasoning || "none") + ")";
    setTagVisibility("summarizer_reasoning", !!values.summarizer_reasoning);

    $("default_template").value = values.default_template || "auto";
    updateTemplateHint();
    setTagVisibility("default_template", !!values.default_template && values.default_template !== "auto");

    setDetailSelection(effective.default_detail || "standard");
    setTagVisibility("default_detail", !!values.default_detail && values.default_detail !== "standard");

    $("default_chat_level").value = effective.default_chat_level || "fast";
    setTagVisibility("default_chat_level", !!values.default_chat_level && values.default_chat_level !== "fast");

    $("auto_tag_enabled").checked = effective.auto_tag_enabled !== false;

    renderKeyStatus("llm-key-status", "clear-llm-key", secrets.summarizer_api_key || {}, "llm");
    renderKeyStatus("jev-key-status", "clear-jev-key", secrets.jev_api_key || {}, "jev");

    renderStatus(status, effective);
    setDirty(false);
    $("reset-defaults").disabled = !data.has_overrides || saving;
  }

  function renderStatus(status, effective) {
    var summarizer = status.summarizer || {};
    var ready = !!summarizer.available;

    $("pill-model-dot").className = "status-dot " + (ready ? "ready" : "warn");
    $("pill-model").textContent = ready
      ? "Model ready · " + (summarizer.model || "")
      : "Model not configured";

    var modelBadge = $("model-badge");
    modelBadge.className = "badge " + (ready ? "ok" : "warn");
    modelBadge.textContent = ready ? "Ready" : "Needs API key";

    var savedCount = status.history_count || 0;
    var starredCount = status.starred_count || 0;
    var unstarredCount = Math.max(0, savedCount - starredCount);
    var limit = status.history_limit || effective.history_limit || 100;

    $("pill-history").hidden = false;
    $("pill-history").textContent = savedCount + " / " + limit + " summaries" +
      (starredCount ? " · " + starredCount + " starred" : "");

    $("pill-jev").hidden = false;
    $("pill-jev").textContent = status.jev_active
      ? "Auto-tag: Active"
      : (effective.auto_tag_enabled === false ? "Auto-tag: Paused" : "Auto-tag: No key");

    var jevBadge = $("jev-badge");
    if (status.jev_active) {
      jevBadge.className = "badge ok";
      jevBadge.textContent = "Active";
    } else if (effective.auto_tag_enabled === false) {
      jevBadge.className = "badge";
      jevBadge.textContent = "Paused";
    } else {
      jevBadge.className = "badge warn";
      jevBadge.textContent = "No API key";
    }

    var levelsHost = $("chat-levels-preview");
    levelsHost.textContent = "";
    var levels = status.chat_levels || [];
    if (!levels.length) {
      levelsHost.appendChild(el("span", "field-hint", "Configure an LLM API key to enable chat levels."));
    } else {
      levels.forEach(function (level) {
        var chip = el("span", "level-chip");
        chip.appendChild(el("strong", "", level.id.charAt(0).toUpperCase() + level.id.slice(1)));
        chip.appendChild(el("code", "", level.model || ""));
        levelsHost.appendChild(chip);
      });
    }

    $("history-badge").textContent = savedCount + " saved" + (status.tag_count ? " · " + status.tag_count + " tags" : "");
    $("clear-unstarred").disabled = unstarredCount === 0;
    $("clear-unstarred-desc").textContent = unstarredCount
      ? "Remove " + unstarredCount + " unstarred " + (unstarredCount === 1 ? "summary" : "summaries") +
        " while keeping " + (starredCount ? starredCount + " starred." : "starred summaries safe.")
      : "There are no unstarred summaries to clear.";
    $("clear-all-history").disabled = savedCount === 0;

    $("info-auth").textContent = status.auth_enabled
      ? "Required (" + (status.auth_username || "signed in") + ")"
      : "Off (local access)";
    $("info-base-path").textContent = status.base_path || "/";
    $("info-proxy").textContent = status.trust_proxy ? "Trusted (X-Forwarded-*)" : "Not trusted";
    if (status.app_version) $("info-version").textContent = status.app_version;
    if (status.deployed_at) $("info-deployed").textContent = status.deployed_at;
  }

  function setDirty(isDirty) {
    dirty = !!isDirty;
    var label = $("save-bar-status");
    label.className = "save-bar-status" + (dirty ? " dirty" : "");
    label.textContent = saving ? "Saving settings…" : (dirty ? "You have unsaved changes" : "All server settings saved");
    $("save-btn").disabled = !dirty || saving;
    $("discard-btn").disabled = !dirty || saving;
    $("reset-defaults").disabled = !(state && state.has_overrides) || saving;
  }

  function collectPatch() {
    var patch = {};
    TEXT_FIELDS.forEach(function (key) {
      var val = $(key).value.trim();
      if (INHERITED_DISPLAY.indexOf(key) !== -1 && !hasOverride(key) &&
          val === inheritedDisplay(key, state || {}).trim()) {
        patch[key] = null;
      } else {
        patch[key] = val || null;
      }
    });
    NUMBER_FIELDS.forEach(function (key) {
      var raw = $(key).value.trim();
      if (!raw) {
        patch[key] = null;
      } else {
        var num = Number(raw);
        patch[key] = isFinite(num) ? num : raw;
      }
    });
    patch.summarizer_reasoning = $("summarizer_reasoning").value || null;
    patch.default_template = $("default_template").value || "auto";
    patch.default_detail = selectedDetail;
    patch.default_chat_level = $("default_chat_level").value || "fast";
    patch.auto_tag_enabled = $("auto_tag_enabled").checked;

    var llmKey = $("summarizer_api_key").value.trim();
    if (llmKey && llmKey !== KEY_MASK) patch.summarizer_api_key = llmKey;
    var jevKey = $("jev_api_key").value.trim();
    if (jevKey && jevKey !== KEY_MASK) patch.jev_api_key = jevKey;

    return patch;
  }

  function saveSettings(event) {
    if (event) event.preventDefault();
    if (saving || !dirty) return;
    saving = true;
    showFeedback("");
    setDirty(true);
    var patch = collectPatch();
    post("api/settings", patch).then(function (data) {
      saving = false;
      try {
        if (patch.default_chat_level) {
          localStorage.setItem("wisdom-chat-level", patch.default_chat_level);
        }
      } catch (e) {}
      populateForm(data);
      showFeedback("Settings saved and applied.", "ok");
    }).catch(function (err) {
      saving = false;
      setDirty(true);
      showFeedback(err.message, "error");
    });
  }

  function clearSecret(key, label) {
    if (saving) return;
    if (!window.confirm("Remove the saved " + label + "? The server will fall back to its environment variable if one is set.")) {
      return;
    }
    saving = true;
    showFeedback("");
    var payload = {};
    payload[key] = "";
    post("api/settings", payload).then(function (data) {
      saving = false;
      populateForm(data);
      showFeedback("Removed saved " + label + ".", "ok");
    }).catch(function (err) {
      saving = false;
      setDirty(dirty);
      showFeedback(err.message, "error");
    });
  }

  function resetAllDefaults() {
    if (saving) return;
    if (!window.confirm("Reset all server settings (including saved API keys) back to environment and built-in defaults?")) {
      return;
    }
    saving = true;
    showFeedback("");
    post("api/settings/reset", {}).then(function (data) {
      saving = false;
      populateForm(data);
      showFeedback("All server settings were reset to defaults.", "ok");
    }).catch(function (err) {
      saving = false;
      setDirty(dirty);
      showFeedback(err.message, "error");
    });
  }

  function clearHistory(scope) {
    if (saving) return;
    var prompt = scope === "all"
      ? "Permanently delete ALL saved summaries, including starred ones and chats? This cannot be undone."
      : "Delete all unstarred summaries and their chats? Starred summaries will be kept.";
    if (!window.confirm(prompt)) return;
    saving = true;
    showFeedback("");
    post("api/settings/clear-history", { scope: scope }).then(function (reply) {
      saving = false;
      if (reply.settings) populateForm(reply.settings);
      var count = reply.deleted || 0;
      showFeedback(count
        ? "Removed " + count + " " + (count === 1 ? "summary" : "summaries") + "."
        : "No summaries were removed.", "ok");
    }).catch(function (err) {
      saving = false;
      setDirty(dirty);
      showFeedback(err.message, "error");
    });
  }

  function clearBrowserData() {
    if (!window.confirm("Reset this browser's saved theme, chat intelligence preference, and unsent compose draft?")) {
      return;
    }
    try {
      localStorage.removeItem("wisdom-theme");
      localStorage.removeItem("wisdom-chat-level");
      sessionStorage.removeItem("wisdom-draft");
      sessionStorage.removeItem("wisdom-submissions");
    } catch (e) {}
    if (window.WisdomTheme) window.WisdomTheme.setTheme("system");
    showFeedback("Browser preferences were reset.", "ok");
  }

  function loadSettings() {
    request("api/settings").then(function (data) {
      populateForm(data);
    }).catch(function (err) {
      $("pill-model-dot").className = "status-dot warn";
      $("pill-model").textContent = err.status === 401 ? "Sign in required" : "Could not load settings";
      showFeedback(err.message, "error");
    });
  }

  // -- Event wiring --

  bindSecretInput("summarizer_api_key");
  bindSecretInput("jev_api_key");
  $("settings-form").addEventListener("submit", saveSettings);
  $("settings-form").addEventListener("input", function () {
    showFeedback("");
    setDirty(true);
  });
  $("settings-form").addEventListener("change", function () {
    updateTemplateHint();
    showFeedback("");
    setDirty(true);
  });

  Array.prototype.forEach.call($("detail-group").querySelectorAll("[data-detail]"), function (btn) {
    btn.addEventListener("click", function () {
      setDetailSelection(btn.dataset.detail);
      showFeedback("");
      setDirty(true);
    });
  });

  Array.prototype.forEach.call(document.querySelectorAll("[data-url-preset]"), function (btn) {
    btn.addEventListener("click", function () {
      $("summarizer_base_url").value = btn.dataset.urlPreset || "";
      showFeedback("");
      setDirty(true);
    });
  });

  $("discard-btn").addEventListener("click", function () {
    if (!state) return;
    showFeedback("");
    populateForm(state);
  });
  $("reset-defaults").addEventListener("click", resetAllDefaults);
  $("clear-llm-key").addEventListener("click", function () { clearSecret("summarizer_api_key", "LLM API key"); });
  $("clear-jev-key").addEventListener("click", function () { clearSecret("jev_api_key", "Jev API key"); });
  $("clear-unstarred").addEventListener("click", function () { clearHistory("unstarred"); });
  $("clear-all-history").addEventListener("click", function () { clearHistory("all"); });
  $("clear-browser").addEventListener("click", clearBrowserData);

  document.addEventListener("keydown", function (event) {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      if (dirty && !saving) saveSettings();
    }
  });

  window.addEventListener("wisdom-theme-change", syncThemeCards);
  window.addEventListener("storage", function (event) {
    if (event.key === "wisdom-theme") syncThemeCards();
  });
  window.addEventListener("beforeunload", function (event) {
    if (!dirty) return;
    event.preventDefault();
    event.returnValue = "";
  });

  // Highlight active section in left jump-nav.
  var navLinks = Array.prototype.slice.call(document.querySelectorAll(".section-nav a[data-nav]"));
  function setActiveNav(id) {
    navLinks.forEach(function (link) {
      link.classList.toggle("active", link.dataset.nav === id);
    });
  }
  if (navLinks.length) {
    setActiveNav((window.location.hash || "#appearance").slice(1) || "appearance");
    navLinks.forEach(function (link) {
      link.addEventListener("click", function () { setActiveNav(link.dataset.nav); });
    });
  }

  renderThemes();
  loadSettings();
})();
