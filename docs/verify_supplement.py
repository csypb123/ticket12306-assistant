# -*- coding: utf-8 -*-
"""Task 6 验证：真接口跑一次枢纽补齐，并输出航班侧对账清单。

成本：空铁 2 次（50 积分）+ 4 个枢纽 ×（航班 50 + 报价 25）= 350 积分。
"""
import collections
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import yaml

import query  # noqa: E402  用于确证补齐过程没有碰 12306

AIR_RAIL_HITS = {"count": 0}
_RealQueryClient = query.QueryClient


class CountingQueryClient(_RealQueryClient):
    def __init__(self, *args, **kwargs):
        AIR_RAIL_HITS["count"] += 1
        super().__init__(*args, **kwargs)


query.QueryClient = CountingQueryClient

from air_rail import find_air_rail_bundle  # noqa: E402
from air_rail_supplement import find_supplement_plans  # noqa: E402
from flights import fetch_city_flights  # noqa: E402
from planner import Requirement  # noqa: E402

DATE = "2026-12-15"
cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8"))
cfg["air_rail"].update({"supplement_hubs": True, "supplement_flight_price": True,
                        "supplement_cross_city_buffer": 120, "supplement_query_trains": True})
req = Requirement(from_station="沈阳", to_station="台州")

t0 = time.time()
bundle = find_air_rail_bundle(cfg, req, DATE)
air_seconds = time.time() - t0
supplement = find_supplement_plans(cfg, req, DATE, bundle)
total_seconds = time.time() - t0

print(f"\n=== 上游侧（飞常准空铁） ===")
print(f"上游方案（已过滤）{len(bundle['plans'])} 个，耗时 {air_seconds:.1f}s")
print("上游用过的落地机场：", {city: sorted(codes) for city, codes in bundle["hub_airports"].items()})
print("上游车次池：", {city: [(leg["code"], leg["start_text"][11:]) for leg in legs]
                       for city, legs in bundle["train_pool"].items()})

print(f"\n=== 补齐产出 {len(supplement)} 个（耗时 {total_seconds:.1f}s） ===")
for city in sorted({p["hub_city"] for p in supplement}):
    print(f"-- 枢纽 {city}")
    for plan in sorted((p for p in supplement if p["hub_city"] == city), key=lambda p: p["start"]):
        flight, train = plan["legs"]
        price = f"¥{plan['total_price']:g}" if plan["total_price"] is not None else "价格需下单前复核"
        print(f"   {flight['code']:<7} {flight['from']} {plan['start'][11:]} → {flight['to']} "
              f"{flight['arrive_text'][11:]} | 接驳 {plan['buffer_minutes']}分 | 配 {train['code']} "
              f"{train['from']} {train['start_text'][11:]} | 等待 {plan['waits'][0]}分 | {price}")

print("\n=== 航班侧对账 ===")
problems = collections.Counter()
for city in sorted({p["hub_city"] for p in supplement} | set(bundle["hub_airports"])):
    flights = fetch_city_flights(cfg, DATE, req.from_station, city, want_price=True)  # 命中缓存，不再计费
    known = {f["flight_no"]: f for f in flights}
    used_upstream = bundle["hub_airports"].get(city, set())
    airports = collections.Counter(f["to_code"] for f in flights)
    print(f"\n[{city}] 航班池 {len(flights)} 个，落地机场分布 {dict(airports)}，上游已用 {sorted(used_upstream)}")
    made = [p for p in supplement if p["hub_city"] == city]
    for plan in made:
        code = plan["legs"][0]["code"]
        if code not in known:
            problems["补齐航班不在航班池里"] += 1
        if plan["legs"][0]["to_code"] in used_upstream:
            problems["补了上游已用机场"] += 1
        if known.get(code) and known[code]["start"] != plan["start"]:
            problems["航班起飞时刻与航班池不一致"] += 1
    train_legs = bundle["train_pool"].get(city) or []
    unused = [f for f in flights if f["to_code"] and f["to_code"] not in used_upstream]
    for flight in sorted(unused, key=lambda f: f["start"]):
        hit = next((p for p in made if p["legs"][0]["code"] == flight["flight_no"]), None)
        if hit:
            reason = "已产出"
        else:
            waits = []
            for leg in train_legs:
                from air_rail_supplement import _wait_minutes, buffer_minutes_for
                wait = _wait_minutes(flight, leg)
                if wait is None:
                    continue
                buffer = buffer_minutes_for(flight, leg, cfg["air_rail"])
                waits.append(f"{leg['code']} 等待{wait}/需{buffer}")
            reason = "未配对（" + ("；".join(waits) or "无可配车次") + "）"
        print(f"   {flight['flight_no']:<7} {flight['to_code']} {flight['start'][11:]}→{flight['arrive'][11:]} {reason}")

print(f"\n=== 结论 ===")
print("12306 直达查询次数（每枢纽 1 次，4 个枢纽应为 4）：", AIR_RAIL_HITS["count"])
print("火车段来源：", dict(collections.Counter(p["train_source"] for p in supplement)))
print("用到的车次：", dict(collections.Counter(p["legs"][1]["code"] for p in supplement)))
print("校验问题：", dict(problems) or "无")
print(f"本次实际花费约 {50 + 75 * len(bundle['train_pool'])} 积分")
