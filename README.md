# StreamingHub

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6)](#requirements)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](#requirements)
[![Twitch · Kick · YouTube](https://img.shields.io/badge/sources-Twitch%20%C2%B7%20Kick%20%C2%B7%20YouTube-9146FF)](#how-recording-works)

A Windows desktop app that watches your favourite **Twitch**, **Kick** and **YouTube**
streamers and records them automatically, at the highest quality they broadcast, the
moment they go live.

Add a streamer once — by username or by pasting their channel link — and StreamingHub
polls them in the background, starts recording when they come online, splits long
recordings into manageable files, and stops cleanly when the broadcast ends.

📖 **[Wiki](../../wiki)** — deep-dive guides for setup, the recording internals, and the
local control API, beyond what fits in this README.

---

## Contents

- [Why this isn't just a wrapper around a downloader](#why-this-isnt-just-a-wrapper-around-a-downloader)
- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Usage](#usage)
- [How recording works](#how-recording-works)
- [Local Control API](#local-control-api-port-5300)
- [Responsible use](#responsible-use)
- [License](#license)

---

## Why this isn't just a wrapper around a downloader

The interesting part of this project is the **local HLS relay**. ffmpeg never talks to a
CDN directly — every byte is pulled through a relay running on `127.0.0.1`:

- **Parallel segment prefetching.** ffmpeg's HLS demuxer downloads segments strictly one
  at a time. If a download takes longer than a segment's duration, the demuxer falls
  permanently behind and segments expire out of the live window — the cause of those 1–2
  second jumps in a recording. The relay knows the upcoming segment URLs before ffmpeg
  asks for them, fetches them in parallel across 64 shared workers into an in-memory
  cache, and serves ffmpeg instantly. Slow streams catch up instead of losing footage.
- **Highest-quality pinning.** The relay rewrites the master playlist down to a single
  variant — the highest bitrate within your quality cap — so a stream can never silently
  drop to a lower resolution partway through a recording.
- **Survives CDN resets.** Live edges reset ffmpeg's TLS connections mid-segment
  (Schannel error -10054), truncating segments and corrupting output. Python's `requests`
  stack re-fetches them reliably.
- **Bandwidth metering.** Every upstream byte is counted, feeding the live meter in the
  header — an early warning before you saturate your connection.

Resolvers only ever hand the relay a **manifest URL**. Nothing is delegated to an
external downloader.

---

## Features

### Recording
- Auto-detects when a watched streamer goes live and starts recording immediately
- Records many streamers at once, across all three platforms simultaneously
- **Quality caps** — a global cap (Unlimited / 1080p / 720p / 480p) plus per-streamer
  overrides; per-streamer beats global
- **Auto-downgrade (optional)** — a stream that persistently loses segments is restarted
  one quality step lower without disturbing the other recordings
- **File splitting** — automatically starts a new file at your chosen size limit
- **Per-platform containers** — Twitch records to `.mp4`, Kick and YouTube to `.ts`
  (see *How recording works*)

### Monitoring & UI
- Dark violet UI in a native window (Windows WebView2 — no browser involved), with
  collapsible per-platform groups and drag-rectangle multi-select
- **Player tab** — open several streamers as live tiles in a muted grid, click one for
  Theater mode with player controls, REC/Stop and an AUTO toggle
- **Stream preview** — watch any live channel in mpv / VLC / ffplay, or embedded in-app
- **1–5 star ranks** with a rank filter, shared across the Recorder and Watchlist
- **Watchlist** — a view-only list with live online/offline status
- **Linked identities** — link the accounts one streamer has on different platforms so
  their rank stays in sync and you get warned before double-recording the same person
- **Audit log** — every add, remove and rank change is appended as one JSON line to
  `%LOCALAPPDATA%\StreamingHub\streamers_audit.log`
- **Config backups** — the settings file keeps 3 rotating backups and self-restores if it
  is ever corrupt at startup, instead of starting empty and overwriting your list
- Desktop notifications, system tray, activity log, dropped-segment warnings

### Integrations
- **Browser extension** (Chromium **and** Firefox) — one-click add from any channel page,
  star rating from the popup, live toolbar badges
- **Telegram upload pipeline** (optional) — converts finished recordings and uploads them
  to a Telegram group/topic
- **Local control API + CLI** on port 5300, for scripting or chat-bot control

---

## Requirements

- Windows 10/11
- **WebView2 Runtime** — built into Windows 11; on Windows 10 it normally arrives with Edge
- **Python 3.10+**
- **ffmpeg** on `PATH` (`winget install Gyan.FFmpeg`) or dropped in the project folder
- Python packages: `pip install -r requirements.txt`

> `libmpv-2.dll` is **not** included in this repository — it is a ~117 MB binary. It is
> only needed for the optional embedded *mpv* player; VLC and the external-player paths
> work without it. To use mpv, download `libmpv-2.dll` from
> [mpv.io](https://mpv.io/installation/) and drop it into `src/`.

## Installation

```bash
git clone https://github.com/iluisgm/StreamingHub.git
cd StreamingHub
pip install -r requirements.txt
```

Then run `StreamingHub.bat`, or:

```bash
python src/app.py
```

### Browser extension (optional)

**Chrome/Edge:** `chrome://extensions` → Developer mode → *Load unpacked* →
`extension/Chromium`.

**Firefox:** `about:debugging` → *This Firefox* → *Load Temporary Add-on* →
`extension/Firefox/manifest.json`.

---

## Usage

1. Type a username, or paste a channel link, and pick the platform (it is auto-detected
   from a pasted link). A YouTube **video or live link** works too — StreamingHub looks up
   which channel it belongs to and adds that channel, so you can paste straight from the
   address bar while watching a stream. (This takes a second or two; the video id itself is
   never stored, because it changes with every broadcast.)
2. Tick **AUTO** to record that streamer automatically whenever they go live, or hit
   **REC** to start immediately.
3. Recordings land in your output folder, named
   `<TAG>_<streamer>_<YYYY-MM-DD_HH-MM-SS>[_partN].<ext>` — e.g.
   `TW_someone_2026-07-29_14-02-11.mp4`.

Accepted input forms:

| Platform | Forms |
|---|---|
| Twitch | `someone` · `twitch.tv/someone` · `https://www.twitch.tv/someone/videos` |
| Kick | `someone` · `kick.com/someone` |
| YouTube | `@handle` · `youtube.com/@handle` · `/channel/UC…` · `/c/name` · `/user/name` · a video or live link: `watch?v=…` · `youtu.be/…` · `/live/…` · `/shorts/…` |

A link that names no channel — a Twitch `/videos/…` or `/directory` page, a YouTube
playlist or search URL — is rejected with an explanation instead of being added under a
guessed name.

---

## How recording works

| Platform | Resolver | Notes |
|---|---|---|
| **Twitch** | GQL `PlaybackAccessToken` → `usher.ttvnw.net` master playlist | No account or API key. An offline channel is a clean 404 from usher, which doubles as the liveness check. |
| **Kick** | `kick.com/api/v2/channels/<slug>` | Plain `requests` — no browser or TLS impersonation needed. `playback_url` stays populated while offline, so liveness is gated on `livestream.is_live`. |
| **YouTube** | `yt-dlp` `extract_info` on `/@handle/live` | Used as a library, never as a downloader. Stores the **handle** — the video id changes every broadcast, so a pasted video link is traded for its channel at add time. |

Two platform quirks the relay handles explicitly:

- **Twitch serves fMP4/CMAF on some channels and MPEG-TS on others.** The container is
  therefore *observed* (via `#EXT-X-MAP`) rather than assumed, and Twitch defaults to
  `.mp4`, which muxes correctly either way. Its playlists also carry
  `#EXT-X-TWITCH-PREFETCH` low-latency hints, which are stripped — they are not real
  segments and recording them would duplicate data.
- **YouTube publishes a ~4 hour DVR window** (~2880 segments) where the other platforms
  publish 10–15. The relay anchors to the live edge and resumes from the last segment it
  saw, instead of downloading hours of backlog before reaching live.

Full technical reference: **[docs/RecordingLogics.md](docs/RecordingLogics.md)**.

---

## Local Control API (port 5300)

Loopback-only. Open by default; set an API token in Settings to require an
`X-Api-Token` header on every request.

| Method & path | Body | Action |
|---|---|---|
| `GET /status` | `?name=&site=` | one streamer's state |
| `GET /streamers` | — | bulk snapshot of every tracked streamer |
| `GET /dashboard` | — | per-platform totals (`TW`/`KK`/`YT`) |
| `GET /links` | — | identity groups + suggestions |
| `POST /add` | `{name, site, target}` | add to `recorder` or `watchlist` |
| `POST /record` | `{name, site, action}` | `start` / `stop` |
| `POST /auto` | `{name, site, enabled}` | toggle AUTO |
| `POST /rank` | `{name, site, rank}` | set a 0–5 star rank |
| `POST /remove` | `{name, site, target}` | remove |
| `POST /link` · `POST /unlink` | `{a, b}` / `{name, site}` | manage cross-platform identities |
| `POST /stop_all` · `POST /clear` | — | stop everything / clear the Recorder |
| `POST /monitor` · `POST /pipeline` | `{...}` | toggle subsystems |
| `POST /quit` | — | shut down gracefully |

`src/shub_ctl.py` wraps all of it — run `python src/shub_ctl.py --help`.

---

## Responsible use

StreamingHub records publicly available live streams the same way a browser plays them,
for your own offline viewing. Respect each platform's terms of service, respect creators'
wishes about reuploads, and don't redistribute someone's work without permission.
Copyright and local law apply to what you record and what you do with it.

---

## Documentation & contributing

- **[Wiki](../../wiki)** — installation, usage, the recording pipeline, the browser
  extension, and the Telegram upload pipeline, each in more depth than this README.
- **[docs/RecordingLogics.md](docs/RecordingLogics.md)** — the full technical reference
  for the resolvers and the relay.
- **[docs/CHANGELOG.md](docs/CHANGELOG.md)** — every notable change, by version.
- **[docs/CONTRIBUTING.md](docs/CONTRIBUTING.md)** — the documentation discipline this
  project follows and the house rules behind it.

---

## License

MIT — see [LICENSE](LICENSE).
