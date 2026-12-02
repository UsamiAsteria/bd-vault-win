#!/usr/bin/env python3
"""BD-VAULT Windows 原生桌面窗口启动器（Edge WebView2 无黑框独立窗口版）。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import multiprocessing
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

APP_VERSION = "1.1.0"
APP_MUTEX_NAME = r"Local\BDVaultDesktopAppMutex"
WINDOW_TITLE = "BD-VAULT · Windows 蓝光冷备控制台"
_IS_FROZEN = bool(getattr(sys, "frozen", False))
_BASE_DIR = Path(sys.executable).resolve().parent if _IS_FROZEN else Path(__file__).resolve().parent
_APP_ROOT = _BASE_DIR if _IS_FROZEN else _BASE_DIR.parent
_MEIPASS = Path(getattr(sys, "_MEIPASS", str(_BASE_DIR)))
_APP_MUTEX_HANDLE = None


def _default_state_dir() -> Path:
    env_override = os.environ.get("BDVAULT_STATE_ROOT", "").strip()
    if env_override:
        return Path(env_override)
    local_state = _APP_ROOT / "state"
    if not _IS_FROZEN:
        return local_state
    if (_APP_ROOT / "portable.flag").is_file() or (local_state / "settings.json").is_file():
        try:
            local_state.mkdir(parents=True, exist_ok=True)
            probe = local_state / f".write_test_{os.getpid()}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return local_state
        except OSError:
            pass
    base = Path(os.environ.get("LOCALAPPDATA") or str(Path.home()))
    return base / "BD-VAULT" / "state"


def _setup_stdio_for_windowed() -> None:
    """无控制台窗口 (--noconsole) 模式下将 stdout/stderr 重定向至日志文件，防止 print 崩溃。"""
    state_dir = _default_state_dir()
    os.environ.setdefault("BDVAULT_STATE_ROOT", str(state_dir))
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_dir = state_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fp = (log_dir / "app_window.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fp
        if sys.stderr is None:
            sys.stderr = fp
    except Exception:
        devnull = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = devnull
        if sys.stderr is None:
            sys.stderr = devnull


def _enable_high_dpi() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


_setup_stdio_for_windowed()
if not _IS_FROZEN and str(_BASE_DIR) not in sys.path:
    sys.path.insert(0, str(_BASE_DIR))

import server  # noqa: E402


def _resolve_icon_path() -> Path | None:
    for cand in (_APP_ROOT / "bdvault.ico", _MEIPASS / "bdvault.ico", _BASE_DIR / "bdvault.ico"):
        if cand.is_file():
            return cand
    return None


def _is_port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _activate_existing_window() -> bool:
    """若已有原生窗口实例打开，将其恢复并置顶激活。"""
    if os.name != "nt":
        return False
    try:
        u32 = ctypes.windll.user32
        hwnd = u32.FindWindowW(None, WINDOW_TITLE)
        if hwnd:
            if u32.IsIconic(hwnd):
                u32.ShowWindow(hwnd, 9)  # SW_RESTORE
            else:
                u32.ShowWindow(hwnd, 5)  # SW_SHOW
            u32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        pass
    return False


def _apply_win11_dark_frame_and_icon() -> None:
    """启用 Windows 11 原生纯黑沉浸式标题栏并挂载蓝光窗口图标。"""
    if os.name != "nt":
        return
    try:
        u32 = ctypes.windll.user32
        dwm = ctypes.windll.dwmapi
        hwnd = 0
        for _ in range(25):
            hwnd = u32.FindWindowW(None, WINDOW_TITLE)
            if hwnd:
                break
            time.sleep(0.1)
        if not hwnd:
            return
        dark = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 20, ctypes.byref(dark), 4)
        cap_color = ctypes.c_int(0x000A0A0A)  # COLORREF BGR #0A0A0A
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 35, ctypes.byref(cap_color), 4)
        txt_color = ctypes.c_int(0x00FFFFFF)
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 36, ctypes.byref(txt_color), 4)

        ico = _resolve_icon_path()
        if ico:
            u32.LoadImageW.restype = wintypes.HANDLE
            for sz, wparam in ((16, 0), (32, 1)):
                hicon = u32.LoadImageW(None, str(ico), 1, sz, sz, 0x0010)
                if hicon:
                    u32.SendMessageW(wintypes.HWND(hwnd), 0x0080, wparam, hicon)
    except Exception:
        pass


def _reclaim_headless_or_ghost_server(host: str, port: int) -> bool:
    """若端口被后台/其他虚拟桌面的无窗口残留进程占用且无运行中任务，安全回收它。"""
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/jobs", timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        jobs = data.get("jobs") or []
        busy = any(
            j.get("status") == "running" and not str(j.get("id", "")).startswith("external_")
            for j in jobs
        )
        if busy:
            return False
    except Exception:
        pass
    if os.name == "nt":
        my_pid = os.getpid()
        subprocess.run(
            ["taskkill", "/F", "/FI", f"PID ne {my_pid}", "/IM", "BD-VAULT.exe"],
            creationflags=0x08000000,
            capture_output=True,
        )
        for _ in range(15):
            if not _is_port_open(host, port, 0.2):
                return True
            time.sleep(0.15)
    return not _is_port_open(host, port, 0.2)


def _pick_unlocked_webview_dir() -> Path:
    """选择未被占用的 WebView2 数据目录，彻底杜绝 HRESULT 0x800700AA 黑屏。"""
    local_app = Path(os.environ.get("LOCALAPPDATA") or str(server.STATE_ROOT))
    base = local_app / "BD-VAULT"
    primary = base / "webview2_profile"
    primary.mkdir(parents=True, exist_ok=True)
    lock_file = primary / "EBWebView" / "lockfile"
    if lock_file.exists():
        try:
            lock_file.unlink()
        except OSError:
            fallback = base / f"webview2_profile_{os.getpid()}"
            fallback.mkdir(parents=True, exist_ok=True)
            return fallback
    return primary


def _has_running_internal_job() -> bool:
    try:
        with server._LOCK:
            return any(j.get("status") == "running" for j in server._JOBS.values())
    except Exception:
        return False


def _show_error_box(msg: str) -> None:
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(None, msg, f"{WINDOW_TITLE} - 启动错误", 0x00000010)
            return
        except Exception:
            pass
    print(msg, file=sys.stderr, flush=True)


def _on_window_closing() -> bool:
    if not _has_running_internal_job():
        return True
    if os.name == "nt":
        try:
            u32 = ctypes.windll.user32
            hwnd = u32.FindWindowW(None, WINDOW_TITLE)
            ans = u32.MessageBoxW(
                wintypes.HWND(hwnd) if hwnd else None,
                "当前仍有后台刻录、全盘校验或打包任务正在运行，关闭窗口将停止后台任务。\n\n确认仍要退出 BD-VAULT 吗？",
                WINDOW_TITLE,
                0x00000134,
            )
            return ans == 6
        except Exception:
            return True
    return True


def main() -> int:
    global _APP_MUTEX_HANDLE
    multiprocessing.freeze_support()
    if os.name == "nt" and _APP_MUTEX_HANDLE is None:
        try:
            _APP_MUTEX_HANDLE = ctypes.windll.kernel32.CreateMutexW(None, False, APP_MUTEX_NAME)
        except Exception:
            pass
    host = server.HOST
    port = server.PORT
    url = f"http://{host}:{port}/"
    headless = (
        "--headless" in sys.argv
        or os.environ.get("BDVAULT_HEADLESS", "").strip().lower() in ("1", "true", "yes")
    )

    if headless:
        if _is_port_open(host, port):
            return 0
        server.main()
        return 0

    try:
        need_start_server = True
        if _is_port_open(host, port):
            if _activate_existing_window():
                return 0
            need_start_server = _reclaim_headless_or_ghost_server(host, port)

        if need_start_server:
            srv_thread = threading.Thread(target=server.main, name="bdvault-http", daemon=True)
            srv_thread.start()
            for _ in range(40):
                if _is_port_open(host, port, 0.25):
                    break
                time.sleep(0.2)
            else:
                raise RuntimeError(f"本地后台服务未能在预期时间内监听 {url}")

        import webview

        wv_dir = _pick_unlocked_webview_dir()
        ico = _resolve_icon_path()
        win = webview.create_window(
            WINDOW_TITLE,
            url,
            width=1480,
            height=920,
            min_size=(980, 640),
            background_color="#000000",
            text_select=True,
        )
        win.events.shown += lambda: threading.Thread(
            target=_apply_win11_dark_frame_and_icon, daemon=True
        ).start()
        win.events.loaded += lambda: print(f"[BD-VAULT] WebView2 UI loaded OK: {url}", flush=True)
        win.events.closing += _on_window_closing
        webview.start(
            gui="edgechromium",
            private_mode=False,
            storage_path=str(wv_dir),
            icon=str(ico) if ico else None,
        )
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, file=sys.stderr, flush=True)
        _show_error_box(f"BD-VAULT 启动异常：\n\n{err[-1200:]}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
