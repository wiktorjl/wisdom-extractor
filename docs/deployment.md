# Deployment

[← README](../README.md)

Wisdom Extractor runs as a rootless Podman container managed by systemd
([Quadlet](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)).
It listens on `127.0.0.1:4000` only, requires a username and password, and is
exposed to your tailnet with Tailscale Serve under a path such as `/wisdom`.
`podman auto-update` pulls each new image that CI publishes and restarts the
service.

## Image

[`.github/workflows/tests.yml`](../.github/workflows/tests.yml) runs the tests
on every push and pull request. When they pass on a push, it builds the
[`Containerfile`](../Containerfile) with Podman for `linux/amd64` and
`linux/arm64` and pushes it to `ghcr.io/wiktorjl/wisdom-extractor` with these
tags:

| Tag | Updated by |
| --- | --- |
| `latest` | pushes to the default branch (`master`) |
| `<branch>` | pushes to that branch (`/` becomes `-`) |
| `sha-<7 chars>` | every pushed commit; use it to pin or roll back |

The container serves on port 4000, runs as UID 1000, and keeps its history and
session key in `/data`.

## Install on a host

You need Podman (5.0 or newer is recommended; see
[automatic updates](#automatic-updates)), systemd, and Tailscale.

**1. Log in to GHCR.** Follow [Log in to GHCR](#log-in-to-ghcr) below.

**2. Write the settings file.** It holds your LLM API key and the sign-in
credentials:

```bash
mkdir -p ~/.config/wisdom-extractor
install -m 600 /dev/null ~/.config/wisdom-extractor/wisdom.env
${EDITOR:-nano} ~/.config/wisdom-extractor/wisdom.env
```

```ini
OPENROUTER_API_KEY=sk-or-...
# SUMMARIZER_MODEL=openai/gpt-4.1-mini
WISDOM_USERNAME=me
WISDOM_PASSWORD=a long passphrase
```

Podman reads this file literally: do not put quotes around values (they would
become part of the password) and do not use `export`. Any setting from
[`.env.example`](../.env.example) can go here.

**3. Install and start the unit.**

```bash
mkdir -p ~/.config/containers/systemd
cp deploy/wisdom-extractor.container ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start wisdom-extractor.service
loginctl enable-linger "$USER"     # keep it running when you are logged out
curl http://127.0.0.1:4000/healthz # {"status": "ok"}
```

The unit file is all you need from this repository; copy it to the host any way
you like. Quadlet generates `wisdom-extractor.service` from it and starts it at
boot through its `[Install]` section. Do not `systemctl enable` the generated
service. Check it with `systemctl --user status wisdom-extractor` and
`journalctl --user -u wisdom-extractor`.

The service refuses to start without both `WISDOM_USERNAME` and
`WISDOM_PASSWORD`, because the container listens on all of its interfaces.

**4. Expose it on your tailnet.** Follow [Tailscale Serve](#tailscale-serve)
below.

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

**Add the route.**

```bash
sudo tailscale serve --bg --https=443 --set-path=/wisdom http://127.0.0.1:4000
tailscale serve status
```

- `--bg` saves the route in Tailscale's configuration, so it survives reboots
  and Tailscale restarts. Run the command once; don't put it in a startup script.
- `--set-path=/wisdom` mounts the app under that path. Other routes on the same
  port stay as they are, so a host that already serves turbo-maps at `/turbo`
  keeps it. `tailscale serve status` should list both, similar to:

  ```text
  https://box.tail1234.ts.net (tailnet only)
  |-- /turbo  proxy http://127.0.0.1:3000
  |-- /wisdom proxy http://127.0.0.1:4000
  ```

- The target is the container's published port. Keep the unit's
  `PublishPort=127.0.0.1:4000:4000` on localhost, so Tailscale Serve is the only
  way in.

Open `https://<machine>.<tailnet>.ts.net/wisdom/` from any device on the
tailnet and sign in. Check from the host itself with:

```bash
curl -sI https://$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')/wisdom/ | grep -iE '^(HTTP|location)'
# expect a 303 redirect to /wisdom/login
```

**Change or remove the route.**

```bash
sudo tailscale serve --https=443 --set-path=/wisdom off   # remove only /wisdom
sudo tailscale serve reset                                # remove every route on this host
```

The path is set in two places that must match: the `--set-path` value, and
`Environment=WISDOM_BASE_PATH=/wisdom/` in the unit. To move the app, add the
new route, then edit the unit and run
`systemctl --user daemon-reload && systemctl --user restart wisdom-extractor`,
then remove the old route. Use `/` when the app has its own hostname or port.
Prefixes are made of letters, digits, `-` and `_`. They cannot start with one of
the app's own routes (`api`, `healthz`, `login`, `logout`, `types`,
`extension`). The app works whether or not the proxy strips the prefix, and
`/healthz` also answers at the root.

**Forwarded headers.** The unit sets `WISDOM_TRUST_PROXY=1` because only
Tailscale Serve can reach the port. The app then uses the proxy's
`X-Forwarded-For` for sign-in rate limits, `X-Forwarded-Proto` to mark the
session cookie `Secure`, and `X-Forwarded-Host` to accept same-origin requests.
Do not set it when clients can reach the port directly.

**Chrome extension.** Download the extension from the app's own
**Chrome extension** page at the `ts.net` address. The zip is then set to send
pages to `https://<machine>.<tailnet>.ts.net/wisdom`, and Chrome must be on a
device in the tailnet.

Use `tailscale funnel` instead of `serve` only if you want the app on the
public internet; sign-in still applies.

## Sign-in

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
already set to the address you opened, including the `/wisdom` path. After
loading it, open the extension's **Options** page and enter your username and
password, then save. The extension exchanges them for a sign-in token (valid
for 30 days) and stores only the token. When it expires, clicking the toolbar
icon reports that you need to sign in again.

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
  python3 web_ui.py --host 127.0.0.1 --port 4000 --base-path /wisdom/
```

The same settings can go in `.env`. Shell quoting rules apply here, unlike in the
Podman settings file.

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
sudo tailscale serve --https=443 --set-path=/wisdom off
```

This keeps the data volume. Delete it with
`podman volume rm wisdom-extractor-data` only if you no longer need the history.
If no other container uses the auto-update timer, run
`systemctl --user disable --now podman-auto-update.timer`. Remove the registry
login with `podman logout --authfile ~/.config/containers/auth.json ghcr.io`,
and revoke the GitHub token.
