#!/usr/bin/env python3
"""Container entrypoint: self-update (fail-safe), then run server.py.

The update check never blocks boot for more than ~20s and any failure
simply starts the current version. After a successful update the new
server.py is exec'd immediately, so no second restart is needed.
"""
import os
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, APP_DIR)


def main():
    try:
        import updater
        updater.check_and_update(app_dir=APP_DIR)
    except Exception as exc:  # noqa: BLE001 - never block boot
        sys.stderr.write("entrypoint: update check skipped: %s\n" % exc)
    server = os.path.join(APP_DIR, "server.py")
    os.execv(sys.executable, [sys.executable, server])


if __name__ == "__main__":
    main()
