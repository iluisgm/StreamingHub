# StreamingHub

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6)](#getting-started)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](#getting-started)

A Windows desktop app that watches the Twitch, Kick and YouTube channels you pick and records them
on its own, at the best quality they broadcast, from the moment they go live.

Add a channel once by name or link. StreamingHub checks it in the background, starts recording when
it goes live, splits long recordings into files of the size you choose, and stops cleanly when the
broadcast ends.

## Why it exists

Pointing ffmpeg at a live stream works until the connection hiccups. ffmpeg downloads segments
strictly one at a time, so if one segment is slow the recording falls behind the live edge and
pieces of the broadcast expire before they're saved. That shows up as 1 to 2 second jumps in the video.
StreamingHub was built to stop losing those seconds.

## What it does

**Recording**
- Records many channels at once, across all three platforms.
- Quality caps (Unlimited, 1080p, 720p, 480p) with per-channel overrides, and an optional step down
  in quality for a stream that keeps losing segments.
- Splits files at a size limit you set.

**Watching and organizing**
- Native window (WebView2) with groups per platform and multi-select.
- Player tab with live tiles in a grid, and a theater view with record and auto toggles.
- 1 to 5 star ranks, a view-only watchlist, and linked accounts for one creator on several platforms,
  with a warning before recording the same person twice.
- Audit log of every add, remove and rank change, and 3 rotating config backups that restore
  themselves if the settings file is ever corrupt.

**Integrations**
- Chrome and Firefox extensions: add a channel in one click from its page, rate it, see live badges.
- Optional Telegram pipeline that converts finished recordings and uploads them to a group.
- Local control API on port 5300, plus a command-line client.

## How it works

ffmpeg never talks to the video CDN directly. Every byte goes through a relay running on `127.0.0.1`:

- **Parallel prefetch.** The relay reads the playlist ahead of ffmpeg and downloads upcoming
  segments in parallel on 64 shared workers into a memory cache, so ffmpeg gets each one instantly
  and slow streams catch up instead of losing footage.
- **Quality pinning.** It rewrites the playlist down to the single best variant under your cap, so a
  recording can't quietly drop to a lower resolution halfway through.
- **Survives CDN resets.** When a live edge drops ffmpeg's connection mid-segment, Python's
  `requests` stack fetches the segment again instead of saving a truncated one.
- **Bandwidth meter.** Every upstream byte is counted for the live meter in the header.

| Platform | How it finds the stream |
|---|---|
| Twitch | GraphQL playback token, then the usher master playlist. No account or API key. Records to `.mp4`. |
| Kick | Kick's public channel API, gated on `is_live`. Records to `.ts`. |
| YouTube | yt-dlp used only as a library to find the live manifest, from the channel handle. Records to `.ts`. |

Full technical reference: [docs/RecordingLogics.md](docs/RecordingLogics.md).

## Tech stack

Python 3.10+, pywebview on WebView2, HTML, CSS and JavaScript for the interface, ffmpeg, yt-dlp,
requests, and WebExtensions for the Chrome and Firefox add-ons.

## Getting started

Requires Windows 10 or 11, the WebView2 runtime (built into Windows 11), Python 3.10+, and ffmpeg
on `PATH` (`winget install Gyan.FFmpeg`).

```bash
git clone https://github.com/iluisgm/StreamingHub.git
cd StreamingHub
pip install -r requirements.txt
python src/app.py
```

Or double-click `StreamingHub.bat`. Then type a channel name or paste a link, tick **AUTO** to record
it whenever it goes live, or press **REC** to start now. Files are named
`<TAG>_<channel>_<YYYY-MM-DD_HH-MM-SS>[_partN].<ext>`.

**Browser extension (optional).** Chrome or Edge: `chrome://extensions`, Developer mode, Load
unpacked, pick `extension/Chromium`. Firefox: `about:debugging`, This Firefox, Load Temporary Add-on,
pick `extension/Firefox/manifest.json`.

The embedded mpv player needs `libmpv-2.dll` from [mpv.io](https://mpv.io/installation/) in `src/`
(it's about 117 MB, so it isn't in the repo). VLC and external players work without it.

## Local control API

Loopback only, on port 5300. Open by default; set a token in Settings to require an `X-Api-Token`
header. Main endpoints: `GET /status`, `GET /streamers`, `GET /dashboard`, `POST /add`,
`POST /record`, `POST /auto`, `POST /rank`, `POST /remove`, `POST /stop_all`, `POST /quit`.
`python src/shub_ctl.py --help` wraps all of them. Full list in the
[wiki](../../wiki/Local-Control-API).

## Status

Version 1.0, working and in my own use. Changes are listed in [docs/CHANGELOG.md](docs/CHANGELOG.md).
More guides in the [wiki](../../wiki).

## Responsible use

StreamingHub records public live streams the same way a browser plays them, for your own offline
viewing. Follow each platform's terms, respect creators' wishes about reuploads, and don't
redistribute anyone's work without permission.

## License

[MIT](LICENSE). Built by directing AI coding agents.
