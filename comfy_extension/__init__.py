"""Puts the workflow library of these utils into ComfyUI. Linked into custom_nodes by Settings → Add to ComfyUI."""

import asyncio
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request

from aiohttp import web
from server import PromptServer

UTILS = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))  # realpath: this folder is a link in custom_nodes
LOG = os.path.join(UTILS, "install_logs", "gui_from_comfyui.log")
WEB_DIRECTORY = "./web"
NODE_CLASS_MAPPINGS = {}
gui_url = ""
gui_lock = threading.Lock()


def listening(url: str) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", int(url.rstrip("/").rsplit(":", 1)[1]))) == 0


def start_gui() -> dict:
    with gui_lock:
        return find_gui()


def find_gui() -> dict:
    """The address of the utils GUI, starting it when needed; one already running is used."""
    global gui_url
    if gui_url and listening(gui_url):
        return {"url": gui_url, "started": False}
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "w", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, "-u", os.path.join(UTILS, "utils_gui.py"), "--no-browser"], cwd=UTILS, stdout=log, stderr=subprocess.STDOUT,
                                   env={**os.environ, "PYTHONIOENCODING": "utf-8"}, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for _ in range(150):
        ended = process.poll() is not None
        with open(LOG, encoding="utf-8", errors="replace") as log:
            output = log.read()
        found = re.search(r"http://127\.0\.0\.1:\d+/", output)
        if found:
            gui_url = found[0]
            return {"url": gui_url, "started": True}
        if ended:
            break
        time.sleep(0.2)
    return {"error": output.strip()[-500:] or "the utils GUI did not start"}


def scan_at_start() -> None:
    """Has the library read by the time its button is clicked."""
    found = start_gui()
    if "error" in found:
        logging.warning(f"Workflow library: {found['error']}")
        return
    with urllib.request.urlopen(found["url"]) as page:
        token = re.search(r'const TOKEN = "([^"]+)"', page.read().decode("utf-8"))[1]
    urllib.request.urlopen(urllib.request.Request(found["url"] + "api/library_scan", json.dumps({"source": "library"}).encode(), {"X-Token": token})).close()


threading.Thread(target=scan_at_start, daemon=True).start()


@PromptServer.instance.routes.get("/comfyui_utils/library.ico")
async def library_icon(request):
    return web.FileResponse(os.path.join(UTILS, "ico", "update_workflow_repos_run.ico"))


@PromptServer.instance.routes.post("/comfyui_utils/library")
async def open_library(request):
    return web.json_response(await asyncio.to_thread(start_gui))
