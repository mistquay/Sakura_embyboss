"""
易支付异步回调 /pay/notify（GET，兼容 POST 表单）。借用自 Laiqingde/embyboss，增加 V2（RSA）验签。

不挂 verify_token：网关不知道 bot token。安全完全依赖以下校验（按顺序）：
通道已配置 → 验签 → pid 一致 → trade_status 成功 → 订单号 / 金额 → handle_paid（锁单、核对金额、幂等）。
验签方式只看 config.json 的 pay.version，不看请求里的 sign_type：
- v2：只认平台公钥的 RSA 签名（sign_type 传了就必须是 RSA）。哪怕 config.json 里还留着 V1 的 key，MD5 签名也一律拒绝。
- v1：商户密钥 MD5 签名。
V2 额外规则（来自平台文档 / 官方 SDK，见 bot/payments/epay_v2_gateway.py）：
- 文档的回调参数表里没有 trade_status，官方 SDK 示例却按 trade_status == TRADE_SUCCESS 判断。所以：带了且不是
  TRADE_SUCCESS → 忽略；没带 → 不信回调里的状态，改为向网关查单确认（查单结果同样验签）。
- 时间戳超出 300 秒（SDK 的规则）的回调不直接采信，同样改为查单确认，不会因为平台重推旧通知而丢单。
与原版不同：总开关关闭时仍处理验签通过的到账（关开关前下的单照样不丢钱），只是不再接受新订单。
反向代理只放行这一个路径。

响应：网关只看正文是否为 success，非 success 会按其策略重推。
- 成功或幂等命中：200 success；trade_status 非成功：200 success（不改订单）
- 通道未配置 / 公钥格式不对：403 fail；验签 / pid / 参数 / 未知订单 / 金额不符 / 查单未支付：400 fail；内部错误：500 fail
日志只记订单号和结果，不记完整查询串（含 sign）。

USDT（自建 BEpusdt）回调 /pay/usdt/notify（POST JSON），只给内网的 BEpusdt 用（pay.usdt.notify_url 填 docker
网络内地址，不经公网）。校验：通道已配置令牌 → MD5 签名（BEpusdt 对接令牌）→ 订单号 / trade_id / 金额 / 数额 / 地址
→ 向 BEpusdt 查单二次确认 → handle_paid（锁单、幂等）。详见 bot/payments/usdt_service.py。
响应：已处理 / 幂等 / 等待中 / 超时：200 ok；令牌未配置：403；验签或参数 / 订单 / 金额不对：400；查单失败或内部错误：500
（BEpusdt 只看 HTTP 200，失败时按退避重推）。
"""
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from bot import LOGGER
from bot.payments import bepusdt_gateway, epay_v2_gateway, service, usdt_service
from bot.payments.base import PaymentConfigError, log_safe
from bot.payments.epay_gateway import is_notify_success, verify

route = APIRouter()

SUCCESS = "success"
FAIL = "fail"
_verifier_cache = {}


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


def _v2_verifier(public_key: str) -> epay_v2_gateway.NotifyVerifier:
    # 公钥只解析一次；换了公钥（重启后）自然换新的
    verifier = _verifier_cache.get(public_key)
    if verifier is None:
        verifier = epay_v2_gateway.NotifyVerifier(public_key)
        _verifier_cache.clear()
        _verifier_cache[public_key] = verifier
    return verifier


def _check_signature(pay, params: dict, no_log: str):
    """按配置的版本验签。返回 None 表示通过，否则返回要回给网关的响应。"""
    if pay.is_v2():
        public_key = pay.platform_public_key_value()
        if not public_key or not pay.pid:
            LOGGER.warning(f"支付回调被拒：V2 支付通道未配置 out_trade_no={no_log}")
            return _reply(False, 403)
        try:
            verifier = _v2_verifier(public_key)
        except PaymentConfigError as e:
            LOGGER.warning(f"支付回调被拒：{log_safe(e, 200)} out_trade_no={no_log}")
            return _reply(False, 403)
        if not verifier.verify(params):
            LOGGER.warning(f"支付回调被拒：V2 验签失败 out_trade_no={no_log} "
                           f"sign_type={log_safe(params.get('sign_type'), 16)}")
            return _reply(False, 400)
        return None
    key = pay.key_value()
    if not key or not pay.pid:
        LOGGER.warning(f"支付回调被拒：支付通道未配置 out_trade_no={no_log}")
        return _reply(False, 403)
    if not verify(params, key):
        LOGGER.warning(f"支付回调被拒：验签失败 out_trade_no={no_log}")
        return _reply(False, 400)
    return None


def _reply_for(result: str) -> PlainTextResponse:
    if result in service.OK_RESULTS:
        return _reply(True)
    if result == service.RESULT_ERROR:
        return _reply(False, 500)
    return _reply(False, 400)


async def _confirm_by_query(out_trade_no: str, no_log: str, why: str) -> PlainTextResponse:
    """V2 回调验签通过但不能直接采信（没有 trade_status / 时间戳过期）：向网关查单确认，查单结果同样验签。"""
    LOGGER.info(f"支付回调{why}，改为查单确认 out_trade_no={no_log}")
    try:
        result = await service.confirm_by_query(out_trade_no)
    except Exception as e:  # noqa: BLE001  查单失败让网关稍后重推；对账任务也会继续查
        LOGGER.warning(f"支付回调查单确认失败 out_trade_no={no_log}: {type(e).__name__}")
        return _reply(False, 500)
    LOGGER.info(f"支付回调处理完成（查单确认）out_trade_no={no_log} result={result}")
    return _reply_for(result)


@route.api_route("/notify", methods=["GET", "POST"], response_class=PlainTextResponse)
async def pay_notify(request: Request):
    pay = service.pay_config()
    params = await _collect_params(request)
    out_trade_no = str(params.get("out_trade_no") or "")[:64]
    no_log = log_safe(out_trade_no, 64)

    refused = _check_signature(pay, params, no_log)
    if refused is not None:
        return refused
    if str(params.get("pid", "")) != str(pay.pid):
        LOGGER.warning(f"支付回调被拒：pid 不符 out_trade_no={no_log}")
        return _reply(False, 400)
    has_status = "trade_status" in params
    if (has_status or not pay.is_v2()) and not is_notify_success(params):
        LOGGER.info(f"支付回调非成功状态，忽略 out_trade_no={no_log} "
                    f"trade_status={log_safe(params.get('trade_status'), 32)}")
        return _reply(True)
    if not out_trade_no or not params.get("money"):
        LOGGER.warning("支付回调被拒：缺少 out_trade_no 或 money")
        return _reply(False, 400)
    if pay.is_v2():
        if not has_status:
            return await _confirm_by_query(out_trade_no, no_log, "未带 trade_status")
        if not epay_v2_gateway.timestamp_fresh(params):
            return await _confirm_by_query(out_trade_no, no_log, "时间戳超出 300 秒")

    result = await service.handle_paid(out_trade_no=out_trade_no, trade_no=params.get("trade_no"),
                                       money=params.get("money"), pay_type=params.get("type"),
                                       notify_raw=params, source=service.SOURCE_NOTIFY)
    LOGGER.info(f"支付回调处理完成 out_trade_no={no_log} result={result}")
    return _reply_for(result)


USDT_NOTIFY_MAX_BODY = 16 * 1024


@route.post("/usdt/notify", response_class=PlainTextResponse)
async def usdt_notify(request: Request):
    pay = service.pay_config()
    token = pay.usdt.api_token_value()
    if not token:
        LOGGER.warning("USDT 回调被拒：pay.usdt.api_token 未配置")
        return PlainTextResponse(FAIL, status_code=403)
    body = await request.body()
    if len(body) > USDT_NOTIFY_MAX_BODY:
        LOGGER.warning(f"USDT 回调被拒：正文过大 {len(body)} 字节")
        return PlainTextResponse(FAIL, status_code=400)
    params = bepusdt_gateway.parse_notify(body, token)
    if params is None:
        LOGGER.warning("USDT 回调被拒：不是 JSON 或验签失败")
        return PlainTextResponse(FAIL, status_code=400)
    result = await usdt_service.handle_notify(params)
    if result in (usdt_service.NOTIFY_OK, usdt_service.NOTIFY_IGNORED):
        return PlainTextResponse("ok")
    if result == usdt_service.NOTIFY_RETRY:
        return PlainTextResponse(FAIL, status_code=500)
    return PlainTextResponse(FAIL, status_code=400)
