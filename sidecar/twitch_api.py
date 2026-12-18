#!/usr/bin/env python3
"""Twitch browsing API for Twitch Bridge (v0.3).

Uses Twitch's public web GraphQL endpoint with the well-known web
Client-Id and NO authentication: top streams, categories, search and
a user's public followed-channels list. No password/token is needed
for browsing; playback/ad handling stays in server.py + hls_proxy.py.

Defensive by design: every parser tolerates missing/renamed fields
and returns plain dicts, so a Twitch schema change degrades to an
empty list or a clear TwitchAPIError, never a crashed server.
"""
import copy
import json
import threading
import time
import urllib.error
import urllib.request

GQL_URL = "https://gql.twitch.tv/gql"
WEB_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
CACHE_TTL = 60

_cache = {}
_lock = threading.Lock()


class TwitchAPIError(RuntimeError):
    pass


def gql(query, variables=None, timeout=15):
    """POST one GraphQL query; return the `data` dict (possibly {})."""
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(GQL_URL, data=body, headers={
        "Client-Id": WEB_CLIENT_ID,
        "Content-Type": "application/json",
        "User-Agent": UA,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise TwitchAPIError("Twitch GraphQL HTTP %s" % exc.code)
    except Exception as exc:  # noqa: BLE001 - network/timeout/JSON
        raise TwitchAPIError("Twitch GraphQL unreachable: %s" % exc)
    if isinstance(payload, list):  # batched response shape
        payload = payload[0] if payload else {}
    if not isinstance(payload, dict):
        raise TwitchAPIError("Twitch GraphQL: unexpected response shape")
    data = payload.get("data") or {}
    errors = payload.get("errors") or []
    if errors and not data:
        msgs = "; ".join(str(e.get("message", e)) for e in errors[:3]
                         if isinstance(e, dict)) or str(errors[:1])
        raise TwitchAPIError("Twitch GraphQL error: %s" % msgs)
    return data if isinstance(data, dict) else {}


def _cached(key, producer):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return copy.deepcopy(hit[1])
    value = producer()
    with _lock:
        _cache[key] = (now + CACHE_TTL, copy.deepcopy(value))
    return value


# ---------------------------------------------------------------- parsing

def _nodes(connection):
    """Connection dict -> list of node dicts, tolerating any shape."""
    if not isinstance(connection, dict):
        return []
    edges = connection.get("edges")
    if isinstance(edges, list):
        # Most connections use edges[].node; search results have been
        # seen as edges[].item, so tolerate both.
        out = []
        for e in edges:
            if not isinstance(e, dict):
                continue
            node = e.get("node") if isinstance(e.get("node"), dict) else e.get("item")
            if isinstance(node, dict):
                out.append(node)
        return out
    nodes = connection.get("nodes")
    if isinstance(nodes, list):
        return [n for n in nodes if isinstance(n, dict)]
    return []


def _preview(login):
    if not login:
        return ""
    return ("https://static-cdn.jtvnw.net/previews-ttv/"
            "live_user_%s-1280x720.jpg" % login.lower())


def _game_name(node):
    game = node.get("game") if isinstance(node, dict) else None
    if isinstance(game, dict):
        return game.get("displayName") or game.get("name") or ""
    return ""


def normalize_stream(node):
    """Stream node (with broadcaster) -> flat channel dict, or None."""
    if not isinstance(node, dict):
        return None
    broadcaster = node.get("broadcaster") or node.get("user") or {}
    if not isinstance(broadcaster, dict):
        broadcaster = {}
    login = (broadcaster.get("login") or node.get("login") or "").lower()
    if not login:
        return None
    return {
        "login": login,
        "display_name": broadcaster.get("displayName") or login,
        "title": node.get("title") or "",
        "viewers": int(node.get("viewersCount") or 0),
        "game": _game_name(node),
        "thumbnail": node.get("previewImageURL") or _preview(login),
        "profile_image": broadcaster.get("profileImageURL") or "",
        "live": True,
    }


def normalize_user(node):
    """User/channel node, live if it carries a stream, else offline."""
    if not isinstance(node, dict):
        return None
    login = (node.get("login") or "").lower()
    if not login:
        return None
    stream = node.get("stream")
    if isinstance(stream, dict) and stream:
        item = normalize_stream(dict(stream, broadcaster=node))
        if item:
            return item
    return {
        "login": login,
        "display_name": node.get("displayName") or login,
        "title": node.get("title") or "",
        "viewers": 0,
        "game": _game_name(node),
        "thumbnail": node.get("profileImageURL") or "",
        "profile_image": node.get("profileImageURL") or "",
        "live": False,
    }


def parse_stream_connection(connection):
    return [i for i in (normalize_stream(n) for n in _nodes(connection)) if i]


def parse_user_connection(connection):
    return [i for i in (normalize_user(n) for n in _nodes(connection)) if i]


def parse_categories(connection):
    out = []
    for node in _nodes(connection):
        name = node.get("name") or node.get("displayName") or ""
        if not name:
            continue
        out.append({
            "id": str(node.get("id") or ""),
            "name": name,
            "display_name": node.get("displayName") or name,
            "viewers": int(node.get("viewersCount") or 0),
            "thumbnail": node.get("boxArtURL") or node.get("avatarURL") or "",
        })
    return out


def sort_followed(items):
    """Live first (most viewers first), then offline alphabetically."""
    live = sorted((i for i in items if i.get("live")),
                  key=lambda i: -int(i.get("viewers") or 0))
    offline = sorted((i for i in items if not i.get("live")),
                     key=lambda i: (i.get("display_name") or "").lower())
    return live + offline


# ---------------------------------------------------------------- queries

_STREAM_FIELDS = """
  id title viewersCount
  previewImageURL(width: 1280, height: 720)
  broadcaster { login displayName profileImageURL(width: 300) }
  game { name displayName }
"""
_USER_FIELDS = """
  id login displayName profileImageURL(width: 300)
  stream { id title viewersCount
           previewImageURL(width: 1280, height: 720)
           game { name displayName } }
"""


def top_streams(limit=30):
    limit = max(1, min(int(limit or 30), 30))
    def produce():
        data = gql("query($first:Int){ streams(first:$first){ edges{ node{"
                   + _STREAM_FIELDS + "} } } }", {"first": limit})
        return parse_stream_connection(data.get("streams"))
    return _cached(("top", limit), produce)


def top_categories(limit=30):
    limit = max(1, min(int(limit or 30), 30))
    def produce():
        data = gql("""query($first:Int){ games(first:$first){ edges{ node{
            id name displayName viewersCount
            boxArtURL(width: 285, height: 380) } } } }""",
                   {"first": limit})
        return parse_categories(data.get("games"))
    return _cached(("categories", limit), produce)


def category_streams(name, limit=30):
    name = (name or "").strip()
    if not name:
        return []
    limit = max(1, min(int(limit or 30), 30))
    def produce():
        if name.isdigit():
            query = ("query($id:ID,$first:Int){ game(id:$id){ streams(first:$first)"
                     "{ edges{ node{" + _STREAM_FIELDS + "} } } } }")
            variables = {"id": name, "first": limit}
        else:
            query = ("query($name:String,$first:Int){ game(name:$name){ streams(first:$first)"
                     "{ edges{ node{" + _STREAM_FIELDS + "} } } } }")
            variables = {"name": name, "first": limit}
        game = gql(query, variables).get("game") or {}
        return parse_stream_connection(game.get("streams") if isinstance(game, dict) else None)
    return _cached(("category", name.lower(), limit), produce)


def search_channels(query_text, limit=30):
    query_text = (query_text or "").strip()
    if not query_text:
        return []
    limit = max(1, min(int(limit or 30), 30))
    def produce():
        data = gql("""query($q:String){ searchFor(userQuery:$q, platform:"web"){
            channels { edges { node {""" + _USER_FIELDS + """} } } } }""",
                   {"q": query_text})
        search = data.get("searchFor") or {}
        items = parse_user_connection(search.get("channels")
                                      if isinstance(search, dict) else None)
        # Live results first, then by viewers.
        items.sort(key=lambda i: (not i.get("live"), -int(i.get("viewers") or 0)))
        return items[:limit]
    return _cached(("search", query_text.lower(), limit), produce)


def followed_channels(username, limit=100):
    username = (username or "").strip().lstrip("@").lower()
    if not username:
        return []
    limit = max(1, min(int(limit or 100), 300))
    def produce():
        # Twitch caps GraphQL connections at 30 per page; asking for
        # more returns an empty list, so paginate with cursors.
        items, cursor = [], None
        while len(items) < limit:
            page = min(30, limit - len(items))
            data = gql("query($login:String,$first:Int,$after:Cursor){"
                       " user(login:$login){ id login"
                       " follows(first:$first, after:$after){"
                       " pageInfo{ hasNextPage }"
                       " edges{ cursor node{" + _USER_FIELDS + "} } } } }",
                       {"login": username, "first": page, "after": cursor})
            user = data.get("user")
            if not isinstance(user, dict):
                raise TwitchAPIError("user not found: %s" % username)
            follows = user.get("follows") or {}
            batch = parse_user_connection(follows)
            if not batch:
                break
            items.extend(batch)
            edges = follows.get("edges") or []
            cursor = edges[-1].get("cursor") if edges else None
            page_info = follows.get("pageInfo") or {}
            if not cursor or not page_info.get("hasNextPage"):
                break
        return sort_followed(items)
    return _cached(("follows", username, limit), produce)


def channel_info(login):
    login = (login or "").strip().lstrip("@").lower()
    if not login:
        return None
    def produce():
        data = gql("query($login:String){ user(login:$login){" + _USER_FIELDS + "} }",
                   {"login": login})
        return normalize_user(data.get("user"))
    return _cached(("channel", login), produce)
