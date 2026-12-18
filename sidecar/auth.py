#!/usr/bin/env python3
"""Twitch device-code login + Helix followed channels (v0.4).

Official TV-style flow: the addon asks for a user_code, the user
enters it at twitch.tv/activate on his phone, we poll for tokens.
No password ever touches Kodi or this sidecar. Tokens live in memory
only here (the addon keeps the durable copy in its profile dir) and
are never logged or put in URLs.
"""
import json
import threading
import urllib.error
import urllib.parse
import urllib.request

# Twitch's public TV client; supports the device-code grant.
TV_CLIENT_ID = "ue6666qo983tsx6so1t0vnawi233wa"
SCOPES = "user:read:follows chat:read chat:edit"
DEVICE_URL = "https://id.twitch.tv/oauth2/device"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"
HELIX = "https://api.twitch.tv/helix"
UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


class AuthError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ HTTP
# Small wrappers so tests can monkeypatch them.

def _post_form(url, data, timeout=15):
    """POST form-encoded; return (status, parsed_json_dict)."""
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": UA,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, _parse(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, _parse(exc.read())
    except Exception as exc:  # noqa: BLE001 - network/timeout
        raise AuthError("Twitch auth unreachable: %s" % exc)


def _get_json(url, headers, timeout=15):
    """GET JSON; return (status, parsed_json_dict)."""
    req = urllib.request.Request(url, headers=dict(headers, **{"User-Agent": UA}))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, _parse(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, _parse(exc.read())
    except Exception as exc:  # noqa: BLE001
        raise AuthError("Twitch API unreachable: %s" % exc)


def _parse(raw):
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _error_name(payload):
    """Twitch OAuth error slug from either {error:...} or {message:...}."""
    for key in ("error", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value.strip().lower().replace(" ", "_")
    return ""


# ------------------------------------------------------------ device flow

def start_device_flow():
    status, data = _post_form(DEVICE_URL, {
        "client_id": TV_CLIENT_ID,
        "scopes": SCOPES,
    })
    if status != 200 or not data.get("device_code") or not data.get("user_code"):
        raise AuthError("device flow start failed (%s): %s"
                        % (status, _error_name(data) or "unexpected response"),
                        status=status)
    return {
        "device_code": data["device_code"],
        "user_code": data["user_code"],
        "verification_uri": data.get("verification_uri")
                            or "https://www.twitch.tv/activate",
        "expires_in": int(data.get("expires_in") or 1800),
        "interval": int(data.get("interval") or 5),
    }


def _token_result(data):
    return {
        "status": "authorized",
        "access_token": data.get("access_token") or "",
        "refresh_token": data.get("refresh_token") or "",
        "expires_in": int(data.get("expires_in") or 0),
        "scope": data.get("scope") or [],
    }


def poll_device_flow(device_code):
    """One poll. Returns dict with status pending|authorized|expired|error."""
    if not device_code:
        return {"status": "error", "error": "missing device_code"}
    status, data = _post_form(TOKEN_URL, {
        "client_id": TV_CLIENT_ID,
        "device_code": device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
    })
    if status == 200 and data.get("access_token"):
        return _token_result(data)
    err = _error_name(data)
    if err in ("authorization_pending", "slow_down"):
        return {"status": "pending",
                "interval": 10 if err == "slow_down" else None}
    if err in ("expired_token", "invalid_device_code", "access_denied"):
        return {"status": "expired", "error": err}
    return {"status": "error", "error": err or ("http_%s" % status)}


def refresh(refresh_token):
    """Exchange a refresh token; returns _token_result or raises AuthError."""
    if not refresh_token:
        raise AuthError("missing refresh_token")
    status, data = _post_form(TOKEN_URL, {
        "client_id": TV_CLIENT_ID,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    })
    if status != 200 or not data.get("access_token"):
        raise AuthError("token refresh failed (%s): %s"
                        % (status, _error_name(data) or "unexpected response"),
                        status=status)
    return _token_result(data)


# ------------------------------------------------------------- token store

class TokenStore:
    """In-memory only. Never written to disk, never logged."""

    def __init__(self):
        self._lock = threading.Lock()
        self._access = ""
        self._refresh = ""
        self._login = ""

    def set(self, access_token, refresh_token="", login=""):
        with self._lock:
            self._access = (access_token or "").strip()
            self._refresh = (refresh_token or "").strip()
            if login:
                self._login = login
            if not self._access:
                self._refresh = ""
                self._login = ""

    def clear(self):
        self.set("", "")

    def access_token(self):
        with self._lock:
            return self._access

    def login(self):
        with self._lock:
            return self._login

    def set_login(self, login):
        with self._lock:
            self._login = login or ""


STORE = TokenStore()


# ------------------------------------------------------------------ Helix

def _helix_get(path, access_token, params=None):
    url = HELIX + path
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    status, data = _get_json(url, {
        "Client-Id": TV_CLIENT_ID,
        "Authorization": "Bearer " + access_token,
    })
    if status == 401:
        raise AuthError("login_required", status=401)
    if status != 200:
        raise AuthError("Helix %s failed (%s)" % (path, status), status=status)
    return data


def current_user(access_token):
    """{id, login, display_name} for the token owner."""
    data = _helix_get("/users", access_token)
    rows = data.get("data") or []
    if not rows or not isinstance(rows[0], dict):
        raise AuthError("Helix /users returned no user")
    user = rows[0]
    return {"id": str(user.get("id") or ""),
            "login": (user.get("login") or "").lower(),
            "display_name": user.get("display_name") or user.get("login") or ""}


def _preview(login):
    return ("https://static-cdn.jtvnw.net/previews-ttv/"
            "live_user_%s-1280x720.jpg" % login.lower())


def helix_followed(access_token, limit=300):
    """Followed channels with live status, same dict shape as twitch_api."""
    if not access_token:
        raise AuthError("login_required", status=401)
    user = current_user(access_token)
    STORE.set_login(user["login"])

    followed, cursor = [], None
    while len(followed) < limit:
        params = {"user_id": user["id"], "first": min(100, limit - len(followed))}
        if cursor:
            params["after"] = cursor
        data = _helix_get("/channels/followed", access_token, params)
        batch = [r for r in (data.get("data") or []) if isinstance(r, dict)]
        if not batch:
            break
        followed.extend(batch)
        cursor = ((data.get("pagination") or {}).get("cursor")
                  if isinstance(data.get("pagination"), dict) else None)
        if not cursor:
            break

    live_by_id = {}
    ids = [str(r.get("broadcaster_id")) for r in followed
           if r.get("broadcaster_id")]
    for i in range(0, len(ids), 100):
        data = _helix_get("/streams", access_token,
                          {"user_id": ids[i:i + 100], "first": 100})
        for row in data.get("data") or []:
            if isinstance(row, dict) and row.get("user_id"):
                live_by_id[str(row["user_id"])] = row

    items = []
    for row in followed:
        login = (row.get("broadcaster_login") or "").lower()
        if not login:
            continue
        stream = live_by_id.get(str(row.get("broadcaster_id") or ""))
        if stream:
            thumb = (stream.get("thumbnail_url") or "").replace(
                "{width}", "1280").replace("{height}", "720") or _preview(login)
            items.append({
                "login": login,
                "display_name": row.get("broadcaster_name") or login,
                "title": stream.get("title") or "",
                "viewers": int(stream.get("viewer_count") or 0),
                "game": stream.get("game_name") or "",
                "thumbnail": thumb,
                "profile_image": "",
                "live": True,
            })
        else:
            items.append({
                "login": login,
                "display_name": row.get("broadcaster_name") or login,
                "title": "", "viewers": 0, "game": "",
                "thumbnail": "", "profile_image": "", "live": False,
            })
    live = sorted((i for i in items if i["live"]),
                  key=lambda i: -i["viewers"])
    offline = sorted((i for i in items if not i["live"]),
                     key=lambda i: i["display_name"].lower())
    return live + offline
