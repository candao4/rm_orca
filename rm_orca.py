# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "websockets>=14.0",
# ]
#
# [tool.orcaslicer.plugin]
# name = "rm history"
# description = "A plugin to clean up and organize your printer's history. Compatible only with the Elegoo Centauri Carbon 1 (SDCP)."
# author = "Candao4"
# version = "0.5.0"
# ///

import json
import socket
import time
import uuid
from pathlib import Path
from typing import Any

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect as ws_connect

import orca

PRINTER_IP = ""  # Opcional: fuerza IP si solo usas una máquina fija
STORAGE_ROOT = "/local"
DRY_RUN: bool = False  # Cámbialo a False cuando confirmes el borrado real

BASE_DIR = Path(__file__).resolve().parent
PRINTERS_CACHE = BASE_DIR / "printers.json"
FALLBACK_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "loading": "Loading files...",
        "error": "Error: %s",
    }
}


def load_strings() -> dict[str, dict[str, str]]:
    path = BASE_DIR / "strings.json"
    if not path.is_file():
        return FALLBACK_STRINGS
    return json.loads(path.read_text(encoding="utf-8"))


def get_ui_lang() -> str | None:
    strings = load_strings()
    fn = getattr(orca.host, "app_language", None)
    raw = fn() if callable(fn) else None
    if not raw:
        return None
    code = str(raw).replace("-", "_").split("_", 1)[0].lower()
    return code if code in strings else "en"


def tr(lang: str, key: str, *args: object) -> str:
    strings = load_strings()
    table = strings.get(lang) or strings.get("en") or FALLBACK_STRINGS["en"]
    template = table.get(key) or FALLBACK_STRINGS["en"].get(key, key)
    for arg in args:
        template = template.replace("%s", str(arg), 1)
    return template


def build_page_html() -> str:
    strings = load_strings()
    host_lang = get_ui_lang()
    html_path = BASE_DIR / "page.html"
    if not html_path.is_file():
        return f"<!doctype html><body><pre>Missing {html_path}</pre></body>"
    template = html_path.read_text(encoding="utf-8")
    catalog_json = json.dumps(strings, ensure_ascii=False)
    return (
        template.replace("__LANG_ATTR__", host_lang or "en")
        .replace("__CATALOG__", catalog_json)
        .replace("__LANG__", json.dumps(host_lang))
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


def load_cached_printers() -> list[dict[str, str]]:
    if not PRINTERS_CACHE.is_file():
        return []
    try:
        raw = json.loads(PRINTERS_CACHE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    return [
        {
            "id": str(item["id"]),
            "ip": str(item["ip"]),
            "name": str(item.get("name") or item["id"]),
        }
        for item in raw
        if isinstance(item, dict) and "id" in item and "ip" in item
    ]


def save_cached_printers(printers: list[dict[str, str]]) -> None:
    PRINTERS_CACHE.write_text(
        json.dumps(printers, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def discover_all_cc1(timeout: float = 2.5) -> list[dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(b"M99999", ("255.255.255.255", 3000))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(remaining)
            try:
                raw, addr = sock.recvfrom(4096)
            except TimeoutError:
                break
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            data = payload.get("Data", {})
            mainboard_id = str(data.get("MainboardID") or "").strip()
            if not mainboard_id:
                continue
            found[mainboard_id] = {
                "id": mainboard_id,
                "ip": str(data.get("MainboardIP") or addr[0]),
                "name": str(data.get("Name") or data.get("MachineName") or mainboard_id),
            }
    return list(found.values())


def get_printers(force_scan: bool = False) -> list[dict[str, str]]:
    if not force_scan:
        cached = load_cached_printers()
        if cached:
            return cached
    merged = {item["id"]: item for item in load_cached_printers()}
    for item in discover_all_cc1():
        merged[item["id"]] = item
    printers = list(merged.values())
    if printers:
        save_cached_printers(printers)
    return printers


def pick_printer(printers: list[dict[str, str]], printer_id: str) -> dict[str, str]:
    return next((item for item in printers if item["id"] == printer_id), printers[0])


def sdcp_call(ws: Any, mainboard_id: str, cmd: int, body: dict[str, Any]) -> dict[str, Any]:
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
    ws.send(json.dumps(message))

    while True:
        raw = ws.recv(timeout=5.0)
        reply = json.loads(raw)
        reply_data = reply.get("Data", {})
        if reply_data.get("Cmd") == cmd and reply_data.get("RequestID") == req_id:
            return reply_data.get("Data", {})


def list_cc1_files(
    lang: str, printer_id: str = "", force_scan: bool = False
) -> tuple[str, list[str], list[dict[str, str]], str]:
    printers = get_printers(force_scan=force_scan)
    if not printers:
        return tr(lang, "no_printer"), [], [], ""

    printer = pick_printer(printers, printer_id)
    ip = PRINTER_IP or printer["ip"]
    mainboard_id = printer["id"]
    uri = f"ws://{ip}:3030/websocket"

    with ws_connect(uri, open_timeout=5) as ws:
        listing = sdcp_call(ws, mainboard_id, 258, {"Url": STORAGE_ROOT})
        files = extract_sdcp_files(listing, STORAGE_ROOT)
        return tr(lang, "listed", len(files), STORAGE_ROOT, ip), files, printers, mainboard_id


def delete_cc1_files(
    selected_files: list[str], lang: str, printer_id: str = ""
) -> tuple[str, list[str], list[dict[str, str]], str]:
    targets = [normalize_sdcp_path(path, STORAGE_ROOT) for path in selected_files]
    printers = get_printers(force_scan=False)
    if not printers:
        return tr(lang, "no_printer"), [], [], ""

    printer = pick_printer(printers, printer_id)
    ip = PRINTER_IP or printer["ip"]
    mainboard_id = printer["id"]

    if not targets:
        return tr(lang, "no_selection"), [], printers, mainboard_id

    if DRY_RUN:
        return tr(lang, "dry_run", ip, len(targets)), [], printers, mainboard_id

    uri = f"ws://{ip}:3030/websocket"
    with ws_connect(uri, open_timeout=5) as ws:
        result = sdcp_call(ws, mainboard_id, 259, {"FileList": targets, "FolderList": []})
        failed = result.get("ErrData", [])
        listing = sdcp_call(ws, mainboard_id, 258, {"Url": STORAGE_ROOT})
        remaining = extract_sdcp_files(listing, STORAGE_ROOT)
        ok_count = len(targets) - len(failed)
        return tr(lang, "deleted", ip, ok_count, len(failed)), remaining, printers, mainboard_id


class RmOrcaScript(orca.script.ScriptPluginCapabilityBase):
    def __init__(self) -> None:
        super().__init__()
        self._win: Any = None

    def get_name(self) -> str:
        return "Elegoo CC1 history"

    def execute(self) -> orca.ExecutionResult:
        if self._win is not None:
            try:
                if self._win.is_open():
                    return orca.ExecutionResult.success("Ventana ya abierta.")
            except AttributeError:
                self._win = None

        self._win = orca.host.ui.create_window(
            html=build_page_html(),
            title="Elegoo CC1 history",
            on_message=self._on_message,
            on_close=self._on_close,
        )
        return orca.ExecutionResult.success()

    def _on_close(self, *_args: Any) -> None:
        self._win = None

    def _post(self, payload: dict[str, Any]) -> None:
        if self._win is not None:
            self._win.post(payload)

    def _on_message(self, message: Any) -> None:
        if isinstance(message, (bytes, bytearray)):
            message = message.decode("utf-8", "replace")
        if isinstance(message, str):
            try:
                message = json.loads(message)
            except json.JSONDecodeError:
                return
        if not isinstance(message, dict):
            return

        msg_type = message.get("type")
        printer_id = str(message.get("printer_id") or "")
        lang = get_ui_lang() or "en"
        try:
            if msg_type in {"load", "scan"}:
                status, files, printers, active_id = list_cc1_files(
                    lang,
                    printer_id=printer_id,
                    force_scan=(msg_type == "scan"),
                )
                self._post(
                    {
                        "type": "files",
                        "files": files,
                        "status": status,
                        "printers": printers,
                        "active_printer_id": active_id,
                    }
                )
            elif msg_type == "save":
                chosen = [str(item) for item in message.get("files", [])]
                status, remaining, printers, active_id = delete_cc1_files(
                    chosen, lang, printer_id=printer_id
                )
                if DRY_RUN:
                    self._post({"type": "status", "status": status})
                else:
                    self._post(
                        {
                            "type": "files",
                            "files": remaining,
                            "status": status,
                            "printers": printers,
                            "active_printer_id": active_id,
                        }
                    )
            elif msg_type == "close" and self._win is not None:
                self._win.close()
                self._win = None
        except (OSError, TimeoutError, json.JSONDecodeError, WebSocketException) as exc:
            self._post({"type": "status", "status": tr(lang, "error", exc)})


@orca.plugin
class RmOrcaPlugin(orca.base):
    def register_capabilities(self) -> None:
        orca.request_permissions(
            fs_readwrite=[str(PRINTERS_CACHE)],
            network_socket=["('255.255.255.255', 3000)"],
        )
        orca.register_capability(RmOrcaScript)
