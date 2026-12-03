"""
youtube.py — YouTube live status + HLS master-playlist resolver.

YouTube has no public endpoint that maps a channel handle to its current live
HLS manifest, so this module drives **yt-dlp as a library, resolver only**:

    YoutubeDL(opts).extract_info("https://www.youtube.com/@<handle>/live",
                                 download=False)

yt-dlp's *downloader is never invoked* and `yt-dlp.exe` is never shelled out to.
The relay owns every byte, exactly like the other two resolvers. The extraction
yields `is_live`, `id` (the id of the CURRENT broadcast) and `manifest_url`
(the HLS master playlist) — `manifest_url` is what `get_stream_url()` returns.

Facts verified against live channels (yt-dlp 2026.07.04):

* `@LofiGirl` / `@SkyNews` → `is_live=True`, 6 HLS variants up to 1080p,
  **MPEG-TS segments** (no `#EXT-X-MAP`), so the recorder writes `.ts`.
* A channel that is up but not streaming raises `DownloadError` wrapping
  `yt_dlp.utils.UserNotLive` — that, not the message text, is the offline
  signal this module keys on.
* A handle that does not exist raises `DownloadError` wrapping an HTTP 404.
  That is reported as **None (check failed)**, never as offline: the contract
  forbids a failed check from looking like an offline streamer.
* `manifest_url` carries its lifetime as the **path segment** `/expire/<unix>`
  (not a query parameter), roughly `MANIFEST_LIFETIME_SECONDS` out. It is also
  pinned to the resolving host's IP via an `/ip/<addr>/` segment.

Never persist the video `id` — it changes with every broadcast. Persist the
handle only; `SITE_URLS["youtube"]` rebuilds the channel URL from it. When the
user pastes a video/live link, `channel_from_video_url()` trades it for the
handle of the channel that published it, and that is what gets stored.

On any failure every entry point returns None (or None from `is_live`) and logs
a `[YT]`-prefixed line; nothing raises into the monitor.
"""

import logging
import re
import threading
import time
from typing import List, Optional

logger = logging.getLogger(__name__)

# ── Contract constants ────────────────────────────────────────────────────────

#: Approximate lifetime of a resolved `manifest_url`, taken from the `/expire/`
#: segment YouTube stamps into it (~6 h observed). A recording that runs longer
#: than this must re-resolve — `manifest_expiry()` returns the exact deadline
#: for a given URL, and `get_stream_url()` logs the remaining time at DEBUG.
MANIFEST_LIFETIME_SECONDS = 6 * 3600

#: How long a resolution result (live / offline / failed) is reused. The monitor
#: polls every ~30 s and a status check is immediately followed by a stream-url
#: fetch; without this the same extraction (seconds of work) would run twice.
CACHE_TTL_SECONDS = 20.0

#: `extract_info` wall time is dominated by YouTube round-trips; this is the
#: per-socket ceiling, so a degraded network cannot stall a poll indefinitely.
_SOCKET_TIMEOUT = 15


# ── yt-dlp plumbing ───────────────────────────────────────────────────────────

class _YtdlLogger:
    """Sink for yt-dlp's own output.

    `quiet=True` does NOT stop yt-dlp writing "ERROR: ..." straight to stderr —
    only supplying a logger does. That matters here: the app can run under
    pythonw with no console, where `sys.stderr` is None. Everything lands at
    DEBUG because this module classifies failures itself from the exception and
    logs its own, more useful, line.
    """

    def debug(self, msg):
        if not msg or msg.startswith("[debug] "):
            return
        logger.debug("[YT] yt-dlp: %s", msg)

    def info(self, msg):
        logger.debug("[YT] yt-dlp: %s", msg)

    def warning(self, msg):
        logger.debug("[YT] yt-dlp: %s", msg)

    def error(self, msg):
        logger.debug("[YT] yt-dlp: %s", msg)


_YDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "no_color": True,
    "skip_download": True,      # belt-and-braces: we only ever call extract_info
    "noplaylist": True,
    "socket_timeout": _SOCKET_TIMEOUT,
    "retries": 1,
    "extractor_retries": 1,
    "logger": _YtdlLogger(),
}


def _ytdl_symbols():
    """Import yt-dlp lazily and tolerantly.

    Deferred so that importing this module never fails on a machine where the
    dependency is missing, and `getattr` guarded so a yt-dlp release that
    renames an exception degrades to message matching instead of ImportError.
    """
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError
    import yt_dlp.utils as _u
    return YoutubeDL, DownloadError, getattr(_u, "UserNotLive", None)


# Phrases YouTube/yt-dlp use for a channel that exists but is not streaming now.
# Only a fallback — the `UserNotLive` exception class is the primary signal.
_NOT_LIVE_PATTERNS = (
    "not currently live",
    "is not live",
    "this live event will begin",
    "premieres in",
    "live event will begin in",
    "the channel is not currently live",
)

_NOT_FOUND_PATTERNS = (
    "http error 404",
    "does not exist",
    "not found",
    "unable to recognize tab page",
)

# UC + 22 base64url chars — a raw channel id, which needs the /channel/ prefix.
_CHANNEL_ID_RE = re.compile(r"^UC[0-9A-Za-z_-]{22}$")
# Handles/legacy names: YouTube allows letters, digits, dot, dash, underscore.
_IDENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# `expire` rides in the PATH of a googlevideo manifest URL, e.g.
# .../hls_variant/expire/1785328062/ei/...  — a query-string parser finds
# nothing. The query form is checked too, for CDN variants that use it.
_EXPIRE_PATH_RE = re.compile(r"/expire/(\d{9,})")
_EXPIRE_QUERY_RE = re.compile(r"[?&]expire=(\d{9,})")

_YOUTUBE_HOSTS = ("youtube.com", "m.youtube.com", "music.youtube.com",
                  "youtu.be", "youtube-nocookie.com")
# youtu.be only ever shortens a VIDEO link — `youtu.be/<id>` is never a channel.
# It must be excluded from channel parsing explicitly: its first path segment
# looks exactly like a legacy bare vanity name, so the generic rule below would
# happily return a video id as if it were a handle.
_VIDEO_ONLY_HOSTS = ("youtu.be",)
# URL path heads that identify something other than a channel.
_NON_CHANNEL_HEADS = ("watch", "shorts", "playlist", "results", "feed",
                      "embed", "live", "clip", "post", "hashtag")
# Path heads that carry a video id in the NEXT segment (`/live/<id>` etc.).
_VIDEO_ID_IN_SECOND_SEGMENT = ("live", "shorts", "embed", "v")
# A video id: 11 url-safe base64 chars. The bound is deliberately loose so a
# future widening does not turn a valid paste into "not a video URL"; this is a
# junk filter, not a validator — yt-dlp gives the authoritative answer.
_VIDEO_ID_RE = re.compile(r"^[0-9A-Za-z_-]{8,24}$")


# ── Result + cache ────────────────────────────────────────────────────────────

class _Resolved:
    """One extraction outcome. `live` is True / False / None (check failed)."""

    __slots__ = ("live", "url", "video_id")

    def __init__(self, live: Optional[bool], url: Optional[str] = None,
                 video_id: Optional[str] = None):
        self.live = live
        self.url = url
        self.video_id = video_id


_UNKNOWN = _Resolved(None)

_cache: dict = {}                 # key(lowercase handle) -> (expires_at, _Resolved)
_cache_lock = threading.Lock()    # guards _cache and _handle_locks
_handle_locks: dict = {}          # key -> Lock, so concurrent pollers single-flight


def _cache_get(key: str) -> Optional[_Resolved]:
    with _cache_lock:
        entry = _cache.get(key)
        if entry and entry[0] > time.time():
            return entry[1]
        if entry:
            _cache.pop(key, None)
    return None


def _cache_put(key: str, res: _Resolved) -> None:
    with _cache_lock:
        _cache[key] = (time.time() + CACHE_TTL_SECONDS, res)


def _lock_for(key: str) -> threading.Lock:
    with _cache_lock:
        lock = _handle_locks.get(key)
        if lock is None:
            lock = _handle_locks[key] = threading.Lock()
        return lock


def clear_cache(handle: str = "") -> None:
    """Drop the cached result for `handle` (or the whole cache when empty).
    Useful after a manual re-check so the user is not shown a 20 s-stale state."""
    key = (handle or "").strip().lstrip("@").lower()
    with _cache_lock:
        if key:
            _cache.pop(key, None)
        else:
            _cache.clear()


# ── Username / URL parsing ────────────────────────────────────────────────────

def parse_username(raw: str) -> Optional[str]:
    """Normalise any YouTube channel reference to a bare identifier.

    Accepted, all returning the identifier **without** a leading ``@``::

        LofiGirl                                -> LofiGirl
        @LofiGirl                               -> LofiGirl
        https://www.youtube.com/@LofiGirl/live  -> LofiGirl
        youtube.com/c/SomeName                  -> SomeName
        youtube.com/user/SomeName               -> SomeName
        youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxxxx -> UCxxxxxxxxxxxxxxxxxxxxxx

    **Case is preserved deliberately.** A raw ``UC...`` channel id is
    case-sensitive, so lower-casing it the way a plain username parser would
    produces an id that resolves to nothing. Handles are case-insensitive, so
    preserving case is safe for them; the cache keys on the lowered form.

    **Handling a ``UC...`` channel id:** it is stored and passed around exactly
    like a handle. The ``/live`` trick works on channel ids too, so this module
    simply builds ``youtube.com/channel/<UC...>/live`` instead of
    ``youtube.com/@<handle>/live`` — callers never need to branch. Note that
    ``SITE_URLS["youtube"]`` (``.../@{}``) will render a channel id wrongly, so
    display code that must show a link should special-case it the same way.

    Returns None for anything that is not a channel: watch/shorts/live/playlist
    URLs and every ``youtu.be`` short link are rejected on purpose, because the
    video id changes every broadcast and must never be persisted. Use
    `channel_from_video_url()` to turn one of those into its channel.
    """
    s = (raw or "").strip().strip('<>"\'')
    if not s:
        return None

    low = s.lower()
    for scheme in ("https://", "http://", "//"):
        if low.startswith(scheme):
            s = s[len(scheme):]
            low = s.lower()
            break
    if low.startswith("www."):
        s = s[4:]
        low = s.lower()

    host = low.split("/", 1)[0].split(":", 1)[0]
    if host in _VIDEO_ONLY_HOSTS:
        return None                # youtu.be/<id> is a video, never a channel
    if host in _YOUTUBE_HOSTS:
        path = s.split("/", 1)[1] if "/" in s else ""
        path = path.split("?", 1)[0].split("#", 1)[0]
        parts = [p for p in path.split("/") if p]
        if not parts:
            return None
        head = parts[0]
        if head.startswith("@"):
            ident = head[1:]
        elif head.lower() in ("c", "user", "channel"):
            if len(parts) < 2:
                return None
            ident = parts[1]
        elif head.lower() in _NON_CHANNEL_HEADS:
            return None            # a video/playlist, not a channel
        else:
            ident = head           # legacy bare youtube.com/<name>
    else:
        # Bare handle, possibly with a stray path fragment pasted along.
        ident = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if ident.startswith("@"):
            ident = ident[1:]

    ident = ident.strip().strip("/")
    if not ident or not _IDENT_RE.match(ident):
        return None
    return ident


def video_id_from_url(raw: str) -> Optional[str]:
    """Video id for any YouTube video/live/shorts/youtu.be URL, else None.

    Pure string work — no network. Returning None simply means "this is not a
    video URL"; it says nothing about whether the video exists.
    """
    s = (raw or "").strip().strip('<>"\'')
    if not s:
        return None

    low = s.lower()
    for scheme in ("https://", "http://", "//"):
        if low.startswith(scheme):
            s = s[len(scheme):]
            low = s.lower()
            break
    if low.startswith("www."):
        s = s[4:]
        low = s.lower()

    host = low.split("/", 1)[0].split(":", 1)[0]
    if host not in _YOUTUBE_HOSTS:
        return None

    rest = s.split("/", 1)[1] if "/" in s else ""
    path, _, query = rest.partition("?")
    query = query.split("#", 1)[0]
    parts = [p for p in path.split("/") if p]

    if host in _VIDEO_ONLY_HOSTS:          # youtu.be/<id>
        vid = parts[0] if parts else ""
    elif not parts:
        return None
    elif parts[0].lower() == "watch":      # /watch?v=<id>
        vid = ""
        for kv in query.split("&"):
            key, _, val = kv.partition("=")
            if key == "v":
                vid = val
                break
    elif parts[0].lower() in _VIDEO_ID_IN_SECOND_SEGMENT:   # /live/<id> etc.
        vid = parts[1] if len(parts) > 1 else ""
    else:
        return None                        # a channel URL, or something else

    vid = vid.split("#", 1)[0].strip()
    return vid if _VIDEO_ID_RE.match(vid) else None


def _channel_of(video_url: str) -> Optional[str]:
    """One extraction for `channel_from_video_url`. Never raises."""
    try:
        YoutubeDL, DownloadError, _ = _ytdl_symbols()
    except Exception as e:
        logger.error("[YT] yt-dlp unavailable (%s) - install it: pip install yt-dlp", e)
        return None

    try:
        # process=False skips format enumeration — we only need the channel
        # fields, which YouTube's extractor fills in either way (verified for
        # a live broadcast and an ordinary VOD on yt-dlp 2026.07.04).
        with YoutubeDL(dict(_YDL_OPTS)) as ydl:
            info = ydl.extract_info(video_url, download=False, process=False)
    except Exception as e:
        logger.error("[YT] %s: cannot resolve the channel behind this video: %s",
                     video_url, e)
        return None

    if not isinstance(info, dict):
        logger.error("[YT] %s: extractor returned %s, expected a dict",
                     video_url, type(info).__name__)
        return None

    # The HANDLE is preferred over the `UC...` channel id, which is the more
    # stable identifier but does NOT survive the round trip: the recorder
    # lowercases every streamer name (recorder.py `add_streamer`) and a
    # lowercased channel id matches nothing, so such a row would poll
    # check-failed forever. Handles are case-insensitive, so they come back
    # from that trip intact — verified: "lofigirl" resolves exactly like
    # "LofiGirl". They are also what the user recognises in the list.
    ident = (info.get("uploader_id") or "").strip().lstrip("@")
    if ident and _IDENT_RE.match(ident):
        # Lowercased deliberately. Handles are case-insensitive, so this costs
        # nothing on the resolver side — but the app and the recorder build
        # their row keys differently (`app.py` preserves case for YouTube,
        # `recorder.add_streamer` lowercases), so a handle like "SkyNews" would
        # be filed as `youtube:SkyNews` by the UI and reported back as
        # `youtube:skynews` by the recorder. `_cb_status` looks keys up exactly,
        # so AUTO would silently never fire for that row. Emitting the lowercase
        # form keeps this path clear of that mismatch; the underlying key
        # inconsistency is a separate, wider fix.
        ident = ident.lower()
    else:
        ident = (info.get("channel_id") or "").strip()
        if not _CHANNEL_ID_RE.match(ident):
            url = (info.get("channel_url") or info.get("uploader_url") or "")
            tail = url.rstrip("/").rsplit("/", 1)[-1]
            ident = tail if _CHANNEL_ID_RE.match(tail) else ""
        if not ident:
            logger.error("[YT] %s: no channel handle or id in the extractor "
                         "output", video_url)
            return None
        logger.warning("[YT] %s: no handle for this channel, falling back to "
                       "the channel id %s - case-sensitive, so it may not "
                       "poll correctly", video_url, ident)

    logger.info("[YT] %s resolved to channel %s (%s)", video_url,
                ident, info.get("channel") or info.get("uploader") or "?")
    return ident


def channel_from_video_url(url: str, timeout: float = 30.0) -> Optional[str]:
    """A video / live / shorts / youtu.be URL → the channel behind it.

    This is what makes pasting a live link work: the video id itself must never
    be persisted (it changes every broadcast), but the channel behind it is
    exactly what the monitor wants to watch. The result is the channel's
    **handle** where it has one — see `_channel_of` for why not the ``UC...``
    id — and drops straight into `is_live()` / `get_stream_url()`.

    **Blocking:** this makes a yt-dlp round-trip (~2 s typical). `timeout`
    bounds the whole thing so a hung YouTube request cannot wedge the caller;
    on expiry the extraction thread is abandoned (it is a daemon, and yt-dlp's
    own socket timeout ends it) and None is returned.

    Returns None when `url` is not a YouTube video URL and on every failure —
    it never raises, and it never returns a guess.
    """
    vid = video_id_from_url(url)
    if not vid:
        return None
    # Re-canonicalise: yt-dlp treats a bare /live/<id> or youtu.be link fine,
    # but the /watch form is the one shape the extractor has no redirect for.
    watch_url = f"https://www.youtube.com/watch?v={vid}"

    box: List[Optional[str]] = [None]
    done = threading.Event()

    def _run():
        try:
            box[0] = _channel_of(watch_url)
        except Exception as e:                    # belt and braces
            logger.error("[YT] %s: channel lookup crashed: %s", watch_url, e)
        finally:
            done.set()

    deadline = max(1.0, float(timeout))
    t = threading.Thread(target=_run, name="yt-channel-lookup", daemon=True)
    t.start()
    if not done.wait(deadline):
        logger.error("[YT] %s: channel lookup timed out after %.0fs",
                     watch_url, deadline)
        return None
    return box[0]


def _norm(handle: str) -> Optional[str]:
    """parse_username with a permissive fallback for an already-clean handle."""
    ident = parse_username(handle)
    if ident:
        return ident
    fallback = (handle or "").strip().lstrip("@").strip("/")
    return fallback if _IDENT_RE.match(fallback) else None


def _live_urls(ident: str) -> List[str]:
    """Candidate `/live` URLs, best first.

    A raw channel id has exactly one correct form. A name could be a modern
    handle or a legacy `/c/` or `/user/` vanity name, so those are kept as
    fallbacks — they are only ever tried after a hard "no such channel", never
    after a definitive not-live answer.
    """
    if _CHANNEL_ID_RE.match(ident):
        return [f"https://www.youtube.com/channel/{ident}/live"]
    return [
        f"https://www.youtube.com/@{ident}/live",
        f"https://www.youtube.com/c/{ident}/live",
        f"https://www.youtube.com/user/{ident}/live",
    ]


# ── Extraction ────────────────────────────────────────────────────────────────

def _classify(exc, not_live_cls) -> str:
    """'not_live' | 'not_found' | 'failed' for a yt-dlp DownloadError.

    The wrapped original exception (`DownloadError.exc_info[0]`) is the reliable
    signal; the message text is only a fallback for a yt-dlp that renamed it.
    Anything unrecognised is 'failed' — extractor breakage and network errors
    MUST NOT surface as "offline", or the monitor quietly stops watching.
    """
    inner = None
    info = getattr(exc, "exc_info", None)
    if info:
        inner = info[0]
    if not_live_cls is not None and inner is not None:
        try:
            if issubclass(inner, not_live_cls):
                return "not_live"
        except TypeError:
            pass

    msg = str(exc).lower()
    if any(p in msg for p in _NOT_LIVE_PATTERNS):
        return "not_live"
    if any(p in msg for p in _NOT_FOUND_PATTERNS):
        return "not_found"
    return "failed"


def _manifest_from(info: dict) -> Optional[str]:
    """Top-level `manifest_url`, else the first format that carries one."""
    url = info.get("manifest_url")
    if url:
        return url
    for fmt in info.get("formats") or []:
        if isinstance(fmt, dict) and fmt.get("manifest_url"):
            return fmt["manifest_url"]
    return None


def _extract(ident: str) -> _Resolved:
    """One real resolution attempt. Never raises."""
    try:
        YoutubeDL, DownloadError, not_live_cls = _ytdl_symbols()
    except Exception as e:
        logger.error("[YT] yt-dlp unavailable (%s) - install it: pip install yt-dlp", e)
        return _UNKNOWN

    candidates = _live_urls(ident)
    for url in candidates:
        started = time.time()
        try:
            # A fresh YoutubeDL per extraction: it carries mutable per-run state
            # and is not safe to share across the monitor's concurrent pollers.
            with YoutubeDL(dict(_YDL_OPTS)) as ydl:
                info = ydl.extract_info(url, download=False)
        except DownloadError as e:
            kind = _classify(e, not_live_cls)
            if kind == "not_live":
                logger.debug("[YT] %s: not live (%.1fs)", ident, time.time() - started)
                return _Resolved(False)
            if kind == "not_found":
                logger.debug("[YT] %s: no channel at %s", ident, url)
                continue           # try the next vanity-URL shape
            logger.error("[YT] %s: resolve failed: %s", ident, e)
            return _UNKNOWN
        except Exception as e:
            logger.error("[YT] %s: unexpected extractor error: %s", ident, e)
            return _UNKNOWN

        if not isinstance(info, dict):
            logger.error("[YT] %s: extractor returned %s, expected a dict",
                         ident, type(info).__name__)
            return _UNKNOWN

        # Gate on is_live EXACTLY. live_status can be 'post_live' (broadcast
        # just ended, DVR still served) or 'is_upcoming' (premiere) — both can
        # carry a manifest_url that would record a finished/absent stream.
        if info.get("is_live") is not True:
            logger.debug("[YT] %s: not live (live_status=%s, %.1fs)",
                         ident, info.get("live_status"), time.time() - started)
            return _Resolved(False)

        manifest = _manifest_from(info)
        if not manifest:
            logger.error("[YT] %s: live but no HLS manifest in extractor output "
                         "(formats=%d)", ident, len(info.get("formats") or []))
            return _Resolved(True, None, info.get("id"))

        logger.debug("[YT] %s: live, video id=%s, resolved in %.1fs",
                     ident, info.get("id"), time.time() - started)
        return _Resolved(True, manifest, info.get("id"))

    logger.error("[YT] %s: no such channel (tried %d URL shapes) - check the "
                 "handle; reporting check-failed, not offline",
                 ident, len(candidates))
    return _UNKNOWN


def _resolve(ident: str, force: bool = False) -> _Resolved:
    """Cached, single-flight resolution.

    Concurrent pollers for the same handle collapse onto one extraction: the
    losers wait on the per-handle lock and then read the fresh cache entry.
    `force` skips the cache read (used by the retry loop, which must not be
    served the very result it is retrying).
    """
    key = ident.lower()
    if not force:
        hit = _cache_get(key)
        if hit is not None:
            return hit
    with _lock_for(key):
        if not force:
            hit = _cache_get(key)      # filled while we waited for the lock
            if hit is not None:
                return hit
        res = _extract(ident)
        _cache_put(key, res)
        return res


# ── Public API ────────────────────────────────────────────────────────────────

def manifest_expiry(url: str) -> Optional[float]:
    """Unix timestamp at which `url` stops working, or None if unstamped.

    YouTube puts this in the URL **path** (`/expire/<unix>/`), not the query
    string. Roughly `MANIFEST_LIFETIME_SECONDS` ahead at resolve time, so a
    long recording should re-resolve before it lapses.
    """
    if not url:
        return None
    m = _EXPIRE_PATH_RE.search(url) or _EXPIRE_QUERY_RE.search(url)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def is_live(handle: str) -> Optional[bool]:
    """True = live, False = offline, None = check failed.

    None must NOT be treated as offline by the monitor — it means the network or
    the extractor let us down, not that the streamer went away.
    """
    ident = _norm(handle)
    if not ident:
        logger.error("[YT] is_live: %r is not a usable channel handle", handle)
        return None
    return _resolve(ident).live


def get_stream_url(handle: str, max_retries: int = 1) -> Optional[str]:
    """Return the HLS **master playlist** URL for the current broadcast, or None.

    Never downloads: yt-dlp is used purely to resolve, and the relay fetches
    every byte. Returns None when the streamer is offline or the check failed —
    use `is_live()` to tell those apart.
    """
    ident = _norm(handle)
    if not ident:
        logger.error("[YT] get_stream_url: %r is not a usable channel handle", handle)
        return None

    for attempt in range(max(0, max_retries) + 1):
        res = _resolve(ident, force=attempt > 0)
        if res.live is False:
            return None                       # offline: retrying cannot help
        if res.url:
            expiry = manifest_expiry(res.url)
            if expiry:
                logger.debug("[YT] %s: manifest expires in %.1f h (at %s)",
                             ident, (expiry - time.time()) / 3600.0,
                             time.strftime("%Y-%m-%d %H:%M:%S",
                                           time.localtime(expiry)))
            else:
                logger.debug("[YT] %s: manifest carries no expiry stamp", ident)
            return res.url
        if attempt < max_retries:
            time.sleep(2)                     # CDN warm-up / transient blip

    logger.error("[YT] %s: no stream URL after %d attempt(s)",
                 ident, max_retries + 1)
    return None
