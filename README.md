# wisdom-extractor

Summarize articles, web pages, and YouTube transcripts with an LLM. A
classifier identifies the kind of document, then a summarizer reads the
whole source and writes a structured summary with the
technique that suits it. Each summary opens with a one-sentence punch line
before the genre-specific sections. The summary streams into the page as it is written.

## Set up

Requires Python 3.10 or newer and uses only the standard library. It calls any
OpenAI-compatible chat completions API and needs a key:

```bash
cp .env.example .env        # then put your key in .env
# or export OPENROUTER_API_KEY=...        # OPENAI_API_KEY also works
# optional: SUMMARIZER_MODEL (default openai/gpt-4.1-mini), or
# SUMMARIZER_API_KEY with SUMMARIZER_BASE_URL for another provider
```

`.env` is loaded from the current directory, then from the script directory.
Shell exports take precedence over the file. It is gitignored, so keys stay
local.

## Web UI

Start the local server (it binds to `127.0.0.1` by default):

```bash
python3 web_ui.py            # then open http://127.0.0.1:8000/
python3 web_ui.py --port 9000
# expose on your network: a username and password are required
WISDOM_USERNAME=me WISDOM_PASSWORD='long passphrase' python3 web_ui.py --host 0.0.0.0
python3 web_ui.py --base-path /wisdom/   # serve under a path, e.g. behind a proxy
```

With `WISDOM_USERNAME` and `WISDOM_PASSWORD` set (in the shell or `.env`),
every page and API call requires signing in; the server refuses a non-localhost
`--host` without them unless you pass `--no-auth`. `WISDOM_BASE_PATH` (or
`--base-path`) serves the app under a prefix such as `/wisdom/`, whether or not
the proxy strips it. The server speaks plain HTTP, so on a network anyone in
between can read the password; put it behind HTTPS, for example with Tailscale
Serve. With sign-in off, the server answers only requests addressed to
`localhost` or, with another `--host`, to an IP address or a name without a dot.
List any other name you use in `WISDOM_ALLOWED_HOSTS`, separated by commas. To
run it as a container that updates itself and is
exposed with Tailscale Serve, see [docs/deployment.md](docs/deployment.md).

Paste an article and press **Summarize**. The classifier first identifies the
article type and picks the matching technique, then the summary appears section
by section as the model writes it. The progress bar estimates the run from the
average of your previous summaries, and the result shows the run time and the
estimated API cost.

Finished summaries appear in the history sidebar and are stored in
`~/.local/share/wisdom-extractor/history.json` (or under `XDG_DATA_HOME`).
History holds 100 summaries. Past that, the oldest one without a star is
removed for each new one, so star what you want to keep. If the file is ever
damaged, the server keeps it as `history.json.corrupt-<time>` and starts a new
one.

Use **More detail** or **Less detail** on a summary to generate a new version
from the same source. History keeps each version and the source text used to
generate it. To adjust an older summary created without saved source text,
summarize the original source again.

Up to 8 summaries run at once; set `WISDOM_MAX_JOBS` to change that. If the
server stops while one is running, it appears in history as failed, with
**Retry**.

### Settings

Open **Settings** in the sidebar, or visit `/settings`, to control your
appearance, LLM provider and model, summarization defaults (default template
and detail level), chat intelligence defaults and per-level models, Jev
automatic tagging, history retention and concurrency/timeout limits, and
history backup or cleanup.

Server settings are stored in `settings.json` beside `history.json` (with
`0600` permissions on POSIX) and take effect immediately without restarting.
Saved settings override environment variables; clearing a field or clicking
**Reset to defaults** falls back to the environment and built-in defaults. API
keys saved in Settings are never sent back to the browser. Startup settings
such as sign-in credentials, host/port, and `WISDOM_BASE_PATH` remain
environment/CLI-only.

### Templates

A template is the technique and set of sections a summary is written with, such
as the argument map for opinion columns. **Auto-detect** lets the classifier
pick one. To choose it yourself, use the **Template** menu beside **Summarize**.

To change the template of a finished summary, pick another one under its title
and press **Regenerate**. That writes a new version from the saved source, with
the same detail level and tags, and keeps the old one. **More detail** and
**Less detail** keep the template you chose. A failed summary can be retried
with a different template.

The model is told that you chose the template, and to leave out sections the
source does not support.

Open **Summary types** in the sidebar, or visit `/types`, to see every
content type and the approach it uses.

```bash
# choose a template (a key shown on /types, or "auto")
curl -X POST 'http://127.0.0.1:8000/api/summarize' \
     -H 'Content-Type: application/json' -d '{"text": "…", "template": "opinion"}'
# write a new version of a saved summary with another template
curl -X POST 'http://127.0.0.1:8000/api/history/<id>/redo' \
     -H 'Content-Type: application/json' -d '{"template": "news_report"}'
```

### Tags

Type a tag in the box under a summary's title and press Enter, or separate
several tags with commas. Tags you already use are suggested as you type.
Tags ignore case, and spaces become hyphens, so `Machine Learning` is stored as
`machine-learning`. A summary can have up to 20 tags of up to 40 characters.
**More detail**, **Less detail** and **Retry** keep your edits.

The sidebar lists your tags with how many summaries use each. Click a tag there,
or on a summary, to list the summaries that have it. In the history filter, a
word starting with `#` matches a tag exactly. Other words match titles, types,
addresses and tag names. For example, `#climate #policy ocean` lists summaries
tagged both `climate` and `policy` that mention "ocean".

The API supports replacing tags and filtering history by tag.

```bash
# replace a summary's tags
curl -X POST 'http://127.0.0.1:8000/api/history/<id>/tags' \
     -H 'Content-Type: application/json' -d '{"tags": ["climate", "policy"]}'
# list summaries that have every tag given
curl 'http://127.0.0.1:8000/api/history?tag=climate&tag=policy'
```

`POST /api/summarize` also accepts a `tags` list for the new summary.

#### Automatic tags with Jev

Set `JEV_API_KEY` in the server's `.env` to your
[TypeSafe API key](https://docs.typesafe.ai/introduction/quickstart) and restart
the server. The server also accepts `TYPESAFE_API_KEY`. Keep your summarizer
key in place. If you have no tags yet, add a few to saved summaries to give
Jev a list to choose from.

Each new web or Chrome extension summary gets one default tag from history.
With two or more tags, the server sends the finished title, summary sections
and tag names to [Jev](https://docs.typesafe.ai/primitives/choice). The original
source stays out of this request. The displayed cost estimate covers
summarization only. With just one tag, the server applies it locally. If Jev
fails or takes longer than three seconds, the summary still saves without a tag.

To change the tag, click **×** beside it and pick or type a replacement.
Supplying `tags` to `POST /api/summarize` overrides the default, including
`"tags": []` to leave a summary untagged. Existing summaries stay as they are.

### Chat

Ask questions in the **Chat about this summary** box under any finished summary.
Answers draw on the summary and the full source text saved with it, and appear
as they are written. Press Enter to send and Shift+Enter for a new line. The
model is told to say when the document does not answer a question. Unlike quotes
in summaries, quotes in answers are not checked against the source.

Each summary keeps its own conversation in `history.json`, up to the latest 200
messages. A new question is sent with the previous 20. **Clear chat** deletes
the conversation and stops an answer in progress. **More detail** and **Less
detail** create a new summary, which starts with an empty chat. Summaries saved
without source text are discussed from the summary alone.

Pick how hard the model works with **Intelligence** below the question box:

| Level | Thinking effort | Use it for |
| --- | --- | --- |
| Fast (default) | `none` | Lookups and quick questions |
| Balanced | `low` | Most follow-ups |
| Smart | `high` | Weighing arguments; slower and costs more |

A new chat starts at the level you picked last in that browser. An existing chat
reopens at the level it last used. Each answer shows its level.

All levels use the summarizer's model unless you set `CHAT_MODEL_FAST`,
`CHAT_MODEL_BALANCED` or `CHAT_MODEL_SMART`. Thinking effort is sent only on
OpenRouter and has no effect on models that cannot think, such as
`openai/gpt-4.1-mini`; give levels different models there. Levels that would
send identical requests are hidden, and the picker disappears if only one is left.

Chat uses the summarizer's key and time limits. Every question sends the
whole source again, so asking about a long source costs about as much input as
summarizing it. Each answer shows its cost when the provider reports one.

```bash
# ask a question, then poll until "pending" is null (or its status is "error")
curl -X POST 'http://127.0.0.1:8000/api/history/<id>/chat' \
     -H 'Content-Type: application/json' -d '{"message": "What is the main evidence?", "level": "smart"}'
curl 'http://127.0.0.1:8000/api/history/<id>/chat'
# clear the conversation
curl -X DELETE 'http://127.0.0.1:8000/api/history/<id>/chat'
```

## Chrome extension

A small Manifest V3 Chrome extension lives in `chrome-extension/`. With the web
server running, visit `/extension` (or click **Chrome extension** in the
sidebar) to download the zip. Unzip it, open `chrome://extensions`, enable
Developer mode, and choose **Load unpacked** for the
`wisdom-extractor-chrome` folder.

Clicking the toolbar icon on a page sends its text to the web UI's
`/api/summarize` endpoint, shows a confirmation toast, and leaves the page
where it is. The History sidebar shows the request as **Processing** as soon as
the server accepts it, then refreshes automatically when the summary finishes.
The extension uses `activeTab` page access only and reads the page only when
clicked. When the server requires sign-in, enter the username and password in
the extension's Options page; it stores only a sign-in token. The server address
may include the app's path, for example `https://host.example.ts.net/wisdom`.

### YouTube videos

Click the icon on a YouTube video to summarize its transcript. The server never
contacts YouTube: YouTube blocks most datacenter IP ranges and now requires a
proof-of-origin token for captions, so a server on a VPS cannot fetch
transcripts reliably. Instead the extension reads the captions in your browser
session and posts the timed cues to `/api/summarize` as a `youtube` object:

```json
{"youtube": {"video_id": "dQw4w9WgXcQ", "title": "…", "channel": "…",
             "published": "2026-03-01", "duration_seconds": 212,
             "language": "en", "caption_kind": "asr",
             "cues": [{"start_ms": 0, "duration_ms": 2000, "text": "…"}]},
 "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}
```

`youtube_transcript.py` drops sound-only cues such as `[Music]`, then joins the
cues into lines that break at speaker changes (`>>`), long pauses, and sentence
ends, with a length cap for automatic captions that have no punctuation. The
classifier is told the text is a video transcript (and whether the captions were
automatic), and the History sidebar labels the entry **YouTube**. Videos without
captions are reported as errors; there is no speech-to-text fallback.

A YouTube Data API key does not help here: the API's `captions.download`
requires OAuth as the video's owner, so it cannot fetch other channels'
transcripts.

The zip served by the web UI is configured for the address you used to
download it, so a browser on another machine sends pages back to the same
server. For example, start the server with `--host 0.0.0.0`, open
`http://<server-address>:8000/extension` from the browser, and download it
there. The source folder in `chrome-extension/` defaults to
`http://127.0.0.1:8000`.

To change the server address after installation, open
`chrome://extensions`, click **Details** on Wisdom Extractor, then
**Extension options**. Enter the address you use, for example
`http://orca:8000`, and save. Chrome will ask for permission to access that
host. Alternatively, download the zip again from the new address, or update
`SERVER_ORIGIN` in `background.js` and the matching `host_permissions` in
`manifest.json`.


## How a summary is made

`summarize_article.py` runs two agents:

1. A **classifier** identifies the kind of document, its publication, author,
   and date clues, and lists publisher noise such as navigation, captions, and
   related-story links.
2. A **summarizer** reads the whole source with the classifier's report and
   writes the summary using a technique that suits that kind of document: an
   argument map for opinion columns, a 5W1H inverted pyramid for news, IMRaD for
   research, speaker positions for interviews, steps for how-tos, and so on.
   It writes Markdown, which is streamed and split into the summary's sections.

Quotes are checked mechanically: each must be an exact substring of the source.
A quote that is not found keeps its wording but loses its quotation marks, so
the summary never presents it as verbatim; the result lists it under
`checks.unquoted`. The target length scales with the source (about one word in
eight, between 60 and 400 words) and with the chosen detail level.

The same pipeline runs from the command line:

```bash
python3 summarize_article.py article.txt
python3 summarize_article.py article.txt --detail brief -o summary.md --json summary.json
python3 summarize_article.py article.txt --template opinion
cat article.txt | python3 summarize_article.py -
```

Sources up to 250,000 characters are sent in full; the classifier reads the
first 60,000.

### Model thinking

Many current models "think" before answering, which can multiply the time and
output tokens of a run without improving a summary much. On OpenRouter the
summarizer turns thinking off by sending `reasoning: {"effort": "none"}`. Set
`SUMMARIZER_REASONING` to `low`, `medium`, or another effort to turn it back on,
or to `default` to send nothing and use the model's own default. If a model
rejects the setting, the request is retried with `minimal`, then `low`, then
without a setting, and the accepted value is remembered for that model while
the server runs. Other providers
receive no reasoning setting.

### Time limits

The web server bounds long runs with `SUMMARIZER_DEADLINE` (pipeline budget,
default 420s, or a minute less than a longer job cap) and
`SUMMARIZER_JOB_TIMEOUT` (hard job cap, default 480s). At either limit the model
call is stopped, so it does not keep costing money. If a
provider call stalls, `SUMMARIZER_TIMEOUT` (default 60s, the longest wait for
the next piece of a reply) and `SUMMARIZER_RETRIES` (default 1) apply per call.
The result records token usage and the provider-reported cost when the API
returns it.

## Compare models

`compare_models.py` summarizes the same sources with several models and reports
the time until the first words appear, the total time, the cost, how often the
length hit its target, and quotes that were not found in the source. It reads
the sources saved in your history and any text files you add, and it writes
`report.md`, `summaries.md` (every model's summary side by side, plus the one
the old pipeline saved) and `results.json` to `comparison/<timestamp>/`, which
is gitignored.

```bash
python3 compare_models.py --add examples/*.txt
python3 compare_models.py --models deepseek/deepseek-v4.1-flash-1017 anthropic/claude-haiku-5.5 \
    --add my-articles/*.txt --judge openai/gpt-6.1-terra
```

It makes real, billed API calls and asks before starting (`--yes` skips the
question). `--judge MODEL` also has a separate model list factual errors in each
summary (omissions do not count); a judge that is also being compared may favor
its own summaries. History keeps source text only for summaries made since the
More/Less detail feature, so older entries are skipped.

## Code layout

| File | What it holds |
|---|---|
| `web_ui.py` | The HTTP server: routes, request checks, start-up |
| `jobs.py` | Summaries running in the background |
| `chat.py` | Questions about a saved summary |
| `history.py` | The history file |
| `settings.py` | Persisted user settings (`settings.json`) |
| `summarize_article.py` | Templates, prompts, the model client and quote checks |
| `youtube_transcript.py`, `jev.py` | Transcripts from the extension; automatic tags |
| `auth.py`, `server_urls.py` | Sign-in; addresses and the path prefix |
| `pages.py`, `templates/`, `static/` | Pages, styles and scripts |
| `extension_package.py`, `chrome-extension/` | The Chrome extension and its download |

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Tests use the standard library and fake LLM clients; they make no network
calls.
