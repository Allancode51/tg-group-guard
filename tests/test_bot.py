"""从 Telegram 更新进、到 Bot API 请求出的整条链路，只把网络换成假的。"""

import asyncio
import json
import time

from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from guard.bot import Guard, register
from guard.store import Store
from test_rules import TRON, TRON_FAKE

CHAT = -1001
ADMIN = {"id": 1, "is_bot": False, "first_name": "Allan", "username": "Allanmujie"}
BOB = {"id": 2, "is_bot": False, "first_name": "Bob", "username": "bob_88"}
BOT = {"id": 99, "is_bot": True, "first_name": "Guard", "username": "guard_bot"}
RIGHTS = dict.fromkeys((
    "can_be_edited", "is_anonymous", "can_manage_chat", "can_delete_messages", "can_manage_video_chats",
    "can_restrict_members", "can_promote_members", "can_change_info", "can_invite_users", "can_post_stories",
    "can_edit_stories", "can_delete_stories"), True)


class FakeTelegram(BaseRequest):
    def __init__(self):
        self.calls, self.members, self.fail, self.bot_is_admin = [], {}, {}, True
        self.extra_admins, self.chat = [], None

    read_timeout = 5

    async def initialize(self): ...
    async def shutdown(self): ...

    async def do_request(self, url, method, request_data=None, **kwargs):
        name = url.rsplit("/", 1)[1]
        params = dict(request_data.parameters) if request_data else {}
        self.calls.append((name, params))
        if name in self.fail:
            return 400, json.dumps({"ok": False, "error_code": 400, "description": self.fail[name]}).encode()
        message = {"message_id": 500 + len(self.calls), "date": 0, "chat": {"id": CHAT, "type": "supergroup"}}
        admins = [{"status": "creator", "user": ADMIN, "is_anonymous": False}]
        if self.bot_is_admin:
            admins.append({"status": "administrator", "user": BOT, **RIGHTS})
        admins += self.extra_admins
        result = {
            "createChatInviteLink": {"invite_link": "https://t.me/+abc", "creator": BOT, "creates_join_request": False,
                                     "is_primary": False, "is_revoked": False},
            "getChat": self.chat, "getMe": BOT, "getChatAdministrators": admins, "copyMessage": {"message_id": message["message_id"]},
            "getChatMember": self.members.get(params.get("user_id")),
            "sendMessage": message, "editMessageText": message, "editMessageReplyMarkup": message,
        }.get(name, True)
        return 200, json.dumps({"ok": True, "result": result}).encode()


class FakeTranslator:
    async def translate(self, text, langs, context):
        return {"en": f"EN:{text}"}


class World:
    def __init__(self, limit=300):
        self.tg, self.store = FakeTelegram(), Store(":memory:")
        self.guard = Guard(self.store, FakeTranslator(), limit)
        self.app = Application.builder().token("99:x").request(self.tg).get_updates_request(self.tg).build()
        register(self.app, self.guard)
        self.count = 0

    async def push(self, **body):
        self.count += 1
        await self.app.process_update(Update.de_json({"update_id": self.count, **body}, self.app.bot))
        await asyncio.sleep(0.01)

    async def message(self, text, user=BOB, kind="message", **extra):
        body = {"message_id": self.count + 10, "date": int(time.time()), "from": user, "text": text,
                "chat": {"id": CHAT, "type": "supergroup", "title": "G"}, **extra}
        if text.startswith("/") and text[1].isascii():  # Telegram 只给英文命令打标记
            body["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        await self.push(**{kind: body})

    async def join(self, user):
        await self.push(chat_member={
            "chat": {"id": CHAT, "type": "supergroup"}, "from": user, "date": 0,
            "old_chat_member": {"status": "left", "user": user}, "new_chat_member": {"status": "member", "user": user}})

    async def click(self, data, user):
        await self.push(callback_query={
            "id": "1", "from": user, "chat_instance": "1", "data": data,
            "message": {"message_id": 9, "date": 1, "text": "警报", "chat": {"id": CHAT, "type": "supergroup"}}})

    async def job(self, job):
        await job(type("Context", (), {"bot": self.app.bot, "application": self.app}))

    def did(self, name):
        return [params for call, params in self.tg.calls if call == name]

    @property
    def said(self):
        return "\n".join(p["text"] for p in self.did("sendMessage"))


def scenario(limit=300):
    def wrap(func):
        def test():
            async def go():
                world = World(limit)
                await world.app.initialize()
                await func(world)
                await world.app.shutdown()
            asyncio.run(go())
        test.__name__ = func.__name__
        return test
    return wrap


LINK = {"entities": [{"type": "url", "offset": 0, "length": 13}]}


@scenario()
async def test_message_gets_translated(w):
    await w.message("今天发货")
    assert w.did("sendMessage")[0]["text"] == "🇬🇧 EN:今天发货"


@scenario(limit=1)
async def test_quota_notice_is_sent_once(w):
    for _ in range(3):
        await w.message("今天发货")
    assert w.said.count("EN:") == 1 and w.said.count("额度用完") == 1


@scenario()
async def test_new_member_link_is_deleted_and_third_time_muted(w):
    await w.join(BOB)
    for _ in range(3):
        await w.message("https://ad.com", **LINK)
    assert len(w.did("deleteMessage")) == 3
    assert len(w.did("restrictChatMember")) == 1 and "禁言 24 小时" in w.said
    assert "EN:" not in w.said


@scenario()
async def test_old_member_and_admin_may_post_links(w):
    await w.message("https://ad.com", **LINK)
    await w.message("https://ad.com", user=ADMIN, **LINK)
    assert not w.did("deleteMessage")


@scenario()
async def test_blocked_word_cannot_hide_behind_command_or_edit(w):
    await w.message("/block 日赚过万", user=ADMIN)
    await w.message("/x 日赚过万")
    await w.message("日\u200b赚过万", kind="edited_message", edit_date=1)
    assert len(w.did("deleteMessage")) == 2


@scenario()
async def test_wallet_guard(w):
    await w.message(f"/addwallet {TRON}", user=ADMIN)
    before = len(w.did("sendMessage"))
    await w.message(TRON)
    assert len(w.did("sendMessage")) == before
    await w.message("TXYZopYRdj2D9XRtbG411XZZ3kM5VkAeBf")
    assert "不是本群登记" in w.said and not w.did("deleteMessage")
    await w.message(TRON_FAKE)
    assert "小心调包" in w.said and len(w.did("deleteMessage")) == 1


@scenario()
async def test_members_cannot_use_admin_commands(w):
    await w.message(f"/addwallet {TRON}")
    assert w.store.wallets(CHAT) == [] and "只有群主" in w.said


@scenario()
async def test_rename_is_announced(w):
    await w.message("hi there")
    await w.message("hi there", user={**BOB, "first_name": "Rob"})
    assert "名字：Bob → Rob" in w.said and not w.did("restrictChatMember")


@scenario()
async def test_silent_lurker_copying_admin_is_caught_by_sweep(w):
    await w.join(BOB)
    w.store.defer_check(CHAT, 2, 0)
    w.tg.members[2] = {"status": "member", "user": {**BOB, "first_name": "Allan ✅"}}
    await w.job(w.guard.sweep_names)
    assert "冒充管理员 Allan" in w.said and len(w.did("restrictChatMember")) == 1


@scenario()
async def test_only_admin_can_release(w):
    await w.click("pass:2", BOB)
    assert not w.did("restrictChatMember")
    await w.click("pass:2", ADMIN)
    assert len(w.did("restrictChatMember")) == 1


@scenario()
async def test_channel_identity_is_not_tracked_as_a_person(w):
    channel_bot = {"id": 136817688, "is_bot": True, "first_name": "Channel", "username": "Channel_Bot"}
    for title in ("频道A", "频道B"):
        await w.message("你好啊", user=channel_bot, sender_chat={"id": -1009, "type": "channel", "title": title})
    assert "改名提醒" not in w.said


@scenario()
async def test_settings_toggle_turns_translation_off(w):
    await w.click("set:translate", ADMIN)
    await w.message("今天发货")
    assert "EN:" not in w.said


@scenario()
async def test_chinese_commands_work_for_admin_only(w):
    await w.message(f"/登记地址 {TRON}")
    assert w.store.wallets(CHAT) == [] and "只有群主" in w.said
    await w.message(f"/登记地址 {TRON}", user=ADMIN)
    assert w.store.wallets(CHAT) == [TRON]
    await w.message("/屏蔽 日赚过万", user=ADMIN)
    assert w.store.words(CHAT) == ["日赚过万"]
    await w.message("/地址")
    assert "本群登记的收款地址" in w.said and "EN:" not in w.said


@scenario()
async def test_bare_word_opens_settings_for_admin_but_not_members(w):
    await w.message("设置")
    assert "点一下开关" not in w.said
    await w.message("设置", user=ADMIN)
    assert "点一下开关" in w.said
    await w.message("设置一下时间", user=ADMIN)
    assert w.said.count("点一下开关") == 1 and "EN:设置一下时间" in w.said


@scenario()
async def test_menu_is_accepted_by_telegram_rules(w):
    import re
    from guard.bot import set_menu
    await set_menu(w.app)
    menu = w.did("setMyCommands")[0]["commands"]
    assert all(re.fullmatch(r"[a-z0-9_]{1,32}", c["command"]) for c in menu)
    assert menu[0] == {"command": "settings", "description": "设置：开关各项功能"}


async def make_ad(w):
    source = {"message_id": 7, "date": 1, "chat": {"id": CHAT, "type": "supergroup"}, "text": "开会员找我"}
    await w.message("/广告 60\n联系客服 | https://t.me/x", user=ADMIN, reply_to_message=source)


@scenario()
async def test_ad_posts_with_button_and_replaces_previous(w):
    await make_ad(w)
    await w.job(w.guard.post_ads)
    await w.job(w.guard.post_ads)
    posts = w.did("copyMessage")
    assert len(posts) == 1 and posts[0]["message_id"] == 7
    assert "https://t.me/x" in json.dumps(posts[0]["reply_markup"])
    ad = w.store.ads(CHAT)[0]
    w.store.reschedule_ad(ad.id, 0, ad.last_message)
    await w.job(w.guard.post_ads)
    assert len(w.did("copyMessage")) == 2
    assert w.did("deleteMessage")[0]["message_id"] == ad.last_message


@scenario()
async def test_ad_is_not_posted_where_bot_is_not_admin(w):
    w.tg.bot_is_admin = False
    await make_ad(w)
    await w.job(w.guard.post_ads)
    assert not w.did("copyMessage")


@scenario()
async def test_ad_with_deleted_source_is_stopped(w):
    await make_ad(w)
    w.tg.fail["copyMessage"] = "Bad Request: message to copy not found"
    await w.job(w.guard.post_ads)
    assert w.store.ads(CHAT) == [] and "已停用" in w.said


@scenario()
async def test_leaving_group_erases_its_data(w):
    await w.message(f"/addwallet {TRON}", user=ADMIN)
    await w.push(my_chat_member={
        "chat": {"id": CHAT, "type": "supergroup"}, "from": ADMIN, "date": 0,
        "old_chat_member": {"status": "member", "user": BOT}, "new_chat_member": {"status": "left", "user": BOT}})
    assert w.store.wallets(CHAT) == []


def test_supergroup_upgrade_keeps_settings():
    store = Store(":memory:")
    store.add_wallet(-5, TRON)
    store.migrate(-5, CHAT)
    assert store.wallets(CHAT) == [TRON]
