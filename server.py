"""Phone Deck: a tiny local server that turns an old Android phone into a button deck.

Standard library only. Listens on 127.0.0.1 and is reached from the phone through
`adb reverse` over the USB cable, so nothing is exposed to the network.

Run:  python server.py        (console, for testing)
      pythonw server.py       (no window, for autostart)
"""
import ctypes
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
import winreg
from ctypes import wintypes
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"
USAGE_FILE = ROOT / "usage.json"
LOG_FILE = ROOT / "deck.log"
INDEX_FILE = ROOT / "static" / "index.html"
SNIPPETS_FILE = ROOT / "snippets.json"
CALENDAR_FILE = ROOT / "calendar.json"
SETTINGS_FILE = ROOT / "static" / "settings.html"
DISCORD_TOKEN_FILE = ROOT / "discord_token.json"
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW, so pythonw never flashes a console


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n"
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 200_000:
            LOG_FILE.unlink()
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    print(line, end="")


def load_config():
    with CONFIG_FILE.open(encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- key presses

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

VK = {
    "ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
    "enter": 0x0D, "esc": 0x1B, "space": 0x20, "tab": 0x09, "backspace": 0x08,
    "delete": 0x2E, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "printscreen": 0x2C,
    "volume_mute": 0xAD, "volume_down": 0xAE, "volume_up": 0xAF,
    "media_next": 0xB0, "media_prev": 0xB1, "media_stop": 0xB2, "media_play_pause": 0xB3,
}
VK.update({f"f{n}": 0x6F + n for n in range(1, 25)})


def parse_keys(combo):
    """'ctrl+shift+esc' -> list of virtual-key codes."""
    codes = []
    for name in combo.lower().replace(" ", "").split("+"):
        if name in VK:
            codes.append(VK[name])
        elif len(name) == 1 and name.isalnum():
            codes.append(ord(name.upper()))
        else:
            raise ValueError(f"unknown key '{name}'")
    return codes


def tap(combo):
    codes = parse_keys(combo)
    for vk in codes:
        user32.keybd_event(vk, 0, 0, 0)
    for vk in reversed(codes):
        user32.keybd_event(vk, 0, 2, 0)  # KEYEVENTF_KEYUP


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]  # as large as MOUSEINPUT
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


_type_lock = threading.Lock()


def type_text(text):
    """Type text into whatever window has focus on the PC, as if from the keyboard.

    One character at a time with a short pause: apps built on Chromium (Discord, browsers)
    lose key releases when a whole string arrives in one burst, and then repeat letters.
    """
    def send(*events):
        arr = (INPUT * len(events))()
        for item, (vk, scan, flags) in zip(arr, events):
            item.type = 1  # INPUT_KEYBOARD
            item.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
        user32.SendInput(len(arr), arr, ctypes.sizeof(INPUT))

    with _type_lock:  # two taps in a row type one after the other, never interleaved
        for line_no, line in enumerate(text.replace(chr(13) + chr(10), chr(10)).split(chr(10))):
            if line_no:
                send((0x0D, 0, 0)); time.sleep(0.004); send((0x0D, 0, 2)); time.sleep(0.012)
            units = line.encode("utf-16-le")
            for i in range(0, len(units), 2):
                code = int.from_bytes(units[i:i + 2], "little")
                send((0, code, 4))        # KEYEVENTF_UNICODE, key down
                time.sleep(0.004)
                send((0, code, 4 | 2))    # key up
                time.sleep(0.012)


def run_action(action):
    kind = action.get("type")
    if kind == "keys":
        tap(action["keys"])
    elif kind == "run":
        subprocess.Popen(action["cmd"], cwd=action.get("cwd"), creationflags=NO_WINDOW)
    elif kind == "open":
        os.startfile(action["target"])
    elif kind == "lock":
        user32.LockWorkStation()
    else:
        raise ValueError(f"unknown action type '{kind}'")


# ---------------------------------------------------------------- PC stats

class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def _cpu_times():
    idle, kern, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
    val = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
    return val(idle), val(kern) + val(user)  # kernel time already includes idle


_cpu_lock = threading.Lock()
_cpu_last = _cpu_times()
_cpu_pct = 0


def cpu_percent():
    global _cpu_last, _cpu_pct
    with _cpu_lock:
        idle, total = _cpu_times()
        d_idle, d_total = idle - _cpu_last[0], total - _cpu_last[1]
        if d_total > 0:
            _cpu_pct = round(100 * (1 - d_idle / d_total))
            _cpu_last = (idle, total)
        return max(0, min(100, _cpu_pct))


def ram_percent():
    m = MEMORYSTATUSEX()
    m.dwLength = ctypes.sizeof(m)
    kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.dwMemoryLoad


# GPU load comes from the same Windows performance counters Task Manager uses,
# read through the PDH API so it works for any vendor (AMD, NVIDIA, Intel).
pdh = ctypes.windll.pdh
PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2


class PDH_VALUE(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]


class PDH_ITEM(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", PDH_VALUE)]


pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p,
                                      ctypes.POINTER(ctypes.c_void_p)]
pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
pdh.PdhGetFormattedCounterArrayW.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD),
                                             ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]


def _pdh_values(counter):
    """All (instance name, value) pairs of a wildcard counter."""
    size, count = wintypes.DWORD(0), wintypes.DWORD(0)
    rc = pdh.PdhGetFormattedCounterArrayW(counter, PDH_FMT_DOUBLE, ctypes.byref(size),
                                          ctypes.byref(count), None)
    if rc & 0xFFFFFFFF != PDH_MORE_DATA:
        return []
    buf = ctypes.create_string_buffer(size.value)
    if pdh.PdhGetFormattedCounterArrayW(counter, PDH_FMT_DOUBLE, ctypes.byref(size),
                                        ctypes.byref(count), buf) != 0:
        return []
    items = ctypes.cast(buf, ctypes.POINTER(PDH_ITEM))
    return [(items[i].szName or "", items[i].FmtValue.doubleValue) for i in range(count.value)]


_gpu = None  # {"pct": int, "vram_gb": float}, refreshed by gpu_loop
_gpu_procs, _gpu_vram = {}, {}  # pid -> load %, pid -> bytes of video memory


def gpu_loop():
    global _gpu, _gpu_procs, _gpu_vram
    query, load, mem, pmem = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    if pdh.PdhOpenQueryW(None, None, ctypes.byref(query)) != 0:
        return
    if pdh.PdhAddEnglishCounterW(query, r"\GPU Engine(*)\Utilization Percentage", None,
                                 ctypes.byref(load)) != 0:
        log("GPU counters not available - GPU tile disabled")
        return
    has_mem = pdh.PdhAddEnglishCounterW(query, r"\GPU Adapter Memory(*)\Dedicated Usage", None,
                                        ctypes.byref(mem)) == 0
    has_pmem = pdh.PdhAddEnglishCounterW(query, r"\GPU Process Memory(*)\Dedicated Usage", None,
                                         ctypes.byref(pmem)) == 0
    pdh.PdhCollectQueryData(query)
    while True:
        time.sleep(2)
        try:
            pdh.PdhCollectQueryData(query)
            # Instances look like pid_123_luid_..._phys_0_eng_3_engtype_3D: one per process
            # per engine. Sum each engine, then report the busiest one, as Task Manager does.
            engines, per_pid = {}, {}
            for name, value in _pdh_values(load):
                key = name.split("_luid_", 1)[-1]
                engines[key] = engines.get(key, 0.0) + value
                m = re.match(r"pid_(\d+)_.*engtype_(.+)$", name)
                if m:
                    kinds = per_pid.setdefault(int(m[1]), {})
                    kinds[m[2]] = kinds.get(m[2], 0.0) + value
            _gpu_procs = {pid: max(kinds.values()) for pid, kinds in per_pid.items()}
            if has_pmem:
                _gpu_vram = {int(m[1]): v for n, v in _pdh_values(pmem) if (m := re.match(r"pid_(\d+)_", n))}
            pct = round(max(engines.values(), default=0.0))
            vram = max((v for _, v in _pdh_values(mem)), default=0.0) if has_mem else 0.0
            _gpu = {"pct": max(0, min(100, pct)), "vram_gb": round(vram / 2**30, 1)}
        except Exception as e:
            log(f"gpu sampler: {e}")


# ---------------------------------------------------------------- volume mixer

try:  # needs `pip install pycaw`; everything else works without it
    import comtypes
    from pycaw.pycaw import AudioUtilities
except ImportError:
    AudioUtilities = None

_audio_jobs = queue.Queue()


def audio_loop():
    """Windows audio objects must stay on one thread, so all mixer work runs here."""
    comtypes.CoInitialize()
    while True:
        fn, box, done = _audio_jobs.get()
        try:
            box["result"] = fn()
        except Exception as e:
            box["error"] = e
        done.set()


def audio_call(fn):
    if AudioUtilities is None:
        raise RuntimeError("volume mixer needs: pip install pycaw")
    box, done = {}, threading.Event()
    _audio_jobs.put((fn, box, done))
    if not done.wait(5):
        raise RuntimeError("audio system did not answer")
    if "error" in box:
        raise box["error"]
    return box["result"]


def _app_name(session):
    try:
        return session.Process.name().removesuffix(".exe") if session.Process else "System sounds"
    except Exception:
        return None  # the app closed while we were looking


_mixer_exe, _icon_cache = {}, {}


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


def app_icon(name, size=64):
    """The program's own icon as a PNG, so the mixer rows are recognisable at a glance."""
    if name in _icon_cache:
        return _icon_cache[name]
    import io
    from PIL import Image
    gdi32, H = ctypes.windll.gdi32, ctypes.c_void_p
    user32.PrivateExtractIconsW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(H),
                                            ctypes.POINTER(wintypes.UINT), wintypes.UINT, wintypes.UINT]
    user32.GetDC.restype = gdi32.CreateCompatibleDC.restype = gdi32.CreateDIBSection.restype = gdi32.SelectObject.restype = H
    user32.GetDC.argtypes = [H]; user32.ReleaseDC.argtypes = [H, H]; user32.DestroyIcon.argtypes = [H]
    gdi32.CreateCompatibleDC.argtypes = [H]; gdi32.DeleteDC.argtypes = [H]; gdi32.DeleteObject.argtypes = [H]
    gdi32.SelectObject.argtypes = [H, H]
    gdi32.CreateDIBSection.argtypes = [H, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), H, wintypes.DWORD]
    user32.DrawIconEx.argtypes = [H, ctypes.c_int, ctypes.c_int, H, ctypes.c_int, ctypes.c_int, wintypes.UINT, H, wintypes.UINT]
    icon, icon_id = H(), wintypes.UINT()
    if user32.PrivateExtractIconsW(_mixer_exe[name], 0, size, size, ctypes.byref(icon), ctypes.byref(icon_id), 1, 0) <= 0 or not icon.value:
        raise LookupError("no icon")
    screen = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(screen)
    header = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), size, -size, 1, 32, 0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    bitmap = gdi32.CreateDIBSection(mem, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
    old = gdi32.SelectObject(mem, bitmap)
    try:
        user32.DrawIconEx(mem, 0, 0, icon, size, size, 0, None, 3)
        image = Image.frombuffer("RGBA", (size, size), ctypes.string_at(bits, size * size * 4), "raw", "BGRA", 0, 1)
    finally:
        gdi32.SelectObject(mem, old); gdi32.DeleteObject(bitmap); gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen); user32.DestroyIcon(icon)
    if image.getchannel("A").getextrema()[1] == 0:  # an old icon without transparency
        image.putalpha(255)
    out = io.BytesIO()
    image.save(out, "PNG")
    _icon_cache[name] = out.getvalue()
    return _icon_cache[name]


def mixer_list():
    """Master volume first, then one row per app (apps making sound right now on top)."""
    def work():
        master = AudioUtilities.GetSpeakers().EndpointVolume
        rows = [{"name": "Master", "volume": round(master.GetMasterVolumeLevelScalar() * 100),
                 "muted": bool(master.GetMute()), "active": True}]
        apps = {}
        for session in AudioUtilities.GetAllSessions():
            name = _app_name(session)
            if not name:
                continue
            vol = session.SimpleAudioVolume
            row = apps.setdefault(name, {"name": name, "volume": 0, "muted": True, "active": False})
            row["volume"] = max(row["volume"], round(vol.GetMasterVolume() * 100))
            row["muted"] = row["muted"] and bool(vol.GetMute())
            row["active"] = row["active"] or session.State == 1
            if name not in _mixer_exe and session.Process:
                try:
                    _mixer_exe[name] = session.Process.exe()
                except Exception:
                    pass
            row["icon"] = name in _mixer_exe
        return rows + sorted(apps.values(), key=lambda r: (not r["active"], r["name"].lower()))
    return audio_call(work)


def mixer_set(name, volume=None, muted=None):
    def work():
        if name == "Master":
            master = AudioUtilities.GetSpeakers().EndpointVolume
            if volume is not None:
                master.SetMasterVolumeLevelScalar(volume / 100, None)
            if muted is not None:
                master.SetMute(int(muted), None)
            return True
        found = False
        for session in AudioUtilities.GetAllSessions():
            if _app_name(session) == name:  # an app can have several audio streams
                found = True
                if volume is not None:
                    session.SimpleAudioVolume.SetMasterVolume(volume / 100, None)
                if muted is not None:
                    session.SimpleAudioVolume.SetMute(int(muted), None)
        return found
    return audio_call(work)


# ---------------------------------------------------------------- what the PC is doing

try:
    import psutil
except ImportError:
    psutil = None

APP_KINDS = {"claude": "claude", "discord": "discord", "code": "code", "windowsterminal": "code",
             "chrome": "browser", "firefox": "browser", "msedge": "browser", "explorer": "desktop",
             "steam": "steam", "steamwebhelper": "steam"}
_game_since = {}  # appid -> when we first saw it running


def steam_reg(name, default=None):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return default


_steam_cache = {"at": 0, "games": {}}


def steam_games():
    """appid -> {name, last_played} for every installed Steam game (re-read once a minute)."""
    if time.time() - _steam_cache["at"] < 60:
        return _steam_cache["games"]
    games, steam = {}, steam_reg("SteamPath")
    if steam:
        libs = [Path(steam)]
        try:
            vdf = (Path(steam) / "steamapps" / "libraryfolders.vdf").read_text(encoding="utf-8", errors="ignore")
            libs += [Path(m.replace("\\\\", "\\")) for m in re.findall(r'"path"\s+"([^"]+)"', vdf)]
        except OSError:
            pass
        for lib in libs:
            for manifest in (lib / "steamapps").glob("appmanifest_*.acf"):
                try:
                    text = manifest.read_text(encoding="utf-8", errors="ignore")
                    field = lambda k: (re.search(rf'"{k}"\s+"([^"]*)"', text) or [None, ""])[1]
                    games[int(field("appid"))] = {"name": field("name"), "last_played": int(field("LastPlayed") or 0)}
                except (OSError, ValueError):
                    pass
    _steam_cache.update(at=time.time(), games=games)
    return games


def games_list(cfg):
    installed, running = steam_games(), steam_reg("RunningAppID", 0)
    out = []
    for g in cfg.get("games", []):
        info = installed.get(g["appid"], {})
        out.append({"appid": g["appid"], "name": g.get("name") or info.get("name") or str(g["appid"]),
                    "last_played": info.get("last_played", 0), "installed": g["appid"] in installed,
                    "running": running == g["appid"]})
    return out


def cover_file(appid):
    steam = steam_reg("SteamPath")
    if not steam:
        return None
    folder = Path(steam) / "appcache" / "librarycache" / str(int(appid))
    for name in ("library_600x900.jpg", "header.jpg"):
        hits = [folder / name] if (folder / name).exists() else list(folder.rglob(name))
        if hits:
            return hits[0]
    return None


def pc_context(cfg):
    """Whether a Steam game is running; the phone shows its card while it is."""
    appid = steam_reg("RunningAppID", 0) or 0
    for known in list(_game_since):
        if known != appid:
            del _game_since[known]
    ctx = {"kind": "desktop"}
    if appid:
        _game_since.setdefault(appid, time.time())
        name = next((g.get("name") for g in cfg.get("games", []) if g["appid"] == appid), None)
        ctx["game"] = {"appid": appid, "name": name or steam_games().get(appid, {}).get("name", "Game"),
                       "since": _game_since[appid]}
        ctx["kind"] = "game"
    return ctx


# Discord: without Discord's own developer access we cannot see who is in a voice channel,
# but we can tell when Discord has been playing sound steadily, which is what a call looks like.
_discord = None


def discord_loop():
    global _discord
    streak = 0
    while True:
        time.sleep(3)
        try:
            def work():
                live, vol, muted, seen = False, 0, True, False
                for session in AudioUtilities.GetAllSessions():
                    if _app_name(session) == "Discord":
                        seen = True
                        live = live or session.State == 1
                        vol = max(vol, round(session.SimpleAudioVolume.GetMasterVolume() * 100))
                        muted = muted and bool(session.SimpleAudioVolume.GetMute())
                return (live, vol, muted) if seen else None
            got = audio_call(work)
            streak = streak + 1 if got and got[0] else 0
            _discord = {"volume": got[1], "muted": got[2]} if got and streak >= 3 else None
        except Exception:
            _discord = None


# ---------------------------------------------------------------- what is eating the PC

def hogs():
    """Top programs by CPU, memory and GPU, grouped by program name."""
    cpu, ram, names, cores = {}, {}, {}, psutil.cpu_count() or 1
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            name = (proc.info["name"] or "?").removesuffix(".exe")
            names[proc.info["pid"]] = name
            if proc.info["pid"] == 0:
                continue
            cpu[name] = cpu.get(name, 0) + proc.cpu_percent(None) / cores  # since the previous call
            if proc.info["memory_info"]:
                ram[name] = ram.get(name, 0) + proc.info["memory_info"].rss
        except psutil.Error:
            pass
    gpu, vram = {}, {}
    for pid, pct in _gpu_procs.items():
        if pid in names:
            gpu[names[pid]] = gpu.get(names[pid], 0) + pct
    for pid, used in _gpu_vram.items():
        if pid in names:
            vram[names[pid]] = vram.get(names[pid], 0) + used
    top = lambda d: sorted(d.items(), key=lambda kv: -kv[1])[:6]
    gpu_rank = {n: gpu.get(n, 0) + vram.get(n, 0) / 2**30 for n in set(gpu) | set(vram)}
    return {"cpu": [{"name": n, "pct": round(v, 1)} for n, v in top(cpu)],
            "ram": [{"name": n, "mb": round(v / 2**20)} for n, v in top(ram)],
            "ram_total_mb": round(psutil.virtual_memory().total / 2**20),
            "gpu": [{"name": n, "pct": round(gpu.get(n, 0)), "mb": round(vram.get(n, 0) / 2**20)} for n, _ in top(gpu_rank)]}


# ---------------------------------------------------------------- Claude sessions

_agent_pids = {}  # session id -> (process id, where it runs), for bringing its window forward


def _windows_of(pids):
    """Visible, titled top-level windows that belong to any of these processes."""
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd):
            found.append(hwnd)
        return True

    user32.EnumWindows(each, 0)
    return found


def focus_agent(session_id):
    """Bring the window a Claude session lives in to the front. True if a window was found."""
    pid, entry = _agent_pids.get(session_id, (0, ""))
    if not pid or not psutil:
        return False
    pids = set()
    if "desktop" in entry:  # the desktop app: every session shares the app's one window
        pids = {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "claude.exe"}
    try:  # a terminal session: the window belongs to the terminal that started it
        proc = psutil.Process(pid)
        pids |= {proc.pid} | {a.pid for a in proc.parents()}
    except psutil.Error:
        pass
    if "desktop" not in entry:  # Windows Terminal owns the window without being a parent
        pids |= {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "windowsterminal.exe"}
    windows = _windows_of(pids)
    if not windows:
        return False
    hwnd = windows[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    # Windows only lets a background program raise a window right after a key press
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(hwnd)
    return True


def agents():
    """Running Claude Code sessions, read from the files Claude Code keeps about itself."""
    out = []
    for f in (Path.home() / ".claude" / "sessions").glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if psutil and not psutil.pid_exists(int(d.get("pid", 0))):
                continue
            folder = Path(d.get("cwd", "")).name
            status = {"busy": "working"}.get(d.get("status") or "idle", d.get("status") or "idle")
            _agent_pids[d.get("sessionId")] = (int(d.get("pid", 0)), d.get("entrypoint") or "")
            out.append({"id": d.get("sessionId"), "name": d.get("name") or folder or "Session",
                        "folder": "" if folder.startswith("scratch-") else folder, "status": status,
                        "since": (d.get("statusUpdatedAt") or d.get("updatedAt") or 0) / 1000})
        except (OSError, ValueError):
            pass
    order = {"waiting": 0, "blocked": 0, "input": 0, "working": 1, "idle": 2}
    return sorted(out, key=lambda a: (order.get(a["status"], 1), -a["since"]))


# ---------------------------------------------------------------- Windows notifications

TOAST_DB = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"
APP_NAMES = {"ScreenSketch": "Snipping Tool", "WhatsAppDesktop": "WhatsApp", "WindowsStore": "Store"}
_toasts = {}  # id -> notification, kept for 12 hours even after Windows clears it


def app_name(primary_id):
    base = primary_id.split("!")[0].split("_")[0]
    base = Path(base).stem if ("\\" in base or "/" in base) else base.split(".")[-1]
    return APP_NAMES.get(base, base) or "Windows"


def toast_loop():
    """Read new toast notifications out of Windows' own notification store every few seconds."""
    warned = False
    while True:
        try:
            con = sqlite3.connect(f"file:{TOAST_DB.as_posix()}?mode=ro", uri=True, timeout=1)
            rows = con.execute("select n.Id, n.ArrivalTime, h.PrimaryId, n.Payload from Notification n "
                               "join NotificationHandler h on h.RecordId = n.HandlerId "
                               "where n.Type = 'toast' order by n.ArrivalTime desc limit 30").fetchall()
            con.close()
            for nid, arrival, app, payload in rows:
                if nid in _toasts:
                    continue
                try:
                    root = ET.fromstring(payload.decode("utf-8", "ignore") if isinstance(payload, bytes) else payload)
                    texts = [t.text.strip() for t in root.iter("text") if t.text and t.text.strip()]
                    header = root.find("header")
                    title = texts[0] if texts else (header.get("title") if header is not None else "")
                    _toasts[nid] = {"id": nid, "app": app_name(app or ""), "title": title[:120],
                                    "body": " ".join(texts[1:])[:300], "time": (arrival - 116444736000000000) / 1e7}
                except ET.ParseError:
                    pass
            for nid in [k for k, v in _toasts.items() if time.time() - v["time"] > 12 * 3600]:
                del _toasts[nid]
        except Exception as e:
            if not warned:
                log(f"notifications: {type(e).__name__}: {e}")
                warned = True
        time.sleep(3)


def notifications():
    return sorted(_toasts.values(), key=lambda n: -n["time"])[:20]


# ---------------------------------------------------------------- Discord (local RPC, the way Discord's StreamKit overlay does it)

try:
    import websocket
except ImportError:
    websocket = None

DISCORD_CLIENT_ID = "207646673902501888"  # StreamKit's public id; the same one the desktop-hub project uses
DISCORD_ORIGIN = "https://streamkit.discord.com"
DISCORD_TOKEN_URL = "https://streamkit.discord.com/overlay/token"
DISCORD_SCOPES = ["rpc", "messages.read", "rpc.notifications.read"]
VOICE_EVENTS = ["VOICE_STATE_CREATE", "VOICE_STATE_UPDATE", "VOICE_STATE_DELETE", "SPEAKING_START", "SPEAKING_STOP"]
CHAT_EVENTS = ["MESSAGE_CREATE", "MESSAGE_UPDATE", "MESSAGE_DELETE"]
_dc = {"status": "offline", "call": None, "chat": None, "notes": []}
_avatars = {}


class AuthDeclined(Exception):
    pass


def discord_window_title():
    """Title of Discord's main window, e.g. '#general | My Server - Discord'."""
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(300)
            user32.GetWindowTextW(hwnd, buf, 300)
            if buf.value.endswith("- Discord") or buf.value == "Discord":
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                try:
                    if psutil.Process(pid.value).name().lower() == "discord.exe":
                        found.append(buf.value)
                except Exception:
                    pass
        return True

    user32.EnumWindows(each, 0)
    return found[0] if found else ""


class DiscordRPC:
    def __init__(self):
        self.ws, self.me, self.pending = None, None, []
        self.voice_channel, self.chat_channel, self.last_title = None, None, None

    # -- plumbing
    def read(self, timeout):
        self.ws.settimeout(timeout)
        try:
            raw = self.ws.recv()
        except websocket.WebSocketTimeoutException:
            return None
        return json.loads(raw) if raw else None

    def call(self, cmd, args=None, evt=None, timeout=10):
        nonce = uuid.uuid4().hex
        msg = {"cmd": cmd, "args": args or {}, "nonce": nonce}
        if evt:
            msg["evt"] = evt
        self.ws.send(json.dumps(msg))
        end = time.time() + timeout
        while time.time() < end:
            got = self.read(max(0.1, end - time.time()))
            if got is None:
                continue
            if got.get("nonce") == nonce:
                if got.get("evt") == "ERROR":
                    raise RuntimeError((got.get("data") or {}).get("message", "error"))
                return got.get("data") or {}
            self.pending.append(got)  # an event that arrived meanwhile; handled by the main loop
        raise TimeoutError(cmd)

    def subscribe(self, events, args=None, on=True):
        for evt in events:
            try:
                self.call("SUBSCRIBE" if on else "UNSUBSCRIBE", args, evt)
            except RuntimeError:
                pass

    # -- connect and sign in
    def connect(self):
        for port in range(6463, 6473):
            try:
                self.ws = websocket.create_connection(
                    f"ws://127.0.0.1:{port}/?v=1&client_id={DISCORD_CLIENT_ID}", origin=DISCORD_ORIGIN, timeout=3)
                self.read(10)  # the READY greeting
                return
            except (OSError, websocket.WebSocketException):
                continue
        raise ConnectionError("Discord is not running")

    def auth(self):
        token = None
        try:
            token = json.loads(DISCORD_TOKEN_FILE.read_text(encoding="utf-8"))["access_token"]
            who = self.call("AUTHENTICATE", {"access_token": token})
        except (OSError, ValueError, KeyError, RuntimeError):
            token = None
        if not token:
            _dc["status"] = "authorize"  # Discord is showing an Authorize window on the PC
            try:
                code = self.call("AUTHORIZE", {"client_id": DISCORD_CLIENT_ID, "scopes": DISCORD_SCOPES,
                                               "prompt": "none"}, timeout=300)["code"]
            except (RuntimeError, TimeoutError) as e:
                raise AuthDeclined(str(e))
            req = urllib.request.Request(DISCORD_TOKEN_URL, data=json.dumps({"code": code}).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "phone-deck"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                token = json.load(resp)["access_token"]
            DISCORD_TOKEN_FILE.write_text(json.dumps({"access_token": token}), encoding="utf-8")
            who = self.call("AUTHENTICATE", {"access_token": token})
        self.me = (who.get("user") or {}).get("id")
        _dc["status"] = "connected"

    # -- voice
    def member(self, vs, old=None):
        user, state = vs.get("user") or {}, vs.get("voice_state") or {}
        return {"id": user.get("id"), "name": vs.get("nick") or user.get("global_name") or user.get("username") or "?",
                "avatar": f"/api/avatar/{user.get('id')}/{user.get('avatar') or 0}",
                "speaking": bool(old and old.get("speaking")), "me": user.get("id") == self.me,
                "muted": bool(state.get("self_mute") or state.get("mute")),
                "deaf": bool(state.get("self_deaf") or state.get("deaf"))}

    def set_voice(self, channel):
        cid = channel.get("id")
        if self.voice_channel and self.voice_channel != cid:
            self.subscribe(VOICE_EVENTS, {"channel_id": self.voice_channel}, on=False)
        if cid:
            members = {}
            for vs in channel.get("voice_states") or []:
                m = self.member(vs)
                members[m["id"]] = m
            _dc["call"] = {"id": cid, "name": channel.get("name") or "Call", "members": members}
            if self.voice_channel != cid:
                self.subscribe(VOICE_EVENTS, {"channel_id": cid})
        else:
            _dc["call"] = None
        self.voice_channel = cid

    # -- the text channel that is open in Discord's window
    @staticmethod
    def message(m):
        author = m.get("author") or {}
        text = m.get("content") or ("[attachment]" if m.get("attachments") else "[embed]" if m.get("embeds") else "")
        return {"id": m.get("id"), "author": m.get("nick") or author.get("global_name") or author.get("username") or "?",
                "avatar": f"/api/avatar/{author.get('id')}/{author.get('avatar') or 0}",
                "text": text[:500], "time": m.get("timestamp")}

    def check_chat(self):
        title = discord_window_title()
        if title == self.last_title:
            return
        self.last_title = title
        m = re.match(r"^(?:\(\d+\+?\) )?#(.+?) \| (.+) - Discord$", title)
        if not m:
            return  # a DM or settings screen: keep showing the last channel
        guild = next((g for g in self.call("GET_GUILDS").get("guilds", []) if g.get("name") == m[2]), None)
        if not guild:
            return
        chan = next((c for c in self.call("GET_CHANNELS", {"guild_id": guild["id"]}).get("channels", [])
                     if c.get("name") == m[1]), None)
        if not chan or chan["id"] == self.chat_channel:
            return
        if self.chat_channel:
            self.subscribe(CHAT_EVENTS, {"channel_id": self.chat_channel}, on=False)
        full = self.call("GET_CHANNEL", {"channel_id": chan["id"]})
        self.chat_channel = chan["id"]
        _dc["chat"] = {"channel": m[1], "guild": m[2], "messages": [self.message(x) for x in full.get("messages") or []][-30:]}
        self.subscribe(CHAT_EVENTS, {"channel_id": chan["id"]})

    # -- events
    def handle(self, msg):
        evt, d = msg.get("evt"), msg.get("data") or {}
        call, chat = _dc["call"], _dc["chat"]
        if evt == "VOICE_CHANNEL_SELECT":
            self.set_voice(self.call("GET_CHANNEL", {"channel_id": d["channel_id"]}) if d.get("channel_id") else {})
        elif evt in ("VOICE_STATE_CREATE", "VOICE_STATE_UPDATE") and call:
            uid = (d.get("user") or {}).get("id")
            call["members"][uid] = self.member(d, call["members"].get(uid))
        elif evt == "VOICE_STATE_DELETE" and call:
            call["members"].pop((d.get("user") or {}).get("id"), None)
        elif evt in ("SPEAKING_START", "SPEAKING_STOP") and call and d.get("user_id") in call["members"]:
            call["members"][d["user_id"]]["speaking"] = evt == "SPEAKING_START"
        elif evt == "NOTIFICATION_CREATE":
            _dc["notes"] = ([{"id": uuid.uuid4().hex[:8], "title": d.get("title") or "Discord",
                              "body": (d.get("body") or "")[:300], "time": time.time()}] + _dc["notes"])[:15]
        elif evt in CHAT_EVENTS and chat and d.get("channel_id") == self.chat_channel:
            m = d.get("message") or {}
            msgs = [x for x in chat["messages"] if x["id"] != m.get("id")] if evt != "MESSAGE_CREATE" else chat["messages"]
            if evt == "MESSAGE_UPDATE" and m.get("content") is not None:
                old = next((x for x in chat["messages"] if x["id"] == m.get("id")), None)
                msgs = [dict(x, text=m["content"][:500]) if x is old else x for x in chat["messages"]]
            elif evt == "MESSAGE_CREATE":
                msgs = msgs + [self.message(m)]
            chat["messages"] = msgs[-30:]

    def run(self):
        self.connect()
        self.auth()
        self.subscribe(["VOICE_CHANNEL_SELECT", "NOTIFICATION_CREATE"])
        self.set_voice(self.call("GET_SELECTED_VOICE_CHANNEL"))
        checked = 0
        while True:
            while self.pending:
                self.handle(self.pending.pop(0))
            msg = self.read(1.0)
            if msg:
                self.handle(msg)
            if time.time() - checked > 3:
                checked = time.time()
                self.check_chat()


def discord_rpc_loop():
    last = None
    while True:
        wait = 10
        try:
            DiscordRPC().run()
        except AuthDeclined as e:
            msg, wait = f"not authorised ({e}); will ask again in 10 minutes", 600
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
        _dc.update(status="declined" if wait == 600 else "offline", call=None)
        if msg != last:
            log(f"discord: {msg}")
            last = msg
        time.sleep(wait)


def discord_state():
    call, chat = _dc["call"], _dc["chat"]
    return {"status": _dc["status"], "notes": _dc["notes"],
            "call": call and {"name": call["name"], "members": list(call["members"].values())},
            "chat": chat and {"channel": chat["channel"], "guild": chat["guild"], "messages": chat["messages"][-20:]}}


def avatar(uid, digest):
    """Profile pictures are fetched by the PC so the phone needs no internet of its own."""
    key = (uid, digest)
    if key not in _avatars:
        url = (f"https://cdn.discordapp.com/embed/avatars/{(int(uid) >> 22) % 6}.png" if digest == "0"
               else f"https://cdn.discordapp.com/avatars/{uid}/{digest}.png?size=64")
        req = urllib.request.Request(url, headers={"User-Agent": "phone-deck"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            if len(_avatars) > 300:
                _avatars.clear()
            _avatars[key] = resp.read()
    return _avatars[key]


# ---------------------------------------------------------------- snippets

def load_snippets():
    try:
        return json.loads(SNIPPETS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def save_snippets(items):
    SNIPPETS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def public_snippets():
    """Labels plus a short masked preview; the full text never leaves the PC."""
    out = []
    for item in load_snippets():
        text = item.get("text", "")
        out.append({"id": item["id"], "label": item.get("label", ""),
                    "preview": text[:4] + "…" if len(text) > 6 else "•" * len(text)})
    return out


# ---------------------------------------------------------------- calendar

_calendar = None  # {"saved_at", "source", "events": [...]} fetched from the iCal address


def parse_calendar(ics_bytes):
    """Today's events from an iCal feed, repeating events included."""
    import icalendar
    import recurring_ical_events
    now = datetime.now().astimezone()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = now.replace(hour=23, minute=59, second=59, microsecond=0)
    events = []
    for ev in recurring_ical_events.of(icalendar.Calendar.from_ical(ics_bytes)).between(day_start, day_end):
        start = ev["DTSTART"].dt
        end = ev["DTEND"].dt if ev.get("DTEND") else start
        all_day = not isinstance(start, datetime)
        local = lambda d: (d if d.tzinfo else d.astimezone()).astimezone().isoformat()
        events.append({"title": str(ev.get("SUMMARY", "(no title)")), "location": str(ev.get("LOCATION", "") or ""),
                       "all_day": all_day,
                       "start": start.isoformat() if all_day else local(start),
                       "end": end.isoformat() if all_day else local(end)})
    return sorted(events, key=lambda e: (not e["all_day"], e["start"]))


def calendar_loop():
    global _calendar
    last_error = None
    while True:
        url = [u for u in re.split(r"[\s,]+", str(load_config().get("calendar_ics_url") or "")) if u.startswith("http")]
        if url:
            try:
                events = []
                for one in url:  # one address per calendar
                    req = urllib.request.Request(one, headers={"User-Agent": "phone-deck"})
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        events += parse_calendar(resp.read())
                events.sort(key=lambda e: (not e["all_day"], e["start"]))
                _calendar = {"saved_at": time.time(), "source": "live", "events": events}
                if last_error is not None or not hasattr(calendar_loop, "ok"):
                    log(f"calendar: live ({len(events)} events today)")
                calendar_loop.ok, last_error = True, None
            except Exception as e:
                msg = type(e).__name__  # never log the address: it is a secret
                if msg != last_error:
                    log(f"calendar: could not load ({msg})")
                last_error = msg
        time.sleep(120 if url else 30)


def agenda():
    """Live calendar if set up, otherwise the saved snapshot (only if it is from today)."""
    if _calendar:
        return _calendar
    try:
        data = json.loads(CALENDAR_FILE.read_text(encoding="utf-8"))
        if data.get("day") == datetime.now().strftime("%Y-%m-%d"):
            return data
    except (OSError, ValueError):
        pass
    return None


# ---------------------------------------------------------------- Claude limits

CREDENTIALS_FILE = Path.home() / ".claude" / ".credentials.json"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_EVERY = 300  # seconds between checks; this is a courtesy to Anthropic's servers
_live_usage = None


def _claude_login():
    return json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8")).get("claudeAiOauth") or {}


def _login_expired(oauth):
    # a minute of slack so a token is not used in its last seconds
    return bool(oauth.get("expiresAt")) and oauth["expiresAt"] / 1000 < time.time() + 60


def find_claude_cli():
    found = shutil.which("claude")
    if found:
        return found
    packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    for exe in packages.glob("Anthropic.ClaudeCode*/claude.exe"):
        return str(exe)
    return None


def renew_claude_login():
    """Have Claude Code renew its own login: 'claude auth status' does that as a side effect.

    Nothing is sent anywhere by the deck and the output (account details) is thrown away.
    """
    cli = find_claude_cli()
    if not cli:
        raise RuntimeError("Claude login has expired and the claude command was not found")
    subprocess.run([cli, "auth", "status"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=60, creationflags=0x08000000)  # no console window


def fetch_claude_usage():
    """Ask Anthropic for the plan limits, the way Claude Code's own /usage screen does.

    Reads the login token Claude Code keeps in ~/.claude/.credentials.json. The token is
    only ever sent to api.anthropic.com and is never logged or stored. It lasts a few
    hours; when it has run out we ask Claude Code to renew it (see renew_claude_login).
    """
    oauth = _claude_login()
    if not oauth.get("accessToken"):
        raise RuntimeError("no Claude login token found")
    if _login_expired(oauth):
        renew_claude_login()
        oauth = _claude_login()
        if _login_expired(oauth):
            raise RuntimeError("Claude login has expired and could not be renewed; "
                               "run 'claude' in a terminal and log in again")
    token = oauth["accessToken"]
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "phone-deck",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)


def normalise_usage(raw):
    """Turn the API answer into {window: {used_percentage, resets_at}}."""
    limits = {}
    for key, win in raw.items():
        if isinstance(win, dict) and win.get("utilization") is not None:
            limits[key] = {"used_percentage": win["utilization"], "resets_at": win.get("resets_at")}
    for item in raw.get("limits") or []:  # per-model weekly windows (Fable) only appear in this list
        model = ((item.get("scope") or {}).get("model") or {}).get("display_name")
        if item.get("kind") == "weekly_scoped" and model and item.get("percent") is not None:
            limits["seven_day_" + model.lower()] = {"used_percentage": item["percent"], "resets_at": item.get("resets_at")}
    return limits


def usage_loop():
    global _live_usage
    last_error = None
    while True:
        try:
            limits = normalise_usage(fetch_claude_usage())
            _live_usage = {"saved_at": time.time(), "source": "live", "rate_limits": limits}
            if last_error is not None or not hasattr(usage_loop, "ok"):
                log(f"claude limits: live ({', '.join(limits) or 'no windows'})")
            usage_loop.ok, last_error = True, None
        except Exception as e:
            msg = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else str(e)
            if msg != last_error:
                log(f"claude limits: {msg}")
            last_error = msg
        time.sleep(USAGE_EVERY)


def claude_usage():
    """Live limits if we have them, otherwise whatever was last saved to usage.json."""
    if _live_usage:
        return dict(_live_usage, age_seconds=round(time.time() - _live_usage["saved_at"]))
    try:
        data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
        data["age_seconds"] = round(time.time() - data.get("saved_at", 0))
        return data
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- phone (adb)

def find_adb(cfg):
    return cfg.get("adb_path") or shutil.which("adb")


def adb(adb_path, serial, *args):
    return subprocess.run([adb_path, "-s", serial, *args], capture_output=True, text=True,
                          timeout=15, creationflags=NO_WINDOW)


def adb_devices(adb_path):
    out = subprocess.run([adb_path, "devices"], capture_output=True, text=True,
                         timeout=15, creationflags=NO_WINDOW).stdout
    return {line.split("\t")[0] for line in out.splitlines()[1:] if line.endswith("\tdevice")}


_phone_battery = {}  # serial -> last battery level written to the log


def keep_charge_cap(adb_path, serial):
    """Hold the phone's own charging limit at config's phone_charge_limit.

    The phone lives on the cable, and sitting at 100 % wears the battery out. This uses
    OnePlus/Oppo's "charging limit" switch; the phone's menu can move it, so it is checked
    again every few minutes. Other phones just ignore these settings.
    """
    cap = load_config().get("phone_charge_limit")
    if not isinstance(cap, int) or not 40 <= cap <= 100:
        return
    level_key, switch_key = "regular_charge_protection_open_power_level", "regular_charge_protection_switch_state"
    out = adb(adb_path, serial, "shell", f"settings get system {level_key}; settings get system {switch_key}; "
              "cmd battery get level").stdout.split()
    if out[:2] != [str(cap), "1"]:
        adb(adb_path, serial, "shell", f"settings put system {level_key} {cap}; settings put system {switch_key} 1")
        log(f"phone {serial}: charging limit set to {cap}% (was {' / '.join(out[:2]) or 'unknown'})")
    if len(out) == 3 and out[2].isdigit() and abs(int(out[2]) - _phone_battery.get(serial, -99)) >= 5:
        _phone_battery[serial] = int(out[2])
        log(f"phone {serial}: battery {out[2]}%")


def greet_phone(adb_path, serial, port, open_page):
    """Tunnel the port over USB, wake the screen and (first time) open the deck page."""
    adb(adb_path, serial, "reverse", f"tcp:{port}", f"tcp:{port}")
    adb(adb_path, serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb(adb_path, serial, "shell", "wm", "dismiss-keyguard")
    keep_charge_cap(adb_path, serial)
    if open_page:
        adb(adb_path, serial, "shell", "am", "start", "-a", "android.intent.action.VIEW",
            "-d", f"http://localhost:{port}/",
            # same application id each time, so Chrome reuses one tab instead of piling them up
            "--es", "com.android.browser.application_id", "phone.deck")
    # Browsers only go fullscreen after real input, so press a harmless key on the phone;
    # the page treats any key press as "go fullscreen".
    time.sleep(4 if open_page else 1)
    adb(adb_path, serial, "shell", "input", "keyevent", "KEYCODE_F12")
    log(f"phone {serial}: tunnel up, screen woken{', page opened' if open_page else ''}")


_mouse = None  # {"name": str, "pct": int, "charging": bool, "hours": int} from Logitech G HUB


def mouse_loop():
    """Ask G HUB's local service for the wireless mouse's battery once a minute."""
    global _mouse
    import websocket
    while True:
        found = None
        try:
            ws = websocket.create_connection("ws://127.0.0.1:9010", subprotocols=["json"], origin="file://", timeout=5)
            try:
                def call(path):
                    ws.send(json.dumps({"msgId": path, "verb": "GET", "path": path}))
                    for _ in range(30):
                        answer = json.loads(ws.recv())
                        if answer.get("msgId") == path:
                            return answer.get("payload") or {}
                    return {}
                for dev in call("/devices/list").get("deviceInfos", []):
                    if dev.get("deviceType") == "MOUSE" and (dev.get("capabilities") or {}).get("hasBatteryStatus"):
                        b = call(f"/battery/{dev['id']}/state")
                        if b.get("percentage") is not None:
                            found = {"name": dev.get("displayName") or "Mouse", "pct": round(b["percentage"]),
                                     "charging": bool(b.get("charging")), "hours": round(b.get("mileage") or 0)}
                            break
            finally:
                ws.close()
        except Exception:
            pass  # G HUB is not running, or the mouse is off
        _mouse = found
        time.sleep(60)


_last_nudge = 0.0


def nudge_fullscreen():
    """The page says it is not fullscreen (after a reload, say): press a key on the phone so it can enter it."""
    global _last_nudge
    if time.time() - _last_nudge < 8:
        return
    _last_nudge = time.time()

    def work():
        try:
            adb_path = find_adb(load_config())
            for serial in adb_devices(adb_path) if adb_path else ():
                adb(adb_path, serial, "shell", "input", "keyevent", "KEYCODE_F12")
        except Exception as e:
            log(f"fullscreen nudge: {e}")
    threading.Thread(target=work, daemon=True).start()


_history = {"cpu": [], "gpu": [], "ram": [], "fps": []}
_fps = None  # {"fps": int, "low": int, "app": str} while a Steam game is running


def find_presentmon(cfg):
    path = cfg.get("presentmon_path") or shutil.which("presentmon")
    if not path:
        hits = sorted(Path(os.environ.get("LOCALAPPDATA", "")).glob("Microsoft/WinGet/Packages/Intel.PresentMon.Console*/presentmon.exe"))
        path = str(hits[0]) if hits else None
    return path


def fps_reader(proc):
    """Read PresentMon's frame-by-frame output; once a second work out the frame rate of the game."""
    global _fps
    import collections
    import psutil
    is_game, frames, window, mark = {}, collections.deque(maxlen=4000), {}, time.time()
    cols = None
    for raw in proc.stdout:
        parts = raw.decode("utf-8", "replace").strip().split(",")
        if cols is None:
            if "msBetweenPresents" in parts:
                cols = (parts.index("Application"), parts.index("ProcessID"), parts.index("msBetweenPresents"))
            continue
        try:
            app, pid, ms = parts[cols[0]], int(parts[cols[1]]), float(parts[cols[2]])
        except (ValueError, IndexError):
            continue
        if pid not in is_game:  # a game is whatever runs out of a Steam library
            try:
                is_game[pid] = "steamapps" in psutil.Process(pid).exe().lower()
            except Exception:
                is_game[pid] = False
        if is_game[pid] and ms > 0:
            window.setdefault(app, []).append(ms)
        now = time.time()
        if now - mark >= 1:
            mark = now
            if window:
                app, times = max(window.items(), key=lambda kv: len(kv[1]))
                frames.extend(times)
                worst = sorted(frames)[-max(1, len(frames) // 100):]  # slowest 1% of recent frames
                _fps = {"fps": round(1000 * len(times) / sum(times)), "low": round(1000 * len(worst) / sum(worst)),
                        "app": app.rsplit(".", 1)[0]}
            else:
                _fps = None
            window = {}
    _fps = None


def fps_loop():
    """PresentMon only runs while Steam says a game is running, so it costs nothing the rest of the time."""
    global _fps
    proc = None
    while True:
        try:
            playing = bool(steam_reg("RunningAppID", 0))
            if playing and (proc is None or proc.poll() is not None):
                exe = find_presentmon(load_config())
                if exe:
                    proc = subprocess.Popen([exe, "--output_stdout", "--no_console_stats", "--v1_metrics", "--session_name", "phone-deck",
                                             "--stop_existing_session", "--no_track_input", "--no_track_gpu", "--no_track_display"],
                                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
                    threading.Thread(target=fps_reader, args=(proc,), daemon=True).start()
                    log("fps: reading frame rate")
            elif not playing and proc is not None:
                proc.terminate()
                proc, _fps = None, None
        except Exception as e:
            log(f"fps: {e}")
        time.sleep(3)


def history_loop():
    """A sample every two seconds, six minutes kept, for the graphs page."""
    while True:
        for key, value in (("cpu", cpu_percent()), ("gpu", _gpu["pct"] if _gpu else 0), ("ram", ram_percent()),
                           ("fps", _fps["fps"] if _fps else None)):
            _history[key] = (_history[key] + [value])[-180:]
        time.sleep(2)


def phone_loop(port):
    """Every few seconds: set up any newly attached phone; re-wake after PC sleep."""
    known, warned, last_tick, cap_checked = set(), False, time.time(), time.time()
    while True:
        try:
            adb_path = find_adb(load_config())
            if not adb_path:
                if not warned:
                    log("adb not found - phone wake/tunnel disabled until it is installed")
                    warned = True
            else:
                devices = adb_devices(adb_path)
                resumed = time.time() - last_tick > 30  # the PC was asleep
                for serial in devices:
                    if serial not in known:
                        greet_phone(adb_path, serial, port, open_page=True)
                    elif resumed:
                        greet_phone(adb_path, serial, port, open_page=False)
                    elif time.time() - cap_checked > 300:
                        keep_charge_cap(adb_path, serial)
                if time.time() - cap_checked > 300:
                    cap_checked = time.time()
                known = devices
        except Exception as e:  # never let the watcher die
            log(f"phone watcher: {e}")
        last_tick = time.time()
        time.sleep(5)


# ---------------------------------------------------------------- HTTP

def public_button(b):
    """What the phone needs to draw a button (never the action itself)."""
    out = {k: b.get(k) for k in ("id", "label", "icon", "color")}
    out["pinned"] = bool(b.get("pinned"))
    if "menu" in b:
        out["menu"] = [public_button(m) for m in b["menu"]]
    elif b.get("action", {}).get("type") in ("mixer", "games", "snippets", "hogs"):
        out["kind"] = b["action"]["type"]  # these open a screen on the phone instead"
    return out


def find_button(buttons, button_id):
    for b in buttons:
        if b.get("id") == button_id and "action" in b:
            return b
        hit = find_button(b.get("menu", []), button_id)
        if hit:
            return hit
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "PhoneDeck"

    def log_message(self, *args):  # pythonw has no stderr
        pass

    def _host_ok(self):
        # Refuse anything not addressed to localhost (blocks DNS-rebinding tricks).
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"localhost:{port}", f"127.0.0.1:{port}")

    def _send(self, code, body, ctype="application/json", cache="no-store"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        if self.path in ("/", "/index.html"):
            return self._send(200, INDEX_FILE.read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/state?fs=0":  # the phone's page is not fullscreen
            self.path = "/api/state"
            nudge_fullscreen()
        if self.path == "/api/state":
            cfg = load_config()
            return self._send(200, {
                "title": cfg.get("title", "Deck"),
                "columns": cfg.get("columns", 4),
                "buttons": [public_button(b) for b in cfg.get("buttons", [])],
                "page_version": int(INDEX_FILE.stat().st_mtime),
                "cpu": cpu_percent(),
                "ram": ram_percent(),
                "gpu": _gpu,
                "fps": _fps,
                "mouse": _mouse,
                "context": pc_context(cfg),
                "discord": _discord,
                "games": games_list(cfg),
                "snippets": public_snippets(),
                "agenda": agenda(),
                "dc": discord_state(),
                "agents": agents(),
                "notifications": notifications(),
                "claude": claude_usage(),
            })
        if self.path in ("/settings", "/settings.html"):
            return self._send(200, SETTINGS_FILE.read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/admin":  # the full configuration, for the settings app on the PC
            return self._send(200, {"config": load_config(), "snippets": load_snippets()})
        if self.path == "/api/voice":  # polled quickly during a call, so "who is talking" keeps up
            call = _dc["call"]
            return self._send(200, {"members": [{"id": m["id"], "speaking": m["speaking"], "muted": m["muted"],
                                                 "deaf": m["deaf"]} for m in call["members"].values()] if call else None})
        if self.path == "/api/history":
            return self._send(200, dict(_history, vram_gb=_gpu["vram_gb"] if _gpu else None, now=_fps, helper=bool(find_presentmon(load_config()))))
        if self.path == "/api/hogs":
            return self._send(200, hogs())
        m = re.fullmatch(r"/api/avatar/(\d+)/([A-Za-z0-9_]+)", self.path)
        if m:
            try:
                return self._send(200, avatar(m[1], m[2]), "image/png", cache="max-age=86400")
            except Exception:
                return self._send(404, {"error": "no avatar"})
        if self.path.startswith("/api/appicon/"):
            try:
                return self._send(200, app_icon(urllib.parse.unquote(self.path[13:])), "image/png", cache="max-age=86400")
            except Exception:
                return self._send(404, {"error": "no icon"})
        if self.path.startswith("/api/cover/") and self.path[11:].isdigit():
            cover = cover_file(self.path[11:])
            if cover:
                return self._send(200, cover.read_bytes(), "image/jpeg", cache="max-age=86400")
            return self._send(404, {"error": "no cover"})
        if self.path == "/api/mixer":
            try:
                return self._send(200, {"apps": mixer_list()})
            except Exception as e:
                return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        # The custom header can't be sent by another website's page without a CORS
        # preflight, which this server never answers - so only our own page can press.
        if not self._host_ok() or self.headers.get("X-Deck") != "1":
            return self._send(403, {"error": "forbidden"})
        if self.path not in ("/api/press", "/api/mixer", "/api/launch", "/api/snippet", "/api/admin", "/api/focus"):
            return self._send(404, {"error": "not found"})
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 262144)
            body = json.loads(self.rfile.read(length))
            button_id = body.get("id")
        except (ValueError, AttributeError):
            return self._send(400, {"error": "bad request"})
        if self.path == "/api/admin":  # saved from the settings app
            cfg, snippets = body.get("config"), body.get("snippets")
            if cfg is not None:
                if not isinstance(cfg, dict) or not isinstance(cfg.get("buttons"), list) or not isinstance(cfg.get("port"), int):
                    return self._send(400, {"error": "config is not valid"})
                CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            if snippets is not None:
                if not isinstance(snippets, list):
                    return self._send(400, {"error": "snippets are not valid"})
                save_snippets([{"id": str(i.get("id") or uuid.uuid4().hex[:8]), "label": str(i.get("label", ""))[:40],
                                "text": str(i.get("text", ""))[:2000]} for i in snippets if str(i.get("text", "")).strip()])
            return self._send(200, {"ok": True})
        if self.path == "/api/focus":  # bring a Claude session's window forward
            return self._send(200, {"ok": focus_agent(body.get("id"))})
        if self.path == "/api/launch":  # only games listed in config.json can be started
            appid = body.get("appid")
            if not any(g["appid"] == appid for g in load_config().get("games", [])):
                return self._send(404, {"error": "unknown game"})
            os.startfile(f"steam://rungameid/{int(appid)}")
            return self._send(200, {"ok": True})
        if self.path == "/api/snippet":
            items, what = load_snippets(), body.get("action")
            if what == "add" and str(body.get("text", "")).strip():
                items.append({"id": uuid.uuid4().hex[:8], "label": str(body.get("label", "")).strip()[:40] or "Snippet",
                              "text": str(body["text"])[:2000]})
                save_snippets(items)
            elif what == "delete":
                save_snippets([i for i in items if i["id"] != body.get("id")])
            elif what == "type":
                hit = next((i for i in items if i["id"] == body.get("id")), None)
                if not hit:
                    return self._send(404, {"error": "unknown snippet"})
                type_text(hit["text"])
            else:
                return self._send(400, {"error": "bad request"})
            return self._send(200, {"ok": True, "snippets": public_snippets()})
        if self.path == "/api/mixer":
            try:
                volume = body.get("volume")
                if volume is not None:
                    volume = max(0, min(100, float(volume)))
                muted = body.get("muted")
                found = mixer_set(str(body.get("name", "")), volume, None if muted is None else bool(muted))
                return self._send(200 if found else 404, {"ok": found})
            except Exception as e:
                return self._send(500, {"error": str(e)})
        # Only actions written in config.json can run; the phone just names one.
        button = find_button(load_config().get("buttons", []), button_id)
        if not button:
            return self._send(404, {"error": "unknown button"})
        try:
            run_action(button["action"])
        except Exception as e:
            log(f"button '{button_id}' failed: {e}")
            return self._send(500, {"error": str(e)})
        self._send(200, {"ok": True})


def main():
    port = load_config().get("port", 8765)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=phone_loop, args=(port,), daemon=True).start()
    threading.Thread(target=gpu_loop, daemon=True).start()
    threading.Thread(target=history_loop, daemon=True).start()
    threading.Thread(target=mouse_loop, daemon=True).start()
    threading.Thread(target=fps_loop, daemon=True).start()
    threading.Thread(target=usage_loop, daemon=True).start()
    threading.Thread(target=calendar_loop, daemon=True).start()
    threading.Thread(target=toast_loop, daemon=True).start()
    if websocket is not None:
        threading.Thread(target=discord_rpc_loop, daemon=True).start()
    if AudioUtilities is not None:
        threading.Thread(target=audio_loop, daemon=True).start()
        threading.Thread(target=discord_loop, daemon=True).start()
    log(f"deck running at http://localhost:{port}/")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
