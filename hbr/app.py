# -*- coding: utf-8 -*-
"""启动、Tk 窗口、致命错误与异常钩子。"""
from __future__ import annotations
from .config import CATALOG_FILE, CONFIG_FILE, GAME_BUNDLE_DIR, LOG_FILE, THUMB_WORKERS, _config_error
from .extractor import PIL_OK, UNITYPY_OK
from .library import _publish_scan, _read_preferences, _settings_path, load_library, load_selection, persist_info
from .server import GalleryServer, Handler
from .util import log, log_exception, setup_logging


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
from . import thumbs
from . import util

def _install_exception_hooks() -> None:
    """主线程/后台线程的未捕获异常统一写入日志，避免 .pyw 静默退出。"""
    def excepthook(exc_type, exc_value, exc_tb):
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        if util._logger is not None:
            util._logger.error("未捕获异常\n%s", text)
        if issubclass(exc_type, (SystemExit, KeyboardInterrupt)):
            return
        try:
            _fatal(f"程序遇到未处理的错误：\n{exc_value}\n\n详细信息见日志：\n{LOG_FILE}")
        except SystemExit:
            pass

    def thread_excepthook(args):
        if args.exc_type is SystemExit:
            return
        text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        name = getattr(args.thread, "name", "?")
        if util._logger is not None:
            util._logger.error("线程 %s 未捕获异常\n%s", name, text)

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook


def _fatal(msg: str) -> None:
    """致命错误：日志、控制台与图形弹窗多通道提示（.pyw 无控制台也能看到）。"""
    if util._logger is not None:
        util._logger.error("致命错误：%s", msg)
    if sys.stdout is not None:
        print(msg, flush=True)
    text = f"{msg}\n\n日志：{LOG_FILE}"
    try:
        import tkinter as tk
        from tkinter import messagebox
        _r = tk.Tk()
        _r.withdraw()
        messagebox.showerror("HBR 壁纸图库", text)
        _r.destroy()
    except Exception:
        pass
    raise SystemExit(msg)


def main():
    setup_logging()
    _install_exception_hooks()
    if sys.version_info < (3, 11):
        _fatal("请使用 Python 3.11 或更高版本运行图库。")
    if _config_error is not None:
        _fatal(f"无法读取 {CONFIG_FILE.name}。\n{_config_error}")
    if not PIL_OK or not UNITYPY_OK:
        missing = [name for name, ok in (("Pillow", PIL_OK), ("UnityPy", UNITYPY_OK)) if not ok]
        _fatal("缺少依赖：" + "、".join(missing) +
               "\n\n请在本文件夹打开命令行后执行：\n    python -m pip install -r requirements.txt")
    if not GAME_BUNDLE_DIR.is_dir() or not CATALOG_FILE.is_file():
        _fatal("未找到游戏资源目录：\n" + str(GAME_BUNDLE_DIR) +
               "\n\n请确认游戏已安装，或在 hbr_config.json 中填写实际的 StandaloneWindows64 目录。")

    stop = state._stopping
    runtime = {}
    _read_preferences()
    load_selection()

    def start():
        try:
            _publish_scan(load_library(rescan="--rescan" in sys.argv))
            if stop.is_set():
                return
            thumbs.init_pool()
            server = GalleryServer(("127.0.0.1", 0), Handler)
            runtime["server"] = server
            url = f"http://127.0.0.1:{server.server_port}/"
            runtime["url"] = url
            log(f"本地图库已启动：{url}")
            webbrowser.open(url)
            server.serve_forever()
        except Exception as exc:
            log_exception(f"图库服务启动失败：{exc}")
            runtime["error"] = str(exc)
            stop.set()

    def window():
        import tkinter as tk
        from tkinter import filedialog, ttk
        root = tk.Tk()
        root.title("HBR 壁纸图库")
        root.geometry("480x174")
        root.configure(bg="#151920")

        def report_callback_exception(exc_type, exc_value, exc_tb):
            text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            if util._logger is not None:
                util._logger.error("Tk 回调异常\n%s", text)

        root.report_callback_exception = report_callback_exception
        label = tk.Label(root, text="正在读取图库索引…", fg="#ecedf0", bg="#151920",
                         font=("Microsoft YaHei", 11), justify="left", wraplength=430)
        label.pack(padx=12, pady=14, fill="both", expand=True)

        def close():
            stop.set()
            root.destroy()

        def update():
            if stop.is_set():
                root.destroy()
                return
            if runtime.get("url"):
                label.config(text="图库正在运行\n" + runtime["url"])
            try:
                value, response = state._picker_requests.get_nowait()
            except queue.Empty:
                pass
            else:
                try:
                    initial = Path(value) if isinstance(value, str) and value else _settings_path()
                    if not initial.is_dir():
                        initial = Path.home()
                    root.lift()
                    selection = filedialog.askdirectory(parent=root, initialdir=str(initial),
                                                        title="选择图片保存目录", mustexist=True)
                    response.put((selection, None))
                except (OSError, ValueError, tk.TclError) as exc:
                    response.put(("", str(exc)))
            if not stop.is_set():
                root.after(150, update)

        root.protocol("WM_DELETE_WINDOW", close)
        ttk.Button(root, text="退出图库", command=close).pack(pady=(0, 14))
        state._picker_available.set()
        root.after(150, update)
        try:
            root.mainloop()
        finally:
            state._picker_available.clear()

    worker = threading.Thread(target=start, daemon=True, name="gallery-server")
    worker.start()
    try:
        try:
            window()
        except Exception as exc:
            log(f"窗口无法打开，图库继续在浏览器运行：{exc}")
            stop.wait()
    except KeyboardInterrupt:
        stop.set()
    finally:
        stop.set()
        server = runtime.get("server")
        if server is not None and worker.is_alive():
            server.shutdown()
            server.server_close()
        thumbs.shutdown_pool()
        if state.ITEMS:
            persist_info(force=True)
    if runtime.get("error"):
        _fatal("图库启动失败：\n" + runtime["error"])

