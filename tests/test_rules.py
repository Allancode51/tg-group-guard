import pytest

from guard import rules

# TRON 官方 USDT 合约地址；TON 样例的 EQ/UQ 两种写法指向同一个账户
TRON = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRON_FAKE = "TR7NHqXXXXXXXXXXXXXXXXXXXXXXXXLj6t"
EVM = "0xdAC17F958D2ee523a2206206994597C13D831ec7"


def ton(tag: int, fill: int = 7) -> str:
    import base64
    return base64.urlsafe_b64encode(bytes([tag, 0]) + bytes([fill]) * 32 + bytes([tag, 9])).decode()


def verdict(text, *registered):
    known = [a for r in registered for a in rules.find_addresses(r)]
    return [rules.check_address(a, known) for a in rules.find_addresses(text)]


def test_registered_address_is_ok_even_glued_to_chinese():
    assert verdict(f"地址{TRON}收款", TRON) == ["ok"]


def test_evm_case_does_not_matter():
    assert verdict(EVM.lower(), EVM) == ["ok"]


def test_ton_bounceable_and_non_bounceable_are_the_same_account():
    assert ton(0x11).startswith("EQ") and ton(0x51).startswith("UQ")
    assert verdict(ton(0x51), ton(0x11)) == ["ok"]
    assert verdict(ton(0x51, fill=8), ton(0x11)) == ["unknown"]


def test_swapped_middle_is_lookalike():
    assert verdict(TRON_FAKE, TRON) == ["lookalike"]


def test_other_address_is_unknown():
    assert verdict("TXYZopYRdj2D9XRtbG411XZZ3kM5VkAeBf", TRON) == ["unknown"]


def test_zero_width_characters_do_not_hide_an_address():
    assert verdict(TRON_FAKE[:9] + "\u200b" + TRON_FAKE[9:], TRON) == ["lookalike"]


@pytest.mark.parametrize("fake", ["AIlanmujie", "Allanmujle", "аllanmujie", "Allan mujie ✅", "A11anmujie"])
def test_impersonating_names(fake):
    assert rules.names_similar(fake, "Allanmujie")


@pytest.mark.parametrize("a,b", [("小王", "小李"), ("张三", "张三丰"), ("Alex", "Alan"), ("🔥", "🌸")])
def test_different_people(a, b):
    assert not rules.names_similar(a, b)


@pytest.mark.parametrize("text,lang", [
    ("老板 ok 今天发货", "zh"), ("សួស្តី បង", "km"), ("こんにちは世界", "ja"), ("hello boss", None), ("123 👍", None),
])
def test_script_language(text, lang):
    assert rules.script_lang(text) == lang


def test_mask_round_trip_and_tampering():
    text = f"转到 {TRON} 然后看 https://a.com/x 找 @boss_li"
    masked, kept = rules.mask(text)
    assert TRON not in masked and "a.com" not in masked and "@boss_li" not in masked
    assert rules.unmask(masked, kept) == text
    assert rules.unmask(masked.replace("⟦0⟧", ""), kept) is None


@pytest.mark.parametrize("text,yes", [("你好", True), ("👍👍", False), ("100", False), (TRON, False), ("https://a.com", False)])
def test_worth_translating(text, yes):
    assert rules.worth_translating(text) is yes


def test_parse_ad():
    assert rules.parse_ad("/ad 120\n联系客服 | https://t.me/x\n官网|https://a.com") == (
        120, [("联系客服", "https://t.me/x"), ("官网", "https://a.com")])


@pytest.mark.parametrize("bad", ["/ad", "/ad 5", "/ad abc", "/ad 60\n没有链接", "/ad 60\n坏 | javascript:1"])
def test_parse_ad_rejects(bad):
    with pytest.raises(ValueError):
        rules.parse_ad(bad)
