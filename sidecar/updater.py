#!/usr/bin/env python3
"""Sidecar self-update from GitHub (raw), fail-safe by design.

On container start (entrypoint.py) and on POST /admin/update, fetch
sidecar/VERSION from the public repo; if it is newer than the local
VERSION file, download every sidecar file to a temp dir, py_compile
them all, and only then replace the files in /app. Any failure at any
step keeps the current version running. Total network budget is kept
small (~20s worst case) so boot is never blocked for long.
"""
import os
import py_compile
import shutil
import sys
import tempfile
import time
import urllib.request

BASE_URL = ("https://raw.githubusercontent.com/iTariq87/twitch-bridge"
            "/main/sidecar")
FILES = ["server.py", "hls_proxy.py", "twitch_api.py", "auth.py",
         "updater.py", "entrypoint.py", "VERSION"]
APP_DIR = os.path.dirname(os.path.abspath(__file__))
TIMEOUT = 5          # per request, seconds
BUDGET = 20          # total seconds for one update attempt


def _log(msg):
    sys.stderr.write("updater: %s\n" % msg)
    sys.stderr.flush()


def parse_version(text):
    """'0.5.0' -> (0, 5, 0); anything unparsable -> ()."""
    try:
        return tuple(int(p) for p in str(text).strip().split(".") if p != "")
    except ValueError:
        return ()


def local_version(app_dir=None):
    try:
        with open(os.path.join(app_dir or APP_DIR, "VERSION")) as fh:
            return fh.read().strip()
    except OSError:
        return "0.0.0"


def _fetch(url, timeout):
    req = urllib.request.Request(url, headers={
        "User-Agent": "twitch-bridge-updater",
        "Cache-Control": "no-cache",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def check_and_update(base_url=BASE_URL, app_dir=None, fetcher=None,
                     log=_log):
    """Return dict {updated, from, to, reason}. Never raises."""
    app_dir = app_dir or APP_DIR
    fetcher = fetcher or _fetch
    current = local_version(app_dir)
    result = {"updated": False, "from": current, "to": current,
              "reason": ""}
    deadline = time.time() + BUDGET

    def fetch(name):
        left = deadline - time.time()
        if left <= 0:
            raise TimeoutError("update budget exceeded")
        return fetcher("%s/%s" % (base_url.rstrip("/"), name),
                       min(TIMEOUT, left))

    try:
        remote = fetch("VERSION").decode("utf-8", "replace").strip()
    except Exception as exc:  # noqa: BLE001 - offline is normal
        result["reason"] = "version check failed: %s" % exc
        log(result["reason"] + "; keeping %s" % current)
        return result
    result["to"] = remote
    if not parse_version(remote) or \
            parse_version(remote) <= parse_version(current):
        result["reason"] = "already up to date"
        log("up to date (%s)" % current)
        return result

    tmp = tempfile.mkdtemp(prefix="twitch-bridge-update-")
    try:
        for name in FILES:
            data = fetch(name)
            if not data:
                raise ValueError("empty file: %s" % name)
            with open(os.path.join(tmp, name), "wb") as fh:
                fh.write(data)
        # Verify everything compiles before touching /app.
        for name in FILES:
            if name.endswith(".py"):
                py_compile.compile(os.path.join(tmp, name), doraise=True)
        if local_version(tmp) != remote:
            raise ValueError("downloaded VERSION mismatch")
        # Replace file by file via rename on the same filesystem when
        # possible; VERSION goes last so a crash mid-way re-triggers
        # the update on next start instead of claiming the new version.
        for name in [f for f in FILES if f != "VERSION"] + ["VERSION"]:
            src = os.path.join(tmp, name)
            dst = os.path.join(app_dir, name)
            staging = dst + ".new"
            shutil.copyfile(src, staging)
            os.chmod(staging, 0o644)
            os.replace(staging, dst)
    except Exception as exc:  # noqa: BLE001 - keep old version
        result["reason"] = "update failed: %s" % exc
        log(result["reason"] + "; keeping %s" % current)
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    result["updated"] = True
    result["reason"] = "updated %s -> %s" % (current, remote)
    log(result["reason"])
    return result


if __name__ == "__main__":
    print(check_and_update())
