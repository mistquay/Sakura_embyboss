"""
BEpusdt 交易类型目录（纯数据，不依赖 bot 包，schemas 校验和支付代码共用）。

来源：BEpusdt docs/trade-type.md（v1.24.4）。Bot 里「USDT」付款方式能用哪些链由 config.json 的
pay.usdt.chain_choices（面板里可开关的链）和 pay.usdt.trade_types（当前启用的链）决定：以后加链（比如各链 USDC）
只需在 BEpusdt 后台加对应链的收款地址，再把交易类型写进这两个列表，不用改代码。

每条：交易类型 → (币种, 网络简称, 网络全称, 区块浏览器交易链接格式)。
网络简称用在按钮和醒目提示里（TRC20 / BEP20 …），全称用在说明里。
"""
from typing import Dict, NamedTuple, Optional


class TradeTypeInfo(NamedTuple):
    coin: str
    short: str
    network: str
    explorer: str  # 交易哈希替换 {}；空字符串表示不给链接


TRADE_TYPES: Dict[str, TradeTypeInfo] = {
    "usdt.trc20": TradeTypeInfo("USDT", "TRC20", "波场 TRON", "https://tronscan.org/#/transaction/{}"),
    "usdt.bep20": TradeTypeInfo("USDT", "BEP20", "币安智能链 BSC", "https://bscscan.com/tx/{}"),
    "usdt.polygon": TradeTypeInfo("USDT", "Polygon", "Polygon PoS", "https://polygonscan.com/tx/{}"),
    "usdt.solana": TradeTypeInfo("USDT", "Solana", "Solana", "https://solscan.io/tx/{}"),
    "usdt.erc20": TradeTypeInfo("USDT", "ERC20", "以太坊 Ethereum", "https://etherscan.io/tx/{}"),
    "usdt.arbitrum": TradeTypeInfo("USDT", "Arbitrum", "Arbitrum One", "https://arbiscan.io/tx/{}"),
    "usdt.aptos": TradeTypeInfo("USDT", "Aptos", "Aptos", "https://explorer.aptoslabs.com/txn/{}"),
    "usdt.xlayer": TradeTypeInfo("USDT", "X Layer", "OKX X Layer", "https://www.oklink.com/xlayer/tx/{}"),
    "usdt.plasma": TradeTypeInfo("USDT", "Plasma", "Plasma", ""),
    "usdt.ton": TradeTypeInfo("USDT", "TON", "TON", "https://tonviewer.com/transaction/{}"),
    "usdc.trc20": TradeTypeInfo("USDC", "TRC20", "波场 TRON", "https://tronscan.org/#/transaction/{}"),
    "usdc.bep20": TradeTypeInfo("USDC", "BEP20", "币安智能链 BSC", "https://bscscan.com/tx/{}"),
    "usdc.polygon": TradeTypeInfo("USDC", "Polygon", "Polygon PoS", "https://polygonscan.com/tx/{}"),
    "usdc.solana": TradeTypeInfo("USDC", "Solana", "Solana", "https://solscan.io/tx/{}"),
    "usdc.erc20": TradeTypeInfo("USDC", "ERC20", "以太坊 Ethereum", "https://etherscan.io/tx/{}"),
    "usdc.arbitrum": TradeTypeInfo("USDC", "Arbitrum", "Arbitrum One", "https://arbiscan.io/tx/{}"),
    "usdc.aptos": TradeTypeInfo("USDC", "Aptos", "Aptos", "https://explorer.aptoslabs.com/txn/{}"),
    "usdc.xlayer": TradeTypeInfo("USDC", "X Layer", "OKX X Layer", "https://www.oklink.com/xlayer/tx/{}"),
    "usdc.base": TradeTypeInfo("USDC", "Base", "Base", "https://basescan.org/tx/{}"),
}

# 默认启用（也是面板里默认可开关）的 4 条链；各链 USDC 先不开
DEFAULT_TRADE_TYPES = ("usdt.trc20", "usdt.bep20", "usdt.polygon", "usdt.solana")


def is_trade_type(value) -> bool:
    return isinstance(value, str) and value in TRADE_TYPES


def info(trade_type: Optional[str]) -> Optional[TradeTypeInfo]:
    return TRADE_TYPES.get(trade_type or "")


def label(trade_type: Optional[str]) -> str:
    """按钮 / 列表里的短名：USDT · TRC20。未知类型原样返回。"""
    i = info(trade_type)
    return f"{i.coin} · {i.short}" if i else (trade_type or "-")


# 按钮上网络简称后面的短注释（手机窄屏放得下）；没列的只显示简称，全称写在正文里
_BUTTON_NOTE = {"TRC20": "波场 TRON", "BEP20": "BSC", "ERC20": "以太坊", "X Layer": "OKX"}


def short_label(trade_type: Optional[str]) -> str:
    """管理面板并排按钮用的最短名：USDT 只写网络（TRC20），其他币种带币名（USDC TRC20）。未知类型原样返回。"""
    i = info(trade_type)
    if not i:
        return trade_type or "-"
    return i.short if i.coin == "USDT" else f"{i.coin} {i.short}"


def button_label(trade_type: Optional[str]) -> str:
    """用户选网络按钮（每行一个）：TRC20 · 波场 TRON、BEP20 · BSC、Polygon、Solana；USDC 前面带币名。"""
    i = info(trade_type)
    if not i:
        return trade_type or "-"
    base = i.short if i.coin == "USDT" else f"{i.coin} · {i.short}"
    note = _BUTTON_NOTE.get(i.short)
    return f"{base} · {note}" if note else base


def tx_url(trade_type: Optional[str], tx_hash: Optional[str]) -> Optional[str]:
    i = info(trade_type)
    if not i or not i.explorer or not tx_hash:
        return None
    return i.explorer.format(tx_hash)
