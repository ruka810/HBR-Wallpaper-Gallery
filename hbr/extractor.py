# -*- coding: utf-8 -*-
"""UnityPy 容器缓存与纹理解码。"""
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


try:
    from PIL import Image as PILImage, PngImagePlugin
    PIL_OK = True
except Exception as _exc:
    PILImage = None
    PIL_OK = False
    print("警告：Pillow 不可用，将无法生成缩略图：", _exc)
try:
    _RESAMPLE = PILImage.Resampling.LANCZOS
except Exception:
    try:
        _RESAMPLE = PILImage.LANCZOS
    except Exception:
        _RESAMPLE = None
try:
    import UnityPy as _UnityPy
    _UnityPy.config.FALLBACK_UNITY_VERSION = "6000.0.65f1"
    UNITYPY_OK = True
except Exception as exc:
    _UnityPy = None
    UNITYPY_OK = False
    print("警告：UnityPy 不可用，将无法解码贴图：", exc)

from .config import BUNDLE_LRU_CAP
from .util import _file_signature, _path_key, log

_bundle_cache = threading.local()

# ----------------------------------------------------------------------------
# 纹理解码与缩略图
# ----------------------------------------------------------------------------
def _get_container(path):
    cache = getattr(_bundle_cache, "containers", None)
    if cache is None:
        cache = _bundle_cache.containers = OrderedDict()
    signature = (path, _file_signature(path))
    if signature in cache:
        cache.move_to_end(signature)
        return cache[signature]
    # UnityPy unpacks the bundle into memory. Close the underlying handle even
    # when the environment stays cached, so Windows can remove a redundant copy.
    with path.open("rb") as stream:
        env = _UnityPy.load(stream, path=str(path.parent))
    container = defaultdict(list)
    for name, obj in env.container.items():
        if obj.m_PathID:
            container[_path_key(name)].append(obj)
    # Keep the Environment alive so Sprite dependencies can still be read.
    cache[signature] = (env, container)
    if len(cache) > BUNDLE_LRU_CAP:
        cache.popitem(last=False)
    return cache[signature]


def _decode_image(item):
    candidates = [(item["p"], b) for b in item["available"]]
    for name, bundle in candidates:
        try:
            source = _get_container(bundle)
        except Exception as exc:
            log(f"资源包读取失败 {bundle}：{exc}")
            continue
        for obj in source[1].get(_path_key(name), ()) if source else ():
            try:
                if obj.type.name in ("Texture2D", "Sprite"):
                    image = obj.read().image
                    if image is not None:
                        return image if image.mode in ("RGB", "RGBA") else image.convert("RGBA")
            except Exception as exc:
                log(f"贴图读取失败 {name}（{bundle}）：{exc}")
    return None
