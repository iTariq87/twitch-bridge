#!/usr/bin/env python3
"""Twitch Bridge sidecar v0.5.5.

Two playback modes:
  GET /hls/<channel>.m3u8?quality=best   (default, vaft-style)
      Serves a live HLS playlist. Primary player type is "popout";
      when its playlist carries stitched ads, the same channel is
      requested as other player types (embed, mobile_web, site,
      autoplay) and the first ad-free playlist is served instead,
      with media-sequence stitching. If none is clean, ad segments
      are stripped. Idea transplanted from Morphe Twitch patches
      (Overhypedcat) / vaft, reimplemented for Kodi + CoreELEC.
  GET /stream/<channel>?quality=best&low_latency=1   (fallback)
      Streamlink TS pipe; ad segments filtered, output pauses
      during an ad break.
  GET /hls/<channel>.m3u8?quality=master
      Multivariant playlist for in-player quality switching; each
      variant points back at this sidecar at a fixed quality.
  GET /api/top | /api/categories | /api/category?name=...
  GET /api/search?q=... | /api/follows?user=... | /api/channel?login=...
      Browsing JSON (Twitch public GraphQL, no auth) via twitch_api.
  GET /health
  POST /admin/update
      Self-update sidecar files from GitHub (see updater.py). If an
      update was applied the process exits so Docker's
      --restart unless-stopped brings it back on the new code.
      The container also checks on every start (entrypoint.py).
  POST /auth/start | /auth/poll | /auth/refresh | /auth/set
  GET /auth/status
      Twitch device-code login (code entered at twitch.tv/activate).
      Tokens are kept in memory only and never logged. When set, the
      token is passed to Streamlink (Turbo/sub ad-free) and used for
      Helix followed channels.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import auth
import twitch_api
try:
    import updater
except Exception:  # noqa: BLE001 - update is optional
    updater = None
from hls_proxy import (BACKUP_PLAYER_TYPES, PRIMARY_PLAYER_TYPE, Stitcher,
                       ad_state, build_master_playlist, segment_count,
                       strip_ad_segments_counted)

CHANNEL_RE = re.compile(r"^[A-Za-z0-9_]{3,25}$")
QUALITIES = {"best", "2160p60", "1440p60", "1080p60", "1080p", "720p60", "720p", "480p", "360p", "160p", "audio_only"}
VERSION = "0.5.5"
AUTH_TOKEN = os.environ.get("TWITCH_AUTH_TOKEN", "").strip()  # optional: Turbo/sub account
UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 Chrome/120 Safari/537.36"

_resolve_cache = {}   # (channel, quality, player_type) -> (url, expires)
_streams_cache = {}   # (channel, player_type) -> (streams dict, expires)
_stitchers = {}       # (channel, quality) -> Stitcher
_warm_state = {}      # channel -> last backup pre-warm attempt (epoch)
_last_good_backup = {}  # channel -> player_type that last served clean
_lock = threading.Lock()
# A backup token requested *during* a break can earn that player type
# its own pre-roll, so every backup looks ad-laden (seen live on
# imperialhal__ 2026-12-18: "no clean backup" on all types). Like
# Overhypedcat, resolve backup playlists ahead of the break, while
# the primary is clean, and renew them outside breaks.
WARM_MIN_INTERVAL = 60        # seconds between warm attempts/channel
WARM_RENEW_BEFORE = 180       # renew cached backups this early (s)


def current_token():
    """Optional env auth-token (web cookie) for streamlink only.

    The device-login OAuth token must NOT go to streamlink: streamlink
    8.x dropped the old auth-token flag, and a TV-client OAuth token is
    not a web auth-token anyway. Login token is for Helix/chat; ad
    handling stays with vaft player-type switching.
    """
    return AUTH_TOKEN


def _clear_resolve_caches():
    with _lock:
        _resolve_cache.clear()
        _streams_cache.clear()


def resolve_streams(channel, player_type):
    """All variant playlists for a channel, one streamlink call, cached."""
    key = (channel, player_type)
    now = time.time()
    with _lock:
        hit = _streams_cache.get(key)
        if hit and hit[1] > now:
            return hit[0]
    cmd = ["streamlink", "--json",
           "--twitch-access-token-param", "playerType=%s" % player_type]
    if current_token():
        cmd += ["--twitch-api-header",
                "Authorization=OAuth %s" % current_token()]
    cmd += ["https://www.twitch.tv/%s" % channel]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    data = json.loads(out.stdout or "{}")
    streams = data.get("streams") or {}
    streams = {k: v for k, v in streams.items()
               if isinstance(v, dict) and v.get("url")}
    if not streams:
        raise RuntimeError("no streams (offline?): %s" % (data.get("error") or out.stderr[:200]))
    with _lock:
        _streams_cache[key] = (streams, now + 600)
    return streams


def resolve_variant(channel, quality, player_type):
    key = (channel, quality, player_type)
    now = time.time()
    with _lock:
        hit = _resolve_cache.get(key)
        if hit and hit[1] > now:
            return hit[0]
    streams = resolve_streams(channel, player_type)
    pick = None
    for name in (quality, "best", "1080p60", "720p60", "720p", "480p", "360p", "worst"):
        if name in streams:
            pick = streams[name]["url"]
            break
    if not pick:
        pick = next(iter(streams.values()))["url"]
    with _lock:
        _resolve_cache[key] = (pick, now + 600)
    return pick


def fetch_playlist(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read().decode("utf-8", "replace")


def fetch_variant(channel, quality, player_type):
    """Resolve + fetch, re-resolving once if a cached URL went stale."""
    url = resolve_variant(channel, quality, player_type)
    try:
        return url, fetch_playlist(url)
    except Exception:
        with _lock:
            _resolve_cache.pop((channel, quality, player_type), None)
            _streams_cache.pop((channel, player_type), None)
        url = resolve_variant(channel, quality, player_type)
        return url, fetch_playlist(url)


def _backups_needing_warm(channel, now=None):
    """Backup player types with no cached streams, or expiring soon."""
    now = time.time() if now is None else now
    with _lock:
        return [pt for pt in BACKUP_PLAYER_TYPES
                if pt != PRIMARY_PLAYER_TYPE
                and _streams_cache.get((channel, pt), (None, 0))[1]
                < now + WARM_RENEW_BEFORE]


def _warm_backups(channel):
    for player_type in _backups_needing_warm(channel):
        try:
            # Force a fresh resolve: a cached entry close to expiry
            # must be renewed now, while the primary is clean.
            with _lock:
                _streams_cache.pop((channel, player_type), None)
            resolve_streams(channel, player_type)
        except Exception as exc:  # noqa: BLE001 - warming is best-effort
            _log("ad-warm-failed channel=%s source=%s error=%s"
                 % (channel, player_type, exc))


def maybe_warm_backups(channel):
    """Pre-resolve backup player types in the background.

    Call only while the primary playlist is clean. Throttled per
    channel; a no-op when every backup is already cached fresh.
    Returns True when a warm thread was started.
    """
    now = time.time()
    with _lock:
        if now - _warm_state.get(channel, 0) < WARM_MIN_INTERVAL:
            return False
        _warm_state[channel] = now
    if not _backups_needing_warm(channel, now):
        return False
    threading.Thread(target=_warm_backups, args=(channel,),
                     daemon=True).start()
    return True


def _ordered_backups(channel):
    """Backup types to try, last one that served clean first."""
    types = [pt for pt in BACKUP_PLAYER_TYPES
             if pt != PRIMARY_PLAYER_TYPE]
    pinned = _last_good_backup.get(channel)
    if pinned in types:
        types.remove(pinned)
        types.insert(0, pinned)
    return types


def _log(msg):
    sys.stderr.write("[%s] %s\n" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stderr.flush()


def hls_playlist(channel, quality):
    """Return (playlist_text, served_player_type).

    Switches away from the primary as soon as an upcoming/stitched
    ad is announced (DATERANGE SCTE35 / PREFETCH), before Kodi can
    buffer and show the first ad segments.
    """
    stitcher = _stitchers.setdefault((channel, quality), Stitcher())
    primary_url, primary = fetch_variant(channel, quality, PRIMARY_PLAYER_TYPE)
    state, markers = ad_state(primary)
    if state == "clean":
        maybe_warm_backups(channel)
        return stitcher.serve(PRIMARY_PLAYER_TYPE, primary, primary_url), PRIMARY_PLAYER_TYPE
    _log("ad-detected channel=%s quality=%s marker=%s source=%s"
         % (channel, quality, ",".join(markers), PRIMARY_PLAYER_TYPE))
    candidates = []  # (segment_count, player_type, stripped_text, url)
    for player_type in _ordered_backups(channel):
        try:
            url, text = fetch_variant(channel, quality, player_type)
        except Exception as exc:  # noqa: BLE001
            _log("ad-backup-failed channel=%s quality=%s source=%s error=%s"
                 % (channel, quality, player_type, exc))
            continue
        if ad_state(text)[0] == "clean":
            _last_good_backup[channel] = player_type
            _log("ad-switch channel=%s quality=%s from=%s to=%s"
                 % (channel, quality, PRIMARY_PLAYER_TYPE, player_type))
            return stitcher.serve(player_type, text, url), player_type
        stripped_b, _ = strip_ad_segments_counted(text)
        candidates.append((segment_count(stripped_b), player_type,
                           stripped_b, url))
    stripped, removed = strip_ad_segments_counted(primary)
    candidates.append((segment_count(stripped), PRIMARY_PLAYER_TYPE,
                       stripped, primary_url))
    candidates.sort(key=lambda c: -c[0])
    best_count, best_type, best_text, best_url = candidates[0]
    if best_count >= 2:
        _log("ad-stripped channel=%s quality=%s removed=%d source=%s kept=%d"
             % (channel, quality, removed, best_type, best_count))
        return (stitcher.serve(best_type, best_text, best_url),
                best_type + "-stripped")
    # Stripping would leave an (almost) empty playlist and freeze the
    # player for the whole break. Serving the primary may show the ad,
    # but playback continues; a frozen minute is worse (2026-12-22).
    _log("ad-fallback-unstripped channel=%s quality=%s kept=%d"
         % (channel, quality, best_count))
    return stitcher.serve(PRIMARY_PLAYER_TYPE, primary,
                          primary_url), PRIMARY_PLAYER_TYPE + "-unstripped"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, content_type, extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def do_GET(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        query = parse_qs(parsed.query)
        if parts == ["health"]:
            try:
                ver = subprocess.run(["streamlink", "--version"], capture_output=True,
                                     text=True, timeout=10).stdout.strip()
            except Exception as exc:  # noqa: BLE001
                ver = "error: %s" % exc
            return self._json(200, {"ok": True, "version": VERSION,
                                    "streamlink": ver,
                                    "auth_token_set": bool(current_token()),
                                    "logged_in": bool(auth.STORE.access_token()),
                                    "login": auth.STORE.login() or None,
                                    "primary_player_type": PRIMARY_PLAYER_TYPE,
                                    "backup_player_types": BACKUP_PLAYER_TYPES})
        if parts == ["auth", "status"]:
            return self._json(200, {"ok": True,
                                    "logged_in": bool(auth.STORE.access_token()),
                                    "login": auth.STORE.login() or None})
        if len(parts) == 2 and parts[0] == "hls":
            channel = parts[1].removesuffix(".m3u8").lower()
            return self._hls(channel, query)
        if len(parts) == 2 and parts[0] == "api":
            return self._api(parts[1], query)
        if len(parts) == 2 and parts[0] == "stream":
            return self._stream(parts[1].lower(), query)
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if parts == ["admin", "update"]:
            return self._admin_update()
        if len(parts) != 2 or parts[0] != "auth":
            return self._json(404, {"ok": False, "error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = {}
        if 0 < length <= 65536:
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
            except Exception:
                body = {}
        if not isinstance(body, dict):
            body = {}
        action = parts[1]
        try:
            if action == "start":
                return self._json(200, dict({"ok": True},
                                            **auth.start_device_flow()))
            if action == "poll":
                result = auth.poll_device_flow(body.get("device_code") or "")
                return self._json(200, dict({"ok": True}, **result))
            if action == "refresh":
                result = auth.refresh(body.get("refresh_token") or "")
                return self._json(200, dict({"ok": True}, **result))
            if action == "set":
                auth.STORE.set(body.get("access_token") or "",
                               body.get("refresh_token") or "",
                               body.get("login") or "")
                _clear_resolve_caches()
                return self._json(200, {"ok": True,
                                        "logged_in": bool(auth.STORE.access_token())})
        except auth.AuthError as exc:
            # Never echo tokens; error strings here contain none.
            sys.stderr.write("auth/%s failed: %s\n" % (action, exc))
            return self._json(200, {"ok": False, "error": str(exc),
                                    "status": "error"})
        return self._json(404, {"ok": False, "error": "unknown auth action"})

    def _admin_update(self):
        if updater is None:
            return self._json(200, {"ok": False, "updated": False,
                                    "error": "updater unavailable"})
        result = updater.check_and_update()
        self._json(200, dict({"ok": True}, **result))
        if result.get("updated"):
            # Reply is flushed; exit so Docker restarts us on new code.
            sys.stderr.write("admin/update: restarting for %s\n"
                             % result.get("to"))
            threading.Timer(0.5, lambda: os._exit(0)).start()

    def _quality(self, query):
        quality = (query.get("quality") or ["best"])[0]
        return quality if quality in QUALITIES else "best"

    def _hls(self, channel, query):
        if not CHANNEL_RE.match(channel):
            return self._json(400, {"ok": False, "error": "invalid channel name"})
        if (query.get("quality") or [""])[0] == "master":
            try:
                streams = resolve_streams(channel, PRIMARY_PLAYER_TYPE)
            except Exception as exc:  # noqa: BLE001
                return self._json(502, {"ok": False, "error": str(exc)})
            return self._send(200, build_master_playlist(channel, list(streams)),
                              "application/vnd.apple.mpegurl",
                              {"X-Twitch-Bridge-Source": "master"})
        try:
            text, served = hls_playlist(channel, self._quality(query))
        except Exception as exc:  # noqa: BLE001
            return self._json(502, {"ok": False, "error": str(exc)})
        self._send(200, text, "application/vnd.apple.mpegurl",
                   {"X-Twitch-Bridge-Source": served})

    def _api(self, name, query):
        def arg(key, default=""):
            return (query.get(key) or [default])[0]
        try:
            limit = int(arg("limit", "30"))
        except ValueError:
            limit = 30
        try:
            if name == "top":
                items = twitch_api.top_streams(limit)
            elif name == "categories":
                items = twitch_api.top_categories(limit)
            elif name == "category":
                items = twitch_api.category_streams(arg("name"), limit)
            elif name == "search":
                items = twitch_api.search_channels(arg("q"), limit)
            elif name == "follows":
                token = auth.STORE.access_token()
                if not token:
                    return self._json(200, {"ok": False,
                                            "error": "login_required",
                                            "items": []})
                try:
                    items = auth.helix_followed(token, 300)
                except auth.AuthError as exc:
                    if exc.status == 401:
                        return self._json(200, {"ok": False,
                                                "error": "login_required",
                                                "items": []})
                    raise
            elif name == "channel":
                item = twitch_api.channel_info(arg("login"))
                return self._json(200, {"ok": True, "item": item})
            else:
                return self._json(404, {"ok": False, "error": "unknown api", "items": []})
        except Exception as exc:  # noqa: BLE001 - never crash on GQL surprises
            sys.stderr.write("api/%s failed: %s\n" % (name, exc))
            return self._json(502, {"ok": False, "error": str(exc), "items": []})
        return self._json(200, {"ok": True, "items": items})

    def _stream(self, channel, query):
        if not CHANNEL_RE.match(channel):
            return self._json(400, {"ok": False, "error": "invalid channel name"})
        cmd = ["streamlink", "--stdout", "--loglevel", "info",
               "--retry-streams", "3", "--retry-max", "3",
               "--stream-segment-threads", "2",
               "--twitch-access-token-param", "playerType=%s" % PRIMARY_PLAYER_TYPE]
        if (query.get("low_latency") or ["0"])[0] == "1":
            cmd.append("--twitch-low-latency")
        if current_token():
            cmd += ["--twitch-api-header",
                "Authorization=OAuth %s" % current_token()]
        cmd += ["https://www.twitch.tv/%s" % channel, self._quality(query)]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=None)
        try:
            first = proc.stdout.read(65536)
            if not first:
                proc.wait(timeout=5)
                return self._json(502, {"ok": False, "error": "no data (offline?)"})
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(first)
            shutil.copyfileobj(proc.stdout, self.wfile, length=65536)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8099"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
