# -*- coding: utf-8 -*-
"""12306 官网中转查询：读取官方组合并自动翻页，不自行拼接车次。

官网入口不是稳定开放 API，页面路径可能变化。查询只读；真正下单前须重新
查询完全相同的整组官方方案，刷新顶层 scretstr，不拆成两笔普通订单。
"""
import datetime
import logging
import re
import time

from query import BASE, _parse_seat_num
from stations import get_code

log = logging.getLogger("ticket12306.transfer")

HOST = "https://kyfw.12306.cn"
TRANSFER_INIT = BASE + "/lcQuery/init"
DEFAULT_TRANSFER_PATH = "/lcquery/queryG"
MIN_CROSS_STATION_MIN = 90  # 跨站默认预留 90 分钟；控制台可调，降低后自行评估接驳风险
MAX_WAIT_MIN = 180

SEAT_FIELDS = {
    "商务座": "swz_num", "特等座": "tz_num", "一等座": "zy_num", "二等座": "ze_num",
    "高级软卧": "gr_num", "软卧": "rw_num", "动卧": "rw_num", "硬卧": "yw_num",
    "软座": "rz_num", "硬座": "yz_num", "无座": "wz_num",
}


class TransferError(RuntimeError):
    pass


def _as_minutes(value):
    """兼容数字分钟和“1小时28分钟”文本。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        pass
    match = re.fullmatch(r"(?:(\d+)小时)?(?:(\d+)分钟)?", str(value).strip())
    if not match or not any(match.groups()):
        return None
    return int(match.group(1) or 0) * 60 + int(match.group(2) or 0)


def travel_date(train, fallback):
    """返回本站乘车日期，而不是列车始发站日期。"""
    value = getattr(train, "query_date", "") or fallback
    return datetime.datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")


class TransferLeg:
    """官网中转 fullList 分段；接口字段与下单所需 Train 属性对齐。"""

    from_official_transfer = True
    can_web_buy = True

    def __init__(self, raw, query_date):
        self.secret_str = ""  # 下单前通过 refresh_transfer_leg 获取最新值
        self.train_no = raw.get("train_no", "")
        self.code = raw.get("station_train_code", "")
        self.from_station_code = raw.get("from_station_telecode", "")
        self.to_station_code = raw.get("to_station_telecode", "")
        self.from_station = raw.get("from_station_name", "")
        self.to_station = raw.get("to_station_name", "")
        self.start_time = raw.get("start_time", "")
        self.arrive_time = raw.get("arrive_time", "")
        self.duration = raw.get("lishi", "")
        self.start_date = raw.get("start_train_date", "")
        self.query_date = query_date
        self.from_station_no = raw.get("from_station_no", "")
        self.to_station_no = raw.get("to_station_no", "")
        self.seats = {}
        for seat, field in SEAT_FIELDS.items():
            available, num = _parse_seat_num(raw.get(field))
            self.seats[seat] = {"available": available, "num": num}
        if not all((self.train_no, self.code, self.from_station, self.to_station,
                    self.start_time, self.arrive_time, self.duration,
                    self.start_date, self.from_station_no, self.to_station_no)):
            raise TransferError("官网中转返回了不完整的分段信息")

    def start_minutes(self):
        hour, minute = self.start_time.split(":")
        return int(hour) * 60 + int(minute)

    def duration_minutes(self):
        hour, minute = self.duration.split(":")
        return int(hour) * 60 + int(minute)

    def has_seat(self, seat):
        return seat in self.seats and self.seats[seat]["available"]


def _transfer_url(client):
    cached = getattr(client, "_transfer_query_url", None)
    if cached:
        return cached
    resp = client.session.get(TRANSFER_INIT, timeout=15)
    resp.raise_for_status()
    match = re.search(r"(?:var\s+)?lc_search_url\s*=\s*['\"]([^'\"]+)", resp.text)
    path = match.group(1) if match else DEFAULT_TRANSFER_PATH
    if path.startswith("http://") or path.startswith("https://"):
        url = path
    else:
        url = HOST + ("/" + path.lstrip("/"))
    # lcquery 位于站点根路径，错误添加 /otn/ 会被重定向到登录页。
    client._transfer_query_url = url
    log.info("12306 官网中转查询路径: %s", path)
    return url


def _official_plans(client, req, date):
    """连续读取所有结果页，以 can_query=N 结束，不按 10 条截断。"""
    params = {
        "train_date": date,
        "from_station_telecode": get_code(req.from_station),
        "to_station_telecode": get_code(req.to_station),
        "middle_station": "", "result_index": "0", "can_query": "Y",
        "isShowWZ": "Y" if "无座" in req.seat_prefs else "N",
        "purpose_codes": "00", "channel": "E",
    }
    url = _transfer_url(client)
    plans, seen_indexes = [], set()
    while True:
        current_index = str(params["result_index"])
        if current_index in seen_indexes:
            raise TransferError("官网中转分页索引重复，已停止以避免死循环")
        seen_indexes.add(current_index)
        resp = client.session.get(url, params=params, timeout=20)
        resp.raise_for_status()
        if "html" in (resp.headers.get("Content-Type") or "").lower():
            raise TransferError("官网中转返回 HTML，可能查询路径已变化")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise TransferError("官网中转返回非 JSON") from exc
        if not payload.get("status"):
            raise TransferError(str(payload.get("errorMsg") or payload.get("messages") or "官网中转查询失败"))
        data = payload.get("data")
        if isinstance(data, str):
            log.info("官网中转无方案: %s", payload.get("errorMsg") or data[:100])
            return []
        if not isinstance(data, dict):
            raise TransferError("官网中转响应结构异常")
        current = data.get("middleList") or []
        plans.extend(current)
        if data.get("can_query") == "N" or not current:
            return plans
        params["result_index"] = str(data.get("result_index", len(plans)))
        time.sleep(0.2)


def find_transfer_plans(client, req, date, direct_trains=None,
                        min_transfer=40, cross_min_transfer=MIN_CROSS_STATION_MIN,
                        max_wait=MAX_WAIT_MIN):
    """返回官网原始组合中符合当前条件的两段方案，不做自行枢纽拼接。"""
    raw_plans = _official_plans(client, req, date)
    client.last_transfer_total = len(raw_plans)
    plans = []
    skipped_same_train = 0
    skipped_no_secret = 0
    for raw in raw_plans:
        if raw.get("same_train") == "Y":
            skipped_same_train += 1
            continue
        if not raw.get("scretstr"):
            skipped_no_secret += 1
            continue
        segments = raw.get("fullList") or []
        if len(segments) != 2:
            continue
        try:
            leg1 = TransferLeg(segments[0], raw.get("train_date") or date)
            leg2 = TransferLeg(segments[1], raw.get("middle_date") or date)
        except (TransferError, ValueError) as exc:
            log.warning("跳过异常中转分段: %s", exc)
            continue
        wait = _as_minutes(raw.get("wait_time_minutes"))
        if wait is None:
            wait = _as_minutes(raw.get("wait_time"))
        if wait is None:
            continue
        same_station = str(raw.get("same_station")) == "0"
        required_wait = min_transfer if same_station else max(min_transfer, cross_min_transfer)
        if not (required_wait <= wait <= max_wait):
            continue
        total = _as_minutes(raw.get("all_lishi_minutes"))
        if total is None:
            total = leg1.duration_minutes() + wait + leg2.duration_minutes()
        if req.max_duration and total > req.max_duration:
            continue
        if req.depart_after and leg1.start_minutes() < _as_minutes(req.depart_after.replace(":", "小时") + "分钟"):
            continue
        if req.depart_before and leg1.start_minutes() > _as_minutes(req.depart_before.replace(":", "小时") + "分钟"):
            continue
        if req.train_codes and any(leg.code not in req.train_codes for leg in (leg1, leg2)):
            continue
        if any(leg.code in req.exclude_codes for leg in (leg1, leg2)):
            continue
        seat1 = next((s for s in req.seat_prefs if leg1.has_seat(s)), None)
        seat2 = next((s for s in req.seat_prefs if leg2.has_seat(s)), None)
        if seat1 is None or seat2 is None:
            continue
        plans.append({
            "hub": raw.get("middle_station_name") or
                   (leg1.to_station if same_station else f"{leg1.to_station}-{leg2.from_station}"),
            "leg1": leg1, "leg2": leg2, "seat1": seat1, "seat2": seat2,
            "wait": wait, "total": total, "same_station": same_station,
            "transfer_type": "同站换乘" if same_station else "同城跨站换乘",
            "source": "12306 官网中转查询", "lc_secret_str": raw["scretstr"],
        })
    if skipped_same_train:
        log.info("跳过 %d 个同车接续方案；其下单流程与普通两段中转不同", skipped_same_train)
    if skipped_no_secret:
        log.warning("跳过 %d 个没有官方联程标识的中转方案，不降级为分段下单", skipped_no_secret)
    plans.sort(key=lambda p: p["total"])
    log.info("官网中转原始 %d 个，当前条件保留 %d 个", len(raw_plans), len(plans))
    return plans


def refresh_transfer_leg(client, leg):
    """下单前按实际发到站、车次内部号和区段序号刷新成普通余票 Train。"""
    date = travel_date(leg, "")
    candidates = client.query(date, leg.from_station, leg.to_station)
    for candidate in candidates:
        if (candidate.train_no == leg.train_no
                and candidate.from_station_code == leg.from_station_code
                and candidate.to_station_code == leg.to_station_code
                and candidate.start_date == leg.start_date):
            candidate.query_date = leg.query_date
            return candidate
    raise TransferError(f"{date} {leg.code} {leg.from_station}->{leg.to_station} 已无法匹配最新余票，请重新查询")


def _transfer_signature(plan):
    values = []
    for leg in (plan["leg1"], plan["leg2"]):
        values.extend((leg.code, leg.train_no, leg.from_station_code, leg.to_station_code,
                       leg.start_date, leg.query_date))
    return tuple(values)


def refresh_transfer_plan(client, req, date, plan, min_transfer=40,
                          cross_min_transfer=MIN_CROSS_STATION_MIN, max_wait=MAX_WAIT_MIN):
    """重新查询官方整组方案并刷新 scretstr；绝不退化为两笔普通订单。"""
    if not plan.get("lc_secret_str"):
        raise TransferError("原方案缺少官方联程标识，禁止分段下单")
    candidates = find_transfer_plans(
        client, req, date, min_transfer=min_transfer,
        cross_min_transfer=cross_min_transfer, max_wait=max_wait)
    signature = _transfer_signature(plan)
    for candidate in candidates:
        if _transfer_signature(candidate) == signature:
            return candidate
    names = "+".join(leg.code for leg in (plan["leg1"], plan["leg2"]))
    raise TransferError(f"{date} {names} 已不在当前可订官方联程组合中，请重新评分")
