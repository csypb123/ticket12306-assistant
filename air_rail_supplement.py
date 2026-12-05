# -*- coding: utf-8 -*-
"""枢纽机场补齐：用新查的航班与上游已有车次段自建空铁组合。

不查询 12306，不冒充官方联程产品，只作为「自建组合」参考。
"""
import datetime
import logging
import time

from air_rail import CITY_CODES, _carrier_whitelist, _parse_dt
from carriers import carrier_label, is_official_carrier
from flights import fetch_city_flights
from query import QueryClient

log = logging.getLogger("ticket12306.air_rail_supplement")

DEFAULT_SAME_HUB_BUFFER = 45
DEFAULT_CROSS_CITY_BUFFER = 90
DEFAULT_MAX_FLIGHTS = 10
DEFAULT_TRAINS_PER_FLIGHT = 3
DEFAULT_MAX_PLANS = 60
DEFAULT_TRAIN_CACHE_SECONDS = 600

_TRAIN_CACHE = {}


def _train_cache_clear():
    _TRAIN_CACHE.clear()


def _city_name(code):
    """把 IATA 城市码换回中文城市名（12306 直达查询要中文）。"""
    for name, value in CITY_CODES.items():
        if value == str(code).upper():
            return name
    return str(code)


def _train_leg(train, date):
    """把 12306 的 Train 转成与上游一致的车次段结构。"""
    start = f"{date} {train.start_time}"
    day = datetime.date.fromisoformat(date)
    if train.arrive_time < train.start_time:
        day += datetime.timedelta(days=1)
    return {"kind": "train", "code": train.code,
            "from": train.from_station, "to": train.to_station,
            "start_text": start, "arrive_text": f"{day.isoformat()} {train.arrive_time}",
            "price": None, "seat": "", "from_city": "", "to_city": "", "airline": ""}


def fetch_city_trains(cfg, date, city_code, to_city):
    """用 12306 直达余票接口取该枢纽城去目的城的全部车次（带缓存，不查空铁接口）。"""
    air_cfg = cfg.get("air_rail", {})
    ttl = _minutes(air_cfg.get("supplement_train_cache_seconds"), DEFAULT_TRAIN_CACHE_SECONDS)
    key = (str(city_code).upper(), str(to_city), str(date))
    cached = _TRAIN_CACHE.get(key)
    if cached and time.time() - cached[0] < ttl:
        return cached[1]
    client = QueryClient(min_interval=_minutes(air_cfg.get("train_min_interval"), 3),
                         max_interval=_minutes(air_cfg.get("train_max_interval"), 6))
    trains = client.query(date, _city_name(city_code), to_city)
    legs = [_train_leg(train, date) for train in trains]
    legs.sort(key=lambda leg: leg["start_text"])
    _TRAIN_CACHE[key] = (time.time(), legs)
    return legs


def _minutes(value, default):
    """控制台可能把分钟数写成字符串，转换失败回退默认值。"""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _flag(value, default=True):
    """控制台或配置文件可能把布尔值写成字符串，'false' 不能被当成真。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("false", "0", "no", "off", ""):
        return False
    if text in ("true", "1", "yes", "on"):
        return True
    return default


def _best_pairs(flight, train_legs, air_cfg, max_wait, per_flight):
    """同一航班能接多个车次，按等待时长从近到远取前 per_flight 个。"""
    pairs = []
    for train_leg in train_legs:
        wait = _wait_minutes(flight, train_leg)
        buffer = buffer_minutes_for(flight, train_leg, air_cfg)
        if wait is None or wait < buffer or wait > max_wait:
            continue
        pairs.append((wait, buffer, train_leg))
    pairs.sort(key=lambda item: item[0])
    return pairs[:max(1, per_flight)]


def _airport_key(flight):
    return str(flight.get("to_code") or "").upper()


def buffer_minutes_for(flight, train_leg, air_cfg):
    """机场到车站的接驳缓冲：机场与车站同名更宽松，其余走统一的通用缓冲。"""
    airport = str(flight.get("to") or "").replace("国际机场", "").replace("机场", "")
    station = str(train_leg.get("from") or "").replace("站", "")
    if airport and station and (airport == station or station.startswith(airport)):
        return _minutes(air_cfg.get("supplement_same_hub_buffer"), DEFAULT_SAME_HUB_BUFFER)
    return _minutes(air_cfg.get("supplement_cross_city_buffer"), DEFAULT_CROSS_CITY_BUFFER)


def _wait_minutes(flight, train_leg):
    """航班落地到火车发车的分钟数；跨过午夜按次日发车算，不出现负等待。"""
    arrive = _parse_dt(flight["arrive"], flight["arrive"][:10])
    depart = _parse_dt(train_leg["start_text"], train_leg["start_text"][:10])
    if not arrive or not depart:
        return None
    while depart < arrive:
        depart += datetime.timedelta(days=1)
    return int((depart - arrive).total_seconds() // 60)


def find_supplement_plans(cfg, req, date, bundle):
    """按枢纽城市把上游没用到的机场补出来，返回独立的自建组合列表。

    火车段全部沿用上游返回的车次段，不产生任何 12306 请求；某个城市航班查询
    失败只跳过该城市，不影响其它城市与上游结果。
    """
    air_cfg = cfg.get("air_rail", {})
    max_wait = _minutes(air_cfg.get("max_wait"), 720)
    limit = _minutes(air_cfg.get("supplement_max_flights_per_hub"), DEFAULT_MAX_FLIGHTS)
    per_flight = _minutes(air_cfg.get("supplement_trains_per_flight"), DEFAULT_TRAINS_PER_FLIGHT)
    max_plans = _minutes(air_cfg.get("supplement_max_plans_per_hub"), DEFAULT_MAX_PLANS)
    whitelist = _carrier_whitelist(air_cfg)
    hide_non_official = air_cfg.get("hide_non_official_carrier", True)
    want_price = _flag(air_cfg.get("supplement_flight_price"), True)
    query_trains = _flag(air_cfg.get("supplement_query_trains"), True)
    train_pool = bundle.get("train_pool") or {}
    used_airports = {city: {str(code).upper() for code in codes}
                     for city, codes in (bundle.get("hub_airports") or {}).items()}
    plans = []
    for city in sorted(set(train_pool) | set(used_airports)):
        train_source = "upstream"
        train_legs = train_pool.get(city) or []
        if query_trains:
            try:
                live = fetch_city_trains(cfg, date, city, req.to_station)
            except Exception as exc:
                log.warning("枢纽 %s 12306 车次查询失败，回退上游车次: %s", city, exc)
                live = []
            if live:
                train_legs, train_source = live, "12306"
        if not train_legs:
            log.info("枢纽 %s 没有可用车次段，跳过补齐", city)
            continue
        try:
            flights = fetch_city_flights(cfg, date, req.from_station, city, want_price=want_price)
        except Exception as exc:
            log.warning("枢纽 %s 航班查询失败，跳过补齐: %s", city, exc)
            continue
        candidates = [f for f in flights
                      if _airport_key(f) and _airport_key(f) not in used_airports.get(city, set())]
        pairs = []
        flight_best = []
        for flight in candidates:
            carrier = str(flight.get("carrier") or "")
            official = is_official_carrier(carrier, whitelist)
            if not official and hide_non_official:
                continue
            best = _best_pairs(flight, train_legs, air_cfg, max_wait, per_flight)
            if best:
                flight_best.append((best[0][0], flight, best, official))
        flight_best.sort(key=lambda item: item[0])
        for _, flight, best, official in flight_best[:limit]:
            for wait, buffer, train_leg in best:
                pairs.append((wait, flight, buffer, train_leg, official))
        pairs.sort(key=lambda item: item[0])
        for wait, flight, buffer, train_leg, official in pairs[:max_plans]:
            plans.append(_build_plan(flight, train_leg, wait, buffer, city, official, date,
                                     train_source))
    log.info("枢纽补齐：城市 %d 个，产出 %d 个自建组合", len(train_pool), len(plans))
    return plans


def _build_plan(flight, train_leg, wait, buffer, city, official, date, train_source="upstream"):
    start = flight["start"]
    arrive = train_leg["arrive_text"]
    flight_leg = {
        "kind": "flight", "code": flight["flight_no"], "from": flight["from"],
        "to": flight["to"], "start_text": start, "arrive_text": flight["arrive"],
        "price": flight.get("total_price"), "seat": flight.get("cabin") or "",
        "from_city": "", "to_city": "", "airline": flight.get("airline") or "",
        "to_code": _airport_key(flight),
    }
    train_out = dict(train_leg)
    plan = {
        "kind": "air_rail_supplement", "id": f"supp-{flight['flight_no']}-{train_leg['code']}-{date}",
        "synthetic": True, "reused_train_leg": train_source == "upstream",
        "train_source": train_source,
        "from": flight_leg["from"], "to": train_out["to"],
        "start": start, "arrive": arrive,
        "total": int((_parse_dt(arrive, date) - _parse_dt(start, date)).total_seconds() // 60),
        "waits": [wait], "total_price": flight.get("total_price"), "legs": [flight_leg, train_out],
        "hub_city": city, "hub_airport": flight.get("to") or "", "board_station": train_out["from"],
        "buffer_minutes": buffer,
        "carriers": [flight.get("carrier")] if flight.get("carrier") else [],
        "carrier_labels": [carrier_label(flight.get("carrier") or "")
                           if flight.get("carrier") else ""],
        "official_carrier": official, "score": None,
    }
    if not official:
        plan["hidden_by_carrier"] = True
    return plan
