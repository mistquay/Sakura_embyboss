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


# ---------- owner：单个整数或列表 ----------

def test_owner_single_int_kept_as_int(tmp_path, monkeypatch):
    data = example_config()
    data["owner"] = 1000
    data["admins"] = [1000, 9]
    cfg = Config(**data)
    assert cfg.owner_ids() == [1000] and cfg.admins == [9]
    monkeypatch.chdir(tmp_path)
    cfg.save_config()
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["owner"] == 1000  # 原来的单个整数不被改写成列表


def test_owner_list_recognised_and_kept(tmp_path, monkeypatch):
    data = example_config()
    data["owner"] = [1000, 2000]
    data["admins"] = [2000, 9]
    cfg = Config(**data)
    assert cfg.owner_ids() == [1000, 2000] and cfg.admins == [9]
    monkeypatch.chdir(tmp_path)
    cfg.save_config()
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["owner"] == [1000, 2000]
    assert Config.load_config().owner_ids() == [1000, 2000]


def test_owner_invalid_values():
    data = example_config()
    for bad in ([], "abc", [1, "x"]):
        data["owner"] = bad
        with pytest.raises(ValueError):
            Config(**data)


def test_normalize_owner_ids():
    from bot.schemas.schemas import normalize_owner_ids
    assert normalize_owner_ids(5) == [5]
    assert normalize_owner_ids([5, 6, 5]) == [5, 6]
    assert 7 not in normalize_owner_ids([5, 6])


def test_config_without_pay_section_uses_defaults(tmp_path, monkeypatch):
    """线上 config.json 没有 pay 段：照常加载，付费功能关闭，其它字段不受影响。"""
    data = example_config()
    data.pop("pay", None)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    cfg = Config.load_config()
    assert cfg.pay.status is False and cfg.pay.gateway_ready() is False and cfg.pay.key is None
    cfg.save_config()  # Bot 启动时会 save_config()：写出默认 pay 段，状态仍是关闭
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["pay"]["status"] is False and saved["pay"]["key"] is None
    assert saved["owner"] == data["owner"]
