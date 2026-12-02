#!/usr/bin/env python3
"""bd-vault 核心引擎 (Windows 原生版)：跨蓝光光盘均匀分块 + PAR2 纠删码 + 时间胶囊 + ImgBurn 刻录。"""

from __future__ import annotations

import codecs
import hashlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

try:
    from . import win_platform, win_burner
except ImportError:
    import win_platform  # type: ignore[no-redef]
    import win_burner  # type: ignore[no-redef]

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

# 各类蓝光介质标称容量与安全净数据上限（保持与已有归档 100% 兼容）
MEDIA_PROFILES: Dict[str, Dict] = {
    "bd50": {
        "name": "50GB 蓝光盘 (BD-R DL, 含 Spare Area 45.11 GiB；关闭 Spare Area 物理可用达 46.61 GiB)",
        "raw_bytes": 50_050_629_632,
        "safe_bytes": 45900 * MIB,       # 12 x 3820 MiB = 44.77 GiB (兼容含/不含 Spare Area 的全部 BD-R DL)
        "safe_bytes_ecc": 38300 * MIB,   # 10 x 3820 MiB = 37.30 GiB (其余 ~7.71 GiB 留给 dvdisaster RS03 扇区纠错)
        "dvdisaster_size": "23600000",   # 23,600,000 扇区 = 45.01 GiB
        "chunk_mib": 3820,               # 3.73 GiB (< 4 GiB)
    },
    "bd25": {
        "name": "25GB 蓝光盘 (BD-R SL, 物理 23.31 GiB)",
        "raw_bytes": 25_025_314_816,
        "safe_bytes": 23100 * MIB,       # 6 x 3840 MiB = 22.50 GiB
        "safe_bytes_ecc": 19300 * MIB,   # 5 x 3840 MiB = 18.75 GiB
        "dvdisaster_size": "11750000",   # 11,750,000 扇区 = 22.41 GiB
        "chunk_mib": 3840,
    },
    "bd100": {
        "name": "100GB 蓝光盘 (BDXL TL, 物理 93.23 GiB)",
        "raw_bytes": 100_103_356_416,
        "safe_bytes": 93200 * MIB,       # 24 x 3880 MiB = 90.94 GiB
        "safe_bytes_ecc": 77700 * MIB,   # 20 x 3880 MiB = 75.78 GiB
        "dvdisaster_size": "BDXL3",
        "chunk_mib": 3880,
    },
    "test50m": {
        "name": "测试模式 (模拟 50 MiB 小盘，用于快速演练)",
        "raw_bytes": 52 * MIB,
        "safe_bytes": 40 * MIB,
        "safe_bytes_ecc": 32 * MIB,
        "dvdisaster_size": "15%",
        "chunk_mib": 10,
    },
}


def human_bytes(n: int) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    v = float(n)
    for u in units:
        if v < 1024.0 or u == units[-1]:
            return f"{v:.2f} {u}"
        v /= 1024.0
    return f"{n} B"


def safe_subpath(root: Path, rel: str) -> Path:
    root_res = root.resolve()
    clean = (rel or "").strip().lstrip("/\\")
    target = (root_res / clean).resolve()
    if target != root_res and root_res not in target.parents:
        raise ValueError(f"非法路径越界: {rel}")
    return target


def resolve_source_path(source_root: Path, rel_or_abs: str) -> Path:
    """解析源目录路径：Windows 下支持绝对路径（禁止直接选盘符根目录如 C:\\）及相对路径。"""
    raw = (rel_or_abs or "").strip()
    if not raw:
        root_res = source_root.resolve()
        if root_res.parent == root_res:
            raise ValueError("请指定具体子目录，不可直接归档整个磁盘根目录")
        return root_res

    is_win_drive = len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":"
    is_unc = raw.startswith("\\\\")
    if is_win_drive or is_unc:
        if is_win_drive:
            if len(raw) == 2:
                raise ValueError(f"安全限制：禁止直接归档磁盘根目录 ({raw})，请选择具体子目录")
            if raw[2] not in ("\\", "/"):
                raise ValueError(f"请提供完整的 Windows 绝对路径（例如 {raw[:2]}\\子目录）: {raw}")
        target = Path(raw).resolve()
        if target.parent == target:
            raise ValueError(f"安全限制：禁止直接归档磁盘根目录 ({target})，请选择具体子目录")
        return target

    target = safe_subpath(source_root, raw)
    if target.parent == target:
        raise ValueError(f"安全限制：禁止直接归档磁盘根目录 ({target})，请选择具体子目录")
    return target


def resolve_disc_dir(job_dir: Path, disc_info: Dict) -> Path:
    """优先使用跨盘位 custom_dir（非空且目录存在），否则回退至 job_dir/DISCS/<label>。"""
    custom = (disc_info.get("custom_dir") or "").strip()
    if custom:
        p = Path(custom)
        if p.exists():
            return p
    return job_dir / "DISCS" / disc_info["label"]


def resolve_source_paths(
    source_root: Path,
    rels_or_str: Union[str, Sequence[str]],
) -> List[Path]:
    """解析单个或多个源路径，自动去重并校验父子目录重叠与顶层重名冲突。"""
    if isinstance(rels_or_str, (list, tuple)):
        raw_items = [str(x).strip() for x in rels_or_str if str(x).strip()]
    else:
        raw_items = [s.strip() for s in re.split(r"[\r\n|]+", str(rels_or_str or "")) if s.strip()]
    if not raw_items:
        return [resolve_source_path(source_root, "")]

    resolved: List[Path] = []
    seen_norm: set = set()
    for raw in raw_items:
        p = resolve_source_path(source_root, raw)
        key = os.path.normcase(str(p))
        if key not in seen_norm:
            seen_norm.add(key)
            resolved.append(p)

    for i, p1 in enumerate(resolved):
        for j, p2 in enumerate(resolved):
            if i == j:
                continue
            try:
                p2.relative_to(p1)
                raise ValueError(f"所选目录存在父子包含重叠：{p1} 已包含 {p2}，请移除重复子项")
            except ValueError as exc:
                if "父子包含重叠" in str(exc):
                    raise

    if len(resolved) > 1:
        name_map: Dict[str, Path] = {}
        for p in resolved:
            nk = p.name.lower()
            if nk in name_map:
                raise ValueError(
                    f"多选路径中存在同名顶层项 '{p.name}'（{name_map[nk]} 与 {p}），归档根目录将冲突，请分开归档或重命名"
                )
            name_map[nk] = p
    return resolved


def scan_source_stats(source_path: Union[Path, Sequence[Path]]) -> Dict:
    """快速统计单个或多个源目录/文件的文件数与总字节数。"""
    paths = list(source_path) if isinstance(source_path, (list, tuple)) else [source_path]
    if not paths:
        raise ValueError("未指定任何源路径")
    files = 0
    dirs = 0
    total = 0
    for sp in paths:
        if not sp.exists():
            raise FileNotFoundError(f"源路径不存在: {sp}")
        if sp.is_file():
            files += 1
            total += sp.stat().st_size
            continue
        for root, dnames, fnames in os.walk(sp):
            dirs += len(dnames)
            for fn in fnames:
                fp = os.path.join(root, fn)
                try:
                    st = os.lstat(fp)
                    if os.path.isfile(fp) and not os.path.islink(fp):
                        files += 1
                        total += st.st_size
                except OSError:
                    continue
    return {"files": files, "dirs": dirs, "sources": len(paths), "total_bytes": total, "human": human_bytes(total)}


@dataclass
class ArchiveConfig:
    source_rel: str
    job_name: str
    media: str = "bd50"
    parity_discs: int = 2
    pack_format: str = "tar"       # "tar" (推荐, 最长寿零依赖) 或 "7z" (7z -mx=0 仅存储)
    make_iso: bool = False         # 默认不预生成保留全量 ISO（若开护甲则刻录单盘时按需生成、刻完即删）
    use_dvdisaster: bool = False   # 默认关闭单盘 dvdisaster RS03 护甲（按需勾选，开启将占用约 17% 空间）
    include_capsule: bool = True   # 是否随盘附带“时间胶囊”离线恢复工具包
    threads: int = 0               # 0 表示自动使用全部 CPU 核
    stream_burn: bool = False      # 边生成边写入：第 1 张盘打包满立刻开刻，同时后台继续生成后续盘与 PAR2
    burn_device: str = "E:"
    burn_speed: int = 6            # Windows ImgBurn 默认 6x 刻录倍速
    burn_verify: bool = True
    burn_eject: bool = False       # 默认关闭刻完自动弹盘
    burn_disable_spare: bool = True  # BD-R DL 关闭 Spare Area 可用达 46.61 GiB 且显著提速
    burn_auto_next: bool = True    # 换入新空白盘自动续刻下一张
    source_rels: Optional[List[str]] = None  # 多选源目录/文件路径列表


def _normalize_job_base(raw_name: str) -> str:
    """将用户输入如 '20261129归档_x/n' 规范化为合法基底归档名 '20261129归档'。"""
    s = (raw_name or "").strip()
    for pat in ("_x/n", "_X/N", "_{x}/{n}", "_x-n", "x/n"):
        if s.endswith(pat):
            s = s[: -len(pat)].rstrip("_- ")
            break
    safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in s).strip("_")
    return safe or f"{time.strftime('%Y%m%d')}归档"


def _make_udf_vol_id(display_name: str, fallback: str) -> str:
    """生成合法 UDF/ISO 卷标（将 '/' 转为 '-' 且严格 <= 32 UTF-8 字节）。"""
    cand = (display_name or fallback).replace("/", "-").replace("\\", "-").strip()
    out = ""
    for ch in cand:
        if len((out + ch).encode("utf-8")) > 32:
            break
        out += ch
    return out or fallback[:32]


_META_LOCK = threading.Lock()
_BURN_LOCKS_GUARD = threading.Lock()
_BURN_LOCKS: Dict[str, threading.Lock] = {}


def _detect_par2_memory_mb() -> int:
    """动态探测宿主机可用物理内存，保留系统与刻录缓冲防 OOM，其余交给 par2。"""
    try:
        mem = win_platform.get_memory_info()
        avail_mb = int(mem.get("avail", 0)) // MIB
        if avail_mb > 0:
            reserve_mb = 2048 if avail_mb > 6144 else 1024
            return max(1024, avail_mb - reserve_mb)
    except Exception:
        pass
    return 8192


def _get_burn_lock(device: str) -> threading.Lock:
    with _BURN_LOCKS_GUARD:
        lk = _BURN_LOCKS.get(device)
        if lk is None:
            lk = threading.Lock()
            _BURN_LOCKS[device] = lk
        return lk


def _atomic_write_json(target: Path, payload: Dict) -> None:
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(4):
        try:
            tmp.replace(target)
            return
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.05)


def _save_meta_merged(meta_path: Path, meta: Dict) -> Dict:
    """线程安全且原子地写入 bdvault_meta.json，保留已持久化的刻录/校验状态与 custom_dir。"""
    with _META_LOCK:
        existing_burn: Dict[str, Dict] = {}
        existing_custom: Dict[str, str] = {}
        if meta_path.exists():
            try:
                old = json.loads(meta_path.read_text(encoding="utf-8"))
                for od in old.get("discs", []):
                    lbl = od.get("label", "")
                    if od.get("burned"):
                        existing_burn[lbl] = {
                            "burned": od.get("burned", False),
                            "verified": od.get("verified", False),
                            "burned_at": od.get("burned_at"),
                            "burn_device": od.get("burn_device"),
                        }
                    if od.get("custom_dir"):
                        existing_custom[lbl] = od["custom_dir"]
            except Exception:
                pass
        for d in meta.get("discs", []):
            lbl = d.get("label", "")
            prev = existing_burn.get(lbl)
            if prev and not d.get("burned"):
                d.update(prev)
            if lbl in existing_custom and not d.get("custom_dir"):
                d["custom_dir"] = existing_custom[lbl]
        _atomic_write_json(meta_path, meta)
        return meta


def compute_par2_params(
    chunk_sizes: List[int],
    chunks_per_disc: int,
    parity_discs: int,
) -> Dict:
    """
    严格按 PAR2 规范计算块大小与恢复块数量：
    1. PAR2 协议最多 32,768 个源块，取安全上限 28,000，确保块大小为 4 字节对齐且运算高效。
    2. 按“最满的一张数据盘所含源块数 × parity_discs”计算总恢复块数，
       100% 保证任意损坏/丢失 parity_discs 张最满光盘均可完整恢复！
    """
    if not chunk_sizes:
        raise ValueError("没有待保护的数据分块")
    total_bytes = sum(chunk_sizes)

    block_size = 256 * 1024 if total_bytes < 512 * MIB else 4 * MIB
    while True:
        total_src_blocks = sum(math.ceil(sz / block_size) for sz in chunk_sizes)
        if total_src_blocks <= 28000:
            break
        block_size *= 2

    disc_blocks: List[int] = []
    for i in range(0, len(chunk_sizes), chunks_per_disc):
        grp = chunk_sizes[i : i + chunks_per_disc]
        disc_blocks.append(sum(math.ceil(sz / block_size) for sz in grp))
    max_blocks_per_disc = max(disc_blocks)
    recovery_blocks = max_blocks_per_disc * parity_discs
    # par2cmdline-turbo -n 参数上限为 31；当 parity_discs * chunks_per_disc > 31 时按 parity_discs 整倍数封顶
    max_par2_files = (31 // max(1, parity_discs)) * parity_discs if parity_discs <= 31 else 31
    recovery_files = min(parity_discs * chunks_per_disc, recovery_blocks, max(parity_discs, max_par2_files))
    if recovery_files < parity_discs:
        recovery_files = max(1, min(parity_discs, recovery_blocks))

    return {
        "block_size": block_size,
        "total_source_blocks": sum(disc_blocks),
        "max_blocks_per_disc": max_blocks_per_disc,
        "recovery_blocks": recovery_blocks,
        "recovery_files": recovery_files,
        "estimated_parity_bytes": recovery_blocks * block_size,
    }


def plan_archive(
    source_path: Union[Path, Sequence[Path]],
    media: str = "bd50",
    parity_discs: int = 2,
    use_dvdisaster: bool = False,
) -> Dict:
    if media not in MEDIA_PROFILES:
        raise ValueError(f"不支持的盘片规格: {media}")
    if parity_discs < 1 or parity_discs > 10:
        raise ValueError("容灾校验盘数量需在 1 ~ 10 张之间")
    prof = MEDIA_PROFILES[media]
    stats = scan_source_stats(source_path)
    safe_bytes = prof["safe_bytes_ecc"] if use_dvdisaster else prof["safe_bytes"]
    chunk_bytes = prof["chunk_mib"] * MIB
    chunks_per_disc = max(1, safe_bytes // chunk_bytes)
    usable_per_disc = chunks_per_disc * chunk_bytes

    est_packed = int(stats["total_bytes"] * 1.005) + 16 * MIB
    est_chunks = max(1, math.ceil(est_packed / chunk_bytes))
    data_discs = max(1, math.ceil(est_chunks / chunks_per_disc))
    total_discs = data_discs + parity_discs

    sim_chunks = [chunk_bytes] * (est_chunks - 1) + [max(1, est_packed - (est_chunks - 1) * chunk_bytes)]
    par2_est = compute_par2_params(sim_chunks, chunks_per_disc, parity_discs)

    return {
        "media": media,
        "media_name": prof["name"],
        "source_stats": stats,
        "source_decimal_gb": round(stats["total_bytes"] / 1e9, 2),
        "raw_per_disc_human": human_bytes(prof["raw_bytes"]),
        "disc_utilization_pct": round((usable_per_disc / prof["raw_bytes"]) * 100.0, 1),
        "chunk_bytes": chunk_bytes,
        "chunk_human": human_bytes(chunk_bytes),
        "chunks_per_disc": chunks_per_disc,
        "usable_per_disc_bytes": usable_per_disc,
        "usable_per_disc_human": human_bytes(usable_per_disc),
        "estimated_chunks": est_chunks,
        "data_discs": data_discs,
        "parity_discs": parity_discs,
        "total_discs": total_discs,
        "tolerance_desc": f"共约 {total_discs} 张光盘（{data_discs} 张数据盘 + {parity_discs} 张校验盘），任意损坏或丢失 {parity_discs} 张整盘均可 100% 恢复",
        "par2_preview": {
            "block_size_human": human_bytes(par2_est["block_size"]),
            "total_source_blocks": par2_est["total_source_blocks"],
            "recovery_blocks": par2_est["recovery_blocks"],
            "estimated_parity_human": human_bytes(par2_est["estimated_parity_bytes"]),
        },
    }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            buf = f.read(16 * MIB)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def run_logged(
    cmd: List[str],
    log_cb: Callable[[str], None],
    cwd: Optional[Path] = None,
    on_line: Optional[Callable[[str], None]] = None,
) -> None:
    log_cb(f"$ {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
        creationflags=win_platform.CREATE_NO_WINDOW,
    )
    win_platform.register_active_process(proc)
    assert proc.stdout is not None
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buf = ""
    last_pct_log = 0.0
    try:
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                buf += decoder.decode(b"", final=True).replace("\r", "\n")
                break
            buf += decoder.decode(chunk, final=False).replace("\r", "\n")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                if on_line:
                    on_line(line)
                if ("% done" in line) or ("estimate finish" in line) or (line.endswith("%")):
                    now = time.time()
                    if now - last_pct_log < 2.0 and not line.endswith("100.0%") and not line.endswith("100%"):
                        continue
                    last_pct_log = now
                log_cb(line)
        if buf.strip():
            s = buf.strip()
            if on_line:
                on_line(s)
            log_cb(s)
    finally:
        proc.stdout.close()
        win_platform.unregister_active_process(proc)
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"命令执行失败 (exit={rc}): {' '.join(cmd)}")


def _require_tool(name: str, hint: str = "") -> str:
    exe = win_platform.find_tool(name)
    if not exe:
        extra = f"（{hint}）" if hint else ""
        raise RuntimeError(f"未找到必需外部工具 '{name}'{extra}")
    return exe


def _dvdisaster_ecc_cmd(iso_path: Path, prof: Dict) -> List[str]:
    """构建多线程 RS03 内嵌护甲命令，调用 tools/dvdisaster 中的 dvdisaster.exe。"""
    dv_exe = _require_tool("dvdisaster", "请检查 tools/dvdisaster 目录或 PATH")
    threads = max(1, os.cpu_count() or 4)
    return [
        dv_exe, "--no-progress",
        "-i", str(iso_path),
        "-mRS03", "-o", "image",
        "-n", prof["dvdisaster_size"],
        "--prefetch-sectors", "512",
        "-x", str(threads),
        "-c",
    ]


def _quote_win_raw(val: str) -> str:
    s = str(val).replace('"', "")
    return f'"{s}"'


def _build_imgburn_iso_cmdline(
    imgburn_exe: str,
    d_dir: Path,
    iso_path: Path,
    vol_id: str,
    log_file: Path,
) -> str:
    """按 Windows 原始命令行规则拼接 ImgBurn BUILD->IMAGEFILE 命令，保留 /SRC "<dir>\\" 单尾反斜杠。"""
    src_dir_str = os.path.abspath(str(d_dir)).rstrip("\\/") + "\\"
    clean_vol = (vol_id or "BD_VAULT").replace('"', "").strip() or "BD_VAULT"
    parts = [
        _quote_win_raw(imgburn_exe),
        "/MODE", "BUILD",
        "/BUILDINPUTMODE", "STANDARD",
        "/BUILDOUTPUTMODE", "IMAGEFILE",
        "/SRC", _quote_win_raw(src_dir_str),
        "/DEST", _quote_win_raw(os.path.abspath(str(iso_path))),
        "/ROOTFOLDER", "YES",
        "/RECURSESUBDIRECTORIES", "YES",
        "/FILESYSTEM", '"UDF"',
        "/UDFREVISION", '"2.50"',
        "/VOLUMELABEL", _quote_win_raw(clean_vol),
        "/OVERWRITE", "YES",
        "/NOIMAGEDETAILS",
        "/START",
        "/CLOSESUCCESS",
        "/LOG", _quote_win_raw(os.path.abspath(str(log_file))),
    ]
    return " ".join(parts)


def _run_build_udf_iso(
    d_dir: Path,
    iso_path: Path,
    vol_id: str,
    log_cb: Callable[[str], None],
) -> None:
    """生成标准 UDF 2.50 ISO 镜像：优先 genisoimage/mkisofs，Windows 默认使用 ImgBurn BUILD->IMAGEFILE。"""
    iso_tool = shutil.which("genisoimage") or shutil.which("mkisofs")
    if iso_tool:
        iso_cmd = [
            iso_tool,
            "-udf", "-J", "-R", "-iso-level", "3", "-allow-limited-size",
            "-V", vol_id,
            "-o", str(iso_path),
            str(d_dir),
        ]
        run_logged(iso_cmd, log_cb)
        return

    if win_platform.is_imgburn_running():
        raise RuntimeError("检测到本机已有 ImgBurn 正在运行/刻录，请等待其结束后再封装 ISO")

    imgburn_exe = win_platform.find_tool("imgburn")
    if not imgburn_exe:
        raise RuntimeError(
            "未安装 genisoimage/mkisofs 且未找到 ImgBurn.exe，无法生成 UDF 2.50 ISO 镜像；"
            "请安装 ImgBurn 或关闭 make_iso 改用目录直刻模式。"
        )
    log_file = iso_path.with_suffix(".imgburn.log")
    log_file.unlink(missing_ok=True)
    cmdline = _build_imgburn_iso_cmdline(imgburn_exe, d_dir, iso_path, vol_id, log_file)
    log_cb(f"使用 ImgBurn 生成标准 UDF 2.50 ISO 镜像 -> {iso_path.name}")
    log_cb(f"$ {cmdline}")
    proc = subprocess.Popen(
        cmdline,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
        creationflags=win_platform.CREATE_NO_WINDOW,
    )
    win_platform.register_active_process(proc)
    assert proc.stdout is not None
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buf = ""
    try:
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                buf += decoder.decode(b"", final=True).replace("\r", "\n")
                break
            buf += decoder.decode(chunk, final=False).replace("\r", "\n")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                if line.strip():
                    log_cb(line.strip())
        if buf.strip():
            log_cb(buf.strip())
    finally:
        proc.stdout.close()
        win_platform.unregister_active_process(proc)
    rc = proc.wait()
    if rc != 0:
        tail = ""
        if log_file.exists():
            text = win_burner._decode_imgburn_bytes(log_file.read_bytes())
            tail = "\n" + "\n".join(text.splitlines()[-20:])
        raise RuntimeError(f"ImgBurn 生成 ISO 失败 (exit={rc}){tail}")
    if not iso_path.exists() or iso_path.stat().st_size == 0:
        raise RuntimeError(f"ImgBurn 执行结束但未产出有效 ISO 文件: {iso_path}")
    log_file.unlink(missing_ok=True)


def write_manifest(source_path: Union[Path, Sequence[Path]], manifest_file: Path) -> int:
    """生成全量文件清单 MANIFEST_ALL.txt，包含相对路径、字节数与修改时间（支持单路径与多路径）。"""
    paths = list(source_path) if isinstance(source_path, (list, tuple)) else [source_path]
    multi = len(paths) > 1
    src_hdr = ", ".join(p.name for p in paths)
    count = 0
    lines: List[str] = [
        "# BD-VAULT ARCHIVE MANIFEST",
        f"# Source: {src_hdr}",
        f"# Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "# Format: <BYTES>\t<MTIME_ISO>\t<RELATIVE_PATH>",
        "",
    ]
    for sp in paths:
        if sp.is_file():
            st = sp.stat()
            mt = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime))
            lines.append(f"{st.st_size}\t{mt}\t{sp.name}")
            count += 1
        else:
            for root, dnames, fnames in os.walk(sp):
                dnames.sort()
                fnames.sort()
                for fn in fnames:
                    fp = Path(root) / fn
                    try:
                        st = fp.lstat()
                        sub_rel = fp.relative_to(sp).as_posix()
                        rel = f"{sp.name}/{sub_rel}" if multi else sub_rel
                        mt = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime))
                        lines.append(f"{st.st_size}\t{mt}\t{rel}")
                        count += 1
                    except OSError:
                        continue
    manifest_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return count


def build_readme_text(meta: Dict) -> str:
    job = meta["job_name"]
    fmt = meta["pack_format"]
    d_cnt = meta["data_discs"]
    p_cnt = meta["parity_discs"]
    t_cnt = meta["total_discs"]
    par2_main = meta["par2_main_file"]
    if fmt == "tar":
        unpack_linux = (
            f"  cat {job}.tar.part.* | tar -xvf -\n"
            f"  # 或者先合并再解压：cat {job}.tar.part.* > {job}.tar && tar -xvf {job}.tar"
        )
        unpack_win = (
            f"  1) 打开命令提示符 (CMD) 进入合并目录执行：\n"
            f"     copy /b {job}.tar.part.* {job}.tar\n"
            f"  2) 使用 Windows 自带 tar (Win10/11 内置) 或 7-Zip 解压：\n"
            f"     tar -xf {job}.tar"
        )
    else:
        unpack_linux = f"  7z x {job}.7z.001"
        unpack_win = f"  使用 7-Zip 右键 {job}.7z.001 -> 解压到当前文件夹"

    return f"""========================================================================
BD-VAULT 蓝光跨盘纠删码冷备恢复说明书 / COLD ARCHIVE RECOVERY GUIDE
========================================================================
归档名称 (Archive): {job}
创建时间 (Created): {meta['created_at']}
盘片规格 (Media)  : {meta['media_name']}
打包格式 (Format) : {fmt} (无压缩纯存储 / Store-only, 无坏字节雪崩风险)
盘片构成 (Layout) : 共 {t_cnt} 张光盘 = {d_cnt} 张数据盘 (DISC_D01..D{d_cnt:02d}) + {p_cnt} 张校验盘 (DISC_P01..P{p_cnt:02d})
容灾能力 (RAID)   : 任意损坏或丢失最多 {p_cnt} 张整盘，均可 100% 完整恢复全部数据！

------------------------------------------------------------------------
一、所有数据盘都完好时的直接恢复步骤 (Normal Restore)
------------------------------------------------------------------------
1. 将所有数据盘 (DISC_D01 .. DISC_D{d_cnt:02d}) 根目录下的分卷文件全部复制到电脑硬盘的同一个空目录中。
2. (可选但建议) 校验完整性：对照 SHA256SUMS_ALL.txt 检查每个分卷的 SHA256。
3. 解包还原原始文件：
   [Linux / macOS]
{unpack_linux}

   [Windows]
{unpack_win}

------------------------------------------------------------------------
二、有 1 ~ {p_cnt} 张光盘损坏或丢失时的纠删码恢复步骤 (PAR2 Disaster Recovery)
------------------------------------------------------------------------
1. 将剩余完好的【数据盘】和【校验盘】中的所有分卷文件（以及任意一张盘里的 {par2_main} 和 .vol*.par2 文件）
   全部复制到电脑硬盘的同一个目录中（不需要保留子目录，平铺在同一文件夹即可）。
   * 若某张受损盘有部分分卷仍可读，也一并拷进去，可进一步提高容错余量！
2. 运行 PAR2 修复丢失/损坏的分卷：
   [Linux / macOS]
     par2 repair {par2_main}
     (若系统未安装 par2，本盘 _RECOVERY_TOOLS/ 目录内置了 Linux 可执行文件及源码包！)

   [Windows]
     方法 A (图形界面推荐)：解压本盘 _RECOVERY_TOOLS/MultiPar-1.3.3.6-win-portable.zip，
            双击 MultiPar.exe，打开 {par2_main}，点击【修复 (Repair)】即可自动重建丢失的所有分卷！
     方法 B (命令行)：解压 _RECOVERY_TOOLS/par2cmdline-turbo-1.5.0-win-x64.zip，
            执行：par2.exe repair {par2_main}
3. 修复完成后，所有缺失的分卷已 100% 原样重建，再按上面“一、第 3 步”解包即可！

------------------------------------------------------------------------
三、若单张光盘老化/划伤导致系统挂载失败 (dvdisaster RS03 底层抢救)
------------------------------------------------------------------------
若当时开启了单盘 dvdisaster ISO 护甲：
使用 _RECOVERY_TOOLS/ 中的 dvdisaster 将受损光盘先以原始扇区读出为 .iso 镜像并修复，
再挂载修复后的 .iso 拷出分卷即可。
========================================================================
"""


def _pack_tar_stream(
    source_path: Union[Path, Sequence[Path]],
    staging_dir: Path,
    job_name: str,
    chunk_bytes: int,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[str, float], None],
    est_total: int,
    on_chunk_done: Optional[Callable[[Path, str], None]] = None,
    io_yield_event: Optional[threading.Event] = None,
) -> Tuple[List[Path], Dict[str, str]]:
    """使用 tar --format=pax 流式打包并精确切分为 <= chunk_bytes 的分卷，16MiB 大缓冲 + 异步 SHA256。"""
    tar_exe = _require_tool("tar", "Windows 10/11 系统自带 tar.exe")
    paths = list(source_path) if isinstance(source_path, (list, tuple)) else [source_path]
    cmd = [tar_exe, "--format=pax", "-cf", "-"]
    for sp in paths:
        cmd.extend(["-C", str(sp.parent), sp.name])
    log_cb(f"$ {' '.join(cmd)} -> {job_name}.tar.part.XXXX (每块 {human_bytes(chunk_bytes)})")

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=16 * MIB,
        creationflags=win_platform.CREATE_NO_WINDOW,
    )
    win_platform.register_active_process(proc)
    assert proc.stdout is not None and proc.stderr is not None

    sha_q: "queue.Queue[Optional[Tuple[str, object]]]" = queue.Queue(maxsize=16)
    sha_results: Dict[str, str] = {}
    sha_done_ev: Dict[str, threading.Event] = {}

    def _sha_worker() -> None:
        cur_h = None
        cur_name = ""
        while True:
            item = sha_q.get()
            if item is None:
                break
            op, payload = item
            if op == "start":
                cur_name = str(payload)
                cur_h = hashlib.sha256()
            elif op == "data" and cur_h is not None:
                cur_h.update(payload)  # type: ignore[arg-type]
            elif op == "end" and cur_h is not None:
                sha_results[cur_name] = cur_h.hexdigest()
                ev = sha_done_ev.get(cur_name)
                if ev:
                    ev.set()
                cur_h = None

    sha_thread = threading.Thread(target=_sha_worker, daemon=True)
    sha_thread.start()

    parts: List[Path] = []
    hashes: Dict[str, str] = {}
    part_idx = 1
    written_in_part = 0
    total_written = 0
    last_report = time.time()

    def open_next_part():
        nonlocal part_idx, written_in_part
        p = staging_dir / f"{job_name}.tar.part.{part_idx:04d}"
        parts.append(p)
        part_idx += 1
        written_in_part = 0
        sha_done_ev[p.name] = threading.Event()
        sha_q.put(("start", p.name))
        return p, p.open("wb", buffering=16 * MIB)

    cur_path, cur_fp = open_next_part()
    try:
        while True:
            rem = chunk_bytes - written_in_part
            buf = proc.stdout.read(min(16 * MIB, rem))
            if not buf:
                break
            sha_q.put(("data", buf))
            cur_fp.write(buf)
            written_in_part += len(buf)
            total_written += len(buf)

            if written_in_part >= chunk_bytes:
                cur_fp.close()
                sha_q.put(("end", cur_path.name))
                sha_done_ev[cur_path.name].wait()
                digest = sha_results[cur_path.name]
                hashes[cur_path.name] = digest
                log_cb(f"  [分卷完成] {cur_path.name} ({human_bytes(written_in_part)})")
                if on_chunk_done:
                    on_chunk_done(cur_path, digest)
                if io_yield_event is not None and not io_yield_event.is_set():
                    log_cb("  [I/O 错峰调度] 暂停打包，让当前刻录盘独享高速磁盘带宽封装 RS03 护甲...")
                    io_yield_event.wait()
                    log_cb("  [I/O 错峰调度] 护甲封装完成已切入刻录，恢复全速打包后续数据盘！")
                cur_path, cur_fp = open_next_part()

            now = time.time()
            if now - last_report >= 2.0:
                pct = min(99.0, (total_written / max(1, est_total)) * 100.0)
                progress_cb("packing", pct)
                last_report = now
    finally:
        cur_fp.close()

    if written_in_part == 0 and len(parts) > 1:
        sha_q.put(("end", cur_path.name))
        sha_q.put(None)
        sha_thread.join()
        parts.pop().unlink(missing_ok=True)
    else:
        sha_q.put(("end", cur_path.name))
        sha_q.put(None)
        sha_thread.join()
        digest = sha_results[cur_path.name]
        hashes[cur_path.name] = digest
        log_cb(f"  [分卷完成] {cur_path.name} ({human_bytes(written_in_part)})")
        if on_chunk_done:
            on_chunk_done(cur_path, digest)

    stderr_out = proc.stderr.read().decode("utf-8", errors="replace").strip()
    proc.stdout.close()
    proc.stderr.close()
    win_platform.unregister_active_process(proc)
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"tar 打包失败 (exit={rc}): {stderr_out}")
    if stderr_out:
        log_cb(f"[tar 提示] {stderr_out}")
    progress_cb("packing", 100.0)
    return parts, hashes


def _pack_7z_store(
    source_path: Union[Path, Sequence[Path]],
    staging_dir: Path,
    job_name: str,
    chunk_bytes: int,
    threads: int,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[str, float], None],
) -> Tuple[List[Path], Dict[str, str]]:
    """使用 7z 仅存储模式 (-mx=0) 分卷打包，随后计算每卷 SHA256。"""
    sevenz_exe = _require_tool("7z", "请安装 7-Zip 并确保 7z.exe 在默认路径或 PATH 中")
    paths = list(source_path) if isinstance(source_path, (list, tuple)) else [source_path]
    out_base = staging_dir / f"{job_name}.7z"
    cmd = [sevenz_exe, "a", "-mx=0", f"-v{chunk_bytes}b"]
    if threads > 0:
        cmd.append(f"-mmt={threads}")
    cmd.append(str(out_base))
    cmd.extend(str(sp) for sp in paths)
    run_logged(cmd, log_cb)
    parts = sorted(staging_dir.glob(f"{job_name}.7z.*"))
    if not parts:
        raise RuntimeError("7z 未生成任何分卷文件")
    hashes: Dict[str, str] = {}
    for idx, p in enumerate(parts, 1):
        hashes[p.name] = sha256_file(p)
        progress_cb("packing", (idx / len(parts)) * 100.0)
    return parts, hashes


def _build_disc_iso(
    job_dir: Path,
    safe_job: str,
    d_info: Dict,
    d_dir: Path,
    prof: Dict,
    use_ecc: bool,
    log_cb: Callable[[str], None],
) -> None:
    """为单张盘目录生成标准 UDF 2.50 ISO 镜像并可选叠加 dvdisaster RS03。"""
    iso_root = job_dir / "ISOS"
    iso_root.mkdir(parents=True, exist_ok=True)
    label = d_info["label"]
    iso_path = iso_root / f"{safe_job}_{label}.iso"
    vol_id = d_info.get("vol_id") or _make_udf_vol_id(d_info.get("display_name", ""), f"BDV_{label}")
    _run_build_udf_iso(d_dir, iso_path, vol_id, log_cb)
    if use_ecc:
        run_logged(_dvdisaster_ecc_cmd(iso_path, prof), log_cb)
    d_info["iso_file"] = iso_path.name
    d_info["iso_bytes"] = iso_path.stat().st_size
    d_info["iso_human"] = human_bytes(d_info["iso_bytes"])


def _assemble_one_disc(
    job_dir: Path,
    discs_root: Path,
    safe_job: str,
    disc_label: str,
    role: str,
    files: List[Path],
    part_hashes: Dict[str, str],
    manifest_tmp: Path,
    readme_text: str,
    capsule_dir: Path,
    cfg: ArchiveConfig,
    prof: Dict,
    use_ecc: bool,
    log_cb: Callable[[str], None],
    par2_main: Optional[Path] = None,
    sha_all_tmp: Optional[Path] = None,
    disc_seq: int = 1,
    total_discs: int = 1,
) -> Dict:
    """组装单张盘目录（零拷贝移动分卷 + 清单/校验/说明/时间胶囊 + 可选 ISO）。"""
    d_dir = discs_root / disc_label
    d_dir.mkdir(parents=True, exist_ok=True)
    moved_names: List[str] = []
    disc_bytes = 0
    for f in files:
        dst = d_dir / f.name
        shutil.move(str(f), str(dst))
        moved_names.append(f.name)
        disc_bytes += dst.stat().st_size

    display_name = f"{safe_job}_{disc_seq}/{total_discs}"
    vol_id = _make_udf_vol_id(display_name, f"BDV_{disc_label}")
    (d_dir / "DISC_LABEL.txt").write_text(
        f"盘标: {display_name}\n盘位: {disc_label} ({role})\nUDF卷标: {vol_id}\n",
        encoding="utf-8",
    )
    shutil.copy2(manifest_tmp, d_dir / "MANIFEST_ALL.txt")
    (d_dir / "README_RECOVERY.txt").write_text(readme_text, encoding="utf-8")

    local_sha = [f"{part_hashes[n]}  {n}" for n in moved_names]
    if par2_main and par2_main.exists():
        shutil.copy2(par2_main, d_dir / par2_main.name)
        if par2_main.name in part_hashes:
            local_sha.append(f"{part_hashes[par2_main.name]}  {par2_main.name}")
    if sha_all_tmp and sha_all_tmp.exists():
        shutil.copy2(sha_all_tmp, d_dir / "SHA256SUMS_ALL.txt")
    (d_dir / "SHA256SUMS_DISC.txt").write_text("\n".join(local_sha) + "\n", encoding="utf-8")

    if cfg.include_capsule and capsule_dir.exists():
        shutil.copytree(capsule_dir, d_dir / "_RECOVERY_TOOLS", dirs_exist_ok=True)

    total_disc_size = sum(p.stat().st_size for p in d_dir.rglob("*") if p.is_file())
    d_info: Dict = {
        "label": disc_label,
        "seq": disc_seq,
        "display_name": display_name,
        "vol_id": vol_id,
        "role": role,
        "files": moved_names,
        "payload_bytes": disc_bytes,
        "total_bytes": total_disc_size,
        "total_human": human_bytes(total_disc_size),
        "ready": True,
        "burned": False,
        "verified": False,
    }
    if cfg.make_iso:
        _build_disc_iso(job_dir, safe_job, d_info, d_dir, prof, use_ecc, log_cb)
    log_cb(f"  [配盘完成] {display_name} [{disc_label}/{role}] -> {len(moved_names)} 个主块, 总计 {human_bytes(total_disc_size)}")
    return d_info


def _run_stream_burn_worker(
    burn_queue: "queue.Queue[Optional[str]]",
    job_dir: Path,
    cfg: ArchiveConfig,
    log_cb: Callable[[str], None],
    burn_status_cb: Callable[[str], None],
    stop_event: Optional[threading.Event],
    burn_fn: Callable[..., Dict],
    burn_errors: List[str],
    io_yield_event: Optional[threading.Event] = None,
) -> None:
    """后台流式刻录线程：从队列消费已就绪盘位，首盘即刻、后续自动检测换盘或按指令停手。"""
    first_disc = True
    paused_manual = False
    while True:
        disc_label = burn_queue.get()
        try:
            if disc_label is None:
                break
            if paused_manual or (stop_event and stop_event.is_set()):
                log_cb(f"[流式刻录] 已转手动模式，{disc_label} 已就绪，请稍后在网页端点击刻录")
                continue

            if not first_disc and not cfg.burn_auto_next:
                paused_manual = True
                log_cb(f"[流式刻录] 首盘已刻完且未开启自动连刻，{disc_label} 及后续盘请在网页端手动刻录")
                continue

            waited = False
            while True:
                if stop_event and stop_event.is_set():
                    paused_manual = True
                    break
                drv = probe_optical_drive(cfg.burn_device)
                if drv.get("has_media") and drv.get("is_blank"):
                    if waited:
                        log_cb(
                            f"[流式刻录] 检测到新空白盘 ({drv.get('media_type', '')}, "
                            f"可用 {drv.get('free_human', '0 B')})，2 秒后开刻 {disc_label}"
                        )
                        time.sleep(2)
                    break
                if not waited:
                    waited = True
                    burn_status_cb(f"等待放入空白盘以刻录 {disc_label} ({cfg.burn_device})")
                    log_cb(
                        f"[等待换盘] {disc_label} 已就绪，请放入空白蓝光盘到 {cfg.burn_device} "
                        "(每 3 秒自动识别；或点击「停止自动连刻」改手动)"
                    )
                time.sleep(3)

            if paused_manual:
                log_cb(f"[流式刻录] 已停止自动连刻，{disc_label} 保留就绪状态待手动刻录")
                continue

            first_disc = False
            burn_status_cb(f"正在刻录 {disc_label} -> {cfg.burn_device}")

            def _b_prog(st: str, pct: float) -> None:
                burn_status_cb(f"{disc_label}: {st} {pct:.1f}%")

            try:
                burn_fn(
                    job_dir=job_dir,
                    disc_label=disc_label,
                    device=cfg.burn_device,
                    speed=cfg.burn_speed,
                    verify=cfg.burn_verify,
                    auto_eject=cfg.burn_eject,
                    disable_spare=cfg.burn_disable_spare,
                    log_cb=log_cb,
                    progress_cb=_b_prog,
                    io_yield_event=io_yield_event,
                )
                burn_status_cb(f"{disc_label} 刻录并处理完成")
            except Exception as exc:
                err_msg = f"{disc_label} 自动刻录出错: {exc}"
                burn_errors.append(err_msg)
                paused_manual = True
                burn_status_cb(f"{disc_label} 刻录出错，已暂停自动连刻")
                log_cb(f"[流式刻录告警] {err_msg}；后台仍继续完成剩余打包与 PAR2 生成，请稍后手动重刻此盘")
        finally:
            burn_queue.task_done()


def create_archive(
    cfg: ArchiveConfig,
    source_root: Path,
    output_root: Path,
    capsule_dir: Path,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[str, float], None],
    burn_status_cb: Optional[Callable[[str], None]] = None,
    stop_autoburn_event: Optional[threading.Event] = None,
    burn_fn: Optional[Callable[..., Dict]] = None,
) -> Dict:
    """执行完整跨盘蓝光冷备流水线（支持边生成边刻录），返回完整元数据。"""
    raw_sources: Union[str, Sequence[str]] = cfg.source_rels if cfg.source_rels else cfg.source_rel
    source_paths = resolve_source_paths(source_root, raw_sources)
    for sp in source_paths:
        if not sp.exists():
            raise FileNotFoundError(f"源路径不存在: {sp}")
    if cfg.media not in MEDIA_PROFILES:
        raise ValueError(f"未知盘片规格: {cfg.media}")

    safe_job = _normalize_job_base(cfg.job_name)
    job_dir = output_root / safe_job
    if job_dir.exists():
        raise FileExistsError(f"输出目录已存在，请换一个归档名称或先清理: {job_dir}")

    prof = MEDIA_PROFILES[cfg.media]
    use_ecc = bool(cfg.use_dvdisaster)
    safe_bytes = prof["safe_bytes_ecc"] if use_ecc else prof["safe_bytes"]
    chunk_bytes = prof["chunk_mib"] * MIB
    chunks_per_disc = max(1, safe_bytes // chunk_bytes)
    meta_path = job_dir / "bdvault_meta.json"
    discs_root = job_dir / "DISCS"
    staging_dir = job_dir / "_staging"
    discs_root.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)
    b_status_cb = burn_status_cb or (lambda s: None)

    src_display = (
        str(source_paths[0])
        if len(source_paths) == 1
        else f"{source_paths[0]} 等 {len(source_paths)} 个源路径"
    )
    log_cb(f"=== 开始创建蓝光跨盘冷备: {safe_job} ===")
    log_cb(
        f"源路径 ({len(source_paths)} 项): {', '.join(str(p) for p in source_paths)} | "
        f"盘片: {prof['name']} | 容灾盘数: {cfg.parity_discs} 张 | "
        f"边生成边刻录: {'开启' if cfg.stream_burn else '关闭'}"
    )

    progress_cb("scanning", 5.0)
    stats = scan_source_stats(source_paths)
    manifest_tmp = staging_dir / "MANIFEST_ALL.txt"
    file_count = write_manifest(source_paths, manifest_tmp)
    log_cb(f"扫描完成: 共 {file_count} 个文件，总大小 {stats['human']}")

    est_chunks = max(1, math.ceil(max(1, stats["total_bytes"]) / chunk_bytes))
    est_data_discs = max(1, math.ceil(est_chunks / chunks_per_disc))
    meta: Dict = {
        "job_name": safe_job,
        "status": "generating",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source_rel": cfg.source_rel if len(source_paths) == 1 and cfg.source_rel else src_display,
        "source_rels": [str(p) for p in source_paths],
        "media": cfg.media,
        "media_name": prof["name"],
        "pack_format": cfg.pack_format,
        "chunk_bytes": chunk_bytes,
        "chunks_per_disc": chunks_per_disc,
        "data_discs": est_data_discs,
        "parity_discs": cfg.parity_discs,
        "total_discs": est_data_discs + cfg.parity_discs,
        "make_iso": cfg.make_iso,
        "use_dvdisaster": use_ecc,
        "include_capsule": cfg.include_capsule,
        "stream_burn": cfg.stream_burn,
        "par2_main_file": f"{safe_job}.par2",
        "par2_params": {},
        "source_stats": stats,
        "discs": [],
    }
    _save_meta_merged(meta_path, meta)

    burn_queue: "queue.Queue[Optional[str]]" = queue.Queue()
    burn_errors: List[str] = []
    io_yield_event = threading.Event()
    io_yield_event.set()
    burn_thread: Optional[threading.Thread] = None
    if cfg.stream_burn:
        burn_thread = threading.Thread(
            target=_run_stream_burn_worker,
            args=(
                burn_queue, job_dir, cfg, log_cb, b_status_cb,
                stop_autoburn_event, burn_fn or burn_disc, burn_errors, io_yield_event,
            ),
            daemon=True,
        )
        burn_thread.start()
        log_cb(f"[流式刻录已就绪] 后台刻录线程已启动，目标光驱 {cfg.burn_device}，第 1 张数据盘打包满即刻写入！")

    try:
        progress_cb("packing", 0.0)
        stream_assembled_data: List[Dict] = []
        pending_chunks: List[Path] = []
        stream_hashes: Dict[str, str] = {}
        early_readme = (
            build_readme_text(meta)
            + "\n[说明] 本盘采用边生成边刻录模式提前封装，全盘主 .par2 索引与 SHA256SUMS_ALL.txt 完整保存在每张校验盘 (DISC_P01..) 及顶层归档目录中。\n"
        )

        def _flush_stream_data_disc() -> None:
            if not pending_chunks:
                return
            disc_idx = len(stream_assembled_data) + 1
            label = f"DISC_D{disc_idx:02d}"
            batch = list(pending_chunks)
            pending_chunks.clear()
            d_info = _assemble_one_disc(
                job_dir, discs_root, safe_job, label, "data", batch,
                stream_hashes, manifest_tmp, early_readme, capsule_dir,
                cfg, prof, use_ecc, log_cb,
                disc_seq=disc_idx, total_discs=meta["total_discs"],
            )
            stream_assembled_data.append(d_info)
            meta["discs"].append(d_info)
            _save_meta_merged(meta_path, meta)
            burn_queue.put(label)
            log_cb(f"  [推入刻录队列] {label} 已就绪并送交刻录线程")

        def _on_chunk_done(chunk_path: Path, digest: str) -> None:
            stream_hashes[chunk_path.name] = digest
            pending_chunks.append(chunk_path)
            if len(pending_chunks) >= chunks_per_disc:
                _flush_stream_data_disc()

        if cfg.pack_format == "7z":
            if cfg.stream_burn:
                log_cb("[提示] 7z 模式不支持按块流式回调，将在 7z 打包完成后立即逐盘推送刻录队列")
            data_parts, part_hashes = _pack_7z_store(
                source_paths, staging_dir, safe_job, chunk_bytes, cfg.threads, log_cb, progress_cb
            )
        else:
            data_parts, part_hashes = _pack_tar_stream(
                source_paths, staging_dir, safe_job, chunk_bytes, log_cb, progress_cb,
                stats["total_bytes"],
                on_chunk_done=_on_chunk_done if cfg.stream_burn else None,
                io_yield_event=io_yield_event if cfg.stream_burn else None,
            )
            if cfg.stream_burn:
                _flush_stream_data_disc()

        if cfg.stream_burn and cfg.pack_format != "7z":
            chunk_sizes: List[int] = []
            par2_input_names: List[str] = []
            for d_info in stream_assembled_data:
                d_dir = discs_root / d_info["label"]
                for fn in d_info["files"]:
                    src_p = d_dir / fn
                    chunk_sizes.append(src_p.stat().st_size)
                    _stage_file_zero_copy(src_p, staging_dir / fn)
                    par2_input_names.append(fn)
            data_discs = len(stream_assembled_data)
            data_disc_groups: List[List[Path]] = []
        else:
            chunk_sizes = [p.stat().st_size for p in data_parts]
            par2_input_names = [p.name for p in data_parts]
            data_disc_groups = [
                data_parts[i : i + chunks_per_disc] for i in range(0, len(data_parts), chunks_per_disc)
            ]
            data_discs = len(data_disc_groups)
        log_cb(f"打包切块完成: 共 {len(par2_input_names)} 个分卷，分配至 {data_discs} 张数据盘")

        if cfg.stream_burn and burn_thread is not None and stream_assembled_data:
            progress_cb("waiting_data_burn", 50.0)
            log_cb("=== 全部数据盘已打包完毕！待全部数据盘刻录完成（或点击停止自动连刻）后，独占全机算力生成 PAR2 校验盘 ===")
            burn_queue.join()

        progress_cb("par2", 5.0)
        par2_exe = _require_tool("par2", "请检查 tools/par2/par2.exe 或 PATH")
        par2_params = compute_par2_params(chunk_sizes, chunks_per_disc, cfg.parity_discs)
        par2_mem_mb = _detect_par2_memory_mb()
        est_rec_bytes = par2_params["recovery_blocks"] * par2_params["block_size"]
        est_passes = max(1, math.ceil(est_rec_bytes / max(1, par2_mem_mb * MIB)))
        par2_rel_name = f"{safe_job}.par2"
        par2_cmd = [
            par2_exe, "create",
            f"-s{par2_params['block_size']}",
            f"-c{par2_params['recovery_blocks']}",
            "-u",
            f"-n{par2_params['recovery_files']}",
            f"-m{par2_mem_mb}",
        ]
        if cfg.threads > 0:
            par2_cmd.append(f"-t{cfg.threads}")
        par2_cmd.append(par2_rel_name)
        par2_cmd.extend(par2_input_names)

        log_cb(
            f"开始原地计算跨盘 PAR2 纠删码（不解包、零拷贝硬链接）: "
            f"块大小={human_bytes(par2_params['block_size'])}, 源块={par2_params['total_source_blocks']}, "
            f"恢复块={par2_params['recovery_blocks']} (可重建任意 {cfg.parity_discs} 张最满整盘) | "
            f"动态内存缓冲={par2_mem_mb} MiB (约 {est_passes} 趟扫描)"
        )
        par2_phase = ["par2_scan"]

        def _on_par2_line(line: str) -> None:
            low = line.lower()
            if "processing" in low or "computing" in low or "writing" in low:
                par2_phase[0] = "par2_encode"
            elif "opening:" in low:
                par2_phase[0] = "par2_scan"
            if "%" not in line:
                return
            for tok in reversed(line.split()):
                if tok.endswith("%"):
                    try:
                        val = float(tok.rstrip("%"))
                        if 0.0 <= val <= 100.0:
                            progress_cb(par2_phase[0], val)
                            break
                    except ValueError:
                        pass

        run_logged(par2_cmd, log_cb, cwd=staging_dir, on_line=_on_par2_line)
        progress_cb("par2", 100.0)

        par2_main = staging_dir / par2_rel_name
        vol_files = sorted(staging_dir.glob(f"{safe_job}.vol*.par2"))
        if not par2_main.exists() or not vol_files:
            raise RuntimeError("PAR2 未能生成预期的索引或恢复卷文件")

        all_par2_files = [par2_main] + vol_files
        hash_workers = min(4, max(1, os.cpu_count() or 2))
        log_cb(f"正在并行计算 {len(all_par2_files)} 个 PAR2 文件 SHA256 ({hash_workers} 线程)...")
        with ThreadPoolExecutor(max_workers=hash_workers) as ex:
            for p_file, digest in zip(all_par2_files, ex.map(sha256_file, all_par2_files)):
                part_hashes[p_file.name] = digest

        parity_disc_groups: List[List[Path]] = [[] for _ in range(cfg.parity_discs)]
        for idx, vf in enumerate(vol_files):
            parity_disc_groups[idx % cfg.parity_discs].append(vf)
        parity_disc_groups = [g for g in parity_disc_groups if g]
        actual_parity_discs = len(parity_disc_groups)

        progress_cb("assembling", 10.0)
        sha_all_lines = [f"{digest}  {fname}" for fname, digest in sorted(part_hashes.items())]
        sha_all_tmp = staging_dir / "SHA256SUMS_ALL.txt"
        sha_all_tmp.write_text("\n".join(sha_all_lines) + "\n", encoding="utf-8")

        meta["data_discs"] = data_discs
        meta["parity_discs"] = actual_parity_discs
        meta["total_discs"] = data_discs + actual_parity_discs
        meta["par2_main_file"] = par2_main.name
        meta["par2_params"] = par2_params
        readme_text = build_readme_text(meta)
        readme_tmp = staging_dir / "README_RECOVERY.txt"
        readme_tmp.write_text(readme_text, encoding="utf-8")

        pending_groups: List[Tuple[str, str, List[Path]]] = []
        for i, grp in enumerate(data_disc_groups, 1):
            pending_groups.append((f"DISC_D{i:02d}", "data", grp))
        for i, grp in enumerate(parity_disc_groups, 1):
            pending_groups.append((f"DISC_P{i:02d}", "parity", grp))

        base_seq = len(meta["discs"])
        for idx, (disc_label, role, files) in enumerate(pending_groups, 1):
            d_info = _assemble_one_disc(
                job_dir, discs_root, safe_job, disc_label, role, files,
                part_hashes, manifest_tmp, readme_text, capsule_dir,
                cfg, prof, use_ecc, log_cb,
                par2_main=par2_main, sha_all_tmp=sha_all_tmp,
                disc_seq=base_seq + idx, total_discs=meta["total_discs"],
            )
            meta["discs"].append(d_info)
            _save_meta_merged(meta_path, meta)
            if cfg.stream_burn:
                burn_queue.put(disc_label)
                log_cb(f"  [推入刻录队列] {disc_label} ({role}) 已就绪并送交刻录线程")
            progress_cb("assembling", 10.0 + (idx / max(1, len(pending_groups))) * 90.0)

        shutil.copy2(manifest_tmp, job_dir / "MANIFEST_ALL.txt")
        shutil.copy2(sha_all_tmp, job_dir / "SHA256SUMS_ALL.txt")
        shutil.copy2(readme_tmp, job_dir / "README_RECOVERY.txt")
        shutil.copy2(par2_main, job_dir / par2_main.name)
        shutil.rmtree(staging_dir, ignore_errors=True)

        meta["status"] = "ready"
        _save_meta_merged(meta_path, meta)
    finally:
        if burn_thread is not None:
            burn_queue.put(None)

    if burn_thread is not None:
        progress_cb("burning_queue", 95.0)
        log_cb("=== 所有数据盘与校验盘均已生成完毕！等待后台刻录队列完成（可随时点「停止自动连刻」改手动） ===")
        burn_thread.join()

    meta["status"] = "done"
    if burn_errors:
        meta["burn_warnings"] = burn_errors
    _save_meta_merged(meta_path, meta)
    log_cb(f"=== 归档全部完成! 输出目录: {job_dir} ===")
    return json.loads(meta_path.read_text(encoding="utf-8"))


def finish_archive_par2(
    job_dir: Path,
    capsule_dir: Path,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[str, float], None],
) -> Dict:
    """复用已有数据盘（DISC_D01..），单独补算并封装 PAR2 校验盘（DISC_P01..），不重打数据盘。"""
    meta_path = job_dir / "bdvault_meta.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"未找到归档元数据: {meta_path}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    safe_job = meta["job_name"]
    discs_root = job_dir / "DISCS"
    data_discs_list = [d for d in meta.get("discs", []) if d.get("role") == "data"]
    if not data_discs_list:
        raise RuntimeError("该归档中没有任何已生成的数据盘")
    if any(d.get("role") == "parity" for d in meta.get("discs", [])):
        raise RuntimeError("该归档已存在 PAR2 校验盘，无需重复补算")

    prof = MEDIA_PROFILES.get(meta.get("media", "bd50"), MEDIA_PROFILES["bd50"])
    parity_cnt = int(meta.get("parity_discs", 2))
    chunks_per_disc = int(meta.get("chunks_per_disc", 12))
    staging_dir = job_dir / "_staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    for old_p in staging_dir.glob("*.par2"):
        old_p.unlink(missing_ok=True)

    part_hashes: Dict[str, str] = {}
    chunk_sizes: List[int] = []
    par2_input_names: List[str] = []
    for d in data_discs_list:
        d_dir = resolve_disc_dir(job_dir, d)
        sha_f = d_dir / "SHA256SUMS_DISC.txt"
        if sha_f.exists():
            for ln in sha_f.read_text(encoding="utf-8").splitlines():
                ps = ln.strip().split()
                if len(ps) >= 2:
                    part_hashes[ps[1]] = ps[0]
        for fn in d["files"]:
            src_p = d_dir / fn
            if not src_p.exists():
                raise FileNotFoundError(f"缺少数据分卷: {src_p}")
            chunk_sizes.append(src_p.stat().st_size)
            dst_p = staging_dir / fn
            if not dst_p.exists():
                _stage_file_zero_copy(src_p, dst_p)
            par2_input_names.append(fn)
            if fn not in part_hashes:
                part_hashes[fn] = sha256_file(src_p)

    progress_cb("par2", 5.0)
    par2_exe = _require_tool("par2", "请检查 tools/par2/par2.exe 或 PATH")
    par2_params = compute_par2_params(chunk_sizes, chunks_per_disc, parity_cnt)
    par2_mem_mb = _detect_par2_memory_mb()
    est_passes = max(
        1,
        math.ceil((par2_params["recovery_blocks"] * par2_params["block_size"]) / max(1, par2_mem_mb * MIB)),
    )
    par2_rel_name = f"{safe_job}.par2"
    par2_cmd = [
        par2_exe, "create",
        f"-s{par2_params['block_size']}",
        f"-c{par2_params['recovery_blocks']}",
        "-u",
        f"-n{par2_params['recovery_files']}",
        f"-m{par2_mem_mb}",
        par2_rel_name,
        *par2_input_names,
    ]
    log_cb(f"=== 复用已有 {len(data_discs_list)} 张数据盘补算 PAR2 | 内存={par2_mem_mb} MiB (约 {est_passes} 趟) ===")

    par2_phase = ["par2_scan"]

    def _on_par2_line(line: str) -> None:
        low = line.lower()
        if "processing" in low or "computing" in low or "writing" in low:
            par2_phase[0] = "par2_encode"
        elif "opening:" in low:
            par2_phase[0] = "par2_scan"
        if "%" not in line:
            return
        for tok in reversed(line.split()):
            if tok.endswith("%"):
                try:
                    val = float(tok.rstrip("%"))
                    if 0.0 <= val <= 100.0:
                        progress_cb(par2_phase[0], val)
                        break
                except ValueError:
                    pass

    run_logged(par2_cmd, log_cb, cwd=staging_dir, on_line=_on_par2_line)
    progress_cb("par2", 100.0)

    par2_main = staging_dir / par2_rel_name
    vol_files = sorted(staging_dir.glob(f"{safe_job}.vol*.par2"))
    if not par2_main.exists() or not vol_files:
        raise RuntimeError("PAR2 未能生成预期的索引或恢复卷文件")
    all_par2_files = [par2_main] + vol_files
    with ThreadPoolExecutor(max_workers=min(4, max(1, os.cpu_count() or 2))) as ex:
        for p_file, digest in zip(all_par2_files, ex.map(sha256_file, all_par2_files)):
            part_hashes[p_file.name] = digest

    parity_groups: List[List[Path]] = [[] for _ in range(parity_cnt)]
    for idx, vf in enumerate(vol_files):
        parity_groups[idx % parity_cnt].append(vf)
    parity_groups = [g for g in parity_groups if g]

    manifest_tmp = staging_dir / "MANIFEST_ALL.txt"
    if not manifest_tmp.exists():
        cand_m = resolve_disc_dir(job_dir, data_discs_list[0]) / "MANIFEST_ALL.txt"
        if cand_m.exists():
            shutil.copy2(cand_m, manifest_tmp)
        else:
            manifest_tmp.write_text("# MANIFEST\n", encoding="utf-8")
    sha_all_tmp = staging_dir / "SHA256SUMS_ALL.txt"
    sha_all_tmp.write_text("\n".join(f"{d}  {n}" for n, d in sorted(part_hashes.items())) + "\n", encoding="utf-8")

    meta["data_discs"] = len(data_discs_list)
    meta["parity_discs"] = len(parity_groups)
    meta["total_discs"] = len(data_discs_list) + len(parity_groups)
    meta["par2_main_file"] = par2_main.name
    meta["par2_params"] = par2_params
    readme_text = build_readme_text(meta)
    cfg_dummy = ArchiveConfig(
        source_rel=meta.get("source_rel", ""), job_name=safe_job, media=meta.get("media", "bd50"),
        parity_discs=len(parity_groups), make_iso=bool(meta.get("make_iso", False)),
        use_dvdisaster=bool(meta.get("use_dvdisaster", False)), include_capsule=bool(meta.get("include_capsule", True)),
    )
    base_seq = len(meta["discs"])
    for idx, grp in enumerate(parity_groups, 1):
        d_info = _assemble_one_disc(
            job_dir, discs_root, safe_job, f"DISC_P{idx:02d}", "parity", grp,
            part_hashes, manifest_tmp, readme_text, capsule_dir, cfg_dummy, prof,
            bool(meta.get("use_dvdisaster", False)), log_cb,
            par2_main=par2_main, sha_all_tmp=sha_all_tmp,
            disc_seq=base_seq + idx, total_discs=meta["total_discs"],
        )
        meta["discs"].append(d_info)
        _save_meta_merged(meta_path, meta)
        progress_cb("assembling", (idx / len(parity_groups)) * 100.0)

    shutil.copy2(manifest_tmp, job_dir / "MANIFEST_ALL.txt")
    shutil.copy2(sha_all_tmp, job_dir / "SHA256SUMS_ALL.txt")
    (job_dir / "README_RECOVERY.txt").write_text(readme_text, encoding="utf-8")
    shutil.copy2(par2_main, job_dir / par2_main.name)
    shutil.rmtree(staging_dir, ignore_errors=True)
    meta["status"] = "done"
    _save_meta_merged(meta_path, meta)
    log_cb(f"=== PAR2 校验盘补算完成！已新增 {len(parity_groups)} 张校验盘，随时可刻录！ ===")
    return json.loads(meta_path.read_text(encoding="utf-8"))


def _stage_file_zero_copy(src: Path, dst: Path) -> None:
    """优先同卷硬链接（零拷贝且对 par2 显示为常规文件），跨卷时回退复制。"""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _create_dir_junction(link_path: Path, target_dir: Path) -> bool:
    """Windows 下无管理员权限创建 NTFS 目录联接（跨盘零拷贝供 par2 读取校验块）。"""
    if not win_platform.IS_WINDOWS:
        return False
    if link_path.exists():
        return True
    try:
        r = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir.resolve())],
            capture_output=True,
            creationflags=win_platform.CREATE_NO_WINDOW,
            timeout=10,
        )
        return r.returncode == 0 and link_path.exists()
    except Exception:
        return False


def _remove_dir_junctions(junctions: List[Path]) -> None:
    """清理前先逐个解除目录联接（仅删联接本身，绝不触碰目标目录文件）。"""
    for j in junctions:
        try:
            if j.exists() or j.is_symlink():
                os.rmdir(j)
        except OSError:
            pass


def _find_par2_main(job_dir: Path, meta: Dict) -> Path:
    par2_name = meta["par2_main_file"]
    cand = job_dir / par2_name
    if cand.exists():
        return cand
    for d in meta.get("discs", []):
        p = resolve_disc_dir(job_dir, d) / par2_name
        if p.exists():
            return p
    raise FileNotFoundError(f"未找到主 PAR2 索引文件: {par2_name}")


def _stage_disc_files_for_par2(
    job_dir: Path,
    discs: List[Dict],
    tmp_dir: Path,
    drop_set: Optional[set] = None,
) -> Tuple[int, List[str], List[Path], List[str]]:
    """汇总各盘分卷与校验盘至 tmp_dir（同卷硬链接，跨卷校验盘走 NTFS 目录联接零拷贝）。"""
    linked = 0
    extra_args: List[str] = []
    junctions: List[Path] = []
    dropped_files: List[str] = []
    drop_set = drop_set or set()

    for d in discs:
        label = d["label"]
        if label in drop_set:
            if d.get("role") == "data":
                dropped_files.extend(d.get("files", []))
            continue
        d_dir = resolve_disc_dir(job_dir, d)
        junc_name = f"_j_{label}"
        junc_path = tmp_dir / junc_name
        junc_ready: Optional[bool] = None
        for fn in d.get("files", []):
            src = d_dir / fn
            if not src.exists():
                continue
            dst = tmp_dir / fn
            try:
                os.link(src, dst)
                linked += 1
            except OSError:
                if d.get("role") == "parity" and fn.lower().endswith(".par2"):
                    if junc_ready is None:
                        junc_ready = _create_dir_junction(junc_path, d_dir)
                        if junc_ready:
                            junctions.append(junc_path)
                    if junc_ready:
                        extra_args.append(f"{junc_name}\\{fn}")
                        linked += 1
                        continue
                shutil.copy2(src, dst)
                linked += 1
    return linked, extra_args, junctions, dropped_files


def verify_archive(job_dir: Path, log_cb: Callable[[str], None]) -> Dict:
    """零拷贝汇总各盘分卷与校验盘（支持跨盘 custom_dir），并执行 PAR2 完整校验。"""
    meta_path = job_dir / "bdvault_meta.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"未找到归档元数据: {meta_path}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    par2_src = _find_par2_main(job_dir, meta)
    par2_name = par2_src.name
    par2_exe = _require_tool("par2", "请检查 tools/par2/par2.exe 或 PATH")

    tmp_verify = job_dir / f"_verify_{int(time.time())}"
    tmp_verify.mkdir(parents=True, exist_ok=True)
    junctions: List[Path] = []
    try:
        shutil.copy2(par2_src, tmp_verify / par2_name)
        linked, extra_args, junctions, _ = _stage_disc_files_for_par2(
            job_dir, meta.get("discs", []), tmp_verify
        )
        log_cb(f"=== 开始校验归档 {meta['job_name']} (共汇总 {linked} 个分卷/校验块) ===")
        run_logged([par2_exe, "verify", par2_name, *extra_args], log_cb, cwd=tmp_verify)
        log_cb("=== PAR2 校验通过: 所有数据盘与校验盘 100% 完好! ===")
        return {"ok": True, "linked_files": linked, "job_name": meta["job_name"]}
    finally:
        _remove_dir_junctions(junctions)
        shutil.rmtree(tmp_verify, ignore_errors=True)


def _load_expected_sha(job_dir: Path, meta: Dict) -> Dict[str, str]:
    expected_sha: Dict[str, str] = {}
    candidates = [job_dir / "SHA256SUMS_ALL.txt"]
    for d in meta.get("discs", []):
        d_dir = resolve_disc_dir(job_dir, d)
        candidates.append(d_dir / "SHA256SUMS_ALL.txt")
        candidates.append(d_dir / "SHA256SUMS_DISC.txt")
    for fp in candidates:
        if not fp.exists():
            continue
        for line in fp.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] not in expected_sha:
                expected_sha[parts[1]] = parts[0]
    return expected_sha


def drill_disaster_recovery(
    job_dir: Path,
    drop_discs: List[str],
    log_cb: Callable[[str], None],
) -> Dict:
    """
    真实灾备演练：在不改动原归档的前提下，将 drop_discs 中的整张光盘排除，
    仅用幸存的数据盘 + 校验盘运行 par2 repair 重建缺失分卷，并与原 SHA256 逐一核对。
    """
    meta = json.loads((job_dir / "bdvault_meta.json").read_text(encoding="utf-8"))
    par2_src = _find_par2_main(job_dir, meta)
    par2_name = par2_src.name
    par2_exe = _require_tool("par2", "请检查 tools/par2/par2.exe 或 PATH")
    drop_set = set(drop_discs)
    expected_sha = _load_expected_sha(job_dir, meta)

    tmp_drill = job_dir / f"_drill_{int(time.time())}"
    tmp_drill.mkdir(parents=True, exist_ok=True)
    junctions: List[Path] = []
    try:
        shutil.copy2(par2_src, tmp_drill / par2_name)
        _, extra_args, junctions, dropped_files = _stage_disc_files_for_par2(
            job_dir, meta.get("discs", []), tmp_drill, drop_set=drop_set
        )
        par2_mem_mb = _detect_par2_memory_mb()
        log_cb(f"=== 灾备演练开始: 模拟彻底销毁光盘 {sorted(drop_set)} (缺失 {len(dropped_files)} 个数据分卷) ===")
        run_logged(
            [par2_exe, "repair", f"-m{par2_mem_mb}", par2_name, *extra_args],
            log_cb, cwd=tmp_drill,
        )

        rebuilt_checks = []
        for fn in dropped_files:
            rebuilt_path = tmp_drill / fn
            if not rebuilt_path.exists():
                raise RuntimeError(f"演练失败: 缺失文件未被重建: {fn}")
            actual = sha256_file(rebuilt_path)
            exp = expected_sha.get(fn)
            if exp and actual != exp:
                raise RuntimeError(f"演练失败: {fn} SHA256 不一致! actual={actual} expected={exp}")
            rebuilt_checks.append({"file": fn, "sha256": actual, "match": True})
            log_cb(f"  [重建核验通过] {fn} SHA256={actual[:16]}... (100% 字节级一致)")

        log_cb(f"=== 灾备演练大成功! 成功无损重建 {len(rebuilt_checks)} 个数据分卷! ===")
        return {"ok": True, "dropped_discs": sorted(drop_set), "rebuilt_files": rebuilt_checks}
    finally:
        _remove_dir_junctions(junctions)
        shutil.rmtree(tmp_drill, ignore_errors=True)


def list_optical_drives() -> List[Dict]:
    """扫描 Windows 宿主机全部光驱（若光驱正被锁或 ImgBurn 运行则安全跳过硬件探测）。"""
    return win_platform.list_optical_drives()


def probe_optical_drive(
    dev: str,
    allow_when_locked: bool = False,
    force_refresh: bool = False,
) -> Dict:
    """探测单个 Windows 光驱设备的型号、介质类型、空白状态与剩余容量。"""
    norm_dev = win_platform.normalize_drive(dev)
    return win_platform.probe_optical_drive(
        norm_dev,
        allow_when_locked=allow_when_locked,
        force_refresh=force_refresh,
    )


def eject_drive(dev: str) -> Dict:
    """安全弹出 Windows 光驱托盘（刻录或 ImgBurn 运行时自动拦截）。"""
    norm_dev = win_platform.normalize_drive(dev)
    return win_platform.eject_drive(norm_dev)


def open_drive_in_explorer(dev: str = "E:") -> Dict:
    """在 Windows 资源管理器中打开光驱盘符。"""
    norm_dev = win_platform.normalize_drive(dev)
    return win_platform.open_drive_in_explorer(norm_dev)


def mount_disc_for_ugos(dev: str = "E:") -> Dict:
    """API 兼容层：Windows 下直接委托 open_drive_in_explorer 打开光驱盘符。"""
    return open_drive_in_explorer(dev)


def umount_disc_for_ugos() -> Dict:
    """API 兼容层：Windows 原生盘符无需手动卸载。"""
    return {"ok": True, "mounted": False, "note": "Windows 原生盘符无需卸载"}


def burn_disc(
    job_dir: Path,
    disc_label: str,
    device: str = "E:",
    speed: int = 6,
    verify: bool = True,
    auto_eject: bool = False,
    disable_spare: bool = True,
    log_cb: Callable[[str], None] = lambda s: None,
    progress_cb: Callable[[str, float], None] = lambda st, p: None,
    io_yield_event: Optional[threading.Event] = None,
    stop_event: Optional[threading.Event] = None,
) -> Dict:
    """将指定盘位 (如 DISC_D01 / DISC_P01) 通过 ImgBurn 写入蓝光盘并可选执行全盘真实 SHA256 校验。"""
    dev = win_platform.normalize_drive(device)
    if not win_platform.acquire_device_lock(dev):
        raise RuntimeError(f"光驱 {dev} 正在执行其他刻录任务，请等待当前光盘刻录完成")
    try:
        result = _burn_disc_locked(
            job_dir, disc_label, dev, speed, verify, False, disable_spare,
            log_cb, progress_cb, io_yield_event, stop_event,
        )
    finally:
        win_platform.release_device_lock(dev)

    if auto_eject:
        try:
            eject_drive(dev)
            log_cb(f"已自动弹出光盘托盘 ({dev})，请取出 {disc_label} 并贴好标签！")
        except Exception as exc:
            log_cb(f"[提示] 自动弹盘未成功: {exc}")
    return result


def _calc_effective_free_bytes(drv: Dict, disable_spare: bool, log_cb: Callable[[str], None]) -> int:
    """结合 disable_spare 估算光盘物理可用容量（BD-R DL 关闭 Spare Area 物理可用达 46.61 GiB）。"""
    free_b = int(drv.get("free_bytes") or 0)
    mtype = str(drv.get("media_type") or "").upper()
    if disable_spare and drv.get("is_blank") and "BD" in mtype:
        bd50_raw = MEDIA_PROFILES["bd50"]["raw_bytes"]
        bd25_raw = MEDIA_PROFILES["bd25"]["raw_bytes"]
        if ("DL" in mtype or free_b >= 40 * GIB) and free_b < bd50_raw:
            log_cb(
                f"[容量放行] 已启用关闭 Spare Area：空白 BD-R DL 物理可用容量可达 "
                f"{human_bytes(bd50_raw)} (探测值 {human_bytes(free_b)})"
            )
            return bd50_raw
        if ("DL" not in mtype and "XL" not in mtype) and (20 * GIB <= free_b < bd25_raw):
            return bd25_raw
    return free_b


def _burn_disc_locked(
    job_dir: Path,
    disc_label: str,
    device: str,
    speed: int,
    verify: bool,
    auto_eject: bool,
    disable_spare: bool,
    log_cb: Callable[[str], None],
    progress_cb: Callable[[str, float], None],
    io_yield_event: Optional[threading.Event] = None,
    stop_event: Optional[threading.Event] = None,
) -> Dict:
    meta_path = job_dir / "bdvault_meta.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"未找到归档元数据: {meta_path}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    disc_info = next((d for d in meta.get("discs", []) if d["label"] == disc_label), None)
    if not disc_info:
        raise ValueError(f"归档 {meta['job_name']} 中不存在盘位: {disc_label}")

    disc_dir = resolve_disc_dir(job_dir, disc_info)
    if not disc_dir.exists():
        raise FileNotFoundError(f"盘位目录不存在: {disc_dir}")

    iso_path: Optional[Path] = None
    temp_iso_path: Optional[Path] = None
    if disc_info.get("iso_file"):
        cand = job_dir / "ISOS" / disc_info["iso_file"]
        if cand.exists():
            iso_path = cand

    if iso_path:
        need_bytes = iso_path.stat().st_size
    else:
        need_bytes = sum(p.stat().st_size for p in disc_dir.rglob("*") if p.is_file())
        if need_bytes <= 0:
            need_bytes = int(disc_info.get("total_bytes") or 0)

    # 刻录前安全预检（已持进程设备锁，传 allow_when_locked=True；若 ImgBurn 正在运行仍会返回 burning 拒绝探测硬件）
    progress_cb("checking_media", 2.0)
    drv = win_platform.probe_optical_drive(device, allow_when_locked=True, force_refresh=True)
    log_cb(
        f"光驱预检: {drv.get('model', device)} ({device}) | 介质: {drv.get('media_type', '')} | "
        f"状态: {drv.get('disc_status', '')} | 可用: {drv.get('free_human', '0 B')} | 源目录: {disc_dir}"
    )
    if drv.get("disc_status") == "burning":
        raise RuntimeError(f"光驱 {device} 正忙（检测到正在运行的刻录/校验任务或 ImgBurn 进程），已拦截写入")
    if not drv.get("has_media"):
        raise RuntimeError(f"光驱 {device} 中未检测到光盘，请放入空白蓝光盘后重试")
    if not drv.get("is_blank"):
        raise RuntimeError(f"当前光盘不是空白盘 (状态={drv.get('disc_status')})，已拦截写入以防烧废")

    effective_free = _calc_effective_free_bytes(drv, disable_spare, log_cb)
    if effective_free > 0 and effective_free < need_bytes:
        raise RuntimeError(
            f"光盘剩余容量不足! 需要 {human_bytes(need_bytes)}，当前盘可用 {human_bytes(effective_free)}"
        )

    vol_id = disc_info.get("vol_id") or _make_udf_vol_id(disc_info.get("display_name", ""), f"BDV_{disc_label}")
    verified = False
    try:
        if iso_path is None and meta.get("use_dvdisaster"):
            prof = MEDIA_PROFILES.get(meta.get("media", "bd50"), MEDIA_PROFILES["bd50"])
            tmp_dir = job_dir / "_tmp_burn"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            temp_iso_path = tmp_dir / f"{meta['job_name']}_{disc_label}.tmp.iso"
            if io_yield_event is not None:
                io_yield_event.clear()
            try:
                progress_cb("building_rs03", 5.0)
                log_cb(f"=== 封装单盘 UDF 2.50 ISO + dvdisaster RS03 护甲 (刻完自动清理): {disc_label} ===")
                _run_build_udf_iso(disc_dir, temp_iso_path, vol_id, log_cb)
                progress_cb("building_rs03", 50.0)
                run_logged(_dvdisaster_ecc_cmd(temp_iso_path, prof), log_cb)
            finally:
                if io_yield_event is not None:
                    io_yield_event.set()
            iso_path = temp_iso_path
            need_bytes = iso_path.stat().st_size
            if effective_free > 0 and effective_free < need_bytes:
                raise RuntimeError(
                    f"RS03 护甲镜像超出光盘容量! 需要 {human_bytes(need_bytes)}，当前盘可用 {human_bytes(effective_free)}"
                )

        log_dir = job_dir / "_burn_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        imgburn_log = log_dir / f"imgburn_{disc_label}_{int(time.time())}.log"
        src_target = iso_path if iso_path else disc_dir
        mode_desc = f"ISO 镜像 {iso_path.name}" if iso_path else f"目录 {disc_dir}"
        log_cb(f"=== 开始通过 ImgBurn 刻录 -> {device}: {mode_desc} ({human_bytes(need_bytes)}) ===")

        win_burner.burn_dir_or_iso_with_imgburn(
            source_path=src_target,
            is_iso=bool(iso_path),
            device=device,
            vol_id=vol_id,
            speed=speed,
            disable_spare=disable_spare,
            auto_eject=False,
            expected_bytes=need_bytes,
            log_path=imgburn_log,
            log_cb=log_cb,
            progress_cb=progress_cb,
            stop_event=stop_event,
        )
        log_cb(f"=== {disc_label} ImgBurn 刻录写入完成! ===")

        if verify:
            win_burner.verify_burned_disc_win(
                device=device,
                disc_dir=disc_dir,
                iso_path=iso_path,
                log_cb=log_cb,
                progress_cb=progress_cb,
                stop_event=stop_event,
            )
            verified = True
    finally:
        if temp_iso_path and temp_iso_path.exists():
            temp_iso_path.unlink(missing_ok=True)
            log_cb(f"已自动清理单盘临时 RS03 ISO 镜像，释放暂存空间: {temp_iso_path.name}")
            try:
                temp_iso_path.parent.rmdir()
            except OSError:
                pass

    with _META_LOCK:
        meta_latest = json.loads(meta_path.read_text(encoding="utf-8"))
        for d in meta_latest.get("discs", []):
            if d["label"] == disc_label:
                d["burned"] = True
                d["verified"] = verified
                d["burned_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                d["burn_device"] = device
                break
        _atomic_write_json(meta_path, meta_latest)

    return {"ok": True, "disc_label": disc_label, "device": device, "verified": verified}


def verify_optical_disc(
    job_dir: Path,
    disc_label: str,
    device: str = "E:",
    resume: bool = True,
    log_cb: Callable[[str], None] = lambda s: None,
    progress_cb: Callable[[str, float], None] = lambda st, p: None,
    stop_event: Optional[threading.Event] = None,
    checkpoint_dir: Optional[Path] = None,
) -> Dict:
    """独立校验当前光驱中的已刻录光盘（支持断点续验、随时暂停，通过后落盘更新 bdvault_meta.json）。"""
    dev = win_platform.normalize_drive(device)
    if win_platform.is_imgburn_running():
        raise RuntimeError("检测到 ImgBurn.exe 正在运行，禁止并发读盘校验！")
    if not win_platform.acquire_device_lock(dev):
        raise RuntimeError(f"光驱 {dev} 正忙，无法启动独立校验")
    try:
        meta_path = job_dir / "bdvault_meta.json"
        if not meta_path.exists():
            raise FileNotFoundError(f"未找到归档元数据: {meta_path}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        disc_info = next((d for d in meta.get("discs", []) if d["label"] == disc_label), None)
        if not disc_info:
            raise ValueError(f"归档 {meta['job_name']} 中不存在盘位: {disc_label}")
        disc_dir = resolve_disc_dir(job_dir, disc_info)
        use_dir: Optional[Path] = disc_dir if disc_dir.exists() else None
        expected_files = list(disc_info.get("files") or [])

        cp_path: Optional[Path] = None
        if checkpoint_dir is not None:
            safe_job = re.sub(r'[\\/:*?"<>|]+', "_", str(meta.get("job_name", "archive")))
            cp_path = Path(checkpoint_dir) / f"{safe_job}__{disc_label}.json"

        res = win_burner.verify_burned_disc_win(
            device=dev,
            disc_dir=use_dir,
            iso_path=None,
            log_cb=log_cb,
            progress_cb=progress_cb,
            wait_mount_sec=30,
            stop_event=stop_event,
            checkpoint_path=cp_path,
            resume=resume,
            disc_label=disc_label,
            expected_files=expected_files,
        )

        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        with _META_LOCK:
            latest = json.loads(meta_path.read_text(encoding="utf-8"))
            for d in latest.get("discs", []):
                if d.get("label") == disc_label:
                    d["burned"] = True
                    d["verified"] = True
                    d["verified_at"] = now_str
                    if not d.get("burned_at"):
                        d["burned_at"] = now_str
                    d["burn_device"] = dev
            _atomic_write_json(meta_path, latest)
        log_cb(f"已落盘更新 bdvault_meta.json: {disc_label} -> 已刻录 + 已校验 ({now_str})")
        return {"ok": True, "disc_label": disc_label, "device": dev, **res}
    finally:
        win_platform.release_device_lock(dev)
