"""
新增按钮的 callback_data 不会被现有未锚定的 regex（create / members / exchange 等）吞掉，且都在 64 字节内；
商品表单解析。
"""
import re

import pytest

from bot.payments.product_form import parse_product_form
from conftest import ROOT

NO = "20261210120000" + "ab12cd34ef56ab78"
PAY_DATA = [
    "pay:buy", "pay:p:12", "pay:t:12:alipay", "pay:t:12:wxpay", f"pay:x:{NO}", f"pay:go:{NO}",
    "payp:list", "payp:v:3", "payp:new", "payp:e:3:name", "payp:e:3:kind", "payp:e:3:days", "payp:e:3:price",
    "payp:e:3:stock", "payp:e:3:limit", "payp:e:3:sort", "payp:e:3:desc", "payp:tg:3", "payp:del:3",
    "payp:delok:3", "paycfg:m", "paycfg:st", "paycfg:exp", "paycfg:pt:alipay", "paycfg:pt:wxpay",
    "payo:m", "payo:l:all:1", "payo:l:paid:2", "payo:l:fulfilled:1", "payo:l:cancelled:1", "payo:l:expired:1",
    "payo:l:failed:1", "payo:l:pending:1", "payo:man:1", "payo:man:12", "pay:xs:74657374", "payp:e:3:xsid", "payo:q", f"payo:v:{NO}", f"payo:gq:{NO}", f"payo:rt:{NO}",
    f"payo:cl:{NO}", f"payo:clok:{NO}", f"payo:mp:{NO}", f"payo:mpok:{NO}",
    # USDT
    "pay:u:12", "pay:uc:12:usdt.trc20", "pay:uc:12:usdt.bep20", "pay:uc:12:usdt.polygon", "pay:uc:12:usdt.solana",
    "pay:uc:12:usdc.arbitrum", "paycfg:u", "paycfg:ust", "paycfg:uc:usdt.trc20", "paycfg:uc:usdc.arbitrum",
    "paycfg:umk", "paycfg:umk:-2", "paycfg:umk:5", "paycfg:umin", "paycfg:umin:100", "paycfg:umin:in",
    "paycfg:uexp", "paycfg:uexp:30", "paycfg:uck", "payo:lu:1", "payo:lu:12",
    # 商品向导
    "payp:txt", "payp:w:a1b2c3:k:5", "payp:w:a1b2c3:s:0", "payp:w:a1b2c3:d:365", "payp:w:a1b2c3:d:p",
    "payp:w:a1b2c3:p:6", "payp:w:a1b2c3:n:d", "payp:w:a1b2c3:q:5", "payp:w:a1b2c3:l:4", "payp:w:a1b2c3:o:4",
    "payp:w:a1b2c3:x:d", "payp:w:a1b2c3:i:d", "payp:w:a1b2c3:e:k", "payp:w:a1b2c3:b", "payp:w:a1b2c3:c",
    "payp:w:a1b2c3:v", "payp:w:a1b2c3:ok:1", "payp:w:a1b2c3:ok:0",
]
PAY_MODULES = {"pay_panel.py", "pay_product_panel.py", "pay_admin_panel.py"}
_REGEX_CALL = re.compile(r"filters\.regex\(\s*(r?f?)(['\"])(.*?)\2")


def existing_patterns():
    found = []
    for path in (ROOT / "bot").rglob("*.py"):
        if path.name in PAY_MODULES:
            continue
        for prefix, _, pattern in _REGEX_CALL.findall(path.read_text(encoding="utf-8")):
            if "f" in prefix:
                continue
            found.append((path.name, pattern))
    return found


def test_no_existing_handler_swallows_pay_callbacks():
    patterns = existing_patterns()
    assert len(patterns) > 50  # 确认确实扫到了
    hits = [(data, name, pat) for data in PAY_DATA for name, pat in patterns if re.search(pat, data)]
    assert hits == []


def test_callback_data_within_telegram_limit():
    assert max(len(d.encode()) for d in PAY_DATA) <= 64


def test_pay_handlers_are_anchored():
    for name in PAY_MODULES:
        src = (ROOT / "bot" / "modules" / "panel" / name).read_text(encoding="utf-8")
        for prefix, _, pattern in _REGEX_CALL.findall(src):
            assert pattern.startswith("^"), (name, pattern)


def test_product_form_parse():
    values = parse_product_form("名称：永久卡\n类型：注册\n时长：永久\n价格：0.01\n库存：-\n限购：1\n说明：测试")
    assert values["days"] is None and values["kind"] == "register" and str(values["price"]) == "0.01"
    assert values["stock"] is None and values["per_user_limit"] == 1 and values["description"] == "测试"


@pytest.mark.parametrize("text", ["名称：a\n类型：注册\n价格：1", "名称：a\n类型：别的\n时长：1\n价格：1", "乱写"])
def test_product_form_rejects(text):
    with pytest.raises(ValueError):
        parse_product_form(text)
