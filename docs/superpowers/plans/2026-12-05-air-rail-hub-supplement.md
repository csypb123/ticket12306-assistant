# 空铁枢纽机场补齐 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 对飞常准空铁接口返回的每个中转城市，把它没被用到的机场（以上海浦东为代表）补进来，用「新查的航班 + 上游已有的车次段」自行配对，作为独立的「自建组合」分类展示。

**Architecture:** 新增独立模块 `air_rail_supplement.py` 负责配对；`air_rail.py` 只多暴露一个 `find_air_rail_bundle`，把上游原始车次段与已用机场一并交出来（`find_air_rail_plans` 退化成薄包装，行为不变）；`flights.py` 抽出一个带缓存的「城市对航班+报价」取数函数供两边复用；`server.py` 在查询任务里用后台线程异步补跑，结果单独放进 job 结果；`static/index.html` 增加开关、浦东接驳缓冲输入框和「自建组合」卡片区。

**Tech Stack:** Python 3 + Flask + unittest（`python -m unittest`，项目未装 pytest）、原生 JS 单页 `static/index.html`。

**Spec:** `docs/design-air-rail-hub-supplement.md`

## Global Constraints

- **不新增任何 12306 请求**：补齐过程只用飞常准航班接口 + 上游返回的车次段；测试必须断言补全过程不触碰 `QueryClient`。
- **默认关闭**：`air_rail.supplement_hubs: false`；开关关闭时零额外计费调用。
- **不冒充官方联程**：输出 `kind: "air_rail_supplement"`、`synthetic: true`，不进入 `air_rail` 列表、不参与 `rank_mixed_options`、不触发通知。
- **默认值固定**：同枢纽缓冲 45 分钟、同城跨点 90 分钟、浦东 120 分钟、单城最多 10 个航班参与配对、航班缓存 900 秒。
- **控制台可调**：浦东接驳缓冲必须能在控制台修改并写入 `config.yaml`。
- **配置缺省容错**：所有读数用 `int(cfg.get(k) or 默认值)`，控制台传来的字符串数字不能抛异常。
- **UI 文案**：卡片标题「自建组合 · 非 12306 联程产品」，副标题注明接驳分钟数与「车次沿用上游，未补全」。

## Review Focus

- 凌晨落地/次日发车：`00:30` 落地的航班配 `06:00` 的车次必须按次日算，不能判成负等待。
- 上游某城只有 1 条车次段（上海 G7585）：补齐不能因为多航班而对同一车次重复产出重复卡片。
- 缓冲配置被控制台写成 `"120"` 字符串：`int()` 转换与默认回退都必须成立。
- 上游已用机场判断失效（机场名与代码都缺失）：宁可少补，不要重复输出上游已有的同航班同车次组合。
- 补齐抛异常：整次查询不能失败，`air_rail_supplement_error` 记录原因，其余结果照常返回。
- 航班缓存 key 少一个维度：会导致「要了报价却不缓存」或「没要报价却命中带报价的缓存」。

---

## File Structure

| 文件 | 职责 | 变更 |
|---|---|---|
| `air_rail.py` | 上游空铁查询与过滤 | 新增 `_city_code_of`、`find_air_rail_bundle`；`find_air_rail_plans` 改为包装 |
| `flights.py` | 航班与报价取数 | 新增 `fetch_city_flights` + `_FLIGHT_CACHE`；`find_flight_plans` 改用它 |
| `air_rail_supplement.py` | 补齐配对引擎（新文件） | 全部新增 |
| `server.py` | Web 控制台后端 | 任务线程接入补齐、status/config 暴露与保存 |
| `static/index.html` | 控制台前端 | 开关 + 缓冲输入 + 自建组合卡片区 |
| `config.yaml.example` | 配置样例 | 新增 `supplement_*` 键 |
| `README.md` | 使用说明 | 新增「自建组合」小节与成本说明 |
| `test_air_rail.py` | 上游空铁测试 | 新增 bundle 测试 |
| `test_flights.py` | 机票测试 | 新增缓存测试 |
| `test_air_rail_supplement.py` | 补齐测试（新文件） | 全部新增 |
| `test_options.py` | server 侧测试 | 新增配置读写测试 |

---

## Task 1: 暴露上游车次段与已用机场

**Files:**
- Modify: `air_rail.py`（`find_air_rail_plans` 在 439 行附近，`_plan_signature` 在 421 行附近）
- Test: `test_air_rail.py`

**Interfaces:**
- Produces: `_city_code_of(text) -> str`（识别失败返回 `""`，不抛异常）
- Produces: `find_air_rail_bundle(cfg, req, date) -> dict`，键为 `plans`（与 `find_air_rail_plans` 返回值相同）、`train_pool: dict[str, list[dict]]`（城市码 → 车次段列表，段结构同 `_normalize_leg` 输出，另带 `start_text`/`arrive_text`）、`hub_airports: dict[str, set[str]]`（城市码 → 上游用过的落地机场代码，可能为空集）
- Preserves: `find_air_rail_plans(cfg, req, date) -> list`，返回值与当前完全一致

- [ ] **Step 1: 写失败测试** — 在 `test_air_rail.py` 的 `AirRailTests` 里加：

```python
    def test_bundle_collects_train_pool_even_when_plan_is_filtered(self):
        req = Requirement(from_station="沈阳", to_station="台州")
        cfg = {"air_rail": {"api_key": "test", "min_transfer": 120,
                            "hide_non_official_carrier": False, "lookback_days": 0}}
        payload = _transfer_payload("MU5682", "G7585", "13:00", "15:45", "17:20", "20:10")
        with patch("air_rail.VariflightClient") as client_class:
            client_class.return_value.query.return_value = payload
            bundle = find_air_rail_bundle(cfg, req, "2026-12-15")
        self.assertEqual(bundle["plans"], [])  # 95 分钟 < 120，被现有过滤丢弃
        self.assertEqual(bundle["hub_airports"]["SHA"], {"SHA"})
        self.assertEqual([leg["code"] for leg in bundle["train_pool"]["SHA"]], ["G7585"])
        self.assertEqual(bundle["train_pool"]["SHA"][0]["start_text"], "2026-12-15 17:20")
```

- [ ] **Step 2: 运行确认失败**

Run: `python -m unittest test_air_rail.AirRailTests.test_bundle_collects_train_pool_even_when_plan_is_filtered -v`
Expected: FAIL，`ImportError: cannot import name 'find_air_rail_bundle'`

- [ ] **Step 3: 实现** — 在 `air_rail.py` 增加：

```python
def _city_code_of(text):
    try:
        return resolve_city_code(text)
    except ValueError:
        return ""
```

把 `find_air_rail_plans` 的函数体改名为 `find_air_rail_bundle`，在循环里 `_normalize_plan` 成功、日期过滤之后立即收集（**在任何过滤之前**）：

```python
        flight_leg = next((leg for leg in plan["legs"] if leg["kind"] == "flight"), None)
        train_legs = [leg for leg in plan["legs"] if leg["kind"] == "train"]
        city = _city_code_of(flight_leg["to"]) if flight_leg else ""
        if city and train_legs:
            airports = hub_airports.setdefault(city, set())
            if flight_leg.get("to_code"):
                airports.add(str(flight_leg["to_code"]).upper())
            pool = train_pool.setdefault(city, [])
            for leg in train_legs:
                if not any((leg["code"], leg["start_text"]) == (seen_leg["code"], seen_leg["start_text"])
                           for seen_leg in pool):
                    pool.append(leg)
```

`find_air_rail_bundle` 末尾返回 `{"plans": _score_plans(plans, req), "train_pool": train_pool, "hub_airports": hub_airports}`；`train_pool`/`hub_airports` 在函数开头初始化为 `{}`。`_normalize_leg` 需要把 `to_code` 也带出来（浦东/虹桥判断用），在它的返回字典里加 `"to_code": str(_value(segment, "dstCode", "arrCode", "toCode") or "").upper(),`，并确认 `_normalize_plan` 保留该字段。

然后加薄包装：

```python
def find_air_rail_plans(cfg, req, date):
    """兼容旧调用：只返回方案列表。"""
    return find_air_rail_bundle(cfg, req, date)["plans"]
```

- [ ] **Step 4: 跑全套回归**

Run: `python -m unittest discover -p "test_*.py"`
Expected: 全部通过（当前基线 122 个，加新测试后 123 个）

- [ ] **Step 5: 提交**

```bash
git add air_rail.py test_air_rail.py
git commit -m "feat: 空铁查询暴露上游车次段与已用机场，供枢纽补齐复用"
```

---

## Task 2: 抽出可缓存的「城市对航班 + 报价」取数

**Files:**
- Modify: `flights.py`（`find_flight_plans` 在 121 行）
- Test: `test_flights.py`

**Interfaces:**
- Produces: `fetch_city_flights(cfg, date, from_city, to_city, want_price=True) -> list[dict]`，返回 `_normalize_flight` 归一化后的航班字典（字段见 `flights.py:49`），已合并最低舱位报价；**不做任何时间窗/预算/承运人过滤**，只丢弃非目标日期的航班
- Produces: `_flight_cache_clear()`（测试用）
- Preserves: `find_flight_plans` 行为与日志口径不变

- [ ] **Step 1: 写失败测试** — 在 `test_flights.py` 加：

```python
    def test_fetch_city_flights_caches_and_skips_price_when_not_wanted(self):
        payload = {"data": [{"FlightNo": "MU5682", "FlightCompany": "中国东方航空股份有限公司",
                             "FlightDepcode": "SHE", "FlightArrcode": "SHA",
                             "FlightDepAirport": "沈阳桃仙", "FlightArrAirport": "上海虹桥",
                             "FlightDeptimePlanDate": "2026-12-15 13:00:00",
                             "FlightArrtimePlanDate": "2026-12-15 15:45:00"}]}
        cfg = {"air_rail": {"api_key": "test"}}
        _flight_cache_clear()
        with patch("flights.VariflightClient") as client_class:
            call = client_class.return_value.call_tool
            call.return_value = payload
            first = fetch_city_flights(cfg, "2026-12-15", "沈阳", "上海", want_price=False)
            second = fetch_city_flights(cfg, "2026-12-15", "沈阳", "上海", want_price=False)
        self.assertEqual(call.call_count, 1)  # 第二次命中缓存
        self.assertEqual([f["flight_no"] for f in first], ["MU5682"])
        self.assertEqual(first, second)
```

- [ ] **Step 2: 运行确认失败**

Run: `python -m unittest test_flights -v`
Expected: FAIL，`ImportError: cannot import name 'fetch_city_flights'`

- [ ] **Step 3: 实现** — 在 `flights.py` 顶部加缓存与函数，`find_flight_plans` 改成调用它：

```python
_FLIGHT_CACHE = {}
_FLIGHT_CACHE_TTL = 900


def _flight_cache_clear():
    _FLIGHT_CACHE.clear()


def fetch_city_flights(cfg, date, from_city, to_city, want_price=True):
    """按城市对取航班（可选报价）。命中 900 秒缓存，避免同轮重复计费。"""
    air_cfg = cfg.get("air_rail", {})
    from_code = resolve_city_code(from_city, air_cfg.get("from_code", ""))
    to_code = resolve_city_code(to_city, air_cfg.get("to_code", ""))
    key = (from_code, to_code, date, bool(want_price))
    cached = _FLIGHT_CACHE.get(key)
    if cached and time.time() - cached[0] < _FLIGHT_CACHE_TTL:
        return cached[1]
    client = VariflightClient(air_cfg.get("api_key", ""), air_cfg.get("endpoint") or DEFAULT_ENDPOINT)
    limit = int(air_cfg.get("flight_limit") or 100)
    schedule_payload = client.call_tool("searchFlightsByDepArr", {
        "date": date, "depcity": from_code, "arrcity": to_code,
        "limit": limit, "offset": 0, "detail": "full",
    })
    raw_flights = _flight_rows(schedule_payload)
    prices = {}
    if want_price:
        for row in _flight_rows(client.call_tool("getFlightPriceByCities", {
                "dep_city": from_code, "arr_city": to_code, "dep_date": date})):
            price_code = _value(row, "flightno", "flightNo", "fnum")
            if price_code:
                prices[str(price_code).upper()] = row
    flights = []
    for index, raw in enumerate(raw_flights):
        plan = _normalize_flight(raw, date, index)
        if not plan or plan["start"][:10] != date:
            continue
        _merge_lowest_cabin(plan, prices.get(plan["flight_no"], {}))
        flights.append(plan)
    _FLIGHT_CACHE[key] = (time.time(), flights)
    return flights
```

`import time` 加到文件头。`find_flight_plans` 里删掉取数与归一化那一段，改为 `flights = fetch_city_flights(cfg, date, req.from_station, req.to_station)`，保留原有时刻/预算/承运人过滤与排序；日志里的「航班 %d 个」改用 `len(flights)`。

- [ ] **Step 4: 跑测试**

Run: `python -m unittest test_flights -v` 然后 `python -m unittest discover -p "test_*.py"`
Expected: 全通过

- [ ] **Step 5: 提交**

```bash
git add flights.py test_flights.py
git commit -m "refactor: 抽出带缓存的航班+报价取数，供枢纽补齐复用"
```

---

## Task 3: 补齐配对引擎

**Files:**
- Create: `air_rail_supplement.py`
- Test: `test_air_rail_supplement.py`（新建）

**Interfaces:**
- Consumes: `find_air_rail_bundle`（Task 1）、`fetch_city_flights`（Task 2）、`carriers.carrier_label`/`is_official_carrier`、`air_rail._carrier_whitelist`
- Produces: `buffer_minutes_for(flight, train_leg, air_cfg) -> int`
- Produces: `find_supplement_plans(cfg, req, date, bundle) -> list[dict]`

- [ ] **Step 1: 写失败测试** — 新建 `test_air_rail_supplement.py`：

```python
# -*- coding: utf-8 -*-
"""枢纽机场补齐的离线测试：不访问任何真实接口。"""
import unittest
from unittest.mock import patch

from air_rail_supplement import buffer_minutes_for, find_supplement_plans
from planner import Requirement


def _train(code, dep, arr, from_station="上海虹桥", to_station="台州"):
    return {"kind": "train", "code": code, "from": from_station, "to": to_station,
            "start_text": dep, "arrive_text": arr, "price": 200.0, "seat": "二等座",
            "from_city": "", "to_city": "", "airline": ""}


def _flight(no, dep, arr, to_code="PVG", to="上海浦东", price=500.0, carrier="MU"):
    return {"kind": "flight", "flight_no": no, "from": "沈阳桃仙", "to": to,
            "from_code": "SHE", "to_code": to_code, "start": dep, "arrive": arr,
            "total_price": price, "carrier": carrier, "airline": "中国东方航空股份有限公司"}


def _bundle(train_legs=(), airports=("SHA",)):
    return {"plans": [],
            "train_pool": {"SHA": list(train_legs)},
            "hub_airports": {"SHA": set(airports)}}


def _cfg(**over):
    cfg = {"air_rail": {"api_key": "test", "hide_non_official_carrier": True,
                        "max_wait": 720, "supplement_pvg_buffer": 120,
                        "supplement_cross_city_buffer": 90,
                        "supplement_same_hub_buffer": 45,
                        "supplement_max_flights_per_hub": 10}}
    cfg["air_rail"].update(over)
    return cfg


class SupplementTests(unittest.TestCase):
    def test_pairs_pvg_flight_with_upstream_train_when_buffer_met(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        flights = [_flight("MU5602", "2026-12-15 09:15", "2026-12-15 11:40")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(_cfg(), Requirement(from_station="沈阳", to_station="台州"),
                                          "2026-12-15", _bundle([leg]))
        self.assertEqual(len(plans), 1)
        plan = plans[0]
        self.assertEqual(plan["kind"], "air_rail_supplement")
        self.assertTrue(plan["synthetic"])
        self.assertEqual(plan["waits"], [340])
        self.assertEqual(plan["buffer_minutes"], 120)
        self.assertEqual([l["code"] for l in plan["legs"]], ["MU5602", "G7585"])
        self.assertEqual(plan["total_price"], 500.0)

    def test_buffer_boundary_equal_passes_one_minute_short_fails(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        exact = [_flight("MU1", "2026-12-15 13:00", "2026-12-15 15:20")]   # 120 分钟
        short = [_flight("MU2", "2026-12-15 13:00", "2026-12-15 15:21")]   # 119 分钟
        with patch("air_rail_supplement.fetch_city_flights", return_value=exact):
            self.assertEqual(len(find_supplement_plans(_cfg(), Requirement(), "2026-12-15",
                                                       _bundle([leg]))), 1)
        with patch("air_rail_supplement.fetch_city_flights", return_value=short):
            self.assertEqual(find_supplement_plans(_cfg(), Requirement(), "2026-12-15",
                                                   _bundle([leg])), [])

    def test_overnight_train_counts_as_next_day(self):
        leg = _train("K1", "2026-12-16 06:00", "2026-12-16 12:00")
        flights = [_flight("MU3", "2026-12-15 23:00", "2026-12-16 00:30")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(_cfg(), Requirement(), "2026-12-15", _bundle([leg]))
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["waits"], [330])

    def test_ignores_airports_upstream_already_used(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        flights = [_flight("MU5682", "2026-12-15 13:00", "2026-12-15 15:45", to_code="SHA",
                           to="上海虹桥机场")]
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(_cfg(), Requirement(), "2026-12-15", _bundle([leg]))
        self.assertEqual(plans, [])

    def test_string_buffer_from_console_is_accepted(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        flights = [_flight("MU1", "2026-12-15 13:00", "2026-12-15 15:20")]
        cfg = _cfg(supplement_pvg_buffer="120")
        with patch("air_rail_supplement.fetch_city_flights", return_value=flights):
            plans = find_supplement_plans(cfg, Requirement(), "2026-12-15", _bundle([leg]))
        self.assertEqual(plans[0]["buffer_minutes"], 120)
        self.assertEqual(buffer_minutes_for(flights[0], leg, cfg["air_rail"]), 120)

    def test_never_queries_12306(self):
        leg = _train("G7585", "2026-12-15 17:20", "2026-12-15 20:10")
        with patch("air_rail_supplement.fetch_city_flights", return_value=[]), \
                patch("query.QueryClient", side_effect=AssertionError("不应查询 12306")):
            find_supplement_plans(_cfg(), Requirement(), "2026-12-15", _bundle([leg]))

    def test_city_without_train_legs_is_skipped(self):
        with patch("air_rail_supplement.fetch_city_flights") as fetch:
            plans = find_supplement_plans(_cfg(), Requirement(), "2026-12-15",
                                          {"plans": [], "train_pool": {}, "hub_airports": {}})
        self.assertEqual(plans, [])
        fetch.assert_not_called()
```

- [ ] **Step 2: 运行确认失败**

Run: `python -m unittest test_air_rail_supplement -v`
Expected: FAIL，`ModuleNotFoundError: No module named 'air_rail_supplement'`

- [ ] **Step 3: 实现** — 新建 `air_rail_supplement.py`：

```python
# -*- coding: utf-8 -*-
"""枢纽机场补齐：用新查的航班与上游已有车次段自建空铁组合。

不查询 12306，不冒充官方联程产品，只作为「自建组合」参考。
"""
import datetime
import logging

from air_rail import _carrier_whitelist, _parse_dt, resolve_city_code
from carriers import carrier_label, is_official_carrier
from flights import fetch_city_flights

log = logging.getLogger("ticket12306.air_rail_supplement")

DEFAULT_SAME_HUB_BUFFER = 45
DEFAULT_CROSS_CITY_BUFFER = 90
DEFAULT_PVG_BUFFER = 120
DEFAULT_MAX_FLIGHTS = 10


def _minutes(value, default):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _airport_key(flight):
    return str(flight.get("to_code") or "").upper()


def buffer_minutes_for(flight, train_leg, air_cfg):
    """机场到车站的接驳缓冲：同名枢纽 > 浦东 > 同城跨点。"""
    airport = str(flight.get("to") or "").replace("国际机场", "").replace("机场", "")
    station = str(train_leg.get("from") or "").replace("站", "")
    if airport and station and (airport == station or station.startswith(airport)):
        return _minutes(air_cfg.get("supplement_same_hub_buffer"), DEFAULT_SAME_HUB_BUFFER)
    if _airport_key(flight) == "PVG" or "浦东" in str(flight.get("to") or ""):
        return _minutes(air_cfg.get("supplement_pvg_buffer"), DEFAULT_PVG_BUFFER)
    return _minutes(air_cfg.get("supplement_cross_city_buffer"), DEFAULT_CROSS_CITY_BUFFER)


def _wait_minutes(flight, train_leg):
    arrive = _parse_dt(flight["arrive"], flight["arrive"][:10])
    depart = _parse_dt(train_leg["start_text"], train_leg["start_text"][:10])
    if not arrive or not depart:
        return None
    while depart < arrive:
        depart += datetime.timedelta(days=1)
    return int((depart - arrive).total_seconds() // 60)


def find_supplement_plans(cfg, req, date, bundle):
    air_cfg = cfg.get("air_rail", {})
    max_wait = _minutes(air_cfg.get("max_wait"), 720)
    limit = _minutes(air_cfg.get("supplement_max_flights_per_hub"), DEFAULT_MAX_FLIGHTS)
    whitelist = _carrier_whitelist(air_cfg)
    hide_non_official = air_cfg.get("hide_non_official_carrier", True)
    train_pool = bundle.get("train_pool") or {}
    used_airports = {city: {str(code).upper() for code in codes}
                     for city, codes in (bundle.get("hub_airports") or {}).items()}
    plans = []
    for city, train_legs in train_pool.items():
        if not train_legs:
            continue
        try:
            flights = fetch_city_flights(cfg, date, req.from_station, city,
                                         want_price=bool(air_cfg.get("supplement_flight_price", True)))
        except Exception as exc:
            log.warning("枢纽 %s 航班查询失败，跳过补齐: %s", city, exc)
            continue
        candidates = [f for f in flights
                      if _airport_key(f) and _airport_key(f) not in used_airports.get(city, set())]
        kept = 0
        for flight in candidates:
            if kept and kept >= limit:
                break
            for train_leg in train_legs:
                wait = _wait_minutes(flight, train_leg)
                buffer = buffer_minutes_for(flight, train_leg, air_cfg)
                if wait is None or wait < buffer or wait > max_wait:
                    continue
                carrier = str(flight.get("carrier") or "")
                official = is_official_carrier(carrier, whitelist)
                if not official and hide_non_official:
                    continue
                plans.append(_build_plan(flight, train_leg, wait, buffer, city,
                                         official, date))
                kept += 1
                break
    log.info("枢纽补齐：城市 %d 个，产出 %d 个自建组合", len(train_pool), len(plans))
    return plans


def _build_plan(flight, train_leg, wait, buffer, city, official, date):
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
        "synthetic": True, "reused_train_leg": True,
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
```

- [ ] **Step 4: 跑测试**

Run: `python -m unittest test_air_rail_supplement -v` 然后 `python -m unittest discover -p "test_*.py"`
Expected: 全通过

- [ ] **Step 5: 提交**

```bash
git add air_rail_supplement.py test_air_rail_supplement.py
git commit -m "feat: 新增枢纽机场补齐配对引擎（不查 12306、不参与排名）"
```

---

## Task 4: 接入查询任务与控制台配置

**Files:**
- Modify: `server.py`（`run_query_job` 182 行起、`api_status` 370 行、`api_save_config` 494 行）
- Test: `test_options.py`

**Interfaces:**
- Consumes: `find_air_rail_bundle`（Task 1）、`find_supplement_plans`（Task 3）
- Produces: job 结果新增 `air_rail_supplement: list`、`air_rail_supplement_error: str|None`；`/api/status` 新增 `air_rail.supplement_hubs`（bool）、`air_rail.supplement_pvg_buffer`（int）；`/api/save_config` 接受 `supplement_hubs`、`supplement_pvg_buffer`

- [ ] **Step 1: 写失败测试** — 在 `test_options.py` 加：

```python
    def test_air_status_exposes_supplement_settings(self):
        cfg = {"air_rail": {"supplement_hubs": True, "supplement_pvg_buffer": 135}}
        air = server._air_status(cfg)  # 见 Step 3 新增的纯函数
        self.assertTrue(air["supplement_hubs"])
        self.assertEqual(air["supplement_pvg_buffer"], 135)

    def test_supplement_settings_saved_as_int(self):
        cfg = {"air_rail": {}}
        server._apply_supplement_settings(cfg["air_rail"], {"supplement_hubs": True,
                                                           "supplement_pvg_buffer": "150"})
        self.assertTrue(cfg["air_rail"]["supplement_hubs"])
        self.assertEqual(cfg["air_rail"]["supplement_pvg_buffer"], 150)
```

- [ ] **Step 2: 运行确认失败**

Run: `python -m unittest test_options -v`
Expected: FAIL，`AttributeError: module 'server' has no attribute '_air_status'`

- [ ] **Step 3: 实现**
1. `server.py` 增加两个纯函数，`api_status`/`api_save_config` 都调用它们：

```python
def _air_status(cfg):
    air = cfg.get("air_rail", {})
    return {"supplement_hubs": bool(air.get("supplement_hubs")),
            "supplement_pvg_buffer": int(air.get("supplement_pvg_buffer") or 120)}


def _apply_supplement_settings(air, body):
    if "supplement_hubs" in body:
        air["supplement_hubs"] = bool(body.get("supplement_hubs"))
    if str(body.get("supplement_pvg_buffer") or "").strip():
        try:
            air["supplement_pvg_buffer"] = int(float(body["supplement_pvg_buffer"]))
        except (TypeError, ValueError):
            pass
    return air
```

2. `api_status` 的 `air_rail` 字典里并入 `**_air_status(cfg)`；`api_save_config` 在 `cfg["air_rail"] = air` 之前调用 `_apply_supplement_settings(air, body)`。
3. `run_query_job` 里空铁分支改为拿 bundle：

```python
                if allow_air_rail:
                    from air_rail import find_air_rail_bundle
                    air_future = reference_pool.submit(find_air_rail_bundle, cfg, req, date)
```
在收集 `air_plans = air_future.result()` 处改成 `air_bundle = air_future.result()`、`air_plans = air_bundle["plans"]`；随后（同一 try 内、air 结果处理完之后）追加：

```python
        if allow_air_rail and cfg.get("air_rail", {}).get("supplement_hubs"):
            try:
                from air_rail_supplement import find_supplement_plans
                supplement_results = find_supplement_plans(cfg, req, date, air_bundle)
            except Exception as exc:
                supplement_results, air_rail_supplement_error = [], str(exc)
```

4. `JOBS[job_id].update(...)` 增加 `air_rail_supplement=supplement_results`、`air_rail_supplement_error=air_rail_supplement_error`；末尾日志追加「自建组合 %d」。

- [ ] **Step 4: 跑测试**

Run: `python -m unittest test_options -v` 然后 `python -m unittest discover -p "test_*.py"`
Expected: 全通过

- [ ] **Step 5: 提交**

```bash
git add server.py test_options.py
git commit -m "feat: 查询任务接入枢纽补齐并暴露控制台配置"
```

---

## Task 5: 控制台界面与文档

**Files:**
- Modify: `static/index.html`、`config.yaml.example`、`README.md`、`docs/design-air-rail-hub-supplement.md`（状态改为已批准并记录决策）

**Interfaces:**
- Consumes: `/api/status` 的 `air_rail.supplement_hubs`/`supplement_pvg_buffer`、`/api/save_config` 的同名字段、job 结果的 `air_rail_supplement`

- [ ] **Step 1: 配置样例与 README**
1. `config.yaml.example` 的 `air_rail` 段加：

```yaml
  supplement_hubs: false            # 枢纽机场补齐（自建组合，非 12306 联程）：默认关
  supplement_flight_price: true     # 补齐时是否查航班报价（每城 +25 积分）
  supplement_max_flights_per_hub: 10
  supplement_pvg_buffer: 120        # 浦东机场到车站的接驳缓冲（分钟），控制台可改
  supplement_cross_city_buffer: 90
  supplement_same_hub_buffer: 45
  supplement_refresh_seconds: 900   # 航班结果缓存秒数，等同补齐刷新间隔
```

2. `README.md` 的「第三方空铁参考」之后新增小节「自建组合（枢纽机场补齐）」，写明：用途（补上游没用到的机场，如浦东）、不查 12306、不参与排名、不通知、成本（每城 50+25 积分，900 秒缓存）、卡片标注文案。

- [ ] **Step 2: 状态接口回填**
在 `index.html` 里，加载 `/api/status` 后把 `air.supplement_hubs` 勾到开关、`air.supplement_pvg_buffer` 填进输入框；保存时把两个字段并入提交体。

- [ ] **Step 3: 结果渲染**
新增 `renderSupplement()`：读取 job 结果 `air_rail_supplement`，空数组则整块隐藏；区块标题「自建组合 · 非 12306 联程产品」，每张卡片显示 `航班号 落地机场 → 上车站在 发车时刻`、接驳分钟数、等待时长、参考价（`total_price` 为 null 时显示「价格需下单前复核」）、以及承运人标签；卡片底部固定一行「车次沿用上游，未补全；请到 12306 App 核对是否为同一联程产品」。

- [ ] **Step 4: 人工验收**
启动 `python server.py`，在控制台勾选补齐、填 120，查沈阳→台州，确认：开关关闭时无额外调用；打开后出现「自建组合」区块；金额与接驳分钟数显示正确；卡片不进空铁排名。

- [ ] **Step 5: 提交**

```bash
git add static/index.html config.yaml.example README.md docs/design-air-rail-hub-supplement.md
git commit -m "feat: 控制台展示自建组合并支持调整浦东接驳缓冲"
```

---

## Task 6: 真接口验证（手动，产生费用）

- [ ] **Step 1:** 用 `supplement_hubs: true` 跑一次沈阳→台州 2026-12-15，记录：补齐城市数、产出条数、每城航班调用次数（应为 4 次）、12306 请求数（应为 0）。
- [ ] **Step 2:** 断言第二次查询命中缓存，航班调用次数为 0。
- [ ] **Step 3:** 核对产出的组合是否只落在浦东等「上游未使用机场」，且上海方向只有 G7585 一条车次。
- [ ] **Step 4:** 把实测数字（成本、条数、覆盖率上限）补进 `docs/design-air-rail-hub-supplement.md` 的「能力上限」小节。
