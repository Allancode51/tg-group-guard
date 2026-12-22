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
    assert w.store.points(CHAT, 2) == 88 and "今天签过了" in w.said
    for _ in range(35):
        await w.message("👍")
    assert w.store.points(CHAT, 2) == 118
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
    assert new.wallets(CHAT) == [TRON] and new.check_in(CHAT, 2, today(), today(-1)) == (1, 1, 1)


def test_help_fits_in_one_message():
    assert len(HELP) < 4096


@scenario()
async def test_checkin_message_shows_rank_streak_rewards_and_buttons(w):
    await w.message("/签到积分 88 10", user=ADMIN)
    await w.message("/兑换奖励 三个月会员 | 11111", user=ADMIN)
    await w.message("/签到按钮\n代开会员 | https://t.me/x", user=ADMIN)
    w.store.check_in(CHAT, 3, today(), today(-1))
    w.store.check_in(CHAT, 2, today(-1), today(-2))
    await w.message("签到")
    last = w.did("sendMessage")[-1]
    for part in ("今天第 2 位", "获得 98 积分（含连签奖励 10）", "连续 2 天，累计 2 天", "11111 积分　三个月会员"):
        assert part in last["text"]
    assert "https://t.me/x" in json.dumps(last["reply_markup"])


def test_missing_a_day_restarts_the_streak():
    store = Store(":memory:")
    store.check_in(CHAT, 2, "2026-12-01", "2026-11-30")
    assert store.check_in(CHAT, 2, "2026-12-03", "2026-12-02") == (1, 1, 2)


def test_checkins_from_the_previous_version_are_kept(tmp_path):
    path = str(tmp_path / "old.db")
    store = Store(path)
    store.db.execute("DROP TABLE points")
    store.db.execute("CREATE TABLE points(chat INTEGER, user INTEGER, points INTEGER NOT NULL DEFAULT 0, "
                     "checkin TEXT, PRIMARY KEY(chat, user))")
    store.db.execute("INSERT INTO points VALUES(?,2,10,'2026-12-22')", (CHAT,))
    store.db.close()
    store = Store(path)
    assert store.points(CHAT, 2) == 10
    assert store.check_in(CHAT, 2, "2026-12-23", "2026-12-22") == (1, 2, 2)


async def order_membership(w):
    await w.message("/兑换奖励 会员<年> | 100", user=ADMIN)
    w.store.add_points(CHAT, 2, 150)
    await w.click("r:1", BOB)
    assert w.store.points(CHAT, 2) == 150  # 第一下只是确认
    await w.click("r:1", BOB)


@scenario()
async def test_redeem_then_deliver(w):
    await order_membership(w)
    assert w.store.points(CHAT, 2) == 50 and "会员&lt;年&gt;" in w.said and "请处理" in w.said
    await w.click("done:1", BOB)
    assert w.store.orders(CHAT, 1)[0][3] == "待发货"
    await w.click("done:1", ADMIN)
    await w.click("back:1", ADMIN)  # 已发货的不能再退
    assert w.store.orders(CHAT, 1)[0][3] == "已发货" and w.store.points(CHAT, 2) == 50
    await w.click("r:1", BOB)
    await w.click("r:1", BOB)
    assert w.store.points(CHAT, 2) == 50  # 分不够


@scenario()
async def test_refund_returns_points_once(w):
    await order_membership(w)
    await w.click("back:1", ADMIN)
    await w.click("back:1", ADMIN)
    assert w.store.points(CHAT, 2) == 150


async def join_by_link(w, user, link):
    await w.push(chat_member={
        "chat": {"id": CHAT, "type": "supergroup"}, "from": user, "date": 0,
        "invite_link": {"invite_link": link, "creator": BOT, "creates_join_request": False,
                        "is_primary": False, "is_revoked": False},
        "old_chat_member": {"status": "left", "user": user}, "new_chat_member": {"status": "member", "user": user}})


async def leave(w, user):
    await w.push(chat_member={
        "chat": {"id": CHAT, "type": "supergroup"}, "from": user, "date": 0,
        "old_chat_member": {"status": "member", "user": user}, "new_chat_member": {"status": "left", "user": user}})


@scenario()
async def test_invite_pays_after_a_day_and_cannot_be_farmed(w):
    await w.message("邀请链接")
    await w.message("邀请链接")
    assert len(w.did("createChatInviteLink")) == 1
    link = w.store.invite_link(CHAT, 2)
    await join_by_link(w, CAROL, link)
    w.tg.members[3] = {"status": "member", "user": CAROL}
    await w.job(w.guard.community.tick)
    assert w.store.points(CHAT, 2) == 0
    w.store.db.execute("UPDATE invites SET due=0")
    await w.job(w.guard.community.tick)
    await w.job(w.guard.community.tick)
    assert w.store.points(CHAT, 2) == 88
    await leave(w, CAROL)
    assert w.store.points(CHAT, 2) == 0
    await join_by_link(w, CAROL, link)
    w.store.db.execute("UPDATE invites SET due=0")
    await w.job(w.guard.community.tick)
    assert w.store.points(CHAT, 2) == 0


@scenario()
async def test_old_member_returning_by_link_does_not_count(w):
    await w.message("你好", user=CAROL)
    await w.message("邀请链接")
    await leave(w, CAROL)
    await join_by_link(w, CAROL, w.store.invite_link(CHAT, 2))
    assert w.store.invite_counts(CHAT, 2) == (0, 0)


def carol_is_plain_admin(w):
    w.tg.extra_admins = [{"status": "administrator", "user": CAROL, **RIGHTS}]


@scenario()
async def test_plain_admin_moderates_but_cannot_change_settings(w):
    carol_is_plain_admin(w)
    await w.message("/签到积分 9999", user=CAROL)
    await w.message("/加分 9999", user=CAROL, **SAID_BY_BOB)
    await w.message(f"/登记地址 {TRON}", user=CAROL)
    await w.click("set:spam", CAROL)
    assert w.store.checkin_points(CHAT) == (88, 0) and w.store.points(CHAT, 2) == 0
    assert w.store.wallets(CHAT) == [] and w.store.enabled(CHAT, "spam") and "只有群主能用" in w.said
    await w.message("/禁言 10", user=CAROL, **SAID_BY_BOB)
    assert len(w.did("restrictChatMember")) == 1


@scenario()
async def test_operator_ranks_above_owner_except_for_wallets(w):
    w.guard.operator = CAROL["id"]
    await w.message("/签到积分 66", user=CAROL)
    await w.message("/踢", user=CAROL, **SAID_BY_BOB)
    await w.click("set:spam", CAROL)
    await w.message(f"/登记地址 {TRON}", user=CAROL)
    assert w.store.checkin_points(CHAT) == (66, 0) and len(w.did("banChatMember")) == 1
    assert not w.store.enabled(CHAT, "spam") and w.store.wallets(CHAT) == []


@scenario()
async def test_anonymous_admin_cannot_use_owner_commands(w):
    anonymous = {"sender_chat": {"id": CHAT, "type": "supergroup", "title": "G"}}
    bot = {"id": 1087968824, "is_bot": True, "first_name": "Group"}
    await w.message("/签到积分 66", user=bot, **anonymous)
    assert w.store.checkin_points(CHAT) == (88, 0) and "关掉匿名" in w.said
    await w.message("/屏蔽 日赚过万", user=bot, **anonymous)
    assert w.store.words(CHAT) == ["日赚过万"]


def test_points_and_rewards_are_separate_per_group():
    store = Store(":memory:")
    store.set_checkin_points(CHAT, 66, 0)
    store.add_reward(CHAT, "会员", 100)
    store.add_points(CHAT, 2, 5)
    assert store.checkin_points(-2) == (88, 0) and store.rewards(-2) == [] and store.points(-2, 2) == 0


def test_wrong_owner_id_is_ignored_instead_of_crashing():
    from guard.bot import operator_id
    assert [operator_id(v) for v in ("MJ9651", "@MJ9651", "", " 12345 ")] == [0, 0, 0, 12345]


@scenario()
async def test_private_start_shows_user_id(w):
    await w.push(message={"message_id": 1, "date": 1, "from": BOB, "text": "/start", "chat": {"id": 2, "type": "private"},
                          "entities": [{"type": "bot_command", "offset": 0, "length": 6}]})
    assert "你的用户 ID：2" in w.said
