"""pay 配置：默认关闭、密钥不出现在 repr / str、写回 config.json 时保留明文、其余字段的 json 输出不变。"""
import json

import pytest

from bot.schemas.schemas import Config, Pay
from conftest import KEY, ROOT


def example_config() -> dict:
    import re
    text = (ROOT / "config_example.json").read_text(encoding="utf-8")
    text = re.sub(r'"owner":\s*x+', '"owner": 1000', text)
    text = re.sub(r"-100x+", "-1001", text)
    return json.loads(text)


def test_default_off():
    pay = Pay()
    assert pay.status is False and pay.gateway_ready() is False
    assert pay.pay_types == ["alipay", "wxpay"] and pay.order_expire_minutes == 15


def test_key_hidden_but_saved(tmp_path, monkeypatch):
    data = example_config()
    data["pay"] = {"status": True, "gateway_url": "https://pay.example.com", "pid": 1001, "key": KEY,
                   "notify_domain": "bot.example.com"}
    cfg = Config(**data)
    assert KEY not in repr(cfg) and KEY not in str(cfg.pay) and cfg.pay.pid == "1001"
    assert cfg.pay.key_value() == KEY and cfg.pay.gateway_ready()
    monkeypatch.chdir(tmp_path)
    cfg.save_config()
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["pay"]["key"] == KEY
    assert Config.load_config().pay.key_value() == KEY


def test_json_dump_matches_python_dump_for_other_fields():
    cfg = Config(**example_config())
    a, b = cfg.model_dump(), cfg.model_dump(mode="json")
    a.pop("pay"), b.pop("pay")
    assert json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True)


@pytest.mark.parametrize("bad", [{"order_expire_minutes": 0}, {"pay_types": ["qqpay"]}])
def test_invalid_values(bad):
    with pytest.raises(ValueError):
        Pay(**bad)


def test_empty_key_is_none():
    assert Pay(key="").key is None
