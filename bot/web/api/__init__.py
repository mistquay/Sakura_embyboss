#! /usr/bin/python3
# -*- coding: utf-8 -*-
"""
__init__.py - 
Author:susu
Date:2024/8/27
"""
from fastapi import APIRouter, Request, HTTPException, Depends
from .webhook.favorites import router as favorites_router
from .webhook.media import router as media_router
from .webhook.client_filter import router as client_filter_router
from .webhook.line_report import router as line_report_router
from .user_info import route as user_info_route
from .login import router as login_router
from .pay import route as pay_route
from bot import bot_token, LOGGER, api as config_api
from bot.func_helper.log_redact import match_webhook_token

emby_api_route = APIRouter(prefix="/emby", tags=["对接Emby的接口"])
user_api_route = APIRouter(prefix="/user", tags=["对接用户信息的接口"])
auth_api_route = APIRouter(prefix="/auth", tags=["用户认证接口"])
# 易支付回调：网关不知道 bot token，不挂 verify_token，靠验签（V2 平台公钥 RSA / V1 商户密钥 MD5）；反代只放行 /pay/notify
# USDT 回调 /pay/usdt/notify：只给同一 docker 网络里的 BEpusdt 用，靠 BEpusdt 对接令牌 MD5 验签 + 向 BEpusdt 查单二次确认
pay_api_route = APIRouter(prefix="/pay", tags=["支付回调"])

async def verify_token(request: Request):
    """验证API请求的token"""
    try:
        # 从URL参数中获取token
        token = request.query_params.get("token")
        if not token:
            raise HTTPException(status_code=401, detail="No token provided")
        # 验证token是否与bot token匹配
        if token != bot_token:
            LOGGER.warning(f"API 口令不对：{request.url.path}")
            raise HTTPException(status_code=403, detail="Invalid token")
        return True
    except HTTPException:
        raise
    except Exception as e:
        LOGGER.error(f"Token verification error: {str(e)}")
        raise HTTPException(status_code=500, detail="Token verification failed")


async def verify_webhook_token(request: Request):
    """Emby / FYMS webhook 的口令校验：优先认 api.webhook_secret，过渡期内仍接受 bot_token（见 schemas.API）。"""
    token = request.query_params.get("token")
    if not token:
        raise HTTPException(status_code=401, detail="No token provided")
    secret = getattr(config_api, "webhook_secret", None)
    matched = match_webhook_token(
        token, bot_token=bot_token, webhook_secret=secret,
        accept_bot_token=getattr(config_api, "webhook_accept_bot_token", True),
    )
    if matched is None:
        LOGGER.warning(f"webhook 口令不对：{request.url.path}")
        raise HTTPException(status_code=403, detail="Invalid token")
    if matched == "bot_token" and secret:
        # 已配专用口令但发送方还在用 bot_token：提示去换地址（不打印口令本身）
        LOGGER.warning(f"webhook 仍在用 bot_token 校验：{request.url.path}，请把发送方地址换成 webhook_secret")
    return True


emby_api_route.include_router(
    favorites_router,
    dependencies=[Depends(verify_webhook_token)]
)
emby_api_route.include_router(
    media_router,
    dependencies=[Depends(verify_webhook_token)]
)
emby_api_route.include_router(
    client_filter_router,
    dependencies=[Depends(verify_webhook_token)]
)
emby_api_route.include_router(
    line_report_router,
)
user_api_route.include_router(
    user_info_route,
    dependencies=[Depends(verify_token)]
)
auth_api_route.include_router(
    login_router,
    dependencies=[Depends(verify_token)]
)
pay_api_route.include_router(pay_route)
