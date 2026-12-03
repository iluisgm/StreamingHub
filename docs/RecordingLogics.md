# Recording internals

The deep reference for how StreamingHub turns a channel name into a playable file.
Written so another engineer can pick the pipeline up cold.

Every fact about platform behaviour below was verified against the live services on
2026-07-29, not inferred from documentation.

---

## The pipeline in one line

```
resolver (channel name → manifest URL) → hls_relay (127.0.0.1) → ffmpeg -c copy → file
```

The division of labour matters: **a resolver never downloads anything.** It returns an
HLS master-playlist URL and nothing else. The relay owns every byte. This is what keeps
prefetching, quality pinning and bandwidth metering working uniformly across platforms
instead of being reimplemented per site — and it is why `yt-dlp` is imported as a library
for YouTube rather than invoked as a downloader.

---

## Resolver contract

Each of `twitch.py`, `kick.py`, `youtube.py` exposes exactly:

```python
def is_live(username: str) -> Optional[bool]
def get_stream_url(username: str, max_retries: int = 1) -> Optional[str]
def parse_username(raw: str) -> Optional[str]
```

### The tri-state `is_live` is the important part

| Return | Meaning | Monitor behaviour |
|---|---|---|
| `True` | live now | start recording |
| `False` | confirmed offline | keep polling |
| `None` | **the check failed** | keep polling, do not treat as offline |

Collapsing `None` into `False` is the single easiest way to break this app: a channel
whose check errored (network blip, extractor breakage, rate limit) would be recorded as
offline, and a transient failure at the wrong moment silently loses a broadcast. Every
resolver distinguishes these three cases deliberately.

`recorder.py` dispatches on the site key (`twitch` / `kick` / `youtube`) and never
imports a platform module directly at module scope.

---

## Twitch

**Resolve:** POST `https://gql.twitch.tv/gql` with header
`Client-ID: kimne78kx3ncx6brgo4mv6wki5h1ko` — the public client id the site's own web
player uses. No account, no registered application, no API key.

Persisted query `PlaybackAccessToken`, sha256
`0828119ded1c13477966434e15800ff57ddacf13ba1911c129dc2200705b0712`, variables
`{isLive: true, login: <user>, isVod: false, vodID: "", playerType: "site"}`.

The response gives `{value, signature}`, which build the usher URL:

```
https://usher.ttvnw.net/api/channel/hls/<user>.m3u8
  ?client_id=…&token=…&sig=…&allow_source=true&allow_audio_only=true
  &fast_bread=true&player=twitchweb
```

**Liveness:** usher returns **HTTP 404** when the channel is offline. That is the cheap,
reliable check — cheaper and more reliable than scraping the channel page. A null
`streamPlaybackAccessToken` means the channel does not exist or is banned, which is
distinct from offline and logged as such.

**Token lifetime:** the token JSON carries `expires`, roughly 20 minutes out. This does
*not* cap recording length — the variant playlist URL returned by usher contains no token,
so a session keeps working long after the access token would have expired. Re-resolve only
if the relay starts seeing 403s.

### Three Twitch-specific playlist quirks

**Container varies per channel.** Some Twitch channels serve fMP4/CMAF (the media playlist
carries `#EXT-X-MAP` pointing at an init segment); others serve plain MPEG-TS. Both were
observed on the same day across different channels. So the container is **detected, not
assumed**: `hls_relay.stream_container(label)` reports `"mp4"` / `"ts"` / `None` based on
whether `#EXT-X-MAP` was seen, and `recorder.detect_container()` prefers that observation.

Because the relay only sees a playlist once ffmpeg starts pulling, the first part of a
fresh recording usually falls back to the per-platform default. Twitch defaults to `.mp4`,
which is the safe direction: ffmpeg remuxes TS into MP4 without complaint, whereas fMP4
into a `.ts` container fails.

**`#EXT-X-TWITCH-PREFETCH`.** Twitch's low-latency hint lines carry URIs for segments still
being written. They are not normal segments — recording them duplicates data that arrives
moments later in a regular `#EXTINF` entry. The relay strips them alongside the standard
LL-HLS tags (`_LL_TAGS` in `hls_relay.py`).

**Ads are stitched into the stream itself.** See the next section — this is the one that
decides whether a Twitch recording contains the broadcast or a purple slate.

### Stitched ads (`_filter_twitch_ads`)

Twitch splices its ads into the HLS stream server-side. An ad break is not a separate URL a
player can skip; it is ordinary segments in the ordinary media playlist. **Every new
anonymous playback session gets a ~30 s preroll**, so without filtering the first half
minute of *every* Twitch recording is the purple "Commercial break in progress" slate, and
each midroll lands in the middle of the file.

There is no request-side opt-out. `PlaybackAccessToken` was tested with `playerType` set to
`site`, `embed`, `autoplay`, `picture-by-picture` and `thunderdome` — all five return
`hide_ads=False, server_ads=True`, and the token is signed, so it cannot be edited. The ads
are therefore removed in the relay, in the playlist.

What the markers look like:

```
#EXT-X-DATERANGE:ID="stitched-ad-…",CLASS="twitch-stitched-ad",DURATION=30.235,
                 X-TV-TWITCH-AD-ROLL-TYPE="PREROLL",X-TV-TWITCH-AD-POD-LENGTH="1",…
#EXT-X-DISCONTINUITY
#EXTINF:2.000,Amazon|2474283100494      ← ad: the title is the ad's creative id
#EXTINF:2.000,live                      ← broadcast: the title is "live"
```

The **`#EXTINF` title** is the discriminator. The `CLASS="twitch-stitched-ad"` DATERANGE is
the safety gate: filtering only arms for a rendition once one has actually been seen, and a
playlist where nothing is titled `live` but no ad marker is present is passed through
untouched. If Twitch ever changes the title convention the filter degrades to a no-op
instead of discarding the whole broadcast.

Five things this has to get right, each of which fails silently if skipped:

- **`#EXT-X-MEDIA-SEQUENCE` is recomputed.** ffmpeg's HLS demuxer tracks position by
  sequence number; passing upstream's through after dropping segments makes it skip or
  refetch. Numbers are assigned per rendition, once per segment URL, anchored on a URL
  already numbered so a given segment keeps one number for the life of the recording. Once
  a rendition has been renumbered it *stays* renumbered — the ad segments scroll out of the
  window a minute or so after the break, and reverting to upstream's numbering at that
  point would snap it from ours (0, 1, 2…) to Twitch's (113, 114…) mid-recording.
- **`#EXT-X-MAP` follows its own segments.** On an fMP4 channel the ad pod has its own init
  segment and the broadcast gets a *second* one after the next discontinuity. Emitting the
  ad's `#EXT-X-MAP` for live segments hands ffmpeg the wrong init section — a recording
  that is broken with no error anywhere.
- **The container is latched from live segments only.** An ad-only playlist filters down to
  zero segments, so `_track_media_playlist` never reaches the `#EXT-X-MAP` latch. Latching
  "MPEG-TS" off a preroll on a channel that actually streams fMP4 would write the recording
  into `.ts` and produce an unplayable file.
- **A zero-segment playlist must never be served.** ffmpeg exits in well under a second on
  one ("Empty segment" → "Output file does not contain any stream"), and at the start of a
  fresh session *every* segment in the window is preroll. So when filtering leaves nothing,
  the relay **holds the playlist request open** (`_AD_HOLD_MAX`, 120 s) and re-polls
  upstream until real content appears. ffmpeg is launched with no `-rw_timeout`/`-timeout`,
  so it simply waits. Only a fully ad-filled window holds — during a midroll the earlier
  live segments are still in the window. If the hold times out, the *unfiltered* playlist
  is served: a recording that opens with an ad tail is recoverable, one that never starts
  is not.
- **The gap is marked, not bridged.** A dropped ad leaves a real hole in the timeline, so an
  `#EXT-X-DISCONTINUITY` is guaranteed at the boundary. Nothing is inserted to fill it, and
  the content that played during the ad is genuinely gone — that is the intended outcome.

**Companion change in the recorder.** `_check_stall` hard-kills ffmpeg after 60 s without
the output file growing. A filtered ad break means zero bytes for its full length, and
`X-TV-TWITCH-AD-POD-LENGTH` can be greater than 1, so without this the fix would be worse
than the bug — Twitch recordings that never start. `hls_relay.ads_active(label)` reports
whether the **newest** segment in the window is an ad (not merely that the playlist
contains ads — spent ad segments linger for a minute afterwards), and while that is true
the stall clock is pushed forward instead of firing. The allowance is bounded by
`AD_GRACE_MAX` (300 s per break, refilled the moment the file grows) and `ads_active` goes
false within `_AD_ACTIVE_WINDOW` (25 s) of the playlist no longer being refreshed — which
is exactly what a genuinely hung connection looks like, so that guard still works.

**Preview and Player tiles opt out** (`wrap(..., hold_ads=False)`, set in `app.py`'s preview
path). Those consumers are hls.js, whose default manifest/level timeout is 10 s — well
under the ~30 s a preroll runs — so holding the request would not give an ad-free preview,
it would give one that never loads. Measured on a live channel: the held path returns the
first media playlist in 30.8 s, the opted-out path in 0.9 s. Previews are throwaway, so
they show the ad and start immediately, exactly like twitch.tv; only recordings are worth
waiting for. The flag rides the wrapped URL as `h=0` and **must propagate into rewritten
child URLs** — a master fetched with `h=0` whose media-playlist URIs lost the flag would
park on the very next request.

Kick and YouTube are untouched: the filter is gated on the relay's `mode`.

---

## Kick

**Resolve:** GET `https://kick.com/api/v2/channels/<slug>` with an ordinary desktop
User-Agent. **Plain `requests` passes Cloudflare** — verified against multiple channels.
No `curl_cffi`, no TLS-fingerprint impersonation, no headless browser. Don't add one
speculatively.

The response gives `playback_url` (an Amazon IVS master playlist) and `livestream`.

**The trap:** `playback_url` stays populated when the channel is *offline*. Gating on its
presence would report every known channel as live forever. Liveness is gated solely on
`livestream` being a non-null object with `is_live` true.

**404 handling:** a nonexistent channel returns HTTP 404 whose body is **valid JSON**
(`{"error":"Not Found",…}`). A "catch JSONDecodeError → check failed" strategy therefore
never fires on it. The resolver checks the status code before parsing: 404 → `False`
(confirmed absent), other non-200 → `None`, non-JSON body → `None`.

Segments are MPEG-TS with no `#EXT-X-MAP`, so Kick needs none of Twitch's fMP4 handling.
The IVS master URL carries a JWT with an `exp` claim roughly 6 hours out; variant playlists
carry their own auth, so ordinary sessions are unaffected.

---

## YouTube

**Resolve:** `yt_dlp.YoutubeDL(...).extract_info(f"https://www.youtube.com/@{handle}/live",
download=False)` → `is_live`, `id` (the current live video id) and `manifest_url` (the HLS
master playlist). Return `manifest_url`.

**Store the handle, never a video id.** The id changes with every broadcast, so a stored
watch URL resolves to a stale or deleted video.

**A pasted video/live link still names a channel.** `channel_from_video_url()` accepts
`watch?v=…`, `youtu.be/…`, `/live/…` and `/shorts/…`, extracts the video id as a string
(no network), and asks yt-dlp — `extract_info(..., process=False)`, which skips format
enumeration and still fills the channel fields — who published it. It returns the
**handle**, not the `UC…` id: the recorder lowercases every stored streamer name
(`recorder.add_streamer`), and a lowercased channel id matches no channel, so such a row
polls check-failed forever. Handles are case-insensitive and survive that intact. The call
blocks (~2 s) and is bounded by a timeout, so it is only made from `parse_streamer_input`
under the explicit `resolve_video=True` opt-in, and only from threads that are not the UI
or task loop.

**Never guess a name from a URL path.** When the host is one of ours and that site's own
`parse_username()` returns None, it has already decided the URL is not a channel;
`parse_streamer_input` returns an empty name so the caller can show an error. Falling back
to the first path segment is how `youtube.com/watch?v=…` once became a streamer named
`watch`, permanently offline, and it would equally produce `videos` or `directory` from
Twitch URLs. The bare-first-segment fallback applies only to input with no recognised
domain.

**Case sensitivity.** YouTube handles and `UC…` channel ids are case-sensitive.
`parse_streamer_input` deliberately does not lowercase YouTube input, unlike Twitch and
Kick logins. A blanket `.lower()` silently breaks every channel-id-based entry — which is
exactly what the recorder's own `.lower()` does to a `UC…` entry today, and the reason
video-link resolution prefers handles.

**Offline vs failure.** A non-live channel makes `extract_info` raise `DownloadError`. The
resolver keys on the exception class (`yt_dlp.utils.UserNotLive`) rather than matching
message text, so an extractor breakage or network error surfaces as `None` (check failed)
instead of being misreported as offline.

**Cost.** `extract_info` is slow — measured at 1.7–3.0 s live, 0.7–0.8 s offline. At the
default 30 s poll interval across many channels this dominates. A 20 s single-flight cache
keyed by handle means a status check followed immediately by a stream-url fetch pays the
cost once.

**The DVR window — the most important relay consequence.** YouTube's media playlist lists
roughly **2880 segments at 5 s each: a 4-hour window**, where Twitch and Kick publish
10–15. See below.

---

## The relay (`hls_relay.py`)

ffmpeg is pointed at `http://127.0.0.1:<port>/…` and never at a CDN. The relay:

1. **Prefetches segments in parallel.** ffmpeg's HLS demuxer fetches strictly serially; if
   a segment download exceeds the segment duration, the demuxer falls behind and segments
   expire from the live window — the 1–2 s jumps you hear about. The relay parses each
   media playlist, knows the upcoming URLs before ffmpeg asks, and fetches them across 64
   shared workers into an in-memory cache. Workers are shared by *all* streams: at N
   concurrent recordings the pool must sustain ~N/2 downloads per second.
2. **Pins the highest variant** within the quality cap on the master playlist, so quality
   cannot silently change mid-recording.
3. **Rewrites every URI** — segments, `EXT-X-MAP`, `EXT-X-MEDIA` — back through itself.
4. **Counts every upstream byte** for the bandwidth meter.
5. **Detects expired segments** (present in a previous refresh, gone before being fetched)
   and reports them as gaps.

### Live-edge anchoring

Naively prefetching every segment in a playlist works fine at 10–15 segments and is a
disaster at 2880: the recording would download four hours of backlog before reaching live.

`_track_media_playlist` therefore only ever considers the part of the playlist at or after
where it left off:

- **First refresh** — keep only the newest `_LIVE_EDGE_SEGMENTS` (4). Anything older is
  logged and skipped.
- **Later refreshes** — resume immediately after the last segment seen. Segment URLs are
  stable across refreshes (measured: 2878/2880 identical over an 8 s gap), so this is an
  exact resume, not an approximation.
- **Fallback** — if the last-seen segment has scrolled out of the window entirely (a long
  stall), re-anchor to the live edge rather than downloading everything in between. This
  degrades gracefully: it can lose a few seconds, never corrupt a file.

### Ad breaks

All three platforms emit `#EXT-X-DISCONTINUITY`, `#EXT-X-DATERANGE` and — on YouTube —
`#EXT-X-CUEPOINT` around ad breaks, and YouTube emits discontinuities in normal operation.
On Kick and YouTube these markers are informational and nothing is dropped. The gap
detector counts only segments that vanished *without being fetched*, so a discontinuity
does not register as a dropped segment; otherwise the gap-warning toast would fire on
every ad break.

**Twitch is the exception**: its ads are stitched into the stream and are filtered out —
see [Stitched ads](#stitched-ads-_filter_twitch_ads). The filter runs *before*
`_track_media_playlist`, so dropped ad segments never enter the tracked segment list and
can never be reported as lost. Filtering deliberately produces a content gap; that gap is
not a dropped segment and must not be warned about.

---

## Output

| Platform | Segments | Container | ffmpeg flags |
|---|---|---|---|
| Twitch | fMP4 or TS (varies) | `.mp4` | `-c copy -movflags +faststart+frag_keyframe` |
| Kick | MPEG-TS | `.ts` | `-c copy` |
| YouTube | MPEG-TS | `.ts` | `-c copy` |

Filenames: `<TAG>_<streamer>_<YYYY-MM-DD_HH-MM-SS>[_partN].<ext>`, tags `TW` / `KK` / `YT`.

**File splitting** starts a new part at the configured size limit. `.ts` splits trivially.
`.mp4` must split on a fragment boundary — `+frag_keyframe` is what makes that possible.
If you change the ffmpeg flags for Twitch, verify a split part still plays before shipping;
this is the one place where a plausible-looking change produces a file that opens but
stalls partway.

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Recording starts hours behind live | Live-edge anchoring bypassed — check `_LIVE_EDGE_SEGMENTS` and that `st["last"]` is being updated |
| Twitch file won't play / no video | fMP4 recorded into `.ts`, or the `EXT-X-MAP` init segment never reached ffmpeg |
| Duplicated frames on Twitch | `#EXT-X-TWITCH-PREFETCH` not being stripped |
| Every Kick channel shows online | Liveness gated on `playback_url` instead of `livestream.is_live` |
| A channel silently stops being watched | A resolver returned `False` where it meant `None` |
| YouTube channel never resolves | Handle lowercased, or a `UC…` id lowercased |
| Constant dropped-segment warnings | Ad-break discontinuities being counted as gaps |
| Twitch recording is the purple "Commercial break in progress" slate | Stitched-ad filter not armed — check `mode == "twitch"` reaches the relay and that `CLASS="twitch-stitched-ad"` still appears in the playlist |
| Twitch recording never starts, ffmpeg exits at once | A zero-segment playlist was served — the ad hold in `_twitch_ad_filter` is not engaging |
| Twitch recording killed ~60 s in, before any content | `ads_active` not reported — `_check_stall`'s ad grace never applies and the preroll looks like a stall |
| Twitch recording skips or refetches after an ad break | `#EXT-X-MEDIA-SEQUENCE` reverted to upstream's numbering once the ad segments scrolled out |
| Gradual quality drop mid-recording | Variant pinning not applied to that master playlist |
