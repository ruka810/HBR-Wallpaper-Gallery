# -*- coding: utf-8 -*-
"""缩略图命名与双格式缓存探测。"""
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

from .config import THUMB_CACHE_NAME, THUMB_DEFAULT_W, THUMB_DIR, THUMB_EXT, THUMB_EXTS
from .util import _file_signature, _is_regular_file


def _thumb_name(item, ext=None):
    return f"{item['id']}-{item['token']}.{ext or THUMB_EXT}"


def _thumb_path(item, width, ext=None):
    return THUMB_DIR / str(width) / _thumb_name(item, ext)


def _ready_thumbnail(path):
    try:
        return _file_signature(path)[2] > 0
    except OSError:
        return False


def _thumb_ready_path(item, width):
    for ext in THUMB_EXTS:
        path = _thumb_path(item, width, ext)
        if _ready_thumbnail(path):
            return path
    return None


def _cached_thumbnail_files():
    folder = THUMB_DIR / str(THUMB_DEFAULT_W)
    files = {}
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not THUMB_CACHE_NAME.fullmatch(entry.name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if _is_regular_file(info):
                        files[entry.name] = info.st_size
                except OSError:
                    continue
    except FileNotFoundError:
        pass
    return files
