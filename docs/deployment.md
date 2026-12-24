# Deployment

[← README](../README.md)

Wisdom Extractor runs as a rootless Podman container managed by systemd
([Quadlet](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)).
It listens on `127.0.0.1:4000` only, requires a username and password, and is
exposed to your tailnet with Tailscale Serve on its own HTTPS port.
`podman auto-update` pulls each new image that CI publishes and restarts the
service. [Deploy on a VPS](#deploy-on-a-vps) walks through a new server step by
step; the sections after it are reference.

## Image

[`.github/workflows/tests.yml`](../.github/workflows/tests.yml) runs the tests
on every push to a branch and every pull request. It also builds the
[`Containerfile`](../Containerfile) for `linux/amd64` and checks that the app
loads inside the image. When both pass on a push, it builds the image with
Podman for `linux/amd64` and `linux/arm64` and pushes it to
`ghcr.io/wiktorjl/wisdom-extractor` with these tags:

| Tag | Updated by |
| --- | --- |
| `latest` | pushes to the default branch (`master`) |
| `<branch>` | pushes to that branch (`/` becomes `-`; a branch named `latest` or `sha-…` gets the prefix `branch-`) |
| `sha-<7 chars>` | the last commit of every push; use it to pin or roll back |

Pushing a Git tag publishes nothing. Dependabot
([`.github/dependabot.yml`](../.github/dependabot.yml)) opens weekly pull
requests for the pinned GitHub Actions and the Python base image.

The container serves on port 4000, runs as UID 1000, and keeps its history and
session key in `/data`.

The web app sidebar shows the running version and its deployment time in UTC.
The version combines the Git commit count and short hash. Each new commit
advances the count, and rebuilding the same commit keeps its version.
The server records the first start of the current version beside the history
file. Restarts retain that time. An upgrade or rollback records a new time.
For a local image build, use the versioned build command in the `Containerfile`.

## Deploy on a VPS

These steps take a fresh Linux VPS to a running, auto-updating, signed-in app at
`https://<machine>.<tailnet>.ts.net:8443/`. On a host that already runs
another app this way (such as turbo-maps), skip what is already done; each step
says how to check.

Run everything as the **non-root user that will own the service**, in an SSH
session logged in directly as that user. `systemctl --user` does not work after
`sudo su` or `su -`; see [Troubleshooting](#troubleshooting). Commands that need
root use `sudo`.

### 1. Install Podman and Tailscale

```bash
podman --version     # 5.0 or newer is best; 4.4 or newer works
tailscale version
```

If either is missing, install it. On Debian or Ubuntu:

```bash
sudo apt update && sudo apt install -y podman uidmap
curl -fsSL https://tailscale.com/install.sh | sh
```

Fedora, Debian 13 and Ubuntu 25.04 or newer ship Podman 5. Ubuntu 24.04 ships
4.9: the app runs and updates on it, but cannot roll back a broken update on its
own (see [Automatic updates](#automatic-updates)).

### 2. Prepare the user for rootless containers

```bash
grep "^$USER:" /etc/subuid /etc/subgid    # expect one line from each file
sudo loginctl enable-linger "$USER"       # start your services at boot, without a login
loginctl show-user "$USER" --property=Linger   # Linger=yes
```

If `grep` prints nothing, give the user subordinate IDs, then log out and back
in:

```bash
sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 "$USER"
podman system migrate
```

### 3. Connect the VPS to your tailnet

```bash
sudo tailscale up            # open the printed link and approve the machine
tailscale status             # this machine is listed with a 100.x address
```

In the [Tailscale admin console](https://login.tailscale.com/admin/dns), under
**DNS**, turn on **MagicDNS** and **HTTPS Certificates** (once per tailnet).
No inbound firewall ports are needed: the app is reached only through Tailscale.

### 4. Log in to GHCR

Create a GitHub classic token with only `read:packages`, then log in to `ghcr.io`
in `~/.config/containers/auth.json`. Full instructions, including how this sits
next to an existing GitLab registry login, are in
[Log in to GHCR](#log-in-to-ghcr). Check it before continuing:

```bash
podman pull --authfile ~/.config/containers/auth.json ghcr.io/wiktorjl/wisdom-extractor:latest
```

### 5. Write the settings file

It holds your LLM API key and the sign-in credentials:

```bash
mkdir -p ~/.config/wisdom-extractor
install -m 600 /dev/null ~/.config/wisdom-extractor/wisdom.env
openssl rand -base64 24      # a strong password, if you want one
${EDITOR:-nano} ~/.config/wisdom-extractor/wisdom.env
```

```ini
OPENROUTER_API_KEY=sk-or-...
# SUMMARIZER_MODEL=openai/gpt-4.1-mini
# JEV_API_KEY=...
WISDOM_USERNAME=me
WISDOM_PASSWORD=a long passphrase
```

Podman reads this file literally: do not put quotes around values (they would
become part of the password) and do not use `export`. Any setting from
[`.env.example`](../.env.example) can go here. The service refuses to start
without both `WISDOM_USERNAME` and `WISDOM_PASSWORD`.

### 6. Install and start the service

Put the Quadlet unit in place. It is the only file needed from this repository:

```bash
mkdir -p ~/.config/containers/systemd
curl -fsSLo ~/.config/containers/systemd/wisdom-extractor.container \
  https://raw.githubusercontent.com/wiktorjl/wisdom-extractor/master/deploy/wisdom-extractor.container
```

If the repository is private, `curl` fails with a 404. Copy the file from a
checkout instead, from your own machine:
`scp deploy/wisdom-extractor.container <user>@<vps>:.config/containers/systemd/`.

The unit serves the app at `/`, for an HTTPS port of its own. To put it under a
path on a port that another app uses, edit its `WISDOM_BASE_PATH` line now (see
[Share a port with another app](#share-a-port-with-another-app)). The unit
limits the container to 512 MB of memory and 256 processes and threads. Then
start it:

```bash
systemctl --user daemon-reload
systemctl --user cat wisdom-extractor.service >/dev/null && echo "unit generated"
systemctl --user start wisdom-extractor.service    # the first start pulls the image
systemctl --user is-active wisdom-extractor         # active
curl -s http://127.0.0.1:4000/healthz               # {"status": "ok"}
```

Quadlet generates `wisdom-extractor.service` from the `.container` file and
starts it at boot through its `[Install]` section. Do not run
`systemctl --user enable` on it (that fails for generated units, and is not
needed).

### 7. Publish it with Tailscale Serve

```bash
sudo tailscale serve --bg --https=8443 http://127.0.0.1:4000
tailscale serve status
```

The route survives reboots and leaves other ports and routes alone. Details are
in [Tailscale Serve](#tailscale-serve).

### 8. Turn on automatic updates

```bash
systemctl --user enable --now podman-auto-update.timer
systemctl --user list-timers podman-auto-update.timer   # next run
podman auto-update --dry-run                             # lists wisdom-extractor
```

The timer runs daily. For a 10-minute check, see
[Automatic updates](#automatic-updates). If the timer is already enabled for
another app, it now updates this one too.

### 9. Sign in and set up the extension

1. On a device in your tailnet, open `https://<machine>.<tailnet>.ts.net:8443/`
   (the name is in `tailscale serve status`) and sign in.
2. Open **Chrome extension** in the sidebar, download the zip, unzip it, and
   load it from `chrome://extensions` with Developer mode on and **Load
   unpacked**. Remove any older copy first.
3. Open the extension's **Options**, enter your username and password, and click
   **Save**. It should report that it connected.
4. Click the extension's icon on an article. The summary appears in the web
   app's history.

### 10. Check that it survives a reboot (optional)

```bash
sudo reboot
# after reconnecting:
systemctl --user is-active wisdom-extractor
curl -s http://127.0.0.1:4000/healthz
tailscale serve status
```

## Log in to GHCR

CI publishes the image to `ghcr.io/wiktorjl/wisdom-extractor`, and GitHub makes
new packages private. Each host therefore needs a GitHub login to pull it, in
addition to any GitLab registry login it already has for other apps. Both logins
live side by side in the same auth file. Logging in to GHCR adds an entry and
leaves the `registry.gitlab.com` login alone.

**Create a read-only token.** On GitHub, open **Settings → Developer settings →
Personal access tokens → Tokens (classic) → Generate new token (classic)**
([direct link](https://github.com/settings/tokens/new?scopes=read:packages&description=wisdom-extractor%20pull)).
Select only the `read:packages` scope, choose an expiry, and copy the token.
Use a classic token: GHCR does not accept fine-grained tokens. Use this token
only on hosts; CI pushes with its own built-in `GITHUB_TOKEN`.

**Log in on the host.** Use the same auth file the GitLab login uses. The
Quadlet unit reads `~/.config/containers/auth.json`, which survives reboots,
unlike Podman's default file under `/run`. These commands keep the token out of
your shell history:

```bash
podman login --authfile ~/.config/containers/auth.json --get-login registry.gitlab.com  # existing login, for reference
read -rsp 'GHCR token: ' GHCR_TOKEN; echo
printf '%s' "$GHCR_TOKEN" | podman login --authfile ~/.config/containers/auth.json \
  --username wiktorjl --password-stdin ghcr.io
unset GHCR_TOKEN
podman login --authfile ~/.config/containers/auth.json --get-login ghcr.io              # prints wiktorjl
```

**Check that it pulls:**

```bash
podman pull --authfile ~/.config/containers/auth.json ghcr.io/wiktorjl/wisdom-extractor:latest
```

- `manifest unknown` or `not found`: CI has not published `latest` yet. Check
  that the **Tests** workflow's `publish-image` job succeeded on `master` in the
  repository's **Actions** tab.
- `denied` or `unauthorized`: the token lacks `read:packages`, has expired, or
  belongs to an account without access to the package.

The unit passes this file to both startup pulls (`REGISTRY_AUTH_FILE`) and
`podman auto-update` (the `io.containers.autoupdate.authfile` label), so
nothing else needs configuring. When the token expires, automatic updates stop
with an `unauthorized` error in
`journalctl --user -u podman-auto-update.service`, while the running version
keeps serving. Run the login again with a new token to resume updates.

If you would rather not manage tokens, make the package public instead: open
the package from your GitHub profile's **Packages** tab, then **Package settings
→ Change visibility → Public**. Hosts then pull without logging in.

For rootful Podman, run the same commands with `sudo` and
`--authfile /root/.config/containers/auth.json`.

## Tailscale Serve

Tailscale Serve gives the app an HTTPS address on your tailnet and proxies it
to `127.0.0.1:4000`. Nothing is exposed on the host's public interfaces.

**Prerequisites (once per tailnet).** In the Tailscale admin console under
**DNS**, enable **MagicDNS** and **HTTPS Certificates**. Serve uses them for the
`<machine>.<tailnet>.ts.net` name and its certificate. If they are off, the
first `tailscale serve` command prints a link to enable them.

**Prerequisites (once per host).** Tailscale must be up (`tailscale status`).
`tailscale serve` changes need root. To run them without `sudo`, make your user
the operator:

```bash
sudo tailscale set --operator="$USER"
```

**Add the route.** Give the app an HTTPS port of its own:

```bash
sudo tailscale serve --bg --https=8443 http://127.0.0.1:4000
tailscale serve status
```

- `--bg` saves the route in Tailscale's configuration, so it survives reboots
  and Tailscale restarts. Run the command once; don't put it in a startup script.
- Any free port works. Other apps keep theirs, so a host that already serves
  turbo-maps on 443 keeps it. `tailscale serve status` should list both, similar
  to:

  ```text
  https://box.tail1234.ts.net (tailnet only)
  |-- /turbo proxy http://127.0.0.1:3000

  https://box.tail1234.ts.net:8443 (tailnet only)
  |-- / proxy http://127.0.0.1:4000
  ```

- The target is the container's published port. Keep the unit's
  `PublishPort=127.0.0.1:4000:4000` on localhost, so Tailscale Serve is the only
  way in.

Open `https://<machine>.<tailnet>.ts.net:8443/` from any device on the
tailnet and sign in. Check from the host itself with:

```bash
curl -sI https://$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))'):8443/ | grep -iE '^(HTTP|location)'
# expect a 303 redirect to /login
```

**Why a separate port.** Browsers isolate sites by origin: scheme, hostname and
port. Apps on the same hostname and port share one origin, whatever their
paths, so a script on any page of one app can read the other's pages and act
with your sign-in. A port of its own prevents that. It does not separate
cookies, which browsers send to every port of a hostname, so the other app's
server can still receive this app's session cookie. Only run apps you trust on
the same host.

**Remove the route.**

```bash
sudo tailscale serve --https=8443 off   # remove only this port
sudo tailscale serve reset              # remove every route on this host
```

### Share a port with another app

A path such as `/wisdom` on port 443 gives a shorter address and leaves no extra
port to remember. The trade-off is the shared origin described above: a flaw in
the other app, or a script it loads, also exposes your summaries. Choose this
only when you trust every app on that hostname and port.

The path is set in two places that must match:

1. In the unit, set `Environment=WISDOM_BASE_PATH=/wisdom/`, then run
   `systemctl --user daemon-reload && systemctl --user restart wisdom-extractor`.
2. Add the route with the same path:

   ```bash
   sudo tailscale serve --bg --https=443 --set-path=/wisdom http://127.0.0.1:4000
   ```

The app is then at `https://<machine>.<tailnet>.ts.net/wisdom/`, and other
routes on the port stay as they are. Remove it with
`sudo tailscale serve --https=443 --set-path=/wisdom off`.

Prefixes are made of letters, digits, `-` and `_`. They cannot start with one of
the app's own routes (`api`, `healthz`, `login`, `logout`, `types`,
`extension`, `settings`). The app works whether or not the proxy strips the prefix, and
`/healthz` also answers at the root.

**Move from a path to a port of its own.** Add the new route, set
`WISDOM_BASE_PATH=/` in the unit, reload and restart as above, then remove the
old route. Sign in again at the new address, and enter that address in the
extension's Options (or download the extension again from the new address).

### Proxy headers and the extension

**Forwarded headers.** The unit sets `WISDOM_TRUST_PROXY=1` because only
Tailscale Serve can reach the port. The app then uses the proxy's
`X-Forwarded-For` for sign-in rate limits, `X-Forwarded-Proto` to mark the
session cookie `Secure`, and `X-Forwarded-Host` to accept same-origin requests.
Do not set it when clients can reach the port directly.

**Chrome extension.** Download the extension from the app's own
**Chrome extension** page at the `ts.net` address. The zip is then set to send
pages to that address, and Chrome must be on a device in the tailnet.

Use `tailscale funnel` instead of `serve` only if you want the app on the
public internet; sign-in still applies. Funnel only offers ports 443, 8443 and
10000.

## Sign-in

- The app speaks plain HTTP. Reaching it over a network without HTTPS exposes
  your password, session and summaries to anyone who can watch the traffic. Use
  Tailscale Serve or another HTTPS proxy for every address except localhost.
- The browser gets an `HttpOnly`, `SameSite=Lax` session cookie scoped to the
  prefix that lasts 30 days. **Sign out** is in the sidebar and page headers.
- Ten failed sign-ins from one address lock that address out for 15 minutes.
- Sessions are signed with a key kept in the data volume (`/data/session.key`),
  so they survive restarts and updates. Set `WISDOM_SESSION_SECRET` to manage
  the key yourself.
- Changing the username or password signs out every browser and extension.
  Deleting `session.key` (or changing `WISDOM_SESSION_SECRET`) does the same.

## Chrome extension

Open **Chrome extension** in the web app's sidebar to download a zip that is
already set to the address you opened, including its port and path. After
loading it, open the extension's **Options** page and enter your username and
password, then save. The extension exchanges them for a sign-in token (valid
for 30 days) and stores only the token. When it expires, clicking the toolbar
icon opens the Options page and asks you to sign in again. **Sign out** there
also ends the token on the server.

## Automatic updates

`AutoUpdate=registry` makes `podman auto-update` compare the running image with
`ghcr.io/wiktorjl/wisdom-extractor:latest`. When a newer image exists, it pulls
the image and restarts the service. Podman ships the poller as
`podman-auto-update.timer`, which starts `podman-auto-update.service`; that
service runs `podman auto-update` and then `podman image prune -f`. The timer
is shared by every auto-updated container for your user and is disabled by
default. Enable it once per host; it runs daily:

```bash
systemctl --user enable --now podman-auto-update.timer
```

To check every 10 minutes instead:

```bash
mkdir -p ~/.config/systemd/user/podman-auto-update.timer.d
printf '[Timer]\nOnCalendar=\nOnCalendar=*:0/10\nRandomizedDelaySec=0\n' \
  > ~/.config/systemd/user/podman-auto-update.timer.d/override.conf
systemctl --user daemon-reload
systemctl --user restart podman-auto-update.timer
```

- `podman auto-update --dry-run` shows whether an update is pending.
- `podman auto-update` applies one now.
- `journalctl --user -u podman-auto-update.service` lists past runs.
- `systemctl --user list-timers podman-auto-update.timer` shows the next check.

With Podman 5.0 or newer, `Notify=healthy` holds each start until `/healthz`
passes. An image that never becomes healthy fails its restart, and
`podman auto-update` rolls back to the previous image. Podman 4.x ignores
`Notify=healthy`, so it still updates and health-checks the container but cannot
roll back on its own. To run a specific build, set
`Image=ghcr.io/wiktorjl/wisdom-extractor:sha-<7 chars>` and remove the
`AutoUpdate=registry` line.

## Operations

| Task | Command |
| --- | --- |
| Status and recent log lines | `systemctl --user status wisdom-extractor` |
| Follow the logs | `journalctl --user -u wisdom-extractor -f` |
| Run the health check now | `podman healthcheck run wisdom-extractor && echo healthy` |
| Restart | `systemctl --user restart wisdom-extractor` |
| Update now instead of waiting for the timer | `podman auto-update` |
| See which image is running | `podman inspect wisdom-extractor --format '{{.ImageName}} {{.Image}}'` |

- **Changed the settings file** (API key, password): run
  `systemctl --user restart wisdom-extractor`. A new username or password signs
  everyone out; sign in again in the browser and in the extension's Options.
- **Changed the unit file** (for example a new version from this repository):
  copy it into `~/.config/containers/systemd/` again, then run
  `systemctl --user daemon-reload && systemctl --user restart wisdom-extractor`.
  Check `WISDOM_BASE_PATH` first: the unit used to ship with `/wisdom/` and now
  has `/`. Keep your own value if your route uses a path.
- **New app version**: nothing to do. Pushing to `master` publishes `latest`,
  and the timer installs it.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `Failed to connect to bus` or `$DBUS_SESSION_BUS_ADDRESS ... not defined` from `systemctl --user` | The shell has no user session, usually after `sudo su`/`su -`. Log in over SSH as the user directly, or run `export XDG_RUNTIME_DIR=/run/user/$(id -u)` (linger must be on). |
| `Unit wisdom-extractor.service not found` after `daemon-reload` | Quadlet did not generate it. Check the file is in `~/.config/containers/systemd/` and ends in `.container`, then run `/usr/libexec/podman/quadlet -dryrun -user` to see the error (the path may be `/usr/lib/podman/quadlet` on some distributions). |
| Service fails; log says `refusing to serve on 0.0.0.0 without sign-in` | `WISDOM_USERNAME` or `WISDOM_PASSWORD` is missing from the settings file. |
| Service fails; log mentions `--env-file` or `no such file` | The settings file is not at `~/.config/wisdom-extractor/wisdom.env`. |
| Service fails; log says `unauthorized`, `denied` or `manifest unknown` | The GHCR login is missing or expired, or CI has not published the image yet. See [Log in to GHCR](#log-in-to-ghcr). |
| Service fails with `address already in use` | Something else uses port 4000 (`ss -ltnp \| grep :4000`). Change both numbers in `PublishPort=127.0.0.1:4000:4000` to a free port, and use that port in the `tailscale serve` target. |
| The `ts.net` address gives 502 | The container is not running or not on port 4000. Check `curl http://127.0.0.1:4000/healthz` on the host. |
| The page loads without styles, or links lead to the wrong path | `WISDOM_BASE_PATH` in the unit does not match the route: `/` for a port of its own, or the `--set-path` value. |
| The service restarts; its log says `killed by the OOM killer` | It reached the 512 MB limit. Raise `--memory` in the unit's `PodmanArgs`. |
| The sign-in page keeps coming back | The browser is blocking the cookie, or the username or password changed. Sign in again. The extension also needs a new sign-in in its Options. |
| The extension opens its Options page when you click the icon | The page says why: its sign-in expired (30 days) or the password changed, or Chrome has not been allowed to reach the server. Follow the message, then click the icon again. |
| The extension shows `!` and no message | Chrome does not let extensions run on some pages. Point at the icon to read the reason. |
| No updates arrive | Check `systemctl --user list-timers podman-auto-update.timer` and `journalctl --user -u podman-auto-update.service`. Updates need the container to be running from `ghcr.io/...:latest` with `AutoUpdate=registry`. |

## Backup

History and the session key live in the `wisdom-extractor-data` volume:

```bash
podman volume export wisdom-extractor-data > wisdom-extractor-data.tar
```

To restore, stop the service, then run
`podman volume import wisdom-extractor-data wisdom-extractor-data.tar` and start
it again. Manage the service with `systemctl --user stop/start
wisdom-extractor` rather than `podman stop`: `Restart=always` restarts a
container that was stopped directly.

## Run without a container

```bash
WISDOM_USERNAME=me WISDOM_PASSWORD='a long passphrase' \
  python3 web_ui.py --host 127.0.0.1 --port 4000
```

Add `--base-path /wisdom/` to serve under a path. The same settings can go in
`.env`. Shell quoting rules apply here, unlike in the Podman settings file.

Keep `--host 127.0.0.1` and put an HTTPS proxy in front. With another `--host`,
browsers connect over plain HTTP, which exposes the password on the network.

**Without sign-in**, the server only answers requests addressed to `localhost`
or, when it listens on another `--host`, to an IP address or a name without a
dot, such as `http://orca:8000`. This stops a website from reaching the app
through a domain name that it points at your machine. If you use another name,
list it in `WISDOM_ALLOWED_HOSTS`, separated by commas:

```bash
WISDOM_ALLOWED_HOSTS=reader.example,box.tail1234.ts.net python3 web_ui.py
```

The setting has no effect while sign-in is on, so the container does not need it.

## Rootful Podman

Use `sudo podman`, put the unit in `/etc/containers/systemd/`, manage it with
`sudo systemctl` (without `--user`), and log in with
`--authfile /root/.config/containers/auth.json`. `%h` in the unit becomes
`/root`, so the settings file goes in `/root/.config/wisdom-extractor/`.

## Remove

```bash
systemctl --user stop wisdom-extractor.service
rm ~/.config/containers/systemd/wisdom-extractor.container
systemctl --user daemon-reload
sudo tailscale serve --https=8443 off
```

This keeps the data volume. Delete it with
`podman volume rm wisdom-extractor-data` only if you no longer need the history.
If no other container uses the auto-update timer, run
`systemctl --user disable --now podman-auto-update.timer`. Remove the registry
login with `podman logout --authfile ~/.config/containers/auth.json ghcr.io`,
and revoke the GitHub token.
