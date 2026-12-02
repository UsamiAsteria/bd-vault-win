"""BD-VAULT Windows ImgBurn runner and post-burn full SHA256 disc verifier.

Zero third-party dependencies. Controls ImgBurn spare-area registry settings,
runs ImgBurn CLI in BUILD or WRITE mode, monitors live burn throughput/progress
via Win32 GetProcessIoCounters, and verifies burned discs by raw 4 MiB aligned
ISO readback or full 16 MiB chunked per-file SHA256 verification.
"""

from __future__ import annotations

import collections
from collections import deque
import ctypes
import ctypes.wintypes as wintypes
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple

try:
    from . import win_platform as wp
except ImportError:
    import win_platform as wp  # type: ignore[no-redef]

BD_1X_MB_S: float = 4.495
SECTOR_SIZE: int = 2048
ISO_READ_CHUNK: int = 4 * 1024 * 1024      # 4 MiB (2048-byte sector aligned)
FILE_HASH_CHUNK: int = 2 * 1024 * 1024     # 2 MiB chunk for stable USB optical reads
POLL_INTERVAL_SEC: float = 2.0
SPEED_WINDOW_SEC: float = 10.0

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_QUERY_INFORMATION = 0x0400


def set_imgburn_spare_area(disable_spare: bool) -> None:
    """Configure ImgBurn HKCU registry keys for BD-R spare area / fast write."""
    if not wp.IS_WINDOWS:
        return
    import winreg

    val = 1 if disable_spare else 0
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        r"Software\ImgBurn",
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        winreg.SetValueEx(key, "ISOWRITE_PreferFormatWithoutSpareAreas", 0, winreg.REG_DWORD, val)
        winreg.SetValueEx(key, "ISOWRITE_Write12VerifyNotRequired", 0, winreg.REG_DWORD, val)
        winreg.SetValueEx(key, "ISOWRITE_DontPromptFormatMedia", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "GENERAL_WarningsUnderburning", 0, winreg.REG_DWORD, 0)


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


def _get_k32() -> ctypes.WinDLL:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetProcessIoCounters.argtypes = [wintypes.HANDLE, ctypes.POINTER(_IO_COUNTERS)]
    k32.GetProcessIoCounters.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _open_query_handle(pid: int) -> Optional[int]:
    if not wp.IS_WINDOWS or pid <= 0:
        return None
    k32 = _get_k32()
    for access in (_PROCESS_QUERY_LIMITED_INFORMATION, _PROCESS_QUERY_INFORMATION):
        h = k32.OpenProcess(access, False, int(pid))
        if h:
            return int(h)
    return None


def _close_handle(handle: Optional[int]) -> None:
    if handle and wp.IS_WINDOWS:
        try:
            _get_k32().CloseHandle(wintypes.HANDLE(handle))
        except Exception:
            pass


def _get_process_read_bytes(handle: Optional[int]) -> Optional[int]:
    """Read ReadTransferCount from Win32 GetProcessIoCounters (zero subprocess overhead)."""
    if not handle or not wp.IS_WINDOWS:
        return None
    counters = _IO_COUNTERS()
    ok = _get_k32().GetProcessIoCounters(wintypes.HANDLE(handle), ctypes.byref(counters))
    if not ok:
        return None
    return int(counters.ReadTransferCount)


def _dir_total_bytes(root: Path) -> int:
    total = 0
    for p in root.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def _sanitize_vol_id(vol_id: str) -> str:
    clean = re.sub(r'["<>|:*?/\\]+', "_", (vol_id or "").strip())
    clean = clean[:32].strip()
    return clean or "BD_VAULT"


def _quote_imgburn_arg(val: str, always_quote: bool = False) -> str:
    s = str(val).replace('"', "")
    if always_quote or any(ch in s for ch in (" ", "\t", "&", "(", ")", "^", "|")):
        return f'"{s}"'
    return s


def _decode_imgburn_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    if len(raw) >= 4 and (raw.count(b"\x00") / len(raw)) > 0.2:
        try:
            return raw.decode("utf-16-le", errors="replace")
        except Exception:
            pass
    for enc in ("utf-8-sig", "utf-8", "gb18030", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _read_log_tail(log_path: Path, max_lines: int = 35) -> Tuple[str, List[str]]:
    if not log_path.is_file():
        return "", []
    text = _decode_imgburn_bytes(log_path.read_bytes())
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return text, lines[-max_lines:]


def _build_imgburn_cmdline(
    imgburn_exe: str,
    source_path: Path,
    is_iso: bool,
    dev: str,
    vol_id: str,
    speed: int,
    auto_eject: bool,
    log_path: Path,
) -> str:
    """Build exact ImgBurn Windows command-line string preserving trailing '\\'."""
    speed_arg = "MAX" if (speed is None or int(speed) <= 0) else f"{int(speed)}x"
    eject_arg = "YES" if auto_eject else "NO"
    parts: List[str] = [_quote_imgburn_arg(imgburn_exe, always_quote=True)]

    if is_iso:
        parts.extend([
            "/MODE", "WRITE",
            "/SRC", _quote_imgburn_arg(os.path.abspath(str(source_path)), always_quote=True),
        ])
    else:
        src_dir_str = os.path.abspath(str(source_path)).rstrip("\\/") + "\\"
        parts.extend([
            "/MODE", "BUILD",
            "/BUILDINPUTMODE", "STANDARD",
            "/BUILDOUTPUTMODE", "DEVICE",
            "/SRC", _quote_imgburn_arg(src_dir_str, always_quote=True),
            "/ROOTFOLDER", "YES",
            "/RECURSESUBDIRECTORIES", "YES",
            "/FILESYSTEM", '"UDF"',
            "/UDFREVISION", '"2.50"',
            "/VOLUMELABEL", _quote_imgburn_arg(_sanitize_vol_id(vol_id), always_quote=True),
        ])

    parts.extend([
        "/DEST", dev,
        "/SPEED", speed_arg,
        "/VERIFY", "NO",
        "/NOIMAGEDETAILS",
        "/EJECT", eject_arg,
        "/START",
        "/CLOSESUCCESS",
        "/LOG", _quote_imgburn_arg(os.path.abspath(str(log_path)), always_quote=True),
    ])
    return " ".join(parts)


def _monitor_imgburn_process(
    proc: subprocess.Popen,
    expected_bytes: int,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[str, float], None],
    stop_event: Optional[threading.Event] = None,
) -> int:
    """Poll ImgBurn ReadTransferCount every 2s and emit live progress/speed."""
    handle = _open_query_handle(proc.pid)
    if handle is None and hasattr(proc, "_handle"):
        handle = int(getattr(proc, "_handle"))
        owned_handle = False
    else:
        owned_handle = True

    samples: Deque[Tuple[float, int]] = collections.deque(maxlen=32)
    last_read = 0
    last_idle_log = 0.0
    denom = max(1, int(expected_bytes))

    try:
        while proc.poll() is None:
            for _ in range(4):
                if stop_event is not None and stop_event.is_set():
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    raise RuntimeError("用户已强制终止 ImgBurn 刻录任务")
                if proc.poll() is not None:
                    break
                time.sleep(POLL_INTERVAL_SEC / 4.0)
            if proc.poll() is not None:
                break
            now = time.monotonic()
            cur = _get_process_read_bytes(handle)
            if cur is None:
                continue
            last_read = cur
            samples.append((now, cur))
            while len(samples) > 2 and (now - samples[0][0]) > SPEED_WINDOW_SEC:
                samples.popleft()

            pct = min(99.0, (cur / denom) * 100.0)
            mbps = 0.0
            if len(samples) >= 2:
                dt = now - samples[0][0]
                dbytes = cur - samples[0][1]
                if dt >= 1.0 and dbytes > 0:
                    mbps = (dbytes / 1_000_000.0) / dt
            speed_x = mbps / BD_1X_MB_S

            if mbps > 0.05:
                log_cb(f"[IMGBURN] {pct:.2f}% done @{speed_x:.1f}x ({mbps:.1f} MB/s)")
                progress_cb("burning", round(pct, 2))
            elif (now - last_idle_log) >= 10.0:
                last_idle_log = now
                if pct >= 98.0:
                    log_cb(f"[IMGBURN] {pct:.2f}% done @0.0x (0.0 MB/s) [封盘/Lead-Out中]")
                else:
                    log_cb(f"[IMGBURN] {pct:.2f}% done @0.0x (0.0 MB/s) [等待驱动器准备/Lead-In]")
                progress_cb("burning", round(pct, 2))
    finally:
        if owned_handle:
            _close_handle(handle)
    return last_read


def burn_dir_or_iso_with_imgburn(
    source_path: Path,
    is_iso: bool,
    device: str,
    vol_id: str,
    speed: int,
    disable_spare: bool,
    auto_eject: bool,
    expected_bytes: int,
    log_path: Path,
    log_cb: Callable[[str], None] = lambda s: None,
    progress_cb: Callable[[str, float], None] = lambda st, p: None,
    stop_event: Optional[threading.Event] = None,
) -> Dict:
    """Burn a directory (UDF 2.50) or ISO image via ImgBurn CLI with live I/O monitoring."""
    src = Path(source_path)
    lpath = Path(log_path)
    dev = wp.normalize_drive(device)

    imgburn_exe = wp.find_tool("imgburn")
    if not imgburn_exe:
        raise RuntimeError("未找到 ImgBurn.exe，请安装 ImgBurn 或将其放入 tools/imgburn/ 目录")
    if wp.is_imgburn_running():
        raise RuntimeError("检测到系统已有 ImgBurn.exe 正在运行，禁止重复启动刻录！")
    if is_iso and not src.is_file():
        raise FileNotFoundError(f"待刻录 ISO 文件不存在: {src}")
    if (not is_iso) and not src.is_dir():
        raise FileNotFoundError(f"待刻录目录不存在: {src}")

    exp_bytes = int(expected_bytes or 0)
    if exp_bytes <= 0:
        exp_bytes = src.stat().st_size if is_iso else _dir_total_bytes(src)

    lpath.parent.mkdir(parents=True, exist_ok=True)
    if lpath.exists():
        try:
            lpath.unlink()
        except OSError:
            pass

    set_imgburn_spare_area(disable_spare)
    log_cb(
        f"ImgBurn 参数准备: 设备={dev} | 模式={'ISO WRITE' if is_iso else 'DIR BUILD UDF 2.50'} | "
        f"倍速={'MAX' if (speed is None or speed <= 0) else f'{speed}x'} | "
        f"禁备用区={'是' if disable_spare else '否'} | 刻完即弹={'是' if auto_eject else '否'} | "
        f"预计数据量={wp.human_bytes(exp_bytes)}"
    )

    cmdline = _build_imgburn_cmdline(
        imgburn_exe=imgburn_exe,
        source_path=src,
        is_iso=is_iso,
        dev=dev,
        vol_id=vol_id,
        speed=speed,
        auto_eject=auto_eject,
        log_path=lpath,
    )
    log_cb(f"启动 ImgBurn: {cmdline}")
    progress_cb("burning", 0.5)

    t0 = time.monotonic()
    proc = subprocess.Popen(cmdline, shell=False)
    wp.register_active_process(proc)
    try:
        read_bytes = _monitor_imgburn_process(proc, exp_bytes, log_cb, progress_cb, stop_event=stop_event)
        rc = proc.wait()
    finally:
        wp.unregister_active_process(proc)
    elapsed = max(0.01, time.monotonic() - t0)

    full_log, tail_lines = _read_log_tail(lpath, max_lines=35)
    if tail_lines:
        log_cb("--- ImgBurn 日志摘要 (末尾) ---")
        for ln in tail_lines:
            log_cb(f"[IMGBURN-LOG] {ln}")

    low_log = full_log.lower()
    failed_in_log = (
        ("operation failed" in low_log)
        or ("operation aborted" in low_log)
        or (bool(full_log.strip()) and "operation successfully completed" not in low_log)
    )
    if rc != 0 or failed_in_log:
        tail_msg = "\n".join(tail_lines[-12:]) if tail_lines else "（无 ImgBurn 日志输出）"
        raise RuntimeError(f"ImgBurn 刻录失败 (exit={rc}):\n{tail_msg}")

    avg_mbps = (exp_bytes / 1_000_000.0) / elapsed
    progress_cb("burning", 100.0)
    log_cb(
        f"=== ImgBurn 刻录完成! 用时 {elapsed:.1f}s | 均速 {avg_mbps:.2f} MB/s "
        f"(@{avg_mbps / BD_1X_MB_S:.2f}x) ==="
    )
    return {
        "ok": True,
        "device": dev,
        "elapsed_sec": round(elapsed, 2),
        "avg_mb_s": round(avg_mbps, 2),
        "avg_speed_x": round(avg_mbps / BD_1X_MB_S, 2),
        "expected_bytes": exp_bytes,
        "read_bytes": read_bytes,
        "log_path": str(lpath),
    }


def _sha256_file_chunked(
    path: Path,
    chunk_size: int = FILE_HASH_CHUNK,
    on_chunk: Optional[Callable[[int], None]] = None,
) -> Tuple[str, int]:
    """Compute SHA256 digest and total bytes read using large sequential chunks."""
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as f:
        while True:
            buf = f.read(chunk_size)
            if not buf:
                break
            h.update(buf)
            n = len(buf)
            total += n
            if on_chunk is not None:
                on_chunk(n)
    return h.hexdigest().lower(), total


def _is_expected_disc_ready(root: Path, expected_rels: Optional[List[str]]) -> bool:
    """Return True when root is mounted with an expected file readable (ignoring desktop.ini)."""
    if not root.exists():
        return False
    probe_rels = [r for r in (expected_rels or []) if Path(r).name.lower() != "desktop.ini"]
    if probe_rels:
        for rel in probe_rels:
            cand = root.joinpath(*rel.split("/"))
            try:
                if cand.is_file():
                    with cand.open("rb") as f:
                        f.read(1)
                    return True
            except OSError:
                continue
        return False
    with os.scandir(root) as it:
        return any(entry.name.lower() != "desktop.ini" for entry in it)


def _wait_for_disc_mount(
    dev: str,
    wait_mount_sec: int,
    log_cb: Callable[[str], None],
    expected_rels: Optional[List[str]] = None,
    stop_event: Optional[threading.Event] = None,
) -> Path:
    """Poll E:\\ every 2s until mounted with expected file(s) readable, hinting every 10s."""
    root = Path(f"{dev}\\")
    deadline = time.monotonic() + max(2, int(wait_mount_sec))
    t0 = time.monotonic()
    next_hint = t0 + 10.0

    with wp._suppress_win_error_dialogs():
        while True:
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError("用户已强制终止等待光盘挂载")
            try:
                if _is_expected_disc_ready(root, expected_rels):
                    return root
            except OSError:
                pass
            now = time.monotonic()
            if now >= deadline:
                raise RuntimeError(
                    f"等待 {wait_mount_sec} 秒后光盘 {dev}\\ 仍未挂载就绪或未出现预期文件，无法执行刻后校验！"
                )
            if now >= next_hint:
                elapsed = now - t0
                log_cb(
                    f"等待 {dev}\\ 挂载就绪 ({elapsed:.0f}s/{wait_mount_sec}s)..."
                    " 若外置光驱未自动刷新托盘，可轻推托盘或重新载入光盘"
                )
                next_hint = now + 10.0
            for _ in range(4):
                if stop_event is not None and stop_event.is_set():
                    raise RuntimeError("用户已强制终止等待光盘挂载")
                time.sleep(0.5)


def _parse_sha256sums(sha_file: Path) -> Dict[str, Tuple[str, str]]:
    """Parse SHA256SUMS_DISC.txt into {lower_posix_rel: (posix_rel, sha256_hex)}."""
    mapping: Dict[str, Tuple[str, str]] = {}
    if not sha_file.is_file():
        return mapping
    for raw_line in sha_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        digest = parts[0].strip().lower()
        rel = parts[1].strip().lstrip("*").replace("\\", "/")
        if rel.startswith("./"):
            rel = rel[2:]
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest) and rel:
            mapping[rel.lower()] = (rel, digest)
    return mapping


def _verify_iso_raw(
    dev: str,
    iso_path: Path,
    wait_mount_sec: int,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[str, float], None],
) -> Dict:
    """ISO mode: 4 MiB sector-aligned read from \\\\.\\E: vs source ISO SHA256."""
    iso_size = iso_path.stat().st_size
    log_cb(f"正在计算源 ISO SHA256 ({wp.human_bytes(iso_size)})...")
    progress_cb("verifying", 2.0)
    exp_hash, _ = _sha256_file_chunked(iso_path, chunk_size=FILE_HASH_CHUNK)
    log_cb(f"源 ISO SHA256={exp_hash}，准备从裸设备 \\\\.\\{dev} 回读校验...")

    raw_dev = f"\\\\.\\{dev}"
    deadline = time.monotonic() + max(6, min(int(wait_mount_sec), 30))
    last_exc: Optional[Exception] = None
    f_raw = None
    first_buf = b""
    first_rem = min(ISO_READ_CHUNK, iso_size)
    first_req = ((first_rem + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE if iso_size > 0 else 0

    with wp._suppress_win_error_dialogs():
        while True:
            try:
                cand = open(raw_dev, "rb", buffering=0)
                if first_req > 0:
                    try:
                        chunk = cand.read(first_req)
                    except OSError:
                        cand.close()
                        raise
                    if not chunk:
                        cand.close()
                        raise OSError("光驱裸设备首次回读返回空数据（介质尚未就绪）")
                    first_buf = chunk
                f_raw = cand
                break
            except OSError as exc:
                last_exc = exc
                if time.monotonic() >= deadline:
                    break
                time.sleep(2.0)
    if f_raw is None:
        raise RuntimeError(f"无法打开或首次读取光驱裸设备 {raw_dev} 进行回读校验: {last_exc}")

    h = hashlib.sha256()
    read_total = 0
    t0 = time.monotonic()
    last_log_t = t0
    try:
        with wp._suppress_win_error_dialogs(), f_raw:
            if first_buf:
                take = min(len(first_buf), iso_size)
                h.update(first_buf[:take])
                read_total += take
                pct = min(99.0, 5.0 + (read_total / max(1, iso_size)) * 94.0)
                progress_cb("verifying", round(pct, 2))
            while read_total < iso_size:
                rem = iso_size - read_total
                want = min(ISO_READ_CHUNK, rem)
                req = ((want + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE
                buf = f_raw.read(req)
                if not buf:
                    break
                take = min(len(buf), rem)
                h.update(buf[:take])
                read_total += take
                pct = min(99.0, 5.0 + (read_total / max(1, iso_size)) * 94.0)
                progress_cb("verifying", round(pct, 2))
                now = time.monotonic()
                if (now - last_log_t) >= 5.0:
                    mbps = (read_total / 1_000_000.0) / max(0.01, now - t0)
                    log_cb(
                        f"  [ISO 回读中] {pct:.1f}% ({wp.human_bytes(read_total)} / "
                        f"{wp.human_bytes(iso_size)}, {mbps:.1f} MB/s)"
                    )
                    last_log_t = now
    except OSError as exc:
        raise RuntimeError(f"光盘裸设备回读 I/O 错误 ({raw_dev}, 已读 {read_total}/{iso_size}): {exc}") from exc

    act_hash = h.hexdigest().lower()
    if read_total != iso_size or act_hash != exp_hash:
        raise RuntimeError(
            f"光盘 ISO 回读校验失败! read={read_total}/{iso_size}, "
            f"光盘={act_hash[:16]} != 预期={exp_hash[:16]}"
        )
    elapsed = max(0.01, time.monotonic() - t0)
    avg_mbps = (iso_size / 1_000_000.0) / elapsed
    progress_cb("verifying", 100.0)
    log_cb(f"  [ISO 回读校验 100% 通过] SHA256={act_hash} (均速 {avg_mbps:.1f} MB/s)")
    return {"ok": True, "files_checked": 1, "bytes_checked": iso_size}


def _load_verify_checkpoint(cp_path: Optional[Path]) -> Dict[str, str]:
    if not cp_path or not cp_path.is_file():
        return {}
    try:
        data = json.loads(cp_path.read_text(encoding="utf-8"))
        v = data.get("verified_files")
        return {str(k): str(val).lower() for k, val in v.items()} if isinstance(v, dict) else {}
    except Exception:
        return {}


def _save_verify_checkpoint(cp_path: Optional[Path], verified: Dict[str, str], disc_name: str, dev: str) -> None:
    if not cp_path:
        return
    try:
        cp_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "disc": disc_name,
            "device": dev,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "verified_files": verified,
        }
        tmp = cp_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cp_path)
    except Exception:
        pass


def _verify_dir_files(
    dev: str,
    disc_dir: Optional[Path],
    wait_mount_sec: int,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[str, float], None],
    stop_event: Optional[threading.Event] = None,
    checkpoint_path: Optional[Path] = None,
    resume: bool = True,
    disc_label: str = "",
    expected_files: Optional[List[str]] = None,
) -> Dict:
    """Directory mode: verify against local source dir, or self-verify via E:\\SHA256SUMS_DISC.txt when source dir is deleted."""
    tasks: List[Tuple[str, Optional[Path], Optional[int], Optional[str]]] = []
    if disc_dir is not None and disc_dir.is_dir():
        log_cb(f"正在从本地源目录构建全盘 SHA256 校验清单: {disc_dir}")
        sha_map = _parse_sha256sums(disc_dir / "SHA256SUMS_DISC.txt")
        for fp in sorted(p for p in disc_dir.rglob("*") if p.is_file()):
            rel_posix = fp.relative_to(disc_dir).as_posix()
            hit = sha_map.pop(rel_posix.lower(), None)
            exp_sha = hit[1] if hit else None
            tasks.append((rel_posix, fp, fp.stat().st_size, exp_sha))
        for _, (rel_posix, exp_sha) in sorted(sha_map.items()):
            tasks.append((rel_posix, None, None, exp_sha))
        if not tasks:
            raise RuntimeError(f"源目录 {disc_dir} 中没有任何待校验文件")
        expected_rels = [t[0] for t in tasks]
        drive_root = _wait_for_disc_mount(dev, wait_mount_sec, log_cb, expected_rels=expected_rels, stop_event=stop_event)
        label_name = disc_label or disc_dir.name
    else:
        log_cb("本地源盘目录已删除/不存在，自动切换为【光盘离线自校验模式】(读取 E:\\SHA256SUMS_DISC.txt)...")
        drive_root = _wait_for_disc_mount(dev, wait_mount_sec, log_cb, expected_rels=["SHA256SUMS_DISC.txt"], stop_event=stop_event)
        sha_file = drive_root / "SHA256SUMS_DISC.txt"
        if not sha_file.is_file():
            raise RuntimeError(f"本地源目录不存在且光盘根目录缺少 SHA256SUMS_DISC.txt，无法自校验 ({dev}\\)")
        sha_map = _parse_sha256sums(sha_file)
        if not sha_map:
            raise RuntimeError(f"光盘 {sha_file} 内容为空或格式无效")
        if expected_files:
            missing_in_sums = [fn for fn in expected_files if fn.lower() not in sha_map]
            if missing_in_sums:
                raise RuntimeError(
                    f"疑似插错光盘！当前光盘 {dev}\\ 的 SHA256SUMS_DISC.txt 缺少 {disc_label} 的预期文件: {missing_in_sums[0]}"
                )
        for _, (rel_posix, exp_sha) in sorted(sha_map.items()):
            dfp = drive_root.joinpath(*rel_posix.split("/"))
            sz = dfp.stat().st_size if dfp.is_file() else None
            tasks.append((rel_posix, None, sz, exp_sha))
        label_name = disc_label or "光盘自校验"

    verified_cp: Dict[str, str] = _load_verify_checkpoint(checkpoint_path) if resume else {}
    if verified_cp:
        log_cb(f"检测到断点校验记录：已通过 {len(verified_cp)} 个文件，将自动续验剩余文件...")
    log_cb(f"光盘 {drive_root} 已挂载就绪（共 {len(tasks)} 个校验项），开始逐文件真实 SHA256 校验...")

    total_bytes = sum(sz or 0 for _, _, sz, _ in tasks)
    bytes_done = 0
    t_all = time.monotonic()
    v_samples: Deque[Tuple[float, int]] = deque()
    last_stat_t = t_all

    def _on_chunk(n: int) -> None:
        nonlocal bytes_done, last_stat_t
        if stop_event is not None and stop_event.is_set():
            raise RuntimeError("用户已手动暂停/终止 SHA256 校验（已校验通过的文件进度已落盘保存）")
        bytes_done += n
        now = time.monotonic()
        v_samples.append((now, bytes_done))
        while len(v_samples) > 2 and (now - v_samples[0][0]) > SPEED_WINDOW_SEC:
            v_samples.popleft()
        if (now - last_stat_t) >= POLL_INTERVAL_SEC and total_bytes > 0:
            last_stat_t = now
            pct = min(99.5, 2.0 + (bytes_done / total_bytes) * 97.5)
            progress_cb("verifying", round(pct, 2))
            dt = max(0.001, v_samples[-1][0] - v_samples[0][0])
            mbps = (max(0, v_samples[-1][1] - v_samples[0][1]) / dt) / (1024 * 1024) if len(v_samples) >= 2 else 0.0
            mult = mbps / BD_1X_MB_S
            gib = bytes_done / (1024 ** 3)
            tot_gib = total_bytes / (1024 ** 3)
            layer = "L0" if gib < 23.3 else "L1"
            eta_min = round(((max(0, total_bytes - bytes_done)) / (1024 ** 2)) / mbps / 60.0, 1) if mbps > 0.2 else None
            wp.update_internal_verify_telemetry({
                "mode": "verifying", "pid": os.getpid(), "label": label_name, "dest": dev,
                "read_bytes": bytes_done, "total_bytes": total_bytes,
                "gib": round(gib, 2), "total_gib": round(tot_gib, 2),
                "pct": round(pct, 2), "mbps": round(mbps, 2), "mult": round(mult, 2),
                "layer": layer, "eta_min": eta_min,
            })
            eta_s = f"ETA {eta_min:.1f} min" if eta_min is not None else "测速中..."
            log_cb(f"[VERIFY] {pct:.2f}% done @{mult:.2f}x ({mbps:.2f} MB/s) | {gib:.2f}/{tot_gib:.2f} GiB ({layer}) | {eta_s}")

    try:
        with wp._suppress_win_error_dialogs():
            for idx, (rel_posix, src_fp, exp_size, exp_sha) in enumerate(tasks, 1):
                if stop_event is not None and stop_event.is_set():
                    raise RuntimeError("用户已手动暂停/终止 SHA256 校验（已校验通过的文件进度已落盘保存）")
                disc_fp = drive_root.joinpath(*rel_posix.split("/"))
                if not disc_fp.is_file():
                    raise RuntimeError(f"光盘 {dev}\\ 中缺少文件: {rel_posix}")
                act_size = disc_fp.stat().st_size
                if exp_size is not None and act_size != exp_size:
                    raise RuntimeError(
                        f"光盘文件大小不符: {rel_posix} (光盘={act_size} B, 预期={exp_size} B)"
                    )
                if exp_sha is None:
                    if src_fp is None or not src_fp.is_file():
                        raise RuntimeError(f"缺少预期 SHA256 且源文件不存在: {rel_posix}")
                    exp_sha, _ = _sha256_file_chunked(src_fp, chunk_size=FILE_HASH_CHUNK)

                if resume and verified_cp.get(rel_posix) == exp_sha:
                    bytes_done += act_size
                    if total_bytes > 0:
                        progress_cb("verifying", round(min(99.5, 2.0 + (bytes_done / total_bytes) * 97.5), 2))
                    log_cb(f"  [断点跳过 {idx}/{len(tasks)}] {rel_posix} ({wp.human_bytes(act_size)}) 已通过历史校验")
                    continue

                t_f = time.monotonic()
                try:
                    act_sha, read_n = _sha256_file_chunked(
                        disc_fp, chunk_size=FILE_HASH_CHUNK, on_chunk=_on_chunk
                    )
                except OSError as exc:
                    raise RuntimeError(
                        f"光盘文件 {rel_posix} 读取 I/O 错误（可能盘面损伤或刻录异常）: {exc}"
                    ) from exc
                dt_f = max(0.001, time.monotonic() - t_f)
                if exp_size is not None and read_n != exp_size:
                    raise RuntimeError(f"光盘文件读取不完整: {rel_posix} ({read_n}/{exp_size} B)")
                if act_sha != exp_sha:
                    raise RuntimeError(
                        f"光盘文件 {rel_posix} SHA256 校验失败! 光盘={act_sha} != 预期={exp_sha}"
                    )
                verified_cp[rel_posix] = act_sha
                _save_verify_checkpoint(checkpoint_path, verified_cp, label_name, dev)
                mbps = (read_n / 1_000_000.0) / dt_f
                log_cb(
                    f"  [校验通过 {idx}/{len(tasks)}] {rel_posix} "
                    f"({wp.human_bytes(read_n)}, {mbps:.1f} MB/s) SHA256={act_sha[:16]}..."
                )
                if total_bytes <= 0:
                    progress_cb("verifying", round((idx / len(tasks)) * 99.0, 2))
    finally:
        wp.update_internal_verify_telemetry(None)

    if checkpoint_path and checkpoint_path.is_file():
        try:
            checkpoint_path.unlink(missing_ok=True)
        except Exception:
            pass

    elapsed = max(0.01, time.monotonic() - t_all)
    avg_mbps = (bytes_done / 1_000_000.0) / elapsed
    progress_cb("verifying", 100.0)
    log_cb(
        f"=== 刻后全盘 SHA256 校验 100% 通过! 共 {len(tasks)} 个文件, "
        f"{wp.human_bytes(bytes_done)} (均速 {avg_mbps:.1f} MB/s) ==="
    )
    return {"ok": True, "files_checked": len(tasks), "bytes_checked": bytes_done}


def verify_burned_disc_win(
    device: str,
    disc_dir: Optional[Path],
    iso_path: Optional[Path],
    log_cb: Callable[[str], None] = lambda s: None,
    progress_cb: Callable[[str, float], None] = lambda st, p: None,
    wait_mount_sec: int = 45,
    stop_event: Optional[threading.Event] = None,
    checkpoint_path: Optional[Path] = None,
    resume: bool = True,
    disc_label: str = "",
    expected_files: Optional[List[str]] = None,
) -> Dict:
    """Verify burned optical disc on Windows via raw ISO readback, source-dir SHA256, or disc self-verify."""
    dev = wp.normalize_drive(device)
    if wp.is_imgburn_running():
        raise RuntimeError("检测到 ImgBurn.exe 正在运行，禁止并发读取校验光盘！")
    d_dir = Path(disc_dir) if disc_dir else None
    i_path = Path(iso_path) if iso_path else None

    log_cb(f"=== 开始 Windows 真实 SHA256 校验: {dev} ===")
    progress_cb("verifying", 1.0)
    if i_path is not None and i_path.is_file():
        return _verify_iso_raw(dev, i_path, wait_mount_sec, log_cb, progress_cb)
    return _verify_dir_files(
        dev, d_dir, wait_mount_sec, log_cb, progress_cb,
        stop_event=stop_event, checkpoint_path=checkpoint_path, resume=resume,
        disc_label=disc_label, expected_files=expected_files,
    )
