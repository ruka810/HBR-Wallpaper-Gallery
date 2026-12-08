# -*- coding: utf-8 -*-
"""路径、配置与常量。"""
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


# ----------------------------------------------------------------------------
# 路径配置
# ----------------------------------------------------------------------------
DEFAULT_GAME_DIR = Path(
    r"C:\Program Files (x86)\Steam\steamapps\common\HeavenBurnsRed\HeavenBurnsRed_Data"
    r"\StreamingAssets\aa\StandaloneWindows64"
)

TOOL_DIR = Path(__file__).resolve().parent.parent   # 程序自身的文件夹（移动整个文件夹即可，其余路径都相对它）
INDEX_CACHE = TOOL_DIR / "hbr_index.json"
INFO_FILE = TOOL_DIR / "hbr_info.json"               # 已解析到的分辨率映射
THUMB_DIR = TOOL_DIR / "hbr_thumbs"
SELECTION_FILE = TOOL_DIR / "hbr_selection.json"     # 已选 id
OUTPUT_ROOT = TOOL_DIR / "HBR_Wallpapers"
PREFERENCES_FILE = TOOL_DIR / "hbr_preferences.json"
WEB_DIR = TOOL_DIR / "web"
CONFIG_FILE = TOOL_DIR / "hbr_config.json"           # 可选：游戏数据目录/缓存目录配置
SERVER_INDEX_FILE = TOOL_DIR / "hbr_index_server.json"
RELEASE_DATES_SEED = TOOL_DIR / "data" / "release_dates.json"
RELEASE_DATES_CACHE = TOOL_DIR / "hbr_release_dates.json"
RELEASE_DATES_ROOT = "https://master.hbr.quest/v1/"
RELEASE_DATES_TABLES = {"cards": "styles", "events": "events"}
JAPAN_TIME = timezone(timedelta(hours=9))
REMOTE_DIR = TOOL_DIR / "remote_q"
LOG_DIR = TOOL_DIR / "logs"
LOG_FILE = LOG_DIR / "app.log"
WALLPAPER_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "HBR-Wallpaper-Gallery"
CDN_HOST = "heaven-burns-red-assets.akamaized.net"
CDN_ROOT = f"https://{CDN_HOST}/prod/assets"
INDEX_VERSION = 4

# 游戏数据目录：默认指向本机游戏路径，也可在 hbr_config.json 里写 {"game_dir": "..."} 覆盖
_CFG = {}
_config_error = None
try:
    config = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict):
        raise ValueError("配置必须是 JSON 对象")
    for key in ("game_dir", "unity_cache_dir", "cache_dir"):
        value = config.get(key)
        if value is not None and (not isinstance(value, str) or "\x00" in value):
            raise ValueError(f"{key} 必须是目录路径字符串")
    _CFG = config
except FileNotFoundError:
    pass
except (OSError, ValueError) as exc:
    _config_error = str(exc)


def _detect_game_dir() -> Path:
    """按 配置 > 默认路径 > Steam 库 的顺序定位游戏资源目录。"""
    cand: list[Path] = []
    cfg_dir = _CFG.get("game_dir")
    if cfg_dir:
        cand.append(Path(cfg_dir))
    cand.append(DEFAULT_GAME_DIR)
    # 扫描 Steam 安装库
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            steam = Path(winreg.QueryValueEx(k, "SteamPath")[0])
        cand.append(steam)
        vdf = steam / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            txt = vdf.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r'"path"\s+"([^"]+)"', txt):
                cand.append(Path(m.group(1).replace("\\\\", "\\")))
    except Exception:
        pass
    for base in cand:
        base = Path(base)
        for sub in (
            base / "HeavenBurnsRed_Data" / "StreamingAssets" / "aa" / "StandaloneWindows64",
            base / "steamapps" / "common" / "HeavenBurnsRed" / "HeavenBurnsRed_Data"
                 / "StreamingAssets" / "aa" / "StandaloneWindows64",
            base,
        ):
            if sub.is_dir() and (sub.parent / "catalog.bin").is_file():
                return sub
    return cand[0] if cand else DEFAULT_GAME_DIR


GAME_BUNDLE_DIR = _detect_game_dir()
CATALOG_FILE = GAME_BUNDLE_DIR.parent / "catalog.bin"
UNITY_CACHE_DIR = Path(_CFG.get("unity_cache_dir") or
                       Path.home() / "AppData/LocalLow/Unity/wfs_HeavenBurnsRed")

THUMB_DEFAULT_W = 256
THUMB_QUALITY = 82
THUMB_CACHE_NAME = re.compile(r"[0-9]+(?:-[0-9a-f]{16})?\.(?:png|webp)")
try:
    from PIL import features as _PIL_FEATURES
    THUMB_EXT = "webp" if _PIL_FEATURES.check("webp") else "png"
except Exception:
    THUMB_EXT = "png"
THUMB_EXTS = ("webp", "png") if THUMB_EXT == "webp" else ("png", "webp")
BUNDLE_LRU_CAP = 8     # 每个工作线程的 bundle 缓存上限
THUMB_WORKERS = 4
EXPORT_WORKERS = 6     # 导出并发线程数

UINT32_MAX = 0xFFFFFFFF
DYN_STR = 0x40000000
UNI_STR = 0x80000000
STR_MASK = 0x3FFFFFFF
EXPORT_EXTS = (".png", ".jpg", ".jpeg", ".bmp")
IMAGE_EXTS = EXPORT_EXTS + (".tga", ".tif", ".tiff", ".psd", ".dds", ".webp", ".exr", ".gif")
