# -*- coding: utf-8 -*-
"""承运人识别与 12306 直连航司白名单。

12306 空铁联运只销售与其完成系统对接的航司航班，其余组合在 12306 上不存在。
本模块只做本地字符串判定，不发任何网络请求。

白名单口径：2024-07 国铁集团公告上线六家（东航、国航、南航、春秋、川航、厦航），
2025-12 民航局综述仍为 6 家与 12306 系统双向“软联通”。上航属东航集团，是否
独立售卖未见确证，归入白名单并标注待确认。

边界：白名单是必要条件，不是充分条件。12306 联运只覆盖 78 个枢纽城市、157 个
换乘站、2482 条通达线路，白名单航司的非枢纽组合依然买不到。
"""
import re

OFFICIAL_AS_OF = "2025-12"

# IATA 码 -> 中文名。9C(春秋)/3U(川航) 是数字开头的两位码。
OFFICIAL_CARRIERS = {
    "MU": "中国东方航空",
    "FM": "上海航空",
    "CA": "中国国航",
    "CZ": "中国南方航空",
    "9C": "春秋航空",
    "3U": "四川航空",
    "MF": "厦门航空",
}

# 待确认：上航与东航同属东航集团，12306 侧是否独立售卖未见公开确证。
UNCONFIRMED_CARRIERS = {"FM"}

ALIASES = {
    "中国东方航空": "MU", "东方航空": "MU", "东航": "MU",
    "上海航空": "FM", "上航": "FM",
    "中国国际航空": "CA", "中国国航": "CA", "国航": "CA",
    "中国南方航空": "CZ", "南方航空": "CZ", "南航": "CZ",
    "春秋航空": "9C", "春秋": "9C",
    "四川航空": "3U", "川航": "3U",
    "厦门航空": "MF", "厦航": "MF",
}

# 航司码＝两位（字母+字母 或 数字+字母）紧跟数字，如 MU5101 / 9C8701 / 3U8881。
# 写成 “G1” 这类字母+数字的组合不合法，避免把车次或杂串误判成航司。
_FLIGHT_NO = re.compile(r"^([A-Z]{2}|[0-9][A-Z])\d")

_ALIAS_KEYS = sorted(ALIASES, key=len, reverse=True)


def carrier_code(*texts):
    """从航班号前缀或中文航司名识别 IATA 码；识别不出返回空串，不做猜测。"""
    for text in texts:
        value = str(text or "").strip()
        if not value:
            continue
        match = _FLIGHT_NO.match(value.upper())
        if match:
            return match.group(1)
        clean = re.sub(r"\s+", "", value)
        for alias in _ALIAS_KEYS:
            if alias in clean:
                return ALIASES[alias]
    return ""


def is_official_carrier(code, whitelist=None):
    """是否属于 12306 直连白名单；空码一律False，不默认放行。"""
    value = str(code or "").strip().upper()
    if not value:
        return False
    if isinstance(whitelist, (list, tuple, set)) and whitelist:
        allowed = {str(item).strip().upper() for item in whitelist}
    else:
        allowed = set(OFFICIAL_CARRIERS)
    return value in allowed


def carrier_name(code):
    return OFFICIAL_CARRIERS.get(str(code or "").strip().upper(), "")


def carrier_label(code):
    value = str(code or "").strip().upper()
    if not value:
        return "承运人未知"
    name = carrier_name(value)
    if not name:
        return f"{value}（未接入 12306）"
    note = "，待确认" if value in UNCONFIRMED_CARRIERS else ""
    return f"{name}（12306 直连{note}，{OFFICIAL_AS_OF} 口径）"
