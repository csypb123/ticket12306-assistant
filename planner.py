# -*- coding: utf-8 -*-
"""需求解析 + 方案打分。

本地规则解析常见中文表述；如配置 llm.api_key，可改用 LLM 解析自然语言需求。
打分 = 硬条件过滤 + 软偏好加权，输出排序后的方案列表。
"""
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field

log = logging.getLogger("ticket12306.planner")

SEAT_NAMES = ["商务座", "特等座", "一等座", "二等座", "高级软卧", "软卧",
              "动卧", "硬卧", "软座", "硬座", "无座"]

TIME_PRESETS = {
    "早上": (5 * 60, 9 * 60), "上午": (6 * 60, 12 * 60),
    "中午": (11 * 60, 13 * 60), "下午": (12 * 60, 18 * 60),
    "晚上": (18 * 60, 24 * 60), "夜间": (18 * 60, 30 * 60),
}


@dataclass
class Requirement:
    date: str = ""                       # YYYY-MM-DD
    from_station: str = ""
    to_station: str = ""
    seat_prefs: list = field(default_factory=lambda: ["二等座", "一等座", "硬卧", "硬座"])
    budget: float = 0.0                  # 单人预算上限，0 为不限
    depart_after: str = ""               # HH:MM 最早出发
    depart_before: str = ""              # HH:MM 最晚出发
    prefer_time: str = ""                # 上午/下午/晚上 等软偏好
    train_codes: list = field(default_factory=list)   # 指定车次（白名单）
    exclude_codes: list = field(default_factory=list) # 排除车次
    max_duration: int = 0                # 最长耗时（分钟），0 不限
    purpose: str = "ADULT"               # ADULT 成人 / 0X00 学生


def _hhmm_to_min(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def parse_text(text, base=None):
    """本地规则解析自然语言需求，合并进 base（或新建）Requirement。"""
    req = base or Requirement()

    # 出发地 -> 目的地：北京到上海 / 北京-上海 / 北京—上海 / 北京回上海
    # 先剥离日期表述，避免"12月5日北京到上海"把"日"带进站名
    clean = re.sub(r"(20\d{2}\s*[-年]\s*)?\d{1,2}\s*[-月]\s*\d{1,2}\s*[日号]?", " ", text)
    m = re.search(r"([一-龥]{2,8}?)\s*(?:到|至|->|—|-|回|去)\s*([一-龥]{2,8})", clean)
    if m:
        req.from_station, req.to_station = m.group(1), m.group(2)

    # 日期：12月15日 / 12-15 / 明天 / 后天（由调用方补全基准日期）
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", text)
    if m:
        req.date = f"__REL__:{m.group(1)}-{m.group(2)}"  # 由 main 结合当前年份解析
    m = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})", text)
    if m:
        req.date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"

    # 预算：600以内 / 预算600 / 不超过600 / 600元以下
    m = re.search(r"(?:预算|不超过|不超|控制在)?\s*(\d{2,5})\s*(?:元|块)?\s*(?:以内|之内|以下|内|以下)", text)
    if not m:
        m = re.search(r"(?:预算|不超过|不超)\s*(\d{2,5})", text)
    if m:
        req.budget = float(m.group(1))

    # 席别偏好（按出现顺序）
    found = [(text.index(s), s) for s in SEAT_NAMES if s in text]
    if found:
        req.seat_prefs = [s for _, s in sorted(found)]

    # 时间软偏好
    for k in TIME_PRESETS:
        if k in text:
            req.prefer_time = k
            break

    # 硬时间窗：X点后出发 / X点前出发 / 最早X点 / 最晚X点
    m = re.search(r"(\d{1,2})\s*[点:：]\s*(\d{0,2})\s*(?:后|以后|之后)出发", text)
    if m:
        req.depart_after = f"{int(m.group(1)):02d}:{int(m.group(2) or 0):02d}"
    m2 = re.search(r"(\d{1,2})\s*[点:：]\s*(\d{0,2})\s*(?:前|以前|之前)出发", text)
    if m2:
        req.depart_before = f"{int(m2.group(1)):02d}:{int(m2.group(2) or 0):02d}"

    # 指定车次 G123 / D456
    codes = re.findall(r"\b[GDCZTK]\d{1,5}\b", text.upper())
    if codes:
        req.train_codes = codes

    return req


def parse_with_llm(text, llm_cfg, base=None):
    """可选：用 OpenAI 兼容接口把需求解析成结构化 JSON。失败回退本地解析。"""
    import requests
    prompt = (
        "把用户的火车票需求解析成 JSON，字段："
        "date(YYYY-MM-DD或空), from_station, to_station, seat_prefs(数组), "
        "budget(数字,0不限), depart_after(HH:MM或空), depart_before(HH:MM或空), "
        "prefer_time(上午/下午/晚上/空), train_codes(数组), max_duration(分钟,0不限)。"
        "只输出 JSON。用户当前日期见上下文，相对日期请换算成绝对日期。\n用户需求：" + text
    )
    try:
        resp = requests.post(
            llm_cfg["base_url"].rstrip("/") + "/chat/completions",
            headers={"Authorization": "Bearer " + llm_cfg["api_key"]},
            json={"model": llm_cfg["model"],
                  "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0},
            timeout=30)
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        content = re.sub(r"^```json|```$", "", content.strip(), flags=re.M).strip()
        data = json.loads(content)
        req = base or Requirement()
        for k, v in data.items():
            if hasattr(req, k) and v not in (None, "", []):
                setattr(req, k, v)
        return req
    except Exception as e:
        log.warning("LLM 解析失败，回退本地规则: %s", e)
        return parse_text(text, base)


def filter_and_score(trains, req, prices_cache=None):
    """硬过滤 + 软打分。返回 [(score, train, reasons)]，按分数降序。"""
    results = []
    for t in trains:
        if not t.can_web_buy:
            continue
        if req.train_codes and t.code not in req.train_codes:
            continue
        if t.code in req.exclude_codes:
            continue
        if req.depart_after and t.start_minutes() < _hhmm_to_min(req.depart_after):
            continue
        if req.depart_before and t.start_minutes() > _hhmm_to_min(req.depart_before):
            continue
        if req.max_duration and t.duration_minutes() > req.max_duration:
            continue

        # 席别：取偏好列表中第一个有票的
        seat, seat_rank = None, len(req.seat_prefs)
        for i, s in enumerate(req.seat_prefs):
            if t.has_seat(s):
                seat, seat_rank = s, i
                break
        if seat is None:
            continue  # 所有偏好席别都无票

        # 预算（有票价数据时过滤）
        price = None
        if prices_cache and t.code in prices_cache:
            price = prices_cache[t.code].get(seat)
        if price is not None and req.budget and price > req.budget:
            continue

        # ---- 软打分（0-100）----
        score, reasons = 60.0, [f"席别:{seat}" + (f" ¥{price}" if price else "")]

        # 席别偏好排名
        score += max(0, (len(req.seat_prefs) - seat_rank) * 3)

        # 出发时间偏好
        if req.prefer_time and req.prefer_time in TIME_PRESETS:
            lo, hi = TIME_PRESETS[req.prefer_time]
            if lo <= t.start_minutes() <= hi:
                score += 12
                reasons.append(f"符合{req.prefer_time}出发")

        # 耗时越短越好（相对该线路最快车次）
        fastest = min(x.duration_minutes() for x in trains)
        dur = t.duration_minutes()
        score += max(0, 15 * (1 - (dur - fastest) / max(fastest, 1)))
        reasons.append(f"耗时{t.duration}")

        # 价格越低越好（有数据时）
        if price is not None and prices_cache:
            all_prices = [p.get(seat) for p in prices_cache.values() if p.get(seat)]
            if all_prices and max(all_prices) > min(all_prices):
                score += max(0, 10 * (1 - (price - min(all_prices)) /
                                      (max(all_prices) - min(all_prices))))

        results.append((round(score, 1), t, reasons))

    results.sort(key=lambda x: (-x[0], x[1].start_minutes()))
    return results


def direct_option(train, req, prices_cache=None):
    """把直达车次转换成统一候选；调用前应已通过硬条件过滤。"""
    seat_rank = next((i for i, s in enumerate(req.seat_prefs) if train.has_seat(s)), 0)
    seat = req.seat_prefs[seat_rank] if req.seat_prefs else ""
    price = (prices_cache or {}).get(train.code, {}).get(seat)
    return {
        "kind": "direct", "train": train, "seat": seat,
        "duration": train.duration_minutes(), "start_minutes": train.start_minutes(),
        "price": price, "seat_rank": seat_rank,
    }


def transfer_option(plan):
    """把火车中转方案转换成统一候选。"""
    return {
        "kind": "transfer", "plan": plan,
        "duration": plan["total"], "start_minutes": plan["leg1"].start_minutes(),
        "price": plan.get("total_price"), "seat_rank": 0,
    }


def air_rail_option(plan):
    start = plan["start"]
    return {
        "kind": "air_rail", "plan": plan, "duration": plan["total"],
        "start_minutes": int(start[11:13]) * 60 + int(start[14:16]),
        "price": plan.get("total_price"), "seat_rank": 0,
    }


def flight_option(plan):
    """纯机票只在第三方机票集合内部排序，不进入官方火车候选。"""
    start = plan["start"]
    return {
        "kind": "flight", "plan": plan, "duration": plan["total"],
        "start_minutes": int(start[11:13]) * 60 + int(start[14:16]),
        "price": plan.get("total_price"), "seat_rank": 0,
    }


def option_identity(option, date):
    """生成具体日期、具体组合的稳定性 ID，用于忽略与恢复，不含个人信息。"""
    kind = option["kind"]
    if kind == "direct":
        train = option["train"]
        parts = [train.code, train.from_station, train.to_station, train.start_time, train.arrive_time]
    elif kind == "transfer":
        plan = option["plan"]
        parts = [plan.get("hub", "")]
        for leg in (plan["leg1"], plan["leg2"]):
            parts.extend([leg.code, leg.from_station, leg.to_station, leg.start_time, leg.arrive_time])
    elif kind == "flight":
        plan = option["plan"]
        parts = [plan.get("flight_no", ""), plan.get("from", ""), plan.get("to", ""),
                 plan.get("start", ""), plan.get("arrive", "")]
    else:
        plan = option["plan"]
        parts = [plan.get("start", ""), plan.get("arrive", "")]
        for leg in plan.get("legs", []):
            parts.extend([leg.get("kind", ""), leg.get("code", ""), leg.get("from", ""),
                          leg.get("to", ""), leg.get("start_text", ""), leg.get("arrive_text", "")])
    raw = "|".join([str(date), kind, *map(str, parts)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def rank_mixed_options(options, req):
    """在同一候选集合内按性价比排序，调用方负责区分官方火车与第三方参考。

    耗时 50 分、合计价格 30 分、出发时间偏好 10 分、席别偏好 10 分。
    价格缺失时给中性 15 分并在结果中标记，不把未知价格当成免费。
    """
    if not options:
        return []
    durations = [o["duration"] for o in options]
    prices = [o["price"] for o in options if o.get("price") is not None]
    fastest = min(durations)
    cheapest = min(prices) if prices else None
    seat_count = max(len(req.seat_prefs), 1)
    for option in options:
        time_score = 50 * fastest / max(option["duration"], 1)
        if option.get("price") is not None and cheapest:
            price_score = 30 * cheapest / max(option["price"], 0.01)
        else:
            price_score = 15
        preference_score = 0
        if not req.prefer_time:
            preference_score = 10
        elif req.prefer_time in TIME_PRESETS:
            lo, hi = TIME_PRESETS[req.prefer_time]
            if lo <= option["start_minutes"] <= hi:
                preference_score = 10
        seat_score = 10 * (seat_count - min(option.get("seat_rank", 0), seat_count)) / seat_count
        option["score"] = round(time_score + price_score + preference_score + seat_score, 1)
        option["score_detail"] = {
            "time": round(time_score, 1), "price": round(price_score, 1),
            "preference": preference_score, "seat": round(seat_score, 1),
            "price_known": option.get("price") is not None,
        }
    options.sort(key=lambda o: (-o["score"], o["duration"],
                                o["price"] if o.get("price") is not None else float("inf")))
    return options
