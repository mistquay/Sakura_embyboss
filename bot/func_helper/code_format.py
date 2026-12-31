"""兑换码与付费群提示共用格式，兼容 Rcode 和 xserver_code 的 VARCHAR(50)。"""


def format_code(logo: str, kind: str, random_part: str, label=None) -> str:
    """保留类型和完整随机串。超长时先缩短展示前缀，实际天数和服 ID 在独立字段中。"""
    suffix = f"-{kind}_{random_part}"
    available = 50 - len(suffix)
    # /start 按首段识别 logo。服 ID 特别长时也给 logo 至少留一个字符。
    detail = "" if label is None else f"-{label}"[:available - 1]
    return logo[:available - len(detail)] + detail + suffix
