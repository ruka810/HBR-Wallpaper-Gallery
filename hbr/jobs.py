# -*- coding: utf-8 -*-
"""后台任务与进度。"""
from __future__ import annotations
from .bundles import _remove_matching_bundles, download_bundles
from .catalog import _sync_release_dates, sync_server_catalog
from .export import run_export
from .library import (_job_progress, _publish_scan, _save_preferences, _settings_path,
                      _writable_directory, load_library)
from .thumbs import _category_items, _sync_thumbnails
from .util import log_exception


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

def _has_preview(item, lookup):
    paired = lookup.get(item["preview_id"])
    return (not item["missing"] or item["cached"] or
            (paired and (not paired["missing"] or paired["cached"])))


def _needed_bundles(action, ids):
    lookup = state._BY_ID
    names = set()
    for iid in ids:
        item = lookup.get(iid)
        if not item:
            continue
        if action == "preview":
            if _has_preview(item, lookup):
                continue
            paired = lookup.get(item["preview_id"])
            if paired and paired["download"]:
                item = paired
        if item["download"]:
            names.add(item["download"])
    return {name: source for name, source in state._download_sources.items() if name in names}


def _estimate(action, ids):
    with state._library_lock:
        bundles = _needed_bundles(action, ids)
        revision = state._library_job["revision"]
    return {"bundles": len(bundles), "bytes": sum(source[1] for source in bundles.values()),
            "unknown": sum(not source[1] for source in bundles.values()), "revision": revision}


def _run_refresh(categories=None):
    warnings = []
    server_catalog = None
    try:
        server_catalog, message = sync_server_catalog()
    except (OSError, ValueError) as exc:
        message = f"服务器核对失败 · {exc}"
        warnings.append(message)
    _job_progress("正在扫描本地 Bundle 并核对重复缓存")
    scan = load_library(server_catalog=server_catalog, verify_duplicates=True, progress=warnings.append)
    _publish_scan(scan)
    cleanup = _remove_matching_bundles(scan[3], scan[4])
    if scan[3] and len(scan[3]) != cleanup["removed"]:
        # Restore any fallback that could not be removed because it changed or was locked.
        _publish_scan(load_library(server_catalog=False))
    elif cleanup["removed"]:
        with state._library_lock:
            state._inventory["download"] -= cleanup["removed"]

    if categories is None:
        sources = state._download_sources.copy()
    else:
        names = {item["download"] for item in _category_items(categories)}
        sources = {name: source for name, source in state._download_sources.items() if name in names}
    failures = {}
    if sources:
        _job_progress(f"正在下载待补齐的 Bundle · 0/{len(sources)}", done=0, total=len(sources))
        try:
            failures = download_bundles(
                sources, lambda done, total: _job_progress(
                    f"正在下载待补齐的 Bundle · {done}/{total}", done=done, total=total))
        except (OSError, ValueError) as exc:
            failures = dict.fromkeys(sources, str(exc))
        _publish_scan(load_library(server_catalog=False))

    thumbs = _sync_thumbnails(categories=categories)
    downloaded = len(sources) - len(failures)
    summary = {"time": time.time(), "message": message, "warnings": warnings,
               "downloaded": downloaded, "bundle_failures": failures, "thumbs": thumbs, **cleanup}
    if categories is not None:
        summary["scoped"] = True
    try:
        with state._state_lock:
            _save_preferences(last_check=summary)
    except OSError as exc:
        warnings.append(f"检查结果无法写入设置 · {exc}")
        with state._state_lock:
            state._preferences["last_check"] = summary
    title = "所选分类 Bundle 状态已更新" if categories is not None else "Bundle 状态已更新"
    result = f"{title} · 下载 {downloaded} 个 · 清理 {cleanup['removed']} 个"
    if failures:
        result += f" · 下载失败 {len(failures)} 个"
    if thumbs["saved"] or thumbs["failed"]:
        result += f" · 缩略图保存 {thumbs['saved']} 张"
    if thumbs["failed"]:
        result += f" · 缩略图失败 {thumbs['failed']} 张"
    if warnings:
        result += " · 检查有提示"
    return result, {"cleanup": cleanup, "warnings": warnings, "downloaded": downloaded,
                    "bundle_failures": failures, "thumbs": thumbs}


def _start_library_job(action, ids=None, expected_revision=None, categories=None, convert=False):
    with state._library_lock:
        if state._library_job["status"] == "running":
            return None
        if expected_revision is not None and expected_revision != state._library_job["revision"]:
            raise ValueError("Bundle 状态已改变，请重新提交此操作")
        message = {"refresh": "正在核对服务器资源目录", "thumbnails": "正在检查本地缩略图缓存",
                   "dates": "正在同步上线日期",
                   "export": "正在准备保存", "preview": "正在准备加载预览"}[action]
        job = {"id": state._library_job["id"] + 1, "status": "running", "message": message,
               "revision": state._library_job["revision"], "action": action}
        if categories is not None:
            job["categories"] = categories
        state._library_job.clear()
        state._library_job.update(job)
    with state._state_lock:
        out = _settings_path()

    def run():
        try:
            if action == "refresh":
                message, details = _run_refresh(categories)
            elif action == "dates":
                _sync_release_dates()
                with state._library_lock:
                    state._library_job["revision"] += 1
                message, details = "上线日期已更新", {}
            elif action == "thumbnails":
                thumbs = _sync_thumbnails(cleanup=True, categories=categories, convert=convert)
                details = {"thumbs": thumbs}
                message = "缩略图检查完成 · 无需补全或清理"
                cleanup = thumbs.get("cleanup")
                if thumbs["saved"] or thumbs["failed"] or thumbs["converted"] or cleanup:
                    message = f"缩略图补全结束 · 保存 {thumbs['saved']} 张 · 失败 {thumbs['failed']} 张"
                if thumbs["converted"]:
                    message += f" · 转换 {thumbs['converted']} 张"
                    if thumbs["bytes"]:
                        message += f" · 释放 {thumbs['bytes'] / (1024 * 1024):.1f} MB"
                if cleanup:
                    message += f" · 清理 {cleanup['removed']} 张"
                    if cleanup["skipped"]:
                        message += f" · 跳过 {cleanup['skipped']} 张"
                if categories is not None:
                    message = "所选分类 · " + message
            else:
                if action == "export":
                    _writable_directory(str(out))
                sources = _needed_bundles(action, ids)
                failures = {}
                if sources:
                    failures = download_bundles(
                        sources, lambda done, total: _job_progress(
                            f"正在下载 Bundle · {done}/{total}", done=done, total=total))
                    _publish_scan(load_library(server_catalog=False))
                details = {"bundle_failures": failures}
                if action == "export":
                    details.update(run_export(ids, out, failures))
                    message = (f"保存完成 · {details['ok']} 成功 / {details['skipped']} 跳过 / "
                               f"{details['failed']} 失败")
                else:
                    details["failed_ids"] = [iid for iid in ids if iid not in state._BY_ID or
                                             not _has_preview(state._BY_ID[iid], state._BY_ID)]
                    failed = len(details["failed_ids"])
                    message = (f"预览已准备 · {failed} 张仍缺少预览" if failed else "预览已准备")
            _job_progress(message, status="done", **details)
        except Exception as exc:
            log_exception(f"图库操作失败：{exc}")
            _job_progress(f"操作失败 · {exc}", status="error", failed_ids=ids or [])

    threading.Thread(target=run, daemon=True, name="gallery-job").start()
    return job

