# -*- coding: utf-8 -*-
"""缩略图生成/同步/清理与原图读取。"""
from __future__ import annotations
from .config import THUMB_DEFAULT_W, THUMB_DIR, THUMB_EXT, THUMB_EXTS, THUMB_QUALITY, THUMB_WORKERS
from .extractor import PILImage, _RESAMPLE, _decode_image
from .library import _job_progress, _save_preferences, persist_info
from .thumbs_cache import _cached_thumbnail_files, _ready_thumbnail, _thumb_name, _thumb_path, _thumb_ready_path
from .util import _cache_destination, _file_signature, log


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


def init_pool():
    state._thumb_pool = ThreadPoolExecutor(max_workers=THUMB_WORKERS)


def shutdown_pool():
    if state._thumb_pool is not None:
        state._thumb_pool.shutdown(wait=True, cancel_futures=True)
        state._thumb_pool = None


def _category_items(categories):
    """A trailing slash selects a subtree. Bare paths select only direct images."""
    items = state.ITEMS
    if categories is None:
        return items
    scopes = set(categories)

    def matches(path):
        if path in scopes:
            return True
        while path:
            if path + "/" in scopes:
                return True
            path = path.rpartition("/")[0]
        return False

    selected = {path for path in {item["c"] for item in items} if matches(path)}
    return [item for item in items if item["c"] in selected]


def _thumbnail_inventory(include_obsolete=False, categories=None):
    items = _category_items(categories)
    include_obsolete = include_obsolete and categories is None
    files = _cached_thumbnail_files()
    pending = []
    cached = unavailable = legacy = 0
    for item in items:
        webp = files.get(_thumb_name(item, "webp"))
        png = files.get(_thumb_name(item, "png"))
        if webp or png:
            cached += 1
            if png and not webp and THUMB_EXT == "webp":
                legacy += 1
        elif item["missing"]:
            unavailable += 1
        else:
            pending.append(item)
        if include_obsolete:
            for token in (item["token"], *item.get("fallback_tokens", ())):
                for ext in THUMB_EXTS:
                    files.pop(f"{item['id']}-{token}.{ext}", None)
    obsolete = list(files) if include_obsolete and items else []
    return {"total": len(items), "cached": cached, "pending": len(pending),
            "unavailable": unavailable, "legacy": legacy, "obsolete": len(obsolete)}, pending, obsolete


def _request_thumb(item, width):
    dst = _thumb_path(item, width)
    key = (item["id"], item["token"], width)
    with state._thumb_lock:
        ready = _thumb_ready_path(item, width)
        if ready:
            return ready, "ready", None
        if item["missing"]:
            return None, "missing", None
        if key in state._thumb_failed:
            return None, "failed", None
        existing = state._thumb_inflight.get(key)
        if existing or len(state._thumb_inflight) >= 48 or state._stopping.is_set():
            return None, "pending", existing
        worker = state._thumb_pool.submit(_generate_thumb, item, width, dst, key)
        state._thumb_inflight[key] = worker
        return None, "pending", worker


def _generate_thumb(item, width, dst, key):
    size = None
    tmp = dst.with_suffix(f".{uuid4().hex}.tmp")
    try:
        image = _decode_image(item)
        if image is not None:
            original_size = image.size
            image.thumbnail((width, width), _RESAMPLE)
            _cache_destination(dst.parent)
            dst.parent.mkdir(parents=True, exist_ok=True)
            save_path = dst
            try:
                if THUMB_EXT == "webp":
                    image.save(tmp, "WEBP", quality=THUMB_QUALITY)
                else:
                    image.save(tmp, "PNG")
            except Exception as exc:
                log(f"WebP 缩略图保存失败，回退 PNG {item['p']}：{exc}")
                save_path = dst.with_suffix(".png")
                tmp = save_path.with_suffix(f".{uuid4().hex}.tmp")
                image.save(tmp, "PNG")
            os.replace(tmp, save_path)
            size = original_size
    except Exception as exc:
        log(f"缩略图失败 {item['p']}：{exc}")
    finally:
        with state._thumb_lock:
            state._thumb_inflight.pop(key, None)
            current = state._BY_ID.get(item["id"])
            if current and current["token"] == item["token"]:
                if size:
                    current["w"], current["h"] = size
                    if width == THUMB_DEFAULT_W:
                        current["cached"] = True
                        state._thumb_ready.add(item["id"])
                elif current is item:
                    state._thumb_failed.add(key)
        try:
            tmp.unlink(missing_ok=True)
        except OSError as exc:
            log(f"缩略图临时文件无法删除 {tmp.name}：{exc}")
    if size:
        persist_info()
    return size is not None


def _convert_legacy_thumb(item, width=THUMB_DEFAULT_W):
    """把旧 PNG 缩略图转成 WebP，成功后才删除旧文件；失败保留以便下次重试。"""
    png_path = _thumb_path(item, width, "png")
    webp_path = _thumb_path(item, width, "webp")
    if not _ready_thumbnail(png_path) or _ready_thumbnail(webp_path):
        return 0
    try:
        old_size = png_path.stat().st_size
        tmp = webp_path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            with PILImage.open(png_path) as image:
                expected = image.size
                image.save(tmp, "WEBP", quality=THUMB_QUALITY)
            with PILImage.open(tmp) as check:
                if check.size != expected:
                    raise OSError("尺寸校验失败")
            os.replace(tmp, webp_path)
        finally:
            tmp.unlink(missing_ok=True)
        png_path.unlink()
        return old_size
    except Exception as exc:
        log(f"旧缩略图转换失败，保留 PNG {png_path.name}：{exc}")
        return 0


def _legacy_thumbnail_items(categories=None):
    files = _cached_thumbnail_files()
    legacy = []
    for item in _category_items(categories):
        if files.get(_thumb_name(item, "png")) and not files.get(_thumb_name(item, "webp")):
            legacy.append(item)
    return legacy


def _cleanup_thumbnails(names, counts):
    folder = THUMB_DIR / str(THUMB_DEFAULT_W)
    removed = released = skipped = done = 0
    total = len(names)
    last_report = 0.0

    def report():
        nonlocal last_report
        last_report = time.monotonic()
        counts["obsolete"] = total - done + skipped
        _job_progress(f"正在清理多余缩略图 · {done}/{total}", done=done, total=total,
                      thumbnail_counts=counts.copy())

    report()
    try:
        _cache_destination(folder)
    except (OSError, ValueError) as exc:
        log(f"缩略图缓存目录无法清理：{exc}")
        return {"removed": 0, "bytes": 0, "skipped": total}
    for name in names:
        if state._stopping.is_set():
            break
        path = folder / name
        try:
            size = _file_signature(path)[2]
            path.unlink()
            removed += 1
            released += size
        except FileNotFoundError:
            pass
        except OSError as exc:
            skipped += 1
            log(f"缩略图清理跳过 {name}：{exc}")
        done += 1
        if done == total or time.monotonic() - last_report >= 0.2:
            report()
    return {"removed": removed, "bytes": released, "skipped": skipped}


def _sync_thumbnails(cleanup=False, categories=None, convert=False):
    counts, items, obsolete = _thumbnail_inventory(include_obsolete=cleanup, categories=categories)
    legacy_items = _legacy_thumbnail_items(categories) if convert and THUMB_EXT == "webp" else []
    total = counts["pending"]
    # A manual check should record its result even when the cache needs no work.
    if not total and not legacy_items and not cleanup:
        return {"saved": 0, "failed": 0, "converted": 0, "bytes": 0}

    converted = converted_bytes = 0
    if legacy_items:
        convert_total = len(legacy_items)
        convert_done = 0
        last_convert_report = 0.0

        def report_convert():
            nonlocal last_convert_report
            last_convert_report = time.monotonic()
            _job_progress(f"正在转换为 WebP · {convert_done}/{convert_total}",
                          done=convert_done, total=convert_total,
                          thumbnail_counts={**counts, "legacy": convert_total - convert_done})

        report_convert()
        for item in legacy_items:
            if state._stopping.is_set():
                break
            freed = _convert_legacy_thumb(item)
            convert_done += 1
            if freed:
                converted += 1
                converted_bytes += freed
            if convert_done == convert_total or time.monotonic() - last_convert_report >= 0.2:
                report_convert()
        counts["legacy"] = max(0, counts["legacy"] - converted)

    items.sort(key=lambda item: item["available"][0])
    with state._thumb_lock:
        for item in items:
            state._thumb_failed.discard((item["id"], item["token"], THUMB_DEFAULT_W))

    pending = deque()
    done = saved = 0
    last_report = 0.0

    def report():
        nonlocal last_report
        last_report = time.monotonic()
        _job_progress(f"正在同步本地缩略图 · {done}/{total}", done=done, total=total,
                      thumbnail_counts={**counts, "cached": counts["cached"] + saved,
                                        "pending": total - saved})

    def record(ok):
        nonlocal done, saved
        saved += bool(ok)
        done += 1
        if done == total or time.monotonic() - last_report >= 0.2:
            report()

    if total:
        report()
    for item in items:
        while not state._stopping.is_set():
            file, status, worker = _request_thumb(item, THUMB_DEFAULT_W)
            if worker:
                pending.append(worker)
                if len(pending) >= THUMB_WORKERS:
                    record(pending.popleft().result())
                break
            if status != "pending":
                record(file is not None)
                break
            state._stopping.wait(0.05)
        if state._stopping.is_set():
            break
    while pending and not state._stopping.is_set():
        record(pending.popleft().result())

    if saved:
        with state._library_lock:
            state._library_job["revision"] += 1
        persist_info(force=True)
    cleanup_result = _cleanup_thumbnails(obsolete, counts) if obsolete else None
    result = {"saved": saved, "failed": done - saved,
              "converted": converted, "bytes": converted_bytes}
    if categories is not None:
        result["scoped"] = True
    if cleanup_result is not None:
        result["cleanup"] = cleanup_result
    if done == total and not state._stopping.is_set():
        summary = {"time": time.time(), **result}
        with state._state_lock:
            try:
                _save_preferences(last_thumbnail_sync=summary)
            except OSError as exc:
                state._preferences["last_thumbnail_sync"] = summary
                log(f"缩略图同步记录写入失败：{exc}")
    return result


def _full_image(item):
    key = (item["id"], item["token"])
    with state._full_cache_lock:
        data = state._full_cache.get(key)
        if data is not None:
            state._full_cache.move_to_end(key)
            return data
    image = _decode_image(item)
    if image is None:
        return None
    with state._thumb_lock:
        current = state._BY_ID.get(item["id"])
        if current and current["token"] == item["token"]:
            current["w"], current["h"] = image.size
    persist_info()
    buf = io.BytesIO()
    image.save(buf, "PNG")
    data = buf.getvalue()
    if len(data) <= state._FULL_CACHE_BYTES:
        with state._full_cache_lock:
            previous = state._full_cache.pop(key, b"")
            state._full_cache_bytes -= len(previous)
            while state._full_cache_bytes + len(data) > state._FULL_CACHE_BYTES:
                state._full_cache_bytes -= len(state._full_cache.popitem(last=False)[1])
            state._full_cache[key] = data
            state._full_cache_bytes += len(data)
    return data

