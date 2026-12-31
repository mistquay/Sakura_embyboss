import json
import os
from threading import Lock
from decimal import Decimal, InvalidOperation
from pydantic import BaseModel, Field, SecretStr, field_serializer, field_validator, model_validator
from typing import Dict, List, Optional, Union

from .usdt_chains import DEFAULT_TRADE_TYPES, TRADE_TYPES

# 嵌套式的数据设计，规范数据 config.json
_config_write_lock = Lock()

MAX_INT_VALUE = 2147483647  # 2^31 - 1
MIN_INT_VALUE = -2147483648  # -2^31

class ExDate(BaseModel):
    mon: int = 30
    sea: int = 90
    half: int = 180
    year: int = 365
    used: int = 0
    unused: int = -1
    code: str = 'code'
    link: str = 'link'


# class UserBuy(BaseModel):
#     stat: StrictBool
#
#     # 转换 字符串为布尔
#     @field_validator('stat', mode='before')
#     def convert_to_bool(cls, v):
#         if isinstance(v, str):
#             return v.lower() == 'y'
#         return v
#
#     text: bool
#     button: List[str]


class Open(BaseModel):
    stat: bool
    open_us: int = 30
    all_user: int
    register_worker_count: int = 5
    register_queue_limit: int = 100
    timing: int = 0
    tem: Optional[int] = 0
    # allow_code: StrictBool
    # @field_validator('allow_code', mode='before')
    # def convert_to_bool(cls, v):
    #     if isinstance(v, str):
    #         return v.lower() == 'y'
    #     return v

    checkin: bool
    checkin_lv: Optional[str] = 'd'
    exchange: bool
    whitelist: bool
    use_whitelist_code: bool = False
    invite: bool
    invite_lv: Optional[str] = 'b'
    leave_ban: bool
    uplays: bool = True
    checkin_reward: Optional[List[int]] = [1, 10]
    exchange_cost: int = 300
    whitelist_cost: int = 9999
    invite_cost: int = 1000
    srank_cost: int = 5

    # 每次创建 Open 对象时被重置为 0
    def __init__(self, **data):
        super().__init__(**data)
        self.timing = 0


class Ranks(BaseModel):
    logo: str = "SAKURA"
    backdrop: bool = False


class Schedall(BaseModel):
    dayrank: bool = True
    weekrank: bool = True
    dayplayrank: bool = False
    weekplayrank: bool = True
    check_ex: bool = True
    low_activity: bool = False
    partition_check: bool = True
    day_ranks_message_id: int = 0
    week_ranks_message_id: int = 0
    restart_chat_id: int = 0
    restart_msg_id: int = 0
    backup_db: bool = True
    # xserver（体验服）到期检测
    xserver_check_ex: bool = True

    def __init__(self, **data):
        super().__init__(**data)
        if self.day_ranks_message_id == 0 or self.week_ranks_message_id == 0:
            if os.path.exists("log/rank.json"):
                with open("log/rank.json", "r") as f:
                    i = json.load(f)
                    self.day_ranks_message_id = i.get("day_ranks_message_id", 0)
                    self.week_ranks_message_id = i.get("week_ranks_message_id", 0)


class Proxy(BaseModel):
    scheme: Optional[str] = ""  # "socks4", "socks5" and "http" are supported
    hostname: Optional[str] = ""
    port: Optional[int] = None
    username: Optional[str] = ""
    password: Optional[str] = ""


class MP(BaseModel):
    status: bool = False
    url: Optional[str] = ""
    username: Optional[str] = ""
    password: Optional[str] = ""
    access_token: Optional[str] = ""
    price: int = 1
    download_log_chatid: Optional[int] = None
    lv: Optional[str] = "b"

class AutoUpdate(BaseModel):
    status: bool = True
    git_repo: Optional[str] = "berry8838/Sakura_embyboss"  # github仓库名/魔改的请填自己的仓库
    commit_sha: Optional[str] = None  # 最近一次commit
    up_description: Optional[str] = None  # 更新描述


class API(BaseModel):
    status: bool = False  # 默认关闭
    http_url: Optional[str] = "0.0.0.0"
    http_port: Optional[int] = 8838
    allow_origins: Optional[List[Union[str, int]]] = None
    # Emby / FYMS webhook（/emby/webhook/*?token=...）专用口令。不配则沿用 bot_token（旧行为）。
    # 配了之后把发送方的 webhook 地址改成 ?token=<webhook_secret>，全部换完再把 webhook_accept_bot_token 改成 false，
    # 这样 bot_token 就不用再出现在 webhook URL 里（会被反代 / 隧道 / 发送方日志记下来）。
    webhook_secret: Optional[str] = None
    webhook_accept_bot_token: bool = True  # 配了 webhook_secret 时，是否仍接受 bot_token（切换过渡期用）

    def __init__(self, **data):
        super().__init__(**data)
        if self.allow_origins is None:
            self.allow_origins = ["*"]
            # 如果未设置，默认为 ["*"]，为了安全可以设置成本机ip&反代的域名，列表可包含多个
class RedEnvelope(BaseModel):
    status: bool = True  # 是否开启红包
    allow_private: bool = True # 是否允许专属红包


PAY_TYPE_CHOICES = ("alipay", "wxpay")


PAY_VERSIONS = ("v1", "v2")
_PAY_SECRET_FIELDS = ("key", "merchant_private_key", "platform_public_key")


def _decimal_out(v: Decimal):
    """写回 config.json 时金额 / 百分比写成数字（整数不带小数点），不写成字符串。"""
    return int(v) if v == v.to_integral_value() else float(v)


class PayUsdt(BaseModel):
    """
    USDT 收款（自建 BEpusdt，https://github.com/v03413/BEpusdt）。作为 pay 下的一个付款方式，受 pay.status 总开关管。
    Bot 只走内网：下单 / 查单请求 api_url，BEpusdt 回调 notify_url，两者都不经公网，BEpusdt 也不对公网开放。
    api_token（BEpusdt 后台「API 设置 → 对接令牌」）只写在 config.json，日志 / repr 里显示 **********。
    """
    status: bool = False  # USDT 开关，默认关闭
    api_url: str = "http://bepusdt:8080"  # BEpusdt 内网地址（同一 docker 网络里的服务名）
    api_token: Optional[SecretStr] = None  # BEpusdt 对接令牌（签名用）
    notify_url: str = "http://embyboss:8838/pay/usdt/notify"  # BEpusdt 回调 Bot 的内网地址
    chain_choices: List[str] = Field(default_factory=lambda: list(DEFAULT_TRADE_TYPES))  # 面板里可开关的链（BEpusdt 里要有对应收款地址）
    trade_types: List[str] = Field(default_factory=lambda: list(DEFAULT_TRADE_TYPES))  # 当前启用的链
    markup_percent: Decimal = Decimal("2.0")  # 按市价多付的百分比（负数 = 少付），换算成 BEpusdt 的 rate 参数
    min_amount: Decimal = Decimal("50.00")  # 商品价格不低于这个金额（元）才显示 USDT
    expire_minutes: int = 30  # USDT 订单有效分钟（BEpusdt 只接受 3~60 分钟）

    @field_validator("api_token", mode="before")
    @classmethod
    def _empty_token(cls, v):
        if isinstance(v, SecretStr):
            v = v.get_secret_value()
        if isinstance(v, str):
            return v.strip() or None
        return v

    @field_validator("api_url", "notify_url", mode="before")
    @classmethod
    def _strip_url(cls, v):
        return str(v or "").strip()

    @field_validator("chain_choices", "trade_types")
    @classmethod
    def _check_trade_types(cls, v: List[str]):
        result = []
        for item in v or []:
            if item not in TRADE_TYPES:
                raise ValueError(f"不支持的 USDT 交易类型: {item!r}（可选: {', '.join(TRADE_TYPES)}）")
            if item not in result:
                result.append(item)
        return result

    @field_validator("markup_percent", "min_amount", mode="before")
    @classmethod
    def _to_decimal(cls, v):
        if isinstance(v, float):
            v = repr(v)
        try:
            d = Decimal(str(v).strip())
        except (InvalidOperation, ValueError):
            raise ValueError(f"不是合法的数字: {v!r}") from None
        if not d.is_finite():
            raise ValueError(f"不是合法的数字: {v!r}")
        return d

    @field_validator("markup_percent")
    @classmethod
    def _check_markup(cls, v: Decimal):
        if v < Decimal("-20") or v > Decimal("50"):
            raise ValueError("markup_percent 必须在 -20~50 之间")
        return v.quantize(Decimal("0.1"))

    @field_validator("min_amount")
    @classmethod
    def _check_min(cls, v: Decimal):
        if v < 0 or v > Decimal("99999"):
            raise ValueError("min_amount 必须在 0~99999 之间")
        return v.quantize(Decimal("0.01"))

    @field_validator("expire_minutes")
    @classmethod
    def _check_usdt_expire(cls, v: int):
        if v < 3 or v > 60:
            raise ValueError("pay.usdt.expire_minutes 必须在 3~60 之间（BEpusdt 只接受 180~3600 秒）")
        return v

    @field_serializer("api_token", when_used="json")
    def _dump_token(self, v: Optional[SecretStr]):
        return v.get_secret_value() if v is not None else None

    @field_serializer("markup_percent", "min_amount")
    def _dump_decimal(self, v: Decimal):
        return _decimal_out(v)

    def api_token_value(self) -> Optional[str]:
        return self.api_token.get_secret_value() if self.api_token is not None else None

    def enabled_trade_types(self) -> List[str]:
        """启用且在可选列表里的链，按 chain_choices 的顺序。"""
        return [t for t in self.chain_choices if t in self.trade_types]

    def configured(self) -> bool:
        """BEpusdt 地址、令牌、回调地址是否都已配置（对账、查单只看这个，不看开关）。"""
        return bool(self.api_url and self.api_token_value() and self.notify_url)

    def ready(self) -> bool:
        """配置齐全且至少启用了一条链。"""
        return self.configured() and bool(self.enabled_trade_types())

    def rate_param(self) -> str:
        """
        BEpusdt 的 rate 是「1 USDT = 多少法币」，应付 USDT = 法币金额 ÷ rate，所以多付 p% 要把汇率乘 1/(1+p%)。
        用 BEpusdt 的「~系数」写法（在最新汇率上乘系数，最终汇率保留 4 位小数）：多付 2% → ~0.9804，按市价 → ~1。
        """
        factor = (Decimal(1) / (Decimal(1) + self.markup_percent / Decimal(100))).quantize(Decimal("0.0001"))
        text = format(factor.normalize(), "f")
        return f"~{text}"


class Pay(BaseModel):
    """
    付费商品（易支付）配置。商品本身存数据库，这里只放收款通道和运营开关。
    version：v2（RSA，默认）或 v1（MD5，保留可选）。没写 version 时：配了 V2 密钥 → v2；只配了 V1 的 key → v1（保持
    老配置照常工作）；都没配 → v2（待配置）。
    key / merchant_private_key / platform_public_key 只写在 config.json：repr/str/日志里显示为 **********，
    只有写回 config.json（mode="json"）时还原明文。私钥和公钥接受单行 Base64，也接受完整 PEM。
    """
    status: bool = False  # 总开关，默认关闭：不显示购买按钮、对账任务空转
    version: str = "v2"  # 易支付接口版本：v2（RSA 签名）/ v1（MD5 签名）
    gateway_url: Optional[str] = None  # 易支付站点根地址（https://...）。V2 拼 /api/pay/create、/api/pay/query；V1 拼 /mapi.php、/api.php
    pid: Optional[str] = None  # 商户号
    key: Optional[SecretStr] = None  # V1 商户密钥（MD5）
    merchant_private_key: Optional[SecretStr] = None  # V2 商户私钥（商户后台生成的 RSA 密钥对里的私钥）
    platform_public_key: Optional[SecretStr] = None  # V2 平台公钥（商户后台 API 信息页显示的平台公钥）
    notify_domain: Optional[str] = None  # 公网 HTTPS 回调域名，回调地址为 https://<域名>/pay/notify
    order_expire_minutes: int = 15  # 订单有效分钟
    pay_types: List[str] = Field(default_factory=lambda: list(PAY_TYPE_CHOICES))  # 可用支付方式
    clientip: str = "127.0.0.1"  # 下单时上报给网关的用户 IP（Telegram 拿不到真实 IP）
    usdt: PayUsdt = Field(default_factory=PayUsdt)  # USDT 收款（BEpusdt），见 PayUsdt

    @model_validator(mode="before")
    @classmethod
    def _infer_version(cls, data):
        """老配置没有 version 字段：按配了哪种密钥决定，不让已上线的 V1 配置在升级后失效。"""
        if not isinstance(data, dict):
            return data
        v = data.get("version")
        if v is not None and not (isinstance(v, str) and v.strip() == ""):
            return data

        def filled(name):
            value = data.get(name)
            if isinstance(value, SecretStr):
                value = value.get_secret_value()
            return isinstance(value, str) and value.strip() != ""

        data = dict(data)
        if filled("merchant_private_key") or filled("platform_public_key"):
            data["version"] = "v2"
        elif filled("key"):
            data["version"] = "v1"
        else:
            data["version"] = "v2"
        return data

    @field_validator("version", mode="before")
    @classmethod
    def _check_version(cls, v):
        text = str(v).strip().lower() if v is not None else ""
        if text not in PAY_VERSIONS:
            raise ValueError(f"pay.version 只能是 v1 或 v2，当前: {v!r}")
        return text

    @field_validator(*_PAY_SECRET_FIELDS, mode="before")
    @classmethod
    def _empty_key_to_none(cls, v):
        if isinstance(v, SecretStr):
            v = v.get_secret_value()
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @field_validator("pid", mode="before")
    @classmethod
    def _pid_to_str(cls, v):
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return None
        return str(v).strip()

    @field_validator("order_expire_minutes")
    @classmethod
    def _check_expire(cls, v: int):
        if v < 1 or v > 1440:
            raise ValueError("order_expire_minutes 必须在 1~1440 之间")
        return v

    @field_validator("pay_types")
    @classmethod
    def _check_pay_types(cls, v: List[str]):
        result = []
        for item in v or []:
            if item not in PAY_TYPE_CHOICES:
                raise ValueError(f"不支持的支付方式: {item!r}")
            if item not in result:
                result.append(item)
        return result

    @field_serializer(*_PAY_SECRET_FIELDS, when_used="json")
    def _dump_key(self, v: Optional[SecretStr]):
        return v.get_secret_value() if v is not None else None

    def key_value(self) -> Optional[str]:
        return self.key.get_secret_value() if self.key is not None else None

    def merchant_private_key_value(self) -> Optional[str]:
        return self.merchant_private_key.get_secret_value() if self.merchant_private_key is not None else None

    def platform_public_key_value(self) -> Optional[str]:
        return self.platform_public_key.get_secret_value() if self.platform_public_key is not None else None

    def is_v2(self) -> bool:
        return self.version == "v2"

    def credentials_ready(self) -> bool:
        """当前版本需要的密钥是否都已填写（只看有没有，不校验格式）。"""
        if self.is_v2():
            return bool(self.merchant_private_key_value() and self.platform_public_key_value())
        return bool(self.key_value())

    def gateway_ready(self) -> bool:
        """网关地址、商户号、当前版本的密钥、回调域名是否都已配置。"""
        return bool(self.gateway_url and self.pid and self.credentials_ready() and self.notify_domain)


class XserverChannels(BaseModel):
    """xserver（扩展服务器/体验服）开号资格通道开关"""
    # 通道A：主服持有有效账号即可免费一键开号
    main_user: bool = True
    # 通道B：仅白名单用户（lv='a'）免费开号
    whitelist: bool = False
    # 通道C：积分兑换开号（无主服账号也可参与）
    points: bool = True
    # 通道C 单价（花币）
    points_cost: int = 100


class Xserver(BaseModel):
    """
    xserver - 旁路扩展emby服务器（如体验服），与主服数据结构完全隔离。
    账号记录在 xserver_account 表，名额在 xserver_quota 表。
    """
    id: str
    name: str = "体验服"
    enable: bool = True
    url: str
    api: str
    line: str = ""
    # 独立有效天数
    expire_days: int = 15
    # 初始名额种子（首次启动写入 xserver_quota，之后以表内值为准）
    # all_user = 主服已有账号用户的名额池
    all_user: int = 50
    # all_user_open = 主服没有账号的用户（纯体验用户）的名额池
    all_user_open: int = 20
    # 创建账号时同时限制的同时连接数
    limit: int = 2
    # 体验服上需要隐藏的媒体库名称（独立于主服 emby_block）
    block_libs: Optional[List[str]] = []
    # 开号用户名前缀，用于与主服账号区分
    name_prefix: str = "t_"
    # 是否允许同一用户开过号后再次开号（默认否：一次性体验，防脚本蹲坑）。
    # 关闭时开过号的人不能再开号，持有资格（兑换码 / 管理员发放 / 付费购买）也一样；资格仍可照常兑换或购买
    allow_reopen: bool = False
    channels: XserverChannels = Field(default_factory=XserverChannels)

    @field_validator('name')
    @classmethod
    def normalize_name(cls, name: str) -> str:
        """兼容旧配置的展示名称，保留服务器 ID 与已有账号、注册码关联。"""
        return name.replace('测试服', '体验服')


def normalize_owner_ids(value) -> List[int]:
    """config.owner 可能是单个整数或整数列表，统一转成去重后的列表（保持顺序，第一个为主 owner）。"""
    items = value if isinstance(value, (list, tuple, set)) else [value]
    result = []
    for item in items:
        if item is None:
            continue
        owner_id = int(item)
        if owner_id not in result:
            result.append(owner_id)
    return result


class Config(BaseModel):
    bot_name: str
    bot_token: str
    owner_api: int
    owner_hash: str
    # 单个 TG ID（原写法）或 TG ID 列表（多个 owner）。保存时按原样写回，不改格式；判断一律用 owner_ids()
    owner: Union[int, List[int]]
    group: List[int]
    main_group: str
    chanel: str
    bot_photo: str
    open: Open
    admins: Optional[List[int]] = []
    money: str
    emby_api: str
    emby_url: str
    emby_block: Optional[List[str]] = []
    emby_line: str
    extra_emby_libs: Optional[List[str]] = []
    db_host: str
    db_user: str
    db_pwd: str
    db_name: str
    db_port: int = 3306
    tz_ad: Optional[str] = None
    tz_api: Optional[str] = None
    tz_id: Optional[List[Union[int, str]]] = []  # int for Nezha, str (UUID) for Komari
    tz_version: Optional[str] = "v0"  # "v0" for Nezha V0, "v1" for Nezha V1, "komari" for Komari
    tz_username: Optional[str] = None  # V1 API only
    tz_password: Optional[str] = None  # V1 API only
    ranks: Ranks
    schedall: Schedall
    db_is_docker: bool = False
    db_docker_name: str = "mysql"
    db_backup_dir: str = "./db_backup"
    db_backup_maxcount: int = 7
    # another_line: Optional[List[str]] = []
    # 如果使用的是 Python 3.10+ ，|运算符能用
    # w_anti_channel_ids: Optional[List[str | int]] = []
    w_anti_channel_ids: Optional[List[Union[str, int]]] = []
    proxy: Optional[Proxy] = Proxy()
    # kk指令中赠送资格的天数
    kk_gift_days: int = 30
    # 是否狙杀皮套人
    fuxx_pitao: bool = True
    # 活跃检测天数，默认21天
    activity_check_days: int = 21
    # 封存账号天数，默认5天
    freeze_days: int = 5
    # 白名单用户专属的emby线路
    emby_whitelist_line: Optional[str] = None
    # 客户端过滤总开关
    client_filter_enabled: bool = False
    # 被拦截的user-agent模式列表
    blocked_clients: Optional[List[str]] = None
    # 客户端过滤模式：blacklist=命中黑名单拦截，whitelist=未命中白名单拦截
    client_filter_mode: str = "blacklist"
    # 被允许的user-agent模式列表，仅client_filter_mode为whitelist时生效
    allowed_clients: Optional[List[str]] = None
    # 是否在检测到可疑客户端时终止会话
    client_filter_terminate_session: bool = True
    # 是否在检测到可疑客户端时封禁用户
    client_filter_block_user: bool = False
    # 是否在检测到线路权限违规时终止会话
    line_filter_terminate_session: bool = True
    # 是否在检测到线路权限违规时封禁用户
    line_filter_block_user: bool = False
    # 分区名 -> 库名列表
    partition_libs: Dict[str, List[str]] = Field(default_factory=dict)
    moviepilot: MP = Field(default_factory=MP)
    auto_update: AutoUpdate = Field(default_factory=AutoUpdate)
    red_envelope: RedEnvelope = Field(default_factory=RedEnvelope)
    api: API = Field(default_factory=API)
    # 扩展emby服务器列表（体验服等），默认空，老配置零影响
    xservers: Optional[List[Xserver]] = []
    # 付费商品收款配置（默认关闭）
    pay: Pay = Field(default_factory=Pay)

    @field_validator('owner')
    @classmethod
    def _check_owner(cls, v):
        if isinstance(v, list) and not v:
            raise ValueError("owner 列表不能为空")
        return v

    def owner_ids(self) -> List[int]:
        """所有 owner 的 TG ID（兼容单个整数与列表两种写法）。"""
        return normalize_owner_ids(self.owner)

    def __init__(self, **data):
        super().__init__(**data)
        for owner_id in self.owner_ids():
            while owner_id in self.admins:
                self.admins.remove(owner_id)

    @classmethod
    def load_config(cls):
        with open("config.json", "r", encoding="utf-8") as f:
            config = json.load(f)
            return cls(**config)

    def save_config(self):
        # Compose 单文件挂载不能换 inode。先完整序列化，原内容只在内存里保留到写入完成。
        def create_if_missing(path, flags):
            return os.open(path, flags | os.O_CREAT, 0o600)

        with _config_write_lock:
            data = json.dumps(self.model_dump(mode="json"), indent=4, ensure_ascii=False).encode("utf-8")
            with open("config.json", "r+b", opener=create_if_missing) as f:
                previous = f.read()
                if data == previous:
                    return
                try:
                    f.seek(0)
                    f.write(data)
                    f.flush()
                    f.truncate()
                except OSError:
                    f.seek(0)
                    f.write(previous)
                    f.truncate()
                    raise


class Yulv(BaseModel):
    wh_msg: List[str]
    red_bag: List[str]

    @classmethod
    def load_yulv(cls):
        with open("bot/func_helper/yvlu.json", "r", encoding="utf-8") as f:
            yulv = json.load(f)
            return cls(**yulv)
