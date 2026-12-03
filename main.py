# -*- coding: utf-8 -*-
"""12306 抢票助手入口。

用法：
  python main.py once                      按 config.yaml 查询并推荐方案
  python main.py ask "12月15日北京到上海，预算600以内，二等座优先，尽量上午走"
  python main.py login                     扫码登录并保存登录态
  python main.py grab                      按 config.yaml 持续抢票（支持春运预约模式）
"""
import datetime
import logging
import os
import sys

import yaml

from planner import Requirement, filter_and_score, parse_text, parse_with_llm
from query import QueryClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ticket12306")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_config():
    with open(os.path.join(BASE_DIR, "config.yaml"), "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def requirement_from_config(cfg):
    trip = cfg["trip"]
    req = Requirement(
        from_station=trip["from"], to_station=trip["to"],
        seat_prefs=trip.get("seat_prefs") or ["二等座"],
        budget=float(trip.get("budget") or 0),
        depart_after=trip.get("depart_after") or "",
        depart_before=trip.get("depart_before") or "",
        prefer_time=trip.get("prefer_time") or "",
        train_codes=trip.get("train_codes") or [],
        exclude_codes=trip.get("exclude_codes") or [],
        max_duration=int(trip.get("max_duration") or 0),
    )
    return req


def resolve_date(date_str):
    """处理 __REL__:M-D 相对日期（结合当前年份，取最近的未来日期）。"""
    if not date_str.startswith("__REL__:"):
        return date_str
    m, d = date_str[8:].split("-")
    today = datetime.date.today()
    for year in (today.year, today.year + 1):
        candidate = datetime.date(year, int(m), int(d))
        if candidate >= today:
            return candidate.isoformat()
    raise ValueError("无法解析日期: " + date_str)


def run_once(cfg, req):
    client = QueryClient(min_interval=cfg["query"]["min_interval"],
                         max_interval=cfg["query"]["max_interval"])
    dates = [resolve_date(req.date)] if req.date else cfg["trip"]["dates"]
    for date in dates:
        log.info("查询 %s %s -> %s", date, req.from_station, req.to_station)
        trains = client.query(date, req.from_station, req.to_station)
        # 并行查询票价（带缓存，只查前 15 个候选，避免过多请求）
        candidates = [t for t in trains if any(t.has_seat(s) for s in req.seat_prefs)][:15]
        prices_cache = client.query_prices(candidates, max_workers=5)
        ranked = filter_and_score(trains, req, prices_cache)
        if not ranked:
            print(f"\n{date}：无符合条件的方案（可能全部无票）")
            continue
        print(f"\n===== {date} 推荐方案（前 {min(5, len(ranked))} 个 / 共 {len(ranked)} 个符合条件）=====")
        for i, (score, t, reasons) in enumerate(ranked[:5], 1):
            price_str = ""
            if t.code in prices_cache:
                ps = prices_cache[t.code]
                price_str = " 票价:" + ",".join(f"{k}¥{v}" for k, v in ps.items() if k in req.seat_prefs)
            print(f"{i}. [评分{score}] {t.summary()}{price_str}")
            print(f"   理由: {'; '.join(reasons)}")
    return ranked if dates else []


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd = sys.argv[1]
    cfg = load_config()
    req = requirement_from_config(cfg)

    if cmd == "ask":
        text = " ".join(sys.argv[2:])
        if cfg.get("llm", {}).get("api_key"):
            req = parse_with_llm(text, cfg["llm"], base=req)
        else:
            req = parse_text(text, base=req)
        log.info("解析结果: %s", req)
        run_once(cfg, req)
    elif cmd == "once":
        run_once(cfg, req)
    elif cmd == "login":
        from auth import ensure_login
        ensure_login()
        print("登录态已就绪")
    elif cmd == "grab":
        from grab import run_grab
        run_grab(cfg, req)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
