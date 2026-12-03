"""
hls_relay.py — local HTTP relay for live-stream HLS.

ffmpeg never talks to a CDN directly. Every recording is pulled through this
relay on 127.0.0.1 (plain HTTP), which exists for four reasons:

1. **Reliability.** Live CDN edges reset ffmpeg's TLS connections mid-segment
   (ffmpeg/Schannel "The specified session has been invalidated", error
   -10054), truncating segments and corrupting recordings. Python's requests
   stack re-fetches the same segments reliably.
2. **Parallel prefetch.** Segments are downloaded ahead of ffmpeg by a shared
   worker pool into an in-memory cache, so ffmpeg is served instantly and
   never falls behind the live window — the cause of 1-2 s timestamp jumps
   when many streams record at once.
3. **Quality pinning.** Master playlists are rewritten down to a single
   variant (the highest bitrate within the configured cap), so a stream can
   never silently drop to a lower resolution mid-recording.
4. **Metering.** Every upstream byte is counted, feeding the bandwidth meter.

Playlists are rewritten so every URI (segments, EXT-X-MAP, EXT-X-MEDIA,
EXT-X-PART) also goes through the relay.

A per-stream `mode` (carried in each wrapped URL) selects the playlist
transform. Every platform gets the standard transform, which strips LL-HLS
partial-segment tags — including Twitch's proprietary EXT-X-TWITCH-PREFETCH.
Twitch additionally gets the stitched-ad filter (see below); `mode` is what
keeps that Twitch-only.

Platform notes that matter here:
  * Twitch serves fMP4/CMAF on some channels and plain MPEG-TS on others. When
    it is fMP4 the media playlist carries #EXT-X-MAP, and that init segment
    must reach ffmpeg before any media segment or the output is unplayable. It
    is rewritten through the relay like any other URI.
  * YouTube publishes a ~4 h DVR window (~2880 segments). See the live-edge
    logic in _track_media_playlist — starting at index 0 would download hours
    of backlog before reaching live.
  * Ad breaks produce #EXT-X-DISCONTINUITY / #EXT-X-DATERANGE / #EXT-X-CUEPOINT.
    On Kick and YouTube these are informational and must not register as
    dropped segments, or the gap warning fires constantly.
  * **Twitch server-side-stitches its ads into the stream itself.** Every new
    anonymous playback session starts with a ~30 s PREROLL, and midrolls land
    mid-broadcast; without filtering, that is what gets recorded (the purple
    "Commercial break in progress" slate). There is no request-side opt-out —
    every playerType returns server_ads=True and the token is signed — so the
    ads are removed here, in the playlist. See _filter_twitch_ads.
"""

import re
import logging
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

logger = logging.getLogger(__name__)

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_lock = threading.Lock()
_server: ThreadingHTTPServer | None = None
_port: int | None = None
_user_agent = _DEFAULT_UA
_session = requests.Session()
# All streams hit the same CDN host; the urllib3 default of 10 pooled
# connections per host forces fresh TLS handshakes under concurrent load.
# Sized to match the prefetch pool plus playlist/miss traffic so workers
# never block waiting for a free connection.
_adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=128)
_session.mount("https://", _adapter)
_session.mount("http://", _adapter)


# ── Bandwidth accounting ──────────────────────────────────────────────────────
# Every byte fetched upstream is counted here; the app polls bytes_downloaded()
# to drive the bandwidth meter.

_bytes_lock = threading.Lock()
_bytes_total = 0


def _count(n: int):
    global _bytes_total
    with _bytes_lock:
        _bytes_total += n


def bytes_downloaded() -> int:
    """Total bytes fetched from upstream CDNs since process start."""
    with _bytes_lock:
        return _bytes_total


# ── Segment prefetch cache ────────────────────────────────────────────────────
# ffmpeg's hls demuxer downloads segments one at a time; if a download takes
# longer than the segment duration the demuxer falls permanently behind and
# segments expire from the live window (1.6 s × N jumps in the output). The
# relay already rewrites every media playlist, so it knows upcoming segment
# URLs before ffmpeg asks: fetch them in parallel into a small in-memory
# cache and serve ffmpeg's requests instantly, letting slow streams catch up.

# Workers are shared by ALL active streams. A live segment is ~2 s, so with
# N streams the pool must complete ~N/2 downloads per second; a slow segment
# holds a worker for several seconds. 16 workers starved out around ~10-15
# concurrent recordings, making every stream lose segments at once.
_PREFETCH_WORKERS = 64
_CACHE_MAX_BYTES = 768 * 1024 * 1024   # hard cap; beyond it, fall back to miss path

# How many segments back from the live edge to start a fresh recording.
# Platforms differ enormously in how much DVR they publish in the media
# playlist (Twitch ~14 segments, YouTube ~2880 = 4 h), so the relay anchors to
# the newest few rather than trusting the playlist length. Big enough that
# ffmpeg has an immediate buffer, small enough that recording starts at "now".
_LIVE_EDGE_SEGMENTS = 4

# Fallback playlist transform / Referer bucket when a wrapped URL carries no
# explicit mode. Every supported platform uses the same standard transform.
_DEFAULT_MODE = "twitch"

# Substrings that identify a "broadcast ended, CDN still serving filler"
# playlist. Empty: no currently supported platform does this. See _advert_cb.
_FILLER_MARKERS: tuple[str, ...] = ()
_ENTRY_TTL = 90.0                      # s: drop fetched segments never requested
_FETCHED_TTL = 600.0                   # s: how long to remember served URLs

_executor = ThreadPoolExecutor(max_workers=_PREFETCH_WORKERS,
                               thread_name_prefix="relay-prefetch")
_state_lock = threading.Lock()
_cache: dict[str, "_Entry"] = {}       # upstream URL → in-flight/ready segment
_cache_bytes = 0                       # running total of cached payload bytes
                                       # (counted on successful fetch, subtracted
                                       # on pop — replaces summing the whole
                                       # cache under the lock per refresh)
_fetched: dict[str, float] = {}        # upstream URL → ts of successful fetch
_streams: dict[str, dict] = {}         # rendition key → {"segs": [...], "dur": avg}
_containers: dict[str, bool] = {}      # stream label → saw #EXT-X-MAP (fMP4)

# ── Twitch stitched-ad filter state (see _filter_twitch_ads) ─────────────────
# Kept in dicts of their own rather than inside _streams: _track_media_playlist
# uses `key not in _streams` to mean "first ever sight of this rendition", and
# the filter runs BEFORE tracking — writing to _streams here would make every
# stream look like it had already been seen and break live-edge anchoring.
_ad_state: dict[str, dict] = {}        # rendition key → {armed, live_seen, ts}
_ad_seq:   dict[str, dict] = {}        # rendition key → {n, urls, ts}
_ad_active: dict[str, float] = {}      # stream label → ts ads were last filtered
_AD_STATE_TTL = 900.0                  # s: janitor drops idle filter state

# Called as fn(stream_label, missed_segments, est_seconds_lost) whenever
# segments expire from the live playlist before they could be downloaded.
_gap_cb = None
_last_cap_warn = 0.0

# Called as fn(stream_label) → max variant height in pixels (0 = unlimited)
# when a master playlist is fetched; lets the app cap stream quality globally
# or per streamer. Applies when a recording (re)starts, not mid-stream.
_quality_cb = None


def set_gap_callback(fn):
    global _gap_cb
    _gap_cb = fn


def stream_container(label: str) -> str | None:
    """"mp4" | "ts" for a stream the relay has already seen, else None.

    Decided by whether the media playlist carries #EXT-X-MAP (an fMP4/CMAF
    init segment). This is NOT a per-platform constant: Twitch serves fMP4 on
    some channels and plain MPEG-TS on others, so the container has to be
    observed rather than assumed.

    Observed from LIVE segments only. Twitch's stitched ads are filtered out
    before the playlist is tracked (see _filter_twitch_ads), and an ad-only
    playlist reduces to zero segments, so _track_media_playlist never reaches
    the latch. That matters: an ad pod's container need not match the
    broadcast's, and latching "MPEG-TS" off a preroll on a channel that
    actually streams fMP4 would write the recording into .ts and produce a
    broken file with no error anywhere.

    Returns None until the relay has fetched a media playlist for `label` —
    the normal case at the very start of a recording, since nothing is fetched
    until ffmpeg begins pulling. Callers fall back to a per-platform default.
    """
    with _state_lock:
        if label not in _containers:
            return None
        return "mp4" if _containers[label] else "ts"


def set_quality_callback(fn):
    global _quality_cb
    _quality_cb = fn


# Called as fn(stream_label) when a playlist that was live turns into a filler
# / placeholder loop — i.e. the broadcast ended but the CDN keeps serving
# segments. Lets the recorder stop immediately instead of recording filler
# forever (the file keeps growing, so the stall detector never triggers).
#
# No current platform needs this: Twitch and Kick stop serving the playlist
# outright when a broadcast ends, and YouTube's ad breaks are marked with
# standard EXT-X-CUEPOINT / EXT-X-DATERANGE rather than a filler loop. The
# hook is kept because it is cheap and the failure it guards against (an
# unbounded recording of nothing) is expensive.
_advert_cb = None


def set_advert_callback(fn):
    global _advert_cb
    _advert_cb = fn


class _Entry:
    __slots__ = ("event", "data", "ctype", "status", "ts", "error")

    def __init__(self):
        self.event = threading.Event()
        self.data = b""
        self.ctype = "application/octet-stream"
        self.status = 200
        self.ts = time.monotonic()
        self.error = False


def _prefetch_one(url: str, mode: str, entry: _Entry):
    global _cache_bytes
    try:
        # Tight budget: a live segment only exists for ~10-20 s, and a worker
        # stuck on one stalled download starves every other stream. Better to
        # fail fast and let the next playlist refresh retry.
        r = _fetch(url, mode, tries=2, timeout=(5, 10))
        entry.data = r.content
        entry.status = r.status_code
        entry.ctype = r.headers.get("Content-Type", "application/octet-stream")
        _count(len(entry.data))
        if 200 <= r.status_code < 300:
            with _state_lock:
                _fetched[url] = time.monotonic()
                if _cache.get(url) is entry:
                    _cache_bytes += len(entry.data)
        else:
            entry.error = True
    except Exception:
        entry.error = True
    finally:
        entry.ts = time.monotonic()
        entry.event.set()
        if entry.error:
            # Drop failed entries so the next playlist refresh retries them.
            # (Never counted into _cache_bytes — only the success path adds.)
            with _state_lock:
                _cache.pop(url, None)


def _stream_key(label: str, base_url: str) -> str:
    """Per-rendition tracking key. One label can front several media playlists
    (video + a separate audio rendition), each with its own segment list and
    live-edge position, so the playlist URL is part of the key."""
    return f"{label or ''}|{urllib.parse.urlparse(base_url).path}"


def _track_media_playlist(text: str, base_url: str, mode: str, key: str,
                          label: str = ""):
    """Scan a media playlist: prefetch every segment not yet handled, detect
    segments that expired before we could fetch them, and prune the cache."""
    segs, durs = [], []
    last_dur = 0.0
    has_map = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#EXT-X-MAP"):
            has_map = True      # fMP4/CMAF init segment → mux into .mp4
        if s.startswith("#EXTINF"):
            try:
                last_dur = float(s.split(":", 1)[1].split(",")[0])
            except (ValueError, IndexError):
                last_dur = 0.0
        elif s and not s.startswith("#"):
            segs.append(urllib.parse.urljoin(base_url, s))
            durs.append(last_dur)
    if not segs:
        return  # master playlist or empty — nothing to do
    known = [d for d in durs if d > 0]
    avg = (sum(known) / len(known)) if known else 2.0

    now = time.monotonic()
    submit, missed = [], 0
    with _state_lock:
        first_sight = key not in _streams
        st = _streams.setdefault(key, {"segs": []})

        # ── LIVE-EDGE WINDOW ────────────────────────────────────────────────
        # Some platforms publish a huge DVR window in the media playlist:
        # YouTube serves ~2880 segments (4 h at 5 s each) where the sources
        # this relay was originally built for published 5-15. Prefetching the
        # whole list would download hours of backlog before ever reaching the
        # live edge, so we only ever consider the part of the playlist at or
        # after where we left off.
        #
        # First refresh  → keep just the newest _LIVE_EDGE_SEGMENTS.
        # Later refreshes → resume immediately after the last segment we saw.
        #                   If that segment has scrolled out of the playlist we
        #                   have fallen behind the DVR window entirely, so we
        #                   re-anchor to the live edge rather than trying to
        #                   download everything in between.
        prev_last = st.get("last")
        if first_sight or prev_last is None:
            if len(segs) > _LIVE_EDGE_SEGMENTS:
                dropped = len(segs) - _LIVE_EDGE_SEGMENTS
                segs, durs = segs[-_LIVE_EDGE_SEGMENTS:], durs[-_LIVE_EDGE_SEGMENTS:]
                logger.info(
                    "[relay] %s: starting at live edge — skipped %d backlog "
                    "segment(s) (~%.0f min of DVR)",
                    label or key, dropped, dropped * avg / 60)
        elif prev_last in segs:
            cut = segs.index(prev_last) + 1
            segs, durs = segs[cut:], durs[cut:]
        elif len(segs) > _LIVE_EDGE_SEGMENTS:
            # Fell out of the window (long stall, or a discontinuity rewrote
            # the list). Re-anchor instead of fetching the whole backlog.
            logger.warning(
                "[relay] %s: last seen segment is no longer in the playlist — "
                "re-anchoring to the live edge", label or key)
            segs, durs = segs[-_LIVE_EDGE_SEGMENTS:], durs[-_LIVE_EDGE_SEGMENTS:]

        if not segs:
            st["dur"] = avg
            return  # playlist hasn't advanced since the last refresh

        new = set(segs)
        # A URL from the previous refresh that vanished without ever being
        # fetched (no cache entry, not in _fetched) expired upstream → gap.
        for u in st["segs"]:
            if u not in new and u not in _fetched and u not in _cache:
                missed += 1
        st["segs"] = segs
        st["last"] = segs[-1]
        st["dur"] = avg
        # Remember the segment format so the recorder can pick a container it
        # can actually mux into. Sticky once observed: a mid-stream ad break
        # can briefly rewrite the playlist, and flipping container mid-file
        # would corrupt the recording.
        if "fmp4" not in st:
            st["fmp4"] = has_map
        # The recorder asks about the stream by label, so record the container
        # there too. Video is what determines the mux target; a separate audio
        # rendition must not flip it.
        if label and (label not in _containers or has_map):
            _containers[label] = has_map

        # _cache_bytes is maintained incrementally; expired entries are pruned
        # by the janitor thread — no O(cache) work under the lock per refresh.
        if _cache_bytes < _CACHE_MAX_BYTES:
            for u in segs:
                if u not in _cache and u not in _fetched:
                    e = _Entry()
                    _cache[u] = e
                    submit.append((u, e))
        else:
            global _last_cap_warn
            if now - _last_cap_warn > 30:
                _last_cap_warn = now
                logger.warning(
                    "relay prefetch cache full (%d MB, %d entries) — "
                    "prefetch suspended, streams will fall behind",
                    _cache_bytes // (1024 * 1024), len(_cache))
    for u, e in submit:
        _executor.submit(_prefetch_one, u, mode, e)
    if missed and _gap_cb:
        try:
            # Report the user-facing label, not the internal rendition key.
            _gap_cb(label or key, missed, missed * avg)
        except Exception:
            pass


def _janitor_loop():
    """Prune expired cache entries / fetched-URL records on a fixed cadence.
    Pruning used to happen only inside playlist refreshes — O(cache) work
    under the state lock on every refresh, and once all recordings stopped
    (no more refreshes) the full cache stayed in RAM indefinitely."""
    global _cache_bytes
    while True:
        time.sleep(15)
        now = time.monotonic()
        with _state_lock:
            for u, e in list(_cache.items()):
                if e.event.is_set() and now - e.ts > _ENTRY_TTL:
                    _cache.pop(u, None)
                    if not e.error:
                        _cache_bytes -= len(e.data)
            for u, t in list(_fetched.items()):
                if now - t > _FETCHED_TTL:
                    _fetched.pop(u, None)
            # Twitch ad-filter state: one entry per rendition/label, dropped
            # once the stream stops being refreshed. Pruned on its own
            # timestamp — its lifetime is not the same as _streams'.
            for d in (_ad_state, _ad_seq):
                for k, v in list(d.items()):
                    if now - v.get("ts", 0.0) > _AD_STATE_TTL:
                        d.pop(k, None)
            for lbl, t in list(_ad_active.items()):
                if now - t > _AD_STATE_TTL:
                    _ad_active.pop(lbl, None)


# Some CDNs reject segment requests that arrive without a matching Referer.
# Kick's IVS edges and YouTube's googlevideo edges are happy without one, but
# sending the platform's own origin costs nothing and avoids a class of 403.
_REFERERS = {
    "twitch":  "https://www.twitch.tv/",
    "kick":    "https://kick.com/",
    "youtube": "https://www.youtube.com/",
}


def _headers(mode: str) -> dict:
    headers = {"User-Agent": _user_agent}
    ref = _REFERERS.get(mode)
    if ref:
        headers["Referer"] = ref
        headers["Origin"] = ref.rstrip("/")
    return headers


def _fetch(url: str, mode: str = _DEFAULT_MODE, tries: int = 3,
           timeout=20) -> requests.Response:
    headers = _headers(mode)
    last_exc = None
    for _ in range(tries):
        try:
            return _session.get(url, timeout=timeout, headers=headers)
        except requests.RequestException as exc:
            last_exc = exc
    raise last_exc


def _wrap_url(url: str, mode: str = _DEFAULT_MODE, label: str = "",
              hold_ads: bool = True) -> str:
    # ffmpeg's hls demuxer whitelists segment URLs by *path* extension. Keep
    # .m3u8 for playlists; normalize every other (segment/init) extension to
    # .m4s — a universally-whitelisted fragmented-MP4 extension — so odd
    # upstream extensions (e.g. a CDN serving .fmp4) aren't rejected.
    upath = urllib.parse.urlparse(url).path
    last = upath.rsplit("/", 1)[-1].lower()
    ext = ".m3u8" if last.endswith(".m3u8") else ".m4s"
    extra = f"&l={urllib.parse.quote(label, safe='')}" if label else ""
    if not hold_ads:
        extra += "&h=0"
    return (
        f"http://127.0.0.1:{_port}/p{ext}"
        f"?m={mode}{extra}&u={urllib.parse.quote(url, safe='')}"
    )


# LL-HLS-only tags: stripped so ffmpeg records full segments only and never
# mixes partial segments (which duplicate/overlap data) into the output.
#
# EXT-X-TWITCH-PREFETCH is Twitch's proprietary low-latency hint: the URI on
# that line points at a segment that is still being written. It is NOT a normal
# segment — recording it duplicates data that arrives again moments later in a
# regular #EXTINF entry, so it is stripped exactly like the standard LL tags.
_LL_TAGS = (
    "#EXT-X-PART",          # also matches #EXT-X-PART-INF
    "#EXT-X-PRELOAD-HINT",
    "#EXT-X-RENDITION-REPORT",
    "#EXT-X-SERVER-CONTROL",
    "#EXT-X-TWITCH-PREFETCH",
)


def _select_highest_variant(text: str, max_height: int = 0) -> str:
    """For a master playlist, keep only the highest-BANDWIDTH video variant
    (and its referenced audio rendition) so ffmpeg can't fall back to a lower
    bitrate. With `max_height` set (e.g. 720), pick the highest-bandwidth
    variant whose RESOLUTION height is ≤ the cap; if every variant is above
    the cap, fall back to the smallest one so the stream still records.
    Media playlists (no EXT-X-STREAM-INF) pass through unchanged."""
    lines = text.splitlines()
    variants = []  # (line_index, bandwidth, height — 0 if no RESOLUTION attr)
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            m = re.search(r"BANDWIDTH=(\d+)", line)
            bw = int(m.group(1)) if m else 0
            r = re.search(r"RESOLUTION=\d+x(\d+)", line)
            h = int(r.group(1)) if r else 0
            variants.append((i, bw, h))
    if not variants:
        return text  # not a master playlist
    cands = variants
    if max_height > 0 and any(v[2] > 0 for v in variants):
        sized = [v for v in variants if v[2] > 0]
        cands = [v for v in sized if v[2] <= max_height] \
            or [min(sized, key=lambda v: v[2])]
    best_i = max(cands, key=lambda v: v[1])[0]
    inf = lines[best_i]
    url = lines[best_i + 1] if best_i + 1 < len(lines) else ""
    am = re.search(r'AUDIO="([^"]+)"', inf)
    audio_group = am.group(1) if am else None

    out = []
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF") or line.startswith("#EXT-X-MEDIA:"):
            continue  # drop all variant/rendition declarations; re-add chosen below
        s = line.strip()
        if s and not s.startswith("#"):
            continue  # drop variant URL lines
        out.append(line)
    # Re-add the chosen audio rendition (if any) then the chosen video variant.
    for line in lines:
        if line.startswith("#EXT-X-MEDIA:") and audio_group and \
                f'GROUP-ID="{audio_group}"' in line:
            out.append(line)
    out.append(inf)
    out.append(url)
    return "\n".join(out) + "\n"


# ── Twitch stitched-ad filter ────────────────────────────────────────────────
# Twitch splices its ads into the HLS stream server-side, so an ad break is not
# a separate URL the player can skip — it is ordinary segments in the ordinary
# media playlist. They are marked well enough to remove:
#
#   #EXT-X-DATERANGE:...,CLASS="twitch-stitched-ad",...,X-TV-TWITCH-AD-ROLL-TYPE="PREROLL"
#   #EXT-X-DISCONTINUITY
#   #EXTINF:2.000,Amazon|2474283100494     <-- ad: the title is the creative id
#   #EXTINF:2.000,live                     <-- real content: the title is "live"
#
# The EXTINF *title* is the discriminator (`live` = broadcast, anything else =
# ad). The CLASS="twitch-stitched-ad" DATERANGE is the safety gate: filtering
# only arms for a rendition once one has actually been seen, so if Twitch ever
# changes the title convention the filter degrades to a no-op instead of
# throwing the whole broadcast away.
_AD_DATERANGE_CLASS = 'CLASS="twitch-stitched-ad"'
# DATERANGE classes that describe the ad itself — dropped along with its
# segments. Everything else (twitch-session, twitch-stream-source, timestamp)
# is informational and rides along with whatever segment it precedes.
_AD_TAG_CLASSES = ("twitch-stitched-ad", "twitch-ad-quartile", "twitch-trigger")
_LIVE_TITLE = "live"

# Playlist-global tags: they belong to the header and are never attached to a
# particular segment, so they survive regardless of what gets dropped.
_PLAYLIST_HEADER_TAGS = (
    "#EXTM3U",
    "#EXT-X-VERSION",
    "#EXT-X-TARGETDURATION",
    "#EXT-X-MEDIA-SEQUENCE",
    "#EXT-X-DISCONTINUITY-SEQUENCE",
    "#EXT-X-PLAYLIST-TYPE",
    "#EXT-X-ALLOW-CACHE",
    "#EXT-X-INDEPENDENT-SEGMENTS",
    "#EXT-X-START",
    "#EXT-X-TWITCH-INFO",
    "#EXT-X-TWITCH-ELAPSED-SECS",
    "#EXT-X-TWITCH-TOTAL-SECS",
    "#EXT-X-TWITCH-LIVE-SEQUENCE",
)

# How long ads_active() keeps reporting True after the last filtered playlist.
# Long enough to span a few playlist refreshes, short enough that a genuinely
# hung ffmpeg (which stops reloading the playlist entirely) goes stale fast.
_AD_ACTIVE_WINDOW = 25.0


def ads_active(label: str, within: float = _AD_ACTIVE_WINDOW) -> bool:
    """True if the relay filtered Twitch ads for `label` in the last `within` s.

    The recorder's stall detector uses this: while ads are being filtered the
    output file legitimately does not grow, and hard-killing ffmpeg for that
    would turn the ad fix into "Twitch recordings never start". It goes False
    within seconds of the playlist no longer being refreshed, so a genuinely
    hung connection is still detected.
    """
    # Deliberately lock-free. Every access to _ad_active is a single-key get,
    # a single-key set, or the janitor's pop over a list() copy taken under
    # _state_lock — no read-modify-write anywhere, so the GIL is enough, and a
    # request thread must never block on the state lock just to timestamp this.
    ts = _ad_active.get(label)
    return ts is not None and (time.monotonic() - ts) < within


def _note_ad_activity(label: str):
    if label:
        _ad_active[label] = time.monotonic()          # see ads_active()


def _is_ad_title(title: str) -> bool:
    return title.strip().lower() != _LIVE_TITLE


def _is_ad_tag(line: str) -> bool:
    if not line.startswith("#EXT-X-DATERANGE"):
        return False
    return any(f'CLASS="{c}"' in line for c in _AD_TAG_CLASSES)


def _filter_twitch_ads(text: str, key: str,
                       label: str = "") -> tuple[str, int, int, bool]:
    """Strip Twitch's server-stitched ad segments from a media playlist.

    Returns (playlist_text, kept_segments, dropped_segments, ad_at_live_edge).
    Non-media playlists, unarmed renditions and ad-free playlists come back
    byte-for-byte unchanged with dropped == 0.

    `ad_at_live_edge` is True when the NEWEST segment in the window is an ad —
    i.e. upstream is producing ads right now, so no new content is arriving and
    a recording legitimately stops growing. It is not the same as "this
    playlist contained ads": the ad segments of a finished break linger in the
    window for a minute or so afterwards while real content streams past them,
    and treating that as an ad break in progress would leave the recorder's
    stall detector disarmed long after the ads were over.

    Three things this has to get right beyond "don't emit the URI":

    * **#EXT-X-MEDIA-SEQUENCE is recomputed.** ffmpeg's hls demuxer tracks its
      position by sequence number; passing the upstream number through after
      dropping segments makes it skip or refetch. Numbers are assigned per
      rendition, once per segment URL, and stay stable across refreshes.
    * **#EXT-X-MAP follows its own segments.** On an fMP4 channel the ad has
      its own init segment and the live content gets a second one after the
      next discontinuity. Emitting the ad's #EXT-X-MAP for live segments would
      hand ffmpeg the wrong init section — a recording that is broken with no
      error at all.
    * **The content gap is marked, not bridged.** A dropped ad leaves a real
      hole in the timeline, so an #EXT-X-DISCONTINUITY is guaranteed at the
      boundary. Nothing is inserted to fill it.
    """
    if "#EXTINF" not in text:
        return text, 0, 0, False               # master playlist / not media

    armed_now = _AD_DATERANGE_CLASS in text
    with _state_lock:
        st = _ad_state.setdefault(key, {"armed": False, "live_seen": False})
        st["ts"] = time.monotonic()
        if armed_now:
            st["armed"] = True
        armed, live_seen = st["armed"], st["live_seen"]
        # Once this rendition has been renumbered it must KEEP being renumbered,
        # even on refreshes with no ads left in them. Twitch's ad segments
        # scroll out of the window a minute or so after the break, and handing
        # ffmpeg the upstream #EXT-X-MEDIA-SEQUENCE again at that point snaps
        # the numbering from ours (0, 1, 2…) to Twitch's (113, 114…) under
        # segments ffmpeg has already placed — it then skips or refetches.
        renumbering = bool(_ad_seq.get(key, {}).get("urls"))
    if not armed:
        return text, 0, 0, False

    # ── Parse into header + per-segment records ─────────────────────────────
    # A record is (tags preceding the URI, #EXT-X-MAP in effect, URI, title).
    header: list[str] = []
    pending: list[str] = []
    records: list[tuple] = []
    trailing: list[str] = []
    cur_map = None
    seen_uri = False
    for raw in text.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith("#EXT-X-MAP"):
            cur_map = s                        # sticky until the next one
            continue
        if not seen_uri and s.startswith(_PLAYLIST_HEADER_TAGS):
            header.append(s)
            continue
        if s.startswith("#"):
            pending.append(s)
            continue
        seen_uri = True
        title = ""
        for t in pending:
            if t.startswith("#EXTINF") and "," in t:
                title = t.split(",", 1)[1]
        records.append((pending, cur_map, s, title))
        pending = []
    trailing = pending

    if not records:
        return text, 0, 0, False

    ads = [_is_ad_title(t) for _, _, _, t in records]
    n_ads = sum(ads)
    if not any(t for _, _, _, t in records):
        ads, n_ads = [False] * len(records), 0   # untitled EXTINFs: don't guess
    elif n_ads == len(records) and live_seen and not armed_now:
        # Every segment looks like an ad, yet this playlist carries no ad
        # marker at all and we have recorded real content from this rendition
        # before. Far more likely Twitch renamed the title than that the whole
        # window turned into ads — refuse to throw the broadcast away.
        logger.warning(
            "[relay] %s: no segment is titled 'live' but the playlist has no "
            "stitched-ad marker — not filtering", label or key)
        ads, n_ads = [False] * len(records), 0
    if not n_ads and not renumbering:
        # Nothing to drop and no numbering of ours to preserve: hand the
        # playlist back exactly as Twitch sent it.
        return text, len(records), 0, False

    kept_urls = [r[2] for r, is_ad in zip(records, ads) if not is_ad]

    # ── Sequence numbering ──────────────────────────────────────────────────
    # Anchor on the first kept URL we have already numbered, then number
    # contiguously from there so MEDIA-SEQUENCE and the implied numbers of the
    # segments after it always agree. If a previously numbered URL disagrees
    # with that anchor (re-anchor upstream, window rewrite) the map is thrown
    # away and renumbered forward — monotonic, never contradictory.
    with _state_lock:
        sq = _ad_seq.setdefault(key, {"n": 0, "urls": {}})
        sq["ts"] = time.monotonic()
        base = None
        for i, u in enumerate(kept_urls):
            prev = sq["urls"].get(u)
            if prev is not None:
                base = prev - i
                break
        if base is not None:
            for i, u in enumerate(kept_urls):
                prev = sq["urls"].get(u)
                if prev is not None and prev != base + i:
                    logger.warning(
                        "[relay] %s: filtered playlist lost sequence "
                        "continuity — re-anchoring", label or key)
                    base = None
                    break
        if base is None or base < 0:
            base = sq["n"]
        sq["urls"] = {u: base + i for i, u in enumerate(kept_urls)}
        sq["n"] = max(sq["n"], base + len(kept_urls))
        media_seq = base if kept_urls else sq["n"]
        if kept_urls:
            _ad_state[key]["live_seen"] = True

    # ── Rebuild ─────────────────────────────────────────────────────────────
    out = [h for h in header if not h.startswith("#EXT-X-MEDIA-SEQUENCE")]
    out.append(f"#EXT-X-MEDIA-SEQUENCE:{media_seq}")
    emitted_map = None
    prev_dropped = False
    for (tags, seg_map, uri, _title), is_ad in zip(records, ads):
        if is_ad:
            prev_dropped = True
            continue
        pre = [t for t in tags
               if not t.startswith("#EXTINF") and not _is_ad_tag(t)]
        inf = [t for t in tags if t.startswith("#EXTINF")]
        if prev_dropped and not any(
                t.startswith("#EXT-X-DISCONTINUITY") for t in pre):
            # Content resumes after a hole we made. Twitch normally marks the
            # boundary itself; if it doesn't, say so explicitly rather than let
            # ffmpeg splice across a timestamp jump.
            pre.insert(0, "#EXT-X-DISCONTINUITY")
        prev_dropped = False
        out.extend(pre)
        if seg_map and seg_map != emitted_map:
            out.append(seg_map)                # init section for THESE segments
            emitted_map = seg_map
        out.extend(inf)
        out.append(uri)
    out.extend(t for t in trailing if not _is_ad_tag(t))
    return "\n".join(out) + "\n", len(kept_urls), n_ads, ads[-1]


# Longest a playlist request is held open while every segment in the window is
# an ad. A preroll is ~30 s; X-TV-TWITCH-AD-POD-LENGTH can be >1, so allow for
# a multi-ad pod. ffmpeg is launched without -rw_timeout/-timeout, so it simply
# waits on the open request instead of being handed an empty playlist.
_AD_HOLD_MAX = 120.0
_AD_HOLD_POLL = 1.5                            # s between upstream re-polls


def _rewrite_playlist(text: str, base_url: str, mode: str = _DEFAULT_MODE,
                      label: str = "", hold_ads: bool = True) -> str:
    # Pin the highest-bitrate variant (within the quality cap, if any) on the
    # master playlist. Applies to every platform — all three serve standard
    # multi-variant master playlists.
    cap = 0
    if _quality_cb:
        try:
            cap = int(_quality_cb(label) or 0)
        except Exception:
            cap = 0
    text = _select_highest_variant(text, cap)
    # Kick off parallel segment prefetch (no-op for master playlists).
    #
    # The tracking key includes the playlist URL, not just the stream label: a
    # master playlist with a separate audio rendition yields TWO media
    # playlists under one label. Keyed by label alone they would overwrite each
    # other's live-edge position on every refresh — each seeing the other's
    # last segment as "missing" — which both forces a needless re-anchor and
    # makes the gap detector report phantom dropped segments.
    _track_media_playlist(text, base_url, mode,
                          _stream_key(label, base_url), label)
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
        elif s.startswith(_LL_TAGS):
            continue
        elif s.startswith("#"):
            out.append(
                re.sub(
                    r'URI="([^"]+)"',
                    lambda m: 'URI="%s"'
                    % _wrap_url(urllib.parse.urljoin(base_url, m.group(1)),
                                mode, label, hold_ads),
                    line,
                )
            )
        else:
            out.append(_wrap_url(urllib.parse.urljoin(base_url, s), mode, label,
                                 hold_ads))
    return "\n".join(out) + "\n"


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    # Default listen backlog is 5; with dozens of ffmpeg processes opening
    # connections to this one port, bursts overflow it and connections get
    # refused (ffmpeg "Error number -138").
    request_queue_size = 128

    def handle_error(self, request, client_address):
        pass  # ffmpeg resets idle keep-alive sockets; not an error for us


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence per-request console spam
        pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        target = qs.get("u", [None])[0]
        mode = qs.get("m", [_DEFAULT_MODE])[0]
        label = qs.get("l", [""])[0]
        # h=0 → never park this request waiting out an ad (see _twitch_ad_filter).
        hold_ads = qs.get("h", ["1"])[0] != "0"
        if not parsed.path.startswith("/p") or not target:
            self.send_error(404)
            return

        is_playlist = parsed.path.endswith(".m3u8")
        if not is_playlist:
            # Segment: usually already prefetched (or in flight) — serve from
            # cache so ffmpeg never waits on the upstream CDN.
            with _state_lock:
                entry = _cache.get(target)
            if entry is not None:
                entry.event.wait(timeout=30)
                if entry.event.is_set() and not entry.error:
                    global _cache_bytes
                    with _state_lock:
                        # ffmpeg fetches each URL once — drop after serving
                        if _cache.pop(target, None) is entry:
                            _cache_bytes -= len(entry.data)
                    self._send(entry.status, entry.ctype, entry.data)
                    return
            self._proxy_stream(target, mode)
            return

        try:
            r = _fetch(target, mode)
        except Exception:
            self.send_error(502)
            return
        _count(len(r.content))
        text = r.content.decode("utf-8", "replace")
        # A platform that swaps a live playlist for a filler loop when the
        # broadcast ends would be detected here and 404'd, so ffmpeg stops
        # instead of recording filler forever. See _advert_cb — no platform
        # currently supported needs it, so there is no marker to match on.
        if _FILLER_MARKERS and any(mk in text for mk in _FILLER_MARKERS):
            if _advert_cb:
                try:
                    _advert_cb(label)
                except Exception:
                    pass
            self.send_error(404)
            return
        if mode == "twitch":
            text = self._twitch_ad_filter(text, target, mode, label, hold_ads)
        body = _rewrite_playlist(text, target, mode, label,
                                 hold_ads).encode("utf-8")
        self._send(r.status_code, "application/vnd.apple.mpegurl", body)

    def _twitch_ad_filter(self, text: str, target: str, mode: str,
                          label: str, hold_ads: bool = True) -> str:
        """Remove Twitch's stitched ads, holding the request open if that would
        leave nothing at all to serve.

        ffmpeg exits the instant it is handed a media playlist with no
        segments ("Empty segment" → "Output file does not contain any stream",
        rc != 0, in well under a second), and at the start of a fresh session
        EVERY segment in the window is preroll ad. So rather than serve an
        empty playlist, the request is held and upstream re-polled until real
        content appears. Only a *fully* ad-filled window holds: during a
        midroll the earlier live segments are still in the window, so ffmpeg
        keeps getting a playlist and simply sees a gap.

        `hold_ads=False` (the preview and Player tiles, via `wrap`) skips that
        wait. Those consumers are hls.js, whose default manifest/level timeout
        is 10 s — well under the ~30 s a preroll runs — so parking the request
        does not buy an ad-free preview, it just makes the preview fail to
        load. They get the ads unfiltered and start playing immediately, the
        same as twitch.tv itself. Only recordings are worth waiting for.
        """
        # Opted-out consumers are a clean passthrough — the filter does not run
        # at all. Filtering only when it happens to leave something would (a)
        # switch the playlist's MEDIA-SEQUENCE basis from upstream's to ours at
        # the ad→live boundary, mid-playback, and (b) call _note_ad_activity()
        # on a label the RECORDER shares (both sides use "site:name"), so a
        # preview sitting on an ad would suppress the recorder's stall kill for
        # up to AD_GRACE_MAX on a genuinely hung recording.
        if not hold_ads:
            return text
        key = _stream_key(label, target)
        filtered, kept, dropped, ad_at_edge = _filter_twitch_ads(text, key, label)
        if ad_at_edge:
            _note_ad_activity(label)
        if kept or not dropped:
            return filtered
        logger.info("[relay] %s: Twitch ad break — holding the playlist until "
                    "live content resumes", label or key)
        started = time.monotonic()
        deadline = started + _AD_HOLD_MAX
        while time.monotonic() < deadline:
            time.sleep(_AD_HOLD_POLL)
            _note_ad_activity(label)
            try:
                r = _fetch(target, mode, tries=1, timeout=(5, 10))
            except Exception:
                continue
            if r.status_code != 200:
                return text          # stream ended / edge error — let ffmpeg see it
            _count(len(r.content))
            text = r.content.decode("utf-8", "replace")
            filtered, kept, dropped, _edge = _filter_twitch_ads(text, key, label)
            if kept or not dropped:
                if kept:
                    logger.info("[relay] %s: live content resumed after %.0fs "
                                "of ads (%d segment(s) ready)", label or key,
                                time.monotonic() - started, kept)
                return filtered
        # Still nothing but ads. An empty playlist is a guaranteed ffmpeg exit,
        # so serve the ads unfiltered: a recording that opens with an ad tail
        # is recoverable, a recording that never starts is not.
        logger.warning("[relay] %s: ad break still running after %.0fs — "
                       "serving it unfiltered so the recording can start",
                       label or key, _AD_HOLD_MAX)
        return text

    def _send(self, status: int, ctype: str, body: bytes):
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            # Loopback-only server; the header lets the app's own WebView-based
            # UI (different origin) play previews through the relay via hls.js.
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionError, OSError):
            pass  # ffmpeg dropped the connection; nothing to do

    def _proxy_stream(self, target: str, mode: str):
        """Cache miss: forward the segment, streaming chunks to ffmpeg as they
        arrive instead of buffering the whole segment first."""
        try:
            r = _session.get(target, timeout=20, headers=_headers(mode),
                             stream=True)
        except requests.RequestException:
            self.send_error(502)
            return
        try:
            clen = r.headers.get("Content-Length")
            self.send_response(r.status_code)
            self.send_header("Content-Type", r.headers.get(
                "Content-Type", "application/octet-stream"))
            if clen:
                self.send_header("Content-Length", clen)
            else:
                self.close_connection = True
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            for chunk in r.iter_content(65536):
                _count(len(chunk))
                self.wfile.write(chunk)
            if 200 <= r.status_code < 300:
                with _state_lock:
                    _fetched[target] = time.monotonic()
        except (ConnectionError, OSError, requests.RequestException):
            self.close_connection = True
        finally:
            r.close()


def wrap(url: str, user_agent: str | None = None,
         mode: str = _DEFAULT_MODE, label: str = "",
         hold_ads: bool = True) -> str:
    """Start the relay (once) and return a localhost URL proxying `url`.
    `mode` selects the playlist transform and the Referer sent upstream —
    one of "twitch", "kick", "youtube".
    `label` names the stream (e.g. "twitch:someone") for gap reporting.
    `hold_ads=False` opts out of waiting for a Twitch ad break to finish —
    pass it for preview/player consumers, which are hls.js and time out long
    before a preroll ends. See `_Handler._twitch_ad_filter`."""
    global _server, _port, _user_agent
    with _lock:
        if user_agent:
            _user_agent = user_agent
        if _server is None:
            _server = _QuietServer(("127.0.0.1", 0), _Handler)
            _port = _server.server_address[1]
            threading.Thread(
                target=_server.serve_forever, daemon=True,
                name="cb-relay",
            ).start()
            threading.Thread(
                target=_janitor_loop, daemon=True,
                name="relay-janitor",
            ).start()
    return _wrap_url(url, mode, label, hold_ads)
