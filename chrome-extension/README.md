# Wisdom Extractor Chrome extension

A small, unpacked Manifest V3 extension. Clicking the toolbar icon reads the
active page, sends its text to the Wisdom Extractor server, and confirms the
send with an in-page toast and a `✓` toolbar badge. It does not navigate or
redirect the tab.

## Install

1. Download and unzip the extension. A folder named `wisdom-extractor-chrome`
   is created.
2. Open `chrome://extensions` in Chrome.
3. Turn on **Developer mode**.
4. Click **Load unpacked** and choose the `wisdom-extractor-chrome` folder.
5. Pin **Wisdom Extractor** to the toolbar if you like.

The source folder talks to the web UI at `http://127.0.0.1:8000` by default.
Start it with:

```bash
python3 web_ui.py
# then open http://127.0.0.1:8000/
```

To use the web UI from another machine, start the server with
`--host 0.0.0.0` and download the zip from the address that browser uses, for
example `http://<server-address>:8000/extension`. The copy served by the web UI
is preconfigured for that address. The source folder in this repository keeps
the local `127.0.0.1` default.

## Settings

To change the server address after installation, right-click the toolbar icon
and choose **Options**, or open `chrome://extensions`, click **Details** on
Wisdom Extractor, then **Extension options**. Enter just the origin, for
example `http://orca:8000`, and click **Save server address**. Chrome will ask
for permission to access that host; allow it so the extension can send pages
there.

If you prefer to edit the files, change `SERVER_ORIGIN` at the top of
`background.js` and update `host_permissions` in `manifest.json` to match, then
reload the extension on `chrome://extensions`.

## Use

Open an article and click the Wisdom Extractor icon. The extension reads the
page in place, sends the text to `/api/summarize`, and shows a confirmation
toast. The web UI's History sidebar shows the request as **Processing** while
it runs, then refreshes with the finished summary.

### YouTube videos

On a YouTube video (`youtube.com/watch`, `/shorts/` or `/live/`), clicking the
icon sends the video's transcript instead of the page text. The transcript is
read in your browser, with your own connection and YouTube session, and only
the caption text and the video's title, channel, date and length reach the
server. This is deliberate: YouTube blocks most datacenter IP addresses, so a
server on a VPS cannot fetch transcripts itself.

The extension prefers human-made captions in the spoken language, and uses the
automatic captions otherwise. It does not translate. YouTube often refuses the
plain caption request without a proof-of-origin token, so the extension then:

1. loads the data behind **Show transcript** (YouTube's `get_panel` request
   for the modern transcript view), which needs no token;
2. briefly switches the player's captions on to reuse the player's own token,
   then restores your caption setting;
3. opens the **Show transcript** panel and reads its rows.

A video without captions is reported as an error; the page text is not sent in
its place. If every step fails, the error lists what each one got back.

The extension only asks for `activeTab` access to pages, so it can read a page
only after you click its icon. It does not read pages in the background and does
not collect anything beyond the page text or transcript you explicitly send.

## Files

- `manifest.json` — extension metadata and permissions.
- `background.js` — click handling, page and YouTube transcript extraction,
  upload, badge, and toast.
- `options.html`, `options.js` — extension options page for changing the server address.
- `icons/` — toolbar and extension icons.

There is no build step. For development, load this folder unpacked directly.
The web UI serves a zip of this folder at `/extension/download` and documents
installation at `/extension`.
