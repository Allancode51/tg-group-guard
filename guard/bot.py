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
LOCAL_TIME = timezone(timedelta(hours=7))

# 命令：英文名 -> (中文名, 菜单说明, 是否只给管理员)
COMMANDS = {
    "settings": ("设置", "开关各项功能", True),
    "langs": ("语言", "设置翻译语言", True),
    "wallets": ("地址", "查看登记的收款地址", False),
    "addwallet": ("登记地址", "登记收款地址", True),
    "delwallet": ("删除地址", "删除登记的地址", True),
    "words": ("屏蔽词", "查看屏蔽词", True),
    "block": ("屏蔽", "加屏蔽词", True),
    "unblock": ("取消屏蔽", "删屏蔽词", True),
    "ad": ("广告", "回复一条消息，定时重复发", True),
    "ads": ("广告列表", "查看定时广告", True),
    "delad": ("停止广告", "按编号停掉广告", True),
    "help": ("帮助", "查看用法", False),
}
CHINESE = {chinese: name for name, (chinese, _, _) in COMMANDS.items()}
BARE = {"设置", "帮助", "广告列表"}  # 单独发这几个词，不加斜杠也认

HELP = """我是群管家，拉我进群并设为管理员（给「删除消息」和「封禁用户」权限）就能用。

在群里发（除了 /地址 和 /帮助，都只有管理员能用）：
/设置　开关各项功能
/语言 zh km en　设置翻译语言
/登记地址 T...　登记收款地址
/删除地址 T...　删除登记
/地址　查看登记的地址
/屏蔽 词　加屏蔽词
/取消屏蔽 词　删屏蔽词
/屏蔽词　查看屏蔽词
/广告 120　回复一条消息，每 120 分钟自动发一次
/广告列表　查看定时广告
/停止广告 编号　停掉广告

「设置」「帮助」「广告列表」不打斜杠也行。"""

INTRO = """大家好，我是群管家：自动翻译、拦广告、核对收款地址、改名提醒。
请管理员给我「删除消息」和「封禁用户」权限，再发 /设置。
说明：开着翻译时，消息会发给翻译接口处理。我不保存聊天内容，只记录成员的名字和用户名。"""


class Guard:
    def __init__(self, store: Store, translator: Translator | None, daily_limit: int):
        self.store = store
        self.translator = translator
        self.daily_limit = daily_limit
        self.admin_cache: dict[int, tuple[float, dict[int, User]]] = {}
        self.history: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=10))
        self.sent: dict[int, deque[float]] = defaultdict(deque)
        self.pending: dict[int, int] = defaultdict(int)
        self.locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    # ---- 权限 ----
    async def admins(self, bot: Bot, chat_id: int) -> dict[int, User]:
        cached = self.admin_cache.get(chat_id)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        members = await bot.get_chat_administrators(chat_id)
        result = {member.user.id: member.user for member in members}
        self.admin_cache[chat_id] = (time.time(), result)
        return result

    async def sent_by_admin(self, bot: Bot, message: Message) -> bool:
        if message.sender_chat:  # 匿名管理员发言时，sender_chat 就是本群；其他频道身份不算
            return message.sender_chat.id == message.chat_id
        return bool(message.from_user) and message.from_user.id in await self.admins(bot, message.chat_id)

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
        if await self.guard_wallet(context.bot, message, is_admin):
            raise ApplicationHandlerStop
        if update.message:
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
            strikes = self.store.add_strike(chat_id, message.from_user.id)
            if strikes >= STRIKES_TO_MUTE:
                until = datetime.now(timezone.utc) + timedelta(hours=MUTE_HOURS)
                if await self.mute(bot, chat_id, message.from_user.id, until):
                    self.store.clear_strikes(chat_id, message.from_user.id)
                    note += f"\n已违规 {strikes} 次，禁言 {MUTE_HOURS} 小时。"
        await self.say(bot, chat_id, note)
        return True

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
    async def check_identity(self, bot: Bot, chat: Chat, user: User, joined: bool = False) -> None:
        now, username = time.time(), user.username or ""
        old = self.store.observe(chat.id, user.id, user.full_name, username, now)
        if joined:
            self.store.mark_joined(chat.id, user.id, now)
        if not (old or joined) or not self.store.enabled(chat.id, "rename"):
            return
        admins = await self.admins(bot, chat.id)
        lines = []
        if old and old[0] != user.full_name:
            lines.append(f"名字：{old[0]} → {user.full_name}")
        if old and old[1] != username:
            lines.append(f"用户名：{at(old[1])} → {at(username)}")

        target = None
        if user.id not in admins:
            target = next((a for a in admins.values() if not a.is_bot and impersonates(user, a)), None)
        if target:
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

    async def on_chat_member(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        change = update.chat_member
        self.admin_cache.pop(change.chat.id, None)
        user = change.new_chat_member.user
        was, now = is_in_group(change.old_chat_member), is_in_group(change.new_chat_member)
        if now and not user.is_bot:
            await self.check_identity(context.bot, change.chat, user, joined=not was)
        elif was and not now:
            self.store.forget_member(change.chat.id, user.id)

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
            not self.translator or not self.store.enabled(chat_id, "translate") or command_name(text) or text.startswith("/")
            or len(text) > MAX_TRANSLATE_CHARS or not rules.worth_translating(text)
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
        await update.effective_message.reply_text(HELP)

    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("点一下开关：", reply_markup=self.settings_markup(update.message.chat_id))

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

    def admin_only(self, handler):
        async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if await self.sent_by_admin(context.bot, update.message):
                await handler(update, context)
            else:
                await update.message.reply_text("这个命令只有管理员能用。")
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
        handler = getattr(self, f"cmd_{name}")
        return self.admin_only(handler) if COMMANDS[name][2] else handler

    async def on_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query.message:
            await query.answer("这条消息太旧了。")
            return
        chat_id = query.message.chat.id
        if query.from_user.id not in await self.admins(context.bot, chat_id):
            await query.answer("只有管理员能点。", show_alert=True)
            return
        action, _, value = query.data.partition(":")
        if action == "set" and value in FEATURES:
            self.store.toggle(chat_id, value)
            await query.answer()
            await query.edit_message_reply_markup(self.settings_markup(chat_id))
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
                  markup: InlineKeyboardMarkup | None = None, silent: bool = False) -> None:
        try:
            await bot.send_message(
                chat_id, text, reply_to_message_id=reply_to, allow_sending_without_reply=True,
                reply_markup=markup, disable_notification=silent, disable_web_page_preview=True,
            )
        except TelegramError as error:
            log.warning("往群 %s 发消息失败：%s", chat_id, error)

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
    app.add_handler(CallbackQueryHandler(guard.on_button, pattern=r"^(set:\w+|pass:\d+|ban:\d+)$"))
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

    guard = Guard(Store(os.getenv("DB_PATH", "guard.db")), translator, int(os.getenv("DAILY_TRANSLATE_LIMIT", "300")))
    app = Application.builder().token(token).post_init(set_menu).build()
    register(app, guard)
    app.job_queue.run_repeating(guard.sweep_names, 60, first=30)
    app.job_queue.run_repeating(guard.post_ads, 60, first=10)
    log.info("机器人启动，按 Ctrl+C 停止。")
    app.run_polling(allowed_updates=Update.ALL_TYPES)
