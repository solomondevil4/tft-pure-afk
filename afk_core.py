"""Core utilities for TFT AFK automation (LCU/SGP API, log watcher, Win32, RapidOCR, vision)."""

from __future__ import annotations

import ctypes
import json
import os
import re
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np
import psutil
import requests
import urllib3
from PIL import ImageGrab

try:
    from rapidocr_onnxruntime import RapidOCR
except ImportError:
    RapidOCR = None  # type: ignore[assignment]

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "afk_config.json"
TEMPLATES_DIR = BASE_DIR / "afk_templates"

TFT_PROCESS_NAME = "TFTTencentClient-Win64-Shipping.exe"
TFT_LOG_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "TFT" / "Saved" / "Logs" / "TFT.log"

QUEUE_NAMES = {
    1090: "普通匹配",
    1100: "排位赛",
    1160: "双人作战",
    1170: "狂暴/宝典模式",
    1220: "发条鸟的试炼",
    6110: "回归赛季",
}

DEFAULT_CONFIG: dict[str, Any] = {
    "queue_id": 1090,
    "surrender_stage": "3-1",
    "surrender_retry_interval_sec": 15.0,
    "surrender_min_ingame_sec": 120.0,
    "stage_check_interval_sec": 4.0,
    "use_ocr": True,
    "ocr_min_score": 0.55,
    "ocr_fuzzy_ratio": 0.60,
    "ocr_self_hp_min_height_norm": 0.019,
    "queue_random_delay_min_sec": 0,
    "queue_random_delay_max_sec": 5,
    "queue_timeout_min": 5,
    "post_game_settle_timeout_sec": 30,
    "min_ingame_sec_before_health_check": 120,
    "exit_btn_check_interval_sec": 4.0,
    "exit_btn_fast_interval_sec": 1.0,
    "health_check_interval_sec": 4.0,
    "health_gone_confirm_sec": 24.0,
    "auto_focus_for_check": True,
    "auto_exit_via_esc_when_health_gone": True,
    "search_fullscreen_buttons": True,
    "dismiss_popup_with_esc": True,
    "post_game_click_to_lobby": True,
    "post_game_click_point": [0.5, 0.5],
    "post_game_extra_clicks": 3,
    "post_game_max_clicks": 10,
    "post_game_click_interval_sec": 1.6,
    "self_marker_threshold": 0.70,
    "exit_btn_threshold": 0.72,
    "play_again_threshold": 0.65,
    "settlement_next_threshold": 0.68,
    "accept_btn_threshold": 0.72,
    "start_match_threshold": 0.72,
    "esc_exit_threshold": 0.70,
    "confirm_exit_threshold": 0.70,
    "popup_close_threshold": 0.72,
    "health_alive_colored_floor": 0.012,
    "health_alive_colored_factor": 0.08,
    "calibrated_client_size": None,
    "regions": {
        "self_marker": None,
        "health_bar": None,
        "health_search_area": None,
        "exit_game_btn": None,
        "play_again_btn": None,
        "settlement_next_btn": None,
        "esc_exit_btn": None,
        "surrender_btn": None,
        "confirm_exit_btn": None,
        "start_match_btn": None,
        "accept_btn": None,
        "popup_close_1": None,
        "popup_close_2": None,
        "popup_close_3": None,
    },
    "health_bar_offset": None,
    "health_baseline": None,
}


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load config merged with defaults."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            user_cfg = json.load(f)
        for k, v in user_cfg.items():
            if k == "regions" and isinstance(v, dict):
                cfg["regions"].update(v)
            else:
                cfg[k] = v
    return cfg


def save_config(cfg: dict[str, Any], path: Path = CONFIG_PATH) -> None:
    """Persist config to disk."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def compute_health_bar_offset(
    self_marker: Optional[list[float]],
    health_bar: Optional[list[float]],
) -> Optional[list[float]]:
    """Compute [dx, dy, bw, bh] of health_bar relative to self_marker top-left."""
    if not self_marker or not health_bar or len(self_marker) != 4 or len(health_bar) != 4:
        return None
    dx = health_bar[0] - self_marker[0]
    dy = health_bar[1] - self_marker[1]
    bw = health_bar[2] - health_bar[0]
    bh = health_bar[3] - health_bar[1]
    return [round(dx, 5), round(dy, 5), round(bw, 5), round(bh, 5)]


# ---------------------------------------------------------------------------
# Win32 DPI-Aware Window & Input Helpers
# ---------------------------------------------------------------------------

user32 = ctypes.windll.user32
try:
    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    pass

SW_RESTORE = 9
SW_SHOW = 5
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
KEYEVENTF_KEYUP = 0x0002
VK_ESCAPE = 0x1B


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_ulong),
        ("wParamL", ctypes.c_ushort),
        ("wParamH", ctypes.c_ushort),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("union", _INPUT_UNION)]


@dataclass
class WindowRect:
    hwnd: int
    left: int
    top: int
    width: int
    height: int
    minimized: bool
    foreground: bool
    title: str


def is_tft_process_running() -> bool:
    for p in psutil.process_iter(["name"]):
        if p.info.get("name") == TFT_PROCESS_NAME:
            return True
    return False


def is_current_process_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_tft_process_elevated() -> Optional[bool]:
    """Return True if TFTTencentClient-Win64-Shipping is running elevated (requires admin to click)."""
    advapi32 = ctypes.windll.advapi32
    kernel32 = ctypes.windll.kernel32
    for p in psutil.process_iter(["pid", "name"]):
        if p.info.get("name") == TFT_PROCESS_NAME:
            hproc = kernel32.OpenProcess(0x1000, False, p.info["pid"])
            if not hproc:
                return True
            htok = wintypes.HANDLE()
            try:
                if not advapi32.OpenProcessToken(hproc, 0x0008, ctypes.byref(htok)):
                    return True
                elev = wintypes.DWORD()
                ret_len = wintypes.DWORD()
                if advapi32.GetTokenInformation(htok, 20, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)):
                    return bool(elev.value)
            finally:
                if htok:
                    kernel32.CloseHandle(htok)
                kernel32.CloseHandle(hproc)
    return None


def find_tft_window() -> Optional[WindowRect]:
    """Locate the main TFTTencentClient-Win64-Shipping window and its client rect."""
    pids = {
        p.info["pid"]
        for p in psutil.process_iter(["pid", "name"])
        if p.info.get("name") == TFT_PROCESS_NAME
    }
    if not pids:
        return None

    candidates: list[WindowRect] = []
    fg_hwnd = user32.GetForegroundWindow()

    def enum_cb(hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in pids:
            return True
        if not user32.IsWindowVisible(hwnd):
            return True

        minimized = bool(user32.IsIconic(hwnd))
        crect = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(crect))
        w = crect.right - crect.left
        h = crect.bottom - crect.top

        if not minimized and (w < 400 or h < 300):
            return True

        pt = wintypes.POINT(0, 0)
        user32.ClientToScreen(hwnd, ctypes.byref(pt))
        tlen = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(tlen + 1)
        if tlen > 0:
            user32.GetWindowTextW(hwnd, buf, tlen + 1)

        candidates.append(
            WindowRect(
                hwnd=hwnd,
                left=pt.x,
                top=pt.y,
                width=w,
                height=h,
                minimized=minimized,
                foreground=(hwnd == fg_hwnd),
                title=buf.value,
            )
        )
        return True

    cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows(cb_type(enum_cb), 0)

    if not candidates:
        return None
    candidates.sort(key=lambda c: (not c.minimized, c.width * c.height), reverse=True)
    return candidates[0]


def bring_window_to_front(hwnd: int) -> bool:
    """Restore if minimized and attempt to bring window to foreground."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.35)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)

    if user32.GetForegroundWindow() == hwnd:
        return True

    user32.SetForegroundWindow(hwnd)
    if user32.GetForegroundWindow() == hwnd:
        return True

    fg_hwnd = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
    attached = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        user32.SwitchToThisWindow(hwnd, True)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
    time.sleep(0.2)
    return user32.GetForegroundWindow() == hwnd


def _capture_via_printwindow(win: WindowRect) -> Optional[np.ndarray]:
    """Capture a non-minimized window even if covered by other windows via PrintWindow."""
    if win.minimized or win.width <= 0 or win.height <= 0:
        return None
    gdi32 = ctypes.windll.gdi32
    hwnd = win.hwnd
    w, h = win.width, win.height
    hwnd_dc = user32.GetDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    old_obj = None
    try:
        old_obj = gdi32.SelectObject(mem_dc, bmp)
        # PW_RENDERFULLCONTENT = 2 (works for DX/DWM composition)
        ok = user32.PrintWindow(hwnd, mem_dc, 2)
        if not ok:
            ok = user32.PrintWindow(hwnd, mem_dc, 0)
        if not ok:
            return None

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", ctypes.c_uint32),
                ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32),
                ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16),
                ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32),
                ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32),
                ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32),
            ]

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        buf = (ctypes.c_ubyte * (w * h * 4))()
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        if lines != h:
            return None
        arr = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4))
        bgr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
        if float(np.mean(bgr[::8, ::8])) < 4.0:
            return None
        return bgr
    except Exception:
        return None
    finally:
        if old_obj:
            gdi32.SelectObject(mem_dc, old_obj)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)


def capture_client_bgr(win: WindowRect, allow_background: bool = False) -> Optional[np.ndarray]:
    """Capture TFT client area as OpenCV BGR image."""
    if win.minimized or win.width <= 0 or win.height <= 0:
        return None
    if win.foreground or not allow_background:
        bbox = (win.left, win.top, win.left + win.width, win.top + win.height)
        img = ImageGrab.grab(bbox=bbox, all_screens=True)
        rgb = np.array(img)
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    return _capture_via_printwindow(win)


def click_screen(x: int, y: int) -> bool:
    """Move cursor and left-click physical screen coordinates. Returns False if SendInput failed."""
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.06)
    down = INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN)))
    up = INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP)))
    arr = (INPUT * 2)(down, up)
    s1 = user32.SendInput(1, ctypes.byref(arr[0]), ctypes.sizeof(INPUT))
    time.sleep(0.05)
    s2 = user32.SendInput(1, ctypes.byref(arr[1]), ctypes.sizeof(INPUT))
    return bool(s1 and s2)


def click_norm(win: WindowRect, nx: float, ny: float, ensure_front: bool = True) -> bool:
    """Click normalized coordinates [0..1] inside the TFT client window."""
    if ensure_front:
        bring_window_to_front(win.hwnd)
        win = find_tft_window() or win
    x = win.left + int(round(nx * win.width))
    y = win.top + int(round(ny * win.height))
    return click_screen(x, y)


def press_escape(win: Optional[WindowRect] = None) -> None:
    """Send Escape key (VK + hardware scancode for Unreal Engine)."""
    if win:
        bring_window_to_front(win.hwnd)
    scan = user32.MapVirtualKeyW(VK_ESCAPE, 0)
    down = INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(ki=KEYBDINPUT(wVk=VK_ESCAPE, wScan=scan, dwFlags=0)),
    )
    up = INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(ki=KEYBDINPUT(wVk=VK_ESCAPE, wScan=scan, dwFlags=KEYEVENTF_KEYUP)),
    )
    user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))
    time.sleep(0.05)
    user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))


# ---------------------------------------------------------------------------
# LCU + SGP API Client
# ---------------------------------------------------------------------------


class SgpError(RuntimeError):
    def __init__(self, api: str, status: Optional[int], detail: str = "") -> None:
        self.api = api
        self.status = status
        super().__init__(f"SGP {api} 失败 ({status}): {detail}")


class LcuSgpClient:
    """Handles LeagueClient local API + Riot/Tencent SGP matchmaking endpoints."""

    AFK_READY_BODY = {
        "additionalInventoryJWT": "",
        "afkReady": True,
        "initialSpellIds": [],
        "lastSelectedSkinIdByChampionId": {},
        "simplifiedInventoryJWT": "",
    }

    def __init__(self) -> None:
        self._lcu_session: Optional[requests.Session] = None
        self._lcu_base: Optional[str] = None
        self._edge_url: Optional[str] = None
        self._puuid: Optional[str] = None
        self._sgp_session = requests.Session()
        self._sgp_session.trust_env = False
        self._sgp_session.verify = False

    def _discover_lcu(self) -> tuple[str, str]:
        for p in psutil.process_iter(["name", "cmdline"]):
            name = p.info.get("name") or ""
            if name not in ("LeagueClientUx.exe", "LeagueClient.exe"):
                continue
            cmd = " ".join(p.info.get("cmdline") or [])
            m_port = re.search(r"--app-port=(\d+)", cmd)
            m_tok = re.search(r"--remoting-auth-token=([\w-]+)", cmd)
            if m_port and m_tok:
                return m_port.group(1), m_tok.group(1)
        raise RuntimeError("未找到 LeagueClient 进程，请确认英雄联盟/云顶之弈客户端已登录")

    def _ensure_lcu(self, force_refresh: bool = False) -> requests.Session:
        if self._lcu_session is None or force_refresh:
            port, tok = self._discover_lcu()
            s = requests.Session()
            s.trust_env = False
            s.verify = False
            s.auth = ("riot", tok)
            self._lcu_session = s
            self._lcu_base = f"https://127.0.0.1:{port}"
            self._edge_url = None
            self._puuid = None
        return self._lcu_session

    def lcu_get(self, endpoint: str) -> Any:
        for attempt in range(2):
            s = self._ensure_lcu(force_refresh=(attempt == 1))
            try:
                r = s.get(f"{self._lcu_base}{endpoint}", timeout=8)
                r.raise_for_status()
                return r.json()
            except Exception:
                if attempt == 1:
                    raise
        return None

    def _get_sgp_context(self) -> tuple[str, str, str]:
        if not self._edge_url or not self._puuid:
            edge = self.lcu_get("/lol-client-config/v3/client-config/lol.client_settings.league_edge.url")
            summoner = self.lcu_get("/lol-summoner/v1/current-summoner")
            if not isinstance(edge, str) or not edge.startswith("https://"):
                raise RuntimeError("从 LCU 获取 SGP 域名失败")
            if not isinstance(summoner, dict) or not summoner.get("puuid"):
                raise RuntimeError("从 LCU 获取玩家 PUUID 失败")
            self._edge_url = edge.rstrip("/")
            self._puuid = summoner["puuid"]

        token = self.lcu_get("/lol-league-session/v1/league-session-token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("从 LCU 获取 session token 失败")
        return self._edge_url, self._puuid, token

    def _sgp_req(self, api: str, method: str, path: str, body: Any = None, expect_ok: bool = True) -> tuple[int, Any]:
        base, _, token = self._get_sgp_context()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        try:
            r = self._sgp_session.request(method, f"{base}{path}", json=body, headers=headers, timeout=10)
        except Exception as e:
            raise SgpError(api, None, str(e)) from e

        data: Any = None
        try:
            if r.text:
                data = r.json()
        except Exception:
            data = r.text

        if expect_ok and not (200 <= r.status_code < 300):
            detail = ""
            if isinstance(data, dict):
                detail = " ".join(str(x) for x in (data.get("errorCode"), data.get("message")) if x)
            elif isinstance(data, str):
                detail = data[:120]
            raise SgpError(api, r.status_code, detail)
        return r.status_code, data

    def get_tft_party(self) -> tuple[str, str]:
        _, puuid, _ = self._get_sgp_context()
        _, data = self._sgp_req("players", "GET", f"/parties-ledge/v1/players/{puuid}")
        for pt in (data or {}).get("parties", []):
            if pt and pt.get("partyProduct") == "tft" and pt.get("partyId") and pt.get("platformId"):
                return pt["partyId"], pt["platformId"]
        raise RuntimeError("未找到云顶之弈小队，请确认 TFT 独立客户端已启动并登录")

    def get_queue_max_party_size(self, queue_id: int) -> int:
        try:
            q = self.lcu_get(f"/lol-game-queues/v1/queues/{queue_id}")
            size = int(q.get("maximumParticipantListSize", 0))
            if size > 0:
                return size
        except Exception:
            pass
        return 1 if queue_id == 1220 else 8

    def set_game_mode(self, party_id: str, queue_id: int) -> None:
        max_size = self.get_queue_max_party_size(queue_id)
        self._sgp_req(
            "gamemode",
            "PUT",
            f"/parties-ledge/v1/parties/{party_id}/gamemode",
            body={
                "queueId": queue_id,
                "maxPartySize": max_size,
                "gameCustomization": {},
                "gameType": "",
            },
        )

    def start_matchmaking(self, party_id: str) -> None:
        _, puuid, _ = self._get_sgp_context()
        self._sgp_req("startAction", "POST", f"/parties-ledge/v1/parties/{party_id}/members/{puuid}/startAction")

    def stop_matchmaking(self, party_id: str) -> None:
        _, puuid, _ = self._get_sgp_context()
        self._sgp_req("stopAction", "POST", f"/parties-ledge/v1/parties/{party_id}/members/{puuid}/stopAction")

    def accept_match(self) -> None:
        self._sgp_req(
            "indicateAfkReadiness",
            "POST",
            "/team-builder-ledge/v3/indicateAfkReadiness",
            body=self.AFK_READY_BODY,
        )

    def is_in_game(self) -> bool:
        _, platform_id = self.get_tft_party()
        _, puuid, _ = self._get_sgp_context()
        status, data = self._sgp_req(
            "gsm",
            "GET",
            f"/gsm/v1/ledge/region/{platform_id}/puuid/{puuid}",
            expect_ok=False,
        )
        if status == 200:
            return True
        if status == 404:
            return False
        raise SgpError("gsm", status, str(data)[:120])


# ---------------------------------------------------------------------------
# TFT.log Watcher
# ---------------------------------------------------------------------------

RE_LOBBY_STATE = re.compile(r"Entering LobbyState\[ETFTLobbyState::(\w+)\]")
RE_PARTY_EVENT = re.compile(r"TFTPartiesService_\d+: Event\[(\w+)\] received")
RE_JOINING_SERVER = re.compile(r"Joining game server at Host\[")
RE_PRESENTATION_READY = re.compile(r"GameMode\[Match\] TerminalEdge\[presentation_ready\]")
RE_MATCH_FINISHED = re.compile(
    r"RGIOPRms: Received RMS message ID '[^']*' for resource 'cap/(?:missions/v1/notifications|progression/v1/notifications/cache/invalidate)'"
)
RE_CLIENT_EXIT = re.compile(r"LogExit: Exiting\.")


class TftLogWatcher:
    """Incrementally tails TFT.log and emits lobby / match / game events."""

    def __init__(self, log_file: Path = TFT_LOG_FILE) -> None:
        self.log_file = log_file
        self._file_id: Optional[tuple[int, int]] = None
        self._offset = 0
        self._carry = b""
        self.lobby_state: Optional[str] = None
        self.game_loaded: bool = False
        self.match_finished_seen: bool = False
        self.events: list[tuple[str, Any]] = []

    def initial_scan(self) -> None:
        if not self.log_file.exists():
            return
        st = self.log_file.stat()
        self._file_id = (st.st_dev, st.st_ino)
        self._offset = 0
        self._carry = b""
        self.lobby_state = None
        self.game_loaded = False
        self.match_finished_seen = False
        self._read_new(st.st_size, emit=False)

    def poll(self) -> list[tuple[str, Any]]:
        self.events.clear()
        if not self.log_file.exists():
            return []
        st = self.log_file.stat()
        fid = (st.st_dev, st.st_ino)
        if (self._file_id is not None and fid != self._file_id) or st.st_size < self._offset:
            self._offset = 0
            self._carry = b""
            self.lobby_state = None
            self.game_loaded = False
            self.match_finished_seen = False
            self.events.append(("client_exit", None))
        self._file_id = fid
        if st.st_size > self._offset:
            self._read_new(st.st_size, emit=True)
        return list(self.events)

    def _read_new(self, size: int, emit: bool) -> None:
        with open(self.log_file, "rb") as f:
            f.seek(self._offset)
            chunk = f.read(size - self._offset)
        self._offset += len(chunk)
        data = self._carry + chunk
        last_nl = data.rfind(b"\n")
        if last_nl < 0:
            self._carry = data
            return
        self._carry = data[last_nl + 1 :]
        text = data[:last_nl].decode("utf-8", errors="ignore")
        for line in text.splitlines():
            self._handle_line(line, emit)

    def _handle_line(self, line: str, emit: bool) -> None:
        m_lobby = RE_LOBBY_STATE.search(line)
        if m_lobby:
            state = m_lobby.group(1)
            if state != self.lobby_state:
                prev = self.lobby_state
                self.lobby_state = state
                self.game_loaded = False
                if state != "InGame":
                    self.match_finished_seen = False
                if emit:
                    self.events.append(("lobby_state", (state, prev)))
            return

        if RE_PRESENTATION_READY.search(line):
            if self.lobby_state == "InGame" and not self.game_loaded:
                self.game_loaded = True
                if emit:
                    self.events.append(("game_loaded", None))
            return

        if RE_CLIENT_EXIT.search(line):
            self.lobby_state = None
            self.game_loaded = False
            self.match_finished_seen = False
            if emit:
                self.events.append(("client_exit", None))
            return

        if not emit:
            return

        m_party = RE_PARTY_EVENT.search(line)
        if m_party:
            self.events.append(("party_event", m_party.group(1)))
        elif RE_JOINING_SERVER.search(line):
            self.events.append(("joining_server", None))
        elif self.lobby_state == "InGame" and self.game_loaded and RE_MATCH_FINISHED.search(line):
            self.match_finished_seen = True
            self.events.append(("match_finished", None))


# ---------------------------------------------------------------------------
# RapidOCR Engine & Fuzzy Text Matching
# ---------------------------------------------------------------------------


@dataclass
class OcrItem:
    text: str
    score: float
    center: tuple[float, float]
    box: list[float]
    height_norm: float


def _ordered_char_overlap(needle: str, hay: str) -> float:
    """Fraction of characters of needle appearing in hay in relative order."""
    if not needle or not hay:
        return 0.0
    pos = 0
    matched = 0
    for ch in needle:
        idx = hay.find(ch, pos)
        if idx >= 0:
            matched += 1
            pos = idx + 1
    return matched / float(len(needle))


class OcrEngine:
    """Lazy singleton wrapper around RapidOCR for zero-calibration UI & HP text recognition."""

    def __init__(self) -> None:
        self._engine: Any = None

    @property
    def available(self) -> bool:
        return RapidOCR is not None

    def _get_engine(self) -> Any:
        if self._engine is None:
            if RapidOCR is None:
                raise RuntimeError("未安装 rapidocr_onnxruntime，请先安装或关闭 use_ocr")
            self._engine = RapidOCR()
        return self._engine

    def read_roi(
        self,
        frame_bgr: np.ndarray,
        roi_norm: Optional[list[float]] = None,
        upscale: float = 1.0,
        min_score: float = 0.50,
    ) -> list[OcrItem]:
        """Run OCR on roi_norm (or full frame) and return items normalized to full frame."""
        if not self.available:
            return []
        fh, fw = frame_bgr.shape[:2]
        if roi_norm and len(roi_norm) == 4:
            ox = max(0, int(round(roi_norm[0] * fw)))
            oy = max(0, int(round(roi_norm[1] * fh)))
            ex = min(fw, int(round(roi_norm[2] * fw)))
            ey = min(fh, int(round(roi_norm[3] * fh)))
            crop = frame_bgr[oy:ey, ox:ex]
        else:
            ox, oy = 0, 0
            crop = frame_bgr

        if crop.size == 0 or crop.shape[0] < 8 or crop.shape[1] < 8:
            return []

        if abs(upscale - 1.0) > 0.05:
            crop_in = cv2.resize(
                crop,
                (max(8, int(round(crop.shape[1] * upscale))), max(8, int(round(crop.shape[0] * upscale)))),
                interpolation=cv2.INTER_CUBIC,
            )
            scale_used = upscale
        else:
            crop_in = crop
            scale_used = 1.0

        eng = self._get_engine()
        result, _ = eng(crop_in)
        items: list[OcrItem] = []
        for box_pts, txt, score in result or []:
            if float(score) < min_score:
                continue
            xs = [p[0] / scale_used + ox for p in box_pts]
            ys = [p[1] / scale_used + oy for p in box_pts]
            x1 = max(0.0, min(1.0, min(xs) / float(fw)))
            y1 = max(0.0, min(1.0, min(ys) / float(fh)))
            x2 = max(0.0, min(1.0, max(xs) / float(fw)))
            y2 = max(0.0, min(1.0, max(ys) / float(fh)))
            items.append(
                OcrItem(
                    text=str(txt).strip(),
                    score=float(score),
                    center=((x1 + x2) / 2.0, (y1 + y2) / 2.0),
                    box=[x1, y1, x2, y2],
                    height_norm=max(0.0, y2 - y1),
                )
            )
        return items

    @staticmethod
    def find_keyword(
        items: list[OcrItem],
        keywords: list[str],
        fuzzy_ratio: float = 0.60,
    ) -> Optional[tuple[str, OcrItem]]:
        """Find best matching OCR item for ordered priority list of keywords."""
        # 1. Exact substring pass first (in keyword priority order)
        for kw in keywords:
            for it in items:
                clean = re.sub(r"\s+", "", it.text)
                if kw in clean:
                    return kw, it
        # 2. Fuzzy ordered-character match fallback for longer stylized UI phrases (>= 4 chars)
        best: Optional[tuple[float, str, OcrItem]] = None
        for kw in keywords:
            if len(kw) < 4:
                continue
            for it in items:
                clean = re.sub(r"\s+", "", it.text)
                if len(clean) < 2:
                    continue
                ratio = _ordered_char_overlap(kw, clean)
                req_ratio = min(fuzzy_ratio, 0.50) if len(kw) >= 5 else fuzzy_ratio
                if ratio >= req_ratio and (best is None or ratio > best[0]):
                    best = (ratio, kw, it)
        if best is not None:
            return best[1], best[2]
        return None


# ---------------------------------------------------------------------------
# Vision / UI Detection
# ---------------------------------------------------------------------------


def imread_unicode(path: Path) -> Optional[np.ndarray]:
    if not path.exists():
        return None
    buf = np.fromfile(str(path), dtype=np.uint8)
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def imwrite_unicode(path: Path, img: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".png", img)
    if not ok:
        raise RuntimeError(f"无法编码图像: {path}")
    encoded.tofile(str(path))


def crop_norm(img: np.ndarray, rect_norm: list[float]) -> np.ndarray:
    h, w = img.shape[:2]
    x1 = max(0, min(w - 1, int(round(rect_norm[0] * w))))
    y1 = max(0, min(h - 1, int(round(rect_norm[1] * h))))
    x2 = max(x1 + 1, min(w, int(round(rect_norm[2] * w))))
    y2 = max(y1 + 1, min(h, int(round(rect_norm[3] * h))))
    return img[y1:y2, x1:x2]


def analyze_health_bar_patch(patch_bgr: np.ndarray) -> dict[str, float]:
    """
    Compute HSV vivid/bright stats for a health bar crop.
    For roughly square/circular crops (Set 19 circular health ring), evaluates only the
    outer annulus (0.60R..1.02R) so colorful Little Legend portraits in the center
    do not mask a depleted health ring.
    """
    h_px, w_px = patch_bgr.shape[:2]
    hsv = cv2.cvtColor(patch_bgr, cv2.COLOR_BGR2HSV)
    s = hsv[:, :, 1]
    v = hsv[:, :, 2]
    colored = (s >= 55) & (v >= 65)
    bright = v >= 170

    aspect = w_px / max(1.0, float(h_px))
    is_circular = 0.72 <= aspect <= 1.38 and min(h_px, w_px) >= 16
    if is_circular:
        yy, xx = np.ogrid[:h_px, :w_px]
        cy, cx = (h_px - 1) / 2.0, (w_px - 1) / 2.0
        ry, rx = max(1.0, h_px / 2.0), max(1.0, w_px / 2.0)
        r_norm = np.sqrt(((yy - cy) / ry) ** 2 + ((xx - cx) / rx) ** 2)
        ring_mask = (r_norm >= 0.60) & (r_norm <= 1.02)
        if np.any(ring_mask):
            return {
                "colored_ratio": float(np.mean(colored[ring_mask])),
                "bright_ratio": float(np.mean(bright[ring_mask])),
                "mean_v": float(np.mean(v[ring_mask])),
                "mean_s": float(np.mean(s[ring_mask])),
                "ring_mode": 1.0,
            }

    return {
        "colored_ratio": float(np.mean(colored)),
        "bright_ratio": float(np.mean(bright)),
        "mean_v": float(np.mean(v)),
        "mean_s": float(np.mean(s)),
        "ring_mode": 0.0,
    }


@dataclass
class MatchResult:
    matched: bool
    score: float
    center: Optional[tuple[float, float]]
    box: Optional[list[float]]


class UiDetector:
    """Combines RapidOCR zero-calibration detection with optional template/ring fallbacks."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.ocr = OcrEngine()

    def _template_path(self, key: str) -> Optional[Path]:
        user_tpl = TEMPLATES_DIR / f"{key}.png"
        if user_tpl.exists():
            return user_tpl
        return None

    def has_user_template(self, key: str) -> bool:
        return (TEMPLATES_DIR / f"{key}.png").exists()

    def match_template(
        self,
        frame_bgr: np.ndarray,
        key: str,
        threshold: float,
        search_region_norm: Optional[list[float]] = None,
    ) -> MatchResult:
        """Match a template within search_region_norm (or full frame if None)."""
        tpl_path = self._template_path(key)
        if tpl_path is None:
            return MatchResult(False, 0.0, None, None)
        tpl = imread_unicode(tpl_path)
        if tpl is None:
            return MatchResult(False, 0.0, None, None)

        fh, fw = frame_bgr.shape[:2]
        cal_size = self.cfg.get("calibrated_client_size")
        user_tpl_used = self.has_user_template(key)
        ref_w, ref_h = (cal_size[0], cal_size[1]) if (user_tpl_used and cal_size) else (1280, 720)

        sx = fw / float(ref_w)
        sy = fh / float(ref_h)
        if abs(sx - 1.0) > 0.02 or abs(sy - 1.0) > 0.02:
            nw = max(4, int(round(tpl.shape[1] * sx)))
            nh = max(4, int(round(tpl.shape[0] * sy)))
            tpl = cv2.resize(tpl, (nw, nh), interpolation=cv2.INTER_AREA if sx < 1 else cv2.INTER_LINEAR)

        if search_region_norm and len(search_region_norm) == 4:
            ox = max(0, int(round(search_region_norm[0] * fw)))
            oy = max(0, int(round(search_region_norm[1] * fh)))
            ex = min(fw, int(round(search_region_norm[2] * fw)))
            ey = min(fh, int(round(search_region_norm[3] * fh)))
            roi = frame_bgr[oy:ey, ox:ex]
        else:
            ox, oy = 0, 0
            roi = frame_bgr

        if roi.shape[0] < tpl.shape[0] or roi.shape[1] < tpl.shape[1]:
            roi = frame_bgr
            ox, oy = 0, 0
            if roi.shape[0] < tpl.shape[0] or roi.shape[1] < tpl.shape[1]:
                return MatchResult(False, 0.0, None, None)

        res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        x1 = (ox + max_loc[0]) / float(fw)
        y1 = (oy + max_loc[1]) / float(fh)
        x2 = (ox + max_loc[0] + tpl.shape[1]) / float(fw)
        y2 = (oy + max_loc[1] + tpl.shape[0]) / float(fh)
        cx = (x1 + x2) / 2.0
        cy = (y1 + y2) / 2.0
        return MatchResult(bool(max_val >= threshold), float(max_val), (cx, cy), [x1, y1, x2, y2])

    def match_button(
        self,
        frame_bgr: np.ndarray,
        key: str,
        threshold: float,
    ) -> tuple[bool, float, Optional[tuple[float, float]]]:
        """Match a UI button template."""
        search_region: Optional[list[float]] = None
        if not self.cfg.get("search_fullscreen_buttons", True):
            region_norm = (self.cfg.get("regions") or {}).get(key)
            if region_norm and len(region_norm) == 4:
                pad_x = max(0.08, (region_norm[2] - region_norm[0]) * 0.8)
                pad_y = max(0.08, (region_norm[3] - region_norm[1]) * 1.0)
                search_region = [
                    max(0.0, region_norm[0] - pad_x),
                    max(0.0, region_norm[1] - pad_y),
                    min(1.0, region_norm[2] + pad_x),
                    min(1.0, region_norm[3] + pad_y),
                ]
        mr = self.match_template(frame_bgr, key, threshold, search_region_norm=search_region)
        return mr.matched, mr.score, mr.center

    def ocr_find_keywords(
        self,
        frame_bgr: np.ndarray,
        keywords: list[str],
        roi_norm: Optional[list[float]] = None,
        upscale: Optional[float] = None,
    ) -> Optional[tuple[str, OcrItem]]:
        """Run RapidOCR on frame/ROI and return matched (keyword, OcrItem)."""
        if not self.cfg.get("use_ocr", True) or not self.ocr.available:
            return None
        fh = frame_bgr.shape[0]
        if upscale is None:
            upscale = 2.0 if fh < 650 else (1.5 if fh < 950 else 1.0)
        items = self.ocr.read_roi(
            frame_bgr,
            roi_norm=roi_norm,
            upscale=upscale,
            min_score=float(self.cfg.get("ocr_min_score", 0.55)),
        )
        return self.ocr.find_keyword(
            items,
            keywords,
            fuzzy_ratio=float(self.cfg.get("ocr_fuzzy_ratio", 0.60)),
        )

    def read_game_stage(self, frame_bgr: np.ndarray) -> Optional[tuple[int, int]]:
        """Read top HUD stage text such as '1-2', '3-1' via RapidOCR."""
        if not self.cfg.get("use_ocr", True) or not self.ocr.available:
            return None
        fh = frame_bgr.shape[0]
        upscale = 2.5 if fh < 750 else 1.5
        items = self.ocr.read_roi(
            frame_bgr,
            roi_norm=[0.35, 0.00, 0.55, 0.06],
            upscale=upscale,
            min_score=0.50,
        )
        for it in items:
            m = re.search(r"(?<!\d)([1-8])\s*[-—–·.．]\s*([1-7])(?!\d)", it.text)
            if m:
                return int(m.group(1)), int(m.group(2))
        return None

    def check_ocr_self_health(self, frame_bgr: np.ndarray) -> tuple[Optional[bool], dict[str, Any]]:
        """
        Zero-calibration Set 19 OCR health detector on the right sidebar.
        Finds the player's own enlarged HP number (height_norm >= min_h or >1.35x opponent median)
        and checks if HP > 0.
        """
        if not self.cfg.get("use_ocr", True) or not self.ocr.available:
            return None, {}

        mean_frame_v = float(np.mean(cv2.cvtColor(frame_bgr[::8, ::8], cv2.COLOR_BGR2GRAY)))
        if mean_frame_v < 6.0:
            return True, {"transition_black": 1.0, "ocr_mode": 1.0}

        fh = frame_bgr.shape[0]
        upscale = 2.0 if fh < 700 else 1.5
        sidebar_roi = (self.cfg.get("regions") or {}).get("health_search_area") or [0.85, 0.10, 1.0, 0.82]
        items = self.ocr.read_roi(frame_bgr, roi_norm=sidebar_roi, upscale=upscale, min_score=0.50)

        num_items: list[tuple[int, OcrItem]] = []
        for it in items:
            clean = re.sub(r"[^\d-]", "", it.text)
            if re.fullmatch(r"-?\d{1,3}", clean):
                val = int(clean)
                if -50 <= val <= 200:
                    num_items.append((val, it))

        if not num_items:
            return False, {"ocr_mode": 1.0, "hp_found": 0, "colored_ratio": 0.0}

        heights = sorted(it.height_norm for _, it in num_items)
        median_h = heights[len(heights) // 2]
        min_self_h = float(self.cfg.get("ocr_self_hp_min_height_norm", 0.019))

        # Your own capsule HP text is enlarged (~2.3%-3.2% height vs opponents ~1.2%-1.5%)
        large_candidates = [
            (val, it)
            for val, it in num_items
            if it.height_norm >= min_self_h or (len(num_items) >= 3 and it.height_norm >= median_h * 1.35)
        ]

        if large_candidates:
            # Pick tallest candidate (most prominent self HP capsule)
            val, best_it = max(large_candidates, key=lambda x: x[1].height_norm)
            alive = val > 0
            return alive, {
                "ocr_mode": 1.0,
                "hp_found": 1,
                "hp": val,
                "height_norm": best_it.height_norm,
                "y_norm": best_it.center[1],
            }

        # Fallback: no enlarged self HP box detected (e.g. eliminated row shrunk or vanished)
        return False, {"ocr_mode": 1.0, "hp_found": 0, "max_h": heights[-1]}

    def list_popup_close_keys(self) -> list[str]:
        keys: list[str] = []
        if TEMPLATES_DIR.exists():
            for p in sorted(TEMPLATES_DIR.glob("popup_close*.png")):
                keys.append(p.stem)
        return keys

    def find_any_popup_close(
        self,
        frame_bgr: np.ndarray,
        threshold: Optional[float] = None,
    ) -> tuple[Optional[str], float, Optional[tuple[float, float]]]:
        """Search full frame for any calibrated popup close/skip/confirm button."""
        thresh = float(self.cfg.get("popup_close_threshold", 0.72) if threshold is None else threshold)
        best_key: Optional[str] = None
        best_score = 0.0
        best_center: Optional[tuple[float, float]] = None
        for key in self.list_popup_close_keys():
            mr = self.match_template(frame_bgr, key, thresh, search_region_norm=None)
            if mr.matched and mr.score > best_score:
                best_key = key
                best_score = mr.score
                best_center = mr.center
        return best_key, best_score, best_center

    def locate_dynamic_health_bar_rect(
        self,
        frame_bgr: np.ndarray,
    ) -> tuple[Optional[list[float]], dict[str, float]]:
        """Locate the player's calibrated health bar rect dynamically if configured."""
        regions = self.cfg.get("regions") or {}
        has_marker = self.has_user_template("self_marker") and bool(regions.get("self_marker"))
        if has_marker:
            search_area = regions.get("health_search_area")
            if not search_area or len(search_area) != 4:
                m = regions["self_marker"]
                search_area = [
                    max(0.0, m[0] - 0.10),
                    0.04,
                    min(1.0, m[2] + 0.10),
                    0.96,
                ]
            thresh = float(self.cfg.get("self_marker_threshold", 0.70))
            mr = self.match_template(frame_bgr, "self_marker", thresh, search_region_norm=search_area)
            info = {"dynamic_mode": 1.0, "marker_matched": 1.0 if mr.matched else 0.0, "marker_score": mr.score}
            if not mr.matched or mr.box is None:
                return None, info

            offset = self.cfg.get("health_bar_offset")
            if offset and len(offset) == 4:
                mx, my = mr.box[0], mr.box[1]
                bar_rect = [
                    max(0.0, min(0.99, mx + offset[0])),
                    max(0.0, min(0.99, my + offset[1])),
                    max(0.01, min(1.0, mx + offset[0] + offset[2])),
                    max(0.01, min(1.0, my + offset[1] + offset[3])),
                ]
                return bar_rect, info
            return mr.box, info

        static_rect = regions.get("health_bar")
        if static_rect and len(static_rect) == 4:
            return static_rect, {"dynamic_mode": 0.0}
        return None, {}

    def check_health_bar_alive(
        self,
        frame_bgr: np.ndarray,
        runtime_baseline: Optional[dict[str, float]] = None,
    ) -> tuple[Optional[bool], dict[str, Any]]:
        """
        Inspect player's health bar:
        1. If calibrated self_marker / health_bar exists, uses dynamic ring/bar detection.
        2. Otherwise (or when use_ocr is enabled without calibration), uses RapidOCR on the right sidebar.
        """
        regions = self.cfg.get("regions") or {}
        has_marker = self.has_user_template("self_marker") and bool(regions.get("self_marker"))
        has_static = bool(regions.get("health_bar"))

        if not has_marker and not has_static:
            return self.check_ocr_self_health(frame_bgr)

        mean_frame_v = float(np.mean(cv2.cvtColor(frame_bgr[::8, ::8], cv2.COLOR_BGR2GRAY)))
        if mean_frame_v < 6.0:
            return True, {"transition_black": 1.0}

        bar_rect, track_info = self.locate_dynamic_health_bar_rect(frame_bgr)
        if bar_rect is None:
            # Double-check with OCR before declaring dead if OCR is enabled
            if self.cfg.get("use_ocr", True) and self.ocr.available:
                ocr_alive, ocr_info = self.check_ocr_self_health(frame_bgr)
                if ocr_alive is True:
                    return True, ocr_info
            track_info["colored_ratio"] = 0.0
            track_info["colored_thresh"] = 0.0
            return False, track_info

        patch = crop_norm(frame_bgr, bar_rect)
        stats: dict[str, Any] = analyze_health_bar_patch(patch)
        stats.update(track_info)

        base = runtime_baseline or self.cfg.get("health_baseline") or {}
        base_colored = float(base.get("colored_ratio", 0.15))
        floor = float(self.cfg.get("health_alive_colored_floor", 0.012))
        factor = float(self.cfg.get("health_alive_colored_factor", 0.08))
        colored_thresh = min(floor, max(0.004, base_colored * factor))

        alive = stats["colored_ratio"] >= colored_thresh
        stats["colored_thresh"] = colored_thresh
        return alive, stats
