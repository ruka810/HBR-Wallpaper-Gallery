# -*- coding: utf-8 -*-
"""共享可变运行状态。"""
from __future__ import annotations
import queue
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

ITEMS: list[dict] = []                       # {id,p,c,b,s,w,h}

SELECTED: set[int] = set()

_state_lock = threading.Lock()

_preferences = {"out": "", "folders": [], "last_check": None, "last_thumbnail_sync": None}

_picker_requests = queue.Queue()

_picker_lock = threading.Lock()

_picker_available = threading.Event()

_thumb_pool: ThreadPoolExecutor | None = None

_thumb_inflight = {}

_thumb_failed = set()

_thumb_ready: set[int] = set()

_thumb_lock = threading.Lock()

_stopping = threading.Event()

_full_cache = OrderedDict()

_full_cache_lock = threading.Lock()

_FULL_CACHE_BYTES = 96 * 1024 * 1024

_full_cache_bytes = 0

_BY_ID: dict[int, dict] = {}

_library_job = {"id": 0, "status": "idle", "message": "", "revision": 0}

_library_lock = threading.Lock()

_download_sources = {}

_inventory = {}

_export_lock = threading.Lock()

