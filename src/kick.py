"""
kick.py — Kick.com live status + HLS resolver.

Kick exposes a public, unauthenticated JSON endpoint that returns everything
the recorder needs in one round trip:

    GET https://kick.com/api/v2/channels/{slug}

with a normal desktop User-Agent. Plain ``requests`` clears Cloudflare — no
impersonating HTTP client and no headless browser are required (verified
against live channels 2026-07-29).

Response shape (only the fields used here)::

    {
      "slug": "somestreamer",
      "playback_url": "https://<id>.<region>.playback.live-video.net/...m3u8?token=...",
      "livestream": null | {
          "is_live": true,
          "session_title": "...",
          "viewer_count": 1234
      }
    }

**The single rule that matters:** ``playback_url`` is populated even when the
channel is OFFLINE — it is a stable per-channel Amazon IVS endpoint, not proof
of a broadcast. Liveness is decided *only* by ``livestream`` being a non-null
object whose ``is_live`` is true. Inferring liveness from ``playback_url``
would start a recording against a dead IVS channel every poll.

HTTP 404 means the channel does not exist; that is reported as offline (the
monitor can settle on it) but logged distinctly from a normal offline channel.
Anything else — transport error, 5xx, rate limit, or an HTML body where JSON
was expected because Cloudflare interposed — returns ``None`` ("check failed").
The monitor must not read ``None`` as offline.

Segments are MPEG-TS (no ``#EXT-X-MAP``), so the relay and ffmpeg need no
special container handling.

Note for the relay: the returned master playlist URL carries a JWT ``token``
query parameter with an ``exp`` claim. The variant playlists inherit their own
auth, so an ordinary session keeps working, but a very long recording may need
one re-resolve if the edge starts refusing requests.
"""

import logging
import re
import time
import urllib.parse
from typing import Optional

import requests

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": _UA,
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://kick.com/",
}

# Shared session for connection pooling — the monitor polls many channels.
_session = requests.Session()
_session.headers.update(_HEADERS)

_API_URL = "https://kick.com/api/v2/channels/{}"
_TIMEOUT = 15
_RETRY_DELAY = 2.0  # seconds between CDN warm-up retries

# Kick slugs are letters, digits, underscore and hyphen. The upper bound is a
# defensive sanity cap, not a limit Kick documents.
_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_KICK_HOSTS = {"kick.com", "www.kick.com"}


def parse_username(raw: str) -> Optional[str]:
    """Normalise user input to a lowercase Kick slug.

    Accepts a bare slug ("xqc") or any kick.com URL form
    ("https://kick.com/xqc", "kick.com/xqc/videos/abc", "www.kick.com/xqc?x=1").
    Returns None for empty input, a malformed slug, or a URL pointing at any
    other host — so a twitch.tv or youtube.com link never parses as a Kick
    channel and site auto-detection stays honest.
    """
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None

    # A bare slug can never contain these; their presence means "URL-ish".
    if any(ch in text for ch in "/.:"):
        candidate = text if "//" in text else "https://" + text
        try:
            parsed = urllib.parse.urlparse(candidate)
        except Exception:
            return None
        if (parsed.hostname or "").lower() not in _KICK_HOSTS:
            return None
        segments = [seg for seg in (parsed.path or "").split("/") if seg]
        if not segments:
            return None
        text = segments[0]

    if not _SLUG_RE.match(text):
        return None
    return text.lower()


def _fetch_channel(slug: str) -> Optional[dict]:
    """One channel lookup.

    Returns the payload dict on success, ``{}`` when the channel does not
    exist (HTTP 404), and ``None`` when the check itself failed.
    """
    url = _API_URL.format(urllib.parse.quote(slug, safe=""))
    try:
        r = _session.get(url, timeout=_TIMEOUT)
    except Exception as e:
        logger.error(f"[KK] {slug}: request failed: {e}")
        return None

    # 404 carries a valid JSON body, so this must be checked before parsing.
    if r.status_code == 404:
        logger.debug(f"[KK] {slug}: channel not found (404)")
        return {}
    if r.status_code != 200:
        logger.error(f"[KK] {slug}: HTTP {r.status_code} — check failed "
                     f"(body: {r.text[:120]!r})")
        return None

    try:
        data = r.json()
    except ValueError as e:
        # Cloudflare interstitial / HTML error page. This is NOT evidence the
        # channel is offline — return None so the monitor keeps the previous
        # status instead of dropping the streamer to OFFLINE.
        ctype = r.headers.get("Content-Type", "?")
        logger.error(f"[KK] {slug}: expected JSON, got {ctype} "
                     f"(HTTP {r.status_code}): {e} — body: {r.text[:120]!r}")
        return None

    if not isinstance(data, dict):
        logger.error(f"[KK] {slug}: unexpected payload type "
                     f"{type(data).__name__} — check failed")
        return None
    return data


def _live_state(slug: str, data: dict) -> bool:
    """Decide liveness from a channel payload. Never looks at playback_url."""
    livestream = data.get("livestream")
    if not isinstance(livestream, dict):
        return False  # null → offline (playback_url is present regardless)
    if not livestream.get("is_live"):
        return False
    title = (livestream.get("session_title") or "").strip()
    logger.debug(f"[KK] {slug}: LIVE — {title[:60]!r} "
                 f"({livestream.get('viewer_count')} viewers)")
    return True


def is_live(username: str) -> Optional[bool]:
    """True = live, False = offline, None = check failed.

    None must NOT be treated as offline by the monitor. A nonexistent channel
    (404) reports False so the monitor can settle on it; the distinction is
    kept in the log, not in the return value. Unparseable input returns None —
    no check was performed, so claiming "offline" would be a lie.
    """
    slug = parse_username(username)
    if not slug:
        logger.error(f"[KK] invalid channel name: {username!r}")
        return None

    data = _fetch_channel(slug)
    if data is None:
        return None      # check failed
    if not data:
        return False     # 404 — no such channel
    return _live_state(slug, data)


def get_stream_url(username: str, max_retries: int = 1) -> Optional[str]:
    """Return the HLS master playlist URL for a live channel, else None.

    max_retries covers two recoverable cases: a failed check (transport blip /
    rate limit) and a channel that is live but whose playback_url has not
    appeared yet, which happens in the first seconds of a broadcast. Offline
    and 404 return immediately — retrying those is pointless.

    Never downloads and never shells out; the relay owns every byte.
    """
    slug = parse_username(username)
    if not slug:
        logger.error(f"[KK] invalid channel name: {username!r}")
        return None

    for attempt in range(max_retries + 1):
        data = _fetch_channel(slug)

        if data is None:  # check failed — a retry may well succeed
            if attempt < max_retries:
                time.sleep(_RETRY_DELAY)
                continue
            return None

        if not data:  # 404
            return None

        if not _live_state(slug, data):
            return None  # offline — playback_url exists but is not a broadcast

        url = (data.get("playback_url") or "").strip()
        if url:
            if attempt:
                logger.debug(f"[KK] {slug}: playback URL on attempt {attempt + 1}")
            return url

        if attempt < max_retries:
            logger.debug(f"[KK] {slug}: live but no playback_url yet — "
                         f"retry {attempt + 1}/{max_retries} in {_RETRY_DELAY:g} s")
            time.sleep(_RETRY_DELAY)

    logger.error(f"[KK] {slug}: live but playback_url missing after "
                 f"{max_retries + 1} attempt(s)")
    return None
