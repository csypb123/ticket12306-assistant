# -*- coding: utf-8 -*-
"""下单链路：提交订单 -> 订单确认 -> 排队 -> 出票，停在支付前一步。

接口链路参考 testerSunshine/12306（已归档），当前可用性以实测为准。
所有异常抛出 OrderError；触发验证码时抛出 NeedManualCaptcha，由上层转人工。
"""
import datetime
import json
import logging
import re
import time
import urllib.parse

log = logging.getLogger("ticket12306.order")

BASE = "https://kyfw.12306.cn/otn"

# 席别 -> 12306 席别代码
SEAT_CODE = {
    "商务座": "9", "特等座": "P", "一等座": "M", "二等座": "O",
    "高级软卧": "6", "软卧": "4", "动卧": "F", "硬卧": "3",
    "软座": "2", "硬座": "1", "无座": "1",
}


class OrderError(Exception):
    pass


class NeedManualCaptcha(OrderError):
    """下单触发验证码，需要人工在浏览器完成。"""


class OrderClient:
    def __init__(self, session):
        self.session = session  # 已登录的 requests.Session

    def _post(self, path, data):
        resp = self.session.post(BASE + path, data=data, timeout=15)
        try:
            return resp.json()
        except ValueError:
            raise OrderError(f"{path} 返回非 JSON（HTTP {resp.status_code}），可能登录态失效或触发风控")

    def _get(self, path, params=None):
        resp = self.session.get(BASE + path, params=params, timeout=15)
        return resp

    # ---- 1. 提交预订 ----
    def submit_order_request(self, train, date, req):
        secret = urllib.parse.unquote(train.secret_str)
        data = [
            ("secretStr", secret),
            ("train_date", date),
            ("back_train_date", datetime.date.today().strftime("%Y-%m-%d")),
            ("tour_flag", "dc"),
            ("purpose_codes", req.purpose),
            ("query_from_station_name", train.from_station),
            ("query_to_station_name", train.to_station),
            ("undefined", ""),
        ]
        result = self._post("/leftTicket/submitOrderRequest", data)
        if result.get("data") in ("N", "0"):  # 新版接口成功时返回 "0"，旧版为 "N"
            log.info("%s 提交预订成功", train.code)
            return True
        messages = result.get("messages") or [str(result.get("validateMessages", result))[:200]]
        raise OrderError(f"提交预订失败: {messages}")

    # ---- 2. 进入订单页，拿 token 和车票信息 ----
    def init_order_page(self):
        resp = self._get("/confirmPassenger/initDc")
        html = resp.text
        m = re.search(r"var globalRepeatSubmitToken = '(\S+)'", html)
        if not m:
            raise OrderError("未获取到订单 token，可能登录态失效")
        token = m.group(1)
        m2 = re.search(r"var ticketInfoForPassengerForm=(\{.+?\});", html, re.S)
        if not m2:
            raise OrderError("未获取到车票信息（ticketInfoForPassengerForm）")
        raw = m2.group(1)
        # 12306 返回的是 JS 对象字面量：单引号、null/true/false、\xA5 等非 JSON 转义
        import ast
        normalized = re.sub(r"\bnull\b", "None", raw)
        normalized = re.sub(r"\btrue\b", "True", normalized)
        normalized = re.sub(r"\bfalse\b", "False", normalized)
        try:
            form = ast.literal_eval(normalized)
        except (ValueError, SyntaxError) as e:
            raise OrderError(f"车票信息解析失败: {e}")
        return token, form

    # ---- 3. 乘车人信息 ----
    def list_passengers(self):
        """读取账号全部常用联系人；完整证件信息仅用于本次下单，不持久化。"""
        result = self._post("/confirmPassenger/getPassengerDTOs", {"_json_att": ""})
        data = result.get("data") or {}
        normal = data.get("normal_passengers")
        if not isinstance(normal, list) or not normal:
            raise OrderError(f"获取乘车人失败: {data.get('exMsg') or result.get('messages') or '登录态可能已失效'}")
        return normal

    def get_passengers(self, names):
        normal = self.list_passengers()
        selected = [p for p in normal if p.get("passenger_name") in names]
        missing = set(names) - {p["passenger_name"] for p in selected}
        if missing:
            raise OrderError(f"以下乘车人不在你的 12306 账号联系人列表中: {missing}")
        return selected

    @staticmethod
    def build_passenger_str(passengers, seat):
        """passengerTicketStr: 席别代码,0,票种,姓名,证件类型,证件号,手机号,N,allEncStr_...
           oldPassengerStr: 姓名,证件类型,证件号,乘客类型_"""
        seat_code = SEAT_CODE[seat]
        ticket_strs, old_strs = [], []
        for p in passengers:
            ticket_strs.append(
                f"{seat_code},0,{p['passenger_type']},{p['passenger_name']},"
                f"{p['passenger_id_type_code']},{p['passenger_id_no']},"
                f"{p.get('mobile_no', '')},N,{p['allEncStr']}")
            old_strs.append(
                f"{p['passenger_name']},{p['passenger_id_type_code']},"
                f"{p['passenger_id_no']},{p['passenger_type']}_")
        return "_".join(ticket_strs), "".join(old_strs)

    # ---- 4. 检查订单信息 ----
    def check_order_info(self, token, passenger_ticket_str, old_passenger_str):
        data = {
            "bed_level_order_num": "000000000000000000000000000000",
            "passengerTicketStr": passenger_ticket_str,
            "oldPassengerStr": old_passenger_str,
            "tour_flag": "dc",
            "randCode": "",
            "cancel_flag": "2",
            "_json_att": "",
            "REPEAT_SUBMIT_TOKEN": token,
        }
        result = self._post("/confirmPassenger/checkOrderInfo", data)
        d = result.get("data", {})
        if d.get("submitStatus"):
            if d.get("ifShowPassCode") == "Y":
                raise NeedManualCaptcha("12306 要求订单验证码，需要人工介入")
            wait_ms = int(d.get("ifShowPassCodeTime", 1000))
            return wait_ms / 1000.0
        raise OrderError(f"订单检查失败: {d.get('errMsg') or result.get('messages')}")

    # ---- 5. 查询排队人数与余票 ----
    def get_queue_count(self, token, form, seat, date):
        dt = datetime.datetime.strptime(date, "%Y-%m-%d")
        train_date = dt.strftime("%a %b %d %Y") + " 00:00:00 GMT+0800 (中国标准时间)"
        q = form["queryLeftTicketRequestDTO"]
        data = {
            "train_date": train_date,
            "train_no": q["train_no"],
            "stationTrainCode": q["station_train_code"],
            "seatType": SEAT_CODE[seat],
            "fromStationTelecode": q["from_station"],
            "toStationTelecode": q["to_station"],
            "leftTicket": form["leftTicketStr"],
            "purpose_codes": form["purpose_codes"],
            "train_location": form["train_location"],
            "REPEAT_SUBMIT_TOKEN": token,
        }
        result = self._post("/confirmPassenger/getQueueCount", data)
        if result.get("status") and "countT" in result.get("data", {}):
            d = result["data"]
            ticket = d.get("ticket", "")
            if ticket == "":
                # 新版接口余票充足时 ticket 为空串，具体数量以确认订单时服务端校验为准
                return None, d.get("countT")
            remaining = sum(int(x) for x in ticket.split(",")) if "," in ticket else int(ticket)
            return remaining, d.get("countT")
        raise OrderError(f"排队查询失败: {result.get('messages') or result.get('validateMessages')}")

    # ---- 6. 确认订单排队 ----
    def confirm_single_for_queue(self, token, form, passenger_ticket_str, old_passenger_str, wait_s):
        data = {
            "passengerTicketStr": passenger_ticket_str,
            "oldPassengerStr": old_passenger_str,
            "purpose_codes": form["purpose_codes"],
            "key_check_isChange": form["key_check_isChange"],
            "leftTicketStr": form["leftTicketStr"],
            "train_location": form["train_location"],
            "seatDetailType": "",
            "roomType": "00",
            "dwAll": "N",
            "whatsSelect": "1",
            "_json_att": "",
            "randCode": "",
            "choose_seats": "",
            "REPEAT_SUBMIT_TOKEN": token,
        }
        time.sleep(min(wait_s, 3))
        result = self._post("/confirmPassenger/confirmSingleForQueue", data)
        if result.get("status") and result.get("data", {}).get("submitStatus"):
            return True
        raise OrderError(f"确认订单失败: {result.get('data', {}).get('errMsg') or result.get('messages')}")

    # ---- 7. 轮询出票结果 ----
    def wait_order_result(self, max_poll=25):
        for i in range(max_poll):
            resp = self._get("/confirmPassenger/queryOrderWaitTime",
                             params={"random": int(time.time() * 1000), "tourFlag": "dc", "_json_att": ""})
            try:
                result = resp.json()
            except ValueError:
                time.sleep(2)
                continue
            d = result.get("data") or {}
            if d.get("orderId"):
                return d["orderId"]
            if d.get("msg"):
                raise OrderError(f"出票失败: {d['msg']}")
            log.info("排队出票中... waitTime=%s", d.get("waitTime"))
            time.sleep(2)
        raise OrderError("排队超时，请到 12306 未完成订单页确认订单状态（不要重复下单）")

    # ---- 取消未支付订单（中转第二段失败时回滚第一段）----
    def cancel_unpaid_order(self, order_id):
        self._get("/queryOrder/initNoComplete")
        result = self._post("/queryOrder/cancelNoCompleteMyOrder", {
            "sequence_no": order_id,
            "cancel_flag": "cancel_order",
            "_json_att": "",
        })
        log.info("取消订单 %s 返回: %s", order_id, str(result)[:200])
        return result

    # ---- 完整链路 ----
    def place_order(self, train, date, req, passenger_names):
        """返回 (order_id, seat)。任何一步失败抛异常。"""
        # 选席别：偏好列表中第一个有票的
        seat = next((s for s in req.seat_prefs if train.has_seat(s)), None)
        if seat is None:
            raise OrderError(f"{train.code} 偏好席别均无票")

        self.submit_order_request(train, date, req)
        token, form = self.init_order_page()
        passengers = self.get_passengers(passenger_names)
        ticket_str, old_str = self.build_passenger_str(passengers, seat)
        wait_s = self.check_order_info(token, ticket_str, old_str)  # 可能抛 NeedManualCaptcha
        remaining, queue = self.get_queue_count(token, form, seat, date)
        log.info("%s 余票 %s，排队人数 %s", train.code,
                 "充足" if remaining is None else f"{remaining} 张", queue)
        if remaining is not None and remaining < len(passenger_names):
            raise OrderError(f"{train.code} 余票不足（剩 {remaining} 张，需 {len(passenger_names)} 张）")
        self.confirm_single_for_queue(token, form, ticket_str, old_str, wait_s)
        order_id = self.wait_order_result()
        log.info("出票成功！订单号: %s，请在 30 分钟内完成支付", order_id)
        return order_id, seat
