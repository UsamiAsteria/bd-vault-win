#!/usr/bin/env python3
"""bd-vault 命令行入口 (Windows 原生版)：支持 plan / create / verify / drill。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import engine  # noqa: E402

APP_ROOT = _APP_DIR.parent
SOURCE_ROOT = Path(os.environ.get("BDVAULT_SOURCE_ROOT", "Z:\\"))
OUTPUT_ROOT = Path(os.environ.get("BDVAULT_OUTPUT_ROOT", r"C:\bd-vault-output"))
CAPSULE_DIR = Path(os.environ.get("BDVAULT_CAPSULE_DIR", str(APP_ROOT / "capsule")))


def _resolve_job_dir(job_arg: str) -> Path:
    """支持传入归档目录绝对路径（如 D:\\20261129归档）或 OUTPUT_ROOT 下的任务名。"""
    p = Path(job_arg)
    if p.is_absolute() and (p / "bdvault_meta.json").exists():
        return p.resolve()
    return engine.safe_subpath(OUTPUT_ROOT, job_arg)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bdvault", description="BD-VAULT 蓝光跨盘纠删码冷备工具 (Windows)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="预估所需光盘数与 PAR2 参数")
    p_plan.add_argument("source_rel", help="源目录绝对路径（如 D:\\Photos）或相对于 BDVAULT_SOURCE_ROOT 的子路径")
    p_plan.add_argument("--media", default="bd50", choices=list(engine.MEDIA_PROFILES.keys()))
    p_plan.add_argument("--parity", type=int, default=2, help="容忍整盘损坏/丢失张数 (默认 2)")
    p_plan.add_argument("--dvdisaster", action="store_true", help="按开启单盘 dvdisaster RS03 估算")

    p_create = sub.add_parser("create", help="执行跨盘打包与 PAR2 纠删码归档")
    p_create.add_argument("source_rel", help="源目录绝对路径（如 D:\\Photos）或相对于 BDVAULT_SOURCE_ROOT 的子路径")
    p_create.add_argument("--name", required=True, help="归档任务名称")
    p_create.add_argument("--output", default="", help="输出根目录（默认 BDVAULT_OUTPUT_ROOT）")
    p_create.add_argument("--media", default="bd50", choices=list(engine.MEDIA_PROFILES.keys()))
    p_create.add_argument("--parity", type=int, default=2, help="容忍整盘损坏/丢失张数 (默认 2)")
    p_create.add_argument("--format", default="tar", choices=["tar", "7z"], help="打包格式")
    p_create.add_argument("--iso", action="store_true", help="生成标准 UDF 2.50 ISO 镜像")
    p_create.add_argument("--dvdisaster", action="store_true", help="给 ISO 叠加单盘 RS03 扇区纠错")
    p_create.add_argument("--no-capsule", action="store_true", help="不附带离线恢复工具包")
    p_create.add_argument("--threads", type=int, default=0, help="线程数 (0=自动)")

    p_ver = sub.add_parser("verify", help="校验已有归档的所有光盘分卷与 PAR2")
    p_ver.add_argument("job_name", help="归档目录绝对路径或输出根目录下的归档名")

    p_drill = sub.add_parser("drill", help="模拟销毁指定光盘并用剩余盘真重建验证")
    p_drill.add_argument("job_name", help="归档目录绝对路径或输出根目录下的归档名")
    p_drill.add_argument("--drop", nargs="+", required=True, help="要模拟损毁的盘标号，如 DISC_D01 DISC_D02")
    return p


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    args = _build_parser().parse_args()

    if args.cmd == "plan":
        src = engine.resolve_source_path(SOURCE_ROOT, args.source_rel)
        res = engine.plan_archive(src, args.media, args.parity, args.dvdisaster)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "create":
        out_root = Path(args.output).resolve() if args.output else OUTPUT_ROOT
        out_root.mkdir(parents=True, exist_ok=True)
        cfg = engine.ArchiveConfig(
            source_rel=args.source_rel,
            job_name=args.name,
            media=args.media,
            parity_discs=args.parity,
            pack_format=args.format,
            make_iso=args.iso,
            use_dvdisaster=args.dvdisaster,
            include_capsule=not args.no_capsule,
            threads=args.threads,
        )
        meta = engine.create_archive(
            cfg,
            SOURCE_ROOT,
            out_root,
            CAPSULE_DIR,
            log_cb=lambda s: print(s, flush=True),
            progress_cb=lambda stage, pct: None,
        )
        print(json.dumps(meta, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "verify":
        job_dir = _resolve_job_dir(args.job_name)
        res = engine.verify_archive(job_dir, log_cb=lambda s: print(s, flush=True))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "drill":
        job_dir = _resolve_job_dir(args.job_name)
        res = engine.drill_disaster_recovery(job_dir, args.drop, log_cb=lambda s: print(s, flush=True))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
