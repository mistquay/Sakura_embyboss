"""商品管理面板的输入解析（纯函数，便于测试）。"""
from typing import Dict

from bot.sql_helper import sql_pay

FORM_TEMPLATE = ("名称：月卡\n"
                 "类型：通用\n"
                 "时长：30\n"
                 "价格：9.90\n"
                 "库存：-\n"
                 "限购：-\n"
                 "排序：0\n"
                 "说明：-\n"
                 "体验服：-")

FORM_HELP = ("· 类型：注册（没号的人买）/ 续期（有号的人买）/ 通用（没号开号、有号续期）\n"
             "  白名单：永久白名单（有号直接升白名单，没号开号后即白名单），时长写「永久」或不写\n"
             "  体验服注册 / 体验服续期 / 体验服通用：同上，作用在下面「体验服」填的那台体验服\n"
             "· 时长：天数，或写「永久」（到期时间设为 2099 年，没有别的特殊待遇；体验服商品不能永久）\n"
             "· 体验服：体验服编号（config.json 里 xservers 的 id），只有体验服商品填，主服商品写「-」\n"
             "· 体验服商品不写说明时，默认写上「到期自动删除；主服被封或删号时体验号跟着处理」\n"
             "· 价格：元，最多两位小数\n"
             "· 库存 / 限购：写「-」表示不限\n"
             "· 名称、类型、时长、价格必填，其余可省略")

_FIELD_ALIASES = {
    "名称": "name", "类型": "kind", "时长": "days", "价格": "price", "库存": "stock",
    "限购": "per_user_limit", "每人限购": "per_user_limit", "排序": "sort", "说明": "description",
    "体验服": "server_id",
}

# 编辑单个字段时 callback 里的字段代号 → (模型字段, 显示名)
EDIT_FIELDS = {
    "name": ("name", "名称"), "kind": ("kind", "类型"), "days": ("days", "时长"), "price": ("price", "价格"),
    "stock": ("stock", "库存"), "limit": ("per_user_limit", "每人限购"), "sort": ("sort", "排序"),
    "desc": ("description", "说明"), "xsid": ("server_id", "体验服"),
}


def parse_field(field: str, value: str):
    """把一个字段的文本输入转成已校验的值。field 为模型字段名。不合法抛 ValueError。"""
    if field == "name":
        return sql_pay.clean_name(value)
    if field == "kind":
        return sql_pay.parse_kind(value)
    if field == "days":
        return sql_pay.parse_days(value)
    if field == "price":
        return sql_pay.parse_price(value)
    if field == "stock":
        return sql_pay.parse_optional_int(value, "库存", 0)
    if field == "per_user_limit":
        return sql_pay.parse_optional_int(value, "限购", 1)
    if field == "sort":
        number = sql_pay.parse_optional_int(value, "排序", -100000)
        return number or 0
    if field == "description":
        return sql_pay.clean_description(value)
    if field == "server_id":
        return sql_pay.clean_server_id(value)
    raise ValueError(f"未知字段 {field}")


def parse_product_form(text: str) -> Dict:
    """解析「名称：xx」每行一项的表单，返回 create_product 的关键字参数。"""
    values = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        sep = "：" if "：" in line else ":"
        if sep not in line:
            raise ValueError(f"这一行缺少冒号：{line}")
        key, value = line.split(sep, 1)
        field = _FIELD_ALIASES.get(key.strip())
        if field is None:
            raise ValueError(f"不认识的项目：{key.strip()}")
        values[field] = parse_field(field, value.strip())
    # days 合法值可能是 None（永久），所以按「有没有这个键」判断是否填写；白名单商品没有时长，可以不写
    if values.get("kind") == sql_pay.KIND_WHITELIST:
        values.setdefault("days", None)
    missing = [name for name in ("名称", "类型", "时长", "价格") if _FIELD_ALIASES[name] not in values]
    if missing:
        raise ValueError(f"缺少：{'、'.join(missing)}")
    sql_pay.validate_product(values["kind"], values["days"], values.get("server_id"))
    if values.get("server_id"):
        from bot.payments.xserver_goods import xs_config
        if xs_config(values["server_id"]) is None:
            raise ValueError(f"体验服「{values['server_id']}」不存在或未启用")
    return values
