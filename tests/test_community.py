"""群运营功能，同样走完整链路。"""

import json

from guard.bot import HELP
from guard.community import today
from guard.store import Store
from test_bot import ADMIN, BOB, BOT, CHAT, RIGHTS, scenario
from test_rules import TRON

CAROL = {"id": 3, "is_bot": False, "first_name": "Carol", "username": "carol_77"}
SAID_BY_BOB = {"reply_to_message": {
    "message_id": 5, "date": 1, "from": BOB, "text": "x", "chat": {"id": CHAT, "type": "supergroup"}}}


def quiz_answer(w):
    return w.store.db.execute("SELECT answer FROM pending").fetchone()[0]


async def join_with_quiz(w):
    await w.click("set:verify", ADMIN)
    await w.join(BOB)


@scenario()
async def test_verification_is_off_until_enabled(w):
    await w.join(BOB)
    assert not w.did("restrictChatMember")


@scenario()
async def test_right_answer_unmutes_then_welcomes(w):
    await w.message("/欢迎 欢迎 {名字} 来到 {群名}\n群规 | https://t.me/rules", user=ADMIN)
    await join_with_quiz(w)
    assert len(w.did("restrictChatMember")) == 1 and "欢迎 Bob" not in w.said
    await w.click(f"v:2:{quiz_answer(w)}", CAROL)
    assert len(w.did("restrictChatMember")) == 1  # 别人不能代答
    await w.click(f"v:2:{quiz_answer(w)}", BOB)
    assert w.did("restrictChatMember")[1]["permissions"]["can_send_messages"] is True
    assert "欢迎 Bob 来到" in w.said and "https://t.me/rules" in json.dumps(w.did("sendMessage")[-1]["reply_markup"])


@scenario()
async def test_wrong_answer_kicks_for_a_minute(w):
    await join_with_quiz(w)
    await w.click(f"v:2:{quiz_answer(w) + 1}", BOB)
    assert "until_date" in w.did("banChatMember")[0] and len(w.did("restrictChatMember")) == 1


@scenario()
async def test_verification_timeout_kicks(w):
    await join_with_quiz(w)
    await w.job(w.guard.community.tick)
    assert not w.did("banChatMember")
    w.store.db.execute("UPDATE pending SET deadline=0")
    await w.job(w.guard.community.tick)
    assert len(w.did("banChatMember")) == 1


@scenario()
async def test_impersonator_cannot_escape_mute_by_answering(w):
    await w.click("set:verify", ADMIN)
    await w.join(BOB)
    answer = quiz_answer(w)
    w.tg.members[2] = {"status": "member", "user": {**BOB, "first_name": "Allan"}}
    w.store.defer_check(CHAT, 2, 0)
    await w.job(w.guard.sweep_names)
    muted = len(w.did("restrictChatMember"))
    await w.click(f"v:2:{answer}", BOB)
    assert "冒充管理员" in w.said and len(w.did("restrictChatMember")) == muted


@scenario()
async def test_force_follow(w):
    w.tg.members[99] = {"status": "administrator", "user": BOT, **RIGHTS}
    w.tg.members[2] = {"status": "left", "user": BOB}
    w.tg.chat = {"id": -100, "type": "channel", "title": "C", "accent_color_id": 1, "max_reaction_count": 1,
                 "accepted_gift_types": dict.fromkeys(
                     ("unlimited_gifts", "limited_gifts", "unique_gifts", "premium_subscription",
                      "gifts_from_channels"), True)}
    await w.message("/强制关注 https://t.me/yunxu", user=ADMIN)
    assert w.store.channel(CHAT) == "@yunxu"
    await w.message("今天发货")
    await w.message("今天发货")
    assert len(w.did("deleteMessage")) == 2 and w.said.count("才能发言，关注后") == 1 and "EN:" not in w.said
    await w.message("管理员照常", user=ADMIN)
    w.tg.members[2] = {"status": "member", "user": BOB}
    await w.message("关注了")
    assert len(w.did("deleteMessage")) == 2
    await w.message("/强制关注 关", user=ADMIN)
    assert w.store.channel(CHAT) == ""


@scenario()
async def test_force_follow_lets_people_talk_when_lookup_fails(w):
    w.store.set_channel(CHAT, "@yunxu")
    w.tg.fail["getChatMember"] = "Bad Request: member list is inaccessible"
    await w.message("今天发货")
    assert not w.did("deleteMessage")


@scenario()
async def test_auto_reply_with_cooldown(w):
    await w.message("/自动回复 价格 | 请私聊客服", user=ADMIN)
    await w.message("价格多少")
    await w.message("价格多少啊")
    assert w.said.count("请私聊客服") == 1
    await w.message("/删除回复 价格", user=ADMIN)
    assert w.store.replies(CHAT) == []


@scenario()
async def test_checkin_and_talk_points(w):
    await w.message("签到")
    await w.message("签到")
    assert w.store.points(CHAT, 2) == 10 and "今天签过了" in w.said
    for _ in range(35):
        await w.message("👍")
    assert w.store.points(CHAT, 2) == 40
    await w.message("统计", user=ADMIN)
    assert "今天：35 条，1 人发言" in w.said and "1. Bob　35 条" in w.said


@scenario()
async def test_lottery_charges_once_and_draws(w):
    w.store.add_points(CHAT, 2, 50)
    await w.message("/抽奖 5U<红包> | 1 | 60 | 30", user=ADMIN)
    for _ in range(2):
        await w.click("join:1", BOB)
    await w.click("join:1", CAROL)  # 积分不够
    assert w.store.points(CHAT, 2) == 20 and [e[0] for e in w.store.entries(1)] == [2]
    w.tg.members[2] = {"status": "member", "user": BOB}
    w.store.db.execute("UPDATE lotteries SET ends=0")
    await w.job(w.guard.community.tick)
    await w.job(w.guard.community.tick)
    assert w.said.count("开奖：5U&lt;红包&gt;") == 1 and 'tg://user?id=2">Bob' in w.said


@scenario()
async def test_people_who_left_do_not_win(w):
    await w.message("/抽奖 奖品 | 5 | 60", user=ADMIN)
    await w.click("join:1", BOB)
    await w.click("join:1", CAROL)
    w.tg.members = {2: {"status": "left", "user": BOB}, 3: {"status": "member", "user": CAROL}}
    w.store.db.execute("UPDATE lotteries SET ends=0")
    await w.job(w.guard.community.tick)
    assert "Carol" in w.said and "Bob" not in w.said


@scenario()
async def test_cancelled_lottery_refunds(w):
    w.store.add_points(CHAT, 2, 50)
    await w.message("/抽奖 奖品 | 1 | 60 | 30", user=ADMIN)
    await w.click("join:1", BOB)
    await w.message("/取消抽奖 1", user=ADMIN)
    assert w.store.points(CHAT, 2) == 50 and w.store.lottery(CHAT, 1) is None


@scenario()
async def test_member_management(w):
    await w.message("/禁言 10", user=ADMIN, **SAID_BY_BOB)
    await w.message("/踢", user=ADMIN, **SAID_BY_BOB)
    await w.message("/拉黑", user=ADMIN, **SAID_BY_BOB)
    bans = w.did("banChatMember")
    assert len(w.did("restrictChatMember")) == 1 and "until_date" in bans[0] and "until_date" not in bans[1]
    w.tg.members[2] = {"status": "kicked", "user": BOB, "until_date": 0}
    await w.message("/解禁 2", user=ADMIN)
    assert len(w.did("unbanChatMember")) == 1


@scenario()
async def test_three_warnings_mute(w):
    for _ in range(3):
        await w.message("/警告 刷屏", user=ADMIN, **SAID_BY_BOB)
    assert len(w.did("restrictChatMember")) == 1 and "禁言 24 小时。" in w.said


@scenario()
async def test_who_may_punish_whom(w):
    await w.message("/踢", user=CAROL, **SAID_BY_BOB)
    w.tg.extra_admins = [{"status": "administrator", "user": CAROL, **RIGHTS, "can_restrict_members": False}]
    w.guard.admin_cache.clear()
    await w.message("/踢", user=CAROL, **SAID_BY_BOB)
    await w.click("ban:2", CAROL)
    boss = {"reply_to_message": {**SAID_BY_BOB["reply_to_message"], "from": ADMIN}}
    await w.message("/踢", user=ADMIN, **boss)
    assert not w.did("banChatMember")


@scenario()
async def test_leaving_midway_through_quiz_resets_it(w):
    await join_with_quiz(w)
    await w.push(chat_member={
        "chat": {"id": CHAT, "type": "supergroup"}, "from": BOB, "date": 0,
        "old_chat_member": {"status": "member", "user": BOB}, "new_chat_member": {"status": "left", "user": BOB}})
    assert "until_date" in w.did("banChatMember")[0] and w.store.expired_pending(9e12) == []


def test_old_database_opens_with_new_tables(tmp_path):
    path = str(tmp_path / "old.db")
    old = Store(path)
    old.add_wallet(CHAT, TRON)
    old.db.execute("DROP TABLE points")
    old.db.close()
    new = Store(path)
    assert new.wallets(CHAT) == [TRON] and new.check_in(CHAT, 2, today())


def test_help_fits_in_one_message():
    assert len(HELP) < 4096
