# -*- coding: utf-8 -*-
"""抢票主循环：官方火车候选评分、依次尝试、停在支付前并通知。

只有 12306 直达与严格同站的火车中转可进入自动下单。第三方空铁仅作
独立参考通知，不与官方火车争夺最优，也不会购买其中任何一段。
"""
import datetime
import logging
import time

from auth import ensure_login, open_unpaid_order_page
from notify import notify
from order import NeedManualCaptcha, OrderClient, OrderError
from planner import (air_rail_option, direct_option, filter_and_score,
                     option_identity, rank_mixed_options, transfer_option)
from query import QueryClient, segment_key
from standby import StandbyError, submit_standby

log = logging.getLogger("ticket12306.grab")

BLACKLIST_SECONDS = 600       # 下单失败的车次 10 分钟内不再尝试
TRANSFER_REFRESH_SECONDS = 120
AIR_RAIL_REFRESH_SECONDS = 300  # 付费接口独立限频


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
    if kind == "transfer":
        p = option["plan"]
        return f"{p['leg1'].code}+{p['leg2'].code}（{p['hub']}换乘）"
    return "+".join(leg["code"] for leg in option["plan"]["legs"])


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
    """前段先下；后段失败保留前段并对后段提交官方候补。"""
    from transfer import TransferError, refresh_transfer_leg, travel_date

    plan = option["plan"]
    l1, l2 = plan["leg1"], plan["leg2"]
    log.info("尝试中转: %s 换乘 %s | %s -> %s -> %s（%s，等待 %d 分钟，评分 %s）",
             l1.code, l2.code, req.from_station, plan["hub"], req.to_station,
             plan.get("transfer_type", "同站换乘"), plan["wait"], option["score"])
    try:
        if getattr(l1, "from_official_transfer", False):
            l1 = refresh_transfer_leg(client, l1)
        order_id1, seat1 = order_client.place_order(
            l1, travel_date(l1, date), req, passenger_names)
    except NeedManualCaptcha:
        notify(cfg["notify"], "需要人工验证 - 12306",
               f"中转前段 {l1.code} 触发验证码，请在浏览器手动完成购票。")
        open_unpaid_order_page()
        return True
    except (OrderError, TransferError) as exc:
        log.warning("中转前段 %s 刷新或下单失败: %s，尝试下一方案", l1.code, exc)
        return False

    try:
        if getattr(l2, "from_official_transfer", False):
            l2 = refresh_transfer_leg(client, l2)
        order_id2, seat2 = order_client.place_order(
            l2, travel_date(l2, date), req, passenger_names)
    except (OrderError, NeedManualCaptcha, TransferError) as exc:
        log.warning("中转后段 %s 刷新或下单失败(%s)，保留前段并转候补", l2.code, exc)
        try:
            submit_standby(session, l2, plan["seat2"], passenger_names, order_client)
            msg = (f"中转部分成功：前段 {l1.code} 已出票（订单号 {order_id1}，请在 30 分钟内支付），"
                   f"后段 {l2.code} 已提交官方候补，兑现结果以 12306 通知为准。")
        except Exception as standby_exc:
            msg = (f"中转部分成功：前段 {l1.code} 已出票（订单号 {order_id1}，请在 30 分钟内支付），"
                   f"后段 {l2.code} 自动候补失败（{standby_exc}），请尽快在 12306 App 手动候补 {l2.code}。")
        notify(cfg["notify"], "中转：前段已出票，后段转候补", msg)
        open_unpaid_order_page()
        return True

    msg = (f"已抢到中转方案 {date}：{l1.code}（{l1.from_station}->{l1.to_station}，{seat1}）+ "
           f"{l2.code}（{l2.from_station}->{l2.to_station}，{seat2}），"
           f"{plan.get('transfer_type', '同站换乘')}，等待 {plan['wait']} 分钟。"
           f"订单号 {l1.code}:{order_id1} / {l2.code}:{order_id2}，"
           "两笔订单需在 30 分钟内一起完成支付！")
    notify(cfg["notify"], "中转抢票成功，请立即支付两笔订单", msg)
    open_unpaid_order_page()
    return True


def _format_air_rail_card(option, date, cfg):
    """生成跨弹窗、邮件和 Server酱均可读的空铁人工核对卡片。"""
    plan = option["plan"]
    passengers = [p.get("name", "") if isinstance(p, dict) else str(p)
                  for p in cfg.get("passengers", [])]
    passengers = [name for name in passengers if name]
    lines = [
        "【空铁联运人工核对卡片】",
        f"出发日期：{date}",
        f"行程：{plan.get('from') or '出发地'} → {plan.get('to') or '目的地'}",
        f"空铁内部参考评分：{option.get('score', '待评分')}（不与官方火车方案比较）",
        "数据性质：飞常准第三方组合参考，未核验铁路 12306 是否可售",
        "",
    ]
    for index, leg in enumerate(plan["legs"], 1):
        is_flight = leg["kind"] == "flight"
        lines.extend([
            f"第{index}程（{'航班' if is_flight else '火车'}）：{leg['code']}",
            f"{'起降' if is_flight else '发到'}时刻：{leg['start_text']} → {leg['arrive_text']}",
            f"{'起飞机场' if is_flight else '发车站'}：{leg['from']}",
            f"{'到达机场' if is_flight else '到达站'}：{leg['to']}",
        ])
        if leg.get("seat"):
            lines.append(f"{'舱位' if is_flight else '席别'}：{leg['seat']}")
        lines.append("")
    for index, wait in enumerate(plan.get("waits", []), 1):
        previous, current = plan["legs"][index - 1], plan["legs"][index]
        lines.append(f"衔接时间：{previous['code']} 到达后至 {current['code']} 发车，共 {wait} 分钟")
        if previous["kind"] == "flight" and current["kind"] == "train":
            lines.append(f"接驳提醒：需自行从 {previous['to']} 前往 {current['from']}，"
                         "并预留市内交通、安检和进站时间；上述衔接分钟数不等于可用接驳时间。")
    if plan.get("total_price") is not None:
        price = f"接口合计报价 ¥{plan['total_price']:g}，实际价格以 12306 App 为准"
    else:
        price = "请在 12306 App 复核（接口未提供，不能视为免费）"
    lines.extend([
        f"合计价格：{price}",
        f"本次已选乘车人：{'、'.join(passengers) if passengers else '尚未选择'}",
        "",
        "核验要求：先在铁路 12306 App 查找完全相同的日期、航班和车次；查不到就直接忽略，不要分开购买。",
        "重要：核验可售且决定采用后，先停止当前抢票，避免后续火车方案重复下单。",
        "操作：打开铁路 12306 App → 空铁联运专区，核对该组合是否为同一联程订单，"
        "并复核实际总价、余票、行李额度与退改规则；确认后由你人工提交和支付。",
        "当前状态：脚本未购买任何一段，不代付。",
    ])
    return "\n".join(lines)


def _notify_air_rail_once(option, date, cfg, notified):
    plan = option["plan"]
    identity = (date, plan.get("id"), plan["start"], plan["arrive"])
    if identity in notified:
        return
    notified.add(identity)
    msg = _format_air_rail_card(option, date, cfg)
    log.warning("第三方空铁参考已生成，尚未核验铁路 12306 是否可售")
    notify(cfg["notify"], "第三方空铁参考，请先核验12306", msg)


def _format_flight_card(option, date):
    """纯机票只读通知；报价和座位均明确标为第三方参考。"""
    plan = option["plan"]
    lines = [
        "【纯机票人工核对卡片】",
        f"出发日期：{date}",
        f"航班：{plan['flight_no']}" + (f"（{plan['airline']}）" if plan.get("airline") else ""),
        f"起降：{plan['from']} → {plan['to']}",
        f"时刻：{plan['start']} → {plan['arrive']}，共 {plan['total'] // 60}小时{plan['total'] % 60}分",
        f"机票内部参考评分：{option.get('score', '待评分')}（不与官方火车方案比较）",
        "数据性质：飞常准第三方航班与舱位报价，不代表已经锁座或出票",
    ]
    if plan.get("stop"):
        lines.append(f"经停提醒：该航班含经停（{plan.get('stop_city') or '经停城市待复核'}）")
    if plan.get("cabin"):
        lines.append(f"最低可售参考舱位：{plan['cabin']} {plan.get('cabin_code', '')}；第三方余票 {plan.get('seat_num')}")
    if plan.get("base_price") is not None:
        lines.append(f"票面价：¥{plan['base_price']:g}")
    if plan.get("tax") is not None:
        lines.append(f"机建费：¥{plan['tax']:g}")
    if plan.get("oil_fee") is not None:
        lines.append(f"燃油费：¥{plan['oil_fee']:g}")
    if plan.get("total_price") is not None:
        lines.append(f"参考合计：¥{plan['total_price']:g}；其他行李、选座或服务费以销售页为准")
    else:
        lines.append("合计价格：待复核，不能视为免费")
    lines.extend([
        "操作：请到航司官网／官方 App 或你信任的合规销售平台，按完全相同日期与航班号复核总价、库存、行李和退改规则，再由你人工下单支付。",
        "当前状态：脚本未提交任何机票订单，不代购、不代付；第三方余票可能随时变化。",
    ])
    return "\n".join(lines)


def _notify_flight_once(option, date, cfg, notified):
    plan = option["plan"]
    identity = (date, plan["flight_no"], plan["start"], plan.get("cabin_code"),
                plan.get("base_price"), plan.get("total_price"), plan.get("seat_num"))
    if identity in notified:
        return
    notified.add(identity)
    log.warning("第三方机票参考已生成，尚未锁座或提交订单")
    notify(cfg["notify"], "第三方机票参考，请人工复核", _format_flight_card(option, date))


def _grab_modes(cfg):
    """抢票执行开关与查询展示开关分离，并兼容旧配置。"""
    configured = cfg.get("grab_modes") or {}
    return {
        "direct": bool(configured.get("direct", True)),
        "transfer": bool(configured.get("transfer", cfg["trip"].get("allow_transfer", False))),
        "air_rail": bool(configured.get("air_rail", cfg["trip"].get("allow_air_rail", False))),
        "flight": bool(configured.get("flight", cfg["trip"].get("allow_flight", False))),
    }


def run_grab(cfg, req, stop_event=None):
    dates = cfg["trip"]["dates"]
    modes = _grab_modes(cfg)
    if not any(modes.values()):
        raise SystemExit("请至少选择一种抢票或参考监控类型：直达、火车中转、空铁联运或纯机票")
    official_enabled = modes["direct"] or modes["transfer"]
    passenger_names = [p["name"] for p in cfg.get("passengers", [])]
    if official_enabled and not passenger_names:
        raise SystemExit("自动购买火车票前，请先选择本次乘车人（须已在 12306 账号联系人列表中）")
    log.info("本次启用的类型：%s", "、".join(
        label for key, label in (("direct", "直达"), ("transfer", "火车中转"),
                                 ("air_rail", "空铁联运（仅通知）"), ("flight", "纯机票（仅通知）"))
        if modes[key]))

    schedule = cfg.get("schedule", {})
    standby_cfg = cfg.get("standby", {})
    deadline = _parse_dt(standby_cfg["deadline"]) if standby_cfg.get("deadline") else None

    wait_for_sale_time(schedule, stop_event)
    if stop_event and stop_event.is_set():
        return
    session = order_client = client = None
    if official_enabled:
        log.info("开始登录...")
        session = ensure_login()
        order_client = OrderClient(session)

    normal_min = float(cfg["query"]["min_interval"])
    normal_max = float(cfg["query"]["max_interval"])
    if official_enabled:
        client = QueryClient(min_interval=normal_min, max_interval=normal_max)

    burst_end = None
    if official_enabled and schedule.get("enabled") and schedule.get("sale_time"):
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
    air_cache = {}
    flight_cache = {}
    air_notified, flight_notified = set(), set()
    missing_air_key_warned = False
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
            if official_enabled:
                try:
                    trains = client.query(date, req.from_station, req.to_station, req.purpose)
                except Exception as exc:
                    log.warning("第%d轮 %s 火车查询失败: %s", round_num, date, exc)
            trains = [t for t in trains if time.time() > blacklist.get(t.code, 0)]

            options, air_options, flight_options = [], [], []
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

            air_cfg = cfg.get("air_rail", {})
            if (modes["air_rail"] or modes["flight"]) and not air_cfg.get("api_key"):
                if not missing_air_key_warned:
                    log.warning("已启用空铁或机票监控，但未配置飞常准 API Key；本轮跳过第三方参考")
                    missing_air_key_warned = True
            elif modes["air_rail"]:
                refresh = int(air_cfg.get("refresh_seconds") or AIR_RAIL_REFRESH_SECONDS)
                cached_at, cached_air = air_cache.get(date, (0, []))
                if time.time() - cached_at >= refresh:
                    try:
                        from air_rail import find_air_rail_plans
                        log.info("刷新 %s 空铁联运方案（付费接口已限频）...", date)
                        cached_air = find_air_rail_plans(cfg, req, date)
                        air_cache[date] = (time.time(), cached_air)
                    except Exception as exc:
                        log.warning("空铁查询失败: %s", exc)
                        air_cache[date] = (time.time(), cached_air)
                air_options = [air_rail_option(p) for p in cached_air]

            if modes["flight"] and air_cfg.get("api_key"):
                refresh = int(air_cfg.get("flight_refresh_seconds") or AIR_RAIL_REFRESH_SECONDS)
                cached_at, cached_flights = flight_cache.get(date, (0, []))
                if time.time() - cached_at >= refresh:
                    try:
                        from flights import find_flight_plans
                        log.info("刷新 %s 纯机票方案（航班＋报价两个计费工具，已限频）...", date)
                        cached_flights = find_flight_plans(cfg, req, date)
                        flight_cache[date] = (time.time(), cached_flights)
                    except Exception as exc:
                        log.warning("机票查询失败: %s", exc)
                        flight_cache[date] = (time.time(), cached_flights)
                # 无剩余座位或库存未知时只保留查询卡片，不推送“可参考”通知。
                from planner import flight_option
                flight_options = [flight_option(p) for p in cached_flights if p.get("reference_available")]

            ignored = set(cfg.get("ignored_options") or [])
            options = [option for option in options if option_identity(option, date) not in ignored]
            air_options = [option for option in air_options if option_identity(option, date) not in ignored]
            flight_options = [option for option in flight_options if option_identity(option, date) not in ignored]
            rank_mixed_options(options, req)
            if not options and not air_options and not flight_options:
                continue
            found_any = True
            if options:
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

            # 第三方参考只在官方火车未成功下单时通知，各自内部排序，绝不自动购买。
            if air_options:
                rank_mixed_options(air_options, req)
                _notify_air_rail_once(air_options[0], date, cfg, air_notified)
            if flight_options:
                rank_mixed_options(flight_options, req)
                _notify_flight_once(flight_options[0], date, cfg, flight_notified)

        if not found_any:
            log.info("第%d轮：暂无可选方案，继续监控...", round_num)

    if official_enabled and standby_cfg.get("enabled"):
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
        log.info("抢票／参考监控结束（未开启官方候补兜底）")
