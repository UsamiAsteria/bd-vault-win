"""BD-VAULT Windows native platform helpers (zero third-party dependencies).

Provides memory inspection, local drive discovery, tool lookup, ImgBurn process
safety detection, per-drive process locks, IMAPI2 optical drive probing with
short TTL caching, safe tray ejection, and Explorer integration.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, Iterator, List, Optional

IS_WINDOWS: bool = os.name == "nt"
CREATE_NO_WINDOW: int = 0x08000000 if IS_WINDOWS else 0

PROJECT_ROOT: Path = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(os.path.abspath(__file__)).parent.parent
)
TOOLS_DIR: Path = PROJECT_ROOT / "tools"


def resolve_state_root(app_root: Optional[Path] = None) -> Path:
    """Resolve writable runtime state directory (supports Installed & Portable modes)."""
    env_override = os.environ.get("BDVAULT_STATE_ROOT", "").strip()
    if env_override:
        return Path(env_override)
    root = app_root or PROJECT_ROOT
    local_state = root / "state"
    if not getattr(sys, "frozen", False):
        return local_state
    if (root / "portable.flag").is_file() or (local_state / "settings.json").is_file():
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

# Win32 GetDriveTypeW constants
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
DRIVE_CDROM = 5

# Win32 SetThreadErrorMode constants
SEM_FAILCRITICALERRORS = 0x0001
SEM_NOOPENFILEERRORBOX = 0x8000

# IMAPI2 IMAPI_MEDIA_PHYSICAL_TYPE mapping
_IMAPI_MEDIA_TYPES: Dict[int, str] = {
    0: "无光盘",
    1: "CD-ROM",
    2: "CD-R",
    3: "CD-RW",
    4: "DVD-ROM",
    5: "DVD-RAM",
    6: "DVD+R",
    7: "DVD+RW",
    8: "DVD+R DL",
    9: "DVD-R",
    10: "DVD-RW",
    11: "DVD-R DL",
    12: "Disk",
    13: "DVD+RW DL",
    14: "HD DVD-ROM",
    15: "HD DVD-R",
    16: "HD DVD-RAM",
    17: "BD-ROM",
    18: "BD-R",
    19: "BD-RE",
}

# IMAPI2 IMAPI_FORMAT2_DATA_MEDIA_STATE bitmask flags
_STATE_BLANK = 0x0002
_STATE_APPENDABLE = 0x0004
_STATE_WRITE_PROTECTED = 0x2000
_STATE_FINALIZED = 0x4000


def human_bytes(n: int) -> str:
    """Format a byte count into a human-readable IEC unit string."""
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    v = float(max(0, int(n)))
    for u in units:
        if v < 1024.0 or u == units[-1]:
            return f"{v:.2f} {u}"
        v /= 1024.0
    return f"{n} B"


def normalize_drive(device: str) -> str:
    """Normalize Windows drive input ('e', 'E:', 'E:\\', '\\\\.\\E:') -> 'E:'."""
    if not isinstance(device, str):
        raise ValueError(f"非法 Windows 盘符: {device!r}")
    s = device.strip()
    if s.startswith("\\\\.\\") or s.startswith("//./"):
        s = s[4:]
    s = s.rstrip("\\/").rstrip(":")
    if len(s) != 1 or not ("a" <= s.lower() <= "z"):
        raise ValueError(f"非法 Windows 盘符: {device!r}")
    return f"{s.upper()}:"


@contextlib.contextmanager
def _suppress_win_error_dialogs() -> Iterator[None]:
    """Suppress Windows 'Insert disk' modal error dialogs for this thread."""
    if not IS_WINDOWS:
        yield
        return
    old_mode = wintypes.DWORD(0)
    k32 = ctypes.windll.kernel32
    changed = False
    try:
        changed = bool(
            k32.SetThreadErrorMode(
                wintypes.DWORD(SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX),
                ctypes.byref(old_mode),
            )
        )
    except Exception:
        changed = False
    try:
        yield
    finally:
        if changed:
            try:
                k32.SetThreadErrorMode(old_mode, None)
            except Exception:
                pass


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def get_memory_info() -> Dict:
    """Return physical memory stats via Win32 GlobalMemoryStatusEx."""
    if not IS_WINDOWS:
        return {"total": 0, "avail": 0, "used": 0, "pct": 0.0}
    stat = _MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        return {"total": 0, "avail": 0, "used": 0, "pct": 0.0}
    total = int(stat.ullTotalPhys)
    avail = int(stat.ullAvailPhys)
    used = max(0, total - avail)
    pct = round((used / total) * 100.0, 1) if total > 0 else 0.0
    return {"total": total, "avail": avail, "used": used, "pct": pct}


def _list_drives_by_type(allowed_types: tuple[int, ...]) -> List[str]:
    """Enumerate logical drive roots (e.g. 'C:\\') matching Win32 drive types."""
    if not IS_WINDOWS:
        return []
    k32 = ctypes.windll.kernel32
    buf = ctypes.create_unicode_buffer(512)
    length = int(k32.GetLogicalDriveStringsW(len(buf), buf))
    if length <= 0:
        return []
    raw_str = "".join(buf[:length])
    roots = [item for item in raw_str.split("\x00") if item]
    matched: List[str] = []
    for root in roots:
        dtype = int(k32.GetDriveTypeW(ctypes.c_wchar_p(root)))
        if dtype in allowed_types:
            matched.append(root)
    return matched


def list_local_drives() -> List[Dict]:
    """List fixed, removable, and network drives (excluding CD-ROM/optical)."""
    roots = _list_drives_by_type((DRIVE_FIXED, DRIVE_REMOVABLE, DRIVE_REMOTE))
    result: List[Dict] = []
    with _suppress_win_error_dialogs():
        for root in roots:
            try:
                usage = shutil.disk_usage(root)
            except OSError:
                continue
            free_b = int(usage.free)
            total_b = int(usage.total)
            result.append(
                {
                    "name": root,
                    "rel": root,
                    "is_dir": True,
                    "size": 0,
                    "size_human": f"可用 {human_bytes(free_b)} / 共 {human_bytes(total_b)}",
                    "free_bytes": free_b,
                    "total_bytes": total_b,
                }
            )
    return result


def find_tool(name: str) -> Optional[str]:
    """Locate an external CLI/tool binary, prioritizing project tools/ directory."""
    key = (name or "").strip().lower()
    if not key:
        return None
    local_app = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else None

    candidates: List[Path] = []
    which_names: List[str] = []
    rglob_spec: Optional[tuple[Path, str]] = None

    if key == "imgburn":
        candidates = [
            TOOLS_DIR / "imgburn" / "ImgBurn.exe",
            TOOLS_DIR / "ImgBurn.exe",
            Path(r"C:\Program Files (x86)\ImgBurn\ImgBurn.exe"),
            Path(r"C:\Program Files\ImgBurn\ImgBurn.exe"),
        ]
        which_names = ["ImgBurn.exe", "ImgBurn"]
    elif key == "par2":
        candidates = [TOOLS_DIR / "par2" / "par2.exe", TOOLS_DIR / "par2.exe"]
        rglob_spec = (TOOLS_DIR / "par2", "par2.exe")
        which_names = ["par2.exe", "par2"]
    elif key == "par2j64":
        candidates = [
            TOOLS_DIR / "par2j64" / "par2j64.exe",
            TOOLS_DIR / "MultiPar" / "par2j64.exe",
            TOOLS_DIR / "par2" / "par2j64.exe",
        ]
        if local_app:
            candidates.append(local_app / "MultiPar" / "par2j64.exe")
        candidates.extend([
            Path(r"C:\Program Files (x86)\MultiPar\par2j64.exe"),
            Path(r"C:\Program Files\MultiPar\par2j64.exe"),
        ])
        which_names = ["par2j64.exe", "par2j64"]
    elif key == "dvdisaster":
        candidates = [
            TOOLS_DIR / "dvdisaster" / "dvdisaster-v0.79.10-pl6-win64-portable-cli-only" / "dvdisaster.exe",
            TOOLS_DIR / "dvdisaster" / "dvdisaster.exe",
            Path(r"C:\Program Files\dvdisaster\dvdisaster.exe"),
            Path(r"C:\Program Files (x86)\dvdisaster\dvdisaster.exe"),
        ]
        rglob_spec = (TOOLS_DIR / "dvdisaster", "dvdisaster.exe")
        which_names = ["dvdisaster.exe", "dvdisaster"]
    elif key == "7z":
        candidates = [
            TOOLS_DIR / "7z" / "7z.exe",
            TOOLS_DIR / "7-Zip" / "7z.exe",
            Path(r"C:\Program Files\7-Zip\7z.exe"),
            Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
        ]
        which_names = ["7z.exe", "7z"]
    elif key == "tar":
        candidates = [TOOLS_DIR / "tar" / "tar.exe"]
        which_names = ["tar.exe", "tar"]
    else:
        candidates = [TOOLS_DIR / key, TOOLS_DIR / f"{key}.exe"]
        which_names = [key, f"{key}.exe"]

    for cand in candidates:
        if cand.is_file():
            return os.path.abspath(str(cand))
    if rglob_spec and rglob_spec[0].is_dir():
        for match in sorted(rglob_spec[0].rglob(rglob_spec[1])):
            if match.is_file():
                return os.path.abspath(str(match))
    for wn in which_names:
        found = shutil.which(wn)
        if found:
            return os.path.abspath(found)
    if key == "tar":
        sys_tar = Path(r"C:\Windows\System32\tar.exe")
        if sys_tar.is_file():
            return str(sys_tar)
    return None


_TH32CS_SNAPPROCESS = 0x00000002


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _is_imgburn_running_toolhelp() -> bool:
    """Fast (<1ms) zero-subprocess process scan via Win32 CreateToolhelp32Snapshot."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap in (None, 0, invalid_handle):
        raise OSError(f"CreateToolhelp32Snapshot failed (WinError {ctypes.get_last_error()})")

    entry = _PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
    try:
        if not k32.Process32FirstW(snap, ctypes.byref(entry)):
            raise OSError(f"Process32FirstW failed (WinError {ctypes.get_last_error()})")
        while True:
            if entry.szExeFile.lower() == "imgburn.exe":
                return True
            if not k32.Process32NextW(snap, ctypes.byref(entry)):
                return False
    finally:
        k32.CloseHandle(snap)


def _is_imgburn_running_tasklist() -> bool:
    """Fallback check via tasklist; fail-closed (returns True) on timeout/error."""
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq ImgBurn.exe", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode != 0:
            return True
        for line in (r.stdout or "").splitlines():
            if line.strip().lower().startswith("imgburn.exe"):
                return True
        return False
    except Exception:
        return True


def is_imgburn_running() -> bool:
    """Return True if ImgBurn.exe is running (fail-closed on any detection error)."""
    if not IS_WINDOWS:
        return False
    try:
        return _is_imgburn_running_toolhelp()
    except Exception:
        return _is_imgburn_running_tasklist()


_LOCK_GUARD = threading.Lock()
_DRIVE_LOCKS: Dict[str, threading.Lock] = {}

_PROBE_CACHE_TTL: float = 2.0
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: Dict[str, tuple[float, Dict]] = {}
_MODEL_CACHE: Dict[str, str] = {}


def _get_drive_lock(device: str) -> threading.Lock:
    dev = normalize_drive(device)
    with _LOCK_GUARD:
        lock = _DRIVE_LOCKS.get(dev)
        if lock is None:
            lock = threading.Lock()
            _DRIVE_LOCKS[dev] = lock
        return lock


def _invalidate_probe_cache(device: str) -> None:
    try:
        dev = normalize_drive(device)
    except ValueError:
        return
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.pop(dev, None)


def is_device_locked(device: str) -> bool:
    """Return True if the process-level burn lock for this drive is held."""
    return _get_drive_lock(device).locked()


def acquire_device_lock(device: str) -> bool:
    """Acquire non-blocking process-level exclusive lock for optical drive."""
    ok = _get_drive_lock(device).acquire(blocking=False)
    if ok:
        _invalidate_probe_cache(device)
    return ok


def release_device_lock(device: str) -> None:
    """Release process-level exclusive lock for optical drive if held."""
    lock = _get_drive_lock(device)
    try:
        lock.release()
    except RuntimeError:
        pass
    _invalidate_probe_cache(device)


def _list_cdrom_drive_letters() -> List[str]:
    """Return sorted optical drive letters like ['E:'] via Win32 (zero SCSI I/O)."""
    roots = _list_drives_by_type((DRIVE_CDROM,))
    return sorted(normalize_drive(r) for r in roots)


def _read_cdrom_models_from_registry() -> List[str]:
    """Read optical drive FriendlyName(s) passively from HKLM (zero hardware I/O)."""
    if not IS_WINDOWS:
        return []
    models: List[str] = []
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\cdrom\Enum"
        ) as ek:
            count = int(winreg.QueryValueEx(ek, "Count")[0])
            inst_ids = [str(winreg.QueryValueEx(ek, str(i))[0]) for i in range(count)]
        for inst_id in inst_ids:
            try:
                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Enum\{inst_id}"
                ) as dk:
                    for val_name in ("FriendlyName", "DeviceDesc"):
                        try:
                            val = str(winreg.QueryValueEx(dk, val_name)[0]).strip()
                            if val:
                                models.append(val.split(";")[-1].strip())
                                break
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:
        pass
    return models


def _get_cached_or_registry_model(dev: str) -> str:
    with _PROBE_CACHE_LOCK:
        cached = _MODEL_CACHE.get(dev)
    if cached:
        return cached
    reg_models = _read_cdrom_models_from_registry()
    if reg_models:
        letters = _list_cdrom_drive_letters()
        idx = letters.index(dev) if dev in letters else 0
        if 0 <= idx < len(reg_models):
            return reg_models[idx]
        return reg_models[0]
    return f"Optical Drive ({dev})"


def _get_volume_label_safe(dev: str) -> tuple[bool, str]:
    """Check if optical drive has a readable filesystem volume without modal dialogs."""
    if not IS_WINDOWS:
        return False, ""
    root = f"{dev}\\"
    vol_buf = ctypes.create_unicode_buffer(261)
    fs_buf = ctypes.create_unicode_buffer(261)
    serial = wintypes.DWORD(0)
    max_comp = wintypes.DWORD(0)
    fs_flags = wintypes.DWORD(0)
    with _suppress_win_error_dialogs():
        ok = bool(
            ctypes.windll.kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(root),
                vol_buf,
                len(vol_buf),
                ctypes.byref(serial),
                ctypes.byref(max_comp),
                ctypes.byref(fs_flags),
                fs_buf,
                len(fs_buf),
            )
        )
    if not ok:
        return False, ""
    label = (vol_buf.value or "").strip() or root
    return True, label


_IMAPI2_PROBE_PS = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'Stop'
$target = $env:BDV_TARGET_DRIVE.Trim().TrimEnd('\') + '\'
$res = @{
  found = $false; model = ''; has_media = $false; media_type = 0;
  media_status = 0; heur_blank = $false; phys_blank = $false;
  free_sectors = [int64]0; total_sectors = [int64]0; err = ''
}
try {
  $dm = New-Object -ComObject IMAPI2.MsftDiscMaster2
  foreach ($id in $dm) {
    $rec = New-Object -ComObject IMAPI2.MsftDiscRecorder2
    $rec.InitializeDiscRecorder($id)
    $paths = @($rec.VolumePathNames)
    $hit = $false
    foreach ($p in $paths) {
      if ($p -and ($p.Trim().TrimEnd('\') + '\').ToUpper() -eq $target.ToUpper()) {
        $hit = $true; break
      }
    }
    if (-not $hit) { continue }
    $res.found = $true
    $res.model = ("$($rec.VendorId) $($rec.ProductId)").Trim()
    $fmt = New-Object -ComObject IMAPI2.MsftDiscFormat2Data
    $fmt.Recorder = $rec
    try { $res.media_type = [int]$fmt.CurrentPhysicalMediaType } catch { $res.err = $_.Exception.Message }
    if ($res.media_type -gt 0) {
      $res.has_media = $true
      try { $res.media_status = [int]$fmt.CurrentMediaStatus } catch {}
      try { $res.heur_blank = [bool]$fmt.MediaHeuristicallyBlank } catch {}
      try { $res.phys_blank = [bool]$fmt.MediaPhysicallyBlank } catch {}
      try { $res.free_sectors = [int64]$fmt.FreeSectorsOnMedia } catch {}
      try { $res.total_sectors = [int64]$fmt.TotalSectorsOnMedia } catch {}
    }
    break
  }
} catch {
  $res.err = $_.Exception.Message
}
Write-Output ("__IMAPI_JSON__:" + ($res | ConvertTo-Json -Compress))
"""


def _probe_imapi2_drive(dev: str) -> Dict:
    """Query IMAPI2 via one lightweight PowerShell invocation (call ONLY when idle)."""
    env = os.environ.copy()
    env["BDV_TARGET_DRIVE"] = f"{dev}\\"
    r = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            _IMAPI2_PROBE_PS,
        ],
        capture_output=True,
        text=True,
        timeout=15,
        errors="replace",
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )
    for line in (r.stdout or "").splitlines():
        if line.startswith("__IMAPI_JSON__:"):
            return json.loads(line[len("__IMAPI_JSON__:"):])
    err_msg = (r.stderr or r.stdout or f"exit={r.returncode}").strip()[:400]
    return {"found": False, "err": err_msg}


def _format_media_type(mtype_int: int, total_bytes: int) -> str:
    base = _IMAPI_MEDIA_TYPES.get(mtype_int, f"未知介质({mtype_int})")
    if mtype_int == 18 and total_bytes > 0:
        if total_bytes > 60_000_000_000:
            return "BD-R XL"
        if total_bytes > 30_000_000_000:
            return "BD-R DL"
    return base


def probe_optical_drive(
    device: str,
    allow_when_locked: bool = False,
    force_refresh: bool = False,
) -> Dict:
    """Probe optical drive safely. Never touches hardware if ImgBurn or lock is active."""
    dev = normalize_drive(device)
    imgburn_active = is_imgburn_running()
    locked = is_device_locked(dev)

    # Highest-priority safety guard: NEVER touch optical hardware while burning or verifying!
    if imgburn_active:
        return {
            "device": dev,
            "name": dev[0],
            "model": _get_cached_or_registry_model(dev),
            "has_media": True,
            "media_type": "BD-R (刻录中)",
            "disc_status": "burning",
            "is_blank": False,
            "free_bytes": 0,
            "free_human": "0 B",
            "mounted": False,
            "mount_label": "",
            "raw_summary": "ImgBurn.exe 正在运行，已跳过硬件探测以保护正在刻录的光盘",
        }

    ver = get_live_verify_telemetry()
    if ver and ver.get("dest", "").upper() == dev.upper():
        return {
            "device": dev,
            "name": dev[0],
            "model": _get_cached_or_registry_model(dev),
            "has_media": True,
            "media_type": "BD-ROM (读盘校验中)",
            "disc_status": "verifying",
            "is_blank": False,
            "free_bytes": 0,
            "free_human": "0 B",
            "mounted": True,
            "mount_label": f"{dev}\\",
            "raw_summary": "正在进行全盘 SHA256 读盘校验，跳过 IMAPI2 探测以保护读取稳定性",
            "telemetry": {k: v for k, v in ver.items() if k != "logs"},
        }

    if locked and not allow_when_locked:
        return {
            "device": dev,
            "name": dev[0],
            "model": _get_cached_or_registry_model(dev),
            "has_media": True,
            "media_type": "刻录/校验中",
            "disc_status": "burning",
            "is_blank": False,
            "free_bytes": 0,
            "free_human": "0 B",
            "mounted": False,
            "mount_label": "",
            "raw_summary": "光驱已被当前进程刻录锁占用，跳过硬件探测",
        }

    now = time.monotonic()
    if not force_refresh and not allow_when_locked:
        with _PROBE_CACHE_LOCK:
            entry = _PROBE_CACHE.get(dev)
            if entry and (now - entry[0]) <= _PROBE_CACHE_TTL:
                return dict(entry[1])

    model = _get_cached_or_registry_model(dev)
    info: Dict = {
        "device": dev,
        "name": dev[0],
        "model": model,
        "has_media": False,
        "media_type": "无光盘",
        "disc_status": "no_media",
        "is_blank": False,
        "free_bytes": 0,
        "free_human": "0 B",
        "mounted": False,
        "mount_label": "",
        "raw_summary": "",
    }
    try:
        raw = _probe_imapi2_drive(dev)
        if raw.get("model"):
            model = str(raw["model"]).strip()
            info["model"] = model
            with _PROBE_CACHE_LOCK:
                _MODEL_CACHE[dev] = model

        mtype_int = int(raw.get("media_type") or 0)
        mstatus = int(raw.get("media_status") or 0)
        free_sec = max(0, int(raw.get("free_sectors") or 0))
        total_sec = max(0, int(raw.get("total_sectors") or 0))
        free_b = free_sec * 2048
        total_b = total_sec * 2048
        has_media = bool(raw.get("has_media")) or mtype_int > 0 or total_b > 0

        mounted, mount_label = _get_volume_label_safe(dev)
        if mounted and not has_media:
            has_media = True

        if has_media:
            is_blank = bool(
                raw.get("heur_blank")
                or raw.get("phys_blank")
                or (mstatus & _STATE_BLANK)
            )
            if is_blank and (free_b == 0 or mtype_int in (18, 19)) and total_b > free_b:
                free_b = total_b
            if is_blank:
                status = "blank"
            elif mstatus & _STATE_APPENDABLE:
                status = "appendable"
            elif (mstatus & (_STATE_FINALIZED | _STATE_WRITE_PROTECTED)) or mtype_int in (1, 4, 14, 17):
                status = "complete"
            elif free_b > 0:
                status = "appendable"
            else:
                status = "complete"
            info.update({
                "has_media": True,
                "media_type": _format_media_type(mtype_int, total_b) if mtype_int > 0 else "光盘介质",
                "disc_status": status,
                "is_blank": is_blank,
                "free_bytes": free_b,
                "free_human": human_bytes(free_b) if free_b > 0 else "0 B",
                "mounted": bool(mounted and not is_blank),
                "mount_label": mount_label if (mounted and not is_blank) else "",
            })
        info["raw_summary"] = (
            f"IMAPI2 found={raw.get('found')} type={mtype_int} status=0x{mstatus:x} "
            f"free={free_sec} total={total_sec}"
            + (f" err={raw.get('err')}" if raw.get("err") else "")
        )
    except Exception as exc:
        info["raw_summary"] = f"IMAPI2 探测异常: {exc}"

    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[dev] = (time.monotonic(), dict(info))
    return info


def list_optical_drives() -> List[Dict]:
    """Enumerate all Windows CD/DVD/BD optical drives and probe each safely."""
    letters = _list_cdrom_drive_letters()
    return [probe_optical_drive(dev) for dev in letters]


_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ_WRITE = 0x00000001 | 0x00000002
_OPEN_EXISTING = 3
_FSCTL_LOCK_VOLUME = 0x00090018
_FSCTL_DISMOUNT_VOLUME = 0x00090020
_IOCTL_STORAGE_MEDIA_REMOVAL = 0x002D4804
_IOCTL_STORAGE_EJECT_MEDIA = 0x002D4808


def eject_drive(device: str, allow_when_locked: bool = False) -> Dict:
    """Safely eject optical tray via DeviceIoControl (refuses if burning/locked)."""
    dev = normalize_drive(device)
    if is_imgburn_running() or ((not allow_when_locked) and is_device_locked(dev)):
        raise RuntimeError(f"光驱 {dev} 正在刻录中，禁止弹盘！")
    if not IS_WINDOWS:
        raise RuntimeError("eject_drive 仅支持 Windows 平台")

    _invalidate_probe_cache(dev)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    raw_path = f"\\\\.\\{dev}"
    handle = k32.CreateFileW(
        raw_path, _GENERIC_READ | _GENERIC_WRITE, _FILE_SHARE_READ_WRITE,
        None, _OPEN_EXISTING, 0, None,
    )
    if handle in (None, 0, invalid_handle):
        handle = k32.CreateFileW(
            raw_path, _GENERIC_READ, _FILE_SHARE_READ_WRITE,
            None, _OPEN_EXISTING, 0, None,
        )
    if handle in (None, 0, invalid_handle):
        err = ctypes.get_last_error()
        raise RuntimeError(f"无法打开光驱设备 {dev} 进行弹盘 (WinError {err})")

    returned = wintypes.DWORD(0)
    try:
        k32.DeviceIoControl(handle, _FSCTL_LOCK_VOLUME, None, 0, None, 0, ctypes.byref(returned), None)
        k32.DeviceIoControl(handle, _FSCTL_DISMOUNT_VOLUME, None, 0, None, 0, ctypes.byref(returned), None)
        prevent_off = ctypes.c_byte(0)
        k32.DeviceIoControl(
            handle, _IOCTL_STORAGE_MEDIA_REMOVAL, ctypes.byref(prevent_off), 1,
            None, 0, ctypes.byref(returned), None,
        )
        ok = bool(
            k32.DeviceIoControl(
                handle, _IOCTL_STORAGE_EJECT_MEDIA, None, 0, None, 0, ctypes.byref(returned), None
            )
        )
        if not ok:
            err = ctypes.get_last_error()
            raise RuntimeError(f"弹盘指令执行失败 ({dev}): WinError {err}")
    finally:
        k32.CloseHandle(handle)
    return {"ok": True, "device": dev}


def open_drive_in_explorer(device: str) -> Dict:
    """Open the optical drive root (e.g. 'E:\\') in Windows File Explorer."""
    dev = normalize_drive(device)
    if is_imgburn_running() or is_device_locked(dev):
        raise RuntimeError(f"光驱 {dev} 正在刻录中，禁止打开目录干扰写入")
    root = f"{dev}\\"
    if IS_WINDOWS:
        subprocess.Popen(["explorer.exe", root], creationflags=CREATE_NO_WINDOW)
    return {"ok": True, "device": dev, "host_label": root, "opened": True}


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


_EXT_LOCK = threading.Lock()
_EXT_STATE: Dict = {"pid": None, "label": "", "dest": "", "total_bytes": 0, "samples": [], "logs": [], "last_log_ts": 0.0}


def _find_imgburn_pid() -> Optional[int]:
    if not IS_WINDOWS:
        return None
    try:
        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if snap in (None, 0, ctypes.c_void_p(-1).value):
            return None
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            if not k32.Process32FirstW(snap, ctypes.byref(entry)):
                return None
            while True:
                if entry.szExeFile.lower() == "imgburn.exe":
                    return int(entry.th32ProcessID)
                if not k32.Process32NextW(snap, ctypes.byref(entry)):
                    break
            return None
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return None


def _read_pid_io_bytes(pid: int) -> Optional[int]:
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetProcessIoCounters.argtypes = [wintypes.HANDLE, ctypes.POINTER(_IO_COUNTERS)]
        k32.GetProcessIoCounters.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return None
        try:
            io = _IO_COUNTERS()
            return int(io.ReadTransferCount) if k32.GetProcessIoCounters(h, ctypes.byref(io)) else None
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def _inspect_imgburn_meta_once(pid: int) -> tuple[str, str, int]:
    label, dest, total = "ImgBurn 任务", "E:", 48089362899
    try:
        cmd = [
            "powershell", "-NoProfile", "-Command",
            f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' -ErrorAction SilentlyContinue).CommandLine",
        ]
        out = subprocess.check_output(cmd, creationflags=CREATE_NO_WINDOW, timeout=4).decode("utf-8", "replace").strip()
        m_dest = re.search(r"/DEST\s+([A-Za-z]:)", out, re.I)
        if m_dest:
            dest = m_dest.group(1).upper()
        m_src = re.search(r'/SRC\s+"([^"]+)"', out, re.I)
        if m_src:
            src_p = Path(m_src.group(1).rstrip("\\/"))
            if src_p.name:
                label = src_p.name
            if src_p.is_file():
                total = src_p.stat().st_size
            elif src_p.is_dir():
                total = sum(f.stat().st_size for f in src_p.rglob("*") if f.is_file()) or total
    except Exception:
        pass
    return label, dest, max(1, total)


def get_external_imgburn_telemetry() -> Optional[Dict]:
    """Return live zero-hardware-touch telemetry for a running ImgBurn.exe process."""
    pid = _find_imgburn_pid()
    if pid is None:
        with _EXT_LOCK:
            _EXT_STATE["pid"] = None
            _EXT_STATE["samples"] = []
        return None

    read_bytes = _read_pid_io_bytes(pid)
    if read_bytes is None:
        return None
    now = time.time()

    with _EXT_LOCK:
        if _EXT_STATE["pid"] != pid:
            label, dest, total = _inspect_imgburn_meta_once(pid)
            _EXT_STATE.update({
                "pid": pid, "label": label, "dest": dest, "total_bytes": total,
                "samples": [], "logs": [], "last_log_ts": 0.0,
            })
        samples: List[tuple[float, int]] = _EXT_STATE["samples"]
        samples.append((now, read_bytes))
        cutoff = now - 10.0
        while len(samples) > 2 and samples[0][0] < cutoff:
            samples.pop(0)

        mbps = 0.0
        if len(samples) >= 2 and (samples[-1][0] - samples[0][0]) >= 0.4:
            dt = samples[-1][0] - samples[0][0]
            db = max(0, samples[-1][1] - samples[0][1])
            mbps = (db / dt) / (1024 * 1024)

        total = int(_EXT_STATE["total_bytes"]) or 1
        gib = read_bytes / (1024 ** 3)
        total_gib = total / (1024 ** 3)
        pct = min(99.5, round((read_bytes / total) * 100.0, 2))
        mult = round(mbps / 4.495, 2)
        layer = "L0" if gib < 23.3 else "L1"
        eta_min = round(((max(0, total - read_bytes)) / (1024 ** 2)) / mbps / 60.0, 1) if mbps > 0.2 else None

        if now - _EXT_STATE["last_log_ts"] >= 1.8:
            ts = time.strftime("%H:%M:%S")
            eta_s = f"ETA {eta_min:.1f} min" if eta_min is not None else "测速中..."
            line = (
                f"[{ts}] [IMGBURN] {pct:.2f}% done @{mult:.2f}x ({mbps:.2f} MB/s) | "
                f"{gib:.2f}/{total_gib:.2f} GiB ({layer}) | {eta_s}"
            )
            _EXT_STATE["logs"].append(line)
            if len(_EXT_STATE["logs"]) > 200:
                _EXT_STATE["logs"] = _EXT_STATE["logs"][-200:]
            _EXT_STATE["last_log_ts"] = now

        return {
            "pid": pid,
            "label": _EXT_STATE["label"],
            "dest": _EXT_STATE["dest"],
            "read_bytes": read_bytes,
            "total_bytes": total,
            "gib": round(gib, 2),
            "total_gib": round(total_gib, 2),
            "pct": pct,
            "mbps": round(mbps, 2),
            "mult": mult,
            "layer": layer,
            "eta_min": eta_min,
            "logs": list(_EXT_STATE["logs"]),
        }


_VER_LOCK = threading.Lock()
_INT_VERIFY: Optional[Dict] = None
_EXT_VER_STATE: Dict = {"pid": None, "samples": [], "logs": [], "last_log_ts": 0.0}
_EXT_VERIFY_FILE = resolve_state_root() / "ext_verify.json"


def update_internal_verify_telemetry(data: Optional[Dict]) -> None:
    """Called by win_burner during in-process disc SHA256 verification."""
    global _INT_VERIFY
    with _VER_LOCK:
        _INT_VERIFY = dict(data) if data else None


def _is_pid_alive(pid: int) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        try:
            code = wintypes.DWORD(0)
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value == 259)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def get_live_verify_telemetry() -> Optional[Dict]:
    """Return live disc read speed/progress telemetry for internal or external SHA256 verify."""
    with _VER_LOCK:
        if _INT_VERIFY:
            return dict(_INT_VERIFY)

    if not _EXT_VERIFY_FILE.is_file():
        return None
    try:
        cfg = json.loads(_EXT_VERIFY_FILE.read_text(encoding="utf-8"))
        pid = int(cfg.get("pid") or 0)
    except Exception:
        return None

    if pid <= 0 or not _is_pid_alive(pid):
        try:
            _EXT_VERIFY_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        with _VER_LOCK:
            _EXT_VER_STATE["pid"] = None
            _EXT_VER_STATE["samples"] = []
        return None

    read_bytes = _read_pid_io_bytes(pid)
    if read_bytes is None:
        return None
    now = time.time()
    total = max(1, int(cfg.get("total_bytes") or 48089362899))
    label = str(cfg.get("label") or "光盘校验")
    dest = str(cfg.get("device") or "E:").upper()

    with _VER_LOCK:
        if _EXT_VER_STATE["pid"] != pid:
            _EXT_VER_STATE.update({"pid": pid, "samples": [], "logs": [], "last_log_ts": 0.0})
        samples: List[tuple[float, int]] = _EXT_VER_STATE["samples"]
        samples.append((now, read_bytes))
        cutoff = now - 10.0
        while len(samples) > 2 and samples[0][0] < cutoff:
            samples.pop(0)
        mbps = 0.0
        if len(samples) >= 2 and (samples[-1][0] - samples[0][0]) >= 0.4:
            dt = samples[-1][0] - samples[0][0]
            mbps = (max(0, samples[-1][1] - samples[0][1]) / dt) / (1024 * 1024)
        gib = read_bytes / (1024 ** 3)
        total_gib = total / (1024 ** 3)
        pct = min(99.5, round((read_bytes / total) * 100.0, 2))
        mult = round(mbps / 4.495, 2)
        layer = "L0" if gib < 23.3 else "L1"
        eta_min = round(((max(0, total - read_bytes)) / (1024 ** 2)) / mbps / 60.0, 1) if mbps > 0.2 else None
        if now - _EXT_VER_STATE["last_log_ts"] >= 1.8:
            ts = time.strftime("%H:%M:%S")
            eta_s = f"ETA {eta_min:.1f} min" if eta_min is not None else "测速中..."
            _EXT_VER_STATE["logs"].append(
                f"[{ts}] [VERIFY] {pct:.2f}% done @{mult:.2f}x ({mbps:.2f} MB/s) | "
                f"{gib:.2f}/{total_gib:.2f} GiB ({layer}) | {eta_s}"
            )
            if len(_EXT_VER_STATE["logs"]) > 200:
                _EXT_VER_STATE["logs"] = _EXT_VER_STATE["logs"][-200:]
            _EXT_VER_STATE["last_log_ts"] = now
        return {
            "mode": "verifying", "pid": pid, "label": label, "dest": dest,
            "read_bytes": read_bytes, "total_bytes": total,
            "gib": round(gib, 2), "total_gib": round(total_gib, 2),
            "pct": pct, "mbps": round(mbps, 2), "mult": mult,
            "layer": layer, "eta_min": eta_min, "logs": list(_EXT_VER_STATE["logs"]),
        }


_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: Dict[int, subprocess.Popen] = {}


def register_active_process(proc: Optional[subprocess.Popen]) -> None:
    """Track a child subprocess so global force-abort can terminate its entire tree."""
    if proc is None or not getattr(proc, "pid", None):
        return
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS[int(proc.pid)] = proc


def unregister_active_process(proc: Optional[subprocess.Popen]) -> None:
    """Remove a finished child subprocess from the active registry."""
    if proc is None or not getattr(proc, "pid", None):
        return
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.pop(int(proc.pid), None)


def _kill_pid_tree(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if IS_WINDOWS:
        r = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            creationflags=CREATE_NO_WINDOW,
            capture_output=True,
        )
        return r.returncode == 0
    try:
        os.kill(pid, 9)
        return True
    except OSError:
        return False


def terminate_all_active_processes() -> Dict:
    """Force-kill all tracked child processes plus ImgBurn/par2/dvdisaster/external verify."""
    killed_pids: List[int] = []
    killed_images: List[str] = []

    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS.items())
        _ACTIVE_PROCS.clear()

    for pid, proc in procs:
        if proc.poll() is None:
            if _kill_pid_tree(pid):
                killed_pids.append(pid)
            else:
                try:
                    proc.kill()
                    killed_pids.append(pid)
                except Exception:
                    pass

    # Kill any external verify PID recorded in telemetry file
    if _EXT_VERIFY_FILE.is_file():
        try:
            cfg = json.loads(_EXT_VERIFY_FILE.read_text(encoding="utf-8"))
            ext_pid = int(cfg.get("pid") or 0)
            if ext_pid > 0 and ext_pid != os.getpid() and _is_pid_alive(ext_pid):
                if _kill_pid_tree(ext_pid):
                    killed_pids.append(ext_pid)
        except Exception:
            pass
        try:
            _EXT_VERIFY_FILE.unlink(missing_ok=True)
        except Exception:
            pass

    # Force-kill known burner / parity / ecc worker images
    if IS_WINDOWS:
        for img in ("ImgBurn.exe", "par2.exe", "par2j64.exe", "dvdisaster.exe"):
            r = subprocess.run(
                ["taskkill", "/IM", img, "/T", "/F"],
                creationflags=CREATE_NO_WINDOW,
                capture_output=True,
            )
            if r.returncode == 0:
                killed_images.append(img)

    update_internal_verify_telemetry(None)
    with _EXT_LOCK:
        _EXT_STATE.update({"pid": None, "label": "", "dest": "", "total_bytes": 0, "samples": [], "logs": [], "last_log_ts": 0.0})
    with _VER_LOCK:
        _EXT_VER_STATE.update({"pid": None, "samples": [], "logs": [], "last_log_ts": 0.0})
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()

    return {"killed_pids": sorted(set(killed_pids)), "killed_images": killed_images}
