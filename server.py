# -*- coding: utf-8 -*-
"""12306 抢票助手 Web 控制台：Flask 后端，为本机前端提供 API。

启动：.venv/Scripts/python server.py [--host 127.0.0.1] [--port 7100]
仅监听本机回环地址，不对外暴露。
"""
import datetime
import json
import logging
import os
import sys
import threading
import time
import uuid
from logging.handlers import RotatingFileHandler

import yaml
from flask import Flask, jsonify, request, send_from_directory

from air_rail_supplement import _flag, _minutes
from auth import (keepalive, last_result, load_session, logout, qr_login,
                  restore_session, save_session_state)
from grab import _grab_modes, run_grab
from order import OrderClient
from planner import (Requirement, air_rail_option, direct_option, filter_and_score, flight_option,
                     option_identity, parse_text, parse_with_llm, rank_mixed_options, transfer_option)
from query import QueryClient, segment_key, validate_query_date

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.yaml")
LOG_FILE = os.path.join(BASE_DIR, "logs", "app.log")
# 主动保活间隔：不等 tk 过期就握手 passport，避免闲置数小时后被动掉线。
KEEPALIVE_SECONDS = int(os.environ.get("LOGIN_KEEPALIVE_SECONDS", "600"))

# ---------- 全局状态 ----------
STATE = {
    "grabbing": False,
    "grab_stop": None,       # threading.Event
    "grab_thread": None,
    "login_state": None,     # True/False/None(未知)
    "login_check_ts": 0.0,
    "login_last_reason": "",  # 最近一次保活结论，用于诊断而非凭猜测
    "login_ok_ts": 0.0,        # 最近一次确认登录有效的时间
    "login_running": False,
}
JOBS = {}                  # job_id -> {status, results, error, created}
LOG_LINES = []             # [(seq, text)]
LOG_LOCK = threading.Lock()
LOG_SEQ = 0

log = logging.getLogger("ticket12306.server")


class WebLogHandler(logging.Handler):
    def emit(self, record):
        global LOG_SEQ
        text = self.format(record)
        with LOG_LOCK:
            LOG_SEQ += 1
            LOG_LINES.append((LOG_SEQ, text))
            if len(LOG_LINES) > 2000:
                del LOG_LINES[:1000]


def setup_web_logging():
    """内存日志（页面实时看）+ 落盘日志（事后查“什么时候、因为什么掉的”）。"""
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # 屏蔽 HTTP 请求日志噪音
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handler = WebLogHandler()
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    added = [handler]
    root.addHandler(handler)
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        root.addHandler(stream)
        added.append(stream)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        file_handler = RotatingFileHandler(
            LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
        added.append(file_handler)
    except OSError as exc:
        log.warning("日志文件不可写，仅保留内存日志：%s", type(exc).__name__)
    return added


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)


def requirement_from_trip(trip):
    return Requirement(
        from_station=trip.get("from", ""), to_station=trip.get("to", ""),
        seat_prefs=trip.get("seat_prefs") or ["二等座"],
        budget=float(trip.get("budget") or 0),
        depart_after=trip.get("depart_after") or "",
        depart_before=trip.get("depart_before") or "",
        prefer_time=trip.get("prefer_time") or "",
        train_codes=trip.get("train_codes") or [],
        exclude_codes=trip.get("exclude_codes") or [],
        max_duration=int(trip.get("max_duration") or 0),
    )


def check_login_cached():
    if STATE["login_running"]:
        return STATE["login_state"]
    now = time.time()
    if now - STATE["login_check_ts"] > 30:
        session, STATE["login_state"] = restore_session()
        STATE["login_last_reason"] = last_result()["reason"]
        STATE["login_check_ts"] = now
        if STATE["login_state"] is True and session is not None:
            STATE["login_ok_ts"] = now
    return STATE["login_state"]


def keepalive_login():
    """保活一轮：主动换新 tk 并回写登录态，同时记录结论与上次成功时间。"""
    if STATE["grabbing"]:
        # 抢票线程自己在高频访问官网，不需要再叠一层续期，以免与下单请求抢 tk。
        return STATE["login_state"]
    session, _ = restore_session()
    now = time.time()
    if session is None:
        STATE.update(login_state=False,
                     login_last_reason=last_result()["reason"]
                     or "本地无可用登录态，需要重新扫码")
        STATE["login_check_ts"] = now
        log.warning("登录保活终止：%s", STATE["login_last_reason"])
        return False
    status, reason = keepalive(session)
    try:
        save_session_state(session)
    except Exception as exc:
        log.warning("保活后回写登录态失败：%s", type(exc).__name__)
    previous_ok = STATE.get("login_ok_ts") or 0.0
    STATE["login_state"] = status
    STATE["login_last_reason"] = reason
    STATE["login_check_ts"] = now
    if status is True:
        STATE["login_ok_ts"] = now
        log.info("登录保活成功：%s", reason)
    else:
        gap = "未知" if not previous_ok else f"{(now - previous_ok) / 3600:.1f}"
        log.warning("登录保活未成功：%s（距上次确认有效 %s 小时）", reason, gap)
    return status


def start_login_keepalive(interval=None, stop=None):
    """后台线程：定期主动续期，不依赖浏览器标签页是否打开。"""
    interval = KEEPALIVE_SECONDS if interval is None else interval
    stop = stop or threading.Event()

    def loop():
        log.info("登录保活线程启动，间隔 %s 秒", interval)
        while not stop.is_set():
            try:
                keepalive_login()
            except Exception as exc:
                log.warning("登录保活异常：%s", type(exc).__name__)
            if stop.is_set():
                break
            time.sleep(interval)

    thread = threading.Thread(target=loop, daemon=True, name="login-keepalive")
    thread.start()
    return thread


# ---------- 查询任务 ----------
def run_query_job(job_id, cfg, req, date, allow_transfer=False, allow_air_rail=False,
                  allow_flight=False):
    JOBS[job_id]["status"] = "running"
    reference_pool = None
    air_future, flight_future = None, None
    air_rail_error, flight_error = None, None
    air_bundle = None
    supplement_results, air_rail_supplement_error = [], None
    try:
        # 空铁与纯机票共享飞常准密钥，但各自独立查询、排序和报错。
        if allow_air_rail or allow_flight:
            from concurrent.futures import ThreadPoolExecutor
            has_key = bool(cfg.get("air_rail", {}).get("api_key"))
            reference_pool = ThreadPoolExecutor(max_workers=2)
            if allow_air_rail:
                if has_key:
                    from air_rail import find_air_rail_bundle
                    air_future = reference_pool.submit(find_air_rail_bundle, cfg, req, date)
                else:
                    air_rail_error = "未配置飞常准 API Key，本次未查询空铁"
            if allow_flight:
                if has_key:
                    from flights import find_flight_plans
                    flight_future = reference_pool.submit(find_flight_plans, cfg, req, date)
                else:
                    flight_error = "未配置飞常准 API Key，本次未查询机票"

        client = QueryClient(min_interval=cfg["query"]["min_interval"],
                             max_interval=cfg["query"]["max_interval"])
        log.info("查询 %s %s -> %s", date, req.from_station, req.to_station)
        trains = client.query(date, req.from_station, req.to_station, req.purpose)
        candidates = [t for t in trains if any(t.has_seat(s) for s in req.seat_prefs)][:15]
        prices_cache = client.query_prices(candidates, max_workers=5)
        ranked = filter_and_score(trains, req, prices_cache)
        reasons_by_code = {t.code: reasons for _, t, reasons in ranked}

        transfer_plans = []
        transfer_budget_filtered = 0
        transfer_min_price = None
        if allow_transfer:
            from transfer import find_transfer_plans
            min_transfer = int(cfg["trip"].get("min_transfer") or 40)
            cross_min_transfer = int(cfg["trip"].get("cross_min_transfer") or 90)
            max_wait = int(cfg["trip"].get("max_wait") or 180)
            log.info("开始计算中转方案（同站至少 %d，跨站至少 %d，最长等待 %d 分钟）...",
                     min_transfer, cross_min_transfer, max_wait)
            plans = find_transfer_plans(client, req, date, trains,
                                        min_transfer=min_transfer,
                                        cross_min_transfer=cross_min_transfer, max_wait=max_wait)
            legs = []
            for p in plans:
                legs.extend([p["leg1"], p["leg2"]])
            unique_legs = {segment_key(t): t for t in legs}
            leg_prices = client.query_prices(list(unique_legs.values()), max_workers=5, segmented=True)
            for p in plans:
                l1, l2 = p["leg1"], p["leg2"]
                price1 = leg_prices.get(segment_key(l1), {}).get(p["seat1"])
                price2 = leg_prices.get(segment_key(l2), {}).get(p["seat2"])
                if price1 is not None and price2 is not None:
                    p["total_price"] = price1 + price2
                    p["price1"], p["price2"] = price1, price2
                    if transfer_min_price is None:
                        transfer_min_price = p["total_price"]
                    else:
                        transfer_min_price = min(transfer_min_price, p["total_price"])
                else:
                    p["total_price"] = None
                if req.budget and p["total_price"] is not None and p["total_price"] > req.budget:
                    transfer_budget_filtered += 1
                    continue
                transfer_plans.append(p)
            if transfer_budget_filtered:
                log.info("%d 个中转方案超出预算 %.0f 元，最低合计 %.1f 元",
                         transfer_budget_filtered, req.budget, transfer_min_price)
            log.info("中转方案计算完成：%d 个", len(transfer_plans))

        air_plans, flight_plans = [], []
        if air_future:
            try:
                air_bundle = air_future.result()
                air_plans = air_bundle["plans"]
            except Exception as exc:
                air_rail_error = str(exc)
                log.warning("空铁查询失败: %s", exc)
        if flight_future:
            try:
                flight_plans = flight_future.result()
            except Exception as exc:
                flight_error = str(exc)
                log.warning("机票查询失败: %s", exc)
        if reference_pool:
            reference_pool.shutdown(wait=False)
        if air_future and not air_plans and not air_rail_error:
            air_min = int(cfg.get("air_rail", {}).get("min_transfer") or 150)
            air_rail_error = (
                f"接口已响应，但指定出发日没有符合当前时间、预算和衔接条件的方案"
                f"（最短衔接 {air_min} 分钟）；可调整条件后重试"
            )
        if flight_future and not flight_plans and not flight_error:
            flight_error = "指定日期和城市没有符合当前时间或预算的直飞航班；不含中转联程机票"

        # 自建组合只用上游车次段与新查航班：补齐失败只记原因，不改整次查询结果。
        if (allow_air_rail and air_bundle is not None
                and _flag(cfg.get("air_rail", {}).get("supplement_hubs"), False)):
            try:
                from air_rail_supplement import find_supplement_plans
                supplement_results = find_supplement_plans(cfg, req, date, air_bundle)
            except Exception as exc:
                supplement_results, air_rail_supplement_error = [], str(exc)
                log.warning("枢纽补齐失败，本次只返回上游结果: %s", exc)

        # 官方火车与第三方参考严格分开，不混合评分，不把报价当作可出票承诺。
        options = [direct_option(t, req, prices_cache) for _, t, _ in ranked]
        options += [transfer_option(p) for p in transfer_plans]
        ignored = set(cfg.get("ignored_options") or [])
        visible_options = []
        for option in options:
            option["option_id"] = option_identity(option, date)
            if option["option_id"] not in ignored:
                visible_options.append(option)
        options = visible_options
        rank_mixed_options(options, req)

        results, transfers, air_results, flight_results = [], [], [], []
        for option in options:
            if option["kind"] == "direct":
                t = option["train"]
                results.append({
                    "option_id": option["option_id"],
                    "code": t.code, "from": t.from_station, "to": t.to_station,
                    "start": t.start_time, "arrive": t.arrive_time, "duration": t.duration,
                    "seats": t.seats, "score": option["score"],
                    "reasons": reasons_by_code.get(t.code, []),
                    "prices": prices_cache.get(t.code, {}),
                })
            elif option["kind"] == "transfer":
                p = option["plan"]
                l1, l2 = p["leg1"], p["leg2"]
                transfers.append({
                    "option_id": option["option_id"],
                    "hub": p["hub"], "wait": p["wait"], "total": p["total"],
                    "same_station": p.get("same_station", True),
                    "total_price": p.get("total_price"), "score": option["score"],
                    "leg1": {"code": l1.code, "from": l1.from_station, "to": l1.to_station,
                             "start": l1.start_time, "arrive": l1.arrive_time,
                             "duration": l1.duration, "seat": p["seat1"], "price": p.get("price1")},
                    "leg2": {"code": l2.code, "from": l2.from_station, "to": l2.to_station,
                             "start": l2.start_time, "arrive": l2.arrive_time,
                             "duration": l2.duration, "seat": p["seat2"], "price": p.get("price2")},
                })
        for plan in air_plans:
            option = air_rail_option(plan)
            option_id = option_identity(option, date)
            if option_id in ignored:
                continue
            plan["option_id"] = option_id
            plan["reference_score"] = plan.get("score")
            plan["data_source"] = "飞常准 Tripmatch"
            plan["verified_12306"] = False
            air_results.append(plan)
        for plan in flight_plans:
            option_id = option_identity(flight_option(plan), date)
            if option_id in ignored:
                continue
            plan["option_id"] = option_id
            plan["reference_score"] = plan.get("score")
            plan["data_source"] = "飞常准 Tripmatch"
            flight_results.append(plan)
        JOBS[job_id].update(status="done", results=results, total=len(trains), transfers=transfers,
                            air_rail=air_results, air_rail_error=air_rail_error,
                            air_rail_supplement=supplement_results,
                            air_rail_supplement_error=air_rail_supplement_error,
                            flights=flight_results, flight_error=flight_error,
                            transfer_budget_filtered=transfer_budget_filtered,
                            transfer_min_price=transfer_min_price,
                            transfer_total=getattr(client, "last_transfer_total", len(transfer_plans)))
        log.info("查询完成：直达 %d，火车中转 %d（统一评分），空铁参考 %d，纯机票参考 %d，自建组合 %d",
                 len(results), len(transfers), len(air_results), len(flight_results),
                 len(supplement_results))
    except Exception as e:
        if reference_pool:
            reference_pool.shutdown(wait=False, cancel_futures=True)
        log.error("查询失败: %s", e)
        JOBS[job_id].update(status="error", error=str(e))


# ---------- Flask ----------
app = Flask(__name__, static_folder="static", static_url_path="/static")


@app.get("/")
def index():
    return send_from_directory(os.path.join(BASE_DIR, "static"), "index.html")


def _config_names(items):
    """兼容早期字符串配置；页面和通知只使用姓名。"""
    if not isinstance(items, list):
        return []
    names = [p.get("name", "") if isinstance(p, dict) else str(p) for p in items]
    return list(dict.fromkeys(name.strip() for name in names if name and name.strip()))


def _air_status(cfg):
    """控制台回填补齐开关与通用接驳缓冲；字符串 "false"、"150" 都要能读。"""
    air = cfg.get("air_rail", {})
    return {"supplement_hubs": _flag(air.get("supplement_hubs"), False),
            "supplement_buffer": _minutes(air.get("supplement_cross_city_buffer"), 90)}


def _apply_supplement_settings(air, body):
    """写入补齐开关与通用接驳缓冲，把开关与分钟数统一成 bool/int 后回存。"""
    if "supplement_hubs" in body:
        air["supplement_hubs"] = _flag(body.get("supplement_hubs"), False)
    for key in ("supplement_buffer", "supplement_cross_city_buffer"):
        if str(body.get(key) or "").strip():
            minutes = _minutes(body.get(key), None)
            if minutes is not None:
                air["supplement_cross_city_buffer"] = minutes
            break
    return air


@app.get("/api/status")
def api_status():
    cfg = load_config()
    air = cfg.get("air_rail", {})
    return jsonify({
        "logged_in": check_login_cached(),
        "login_running": STATE["login_running"],
        "login_reason": STATE["login_last_reason"],
        "login_ok_at": STATE["login_ok_ts"],
        "grabbing": STATE["grabbing"],
        "contacts": _config_names(cfg.get("contacts", [])),
        "passengers": _config_names(cfg.get("passengers", [])),
        "trip": cfg.get("trip", {}),
        "schedule": cfg.get("schedule", {}),
        "standby": cfg.get("standby", {}),
        "grab_modes": _grab_modes(cfg),
        "ignored_count": len(set(cfg.get("ignored_options") or [])),
        # 只返回是否已配置，不把 API Key 回传给页面。
        "air_rail": {"enabled": bool(air.get("enabled")), "flight_enabled": bool(air.get("flight_enabled")),
                     "has_key": bool(air.get("api_key")),
                     "min_transfer": int(air.get("min_transfer") or 150),
                     "from_code": air.get("from_code", ""), "to_code": air.get("to_code", ""),
                     **_air_status(cfg)},
    })


@app.post("/api/options/ignore")
def api_ignore_option():
    if STATE["grabbing"]:
        return jsonify({"error": "请先停止抢票，再修改忽略名单；修改后重新启动才会生效"}), 409
    body = request.get_json(force=True, silent=True) or {}
    option_id = str(body.get("option_id", ""))
    if len(option_id) != 20 or any(c not in "0123456789abcdef" for c in option_id):
        return jsonify({"error": "方案标识不正确，请重新查询后再操作"}), 400
    cfg = load_config()
    ignored = list(dict.fromkeys(cfg.get("ignored_options") or []))
    if option_id not in ignored:
        ignored.append(option_id)
    cfg["ignored_options"] = ignored
    save_config(cfg)
    log.info("已忽略一个指定方案；该方案不会进入后续查询结果或抢票候选")
    return jsonify({"ok": True, "ignored_count": len(ignored)})


@app.post("/api/options/restore")
def api_restore_options():
    if STATE["grabbing"]:
        return jsonify({"error": "请先停止抢票，再恢复忽略方案"}), 409
    cfg = load_config()
    cfg["ignored_options"] = []
    save_config(cfg)
    log.info("已恢复全部忽略方案，重新查询后即可显示")
    return jsonify({"ok": True, "ignored_count": 0})


@app.post("/api/passengers/sync")
def api_sync_passengers():
    """同步账号联系人姓名；保留仍有效的已选乘车人，绝不默认全选。"""
    session = load_session(allow_unknown=True)
    if session is None:
        STATE["login_state"] = False
        STATE["login_check_ts"] = time.time()
        return jsonify({"error": "12306 登录态无效，请重新扫码登录"}), 401
    try:
        raw_passengers = OrderClient(session).list_passengers()
    except Exception as exc:
        log.warning("同步 12306 联系人失败: %s", exc)
        return jsonify({"error": f"同步联系人失败：{exc}；若登录已失效，请重新扫码登录"}), 502

    contact_names = list(dict.fromkeys(
        str(p.get("passenger_name", "")).strip() for p in raw_passengers
        if p.get("passenger_name", "").strip()))
    if not contact_names:
        return jsonify({"error": "12306 未返回可用联系人，请稍后重试"}), 502

    cfg = load_config()
    selected = [name for name in _config_names(cfg.get("passengers", []))
                if name in contact_names]
    # 同步响应含证件信息，但本地只持久化姓名；下单时再从 12306 获取完整信息。
    cfg["contacts"] = [{"name": name} for name in contact_names]
    cfg["passengers"] = [{"name": name} for name in selected]
    save_config(cfg)
    log.info("已同步 %d 位 12306 联系人，保留 %d 位已选乘车人", len(contact_names), len(selected))
    return jsonify({"ok": True, "count": len(contact_names), "selected_count": len(selected)})


SENSITIVE_CONFIG_KEYS = {"api_key", "apikey", "sendkey", "password", "secret",
                         "access_token", "refresh_token", "authorization"}


def _is_sensitive_key(key):
    return str(key).strip().lower().replace("-", "_") in SENSITIVE_CONFIG_KEYS


def redacted_config(value):
    """递归复制配置并清空敏感值，避免密钥通过 GET 接口或截图外泄。"""
    if isinstance(value, dict):
        return {key: ("" if _is_sensitive_key(key) else redacted_config(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [redacted_config(item) for item in value]
    return value


def _preserve_blank_secrets(incoming, existing):
    """脱敏配置回传保存时，空敏感字段表示保持原值，而不是清空。"""
    if not isinstance(incoming, dict):
        return incoming
    old = existing if isinstance(existing, dict) else {}
    result = {}
    for key, value in incoming.items():
        if _is_sensitive_key(key) and value == "" and key in old:
            result[key] = old[key]
        elif isinstance(value, dict):
            result[key] = _preserve_blank_secrets(value, old.get(key, {}))
        else:
            result[key] = value
    return result


@app.get("/api/config")
def api_get_config():
    return jsonify(redacted_config(load_config()))


@app.post("/api/config")
def api_save_config():
    cfg = request.get_json(force=True)
    # 基础校验，避免写坏配置
    if not isinstance(cfg, dict) or not isinstance(cfg.get("trip"), dict) or not isinstance(cfg.get("passengers"), list):
        return jsonify({"error": "配置结构不正确"}), 400
    cfg = _preserve_blank_secrets(cfg, load_config())
    air = cfg.get("air_rail")
    if isinstance(air, dict):
        # 控制台提交的是整份配置，补齐档位就在 air_rail 里，就地归一化后再写盘。
        _apply_supplement_settings(air, air)
    save_config(cfg)
    log.info("配置已保存（空敏感字段保持原值）")
    return jsonify({"ok": True})


@app.post("/api/query")
def api_query():
    body = request.get_json(force=True)
    cfg = load_config()
    trip = dict(cfg["trip"])
    # 表单覆盖
    for k in ("from", "to", "budget", "depart_after", "depart_before", "prefer_time", "seat_prefs",
              "min_transfer", "cross_min_transfer", "max_wait", "allow_transfer"):
        if k in body and body[k] not in (None, ""):
            trip[k] = body[k]

    air = dict(cfg.get("air_rail", {}))
    air["enabled"] = bool(body.get("air_rail"))
    air["flight_enabled"] = bool(body.get("flight"))
    air["min_transfer"] = int(body.get("air_rail_min_transfer") or air.get("min_transfer") or 150)
    air["from_code"] = str(body.get("air_rail_from_code") or "").upper()
    air["to_code"] = str(body.get("air_rail_to_code") or "").upper()
    _apply_supplement_settings(air, body)  # 控制台勾选是跟着查询提交的，不能丢
    if body.get("air_rail_key"):
        air["api_key"] = body["air_rail_key"].strip()
    cfg["trip"] = trip  # 查询任务必须读取本次表单，而不是保存前的旧中转阈值
    cfg["air_rail"] = air
    save_config(cfg)  # 密钥只写入本机配置，接口响应不回传

    req = requirement_from_trip(trip)
    if body.get("text"):
        if cfg.get("llm", {}).get("api_key"):
            req = parse_with_llm(body["text"], cfg["llm"], base=req)
        else:
            req = parse_text(body["text"], base=req)
    if req.date.startswith("__REL__:"):
        m, d = req.date[8:].split("-")
        today = datetime.date.today()
        for year in (today.year, today.year + 1):
            candidate = datetime.date(year, int(m), int(d))
            if candidate >= today:
                req.date = candidate.isoformat()
                break
    date = body.get("date") or req.date or (cfg["trip"]["dates"] or [""])[0]
    if not (req.from_station and req.to_station and date):
        return jsonify({"error": "出发地、目的地、日期不能为空"}), 400
    try:
        validate_query_date(date)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    job_id = uuid.uuid4().hex[:8]
    JOBS[job_id] = {"status": "pending", "results": [], "error": None, "created": time.time(),
                    "air_rail_supplement": [], "air_rail_supplement_error": None}
    threading.Thread(target=run_query_job,
                     args=(job_id, cfg, req, date, bool(body.get("transfer")), bool(body.get("air_rail")),
                           bool(body.get("flight"))),
                     daemon=True).start()
    return jsonify({"job_id": job_id})


@app.get("/api/job/<job_id>")
def api_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify(job)


@app.post("/api/login")
def api_login():
    if STATE["login_running"]:
        return jsonify({"ok": True, "message": "登录窗口已打开，请扫码"})
    login_state = check_login_cached()
    if login_state is True:
        return jsonify({"ok": True, "message": "登录态有效，无需扫码"})
    if login_state is None:
        return jsonify({
            "ok": False,
            "message": "暂时无法连接 12306 确认登录态，请稍后重试；现有登录信息已保留，无需立即扫码",
        }), 503

    def _login():
        STATE["login_running"] = True
        try:
            qr_login()
            STATE["login_state"] = True
            STATE["login_check_ts"] = time.time()
            log.info("扫码登录成功")
        except Exception as e:
            log.error("登录失败: %s", e)
        finally:
            STATE["login_running"] = False

    threading.Thread(target=_login, daemon=True).start()
    log.info("登录窗口即将弹出，请在浏览器中扫码")
    return jsonify({"ok": True, "message": "登录窗口即将弹出，请扫码"})


@app.post("/api/logout")
def api_logout():
    if STATE["login_running"]:
        return jsonify({"error": "扫码登录进行中，请先完成或关闭登录窗口"}), 409
    if STATE["grabbing"]:
        return jsonify({"error": "抢票进行中，请先停止抢票再退出登录"}), 409
    logout()
    STATE.update(login_state=False, login_last_reason=last_result()["reason"],
                 login_check_ts=time.time(), login_ok_ts=0.0)
    log.info("用户退出登录，本地登录态已清除；保活任务不会自动重新扫码")
    return jsonify({"ok": True, "message": "已退出登录，下次使用需重新扫码"})


@app.post("/api/grab/start")
def api_grab_start():
    if STATE["grabbing"]:
        return jsonify({"error": "抢票已在运行中"}), 400
    body = request.get_json(force=True, silent=True) or {}
    cfg = load_config()
    # 允许前端覆盖行程、预约和独立的抢票方式配置
    for section in ("trip", "schedule", "standby", "grab_modes"):
        if isinstance(body.get(section), dict):
            cfg.setdefault(section, {}).update(body[section])
    if isinstance(body.get("passengers"), list) and body["passengers"]:
        cfg["passengers"] = body["passengers"]
    modes = _grab_modes(cfg)
    if not any(modes.values()):
        return jsonify({"error": "请至少选择一种抢票或参考监控类型：直达、火车中转、空铁联运或纯机票"}), 400
    if (modes["air_rail"] or modes["flight"]) and not cfg.get("air_rail", {}).get("api_key"):
        return jsonify({"error": "空铁或纯机票监控需要先在查询区保存飞常准 API Key"}), 400
    cfg["grab_modes"] = modes
    save_config(cfg)  # 固化本次抢票配置，方便下次使用
    req = requirement_from_trip(cfg["trip"])

    stop_event = threading.Event()
    STATE["grab_stop"] = stop_event

    def _grab():
        STATE["grabbing"] = True
        try:
            run_grab(cfg, req, stop_event=stop_event)
        except Exception as e:
            log.error("抢票异常结束: %s", e)
        finally:
            STATE["grabbing"] = False
            log.info("抢票流程已退出")

    t = threading.Thread(target=_grab, daemon=True)
    STATE["grab_thread"] = t
    t.start()
    log.info("抢票已启动")
    return jsonify({"ok": True})


@app.post("/api/grab/stop")
def api_grab_stop():
    if STATE["grab_stop"]:
        STATE["grab_stop"].set()
        log.info("已发送停止指令（当前查询轮次结束后停止）")
    return jsonify({"ok": True})


@app.get("/api/logs")
def api_logs():
    since = int(request.args.get("since", 0))
    with LOG_LOCK:
        lines = [(s, t) for s, t in LOG_LINES if s > since]
        next_seq = LOG_SEQ
    return jsonify({"lines": [{"seq": s, "text": t} for s, t in lines], "next": next_seq})


def main():
    setup_web_logging()
    host, port = "127.0.0.1", int(os.environ.get("PORT", 7100))
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--host" and i + 1 < len(args):
            host = args[i + 1]
        if a == "--port" and i + 1 < len(args):
            port = int(args[i + 1])
    log.info("Web 控制台启动: http://%s:%d", host, port)
    start_login_keepalive()
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
