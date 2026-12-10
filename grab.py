# -*- coding: utf-8 -*-
"""抢票主循环：官方火车候选评分、依次尝试、停在支付前并通知。

只有 12306 直达与官网火车中转可进入自动下单，二者统一评分后依次尝试。
"""
import datetime
import logging
import time

from auth import ensure_login, open_unpaid_order_page
from notify import notify
from order import NeedManualCaptcha, OrderClient, OrderError
from transfer_order import TransferOrderClient, TransferOrderUnknown
from planner import (direct_option, filter_and_score, option_identity,
                     rank_mixed_options, transfer_option)
from query import QueryClient, segment_key
from standby import StandbyError, submit_standby

log = logging.getLogger("ticket12306.grab")

BLACKLIST_SECONDS = 600       # 下单失败的车次 10 分钟内不再尝试
TRANSFER_REFRESH_SECONDS = 120


def _parse_dt(s):
    return datetime.datetime.strptime(s, "%Y-%m-%d %H:%M")


def _sleep(seconds, stop_event=None):
    if stop_event is not None:
        stop_event.wait(seconds)
    else:
        time.sleep(seconds)


def wait_for_sale_time(schedule, stop_event=None):
    """预约模式：等到起售前 warmup 秒返回；未启用直接返回。"""
    if not schedule.get("enabled") or not schedule.get("sale_time"):
        return
    sale_dt = _parse_dt(schedule["sale_time"])
    warmup = int(schedule.get("warmup_seconds", 120))
    start_dt = sale_dt - datetime.timedelta(seconds=warmup)
    now = datetime.datetime.now()
    if now < start_dt:
        wait_s = (start_dt - now).total_seconds()
        log.info("预约模式：%s 起售，%s 启动准备（等待 %.0f 秒）",
                 schedule["sale_time"], start_dt.strftime("%H:%M:%S"), wait_s)
        _sleep(wait_s, stop_event)
    log.info("进入起售准备：提前登录并保活")


def _option_name(option):
    kind = option["kind"]
    if kind == "direct":
        return option["train"].code
    p = option["plan"]
    return f"{p['leg1'].code}+{p['leg2'].code}（{p['hub']}换乘）"


def _transfer_prices(client, req, plans):
    if not plans:
        return []
    legs = []
    for plan in plans:
        legs.extend([plan["leg1"], plan["leg2"]])
    unique = {segment_key(t): t for t in legs}
    prices = client.query_prices(list(unique.values()), max_workers=5, segmented=True)
    available = []
    for plan in plans:
        l1, l2 = plan["leg1"], plan["leg2"]
        price1 = prices.get(segment_key(l1), {}).get(plan["seat1"])
        price2 = prices.get(segment_key(l2), {}).get(plan["seat2"])
        if price1 is not None and price2 is not None:
            plan["total_price"] = price1 + price2
        else:
            plan["total_price"] = None
        if req.budget and plan["total_price"] is not None and plan["total_price"] > req.budget:
            continue
        available.append(plan)
    return available


def _attempt_transfer(option, date, req, passenger_names, order_client, session, cfg, client):
    """刷新并提交一整组官方联程；最终确认后状态不明则停止所有尝试。"""
    from transfer import TransferError, refresh_transfer_plan

    plan = option["plan"]
    l1, l2 = plan["leg1"], plan["leg2"]
    log.info("尝试官方联程: %s 换乘 %s | %s -> %s -> %s（%s，等待 %d 分钟，评分 %s）",
             l1.code, l2.code, req.from_station, plan["hub"], req.to_station,
             plan.get("transfer_type", "同站换乘"), plan["wait"], option["score"])
    try:
        plan = refresh_transfer_plan(
            client, req, date, plan,
            min_transfer=int(cfg["trip"].get("min_transfer") or 40),
            cross_min_transfer=int(cfg["trip"].get("cross_min_transfer") or 90),
            max_wait=int(cfg["trip"].get("max_wait") or 180))
        order_id, (seat1, seat2) = TransferOrderClient(session).place_order(
            plan, date, req, passenger_names)
    except TransferOrderUnknown as exc:
        log.error("联程订单状态不明，停止所有自动尝试: %s", exc)
        notify(cfg["notify"], "联程订单状态不明，请立即核对",
               f"{date} {l1.code}+{l2.code} 已发出最终确认，但结果状态不明。"
               "请先检查 12306 未完成订单；脚本已停止，不会自动重试、分段下单或提交候补。")
        open_unpaid_order_page()
        return True
    except NeedManualCaptcha:
        notify(cfg["notify"], "需要人工验证 - 12306",
               f"联程 {l1.code}+{l2.code} 触发验证码，请在浏览器手动完成购票。")
        open_unpaid_order_page()
        return True
    except (OrderError, TransferError) as exc:
        log.warning("官方联程 %s+%s 刷新或下单失败: %s，尝试下一方案", l1.code, l2.code, exc)
        return False

    l1, l2 = plan["leg1"], plan["leg2"]
    order_text = f"订单号 {order_id}。" if order_id else "请在未完成订单页查看订单号。"
    msg = (f"已提交官方联程方案 {date}：{l1.code}（{l1.from_station}->{l1.to_station}，{seat1}）+ "
           f"{l2.code}（{l2.from_station}->{l2.to_station}，{seat2}），"
           f"{plan.get('transfer_type', '同站换乘')}，等待 {plan['wait']} 分钟。{order_text}"
           "这是一笔联程订单，请在 30 分钟内核对并完成支付！")
    notify(cfg["notify"], "联程抢票成功，请核对并支付", msg)
    open_unpaid_order_page()
    return True


def _grab_modes(cfg):
    """抢票执行开关与查询展示开关分离，并兼容旧配置。"""
    configured = cfg.get("grab_modes") or {}
    return {
        "direct": bool(configured.get("direct", True)),
        "transfer": bool(configured.get("transfer", cfg["trip"].get("allow_transfer", False))),
    }


def run_grab(cfg, req, stop_event=None):
    dates = cfg["trip"]["dates"]
    modes = _grab_modes(cfg)
    if not any(modes.values()):
        raise SystemExit("请至少选择一种抢票类型：直达或火车中转")
    passenger_names = [p["name"] for p in cfg.get("passengers", [])]
    if not passenger_names:
        raise SystemExit("自动购买火车票前，请先选择本次乘车人（须已在 12306 账号联系人列表中）")
    log.info("本次启用的类型：%s", "、".join(
        label for key, label in (("direct", "直达"), ("transfer", "火车中转")) if modes[key]))

    schedule = cfg.get("schedule", {})
    standby_cfg = cfg.get("standby", {})
    deadline = _parse_dt(standby_cfg["deadline"]) if standby_cfg.get("deadline") else None

    wait_for_sale_time(schedule, stop_event)
    if stop_event and stop_event.is_set():
        return
    log.info("开始登录...")
    session = ensure_login()
    order_client = OrderClient(session)

    normal_min = float(cfg["query"]["min_interval"])
    normal_max = float(cfg["query"]["max_interval"])
    client = QueryClient(min_interval=normal_min, max_interval=normal_max)

    burst_end = None
    if schedule.get("enabled") and schedule.get("sale_time"):
        sale_dt = _parse_dt(schedule["sale_time"])
        now = datetime.datetime.now()
        if now < sale_dt:
            wait_s = (sale_dt - now).total_seconds()
            log.info("距起售还有 %.0f 秒，等待中...", wait_s)
            _sleep(max(0, wait_s), stop_event)
        burst_end = time.time() + float(schedule.get("burst_seconds", 180))
        log.info("起售！进入加速查询窗口（%s 秒）", schedule.get("burst_seconds", 180))

    blacklist = {}
    transfer_cache = {}  # date -> (timestamp, plans)
    round_num = 0
    while True:
        if stop_event and stop_event.is_set():
            log.info("收到停止指令，抢票已停止")
            return
        round_num += 1
        if burst_end and time.time() > burst_end:
            client.min_interval, client.max_interval = normal_min, normal_max
            burst_end = None
            log.info("加速窗口结束，恢复保守查询频率")
        elif burst_end:
            client.min_interval = float(schedule.get("burst_min_interval", 0.8))
            client.max_interval = float(schedule.get("burst_max_interval", 1.5))

        if deadline and datetime.datetime.now() > deadline:
            log.info("已到抢票截止时间")
            break

        found_any = False
        for date in dates:
            if stop_event and stop_event.is_set():
                log.info("收到停止指令，抢票已停止")
                return
            trains = []
            try:
                trains = client.query(date, req.from_station, req.to_station, req.purpose)
            except Exception as exc:
                log.warning("第%d轮 %s 火车查询失败: %s", round_num, date, exc)
            trains = [t for t in trains if time.time() > blacklist.get(t.code, 0)]

            options = []
            if modes["direct"]:
                available = [t for t in trains if any(t.has_seat(s) for s in req.seat_prefs)][:15]
                prices = client.query_prices(available, max_workers=5) if available else {}
                ranked_direct = filter_and_score(trains, req, prices)
                options += [direct_option(t, req, prices) for _, t, _ in ranked_direct]

            if modes["transfer"]:
                refresh = int(cfg["trip"].get("transfer_refresh_seconds") or TRANSFER_REFRESH_SECONDS)
                cached_at, cached_plans = transfer_cache.get(date, (0, []))
                if time.time() - cached_at >= refresh:
                    try:
                        log.info("刷新 %s 火车中转方案...", date)
                        plans = __import__("transfer").find_transfer_plans(
                            client, req, date, trains,
                            min_transfer=int(cfg["trip"].get("min_transfer") or 40),
                            cross_min_transfer=int(cfg["trip"].get("cross_min_transfer") or 90),
                            max_wait=int(cfg["trip"].get("max_wait") or 180))
                        cached_plans = _transfer_prices(client, req, plans)
                        transfer_cache[date] = (time.time(), cached_plans)
                    except Exception as exc:
                        log.warning("中转方案计算失败: %s", exc)
                        transfer_cache[date] = (time.time(), cached_plans)
                usable_transfers = [p for p in cached_plans
                                    if time.time() > blacklist.get(p["leg1"].code, 0)
                                    and time.time() > blacklist.get(p["leg2"].code, 0)]
                options += [transfer_option(p) for p in usable_transfers]

            ignored = set(cfg.get("ignored_options") or [])
            options = [option for option in options if option_identity(option, date) not in ignored]
            rank_mixed_options(options, req)
            if not options:
                continue
            found_any = True
            log.info("第%d轮官方火车候选: %s", round_num,
                     "；".join(f"{o['kind']}:{_option_name(o)} 评分{o['score']}" for o in options[:3]))

            for option in options[:3]:
                if option["kind"] == "transfer":
                    if _attempt_transfer(option, date, req, passenger_names,
                                         order_client, session, cfg, client):
                        return
                    p = option["plan"]
                    blacklist[p["leg1"].code] = time.time() + BLACKLIST_SECONDS
                    continue

                train = option["train"]
                try:
                    order_id, seat = order_client.place_order(train, date, req, passenger_names)
                except NeedManualCaptcha:
                    msg = (f"{date} {train.code} 下单时触发 12306 验证码，脚本无法自动完成。"
                           "请立即在浏览器中手动完成购票（余票可能还在）。")
                    notify(cfg["notify"], "需要人工验证 - 12306", msg)
                    open_unpaid_order_page()
                    return
                except OrderError as exc:
                    log.warning("%s 下单失败: %s，尝试下一全局候选", train.code, exc)
                    blacklist[train.code] = time.time() + BLACKLIST_SECONDS
                    continue

                msg = (f"已抢到 {date} {train.code}（{train.from_station}->{train.to_station} "
                       f"{train.start_time} 开，{seat}），全局评分 {option['score']}，订单号 {order_id}。"
                       "请在 30 分钟内到 12306 完成支付！")
                notify(cfg["notify"], "抢票成功，请立即支付", msg)
                open_unpaid_order_page()
                return

        if not found_any:
            log.info("第%d轮：暂无可选方案，继续监控...", round_num)

    if standby_cfg.get("enabled"):
        log.info("尝试提交官方候补订单...")
        try:
            trains = client.query(dates[0], req.from_station, req.to_station, req.purpose)
            target = None
            for t in trains:
                if req.train_codes and t.code not in req.train_codes:
                    continue
                target = t
                break
            if target is None:
                raise StandbyError("没有找到可候补的车次")
            seat = req.seat_prefs[0]
            submit_standby(session, target, seat, passenger_names, order_client)
            notify(cfg["notify"], "候补订单已提交",
                   f"已为 {dates[0]} {target.code} 提交候补，兑现结果以 12306 官方通知为准。")
        except (StandbyError, Exception) as exc:
            log.warning("自动候补失败: %s", exc)
            notify(cfg["notify"], "自动候补失败",
                   f"自动候补失败（{exc}），请尽快打开铁路 12306 App 手动提交候补订单。")
    else:
        log.info("抢票结束（未开启官方候补兜底）")
