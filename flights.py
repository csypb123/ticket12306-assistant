# -*- coding: utf-8 -*-
"""纯机票查询：复用飞常准密钥，仅提供第三方航班与报价参考。

不提交机票订单；票面价、机建和燃油分开保留，未知价格不当成免费。
"""
import logging
import time

from air_rail import (DEFAULT_ENDPOINT, VariflightClient, _carrier_whitelist, _dt_text,
                      _extract_plan_list, _number, _parse_dt, _value, resolve_city_code)
from carriers import carrier_code, carrier_label, is_official_carrier
from planner import TIME_PRESETS, flight_option, rank_mixed_options

log = logging.getLogger("ticket12306.flights")


def _rows(payload):
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("data", "flights", "list", "items", "records"):
        value = _value(payload, key)
        if isinstance(value, list):
            return _rows(value)
        if isinstance(value, dict):
            rows = _rows(value)
            if rows:
                return rows
    return _extract_plan_list(payload)


def _flight_rows(payload):
    """航班与报价接口都是 data 列表；普通方案解析器只作结构兼容兜底。"""
    return _rows(payload)


def _seat_count(value):
    if value in (None, ""):
        return None
    number = _number(value)
    if number is not None:
        return int(number)
    text = str(value).strip()
    if text in ("有", "充足", "A"):
        return 9  # 第三方只表示“有票”，不伪造成准确库存；9 仅表示可售提示。
    return 0


def _normalize_flight(raw, date, index=0):
    code = _value(raw, "flightNo", "flightNumber", "fnum", "code")
    start = _parse_dt(
        _value(raw, "FlightDeptimePlanDate", "departureDateTime", "depTime", "deptime"),
        date, _value(raw, "depDate", "departureDate"))
    arrive = _parse_dt(
        _value(raw, "FlightArrtimePlanDate", "arrivalDateTime", "arrTime", "arrtime"),
        date, _value(raw, "arrDate", "arrivalDate"))
    if not code or not start or not arrive:
        return None
    while arrive < start:
        from datetime import timedelta
        arrive += timedelta(days=1)
    total = int((arrive - start).total_seconds() // 60)
    if total <= 0:
        return None
    stop_flag = str(_value(raw, "StopFlag", "stopflag") or "0")
    return {
        "kind": "flight", "id": f"flight-{date}-{code}-{index}",
        "flight_no": str(code).upper(),
        "airline": str(_value(raw, "FlightCompany", "airline", "airlineName") or ""),
        "from": str(_value(raw, "FlightDepAirport", "depaptcname", "depAirportName",
                           "FlightDep", "depCityName") or ""),
        "to": str(_value(raw, "FlightArrAirport", "arraptcname", "arrAirportName",
                         "FlightArr", "arrCityName") or ""),
        "from_code": str(_value(raw, "FlightDepcode", "flightdepcode", "depcitycode") or "").upper(),
        "to_code": str(_value(raw, "FlightArrcode", "flightarrcode", "arrcitycode") or "").upper(),
        "start": _dt_text(start), "arrive": _dt_text(arrive), "total": total,
        "stop": stop_flag not in ("0", "None", "none", ""),
        "stop_city": str(_value(raw, "StopCity", "stopcityname", "stopcity") or ""),
        "base_price": None, "oil_fee": None, "tax": None, "total_price": None,
        "cabin": "", "cabin_code": "", "seat_num": None, "reference_available": False,
        "carrier": carrier_code(
            code, _value(raw, "FlightCompany", "airline", "airlineName") or ""),
    }


def _merge_lowest_cabin(plan, price_row):
    cabins = _value(price_row, "cabins", "cabinList") or []
    if not isinstance(cabins, list):
        return
    parsed = []
    for cabin in cabins:
        if not isinstance(cabin, dict):
            continue
        price = _number(_value(cabin, "price", "salePrice", "adultPrice"))
        if price is None:
            continue
        parsed.append((
            price, _seat_count(_value(cabin, "seatnum", "seatNum", "remain")),
            str(_value(cabin, "classname", "cabinName") or ""),
            str(_value(cabin, "cabincode", "cabinCode") or ""),
        ))
    if not parsed:
        return
    available = [cabin for cabin in parsed if cabin[1] is None or cabin[1] > 0]
    # 座位数缺失时只能标为待复核；仍展示报价，但不作为可售通知依据。
    selected = min(available or parsed, key=lambda cabin: cabin[0])
    price, seats, name, code = selected
    plan.update(base_price=price, cabin=name, cabin_code=code, seat_num=seats,
                reference_available=bool(seats is not None and seats > 0))
    oil = _number(_value(price_row, "oilfee", "fuelFee", "fuelTax"))
    tax = _number(_value(price_row, "tax", "airportTax", "constructionFee"))
    plan["oil_fee"], plan["tax"] = oil, tax
    if oil is not None and tax is not None:
        plan["total_price"] = round(price + oil + tax, 2)


def _start_minutes(plan):
    return int(plan["start"][11:13]) * 60 + int(plan["start"][14:16])


_FLIGHT_CACHE = {}
_FLIGHT_CACHE_TTL = 900


def _flight_cache_clear():
    _FLIGHT_CACHE.clear()


def _query_city_flights(cfg, date, from_code, to_code, want_price=True):
    """用城市码对实际查询航班与报价，返回归一化航班与报价条数。

    不缓存，不做时间窗/预算/承运人过滤，只丢弃非目标日期的航班。
    """
    air_cfg = cfg.get("air_rail", {})
    client = VariflightClient(air_cfg.get("api_key", ""), air_cfg.get("endpoint") or DEFAULT_ENDPOINT)
    limit = int(air_cfg.get("flight_limit") or 100)
    schedule_payload = client.call_tool("searchFlightsByDepArr", {
        "date": date, "depcity": from_code, "arrcity": to_code,
        "limit": limit, "offset": 0, "detail": "full",
    })
    raw_flights = _flight_rows(schedule_payload)
    if not raw_flights:
        if isinstance(schedule_payload, dict) and schedule_payload.get("text"):
            raise RuntimeError("机票接口未返回航班: " + str(schedule_payload["text"])[:200])
        return [], 0
    prices = {}
    if want_price:
        for row in _flight_rows(client.call_tool("getFlightPriceByCities", {
                "dep_city": from_code, "arr_city": to_code, "dep_date": date})):
            price_code = _value(row, "flightno", "flightNo", "fnum")
            if price_code:
                prices[str(price_code).upper()] = row
    flights = []
    for index, raw in enumerate(raw_flights):
        try:
            plan = _normalize_flight(raw, date, index)
        except Exception as exc:
            log.warning("忽略无法解析的航班: %s", exc)
            continue
        if not plan or plan["start"][:10] != date:
            continue
        _merge_lowest_cabin(plan, prices.get(plan["flight_no"], {}))
        flights.append(plan)
    return flights, len(prices)


def fetch_city_flights(cfg, date, from_city, to_city, want_price=True):
    """按城市对取航班（可选报价）。命中 900 秒缓存，避免同轮重复计费。"""
    air_cfg = cfg.get("air_rail", {})
    from_code = resolve_city_code(from_city, air_cfg.get("from_code", ""))
    to_code = resolve_city_code(to_city, air_cfg.get("to_code", ""))
    key = (from_code, to_code, date, bool(want_price))
    cached = _FLIGHT_CACHE.get(key)
    if cached and time.time() - cached[0] < _FLIGHT_CACHE_TTL:
        return cached[1]
    flights = _query_city_flights(cfg, date, from_code, to_code, want_price)[0]
    _FLIGHT_CACHE[key] = (time.time(), flights)
    return flights


def find_flight_plans(cfg, req, date):
    """查询指定城市对的直飞航班及舱位报价；每次共调用两个计费工具。"""
    air_cfg = cfg.get("air_rail", {})
    from_code = resolve_city_code(req.from_station, air_cfg.get("from_code", ""))
    to_code = resolve_city_code(req.to_station, air_cfg.get("to_code", ""))
    # 走不带缓存的取数：本函数口径（含机场代码校验与日志条数）保持不变。
    flights, price_count = _query_city_flights(cfg, date, from_code, to_code)

    plans = []
    whitelist = _carrier_whitelist(air_cfg)
    hide_non_official = air_cfg.get("hide_non_official_carrier", True)
    carrier_filtered = 0
    for plan in flights:
        if plan["from_code"] and plan["from_code"] != from_code:
            continue
        if plan["to_code"] and plan["to_code"] != to_code:
            continue
        start = _start_minutes(plan)
        if req.depart_after and start < int(req.depart_after[:2]) * 60 + int(req.depart_after[3:5]):
            continue
        if req.depart_before and start > int(req.depart_before[:2]) * 60 + int(req.depart_before[3:5]):
            continue
        if req.max_duration and plan["total"] > req.max_duration:
            continue
        if req.budget and plan["total_price"] is not None and plan["total_price"] > req.budget:
            continue
        plan["carrier_label"] = carrier_label(plan.get("carrier", ""))
        plan["official_carrier"] = is_official_carrier(plan.get("carrier", ""), whitelist)
        if not plan["official_carrier"]:
            if hide_non_official:
                carrier_filtered += 1
                continue
            plan["hidden_by_carrier"] = True
        plans.append(plan)

    options = [flight_option(plan) for plan in plans]
    rank_mixed_options(options, req)
    ranked_plans = []
    for option in options:
        plan = option["plan"]
        plan["score"] = option["score"]
        reasons = [f"直飞总耗时 {plan['total'] // 60}小时{plan['total'] % 60}分"]
        if plan["airline"]:
            reasons.append(plan["airline"])
        if req.prefer_time in TIME_PRESETS:
            lo, hi = TIME_PRESETS[req.prefer_time]
            if lo <= option["start_minutes"] <= hi:
                reasons.append(f"符合{req.prefer_time}出发")
        if plan["total_price"] is not None:
            reasons.append(f"含机建燃油参考合计 ¥{plan['total_price']:g}")
        elif plan["base_price"] is not None:
            reasons.append("仅有票面报价，机建燃油或合计需复核")
        else:
            reasons.append("价格待复核，不视为免费")
        if plan["stop"]:
            reasons.append("航班含经停，需人工核对")
        plan["reasons"] = reasons
        ranked_plans.append(plan)
    log.info("机票方案：航班 %d 个，报价 %d 个，承运人过滤丢弃 %d 个，符合当前条件 %d 个",
             len(flights), price_count, carrier_filtered, len(ranked_plans))
    return ranked_plans
