# -*- coding: utf-8 -*-
"""真实下单链路的人工测试，默认不执行、不包含任何乘车人信息。

警告：这会提交真实未支付订单。只有确需验证且愿意立即人工核对/取消时才运行。
请先设置环境变量，再显式执行本文件；不要在普通单元测试中运行。
"""
import logging
import os

from auth import load_session, open_unpaid_order_page
from order import NeedManualCaptcha, OrderClient, OrderError
from planner import Requirement
from query import QueryClient

log = logging.getLogger("live-order-test")


def main():
    if os.environ.get("TICKET12306_ENABLE_LIVE_ORDER_TEST") != "YES_I_UNDERSTAND":
        raise SystemExit(
            "安全保护：未执行真实下单。若确需人工验证，请设置 "
            "TICKET12306_ENABLE_LIVE_ORDER_TEST=YES_I_UNDERSTAND 后显式运行本文件。"
        )
    passenger = os.environ.get("TICKET12306_TEST_PASSENGER", "").strip()
    if not passenger:
        raise SystemExit("请通过 TICKET12306_TEST_PASSENGER 提供账号中已有的乘车人姓名")

    date = os.environ.get("TICKET12306_TEST_DATE", "").strip()
    origin = os.environ.get("TICKET12306_TEST_FROM", "").strip()
    destination = os.environ.get("TICKET12306_TEST_TO", "").strip()
    if not all((date, origin, destination)):
        raise SystemExit("请设置 TEST_DATE、TEST_FROM、TEST_TO 对应的完整环境变量名见 README")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    session = load_session()
    if not session:
        raise SystemExit("登录态无效，请先扫码登录")
    order_client = OrderClient(session)
    query_client = QueryClient(min_interval=0.5, max_interval=1.0)
    req = Requirement(from_station=origin, to_station=destination, seat_prefs=["二等座"])
    trains = query_client.query(date, origin, destination)
    candidates = [t for t in trains if t.can_web_buy and t.has_seat("二等座")]
    log.info("共 %d 个车次，%d 个有二等座余票", len(trains), len(candidates))
    if not candidates:
        raise SystemExit("没有可试单的车次")

    train = candidates[0]
    log.info("选定试单车次：%s", train.summary())
    try:
        order_id, seat = order_client.place_order(train, date, req, [passenger])
        log.info("已生成真实未支付订单，席别：%s", seat)
        print("请立即在未完成订单页核对，并按你的实际需要取消或支付；程序不会代付。")
        open_unpaid_order_page()
    except NeedManualCaptcha as exc:
        print(f"触发验证码：{exc}；请人工处理。")
        open_unpaid_order_page()
    except OrderError as exc:
        print(f"下单失败：{exc}")


if __name__ == "__main__":
    main()
