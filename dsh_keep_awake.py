# -*- coding: utf-8 -*-
"""DSH 息屏守护

v1.1.0

有 DSH / 大肥鱼 任务在跑 -> 保持亮屏（阻止息屏/睡眠）；
任务全部结束、并且用户没有在操作电脑、空闲满 N 分钟 -> 锁屏并按配置睡眠/休眠。

判定依据：DSH 会话进度缓存 ...\\storages\\session_projcache\\sessions\\*.json
  rows.turnBoundary.val.openTurnStartSeq 非空  = 该会话有正在进行的回合
  rows.inbox.val.queues / claim.pending 非空    = 有待处理的排队消息
只把最近改动过（默认 15 分钟内）的会话当作活跃，避免历史残留的未关闭回合永远卡住。

行为要点：
  * 关闭窗口 = 收起到系统托盘，守护继续在后台运行；托盘右键菜单可重新打开 / 立即扫描 / 暂停 / 退出。
  * 临时暂停：暂停 30 分钟后自动恢复（主界面按钮或托盘菜单）。
  * 开机自启动：写入当前用户 HKCU Run（可在界面开关）。
  * 会话目录每 scan_minutes 分钟扫描一次（默认 5 分钟）。
  * 界面每秒只做一次极廉价的本地检查（GetLastInputInfo），不读磁盘；
    一旦发现键鼠有新操作，空闲倒计时立即重置（用户在用电脑就不会触发息屏）。
  * 从睡眠/休眠唤醒后自动重新开始计时。
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

APP_VERSION = "1.1.0"
APP_TITLE = "DSH 息屏守护"
REPO_URL = "https://github.com/junebaiyi/dsh-keep-awake"

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "dsh_keep_awake.config.json"
LOG_PATH = APP_DIR / "dsh_keep_awake.log"
ICON_PATH = APP_DIR / "dsh_keep_awake.ico"
DEFAULT_SESSION_DIR = os.path.join(
    os.environ.get("USERPROFILE", os.path.expanduser("~")),
    ".dsh", "storages", "session_projcache", "sessions",
)
DEFAULT_FISH_SESSION_DIR = os.path.join(
    str(APP_DIR), "大肥鱼工作台", "引擎数据", ".dsh", "storages", "session_projcache", "sessions",
)
ACTIONS = ("睡眠", "休眠", "仅锁屏")
PAUSE_MINUTES = 30
USER_ACTIVE_SECONDS = 15.0   # 最近这么久内有键鼠操作 -> 显示“使用中”
RESET_LOG_MIN_IDLE = 20.0    # 倒计时已经走了这么久，才记录“键鼠重置”日志（防刷屏）

# ---------- Win32 ----------
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

kernel32.SetThreadExecutionState.argtypes = [ctypes.c_uint]
kernel32.SetThreadExecutionState.restype = ctypes.c_uint
kernel32.GetCurrentProcess.restype = ctypes.c_void_p
kernel32.CreateMutexW.restype = ctypes.c_void_p
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
user32.LockWorkStation.restype = ctypes.c_bool
powrprof.SetSuspendState.argtypes = [ctypes.c_bool, ctypes.c_bool, ctypes.c_bool]
powrprof.SetSuspendState.restype = ctypes.c_bool
user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
user32.FindWindowW.restype = ctypes.c_void_p
user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_size_t]
user32.PostMessageW.restype = ctypes.c_bool
user32.TrackPopupMenu.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
user32.TrackPopupMenu.restype = ctypes.c_int


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
user32.GetLastInputInfo.restype = ctypes.c_bool
kernel32.GetTickCount.restype = ctypes.c_uint


def seconds_since_last_input():
    """距用户最近一次键鼠操作的秒数；取不到时返回 None。"""
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        delta = (kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
        return delta / 1000.0
    except Exception:
        return None


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_uint), ("HighPart", ctypes.c_long)]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", _LUID), ("Attributes", ctypes.c_uint)]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", ctypes.c_uint), ("Privileges", _LUID_AND_ATTRIBUTES * 1)]


def enable_shutdown_privilege() -> bool:
    """给当前进程打开 SeShutdownPrivilege，SetSuspendState 才能成功。"""
    try:
        TOKEN_ADJUST_PRIVILEGES, TOKEN_QUERY, SE_PRIVILEGE_ENABLED = 0x20, 0x8, 0x2
        advapi32.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.LookupPrivilegeValueW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.POINTER(_LUID)]
        advapi32.AdjustTokenPrivileges.argtypes = [ctypes.c_void_p, ctypes.c_bool,
                                                   ctypes.POINTER(_TOKEN_PRIVILEGES), ctypes.c_uint,
                                                   ctypes.c_void_p, ctypes.c_void_p]
        h = ctypes.c_void_p()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(),
                                         TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, ctypes.byref(h)):
            return False
        luid = _LUID()
        if not advapi32.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ctypes.byref(luid)):
            return False
        tp = _TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
        ctypes.set_last_error(0)
        advapi32.AdjustTokenPrivileges(h, False, ctypes.byref(tp), 0, None, None)
        return ctypes.get_last_error() == 0
    except Exception:
        return False


# ---------- 会话缓存解析 ----------
KEY_PAT = {
    k: re.compile(rb'"' + k.encode() + rb'":\{"ver":\d+,"seq":\d+,"val":')
    for k in ("turnBoundary", "inbox")
}


def extract_val(data: bytes, key: str, limit: int = 12000):
    """从 projcache 原始字节里只抠出 rows.<key>.val，避免整份 JSON 解析。"""
    rows_at = data.find(b'"rows":{')
    if rows_at < 0:
        return None
    m = KEY_PAT[key].search(data, rows_at)
    if not m:
        try:
            j = json.loads(data.decode("utf-8"))
            row = ((j.get("record") or {}).get("rows") or {}).get(key) or {}
            return row.get("val")
        except Exception:
            return None
    chunk = data[m.end(): m.end() + limit].decode("utf-8", "ignore")
    if chunk.startswith("null"):
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(chunk)
    except ValueError:
        return None
    return obj


def inbox_has_pending(inbox) -> bool:
    if not isinstance(inbox, dict):
        return False
    q = inbox.get("queues") or {}
    for k in ("next-turn", "next-step"):
        v = q.get(k)
        if isinstance(v, list) and v:
            return True
    c = inbox.get("claim") or {}
    v = c.get("pending")
    return isinstance(v, list) and bool(v)


def inspect_sessions(folder: Path, stale_seconds: float) -> dict:
    now = time.time()
    info = {"active": [], "scanned": 0, "recent": 0, "latest_age_s": None, "errors": []}
    try:
        files = list(folder.glob("*.json"))
    except OSError as e:
        info["errors"].append("glob: %s" % e)
        return info
    for f in files:
        try:
            st = f.stat()
        except OSError:
            continue
        info["scanned"] += 1
        age = now - st.st_mtime
        if info["latest_age_s"] is None or age < info["latest_age_s"]:
            info["latest_age_s"] = round(age, 1)
        if age > stale_seconds:
            continue
        info["recent"] += 1
        try:
            data = f.read_bytes()
        except OSError as e:
            info["errors"].append("%s: %s" % (f.name, e))
            continue
        reason = "turn"
        tb = extract_val(data, "turnBoundary")
        busy = isinstance(tb, dict) and tb.get("openTurnStartSeq") is not None
        if not busy:
            inbox = extract_val(data, "inbox")
            if inbox_has_pending(inbox):
                busy = True
                reason = "inbox"
        if busy:
            info["active"].append({"session": f.stem, "reason": reason, "age_s": round(age, 1)})
    return info


def _to_int(value, default, lo=None, hi=None):
    try:
        n = int(float(str(value).strip()))
    except Exception:
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def load_config() -> dict:
    default = {
        "enabled": True,
        "keep_busy": True,
        "auto_sleep": True,
        "minutes": 10,
        "scan_minutes": 5,
        "stale_minutes": 15,
        "action": "睡眠",
        "reset_on_input": True,
        "dir": DEFAULT_SESSION_DIR,
        "fish_enabled": True,
        "fish_dir": DEFAULT_FISH_SESSION_DIR,
        "autostart": False,
    }
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        out = dict(default)
        for k in default:
            if k in data:
                out[k] = data[k]
    except Exception:
        return default
    out["minutes"] = _to_int(out.get("minutes"), 10, 1, 600)
    out["scan_minutes"] = _to_int(out.get("scan_minutes"), 5, 1, 30)
    out["stale_minutes"] = _to_int(out.get("stale_minutes"), 15, 1, 240)
    if out.get("action") not in ACTIONS:
        out["action"] = "睡眠"
    out["enabled"] = bool(out.get("enabled", True))
    out["keep_busy"] = bool(out.get("keep_busy", True))
    out["auto_sleep"] = bool(out.get("auto_sleep", True))
    out["fish_enabled"] = bool(out.get("fish_enabled", True))
    out["autostart"] = bool(out.get("autostart", False))
    out["reset_on_input"] = True
    return out


def _fmt_clock(sec) -> str:
    sec = int(max(0, sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return "%d:%02d:%02d" % (h, m, s) if h else "%02d:%02d" % (m, s)


def _short_session(name: str) -> str:
    n = str(name)
    return n.replace("session-", "")[:8]


# ======================================================================
# 配色 / PIL 绘图工具
# ======================================================================
FONT = "Microsoft YaHei UI"
NUMF = "Bahnschrift SemiBold"
MONOF = "Cascadia Mono"

C_BG0 = "#050912"
C_BG1 = "#0c1428"
CARD = "#101a2d"
CARD2 = "#152238"
LINE = "#223453"
LINE_HI = "#2a3f63"
TEXT = "#eef5ff"
MUTED = "#8ba1c2"
DIM = "#60779a"
ACCENT = "#4ddcff"
INDIGO = "#7d8cff"
GREEN = "#3fe0a2"
AMBER = "#ffc46b"
RED = "#ff6f87"
VIOLET = "#b592ff"
TRACK = "#1b2b46"
SBG = "#0b1525"


def _hex(c: str):
    c = c.lstrip("#")
    return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))


def _rgbhex(rgb) -> str:
    return "#%02x%02x%02x" % (int(rgb[0]), int(rgb[1]), int(rgb[2]))


def _mix_hex(c1: str, c2: str, t: float) -> str:
    a, b = _hex(c1), _hex(c2)
    t = max(0.0, min(1.0, float(t)))
    return _rgbhex(tuple(a[i] + (b[i] - a[i]) * t for i in range(3)))


def _draw_logo(px: int):
    """返回 px*px RGBA 的圆角渐变月亮图标。"""
    from PIL import Image, ImageDraw
    ss = 4 if px <= 64 else 2
    S = px * ss
    grad = Image.new("RGB", (S, S))
    top = _hex("#45e2ff")
    bot = _hex("#6d6bff")
    gd = ImageDraw.Draw(grad)
    for y in range(S):
        t = y / max(1, S - 1)
        gd.line([(0, y), (S, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
    rr = int(S * 0.27)
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=rr, fill=255)
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)
    # 白色新月
    white = Image.new("L", (S, S), 0)
    dw = ImageDraw.Draw(white)
    dw.ellipse([S * 0.17, S * 0.23, S * 0.73, S * 0.79], fill=255)
    dw.ellipse([S * 0.33, S * 0.15, S * 0.85, S * 0.67], fill=0)
    # 四角星
    cx, cy, r1, r2 = S * 0.755, S * 0.27, S * 0.105, S * 0.032
    pts = []
    for i in range(8):
        ang = -math.pi / 2 + i * math.pi / 4
        r = r1 if i % 2 == 0 else r2
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    dw.polygon(pts, fill=255)
    # 让月亮/星星也收在圆角范围内
    clip = Image.new("L", (S, S), 0)
    clip.paste(white, (0, 0), mask)
    img.paste(Image.new("RGB", (S, S), "#ffffff"), (0, 0), clip)
    return img.resize((px, px), Image.LANCZOS)


def _ensure_icon(force: bool = False):
    if ICON_PATH.exists() and not force:
        return
    try:
        img = _draw_logo(256)
        img.save(str(ICON_PATH), format="ICO",
                 sizes=[(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48), (64, 64), (128, 128), (256, 256)])
    except Exception:
        pass


# ---------- 开机自启动（HKCU Run，无需管理员） ----------
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "DSHKeepAwake"


def _autostart_command() -> str:
    exe = Path(sys.executable)
    if not getattr(sys, "frozen", False):
        if exe.name.lower() == "python.exe":
            cand = exe.with_name("pythonw.exe")
            if cand.exists():
                exe = cand
        elif exe.name.lower() != "pythonw.exe":
            cand = exe.with_name("pythonw.exe")
            if cand.exists():
                exe = cand
    if getattr(sys, "frozen", False):
        return '"%s"' % sys.executable
    return '"%s" "%s"' % (str(exe), str(Path(__file__).resolve()))


def _read_autostart() -> str:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, AUTOSTART_NAME)
            return str(val)
    except Exception:
        return ""


def set_autostart(enable: bool) -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enable:
                winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, _autostart_command())
            else:
                try:
                    winreg.DeleteValue(k, AUTOSTART_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


# ---------- 系统托盘（pywin32 + Shell_NotifyIconW） ----------
class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8)]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32), ("hWnd", ctypes.c_void_p), ("uID", ctypes.c_uint32),
        ("uFlags", ctypes.c_uint32), ("uCallbackMessage", ctypes.c_uint32), ("hIcon", ctypes.c_void_p),
        ("szTip", ctypes.c_wchar * 128), ("dwState", ctypes.c_uint32), ("dwStateMask", ctypes.c_uint32),
        ("szInfo", ctypes.c_wchar * 256), ("uVersion", ctypes.c_uint32), ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", ctypes.c_uint32), ("guidItem", _GUID), ("hBalloonIcon", ctypes.c_void_p),
    ]


shell32.Shell_NotifyIconW.argtypes = [ctypes.c_uint32, ctypes.POINTER(_NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = ctypes.c_int

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0x00000000, 0x00000001, 0x00000002
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x01, 0x02, 0x04, 0x10
NIIF_INFO = 0x01


class TrayIcon:
    CLASS_NAME = "DshKeepAwakeTrayHost"
    WM_TRAY = 0x8000 + 17
    WM_SHOW = 0x8000 + 18

    def __init__(self, icon_path, title, dispatch, enabled_getter, pause_getter=None):
        self.icon_path = str(icon_path)
        self.title = title
        self.dispatch = dispatch
        self.enabled_getter = enabled_getter
        self.pause_getter = pause_getter
        self.hwnd = None
        self._hicon = None
        self._thread = None
        self._ready = threading.Event()
        self._alive = False
        self._tip = title[:120]
        self._lock = threading.Lock()
        self.err = ""

    def start(self, timeout=3.0) -> bool:
        self._thread = threading.Thread(target=self._run, daemon=True, name="dsh-tray")
        self._thread.start()
        self._ready.wait(timeout)
        return bool(self.hwnd)

    def _nid(self, flags):
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self.hwnd or 0
        nid.uID = 1
        nid.uFlags = flags
        return nid

    def _run(self):
        try:
            import win32api
            import win32con
            import win32gui
        except Exception as e:
            self.err = "pywin32 不可用: %s" % e
            self._ready.set()
            return

        def wndproc(hwnd, msg, wparam, lparam):
            try:
                if msg == TrayIcon.WM_TRAY:
                    if lparam in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
                        self.dispatch("show")
                    elif lparam in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
                        self._popup_menu()
                elif msg == TrayIcon.WM_SHOW:
                    self.dispatch("show")
                elif msg == win32con.WM_DESTROY:
                    win32gui.PostQuitMessage(0)
            except Exception:
                pass
            return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

        wc = win32gui.WNDCLASS()
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = self.CLASS_NAME
        wc.lpfnWndProc = wndproc
        try:
            atom = win32gui.RegisterClass(wc)
        except Exception:
            atom = self.CLASS_NAME
        try:
            self.hwnd = win32gui.CreateWindow(atom, self.CLASS_NAME, 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
        except Exception as e:
            self.err = "CreateWindow: %s" % e
            self.hwnd = None
            self._ready.set()
            return
        if not self.hwnd:
            self._ready.set()
            return
        try:
            cx = win32api.GetSystemMetrics(win32con.SM_CXSMICON)
            cy = win32api.GetSystemMetrics(win32con.SM_CYSMICON)
            self._hicon = win32gui.LoadImage(0, self.icon_path, win32con.IMAGE_ICON, cx, cy,
                                             win32con.LR_LOADFROMFILE)
            if not self._hicon:
                self._hicon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
        except Exception:
            self._hicon = None
        self._add_icon()
        self._ready.set()
        win32gui.PumpMessages()

    def _add_icon(self):
        with self._lock:
            if not self.hwnd:
                return
            nid = self._nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
            nid.uCallbackMessage = self.WM_TRAY
            nid.hIcon = self._hicon or 0
            nid.szTip = self._tip[:127]
            self._alive = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

    def set_tooltip(self, text: str):
        text = (text or self.title)[:120]
        with self._lock:
            if not self._alive or not self.hwnd:
                return
            self._tip = text
            nid = self._nid(NIF_TIP)
            nid.szTip = text[:127]
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def balloon(self, title: str, msg: str):
        with self._lock:
            if not self._alive or not self.hwnd:
                return
            nid = self._nid(NIF_INFO)
            nid.szInfoTitle = title[:63]
            nid.szInfo = msg[:255]
            nid.dwInfoFlags = NIIF_INFO
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _popup_menu(self):
        import win32con
        import win32gui
        menu = win32gui.CreatePopupMenu()
        try:
            win32gui.AppendMenu(menu, win32con.MF_STRING, 1, "打开主界面")
            win32gui.AppendMenu(menu, win32con.MF_STRING, 2, "立即扫描")
            label = "暂停守护" if self.enabled_getter() else "恢复守护"
            win32gui.AppendMenu(menu, win32con.MF_STRING, 3, label)
            pause_label = "取消暂停" if (self.pause_getter and self.pause_getter()) else "暂停 30 分钟"
            win32gui.AppendMenu(menu, win32con.MF_STRING, 5, pause_label)
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(menu, win32con.MF_STRING, 4, "退出守护")
            try:
                win32gui.SetForegroundWindow(self.hwnd)
            except Exception:
                pass
            x, y = win32gui.GetCursorPos()
            flags = 0x0002 | 0x0020 | 0x0100 | 0x0080  # RIGHTBUTTON|BOTTOMALIGN|RETURNCMD|NONOTIFY
            cmd = user32.TrackPopupMenu(menu, flags, x, y, 0, self.hwnd, None)
            try:
                win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
            except Exception:
                pass
            mapping = {1: "show", 2: "scan", 3: "toggle", 4: "quit", 5: "pause"}
            if cmd in mapping:
                self.dispatch(mapping[cmd])
        except Exception:
            pass
        finally:
            try:
                win32gui.DestroyMenu(menu)
            except Exception:
                pass

    def stop(self):
        with self._lock:
            if self._alive and self.hwnd:
                nid = self._nid(0)
                try:
                    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                except Exception:
                    pass
                self._alive = False
            hwnd = self.hwnd
        if hwnd:
            try:
                import win32gui
                win32gui.PostMessage(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)


# ======================================================================
# 界面
# ======================================================================
class App:
    W = 1180
    H = 826

    def __init__(self, root):
        import tkinter as tk
        import tkinter.font as tkfont
        from PIL import Image, ImageDraw, ImageFont, ImageTk

        self.tk = tk
        self.Image = Image
        self.ImageDraw = ImageDraw
        self.ImageFont = ImageFont
        self.ImageTk = ImageTk
        self.tkfont = tkfont
        self.root = root
        try:
            self.K = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            self.K = 1.0
        self.cfg = load_config()
        self._quitting = False
        self._job = None
        self._drain_job = None
        self._applied_flags = None
        self.ui_queue = queue.Queue()
        self.tray = None
        self.tray_active = False

        # ---- 运行状态 ----
        self.busy = False
        self.active = []
        self.src_stats = {}
        self.scan_errors = []
        self.missing = []
        self.missing_main_dir = False
        self.last_scan_at = None
        self.next_scan_at = None
        self.idle_since = None
        self._locked_at = None
        self._sleep_issued = False
        self._last_sleep_action = 0.0
        self._prev_tick_wall = None
        self._last_reset_log = 0.0
        self._last_warn_text = ""
        self._last_warn_at = 0.0
        self._last_err_text = ""
        self._last_err_at = 0.0
        self._first_scan_done = False
        self._last_tip = ""
        self._last_tip_at = 0.0
        self._pause_until = 0.0
        self._pause_btn_state = None
        self._log_lines = []
        self._log_cache = {}
        self._gauge_key = None
        self._pill_key = None
        self.enabled_now = bool(self.cfg.get("enabled", True))
        self._hidden = False

        # ---- 字体 ----
        fams = set(tkfont.families(root))
        self.numf = NUMF if NUMF in fams else "Segoe UI Semibold"
        self.f_title = tkfont.Font(family=FONT, size=16, weight="bold")
        self.f_sub = tkfont.Font(family=FONT, size=9)
        self.f_card_title = tkfont.Font(family=FONT, size=11, weight="bold")
        self.f_label = tkfont.Font(family=FONT, size=10)
        self.f_small = tkfont.Font(family=FONT, size=8)
        self.f_smallish = tkfont.Font(family=FONT, size=9)
        self.f_tile_label = tkfont.Font(family=FONT, size=9)
        self.f_tile_val = tkfont.Font(family=self.numf, size=22)
        self.f_tile_word = tkfont.Font(family=FONT, size=16, weight="bold")
        self.f_tile_sub = tkfont.Font(family=FONT, size=8)
        self.f_gauge_num = tkfont.Font(family=self.numf, size=33)
        self.f_gauge_word = tkfont.Font(family=FONT, size=18, weight="bold")
        self.f_gauge_sub = tkfont.Font(family=FONT, size=9)
        self.f_headline = tkfont.Font(family=FONT, size=10, weight="bold")
        self.f_detail = tkfont.Font(family=FONT, size=8)
        self.f_btn = tkfont.Font(family=FONT, size=10, weight="bold")
        self.f_btn_small = tkfont.Font(family=FONT, size=8)
        self.f_log_time = tkfont.Font(family=MONOF, size=8)
        self.f_log = tkfont.Font(family=FONT, size=9)
        self.f_entry = tkfont.Font(family=FONT, size=9)
        self.f_caption = tkfont.Font(family=FONT, size=9)

        # ---- 变量 ----
        c = self.cfg
        self.v_enabled = tk.BooleanVar(value=bool(c["enabled"]))
        self.v_keep = tk.BooleanVar(value=bool(c["keep_busy"]))
        self.v_auto = tk.BooleanVar(value=bool(c["auto_sleep"]))
        self.v_minutes = tk.StringVar(value=str(c["minutes"]))
        self.v_scan = tk.StringVar(value=str(c["scan_minutes"]))
        self.v_stale = tk.StringVar(value=str(c["stale_minutes"]))
        self.v_action = tk.StringVar(value=str(c["action"]))
        self.v_dir = tk.StringVar(value=str(c["dir"]))
        self.v_fish = tk.BooleanVar(value=bool(c["fish_enabled"]))
        self.v_fish_dir = tk.StringVar(value=str(c["fish_dir"]))
        self.v_autostart = tk.BooleanVar(value=bool(c.get("autostart", False)))
        self.scan_every = self._read_scan_seconds()

        self._setup_window()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<Unmap>", self._on_unmap)
        self._save_config()

        # 托盘
        self.tray = TrayIcon(
            ICON_PATH, "DSH 息屏守护", self.ui_queue.put,
            lambda: bool(self.enabled_now),
            pause_getter=lambda: bool(self._pause_until and time.time() < self._pause_until),
        )
        self.tray_active = self.tray.start(timeout=3.0)
        if not self.tray_active:
            self._tick()
            self.root.after(400, lambda: self.log("[警告] 系统托盘初始化失败：%s" % (self.tray.err or "未知原因")))
        if self.v_autostart.get() and _read_autostart() != _autostart_command():
            if not set_autostart(True):
                self.log("[警告] 开机自启动同步失败（无法写入当前用户启动项）")
        self.log("已启动 · 每 %d 分钟扫描 · 空闲 %d 分钟%s"
                 % (_to_int(self.v_scan.get(), 5, 1, 30), _to_int(self.v_minutes.get(), 10, 1, 600),
                    "锁屏+" + self.v_action.get()))
        self._tick()
        self._drain_queue()

    def _px(self, v):
        return int(round(v * self.K))

    def _set_xy(self, item, x, y, x2=None, y2=None):
        K = self.K
        if x2 is None:
            self.cv.coords(item, x * K, y * K)
        else:
            self.cv.coords(item, x * K, y * K, x2 * K, y2 * K)

    # ------------------------------------------------------------------
    # 窗口与静态背景
    # ------------------------------------------------------------------
    def _setup_window(self):
        root = self.root
        root.title("DSH 息屏守护 v%s" % APP_VERSION)
        root.configure(bg=C_BG0)
        try:
            root.resizable(False, False)
        except Exception:
            pass
        wpx, hpx = self._px(self.W), self._px(self.H)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        x = max(0, (sw - wpx) // 2)
        y = max(0, (sh - hpx) // 2 - int(10 * self.K))
        root.geometry("%dx%d+%d+%d" % (wpx, hpx, x, y))
        root.after(150, lambda: _dark_titlebar(root))
        root.after(900, lambda: _dark_titlebar(root))
        if ICON_PATH.exists():
            try:
                root.iconbitmap(str(ICON_PATH))
            except Exception:
                pass

    def _glow_layer(self, size, cx, cy, rad, color_hex, alpha):
        Image = self.Image
        w, h = size
        small = 96
        m = Image.new("L", (small, small))
        pix = m.load()
        for yy in range(small):
            for xx in range(small):
                dx = (xx + 0.5) / small * 2 - 1
                dy = (yy + 0.5) / small * 2 - 1
                dist = math.sqrt(dx * dx + dy * dy)
                v = max(0.0, 1.0 - dist)
                pix[xx, yy] = int(255 * (v ** 2.2))
        m = m.resize((rad * 2, rad * 2), Image.LANCZOS)
        alpha_img = Image.new("L", (w, h), 0)
        alpha_img.paste(m, (int(cx - rad), int(cy - rad)))
        alpha_img = alpha_img.point(lambda a: int(a * alpha))
        layer = Image.new("RGBA", (w, h), _hex(color_hex) + (0,))
        layer.putalpha(alpha_img)
        return layer

    def _card_rects(self):
        return [
            (26, 90, 410, 338, 22),     # hero
            (450, 90, 345, 162, 18),    # tile 1
            (809, 90, 345, 162, 18),    # tile 2
            (450, 266, 345, 162, 18),   # tile 3
            (809, 266, 345, 162, 18),   # tile 4
            (26, 442, 744, 356, 22),    # settings
            (784, 442, 370, 168, 22),   # actions
            (784, 622, 370, 176, 22),   # log
        ]

    def _make_background(self):
        Image, ImageDraw = self.Image, self.ImageDraw
        W, H, SS = self.W, self.H, 2
        w2, h2 = W * SS, H * SS
        base = Image.new("RGB", (w2, h2))
        top, bot = _hex(C_BG0), _hex(C_BG1)
        gd = ImageDraw.Draw(base)
        for yy in range(h2):
            t = yy / max(1, h2 - 1)
            gd.line([(0, yy), (w2, yy)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
        base = base.convert("RGBA")
        for cx, cy, rad, color, alpha in (
            (40, -30, 560, "#1c3f9c", 0.42),
            (1160, 500, 470, "#3a1f7a", 0.30),
            (120, 880, 430, "#0e6f8a", 0.22),
            (980, 40, 360, "#155e75", 0.16),
        ):
            layer = self._glow_layer((w2, h2), cx * SS, cy * SS, rad * SS, color, alpha)
            base = Image.alpha_composite(base, layer)

        overlay = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        border = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        bd = ImageDraw.Draw(border)
        for (x, y, w, h, r) in self._card_rects():
            box = [x * SS, y * SS, (x + w) * SS - 1, (y + h) * SS - 1]
            od.rounded_rectangle(box, radius=r * SS, fill=_hex(CARD) + (252,))
            bd.rounded_rectangle(box, radius=r * SS, outline=_hex(LINE) + (255,), width=SS)
        base = Image.alpha_composite(base, overlay)
        base = Image.alpha_composite(base, border)
        return base.convert("RGB").resize((self._px(W), self._px(H)), Image.LANCZOS)

    def _bg_hex_at(self, x, y):
        try:
            px = min(self.bg_pil.size[0] - 1, max(0, int(x * self.K)))
            py = min(self.bg_pil.size[1] - 1, max(0, int(y * self.K)))
            return _rgbhex(self.bg_pil.getpixel((px, py)))
        except Exception:
            return "#0a1120"

    def _photo(self, rgb_img):
        return self.ImageTk.PhotoImage(rgb_img)

    # ------------------------------------------------------------------
    # PIL 绘图：开关 / 按钮 / 药丸 / 图标 / 仪表环
    # ------------------------------------------------------------------
    def _rounded_rgb(self, w, h, r, top, bottom, border=None, border_w=1, base=CARD, ss=3):
        Image, ImageDraw = self.Image, self.ImageDraw
        K = self.K
        pw, ph = max(1, self._px(w)), max(1, self._px(h))
        pr = max(1, self._px(r))
        W2, H2 = pw * ss, ph * ss
        img = Image.new("RGB", (W2, H2), _hex(base))
        grad = Image.new("RGB", (W2, H2))
        gd = ImageDraw.Draw(grad)
        c1, c2 = _hex(top), _hex(bottom)
        for yy in range(H2):
            t = yy / max(1, H2 - 1)
            gd.line([(0, yy), (W2, yy)], fill=tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3)))
        mask = Image.new("L", (W2, H2), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, W2 - 1, H2 - 1], radius=pr * ss, fill=255)
        img.paste(grad, (0, 0), mask)
        if border:
            bd = ImageDraw.Draw(img)
            bd.rounded_rectangle([0, 0, W2 - 1, H2 - 1], radius=pr * ss, outline=_hex(border),
                                 width=max(1, int(round(border_w * K * ss))))
        return img.resize((pw, ph), Image.LANCZOS)

    def _make_switch_photos(self, base=CARD, w=46, h=26):
        Image, ImageDraw = self.Image, self.ImageDraw
        K = self.K
        pw, ph = max(1, self._px(w)), max(1, self._px(h))
        ss = 4
        out = {}
        for state in (False, True):
            W2, H2 = pw * ss, ph * ss
            img = Image.new("RGB", (W2, H2), _hex(base))
            d = ImageDraw.Draw(img)
            rr = H2 // 2
            if state:
                grad = Image.new("RGB", (W2, H2))
                gd = ImageDraw.Draw(grad)
                c1, c2 = _hex("#3ecbff"), _hex("#6f8dff")
                for yy in range(H2):
                    t = yy / max(1, H2 - 1)
                    gd.line([(0, yy), (W2, yy)],
                            fill=tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3)))
                mask = Image.new("L", (W2, H2), 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, W2 - 1, H2 - 1], radius=rr, fill=255)
                img.paste(grad, (0, 0), mask)
                knob_x = w - 13
                knob_fill = "#ffffff"
            else:
                d.rounded_rectangle([0, 0, W2 - 1, H2 - 1], radius=rr, fill=_hex("#233651"),
                                    outline=_hex("#2e466a"), width=max(1, int(round(K * ss))))
                knob_x = 13
                knob_fill = "#9fb3d1"
            kcx, kcy, kr = knob_x * K * ss, (h / 2) * K * ss, 9.2 * K * ss
            d.ellipse([kcx - kr, kcy - kr + K * ss * 0.8, kcx + kr, kcy + kr + K * ss * 0.8],
                      fill=_hex("#0a1220"))
            d.ellipse([kcx - kr, kcy - kr, kcx + kr, kcy + kr], fill=_hex(knob_fill))
            out[state] = self.ImageTk.PhotoImage(img.resize((pw, ph), Image.LANCZOS))
        return out

    def _button_rgb(self, w, h, kind, hover, base=CARD, r=11, small=False):
        styles = {
            "primary": ("#42d7ff", "#5f8dff", "#63e2ff", "#7da5ff", None),
            "secondary": ("#1b2e4c", "#162742", "#233a5d", "#1e3152", "#2b4468"),
            "danger": ("#3b2030", "#2f1927", "#4a2839", "#3b2030", "#7a3a50"),
        }
        top, bot, htop, hbot, border = styles.get(kind, styles["secondary"])
        if small:
            r = 8
            border = "#2b4468" if kind == "secondary" else border
        return self._rounded_rgb(w, h, r, htop if hover else top, hbot if hover else bot,
                                 border=border, border_w=1, base=base, ss=3)

    def _make_pill_photo(self, text, color, base_hex, h=24, px=12, dot=False, bold=True, mono=False):
        Image, ImageDraw, ImageFont = self.Image, self.ImageDraw, self.ImageFont
        K = self.K
        ss = 3
        if mono:
            fpath = r"C:\Windows\Fonts\bahnschrift.ttf"
        else:
            fpath = r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc"
        try:
            font = ImageFont.truetype(fpath, max(8, int(round(px * K * ss))))
        except Exception:
            font = ImageFont.load_default()
        tw = int(font.getlength(text)) if hasattr(font, "getlength") else len(text) * px * K * ss
        pad = 10 * K * ss
        dot_w = (11 * K * ss) if dot else 0
        W2 = int(round(pad * 2 + dot_w + tw + 2 * K * ss))
        H2 = max(1, int(round(h * K * ss)))
        img = Image.new("RGB", (W2, H2), _hex(base_hex))
        d = ImageDraw.Draw(img)
        bg = _hex(_mix_hex(base_hex, color, 0.16))
        bd = _hex(_mix_hex(base_hex, color, 0.46))
        d.rounded_rectangle([0, 0, W2 - 1, H2 - 1], radius=H2 // 2, fill=bg, outline=bd,
                            width=max(1, int(round(K * ss))))
        if dot:
            r = 3.0 * K * ss
            cx, cy = pad + r + 1.5 * K * ss, H2 / 2
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_hex(color))
        tx = pad + dot_w
        d.text((tx, H2 / 2 - 0.3 * K * ss), text, font=font, fill=_hex(color), anchor="lm")
        w = max(1, int(round(W2 / float(ss))))
        hh = max(1, int(round(H2 / float(ss))))
        return img.resize((w, hh), Image.LANCZOS)

    def _icon_chip(self, kind, color, size=36):
        Image, ImageDraw = self.Image, self.ImageDraw
        K = self.K
        ss = 4
        S = int(round(size * K * ss))
        base_hex = CARD
        u = K * ss
        img = Image.new("RGB", (S, S), _hex(base_hex))
        d = ImageDraw.Draw(img)
        fill = _hex(_mix_hex(base_hex, color, 0.16))
        bd = _hex(_mix_hex(base_hex, color, 0.34))
        d.rounded_rectangle([0, 0, S - 1, S - 1], radius=12 * u, fill=fill, outline=bd,
                            width=max(1, int(round(u))))
        c = _hex(color)
        if kind == "tasks":
            for i, (wbar, yy) in enumerate(((16, 11), (11, 17.5), (14, 24))):
                d.rounded_rectangle([10 * u, int((yy - 1.4) * u), (10 + wbar) * u, int((yy + 1.4) * u)],
                                    radius=int(1.4 * u), fill=c)
            d.ellipse([25 * u, int(22.3 * u), 27.4 * u, int(24.7 * u)], fill=c)
        elif kind == "user":
            d.ellipse([14.2 * u, 8.6 * u, 21.8 * u, 16.2 * u], fill=c)
            d.rounded_rectangle([9 * u, 18.6 * u, 27 * u, 31 * u], radius=6 * u, fill=c)
            # 底部削平做肩部
            d.rectangle([9 * u, 27 * u, 27 * u, 31.5 * u], fill=fill)
        elif kind == "clock":
            d.ellipse([9 * u, 9 * u, 27 * u, 27 * u], outline=c, width=int(2.1 * u))
            d.line([18 * u, 18 * u, 18 * u, 12.4 * u], fill=c, width=int(2.0 * u))
            d.line([18 * u, 18 * u, 22.6 * u, 20.2 * u], fill=c, width=int(2.0 * u))
            d.ellipse([16.4 * u, 16.4 * u, 19.6 * u, 19.6 * u], fill=c)
        elif kind == "scan":
            d.arc([8 * u, 8 * u, 28 * u, 28 * u], start=205, end=335, fill=c, width=int(2.2 * u))
            d.arc([12.5 * u, 12.5 * u, 23.5 * u, 23.5 * u], start=205, end=335, fill=c, width=int(2.2 * u))
            d.ellipse([16 * u, 16 * u, 20 * u, 20 * u], fill=c)
            d.ellipse([12 * u, 21.2 * u, 14.2 * u, 23.4 * u], fill=c)
        pw = max(1, self._px(size))
        return img.resize((pw, pw), Image.LANCZOS)

    def _make_gauge(self, frac, c1, c2):
        Image, ImageDraw = self.Image, self.ImageDraw
        S1 = max(1, self._px(252))
        SS = 3
        S = S1 * SS
        img = Image.new("RGB", (S, S), _hex(CARD))
        d = ImageDraw.Draw(img)
        c = S // 2
        outer = int(round(S * 103.0 / 252.0))
        th = int(round(S * 13.0 / 252.0))
        box = [c - outer, c - outer, c + outer, c + outer]
        d.arc(box, 0, 359.99, fill=_hex(TRACK), width=th)
        f = max(0.0, min(1.0, float(frac)))
        if f > 0.001:
            steps = max(10, int(220 * f))
            for i in range(steps):
                a0 = -90.0 + 360.0 * f * (i / steps)
                a1 = -90.0 + 360.0 * f * ((i + 1) / steps)
                col = _mix_hex(c1, c2, (i + 0.5) / steps)
                d.arc(box, a0, a1 + 0.6, fill=_hex(col), width=th)
            rc = outer - th / 2.0
            for ang, col in ((-90.0, c1), (-90.0 + 360.0 * f, c2)):
                rad = math.radians(ang)
                px = c + rc * math.cos(rad)
                py = c + rc * math.sin(rad)
                rr = th / 2.0
                d.ellipse([px - rr, py - rr, px + rr, py + rr], fill=_hex(col))
        return img.resize((S1, S1), Image.LANCZOS)

    # ------------------------------------------------------------------
    # 构建界面
    # ------------------------------------------------------------------
    def _build_ui(self):
        tk = self.tk
        cv = tk.Canvas(self.root, width=self._px(self.W), height=self._px(self.H), bg=C_BG0,
                       highlightthickness=0, bd=0)
        cv.pack(fill="both", expand=True)
        self.cv = cv
        self.bg_pil = self._make_background()
        self._bg_photo = self.ImageTk.PhotoImage(self.bg_pil)
        cv.create_image(0, 0, anchor="nw", image=self._bg_photo)

        self._photos = {}
        self._sw = {}
        self._steps = {}
        self._segs = {}
        self._btns = {}
        self._entries = {}

        self._build_header()
        self._build_hero()
        self._build_tiles()
        self._build_settings()
        self._build_actions()
        self._build_log_panel()

        # 设计坐标 → 物理像素（按系统 DPI 缩放）
        if abs(self.K - 1.0) > 1e-3:
            cv.scale("all", 0, 0, self.K, self.K)

        # 关闭/离开悬停时复位光标
        cv.bind("<Leave>", lambda e: cv.configure(cursor=""))

    def _bind_hover(self, tag, enter=None, leave=None):
        cv = self.cv
        cv.tag_bind(tag, "<Enter>", lambda e: (cv.configure(cursor="hand2"),
                                               enter() if enter else None))
        cv.tag_bind(tag, "<Leave>", lambda e: (cv.configure(cursor=""),
                                               leave() if leave else None))

    def _text(self, x, y, text, font, fill, anchor="nw", tags=(), width=None):
        kw = dict(text=text, font=font, fill=fill, anchor=anchor, tags=tags)
        if width:
            kw["width"] = width
        return self.cv.create_text(x, y, **kw)

    def _fit_text(self, text, font, maxw):
        try:
            limit = maxw * self.K
            if font.measure(text) <= limit:
                return text
            t = text
            while t and font.measure(t + "…") > limit:
                t = t[:-1]
            return (t + "…") if t else "…"
        except Exception:
            return text

    # ---------- 顶栏 ----------
    def _build_header(self):
        cv = self.cv
        logo = self._draw_logo_photo(max(1, self._px(46)))
        self._photos["logo"] = logo
        cv.create_image(26, 20, anchor="nw", image=logo)
        self._text(84, 20, "DSH 息屏守护", self.f_title, TEXT)
        title_w = self.f_title.measure("DSH 息屏守护") / self.K
        # KEEP AWAKE 小标签
        bx = 84 + title_w + 14
        x0, y0, x1, y1 = bx, 24, bx + 92, 44
        base_hex = self._bg_hex_at(bx + 46, 34)
        cv.create_polygon(x0 + 10, y0, x1 - 10, y0, x1, y0, x1, y0 + 10, x1, y1 - 10, x1, y1,
                          x1 - 10, y1, x0 + 10, y1, x0, y1, x0, y1 - 10, x0, y0 + 10, x0, y0,
                          smooth=True, splinesteps=36, fill=_mix_hex(base_hex, ACCENT, 0.14),
                          outline=_mix_hex(base_hex, ACCENT, 0.42))
        self._text(bx + 46, 34, "KEEP AWAKE", self.tkfont.Font(family=self.numf, size=8), ACCENT, anchor="center")
        vx = bx + 92 + 10
        ver_photo = self.ImageTk.PhotoImage(self._make_pill_photo(
            "v" + APP_VERSION, INDIGO, self._bg_hex_at(vx + 22, 34), h=20, px=8, dot=False))
        self._photos["ver_pill"] = ver_photo
        cv.create_image(vx, 34, anchor="w", image=ver_photo, tags=("ver_link",))
        cv.tag_bind("ver_link", "<Button-1>", lambda e: self.open_docs())
        self._bind_hover("ver_link")
        self._text(86, 49, "任务在跑，屏幕不睡 · 全部结束，空闲到点自动锁屏休眠", self.f_sub, MUTED)

        # 右侧：状态药丸 + 标签 + 主开关
        self._i_pill = cv.create_image(1032, 46, anchor="e")
        self._text(1092, 46, "启用守护", self.f_label, TEXT, anchor="e")
        sw_photos = self._make_switch_photos(base=self._bg_hex_at(1127, 46), w=54, h=28)
        self._sw_photos_main = sw_photos
        self._i_main_sw = cv.create_image(1100, 32, anchor="nw",
                                          image=sw_photos[True if self.v_enabled.get() else False],
                                          tags=("main_switch",))
        cv.tag_bind("main_switch", "<Button-1>", lambda e: self._toggle_enabled(None))
        self._bind_hover("main_switch")

    def _draw_logo_photo(self, px):
        img = _draw_logo(px).convert("RGB")
        return self.ImageTk.PhotoImage(img)

    # ---------- 主卡片（仪表盘） ----------
    def _build_hero(self):
        cv = self.cv
        self._i_cap_dot = cv.create_oval(44, 109, 52, 117, fill=ACCENT, outline="")
        self._text(60, 113, "守护状态", self.f_caption, "#9db3d4", anchor="w")
        self._i_cap_next = self._text(416, 113, "", self.f_smallish, DIM, anchor="e")
        self._i_gauge = cv.create_image(105, 128, anchor="nw")
        self._i_gmain = self._text(231, 246, "准备中", self.f_gauge_word, TEXT, anchor="center")
        self._i_gsub = self._text(231, 283, "", self.f_gauge_sub, MUTED, anchor="center")
        self._i_headline = self._text(231, 396, "", self.f_headline, TEXT, anchor="center")
        self._i_detail = self._text(231, 414, "", self.f_detail, MUTED, anchor="center")

    # ---------- 四个指标卡 ----------
    def _build_tiles(self):
        cv = self.cv
        specs = [
            ("tasks", 450, 90, "活跃任务", "tasks", ACCENT),
            ("user", 809, 90, "用户状态", "user", GREEN),
            ("idle", 450, 266, "空闲计时", "clock", VIOLET),
            ("scan", 809, 266, "下次扫描", "scan", INDIGO),
        ]
        self._tiles = {}
        for key, x, y, label, icon, color in specs:
            photo = self.ImageTk.PhotoImage(self._icon_chip(icon, color))
            self._photos["chip_" + key] = photo
            cv.create_image(x + 18, y + 16, anchor="nw", image=photo)
            self._text(x + 64, y + 34, label, self.f_tile_label, MUTED, anchor="w")
            val = self._text(x + 20, y + 86, "—", self.f_tile_val, TEXT, anchor="w")
            unit = self._text(x + 20, y + 96, "", self.f_smallish, MUTED, anchor="w")
            sub = self._text(x + 20, y + 136, "", self.f_tile_sub, MUTED, anchor="w")
            self._tiles[key] = {"val": val, "unit": unit, "sub": sub, "x": x, "y": y}

    def _set_tile(self, key, value, sub, color=TEXT, word=False, unit=""):
        cv = self.cv
        t = self._tiles[key]
        if word:
            cv.itemconfigure(t["val"], text=value, font=self.f_tile_word, fill=color)
            wpx = self.f_tile_word.measure(value) / self.K
        else:
            cv.itemconfigure(t["val"], text=value, font=self.f_tile_val, fill=color)
            wpx = self.f_tile_val.measure(value) / self.K
        self._set_xy(t["val"], t["x"] + 20, t["y"] + 86)
        if unit:
            cv.itemconfigure(t["unit"], text=unit)
            self._set_xy(t["unit"], t["x"] + 20 + wpx + 8, t["y"] + 97)
        else:
            cv.itemconfigure(t["unit"], text="")
        cv.itemconfigure(t["sub"], text=self._fit_text(sub, self.f_tile_sub, 305))

    # ---------- 规则设置卡 ----------
    def _place_switch(self, key, var, x, y, label, handler=None):
        photos = self._make_switch_photos()
        self._photos["sw_" + key] = photos
        item = self.cv.create_image(x, y, anchor="nw", tags=("sw_" + key,),
                                    image=photos[bool(var.get())])
        self._sw[key] = {"var": var, "item": item, "photos": photos}

        def on_click(e):
            var.set(not bool(var.get()))
            self.cv.itemconfigure(item, image=photos[bool(var.get())])
            if handler:
                handler()
        self.cv.tag_bind("sw_" + key, "<Button-1>", on_click)
        self._bind_hover("sw_" + key)
        return item

    def _place_stepper(self, key, var, x, y, lo, hi, hover_zone=None):
        cv = self.cv
        bg = self.ImageTk.PhotoImage(self._rounded_rgb(100, 30, 10, SBG, SBG, border=LINE, base=CARD, ss=3))
        self._photos["step_bg_" + key] = bg
        cv.create_image(x, y, anchor="nw", image=bg)
        ztag_minus = "step_%s_minus" % key
        ztag_plus = "step_%s_plus" % key
        cv.create_rectangle(x + 1, y + 1, x + 33, y + 29, fill=SBG, outline="", tags=(ztag_minus,))
        cv.create_rectangle(x + 67, y + 1, x + 99, y + 29, fill=SBG, outline="", tags=(ztag_plus,))
        tminus = self._text(x + 17, y + 15, "−", self.tkfont.Font(family=self.numf, size=13), "#93a8c9",
                            anchor="center", tags=(ztag_minus,))
        tplus = self._text(x + 83, y + 15, "+", self.tkfont.Font(family=self.numf, size=13), "#93a8c9",
                          anchor="center", tags=(ztag_plus,))
        tval = self._text(x + 50, y + 15, str(var.get()), self.tkfont.Font(family=self.numf, size=11), TEXT, anchor="center")
        self._steps[key] = {"var": var, "item": tval, "lo": lo, "hi": hi}

        def step(delta):
            st = self._steps[key]
            cur = _to_int(st["var"].get(), 5, lo, hi)
            nv = max(lo, min(hi, cur + delta))
            if nv == cur:
                return
            st["var"].set(str(nv))
            cv.itemconfigure(st["item"], text=str(nv))
            self.on_change()

        cv.tag_bind(ztag_minus, "<Button-1>", lambda e: step(-1))
        cv.tag_bind(ztag_plus, "<Button-1>", lambda e: step(1))
        self._bind_hover(ztag_minus, lambda: cv.itemconfigure(tminus, fill=ACCENT),
                         lambda: cv.itemconfigure(tminus, fill="#93a8c9"))
        self._bind_hover(ztag_plus, lambda: cv.itemconfigure(tplus, fill=ACCENT),
                         lambda: cv.itemconfigure(tplus, fill="#93a8c9"))

    def _place_segment(self, var, x, y, options):
        cv = self.cv
        w, h = 174, 30
        base_img = self._rounded_rgb(w, h, 10, SBG, SBG, border=LINE, base=CARD, ss=3)
        self._photos["seg_base"] = self.ImageTk.PhotoImage(base_img)
        cv.create_image(x, y, anchor="nw", image=self._photos["seg_base"])
        active_img = self.ImageTk.PhotoImage(self._rounded_rgb(54, 24, 8, "#1c4e70", "#183f63",
                                                               border="#2f80b3", base=SBG, ss=3))
        self._photos["seg_active"] = active_img
        cur = str(var.get())
        idx = options.index(cur) if cur in options else 0
        zones = []
        texts = []
        for i, opt in enumerate(options):
            cx = x + 29 + i * 58
            tag = "seg_%d" % i
            zones.append(cv.create_rectangle(x + 2 + i * 58, y + 3, x + 56 + i * 58, y + 27,
                                             fill=SBG, outline="", tags=(tag,)))
            texts.append(self._text(cx, y + 15, opt, self.tkfont.Font(family=FONT, size=9), MUTED,
                                    anchor="center", tags=(tag,)))
            cv.tag_bind(tag, "<Button-1>", lambda e, i=i: self._set_segment(i))
            self._bind_hover(tag)
        active_item = cv.create_image(x + 2 + idx * 58, y + 3, anchor="nw", image=active_img)
        # 让文字显示在选中底色之上
        for titem in texts:
            cv.tag_raise(titem)
        self._segs["action"] = {"var": var, "options": list(options), "x": x, "y": y,
                                "active": active_item, "texts": texts,
                                "font_on": self.tkfont.Font(family=FONT, size=9, weight="bold"),
                                "font_off": self.tkfont.Font(family=FONT, size=9)}
        self._restyle_segment()

    def _restyle_segment(self):
        seg = self._segs["action"]
        cv = self.cv
        cur = str(seg["var"].get())
        idx = seg["options"].index(cur) if cur in seg["options"] else 0
        self._set_xy(seg["active"], seg["x"] + 2 + idx * 58, seg["y"] + 3)
        for i, titem in enumerate(seg["texts"]):
            if i == idx:
                cv.itemconfigure(titem, fill="#9ff0ff", font=seg["font_on"])
            else:
                cv.itemconfigure(titem, fill=MUTED, font=seg["font_off"])
            cv.tag_raise(titem)

    def _set_segment(self, idx):
        seg = self._segs["action"]
        opt = seg["options"][idx]
        if str(seg["var"].get()) == opt:
            return
        seg["var"].set(opt)
        self._restyle_segment()
        self.log("锁屏后的动作改为：%s" % opt)
        self.on_change()

    def _build_settings(self):
        cv = self.cv
        tk = self.tk
        sx, sy, sw, sh = 26, 442, 744, 356
        self._text(sx + 22, sy + 22, "守护规则", self.f_card_title, TEXT, anchor="w")
        self._text(sx + sw - 20, sy + 22, "更改即时生效并自动保存", self.f_small, DIM, anchor="e")

        lx, lright = sx + 22, 384
        rx, rright = 410, 750
        # 竖分隔线
        cv.create_line(397, 496, 397, 654, fill="#1c2c47", width=1)

        rows_cy = [512, 554, 596, 638]
        label_fill = "#d5e2f7"

        # 左列
        self._text(lx, rows_cy[0], "任务运行时保持屏幕常亮", self.f_label, label_fill, anchor="w")
        self._place_switch("keep", self.v_keep, lright - 46, rows_cy[0] - 13,
                           "保持亮屏", self._on_keep_toggle)
        self._text(lx, rows_cy[1], "任务结束后自动锁屏休眠", self.f_label, label_fill, anchor="w")
        self._place_switch("auto", self.v_auto, lright - 46, rows_cy[1] - 13,
                           "自动休眠", self._on_auto_toggle)
        self._text(lx, rows_cy[2], "空闲等待时长", self.f_label, label_fill, anchor="w")
        self._place_stepper("minutes", self.v_minutes, lright - 130, rows_cy[2] - 15, 1, 600)
        self._text(lright, rows_cy[2], "分钟", self.f_small, MUTED, anchor="e")
        self._text(lx, rows_cy[3], "锁屏后的动作", self.f_label, label_fill, anchor="w")
        self._place_segment(self.v_action, lright - 174, rows_cy[3] - 15, ACTIONS)

        # 右列
        self._text(rx, rows_cy[0], "会话扫描间隔", self.f_label, label_fill, anchor="w")
        self._place_stepper("scan", self.v_scan, rright - 130, rows_cy[0] - 15, 1, 30)
        self._text(rright, rows_cy[0], "分钟", self.f_small, MUTED, anchor="e")
        self._text(rx, rows_cy[1], "会话陈旧阈值", self.f_label, label_fill, anchor="w")
        self._place_stepper("stale", self.v_stale, rright - 130, rows_cy[1] - 15, 1, 240)
        self._text(rright, rows_cy[1], "分钟", self.f_small, MUTED, anchor="e")
        self._text(rx, rows_cy[2], "同时看护大肥鱼工作台", self.f_label, label_fill, anchor="w")
        self._place_switch("fish", self.v_fish, rright - 46, rows_cy[2] - 13,
                           "大肥鱼看护", self._on_fish_toggle)
        self._text(rx, rows_cy[3], "开机自动启动", self.f_label, label_fill, anchor="w")
        self._place_switch("autostart", self.v_autostart, rright - 46, rows_cy[3] - 13,
                           "开机自启动", self._on_autostart_toggle)

        # 提示行：键鼠停表始终开启
        note_y = 678
        self._text(lx, note_y, "键鼠操作自动重置计时，用户在用电脑时始终不触发休眠", self.f_small, DIM, anchor="w")
        p = self.ImageTk.PhotoImage(self._make_pill_photo("自动停表 始终开启", GREEN, CARD, h=22, px=10, dot=True))
        self._photos["pill_always"] = p
        cv.create_image(rright, note_y, anchor="e", image=p)

        # 横分隔线
        cv.create_line(sx + 22, 700, sx + sw - 20, 700, fill="#1c2c47", width=1)

        # 会话目录
        dir_rows = [(726, "大肥鱼会话目录", self.v_fish_dir, DEFAULT_FISH_SESSION_DIR, "fish"),
                    (768, "DSH 会话目录", self.v_dir, DEFAULT_SESSION_DIR, "dir")]
        for cy, label, var, default, key in dir_rows:
            self._text(sx + 22, cy, label, self.f_smallish, "#9db3d4", anchor="w")
            ent = tk.Entry(cv, textvariable=var, bg=SBG, fg=TEXT, insertbackground=TEXT, relief="flat",
                           bd=0, highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT,
                           font=self.f_entry, selectbackground="#1d4e6e", selectforeground="#ffffff")
            ent.bind("<FocusOut>", lambda e: self.on_change())
            ent.bind("<Return>", lambda e: self.on_change())
            # 注意：cv.scale("all") 会连同 window item 的 width/height 一起放大，这里必须传设计像素
            cv.create_window(160, cy, anchor="w", window=ent, width=480, height=28)
            self._entries[key] = ent
            self._place_button("browse_" + key, "浏览", 648, cy - 13, 48, 26, "secondary",
                               lambda v=var: self.browse_dir(v), small=True)
            self._place_button("default_" + key, "默认", 702, cy - 13, 48, 26, "secondary",
                               lambda v=var, d=default: self.reset_dir(v, d), small=True)

    # ---------- 快捷操作 ----------
    def _build_actions(self):
        cv = self.cv
        x, y, w, h = 784, 442, 370, 168
        self._text(x + 22, y + 22, "快捷操作", self.f_card_title, TEXT, anchor="w")
        self._place_button("scan", "立即扫描", x + 22, y + 44, 104, 38, "primary", self.force_scan)
        self._place_button("reset", "重置计时", x + 134, y + 44, 104, 38, "secondary", self.reset_idle)
        self._place_button("sleep", "立即锁屏休眠", x + 246, y + 44, 104, 38, "danger", self.manual_sleep)
        self._place_button("pause", "暂停 %d 分钟" % PAUSE_MINUTES, x + 22, y + 94, 104, 28, "secondary",
                           self._pause_toggle, small=True)
        self._place_button("docs", "使用说明 ↗", x + 134, y + 94, 104, 28, "secondary",
                           self.open_docs, small=True)
        self._text(x + 22, y + 140, "关闭窗口 = 收起到系统托盘，守护仍在后台继续运行",
                   self.f_small, DIM, anchor="w")

    # ---------- 日志卡 ----------
    def _build_log_panel(self):
        cv = self.cv
        x, y, w, h = 784, 622, 370, 176
        self._text(x + 22, y + 24, "运行日志", self.f_card_title, TEXT, anchor="w")
        link = self._text(x + w - 20, y + 24, "打开日志 ↗", self.f_smallish, ACCENT, anchor="e", tags=("open_log",))
        cv.tag_bind("open_log", "<Button-1>", lambda e: self.open_log())
        self._bind_hover("open_log")
        self._log_time_items = []
        self._log_msg_items = []
        for i in range(7):
            yy = y + 52 + i * 18
            ti = self._text(x + 22, yy, "", self.f_log_time, "#6b81a3", anchor="w")
            mi = self._text(x + 82, yy, "", self.f_log, "#a9bfdc", anchor="w")
            self._log_time_items.append(ti)
            self._log_msg_items.append(mi)
        self._render_log()

    def _place_button(self, key, text, x, y, w, h, kind, command, small=False):
        cv = self.cv
        normal = self.ImageTk.PhotoImage(self._button_rgb(w, h, kind, False, small=small))
        hover = self.ImageTk.PhotoImage(self._button_rgb(w, h, kind, True, small=small))
        self._photos["btn_" + key + "_n"] = normal
        self._photos["btn_" + key + "_h"] = hover
        tag = "btn_" + key
        tfill = {"primary": "#04131f", "secondary": "#d9e8ff" if not small else "#c9dcff",
                 "danger": "#ffb1c1"}[kind]
        item = cv.create_image(x, y, anchor="nw", image=normal, tags=(tag,))
        titem = self._text(x + w / 2.0, y + h / 2.0, text,
                           self.f_btn_small if small else self.f_btn, tfill, anchor="center", tags=(tag,))
        cv.tag_bind(tag, "<Button-1>", lambda e: command())
        self._bind_hover(tag,
                         lambda: cv.itemconfigure(item, image=hover),
                         lambda: cv.itemconfigure(item, image=normal))
        self._btns[key] = {"item": item, "text": titem, "normal": normal, "hover": hover}

    # ------------------------------------------------------------------
    # 动态文字 / 药丸 / 日志
    # ------------------------------------------------------------------
    def _set_pill(self, text, color):
        key = (text, color)
        if self._pill_key == key:
            return
        self._pill_key = key
        ck = "pill_" + text + "_" + color
        photo = self._log_cache.get(ck)
        if photo is None:
            # 以药丸所在位置附近采样背景色，保证圆角融合
            sample = self._bg_hex_at(990, 46)
            img = self._make_pill_photo(text, color, sample, h=28, px=12, dot=True)
            photo = self.ImageTk.PhotoImage(img)
            self._log_cache[ck] = photo
        self.cv.itemconfigure(self._i_pill, image=photo)

    def _append_recent(self, level, ts, msg):
        self._log_lines.append((ts, level, msg))
        if len(self._log_lines) > 60:
            del self._log_lines[:-40]
        self._render_log()

    def _render_log(self):
        if not hasattr(self, "_log_time_items"):
            return
        cv = self.cv
        colors = {"info": "#a9bfdc", "warn": AMBER, "err": "#ff8296"}
        lines = self._log_lines[-7:]
        for i in range(7):
            ti, mi = self._log_time_items[i], self._log_msg_items[i]
            if i < len(lines):
                ts, level, msg = lines[i]
                cv.itemconfigure(ti, text=ts)
                cv.itemconfigure(mi, text=self._fit_text(msg, self.f_log, 272),
                                 fill=colors.get(level, colors["info"]))
            else:
                cv.itemconfigure(ti, text="")
                cv.itemconfigure(mi, text="")

    def log(self, text):
        now = time.time()
        ts = time.strftime("%H:%M:%S", time.localtime(now))
        level = "info"
        if text.startswith("[警告]"):
            level = "warn"
        elif text.startswith("[错误]") or "失败" in text or "异常" in text:
            level = "err"
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d ", time.localtime(now)) + ts + " " + text + "\n")
        except OSError:
            pass
        self._append_recent(level, ts, text)

    def _log_warn(self, text):
        now = time.time()
        if text == self._last_warn_text and now - self._last_warn_at < 600:
            return
        self._last_warn_text = text
        self._last_warn_at = now
        self.log("[警告] " + text)

    def _set_tooltip(self, text):
        text = text[:118]
        if text == self._last_tip:
            return
        now = time.time()
        if now - self._last_tip_at < 2.0 and self._last_tip_at > 0:
            return
        self._last_tip = text
        self._last_tip_at = now
        if self.tray and self.tray_active:
            self.tray.set_tooltip(text)

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def _read_scan_seconds(self) -> int:
        return _to_int(self.v_scan.get(), 5, 1, 30) * 60

    def _save_config(self):
        data = {
            "enabled": bool(self.v_enabled.get()),
            "keep_busy": bool(self.v_keep.get()),
            "auto_sleep": bool(self.v_auto.get()),
            "minutes": _to_int(self.v_minutes.get(), 10, 1, 600),
            "scan_minutes": _to_int(self.v_scan.get(), 5, 1, 30),
            "stale_minutes": _to_int(self.v_stale.get(), 15, 1, 240),
            "action": str(self.v_action.get()) if str(self.v_action.get()) in ACTIONS else "睡眠",
            "reset_on_input": True,
            "dir": str(self.v_dir.get()),
            "fish_enabled": bool(self.v_fish.get()),
            "fish_dir": str(self.v_fish_dir.get()),
            "autostart": bool(self.v_autostart.get()),
        }
        try:
            CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    def on_change(self, event=None):
        self.scan_every = self._read_scan_seconds()
        self._save_config()
        self.next_scan_at = 0
        self._kick()

    def _on_keep_toggle(self):
        self.log("任务运行时保持亮屏：%s" % ("开启" if self.v_keep.get() else "关闭"))
        self.on_change()

    def _on_auto_toggle(self):
        self.log("任务结束后自动锁屏休眠：%s" % ("开启" if self.v_auto.get() else "关闭"))
        self.on_change()

    def _on_fish_toggle(self):
        self.log("大肥鱼看护：%s" % ("开启" if self.v_fish.get() else "关闭"))
        self.on_change()

    def _on_autostart_toggle(self):
        enable = bool(self.v_autostart.get())
        if set_autostart(enable):
            self.log("开机自动启动：%s" % ("已开启" if enable else "已关闭"))
        else:
            self.v_autostart.set(not enable)
            sw = self._sw.get("autostart")
            if sw:
                self.cv.itemconfigure(sw["item"], image=sw["photos"][bool(self.v_autostart.get())])
            self.log("[警告] 开机自启动设置失败（无法写入当前用户启动项）")
        self.on_change()

    def _toggle_enabled(self, enable=None):
        if enable is None:
            enable = not bool(self.v_enabled.get())
        enable = bool(enable)
        if enable == bool(self.v_enabled.get()) and enable == self.enabled_now:
            return
        if not enable:
            self._pause_until = 0.0
        self.v_enabled.set(enable)
        self.enabled_now = enable
        self.cv.itemconfigure(self._i_main_sw, image=self._sw_photos_main[enable])
        self.log("守护已启用" if enable else "守护已暂停")
        self._save_config()
        self.next_scan_at = 0
        self._kick()

    def _pause_toggle(self, minutes=PAUSE_MINUTES):
        now = time.time()
        if self._pause_until and now < self._pause_until:
            self._pause_until = 0.0
            self.log("临时暂停已取消，守护恢复运行")
        else:
            if not bool(self.v_enabled.get()):
                self.log("守护总开关已关闭，无需临时暂停")
                return
            self._pause_until = now + minutes * 60
            self.log("临时暂停守护 %d 分钟（至 %s 自动恢复）"
                     % (minutes, time.strftime("%H:%M", time.localtime(self._pause_until))))
        self._kick()

    def _refresh_pause_button(self, now=None):
        btn = self._btns.get("pause")
        if not btn:
            return
        now = time.time() if now is None else now
        paused = bool(self._pause_until and now < self._pause_until)
        if self._pause_btn_state == paused:
            return
        self._pause_btn_state = paused
        self.cv.itemconfigure(btn["text"], text="恢复守护" if paused else "暂停 %d 分钟" % PAUSE_MINUTES)

    def open_docs(self):
        try:
            import webbrowser
            webbrowser.open(REPO_URL + "#readme")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 电源状态
    # ------------------------------------------------------------------
    def _apply_flags(self, flags):
        if self._applied_flags == flags:
            return True
        prev = kernel32.SetThreadExecutionState(ctypes.c_uint(flags))
        if prev == 0:
            self.log("[警告] SetThreadExecutionState(0x%X) 调用失败 err=%s" % (flags, ctypes.get_last_error()))
            return False
        self._applied_flags = flags
        return True

    # ------------------------------------------------------------------
    # 扫描（磁盘，每 scan_minutes 分钟一次）
    # ------------------------------------------------------------------
    def _scan(self, now):
        stale_s = _to_int(self.v_stale.get(), 15, 1, 240) * 60
        sources = [("DSH", Path(os.path.expandvars(self.v_dir.get().strip() or DEFAULT_SESSION_DIR)))]
        if self.v_fish.get():
            sources.append(("大肥鱼", Path(os.path.expandvars(self.v_fish_dir.get().strip() or DEFAULT_FISH_SESSION_DIR))))
        active, errors, missing = [], [], []
        stats = {}
        missing_main = False
        for label, folder in sources:
            stats[label] = {"active": 0, "scanned": 0}
            try:
                is_dir = folder.is_dir()
            except OSError:
                is_dir = False
            if not is_dir:
                missing.append("%s 目录不存在：%s" % (label, folder))
                if label == "DSH":
                    missing_main = True
                continue
            try:
                info = inspect_sessions(folder, stale_s)
            except Exception as e:
                errors.append("%s 扫描异常：%s" % (label, e))
                continue
            stats[label]["active"] = len(info.get("active", []))
            stats[label]["scanned"] = info.get("scanned", 0)
            for a in info.get("active", []):
                a = dict(a)
                a["source"] = label
                active.append(a)
            if info.get("errors"):
                errors.append("%s 读取缓存出错：%s" % (label, "; ".join(info["errors"][:2])))

        was_busy = self.busy
        self.busy = bool(active)
        self.active = active
        self.src_stats = stats
        self.scan_errors = errors
        self.missing = missing
        self.missing_main_dir = missing_main
        self.last_scan_at = now

        if self.busy and not was_busy:
            self.idle_since = None
            self._locked_at = None
            self.log("检测到任务运行中：%s" % self._counts_text())
        elif (not self.busy) and was_busy:
            self.idle_since = now
            self._locked_at = None
            self.log("任务已结束，%d 分钟后锁屏·%s"
                     % (_to_int(self.v_minutes.get(), 10, 1, 600), self.v_action.get()))
        elif not self._first_scan_done:
            if self.busy:
                self.log("扫描到任务运行中：%s" % self._counts_text())
            elif not missing_main:
                self.log("暂无任务运行（%s）" % self._counts_text(include_scanned=True))
        self._first_scan_done = True
        if errors:
            for e in errors[:2]:
                self._log_warn(e)
        if missing:
            for m in missing[:2]:
                self._log_warn(m)

    def _counts_text(self, include_scanned=False):
        parts = []
        fish_on = bool(self.v_fish.get())
        for label in ("DSH", "大肥鱼"):
            if label == "大肥鱼" and not fish_on:
                continue
            st = self.src_stats.get(label, {})
            if include_scanned:
                parts.append("%s 活跃 %d/%d" % (label, st.get("active", 0), st.get("scanned", 0)))
            else:
                parts.append("%s %d" % (label, st.get("active", 0)))
        return " · ".join(parts)

    # ------------------------------------------------------------------
    # 主循环：每秒一次廉价检查
    # ------------------------------------------------------------------
    def _kick(self):
        if self._job is not None:
            try:
                self.root.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        self._tick()

    def force_scan(self):
        self.next_scan_at = 0
        self._kick()

    def _tick(self):
        self._job = None
        if self._quitting:
            return
        now = time.time()
        try:
            prev = self._prev_tick_wall
            if prev is not None and now - prev > 15:
                # 系统刚从睡眠/休眠回来，或线程被挂起：重置计时并尽快重新扫描
                self.idle_since = None
                self._locked_at = None
                self._last_sleep_action = 0.0
                self.next_scan_at = 0
                if self._sleep_issued:
                    self.log("已从睡眠/休眠中唤醒，空闲倒计时重来")
                self._sleep_issued = False
            if self._pause_until and now >= self._pause_until:
                self._pause_until = 0.0
                self.log("临时暂停结束，守护自动恢复")
                if self.tray and self.tray_active:
                    try:
                        self.tray.balloon("DSH 息屏守护", "临时暂停已结束，守护已恢复运行。")
                    except Exception:
                        pass
            self._prev_tick_wall = now
            if self.next_scan_at is None or now >= self.next_scan_at:
                self._scan(now)
                self.next_scan_at = now + self.scan_every
            self._evaluate(now)
        except Exception as e:
            msg = "%s: %s" % (type(e).__name__, e)
            if msg != self._last_err_text or time.time() - self._last_err_at > 120:
                self._last_err_text = msg
                self._last_err_at = time.time()
                self.log("[错误] 运行异常：%s" % msg)
        finally:
            if not self._quitting:
                self._job = self.root.after(1000, self._tick)

    def _evaluate(self, now):
        enabled = bool(self.v_enabled.get())
        paused = bool(self._pause_until and now < self._pause_until)
        auto_sleep = bool(self.v_auto.get())
        keep_busy = bool(self.v_keep.get())
        action = str(self.v_action.get())
        limit = _to_int(self.v_minutes.get(), 10, 1, 600) * 60
        cur_in = seconds_since_last_input()
        last_input_wall = (now - cur_in) if cur_in is not None else None

        # ---- 键盘/鼠标新操作 -> 重置空闲倒计时（用户在用电脑时永远不倒计时到点） ----
        if self._locked_at is not None and last_input_wall is not None and last_input_wall > self._locked_at + 0.3:
            self._locked_at = None
            self.idle_since = time.time()
            self._last_reset_log = now
        if enabled and not paused and self.idle_since is not None and not self.busy and auto_sleep and last_input_wall is not None:
            if last_input_wall > self.idle_since + 0.5:
                before = now - self.idle_since
                self.idle_since = now
                if before >= RESET_LOG_MIN_IDLE and now - self._last_reset_log >= 60:
                    self._last_reset_log = now
                    self.log("检测到键鼠操作，空闲倒计时重置")

        # ---- 状态计算 ----
        st = {"pill_text": "守护运行中", "pill_color": ACCENT, "dot": ACCENT,
              "frac": 0.0, "c1": "#3a4c68", "c2": "#3a4c68",
              "main": "", "main_num": False, "main_color": TEXT, "sub": "",
              "headline": "", "detail": "", "tip": "DSH 息屏守护",
              "idle_val": "—", "idle_sub": "", "idle_color": VIOLET}

        if self._locked_at is not None:
            # 仅锁屏动作：已经锁屏，等用户回来
            self._apply_flags(ES_CONTINUOUS)
            st.update(pill_text="已锁屏", pill_color=INDIGO, dot=INDIGO,
                      frac=1.0, c1="#7d8cff", c2="#5a6fe0",
                      main="已锁屏", main_num=False, sub="等待你回来",
                      headline="屏幕已锁定",
                      detail="检测到键鼠操作后重新开始空闲倒计时",
                      idle_val="已锁屏", idle_sub="等待键鼠操作", idle_color=INDIGO,
                      tip="DSH 息屏守护 · 已锁屏")
        elif not enabled or paused:
            self._apply_flags(ES_CONTINUOUS)
            self.idle_since = None
            if paused and enabled:
                until = time.strftime("%H:%M", time.localtime(self._pause_until))
                remain = max(0, int(self._pause_until - now))
                st.update(pill_text="暂停中", pill_color="#8fa3c4", dot="#8fa3c4",
                          main="暂停中", sub="%s 后恢复 · 至 %s" % (_fmt_clock(remain), until),
                          headline="临时暂停守护",
                          detail="暂停期间不干预屏幕与休眠，到点或点「恢复守护」后继续",
                          idle_val="—", idle_sub="至 %s 自动恢复" % until, idle_color=DIM,
                          tip="DSH 息屏守护 · 暂停中（%s 后恢复）" % _fmt_clock(remain))
            else:
                st.update(pill_text="已暂停", pill_color="#8fa3c4", dot="#8fa3c4",
                          main="已暂停", sub="守护已关闭",
                          headline="已暂停守护",
                          detail="不干预屏幕与休眠，交给系统电源计划",
                          idle_val="—", idle_sub="守护已暂停", idle_color=DIM,
                          tip="DSH 息屏守护 · 已暂停")
        elif self.busy:
            self.idle_since = None
            if keep_busy:
                self._apply_flags(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
                st.update(pill_text="保持亮屏中", pill_color=GREEN, dot=GREEN,
                          frac=1.0, c1="#42dcff", c2="#7c8cff",
                          main="保持亮屏", main_num=False, sub="任务运行中",
                          headline="任务运行中 · 保持亮屏",
                          detail=self._active_detail(),
                          idle_val="—", idle_sub="任务结束后开始计时", idle_color=DIM,
                          tip="DSH 息屏守护 · 保持亮屏中（%d 个活跃）" % len(self.active))
            else:
                self._apply_flags(ES_CONTINUOUS)
                st.update(pill_text="任务运行中", pill_color=AMBER, dot=AMBER,
                          frac=1.0, c1="#3a4c68", c2="#4a5f80",
                          main="运行中", main_num=False, sub="保持亮屏已关闭",
                          headline="任务运行中",
                          detail="保持亮屏已关闭，不干预系统电源计划",
                          idle_val="—", idle_sub="保持亮屏已关闭", idle_color=DIM,
                          tip="DSH 息屏守护 · 任务运行中")
        elif self.missing_main_dir:
            self._apply_flags(ES_CONTINUOUS)
            self.idle_since = None
            st.update(pill_text="目录异常", pill_color=RED, dot=RED,
                      frac=1.0, c1="#ff6f87", c2="#d94a63",
                      main="目录异常", main_num=False, sub="找不到 DSH 会话缓存",
                      headline="找不到会话目录",
                      detail=self._fit_text(str(self.v_dir.get()), self.f_detail, 370),
                      idle_val="—", idle_sub="会话目录不可用", idle_color=RED,
                      tip="DSH 息屏守护 · 会话目录不可用")
        elif not auto_sleep:
            self._apply_flags(ES_CONTINUOUS)
            self.idle_since = None
            st.update(pill_text="待命中", pill_color=ACCENT, dot=ACCENT,
                      main="待命中", main_num=False, sub="自动休眠已关闭",
                      headline="暂无任务运行",
                      detail="自动锁屏休眠已关闭，不做电源操作",
                      idle_val="—", idle_sub="自动休眠已关闭", idle_color=DIM,
                      tip="DSH 息屏守护 · 待命中（自动休眠已关）")
        else:
            # 无任务：倒计时期间保持亮屏，到点自己锁屏+休眠，避免系统提前息屏
            self._apply_flags(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
            if self.idle_since is None:
                self.idle_since = now
            elapsed = max(0.0, now - self.idle_since)
            if elapsed >= limit and (now - self._last_sleep_action) > 30:
                self._last_sleep_action = now
                self._do_sleep()
                # 发完请求后把计时基点挪到当前；真正睡着后由唤醒检测重新归零
                self.idle_since = time.time()
                if action == "仅锁屏":
                    self._locked_at = time.time()
                else:
                    self._sleep_issued = True
                elapsed = 0.0
            if self._locked_at is not None:
                # 刚执行“仅锁屏”，下个 tick 会走锁定分支
                st.update(pill_text="已锁屏", pill_color=INDIGO, dot=INDIGO,
                          frac=1.0, c1="#7d8cff", c2="#5a6fe0",
                          main="已锁屏", main_num=False, sub="等待你回来",
                          headline="屏幕已锁定",
                          detail="检测到键鼠操作后重新开始空闲倒计时",
                          idle_val="已锁屏", idle_sub="等待键鼠操作", idle_color=INDIGO,
                          tip="DSH 息屏守护 · 已锁屏")
            else:
                frac = max(0.0, min(1.0, elapsed / float(limit)))
                remain = max(0, int(math.ceil(limit - elapsed)))
                c2 = _mix_hex(AMBER, RED, 0.35 + 0.65 * frac)
                main_col = RED if remain <= 60 else "#ffe0a8"
                st.update(pill_text="空闲倒计时中", pill_color=AMBER, dot=AMBER,
                          frac=frac, c1="#ffcf7a", c2=c2,
                          main=_fmt_clock(remain), main_num=True, main_color=main_col,
                          sub="后锁屏 · %s" % action,
                          headline="空闲倒计时中",
                          detail="已空闲 %s / 上限 %s · 键鼠操作自动重置"
                                 % (_fmt_clock(elapsed), _fmt_clock(limit)),
                          idle_val=_fmt_clock(elapsed),
                          idle_sub="上限 %s · 键鼠操作重置" % _fmt_clock(limit),
                          idle_color=AMBER if frac > 0.8 else VIOLET,
                          tip="DSH 息屏守护 · %s 后锁屏·%s" % (_fmt_clock(remain), action))

        # ---- 渲染：主卡片 ----
        cv = self.cv
        gkey = (round(st["frac"], 4), st["c1"], st["c2"])
        if gkey != self._gauge_key:
            self._gauge_key = gkey
            gimg = self._make_gauge(st["frac"], st["c1"], st["c2"])
            gphoto = self.ImageTk.PhotoImage(gimg)
            self._photos["gauge"] = gphoto
            cv.itemconfigure(self._i_gauge, image=gphoto)
        if st["main_num"]:
            cv.itemconfigure(self._i_gmain, text=st["main"], font=self.f_gauge_num, fill=st["main_color"])
            self._set_xy(self._i_gmain, 231, 244)
            cv.itemconfigure(self._i_gsub, text=st["sub"], fill=MUTED)
            self._set_xy(self._i_gsub, 231, 286)
        else:
            cv.itemconfigure(self._i_gmain, text=st["main"], font=self.f_gauge_word, fill=st["main_color"])
            self._set_xy(self._i_gmain, 231, 247)
            cv.itemconfigure(self._i_gsub, text=st["sub"], fill=MUTED)
            self._set_xy(self._i_gsub, 231, 282)
        cv.itemconfigure(self._i_headline, text=st["headline"])
        cv.itemconfigure(self._i_detail, text=self._fit_text(st["detail"], self.f_detail, 380))
        cv.itemconfigure(self._i_cap_dot, fill=st["dot"])
        remain_scan = 0 if self.next_scan_at is None else max(0, int(math.ceil(self.next_scan_at - now)))
        cv.itemconfigure(self._i_cap_next, text="下次扫描 %s" % _fmt_clock(remain_scan))
        self._set_pill(st["pill_text"], st["pill_color"])

        # ---- 渲染：四个指标卡 ----
        n_active = len(self.active)
        self._set_tile("tasks", str(n_active),
                       self._counts_text(include_scanned=True),
                       color=ACCENT if n_active else TEXT, unit="个活跃" if n_active else "个")
        if cur_in is None:
            self._set_tile("user", "未知", "无法读取键鼠输入状态", color=MUTED, word=True)
        elif cur_in <= USER_ACTIVE_SECONDS:
            self._set_tile("user", "使用中", "最近输入 %d 秒前" % int(cur_in), color=GREEN, word=True)
        elif cur_in <= 120:
            self._set_tile("user", "刚停下", "最近输入 %d 秒前" % int(cur_in), color=AMBER, word=True)
        else:
            sub = ("已 %d 分 %d 秒无操作" % (int(cur_in) // 60, int(cur_in) % 60)
                   if cur_in < 3600 else "已 %d 小时 %d 分无操作" % (int(cur_in) // 3600, (int(cur_in) % 3600) // 60))
            self._set_tile("user", "空闲", sub, color="#dbe7fb", word=True)
        self._set_tile("idle", st["idle_val"], st["idle_sub"], color=st["idle_color"],
                       word=not st["idle_val"].replace(":", "").isdigit())
        scan_min = _to_int(self.v_scan.get(), 5, 1, 30)
        last_txt = time.strftime("%H:%M:%S", time.localtime(self.last_scan_at)) if self.last_scan_at else "--:--:--"
        self._set_tile("scan", _fmt_clock(remain_scan), "每 %d 分钟校验 · 上次 %s" % (scan_min, last_txt),
                       color=INDIGO)
        self._set_tooltip(st["tip"])
        self._refresh_pause_button(now)

    def _active_detail(self):
        if not self.active:
            return ""
        names = ["%s·%s" % (a.get("source", "?"), _short_session(a.get("session", ""))) for a in self.active[:3]]
        txt = "活跃：" + " / ".join(names)
        if len(self.active) > 3:
            txt += " 等 %d 个" % len(self.active)
        return txt

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------
    def _do_sleep(self):
        action = str(self.v_action.get())
        hiber = action == "休眠"
        if action == "仅锁屏":
            self.log("空闲到点：锁屏")
            self._apply_flags(ES_CONTINUOUS)
            kernel32.SetThreadExecutionState(ctypes.c_uint(ES_CONTINUOUS))
            try:
                user32.LockWorkStation()
            except Exception:
                pass
            return
        self.log("空闲到点：锁屏并进入%s" % ("休眠" if hiber else "睡眠"))
        self._apply_flags(ES_CONTINUOUS)
        kernel32.SetThreadExecutionState(ctypes.c_uint(ES_CONTINUOUS))
        try:
            user32.LockWorkStation()
        except Exception:
            pass
        time.sleep(0.6)
        enable_shutdown_privilege()
        ok = False
        try:
            ok = bool(powrprof.SetSuspendState(ctypes.c_bool(hiber), ctypes.c_bool(True), ctypes.c_bool(False)))
        except Exception:
            ok = False
        if ok:
            self.log("已请求%s" % ("休眠" if hiber else "睡眠"))
            return
        self.log("SetSuspendState 失败，改用 rundll32 备用调用")
        arg = "1,1,0" if hiber else "0,1,0"
        try:
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", arg])
        except Exception as e:
            self.log("[错误] 备用调用也失败：%s" % e)

    def reset_idle(self):
        self.idle_since = None if self.busy else time.time()
        self._locked_at = None
        self.log("手动重置空闲倒计时")
        self._kick()

    def manual_sleep(self):
        from tkinter import messagebox
        action = str(self.v_action.get())
        if not messagebox.askokcancel("DSH 息屏守护", "现在立刻锁屏并按当前动作执行：%s？" % action, parent=self.root):
            return
        now = time.time()
        self._last_sleep_action = now
        self._do_sleep()
        if action == "仅锁屏":
            self._locked_at = time.time()
            self.idle_since = now
        else:
            self._sleep_issued = True
            self.idle_since = now
        self._kick()

    def browse_dir(self, var=None):
        from tkinter import filedialog
        var = var or self.v_dir
        d = filedialog.askdirectory(initialdir=var.get() or DEFAULT_SESSION_DIR, parent=self.root)
        if d:
            var.set(d)
            self.on_change()

    def reset_dir(self, var=None, default=None):
        var = var or self.v_dir
        var.set(default or DEFAULT_SESSION_DIR)
        self.on_change()

    def open_log(self):
        if not LOG_PATH.exists():
            self.log("日志文件创建")
        try:
            os.startfile(str(LOG_PATH))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 托盘 / 窗口生命周期
    # ------------------------------------------------------------------
    def _drain_queue(self):
        self._drain_job = None
        if self._quitting:
            return
        try:
            while True:
                cmd = self.ui_queue.get_nowait()
                if cmd == "show":
                    self._show_window()
                elif cmd == "scan":
                    self.force_scan()
                elif cmd == "toggle":
                    self._toggle_enabled(None)
                elif cmd == "pause":
                    self._pause_toggle()
                elif cmd == "quit":
                    self._quit()
                    return
        except queue.Empty:
            pass
        if not self._quitting:
            self._drain_job = self.root.after(120, self._drain_queue)

    def _show_window(self):
        if self._quitting:
            return
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            try:
                self.root.attributes("-topmost", True)
                self.root.after(250, self._untopmost)
            except Exception:
                pass
            self.root.focus_force()
            self._hidden = False
        except Exception:
            pass

    def _untopmost(self):
        try:
            if not self._quitting:
                self.root.attributes("-topmost", False)
        except Exception:
            pass

    def _on_unmap(self, event=None):
        # 占位：仅记录状态，真正隐藏只通过关闭按钮触发
        pass

    def _hide_to_tray(self):
        self._save_config()
        try:
            self.root.withdraw()
        except Exception:
            pass
        self._hidden = True
        self.log("窗口已收起到托盘，守护仍在后台运行")
        if self.tray and self.tray_active:
            try:
                self.tray.balloon("DSH 息屏守护", "窗口已收起到托盘后台，守护继续运行中。双击托盘图标可重新打开。")
            except Exception:
                pass

    def _quit(self):
        if self._quitting:
            return
        self._quitting = True
        try:
            self._save_config()
        except Exception:
            pass
        try:
            kernel32.SetThreadExecutionState(ctypes.c_uint(ES_CONTINUOUS))
        except Exception:
            pass
        self._applied_flags = None
        self.log("退出守护")
        for job in (self._job, self._drain_job):
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        self._job = None
        self._drain_job = None
        try:
            if self.tray is not None:
                self.tray.stop()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def on_close(self):
        if self.tray and self.tray_active:
            self._hide_to_tray()
        else:
            self._quit()


def _dark_titlebar(root):
    """Windows 10/11 深色标题栏（失败时静默忽略）。"""
    try:
        user32 = ctypes.windll.user32
        root.update_idletasks()
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        dwm = ctypes.windll.dwmapi
        on = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                              ctypes.c_void_p, ctypes.c_uint]
        for attr in (20, 19):
            if dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), attr, ctypes.byref(on), ctypes.sizeof(on)) == 0:
                break
    except Exception:
        pass


def _enable_dpi_awareness():
    """在创建 Tk 之前声明 DPI 感知，避免系统拉伸窗口导致界面发糊。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


# ---------- 单实例 ----------
_GUARD_HANDLE = None


def _single_instance_guard():
    ctypes.set_last_error(0)
    name = os.environ.get("DSH_KEEP_AWAKE_MUTEX", "Local\\DshKeepAwakeGui")
    h = kernel32.CreateMutexW(None, False, name)
    if ctypes.get_last_error() == 183:
        return None
    return h


def _wake_existing_window() -> bool:
    """已有实例在托盘里：发消息把它叫出来。"""
    try:
        hwnd = user32.FindWindowW(TrayIcon.CLASS_NAME, None)
        if hwnd:
            user32.PostMessageW(hwnd, TrayIcon.WM_SHOW, 0, 0)
            return True
    except Exception:
        pass
    return False


def main():
    global _GUARD_HANDLE
    if "--version" in sys.argv or "-V" in sys.argv:
        print("DSH 息屏守护 v%s" % APP_VERSION)
        return
    if "--help" in sys.argv or "-h" in sys.argv:
        print("DSH 息屏守护 v%s" % APP_VERSION)
        print("用法：pythonw dsh_keep_awake.py [选项]")
        print("  （无参数）        启动守护与窗口（收起到系统托盘后台运行）")
        print("  --check           输出各来源会话活跃情况 JSON 后退出")
        print("  --version, -V     显示版本号")
        print("  --make-icon       重新生成 dsh_keep_awake.ico")
        print("  --help, -h        显示本帮助")
        print("项目主页：%s" % REPO_URL)
        return
    if "--make-icon" in sys.argv:
        _ensure_icon(force=True)
        print("icon written:", ICON_PATH)
        return
    if "--check" in sys.argv:
        cfg = load_config()
        out = {}
        for label, folder in (("DSH", Path(os.path.expandvars(cfg["dir"]))),
                              ("大肥鱼", Path(os.path.expandvars(cfg["fish_dir"])))):
            out[label] = inspect_sessions(folder, cfg["stale_minutes"] * 60)
        out["_config_scan_minutes"] = cfg.get("scan_minutes")
        out["_version"] = APP_VERSION
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    _ensure_icon()
    _GUARD_HANDLE = _single_instance_guard()
    if _GUARD_HANDLE is None:
        if _wake_existing_window():
            return
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showinfo("DSH 息屏守护", "已经有一个守护在运行了。\n如果是旧版本窗口，请先关闭它再启动新版。")
        r.destroy()
        return
    _enable_dpi_awareness()
    import tkinter as tk
    root = tk.Tk()
    App(root)
    try:
        root.mainloop()
    finally:
        try:
            kernel32.SetThreadExecutionState(ctypes.c_uint(ES_CONTINUOUS))
        except Exception:
            pass


if __name__ == "__main__":
    main()
