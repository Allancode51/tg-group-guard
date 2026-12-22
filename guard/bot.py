"""Telegram 接线：收消息 -> 查规则 -> 执行动作。"""

import asyncio
import logging
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from telegram import (
    Bot, Chat, ChatMember, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update, User,
)
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application, ApplicationHandlerStop, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes,
    MessageHandler, filters,
)

from . import rules
from .community import LOCAL_TIME, Community
from .store import FEATURES, Store
from .translate import Translator

log = logging.getLogger(__name__)

NEW_MEMBER_SECONDS = 24 * 3600
STRIKES_TO_MUTE = 3
MUTE_HOURS = 24
MAX_ADS = 5
MAX_TRANSLATE_CHARS = 3000
MAX_PENDING_TRANSLATIONS = 20
SWEEP_BATCH = 20           # 每分钟主动查多少个成员的名字
SWEEP_AGE = 600            # 同一个人最多 10 分钟查一次
TRANSLATIONS_PER_MINUTE = 15  # Telegram 限制机器人每群每分钟约 20 条，留点余量给警报

# 谁能用。收款地址是防骗的根，只认群主本人，连机器人运营者也不能改
EVERYONE, ADMIN, OWNER, GROUP_OWNER = range(4)

# 命令：英文名 -> (中文名, 菜单说明, 谁能用)
COMMANDS = {
    "settings": ("设置", "开关各项功能", ADMIN),
    "langs": ("语言", "设置翻译语言", OWNER),
    "wallets": ("地址", "查看登记的收款地址", EVERYONE),
    "addwallet": ("登记地址", "登记收款地址", GROUP_OWNER),
    "delwallet": ("删除地址", "删除登记的地址", GROUP_OWNER),
    "words": ("屏蔽词", "查看屏蔽词", ADMIN),
    "block": ("屏蔽", "加屏蔽词", ADMIN),
    "unblock": ("取消屏蔽", "删屏蔽词", ADMIN),
    "ad": ("广告", "回复一条消息，定时重复发", OWNER),
    "ads": ("广告列表", "查看定时广告", ADMIN),
    "delad": ("停止广告", "按编号停掉广告", OWNER),
    "welcome": ("欢迎", "设置欢迎新人的话", OWNER),
    "reply": ("自动回复", "关键词自动回复", ADMIN),
    "replies": ("回复列表", "查看自动回复", ADMIN),
    "delreply": ("删除回复", "删掉一条自动回复", ADMIN),
    "forcesub": ("强制关注", "关注频道才能发言", OWNER),
    "stats": ("统计", "发言统计", ADMIN),
    "checkin": ("签到", "每天签到拿积分", EVERYONE),
    "points": ("积分", "查看我的积分", EVERYONE),
    "rank": ("积分榜", "积分排名", EVERYONE),
    "redeem": ("兑换", "用积分换奖励", EVERYONE),
    "invite": ("邀请链接", "拿专属链接，拉人加分", EVERYONE),
    "orders": ("兑换记录", "最近的兑换", EVERYONE),
    "setcheckin": ("签到积分", "设置签到给多少分", OWNER),
    "checkinbuttons": ("签到按钮", "签到消息下面挂按钮", OWNER),
    "addreward": ("兑换奖励", "添加可兑换的奖励", OWNER),
    "delreward": ("删除奖励", "按编号删除奖励", OWNER),
    "setinvite": ("邀请积分", "设置拉一个人给多少分", OWNER),
    "addpoints": ("加分", "回复某人，加减积分", OWNER),
    "lottery": ("抽奖", "发起抽奖", ADMIN),
    "cancel": ("取消抽奖", "按编号取消抽奖", ADMIN),
    "mute": ("禁言", "回复某人，禁言", ADMIN),
    "unmute": ("解禁", "回复某人，解除限制", ADMIN),
    "kick": ("踢", "回复某人，踢出群", ADMIN),
    "ban": ("拉黑", "回复某人，踢出并拉黑", ADMIN),
    "warn": ("警告", "回复某人，警告一次", ADMIN),
    "help": ("帮助", "查看用法", EVERYONE),
}
CHINESE = {chinese: name for name, (chinese, _, _) in COMMANDS.items()}
BARE = {"设置", "帮助", "广告列表", "统计", "签到", "积分", "积分榜", "兑换", "邀请链接", "兑换记录"}  # 单独发这几个词，不加斜杠也认

HELP = """我是群管家，拉我进群并设为管理员（给「删除消息」和「封禁用户」权限）就能用。

【所有人】
签到　每天拿积分
积分　积分榜　看积分和排名
兑换　兑换记录　用积分换奖励
邀请链接　拉新人拿积分
/地址　看本群登记的收款地址

【群主】
设置　开关各项功能（新人验证在这里开）
/语言 zh km en　翻译语言
/欢迎 欢迎 {名字} 来到 {群名}
/强制关注 @频道　关注了才能发言
/登记地址 T...　/删除地址 T...
/广告 120　回复一条消息，每 120 分钟发一次
/停止广告 编号
/签到积分 88　后面再写个数，就是连签每天多加的分
/签到按钮　下一行起写：文字 | 链接
/兑换奖励 三个月会员 | 11111　/删除奖励 编号
/邀请积分 88
/加分 50　回复某人，扣分写 -50

【管理员】
/屏蔽 词　/取消屏蔽 词　/屏蔽词
/自动回复 关键词 | 回复内容
/回复列表　/删除回复 关键词
/抽奖 奖品 | 中奖人数 | 几分钟后开奖 | 报名积分
/取消抽奖 编号
统计　广告列表

【管理员管人，都要回复那个人的消息】
/禁言 60　/解禁　/踢　/拉黑　/警告 原因

没带斜杠的几个，直接发字就行。"""

INTRO = """大家好，我是群管家：自动翻译、拦广告、核对收款地址、改名提醒、积分抽奖。
请管理员给我「删除消息」和「封禁用户」权限，再发 /设置。
说明：开着翻译时，消息会发给翻译接口处理。机器人的运营者可以协助改设置，但不能改登记的收款地址。
我不保存聊天内容，只记录成员的名字、用户名、发言条数和积分。"""


class Guard:
    def __init__(self, store: Store, translator: Translator | None, daily_limit: int, operator: int = 0):
        self.store = store
        self.translator = translator
        self.daily_limit = daily_limit
        self.operator = operator  # 机器人运营者的用户 ID，0 表示没设
        self.community = Community(self)
        self.admin_cache: dict[int, tuple[float, dict[int, ChatMember]]] = {}
        self.history: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=10))
        self.sent: dict[int, deque[float]] = defaultdict(deque)
        self.pending: dict[int, int] = defaultdict(int)
        self.locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    # ---- 权限 ----
    async def admins(self, bot: Bot, chat_id: int) -> dict[int, ChatMember]:
        cached = self.admin_cache.get(chat_id)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        result = {member.user.id: member for member in await bot.get_chat_administrators(chat_id)}
        self.admin_cache[chat_id] = (time.time(), result)
        return result

    async def can_restrict(self, bot: Bot, chat_id: int, user_id: int) -> bool:
        """这个管理员自己有没有封禁权。没有的话，不能借机器人的手去封人。"""
        if self.operator and user_id == self.operator:
            return True
        member = (await self.admins(bot, chat_id)).get(user_id)
        return bool(member) and (member.status == ChatMember.OWNER or bool(member.can_restrict_members))

    async def sent_by_admin(self, bot: Bot, message: Message) -> bool:
        if message.sender_chat:  # 匿名管理员发言时，sender_chat 就是本群；其他频道身份不算
            return message.sender_chat.id == message.chat_id
        return bool(message.from_user) and await self.allowed(bot, message.chat_id, message.from_user.id, ADMIN)

    async def allowed(self, bot: Bot, chat_id: int, user_id: int, level: int) -> bool:
        if level == EVERYONE:
            return True
        if self.operator and user_id == self.operator and level != GROUP_OWNER:
            return True
        member = (await self.admins(bot, chat_id)).get(user_id)
        return bool(member) and (level == ADMIN or member.status == ChatMember.OWNER)

    # ---- 收消息 ----
    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        if message.migrate_to_chat_id:
            self.store.migrate(message.chat_id, message.migrate_to_chat_id)
            return
        if message.is_automatic_forward or message.new_chat_members or message.left_chat_member:
            return
        is_admin = await self.sent_by_admin(context.bot, message)
        if message.from_user and not message.sender_chat:
            await self.check_identity(context.bot, message.chat, message.from_user)
        if not is_admin and await self.block_spam(context.bot, message):
            raise ApplicationHandlerStop
        if not is_admin and await self.community.block_unfollowed(context.bot, message):
            raise ApplicationHandlerStop
        if await self.guard_wallet(context.bot, message, is_admin):
            raise ApplicationHandlerStop
        text = message.text or message.caption or ""
        if update.message and not text.startswith("/") and not command_name(text):
            await self.community.on_talk(context.bot, message)
            self.queue_translation(message, context)

    # ---- 广告拦截 ----
    async def block_spam(self, bot: Bot, message: Message) -> bool:
        chat_id = message.chat_id
        if not self.store.enabled(chat_id, "spam"):
            return False
        text = rules.clean(message.text or message.caption or "").casefold()
        reason = None
        if any(word.casefold() in text for word in self.store.words(chat_id)):
            reason = "含屏蔽词"
        elif message.from_user and not message.sender_chat:
            is_new = time.time() - self.store.joined_at(chat_id, message.from_user.id) < NEW_MEMBER_SECONDS
            entities = (message.entities or ()) + (message.caption_entities or ())
            has_link = any(entity.type in ("url", "text_link") for entity in entities)
            if is_new and (has_link or message.forward_origin or message.reply_markup):
                reason = "进群不满 24 小时，不能发链接或转发"
        if not reason or not await self.delete(message):
            return False

        note = f"🚫 已删除 {sender_name(message)} 的消息：{reason}。"
        if message.from_user and not message.sender_chat:
            note += "\n" + await self.punish(bot, message.chat, message.from_user)
        await self.say(bot, chat_id, note)
        return True

    async def punish(self, bot: Bot, chat: Chat, user: User) -> str:
        """记一次违规，满次数就禁言。广告拦截和管理员警告共用一个计数。"""
        strikes = self.store.add_strike(chat.id, user.id)
        if not strikes:  # 还没见过这个人，先建档再记
            self.store.observe(chat.id, user.id, user.full_name, user.username or "", time.time())
            strikes = self.store.add_strike(chat.id, user.id)
        if strikes >= STRIKES_TO_MUTE:
            until = datetime.now(timezone.utc) + timedelta(hours=MUTE_HOURS)
            if await self.mute(bot, chat.id, user.id, until):
                self.store.clear_strikes(chat.id, user.id)
                return f"已违规 {strikes} 次，禁言 {MUTE_HOURS} 小时。"
        return f"第 {strikes} 次违规，满 {STRIKES_TO_MUTE} 次禁言 {MUTE_HOURS} 小时。"

    # ---- 地址保护 ----
    async def guard_wallet(self, bot: Bot, message: Message, is_admin: bool) -> bool:
        """返回 True 表示消息已被删除。"""
        chat_id = message.chat_id
        text = message.text or message.caption or ""
        if not self.store.enabled(chat_id, "wallet"):
            return False
        if is_admin and command_name(text) in ("addwallet", "delwallet"):
            return False
        registered = [a for item in self.store.wallets(chat_id) for a in rules.find_addresses(item)]
        if not registered:
            return False
        verdicts = {rules.check_address(address, registered) for address in rules.find_addresses(text)}
        if "lookalike" in verdicts:
            deleted = not is_admin and await self.delete(message)
            await self.say(
                bot, chat_id,
                f"🚨 小心调包！{sender_name(message)} 发的地址跟本群登记的很像，但不是同一个，千万别转账。"
                + ("消息已删除。" if deleted else "") + "\n正确地址发 /地址 查看。",
                None if deleted else message.message_id,
            )
            return deleted
        if "unknown" in verdicts:
            await self.say(
                bot, chat_id, "⚠️ 这不是本群登记的收款地址。转账前先找管理员核实，登记的地址发 /地址 查看。",
                message.message_id,
            )
        return False

    # ---- 改名提醒 / 防冒充 ----
    async def check_identity(self, bot: Bot, chat: Chat, user: User, joined: bool = False) -> bool:
        """返回 True 表示疑似冒充管理员，已经处理。"""
        now, username = time.time(), user.username or ""
        old = self.store.observe(chat.id, user.id, user.full_name, username, now)
        if joined:
            self.store.mark_joined(chat.id, user.id, now)
        if not (old or joined) or not self.store.enabled(chat.id, "rename"):
            return False
        admins = await self.admins(bot, chat.id)
        lines = []
        if old and old[0] != user.full_name:
            lines.append(f"名字：{old[0]} → {user.full_name}")
        if old and old[1] != username:
            lines.append(f"用户名：{at(old[1])} → {at(username)}")

        target = None
        if user.id not in admins:
            target = next((a for a in (m.user for m in admins.values()) if not a.is_bot and impersonates(user, a)), None)
        if target:
            self.store.take_pending(chat.id, user.id)  # 作废新人验证，免得答对题就解了禁言
            muted = await self.mute(bot, chat.id, user.id)
            head = f"🚨 有人疑似冒充管理员 {target.full_name}（ID {user.id}）"
            tail = "已禁言，等管理员确认。" if muted else "我没有禁言权限，请管理员处理。"
            buttons = [[
                InlineKeyboardButton("✅ 是误会，放行", callback_data=f"pass:{user.id}"),
                InlineKeyboardButton("⛔ 踢出并拉黑", callback_data=f"ban:{user.id}"),
            ]]
            body = lines or [f"名字：{user.full_name}　用户名：{at(username)}"]
            await self.say(bot, chat.id, "\n".join([head, *body, tail]), markup=InlineKeyboardMarkup(buttons))
        elif lines:
            await self.say(bot, chat.id, "\n".join([f"✏️ 改名提醒（ID {user.id}）", *lines]))
        return bool(target)

    async def on_chat_member(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        change = update.chat_member
        self.admin_cache.pop(change.chat.id, None)
        user = change.new_chat_member.user
        was, now = is_in_group(change.old_chat_member), is_in_group(change.new_chat_member)
        if now and not user.is_bot:
            suspicious = await self.check_identity(context.bot, change.chat, user, joined=not was)
            if not was and change.invite_link:
                self.community.record_invite(change.chat.id, user, change.invite_link.invite_link)
            if not was and not suspicious:
                await self.community.on_join(context.bot, change.chat, change.new_chat_member, change.from_user)
        elif was and not now:
            self.store.forget_member(change.chat.id, user.id)
            self.store.invitee_left(change.chat.id, user.id)
            pending = self.store.take_pending(change.chat.id, user.id)
            if pending:  # 没答题就退群：短暂封一下，清掉禁言状态，下次进来重新答题
                await self.community.remove(context.bot, change.chat.id, pending[1])
                await self.community.kick(context.bot, change.chat.id, user.id)

    async def on_my_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        change = update.my_chat_member
        self.admin_cache.pop(change.chat.id, None)
        if change.chat.type not in (Chat.GROUP, Chat.SUPERGROUP):
            return
        was, now = is_in_group(change.old_chat_member), is_in_group(change.new_chat_member)
        if now and not was:
            await self.say(context.bot, change.chat.id, INTRO)
        elif was and not now:
            self.store.drop_chat(change.chat.id)

    async def sweep_names(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Telegram 不会推送改名事件，潜水的人只能主动去查。"""
        now = time.time()
        for chat_id, user_id in self.store.stalest_members(SWEEP_BATCH, now - SWEEP_AGE):
            self.store.defer_check(chat_id, user_id, now)
            if not self.store.enabled(chat_id, "rename"):
                continue
            try:
                member = await context.bot.get_chat_member(chat_id, user_id)
                if is_in_group(member):
                    await self.check_identity(context.bot, Chat(chat_id, Chat.SUPERGROUP), member.user)
                else:
                    self.store.forget_member(chat_id, user_id)
            except TelegramError as error:
                log.warning("查成员 %s/%s 失败：%s", chat_id, user_id, error)

    # ---- 翻译 ----
    def queue_translation(self, message: Message, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id, text = message.chat_id, message.text or message.caption or ""
        if (
            not self.translator or not self.store.enabled(chat_id, "translate") or len(text) > MAX_TRANSLATE_CHARS or not rules.worth_translating(text)
        ):
            return
        earlier = list(self.history[chat_id])
        self.history[chat_id].append(text)
        if self.pending[chat_id] >= MAX_PENDING_TRANSLATIONS:
            log.warning("群 %s 消息太快，跳过一条翻译", chat_id)
            return
        used = self.store.use_quota(chat_id, datetime.now(LOCAL_TIME).date().isoformat())
        if used > self.daily_limit:
            if used == self.daily_limit + 1:
                context.application.create_task(
                    self.say(context.bot, chat_id, f"今天的 {self.daily_limit} 条翻译额度用完了，明天自动恢复。")
                )
            return
        self.pending[chat_id] += 1
        # 放后台跑，翻译慢的时候不耽误删广告和报警
        context.application.create_task(self.translate(context.bot, message, text, earlier))

    async def translate(self, bot: Bot, message: Message, text: str, earlier: list[str]) -> None:
        chat_id = message.chat_id
        try:
            result = await self.translator.translate(text, self.store.langs(chat_id), earlier)
            if not result:
                return
            reply = "\n".join(f"{rules.LANGS[lang]} {value}" for lang, value in result.items())
            for start in range(0, len(reply), 4000):
                await self.wait_for_slot(chat_id)
                await self.say(bot, chat_id, reply[start:start + 4000], message.message_id, silent=True)
        finally:
            self.pending[chat_id] -= 1

    async def wait_for_slot(self, chat_id: int) -> None:
        async with self.locks[chat_id]:
            sent = self.sent[chat_id]
            while sent and time.monotonic() - sent[0] >= 60:
                sent.popleft()
            if len(sent) >= TRANSLATIONS_PER_MINUTE:
                await asyncio.sleep(60 - (time.monotonic() - sent.popleft()))
            sent.append(time.monotonic())

    # ---- 定时广告 ----
    async def post_ads(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        for ad in self.store.due_ads(time.time()):
            next_at = time.time() + ad.minutes * 60
            try:
                if context.bot.id not in await self.admins(context.bot, ad.chat):
                    self.store.reschedule_ad(ad.id, next_at, ad.last_message)  # 不是管理员就不发
                    continue
                rows = [[InlineKeyboardButton(label, url=url)] for label, url in ad.buttons]
                posted = await context.bot.copy_message(
                    ad.chat, ad.chat, ad.message, reply_markup=InlineKeyboardMarkup(rows) if rows else None
                )
            except (BadRequest, Forbidden) as error:
                log.warning("广告 %s 停用：%s", ad.id, error)
                self.store.remove_ad(ad.chat, ad.id)
                await self.say(context.bot, ad.chat, f"广告 {ad.id} 发不出去，已停用（{error}）。原消息被删了就重新设一条。")
                continue
            except TelegramError as error:
                log.warning("广告 %s 这次没发出去，下一分钟重试：%s", ad.id, error)
                continue
            self.store.reschedule_ad(ad.id, next_at, posted.message_id)
            if ad.last_message:  # 删掉上一条，不刷屏
                try:
                    await context.bot.delete_message(ad.chat, ad.last_message)
                except TelegramError as error:
                    log.info("旧广告没删掉：%s", error)

    # ---- 命令 ----
    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        extra = f"\n\n你的用户 ID：{message.from_user.id}" if message.chat.type == Chat.PRIVATE else ""
        await message.reply_text(HELP + extra)

    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("点一下开关（只有群主能改）：", reply_markup=self.settings_markup(update.message.chat_id))

    def settings_markup(self, chat_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(f"{'✅' if self.store.enabled(chat_id, key) else '❌'} {label}", callback_data=f"set:{key}")]
            for key, label in FEATURES.items()
        ])

    async def cmd_langs(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        langs = list(dict.fromkeys(arg.lower() for arg in context.args))
        if not langs or any(lang not in rules.LANGS for lang in langs):
            current = " ".join(self.store.langs(update.message.chat_id))
            await update.message.reply_text(f"现在是：{current}\n可选：{' '.join(rules.LANGS)}\n例如：/语言 zh km en")
            return
        self.store.set_langs(update.message.chat_id, langs)
        await update.message.reply_text(f"翻译语言已改为：{' '.join(langs)}")

    async def cmd_addwallet(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        found = rules.find_addresses(" ".join(context.args))
        if not found:
            await update.message.reply_text("没认出地址。支持 TRON（T 开头）、EVM（0x 开头）、TON（UQ/EQ 开头）。\n例如：/登记地址 T...")
            return
        for address in found:
            self.store.add_wallet(update.message.chat_id, address.text)
        await update.message.reply_text("已登记，请逐字核对：\n" + "\n".join(a.text for a in found))

    async def cmd_delwallet(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.message.chat_id
        keys = {a.key for a in rules.find_addresses(" ".join(context.args))}
        removed = [w for w in self.store.wallets(chat_id) if any(a.key in keys for a in rules.find_addresses(w))]
        for wallet in removed:
            self.store.remove_wallet(chat_id, wallet)
        await update.message.reply_text("已删除：\n" + "\n".join(removed) if removed else "没有登记过这个地址。")

    async def cmd_wallets(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        wallets = self.store.wallets(update.message.chat_id)
        await update.message.reply_text("本群登记的收款地址：\n" + "\n".join(wallets) if wallets else "还没登记收款地址。")

    async def cmd_block(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        word = " ".join(context.args).strip()
        if len(word) < 2:
            await update.message.reply_text("屏蔽词至少两个字，例如：/屏蔽 日赚过万")
            return
        self.store.add_word(update.message.chat_id, word)
        await update.message.reply_text(f"已屏蔽：{word}")

    async def cmd_unblock(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        word = " ".join(context.args).strip()
        done = self.store.remove_word(update.message.chat_id, word)
        await update.message.reply_text(f"已取消屏蔽：{word}" if done else "没有这个屏蔽词，发 /屏蔽词 查看。")

    async def cmd_words(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        words = self.store.words(update.message.chat_id)
        await update.message.reply_text("屏蔽词：\n" + "\n".join(words) if words else "还没有屏蔽词，用 /屏蔽 添加。")

    async def cmd_ad(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        source = message.reply_to_message
        if not source:
            await message.reply_text(
                "先发一条广告（文字、图片、视频都行），再回复它：\n/广告 120\n联系客服 | https://t.me/xxx\n\n"
                "意思是每 120 分钟发一次，下面带一个按钮。按钮可以不写，也可以写多行。"
            )
            return
        try:
            minutes, buttons = rules.parse_ad(message.text)
        except ValueError as error:
            await message.reply_text(str(error))
            return
        if len(self.store.ads(message.chat_id)) >= MAX_ADS:
            await message.reply_text(f"每个群最多 {MAX_ADS} 条广告，先用 /停止广告 停掉一条。")
            return
        ad_id = self.store.add_ad(message.chat_id, source.message_id, minutes, buttons, time.time())
        await message.reply_text(
            f"广告 {ad_id} 已设好，一分钟内发第一条，之后每 {minutes} 分钟一条。\n"
            f"原消息别删，删了就发不出来。停掉用 /停止广告 {ad_id}"
        )

    async def cmd_ads(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        ads = self.store.ads(update.message.chat_id)
        lines = [
            f"编号 {ad.id}：每 {ad.minutes} 分钟，下次 {datetime.fromtimestamp(ad.next, LOCAL_TIME):%m-%d %H:%M}"
            for ad in ads
        ]
        await update.message.reply_text("\n".join(lines) or "没有定时广告。")

    async def cmd_delad(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        arg = context.args[0] if context.args else ""
        done = arg.isdecimal() and self.store.remove_ad(update.message.chat_id, int(arg))
        await update.message.reply_text(f"广告 {arg} 已停。" if done else "没有这个编号，发 /广告列表 查看。")

    def restricted(self, handler, level: int):
        async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            message = update.message
            if message.sender_chat:  # 匿名身份：只知道是某个管理员，分不出是不是群主
                ok = level == ADMIN and message.sender_chat.id == message.chat_id
            else:
                ok = await self.allowed(context.bot, message.chat_id, message.from_user.id, level)
            if ok:
                await handler(update, context)
            elif level == ADMIN:
                await message.reply_text("这个命令只有管理员能用。")
            else:
                await message.reply_text(
                    "这个命令只有群主能用。" + ("你现在是匿名身份，群主请先关掉匿名再发。" if message.sender_chat else "")
                )
        return wrapped

    async def on_chinese_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Telegram 只认英文命令，「/设置」会当普通文字送来，在这里转给对应的处理函数。"""
        text = update.message.text
        name = command_name(text)
        if not name:
            return
        if not text.startswith("/") and COMMANDS[name][2] and not await self.sent_by_admin(context.bot, update.message):
            return  # 普通群员聊天时说了句「设置」，不搭理
        context.args = text.split()[1:]
        await self.handler_for(name)(update, context)

    def handler_for(self, name: str):
        handler = getattr(self, f"cmd_{name}", None) or getattr(self.community, f"cmd_{name}")
        level = COMMANDS[name][2]
        return handler if level == EVERYONE else self.restricted(handler, level)

    async def on_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query.message:
            await query.answer("这条消息太旧了。")
            return
        chat_id = query.message.chat.id
        kind, *values = query.data.split(":")
        if kind == "v":
            await self.community.on_verify(context.bot, query, int(values[0]), int(values[1]))
            return
        if kind == "join":
            await self.community.on_enter(query, int(values[0]))
            return
        if kind == "r":
            await self.community.on_redeem(context.bot, query, int(values[0]))
            return
        if not await self.allowed(context.bot, chat_id, query.from_user.id, ADMIN):
            await query.answer("只有管理员能点。", show_alert=True)
            return
        if kind in ("done", "back"):
            await self.community.on_order(query, int(values[0]), kind == "done")
            return
        action, _, value = query.data.partition(":")
        if action == "set" and value in FEATURES:
            if not await self.allowed(context.bot, chat_id, query.from_user.id, OWNER):
                await query.answer("只有群主能改设置。", show_alert=True)
                return
            self.store.toggle(chat_id, value)
            await query.answer()
            await query.edit_message_reply_markup(self.settings_markup(chat_id))
            return
        if not await self.can_restrict(context.bot, chat_id, query.from_user.id):
            await query.answer("你没有「封禁用户」权限。", show_alert=True)
            return
        try:
            if action == "pass":
                await context.bot.restrict_chat_member(chat_id, int(value), ChatPermissions.all_permissions())
                result = "已放行"
            else:
                await context.bot.ban_chat_member(chat_id, int(value))
                result = "已踢出并拉黑"
        except TelegramError as error:
            await query.answer(f"没成功：{error}"[:200], show_alert=True)
            return
        await query.answer(result)
        await query.edit_message_text(f"{query.message.text}\n\n{result}，操作人：{query.from_user.full_name}")

    # ---- 动作 ----
    async def say(self, bot: Bot, chat_id: int, text: str, reply_to: int | None = None,
                  markup: InlineKeyboardMarkup | None = None, silent: bool = False,
                  parse_mode: str | None = None) -> Message | None:
        try:
            return await bot.send_message(
                chat_id, text, reply_to_message_id=reply_to, allow_sending_without_reply=True,
                reply_markup=markup, disable_notification=silent, disable_web_page_preview=True,
                parse_mode=parse_mode,
            )
        except TelegramError as error:
            log.warning("往群 %s 发消息失败：%s", chat_id, error)
            return None

    async def delete(self, message: Message) -> bool:
        try:
            return await message.delete()
        except TelegramError as error:
            log.warning("删消息失败，检查机器人有没有「删除消息」权限：%s", error)
            return False

    async def mute(self, bot: Bot, chat_id: int, user_id: int, until: datetime | None = None) -> bool:
        try:
            return await bot.restrict_chat_member(chat_id, user_id, ChatPermissions.no_permissions(), until_date=until)
        except TelegramError as error:
            log.warning("禁言失败，检查机器人有没有「封禁用户」权限：%s", error)
            return False


def command_name(text: str) -> str | None:
    """「/设置」「/addwallet T...」「设置」-> 英文命令名；不是命令返回 None。"""
    head = text.split(maxsplit=1)[0] if text.strip() else ""
    if head.startswith("/"):
        name = head[1:].split("@")[0].lower()
        return CHINESE.get(name) or (name if name in COMMANDS else None)
    return CHINESE[text.strip()] if text.strip() in BARE else None


def at(username: str) -> str:
    return f"@{username}" if username else "（无）"


def sender_name(message: Message) -> str:
    if message.sender_chat:
        return message.sender_chat.title or "频道"
    return message.from_user.full_name if message.from_user else "未知用户"


def impersonates(user: User, admin: User) -> bool:
    if rules.names_similar(user.full_name, admin.full_name):
        return True
    return bool(user.username and admin.username) and rules.names_similar(user.username, admin.username)


def is_in_group(member: ChatMember) -> bool:
    if member.status == ChatMember.RESTRICTED:
        return member.is_member
    return member.status in (ChatMember.OWNER, ChatMember.ADMINISTRATOR, ChatMember.MEMBER)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("处理消息时出错", exc_info=context.error)


def register(app: Application, guard: Guard) -> None:
    groups = filters.ChatType.GROUPS
    # -1 组先跑：命令消息也要过一遍拦截，免得广告借 /xxx 开头溜过去
    app.add_handler(
        MessageHandler(groups & (filters.UpdateType.MESSAGE | filters.UpdateType.EDITED_MESSAGE), guard.on_message),
        group=-1,
    )
    app.add_handler(ChatMemberHandler(guard.on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(guard.on_my_status, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(guard.on_button, pattern=r"^(set:\w+|pass:\d+|ban:\d+|join:\d+|v:\d+:\d+|(?:r|done|back):\d+)$"))
    new = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler("start", guard.cmd_help, new))
    for name in COMMANDS:
        where = new if name == "help" else new & groups
        app.add_handler(CommandHandler(name, guard.handler_for(name), where))
    app.add_handler(MessageHandler(new & groups & filters.TEXT & ~filters.COMMAND, guard.on_chinese_command))
    app.add_error_handler(on_error)


async def set_menu(app: Application) -> None:
    """打斜杠时弹出的菜单。命令名只能是英文，说明用中文。"""
    menu = [(name, f"{chinese}：{about}") for name, (chinese, about, _) in COMMANDS.items()]
    try:
        await app.bot.set_my_commands(menu)
    except TelegramError as error:
        log.warning("命令菜单没设上：%s", error)


def operator_id(value: str) -> int:
    """填错只影响运营者权限，不能让整个机器人起不来。"""
    value = value.strip()
    if value and not value.isdecimal():
        log.warning("OWNER_ID 要填纯数字的用户 ID，不是用户名。私聊机器人发 /start 能看到。这次先忽略。")
        return 0
    return int(value or 0)


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # 它的 INFO 日志会把机器人 token 打出来
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("缺少 BOT_TOKEN：把 .env.example 复制成 .env，填上 @BotFather 给的 token。")

    key, url, model = (os.getenv(name, "") for name in ("TRANSLATE_API_KEY", "TRANSLATE_BASE_URL", "TRANSLATE_MODEL"))
    translator = Translator(url, key, model) if key and url and model else None
    if not translator:
        log.warning("翻译接口没配齐，翻译功能关闭，其他功能照常。")

    guard = Guard(Store(os.getenv("DB_PATH", "guard.db")), translator, int(os.getenv("DAILY_TRANSLATE_LIMIT") or 300),
                  operator_id(os.getenv("OWNER_ID", "")))
    app = Application.builder().token(token).post_init(set_menu).build()
    register(app, guard)
    app.job_queue.run_repeating(guard.sweep_names, 60, first=30)
    app.job_queue.run_repeating(guard.post_ads, 60, first=10)
    app.job_queue.run_repeating(guard.community.tick, 30, first=15)
    log.info("机器人启动，按 Ctrl+C 停止。")
    app.run_polling(allowed_updates=Update.ALL_TYPES)
