"""
易支付异步回调 /pay/notify（GET，兼容 POST 表单）。借用自 Laiqingde/embyboss。

不挂 verify_token：网关不知道 bot token。安全完全依赖以下校验（按顺序）：
通道已配置 → 验签（商户 key）→ pid 一致 → trade_status 成功 → 订单号 / 金额 → handle_paid（锁单、核对金额、幂等）。
与原版不同：总开关关闭时仍处理验签通过的到账（关开关前下的单照样不丢钱），只是不再接受新订单。
反向代理只放行这一个路径。

响应：网关只看正文是否为 success，非 success 会按其策略重推。
- 成功或幂等命中：200 success；trade_status 非成功：200 success（不改订单）
- 通道未配置：403 fail；验签 / pid / 参数 / 未知订单 / 金额不符：400 fail；内部错误：500 fail
日志只记订单号和结果，不记完整查询串（含 sign）。
"""
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from bot import LOGGER
from bot.payments import service
from bot.payments.base import log_safe
from bot.payments.epay_gateway import is_notify_success, verify

route = APIRouter()

SUCCESS = "success"
FAIL = "fail"


def _reply(ok: bool, status_code: int = 200) -> PlainTextResponse:
    return PlainTextResponse(SUCCESS if ok else FAIL, status_code=status_code)


async def _collect_params(request: Request) -> dict:
    params = dict(request.query_params)
    if request.method == "POST":
        try:
            form = await request.form()
            params.update({k: v for k, v in form.items() if isinstance(v, str)})
        except Exception:  # noqa: BLE001  非表单正文忽略
            pass
    return params


@route.api_route("/notify", methods=["GET", "POST"], response_class=PlainTextResponse)
async def pay_notify(request: Request):
    pay = service.pay_config()
    params = await _collect_params(request)
    out_trade_no = str(params.get("out_trade_no") or "")[:64]
    no_log = log_safe(out_trade_no, 64)

    key = pay.key_value()
    if not key or not pay.pid:
        LOGGER.warning(f"支付回调被拒：支付通道未配置 out_trade_no={no_log}")
        return _reply(False, 403)
    if not verify(params, key):
        LOGGER.warning(f"支付回调被拒：验签失败 out_trade_no={no_log}")
        return _reply(False, 400)
    if str(params.get("pid", "")) != str(pay.pid):
        LOGGER.warning(f"支付回调被拒：pid 不符 out_trade_no={no_log}")
        return _reply(False, 400)
    if not is_notify_success(params):
        LOGGER.info(f"支付回调非成功状态，忽略 out_trade_no={no_log} "
                    f"trade_status={log_safe(params.get('trade_status'), 32)}")
        return _reply(True)
    if not out_trade_no or not params.get("money"):
        LOGGER.warning("支付回调被拒：缺少 out_trade_no 或 money")
        return _reply(False, 400)

    result = await service.handle_paid(out_trade_no=out_trade_no, trade_no=params.get("trade_no"),
                                       money=params.get("money"), pay_type=params.get("type"),
                                       notify_raw=params, source=service.SOURCE_NOTIFY)
    LOGGER.info(f"支付回调处理完成 out_trade_no={no_log} result={result}")
    if result in service.OK_RESULTS:
        return _reply(True)
    if result == service.RESULT_ERROR:
        return _reply(False, 500)
    return _reply(False, 400)
