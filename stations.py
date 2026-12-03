# -*- coding: utf-8 -*-
"""12306 车站字典：下载并缓存 station_name.js，提供站名 <-> 电报码 转换。"""
import json
import os
import re
import time

import requests

STATION_URL = "https://kyfw.12306.cn/otn/resources/js/framework/station_name.js"
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stations_cache.json")
CACHE_TTL = 7 * 24 * 3600  # 车站字典 7 天刷新一次

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
}


def _download_stations():
    resp = requests.get(STATION_URL, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    text = resp.text
    # 形如: @bjb|北京北|VAP|beijingbei|bjb|0@bji|北京|BJP|beijing|bj|1@...
    stations = {}
    for item in text.split("@"):
        parts = item.split("|")
        if len(parts) >= 3:
            name, code = parts[1], parts[2]
            stations[name] = {
                "code": code,
                "pinyin": parts[3] if len(parts) > 3 else "",
                "abbr": parts[4] if len(parts) > 4 else "",
            }
    if not stations:
        raise RuntimeError("车站字典解析失败，12306 页面结构可能已变更")
    return stations


def load_stations(force=False):
    """加载车站字典，优先读本地缓存。"""
    if not force and os.path.exists(CACHE_FILE):
        if time.time() - os.path.getmtime(CACHE_FILE) < CACHE_TTL:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    stations = _download_stations()
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(stations, f, ensure_ascii=False)
    return stations


_STATIONS = None


def get_code(name):
    """站名 -> 电报码。支持不带'站'字的常见写法，如'北京'、'上海虹桥'。"""
    global _STATIONS
    if _STATIONS is None:
        _STATIONS = load_stations()
    name = name.strip().replace("站", "")
    if name in _STATIONS:
        return _STATIONS[name]["code"]
    # 模糊匹配：唯一前缀匹配
    candidates = [n for n in _STATIONS if n.startswith(name)]
    if len(candidates) == 1:
        return _STATIONS[candidates[0]]["code"]
    if not candidates:
        raise ValueError(f"找不到车站：{name}")
    raise ValueError(f"车站名有歧义：{name}，可能指 {candidates[:5]}，请写全称")


def get_name(code):
    global _STATIONS
    if _STATIONS is None:
        _STATIONS = load_stations()
    for n, info in _STATIONS.items():
        if info["code"] == code:
            return n
    return code
