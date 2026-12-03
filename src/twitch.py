"""
twitch.py — browserless Twitch live-status + HLS master-playlist resolver.

No account, no API key, no downloader. Two plain HTTP calls, exactly what the
site's own web player makes:

  1. POST https://gql.twitch.tv/gql with the public web Client-ID and the
     persisted `PlaybackAccessToken` query → {value, signature}
  2. GET  https://usher.ttvnw.net/api/channel/hls/<login>.m3u8 with that
     token/signature → the HLS **master playlist**

Liveness is read straight off step 2: **usher answers HTTP 404 when the channel
is not broadcasting**. That is cheaper and far more reliable than scraping the
channel page, which is a JS-rendered shell.

Notes for the relay (see the porting plan §3):

* Twitch serves **fMP4 on some channels and MPEG-TS on others** — when it is
  fMP4 the media playlist carries `#EXT-X-MAP`, and that init segment must be
  served before the first media segment or ffmpeg gets a headerless stream.
  Detect it from the playlist (`hls_relay.stream_container`); do not assume.
* The token in the usher URL expires in ~20 minutes, but the *variant* playlist
  URLs it hands back carry no token, so a long recording keeps working. Do not
  re-resolve mid-session unless the relay starts getting 403s.
* Media playlists contain `#EXT-X-TWITCH-PREFETCH:<url>` low-latency hints —
  those are not normal segments and must be skipped.
* **Twitch stitches its ads into the stream server-side, and they ARE recorded
  unless they are filtered out.** Every new anonymous playback session opens
  with a ~30 s preroll, so a fresh recording otherwise starts on the purple
  "Commercial break in progress" slate; midrolls land mid-file. The ad
  segments are marked by a `CLASS="twitch-stitched-ad"` `#EXT-X-DATERANGE`
  and by their `#EXTINF` title (the ad's creative id; real content is titled
  `live`). The relay removes them — see `hls_relay._filter_twitch_ads` and
  docs/RecordingLogics.md. Ordinary `#EXT-X-DISCONTINUITY` is still expected
  and is not corruption.
* There is no request-side way to turn the ads off: `playerType` values
  `site`, `embed`, `autoplay`, `picture-by-picture` and `thunderdome` all come
  back `hide_ads=False, server_ads=True`, and the token is signed. Do not
  spend time re-testing this.
* **`is_live()` mints a fresh playback session on every call**, and every new
  session gets its own preroll. Those sessions are never played, so nothing is
  recorded from them — but do not "reuse" a liveness check as a recording URL
  expecting to have skipped the ad.

Every entry point returns None (or False) rather than raising: on protocol
drift a Twitch streamer simply reads OFFLINE and the rest of the app is
unaffected.
"""

import json
import logging
import random
import re
import time
from typing import Optional

import requests

logger = logging.getLogger(__name__)

# Public web client id — the id the twitch.tv player itself sends. Not a secret,
# not tied to any account, and unchanged for years.
CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"

GQL_URL = "https://gql.twitch.tv/gql"
USHER_URL = "https://usher.ttvnw.net/api/channel/hls/{}.m3u8"

# Persisted-query hash for PlaybackAccessToken (sending the hash avoids shipping
# the whole GraphQL document, same as the player).
_PLAYBACK_TOKEN_SHA256 = (
    "0828119ded1c13477966434e15800ff57ddacf13ba1911c129dc2200705b0712"
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "en-US,en;q=0.9",
    "Client-ID": CLIENT_ID,
    "Origin": "https://www.twitch.tv",
    "Referer": "https://www.twitch.tv/",
}

# Shared session for connection pooling — one TLS handshake serves the whole
# watchlist instead of one per streamer per poll.
_http = requests.Session()
_http.headers.update(HEADERS)

_GQL_TIMEOUT = 15
_USHER_TIMEOUT = 20

# Twitch logins: letters, digits, underscore. Length bound per the contract.
_LOGIN_RE = re.compile(r"[A-Za-z0-9_]{3,25}")

# First URL segments that are site pages, not channels.
_RESERVED_SEGMENTS = {"videos", "directory", "settings", "search"}
# First segments that prefix a real login in the *second* segment
# (/popout/<login>/chat, /moderator/<login>, /u/<login>).
_LOGIN_IN_SECOND_SEGMENT = {"popout", "moderator", "u"}


def parse_username(raw: str) -> Optional[str]:
    """Accept a bare login or any twitch.tv URL form and return the lowercase
    login, or None when nothing valid can be extracted.

    Handles www./m. hosts, trailing paths (/videos, /about), query strings and
    fragments, and the /popout/<login>/chat, /moderator/<login>, /u/<login>
    shapes people actually paste.
    """
    s = (raw or "").strip()
    if not s:
        return None

    # Strip scheme and any leading @ (handle-style paste).
    for prefix in ("https://", "http://", "//"):
        if s.lower().startswith(prefix):
            s = s[len(prefix):]
    s = s.lstrip("@").strip()

    # Drop the host if this is a twitch.tv URL. A different host is not ours.
    head = s.split("/", 1)[0].lower()
    host = head.split(":", 1)[0]  # tolerate an explicit port
    if "." in host:
        for www in ("www.", "m.", "go."):
            if host.startswith(www):
                host = host[len(www):]
        if host not in ("twitch.tv", "twitch.com"):
            return None
        s = s.split("/", 1)[1] if "/" in s else ""

    # Everything after ? or # is never part of the login.
    s = s.split("?", 1)[0].split("#", 1)[0]

    parts = [p for p in s.split("/") if p]
    if not parts:
        return None

    first = parts[0].lower()
    if first in _RESERVED_SEGMENTS:
        return None
    if first in _LOGIN_IN_SECOND_SEGMENT:
        if len(parts) < 2:
            return None
        candidate = parts[1]
    else:
        candidate = parts[0]

    if not _LOGIN_RE.fullmatch(candidate):
        return None
    return candidate.lower()


def _playback_token(username: str) -> Optional[dict]:
    """POST the persisted PlaybackAccessToken query.

    Returns {'value', 'signature'} on success, {} when Twitch explicitly has no
    token for that login (nonexistent / renamed / banned channel), or None on a
    transport or parse failure.
    """
    body = {
        "operationName": "PlaybackAccessToken",
        "extensions": {
            "persistedQuery": {
                "version": 1,
                "sha256Hash": _PLAYBACK_TOKEN_SHA256,
            }
        },
        "variables": {
            "isLive": True,
            "login": username,
            "isVod": False,
            "vodID": "",
            "playerType": "site",
        },
    }
    try:
        r = _http.post(GQL_URL, json=body, timeout=_GQL_TIMEOUT)
    except Exception as e:
        logger.error(f"[TW] {username}: gql request failed: {e}")
        return None
    if r.status_code != 200:
        logger.warning(f"[TW] {username}: gql HTTP {r.status_code}")
        return None
    try:
        data = r.json()
    except Exception as e:
        logger.error(f"[TW] {username}: gql response is not JSON: {e}")
        return None

    errors = data.get("errors")
    if errors:
        logger.warning(f"[TW] {username}: gql errors {str(errors)[:200]}")
        return None

    token = (data.get("data") or {}).get("streamPlaybackAccessToken")
    if token is None:
        # Distinct from offline: Twitch knows of no such playable channel.
        logger.warning(f"[TW] {username}: no playback token - channel does not "
                       f"exist, was renamed, or is banned")
        return {}
    if not token.get("value") or not token.get("signature"):
        logger.warning(f"[TW] {username}: playback token missing value/signature")
        return None

    try:
        parsed = json.loads(token["value"])
        logger.debug(f"[TW] {username}: token expires={parsed.get('expires')} "
                     f"channel_id={parsed.get('channel_id')}")
    except Exception:
        logger.debug(f"[TW] {username}: token value is not JSON (harmless)")
    return {"value": token["value"], "signature": token["signature"]}


def _usher_url(username: str, token: dict) -> str:
    """Build the signed master-playlist URL. `p` is the cache-busting random the
    real player sends; without it edges can hand back a stale manifest."""
    params = {
        "client_id": CLIENT_ID,
        "token": token["value"],
        "sig": token["signature"],
        "allow_source": "true",
        "allow_audio_only": "true",
        "fast_bread": "true",   # low-latency prefetch hints
        "player": "twitchweb",
        "p": random.randint(1_000_000, 9_999_999),
    }
    req = requests.Request("GET", USHER_URL.format(username), params=params)
    return req.prepare().url


def _fetch_master(username: str) -> tuple[Optional[int], Optional[str], Optional[str]]:
    """One full resolve attempt.

    Returns (status_code, url, body):
      (200,  url, text) — live, `text` is the master playlist
      (404,  url, None) — offline (usher's terminal answer, never retry)
      (410,  None, None) — synthetic: no playback token, channel unknown/banned
      (None, None, None) — the check itself failed (network / gql / parse)
      (code, url, None) — any other HTTP status; treat as "unknown"
    """
    token = _playback_token(username)
    if token is None:
        return None, None, None
    if not token:
        return 410, None, None

    url = _usher_url(username, token)
    try:
        r = _http.get(url, timeout=_USHER_TIMEOUT)
    except Exception as e:
        logger.error(f"[TW] {username}: usher request failed: {e}")
        return None, url, None

    if r.status_code == 200:
        return 200, url, r.text
    if r.status_code == 404:
        # Documented behaviour: usher 404 == the channel is not broadcasting.
        logger.debug(f"[TW] {username}: usher 404 - offline")
        return 404, url, None
    logger.warning(f"[TW] {username}: usher HTTP {r.status_code}")
    return r.status_code, url, None


def is_live(username: str) -> Optional[bool]:
    """True = live, False = offline, None = the check failed.

    None must NOT be treated as offline by the monitor — it means the answer is
    unknown (network hiccup, gql drift, unexpected usher status) and the caller
    should keep the previous status.

    Never sleeps: this runs once per watched streamer per poll cycle.
    """
    name = parse_username(username)
    if not name:
        logger.warning(f"[TW] invalid login {username!r}")
        return False

    status, _url, body = _fetch_master(name)
    if status == 200:
        return bool(body and body.lstrip().startswith("#EXTM3U"))
    if status == 404:
        return False
    if status == 410:
        # Nonexistent / banned: not live, and never will be under this name.
        # False (not None) so the monitor stops re-probing a typo forever.
        return False
    return None


def get_stream_url(username: str, max_retries: int = 1) -> Optional[str]:
    """Return the signed HLS **master playlist** URL, or None.

    The relay needs the master (it pins the highest variant under the quality
    cap), so this deliberately does not resolve down to a variant.

    `max_retries` covers only the transient case — the channel should be live
    but the edge has not served a manifest yet:
      1  — monitor path: fast, move on if not ready
      3+ — manual REC path: give the edge time to come up
    An offline answer (usher 404) and an unknown channel are terminal and
    return immediately without sleeping.

    Never downloads media and never shells out — the relay owns all bytes.
    """
    name = parse_username(username)
    if not name:
        logger.warning(f"[TW] invalid login {username!r}")
        return None

    for attempt in range(max_retries + 1):
        status, url, body = _fetch_master(name)

        if status == 200 and body and body.lstrip().startswith("#EXTM3U"):
            variants = body.count("#EXT-X-STREAM-INF")
            if attempt:
                logger.debug(f"[TW] {name}: got master on attempt {attempt + 1}")
            logger.debug(f"[TW] {name}: master playlist, {variants} variant(s)")
            return url

        if status in (404, 410):
            return None  # terminal — do not sleep, do not retry

        if attempt < max_retries:
            reason = "unreadable manifest" if status == 200 else f"status={status}"
            logger.debug(f"[TW] {name}: {reason} - retry "
                         f"{attempt + 1}/{max_retries} in 2 s")
            time.sleep(2)

    logger.debug(f"[TW] {name}: exhausted retries, no master playlist")
    return None
