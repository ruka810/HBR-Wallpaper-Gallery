# -*- coding: utf-8 -*-
"""日志、JSON、文件签名与通用路径工具。"""
from __future__ import annotations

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

from .config import IMAGE_EXTS, LOG_DIR, LOG_FILE

# 工具函数
# ----------------------------------------------------------------------------
_logger: logging.Logger | None = None


def setup_logging() -> None:
    """初始化文件日志；pythonw 下没有控制台，必须靠文件留痕。"""
    global _logger
    if _logger is not None:
        return
    logger = logging.getLogger("hbr")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=3,
                                      encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(threadName)s: %(message)s"))
        logger.addHandler(handler)
    except OSError:
        pass
    _logger = logger


def log(msg: str) -> None:
    if _logger is None:
        setup_logging()
    if _logger is not None:
        _logger.info(msg)
    if sys.stdout is not None:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def log_exception(msg: str) -> None:
    """在 except 分支中记录完整 traceback。"""
    if _logger is None:
        setup_logging()
    text = traceback.format_exc()
    if _logger is not None:
        _logger.error("%s\n%s", msg, text)
    if sys.stdout is not None:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}\n{text}", flush=True)





def safe_component(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ")[:110].rstrip(". ")
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", cleaned.split(".")[0]):
        cleaned = "_" + cleaned
    return cleaned or "unnamed"


def basename_of(path: str) -> str:
    parts = path.replace("\\", "/").rstrip("/").split("/")
    return parts[-1] if parts else "unnamed"


def image_like(path: str) -> bool:
    return path.lower().endswith(IMAGE_EXTS)


def _write_json(path, data):
    tmp = path.with_name(path.name + f".{uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_index_cache(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {"items": data}
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"items": []}


def _path_key(path):
    return path.replace("\\", "/").casefold()


def _cache_destination(path):
    """Guard tool-managed writes against directory junctions and symlinks."""
    for directory in (path, *path.parents):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("工具缓存目录通过链接指向其他位置")


def _is_regular_file(info):
    return (stat.S_ISREG(info.st_mode) and
            not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _file_signature(path):
    info = path.stat(follow_symlinks=False)
    if not _is_regular_file(info):
        raise OSError("不是常规文件")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _ids(body):
    values = body.get("ids", [])
    if not isinstance(values, list) or any(type(i) is not int for i in values):
        raise ValueError("图片列表无效")
    return list(dict.fromkeys(values))
