# -*- coding: utf-8 -*-
"""生成 README 演示截图。只提供模拟 API，不读取 config.yaml 或登录态。"""
import functools
import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
IMAGES = ROOT / "docs" / "images"

STATUS = {
    "logged_in": True,
    "login_running": False,
    "grabbing": False,
    "contacts": ["演示乘客甲", "演示乘客乙"],
    "passengers": ["演示乘客甲"],
    "trip": {
        "from": "演示出发站", "to": "演示到达站", "dates": ["2027-01-15"],
        "budget": 1000, "prefer_time": "上午", "allow_transfer": True,
        "min_transfer": 40, "cross_min_transfer": 90, "max_wait": 180,
    },
    "schedule": {"enabled": True, "sale_time": "2027-01-10 08:00"},
    "standby": {"enabled": False, "deadline": ""},
    "grab_modes": {"direct": True, "transfer": True, "air_rail": False, "flight": False},
    "ignored_count": 1,
    "air_rail": {
        "enabled": True, "flight_enabled": True, "has_key": True, "min_transfer": 150,
        "from_code": "DMO", "to_code": "DMO",
    },
}

JOB = {
    "status": "done",
    "results": [{
        "option_id": "aaaaaaaaaaaaaaaaaaaa", "code": "TEST01",
        "from": "演示出发站", "to": "演示到达站", "start": "08:00", "arrive": "12:30",
        "duration": "04:30", "seats": {"二等座": {"available": True, "num": 8}},
        "score": 91.2, "reasons": ["演示数据", "席别：二等座", "耗时 04:30"],
        "prices": {"二等座": 300},
    }],
    "transfers": [{
        "option_id": "bbbbbbbbbbbbbbbbbbbb", "hub": "演示换乘站", "wait": 65,
        "same_station": True, "total": 390, "total_price": 260, "score": 86.5,
        "leg1": {"code": "TEST11", "from": "演示出发站", "to": "演示换乘站",
                 "start": "08:10", "arrive": "10:20", "duration": "02:10", "seat": "二等座"},
        "leg2": {"code": "TEST12", "from": "演示换乘站", "to": "演示到达站",
                 "start": "11:25", "arrive": "14:40", "duration": "03:15", "seat": "二等座"},
    }],
    "transfer_total": 4,
    "air_rail": [{
        "option_id": "cccccccccccccccccccc", "id": "demo-only",
        "from": "演示出发城市", "to": "演示到达城市",
        "start": "2027-01-15 08:00", "arrive": "2027-01-15 15:30",
        "total": 450, "total_price": 800, "reference_score": 76.2,
        "data_source": "模拟第三方数据", "verified_12306": False, "waits": [210],
        "legs": [
            {"kind": "flight", "code": "DEMO001", "from": "演示机场 A",
             "to": "演示机场 B", "start_text": "2027-01-15 08:00", "arrive_text": "2027-01-15 10:00", "seat": "演示舱位"},
            {"kind": "train", "code": "TEST21", "from": "演示火车站 B",
             "to": "演示到达站", "start_text": "2027-01-15 13:30", "arrive_text": "2027-01-15 15:30", "seat": "二等座"},
        ],
    }],
    "air_rail_error": None,
    "flights": [{
        "option_id": "dddddddddddddddddddd", "flight_no": "DEMO101", "airline": "演示航空",
        "from": "演示机场 A", "to": "演示到达机场", "from_code": "DMA", "to_code": "DMB",
        "start": "2027-01-15 09:00", "arrive": "2027-01-15 11:10", "total": 130,
        "base_price": 500, "tax": 50, "oil_fee": 100, "total_price": 650,
        "cabin": "演示经济舱", "cabin_code": "D", "seat_num": 5,
        "reference_available": True, "reference_score": 89.5, "stop": False,
    }],
    "flight_error": None,
    "transfer_budget_filtered": 0,
    "transfer_min_price": None,
}


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def fulfill(route, payload):
    route.fulfill(status=200, content_type="application/json; charset=utf-8",
                  body=json.dumps(payload, ensure_ascii=False))


def main():
    IMAGES.mkdir(parents=True, exist_ok=True)
    handler = functools.partial(QuietHandler, directory=str(STATIC))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    browser = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1100},
                                    device_scale_factor=1)
            errors = []
            page.on("console", lambda msg: errors.append("console: " + msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda exc: errors.append("pageerror: " + str(exc)))
            page.on("response", lambda response: errors.append(f"HTTP {response.status}: {response.url}")
                    if response.status >= 400 else None)
            page.route("**/api/status", lambda route: fulfill(route, STATUS))
            page.route("**/api/logs?**", lambda route: fulfill(route, {
                "lines": [{"seq": 1, "text": "演示数据：查询完成；未访问真实账号"}],
                "next": 1,
            }))
            page.route("**/api/query", lambda route: fulfill(route, {"job_id": "demo"}))
            page.route("**/api/job/demo", lambda route: fulfill(route, JOB))
            page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="networkidle")
            page.check("#transferEnabled")
            page.check("#airRailEnabled")
            page.check("#flightEnabled")
            page.click("#queryBtn")
            page.wait_for_function("document.querySelectorAll('#results .train').length === 4")
            page.wait_for_timeout(300)
            # 控制台默认左右分栏各自滚动、整页不滚动；截图要整页高度，先临时解除固定高度。
            page.add_style_tag(content="""
                body { display: block; height: auto; }
                .layout { overflow: visible; height: auto; }
                .layout > .stack { overflow: visible; }
            """)
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(100)
            page.screenshot(path=str(IMAGES / "01-console-demo.png"), full_page=True)
            page.locator("#results").screenshot(path=str(IMAGES / "02-results-demo.png"))
            page.uncheck("#airRailEnabled")
            assert page.locator("#airRailFields").is_visible()
            assert page.locator("#airRailOnlyFields").is_hidden()
            assert page.locator("#flightQueryNotice").is_visible()
            page.check("#airRailEnabled")
            assert not errors, "\n".join(errors)
            resources = page.evaluate("performance.getEntriesByType('resource').length")
            print(f"已生成 2 张纯模拟演示截图；浏览器零错误，资源请求 {resources} 个")
    finally:
        # sync_playwright 的上下文会关闭浏览器；不要重复 close。
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


if __name__ == "__main__":
    main()
