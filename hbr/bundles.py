# -*- coding: utf-8 -*-
"""Bundle 文件扫描。"""
from __future__ import annotations
from .config import CDN_ROOT, REMOTE_DIR, UNITY_CACHE_DIR
from .extractor import _UnityPy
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


def _bundle_files(root):
    if not root.is_dir():
        return {}
    files = {}
    with os.scandir(root) as entries:
        for entry in entries:
            if not re.fullmatch(r"[\w.-]+\.bundle", entry.name, re.IGNORECASE):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_size:
                    files[entry.name.casefold()] = Path(entry.path)
            except OSError:
                continue
    return files

def _matching_bundles(installed, downloaded):
    verified, skipped = {}, []
    for name in sorted(installed.keys() & downloaded.keys()):
        game, cached = installed[name], downloaded[name]
        try:
            signatures = _file_signature(game), _file_signature(cached)
            if signatures[0][2] != signatures[1][2]:
                raise ValueError("大小不同")
            with game.open("rb") as left, cached.open("rb") as right:
                while chunk := left.read(1024 * 1024):
                    if chunk != right.read(len(chunk)):
                        raise ValueError("内容不同")
                if right.read(1):
                    raise ValueError("内容不同")
            if signatures != (_file_signature(game), _file_signature(cached)):
                raise ValueError("校验期间文件发生变化")
            verified[name] = (game, cached, signatures)
        except (OSError, ValueError) as exc:
            skipped.append({"name": name, "reason": str(exc)})
    return verified, skipped


def _available_bundles(cache_keys, installed, downloaded, verified=None):
    available = defaultdict(list)
    # Keep the existing tool copy ahead of an unverified same-name installation file.
    for origin, files in (("download", downloaded), ("game", installed)):
        for name, path in files.items():
            if origin == "download" and name in (verified or {}):
                continue
            available[name].append((path, origin))
    unity_names = set()
    if UNITY_CACHE_DIR.is_dir():
        for bundle, (name, version_hash) in cache_keys.items():
            version_dir = UNITY_CACHE_DIR / name / version_hash
            path = version_dir / "__data"
            try:
                if path.stat().st_size and (version_dir / "__info").is_file():
                    key = bundle.casefold()
                    available[key].append((path, "game-cache"))
                    unity_names.add(key)
            except OSError:
                continue
    return available, len(unity_names)


def _bundle_tokens(cache_keys, bundles):
    return {name: hashlib.blake2s(
        f"{name.casefold()}:{cache_keys.get(name, ('', ''))[1]}".encode(), digest_size=8
    ).hexdigest() for name in bundles}


def _asset_token(bundle_token, key):
    return hashlib.blake2s(f"{bundle_token}:{key}".encode(), digest_size=8).hexdigest()


def download_bundles(sources, progress):
    """Publish each verified download atomically, allowing other bundles to finish after errors."""
    _cache_destination(REMOTE_DIR)
    REMOTE_DIR.mkdir(parents=True, exist_ok=True)

    def download(entry):
        name, (version, expected_size) = entry
        dst = REMOTE_DIR / name
        tmp = dst.with_suffix(f".{uuid4().hex}.part")
        try:
            url = f"{CDN_ROOT}/{version}/StandaloneWindows64/{name}"
            req = Request(url, headers={"User-Agent": "UnityPlayer/2021.3.33f1"})
            with urlopen(req, timeout=25) as response, tmp.open("wb") as output:
                header = response.read(8)
                if not header.startswith((b"UnityFS\0", b"UnityRaw", b"UnityWeb")):
                    raise ValueError("响应不是 Unity 资源包")
                output.write(header)
                while chunk := response.read(1024 * 1024):
                    output.write(chunk)
                received = output.tell()
                length = response.headers.get("Content-Length")
                if length is not None and received != int(length):
                    raise ValueError("资源包下载不完整")
                if expected_size and received != expected_size:
                    raise ValueError(f"资源包大小不符（{received} / {expected_size} 字节）")
            with tmp.open("rb") as stream:
                if not _UnityPy.load(stream, path=str(REMOTE_DIR)).container:
                    raise ValueError("资源包中没有可读取的资源")
            os.replace(tmp, dst)
            return name, None
        except Exception as exc:
            log(f"下载失败 {name}：{exc}")
            return name, str(exc)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as exc:
                log(f"下载临时文件无法删除 {tmp.name}：{exc}")

    failures = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = [pool.submit(download, entry) for entry in sources.items()]
        for done, task in enumerate(as_completed(tasks), 1):
            name, error = task.result()
            if error:
                failures[name] = error
            progress(done, len(tasks))
    return failures


def _remove_matching_bundles(verified, skipped):
    removed = released = 0
    for name, (game, cached, signatures) in verified.items():
        try:
            _cache_destination(cached.parent)
            if cached.parent != REMOTE_DIR or cached.resolve() == game.resolve():
                raise ValueError("缓存位置与游戏目录重叠")
            if signatures != (_file_signature(game), _file_signature(cached)):
                raise ValueError("清理前文件发生变化")
            cached.unlink()
            removed += 1
            released += signatures[1][2]
        except (OSError, ValueError) as exc:
            skipped.append({"name": name, "reason": str(exc)})
    return {"removed": removed, "bytes": released, "skipped": skipped}

