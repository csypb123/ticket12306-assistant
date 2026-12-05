# -*- coding: utf-8 -*-
"""空铁联运查询：接入飞常准 Tripmatch MCP，并转换为控制台统一方案结构。

只查询与推荐，不通过第三方接口提交订单。API Key 仅保存在本地 config.yaml。
"""
import ast
import datetime
import json
import logging
import re

import requests

from carriers import carrier_code, carrier_label, is_official_carrier
from planner import TIME_PRESETS

log = logging.getLogger("ticket12306.air_rail")

DEFAULT_ENDPOINT = "https://ai.variflight.com/servers/tripmatch/mcp"
DEFAULT_MIN_TRANSFER = 150  # 默认 2.5 小时；过短衔接仍过滤，风险需下单前复核
# 接口一次只返回 100 条，且覆盖 出发日~出发日+2 三天，目标日期常被截断。
# 用更早的 depdate 再查一次，能绕开截断多拿回一些目标日方案；每多查一次计费一次。
DEFAULT_LOOKBACK_DAYS = 1

# 常用城市的 IATA 城市码。未覆盖的城市可在界面手动填写三字码。
CITY_CODES = {
    "北京": "BJS", "上海": "SHA", "广州": "CAN", "深圳": "SZX",
    "成都": "CTU", "重庆": "CKG", "杭州": "HGH", "南京": "NKG",
    "武汉": "WUH", "西安": "SIA", "天津": "TSN", "青岛": "TAO",
    "济南": "TNA", "郑州": "CGO", "长沙": "CSX", "合肥": "HFE",
    "福州": "FOC", "厦门": "XMN", "昆明": "KMG", "贵阳": "KWE",
    "兰州": "LHW", "乌鲁木齐": "URC", "拉萨": "LXA", "西宁": "XNN",
    "银川": "INC", "呼和浩特": "HET", "太原": "TYN", "石家庄": "SJW",
    "沈阳": "SHE", "大连": "DLC", "长春": "CGQ", "哈尔滨": "HRB",
    "海口": "HAK", "三亚": "SYX", "南宁": "NNG", "桂林": "KWL",
    "南昌": "KHN", "温州": "WNZ", "宁波": "NGB", "无锡": "WUX",
    "泉州": "JJN", "汕头": "SWA", "揭阳": "SWA", "珠海": "ZUH",
    "佛山": "FUO", "洛阳": "LYA", "南阳": "NNY", "烟台": "YNT",
    "潍坊": "WEF", "临沂": "LYI", "徐州": "XUZ", "连云港": "LYG",
    "南通": "NTG", "常州": "CZX", "扬州": "YTY", "包头": "BAV",
    "鄂尔多斯": "DSN", "运城": "YCU", "大同": "DAT", "敦煌": "DNH",
    "嘉峪关": "JGN", "张家界": "DYG", "宜昌": "YIH", "襄阳": "XFN",
    "恩施": "ENH", "绵阳": "MIG", "宜宾": "YBP", "泸州": "LZO",
    "南充": "NAO", "大理": "DLU", "丽江": "LJG", "西双版纳": "JHG",
    "湛江": "ZHA", "北海": "BHY", "柳州": "LZH", "赣州": "KOW",
    "宜春": "YIC", "井冈山": "JGS", "黄山": "TXN", "池州": "JUH",
    "安庆": "AQG", "阜阳": "FUG", "台州": "HYN",
}


def _norm_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _value(data, *names):
    """按字段名别名取值，兼容 camelCase / snake_case。"""
    if not isinstance(data, dict):
        return None
    values = {_norm_key(k): v for k, v in data.items()}
    for name in names:
        value = values.get(_norm_key(name))
        if value not in (None, "", [], {}):
            return value
    return None


def _number(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"-?\d+(?:\.\d+)?", str(value).replace(",", ""))
    return float(match.group()) if match else None


def _dt_text(value):
    return value.strftime("%Y-%m-%d %H:%M") if value else ""


def _parse_dt(value, default_date, date_value=None):
    """解析 ISO、常见中文日期或 HH:MM；返回 naive datetime。"""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or re.fullmatch(r"\d{10}(?:\d{3})?", str(value).strip()):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        china_tz = datetime.timezone(datetime.timedelta(hours=8))
        return datetime.datetime.fromtimestamp(timestamp, tz=china_tz).replace(tzinfo=None)
    text = str(value).strip().replace("T", " ").replace("/", "-")
    if date_value and re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", text):
        text = str(date_value).strip() + " " + text
    if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", text):
        text = default_date + " " + text
    match = re.fullmatch(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}:\d{2})(?::\d{2})?", text)
    if match:
        year = int(default_date[:4])
        text = f"{year}-{int(match.group(1)):02d}-{int(match.group(2)):02d} {match.group(3)}"
    text = re.sub(r"\s+", " ", text)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y%m%d %H:%M:%S", "%Y%m%d %H:%M"):
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            pass
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


def _decode_http_json(response):
    """MCP 服务可能返回普通 JSON 或 text/event-stream。"""
    content_type = response.headers.get("Content-Type", "")
    text = response.text if isinstance(response.text, str) else ""
    if "text/event-stream" not in content_type and not text.lstrip().startswith("event:"):
        return response.json()
    messages = []
    for block in re.split(r"\r?\n\r?\n", response.text):
        data = "\n".join(line[5:].lstrip() for line in block.splitlines()
                         if line.startswith("data:"))
        if data and data != "[DONE]":
            messages.append(json.loads(data))
    if not messages:
        raise RuntimeError("空铁接口返回了空的事件流")
    return messages[-1]


def _tool_payload(result):
    if not isinstance(result, dict):
        return result
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    texts = [item.get("text", "") for item in result.get("content", [])
             if isinstance(item, dict) and item.get("type") == "text"]
    if result.get("isError"):
        raise RuntimeError("空铁查询失败: " + ("；".join(texts) or "未知错误"))
    parsed = []
    for text in texts:
        if text.startswith("Error executing tool"):
            raise RuntimeError(text)
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I)
        try:
            parsed.append(json.loads(clean))
        except (json.JSONDecodeError, TypeError):
            # Tripmatch 实际会返回带工具名前缀的 Python 字面量。
            if clean.startswith(("Flight and train transfer info:", "Flight search results:", "Flight prices:")):
                try:
                    parsed.append(ast.literal_eval(clean.split(":", 1)[1].strip()))
                    continue
                except (SyntaxError, ValueError):
                    pass
            if clean:
                parsed.append({"text": clean})
    if len(parsed) == 1:
        return parsed[0]
    return {"items": parsed}


class VariflightClient:
    """无本地 MCP 进程的 streamable HTTP 客户端。"""

    def __init__(self, api_key, endpoint=DEFAULT_ENDPOINT, timeout=40):
        if not api_key:
            raise ValueError("未配置飞常准 API Key")
        self.endpoint = endpoint
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "X-API-Key": api_key,
        })

    def call_tool(self, name, arguments):
        try:
            response = self.session.post(self.endpoint, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }, timeout=self.timeout)
        except requests.RequestException as exc:
            raise RuntimeError(f"空铁接口网络请求失败: {exc}") from exc
        if response.status_code == 401:
            raise RuntimeError("飞常准 API Key 无效，请检查后重试")
        if response.status_code == 403:
            raise RuntimeError("飞常准账户余额不足或密钥已停用，请到控制台检查")
        try:
            response.raise_for_status()
            message = _decode_http_json(response)
        except (requests.RequestException, json.JSONDecodeError) as exc:
            raise RuntimeError(f"空铁接口响应无法解析（HTTP {response.status_code}）") from exc
        if message.get("error"):
            error = message["error"]
            raise RuntimeError("空铁接口错误: " + str(error.get("message", error)))
        return _tool_payload(message.get("result", {}))

    def query(self, from_code, to_code, date, limit=100):
        return self.call_tool("getFlightAndTrainTransferInfo", {
            "depcity": from_code.upper(), "arrcity": to_code.upper(),
            "depdate": date, "limit": int(limit), "detail": "full",
        })


def resolve_city_code(name, explicit=""):
    if explicit and re.fullmatch(r"[A-Za-z]{3}", explicit.strip()):
        return explicit.strip().upper()
    clean = str(name or "").strip().replace("站", "")
    if re.fullmatch(r"[A-Za-z]{3}", clean):
        return clean.upper()
    if clean in CITY_CODES:
        return CITY_CODES[clean]
    # 北京南、上海虹桥等站名先尝试匹配所属城市。
    for city in sorted(CITY_CODES, key=len, reverse=True):
        if clean.startswith(city):
            return CITY_CODES[city]
    raise ValueError(f"无法识别“{name}”的 IATA 城市码，请在空铁设置中手动填写三字码")


def _city_code_of(text):
    """识别城市码，识别失败返回空串（补齐时静默跳过，不抛异常）。"""
    try:
        return resolve_city_code(text)
    except ValueError:
        return ""


def _extract_plan_list(payload):
    if isinstance(payload, list):
        plans = []
        for item in payload:
            if isinstance(item, dict):
                plans.append(item)
            elif isinstance(item, list):
                segments = [segment for segment in item if isinstance(segment, dict)]
                if segments:
                    plans.append({"segments": segments})
        return plans
    if not isinstance(payload, dict):
        return []
    for key in ("plans", "transferPlans", "transferList", "routes", "list", "items", "records"):
        value = _value(payload, key)
        if isinstance(value, list):
            return _extract_plan_list(value)
    for key in ("data", "result", "payload"):
        value = _value(payload, key)
        if isinstance(value, (dict, list)):
            found = _extract_plan_list(value)
            if found:
                return found
    return []


def _segment_kind(segment, hint=""):
    if hint:
        return hint
    kind = str(_value(segment, "type", "mode", "transportType", "vehicleType") or "").lower()
    if "flight" in kind or "air" in kind or "飞机" in kind or "航班" in kind:
        return "flight"
    if "train" in kind or "rail" in kind or "火车" in kind:
        return "train"
    if _value(segment, "fnum", "flightNo", "flightNumber", "airlineFlightNo"):
        return "flight"
    if _value(segment, "trainNo", "trainCode", "stationTrainCode", "trainNumber"):
        return "train"
    return ""


def _collect_segments(raw):
    """兼容 flightInfo/trainInfo、segments/legs 两类常见返回结构。"""
    segments = []
    seen = set()

    def add(item, hint=""):
        if isinstance(item, dict) and id(item) not in seen:
            seen.add(id(item))
            segments.append((item, _segment_kind(item, hint)))

    for key, value in raw.items():
        nk = _norm_key(key)
        if isinstance(value, list) and nk in ("legs", "segments", "sectionlist", "tripsegments"):
            for item in value:
                add(item)
        elif isinstance(value, dict):
            if "flight" in nk or nk in ("air", "airinfo", "airsegment"):
                add(value, "flight")
            elif "train" in nk or nk in ("rail", "railinfo", "railsegment"):
                add(value, "train")
    if segments:
        return segments

    # 兼容把 flightNo/trainNo 及各自时间平铺在同一个方案对象中的结构。
    for kind in ("flight", "train"):
        code = _value(raw, kind + "No", kind + "Code", kind + "Number",
                      "fnum" if kind == "flight" else "stationTrainCode")
        if code:
            prefix = kind
            flat = {
                "kind": kind, "code": code,
                "from": _value(raw, prefix + "From", prefix + "DepCityName",
                               prefix + "DepAirportName", prefix + "DepStationName"),
                "to": _value(raw, prefix + "To", prefix + "ArrCityName",
                             prefix + "ArrAirportName", prefix + "ArrStationName"),
                "start": _value(raw, prefix + "StartTime", prefix + "DepTime", prefix + "DepartureTime"),
                "arrive": _value(raw, prefix + "ArriveTime", prefix + "ArrTime", prefix + "ArrivalTime"),
                "startDate": _value(raw, prefix + "DepDate", prefix + "DepartureDate"),
                "arriveDate": _value(raw, prefix + "ArrDate", prefix + "ArrivalDate"),
                "price": _value(raw, prefix + "Price", prefix + "SalePrice"),
                "seat": _value(raw, prefix + "CabinName", prefix + "SeatName", prefix + "SeatType"),
            }
            add(flat, kind)
    return segments


def _normalize_leg(segment, kind, date):
    if not kind:
        return None
    code = _value(segment, "fnum", "flightNo", "flightNumber", "trainNo", "trainCode",
                  "stationTrainCode", "trainNumber", "code", "number", "num")
    start_raw = _value(segment, "departureDateTime", "depDateTime", "departureTime",
                       "depTime", "startTime", "departTime", "start")
    arrive_raw = _value(segment, "arrivalDateTime", "arrDateTime", "arrivalTime",
                        "arrTime", "arriveTime", "endTime", "arrive")
    start = _parse_dt(start_raw, date, _value(segment, "depDate", "departureDate", "startDate"))
    arrive = _parse_dt(arrive_raw, date, _value(segment, "arrDate", "arrivalDate", "arriveDate"))
    if not code or not start or not arrive:
        return None
    return {
        "kind": kind, "code": str(code),
        "from": str(_value(segment, "from", "fromCity", "fromStation", "depCityName",
                           "depAirportName", "depStationName", "origin", "departureCity",
                           "departureAirport", "departureStation", "depCity", "dep", "src") or ""),
        "to": str(_value(segment, "to", "toCity", "toStation", "arrCityName",
                         "arrAirportName", "arrStationName", "destination", "arrivalCity",
                         "arrivalAirport", "arrivalStation", "arrCity", "arr", "dst") or ""),
        "start": start, "arrive": arrive,
        "price": _number(_value(segment, "price", "salePrice", "adultPrice", "minPrice", "amount")),
        "seat": str(_value(segment, "seat", "seatName", "seatType", "cabin", "cabinName") or ""),
        "from_city": str(_value(segment, "fromNameCh", "fromCityName") or ""),
        "to_city": str(_value(segment, "toNameCh", "toCityName") or ""),
        "to_code": str(_value(segment, "dstCode", "arrCode", "toCode") or "").upper(),
        "airline": str(_value(segment, "FlightCompany", "airline", "airlineName") or ""),
    }


def _plan_carriers(legs):
    """返回（航班段承运人码列表, 是否存在无法识别的航班段）。"""
    carriers, unknown = [], False
    for leg in legs:
        if leg.get("kind") != "flight":
            continue
        code = carrier_code(leg.get("code", ""), leg.get("airline", ""))
        if not code:
            unknown = True
            continue
        if code not in carriers:
            carriers.append(code)
    return carriers, unknown


def _carrier_whitelist(air_cfg):
    """配置为合法非空列表时覆盖默认白名单，否则回退默认并记 warning。"""
    raw = air_cfg.get("official_carriers")
    if raw in (None, "", []):
        return None
    if not isinstance(raw, (list, tuple, set)):
        log.warning("air_rail.official_carriers 配置不是列表，改用内置白名单")
        return None
    codes = [str(item).strip().upper() for item in raw if str(item).strip()]
    if not codes:
        log.warning("air_rail.official_carriers 为空，改用内置白名单")
        return None
    return codes


def _connection_city_matches(previous, current):
    """有城市元数据时，排除宁波到达却从奉化上车等额外跨站组合。"""
    city = previous.get("to_city", "").strip().removesuffix("市")
    next_point = current.get("from", "").strip()
    if not city or not next_point:
        return True
    return next_point.startswith(city)


def _normalize_plan(raw, date, index=0):
    legs = []
    for segment, kind in _collect_segments(raw):
        leg = _normalize_leg(segment, kind, date)
        if leg:
            if legs:
                previous = legs[-1]["arrive"]
                while leg["start"] < previous:
                    leg["start"] += datetime.timedelta(days=1)
                    leg["arrive"] += datetime.timedelta(days=1)
            while leg["arrive"] < leg["start"]:
                leg["arrive"] += datetime.timedelta(days=1)
            legs.append(leg)
    kinds = {leg["kind"] for leg in legs}
    if len(legs) < 2 or not {"flight", "train"}.issubset(kinds):
        return None
    waits = [int((legs[i]["start"] - legs[i - 1]["arrive"]).total_seconds() // 60)
             for i in range(1, len(legs))]
    total = int((legs[-1]["arrive"] - legs[0]["start"]).total_seconds() // 60)
    total_price = _number(_value(raw, "totalPrice", "totalAmount", "salePrice", "minPrice", "price"))
    if total_price is None and all(leg["price"] is not None for leg in legs):
        total_price = round(sum(leg["price"] for leg in legs), 2)
    for leg in legs:
        leg["start_text"] = _dt_text(leg.pop("start"))
        leg["arrive_text"] = _dt_text(leg.pop("arrive"))
    return {
        "kind": "air_rail", "id": raw.get("id") or f"air-{index}",
        "from": legs[0]["from"], "to": legs[-1]["to"],
        "start": legs[0]["start_text"], "arrive": legs[-1]["arrive_text"],
        "total": total, "waits": waits, "total_price": total_price, "legs": legs,
    }


def _query_dates(date, lookback_days):
    """目标日在前，向前回看的天数在后；回看窗口覆盖更早的 depdate。"""
    dates = [date]
    if lookback_days <= 0:
        return dates
    try:
        target = datetime.date.fromisoformat(str(date)[:10])
    except ValueError:
        log.warning("空铁查询日期格式异常，跳过回看窗口: %s", date)
        return dates
    for offset in range(1, lookback_days + 1):
        dates.append((target - datetime.timedelta(days=offset)).isoformat())
    return dates


def _plan_signature(plan):
    """同一个组合会出现在多个回看窗口里，按航段/车次与出发时刻去重。"""
    return tuple((leg["kind"], leg["code"], leg["start_text"]) for leg in plan["legs"])


def _start_minutes(plan):
    return int(plan["start"][11:13]) * 60 + int(plan["start"][14:16])


def _score_plans(plans, req):
    if not plans:
        return []
    durations = [p["total"] for p in plans]
    prices = [p["total_price"] for p in plans if p["total_price"] is not None]
    fastest, min_price, max_price = min(durations), min(prices, default=0), max(prices, default=0)
    scored = []
    for plan in plans:
        score = 60.0
        reasons = ["航班＋火车", f"总耗时 {plan['total'] // 60}小时{plan['total'] % 60}分"]
        start = _start_minutes(plan)
        if req.prefer_time in TIME_PRESETS:
            lo, hi = TIME_PRESETS[req.prefer_time]
            if lo <= start <= hi:
                score += 12
                reasons.append(f"符合{req.prefer_time}出发")
        score += max(0, 15 * (1 - (plan["total"] - fastest) / max(fastest, 1)))
        price = plan["total_price"]
        if price is not None:
            reasons.append(f"接口合计报价 ¥{price:g}")
            if max_price > min_price:
                score += max(0, 10 * (1 - (price - min_price) / (max_price - min_price)))
        else:
            reasons.append("价格需下单前复核")
        plan["score"] = round(score, 1)
        plan["reasons"] = reasons
        scored.append(plan)
    scored.sort(key=lambda p: (-p["score"], p["total"], p["total_price"] or float("inf")))
    return scored


def find_air_rail_bundle(cfg, req, date):
    """查询、硬过滤并排序，并交出上游车次段与已用落地机场供枢纽补齐复用。

    `plans` 与 `find_air_rail_plans` 返回值一致；`train_pool` 按城市码收集上游
    返回的全部车次段（不受时间窗、承运人、预算过滤影响），`hub_airports` 记录
    上游用过的落地机场代码，供补齐避开重复组合。接口异常向上抛出，不影响火车直达结果。
    """
    air_cfg = cfg.get("air_rail", {})
    from_code = resolve_city_code(req.from_station, air_cfg.get("from_code", ""))
    to_code = resolve_city_code(req.to_station, air_cfg.get("to_code", ""))
    client = VariflightClient(air_cfg.get("api_key", ""), air_cfg.get("endpoint") or DEFAULT_ENDPOINT)
    lookback_days = int(air_cfg.get("lookback_days", DEFAULT_LOOKBACK_DAYS) or 0)
    queries = _query_dates(date, lookback_days)
    raw_plans, payload = [], None
    train_pool, hub_airports = {}, {}
    for dep_date in queries:
        payload = client.query(from_code, to_code, dep_date, limit=air_cfg.get("limit") or 100)
        raw_plans.extend(_extract_plan_list(payload))
    if not raw_plans:
        if isinstance(payload, dict) and payload.get("text"):
            raise RuntimeError("空铁接口未返回方案: " + str(payload["text"])[:200])
        log.info("空铁接口无可用组合（%s -> %s %s，查询 %d 次）",
                 from_code, to_code, date, len(queries))
        return {"plans": [], "train_pool": train_pool, "hub_airports": hub_airports}
    min_transfer = int(air_cfg.get("min_transfer") or DEFAULT_MIN_TRANSFER)
    max_wait = int(air_cfg.get("max_wait") or 720)
    whitelist = _carrier_whitelist(air_cfg)
    hide_non_official = air_cfg.get("hide_non_official_carrier", True)
    carrier_filtered = 0
    duplicate_filtered = 0
    date_filtered = 0
    unparsed = 0
    seen = set()
    plans = []
    for index, raw in enumerate(raw_plans):
        try:
            plan = _normalize_plan(raw, date, index)
        except Exception as exc:
            log.warning("忽略无法解析的空铁方案: %s", exc)
            unparsed += 1
            continue
        if not plan:
            unparsed += 1
            continue
        if plan["start"][:10] != date:
            date_filtered += 1
            continue  # 接口会附带相邻日期班次，只保留用户指定出发日
        # 在任何过滤之前收集，保证枢纽补齐拿到的是上游原始车次池。
        flight_leg = next((leg for leg in plan["legs"] if leg["kind"] == "flight"), None)
        train_legs = [leg for leg in plan["legs"] if leg["kind"] == "train"]
        city = _city_code_of(flight_leg["to"]) if flight_leg else ""
        if city and train_legs:
            airports = hub_airports.setdefault(city, set())
            # 上游没给机场代码时记城市码：宁可少补，也不重复输出同航班同车次。
            airports.add(str(flight_leg.get("to_code") or city).upper())
            pool = train_pool.setdefault(city, [])
            for leg in train_legs:
                if not any((leg["code"], leg["start_text"]) == (seen_leg["code"], seen_leg["start_text"])
                           for seen_leg in pool):
                    pool.append(leg)
        signature = _plan_signature(plan)
        if signature in seen:
            duplicate_filtered += 1
            continue
        seen.add(signature)
        if any(not _connection_city_matches(plan["legs"][i - 1], plan["legs"][i])
               for i in range(1, len(plan["legs"]))):
            continue
        start = _start_minutes(plan)
        if req.depart_after and start < int(req.depart_after[:2]) * 60 + int(req.depart_after[3:5]):
            continue
        if req.depart_before and start > int(req.depart_before[:2]) * 60 + int(req.depart_before[3:5]):
            continue
        if req.max_duration and plan["total"] > req.max_duration:
            continue
        if any(wait < min_transfer or wait > max_wait for wait in plan["waits"]):
            continue
        if req.budget and plan["total_price"] is not None and plan["total_price"] > req.budget:
            continue
        carriers, unknown = _plan_carriers(plan["legs"])
        plan["carriers"] = carriers
        plan["carrier_labels"] = [carrier_label(code) for code in carriers]
        plan["official_carrier"] = (bool(carriers) and not unknown
                                    and all(is_official_carrier(code, whitelist) for code in carriers))
        if not plan["official_carrier"]:
            if hide_non_official:
                carrier_filtered += 1
                continue
            plan["hidden_by_carrier"] = True
        plans.append(plan)
    log.info("空铁方案：查询 %d 次共 %d 条，非目标日 %d 条，重复 %d 条，无法解析 %d 条，"
             "符合时间与预算 %d 个，承运人过滤丢弃 %d 个，最终 %d 个",
             len(queries), len(raw_plans), date_filtered, duplicate_filtered, unparsed,
             len(plans) + carrier_filtered, carrier_filtered, len(plans))
    return {"plans": _score_plans(plans, req), "train_pool": train_pool, "hub_airports": hub_airports}


def find_air_rail_plans(cfg, req, date):
    """兼容旧调用：只返回方案列表。"""
    return find_air_rail_bundle(cfg, req, date)["plans"]
