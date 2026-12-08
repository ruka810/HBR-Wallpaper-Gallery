# -*- coding: utf-8 -*-
"""catalog.bin 解析、分类、上线日期与服务器目录同步。"""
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

from .config import (CATALOG_FILE, CDN_ROOT, DYN_STR, INDEX_VERSION, JAPAN_TIME, REMOTE_DIR,
                     RELEASE_DATES_CACHE, RELEASE_DATES_ROOT, RELEASE_DATES_SEED,
                     RELEASE_DATES_TABLES, STR_MASK, UNI_STR, UINT32_MAX, _CFG)
from .util import _cache_destination, _path_key, _write_json, image_like, log


LANGUAGE_NAMES = {"ko": "韩文", "zhtw": "繁中"}
STORY_GROUPS = {"MC": "主线 MC", "AC": "活动 AC"}


def story_category(chapter):
    code = re.match(r"([A-Z]{2})\d", chapter.upper())
    if code:
        prefix = code[1]
        group = STORY_GROUPS.get(prefix, prefix)
    elif chapter.lower().startswith("memorystory"):
        group = "记忆剧情"
    else:
        group = "其他剧情"
    return f"剧情CG/{group}/{chapter}"


def classify_image(path):
    parts = path.replace("\\", "/").strip("/").split("/")
    folded = [p.casefold() for p in parts]
    lang = ""
    if len(parts) > 4 and folded[0] == "assets" and folded[2] == "localize":
        lang = folded[3]
        parts = parts[:2] + parts[4:]
        folded = folded[:2] + folded[4:]
    stem = parts[-1].rsplit(".", 1)[0].casefold()
    category = "其他贴图"
    kind = "utility"
    pair_key = None
    if folded[:3] == ["assets", "contents", "image"] and len(parts) >= 6:
        folder, chapter = folded[3], parts[4]
        if folder in ("still", "gallery"):
            kind = "cg" if folder == "still" else "gallery"
            key_stem = stem.removeprefix("thumb_") if folder == "gallery" else stem
            for code in ("ko", "zhtw"):
                if key_stem.endswith("_" + code) and (kind == "gallery" or lang == code):
                    key_stem = key_stem.removesuffix("_" + code)
                    lang = code
                    break
            if chapter.casefold() == "common":
                code = re.match(r"(?:still_)?([a-z]{2}\d{2}[a-z0-9]*)_", key_stem)
                if code:
                    chapter = code[1].upper()
            pair_key = (chapter.casefold(), key_stem, lang)
            category = story_category(chapter)
            if folder == "still" and folded[4] in {"bathroomscape", "bathroomwashingplace", "sky"}:
                category, kind = f"场景背景/{chapter}", "background"
            elif folder == "still" and (folded[4] == "time" or stem == "bg_gameover_black"):
                category, kind = f"剧情演出素材/{chapter}", "scene_part"
        elif folder == "background":
            category, kind = f"场景背景/{chapter}", "background"
        elif folder in ("advparts", "itemcut"):
            category, kind = f"剧情演出素材/{parts[3]}/{chapter}", "scene_part"
        else:
            category = f"其他贴图/图片素材/{parts[3]}"
    elif folded[:3] == ["assets", "contents", "character"] and len(parts) >= 5:
        if "card" in folded[4:-2] and (stem == folded[-2] or re.search(r"_r\d+[a-z]?$", stem)):
            category, kind = f"角色卡面/{parts[3]}", "card"
        else:
            category = f"其他贴图/角色附属/{parts[3]}"
    elif folded[:4] == ["assets", "contents", "duel", "character"] and len(parts) >= 8:
        if folded[-2] == "card" and stem == folded[-3]:
            category, kind = f"角色卡面/对决/{parts[4].removeprefix('Duel_')}", "card"
        else:
            category = "其他贴图/对决附属"
    elif folded[:2] == ["assets", "ui"]:
        category = "其他贴图/界面/" + "/".join(parts[2:4])
    elif len(parts) >= 3:
        category = f"其他贴图/{parts[2]}"
    return category, kind, lang, pair_key


# ----------------------------------------------------------------------------
# catalog.bin 索引（mmap）
# ----------------------------------------------------------------------------
def _u32(m, offset):
    return struct.unpack_from("<I", m, offset)[0]


def _make_catalog_reader(m):
    @lru_cache(maxsize=500_000)
    def auto_string(sid):
        if sid == UINT32_MAX:
            return None
        off = sid & STR_MASK
        n = _u32(m, off - 4)
        enc = "utf-16-le" if sid & UNI_STR else "ascii"
        return m[off:off + n].decode(enc, errors="replace")

    @lru_cache(maxsize=500_000)
    def read_string(sid, sep):
        if sid == UINT32_MAX:
            return None
        if not sid & DYN_STR:
            return auto_string(sid)
        parts = []
        seen = set()
        nxt = sid
        while nxt != UINT32_MAX:
            off = nxt & STR_MASK
            if off in seen:
                raise ValueError("目录字符串引用存在循环")
            seen.add(off)
            parts.append(auto_string(_u32(m, off)) or "")
            nxt = _u32(m, off + 4)
        return sep.join(reversed(parts))

    def read_key_string(kof):
        to, oo = _u32(m, kof), _u32(m, kof + 4)
        if read_string(_u32(m, to + 4), ".") != "System.String":
            return None
        sid = _u32(m, oo)
        sep = struct.unpack_from("<H", m, oo + 4)[0]
        return read_string(sid, chr(sep))

    return read_string, read_key_string


def build_index(progress=None, catalog_path=None):
    cat_file = catalog_path or CATALOG_FILE
    items = []
    cache_keys = {}
    with open(cat_file, "rb") as f:
        m = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    try:
        read_string, read_key_string = _make_catalog_reader(m)
        keys_offset = _u32(m, 8)
        if not 4 <= keys_offset <= len(m):
            raise ValueError("目录索引位置无效")
        key_bytes = _u32(m, keys_offset - 4)
        if key_bytes % 8 or key_bytes > len(m) - keys_offset:
            raise ValueError("目录索引大小无效")
        key_count = key_bytes // 8
        log(f"开始扫描目录，共 {key_count} 个 key …")
        last = time.time()
        for i in range(key_count):
            if (i & 0x3FFF) == 0 and time.time() - last > 0.5:
                last = time.time()
                if progress:
                    progress(i, key_count)
            entry = keys_offset + i * 8
            try:
                path = read_key_string(_u32(m, entry))
            except Exception:
                continue
            if not path or not image_like(path):
                continue
            owners = []
            volume_only = True
            size = 0
            loc_set = _u32(m, entry + 4)
            try:
                loc_count = _u32(m, loc_set - 4) // 4
                for li in range(loc_count):
                    loc = _u32(m, loc_set + li * 4)
                    dep_set = _u32(m, loc + 12)
                    if dep_set == UINT32_MAX or _u32(m, dep_set - 4) < 4:
                        continue
                    # BundledAssetProvider loads the asset from the first dependency.
                    dep = _u32(m, dep_set)
                    name = read_string(_u32(m, dep), "/")
                    if not name or not re.fullmatch(r"[\w.-]+\.bundle", name, re.IGNORECASE):
                        continue
                    if volume_only:
                        try:
                            # ResourceLocation's type ID points to an assembly and class name.
                            type_offset = _u32(m, loc + 24)
                            volume_only = read_string(_u32(m, type_offset + 4), ".") == "UnityEngine.Texture3D"
                        except (struct.error, ValueError):
                            volume_only = False
                    if name in owners:
                        continue
                    owners.append(name)
                    try:
                        # Addressables AssetBundleRequestOptions holds the cache name and Hash128.
                        options = _u32(m, _u32(m, dep + 20) + 4)
                        hash_offset, name_id, _, bundle_size = struct.unpack_from("<4I", m, options)
                        size = max(size, bundle_size)
                        if name not in cache_keys:
                            cache_name = read_string(name_id, "_")
                            cache_hash = m[hash_offset:hash_offset + 16]
                            if (cache_name and re.fullmatch(r"[\w-]+", cache_name)
                                    and len(cache_hash) == 16 and any(cache_hash)):
                                cache_keys[name] = (cache_name, cache_hash.hex())
                    except (struct.error, ValueError):
                        pass
            except (struct.error, ValueError):
                pass
            if owners:
                item = {"p": path, "b": owners, "s": size, "w": None, "h": None}
                if volume_only:
                    item["texture3d"] = True
                items.append(item)
    finally:
        m.close()
    log(f"扫描完成，找到 {len(items)} 个候选图片资产。")
    return items, cache_keys



def _fetch_release_dates(group):
    table = RELEASE_DATES_TABLES[group]
    request = Request(f"{RELEASE_DATES_ROOT}{table}.json", headers={
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36",
    })
    limit = 24 * 1024 * 1024
    with urlopen(request, timeout=12) as response:
        body = response.read(limit + 1)
    if len(body) > limit:
        raise ValueError("上线日期表超出大小限制")
    rows = json.loads(body)
    if not isinstance(rows, list):
        raise ValueError("上线日期表格式无效")
    dates = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("in_date"), str):
            continue
        if group == "cards":
            match = re.fullmatch(r"([a-z0-9_]+)\.webp", str(row.get("bg")), re.IGNORECASE)
            if not match:
                continue
            key = match[1].casefold()
        else:
            # Original events use SideEvent.AC0001 in the table and AC01 in the image index.
            match = re.fullmatch(r"SideEvent\.([a-z]{2})(\d{4})", str(row.get("label")), re.IGNORECASE)
            if not match:
                continue
            key = f"{match[1].casefold()}{int(match[2]):02d}"
        try:
            stamp = datetime.fromisoformat(row["in_date"])
            if stamp.tzinfo is None:
                continue
            day = stamp.astimezone(JAPAN_TIME).date().isoformat()
        except (ValueError, OverflowError):
            continue
        dates[key] = min(day, dates.get(key, day))
    if not dates:
        raise ValueError(f"上线日期表没有可用记录 · {table}")
    return dict(sorted(dates.items()))


def _sync_release_dates():
    with ThreadPoolExecutor(max_workers=2) as executor:
        dates = dict(zip(RELEASE_DATES_TABLES, executor.map(_fetch_release_dates, RELEASE_DATES_TABLES)))
    _write_json(RELEASE_DATES_CACHE, dates)


def _read_release_dates():
    for path in (RELEASE_DATES_CACHE, RELEASE_DATES_SEED):
        try:
            dates = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(dates, dict) and all(
                isinstance(dates.get(group), dict) and dates[group] for group in RELEASE_DATES_TABLES
            ):
                return dates
        except (OSError, ValueError):
            pass
    return {"cards": {}, "events": {}}


def _image_release_date(item, dates):
    if item["kind"] == "card" and not item["c"].startswith("角色卡面/对决/"):
        path = _path_key(item["p"]).split("/")
        stem = path[-1].rsplit(".", 1)[0]
        return dates["cards"].get(stem) or dates["cards"].get(path[-2])
    if item["kind"] in ("cg", "gallery"):
        chapter = item["c"].rsplit("/", 1)[-1].casefold()
        return dates["events"].get(chapter)
    return None


def _catalog_signature(path):
    stat = path.stat()
    return [INDEX_VERSION, str(path.resolve()), stat.st_mtime_ns, stat.st_size]


def _catalog_version(path):
    with path.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        match = re.search(rb"assets/(\d+\.\d+\.\d+)", m)
        return match[1].decode() if match else ""


def _server_catalogs():
    user_cache = Path.home() / "AppData" / "LocalLow" / "wfs" / "HeavenBurnsRed" / "com.unity.addressables"
    game_cache = Path(_CFG.get("cache_dir") or user_cache)
    return [*game_cache.glob("catalog_*.bin"),
            *(REMOTE_DIR / "catalogs").glob("*/catalog_*.bin")]


def _catalog_candidates():
    for path in _server_catalogs():
        if not re.fullmatch(r"catalog_[a-zA-Z0-9_-]+\.bin", path.name):
            continue
        try:
            stat = path.stat()
            if stat.st_size <= 1_000_000:
                continue
            version = _catalog_version(path)
            if version:
                yield version, stat.st_mtime_ns, path
        except (OSError, ValueError):
            continue


def _version_key(version):
    return tuple(map(int, version.split(".")))


def find_server_catalog() -> Path | None:
    best = max(_catalog_candidates(), default=None, key=lambda x: (_version_key(x[0]), x[1]))
    return best[2] if best else None


def _catalog_endpoint(candidates):
    endpoints = {(version, path.stem) for version, _, path in candidates}
    try:
        settings = json.loads(CATALOG_FILE.with_name("settings.json").read_text(encoding="utf-8-sig"))
        for item in settings.get("m_CatalogLocations", []):
            if "AddressablesMainContentCatalogRemoteHash" not in item.get("m_Keys", []):
                continue
            match = re.fullmatch(r"https://assets/(\d+\.\d+\.\d+)/StandaloneWindows64/(catalog_[a-zA-Z0-9_-]+)\.hash",
                                 item.get("m_InternalId", ""))
            if match:
                endpoints.add(match.groups())
    except (OSError, ValueError):
        pass
    if not endpoints:
        raise ValueError("游戏没有提供可核对的服务器目录地址")
    return max(endpoints, key=lambda pair: (_version_key(pair[0]), pair[1]))


def _md5_file(path):
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def sync_server_catalog():
    """Check the game's known catalog endpoint and cache a verified copy."""
    candidates = list(_catalog_candidates())
    version, name = _catalog_endpoint(candidates)
    root = f"{CDN_ROOT}/{version}/StandaloneWindows64/{name}"
    with urlopen(root + ".hash", timeout=15) as response:
        checksum = response.read(65).decode("ascii").strip().lower()
    if not re.fullmatch(r"[a-f0-9]{32}", checksum):
        raise ValueError("服务器目录校验值无效")

    matches = [p for v, _, p in candidates if v == version and p.stem == name]
    if _catalog_version(CATALOG_FILE) == version:
        matches.append(CATALOG_FILE)
    for candidate in matches:
        if _md5_file(candidate) == checksum:
            return candidate, f"已核对服务器资源目录 {version} · 目录内容一致"

    dst = REMOTE_DIR / "catalogs" / version / f"{name}.bin"
    _cache_destination(dst.parent)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(f".{uuid4().hex}.part")
    try:
        with urlopen(root + ".bin", timeout=30) as response, tmp.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
        if _md5_file(tmp) != checksum:
            raise ValueError("服务器资源目录未通过完整性校验")
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)
    return dst, f"已更新服务器资源目录 {version}"
