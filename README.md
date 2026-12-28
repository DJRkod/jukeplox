# Jukeplox

A self-hosted party jukebox for your music. Run it on a Linux box; guests open a web
page on their phones to browse your library and queue songs — playing to a Chromecast,
AirPlay, or DLNA speaker, or to speakers wired to the machine. No app, no account, no
password for guests.

Point it at a **Plex**, **Jellyfin**, or **Emby** server, an **OpenSubsonic** server
(Navidrome, gonic, Ampache, Nextcloud Music, LMS/Lyrion), a **local folder** of audio
files, or any mix — Jukeplox merges them into one library.

**Runs on Linux, two ways:** the Docker image (x86-64 and arm64 — a Raspberry Pi, a NAS,
TrueNAS Scale, any server), or a [native install on Debian 12](#native-install-on-debian-12-no-docker)
that needs no Docker and also covers 32-bit x86 PCs. Mac/Windows aren't supported: Docker
Desktop there can't discover speakers.

## Features

- **Multi-source library** — Plex, Jellyfin, Emby, OpenSubsonic (Navidrome & friends), and
  local folders merged into one catalog.
- **Cast anywhere** — Chromecast, AirPlay 2, DLNA/UPnP, or speakers wired to the host;
  optional synchronized multi-room via Snapcast (and experimental Sendspin).
- **No-app guest access** — guests browse and queue from a phone web page; no install, no
  account, no password.
- **Party-ready** — shared queue, now playing, search, genre and most-played browse,
  gapless playback.
- **Bring a playlist** — guests load a Spotify export or paste a YouTube / YouTube Music
  playlist link and queue the tracks your library has, in the playlist's order.
- **Self-hosted** — one Docker container on any Linux box (Raspberry Pi, NAS, or server),
  or a native systemd service on Debian 12 — no Docker needed, 32-bit x86 included.

## Screenshots

<p align="center">
  <img src="docs/screenshots/guest-browse.png" alt="Browsing the merged library" width="820"><br>
  <em>Guests browse the merged library — sources combined into one catalog.</em>
</p>
<p align="center">
  <img src="docs/screenshots/guest-phone.png" alt="Guest now-playing on a phone" width="300"><br>
  <em>…and queue from a phone — no app, no account, no login.</em>
</p>

## Built entirely with AI

Jukeplox was designed and written end-to-end by a large language model (Claude), directed
by a human. Every line of code, test, and doc came from an LLM — there is no hand-written
code. It works and is tested, but review it before trusting it on your network, and expect
the quirks that implies. Maintenance is LLM-driven too — see [CONTRIBUTING.md](CONTRIBUTING.md).

## Quick start

```bash
curl -fsSL https://raw.githubusercontent.com/DJRkod/jukeplox/main/install.sh | sh
```

Installs Docker if needed, starts Jukeplox, and opens the browser. Run it as your normal
user (needs `curl`). Then set an admin password, connect Plex, and pick a speaker.

_Prefer to read it first?_ Download the script (the URL above) with `curl -fsSLO`, skim it, then run `sh install.sh`.

**Debian 12 without Docker** (32-bit x86 included) — as root:

```bash
curl -fsSL https://raw.githubusercontent.com/DJRkod/jukeplox/main/install-native.sh -o install-native.sh
sh install-native.sh
```

The first run compiles Python and a few dependencies on the box (slow on old hardware); then
Jukeplox runs as a systemd service. Details: [Native install on Debian 12](#native-install-on-debian-12-no-docker).

**You need:** a Linux host · at least one music source — a Plex server (+ account), a
Jellyfin server, or a folder of audio files · a Chromecast/AirPlay/DLNA speaker, or
speakers attached to the machine.

## Manual install

```bash
docker run -d --name jukeplox \
  --network host \
  --restart unless-stopped \
  -v jukeplox-data:/data \
  -v /etc/localtime:/etc/localtime:ro \
  -e BIND_HOST=192.168.1.50 \
  djrkod/jukeplox:latest
```

1. Replace `192.168.1.50` with your LAN IP (`hostname -I`). **Casting fails silently if `BIND_HOST` is wrong.** The `/etc/localtime` mount makes the container follow your clock, so the daily Plex sweep runs at the hour you set (the image itself is UTC; `-e TZ=Europe/London` works too).
2. Open `http://<IP>` → set an admin password (no minimum length; reset it or turn it off later in **Setup**) → add a source under **Setup → Libraries** (Plex, Jellyfin, or a local folder) → pick a speaker under **Setup → Output**.
3. Share `http://<IP>` with guests.

Flags: `--network host` finds speakers · `BIND_HOST` lets Chromecast/DLNA pull audio.

**On a NAS that runs its own avahi/mDNS daemon** (e.g. TrueNAS — though there you'd use the
Apps UI, not this command), also add `-v /run/dbus/system_bus_socket:/run/dbus/system_bus_socket`
so Jukeplox can borrow the host's speaker-finder. Regular Linux (desktop, Pi, generic server)
uses in-process discovery and does **not** need it — that socket usually doesn't exist there,
and mounting a missing path makes Docker create a stray directory.

**Port 80 taken?** Add `-e PORT=8096` (keep `--network host`). If you cast, also add
`-e STREAM_BASE_URL=http://<IP>:8096` — or cast devices fetch from :80 and play nothing.

## Play to the machine's own speakers

Add to the `docker run`:

- **Headless / NAS / Pi:** `--device /dev/snd --group-add audio`
- **Linux desktop** (PulseAudio/PipeWire — `/dev/snd` gives "device busy"): `-e PULSE_SERVER=unix:/run/user/$(id -u)/pulse/native -v /run/user/$(id -u)/pulse/native:/run/user/$(id -u)/pulse/native`, run as the desktop user.

Two headless-ALSA gotchas on some hosts:

- Docker masks `/proc/asound` by default, so ALSA can't enumerate cards even with `--device /dev/snd`. Add `--security-opt systempaths=unconfined` (compose: `security_opt: [systempaths=unconfined]`).
- The container doesn't inherit the host's `/etc/asound.conf`. If your host defines a custom `default` PCM (softvol / dmix / a fixed rate), bind-mount it: `-v /etc/asound.conf:/etc/asound.conf:ro`.

Then choose **System Audio** in Setup → Output.

## Native install on Debian 12 (no Docker)

Debian 12 (bookworm) is a supported platform in its own right, Docker or not.
`install-native.sh` installs the same code, from the same tree as the image, natively: it
compiles Python 3.12 and a few dependencies on the box (slow the first time), then runs
Jukeplox as a hardened systemd service under its own user. It is validated on 32-bit x86,
where the image cannot run at all. Steps, flags and limits (AirPlay is unavailable on 32-bit,
[#90](https://github.com/DJRkod/jukeplox/issues/90)) are in
[`INSTALL.md`](INSTALL.md#native-install-debian-12-no-docker).

## Multi-room output (Snapcast + Sendspin — optional)

Jukeplox can be the source for **synchronized whole-home audio** via two open,
server-fed backends. They ship inside the one image but are **off by default** —
nothing runs until you enable it under **Setup → Optional integrations**:

- **Snapcast** — jukeplox runs an embedded `snapserver`; any number of Snapcast
  clients (a Pi, a Linux box, a phone app) play the current queue in sync. You
  can also point it at an **external** snapserver by host/port. Group clients into
  zones and set per-client / per-zone volume from the admin panel.
- **Sendspin** *(experimental — technical preview, protocol may change)* — an
  in-process Sendspin server advertised over mDNS, for ESPHome speakers and other
  Sendspin receivers. Alongside audio it pushes the song title, artist, album and
  cover art to speakers with a screen, and accepts play / pause / next / previous
  / seek / volume back from them. Per-speaker volume, mute and a per-room delay
  trim, same as Snapcast.

  To add a speaker, open **Setup → Optional integrations → Sendspin**, pick it
  from the discovered list, and enter the code the speaker gives you — a fixed
  code printed on the device, a code it displays, or a pairing token supplied
  with it. Jukeplox never shows you a code to type into the speaker; the standard
  works the other way round.

  **A paired speaker is fully trusted** and can control playback, regardless of
  the guest permission toggles. The paired list in that panel is therefore the
  place to revoke one — unpairing takes effect immediately.

  Beat-synced lighting and colour output are not implemented (tracked in
  [#31](https://github.com/DJRkod/jukeplox/issues/31)); a speaker with lights
  connects and plays normally, its lights simply stay idle.

Both stream the **single** playback queue (one stream, zoned across clients — not
different songs per room). Enabling one does **not** change local output:
`--device /dev/snd` / **System Audio** stays the way you hear the host's own
speakers — the host is only part of the multi-room mesh if a Snapcast/Sendspin
*client* also runs on it.

Host-networking notes: snapserver's control (1705) and web (1780) ports bind to
loopback; the client stream port (1704) is LAN-facing by design. Set `BIND_HOST`
to this server's LAN IP so Sendspin advertises a reachable address.

## Playlists from Spotify and YouTube

The **Playlist** tab shows a guest's playlist in its original order, marks each track the
library has (exact, or *probable* for a close version) and dims the ones it doesn't, so
guests can queue from it. Playlists stay in the guest's browser. Hide the tab from guests
under **Setup → Settings → Browse tabs for guests**.

- **Spotify** — upload an export file: an Exportify CSV ([exportify.net](https://exportify.net))
  or `Playlist1.json` from Spotify's data download (Account → Privacy → Download your data).
  Jukeplox never contacts Spotify; pasting a Spotify link shows how to export instead.
- **YouTube / YouTube Music** — paste a public or unlisted playlist link into the search
  box or the tab. This needs a free Google API key, entered once by the host (below).
  Without one, pasting a link shows a note that the host hasn't enabled YouTube links.

### YouTube Data API key

1. Open the [Google Cloud console](https://console.cloud.google.com/) and create a project
   (any name).
2. **APIs & Services → Library**, search for **YouTube Data API v3**, and click **Enable**.
3. **APIs & Services → Credentials → Create credentials → API key**.
4. Edit the key. Under **Application restrictions** choose **None**: Jukeplox calls Google
   from your server, so a website or app restriction blocks it. Under **API restrictions**
   choose **Restrict key** and tick **YouTube Data API v3**. Save.
5. In Jukeplox, paste the key under **Setup → Settings → YouTube links** and click
   **Save Settings**. Jukeplox checks it with Google once and refuses a key that doesn't work,
   saying why (the API not enabled, a restriction, or the day's quota used up).

Google's own guide: [Implement authorization](https://developers.google.com/youtube/registering_an_application) (YouTube Data API docs).

- **Quota:** the default is 10,000 units a day, reset at midnight Pacific time. Reading a
  playlist costs one unit per 50 videos plus one, so a 1,000-video playlist is about 21
  units. When the day's quota runs out, guests are told to try again tomorrow.
- **Storage:** the key is stored encrypted and never shown again; **Clear** removes it.
  Open pages pick up a new or cleared key on their next load.
- **What leaves the server:** with a key stored, Jukeplox contacts only the YouTube Data API
  (`www.googleapis.com`), and only when someone pastes a playlist link. It reads the
  playlist's title and its videos' titles and channel names; it sends nothing about your
  library or your guests.
- **Limits:** Jukeplox reads only the first 1,000 videos of a playlist. Watch Later, History,
  Liked videos, mixes and private playlists can't be read with a key. Jukeplox reads the
  artist and title out of each video title with pattern rules, so a fan upload or an
  unusual title can show as missing even when the library has the song.

## More music sources

Add sources under **Setup → Libraries**. Your own servers' music libraries switch on and
start indexing on connect (untick any under **Edit libraries…**); a server *shared with
you* stays off until you tick its libraries. **Rescan** rebuilds the catalog on demand
(the catalog rebuilds on connect or a manual rescan, not on restart).

**Plex servers look after themselves.** Plex hands out a separate access token for every
server shared with you and reissues it whenever the owner changes the share, so a saved
token can stop working without anything on your side changing. Jukeplox re-runs Plex
discovery when a server rejects its token, at startup, and once a day at a quiet hour
(set the hour under **Setup → Libraries**, next to the "Next sweep" line; it is read in
the container's local time, see the `/etc/localtime` mount above). Each Plex row on the
Sources list shows its last outcome: *checked HH:MM* when it is usable, *Token rejected,
refresh pending*, *Unreachable at saved address*, *No longer shared with you*, or
*Reconnect Plex to enable self-heal* when Jukeplox has no account login to refresh with
(installs connected before this feature need one reconnect). A music library that newly
appears on a server you own is switched on and indexed automatically; the rebuild waits
until nothing has played for ten minutes, and the panel says so while it waits. A server
that disappears from your Plex account keeps its row, marked *No longer shared with you*,
and its music leaves browse and search at once; your library ticks are kept, so if the
share comes back the music returns on its own. Use **Remove** on a marked row to forget it.

- **Jellyfin** — **Connect Jellyfin** and sign in. Nothing to mount; it's reached over the
  network like Plex, and your password is never stored (only a token).
- **Emby** — **Connect Emby** → server URL + username + password. Like Jellyfin, nothing to
  mount, and the password is never stored — it's exchanged for a token on connect and
  discarded.
- **OpenSubsonic** — **Connect Subsonic** → server URL + API key + username. Covers a range
  of self-hosted servers (see below); **Navidrome is the validated reference**, the others are
  best-effort. Casting a Subsonic source needs one extra setting — see
  [Casting a Subsonic source](#casting-a-subsonic-source-stream_base_url).
- **Local folder** — mount the folder **read-only**, then connect the *container* path (it's
  validated inside the container, so it must be a mount, not a bare host path). Add to the
  `docker run`:

  ```bash
  -v /srv/music:/music:ro
  ```

  Then **Connect Local Folder** → `/music`.

### OpenSubsonic servers

One adapter covers the Subsonic/OpenSubsonic API family. **Navidrome is the validated
reference server**; the rest are expected to work through the same adapter but are
**best-effort only** — not validated:

| Server | Status | Where to get the API key |
|---|---|---|
| **Navidrome** | Validated reference | **Settings → Users → (your user) → API key** |
| gonic | Best-effort | User settings → API key / token |
| Ampache | Best-effort | Web UI → account/preferences → API key (via its Subsonic-compat endpoint) |
| Nextcloud Music | Best-effort | **Generate an app password** in Nextcloud (Settings → Security → *Devices & sessions*) and use it as the key |
| LMS / Lyrion | Best-effort | User/API settings → API key |

Connect under **Setup → Libraries → Connect Subsonic**: enter the **server URL**, the
**API key**, and your **username**. Jukeplox confirms the server supports the OpenSubsonic
**API-Key extension** on connect.

**Legacy Subsonic servers that lack the API-Key extension are unsupported by design.**
Jukeplox never stores a user's password, so a server that only offers the old
password/token+salt auth is rejected at connect rather than silently downgrading. A static,
revocable credential (an API key, or a Nextcloud-style app password) is fine — a raw account
password is not.

> **Note:** only Navidrome is validated on the reference rig. The other servers implement the
> same API and are expected to work, but treat them as best-effort until you've confirmed your
> own server connects and plays.

### Casting a Subsonic source (`STREAM_BASE_URL`)

Subsonic authentication rides in the request **URL** (the API key is a query parameter), so
Jukeplox **always proxies** Subsonic streams through itself — a raw Subsonic URL (with its key)
is never handed to a Chromecast or DLNA device. For that proxy to work, the cast device has to
be able to reach Jukeplox at a device-reachable base URL:

- **Host networking with a specific `BIND_HOST`** (the recommended setup), or `STREAM_BASE_URL`
  explicitly set — this works automatically; nothing extra to do.
- **Docker bridge networking** — the auto-detected address may be an **unreachable container
  address** (e.g. `172.17.x.x`), so cast devices fetch from a base they can't reach and play
  nothing. Set `STREAM_BASE_URL=http://<your-LAN-ip>` (add `:<PORT>` if not `80`), **or** run
  with host networking (`--network host`).

Local-speaker / **System Audio** (Direct) playback is unaffected — it never leaves the host, so
no base URL is involved. Plex, Jellyfin, and Emby use header-based auth and don't require this.

### Reference servers for testing (optional)

Want to try the Subsonic and Emby paths before pointing Jukeplox at your real library? This
`docker-compose.yml` spins up Navidrome, a second Subsonic server (gonic), and Emby to test
against. **This is a local testing aid only** — not part of Jukeplox and not something you
deploy.

```yaml
# docker-compose.yml — local testing aid only (Navidrome + gonic + Emby)
services:
  navidrome:
    image: deluan/navidrome:latest
    ports:
      - "4533:4533"
    environment:
      ND_LOGLEVEL: info
    volumes:
      - ./music:/music:ro           # a folder of test audio
      - navidrome-data:/data

  gonic:
    image: sentriz/gonic:latest
    ports:
      - "4747:80"
    environment:
      GONIC_MUSIC_PATH: /music
      GONIC_PODCAST_PATH: /podcasts
      GONIC_PLAYLISTS_PATH: /playlists
      GONIC_CACHE_PATH: /cache
    volumes:
      - ./music:/music:ro           # same test audio
      - gonic-data:/data
      - gonic-cache:/cache
      - gonic-podcasts:/podcasts
      - gonic-playlists:/playlists

  emby:
    image: emby/embyserver:latest
    ports:
      - "8096:8096"
    environment:
      UID: "1000"
      GID: "1000"
    volumes:
      - ./music:/mnt/music:ro       # same test audio, add as a Music library in Emby
      - emby-config:/config

volumes:
  navidrome-data:
  gonic-data:
  gonic-cache:
  gonic-podcasts:
  gonic-playlists:
  emby-config:
```

Bring them up with `docker compose up -d`, create a user + API key in each server's web UI
(Navidrome `:4533`, gonic `:4747`, Emby `:8096`), then connect each from **Setup → Libraries**.

## Settings (`-e NAME=value`)

| Variable | Default | What it's for |
|---|---|---|
| `BIND_HOST` | `0.0.0.0` | Your LAN IP — set it for Chromecast/DLNA casting. |
| `PORT` | `80` | Web port (the host port directly, under host networking). |
| `STREAM_BASE_URL` | from `BIND_HOST` | `http://<IP>:<PORT>` when `PORT` ≠ 80 with Chromecast/DLNA, behind HTTPS, or to cast a Subsonic source under Docker bridge networking (see [Casting a Subsonic source](#casting-a-subsonic-source-stream_base_url)). |
| `LOG_LEVEL` | `info` | `debug` for troubleshooting. |
| `SESSION_TTL_HOURS` | `8` | How long an admin login lasts. |
| `COOKIE_SECURE` | `false` | Set `true` behind an HTTPS reverse proxy. |
| `ART_CACHE_SIZE_MB` | `512` | Max size of the on-disk album-art cache (LRU eviction). |
| `PLEX_MAX_CONCURRENCY` | `6` | Cap on concurrent requests to any one Plex server (protects small/shared servers). |

## Update

```bash
docker pull djrkod/jukeplox:latest
docker rm -f jukeplox
# then re-run your original command
```

Data in the volume is kept; **run-flags are not** — re-run with the exact flags you used
(`docker inspect jukeplox` first to recover them). Build info at `/api/version` — check
the `git_sha` (the `image_tag` may show an internal release-train name; that's expected).

Native install: `cd /opt/jukeplox/app && git pull && sh install-native.sh` — data and
`/etc/jukeplox/env` are kept, and `/api/version` shows the new `git_sha` with `image_tag: native`.
A `--source` or `--prefix` install prints its own re-run command at the end of every install.

## Notes

- **Security:** host networking exposes the admin port on all interfaces. Run on a trusted
  LAN; firewall the port if the box is internet-reachable — guest pages need no login.
  With the admin password turned off, anyone on your network who opens `/admin` gets full
  admin control; keep it on if the box is reachable through a reverse proxy or the internet.
- **Locked out of admin:** `docker exec jukeplox python -m app.auth.recover` turns the
  password off; then open `/admin` from your network and set a new one in **Setup**. Native
  install: `sudo -u jukeplox sh -c 'set -a; . /etc/jukeplox/env; cd /opt/jukeplox/app && exec /opt/jukeplox/venv/bin/python -m app.auth.recover'`.
  Reporting a vulnerability: [`SECURITY.md`](SECURITY.md).
- **Contributing / issues:** [`CONTRIBUTING.md`](CONTRIBUTING.md) (this is an LLM-maintained project).
- **TrueNAS Scale:** install via the Apps UI — see `TrueNAS-README.md`.
- **Debian 12 without Docker:** [`INSTALL.md`](INSTALL.md#native-install-debian-12-no-docker).
- **Step-by-step walkthrough:** `INSTALL.md`.

## License

Jukeplox is licensed under **GPL-2.0-or-later** — see [`LICENSE`](LICENSE). Specifically,
you may redistribute and/or modify it under the terms of the GNU General Public License as
published by the Free Software Foundation, either version 2 of the License, or (at your
option) any later version. It bundles third-party AirPlay binaries and builds on system
libraries (ffmpeg, GStreamer) and Python packages, documented in
[`THIRD_PARTY_LICENSES`](THIRD_PARTY_LICENSES).
