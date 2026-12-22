"""纯规则：钱包地址、名字相似度、语言判断、广告命令解析。不碰网络和数据库。"""

import base64
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

LANGS = {
    "zh": "🇨🇳", "km": "🇰🇭", "en": "🇬🇧", "vi": "🇻🇳", "th": "🇹🇭",
    "id": "🇮🇩", "ja": "🇯🇵", "ko": "🇰🇷", "ru": "🇷🇺",
}
MIN_AD_MINUTES = 30

_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060-\u2064\ufeff\u00ad]")
# 边界只看 ASCII，这样「地址T...收款」这种中文紧贴地址的写法也能识别
_ADDRESS = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"(?P<evm>0x[0-9a-fA-F]{40})"
    r"|(?P<tron>T[1-9A-HJ-NP-Za-km-z]{33})"
    r"|(?P<ton>[EUk0]Q[A-Za-z0-9_+/-]{46})"
    r")(?![A-Za-z0-9_-])"
)


@dataclass(frozen=True)
class Address:
    text: str
    chain: str
    key: str  # 同一个账户的不同写法，key 相同


def clean(text: str) -> str:
    return _ZERO_WIDTH.sub("", text or "")


def find_addresses(text: str) -> list[Address]:
    found: dict[str, Address] = {}
    for match in _ADDRESS.finditer(clean(text)):
        chain, raw = match.lastgroup, match.group()
        if chain == "evm":
            key = raw.lower()
        elif chain == "ton":
            # UQ 和 EQ 开头可以是同一个账户，要比较里面的账户哈希
            data = base64.b64decode(raw.replace("-", "+").replace("_", "/"))
            key = "ton:" + data[1:34].hex()
        else:
            key = raw
        found.setdefault(key, Address(raw, chain, key))
    return list(found.values())


def check_address(address: Address, registered: list[Address]) -> str:
    """返回 ok（已登记）/ lookalike（头或尾跟登记的一样，多半是调包）/ unknown。"""
    if any(address.key == item.key for item in registered):
        return "ok"

    def visible(item: Address) -> str:
        return item.text.lower() if item.chain == "evm" else item.text

    mine = visible(address)
    for item in registered:
        other = visible(item)
        if item.chain == address.chain and (mine[-4:] == other[-4:] or mine[:7] == other[:7]):
            return "lookalike"
    return "unknown"


_CONFUSABLE = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "к": "k",
    "м": "m", "т": "t", "н": "h", "в": "b", "і": "l", "ӏ": "l", "ѕ": "s", "ј": "j",
    "α": "a", "ο": "o", "ρ": "p", "ν": "v", "ι": "l", "ı": "l",
    "i": "l", "1": "l", "|": "l", "0": "o", "5": "s",
})


def skeleton(name: str) -> str:
    text = unicodedata.normalize("NFKC", clean(name)).casefold().translate(_CONFUSABLE)
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] in "LNM")
    return text.replace("rn", "m")


def names_similar(a: str, b: str) -> bool:
    x, y = skeleton(a), skeleton(b)
    if not x or not y:
        return False
    if x == y:
        return True
    # 短名字差一个字就是另一个人，只有长名字才做模糊比较
    return min(len(x), len(y)) >= 5 and SequenceMatcher(None, x, y).ratio() >= 0.85


def script_lang(text: str) -> str | None:
    """只判断能从文字本身确定的语言；拉丁字母可能是英语也可能是越南语，返回 None。"""
    counts = {"zh": 0, "km": 0, "th": 0, "ja": 0, "ko": 0, "latin": 0}
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff":
            counts["zh"] += 1
        elif "\u1780" <= ch <= "\u17ff":
            counts["km"] += 1
        elif "\u0e00" <= ch <= "\u0e7f":
            counts["th"] += 1
        elif "\u3040" <= ch <= "\u30ff":
            counts["ja"] += 1
        elif "\uac00" <= ch <= "\ud7af":
            counts["ko"] += 1
        elif ch.isalpha():
            counts["latin"] += 0.25  # 一个英文单词约等于一两个汉字
    if counts["ja"]:
        return "ja"
    best = max(counts, key=counts.get)
    return best if counts[best] and best != "latin" else None


_PROTECTED = re.compile(r"https?://\S+|(?:t\.me|telegram\.me)/\S+|@[A-Za-z0-9_]{4,}")


def mask(text: str) -> tuple[str, list[str]]:
    """把地址、链接、@用户名换成占位符，翻译模型碰不到原文，也就改不错。"""
    kept: list[str] = []

    def swap(match: re.Match) -> str:
        kept.append(match.group())
        return f"⟦{len(kept) - 1}⟧"

    return _ADDRESS.sub(swap, _PROTECTED.sub(swap, clean(text))), kept


def unmask(text: str, kept: list[str]) -> str | None:
    """占位符必须一个不多一个不少，否则返回 None，宁可不翻也不发错地址。"""
    if sorted(re.findall(r"⟦(\d+)⟧", text)) != sorted(str(i) for i in range(len(kept))):
        return None
    return re.sub(r"⟦(\d+)⟧", lambda m: kept[int(m.group(1))], text)


def worth_translating(text: str) -> bool:
    masked = re.sub(r"⟦\d+⟧", "", mask(text)[0])
    return sum(ch.isalpha() for ch in masked) >= 2


def parse_ad(text: str) -> tuple[int, list[tuple[str, str]]]:
    """第一行 `/广告 分钟数`，后面每行一个按钮 `文字 | 链接`。格式不对抛 ValueError。"""
    lines = text.strip().splitlines()
    head = lines[0].split()
    if len(head) != 2 or not head[1].isdecimal():
        raise ValueError("第一行要写间隔分钟数，例如：/广告 120")
    minutes = int(head[1])
    if not MIN_AD_MINUTES <= minutes <= 10080:
        raise ValueError(f"间隔要在 {MIN_AD_MINUTES} 到 10080 分钟之间")
    buttons = []
    for line in filter(None, (line.strip() for line in lines[1:])):
        button = parse_button(line)
        if not button:
            raise ValueError(f"按钮格式不对：{line}\n正确写法：联系客服 | https://t.me/xxx")
        buttons.append(button)
    return minutes, buttons


def parse_button(line: str) -> tuple[str, str] | None:
    label, _, url = (part.strip() for part in line.partition("|"))
    return (label, url) if label and re.fullmatch(r"(?:https?|tg)://\S+", url) else None


def split_buttons(text: str) -> tuple[str, list[tuple[str, str]]]:
    """把 `文字 | 链接` 的行抽成按钮，其余当正文。"""
    body, buttons = [], []
    for line in text.splitlines():
        button = parse_button(line)
        buttons.append(button) if button else body.append(line)
    return "\n".join(body).strip(), buttons


def parse_lottery(text: str) -> tuple[str, int, int, int]:
    """`奖品 | 中奖人数 | 分钟 | 报名积分`，最后一项可以不写。格式不对抛 ValueError。"""
    parts = [part.strip() for part in text.split("|")]
    if len(parts) == 3:
        parts.append("0")
    if len(parts) != 4 or not parts[0] or not all(part.isdecimal() for part in parts[1:]):
        raise ValueError("格式：/抽奖 奖品 | 中奖人数 | 多少分钟后开奖 | 报名要多少积分（可不写）\n例如：/抽奖 5U红包 | 3 | 60")
    winners, minutes, cost = map(int, parts[1:])
    if not 1 <= winners <= 50 or not 1 <= minutes <= 43200 or cost > 1_000_000:
        raise ValueError("中奖人数 1 到 50，时间 1 到 43200 分钟（30 天）")
    return parts[0], winners, minutes, cost
