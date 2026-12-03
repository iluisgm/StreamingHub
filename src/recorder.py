"""
recorder.py — Core stream recording engine (StreamingHub)

Every site resolves natively to an HLS master playlist (see src/twitch.py,
src/kick.py, src/youtube.py); the playlist is served through the local relay
(src/hls_relay.py) and recorded with `ffmpeg -c copy`. There is no browser
path and nothing here ever downloads media itself — the relay owns all bytes.

Output container follows the segment format of the stream:
  Twitch  → fMP4 segments (#EXT-X-MAP) → .mp4
  Kick    → MPEG-TS                    → .ts
  YouTube → MPEG-TS                    → .ts
"""

import os
import glob
import time
import shutil
import threading
import subprocess
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed, wait as _futures_wait
from datetime import datetime
from enum import Enum
from dataclasses import dataclass, field
from typing import Optional, Callable

logger = logging.getLogger(__name__)

# Passed to the relay, which uses it for every upstream request. ffmpeg only
# ever talks to 127.0.0.1, so it needs no headers of its own.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)


class StreamerStatus(Enum):
    OFFLINE   = "offline"
    ONLINE    = "online"
    RECORDING = "recording"
    ERROR     = "error"
    CHECKING  = "checking"
    # RESERVED / UNUSED. Nothing in StreamingHub ever sets PRIVATE — it is a
    # leftover of the source project and has no meaning on Twitch/Kick/YouTube.
    # The member is kept only because the UI layer still maps every enum member
    # to a label/colour; purge it there and here in one coordinated change.
    PRIVATE   = "private"


@dataclass
class RecordingSession:
    streamer_name: str
    site: str
    output_dir: str
    max_size_mb: Optional[int]
    stream_url: str
    # "mp4" or "ts" — decided once when the session starts (see
    # detect_container) and kept for every part, so a split set never
    # mixes containers.
    container: str = "ts"
    part: int = 1
    # Shared base ("TAG_streamer_YYYY-MM-DD_HH-MM-SS") for every part of this
    # recording — computed once so split parts differ only by the _partNNN tag.
    base_name: Optional[str] = None
    process: Optional[subprocess.Popen] = None
    start_time: Optional[float] = None
    current_file: Optional[str] = None
    stopped: bool = False
    last_size: int = 0              # last known file size (bytes)
    last_size_change: float = 0.0   # timestamp when size last grew
    stall_probed: bool = False      # an offline-probe is in flight / done for this stall
    # Seconds of "no output growth" excused because the relay was filtering
    # Twitch's stitched ads. Budgeted (AD_GRACE_MAX) and reset the moment the
    # file grows again, so each ad break gets a fresh allowance but an ad break
    # that never ends still trips the stall detector. See _check_stall.
    ad_grace_used: float = 0.0


@dataclass
class StreamerConfig:
    name: str
    site: str
    status: StreamerStatus = StreamerStatus.OFFLINE
    session: Optional[RecordingSession] = None
    last_checked: float = 0
    error_message: str = ""
    stream_url: str = ""
    restart_count: int = 0
    groups: set = field(default_factory=set)  # {"recorder", "saved"}
    # True after an explicit user stop (stop button / stop monitor) — blocks
    # the delayed auto-restart from resurrecting a recording the user ended.
    stop_requested: bool = False
    # Serialises split/stall/exit handling for this streamer. A streamer can be
    # in BOTH the "recorder" and "saved" groups, each polled by its own monitor
    # thread on its own timer — without this lock both threads could run
    # _session_housekeeping for the same session at once, each see the split
    # threshold crossed, and each launch a replacement ffmpeg process. Only
    # the last one to run wins cfg.session, orphaning the other: it keeps
    # downloading/writing forever, invisible to Stop All / Clear Recorder /
    # the low-disk guard (they only ever kill what's referenced by cfg.session).
    session_lock: threading.Lock = field(default_factory=threading.Lock)


# ── Resolver dispatch ─────────────────────────────────────────────────────────
#
# Every resolver module exposes exactly two functions (porting contract §2):
#
#   is_live(username)                     -> True | False | None
#   get_stream_url(username, max_retries) -> HLS master playlist URL | None
#
# None from is_live means THE CHECK FAILED, not "offline". It must never be
# turned into an OFFLINE status — a streamer whose check errored stays watched
# with whatever status they had before.

def get_stream_url(site: str, streamer_name: str,
                   thorough: bool = False) -> Optional[str]:
    """Resolve the HLS master playlist for a streamer, or None.

    `thorough` is the manual-REC path: retry harder, because the user is
    waiting on an answer. The monitor path stays fast and moves on.
    """
    retries = 3 if thorough else 1
    try:
        if site == "twitch":
            import twitch
            return twitch.get_stream_url(streamer_name, max_retries=retries)
        elif site == "kick":
            import kick
            return kick.get_stream_url(streamer_name, max_retries=retries)
        elif site == "youtube":
            import youtube
            return youtube.get_stream_url(streamer_name, max_retries=retries)
    except Exception as e:
        logger.error(f"[{site}] resolve failed for {streamer_name}: {e}")
        return None
    logger.warning(f"get_stream_url: unknown site {site!r}")
    return None


def is_live(site: str, streamer_name: str) -> Optional[bool]:
    """True = live, False = offline, None = the check itself failed.

    Callers MUST distinguish None from False: None means we learned nothing,
    so the previous status has to stand.
    """
    try:
        if site == "twitch":
            import twitch
            return twitch.is_live(streamer_name)
        elif site == "kick":
            import kick
            return kick.is_live(streamer_name)
        elif site == "youtube":
            import youtube
            return youtube.is_live(streamer_name)
    except Exception as e:
        logger.error(f"[{site}] live check failed for {streamer_name}: {e}")
        return None
    logger.warning(f"is_live: unknown site {site!r}")
    return None   # unknown site → "don't know", never "offline"


# ── FFmpeg ────────────────────────────────────────────────────────────────────

def find_ffmpeg(override: str = "") -> str:
    """Resolve an absolute path to ffmpeg.exe by checking the filesystem.
    No probe subprocess: spawning `ffmpeg -version` can fail transiently
    (post-boot churn, Defender first-scan, console-less pythonw quirks) and
    used to make the monitor refuse to start even though ffmpeg was fine.
    On a miss, the error lists every candidate checked — never a mystery."""
    here  = os.path.dirname(os.path.abspath(__file__))
    local = os.environ.get("LOCALAPPDATA", "")

    def candidates():
        if override:
            yield "settings ffmpeg_path", override
        yield "app folder", os.path.join(here, "ffmpeg", "ffmpeg.exe")
        yield "app folder", os.path.join(here, "ffmpeg.exe")
        # repo root (one level up from src/) — where the README says to drop ffmpeg
        root = os.path.dirname(here)
        yield "project root", os.path.join(root, "ffmpeg", "ffmpeg.exe")
        yield "project root", os.path.join(root, "ffmpeg.exe")
        yield "PATH", shutil.which("ffmpeg") or "(no 'ffmpeg' on PATH)"
        if local:
            yield "WinGet links", os.path.join(
                local, "Microsoft", "WinGet", "Links", "ffmpeg.exe")
            for hit in sorted(glob.glob(os.path.join(
                    local, "Microsoft", "WinGet", "Packages",
                    "*FFmpeg*", "**", "bin", "ffmpeg.exe"), recursive=True)):
                yield "WinGet package", hit

    checked = []
    for label, path in candidates():
        if os.path.isfile(path):
            return os.path.abspath(path)
        checked.append(f"{path} [{label}]")
    detail = "; ".join(checked)
    logger.error("ffmpeg not found. Checked: %s", detail)
    raise FileNotFoundError(
        f"ffmpeg not found. Checked: {detail}. Install it "
        f"(winget install Gyan.FFmpeg) or set ffmpeg_path in "
        f"~/.streaminghub_config.json")


SITE_TAGS = {"twitch": "TW", "kick": "KK", "youtube": "YT"}

# Fallback container per site, used until the relay has actually parsed a media
# playlist for this stream. Twitch serves fMP4 (its media playlist carries
# #EXT-X-MAP); Kick and YouTube serve MPEG-TS.
_SITE_CONTAINER = {"twitch": "mp4", "kick": "ts", "youtube": "ts"}


def detect_container(site: str, label: str = "") -> str:
    """Container ("mp4" | "ts") to record this stream into.

    Prefers what the relay actually observed for `label` (fMP4 vs TS segments)
    and falls back to the per-site default when the relay hasn't seen a media
    playlist yet — which is the normal case for the first part of a fresh
    recording, since the relay only fetches once ffmpeg starts pulling.

    The relay accessor is owned by another module; both plausible spellings are
    probed so a naming mismatch degrades to the per-site default instead of
    crashing a recording:
        hls_relay.stream_container(label) -> "mp4" | "ts" | None
        hls_relay.is_fmp4(label)          -> True | False | None
    """
    if label:
        try:
            import hls_relay
            getter = getattr(hls_relay, "stream_container", None)
            if getter is not None:
                fmt = getter(label)
                if fmt in ("mp4", "ts"):
                    return fmt
            else:
                fmp4 = getattr(hls_relay, "is_fmp4", None)
                if fmp4 is not None:
                    flag = fmp4(label)
                    if flag is not None:
                        return "mp4" if flag else "ts"
        except Exception:
            logger.debug("relay container probe failed for %s", label,
                         exc_info=True)
    return _SITE_CONTAINER.get(site, "ts")


def build_output_path(session: RecordingSession) -> str:
    """Path for the session's current part.

    Standard: <TAG>_<streamer>_<YYYY-MM-DD_HH-MM-SS>[_partNNN].<ext>
              e.g. TW_theburntpeanut_2026-07-29_14-02-11.mp4

    A recording that never splits keeps NO suffix; once a split occurs
    (part > 1) every part carries _partNNN. The base name (incl. timestamp) is
    computed once and reused for all parts."""
    if session.base_name is None:
        ts       = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        site_tag = SITE_TAGS.get(session.site, session.site[:2].upper())
        session.base_name = f"{site_tag}_{session.streamer_name}_{ts}"
    return _part_path(session, session.part)


def _part_path(session: RecordingSession, part: int,
               force_tag: bool = False) -> str:
    """Absolute path of one part of `session`. `force_tag` writes _part001 for
    part 1 (used by the first-split rename, where the unsuffixed file becomes
    _part001 so the set reads _part001/_part002/…)."""
    part_tag = f"_part{part:03d}" if part > 1 or force_tag else ""
    ext = session.container or "ts"
    return os.path.join(session.output_dir,
                        f"{session.base_name}{part_tag}.{ext}")


def _popen_ffmpeg(cmd: list) -> subprocess.Popen:
    """Launch ffmpeg with stdin pipe so we can request a graceful 'q' shutdown.
    On Windows we also create a new process group so CTRL_BREAK_EVENT is an option."""
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        flags = 0
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        # stdout is never read — a PIPE would silently fill and block the
        # child; stderr IS drained (see StreamRecorder._drain_stderr)
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=flags,
    )


def graceful_stop(proc: subprocess.Popen, timeout: float = 10.0) -> None:
    """Tell ffmpeg to finish cleanly so the container is finalised — the MPEG-TS
    trailer for .ts, and the moov/faststart pass for .mp4 (a hard kill leaves a
    fragmented-but-readable .mp4 instead). Falls back to terminate/kill."""
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        if proc.stdin and not proc.stdin.closed:
            try:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.stdin.close()
            except Exception:
                pass
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    except Exception:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        pass
    if proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass


def launch_ffmpeg_hls(stream_url: str, output_path: str, ffmpeg_path: str,
                      site: str = "", label: str = "",
                      container: str = "ts") -> subprocess.Popen:
    """Launch ffmpeg to record an HLS stream through the local relay.

    The relay pins the highest variant under the quality cap, prefetches
    segments in parallel, serves the #EXT-X-MAP init segment for fMP4 streams,
    and adds the per-site upstream headers — so ffmpeg only ever fetches plain
    HTTP from 127.0.0.1 and needs no -headers of its own.
    """
    import hls_relay
    stream_url = hls_relay.wrap(stream_url, USER_AGENT, mode=site, label=label)
    cmd = [
        ffmpeg_path,
        "-hide_banner", "-loglevel", "error",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "10",
        # Relay segment URLs may use extensions outside ffmpeg's HLS default
        # whitelist (fMP4 parts, query-string suffixes) — accept them all.
        "-allowed_extensions", "ALL",
        # Don't call EOF the moment the playlist stops advancing: ad breaks and
        # brief CDN hiccups are normal on all three sites.
        "-m3u8_hold_counters", "20",
        "-i", stream_url,
        "-c", "copy",
    ]
    if container == "mp4":
        # Fragmented output: every fragment starts on a keyframe, so a part is
        # playable even if the process is killed before the moov is finalised.
        # +faststart only runs its second pass on a clean 'q' exit.
        # NOTE: no -copyts here — HLS start timestamps are large and non-zero,
        # and the mp4 muxer turns those into a huge initial edit/decode time
        # that players show as a long blank lead-in. .ts keeps -copyts because
        # matching PTS is what makes split parts line up on concat.
        cmd += ["-movflags", "+faststart+frag_keyframe"]
    else:
        cmd += ["-copyts"]
    cmd += [output_path]
    return _popen_ffmpeg(cmd)


# ── StreamRecorder ────────────────────────────────────────────────────────────

# Low-disk guard thresholds (user-configurable via Settings): with the guard
# enabled, all recordings stop and no new ones may start once free space drops
# below the stop threshold; they stay blocked until free space climbs back up
# to the (higher) resume threshold. The gap between the two is a hysteresis
# margin — without it, a recording that trips the guard would immediately be
# allowed to restart the moment a few MB free back up, re-trip on the next
# tick, and loop forever (see CHANGELOG).
LOW_DISK_STOP_GB_DEFAULT = 20
LOW_DISK_RESUME_GB_DEFAULT = 40

# Longest total stall (per ad break) the stall detector will excuse because the
# relay is filtering Twitch's stitched ads out of the stream. A preroll is ~30 s
# and a multi-ad pod can run longer, so the 60 s hard-kill would otherwise fire
# during a perfectly healthy recording — the ad fix would turn into "Twitch
# recordings never start". Bounded, and only granted while the relay reports it
# is actively filtering, so a genuinely hung connect is still caught.
AD_GRACE_MAX = 300.0


class StreamRecorder:
    def __init__(self):
        self.streamers: dict[str, StreamerConfig] = {}
        self.ffmpeg_path: str = ""
        self.output_dir: str  = os.path.expanduser("~/Videos/StreamingHub")
        self.max_size_mb: Optional[int] = None
        self.check_interval: int = 30

        self.on_status_change: Optional[Callable[[str, StreamerStatus, str], None]] = None
        # (title, body, streamer_key=None). streamer_key is "site:name" for
        # per-stream events (started/stopped/dropped/downgraded) so the UI can
        # VIP-filter.
        self.on_notification:  Optional[Callable[..., None]] = None
        self.on_log:           Optional[Callable[[str], None]] = None

        # Relay reports segments that expired before they could be downloaded
        # (bandwidth saturated). Always logged; notification is opt-out.
        self.gap_warnings_enabled: bool = True
        self._gap_warn_ts: dict[str, float] = {}

        # Low-disk guard: when enabled, every recording is stopped and new ones
        # are refused while the output drive is below low_disk_stop_gb; it
        # stays tripped until free space climbs back up to low_disk_resume_gb.
        self.low_disk_guard_enabled: bool = False
        self.low_disk_stop_gb: float = LOW_DISK_STOP_GB_DEFAULT
        self.low_disk_resume_gb: float = LOW_DISK_RESUME_GB_DEFAULT
        self._low_disk_tripped: bool = False   # guard is currently blocking
        self._low_disk_log_ts: float = 0.0     # throttle refused-start log lines

        # Quality caps: the relay asks effective_quality(label) for the max
        # variant height each time a master playlist is fetched (recording
        # start/restart). Per-streamer override beats global; an auto-downgrade
        # (session-only) beats both but never applies to streams the user
        # capped manually.
        self.quality_global: int = 0                 # 0 = unlimited
        self.quality_overrides: dict[str, int] = {}  # label → height (app-owned)
        self.auto_downgrade_enabled: bool = False
        self._session_q: dict[str, int] = {}         # label → downgraded height
        self._gap_window: dict[str, list] = {}       # label → [start_ts, sec_lost]
        self._downgrade_ts: dict[str, float] = {}    # label → last downgrade time

        import hls_relay
        hls_relay.set_gap_callback(self._on_relay_gap)
        hls_relay.set_quality_callback(self.effective_quality)

        self._lock    = threading.Lock()
        # Per-group monitor flags — one thread per group ("recorder", "saved")
        self._running: dict[str, bool] = {"recorder": False, "saved": False}
        # Always-on session watcher — handles split/stall/exit even when the
        # monitor is off (e.g. user clicked REC without starting monitoring).
        self._session_watcher_started = False

        # Every ffmpeg process ever launched, independent of which one (if any)
        # a StreamerConfig currently references. stop_all_recordings kills from
        # this list rather than trusting cfg.session bookkeeping alone, so a
        # stream whose tracked session got out of sync with reality (e.g. a bug
        # that let two processes get launched for one split) can't leave an
        # orphan running and consuming bandwidth/disk after "stop all".
        self._all_procs: list[subprocess.Popen] = []
        self._all_procs_lock = threading.Lock()

    def _on_relay_gap(self, label: str, missed: int, seconds: float):
        """Relay callback (prefetch thread): segments expired unfetched."""
        self._log(f"⚠ {label}: {missed} segment(s) (~{seconds:.0f}s) lost — "
                  f"download can't keep up with the live stream")
        self._maybe_downgrade(label, seconds)
        if not self.gap_warnings_enabled or not self.on_notification:
            return
        now = time.time()
        if now - self._gap_warn_ts.get(label, 0.0) < 60:
            return  # at most one toast per stream per minute
        self._gap_warn_ts[label] = now
        # Defer the toast: when a stream simply ends, the last live-edge
        # segments expire unfetched and look exactly like bandwidth loss. Wait a
        # few seconds and only notify if it is STILL recording — that rules out
        # the "stream just ended" false positive. (The gap is always logged
        # above regardless.)
        try:
            site, name = label.split(":", 1)
            pretty = f"{name} ({site})"
        except ValueError:
            pretty = label

        def _deferred(lbl=label, secs=seconds, pretty=pretty):
            time.sleep(5)
            cfg = self.streamers.get(lbl)
            if not cfg or not cfg.session:
                return  # stream ended in the meantime → it was just going offline
            if self.on_notification:
                self.on_notification(
                    "Dropped segments",
                    f"{pretty}: ~{secs:.0f}s of video lost — your internet "
                    f"bandwidth can't keep up with all active recordings.", lbl)
        threading.Thread(target=_deferred, daemon=True,
                         name=f"gap-notify-{label}").start()

    # ── Quality caps & auto-downgrade ─────────────────────────────────────────

    # Downgrade ladder, thresholds: a stream losing ≥10 s of video within a
    # 60 s window steps down one rung; 2 min cooldown after each step so the
    # restart's own instability doesn't immediately trigger the next one.
    _DOWNGRADE_STEPS = (720, 480, 240)
    _DOWNGRADE_WINDOW = 60.0
    _DOWNGRADE_THRESHOLD = 10.0
    _DOWNGRADE_COOLDOWN = 120.0

    def effective_quality(self, label: str) -> int:
        """Max variant height for a stream (relay callback). 0 = unlimited."""
        ov = self.quality_overrides
        return (self._session_q.get(label)
                or ov.get(label) or ov.get(label.lower())
                or self.quality_global or 0)

    def _reset_session_quality(self, cfg):
        """Forget any auto-downgrade when a recording ends naturally — the
        next session starts fresh at the configured quality."""
        label = f"{cfg.site}:{cfg.name}"
        self._session_q.pop(label, None)
        self._gap_window.pop(label, None)

    def _maybe_downgrade(self, label: str, seconds: float):
        """Accumulate segment losses; if a stream persistently can't keep up,
        restart it one quality step lower (session-only, opt-in)."""
        if not self.auto_downgrade_enabled:
            return
        ov = self.quality_overrides
        if label in ov or label.lower() in ov:
            return  # user pinned a quality manually — respect it
        now = time.time()
        if now - self._downgrade_ts.get(label, 0.0) < self._DOWNGRADE_COOLDOWN:
            return
        w = self._gap_window.get(label)
        if not w or now - w[0] > self._DOWNGRADE_WINDOW:
            w = [now, 0.0]
            self._gap_window[label] = w
        w[1] += seconds
        if w[1] < self._DOWNGRADE_THRESHOLD:
            return
        self._gap_window.pop(label, None)
        self._downgrade_ts[label] = now
        cur = self._session_q.get(label) or self.quality_global or 0
        nxt = next((s for s in self._DOWNGRADE_STEPS if not cur or s < cur), None)
        if nxt is None:
            self._log(f"⬇ {label}: already at lowest quality and still "
                      f"losing segments — bandwidth is saturated")
            return
        cfg = self.streamers.get(label)
        if not cfg or not cfg.session or not cfg.session.process:
            return
        self._session_q[label] = nxt
        cfg.restart_count = 0  # quality restarts don't burn the crash budget
        self._log(f"⬇ Auto-downgrading {label} to {nxt}p — kept losing "
                  f"segments; restarting recording")
        if self.on_notification:
            self.on_notification(
                "Quality downgraded",
                f"{label} kept losing segments — restarting at {nxt}p.", label)
        graceful_stop(cfg.session.process, timeout=5)
        # _handle_ffmpeg_exit auto-restarts; the relay then asks
        # effective_quality() again and picks the lower variant.

    def add_streamer(self, name: str, site: str, group: str = "recorder",
                     quiet: bool = False):
        """`quiet` skips the log line — used when bulk-registering a large
        watchlist (1500+ lines would flood the Activity Log)."""
        key = f"{site}:{name.lower()}"
        with self._lock:
            cfg = self.streamers.get(key)
            if cfg is None:
                cfg = StreamerConfig(name=name.lower(), site=site)
                self.streamers[key] = cfg
            cfg.groups.add(group)
        if not quiet:
            self._log(f"Added {site}/{name} [{group}]")

    def remove_streamer(self, name: str, site: str, group: str = "recorder"):
        key = f"{site}:{name.lower()}"
        killed = None
        with self._lock:
            cfg = self.streamers.get(key)
            if not cfg:
                return
            cfg.groups.discard(group)
            if cfg.groups:
                self._log(f"Removed {site}/{name} [{group}] (still in {cfg.groups})")
                return
            self.streamers.pop(key, None)
            killed = cfg.session
            cfg.session = None
        if killed:
            # Session is already detached — flush it in the background so
            # GUI-thread callers don't freeze on graceful_stop.
            threading.Thread(target=self._kill_session, args=(killed,),
                             daemon=True, name=f"kill-{key}").start()
        self._log(f"Removed {site}/{name}")

    def start_monitor(self, group: Optional[str] = None) -> bool:
        """Start monitor thread(s). With no arg, starts both 'recorder' and 'saved'.
        Returns False when startup failed (so the GUI doesn't show MONITORING)."""
        groups = [group] if group else ["recorder", "saved"]
        try:
            self.ffmpeg_path = find_ffmpeg()
            self._log(f"ffmpeg: {self.ffmpeg_path}")
        except FileNotFoundError as e:
            self._log(f"ERROR: {e}")
            if self.on_notification:
                self.on_notification("FFmpeg Missing", str(e))
            return False
        os.makedirs(self.output_dir, exist_ok=True)
        for g in groups:
            if self._running.get(g):
                continue
            self._running[g] = True
            threading.Thread(target=self._monitor_loop, args=(g,),
                             daemon=True, name=f"mon-{g}").start()
            self._log(f"Monitor [{g}] started.")
        return True

    def stop_monitor(self, group: Optional[str] = None):
        """Stop monitor thread(s) and kill their sessions. With no arg, stops both."""
        groups = [group] if group else ["recorder", "saved"]
        for g in groups:
            self._running[g] = False
        with self._lock:
            victims = []
            for cfg in self.streamers.values():
                if not cfg.session:
                    continue
                # Only kill sessions whose groups are ALL being stopped (so a
                # shared-group stream keeps recording under the other monitor)
                if cfg.groups.issubset(set(groups)) or not cfg.groups:
                    victims.append(cfg.session)
                    cfg.session = None
                    cfg.stop_requested = True
        # Kill OUTSIDE the lock (so monitor/GUI threads aren't blocked) and in
        # parallel — graceful_stop waits up to ~15 s per process, so a serial
        # loop over many recordings froze the app for minutes.
        threads = [
            threading.Thread(target=self._kill_session, args=(s,), daemon=True)
            for s in victims
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        for g in groups:
            self._log(f"Monitor [{g}] stopped.")

    def start_recording(self, name: str, site: str) -> bool:
        key = f"{site}:{name.lower()}"
        with self._lock:
            cfg = self.streamers.get(key)
            if not cfg:
                return False
            if cfg.session:
                self._log(f"Already recording {name}")
                return False
            self._set_status(cfg, StreamerStatus.CHECKING, "")

        # Ensure ffmpeg is available (may not be set if monitor is off)
        if not self.ffmpeg_path:
            try:
                self.ffmpeg_path = find_ffmpeg()
                self._log(f"ffmpeg: {self.ffmpeg_path}")
            except FileNotFoundError as e:
                self._log(f"ERROR: {e}")
                with self._lock:
                    self._set_status(cfg, StreamerStatus.ERROR, str(e))
                return False
        os.makedirs(self.output_dir, exist_ok=True)

        self._log(f"Checking if {name} ({site}) is live...")
        url = get_stream_url(site, name, thorough=True)
        if not url:
            with self._lock:
                self._set_status(cfg, StreamerStatus.OFFLINE, "")
            self._log(f"{name} ({site}) is not live — cannot record.")
            return False
        with self._lock:
            cfg.stream_url = url
        self._begin_recording(cfg, url)
        return True

    def stop_recording(self, name: str, site: str):
        key = f"{site}:{name.lower()}"
        with self._lock:
            cfg = self.streamers.get(key)
            if not cfg or not cfg.session:
                return
            session = cfg.session
            cfg.session = None
            cfg.stop_requested = True
            # Always set OFFLINE after explicit stop to avoid triggering
            # auto-rec again in the GUI (user intentionally stopped)
            cfg.stream_url = ""
            self._reset_session_quality(cfg)
            self._set_status(cfg, StreamerStatus.OFFLINE, "")
        self._kill_session(session)
        self._log(f"Stopped recording {name} ({site})")

    def stop_all_recordings(self) -> int:
        """Force-stop every active download on every site without touching
        the monitor threads. Returns how many sessions were stopped."""
        with self._lock:
            victims = []
            tracked_procs = set()
            for cfg in self.streamers.values():
                if not cfg.session:
                    continue
                victims.append(cfg.session)
                if cfg.session.process:
                    tracked_procs.add(cfg.session.process)
                cfg.session = None
                cfg.stop_requested = True
                # OFFLINE so the GUI doesn't immediately auto-rec it again
                cfg.stream_url = ""
                self._reset_session_quality(cfg)
                self._set_status(cfg, StreamerStatus.OFFLINE, "")
        # Kill outside the lock and in parallel (same as stop_monitor)
        threads = [
            threading.Thread(target=self._kill_session, args=(s,), daemon=True)
            for s in victims
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)

        # Safety net: kill any launched process that's still alive but NOT
        # referenced by any cfg.session — an orphan left over from a bug that
        # let two processes get launched for the same split/restart (only the
        # last writer wins cfg.session; the loser used to run forever, immune
        # to this function, invisible to the low-disk guard). Sweeping the
        # full launch history instead of trusting the per-stream bookkeeping
        # means "stop everything" really means everything.
        with self._all_procs_lock:
            live = [p for p in self._all_procs if p.poll() is None]
            self._all_procs = live
            orphans = [p for p in live if p not in tracked_procs]
        if orphans:
            self._log(f"⚠ Found {len(orphans)} orphaned recorder process(es) "
                      f"not tracked by any streamer — force-killing.")
            orphan_threads = [
                threading.Thread(target=graceful_stop, args=(p,),
                                 kwargs={"timeout": 5}, daemon=True)
                for p in orphans
            ]
            for t in orphan_threads:
                t.start()
            for t in orphan_threads:
                t.join(timeout=15)

        self._log(f"Stopped all downloads ({len(victims)} active"
                  f"{f', {len(orphans)} orphaned' if orphans else ''}).")
        return len(victims) + len(orphans)

    # ── Low-disk guard ────────────────────────────────────────────────────────

    def _disk_free_gb(self) -> Optional[float]:
        """Free space (GB) on the drive holding output_dir, or None if it
        can't be determined (never block recordings on a probe failure)."""
        path = self.output_dir
        try:
            # output_dir may not exist yet — walk up to the nearest existing dir
            while path and not os.path.exists(path):
                parent = os.path.dirname(path)
                if parent == path:
                    break
                path = parent
            return shutil.disk_usage(path).free / (1024 ** 3)
        except Exception:
            return None

    def low_disk_blocked(self) -> Optional[float]:
        """If the guard is currently tripped, return the current free GB;
        otherwise None (not blocked). Reads the tripped flag maintained by
        _enforce_low_disk_guard — it does not itself decide trip/resume, so
        callers between ticks see a stable answer instead of re-deciding
        against a single threshold (which is what caused the restart loop:
        see LOW_DISK_STOP_GB_DEFAULT / LOW_DISK_RESUME_GB_DEFAULT above)."""
        if not self.low_disk_guard_enabled or not self._low_disk_tripped:
            return None
        return self._disk_free_gb()

    def _enforce_low_disk_guard(self):
        """Called once per monitor/watcher tick. Hysteresis: trips when free
        space drops below low_disk_stop_gb, stays tripped (blocking all
        starts) until free space climbs back up to low_disk_resume_gb. The
        gap between the two thresholds stops the guard from flapping — a
        single shared threshold would let a just-resumed recording eat the
        sliver of headroom and re-trip on the very next tick."""
        if not self.low_disk_guard_enabled:
            self._low_disk_tripped = False
            return
        free = self._disk_free_gb()
        if free is None:
            return   # never block on a probe failure
        if self._low_disk_tripped:
            if free >= self.low_disk_resume_gb:
                self._low_disk_tripped = False
                self._log(f"✓ Disk space recovered — {free:.1f} GB free "
                          f"(>= {self.low_disk_resume_gb:.0f} GB resume "
                          f"threshold) — recordings are allowed again.")
            return
        if free < self.low_disk_stop_gb:
            self._low_disk_tripped = True
            with self._lock:
                has_active = any(c.session for c in self.streamers.values())
            self._log(f"⛔ LOW DISK: {free:.1f} GB free on the output drive "
                      f"(< {self.low_disk_stop_gb:.0f} GB) — stopping all "
                      f"downloads; new recordings blocked until free space "
                      f"reaches {self.low_disk_resume_gb:.0f} GB or the guard "
                      f"is disabled in Settings.")
            if self.on_notification:
                self.on_notification(
                    "Low disk space",
                    f"Only {free:.1f} GB free — all recordings stopped. "
                    f"Recording resumes automatically at "
                    f"{self.low_disk_resume_gb:.0f} GB free (or disable the "
                    f"disk guard).")
            if has_active:
                self.stop_all_recordings()

    # Live checks for due streamers run in a small shared pool: the old serial
    # pass meant one slow site response delayed every other check AND the
    # split/stall housekeeping of active sessions.
    _CHECK_POOL_SIZE = 8
    # Watchlist sweeps can cover hundreds of entries; YouTube resolves through
    # yt-dlp and is the slow one, so keep the fan-out modest.
    _SCAN_POOL_SIZE = 6

    def _monitor_loop(self, group: str):
        """One pass per 5s tick: session housekeeping for every streamer
        (serial, local, fast), then live checks for the ones whose
        check_interval is due — those run in parallel in a small pool.

        The 'saved' group uses a bulk scanner instead — the recorder group's
        per-tick pass doesn't scale to watchlists with hundreds of entries."""
        pool = None
        try:
            if group == "saved":
                self._saved_monitor_loop()
                return
            pool = ThreadPoolExecutor(max_workers=self._CHECK_POOL_SIZE,
                                      thread_name_prefix=f"chk-{group}")
            while self._running.get(group):
                self._enforce_low_disk_guard()
                with self._lock:
                    configs = [c for c in self.streamers.values() if group in c.groups]
                now = time.time()
                due = []
                for cfg in configs:
                    if not self._running.get(group):
                        break
                    # One bad stream/session must never kill the whole loop
                    try:
                        self._session_housekeeping(cfg)
                    except Exception:
                        logger.exception(f"[mon-{group}] housekeeping failed "
                                         f"for {cfg.site}/{cfg.name}")
                    if (not cfg.session
                            and now - cfg.last_checked >= self.check_interval):
                        cfg.last_checked = now   # claim before submitting
                        due.append(cfg)
                if due and self._running.get(group):
                    futs = [pool.submit(self._check_online_safe, c) for c in due]
                    _futures_wait(futs, timeout=90)
                time.sleep(5)
        except Exception as e:
            logger.exception(f"Monitor [{group}] crashed")
            self._log(f"Monitor [{group}] CRASHED: {e!r} — see streaminghub.log (%LOCALAPPDATA%\\StreamingHub)")
        finally:
            self._running[group] = False
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)

    def _session_housekeeping(self, cfg: StreamerConfig):
        """Split/stall/exit handling for an active session (fast, no network).
        Locked per-streamer: a streamer in both the "recorder" and "saved"
        groups gets ticked by two monitor threads, and this path launches
        replacement ffmpeg processes (split/restart) — without the lock both
        threads can race past the same split/exit check and each launch one,
        orphaning whichever loses the cfg.session assignment (see
        StreamerConfig.session_lock)."""
        if not cfg.session:
            return
        with cfg.session_lock:
            if not cfg.session:
                return
            self._check_split(cfg)
            if cfg.session and cfg.session.process:
                if cfg.session.process.poll() is not None:
                    self._handle_ffmpeg_exit(cfg)
                else:
                    self._check_stall(cfg)

    def _check_online_safe(self, cfg: StreamerConfig):
        try:
            self._check_online(cfg)
        except Exception:
            logger.exception(f"live check failed for {cfg.site}/{cfg.name}")

    def _check_online(self, cfg: StreamerConfig):
        if cfg.session:
            return
        prev, prev_detail = cfg.status, cfg.error_message
        self._set_status(cfg, StreamerStatus.CHECKING, "")
        live = is_live(cfg.site, cfg.name)
        # Re-check session after the slow network call — auto-rec may have
        # started a recording while we were checking.
        if cfg.session:
            return
        if live is None:
            # The check FAILED (network/parse error). That is not evidence of
            # being offline: restore the previous status so the streamer stays
            # watched and gets re-checked on the next tick.
            self._log(f"{cfg.name} ({cfg.site}): live check failed — keeping "
                      f"previous status ({prev.value}).")
            self._set_status(cfg, prev, prev_detail)
            return
        if not live:
            cfg.stream_url = ""
            self._set_status(cfg, StreamerStatus.OFFLINE, "")
            return
        url = get_stream_url(cfg.site, cfg.name)
        if cfg.session:
            return
        # Live is the authoritative answer; a failed URL resolve just means
        # auto-rec/manual REC has to resolve again (it retries harder anyway).
        cfg.stream_url = url or ""
        self._set_status(cfg, StreamerStatus.ONLINE, "")

    def _drain_stderr(self, proc: Optional[subprocess.Popen], name: str):
        """Forward a recorder process's stderr to the log from a daemon
        thread. EVERY launch path needs one: an undrained stderr pipe fills
        up (~64 KB) and blocks ffmpeg mid-write, which stalls the recording
        until the stall detector kills it."""
        if proc is None or proc.stderr is None:
            return
        def _pump(p=proc, n=name):
            try:
                for line in p.stderr:
                    decoded = line.decode("utf-8", errors="replace").strip()
                    if decoded:
                        self._log(f"[ffmpeg/{n}] {decoded}")
            except Exception:
                pass
        threading.Thread(target=_pump, daemon=True,
                         name=f"stderr-{name}").start()

    def _launch_proc(self, cfg: StreamerConfig, output_path: str,
                     stream_url: str,
                     container: str = "ts") -> Optional[subprocess.Popen]:
        """Start the recording process. Every site takes the same route:
        resolver → relay → ffmpeg -c copy."""
        proc = launch_ffmpeg_hls(stream_url, output_path, self.ffmpeg_path,
                                 site=cfg.site,
                                 label=f"{cfg.site}:{cfg.name}",
                                 container=container)
        self._drain_stderr(proc, cfg.name)
        if proc is not None:
            with self._all_procs_lock:
                # Prune exited processes here (rather than a separate timer)
                # so the list can't grow unbounded over a long-running session.
                self._all_procs = [p for p in self._all_procs if p.poll() is None]
                self._all_procs.append(proc)
        return proc

    def _saved_monitor_loop(self):
        """Watchlist monitor: 5s session housekeeping tick + a bulk status
        scan every check_interval, run in a worker thread so housekeeping
        stays responsive during the sweep."""
        try:
            last_scan = 0.0
            scan_thread: Optional[threading.Thread] = None
            while self._running.get("saved"):
                self._enforce_low_disk_guard()
                with self._lock:
                    configs = [c for c in self.streamers.values() if "saved" in c.groups]
                for cfg in configs:
                    if not self._running.get("saved"):
                        break
                    if not cfg.session:
                        continue
                    try:
                        self._check_split(cfg)
                        if cfg.session and cfg.session.process:
                            if cfg.session.process.poll() is not None:
                                self._handle_ffmpeg_exit(cfg)
                            else:
                                self._check_stall(cfg)
                    except Exception:
                        logger.exception(f"[mon-saved] housekeeping failed for "
                                         f"{cfg.site}/{cfg.name}")
                now = time.time()
                if ((scan_thread is None or not scan_thread.is_alive())
                        and now - last_scan >= self.check_interval):
                    last_scan = now
                    scan_thread = threading.Thread(target=self._scan_saved_pass,
                                                   daemon=True, name="watchlist-scan")
                    scan_thread.start()
                time.sleep(5)
        except Exception as e:
            logger.exception("Monitor [saved] crashed")
            self._log(f"Monitor [saved] CRASHED: {e!r} — see streaminghub.log (%LOCALAPPDATA%\\StreamingHub)")
        finally:
            self._running["saved"] = False

    def _scan_saved_pass(self):
        try:
            self._scan_saved_pass_inner()
        except Exception as e:
            logger.exception("Watchlist scan crashed")
            self._log(f"Watchlist scan CRASHED: {e!r} — see streaminghub.log (%LOCALAPPDATA%\\StreamingHub)")

    def _scan_saved_pass_inner(self):
        """One bulk status pass over the whole watchlist: every entry gets an
        is_live() check through a small thread pool. Entries with an active
        session are skipped, and a status only changes on a DEFINITIVE
        True/False — a None (check failed) keeps the previous status, so a
        network blip never empties the live list."""
        running = lambda: self._running.get("saved", False)
        t0 = time.time()
        with self._lock:
            configs = [c for c in self.streamers.values()
                       if "saved" in c.groups and not c.session]
        if not configs:
            return
        self._log(f"Watchlist scan started ({len(configs)} streamers)…")

        totals: dict[str, int] = {}
        counts: dict[str, int] = {}
        for c in configs:
            totals[c.site] = totals.get(c.site, 0) + 1
            counts.setdefault(c.site, 0)
        done = 0
        failed = 0

        def check(cfg: StreamerConfig):
            return cfg, is_live(cfg.site, cfg.name)

        with ThreadPoolExecutor(max_workers=self._SCAN_POOL_SIZE,
                                thread_name_prefix="watch-scan") as pool:
            futures = [pool.submit(check, c) for c in configs]
            for fut in as_completed(futures):
                if not running():
                    pool.shutdown(wait=False, cancel_futures=True)
                    break
                try:
                    cfg, live = fut.result()
                except Exception:
                    logger.exception("[watchlist-scan] check failed")
                    failed += 1
                    continue
                done += 1
                if done % 100 == 0:
                    self._log(f"Watchlist scan: {done}/{len(configs)} checked…")
                if live is None:
                    failed += 1
                    continue  # check failed — keep previous status
                counts[cfg.site] = counts.get(cfg.site, 0) + int(live)
                self._apply_scan_status(cfg, live)

        if running():
            parts = [f"{SITE_TAGS.get(s, s.upper())} {counts.get(s, 0)}/{n} live"
                     for s, n in sorted(totals.items())]
            tail = f", {failed} check(s) failed" if failed else ""
            self._log(f"Watchlist scan done: {', '.join(parts)}{tail} "
                      f"({time.time() - t0:.0f}s)")

    def _apply_scan_status(self, cfg: StreamerConfig, live: bool):
        """Apply a DEFINITIVE live/offline answer. Never call this with a
        failed check — see _scan_saved_pass_inner."""
        with self._lock:
            if cfg.session:
                return
            new = StreamerStatus.ONLINE if live else StreamerStatus.OFFLINE
            if not live:
                cfg.stream_url = ""
            if cfg.status != new:
                self._set_status(cfg, new, "")

    def _begin_recording(self, cfg: StreamerConfig, stream_url: str):
        # Serialised with _session_housekeeping (same per-streamer lock): manual
        # REC, auto-rec, and the delayed auto-restart can all reach this, and
        # without the lock two callers racing here would both pass the
        # `cfg.session` check below and each launch an ffmpeg process —
        # exactly the orphaned-process bug this lock exists to prevent.
        with cfg.session_lock:
            self._begin_recording_locked(cfg, stream_url)

    def _begin_recording_locked(self, cfg: StreamerConfig, stream_url: str):
        if cfg.session:
            return   # another thread already started a session for this streamer
        # Low-disk guard: refuse every start (manual REC, auto-rec, restart)
        # while the output drive is below the threshold.
        free = self.low_disk_blocked()
        if free is not None:
            self._low_disk_tripped = True
            now = time.time()
            if now - self._low_disk_log_ts >= 60:   # don't spam per stream/tick
                self._low_disk_log_ts = now
                self._log(f"⛔ Not recording {cfg.name} ({cfg.site}): only "
                          f"{free:.1f} GB free (guard resumes at "
                          f"{self.low_disk_resume_gb:.0f} GB). Free up space "
                          f"or disable the disk guard.")
            self._set_status(cfg, StreamerStatus.ERROR,
                             f"Low disk: {free:.1f} GB free")
            return
        cfg.stop_requested = False
        label = f"{cfg.site}:{cfg.name}"
        session = RecordingSession(
            streamer_name=cfg.name, site=cfg.site,
            output_dir=self.output_dir, max_size_mb=self.max_size_mb,
            stream_url=stream_url,
            # Fixed for the whole session (all parts). A later session for the
            # same stream re-asks, so anything the relay learned in the
            # meantime is picked up on the next recording/restart.
            container=detect_container(cfg.site, label),
        )
        output_path          = build_output_path(session)
        session.current_file = output_path
        session.start_time   = time.time()
        session.last_size_change = time.time()

        try:
            proc = self._launch_proc(cfg, output_path, stream_url,
                                     container=session.container)

            if proc is None:
                self._set_status(cfg, StreamerStatus.ERROR, "Could not start ffmpeg")
                return

            session.process = proc
            cfg.session     = session
            self._set_status(cfg, StreamerStatus.RECORDING, output_path)
            self._ensure_session_watcher()
            self._log(f"Recording {cfg.site}/{cfg.name} → {output_path}")
            if self.on_notification:
                self.on_notification("Recording Started",
                                     f"{cfg.name} ({cfg.site}) is now recording.",
                                     label)
        except Exception as e:
            self._set_status(cfg, StreamerStatus.ERROR, str(e))
            self._log(f"Recording failed for {cfg.name}: {e}")

    def _ensure_session_watcher(self):
        """Lazy-start the always-on session watcher on the first recording."""
        if self._session_watcher_started:
            return
        self._session_watcher_started = True
        threading.Thread(target=self._session_watch_loop,
                         daemon=True, name="session-watcher").start()
        self._log("Session watcher started.")

    def _session_watch_loop(self):
        """Handles split, stall detection, and ffmpeg-exit → OFFLINE
        transitions for any active session WHEN THE MONITOR IS OFF.
        When the monitor is running it already does these checks, so this
        loop idles to avoid duplicated work and race conditions."""
        while True:
            time.sleep(60)
            # Skip entirely while any monitor is running — it handles sessions
            if any(self._running.values()):
                continue
            self._enforce_low_disk_guard()
            with self._lock:
                active = [c for c in self.streamers.values() if c.session]
            for cfg in active:
                if not cfg.session:
                    continue
                try:
                    self._check_split(cfg)
                    if cfg.session and cfg.session.process:
                        if cfg.session.process.poll() is not None:
                            self._handle_ffmpeg_exit(cfg)
                        else:
                            self._check_stall(cfg)
                except Exception as e:
                    self._log(f"session-watcher error for {cfg.name}: {e}")

    def _check_split(self, cfg: StreamerConfig):
        session = cfg.session
        if not session or not session.max_size_mb or not session.current_file:
            return
        try:
            size_mb = os.path.getsize(session.current_file) / (1024 * 1024)
        except OSError:
            return
        if size_mb < session.max_size_mb:
            return
        self._log(f"Split {cfg.name}: {size_mb:.0f}/{session.max_size_mb} MB")
        # Graceful stop so the container is finalised before we open the next
        # part: the .ts trailer, or the .mp4 moov/faststart pass. Each part is
        # written by its own ffmpeg process starting at an HLS segment (i.e.
        # keyframe) boundary, so parts are independently playable in both
        # containers — nothing is cut mid-fragment.
        graceful_stop(session.process, timeout=10)
        # First split: the unsuffixed part-1 file becomes _part001 so the set
        # reads _part001/_part002/… Done synchronously right after the handle
        # closes to minimise the window where the pipeline could grab it.
        if session.part == 1 and session.current_file and session.base_name:
            first = _part_path(session, 1, force_tag=True)
            try:
                os.replace(session.current_file, first)
            except OSError as e:
                self._log(f"{cfg.name}: couldn't rename first part to _part001: {e}")
        session.part += 1
        if self.low_disk_blocked() is not None:
            # Low-disk guard tripped between ticks — don't open the next part.
            cfg.session = None
            self._set_status(cfg, StreamerStatus.OFFLINE, "")
            return
        url = get_stream_url(cfg.site, cfg.name) or session.stream_url
        if url:
            output_path          = build_output_path(session)
            session.current_file = output_path
            session.stream_url   = url
            session.last_size    = 0
            session.last_size_change = time.time()
            try:
                proc = self._launch_proc(cfg, output_path, url,
                                         container=session.container)
                if proc:
                    session.process = proc
                    self._set_status(cfg, StreamerStatus.RECORDING, output_path)
                    self._log(f"Part {session.part} → {output_path}")
            except Exception as e:
                self._set_status(cfg, StreamerStatus.ERROR, str(e))
        else:
            cfg.session = None
            self._set_status(cfg, StreamerStatus.OFFLINE, "")

    def _ad_break_active(self, cfg: StreamerConfig) -> bool:
        """True while the relay is filtering stitched ads for this stream.

        Twitch-only in practice; the relay only ever reports it for streams
        whose ads it is actually removing. Goes False within seconds of the
        playlist no longer being refreshed, which is what keeps the stall
        detector able to spot a hung connection.
        """
        try:
            import hls_relay
            fn = getattr(hls_relay, "ads_active", None)
            return bool(fn) and bool(fn(f"{cfg.site}:{cfg.name}"))
        except Exception:
            return False

    def _check_stall(self, cfg: StreamerConfig):
        """Kill ffmpeg if the output file hasn't grown for 60 seconds."""
        session = cfg.session
        if not session or not session.current_file:
            return
        try:
            size = os.path.getsize(session.current_file)
        except OSError:
            # File not created (yet). Treat as 0 bytes so the stall clock keeps
            # running — an early return here made a recorder that never writes
            # its output file (hung connect) undetectable: RECORDING forever.
            size = 0
        now = time.time()
        if size > session.last_size:
            session.last_size = size
            session.last_size_change = now
            session.stall_probed = False     # growing again — re-arm the probe
            session.ad_grace_used = 0.0      # ad break over — refill the budget
            return
        # Twitch stitches its ads into the stream and the relay filters them
        # out, so a healthy recording writes NOTHING for the length of an ad
        # break — a ~30 s preroll on every new session, longer for a multi-ad
        # pod. Excuse that time instead of hard-killing ffmpeg over it, but
        # only while the relay says it is really filtering ads right now, and
        # only up to AD_GRACE_MAX per break, so an ad break that never ends is
        # still caught.
        if session.ad_grace_used < AD_GRACE_MAX and self._ad_break_active(cfg):
            session.ad_grace_used += max(0.0, now - session.last_size_change)
            session.last_size_change = now   # 60 s clock restarts after the ads
            session.stall_probed = False
            return
        # Allow 60s grace period (stream buffering, brief interruptions)
        stall_secs = now - session.last_size_change
        # Active offline probe: after a short stall, confirm via the resolver
        # ONCE (off the monitor thread so housekeeping stays fast). If the
        # stream really ended, stop now instead of waiting out the full 60s —
        # this is what makes RECORDING→OFFLINE fast. If it's still live (just
        # buffering), we leave the recording alone and the 60s hard-kill below
        # remains as the backstop.
        if 20 <= stall_secs < 60 and not session.stall_probed:
            session.stall_probed = True
            threading.Thread(
                target=self._probe_offline_while_stalled, args=(cfg, session),
                daemon=True, name=f"stall-probe-{cfg.site}-{cfg.name}").start()
        if stall_secs < 60:
            return
        self._log(f"Stall detected for {cfg.name} — no data for {stall_secs:.0f}s, flushing ffmpeg")
        graceful_stop(session.process, timeout=5)
        # _handle_ffmpeg_exit will run on the next loop iteration
        # and handle restart logic

    def _probe_offline_while_stalled(self, cfg: "StreamerConfig", session):
        """Worker thread: a recording has stalled — ask the resolver whether the
        stream is still live. Only an explicit False stops the (reconnect-
        hanging) ffmpeg so _handle_ffmpeg_exit flips it to OFFLINE quickly.

        A None answer means the CHECK failed, not that the stream ended: never
        kill a healthy recording over a network blip. Re-arm and let the 60 s
        hard-kill in _check_stall stay the backstop."""
        # Bail if the session changed/ended while we were queued.
        if cfg.stop_requested or cfg.session is not session:
            return
        try:
            live = is_live(cfg.site, cfg.name)
        except Exception:
            session.stall_probed = False     # probe failed — allow a retry
            return
        if cfg.stop_requested or cfg.session is not session:
            return
        if live is False:
            self._log(f"{cfg.name} ({cfg.site}) confirmed offline while stalled — "
                      f"stopping recording.")
            if session.process:
                graceful_stop(session.process, timeout=5)
            # _session_housekeeping → _handle_ffmpeg_exit sets OFFLINE next tick.
        else:
            # Still live, or the check failed. Either way: let it keep going and
            # allow another probe if it stays stalled.
            session.stall_probed = False

    def _handle_ffmpeg_exit(self, cfg: StreamerConfig):
        if not cfg.session:
            return
        rc  = cfg.session.process.returncode if cfg.session.process else -1
        self._log(f"ffmpeg exited for {cfg.name} (rc={rc})")

        if rc in (0, 1) and cfg.restart_count < 3:
            cfg.restart_count += 1
            self._log(f"Auto-restarting {cfg.name} (attempt {cfg.restart_count}/3)...")
            cfg.session = None
            # Push last_checked forward to prevent monitor loop from
            # re-checking this streamer during the restart delay window
            cfg.last_checked = time.time() + 10

            def _delayed_restart(c=cfg):
                time.sleep(3)
                # Don't resurrect a session the user stopped or removed.
                if c.stop_requested or self.streamers.get(f"{c.site}:{c.name}") is not c:
                    return
                # Another recording may have been started while we waited
                if c.session:
                    return
                # Re-resolve the URL — after an ffmpeg exit the old one is
                # usually expired, and starting on a stale URL just burns a
                # restart attempt on a guaranteed failure. Retry once.
                new_url = get_stream_url(c.site, c.name)
                if not new_url:
                    time.sleep(3)
                    if c.stop_requested or c.session:
                        return
                    new_url = get_stream_url(c.site, c.name)
                if new_url:
                    c.stream_url = new_url
                    self._begin_recording(c, new_url)
                else:
                    c.restart_count = 0
                    self._set_status(c, StreamerStatus.OFFLINE, "")
            threading.Thread(target=_delayed_restart, daemon=True).start()
            return

        cfg.restart_count = 0
        cfg.session    = None
        cfg.stream_url = ""
        self._reset_session_quality(cfg)
        self._set_status(cfg, StreamerStatus.OFFLINE, "")
        if self.on_notification:
            self.on_notification("Recording Stopped",
                                 f"{cfg.name} ({cfg.site}) stream ended.",
                                 f"{cfg.site}:{cfg.name}")

    def _kill_session(self, session: RecordingSession):
        session.stopped = True
        # Graceful 'q' flush so the container trailer / moov is written —
        # a hard kill is what produced the corrupted files seen in the wild.
        graceful_stop(session.process, timeout=10)

    def _set_status(self, cfg: StreamerConfig, status: StreamerStatus, detail: str):
        cfg.status        = status
        cfg.error_message = detail if status == StreamerStatus.ERROR else ""
        if self.on_status_change:
            self.on_status_change(f"{cfg.site}:{cfg.name}", status, detail)

    def _log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        logger.info(msg)
        if self.on_log:
            self.on_log(f"[{ts}] {msg}")
