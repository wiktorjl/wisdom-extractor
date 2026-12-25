"""The HTML pages and static assets, read once when the server starts.

A missing file stops the server at startup, before it reports itself healthy.
``__NAME__`` placeholders that depend on the running server are filled in by
``web_ui.Handler``; the ones that never change are filled in here.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
from pathlib import Path
import re

import chat
from extension_package import EXTENSION_ARCHIVE_NAME, EXTENSION_DIR
import summarize_article

_ROOT = Path(__file__).resolve().parent

# Applies the saved theme and reading/layout preferences before the first paint,
# so it has to be inline.
THEME_BOOT = (
    '(function(){try{var p=localStorage.getItem("wisdom-theme")||"system",v={system:1,paper:1,obs'
    'idian:1,midnight:1,forest:1,sandstone:1};if(!v[p])p="system";var t=p==="system"?(matchMedia('
    '"(prefers-color-scheme: dark)").matches?"obsidian":"paper"):p,d=document.documentElement;'
    'd.dataset.themePref=p;d.dataset.theme=t;var q={};try{q=JSON.parse(localStorage.getItem('
    '"wisdom-prefs")||"{}")||{};}catch(e){}var a={readingFont:{sans:1,serif:1},readingSize:{'
    'compact:1,standard:1,large:1},readingWidth:{focused:1,comfortable:1,wide:1},sidebarDensity:{'
    'comfortable:1,compact:1},chatLayout:{split:1,stacked:1},libraryView:{grid:1,list:1}},f={'
    'readingFont:"sans",readingSize:"standard",readingWidth:"comfortable",sidebarDensity:'
    '"comfortable",chatLayout:"split",libraryView:"grid"};for(var k in a){d.dataset[k]=typeof q[k]'
    '==="string"&&a[k][q[k]]?q[k]:f[k];}d.dataset.sidebarCollapsed=q.sidebarCollapsed===true?'
    '"true":"false";d.dataset.chatPrompts=q.chatPrompts===false?"false":"true";d.dataset.'
    'defaultTemplate=typeof q.defaultTemplate==="string"&&/^[a-z0-9_]{1,40}$/.test(q.defaultTemplate)'
    '?q.defaultTemplate:"auto";}catch(e){}})();'
)


def _template(name: str) -> str:
    text = (_ROOT / "templates" / f"{name}.html").read_text(encoding="utf-8")
    return (text
            .replace("__THEME_BOOT__", THEME_BOOT)
            .replace("__TEMPLATE_OPTIONS__", _template_options())
            .replace("__CHAT_LEVEL_LABELS__", html.escape(json.dumps(
                {key: level.label for key, level in chat.LEVELS.items()}), quote=True))
            .replace("__MAX_SOURCE_CHARS__", str(summarize_article.MAX_SOURCE_CHARS)))


def _template_options() -> str:
    """An <option> for every summary template a reader can pick."""
    return "".join(
        f'<option value="{html.escape(key)}" data-technique="{html.escape(strategy.technique)}" '
        f'data-label="{html.escape(strategy.label)}">'
        f'{"General summary" if key == "other" else html.escape(strategy.label)}</option>'
        for key, strategy in summarize_article.STRATEGIES.items())


BRAND_MARK_SVG = (
    '<svg viewBox="6 6 52 52" fill="none">'
    '<polygon points="21.6,53 25.8,45 32,34.6 32,44" fill="currentColor" fill-opacity="0.58"/>'
    '<polygon points="32,34.6 38.2,45 42.4,53 32,44" fill="currentColor" fill-opacity="0.76"/>'
    '<polygon points="10,20 18.2,24.2 25.8,45 21.6,53" fill="currentColor"/>'
    '<polygon points="54,20 45.8,24.2 38.2,45 42.4,53" fill="currentColor"/>'
    '<path d="M32 10.6Q33.4 19.2 40.8 20.8Q33.4 22.4 32 31Q30.6 22.4 23.2 20.8Q30.6 19.2 32 10.6Z" fill="currentColor"/>'
    '</svg>'
)


# Public files: path -> (content type, body).
STATIC_FILES: dict[str, tuple[str, bytes]] = {
    f"/{name}": (content_type, (_ROOT / "static" / name).read_bytes())
    for name, content_type in {
        "app.css": "text/css; charset=utf-8",
        "app.js": "application/javascript; charset=utf-8",
        "extension.js": "application/javascript; charset=utf-8",
        "favicon.svg": "image/svg+xml; charset=utf-8",
        "settings.js": "application/javascript; charset=utf-8",
        "theme.css": "text/css; charset=utf-8",
        "theme.js": "application/javascript; charset=utf-8",
    }.items()
}
STATIC_FILES["/apple-touch-icon.png"] = (
    "image/png", (EXTENSION_DIR / "icons" / "icon128.png").read_bytes())

INDEX_PAGE = _template("index")
SETTINGS_PAGE = _template("settings")
_EXTENSION_TEMPLATE = _template("extension")
_LOGIN_TEMPLATE = _template("login")


def _types_page() -> str:
    blurbs = {
        "news_report": "Reporting with a clear lede and supporting facts. Keeps attribution and the order of importance.",
        "opinion": "Columns and analysis with a thesis. Maps claims, evidence, and counterpoints without treating opinion as fact.",
        "research": "Papers and studies. Follows the question, methods, results, and discussion.",
        "interview": "Q&A and transcripts. Summarizes each speaker's positions and where they agree or disagree.",
        "how_to": "Tutorials and guides. Captures the goal, prerequisites, and ordered steps.",
        "review": "Product, book, or media reviews. Separates the subject, verdict, strengths, and weaknesses.",
        "press_release": "Announcements. Records the news, key details, and claims attributed to the issuer.",
        "other": "Anything that does not fit the categories above. Produces a clear key-points summary.",
    }
    cards = []
    for index, (key, strategy) in enumerate(summarize_article.STRATEGIES.items(), 1):
        fields = "".join(
            f"<li><strong>{html.escape(name.replace('_', ' '))}</strong> — {html.escape(desc)}</li>"
            for name, desc in strategy.fields.items()
        )
        sections = "".join(
            f'<span class="pill">{html.escape(section)}</span>'
            for section in strategy.sections
        )
        cards.append(f"""
        <article class="type-card">
          <div class="type-top"><span class="type-index">{index:02d}</span><span class="type-key">{html.escape(key)}</span></div>
          <h2>{html.escape(strategy.label)}</h2>
          <p class="blurb">{html.escape(blurbs.get(key, ''))}</p>
          <p class="technique">{html.escape(strategy.technique)}</p>
          <h3>Looks for</h3>
          <ul class="fields">{fields}</ul>
          <h3>Sections</h3>
          <div class="pills">{sections}</div>
        </article>""")
    return _template("types").replace("__CARDS__", "".join(cards))


TYPES_PAGE = _types_page()


SIDEBAR_SIGNOUT = """<form class="signout-form" method="post" action="logout">
        <button class="nav-link" type="submit">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4M16 17l5-5-5-5M21 12H9"/></svg>
          <span>Sign out</span>
        </button>
      </form>"""
NAV_SIGNOUT = """<form class="signout-form" method="post" action="logout"><button type="submit">Sign out</button></form>"""


def login_page(next_path: str = "", error: str = "", username: str = "") -> str:
    return (_LOGIN_TEMPLATE
            .replace("__NEXT__", html.escape(next_path, quote=True))
            .replace("__USERNAME__", html.escape(username[:200], quote=True))
            .replace("__ERROR__",
                     f'<p class="login-error" role="alert">{html.escape(error)}</p>' if error else ""))


def extension_page(origin: str) -> str:
    return (_EXTENSION_TEMPLATE
            .replace("__ARCHIVE_NAME__", EXTENSION_ARCHIVE_NAME)
            .replace("__SERVER_ORIGIN__", html.escape(origin)))


def _content_security_policy() -> str:
    """Allow only this server's own files and the inline theme script."""
    inline = set()
    for page in (INDEX_PAGE, TYPES_PAGE, SETTINGS_PAGE, _EXTENSION_TEMPLATE, _LOGIN_TEMPLATE):
        inline.update(re.findall(r"<script>(.*?)</script>", page, re.S))
    hashes = " ".join(sorted(
        "'sha256-" + base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode() + "'"
        for script in inline))
    return ("default-src 'none'; "
            f"script-src 'self' {hashes}; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self'; connect-src 'self'; form-action 'self'; "
            "base-uri 'self'; frame-ancestors 'none'")


CONTENT_SECURITY_POLICY = _content_security_policy()
