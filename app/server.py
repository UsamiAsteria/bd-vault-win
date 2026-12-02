#!/usr/bin/env python3
"""BD-VAULT Windows 原生 Web 控制台服务端（纯标准库零依赖，多归档发现与外挂盘位支持）。"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_IS_FROZEN = bool(getattr(sys, "frozen", False))
_APP_DIR = Path(sys.executable).resolve().parent if _IS_FROZEN else Path(__file__).resolve().parent
if not _IS_FROZEN and str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import engine
import win_platform

APP_VERSION = "1.1.0"
APP_ROOT = _APP_DIR if _IS_FROZEN else _APP_DIR.parent
STATE_ROOT = win_platform.resolve_state_root(APP_ROOT)
CAPSULE_DIR = Path(os.environ.get("BDVAULT_CAPSULE_DIR", str(APP_ROOT / "capsule")))
DEFAULT_OUTPUT_ROOT = Path(os.environ.get("BDVAULT_OUTPUT_ROOT", r"C:\bd-vault-output"))
SOURCE_ROOT = Path(os.environ.get("BDVAULT_SOURCE_ROOT", "C:\\"))
_MEIPASS = Path(getattr(sys, "_MEIPASS", str(_APP_DIR)))
STATIC_DIR = (APP_ROOT / "static") if (APP_ROOT / "static" / "index.html").is_file() else (_MEIPASS / "static")
HOST = os.environ.get("BDVAULT_HOST", "127.0.0.1")
PORT = int(os.environ.get("BDVAULT_PORT", "18080"))

STATE_ROOT.mkdir(parents=True, exist_ok=True)
LOGS_DIR = STATE_ROOT / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)
JOBS_FILE = STATE_ROOT / "jobs.json"
SETTINGS_FILE = STATE_ROOT / "settings.json"

DEFAULT_EXTRA_ARCHIVE_ROOTS: List[str] = [
    r"C:\bd-vault-output",
]
DEFAULT_DISC_OVERRIDES: Dict[str, Dict[str, str]] = {}

_LOCK = threading.Lock()
_JOBS: Dict[str, Dict[str, Any]] = {}
_STOP_EVENTS: Dict[str, threading.Event] = {}
_SETTINGS: Dict[str, Any] = {}
_DIR_STAT_CACHE: Dict[str, Tuple[float, int, List[str]]] = {}

_HIDDEN_NAMES = {
    "$recycle.bin", "system volume information", "#recycle", "recovery",
    "pagefile.sys", "hiberfil.sys", "swapfile.sys", "dumpstack.log.tmp",
    "config.msi", "msocache", "boot",
}
_SKIP_ARCHIVE_SUBDIRS = {
    "$recycle.bin", "system volume information", "#recycle",
    "discs", "_staging", "_recovery_tools",
}


def _default_settings() -> Dict[str, Any]:
    return {
        "output_root": str(DEFAULT_OUTPUT_ROOT),
        "extra_archive_roots": list(DEFAULT_EXTRA_ARCHIVE_ROOTS),
        "disc_overrides": {k: dict(v) for k, v in DEFAULT_DISC_OVERRIDES.items()},
    }


def _save_settings_locked() -> None:
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_SETTINGS, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_FILE)


def _load_settings() -> Dict[str, Any]:
    global _SETTINGS
    with _LOCK:
        defaults = _default_settings()
        loaded: Dict[str, Any] = {}
        need_save = not SETTINGS_FILE.exists()
        if SETTINGS_FILE.exists():
            try:
                raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    loaded = raw
            except Exception:
                need_save = True
        merged = {
            "output_root": str(loaded.get("output_root") or defaults["output_root"]),
            "extra_archive_roots": list(
                loaded.get("extra_archive_roots")
                if isinstance(loaded.get("extra_archive_roots"), list)
                else defaults["extra_archive_roots"]
            ),
            "disc_overrides": (
                loaded.get("disc_overrides")
                if isinstance(loaded.get("disc_overrides"), dict)
                else defaults["disc_overrides"]
            ),
        }
        _SETTINGS = merged
        if need_save:
            try:
                _save_settings_locked()
            except Exception:
                pass
        return json.loads(json.dumps(_SETTINGS))


def _get_settings_snapshot() -> Dict[str, Any]:
    with _LOCK:
        if not _SETTINGS:
            pass
        else:
            return json.loads(json.dumps(_SETTINGS))
    return _load_settings()


def _get_output_root() -> Path:
    cfg = _get_settings_snapshot()
    return Path(cfg.get("output_root") or str(DEFAULT_OUTPUT_ROOT))


def _set_burn_status(job_id: str, text: str) -> None:
    with _LOCK:
        if job_id in _JOBS:
            _JOBS[job_id]["burn_status"] = text
            _save_jobs()


def _load_jobs() -> None:
    if JOBS_FILE.exists():
        try:
            data = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for jid, j in data.items():
                    if j.get("status") == "running":
                        j["status"] = "interrupted"
                        j["error"] = "服务端重启导致任务中断"
                    _JOBS[jid] = j
        except Exception:
            pass


def _save_jobs() -> None:
    tmp = JOBS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_JOBS, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(JOBS_FILE)


def _append_log(job_id: str, line: str) -> None:
    ts = time.strftime("%H:%M:%S")
    log_path = LOGS_DIR / f"{job_id}.log"
    with log_path.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {line}\n")


def _read_log_tail(job_id: str, max_lines: int = 200) -> str:
    log_path = LOGS_DIR / f"{job_id}.log"
    if not log_path.exists():
        return ""
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-max_lines:])


def _start_bg_job(
    kind: str,
    title: str,
    runner,
    stream_burn: bool = False,
) -> Dict[str, Any]:
    job_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    stop_ev = threading.Event()
    rec: Dict[str, Any] = {
        "id": job_id,
        "kind": kind,
        "title": title,
        "status": "running",
        "stage": "init",
        "progress": 0.0,
        "stream_burn": stream_burn,
        "burn_status": "等待第 1 张盘就绪" if stream_burn else "",
        "autoburn_stopped": False,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "finished_at": None,
        "result": None,
        "error": None,
    }
    with _LOCK:
        _JOBS[job_id] = rec
        _STOP_EVENTS[job_id] = stop_ev
        _save_jobs()

    def _log(msg: str) -> None:
        _append_log(job_id, msg)

    last_prog_save = 0.0

    def _prog(stage: str, pct: float) -> None:
        nonlocal last_prog_save
        now = time.time()
        with _LOCK:
            stage_changed = (_JOBS[job_id]["stage"] != stage)
            _JOBS[job_id]["stage"] = stage
            _JOBS[job_id]["progress"] = round(float(pct), 1)
            if stage_changed or (now - last_prog_save >= 1.5) or pct >= 100.0:
                _save_jobs()
                last_prog_save = now

    def _bstatus(text: str) -> None:
        _set_burn_status(job_id, text)

    def _worker() -> None:
        try:
            res = runner(_log, _prog, _bstatus, stop_ev)
            with _LOCK:
                if _JOBS[job_id].get("status") == "stopped" or stop_ev.is_set():
                    _JOBS[job_id]["status"] = "stopped"
                    _JOBS[job_id]["stage"] = "aborted"
                    _JOBS[job_id]["finished_at"] = _JOBS[job_id].get("finished_at") or time.strftime("%Y-%m-%d %H:%M:%S")
                else:
                    _JOBS[job_id]["status"] = "done"
                    _JOBS[job_id]["stage"] = "done"
                    _JOBS[job_id]["progress"] = 100.0
                    _JOBS[job_id]["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    _JOBS[job_id]["result"] = res
                _STOP_EVENTS.pop(job_id, None)
                _save_jobs()
        except Exception as exc:
            aborted = False
            with _LOCK:
                aborted = (_JOBS[job_id].get("status") == "stopped") or stop_ev.is_set()
                if aborted:
                    _JOBS[job_id]["status"] = "stopped"
                    _JOBS[job_id]["stage"] = "aborted"
                    _JOBS[job_id]["finished_at"] = _JOBS[job_id].get("finished_at") or time.strftime("%Y-%m-%d %H:%M:%S")
                    if not _JOBS[job_id].get("error"):
                        _JOBS[job_id]["error"] = str(exc) or "已强制终止"
                else:
                    _JOBS[job_id]["status"] = "failed"
                    _JOBS[job_id]["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    _JOBS[job_id]["error"] = str(exc)
                _STOP_EVENTS.pop(job_id, None)
                _save_jobs()
            if aborted:
                _log(f"[ABORT] {exc}")
            else:
                _log(f"[ERROR] {exc}\n{traceback.format_exc()}")

    threading.Thread(target=_worker, daemon=True).start()
    return rec


def _drive_priority_rank(p: Path) -> Tuple[int, int, float]:
    """本地固定盘(D:/C:) > 可移动盘 > 网络盘(Z:/UNC)，同级按修改时间降序。"""
    s = str(p)
    tier = 2
    letter_rank = 2
    if s.startswith("\\\\"):
        tier = 2
    elif len(s) >= 2 and s[1] == ":":
        drv = s[0].upper()
        letter_rank = 0 if drv in ("D", "C") else 1
        try:
            if os.name == "nt":
                dtype = ctypes.windll.kernel32.GetDriveTypeW(f"{drv}:\\")
                if dtype == 3:
                    tier = 0
                elif dtype == 2:
                    tier = 1
                elif dtype == 4:
                    tier = 2
                else:
                    tier = 3
            else:
                tier = 0
        except Exception:
            tier = 0 if drv in ("C", "D") else 2
    try:
        mtime = (p / "bdvault_meta.json").stat().st_mtime
    except OSError:
        mtime = 0.0
    return (tier, letter_rank, -mtime)


def _parse_disc_label_file(custom_dir: Path) -> Tuple[str, str]:
    disp, vol_id = "", ""
    lbl_file = custom_dir / "DISC_LABEL.txt"
    if not lbl_file.is_file():
        return disp, vol_id
    try:
        for ln in lbl_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith("盘标:"):
                disp = ln.split(":", 1)[1].strip()
            elif ln.startswith("UDF卷标:"):
                vol_id = ln.split(":", 1)[1].strip()
    except Exception:
        pass
    return disp, vol_id


def _scan_disc_dir(custom_dir: Path) -> Tuple[int, List[str]]:
    key = str(custom_dir)
    try:
        mtime = custom_dir.stat().st_mtime
    except OSError:
        return 0, []
    cached = _DIR_STAT_CACHE.get(key)
    if cached and cached[0] == mtime:
        return cached[1], list(cached[2])
    total = 0
    top_files: List[str] = []
    meta_names = {"DISC_LABEL.txt", "MANIFEST_ALL.txt", "README_RECOVERY.txt", "SHA256SUMS_DISC.txt"}
    try:
        for child in sorted(custom_dir.iterdir(), key=lambda x: x.name.lower()):
            if child.is_file():
                sz = child.stat().st_size
                total += sz
                if child.name not in meta_names:
                    top_files.append(child.name)
            elif child.is_dir():
                for sub in child.rglob("*"):
                    if sub.is_file():
                        try:
                            total += sub.stat().st_size
                        except OSError:
                            pass
    except OSError:
        pass
    _DIR_STAT_CACHE[key] = (mtime, total, top_files)
    return total, list(top_files)


def _build_override_disc_entry(
    meta: Dict[str, Any], label: str, custom_dir: Path
) -> Dict[str, Any]:
    job_name = str(meta.get("job_name") or "")
    role = "parity" if label.upper().startswith("DISC_P") else "data"
    data_discs = int(meta.get("data_discs") or 0)
    m = re.search(r"(\d+)$", label)
    idx = int(m.group(1)) if m else 1
    seq = (data_discs + idx) if role == "parity" else idx
    total_discs = max(int(meta.get("total_discs") or 0), seq)
    disp, vol_id = _parse_disc_label_file(custom_dir)
    if not disp:
        disp = f"{job_name}_{seq}/{total_discs}" if total_discs else f"{job_name}_{label}"
    if not vol_id:
        vol_id = f"{job_name}_{seq}-{total_discs}" if total_discs else f"{job_name}_{label}"
    total_bytes, files = _scan_disc_dir(custom_dir)
    return {
        "label": label,
        "seq": seq,
        "display_name": disp,
        "vol_id": vol_id,
        "role": role,
        "files": files,
        "payload_bytes": total_bytes,
        "total_bytes": total_bytes,
        "total_human": engine.human_bytes(total_bytes),
        "custom_dir": str(custom_dir),
        "ready": True,
        "burned": False,
        "verified": False,
    }


def _merge_disc_overrides(
    meta: Dict[str, Any], job_dir: Path, force_override: bool = False
) -> Tuple[Dict[str, Any], bool]:
    cfg = _get_settings_snapshot()
    job_name = str(meta.get("job_name") or job_dir.name)
    overrides = cfg.get("disc_overrides", {}).get(job_name) or {}
    if not isinstance(overrides, dict) or not overrides:
        return meta, False
    discs: List[Dict[str, Any]] = list(meta.get("discs") or [])
    by_label = {str(d.get("label")): d for d in discs if d.get("label")}
    changed = False
    for raw_label, raw_dir in overrides.items():
        label = str(raw_label).strip()
        if not label or not raw_dir:
            continue
        custom_path = Path(str(raw_dir))
        if not custom_path.is_dir():
            continue
        default_dir = job_dir / "DISCS" / label
        if label in by_label:
            d = by_label[label]
            allow = force_override or (not default_dir.is_dir()) or bool(d.get("custom_dir"))
            if allow and d.get("custom_dir") != str(custom_path):
                d["custom_dir"] = str(custom_path)
                tb, fls = _scan_disc_dir(custom_path)
                if tb > 0:
                    d["total_bytes"] = tb
                    d["total_human"] = engine.human_bytes(tb)
                if fls:
                    d["files"] = fls
                changed = True
        else:
            entry = _build_override_disc_entry(meta, label, custom_path)
            discs.append(entry)
            by_label[label] = entry
            changed = True
    if changed:
        discs.sort(key=lambda d: (0 if d.get("role") == "data" else 1, int(d.get("seq", 999)), str(d.get("label", ""))))
        meta["discs"] = discs
    return meta, changed


def _sync_disc_overrides_to_meta(
    job_dir: Path, job_name: Optional[str] = None, force_override: bool = False
) -> None:
    meta_path = job_dir / "bdvault_meta.json"
    if not meta_path.is_file():
        return
    with engine._META_LOCK:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            return
        _, changed = _merge_disc_overrides(meta, job_dir, force_override=force_override)
        if not changed:
            return
        engine._atomic_write_json(meta_path, meta)


def _discover_archives() -> List[Tuple[Path, Dict[str, Any]]]:
    cfg = _get_settings_snapshot()
    roots: List[str] = [str(cfg.get("output_root") or DEFAULT_OUTPUT_ROOT)]
    for r in cfg.get("extra_archive_roots") or []:
        if r and str(r) not in roots:
            roots.append(str(r))

    candidates: List[Path] = []
    seen_real: set[str] = set()

    def _add_candidate(d: Path) -> None:
        try:
            key = os.path.normcase(str(d.resolve()))
        except OSError:
            key = os.path.normcase(str(d))
        if key not in seen_real and (d / "bdvault_meta.json").is_file():
            seen_real.add(key)
            candidates.append(d)

    for root_str in roots:
        p = Path(root_str)
        try:
            if not p.exists() or not p.is_dir():
                continue
            _add_candidate(p)
            for child in p.iterdir():
                if child.name.lower() in _SKIP_ARCHIVE_SUBDIRS or child.name.startswith(("$", "#", ".")):
                    continue
                try:
                    if child.is_dir():
                        _add_candidate(child)
                except OSError:
                    continue
        except OSError:
            continue

    by_name: Dict[str, Tuple[Tuple[int, int, float], Path, Dict[str, Any]]] = {}
    for d in candidates:
        meta_file = d / "bdvault_meta.json"
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(meta, dict):
            continue
        jname = str(meta.get("job_name") or d.name)
        meta["job_name"] = jname
        rank = _drive_priority_rank(d)
        prev = by_name.get(jname)
        if prev is None or rank < prev[0]:
            by_name[jname] = (rank, d, meta)

    ordered = sorted(
        by_name.values(),
        key=lambda item: (item[2].get("created_at") or "", -item[0][2]),
        reverse=True,
    )
    return [(d, meta) for _, d, meta in ordered]


def _list_archives() -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for job_dir, meta in _discover_archives():
        merged, _ = _merge_disc_overrides(meta, job_dir)
        merged["archive_dir"] = str(job_dir)
        items.append(merged)
    return items


def _find_archive_dir(name: str) -> Path:
    for job_dir, meta in _discover_archives():
        if meta.get("job_name") == name or job_dir.name == name:
            return job_dir
    raise FileNotFoundError(f"未找到归档: {name}")


def _disk_usage_for_path(p: Path):
    cur = p
    while not cur.exists():
        if cur.parent == cur:
            break
        cur = cur.parent
    return shutil.disk_usage(cur if cur.exists() else Path("C:\\"))


def _browse_windows_path(raw_path: str) -> Dict[str, Any]:
    raw = (raw_path or "").strip()
    if not raw:
        return {"path": "", "parent": "", "entries": win_platform.list_local_drives()}
    if re.fullmatch(r"[A-Za-z]:", raw):
        raw += "\\"
    target = Path(raw)
    if not target.is_absolute():
        target = SOURCE_ROOT / raw
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"目录不存在或不可访问: {target}")
    parent = "" if target == target.parent else str(target.parent)
    entries: List[Dict[str, Any]] = []
    for child in target.iterdir():
        low = child.name.lower()
        if low in _HIDDEN_NAMES or child.name.startswith((".", "#", "$")):
            continue
        try:
            st = child.lstat()
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs & 0x4:  # FILE_ATTRIBUTE_SYSTEM
                continue
            is_dir = child.is_dir()
            entries.append({
                "name": child.name,
                "rel": str(child),
                "is_dir": is_dir,
                "size": 0 if is_dir else st.st_size,
                "size_human": "目录" if is_dir else engine.human_bytes(st.st_size),
            })
        except OSError:
            continue
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    return {"path": str(target), "parent": parent, "entries": entries}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length > 0 else b"{}"
        if not body.strip():
            return {}
        return json.loads(body.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                html = (STATIC_DIR / "index.html").read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if path == "/api/info":
                cfg = _get_settings_snapshot()
                out_root = Path(cfg.get("output_root") or str(DEFAULT_OUTPUT_ROOT))
                du = _disk_usage_for_path(out_root)
                mem = win_platform.get_memory_info()
                tools = {
                    k: win_platform.find_tool(k)
                    for k in ("imgburn", "par2", "par2j64", "dvdisaster", "tar", "7z")
                }
                self._send_json({
                    "platform": "windows",
                    "cpu_count": os.cpu_count() or 1,
                    "source_root": str(SOURCE_ROOT),
                    "output_root": str(out_root),
                    "extra_archive_roots": cfg.get("extra_archive_roots", []),
                    "disk_total_human": engine.human_bytes(du.total),
                    "disk_free_human": engine.human_bytes(du.free),
                    "disk_free_bytes": du.free,
                    "mem_total_human": engine.human_bytes(mem["total"]),
                    "mem_used_human": engine.human_bytes(mem["used"]),
                    "mem_avail_human": engine.human_bytes(mem["avail"]),
                    "mem_pct": mem["pct"],
                    "media_profiles": engine.MEDIA_PROFILES,
                    "tools": tools,
                })
                return

            if path == "/api/browse":
                raw_p = qs.get("path", [""])[0]
                self._send_json(_browse_windows_path(raw_p))
                return

            if path == "/api/jobs":
                with _LOCK:
                    jobs = [dict(j) for j in sorted(_JOBS.values(), key=lambda x: x["created_at"], reverse=True)]
                has_internal_burn = any(j.get("status") == "running" and j.get("kind") == "burn" for j in jobs)
                has_internal_verify = any(j.get("status") == "running" and j.get("kind") == "verify" for j in jobs)
                ver = win_platform.get_live_verify_telemetry()
                if has_internal_verify and ver:
                    eta_s = f" · 剩余 {ver['eta_min']:.1f} min" if ver.get("eta_min") is not None else ""
                    spd_s = f"{ver['mbps']:.2f} MB/s @{ver['mult']:.2f}x" if ver["mbps"] > 0 else "测速中..."
                    for j in jobs:
                        if j.get("status") == "running" and j.get("kind") == "verify":
                            j["burn_status"] = f"正在读盘校验 {ver['label']} ({ver['layer']}) · {ver['gib']:.2f}/{ver['total_gib']:.2f} GiB · {spd_s}{eta_s}"
                            break
                if not has_internal_burn:
                    ext = win_platform.get_external_imgburn_telemetry()
                    if ext:
                        eta_s = f" · 剩余 {ext['eta_min']:.1f} min" if ext.get("eta_min") is not None else ""
                        spd_s = f"{ext['mbps']:.2f} MB/s @{ext['mult']:.2f}x" if ext["mbps"] > 0 else "测速中..."
                        jobs.insert(0, {
                            "id": "external_imgburn",
                            "kind": "burn",
                            "title": f"正在刻录 {ext['label']} -> {ext['dest']} (ImgBurn PID {ext['pid']})",
                            "status": "running",
                            "stage": "burning",
                            "progress": ext["pct"],
                            "stream_burn": False,
                            "burn_status": f"正在刻录 {ext['label']} ({ext['layer']}) · {ext['gib']:.2f}/{ext['total_gib']:.2f} GiB · {spd_s}{eta_s}",
                            "autoburn_stopped": False,
                            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "finished_at": None,
                            "result": None,
                            "error": None,
                        })
                    elif (not has_internal_verify) and ver:
                        eta_s = f" · 剩余 {ver['eta_min']:.1f} min" if ver.get("eta_min") is not None else ""
                        spd_s = f"{ver['mbps']:.2f} MB/s @{ver['mult']:.2f}x" if ver["mbps"] > 0 else "测速中..."
                        jobs.insert(0, {
                            "id": "external_verify",
                            "kind": "verify",
                            "title": f"正在全盘校验 {ver['label']} ({ver['dest']})",
                            "status": "running",
                            "stage": "verifying",
                            "progress": ver["pct"],
                            "stream_burn": False,
                            "burn_status": f"正在读盘校验 {ver['label']} ({ver['layer']}) · {ver['gib']:.2f}/{ver['total_gib']:.2f} GiB · {spd_s}{eta_s}",
                            "autoburn_stopped": False,
                            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "finished_at": None,
                            "result": None,
                            "error": None,
                        })
                self._send_json({"jobs": jobs})
                return

            if path.startswith("/api/jobs/"):
                jid = urllib.parse.unquote(path.split("/api/jobs/", 1)[1]).strip("/")
                if jid == "external_imgburn":
                    ext = win_platform.get_external_imgburn_telemetry()
                    if not ext:
                        self._send_json({"job": {"id": "external_imgburn", "kind": "burn", "title": "外部 ImgBurn 刻录任务", "status": "done", "stage": "done", "progress": 100.0, "burn_status": "ImgBurn 进程已退出"}, "log": "[外部 ImgBurn 刻录进程已退出]"})
                        return
                    eta_s = f" · 剩余 {ext['eta_min']:.1f} min" if ext.get("eta_min") is not None else ""
                    spd_s = f"{ext['mbps']:.2f} MB/s @{ext['mult']:.2f}x" if ext["mbps"] > 0 else "测速中..."
                    job_obj = {
                        "id": "external_imgburn",
                        "kind": "burn",
                        "title": f"正在刻录 {ext['label']} -> {ext['dest']} (ImgBurn PID {ext['pid']})",
                        "status": "running",
                        "stage": "burning",
                        "progress": ext["pct"],
                        "stream_burn": False,
                        "burn_status": f"正在刻录 {ext['label']} ({ext['layer']}) · {ext['gib']:.2f}/{ext['total_gib']:.2f} GiB · {spd_s}{eta_s}",
                        "autoburn_stopped": False,
                        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    self._send_json({"job": job_obj, "log": "\n".join(ext.get("logs") or [])})
                    return
                if jid == "external_verify":
                    ver = win_platform.get_live_verify_telemetry()
                    if not ver:
                        self._send_json({"job": {"id": "external_verify", "kind": "verify", "title": "全盘 SHA256 校验任务", "status": "done", "stage": "done", "progress": 100.0, "burn_status": "读盘校验已结束"}, "log": "[全盘 SHA256 校验进程已结束]"})
                        return
                    eta_s = f" · 剩余 {ver['eta_min']:.1f} min" if ver.get("eta_min") is not None else ""
                    spd_s = f"{ver['mbps']:.2f} MB/s @{ver['mult']:.2f}x" if ver["mbps"] > 0 else "测速中..."
                    job_obj = {
                        "id": "external_verify",
                        "kind": "verify",
                        "title": f"正在全盘校验 {ver['label']} ({ver['dest']})",
                        "status": "running",
                        "stage": "verifying",
                        "progress": ver["pct"],
                        "stream_burn": False,
                        "burn_status": f"正在读盘校验 {ver['label']} ({ver['layer']}) · {ver['gib']:.2f}/{ver['total_gib']:.2f} GiB · {spd_s}{eta_s}",
                        "autoburn_stopped": False,
                        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    self._send_json({"job": job_obj, "log": "\n".join(ver.get("logs") or [])})
                    return
                with _LOCK:
                    job = _JOBS.get(jid)
                if not job:
                    self._send_json({"error": "任务不存在"}, 404)
                    return
                self._send_json({"job": job, "log": _read_log_tail(jid, 300)})
                return

            if path == "/api/archives":
                self._send_json({"archives": _list_archives()})
                return

            if path == "/api/drives":
                drives = engine.list_optical_drives()
                ext = win_platform.get_external_imgburn_telemetry()
                if ext:
                    for drv in drives:
                        if drv.get("disc_status") == "burning":
                            drv["telemetry"] = {k: v for k, v in ext.items() if k != "logs"}
                self._send_json({"drives": drives})
                return

            if path == "/api/settings":
                self._send_json(_get_settings_snapshot())
                return

            self._send_json({"error": "Not Found"}, 404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, 400)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json()

            if path == "/api/plan":
                raw_rels = body.get("source_rels") or body.get("source_rel", "")
                srcs = engine.resolve_source_paths(SOURCE_ROOT, raw_rels)
                plan = engine.plan_archive(
                    srcs,
                    media=body.get("media", "bd50"),
                    parity_discs=int(body.get("parity_discs", 2)),
                    use_dvdisaster=bool(body.get("use_dvdisaster", False)),
                )
                stats = plan.get("source_stats") or {}
                src_bytes = int(stats.get("total_bytes") or 0)
                usable_per_disc = int(plan.get("usable_per_disc_bytes") or 0)
                data_est = int(src_bytes * 1.005) + 16 * 1024 * 1024
                parity_est = int(plan.get("parity_discs") or 0) * (
                    min(usable_per_disc, data_est) if usable_per_disc > 0 else data_est
                )
                est_output_bytes = data_est + parity_est
                if bool(body.get("make_iso", False)):
                    est_output_bytes *= 2
                plan["source_count"] = len(srcs)
                plan["source_human"] = stats.get("human") or engine.human_bytes(src_bytes)
                plan["files"] = int(stats.get("files") or 0)
                plan["est_output_bytes"] = est_output_bytes
                plan["est_output_human"] = engine.human_bytes(est_output_bytes)
                self._send_json(plan)
                return

            if path == "/api/drives/eject":
                dev = body.get("device") or "E:"
                self._send_json(engine.eject_drive(dev))
                return

            if path in ("/api/drives/open", "/api/drives/mount"):
                dev = body.get("device") or "E:"
                self._send_json(engine.open_drive_in_explorer(dev))
                return

            if path == "/api/drives/umount":
                self._send_json({"ok": True, "message": "Windows 无需手动卸载光盘"})
                return

            if path == "/api/settings":
                self._handle_post_settings(body)
                return

            if path == "/api/abort-all":
                now_str = time.strftime("%Y-%m-%d %H:%M:%S")
                stopped_job_ids: List[str] = []
                with _LOCK:
                    events = list(_STOP_EVENTS.values())
                    for jid, job in _JOBS.items():
                        if job.get("status") == "running":
                            job["status"] = "stopped"
                            job["stage"] = "aborted"
                            job["burn_status"] = "已强制终止"
                            job["error"] = "用户触发强制终止一切动作"
                            job["finished_at"] = now_str
                            stopped_job_ids.append(jid)
                    _save_jobs()
                for ev in events:
                    ev.set()
                for jid in stopped_job_ids:
                    _append_log(jid, "[ABORT] 用户触发强制终止一切动作")
                proc_res = win_platform.terminate_all_active_processes()
                self._send_json({
                    "ok": True,
                    "stopped_jobs": len(stopped_job_ids),
                    "stopped_job_ids": stopped_job_ids,
                    "killed_pids": proc_res.get("killed_pids", []),
                    "killed_images": proc_res.get("killed_images", []),
                })
                return

            if path == "/api/jobs":
                out_root = _get_output_root()
                out_root.mkdir(parents=True, exist_ok=True)
                raw_rels = body.get("source_rels") or body.get("source_rel", "")
                if isinstance(raw_rels, list):
                    rel_list = [str(x).strip() for x in raw_rels if str(x).strip()]
                else:
                    rel_list = [s.strip() for s in re.split(r"[\r\n|]+", str(raw_rels)) if s.strip()]
                disp_rel = (
                    rel_list[0]
                    if len(rel_list) == 1
                    else (f"{rel_list[0]} 等 {len(rel_list)} 项" if rel_list else "")
                )
                cfg = engine.ArchiveConfig(
                    source_rel=disp_rel,
                    source_rels=rel_list or None,
                    job_name=body.get("job_name", f"{time.strftime('%Y%m%d')}归档_x/n"),
                    media=body.get("media", "bd50"),
                    parity_discs=int(body.get("parity_discs", 2)),
                    pack_format=body.get("pack_format", "tar"),
                    make_iso=bool(body.get("make_iso", False)),
                    use_dvdisaster=bool(body.get("use_dvdisaster", False)),
                    include_capsule=bool(body.get("include_capsule", True)),
                    threads=int(body.get("threads", 0)),
                    stream_burn=bool(body.get("stream_burn", False)),
                    burn_device=body.get("burn_device") or "E:",
                    burn_speed=0 if str(body.get("burn_speed", 6)).strip().upper() == "MAX" else int(body.get("burn_speed", 6)),
                    burn_verify=bool(body.get("burn_verify", True)),
                    burn_eject=bool(body.get("burn_eject", False)),
                    burn_disable_spare=bool(body.get("burn_disable_spare", True)),
                    burn_auto_next=bool(body.get("burn_auto_next", True)),
                )
                mode_tag = " [边生成边刻录]" if cfg.stream_burn else ""
                rec = _start_bg_job(
                    "create",
                    f"归档 {cfg.job_name} ({cfg.source_rel}){mode_tag}",
                    lambda log_cb, prog_cb, bstat_cb, stop_ev: engine.create_archive(
                        cfg, SOURCE_ROOT, out_root, CAPSULE_DIR,
                        log_cb, prog_cb,
                        burn_status_cb=bstat_cb,
                        stop_autoburn_event=stop_ev,
                    ),
                    stream_burn=cfg.stream_burn,
                )
                self._send_json({"job": rec}, 201)
                return

            if path.startswith("/api/jobs/") and path.endswith("/dismiss"):
                jid = urllib.parse.unquote(path[len("/api/jobs/"): -len("/dismiss")]).strip("/")
                with _LOCK:
                    job = _JOBS.get(jid)
                    if job and job.get("status") == "running":
                        self._send_json({"error": "运行中的任务不可关闭"}, 400)
                        return
                    if jid in _JOBS:
                        _JOBS.pop(jid, None)
                        _save_jobs()
                (LOGS_DIR / f"{jid}.log").unlink(missing_ok=True)
                self._send_json({"ok": True, "job_id": jid})
                return

            if path.startswith("/api/jobs/") and path.endswith("/stop"):
                jid = urllib.parse.unquote(path[len("/api/jobs/"): -len("/stop")]).strip("/")
                if jid == "external_verify":
                    ver = win_platform.get_live_verify_telemetry()
                    if ver and ver.get("pid"):
                        subprocess.run(
                            ["taskkill", "/PID", str(ver["pid"]), "/F"],
                            creationflags=win_platform.CREATE_NO_WINDOW,
                            capture_output=True,
                        )
                    try:
                        win_platform._EXT_VERIFY_FILE.unlink(missing_ok=True)
                    except Exception:
                        pass
                    self._send_json({"ok": True, "job_id": jid})
                    return
                with _LOCK:
                    ev = _STOP_EVENTS.get(jid)
                    if jid in _JOBS and _JOBS[jid].get("status") == "running":
                        _JOBS[jid]["burn_status"] = "正在暂停/停止校验..."
                        _save_jobs()
                if ev:
                    ev.set()
                    self._send_json({"ok": True, "job_id": jid})
                else:
                    self._send_json({"error": "该任务不支持中断或已结束"}, 400)
                return

            if path.startswith("/api/jobs/") and path.endswith("/stop-autoburn"):
                jid = urllib.parse.unquote(path[len("/api/jobs/"): -len("/stop-autoburn")]).strip("/")
                with _LOCK:
                    ev = _STOP_EVENTS.get(jid)
                    if jid in _JOBS:
                        _JOBS[jid]["autoburn_stopped"] = True
                        _JOBS[jid]["burn_status"] = "已停止自动连刻（已生成盘可手动点刻录）"
                        _save_jobs()
                if ev:
                    ev.set()
                self._send_json({"ok": True, "job_id": jid})
                return

            if path.startswith("/api/archives/") and path.endswith("/link-disc"):
                name = urllib.parse.unquote(path[len("/api/archives/"): -len("/link-disc")]).strip("/")
                self._handle_link_disc(name, body)
                return

            if path.startswith("/api/archives/") and path.endswith("/mark-disc"):
                name = urllib.parse.unquote(path[len("/api/archives/"): -len("/mark-disc")]).strip("/")
                job_dir = _find_archive_dir(name)
                _sync_disc_overrides_to_meta(job_dir, name)
                disc_label = str(body.get("disc_label") or "").strip()
                if not disc_label:
                    raise ValueError("缺少盘位参数 disc_label")
                burned = bool(body.get("burned", True))
                meta_path = job_dir / "bdvault_meta.json"
                if not meta_path.is_file():
                    raise FileNotFoundError(f"未找到归档元数据: {meta_path}")
                now_str = time.strftime("%Y-%m-%d %H:%M:%S")
                found = False
                with engine._META_LOCK:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    for d in meta.get("discs", []):
                        if d.get("label") == disc_label:
                            found = True
                            d["burned"] = burned
                            if burned:
                                if not d.get("burned_at"):
                                    d["burned_at"] = f"{now_str} (手动)"
                                if "verified" in body:
                                    d["verified"] = bool(body["verified"])
                            else:
                                d["verified"] = False
                                d["burned_at"] = None
                            break
                    if not found:
                        raise ValueError(f"归档 {name} 中不存在盘位: {disc_label}")
                    engine._atomic_write_json(meta_path, meta)
                self._send_json({"ok": True, "job_name": name, "disc_label": disc_label, "burned": burned})
                return

            if path.startswith("/api/archives/") and path.endswith("/verify-disc"):
                if win_platform.is_imgburn_running():
                    self._send_json({"error": "当前 ImgBurn 正在刻录中，禁止并发读盘校验"}, 409)
                    return
                name = urllib.parse.unquote(path[len("/api/archives/"): -len("/verify-disc")]).strip("/")
                job_dir = _find_archive_dir(name)
                _sync_disc_overrides_to_meta(job_dir, name)
                disc_label = str(body.get("disc_label") or "").strip()
                if not disc_label:
                    raise ValueError("缺少盘位参数 disc_label")
                device = body.get("device") or "E:"
                resume = bool(body.get("resume", True))
                cp_dir = STATE_ROOT / "verify_checkpoints"
                rec = _start_bg_job(
                    "verify",
                    f"全盘校验 {name} / {disc_label} ({device})",
                    lambda log_cb, prog_cb, bstat_cb, stop_ev: engine.verify_optical_disc(
                        job_dir, disc_label,
                        device=device, resume=resume,
                        log_cb=log_cb, progress_cb=prog_cb,
                        stop_event=stop_ev, checkpoint_dir=cp_dir,
                    ),
                )
                self._send_json({"job": rec}, 201)
                return

            if path.startswith("/api/archives/") and path.endswith("/burn"):
                if win_platform.is_imgburn_running():
                    self._send_json(
                        {"error": "当前已有 ImgBurn 正在运行/刻录，请等待结束后再提交新刻录任务"},
                        409,
                    )
                    return
                name = urllib.parse.unquote(path[len("/api/archives/"): -len("/burn")]).strip("/")
                job_dir = _find_archive_dir(name)
                _sync_disc_overrides_to_meta(job_dir, name)
                disc_label = str(body.get("disc_label") or "").strip()
                if not disc_label:
                    raise ValueError("缺少盘位参数 disc_label")
                device = body.get("device") or "E:"
                speed = 0 if str(body.get("speed", 6)).strip().upper() == "MAX" else int(body.get("speed", 6))
                verify = bool(body.get("verify", True))
                auto_eject = bool(body.get("auto_eject", False))
                disable_spare = bool(body.get("disable_spare", True))
                rec = _start_bg_job(
                    "burn",
                    f"刻录 {name} / {disc_label} -> {device}",
                    lambda log_cb, prog_cb, bstat_cb, stop_ev: engine.burn_disc(
                        job_dir, disc_label,
                        device=device, speed=speed, verify=verify,
                        auto_eject=auto_eject, disable_spare=disable_spare,
                        log_cb=log_cb, progress_cb=prog_cb,
                        stop_event=stop_ev,
                    ),
                )
                self._send_json({"job": rec}, 201)
                return

            if path.startswith("/api/archives/") and path.endswith("/finish-par2"):
                name = urllib.parse.unquote(path[len("/api/archives/"): -len("/finish-par2")]).strip("/")
                job_dir = _find_archive_dir(name)
                rec = _start_bg_job(
                    "par2",
                    f"补算 PAR2 校验盘 {name}",
                    lambda log_cb, prog_cb, bstat_cb, stop_ev: engine.finish_archive_par2(
                        job_dir, CAPSULE_DIR, log_cb, prog_cb
                    ),
                )
                self._send_json({"job": rec}, 201)
                return

            if path.startswith("/api/archives/") and path.endswith("/verify"):
                name = urllib.parse.unquote(path[len("/api/archives/"): -len("/verify")]).strip("/")
                job_dir = _find_archive_dir(name)
                _sync_disc_overrides_to_meta(job_dir, name)
                rec = _start_bg_job(
                    "verify",
                    f"校验归档 {name}",
                    lambda log_cb, prog_cb, bstat_cb, stop_ev: engine.verify_archive(job_dir, log_cb),
                )
                self._send_json({"job": rec}, 201)
                return

            if path.startswith("/api/archives/") and path.endswith("/drill"):
                name = urllib.parse.unquote(path[len("/api/archives/"): -len("/drill")]).strip("/")
                job_dir = _find_archive_dir(name)
                _sync_disc_overrides_to_meta(job_dir, name)
                drop = body.get("drop_discs") or ["DISC_D01"]
                rec = _start_bg_job(
                    "drill",
                    f"毁盘演练 {name} (销毁 {','.join(drop)})",
                    lambda log_cb, prog_cb, bstat_cb, stop_ev: engine.drill_disaster_recovery(
                        job_dir, drop, log_cb
                    ),
                )
                self._send_json({"job": rec}, 201)
                return

            self._send_json({"error": "Not Found"}, 404)
        except Exception as exc:
            self._send_json({"error": str(exc)}, 400)

    def _handle_post_settings(self, body: Dict[str, Any]) -> None:
        _get_settings_snapshot()
        with _LOCK:
            if "output_root" in body and str(body["output_root"]).strip():
                _SETTINGS["output_root"] = str(Path(str(body["output_root"]).strip()))
            if isinstance(body.get("extra_archive_roots"), list):
                cleaned: List[str] = []
                for item in body["extra_archive_roots"]:
                    s = str(item or "").strip()
                    if s and s not in cleaned:
                        cleaned.append(s)
                _SETTINGS["extra_archive_roots"] = cleaned
            add_root = str(body.get("add_archive_root") or "").strip()
            if add_root:
                p = Path(add_root)
                if not p.exists() or not p.is_dir():
                    raise FileNotFoundError(f"归档目录不存在: {p}")
                norm = str(p)
                if norm not in _SETTINGS["extra_archive_roots"]:
                    _SETTINGS["extra_archive_roots"].insert(0, norm)
            rem_root = str(body.get("remove_archive_root") or "").strip()
            if rem_root:
                _SETTINGS["extra_archive_roots"] = [
                    x for x in _SETTINGS["extra_archive_roots"]
                    if os.path.normcase(x) != os.path.normcase(rem_root)
                ]
            if isinstance(body.get("disc_overrides"), dict):
                _SETTINGS["disc_overrides"] = body["disc_overrides"]
            _save_settings_locked()
            snap = json.loads(json.dumps(_SETTINGS))
        self._send_json({"ok": True, "settings": snap})

    def _handle_link_disc(self, name: str, body: Dict[str, Any]) -> None:
        disc_label = str(body.get("disc_label") or "").strip()
        dir_path = str(body.get("dir_path") or "").strip()
        if not disc_label or not re.fullmatch(r"[A-Za-z0-9_.-]+", disc_label):
            raise ValueError("无效盘位名称（如 DISC_P01）")
        if not dir_path:
            raise ValueError("请提供盘位目录绝对路径")
        custom_path = Path(dir_path)
        if not custom_path.exists() or not custom_path.is_dir():
            raise FileNotFoundError(f"盘位目录不存在: {custom_path}")
        job_dir = _find_archive_dir(name)
        _get_settings_snapshot()
        with _LOCK:
            overrides = _SETTINGS.setdefault("disc_overrides", {})
            job_map = overrides.setdefault(name, {})
            job_map[disc_label] = str(custom_path)
            _save_settings_locked()
        _sync_disc_overrides_to_meta(job_dir, name, force_override=True)
        self._send_json({
            "ok": True,
            "job_name": name,
            "disc_label": disc_label,
            "custom_dir": str(custom_path),
        })


def main() -> None:
    _load_settings()
    _load_jobs()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"BD-VAULT Windows Web UI listening on http://{HOST}:{PORT}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBD-VAULT Web UI stopped.", flush=True)
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
