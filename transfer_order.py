# -*- coding: utf-8 -*-
"""12306 官方接续换乘联程下单，停在支付前一步。

参数结构以当前官网 lcquery_js.js / lcpassengerInfo_js.js 为准。此类只在
调用方明确要求开始抢票后使用；最终确认后的任何异常都按“订单状态未知”
处理，禁止上层直接重试或改抢其他方案。
"""
import ast
import datetime
import logging
import re
import time
import urllib.parse

from order import BASE, NeedManualCaptcha, OrderClient, OrderError, SEAT_CODE

log = logging.getLogger("ticket12306.transfer_order")

LC_QUERY_REFERER = "https://kyfw.12306.cn/otn/lcQuery/init"
LC_CONFIRM_REFERER = "https://kyfw.12306.cn/otn/lcConfirmPassenger/initLc"


class TransferOrderUnknown(OrderError):
    """最终确认已发出，不能安全断言没有生成订单。"""


def _js_string(html, name, required=True, default=""):
    match = re.search(
        r"(?:\bvar\s+)?" + re.escape(name) + r"\s*=\s*(['\"])(.*?)\1", html, re.S)
    if match:
        return match.group(2)
    if required:
        raise OrderError(f"联程确认页缺少 {name}")
    return default


def _js_array(html, name):
    match = re.search(r"\b" + re.escape(name) + r"\s*=\s*", html)
    if not match:
        raise OrderError(f"联程确认页缺少 {name}")
    start = match.end()
    if start >= len(html) or html[start] != "[":
        raise OrderError(f"联程确认页 {name} 不是数组")
    depth, quote, escaped, index = 0, "", False, start
    while index < len(html):
        char = html[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth == 0:
                raw = html[start:index + 1]
                normalized = re.sub(r"\bnull\b", "None", raw)
                normalized = re.sub(r"\btrue\b", "True", normalized)
                normalized = re.sub(r"\bfalse\b", "False", normalized)
                try:
                    return ast.literal_eval(normalized)
                except (ValueError, SyntaxError) as exc:
                    raise OrderError(f"联程确认页 {name} 解析失败") from exc
        index += 1
    raise OrderError(f"联程确认页 {name} 不完整")


class TransferOrderClient:
    def __init__(self, session):
        self.session = session
        self._passenger_client = OrderClient(session)
        self._final_started = False

    def _post(self, path, data, referer=LC_CONFIRM_REFERER):
        response = self.session.post(
            BASE + path, data=data, timeout=15,
            headers={"Referer": referer, "Origin": "https://kyfw.12306.cn",
                     "X-Requested-With": "XMLHttpRequest"})
        response.raise_for_status()
        try:
            return response.json()
        except ValueError as exc:
            raise OrderError(f"{path} 返回非 JSON，可能登录态失效或官网流程变化") from exc

    def _get(self, path, params=None, referer=LC_CONFIRM_REFERER):
        response = self.session.get(BASE + path, params=params, timeout=15,
                                    headers={"Referer": referer})
        response.raise_for_status()
        return response

    def submit_order_request(self, plan, date, req):
        secret = plan.get("lc_secret_str")
        if not secret:
            raise OrderError("该中转组合缺少官方联程标识 scretstr，已禁止拆成两笔订单")
        data = {
            # 先解码再由 requests 表单编码一次，避免 secretStr 双重编码。
            "secretStr": urllib.parse.unquote(secret),
            "train_date": date,
            "back_train_date": datetime.date.today().strftime("%Y-%m-%d"),
            "tour_flag": "lc",
            "purpose_codes": req.purpose,
            "query_from_station_name": req.from_station,
            "query_to_station_name": req.to_station,
            "_json_att": "",
        }
        result = self._post("/lcQuery/submitOrderRequest", data, LC_QUERY_REFERER)
        if not result.get("status"):
            raise OrderError("官方联程预订初始化失败")

    @staticmethod
    def _validate_forms(forms, plan):
        if not isinstance(forms, list) or len(forms) != 2:
            raise OrderError("联程确认页没有返回恰好两段车票，停止下单")
        for index, (form, leg) in enumerate(zip(forms, (plan["leg1"], plan["leg2"])), 1):
            query = form.get("queryLeftTicketRequestDTO") or {}
            expected = (leg.code, leg.train_no, leg.from_station_code, leg.to_station_code)
            actual = (query.get("station_train_code"), query.get("train_no"),
                      query.get("from_station"), query.get("to_station"))
            if actual != expected:
                raise OrderError(f"联程确认页第 {index} 段与所选方案不一致，停止下单")
            actual_date = str(query.get("train_date") or "").replace("-", "")
            if actual_date != leg.query_date.replace("-", ""):
                raise OrderError(f"联程确认页第 {index} 段乘车日期不一致，停止下单")
            for field in ("leftTicketStr", "train_location", "purpose_codes"):
                if not form.get(field):
                    raise OrderError(f"联程确认页第 {index} 段缺少 {field}")

    def init_order_page(self, plan):
        """POST 获取确认页 HTML；单独实现以避免把 HTML 当 JSON。"""
        response = self.session.post(
            BASE + "/lcConfirmPassenger/initLc", data={"_json_att": ""}, timeout=15,
            headers={"Referer": LC_QUERY_REFERER, "Origin": "https://kyfw.12306.cn"})
        response.raise_for_status()
        html = response.text
        token = _js_string(html, "globalRepeatSubmitToken")
        forms = _js_array(html, "ticketInfoForPassengerForm")
        self._validate_forms(forms, plan)
        context = {
            "token": token, "forms": forms,
            "key": _js_string(html, "key_check_isChange_lc"),
            "train_location": _js_string(html, "train_location_lc", required=False,
                                         default=forms[0]["train_location"]),
            "purpose_codes": _js_string(html, "purpose_codes_lc", required=False,
                                        default=forms[0]["purpose_codes"]),
            "tour_flag": _js_string(html, "tour_flag_lc", required=False, default="lc"),
            "is_async": _js_string(html, "isAsync_lc", required=False,
                                   default=str(forms[0].get("isAsync") or "0")),
        }
        if context["tour_flag"] != "lc":
            raise OrderError("确认页旅程类型不是 lc，停止下单")
        return context

    @staticmethod
    def build_passenger_ticket_str(passengers):
        """与官网 getpassengerTickets() 一致；联程席别由 oldPassengerStr 分段指定。"""
        values = []
        for passenger in passengers:
            values.append(
                f",0,{passenger['passenger_type']},{passenger['passenger_name']},"
                f"{passenger['passenger_id_type_code']},{passenger['passenger_id_no']},"
                f"{passenger.get('mobile_no') or ''},"
                f"{'Y' if passenger.get('save_status') else 'N'},{passenger['allEncStr']}")
        return "_".join(values)

    @staticmethod
    def build_seat_select(forms, seats):
        """官网 getSeatTypeSelect()：每段车次、席别码、席别名、日期、发到站。"""
        values = []
        for form, seat in zip(forms, seats):
            query = form["queryLeftTicketRequestDTO"]
            detail = form["queryLeftNewDetailDTO"]
            values.append(",".join([
                detail["station_train_code"], SEAT_CODE[seat], seat, query["train_date"],
                detail["from_station_telecode"], detail["to_station_telecode"],
            ]) + "#")
        return "".join(values)

    @staticmethod
    def build_choose_seats(forms):
        """未启用具体座位偏好时，每段使用官网的 * 标记。"""
        return "".join(form["queryLeftTicketRequestDTO"]["station_train_code"] + "_*#"
                       for form in forms)

    @staticmethod
    def build_queue_data(forms, seats):
        values = []
        for form, seat in zip(forms, seats):
            query = form["queryLeftTicketRequestDTO"]
            values.append("|".join([
                query["train_date"], query["train_no"], query["station_train_code"],
                SEAT_CODE[seat], query["from_station"], query["to_station"],
                query["ypInfoDetail"], "00", seat, form["train_location"],
            ]) + "#")
        return "".join(values)

    def check_order_info(self, context, passenger_ticket_str, seat_select):
        data = {
            "cancel_flag": "2", "bed_level_order_num": "000000000000000000000000000000",
            "passengerTicketStr": passenger_ticket_str, "oldPassengerStr": seat_select,
            "tour_flag": context["tour_flag"], "randCode": "", "sessionId": "",
            "sig": "", "scene": "nc_login", "_json_att": "",
            "REPEAT_SUBMIT_TOKEN": context["token"],
        }
        result = self._post("/lcConfirmPassenger/checkOrderInfo", data)
        detail = result.get("data") or {}
        if not detail.get("submitStatus"):
            raise OrderError(f"联程订单检查失败: {detail.get('errMsg') or '官网未接受订单信息'}")
        if detail.get("ifShowPassCode") == "Y":
            raise NeedManualCaptcha("12306 联程订单要求验证码，需要人工介入")
        return int(detail.get("ifShowPassCodeTime") or 0) / 1000.0

    def get_queue_count(self, context, seats):
        result = self._post("/lcConfirmPassenger/getQueueCount", {
            "dataStr": self.build_queue_data(context["forms"], seats),
            "_json_att": "", "REPEAT_SUBMIT_TOKEN": context["token"],
        })
        if not result.get("status"):
            raise OrderError("联程排队查询失败")
        rows = (result.get("data") or {}).get("resultDtoList")
        if not isinstance(rows, list) or len(rows) != 2:
            raise OrderError("联程排队查询没有返回两段结果")
        if any(str(row.get("op_2")).lower() == "true" for row in rows):
            raise OrderError("至少一段排队人数已超过余票，请改选其他联程方案")

    def confirm_order(self, context, passenger_ticket_str, seat_select, wait_s):
        forms = context["forms"]
        data = {
            "passengerTicketStr": passenger_ticket_str, "oldPassengerStr": seat_select,
            "randCode": "", "purpose_codes": context["purpose_codes"],
            "key_check_isChange": context["key"],
            "train_location": context["train_location"], "is_jy": "0", "is_cj": "N",
            "choose_seats": self.build_choose_seats(forms), "seatDetailType": "",
            "roomType": "00", "_json_att": "", "REPEAT_SUBMIT_TOKEN": context["token"],
        }
        is_async = str(context["is_async"]) == "1"
        if is_async:
            data.update(leftTicketStr=forms[0]["leftTicketStr"], encryptedData="")
            path = "/lcConfirmPassenger/confirmLCForQueue"
        else:
            data["tour_flag"] = context["tour_flag"]
            path = "/lcConfirmPassenger/confirmSingle"
        time.sleep(min(wait_s, 3))
        self._final_started = True
        result = self._post(path, data)
        detail = result.get("data") or {}
        if not result.get("status") or not detail.get("submitStatus"):
            raise OrderError("官网未明确接受联程最终确认")
        return detail, is_async

    def wait_order_result(self, max_poll=25):
        for _ in range(max_poll):
            response = self._get("/confirmPassenger/queryOrderWaitTime", params={
                "random": int(time.time() * 1000), "tourFlag": "lc", "_json_att": ""})
            detail = (response.json().get("data") or {})
            if detail.get("queryOrderWaitTimeStatus") is False:
                raise OrderError("联程排队状态不可用")
            wait_time = detail.get("waitTime")
            if wait_time == -1:
                if detail.get("orderId"):
                    return detail["orderId"]
                raise OrderError("联程排队结束但未返回订单号")
            if isinstance(wait_time, (int, float)) and wait_time < -1 and wait_time != -100:
                raise OrderError("联程排队返回失败状态")
            time.sleep(2)
        raise OrderError("联程排队超时")

    def result_order(self, order_id, token):
        result = self._post("/lcConfirmPassenger/resultOrderForLCQueue", {
            "orderSequence_no": order_id, "_json_att": "", "REPEAT_SUBMIT_TOKEN": token})
        if not result.get("status") or not (result.get("data") or {}).get("submitStatus"):
            raise OrderError("联程订单结果未明确确认")
        return order_id

    def place_order(self, plan, date, req, passenger_names):
        """一次提交官方两段联程；返回 (订单号或空串, (第一段席别, 第二段席别))。"""
        self._final_started = False
        seats = (plan["seat1"], plan["seat2"])
        try:
            self.submit_order_request(plan, date, req)
            context = self.init_order_page(plan)
            passengers = self._passenger_client.get_passengers(passenger_names)
            ticket_str = self.build_passenger_ticket_str(passengers)
            seat_select = self.build_seat_select(context["forms"], seats)
            wait_s = self.check_order_info(context, ticket_str, seat_select)
            self.get_queue_count(context, seats)
            detail, is_async = self.confirm_order(context, ticket_str, seat_select, wait_s)
            if is_async and str(detail.get("isAsync")) == "1":
                order_id = self.result_order(self.wait_order_result(), context["token"])
            else:
                # 同步分支由官网直接跳支付页；没有订单号时不臆造，也不重复查询提交。
                order_id = str(detail.get("orderId") or "")
            log.info("官方联程订单已接受，停在支付前一步")
            return order_id, seats
        except NeedManualCaptcha:
            raise
        except TransferOrderUnknown:
            raise
        except Exception as exc:
            if self._final_started:
                raise TransferOrderUnknown(
                    "联程最终确认已发出，但结果状态不明；必须先核对未完成订单，禁止自动重试") from exc
            if isinstance(exc, OrderError):
                raise
            raise OrderError(f"联程下单在最终确认前失败: {type(exc).__name__}") from exc
