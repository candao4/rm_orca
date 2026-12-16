# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "websockets>=13.0",
# ]
#
# [tool.orcaslicer.plugin]
# name = "RM Orca"
# description = "Limpia archivos e historial en Elegoo Centauri Carbon 1 (SDCP)."
# author = "Tu Nombre"
# version = "0.2.0"
# ///

import asyncio
import json
import socket
import time
import uuid
from pathlib import Path
from typing import Any

import websockets
from websockets.exceptions import WebSocketException

import orca

PRINTER_IP = ""  # Déjalo vacío para descubrir por UDP en la LAN
STORAGE_ROOT = "/local"
DRY_RUN: bool = True  # Cámbialo a False cuando confirmes el borrado real

BASE_DIR = Path(__file__).resolve().parent
UI_STRINGS: dict[str, dict[str, str]] = json.loads(
    (BASE_DIR / "strings.json").read_text(encoding="utf-8")
)
HTML_TEMPLATE: str = (BASE_DIR / "page.html").read_text(encoding="utf-8")


def get_ui_lang() -> str:
    raw = orca.host.app_language() or "en"
    code = raw.replace("-", "_").split("_", 1)[0].lower()
    return code if code in UI_STRINGS else "en"


def tr(lang: str, key: str, *args: object) -> str:
    table = UI_STRINGS.get(lang) or UI_STRINGS["en"]
    template = table.get(key) or UI_STRINGS["en"].get(key, key)
    for arg in args:
        template = template.replace("%s", str(arg), 1)
    return template


def build_page_html() -> str:
    lang = get_ui_lang()
    catalog_json = json.dumps(UI_STRINGS, ensure_ascii=False)
    return (
        HTML_TEMPLATE.replace("__LANG_ATTR__", lang)
        .replace("__CATALOG__", catalog_json)
        .replace("__LANG__", json.dumps(lang))
    )


def normalize_sdcp_path(raw_name: str, root: str = STORAGE_ROOT) -> str:
    clean_root = "/" + root.strip("/")
    name = raw_name.strip().replace("\\", "/")
    if name.startswith((f"{clean_root}/", "/local/", "/usb/")):
        return name
    if name.startswith(("local/", "usb/")):
        return f"/{name}"
    return f"{clean_root}/{name.lstrip('/')}"


def extract_sdcp_files(listing: dict[str, Any], root: str = STORAGE_ROOT) -> list[str]:
    return [
        normalize_sdcp_path(item["name"], root)
        for item in listing.get("FileList", [])
        if item.get("type") == 1 and "name" in item
    ]


def discover_cc1(timeout: float = 3.0) -> tuple[str, str] | None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(timeout)
        sock.sendto(b"M99999", ("255.255.255.255", 3000))
        try:
            raw, addr = sock.recvfrom(4096)
        except TimeoutError:
            return None

    payload = json.loads(raw.decode("utf-8", errors="replace"))
    data = payload.get("Data", {})
    ip = data.get("MainboardIP") or addr[0]
    mainboard_id = data.get("MainboardID", "")
    return (ip, mainboard_id) if mainboard_id else None


async def sdcp_call(ws: Any, mainboard_id: str, cmd: int, body: dict[str, Any]) -> dict[str, Any]:
    req_id = uuid.uuid4().hex
    message = {
        "Id": uuid.uuid4().hex,
        "Data": {
            "Cmd": cmd,
            "Data": body,
            "RequestID": req_id,
            "MainboardID": mainboard_id,
            "TimeStamp": int(time.time()),
            "From": 0,
        },
        "Topic": f"sdcp/request/{mainboard_id}",
    }
    await ws.send(json.dumps(message))

    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
        reply = json.loads(raw)
        reply_data = reply.get("Data", {})
        if reply_data.get("Cmd") == cmd and reply_data.get("RequestID") == req_id:
            return reply_data.get("Data", {})


async def list_cc1_files(lang: str) -> tuple[str, list[str]]:
    found = discover_cc1()
    if not found:
        return tr(lang, "no_printer"), []

    discovered_ip, mainboard_id = found
    ip = PRINTER_IP or discovered_ip
    uri = f"ws://{ip}:3030/websocket"

    async with websockets.connect(uri, open_timeout=5) as ws:
        listing = await sdcp_call(ws, mainboard_id, 258, {"Url": STORAGE_ROOT})
        files = extract_sdcp_files(listing, STORAGE_ROOT)
        return tr(lang, "listed", len(files), STORAGE_ROOT, ip), files


async def delete_cc1_files(selected_files: list[str], lang: str) -> tuple[str, list[str]]:
    targets = [normalize_sdcp_path(path, STORAGE_ROOT) for path in selected_files]
    if not targets:
        return tr(lang, "no_selection"), []

    found = discover_cc1()
    if not found:
        return tr(lang, "no_printer"), []

    discovered_ip, mainboard_id = found
    ip = PRINTER_IP or discovered_ip

    if DRY_RUN:
        return tr(lang, "dry_run", ip, len(targets)), []

    uri = f"ws://{ip}:3030/websocket"
    async with websockets.connect(uri, open_timeout=5) as ws:
        result = await sdcp_call(ws, mainboard_id, 259, {"FileList": targets, "FolderList": []})
        failed = result.get("ErrData", [])
        listing = await sdcp_call(ws, mainboard_id, 258, {"Url": STORAGE_ROOT})
        remaining = extract_sdcp_files(listing, STORAGE_ROOT)
        ok_count = len(targets) - len(failed)
        return tr(lang, "deleted", ip, ok_count, len(failed)), remaining


class RmOrcaPage(orca.pages.PagesPluginCapabilityBase):
    def get_name(self) -> str:
        return "RM Orca CC1"

    def get_icon(self) -> str:
        icon = BASE_DIR / "icon.svg"
        return str(icon) if icon.is_file() else ""

    def get_ui(self) -> str:
        return build_page_html()

    def on_message(self, data: dict[str, Any]) -> None:
        msg_type = data.get("type")
        lang = get_ui_lang()
        try:
            if msg_type == "load":
                status, files = asyncio.run(list_cc1_files(lang))
                self.post_message({"type": "files", "files": files, "status": status})
            elif msg_type == "save":
                chosen = [str(item) for item in data.get("files", [])]
                status, remaining = asyncio.run(delete_cc1_files(chosen, lang))
                if DRY_RUN:
                    self.post_message({"type": "status", "status": status})
                else:
                    self.post_message({"type": "files", "files": remaining, "status": status})
        except (OSError, TimeoutError, json.JSONDecodeError, WebSocketException) as exc:
            self.post_message({"type": "status", "status": tr(lang, "error", exc)})


@orca.plugin
class RmOrcaPlugin(orca.base):
    def register_capabilities(self) -> None:
        orca.register_capability(RmOrcaPage)
