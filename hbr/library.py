# -*- coding: utf-8 -*-
"""索引装载/发布、勾选、偏好、收藏夹与导出目录。"""
from __future__ import annotations
from .bundles import _asset_token, _available_bundles, _bundle_files, _bundle_tokens, _matching_bundles
from .catalog import LANGUAGE_NAMES, _catalog_signature, _catalog_version, _image_release_date, _read_release_dates, _version_key, build_index, classify_image, find_server_catalog
from .config import CATALOG_FILE, GAME_BUNDLE_DIR, INDEX_CACHE, INFO_FILE, OUTPUT_ROOT, PREFERENCES_FILE, REMOTE_DIR, SELECTION_FILE, SERVER_INDEX_FILE, THUMB_DEFAULT_W, THUMB_DIR, THUMB_EXTS, UNITY_CACHE_DIR, _CFG
from .thumbs_cache import _cached_thumbnail_files, _thumb_name, _thumb_ready_path
from .util import _ids, _path_key, _read_index_cache, _write_json, log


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

def _job_progress(message, **details):
    with state._library_lock:
        state._library_job.update(message=message, **details)


def _prepare_items(local, server, available, versions, cache_keys):
    """Merge catalog entries by resource path and retain older local bundle fallbacks."""
    rows, sources = {}, {}
    # A cached catalog may still include an untyped copy of the same volume texture.
    volume_paths = {_path_key(entry["p"]) for group in (local, server) for entry in group
                    if entry.get("texture3d")}
    catalogs = sorted(zip((local, server), versions),
                      key=lambda pair: _version_key(pair[1]) if pair[1] else ())
    for group, version in catalogs:
        for entry in group:
            if not entry["b"]:
                continue
            key = _path_key(entry["p"])
            if key in volume_paths:
                continue
            it = rows.setdefault(key, {**entry, "b": [], "key": key})
            it["b"] = list(dict.fromkeys(entry["b"] + it["b"]))
            if version:
                for name in entry["b"]:
                    prior_size = sources.get(name, ("", 0))[1]
                    # The catalog size is attributable if the image has a single owner.
                    sources[name] = (version, max(prior_size, entry["s"] if len(entry["b"]) == 1 else 0))
    tokens = _bundle_tokens(cache_keys, {b for entry in rows.values() for b in entry["b"]})
    originals, previews = defaultdict(list), defaultdict(list)
    downloadable = {}
    thumbnails = _cached_thumbnail_files()
    for it in rows.values():
        matches = [(b, path, origin) for b in it["b"]
                   for path, origin in available.get(b.casefold(), ())]
        it["available"] = [path for _, path, _ in matches]
        it["missing"] = not matches
        need = next((b for b in it["b"] if b in sources), None)
        it["download"] = need if it["missing"] else None
        it["origin"] = matches[0][2] if matches else ("server" if it["download"] else "missing")
        bundle = matches[0][0] if matches else (need or it["b"][0])
        bundle_token = tokens[bundle]
        it["bundle_token"] = bundle_token
        # An index can reuse a numeric ID for a different asset, even within the same bundle.
        it["token"] = _asset_token(bundle_token, it["key"])
        if len(it["b"]) > 1:
            it["fallback_tokens"] = [_asset_token(tokens[name], it["key"]) for name in it["b"] if name != bundle]
        it["cached"] = any(thumbnails.get(_thumb_name(it, ext)) for ext in THUMB_EXTS)
        if it["download"]:
            downloadable[need] = sources[need]
        category, kind, lang, key = classify_image(it["p"])
        it.update(c=category, kind=kind, language=LANGUAGE_NAMES.get(lang, lang),
                  preview_id=None, preview_of=None)
        if kind == "gallery":
            it["c"] = category.replace("剧情CG/", "游戏预览/", 1)
            previews[key].append(it)
        elif key is not None:
            originals[key].append(it)
    for key, group in previews.items():
        full = originals.get(key, ())
        if len(group) == len(full) == 1:
            original, preview = full[0], group[0]
            original["preview_id"] = preview["id"]
            preview["preview_of"] = original["id"]
    return list(rows.values()), downloadable


def load_library(rescan=False, progress=None, server_catalog=None, verify_duplicates=False):
    """Refresh changed catalogs and keep numerical IDs stable across local/server merges."""
    local_cache = _read_index_cache(INDEX_CACHE)
    server_cache = _read_index_cache(SERVER_INDEX_FILE)
    local_old, server_old = local_cache["items"], server_cache["items"]
    previous_ids = {}
    id_owners = {}
    collisions = set()
    for entry in local_old + server_old:
        key, iid = _path_key(entry["p"]), entry["id"]
        if iid in id_owners and id_owners[iid] != key:
            collisions.add(iid)
            continue
        previous_ids.setdefault(key, iid)
        id_owners[iid] = key
    next_id = max(max(id_owners, default=-1) + 1, local_cache.get("next_id", 0),
                  server_cache.get("next_id", 0))

    local_signature = _catalog_signature(CATALOG_FILE)
    local_changed = rescan or local_cache.get("signature") != local_signature
    local, local_cache_keys = (build_index() if local_changed else
                               (local_old, local_cache.get("cache_keys", {})))
    if not local:
        raise ValueError("游戏安装目录中没有可读的图片索引")
    local_version = _catalog_version(CATALOG_FILE) if local_changed else local_cache.get("version", "")

    server_catalog = find_server_catalog() if server_catalog is None else server_catalog
    server, server_signature = server_old, server_cache.get("signature")
    server_version, server_changed = server_cache.get("version", ""), False
    server_cache_keys = server_cache.get("cache_keys", {})
    if server_catalog:
        try:
            signature = _catalog_signature(server_catalog)
            candidate_version = _catalog_version(server_catalog)
            if (server_signature != signature and candidate_version and
                    (not server_version or _version_key(candidate_version) >= _version_key(server_version))):
                fresh, fresh_keys = build_index(catalog_path=server_catalog)
                if not fresh:
                    raise ValueError("游戏的更新目录中没有可读图片")
                server_version = candidate_version
                server, server_cache_keys = fresh, fresh_keys
                server_signature, server_changed = signature, True
        except (OSError, ValueError, struct.error) as exc:
            if progress:
                progress(f"游戏更新目录读取失败，已保留原有索引 · {exc}")
            log(f"游戏更新目录读取失败，使用已有索引：{exc}")
    if not server_signature:
        # A legacy cache recorded all dependencies; its first entry owns the asset.
        server = [{**it, "b": it["b"][:1]} for it in server]
    local_paths = {_path_key(it["p"]) for it in local}
    known_paths = {_path_key(it["p"]) for it in local_old + server_old}
    for group, changed in ((local, local_changed), (server, server_changed)):
        for it in group:
            key = _path_key(it["p"])
            if key not in previous_ids:
                previous_ids[key] = next_id
                next_id += 1
            it["id"] = previous_ids[key]
            if changed:
                it["new"] = int(key not in known_paths or (group is server and key not in local_paths))

    try:
        info = json.loads(INFO_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {}
    if not isinstance(info, dict):
        info = {}

    installed = _bundle_files(GAME_BUNDLE_DIR)
    downloaded = _bundle_files(REMOTE_DIR)
    cache_keys = {**local_cache_keys, **server_cache_keys}
    verified, skipped = _matching_bundles(installed, downloaded) if verify_duplicates else ({}, [])
    available, unity_count = _available_bundles(cache_keys, installed, downloaded, verified)
    items, sources = _prepare_items(local, server, available, (local_version, server_version), cache_keys)
    if local_changed or collisions or next_id != local_cache.get("next_id"):
        _write_json(INDEX_CACHE, {"signature": local_signature, "items": local,
                                  "version": local_version, "next_id": next_id,
                                  "cache_keys": local_cache_keys})
    if server_changed or collisions:
        _write_json(SERVER_INDEX_FILE, {"signature": server_signature, "items": server,
                                        "version": server_version, "next_id": next_id,
                                        "cache_keys": server_cache_keys})

    for item in items:
        rec = info.get(str(item["id"]))
        # Retain recorded dimensions from the prior bundle-only key for existing IDs.
        if (item["id"] not in collisions and isinstance(rec, dict) and
                rec.get("token") in (item["token"], item["bundle_token"])):
            item["w"], item["h"] = rec.get("w"), rec.get("h")
    inventory = {"game": len(installed), "game-cache": unity_count, "download": len(downloaded),
                 "server": len(sources), "catalog": server_version or local_version}
    log(f"图库索引就绪：{len(items)} 张，{sum(it['missing'] for it in items)} 张缺少原图。")
    return items, sources, inventory, verified, skipped


def load_selection():
    if SELECTION_FILE.exists():
        try:
            data = json.loads(SELECTION_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, list) or any(type(i) is not int for i in data):
                raise ValueError("已选图片列表无效")
            state.SELECTED = set(data)
            log(f"已加载勾选状态（{len(state.SELECTED)} 项）。")
            return
        except Exception as exc:
            log(f"勾选缓存损坏：{exc}")
    state.SELECTED = set()
    save_selection()


def save_selection():
    _write_json(SELECTION_FILE, sorted(state.SELECTED))


_last_info_save = 0.0


_info_lock = threading.Lock()


def persist_info(force=False):
    global _last_info_save
    with _info_lock:
        now = time.monotonic()
        if not force and now - _last_info_save < 2:
            return
        info = {str(it["id"]): {"w": it["w"], "h": it["h"], "token": it["token"]}
                for it in state.ITEMS if it["w"] and it["h"]}
        try:
            _write_json(INFO_FILE, info)
            _last_info_save = now
        except OSError as exc:
            log(f"分辨率缓存写入失败：{exc}")


def _publish_library(items, sources, inventory):
    with state._library_lock, state._thumb_lock:
        old = state._BY_ID
        for item in items:
            prior = old.get(item["id"])
            if prior and prior["token"] == item["token"]:
                if not item["w"]:
                    item["w"], item["h"] = prior["w"], prior["h"]
                if item["id"] in state._thumb_ready and not item["cached"]:
                    item["cached"] = bool(_thumb_ready_path(item, THUMB_DEFAULT_W))
        state.ITEMS = items
        state._BY_ID = {item["id"]: item for item in items}
        state._download_sources = sources
        state._thumb_ready.clear()
        state._thumb_ready.update(item["id"] for item in items if item["cached"])
        state._thumb_failed.clear()
        state._inventory = inventory
        state._library_job["revision"] += 1


def _publish_scan(scan):
    items, sources, inventory, _, _ = scan
    _publish_library(items, sources, inventory)


def _read_preferences():
    try:
        data = json.loads(PREFERENCES_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        log(f"设置读取失败：{exc}")
        return
    if isinstance(data, dict):
        state._preferences.update(data)
        last_check = data.get("last_check")
        if "last_thumbnail_sync" not in data and isinstance(last_check, dict) and "time" in last_check:
            thumbs = last_check.get("thumbs")
            if isinstance(thumbs, dict) and {"saved", "failed"} <= thumbs.keys():
                state._preferences["last_thumbnail_sync"] = {"time": last_check["time"], **thumbs}


def _save_preferences(**changes):
    new = {**state._preferences, **changes}
    _write_json(PREFERENCES_FILE, new)
    state._preferences.update(changes)


def _settings_path():
    return Path(state._preferences["out"]) if state._preferences["out"] else OUTPUT_ROOT


def _export_directory(value):
    if not isinstance(value, str):
        raise ValueError("请输入绝对目录路径")
    value = value.strip()
    root = Path(value) if value else OUTPUT_ROOT
    if not root.is_absolute():
        raise ValueError("请输入完整的本地文件夹路径")
    root = root.resolve()
    protected = (GAME_BUNDLE_DIR.parents[3], UNITY_CACHE_DIR,
                 Path(_CFG.get("cache_dir") or Path.home() /
                      "AppData/LocalLow/wfs/HeavenBurnsRed/com.unity.addressables"),
                 REMOTE_DIR, THUMB_DIR)
    for directory in protected:
        if root.is_relative_to(directory.resolve()):
            raise ValueError("此目录属于游戏资源或图库缓存")
    return root


def _writable_directory(value):
    root = _export_directory(value)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=".hbr-write-", dir=root):
        pass
    return root


def _collection_rows():
    ids = {item["key"]: item["id"] for item in state.ITEMS}
    return [{"id": row["id"], "name": row["name"],
             "ids": [ids[key] for key in row["keys"] if key in ids],
             "count": len(row["keys"])} for row in state._preferences["folders"]]


def _edit_collection(body):
    action = body.get("action")
    folders = list(state._preferences["folders"])
    folder_id = body.get("id")
    index = next((i for i, row in enumerate(folders) if row["id"] == folder_id), None)
    if action != "create" and index is None:
        raise ValueError("收藏夹已不存在")
    if action in {"create", "rename"}:
        name = body.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
            raise ValueError("收藏夹名称需要 1 到 60 个字符")
        name = name.strip()
        if any(i != index and row["name"].casefold() == name.casefold()
               for i, row in enumerate(folders)):
            raise ValueError("已存在同名收藏夹")
        if action == "create":
            folder_id = uuid4().hex
            folders.append({"id": folder_id, "name": name, "keys": []})
        else:
            folders[index] = {**folders[index], "name": name}
    elif action == "delete":
        del folders[index]
    elif action in {"add", "remove"}:
        by_id = state._BY_ID
        keys = {by_id[i]["key"] for i in _ids(body) if i in by_id}
        old = set(folders[index]["keys"])
        keys = old | keys if action == "add" else old - keys
        folders[index] = {**folders[index], "keys": sorted(keys)}
    else:
        raise ValueError("未知收藏夹操作")
    _save_preferences(folders=folders)
    return {"folders": _collection_rows(), "id": folder_id}


def _edit_selection(body):
    action = body.get("action")
    ids = set(_ids(body))
    if action == "add":
        new = state.SELECTED | ids.intersection(state._BY_ID)
    elif action == "remove":
        new = state.SELECTED - ids
    elif action == "clear":
        new = set()
    else:
        raise ValueError("未知勾选操作")
    _write_json(SELECTION_FILE, sorted(new))
    state.SELECTED.clear()
    state.SELECTED.update(new)
    return {"ids": sorted(state.SELECTED)}


def index_payload():
    with state._thumb_lock:
        items = [{key: item[key] for key in
                  ("id", "p", "c", "w", "h", "missing", "kind", "preview_id",
                   "preview_of", "origin", "language", "token")} |
                 {"new": item.get("new", 0), "cached": item["id"] in state._thumb_ready,
                  "downloadable": bool(item["download"])} for item in state.ITEMS]
        revision = state._library_job["revision"]
    dates = _read_release_dates()
    for item in items:
        day = _image_release_date(item, dates)
        if day:
            item["release_date"] = day
    return {"items": items, "revision": revision}

