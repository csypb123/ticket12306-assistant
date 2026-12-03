# -*- coding: utf-8 -*-
"""12306 余票/票价查询：走官网公开接口，先访问 init 页拿 cookie，带随机间隔控频与重试。"""
import datetime
import json
import logging
import random
import re
import time

import requests

from stations import get_code

log = logging.getLogger("ticket12306.query")

BASE = "https://kyfw.12306.cn/otn"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
    "X-Requested-With": "XMLHttpRequest",
}

# 席别字段 -> 在车次结果中的下标
SEAT_INDEX = {
    "商务座": 32, "特等座": 25, "一等座": 31, "二等座": 30,
    "高级软卧": 20, "软卧": 23, "动卧": 33, "硬卧": 28,
    "软座": 24, "硬座": 29, "无座": 26,
}


# 票价缓存：票价极少变动，10 分钟内同一车次直接复用
_PRICE_CACHE = {}
PRICE_CACHE_TTL = 600
PRESALE_DAYS = 15  # 12306 当前预售期，包含乘车当天与出发日当天


def validate_query_date(date):
    """提前拦截非日期、过去日期和预售期外日期，避免把官网错误页当 JSON。"""
    try:
        travel_date = datetime.date.fromisoformat(str(date))
    except (TypeError, ValueError):
        raise ValueError("日期格式不正确，请使用 YYYY-MM-DD") from None
    today = datetime.date.today()
    if travel_date < today:
        raise ValueError(f"乘车日期 {travel_date.isoformat()} 已过去，请选择今天或之后的日期")
    last_date = today + datetime.timedelta(days=PRESALE_DAYS - 1)
    if travel_date > last_date:
        raise ValueError(
            f"{travel_date.isoformat()} 超出 12306 当前 {PRESALE_DAYS} 天预售期，"
            f"目前可查询至 {last_date.isoformat()}。如用于春运，请开启预约并填写该车站的起售时间"
        )
    return travel_date


def _parse_seat_num(raw):
    """余票字段：'有'/'20'/'无'/'' -> (是否可买, 数量或None)"""
    if raw is None or raw == "" or raw == "无":
        return False, None
    if raw == "有":
        return True, None
    try:
        n = int(raw)
        return n > 0, n
    except ValueError:
        return False, None


def segment_key(train):
    """车次、发到站序号和日期共同确定一个区段，避免同车次不同区段混用票价。"""
    return (train.train_no, train.from_station_no, train.to_station_no, train.start_date)


class Train:
    """一个车次方案。"""

    def __init__(self, fields, station_map):
        f = fields
        self.secret_str = f[0]
        self.train_no = f[2]
        self.code = f[3]                       # 车次号，如 G1
        self.from_station_code = f[6]
        self.to_station_code = f[7]
        self.from_station = station_map.get(f[6], f[6])
        self.to_station = station_map.get(f[7], f[7])
        self.start_time = f[8]                 # HH:MM
        self.arrive_time = f[9]
        self.duration = f[10]                  # HH:MM
        self.can_web_buy = f[11] == "Y"
        self.start_date = f[13]
        self.from_station_no = f[16]
        self.to_station_no = f[17]
        self.seats = {}
        for seat, idx in SEAT_INDEX.items():
            if idx < len(f) and f[idx] != "":
                avail, num = _parse_seat_num(f[idx])
                self.seats[seat] = {"available": avail, "num": num}

    def duration_minutes(self):
        h, m = self.duration.split(":")
        return int(h) * 60 + int(m)

    def start_minutes(self):
        h, m = self.start_time.split(":")
        return int(h) * 60 + int(m)

    def has_seat(self, seat):
        return seat in self.seats and self.seats[seat]["available"]

    def summary(self):
        seat_str = " ".join(
            f"{s}:{'有' if v['num'] is None else v['num']}"
            for s, v in self.seats.items() if v["available"]
        ) or "无票"
        return (f"{self.code} {self.from_station}->{self.to_station} "
                f"{self.start_time}-{self.arrive_time} ({self.duration}) {seat_str}")


class QueryClient:
    def __init__(self, min_interval=3.0, max_interval=10.0, max_retry=3):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.min_interval = min_interval
        self.max_interval = max_interval
        self.max_retry = max_retry
        self._last_request = 0.0
        self._query_path = None
        self._warmup()

    def _warmup(self):
        """访问 init 页拿 cookie，并读取当前查询接口路径（queryG/query/queryA 等）。"""
        resp = self.session.get(BASE + "/leftTicket/init", timeout=15)
        resp.raise_for_status()
        m = re.search(r"CLeftTicketUrl\s*=\s*'([^']+)'", resp.text)
        self._query_path = m.group(1) if m else "leftTicket/queryG"
        log.info("查询接口: %s", self._query_path)

    def _throttle(self):
        interval = random.uniform(self.min_interval, self.max_interval)
        wait = self._last_request + interval - time.time()
        if wait > 0:
            time.sleep(wait)

    def _get(self, url, params):
        last_err = None
        for attempt in range(self.max_retry):
            self._throttle()
            try:
                resp = self.session.get(url, params=params, timeout=10)
                self._last_request = time.time()
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("status"):
                        return data
                    last_err = RuntimeError(f"接口返回异常: {str(data)[:200]}")
                elif 300 <= resp.status_code < 400:
                    last_err = RuntimeError("12306 返回错误页重定向，请检查乘车日期或稍后重试")
                else:
                    last_err = RuntimeError(f"HTTP {resp.status_code}")
            except (requests.RequestException, json.JSONDecodeError) as e:
                self._last_request = time.time()
                last_err = e
            log.warning("请求失败(第%d次): %s", attempt + 1, last_err)
            time.sleep(random.uniform(1, 3))
        # 连续失败可能是 cookie 失效，重建会话后仍失败则抛出
        self._warmup()
        raise RuntimeError(f"查询失败，已重试{self.max_retry}次: {last_err}")

    def query(self, date, from_station, to_station, purpose="ADULT"):
        """date: YYYY-MM-DD；from/to_station: 中文站名。返回 Train 列表。"""
        validate_query_date(date)
        from_code = get_code(from_station)
        to_code = get_code(to_station)
        params = {
            "leftTicketDTO.train_date": date,
            "leftTicketDTO.from_station": from_code,
            "leftTicketDTO.to_station": to_code,
            "purpose_codes": purpose,
        }
        data = self._get(BASE + "/" + self._query_path, params)
        result = data.get("data", {})
        station_map = result.get("map", {})
        trains = []
        for line in result.get("result", []):
            fields = line.split("|")
            if len(fields) > 30:
                trains.append(Train(fields, station_map))
        return trains

    def _clone_session(self):
        """克隆当前会话（cookie + 请求头），供并发线程独立使用。"""
        s = requests.Session()
        s.headers.update(self.session.headers)
        s.cookies.update(self.session.cookies)
        return s

    def query_price(self, train):
        """查询某区段各席别票价。带 10 分钟缓存。返回 {席别: 价格}"""
        key = segment_key(train)
        cached = _PRICE_CACHE.get(key)
        if cached and time.time() - cached[0] < PRICE_CACHE_TTL:
            return cached[1]
        prices = self._fetch_price(self.session, train)
        _PRICE_CACHE[key] = (time.time(), prices)
        return prices

    def _fetch_price(self, session, train):
        params = {
            "train_no": train.train_no,
            "from_station_no": train.from_station_no,
            "to_station_no": train.to_station_no,
            "seat_types": "OM9",
            "train_date": f"{train.start_date[:4]}-{train.start_date[4:6]}-{train.start_date[6:8]}",
        }
        data = session.get(BASE + "/leftTicket/queryTicketPrice", params=params, timeout=10).json()
        if not data.get("status"):
            raise RuntimeError(f"票价接口返回异常: {str(data)[:150]}")
        price_map = {"A9": "商务座", "P": "特等座", "M": "一等座", "O": "二等座",
                     "A6": "高级软卧", "A4": "软卧", "F": "动卧", "A3": "硬卧",
                     "A2": "软座", "A1": "硬座", "WZ": "无座"}
        prices = {}
        for k, v in data.get("data", {}).items():
            if k in price_map and isinstance(v, str) and v.startswith("¥"):
                try:
                    prices[price_map[k]] = float(v.lstrip("¥"))
                except ValueError:
                    pass
        return prices

    def query_prices(self, trains, max_workers=5, segmented=False):
        """并行查询票价；segmented=True 时用完整区段作键，供中转组合使用。"""
        from concurrent.futures import ThreadPoolExecutor

        def output_key(train):
            return segment_key(train) if segmented else train.code

        result, todo = {}, []
        for t in trains:
            key = segment_key(t)
            cached = _PRICE_CACHE.get(key)
            if cached and time.time() - cached[0] < PRICE_CACHE_TTL:
                result[output_key(t)] = cached[1]
            else:
                todo.append(t)

        def worker(t):
            try:
                time.sleep(random.uniform(0.1, 0.4))  # 轻微错开，避免同一毫秒并发
                prices = self._fetch_price(self._clone_session(), t)
                _PRICE_CACHE[segment_key(t)] = (time.time(), prices)
                return output_key(t), prices, None
            except Exception as e:
                return output_key(t), {}, e

        if todo:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                for key, prices, err in pool.map(worker, todo):
                    if err:
                        log.warning("%s 票价查询失败: %s", key, err)
                    result[key] = prices
        return result
