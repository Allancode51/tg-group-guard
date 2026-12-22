"""群运营：新人验证、欢迎、自动回复、强制关注、统计、积分抽奖、成员管理。"""

import html
import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from telegram import (
    Bot, CallbackQuery, Chat, ChatMember, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Message,
    Update, User,
)
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from . import rules

if TYPE_CHECKING:
    from .bot import Guard

log = logging.getLogger(__name__)

LOCAL_TIME = timezone(timedelta(hours=7))
VERIFY_SECONDS = 300
KICK_SECONDS = 60          # Telegram 把 30 秒以内的封禁当永久，所以踢人用 60 秒
MAX_STREAK_BONUS_DAYS = 7  # 连签加分最多按 7 天算
MAX_REWARDS = 10
INVITE_SECONDS = 24 * 3600  # 拉来的人待满 24 小时才算数
CONFIRM_SECONDS = 30
DAILY_TALK_POINTS = 30     # 每条发言 1 分，每天最多 30 分
FOLLOW_CACHE_SECONDS = 300
PROMPT_COOLDOWN = 60
REPLY_COOLDOWN = 30
WELCOME_COOLDOWN = 10
MAX_REPLIES = 50
KEEP_DAYS = 30
RANDOM = random.SystemRandom()
OFF = {"关", "关闭", "off"}


class Community:
    def __init__(self, guard: "Guard"):
        self.guard = guard
        self.store = guard.store
        self.followers: dict[tuple[str, int], float] = {}      # (频道, 用户) -> 上次确认已关注的时间
        self.cooldown: dict[tuple, float] = {}
        self.last_welcome: dict[int, int] = {}
        self.confirming: dict[tuple[int, int], tuple[int, float]] = {}  # (群, 用户) -> (奖励, 第一次点的时间)

    def ready(self, key: tuple, seconds: float) -> bool:
        """同一件事隔够时间才再做一次，防刷屏。"""
        now = time.monotonic()
        if now - self.cooldown.get(key, -seconds) < seconds:
            return False
        self.cooldown[key] = now
        return True

    # ---- 新人进群 ----
    async def on_join(self, bot: Bot, chat: Chat, member: ChatMember, inviter: User) -> None:
        user = member.user
        admins = await self.guard.admins(bot, chat.id)
        trusted = user.id in admins or (inviter.id in admins and inviter.id != user.id)  # 管理员亲自拉的不用验证
        # 进群时就带着限制，说明之前被管理员禁言过；验证通过会解除限制，所以不能让他走验证
        if member.status == ChatMember.RESTRICTED:
            return
        if self.store.enabled(chat.id, "verify") and not trusted and await self.start_verify(bot, chat.id, user):
            return
        await self.send_welcome(bot, chat, user)

    async def start_verify(self, bot: Bot, chat_id: int, user: User) -> bool:
        if not await self.guard.mute(bot, chat_id, user.id):
            return False
        a, b = RANDOM.randint(1, 9), RANDOM.randint(1, 9)
        options = [a + b] + RANDOM.sample([n for n in range(2, 19) if n != a + b], 3)
        RANDOM.shuffle(options)
        row = [InlineKeyboardButton(str(n), callback_data=f"v:{user.id}:{n}") for n in options]
        sent = await self.guard.say(
            bot, chat_id,
            f"👋 {user.full_name}，点对答案就能发言（{VERIFY_SECONDS // 60} 分钟内）\n"
            f"សូមជ្រើសរើសចម្លើយត្រឹមត្រូវ / Tap the right answer\n\n{a} + {b} = ?",
            markup=InlineKeyboardMarkup([row]),
        )
        if not sent:  # 题目发不出去就别把人关在外面
            await self.unmute(bot, chat_id, user.id)
            return False
        self.store.add_pending(chat_id, user.id, a + b, time.time() + VERIFY_SECONDS, sent.message_id)
        return True

    async def on_verify(self, bot: Bot, query: CallbackQuery, user_id: int, choice: int) -> None:
        chat = query.message.chat
        if query.from_user.id != user_id:
            await query.answer("这道题不是给你的。")
            return
        pending = self.store.take_pending(chat.id, user_id)
        if not pending:
            await query.answer("验证已失效。")
            return
        await self.remove(bot, chat.id, pending[1])
        if choice != pending[0]:
            await query.answer("答错了，一分钟后可以重新进群。", show_alert=True)
            await self.kick(bot, chat.id, user_id)
            return
        if not await self.unmute(bot, chat.id, user_id):
            await query.answer("验证通过，但解除限制失败，请找管理员。", show_alert=True)
            return
        await query.answer("验证通过，可以发言了。")
        await self.send_welcome(bot, chat, query.from_user)

    async def send_welcome(self, bot: Bot, chat: Chat, user: User) -> None:
        template = self.store.welcome(chat.id)
        if not template or not self.ready(("welcome", chat.id), WELCOME_COOLDOWN):
            return
        body, buttons = rules.split_buttons(template)
        text = body.replace("{名字}", user.full_name).replace("{群名}", chat.title or "本群")
        sent = await self.guard.say(bot, chat.id, text, markup=link_markup(buttons), silent=True)
        if sent:
            previous = self.last_welcome.get(chat.id)
            self.last_welcome[chat.id] = sent.message_id
            if previous:
                await self.remove(bot, chat.id, previous)

    # ---- 强制关注 ----
    async def block_unfollowed(self, bot: Bot, message: Message) -> bool:
        """没关注频道就删消息并提示。查不到就放行，不能因为接口出错让全群闭嘴。"""
        channel, user = self.store.channel(message.chat_id), message.from_user
        if not channel or not user or message.sender_chat:
            return False
        key = (channel, user.id)
        if time.time() - self.followers.get(key, 0) < FOLLOW_CACHE_SECONDS:
            return False
        try:
            member = await bot.get_chat_member(channel, user.id)
        except TelegramError as error:
            log.warning("查不到 %s 有没有关注 %s，先放行：%s", user.id, channel, error)
            return False
        if member.status not in (ChatMember.LEFT, ChatMember.BANNED):
            self.followers[key] = time.time()
            return False
        if not await self.guard.delete(message):
            return False
        if self.ready(("follow", message.chat_id, user.id), PROMPT_COOLDOWN):
            await self.guard.say(
                bot, message.chat_id,
                f"{user.full_name}，关注频道 {channel} 才能发言，关注后重新发一次就行。\n"
                f"សូមចូលរួមឆានែល {channel} ជាមុនសិន ទើបអាចផ្ញើសារបាន។\n"
                f"Please join {channel} to chat here.",
                markup=link_markup([("👉 关注频道 / ចូលរួម / Join", f"https://t.me/{channel[1:]}")]), silent=True,
            )
        return True

    async def cmd_forcesub(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, arg = update.message, argument(update.message)
        current = self.store.channel(message.chat_id)
        if not arg:
            state = f"现在要求关注 {current}。关掉发：/强制关注 关" if current else "现在没开。"
            await message.reply_text(f"{state}\n开启：先把我设成频道管理员，再发 /强制关注 @频道用户名")
            return
        if arg in OFF:
            self.store.set_channel(message.chat_id, "")
            await message.reply_text("强制关注已关。")
            return
        name = arg.removeprefix("https://").removeprefix("t.me/").removeprefix("@")
        channel = f"@{name}"
        try:
            chat = await context.bot.get_chat(channel)
            me = await context.bot.get_chat_member(channel, context.bot.id)
        except TelegramError:
            await message.reply_text(f"找不到 {channel}，或者我不在里面。频道要公开，并且先把我设成频道管理员。")
            return
        if chat.type == Chat.PRIVATE or me.status != ChatMember.ADMINISTRATOR:
            await message.reply_text(f"我还不是 {channel} 的管理员，查不到谁关注了。先把我设成管理员再试。")
            return
        self.store.set_channel(message.chat_id, channel)
        await message.reply_text(f"已开启：关注 {channel} 才能发言，管理员不受限制。\n关掉发：/强制关注 关")

    # ---- 正常消息：统计、积分、自动回复 ----
    async def on_talk(self, bot: Bot, message: Message) -> None:
        chat_id, user = message.chat_id, message.from_user
        if user and not message.sender_chat:
            count = self.store.count_message(chat_id, user.id, today())
            if count <= DAILY_TALK_POINTS and self.store.enabled(chat_id, "points"):
                self.store.add_points(chat_id, user.id, 1)
        text = (message.text or message.caption or "").casefold()
        for keyword, answer in self.store.replies(chat_id):
            if keyword.casefold() in text:
                if self.ready(("reply", chat_id, keyword), REPLY_COOLDOWN):
                    body, buttons = rules.split_buttons(answer)
                    await self.guard.say(bot, chat_id, body, message.message_id, link_markup(buttons))
                return

    async def cmd_welcome(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, arg = update.message, argument(update.message)
        if not arg:
            current = self.store.welcome(message.chat_id)
            await message.reply_text(
                (f"现在的欢迎语：\n{current}\n\n" if current else "还没设欢迎语。\n")
                + "设置：/欢迎 欢迎 {名字} 来到 {群名}\n下面可以加按钮，每行一个：\n群规 | https://t.me/xxx\n关掉：/欢迎 关"
            )
            return
        if arg in OFF:
            self.store.set_welcome(message.chat_id, "")
            await message.reply_text("欢迎消息已关。")
            return
        if not rules.split_buttons(arg)[0]:
            await message.reply_text("除了按钮，还要写一句欢迎的话。")
            return
        self.store.set_welcome(message.chat_id, arg)
        await message.reply_text("欢迎语已保存，下一个新人进群就会发。")

    async def cmd_reply(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        keyword, _, answer = (part.strip() for part in argument(message).partition("|"))
        if len(keyword) < 2 or not rules.split_buttons(answer)[0]:
            await message.reply_text("格式：/自动回复 关键词 | 回复内容\n关键词至少两个字，例如：/自动回复 价格 | 会员价格请私聊客服")
            return
        existing = [k for k, _ in self.store.replies(message.chat_id)]
        if keyword not in existing and len(existing) >= MAX_REPLIES:
            await message.reply_text(f"每个群最多 {MAX_REPLIES} 条自动回复。")
            return
        self.store.set_reply(message.chat_id, keyword, answer)
        await message.reply_text(f"好了，有人提到「{keyword}」我就回复。")

    async def cmd_delreply(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        keyword = argument(update.message)
        done = self.store.remove_reply(update.message.chat_id, keyword)
        await update.message.reply_text(f"已删除：{keyword}" if done else "没有这个关键词，发 /回复列表 查看。")

    async def cmd_replies(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        lines = [f"{keyword} → {answer[:40]}" for keyword, answer in self.store.replies(update.message.chat_id)]
        await update.message.reply_text("\n".join(lines) or "还没有自动回复，用 /自动回复 添加。")

    async def cmd_stats(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.message.chat_id
        day, week = self.store.activity(chat_id, today()), self.store.activity(chat_id, today(-6))
        top = self.store.top_talkers(chat_id, today(-6), 10)
        await update.message.reply_text(
            f"📊 今天：{day[0]} 条，{day[1]} 人发言\n近 7 天：{week[0]} 条，{week[1]} 人发言\n\n近 7 天发言榜\n" + ranking(top, "条")
        )

    # ---- 积分 ----
    async def points_on(self, message: Message) -> bool:
        if self.store.enabled(message.chat_id, "points") and message.from_user and not message.sender_chat:
            return True
        await message.reply_text("本群没开积分，或者你在用匿名身份发言。")
        return False

    async def cmd_checkin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if not await self.points_on(message):
            return
        chat_id, user_id = message.chat_id, message.from_user.id
        result = self.store.check_in(chat_id, user_id, today(), today(-1))
        if not result:
            await message.reply_text(f"今天签过了，现有 {self.store.points(chat_id, user_id)} 分。")
            return
        rank, streak, days = result
        base, bonus = self.store.checkin_points(chat_id)
        extra = bonus * (min(streak, MAX_STREAK_BONUS_DAYS) - 1)
        total = self.store.add_points(chat_id, user_id, base + extra)
        text = (
            f"🎉 签到成功！你是今天第 {rank} 位\n获得 {base + extra} 积分"
            + (f"（含连签奖励 {extra}）" if extra else "")
            + f"\n连续 {streak} 天，累计 {days} 天\n现有 {total} 积分"
        )
        rewards = self.store.rewards(chat_id)
        if rewards:
            text += "\n\n🎁 积分兑换：\n" + "\n".join(f"{cost} 积分　{name}" for _, name, cost in rewards)
            text += "\n发「兑换」就能换，积分不能折现。"
        text += "\n\n聊天和拉新人也有积分，发「邀请链接」拿你的专属链接。"
        await message.reply_text(
            text, reply_markup=link_markup(self.store.checkin_buttons(chat_id)), disable_web_page_preview=True
        )

    async def cmd_points(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if await self.points_on(message):
            await message.reply_text(
                f"你有 {self.store.points(message.chat_id, message.from_user.id)} 分。\n"
                f"每天签到 +{self.store.checkin_points(message.chat_id)[0]}，拉一个新人 +{self.store.invite_points(message.chat_id)}，发言每条 +1（每天最多 {DAILY_TALK_POINTS}）。"
            )

    async def cmd_rank(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        top = self.store.top_points(update.message.chat_id, 10)
        await update.message.reply_text("🏆 积分榜\n" + ranking(top, "分"))

    async def cmd_addpoints(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, arg = update.message, argument(update.message)
        user = replied_user(message)
        if not user or not arg.lstrip("+-").isdecimal() or len(arg) > 8:
            await message.reply_text("回复那个人的消息，发 /加分 50，扣分就发 /加分 -50。")
            return
        total = self.store.add_points(message.chat_id, user.id, int(arg))
        await message.reply_text(f"{user.full_name} 现有 {total} 分。")

    async def cmd_setcheckin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, args = update.message, argument(update.message).split()
        if len(args) not in (1, 2) or not all(a.isdecimal() and int(a) <= 100_000 for a in args) or int(args[0]) < 1:
            base, bonus = self.store.checkin_points(message.chat_id)
            await message.reply_text(
                f"现在每次签到 {base} 分，每多连签一天加 {bonus} 分（最多按 {MAX_STREAK_BONUS_DAYS} 天算）。\n"
                "改分数：/签到积分 88\n带连签奖励：/签到积分 88 10"
            )
            return
        base, bonus = int(args[0]), int(args[1]) if len(args) == 2 else 0
        self.store.set_checkin_points(message.chat_id, base, bonus)
        await message.reply_text(f"好了，每次签到 {base} 分" + (f"，每多连签一天加 {bonus} 分。" if bonus else "。"))

    async def cmd_checkinbuttons(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, arg = update.message, argument(update.message)
        if arg in OFF:
            self.store.set_checkin_buttons(message.chat_id, [])
            await message.reply_text("签到按钮已去掉。")
            return
        body, buttons = rules.split_buttons(arg)
        if body or not 1 <= len(buttons) <= 8:
            await message.reply_text("每行一个按钮，最多 8 个：\n/签到按钮\n代开会员 | https://t.me/xxx\n兑换记录 | https://t.me/xxx\n\n去掉：/签到按钮 关")
            return
        self.store.set_checkin_buttons(message.chat_id, buttons)
        await message.reply_text(f"好了，签到消息下面会带 {len(buttons)} 个按钮。")

    # ---- 兑换 ----
    async def cmd_addreward(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        name, _, cost = (part.strip() for part in argument(message).partition("|"))
        if not name or len(name) > 40 or not cost.isdecimal() or not 1 <= int(cost) <= 100_000_000:
            await message.reply_text("格式：/兑换奖励 名称 | 需要的积分\n例如：/兑换奖励 三个月飞机会员 | 11111")
            return
        if len(self.store.rewards(message.chat_id)) >= MAX_REWARDS:
            await message.reply_text(f"每个群最多 {MAX_REWARDS} 个奖励，先用 /删除奖励 删一个。")
            return
        self.store.add_reward(message.chat_id, name, int(cost))
        await message.reply_text(f"已加上：{name}，{cost} 积分。\n\n" + self.reward_list(message.chat_id))

    def reward_list(self, chat_id: int) -> str:
        return "现在的奖励：\n" + (
            "\n".join(f"编号 {i}：{name}，{cost} 积分" for i, name, cost in self.store.rewards(chat_id)) or "没有"
        )

    async def cmd_delreward(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, arg = update.message, argument(update.message)
        done = arg.isdecimal() and self.store.remove_reward(message.chat_id, int(arg))
        await message.reply_text(("已删除。\n\n" if done else "写上编号，例如：/删除奖励 1\n\n") + self.reward_list(message.chat_id))

    async def cmd_redeem(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if not await self.points_on(message):
            return
        rewards = self.store.rewards(message.chat_id)
        if not rewards:
            await message.reply_text("本群还没设兑换奖励。")
            return
        rows = [[InlineKeyboardButton(f"{name}　{cost} 积分", callback_data=f"r:{i}")] for i, name, cost in rewards]
        have = self.store.points(message.chat_id, message.from_user.id)
        await message.reply_text(f"你有 {have} 积分。点一下要换的，再点一次确认：", reply_markup=InlineKeyboardMarkup(rows))

    async def on_redeem(self, bot: Bot, query: CallbackQuery, reward_id: int) -> None:
        chat_id, user = query.message.chat.id, query.from_user
        reward = next((r for r in self.store.rewards(chat_id) if r[0] == reward_id), None)
        if not reward or not self.store.enabled(chat_id, "points"):
            await query.answer("这个奖励已经下架了。", show_alert=True)
            return
        _, name, cost = reward
        have = self.store.points(chat_id, user.id)
        if have < cost:
            await query.answer(f"积分不够：要 {cost}，你有 {have}。", show_alert=True)
            return
        first = self.confirming.pop((chat_id, user.id), None)
        if not first or first[0] != reward_id or time.monotonic() - first[1] > CONFIRM_SECONDS:
            self.confirming[(chat_id, user.id)] = (reward_id, time.monotonic())
            await query.answer(f"用 {cost} 积分换「{name}」？{CONFIRM_SECONDS} 秒内再点一次确认。", show_alert=True)
            return
        self.store.add_points(chat_id, user.id, -cost)
        order_id = self.store.add_order(chat_id, user.id, user.full_name, name, cost)
        await query.answer("兑换成功，等管理员发货。")
        owner = next(
            (m.user for m in (await self.guard.admins(bot, chat_id)).values() if m.status == ChatMember.OWNER), None
        )
        call = f'\n<a href="tg://user?id={owner.id}">{html.escape(owner.full_name)}</a> 请处理' if owner else ""
        sent = await self.guard.say(
            bot, chat_id,
            f'🎁 兑换单 {order_id}\n<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>（ID {user.id}）'
            f"用 {cost} 积分换了：{html.escape(name)}{call}",
            markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ 已发货", callback_data=f"done:{order_id}"),
                InlineKeyboardButton("↩️ 退回积分", callback_data=f"back:{order_id}"),
            ]]), parse_mode="HTML",
        )
        if not sent and self.store.close_order(chat_id, order_id, "已退回"):  # 通知不到管理员就别扣人家的分
            self.store.add_points(chat_id, user.id, cost)

    async def on_order(self, query: CallbackQuery, order_id: int, delivered: bool) -> None:
        """调用前已确认点的人是管理员。"""
        chat_id, status = query.message.chat.id, "已发货" if delivered else "已退回"
        order = self.store.close_order(chat_id, order_id, status)
        if not order:
            await query.answer("这单已经处理过了。")
            return
        if not delivered:
            self.store.add_points(chat_id, *order)
        await query.answer(status)
        await query.edit_message_text(f"{query.message.text}\n\n{status}，操作人：{query.from_user.full_name}")

    async def cmd_orders(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        lines = [f"{i}. {name}　{reward}　{status}" for i, name, reward, status in self.store.orders(update.message.chat_id, 10)]
        await update.message.reply_text("最近的兑换：\n" + "\n".join(lines) if lines else "还没有人兑换。")

    # ---- 邀请 ----
    async def cmd_invite(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if not await self.points_on(message):
            return
        chat_id, user = message.chat_id, message.from_user
        link = self.store.invite_link(chat_id, user.id)
        if not link:
            try:
                created = await context.bot.create_chat_invite_link(chat_id, name=f"邀请 {user.id}")
            except TelegramError as error:
                log.warning("邀请链接建不了：%s", error)
                await message.reply_text("我还没有「邀请用户」权限，请管理员在群设置里给我打开。")
                return
            link = created.invite_link
            self.store.save_invite_link(chat_id, user.id, link)
        paid, waiting = self.store.invite_counts(chat_id, user.id)
        await message.reply_text(
            f"你的专属链接：\n{link}\n\n每拉一个新人 +{self.store.invite_points(chat_id)} 积分，"
            f"待满 24 小时才到账，退群会扣回。\n已算数 {paid} 人，等待中 {waiting} 人。",
            disable_web_page_preview=True,
        )

    async def cmd_setinvite(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, arg = update.message, argument(update.message)
        if not arg.isdecimal() or int(arg) > 100_000:
            now = self.store.invite_points(message.chat_id)
            await message.reply_text(f"现在拉一个新人给 {now} 分。改：/邀请积分 88")
            return
        self.store.set_invite_points(message.chat_id, int(arg))
        await message.reply_text(f"好了，拉一个新人给 {arg} 分。")

    def record_invite(self, chat_id: int, user: User, link: str) -> None:
        inviter = self.store.link_owner(chat_id, link)
        if inviter and inviter != user.id and not user.is_bot and not self.store.been_here(chat_id, user.id):
            self.store.add_invite(chat_id, user.id, inviter, time.time() + INVITE_SECONDS)

    async def pay_invites(self, bot: Bot, now: float) -> None:
        for chat_id, user_id, inviter in self.store.due_invites(now, 20):
            try:
                member = await bot.get_chat_member(chat_id, user_id)
            except TelegramError as error:
                log.warning("查不到被邀请的人 %s，一小时后再查：%s", user_id, error)
                self.store.delay_invite(chat_id, user_id, now + 3600)
                continue
            if member.status in (ChatMember.LEFT, ChatMember.BANNED):
                self.store.invitee_left(chat_id, user_id)
            else:
                self.store.pay_invite(chat_id, user_id, inviter, self.store.invite_points(chat_id))

    # ---- 抽奖 ----
    async def cmd_lottery(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        try:
            prize, winners, minutes, cost = rules.parse_lottery(argument(message))
        except ValueError as error:
            await message.reply_text(str(error))
            return
        ends = time.time() + minutes * 60
        lottery_id = self.store.add_lottery(message.chat_id, prize, winners, ends, cost)
        text = (
            f"🎁 抽奖 {lottery_id}：{prize}\n中奖人数：{winners}\n"
            f"开奖时间：{datetime.fromtimestamp(ends, LOCAL_TIME):%m-%d %H:%M}\n"
            f"报名：{f'扣 {cost} 积分' if cost else '免费'}"
        )
        button = InlineKeyboardMarkup([[InlineKeyboardButton("🎉 参加", callback_data=f"join:{lottery_id}")]])
        if not await self.guard.say(context.bot, message.chat_id, text, markup=button):
            self.store.remove_lottery(lottery_id)

    async def on_enter(self, query: CallbackQuery, lottery_id: int) -> None:
        chat_id, user = query.message.chat.id, query.from_user
        lottery = self.store.lottery(chat_id, lottery_id)
        if not lottery or lottery.ends <= time.time():
            await query.answer("这个抽奖已经结束了。")
            return
        joined = any(user.id == entry[0] for entry in self.store.entries(lottery_id))
        if not joined and self.store.points(chat_id, user.id) < lottery.cost:
            await query.answer(f"积分不够，要 {lottery.cost} 分。发「签到」可以拿分。", show_alert=True)
            return
        if not self.store.enter_lottery(lottery_id, user.id, user.full_name):
            await query.answer("你已经参加了，等开奖。")
            return
        if lottery.cost:
            self.store.add_points(chat_id, user.id, -lottery.cost)
        await query.answer(f"参加成功，现在 {len(self.store.entries(lottery_id))} 人。")

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, arg = update.message, argument(update.message)
        lottery = self.store.lottery(message.chat_id, int(arg)) if arg.isdecimal() else None
        if not lottery:
            await message.reply_text("没有这个抽奖。编号写在抽奖消息的第一行，例如：/取消抽奖 3")
            return
        for user_id, _ in self.store.entries(lottery.id):
            self.store.add_points(message.chat_id, user_id, lottery.cost)
        self.store.remove_lottery(lottery.id)
        await message.reply_text(f"抽奖 {lottery.id} 已取消" + ("，报名积分已退回。" if lottery.cost else "。"))

    async def draw(self, bot: Bot, lottery) -> None:
        entries = self.store.entries(lottery.id)
        RANDOM.shuffle(entries)
        winners = []
        for user_id, name in entries:
            if len(winners) == lottery.winners:
                break
            try:
                member = await bot.get_chat_member(lottery.chat, user_id)
                if member.status in (ChatMember.LEFT, ChatMember.BANNED):
                    continue  # 已经退群的不算
            except TelegramError as error:
                log.warning("查不到参加者 %s 还在不在群里，照常算：%s", user_id, error)
            winners.append(f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>（ID {user_id}）')
        self.store.remove_lottery(lottery.id)
        result = "恭喜：\n" + "\n".join(winners) + "\n请联系管理员领奖。" if winners else "没有人参加，本次作废。"
        text = f"🎊 抽奖 {lottery.id} 开奖：{html.escape(lottery.prize)}\n共 {len(entries)} 人参加\n\n{result}"
        if not await self.guard.say(bot, lottery.chat, text, parse_mode="HTML"):
            log.error("开奖结果没发出去，记在这里：群 %s\n%s", lottery.chat, text)

    # ---- 定时：验证超时、开奖 ----
    async def tick(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        now = time.time()
        for chat_id, user_id in self.store.expired_pending(now):
            pending = self.store.take_pending(chat_id, user_id)
            if pending:
                await self.remove(context.bot, chat_id, pending[1])
                await self.kick(context.bot, chat_id, user_id)
        for lottery in self.store.due_lotteries(now):
            await self.draw(context.bot, lottery)
        await self.pay_invites(context.bot, now)
        self.store.prune_activity(today(-KEEP_DAYS))
        self.cooldown = {k: t for k, t in self.cooldown.items() if time.monotonic() - t < PROMPT_COOLDOWN}
        self.confirming = {k: v for k, v in self.confirming.items() if time.monotonic() - v[1] < CONFIRM_SECONDS}
        self.followers = {k: t for k, t in self.followers.items() if now - t < FOLLOW_CACHE_SECONDS}

    # ---- 成员管理 ----
    async def target(self, update: Update, context: ContextTypes.DEFAULT_TYPE, usage: str) -> User | None:
        """取被回复的人，并确认发命令的人有权管、被管的人不是管理员。"""
        message = update.message
        if not message.sender_chat and not await self.guard.can_restrict(context.bot, message.chat_id, message.from_user.id):
            await message.reply_text("你没有「封禁用户」权限。")
            return None
        user = replied_user(message)
        if not user:
            await message.reply_text(f"先回复那个人的消息，再发 {usage}")
            return None
        if user.is_bot or user.id in await self.guard.admins(context.bot, message.chat_id):
            await message.reply_text("不能对管理员或机器人用。")
            return None
        return user

    async def cmd_mute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, arg = update.message, argument(update.message) or "60"
        user = await self.target(update, context, "/禁言 60（分钟）")
        if not user:
            return
        if not arg.isdecimal() or not 1 <= int(arg) <= 525600:
            await message.reply_text("分钟数写 1 到 525600，例如：/禁言 60")
            return
        until = datetime.now(timezone.utc) + timedelta(minutes=int(arg))
        done = await self.guard.mute(context.bot, message.chat_id, user.id, until)
        await message.reply_text(f"{user.full_name} 已禁言 {arg} 分钟。" if done else NO_RIGHT)

    async def cmd_unmute(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message, arg = update.message, argument(update.message)
        if arg.isdecimal():  # 被踢的人不在群里，没消息可回复，只能用 ID
            if not message.sender_chat and not await self.guard.can_restrict(
                context.bot, message.chat_id, message.from_user.id
            ):
                await message.reply_text("你没有「封禁用户」权限。")
                return
            user_id, name = int(arg), f"ID {arg}"
        else:
            user = await self.target(update, context, "/解禁，或者 /解禁 用户ID")
            if not user:
                return
            user_id, name = user.id, user.full_name
        try:
            member = await context.bot.get_chat_member(message.chat_id, user_id)
            if member.status == ChatMember.BANNED:
                done = await context.bot.unban_chat_member(message.chat_id, user_id, only_if_banned=True)
            else:
                done = await self.unmute(context.bot, message.chat_id, user_id)
        except TelegramError as error:
            log.warning("解禁失败：%s", error)
            done = False
        await message.reply_text(f"{name} 已解除限制。" if done else NO_RIGHT)

    async def cmd_kick(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = await self.target(update, context, "/踢")
        if user:
            done = await self.kick(context.bot, update.message.chat_id, user.id)
            await update.message.reply_text(f"{user.full_name} 已踢出，之后还能再进群。" if done else NO_RIGHT)

    async def cmd_ban(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = await self.target(update, context, "/拉黑")
        if not user:
            return
        try:
            done = await context.bot.ban_chat_member(update.message.chat_id, user.id)
        except TelegramError as error:
            log.warning("拉黑失败：%s", error)
            done = False
        text = f"{user.full_name} 已踢出并拉黑。放出来发：/解禁 {user.id}"
        await update.message.reply_text(text if done else NO_RIGHT)

    async def cmd_warn(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = await self.target(update, context, "/警告 原因")
        if not user:
            return
        chat, reason = update.message.chat, argument(update.message)
        note = await self.guard.punish(context.bot, chat, user)
        await update.message.reply_text(f"⚠️ 警告 {user.full_name}" + (f"：{reason}" if reason else "") + f"\n{note}")

    # ---- 动作 ----
    async def unmute(self, bot: Bot, chat_id: int, user_id: int) -> bool:
        try:
            return await bot.restrict_chat_member(chat_id, user_id, ChatPermissions.all_permissions())
        except TelegramError as error:
            log.warning("解除禁言失败：%s", error)
            return False

    async def kick(self, bot: Bot, chat_id: int, user_id: int) -> bool:
        until = datetime.now(timezone.utc) + timedelta(seconds=KICK_SECONDS)
        try:
            return await bot.ban_chat_member(chat_id, user_id, until_date=until)
        except TelegramError as error:
            log.warning("踢人失败：%s", error)
            return False

    async def remove(self, bot: Bot, chat_id: int, message_id: int) -> None:
        try:
            await bot.delete_message(chat_id, message_id)
        except TelegramError as error:
            log.info("消息没删掉：%s", error)


NO_RIGHT = "没成功。检查我是不是管理员、有没有「封禁用户」权限。"


def argument(message: Message) -> str:
    """命令后面的全部内容，保留换行。"""
    parts = message.text.split(maxsplit=1)
    return parts[1].strip() if len(parts) == 2 else ""


def replied_user(message: Message) -> User | None:
    source = message.reply_to_message
    return source.from_user if source and not source.sender_chat else None


def link_markup(buttons: list[tuple[str, str]]) -> InlineKeyboardMarkup | None:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, url=url)] for label, url in buttons]) if buttons else None


def ranking(rows: list[tuple[str, int]], unit: str) -> str:
    return "\n".join(f"{i}. {name}　{n} {unit}" for i, (name, n) in enumerate(rows, 1)) or "还没有数据。"


def today(offset: int = 0) -> str:
    return (datetime.now(LOCAL_TIME) + timedelta(days=offset)).date().isoformat()
