# -*- coding: utf-8 -*-
"""候补兜底（实验性）：抢不到票时自动提交 12306 官方候补订单。

链路参考 testerSunshine/12306 的 afterNate 流程。
注意：候补要求账号已完成人证一致性核验（在铁路 12306 App 里做）。
任何一步失败都会抛出 StandbyError，由上层引导用户手动候补。
"""
import logging
import time

log = logging.getLogger("ticket12306.standby")

BASE = "https://kyfw.12306.cn/otn"


class StandbyError(Exception):
    pass


def _post(session, path, data):
    resp = session.post(BASE + path, data=data, timeout=15)
    try:
        return resp.json()
    except ValueError:
        raise StandbyError(f"{path} 返回非 JSON，可能登录态失效或触发风控")


def submit_standby(session, train, seat, passenger_names, order_client):
    """提交候补订单。seat 为席别中文名；返回 True 表示已进入候补队列。"""
    from order import SEAT_CODE
    seat_code = SEAT_CODE[seat]

    # 1. 人脸/人证核验检查
    secret_list = f"{train.secret_str}#{seat_code}|"
    result = _post(session, "/afterNate/chechFace", {"secretList": secret_list, "_json_att": ""})
    data = result.get("data") or {}
    if not result.get("status") or not data.get("face_flag"):
        code = data.get("face_check_code", "")
        if code == "14":
            raise StandbyError("账号未完成人证一致性核验，请先在铁路 12306 App 完成核验后再用自动候补")
        raise StandbyError(f"候补核验未通过(code={code}): {result.get('messages') or data.get('msg')}")

    # 2. 提交候补需求
    result = _post(session, "/afterNate/submitOrderRequest",
                   {"secretList": secret_list, "_json_att": ""})
    if not result.get("status") or not result.get("data", {}).get("flag"):
        raise StandbyError(f"提交候补需求失败: {result.get('messages') or result.get('validateMessages')}")

    # 3. 获取候补兑现截止时间参数
    result = _post(session, "/afterNate/passengerInitApi", {"_json_att": ""})
    if not result.get("status"):
        raise StandbyError(f"获取候补信息失败: {result.get('messages')}")
    d = result.get("data", {})
    if not d.get("jzdhHourE"):
        raise StandbyError("获取候补截止日期失败")
    jz_param = f"{d['jzdhDateE']}#{d['jzdhHourE'].replace(':', '#')}"

    # 4. 提交乘车人 + 确认候补
    passengers = order_client.get_passengers(passenger_names)
    passenger_info = "".join(
        f"1#{p['passenger_name']}#1#{p['passenger_id_no']}#{p['allEncStr']};" for p in passengers)
    result = _post(session, "/afterNate/confirmHB", {
        "passengerInfo": passenger_info,
        "jzParam": jz_param,
        "hbTrain": f"{train.train_no},{seat_code}#",
        "lkParam": "",
    })
    d = result.get("data") or {}
    if not result.get("status") or not d.get("flag"):
        raise StandbyError(f"确认候补失败: {result.get('messages') or d.get('msg')}")

    # 5. 轮询候补排队结果
    for _ in range(10):
        result = _post(session, "/afterNate/queryQueue", {"_json_att": ""})
        if result.get("status"):
            log.info("候补订单提交成功，兑现结果以 12306 官方通知（短信/微信）为准")
            return True
        time.sleep(1)
    raise StandbyError("候补排队结果未知，请到 12306 候补订单页确认")
