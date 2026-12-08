# -*- coding: utf-8 -*-
"""PNG 导出与桌面壁纸设置。"""
from __future__ import annotations
from .config import EXPORT_WORKERS, THUMB_CACHE_NAME, WALLPAPER_DIR
from .extractor import _decode_image
from .library import _export_directory, _job_progress
from .thumbs import _full_image
from .util import basename_of, log, safe_component


import io
import hashlib
import json
import logging
import os
import mmap
import re
import struct
import queue
import stat
import tempfile
import sys
import threading
import time
import traceback
import webbrowser
from logging.handlers import RotatingFileHandler
from urllib.request import Request, urlopen
from collections import OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from uuid import uuid4
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import state
from .extractor import PILImage, PngImagePlugin

def export_filename(item):
    stem = basename_of(item["p"]).rsplit(".", 1)[0]
    lang = item["language"]
    if lang and not stem.casefold().endswith(("_ko", "_zhtw")):
        stem += "_" + lang
    return safe_component(stem) + ".png"


def _export_one(item, root):
    folder = _export_directory(str(root))
    destination = folder / export_filename(item)
    key = item["key"]
    token = item["token"]
    if destination.is_file() and not destination.is_symlink():
        try:
            with PILImage.open(destination, formats=("PNG",)) as saved:
                if saved.info.get("HBR-Asset") == key and saved.info.get("HBR-Version") == token:
                    return "skipped"
        except (OSError, PILImage.DecompressionBombError):
            pass

    image = _decode_image(item)
    if image is None:
        raise ValueError("原始贴图无法解码")
    metadata = PngImagePlugin.PngInfo()
    metadata.add_itxt("HBR-Asset", key)
    metadata.add_itxt("HBR-Version", token)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".hbr-{uuid4().hex}.tmp"
    try:
        image.save(tmp, "PNG", pnginfo=metadata)
        with state._export_lock:
            for counter in range(10_000):
                name = destination.name if not counter else f"{destination.stem}__{counter}.png"
                candidate = folder / name
                if not candidate.exists():
                    try:
                        if os.name == "nt":
                            tmp.rename(candidate)
                        else:
                            os.link(tmp, candidate)
                        return "ok"
                    except FileExistsError:
                        continue
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                try:
                    with PILImage.open(candidate, formats=("PNG",)) as saved:
                        saved_key = saved.info.get("HBR-Asset")
                        if saved_key == key and saved.info.get("HBR-Version") == token:
                            return "skipped"
                        if ((saved_key is None or saved_key == key) and image.size == saved.size and
                                image.convert("RGBA").tobytes() == saved.convert("RGBA").tobytes()):
                            return "skipped"
                except (OSError, PILImage.DecompressionBombError):
                    continue
        raise OSError("保存目录中有过多同名文件")
    finally:
        tmp.unlink(missing_ok=True)


def run_export(ids, out_root, bundle_failures):
    snapshot = state._BY_ID
    groups = defaultdict(list)
    for iid in ids:
        item = snapshot.get(iid)
        bundle = item["available"][0] if item and item["available"] else None
        groups[bundle].append(iid)

    ok = skipped = done = 0
    failures = []
    progress_lock = threading.Lock()

    def export(iid):
        item = snapshot.get(iid)
        if not item:
            return "", "索引中暂时找不到该图片"
        if item["missing"]:
            return item["p"], bundle_failures.get(item["download"], "本机和服务器均无可用原图")
        try:
            return item["p"], _export_one(item, out_root)
        except Exception as exc:
            return item["p"], str(exc)

    def export_group(group):
        nonlocal ok, skipped, done
        for iid in group:
            path, result = export(iid)
            with progress_lock:
                if result == "ok":
                    ok += 1
                elif result == "skipped":
                    skipped += 1
                else:
                    failures.append({"id": iid, "path": path, "reason": result})
                done += 1
                _job_progress(f"正在保存图片 · {done}/{len(ids)}", done=done, total=len(ids))

    with ThreadPoolExecutor(max_workers=EXPORT_WORKERS) as executor:
        for _ in executor.map(export_group, groups.values()):
            pass
    return {"ok": ok, "skipped": skipped, "failed": len(failures), "failures": failures,
            "failed_ids": [item["id"] for item in failures], "out": str(out_root)}


def _set_wallpaper(body):
    """把指定图片写成 PNG 并设为当前 Windows 桌面壁纸（仅在用户点击时调用）。"""
    iid = body.get("id")
    if isinstance(iid, bool) or not isinstance(iid, int):
        raise ValueError("图片编号无效")
    item = state._BY_ID.get(iid)
    if not item:
        raise ValueError("图片不存在")
    if item["missing"]:
        raise ValueError("该图片原图尚未下载，无法设为壁纸")
    data = _full_image(item)
    if data is None:
        raise ValueError("原始贴图无法读取")
    try:
        WALLPAPER_DIR.mkdir(parents=True, exist_ok=True)
        tmp = WALLPAPER_DIR / f".hbr-{uuid4().hex}.tmp"
        tmp.write_bytes(data)
        dest = WALLPAPER_DIR / f"{item['id']}-{item['token']}.png"
        os.replace(tmp, dest)
    except OSError as exc:
        raise ValueError(f"无法写入壁纸目录：{exc}") from exc

    if sys.platform != "win32":
        raise ValueError("仅支持 Windows 桌面壁纸")
    import ctypes
    if not ctypes.windll.user32.SystemParametersInfoW(0x0014, 0, str(dest), 0x01 | 0x02):
        raise ValueError("设置桌面壁纸失败，请检查系统权限")

    for old in WALLPAPER_DIR.glob("*.png"):
        if old != dest and THUMB_CACHE_NAME.fullmatch(old.name):
            try:
                old.unlink()
            except OSError:
                pass
    log(f"已设置桌面壁纸：{dest.name}")
    return {"ok": True, "path": str(dest)}

