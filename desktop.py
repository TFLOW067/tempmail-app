#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TempMail Desktop — la même interface dans une fenêtre Windows native.

Le serveur Python tourne dans un thread, la base SQLite reste à côté du .exe.
"""

import ctypes
import os
import sys
import threading
import traceback

APP_DIR = (os.path.dirname(os.path.abspath(sys.executable))
           if getattr(sys, "frozen", False)
           else os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(APP_DIR, "tempmail-desktop.log")


def report_error(message):
    try:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(message + "\n")
    except Exception:
        pass
    try:
        ctypes.windll.user32.MessageBoxW(0, message[:900], "TempMail", 0x10)
    except Exception:
        pass


def main():
    # Le serveur doit écouter en local : pas de cookie Secure sur HTTP.
    os.environ["HOST"] = "127.0.0.1"
    os.environ.pop("PORT", None)

    import tempmail
    import webview

    server = tempmail.create_server("127.0.0.1", 0)
    port = server.server_address[1]
    url = "http://127.0.0.1:%d/" % port

    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=tempmail.poll, daemon=True).start()

    storage = os.path.join(APP_DIR, "webview-data")
    os.makedirs(storage, exist_ok=True)
    webview.create_window(
        "TempMail", url, width=1280, height=860, min_size=(940, 640),
        background_color="#f5f6fb", text_select=True,
    )
    webview.start(private_mode=False, storage_path=storage)
    server.shutdown()
    server.server_close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        report_error(traceback.format_exc())
        sys.exit(1)
