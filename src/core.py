"""
core.py — StreamingHub — shared runtime core.

Module-level setup every entry point needs (rotating file log, crash handler,
data-dir constants), plus the local HTTP control API (`_ApiHandler`) used by
the browser extension and the `shub_ctl.py` bot bridge.

There is no GUI here: StreamingHub renders its interface from `src/webui/`
inside a pywebview window (see `app.py`). This module deliberately imports no
GUI toolkit, so the API path stays usable headless.
"""

# Single source of truth for the running version. Shown in the header and
# compared against the latest GitHub release by the update checker.
# When cutting a release (see CONTRIBUTING.md), bump this to match the new tag.
APP_VERSION = "1.0"
GITHUB_REPO = "iluisgm/StreamingHub"   # owner/repo, used for the update check

import os
import sys
import hmac
import json
import threading
import contextlib
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import links
from recorder import StreamerStatus

# ── File logging ──────────────────────────────────────────────────────────────
# pythonw has no console (stderr is discarded), so without this any background
# thread error vanishes. Everything recorder.py / hls_relay.py logs — including
# monitor-crash tracebacks — lands in %LOCALAPPDATA%\StreamingHub\streaminghub.log,
# with the thread name. Falls back to the home directory when unavailable.
import logging
import faulthandler
from logging.handlers import RotatingFileHandler

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Logs live under %LOCALAPPDATA%\StreamingHub, NOT next to the source: the app
# dir is often cloud-synced (OneDrive), where sync file locks break the rotating
# handler's rollover rename and every log write causes sync churn.
_LOG_DIR = os.path.join(os.environ.get("LOCALAPPDATA")
                        or os.path.expanduser("~"), "StreamingHub")
try:
    os.makedirs(_LOG_DIR, exist_ok=True)
except OSError:
    _LOG_DIR = os.path.expanduser("~")
LOG_FILE = os.path.join(_LOG_DIR, "streaminghub.log")
try:
    _handler = RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=3,
                                   encoding="utf-8")
except OSError:
    LOG_FILE = os.path.join(os.path.expanduser("~"), "streaminghub.log")
    _handler = RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=3,
                                   encoding="utf-8")
_handler.setFormatter(logging.Formatter(
    "%(asctime)s %(threadName)-16s %(levelname)-7s %(message)s"))
logging.getLogger().addHandler(_handler)
logging.getLogger().setLevel(logging.INFO)
CRASH_FILE = os.path.join(os.path.dirname(LOG_FILE), "streaminghub_crash.log")
try:
    # faulthandler appends forever — start fresh once it grows past 1 MB
    _crash_mode = "a"
    try:
        if os.path.getsize(CRASH_FILE) > 1_000_000:
            _crash_mode = "w"
    except OSError:
        pass
    _crash_f = open(CRASH_FILE, _crash_mode)
    faulthandler.enable(_crash_f)
except OSError:
    pass


def _is_cloud_synced(path: str) -> bool:
    """True when `path` sits inside a OneDrive/Dropbox/Google Drive folder —
    cloud sync competes with recording bandwidth and its file locks interfere
    with file splitting and pipeline renames."""
    try:
        p = os.path.realpath(path).lower()
    except OSError:
        return False
    for env in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        root = os.environ.get(env)
        if root:
            try:
                if p.startswith(os.path.realpath(root).lower().rstrip("\\") + "\\"):
                    return True
            except OSError:
                pass
    return ("\\onedrive" in p or "\\dropbox" in p
            or "\\google drive" in p or "\\googledrive" in p)

if sys.platform == "win32":
    from tray_win import WinTray
else:
    WinTray = None  # type: ignore

# ── Stream quality caps ───────────────────────────────────────────────────────
# Display label ↔ max variant height (px); 0 = no cap (highest available).
QUALITY_OPTIONS = {
    "Unlimited (highest)": 0,
    "1080p": 1080,
    "720p":  720,
    "480p":  480,
}


def _quality_label(height: int) -> str:
    for lbl, h in QUALITY_OPTIONS.items():
        if h == height:
            return lbl
    return f"{height}p" if height else "Unlimited (highest)"


# ── Browser detection (for "Open in Browser" picker) ──────────────────────────
# Common Windows install locations per browser; first existing path wins.
_BROWSER_CANDIDATES = (
    ("Google Chrome", (r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
                        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
                        r"%LocalAppData%\Google\Chrome\Application\chrome.exe")),
    ("Microsoft Edge", (r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
                        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe")),
    ("Mozilla Firefox", (r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
                        r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe")),
    ("Brave", (r"%ProgramFiles%\BraveSoftware\Brave-Browser\Application\brave.exe",
               r"%ProgramFiles(x86)%\BraveSoftware\Brave-Browser\Application\brave.exe",
               r"%LocalAppData%\BraveSoftware\Brave-Browser\Application\brave.exe")),
    ("Opera", (r"%LocalAppData%\Programs\Opera\opera.exe",
               r"%ProgramFiles%\Opera\opera.exe")),
    ("Vivaldi", (r"%LocalAppData%\Vivaldi\Application\vivaldi.exe",
                 r"%ProgramFiles%\Vivaldi\Application\vivaldi.exe")),
)


def _detect_browsers() -> list:
    """Return [(display_name, exe_path), ...] for browsers installed on this PC."""
    found = []
    for name, paths in _BROWSER_CANDIDATES:
        for p in paths:
            ep = os.path.expandvars(p)
            if os.path.isfile(ep):
                found.append((name, ep))
                break
    return found

# ── Supported sites ───────────────────────────────────────────────────────────
# Canonical, lowercase site keys. Everything (config, API, filenames) uses
# exactly these three strings; the web shell imports this rather than
# redefining its own list.
SITES = ("twitch", "kick", "youtube")

# Site → short tag used on badges, in the dashboard and in output filenames.
SITE_TAGS = {"twitch": "TW", "kick": "KK", "youtube": "YT"}

# Site → profile URL template. YouTube addresses channels by @handle, so the
# stored username is always the BARE handle (no leading "@") — see _norm_name.
SITE_URLS = {
    "twitch":  "https://www.twitch.tv/{}",
    "kick":    "https://kick.com/{}",
    "youtube": "https://www.youtube.com/@{}",
}


def _parse_ver(s: str) -> tuple:
    """'v1.3' / '1.3.2' → (1, 3) / (1, 3, 2) for comparison. Junk → ()."""
    nums = []
    for part in str(s).lstrip("vV").split("."):
        part = "".join(c for c in part if c.isdigit())
        if not part:
            break
        nums.append(int(part))
    return tuple(nums)


# ── Local API server (browser-extension bridge) ───────────────────────────────

_API_PORT = 5300


def _norm_name(raw) -> str:
    """Canonical streamer key component: lowercase, trimmed, no leading '@'.

    YouTube handles are written '@someone' on the site and in its URLs, but the
    stored username is the bare handle — otherwise '@someone' and 'someone'
    become two different keys and /status never matches what /add wrote."""
    return str(raw or "").strip().lstrip("@").strip().lower()


class _ApiHandler(BaseHTTPRequestHandler):
    _app = None  # the WebCore instance; set once the shell is built

    # StreamerStatus → wire string, shared by /status and /streamers. Derived
    # from the enum so the two never drift — the enum's values ARE the wire
    # strings, so recorder.py must keep explicit string values (never auto()).
    _STATUS_STR = {st: st.value for st in StreamerStatus}

    def _auth_ok(self) -> bool:
        """When Settings has an API token, every request must present it in
        the X-Api-Token header (or ?token= for GET). Empty token (the
        default) keeps the API open exactly as before."""
        token = (getattr(getattr(self._app, "settings", None),
                         "api_token", "") or "").strip()
        if not token:
            return True
        sent = self.headers.get("X-Api-Token", "") or ""
        if not sent:
            qs = parse_qs(urlparse(self.path).query)
            sent = qs.get("token", [""])[0]
        return hmac.compare_digest(sent, token)

    def _rows_guard(self):
        """The web shell guards its shared dicts with _rows_lock; honor it here
        so an /add landing mid-iteration can't corrupt a state pass. Falls back
        to a no-op context when the core exposes no lock."""
        return getattr(self._app, "_rows_lock", None) or contextlib.nullcontext()

    def do_OPTIONS(self):
        self._cors(200)
        self.end_headers()

    def do_GET(self):
        if not self._auth_ok():
            self._json({"ok": False, "error": "unauthorized — set the API "
                        "token from StreamingHub Settings in this client"}, 401)
            return
        parsed = urlparse(self.path)
        if parsed.path == "/dashboard":
            # Aggregate per-site + totals snapshot (read-only — safe off the
            # UI thread, same as the /status reads below).
            self._json(self._app._api_dashboard())
            return
        if parsed.path == "/streamers":
            # Bulk snapshot of every Recorder + Watchlist streamer — one call
            # for clients that track many at once (extension badges).
            self._handle_streamers()
            return
        if parsed.path == "/links":
            # Identity groups + same-name suggestions (read-only snapshot).
            self._json(self._app._links_payload())
            return
        if parsed.path != "/status":
            self._json({"error": "not found"}, 404)
            return
        qs   = parse_qs(parsed.query)
        name = _norm_name(qs.get("name", [""])[0])
        site = qs.get("site", [""])[0].strip().lower()
        if not name or not site:
            self._json({"error": "missing name or site"}, 400)
            return
        app = self._app
        key = f"{site}:{name}"
        sid = f"saved:{key}"
        cfg = app.recorder.streamers.get(key)
        status_str = self._STATUS_STR.get(cfg.status, "offline") if cfg else None
        # Linked identities: every alias with its own live state, plus a
        # shortcut for "the same person is already recording elsewhere".
        aka, linked_rec = [], None
        for k2 in app._link_aka(name, site):
            n2, s2 = links.split_key(k2)
            cfg2 = app.recorder.streamers.get(k2)
            st2 = self._STATUS_STR.get(cfg2.status, "offline") if cfg2 else None
            aka.append({"name": n2, "site": s2, "status": st2,
                        "in_recorder": k2 in app._rows,
                        "in_saved": f"saved:{k2}" in app._saved_data,
                        "rank": app._get_rank(n2, s2)})
            if st2 == "recording" and linked_rec is None:
                linked_rec = {"name": n2, "site": s2}
        self._json({
            "in_recorder": key in app._rows,
            "in_saved":    sid in app._saved_data,
            "status":      status_str,
            "auto":        app._auto_rec.get(key, False),
            "rank":        app._get_rank(name, site),
            "aka":         aka,
            "linked_recording": linked_rec,
        })

    def _handle_streamers(self):
        """GET /streamers — every Recorder + Watchlist streamer in one response,
        with the same per-streamer fields as /status. Read-only snapshot
        (copy-then-read under the rows guard), so it's safe off the UI thread."""
        app = self._app
        with self._rows_guard():
            rec_keys   = list(app._rows)
            saved_keys = list(app._saved_data)
            links_copy = [list(g) for g in app._links]
        entries: dict = {}
        for key in rec_keys:                      # "site:name"
            site, _, name = key.partition(":")
            entries[(site, name)] = {"in_recorder": True, "in_saved": False}
        for sid in saved_keys:                    # "saved:site:name"
            parts = sid.split(":", 2)
            if len(parts) != 3:
                continue
            _, site, name = parts
            e = entries.setdefault((site, name),
                                   {"in_recorder": False, "in_saved": False})
            e["in_saved"] = True
        streamers, recording = [], 0
        for (site, name), e in sorted(entries.items()):
            key = f"{site}:{name}"
            cfg = app.recorder.streamers.get(key)
            status = self._STATUS_STR.get(cfg.status, "offline") if cfg else None
            if status == "recording":
                recording += 1
            streamers.append({
                "name": name, "site": site, "status": status,
                "in_recorder": e["in_recorder"], "in_saved": e["in_saved"],
                "auto": app._auto_rec.get(key, False),
                "rank": app._get_rank(name, site),
            })
        # Second pass: linked identities. Statuses were just computed, so an
        # alias look-up is a dict hit, not another engine read.
        status_by_key = {f"{m['site']}:{m['name']}": m["status"] for m in streamers}
        for m in streamers:
            aka = links.aka(links_copy, f"{m['site']}:{m['name']}")
            m["aka"] = aka
            lr = None
            for k2 in aka:
                st2 = status_by_key.get(k2)
                if st2 is None:                 # alias not tracked → ask engine
                    cfg2 = app.recorder.streamers.get(k2)
                    st2 = (self._STATUS_STR.get(cfg2.status, "offline")
                           if cfg2 else None)
                if st2 == "recording":
                    n2, s2 = links.split_key(k2)
                    lr = {"name": n2, "site": s2}
                    break
            m["linked_recording"] = lr
        self._json({"ok": True, "recording": recording, "streamers": streamers})

    def do_POST(self):
        if not self._auth_ok():
            self._json({"ok": False, "error": "unauthorized — set the API "
                        "token from StreamingHub Settings in this client"}, 401)
            return
        parsed = urlparse(self.path)
        if parsed.path == "/add":
            self._handle_add()
        elif parsed.path == "/record":
            self._handle_record()
        elif parsed.path == "/remove":
            self._handle_remove()
        elif parsed.path == "/auto":
            self._handle_auto()
        elif parsed.path == "/rank":
            self._handle_rank()
        elif parsed.path == "/link":
            self._handle_link()
        elif parsed.path == "/unlink":
            self._handle_unlink()
        elif parsed.path == "/stop_all":
            self._handle_stop_all()
        elif parsed.path == "/clear":
            self._handle_clear()
        elif parsed.path == "/monitor":
            self._handle_monitor()
        elif parsed.path == "/pipeline":
            self._handle_pipeline()
        elif parsed.path == "/pipeline/stage":
            self._handle_pipeline_stage()
        elif parsed.path == "/quit":
            self._handle_quit()
        else:
            self._json({"error": "not found"}, 404)

    def _handle_add(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        name   = _norm_name(body.get("name"))
        site   = str(body.get("site", "")).strip().lower()
        target = body.get("target", "recorder")
        if not name or not site:
            self._json({"ok": False, "error": "missing name or site"}, 400)
            return
        if site not in SITES:
            self._json({"ok": False, "error": f"unsupported site: {site}"}, 400)
            return
        app = self._app
        key = f"{site}:{name}"
        sid = f"saved:{key}"
        # Pre-check so we return a useful error before scheduling
        if target == "saved" and sid in app._saved_data:
            self._json({"ok": False, "error": "Already in the Watchlist"})
            return
        if target != "saved" and key in app._rows:
            self._json({"ok": False, "error": "Already in Recorder"})
            return
        # Write the membership entry synchronously (plain dict write, no
        # widgets touched) before scheduling the UI/engine work on the main
        # thread. Otherwise a /rank call that lands right after this /add
        # response can run its own live-state check before the deferred
        # add-to-watchlist/add-to-recorder has actually executed, and gets
        # rejected even though the client just got {"ok": true} — the star
        # rating silently doesn't save.
        if target == "saved":
            with self._rows_guard():
                app._saved_data[sid] = {"name": name, "site": site}
            app.after(0, lambda n=name, s=site:
                      app._finish_add_saved(n, s, source="api"))
        else:
            with self._rows_guard():
                app._rows[key] = True
            app.after(0, lambda n=name, s=site:
                      app._finish_add_recorder(n, s, source="api"))
        self._json({"ok": True})

    def _handle_record(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        name   = body.get("name",   "").strip().lower()
        site   = body.get("site",   "").strip().lower()
        action = body.get("action", "").strip().lower()
        if not name or not site:
            self._json({"ok": False, "error": "missing name or site"}, 400)
            return
        if action not in ("start", "stop"):
            self._json({"ok": False, "error": "action must be 'start' or 'stop'"}, 400)
            return
        app = self._app
        key = f"{site}:{name}"
        if key not in app._rows:
            self._json({"ok": False, "error": "Streamer is not in the Recorder list"})
            return

        # Run the network/ffmpeg work off the HTTP handler thread so the
        # response returns quickly.
        def _run():
            try:
                if action == "start":
                    app.recorder.start_recording(name, site)
                else:
                    app.recorder.stop_recording(name, site)
            except Exception as e:
                app.after(0, lambda: app._log_add(
                    f"[api /record {action}] {name}/{site}: {e}", "warn"))

        threading.Thread(target=_run, daemon=True,
                         name=f"api-{action}-{name}").start()
        self._json({"ok": True})

    def _handle_remove(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        name   = body.get("name",   "").strip().lower()
        site   = body.get("site",   "").strip().lower()
        target = body.get("target", "recorder").strip().lower()
        if not name or not site:
            self._json({"ok": False, "error": "missing name or site"}, 400)
            return
        app = self._app
        if target == "saved":
            sid = f"saved:{site}:{name}"
            if sid not in app._saved_data:
                self._json({"ok": False, "error": "Streamer is not in Watchlist"})
                return
            app.after(0, lambda s=sid: app._remove_saved(s, source="api"))
            self._json({"ok": True})
            return
        if target != "recorder":
            self._json({"ok": False, "error": f"unsupported target: {target}"}, 400)
            return
        key = f"{site}:{name}"
        if key not in app._rows:
            self._json({"ok": False, "error": "Streamer is not in the Recorder list"})
            return
        cfg = app.recorder.streamers.get(key)
        if cfg and cfg.status == StreamerStatus.RECORDING:
            self._json({"ok": False,
                        "error": "Stop the recording before removing"})
            return
        app.after(0, lambda n=name, s=site:
                  app._do_remove_from_recorder(n, s, source="api"))
        self._json({"ok": True})

    def _handle_auto(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        name    = body.get("name", "").strip().lower()
        site    = body.get("site", "").strip().lower()
        enabled = bool(body.get("enabled", False))
        if not name or not site:
            self._json({"ok": False, "error": "missing name or site"}, 400)
            return
        app = self._app
        key = f"{site}:{name}"
        if key not in app._rows:
            self._json({"ok": False, "error": "Streamer is not in the Recorder list"})
            return
        app.after(0, lambda: app._set_auto(key, enabled))
        self._json({"ok": True, "auto": enabled})

    def _handle_rank(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        name = body.get("name", "").strip().lower()
        site = body.get("site", "").strip().lower()
        if not name or not site:
            self._json({"ok": False, "error": "missing name or site"}, 400)
            return
        try:
            rank = int(body.get("rank", 0))
        except (TypeError, ValueError):
            self._json({"ok": False, "error": "rank must be an integer 0-5"}, 400)
            return
        if not 0 <= rank <= 5:
            self._json({"ok": False, "error": "rank must be 0-5"}, 400)
            return
        app = self._app
        # A rank must belong to a streamer that's actually on a list — otherwise it
        # would be an invisible "orphan" rank with no row to manage it. Clearing
        # (rank 0) is always allowed so a stale rank can be wiped.
        key = f"{site}:{name}"
        if rank > 0 and key not in app._rows and f"saved:{key}" not in app._saved_data:
            self._json({"ok": False,
                        "error": "Add the streamer to Watchlist or Recorder "
                                 "before ranking"})
            return
        app.after(0, lambda n=name, s=site, r=rank:
                  app._set_rank_many([(n, s)], r, source="api"))
        self._json({"ok": True, "rank": rank})

    def _handle_link(self):
        """POST /link {a:{name,site}, b:{name,site}} — mark two tracked streamers
        as the same person. Group membership is merged synchronously (so an
        immediate /status sees it); rank reconciliation + persist run on the
        main thread like every other mutation."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        pair = []
        for side in ("a", "b"):
            d = body.get(side) or {}
            name = str(d.get("name", "")).strip().lower()
            site = str(d.get("site", "")).strip().lower()
            if not name or not site:
                self._json({"ok": False,
                            "error": f"missing name or site for '{side}'"}, 400)
                return
            if site not in ("twitch", "kick", "youtube"):
                self._json({"ok": False,
                            "error": f"unsupported site: {site}"}, 400)
                return
            pair.append(streamer_links.norm_key(name, site))
        key_a, key_b = pair
        if key_a == key_b:
            self._json({"ok": False, "error": "cannot link a streamer to itself"})
            return
        app = self._app
        # Both sides must be tracked — a link is metadata about streamers you
        # keep, not a free-floating note.
        for k in pair:
            if k not in app._rows and f"saved:{k}" not in app._saved_data:
                self._json({"ok": False,
                            "error": f"{k} is not in Watchlist or the "
                                     f"Recorder — add it first"})
                return
        with self._rows_guard():
            group = list(streamer_links.link(app._links, key_a, key_b))
        app.after(0, lambda: app._finish_link(key_a, key_b, source="api"))
        self._json({"ok": True, "group": group})

    def _handle_unlink(self):
        """POST /unlink {name, site} — remove one streamer from its group."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        name = str(body.get("name", "")).strip().lower()
        site = str(body.get("site", "")).strip().lower()
        if not name or not site:
            self._json({"ok": False, "error": "missing name or site"}, 400)
            return
        app = self._app
        key = streamer_links.norm_key(name, site)
        with self._rows_guard():
            found = streamer_links.unlink(app._links, key)
        if not found:
            self._json({"ok": False, "error": "streamer is not linked"})
            return
        app.after(0, lambda: app._finish_unlink(key, source="api"))
        self._json({"ok": True})

    def _handle_stop_all(self):
        """Force-stop every active download and clear AUTO (no confirm dialog)."""
        self._app.after(0, self._app._api_stop_all)
        self._json({"ok": True})

    def _handle_clear(self):
        """Clean-slate the Recorder (no confirm dialog): stop monitor + all
        downloads, clear AUTO, remove every streamer. Watchlist untouched."""
        self._app.after(0, lambda: self._app._do_clear_recorder(via_api=True))
        self._json({"ok": True})

    def _handle_monitor(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        target  = body.get("target", "").strip().lower()
        enabled = bool(body.get("enabled", False))
        if target not in ("recorder", "saved"):
            self._json({"ok": False,
                        "error": "target must be 'recorder' or 'saved'"}, 400)
            return
        app = self._app
        app.after(0, lambda t=target, e=enabled: app._api_set_monitor(t, e))
        self._json({"ok": True, "target": target, "enabled": enabled})

    def _handle_pipeline(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        enabled = bool(body.get("enabled", False))
        app = self._app
        app.after(0, lambda e=enabled: app._api_set_pipeline(e))
        self._json({"ok": True, "enabled": enabled})

    def _handle_pipeline_stage(self):
        """Set the Convert/Upload stage toggles. Body may contain "convert" and/or
        "upload" (bool). Works whether the pipeline is running or stopped — like
        ticking the checkboxes in the app."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length))
        except Exception:
            self._json({"ok": False, "error": "invalid JSON"}, 400)
            return
        convert = body.get("convert", None)
        upload = body.get("upload", None)
        if convert is None and upload is None:
            self._json({"ok": False, "error": "specify 'convert' and/or 'upload'"}, 400)
            return
        c = None if convert is None else bool(convert)
        u = None if upload is None else bool(upload)
        app = self._app
        app.after(0, lambda: app._api_set_pipeline_stage(c, u))
        self._json({"ok": True, "convert": c, "upload": u})

    def _handle_quit(self):
        # Reply first, THEN schedule the shutdown (which stops this very
        # server) so the client still receives the response.
        self._json({"ok": True})
        self._app.after(0, self._app._api_quit)

    def _cors(self, code):
        self.send_response(code)
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Api-Token")

    def _json(self, data, code=200):
        body = json.dumps(data).encode()
        self._cors(code)
        self.send_header("Content-Type",   "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # silence default access logs
