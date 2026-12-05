# 空铁/机票「12306 直连承运人」筛选 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在空铁组合与纯机票进入展示/通知前，按「与 12306 系统对接的航司」白名单硬过滤，并标注承运人与直连状态。

**Architecture:** 新增纯函数模块 `carriers.py` 承担承运人识别与白名单判定；`air_rail.py` 与 `flights.py` 各自在方案装配阶段附加 `carriers/official_carrier` 字段并按配置过滤；卡片与接口只做展示透出。全部逻辑本地完成，不新增任何网络请求。

**Tech Stack:** Python 3.12、requests、Flask、unittest（全部离线）。

**Spec:** `docs/design-air-rail-carrier-filter.md`

## Global Constraints

- 不新增网络请求，不修改 `QueryClient`、飞常准调用频率或重试策略。
- 不实现空铁自动下单、不反向工程 App 接口、不接验证码、不用代理池。
- 界面文案只写「12306 直连承运人」，禁止写「必然可售」「官方可售」。
- 白名单默认值：`MU FM CA CZ 9C 3U MF`，`OFFICIAL_AS_OF = "2025-12"`。
- 测试用 `unittest`，文件放在仓库根目录，命名 `test_*.py`，全程不联网。
- 运行测试：`.\.venv\Scripts\python.exe -m unittest <module> -v`

## Review Focus

- 航班号形如 `9C8701`、`3U8881`：两位前缀含数字，正则不能用纯字母。→ Task 1 测试覆盖。
- 航班号带空格/小写、承运人只能从中文名拿到：走别名表，不能抛异常。→ Task 1 测试覆盖。
- 承运人解析失败（第三方返回空串）：按 `unknown` 判非直连，不能默认放行。→ Task 2/3 测试覆盖。
- 配置写成 `official_carriers: null` 或字符串：回退默认白名单并记 warning，不能把全部方案滤空或全放行。→ Task 2 测试覆盖。
- 过滤后方案列表为空：上层要能区分「接口没方案」与「全被承运人过滤」，日志需分别可见。→ Task 2 步骤 3 的日志断言。

---

### Task 1: 承运人识别模块 `carriers.py`

**Files:**
- Create: `carriers.py`
- Test: `test_carriers.py`

**Interfaces:**
- Consumes: 无
- Produces:
  - `OFFICIAL_CARRIERS: dict[str, str]`（码 → 中文名，默认七家）
  - `OFFICIAL_AS_OF: str = "2025-12"`
  - `carrier_code(*texts: str) -> str`（返回大写两位码，失败返回 `""`）
  - `is_official_carrier(code: str, whitelist=None) -> bool`
  - `carrier_name(code: str) -> str`
  - `carrier_label(code: str) -> str`

- [ ] **Step 1: 写失败测试**

```python
# test_carriers.py
import unittest

from carriers import (OFFICIAL_AS_OF, carrier_code, carrier_label, carrier_name,
                      is_official_carrier)


class CarrierTests(unittest.TestCase):
    def test_code_from_flight_number_prefix(self):
        self.assertEqual(carrier_code("MU5101"), "MU")
        self.assertEqual(carrier_code("9C8701"), "9C")
        self.assertEqual(carrier_code("3U8881"), "3U")
        self.assertEqual(carrier_code("mu5101"), "MU")
        self.assertEqual(carrier_code("  GY7324 "), "GY")

    def test_code_from_chinese_airline_name(self):
        self.assertEqual(carrier_code("", "中国东方航空"), "MU")
        self.assertEqual(carrier_code("", "上航"), "FM")
        self.assertEqual(carrier_code("", "中国南方航空股份有限公司"), "CZ")

    def test_unknown_carrier_is_empty_not_guess(self):
        self.assertEqual(carrier_code("", "吉祥航空"), "")
        self.assertEqual(carrier_code("", ""), "")
        self.assertEqual(carrier_code("G1234"), "")

    def test_official_membership(self):
        self.assertTrue(is_official_carrier("MU"))
        self.assertTrue(is_official_carrier("FM"))
        self.assertFalse(is_official_carrier("GY"))
        self.assertFalse(is_official_carrier(""))

    def test_whitelist_override(self):
        self.assertTrue(is_official_carrier("HU", {"HU"}))
        self.assertFalse(is_official_carrier("MU", {"HU"}))

    def test_labels(self):
        self.assertEqual(carrier_name("MU"), "中国东方航空")
        self.assertEqual(carrier_label("MU"), "中国东方航空（12306 直连，2025-12 口径）")
        self.assertEqual(carrier_label("GY"), "GY（未接入 12306）")
        self.assertEqual(carrier_label(""), "承运人未知")
        self.assertEqual(OFFICIAL_AS_OF, "2025-12")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.\.venv\Scripts\python.exe -m unittest test_carriers -v`
Expected: FAIL，`ModuleNotFoundError: No module named 'carriers'`

- [ ] **Step 3: 实现 `carriers.py`**

正则用 `^([A-Z0-9]{2})\d`；中文名匹配先去空格并支持「股份有限公司」等后缀（用 `in` 判断别名键包含于输入，或输入包含别名键）；别名表至少覆盖：中国东方航空/东方航空/东航→MU，上海航空/上航→FM，中国国际航空/中国国航/国航→CA，中国南方航空/南方航空/南航→CZ，春秋航空/春秋→9C，四川航空/川航→3U，厦门航空/厦航→MF。`is_official_carrier` 的 `whitelist=None` 时用 `OFFICIAL_CARRIERS` 的键集合；入参为空串返回 False。

- [ ] **Step 4: 跑测试确认通过**

Run: `.\.venv\Scripts\python.exe -m unittest test_carriers -v`
Expected: PASS（6 个用例）

- [ ] **Step 5: 提交**

```bash
git add carriers.py test_carriers.py
git commit -m "feat: 识别航司代码并判定是否为12306直连承运人"
```

---

### Task 2: 空铁方案按承运人过滤

**Files:**
- Modify: `air_rail.py`（`_normalize_leg` 约 301 行加 `airline`；`find_air_rail_plans` 约 407 行过滤）
- Test: `test_air_rail_carrier.py`

**Interfaces:**
- Consumes: `carriers.carrier_code`、`carriers.is_official_carrier`、`carriers.carrier_label`
- Produces: `air_rail._plan_carriers(legs) -> tuple[list[str], bool]`（承运人列表、是否存在未知承运人）；方案字段 `carriers`、`official_carrier`、`carrier_labels`、`hidden_by_carrier`

- [ ] **Step 1: 写失败测试**

```python
# test_air_rail_carrier.py
import unittest
from unittest.mock import patch

from air_rail import _plan_carriers, find_air_rail_plans
from planner import Requirement


def payload(flight_no):
    return {"data": {"plans": [{
        "id": "p1",
        "flightInfo": {"fnum": flight_no, "depCityName": "北京", "arrCityName": "西安",
                       "depTime": "08:00", "arrTime": "10:00", "price": "500"},
        "trainInfo": {"trainNo": "G87", "fromStation": "西安北", "toStation": "成都东",
                      "startTime": "14:30", "arriveTime": "18:30", "price": "300"},
    }]}}


def query(cfg, flight_no="MU1234"):
    req = Requirement(from_station="北京", to_station="成都", seat_prefs=["二等座"])
    cfg = {"air_rail": {"api_key": "test", "min_transfer": 120, **cfg}}
    with patch("air_rail.VariflightClient") as client_class:
        client_class.return_value.query.return_value = payload(flight_no)
        return find_air_rail_plans(cfg, req, "2026-12-20")


class AirRailCarrierTests(unittest.TestCase):
    def test_plan_carriers_flags_unknown(self):
        legs = [{"kind": "flight", "code": "GY7324", "airline": ""},
                {"kind": "train", "code": "G87", "airline": ""}]
        self.assertEqual(_plan_carriers(legs), (["GY"], False))
        legs[0]["code"] = ""
        self.assertEqual(_plan_carriers(legs), ([], True))

    def test_non_official_hidden_by_default(self):
        self.assertEqual(query({}, flight_no="GY7324"), [])

    def test_non_official_kept_when_switch_off(self):
        plans = query({"hide_non_official_carrier": False}, flight_no="GY7324")
        self.assertEqual(len(plans), 1)
        self.assertFalse(plans[0]["official_carrier"])
        self.assertTrue(plans[0]["hidden_by_carrier"])

    def test_official_plan_is_labelled(self):
        plans = query({})
        self.assertEqual(len(plans), 1)
        self.assertTrue(plans[0]["official_carrier"])
        self.assertEqual(plans[0]["carriers"], ["MU"])
        self.assertEqual(plans[0]["carrier_labels"],
                         ["中国东方航空（12306 直连，2025-12 口径）"])
        self.assertNotIn("hidden_by_carrier", plans[0])

    def test_whitelist_config_override(self):
        self.assertEqual(query({"official_carriers": ["GY"]}), [])
        self.assertEqual(len(query({"official_carriers": ["GY"]}, flight_no="GY7324")), 1)

    def test_invalid_whitelist_falls_back_to_default(self):
        self.assertEqual(len(query({"official_carriers": None})), 1)
        self.assertEqual(len(query({"official_carriers": "MU"})), 1)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.\.venv\Scripts\python.exe -m unittest test_air_rail_carrier -v`
Expected: FAIL，`ImportError: cannot import name '_plan_carriers'`

- [ ] **Step 3: 实现**

`_normalize_leg` 返回值增加 `"airline": str(_value(segment, "FlightCompany", "airline", "airlineName") or "")`。`_plan_carriers(legs)` 遍历 `kind == "flight"` 的段，调 `carrier_code(leg["code"], leg.get("airline", ""))`，去重保序；任一航班段拿不到码则返回 `(列表, True)`。`find_air_rail_plans` 在 `plans.append(plan)` 之前计算并写入 `plan["carriers"/"official_carrier"/"carrier_labels"]`；白名单取 `air_cfg.get("official_carriers")` 且必须是 `list`，否则回退默认并 `log.warning`；`hide = air_cfg.get("hide_non_official_carrier", True)`；`hide` 为真且 `not official_carrier` 时不 append。最终日志额外输出两个计数：`白名单过滤丢弃 %d`、`最终 %d`。

- [ ] **Step 4: 跑测试确认通过**

Run: `.\.venv\Scripts\python.exe -m unittest test_air_rail_carrier test_air_rail -v`
Expected: PASS（新旧用例全绿）

- [ ] **Step 5: 提交**

```bash
git add air_rail.py test_air_rail_carrier.py
git commit -m "feat: 空铁方案按12306直连承运人过滤"
```

---

### Task 3: 纯机票按同一白名单过滤

**Files:**
- Modify: `flights.py`（`_normalize_flight` 约 50 行加 `carrier`；`find_flight_plans` 约 118 行过滤）
- Test: `test_flights_carrier.py`

**Interfaces:**
- Consumes: Task 1 的 `carrier_code` / `is_official_carrier` / `carrier_label`
- Produces: 航班方案字段 `carrier: str`、`official_carrier: bool`、`carrier_label: str`、`hidden_by_carrier: bool`（仅保留模式）

- [ ] **Step 1: 写失败测试**

```python
# test_flights_carrier.py
import unittest
from unittest.mock import patch

from flights import find_flight_plans
from planner import Requirement


def rows(flight_no):
    schedule = {"data": [{
        "flightNo": flight_no, "FlightCompany": "中国东方航空",
        "departureDateTime": "2026-12-20 08:00", "arrivalDateTime": "2026-12-20 10:00",
        "FlightDepcode": "BJS", "FlightArrcode": "CTU", "StopFlag": "0",
    }]}
    price = {"data": [{"flightno": flight_no, "cabinList": [
        {"cabinclass": 1, "price": 500, "seatnum": "9", "classname": "经济舱"}]}]}
    return schedule, price


def query(cfg, flight_no="MU5101"):
    schedule, price = rows(flight_no)
    req = Requirement(from_station="北京", to_station="成都", seat_prefs=["二等座"])
    cfg = {"air_rail": {"api_key": "test", "from_code": "BJS", "to_code": "CTU", **cfg}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def call_tool(self, name, arguments):
            return schedule if name == "searchFlightsByDepArr" else price

    with patch("flights.VariflightClient", FakeClient):
        return find_flight_plans(cfg, req, "2026-12-20")


class FlightCarrierTests(unittest.TestCase):
    def test_official_carrier_plan_kept(self):
        plans = query({})
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["carrier"], "MU")
        self.assertTrue(plans[0]["official_carrier"])

    def test_non_official_hidden(self):
        self.assertEqual(query({}, flight_no="GY7324"), [])

    def test_non_official_kept_with_flag(self):
        plans = query({"hide_non_official_carrier": False}, flight_no="GY7324")
        self.assertEqual(len(plans), 1)
        self.assertTrue(plans[0]["hidden_by_carrier"])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.\.venv\Scripts\python.exe -m unittest test_flights_carrier -v`
Expected: FAIL，`KeyError: 'carrier'` 或断言失败

- [ ] **Step 3: 实现**

`_normalize_flight` 返回字典增加 `"carrier": carrier_code(code, _value(raw, "FlightCompany", "airline", "airlineName") or "")`。`find_flight_plans` 在 `plans.append(plan)` 前设 `plan["official_carrier"] = is_official_carrier(plan["carrier"], whitelist)`、`plan["carrier_label"] = carrier_label(plan["carrier"])`，并按与 Task 2 相同的白名单解析逻辑（列表校验 + warning 回退）与 `hide_non_official_carrier` 决定是否 append；保留时置 `hidden_by_carrier=True`。日志追加丢弃计数。

- [ ] **Step 4: 跑测试确认通过**

Run: `.\.venv\Scripts\python.exe -m unittest test_flights_carrier test_flights -v`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add flights.py test_flights_carrier.py
git commit -m "feat: 纯机票按12306直连承运人过滤"
```

---

### Task 4: 卡片与接口透出承运人

**Files:**
- Modify: `grab.py`（`_format_air_rail_card` 约 131 行、`_format_flight_card` 约 190 行）
- Modify: `server.py`（`run_query_job` 中 `for plan in air_plans` 约 239 行、`for plan in flight_plans` 约 248 行）
- Test: `test_grab.py`（追加用例）

**Interfaces:**
- Consumes: 方案字段 `carrier_labels`、`carrier_label`、`official_carrier`、`hidden_by_carrier`
- Produces: 卡片文本新增「承运人：…」行；接口返回同时带上述字段

- [ ] **Step 1: 写失败测试（追加到 `test_grab.py`）**

```python
def test_air_rail_card_shows_carrier_line(self):
    from grab import _format_air_rail_card
    option = {"score": 80, "plan": {
        "id": "p1", "from": "北京", "to": "成都", "start": "2026-12-20 08:00",
        "arrive": "2026-12-20 18:30", "total": 630, "waits": [270],
        "total_price": 800, "official_carrier": True,
        "carriers": ["MU"], "carrier_labels": ["中国东方航空（12306 直连，2025-12 口径）"],
        "legs": [
            {"kind": "flight", "code": "MU1234", "from": "北京首都", "to": "西安咸阳",
             "start_text": "2026-12-20 08:00", "arrive_text": "2026-12-20 10:00"},
            {"kind": "train", "code": "G87", "from": "西安北", "to": "成都东",
             "start_text": "2026-12-20 14:30", "arrive_text": "2026-12-20 18:30"},
        ]}}
    text = _format_air_rail_card(option, "2026-12-20", {"notify": {}, "passengers": []})
    self.assertIn("承运人：中国东方航空（12306 直连，2025-12 口径）", text)
    self.assertIn("12306 直连承运人，不代表该组合必然可售", text)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.\.venv\Scripts\python.exe -m unittest test_grab -v`
Expected: FAIL，断言不成立（卡片无承运人行）

- [ ] **Step 3: 实现**

`_format_air_rail_card`：在「数据性质」之后插入两行——`承运人：{"、".join(plan.get("carrier_labels") or ["承运人未知"])}` 与固定文案 `12306 直连承运人，不代表该组合必然可售；仍需在 App 内核对同一联程订单`。原「未核验铁路 12306 是否可售」改为 `组合可售性未核验，下单前须在 12306 App 核对`。`_format_flight_card`：在评分行后插入 `承运人：{plan.get("carrier_label") or "承运人未知"}`。`server.py` 两处循环补 `plan["carrier_labels"]`（空铁）与 `plan["carrier_label"]`（机票）字段，其它字段已在 Task 2/3 写入。

- [ ] **Step 4: 跑测试确认通过**

Run: `.\.venv\Scripts\python.exe -m unittest test_grab test_options -v`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add grab.py server.py test_grab.py
git commit -m "feat: 通知卡片与控制台透出12306直连承运人"
```

---

### Task 5: 配置示例与文档

**Files:**
- Modify: `config.yaml.example`（`air_rail` 段）
- Modify: `README.md`（空铁小节 + 测试命令）
- Test: 无新增测试；用 grep 与全量测试验证

**Interfaces:**
- Consumes: Task 2/3 的配置键
- Produces: 文档与示例配置

- [ ] **Step 1: 更新 `config.yaml.example`**

在 `air_rail` 段末尾加：

```yaml
  official_carriers: []            # 12306 直连承运人白名单；空表示用内置默认（MU FM CA CZ 9C 3U MF）
  hide_non_official_carrier: true  # 非白名单承运人方案默认丢弃；false 时保留并标红
```

- [ ] **Step 2: 更新 README**

空铁小节补一段：白名单来源（2024-07 国铁集团、2025-12 民航局口径，六家 + 上航待确认）、「必要条件非充分条件」的边界、`hide_non_official_carrier` 开关、**空铁不支持脚本下单**（App 内成交）。第 295 行测试命令追加 `test_carriers.py test_air_rail_carrier.py test_flights_carrier.py`。

- [ ] **Step 3: 验证文档与代码一致**

Run: `grep -n "official_carriers\|hide_non_official_carrier" config.yaml.example README.md air_rail.py flights.py`
Expected: 四处配置键名一致，无拼写差异

- [ ] **Step 4: 跑全量离线测试**

Run: `.\.venv\Scripts\python.exe -m unittest test_auth test_query test_air_rail test_air_rail_carrier test_carriers test_flights test_flights_carrier test_transfer test_grab test_contacts test_options -v`
Expected: 全部 PASS

- [ ] **Step 5: 提交**

```bash
git add config.yaml.example README.md
git commit -m "docs: 说明12306直连承运人白名单与筛选开关"
```
