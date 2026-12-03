# Changelog

All notable changes to StreamingHub are recorded here.

## [Unreleased]

### Added
- **Pasting a YouTube video or live link now finds the channel.** `watch?v=…`,
  `youtu.be/…`, `/live/…` and `/shorts/…` links are resolved to the channel that
  published them, so you can copy the URL straight from the address bar of a stream
  you are watching instead of hunting down the channel page.

### Fixed
- **Twitch recordings no longer start with "Commercial break in progress."** Twitch
  stitches a ~30 second ad into the start of every new playback session, and that
  slate was being recorded instead of the broadcast. The relay now detects stitched
  ad segments and drops them, so recordings begin with real content. Mid-roll ads are
  cut out the same way, leaving a short gap in the recording rather than the ad.
  Kick and YouTube are unaffected. Note that **Preview and Player tiles still show
  Twitch's ads**, exactly like the Twitch site does — they start playing straight
  away instead of waiting out the ad. Only recordings are held back for clean
  content.
- **Twitch recordings no longer time out while an ad is being skipped.** Because the
  skipped ad produces no video, the stall detector could have killed the recording
  before the broadcast started; it now waits out an ad break (up to 5 minutes) while
  still catching genuinely stuck recordings.
- **Pasting a YouTube video link no longer creates a streamer called `watch`.** The
  link was being mistaken for a channel name, which then showed as permanently
  OFFLINE. Any link a platform itself rejects as "not a channel" — including Twitch
  URLs ending in `/videos` or `/directory` — now reports a clear error instead of
  silently adding an unusable entry.
- **`youtu.be` links no longer add the video id as a channel name.**

## V1.0 — 2026-07-29

First release.

### Added
- **Automatic recording for Twitch, Kick and YouTube.** Add a streamer once by username
  or channel link; StreamingHub polls them and starts recording the moment they go live.
- **Local HLS relay** with parallel segment prefetching (64 shared workers), an in-memory
  segment cache, highest-variant pinning under a quality cap, expired-segment detection
  and bandwidth metering. ffmpeg never talks to a CDN directly.
- **Quality controls** — a global cap (Unlimited / 1080p / 720p / 480p) with per-streamer
  overrides, plus optional auto-downgrade for streams that persistently lose segments.
- **File splitting** at a configurable size limit, for both `.mp4` and `.ts` recordings.
- **Player tab** — several streamers as live muted tiles in a grid, with a Theater mode
  offering player controls, REC/Stop and an AUTO toggle.
- **Stream preview** in mpv / VLC / ffplay, or embedded in-app.
- **1–5 star ranks** with a rank filter, shared between the Recorder and the Watchlist.
- **Watchlist** — a view-only list with live online/offline status.
- **Linked identities** — link one person's accounts across platforms so their rank stays
  in sync and you are warned before double-recording them.
- **Audit log** of every add, remove and rank change, one JSON line each, at
  `%LOCALAPPDATA%\StreamingHub\streamers_audit.log`.
- **Config backups** — 3 rotating backups of the settings file, restored automatically if
  it is ever unreadable at startup rather than silently starting empty.
- **Browser extension** for Chromium and Firefox — one-click add from a channel page,
  star rating from the popup, and live toolbar badges.
- **Telegram upload pipeline** (optional) — converts finished recordings and uploads them
  to a group/topic.
- **Local control API on port 5300** plus the `shub_ctl.py` CLI, for scripting and
  chat-bot control.
- Desktop notifications, system tray, activity log and dropped-segment warnings.

### Notes on platform behaviour
- **Twitch** resolves through the GQL `PlaybackAccessToken` endpoint to a `usher` master
  playlist — no account or API key. Some channels serve fMP4/CMAF and others MPEG-TS, so
  the container is detected from `#EXT-X-MAP` rather than assumed; Twitch defaults to
  `.mp4`, which muxes correctly either way. `#EXT-X-TWITCH-PREFETCH` low-latency hints are
  stripped, since they are not real segments and would duplicate data.
- **Kick** resolves through `kick.com/api/v2/channels/<slug>` using plain `requests` — no
  browser or TLS-impersonation workaround is needed. `playback_url` remains populated
  while a channel is offline, so liveness is gated on `livestream.is_live`.
- **YouTube** resolves with `yt-dlp` used as a library, never as a downloader. YouTube
  publishes roughly a 4-hour DVR window (~2880 segments) where the other platforms publish
  10–15, so the relay anchors to the live edge instead of downloading hours of backlog.
  Channel handles and `UC...` ids are case-sensitive and are never lowercased.
