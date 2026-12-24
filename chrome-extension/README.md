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

To use the web UI from another machine, download the zip from the address that
browser uses, for example `https://<server-address>/extension`. The copy served
by the web UI is preconfigured for that address. Use an HTTPS address: over
plain HTTP, others on the network can read your password and the pages you send.
The source folder in this repository keeps the local `127.0.0.1` default.

## Settings

To change the server address after installation, right-click the toolbar icon
and choose **Options**, or open `chrome://extensions`, click **Details** on
Wisdom Extractor, then **Extension options**. Enter the address you use for the
web app, for example `http://orca:8000` or `https://orca.example.ts.net/wisdom`,
and click **Save**. Chrome will ask for permission to access that host; allow it
so the extension can send pages there. The extension sends nothing to a server
that Chrome has not allowed.

When the server requires sign-in, enter your username and password on the same
page. The extension keeps a sign-in token, not the password. **Sign out** ends
that token on the server and forgets it.

If you prefer to edit the files, change `SERVER_ORIGIN` at the top of
`background.js` and update `host_permissions` in `manifest.json` to match, then
reload the extension on `chrome://extensions`.

## Use

Open an article and click the Wisdom Extractor icon. The extension reads the
page in place, sends the text to `/api/summarize`, and shows a confirmation
toast. The web UI's History sidebar shows the request as **Processing** while
it runs, then refreshes with the finished summary.

If the server needs you to sign in, or Chrome has not allowed access to it, the
extension opens its Options page and says what to do. Chrome does not let
extensions read some pages, such as `chrome://` pages and the Chrome Web Store.
There the icon shows `!`; point at it to read the reason.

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
- `options.html`, `options.js` — extension options page for the server address and sign-in.
- `icons/` — toolbar and extension icons.

There is no build step. For development, load this folder unpacked directly.
The web UI serves a zip of this folder at `/extension/download` and documents
installation at `/extension`.
