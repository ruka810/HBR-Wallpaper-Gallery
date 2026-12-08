# -*- coding: utf-8 -*-
"""本地 HTTP 服务与路由。"""
from __future__ import annotations
from .config import THUMB_DEFAULT_W, WEB_DIR
from .export import _set_wallpaper
from .jobs import _estimate, _start_library_job
from .library import _collection_rows, _edit_collection, _edit_selection, _save_preferences, _settings_path, _writable_directory, index_payload
from .thumbs import _full_image, _request_thumb, _thumbnail_inventory
from .util import _ids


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
from . import util

class GalleryServer(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True

    def handle_error(self, request, client_address):
        if util._logger is not None:
            util._logger.error("HTTP 连接异常（%s）\n%s", client_address, traceback.format_exc())


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, data, ctype, status=200, cache="no-store", **headers):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), str(value))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, obj, status=200):
        self._send(json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= 3_000_000:
            raise ValueError("请求大小无效")
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError("请求格式无效")
        return data

    def log_message(self, *a):
        pass

    def _local_request(self, mutation=False):
        host = f"127.0.0.1:{self.server.server_port}"
        origin = self.headers.get("Origin")
        fetch_site = self.headers.get("Sec-Fetch-Site")
        return (self.headers.get("Host") == host and
                fetch_site in (None, "none", "same-origin") and
                (not origin or origin == "http://" + host) and
                (not mutation or self.headers.get_content_type() == "application/json"))

    def do_GET(self):
        if not self._local_request():
            self._json({"error": "仅接受本机图库请求"}, 403)
            return
        url = urlparse(self.path)
        file_info = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
                     "/app.js": ("app.js", "text/javascript")}.get(url.path)
        try:
            if file_info:
                self._send((WEB_DIR / file_info[0]).read_bytes(), file_info[1] + "; charset=utf-8",
                           Content_Security_Policy="default-src 'self'; img-src 'self' blob: data:; "
                                                   "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            elif url.path == "/index":
                self._json(index_payload())
            elif url.path == "/state":
                with state._state_lock:
                    self._json({"ids": sorted(state.SELECTED), "out": str(_settings_path()),
                                "folders": _collection_rows(), "picker": state._picker_available.is_set()})
            elif url.path == "/status":
                with state._library_lock:
                    payload = {"job": state._library_job.copy(), "inventory": state._inventory.copy()}
                with state._state_lock:
                    payload["last_check"] = state._preferences["last_check"]
                self._json(payload)
            elif url.path == "/thumbnail-status":
                counts, _, _ = _thumbnail_inventory(include_obsolete=True)
                with state._state_lock:
                    last_sync = state._preferences.get("last_thumbnail_sync")
                self._json({"counts": counts, "last_sync": last_sync})
            elif url.path in {"/thumb", "/full"}:
                self._asset(url)
            else:
                self._json({"error": "页面不存在"}, 404)
        except (OSError, ValueError) as exc:
            self._json({"error": str(exc)}, 400)

    def _asset(self, url):
        query = parse_qs(url.query)
        iid = int(query.get("id", ["-1"])[0])
        item = state._BY_ID.get(iid)
        if not item:
            self._json({"error": "图片不存在"}, 404)
            return
        version = query.get("v", [""])[0]
        if version and version != item["token"]:
            self._json({"error": "图片来源已更新"}, 409)
            return
        if url.path == "/full":
            data = None if item["missing"] else _full_image(item)
            if data is not None:
                self._send(data, "image/png")
            else:
                self._json({"error": "原始贴图无法读取"}, 404)
            return
        width = int(query.get("w", [str(THUMB_DEFAULT_W)])[0])
        if not 32 <= width <= 1024:
            raise ValueError("缩略图尺寸无效")
        file, status, _ = _request_thumb(item, width)
        if file:
            ctype = "image/webp" if file.suffix.lower() == ".webp" else "image/png"
            self._send(file.read_bytes(), ctype,
                       cache="private, max-age=86400" if version else "no-store",
                       X_Image_Width=item["w"] or 0, X_Image_Height=item["h"] or 0)
        else:
            self._json({"status": status}, 202 if status == "pending" else 404)

    def do_POST(self):
        if not self._local_request(mutation=True):
            self.close_connection = True
            self._json({"error": "仅接受本机图库请求"}, 403)
            return
        try:
            body = self._read_body()
            self._post(urlparse(self.path).path, body)
        except (OSError, ValueError, RuntimeError) as exc:
            self._json({"error": str(exc)}, 400)

    def _post(self, path, body):
        if path == "/selection":
            with state._state_lock:
                result = _edit_selection(body)
        elif path == "/collections":
            with state._state_lock:
                result = _edit_collection(body)
        elif path == "/settings":
            value = body.get("out")
            out = _writable_directory(value)
            with state._state_lock:
                _save_preferences(out=str(out) if value.strip() else "")
            result = {"out": str(out)}
        elif path == "/openout":
            if "job" in body:
                with state._library_lock:
                    out = state._library_job.get("out") if body["job"] == state._library_job["id"] else None
                if not out:
                    raise ValueError("找不到该任务的保存目录")
            else:
                with state._state_lock:
                    out = _settings_path()
            os.startfile(_writable_directory(str(out)))
            result = {}
        elif path == "/wallpaper":
            result = _set_wallpaper(body)
        elif path == "/pick":
            if not state._picker_available.is_set():
                raise ValueError("无法打开系统文件夹窗口，请直接输入路径")
            if not state._picker_lock.acquire(blocking=False):
                self._json({"error": "文件夹选择窗口已打开"}, 409)
                return
            response = queue.Queue()
            state._picker_requests.put((body.get("out", ""), response))
            try:
                selection, error = response.get(timeout=300)
                if error:
                    raise ValueError(error)
                result = {"out": selection}
            except queue.Empty:
                raise ValueError("文件夹选择已超时") from None
            finally:
                state._picker_lock.release()
        elif path in {"/estimate", "/jobs"}:
            action = body.get("action")
            allowed = ("preview", "export") if path == "/estimate" else (
                "preview", "export", "refresh", "thumbnails", "dates")
            if action not in allowed:
                raise ValueError("未知图库操作")
            ids = _ids(body)
            if action in ("preview", "export") and not ids:
                raise ValueError("请先选择图片")
            if path == "/estimate":
                result = _estimate(action, ids)
            else:
                categories = None
                if "categories" in body:
                    values = body["categories"]
                    if (action not in {"refresh", "thumbnails"} or not isinstance(values, list) or
                            not values or any(not isinstance(value, str) or not value.strip() for value in values)):
                        raise ValueError("请至少勾选一个有效的图库分类")
                    categories = list(dict.fromkeys(values))
                job = _start_library_job(action, ids, body.get("revision"), categories,
                                         bool(body.get("convert")) and action == "thumbnails")
                if job is None:
                    self._json({"error": "图库正在运行另一项任务"}, 409)
                else:
                    self._json(job, 202)
                return
        else:
            self._json({"error": "操作不存在"}, 404)
            return
        self._json(result)

