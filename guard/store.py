"""SQLite 存储。只存设置、登记地址、成员名字和广告排期，不存聊天内容。"""

import json
import sqlite3
from dataclasses import dataclass

FEATURES = {"translate": "自动翻译", "spam": "广告拦截", "wallet": "地址保护", "rename": "改名提醒",
            "verify": "新人验证", "points": "积分签到"}
DEFAULT_OFF = {"verify"}  # 会拦住新人，由群主自己决定要不要开
DEFAULT_LANGS = ["zh", "km", "en"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(chat INTEGER, key TEXT, value TEXT, PRIMARY KEY(chat, key));
CREATE TABLE IF NOT EXISTS wallets(chat INTEGER, address TEXT, PRIMARY KEY(chat, address));
CREATE TABLE IF NOT EXISTS words(chat INTEGER, word TEXT, PRIMARY KEY(chat, word));
CREATE TABLE IF NOT EXISTS members(
  chat INTEGER, user INTEGER, name TEXT, username TEXT,
  joined REAL NOT NULL DEFAULT 0, checked REAL NOT NULL DEFAULT 0, strikes INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(chat, user));
CREATE TABLE IF NOT EXISTS usage(chat INTEGER, day TEXT, count INTEGER, PRIMARY KEY(chat, day));
CREATE TABLE IF NOT EXISTS ads(
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER, message INTEGER, minutes INTEGER,
  buttons TEXT, next REAL, last_message INTEGER);
CREATE TABLE IF NOT EXISTS replies(chat INTEGER, keyword TEXT, answer TEXT, PRIMARY KEY(chat, keyword));
CREATE TABLE IF NOT EXISTS pending(
  chat INTEGER, user INTEGER, answer INTEGER, deadline REAL, message INTEGER, PRIMARY KEY(chat, user));
CREATE TABLE IF NOT EXISTS activity(
  chat INTEGER, user INTEGER, day TEXT, count INTEGER, PRIMARY KEY(chat, user, day));
CREATE TABLE IF NOT EXISTS points(
  chat INTEGER, user INTEGER, points INTEGER NOT NULL DEFAULT 0, checkin TEXT, PRIMARY KEY(chat, user));
CREATE TABLE IF NOT EXISTS lotteries(
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER, prize TEXT, winners INTEGER, ends REAL, cost INTEGER);
CREATE TABLE IF NOT EXISTS rewards(id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER, name TEXT, cost INTEGER);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER, user INTEGER, name TEXT, reward TEXT, cost INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS invite_links(chat INTEGER, user INTEGER, link TEXT, PRIMARY KEY(chat, user));
CREATE TABLE IF NOT EXISTS invites(
  chat INTEGER, user INTEGER, inviter INTEGER, due REAL, status TEXT, points INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(chat, user));
CREATE TABLE IF NOT EXISTS entries(lottery INTEGER, user INTEGER, name TEXT, PRIMARY KEY(lottery, user));
"""


@dataclass
class Ad:
    id: int
    chat: int
    message: int
    minutes: int
    buttons: list
    next: float
    last_message: int | None


@dataclass
class Lottery:
    id: int
    chat: int
    prize: str
    winners: int
    ends: float
    cost: int


CHAT_TABLES = (
    "settings", "wallets", "words", "members", "usage", "replies", "pending", "activity", "points", "lotteries",
    "rewards", "orders", "invite_links", "invites",
)


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript(SCHEMA)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(points)")}
        if "streak" not in columns:  # 旧数据库补上连签天数
            self.db.execute("ALTER TABLE points ADD COLUMN streak INTEGER NOT NULL DEFAULT 0")
            self.db.execute("ALTER TABLE points ADD COLUMN total INTEGER NOT NULL DEFAULT 0")
            self.db.execute("UPDATE points SET streak=1, total=1 WHERE checkin IS NOT NULL")

    # ---- 设置 ----
    def _get(self, chat: int, key: str, default: str) -> str:
        row = self.db.execute("SELECT value FROM settings WHERE chat=? AND key=?", (chat, key)).fetchone()
        return row[0] if row else default

    def _set(self, chat: int, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)", (chat, key, value))

    def enabled(self, chat: int, feature: str) -> bool:
        return self._get(chat, feature, "0" if feature in DEFAULT_OFF else "1") == "1"

    def toggle(self, chat: int, feature: str) -> None:
        self._set(chat, feature, "0" if self.enabled(chat, feature) else "1")

    def langs(self, chat: int) -> list[str]:
        return self._get(chat, "langs", " ".join(DEFAULT_LANGS)).split()

    def set_langs(self, chat: int, langs: list[str]) -> None:
        self._set(chat, "langs", " ".join(langs))

    def welcome(self, chat: int) -> str:
        return self._get(chat, "welcome", "")

    def set_welcome(self, chat: int, text: str) -> None:
        self._set(chat, "welcome", text)

    def channel(self, chat: int) -> str:
        """强制关注的频道 @用户名，没设就是空。"""
        return self._get(chat, "channel", "")

    def set_channel(self, chat: int, channel: str) -> None:
        self._set(chat, "channel", channel)

    def checkin_points(self, chat: int) -> tuple[int, int]:
        """(每次签到给多少分, 每多连签一天加多少分)"""
        base, bonus = self._get(chat, "checkin_points", "88 0").split()
        return int(base), int(bonus)

    def set_checkin_points(self, chat: int, base: int, bonus: int) -> None:
        self._set(chat, "checkin_points", f"{base} {bonus}")

    def invite_points(self, chat: int) -> int:
        return int(self._get(chat, "invite_points", "88"))

    def set_invite_points(self, chat: int, points: int) -> None:
        self._set(chat, "invite_points", str(points))

    def checkin_buttons(self, chat: int) -> list[tuple[str, str]]:
        return [tuple(pair) for pair in json.loads(self._get(chat, "checkin_buttons", "[]"))]

    def set_checkin_buttons(self, chat: int, buttons: list[tuple[str, str]]) -> None:
        self._set(chat, "checkin_buttons", json.dumps(buttons, ensure_ascii=False))

    # ---- 钱包地址 / 屏蔽词 ----
    def wallets(self, chat: int) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT address FROM wallets WHERE chat=? ORDER BY rowid", (chat,))]

    def add_wallet(self, chat: int, address: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO wallets VALUES(?,?)", (chat, address))

    def remove_wallet(self, chat: int, address: str) -> None:
        self.db.execute("DELETE FROM wallets WHERE chat=? AND address=?", (chat, address))

    def words(self, chat: int) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT word FROM words WHERE chat=? ORDER BY rowid", (chat,))]

    def add_word(self, chat: int, word: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO words VALUES(?,?)", (chat, word))

    def remove_word(self, chat: int, word: str) -> bool:
        return self.db.execute("DELETE FROM words WHERE chat=? AND word=?", (chat, word)).rowcount > 0

    # ---- 成员 ----
    def observe(self, chat: int, user: int, name: str, username: str, now: float) -> tuple[str, str] | None:
        """记下现在的名字。跟上次不一样就返回旧的 (名字, 用户名)。"""
        old = self.db.execute("SELECT name, username FROM members WHERE chat=? AND user=?", (chat, user)).fetchone()
        self.db.execute(
            "INSERT INTO members(chat,user,name,username,checked) VALUES(?,?,?,?,?) "
            "ON CONFLICT(chat,user) DO UPDATE SET name=excluded.name, username=excluded.username, checked=excluded.checked",
            (chat, user, name, username, now),
        )
        return old if old and old != (name, username) else None

    def mark_joined(self, chat: int, user: int, now: float) -> None:
        self.db.execute("UPDATE members SET joined=? WHERE chat=? AND user=?", (now, chat, user))

    def joined_at(self, chat: int, user: int) -> float:
        row = self.db.execute("SELECT joined FROM members WHERE chat=? AND user=?", (chat, user)).fetchone()
        return row[0] if row else 0

    def forget_member(self, chat: int, user: int) -> None:
        self.db.execute("DELETE FROM members WHERE chat=? AND user=?", (chat, user))

    def defer_check(self, chat: int, user: int, now: float) -> None:
        self.db.execute("UPDATE members SET checked=? WHERE chat=? AND user=?", (now, chat, user))

    def stalest_members(self, limit: int, before: float) -> list[tuple[int, int]]:
        return self.db.execute(
            "SELECT chat, user FROM members WHERE checked<? ORDER BY checked LIMIT ?", (before, limit)
        ).fetchall()

    def add_strike(self, chat: int, user: int) -> int:
        self.db.execute("UPDATE members SET strikes=strikes+1 WHERE chat=? AND user=?", (chat, user))
        row = self.db.execute("SELECT strikes FROM members WHERE chat=? AND user=?", (chat, user)).fetchone()
        return row[0] if row else 0

    def clear_strikes(self, chat: int, user: int) -> None:
        self.db.execute("UPDATE members SET strikes=0 WHERE chat=? AND user=?", (chat, user))

    # ---- 翻译额度 ----
    def use_quota(self, chat: int, day: str) -> int:
        self.db.execute(
            "INSERT INTO usage VALUES(?,?,1) ON CONFLICT(chat,day) DO UPDATE SET count=count+1", (chat, day)
        )
        return self.db.execute("SELECT count FROM usage WHERE chat=? AND day=?", (chat, day)).fetchone()[0]

    # ---- 广告 ----
    def add_ad(self, chat: int, message: int, minutes: int, buttons: list, next_at: float) -> int:
        return self.db.execute(
            "INSERT INTO ads(chat,message,minutes,buttons,next) VALUES(?,?,?,?,?)",
            (chat, message, minutes, json.dumps(buttons, ensure_ascii=False), next_at),
        ).lastrowid

    def _ads(self, where: str, args: tuple) -> list[Ad]:
        rows = self.db.execute(f"SELECT * FROM ads WHERE {where} ORDER BY id", args)
        return [Ad(r[0], r[1], r[2], r[3], json.loads(r[4]), r[5], r[6]) for r in rows]

    def ads(self, chat: int) -> list[Ad]:
        return self._ads("chat=?", (chat,))

    def due_ads(self, now: float) -> list[Ad]:
        return self._ads("next<=?", (now,))

    def reschedule_ad(self, ad_id: int, next_at: float, last_message: int | None) -> None:
        self.db.execute("UPDATE ads SET next=?, last_message=? WHERE id=?", (next_at, last_message, ad_id))

    def remove_ad(self, chat: int, ad_id: int) -> bool:
        return self.db.execute("DELETE FROM ads WHERE chat=? AND id=?", (chat, ad_id)).rowcount > 0

    # ---- 自动回复 ----
    def replies(self, chat: int) -> list[tuple[str, str]]:
        return self.db.execute("SELECT keyword, answer FROM replies WHERE chat=? ORDER BY rowid", (chat,)).fetchall()

    def set_reply(self, chat: int, keyword: str, answer: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO replies VALUES(?,?,?)", (chat, keyword, answer))

    def remove_reply(self, chat: int, keyword: str) -> bool:
        return self.db.execute("DELETE FROM replies WHERE chat=? AND keyword=?", (chat, keyword)).rowcount > 0

    # ---- 新人验证 ----
    def add_pending(self, chat: int, user: int, answer: int, deadline: float, message: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO pending VALUES(?,?,?,?,?)", (chat, user, answer, deadline, message))

    def take_pending(self, chat: int, user: int) -> tuple[int, int] | None:
        """取出并删掉这个人的验证，返回 (正确答案, 验证消息编号)。"""
        rows = self.db.execute(
            "DELETE FROM pending WHERE chat=? AND user=? RETURNING answer, message", (chat, user)
        ).fetchall()
        return rows[0] if rows else None

    def expired_pending(self, now: float) -> list[tuple[int, int]]:
        return self.db.execute("SELECT chat, user FROM pending WHERE deadline<=?", (now,)).fetchall()

    # ---- 发言统计 / 积分 ----
    def count_message(self, chat: int, user: int, day: str) -> int:
        self.db.execute(
            "INSERT INTO activity VALUES(?,?,?,1) ON CONFLICT(chat,user,day) DO UPDATE SET count=count+1",
            (chat, user, day),
        )
        return self.db.execute(
            "SELECT count FROM activity WHERE chat=? AND user=? AND day=?", (chat, user, day)
        ).fetchone()[0]

    def activity(self, chat: int, since: str) -> tuple[int, int]:
        """从某天起的 (消息数, 发言人数)。"""
        return self.db.execute(
            "SELECT COALESCE(SUM(count),0), COUNT(DISTINCT user) FROM activity WHERE chat=? AND day>=?", (chat, since)
        ).fetchone()

    def top_talkers(self, chat: int, since: str, limit: int) -> list[tuple[str, int]]:
        return self.db.execute(
            "SELECT COALESCE(m.name, 'ID ' || a.user), SUM(a.count) n FROM activity a "
            "LEFT JOIN members m ON m.chat=a.chat AND m.user=a.user "
            "WHERE a.chat=? AND a.day>=? GROUP BY a.user ORDER BY n DESC LIMIT ?", (chat, since, limit)
        ).fetchall()

    def prune_activity(self, before: str) -> None:
        self.db.execute("DELETE FROM activity WHERE day<?", (before,))

    def points(self, chat: int, user: int) -> int:
        row = self.db.execute("SELECT points FROM points WHERE chat=? AND user=?", (chat, user)).fetchone()
        return row[0] if row else 0

    def add_points(self, chat: int, user: int, amount: int) -> int:
        """加减积分，最低到 0。返回现有积分。"""
        self.db.execute("INSERT OR IGNORE INTO points(chat,user) VALUES(?,?)", (chat, user))
        self.db.execute("UPDATE points SET points=MAX(0, points+?) WHERE chat=? AND user=?", (amount, chat, user))
        return self.points(chat, user)

    def check_in(self, chat: int, user: int, day: str, yesterday: str) -> tuple[int, int, int] | None:
        """返回 (今天第几位, 连签天数, 累计天数)；今天签过了返回 None。"""
        self.db.execute("INSERT OR IGNORE INTO points(chat,user) VALUES(?,?)", (chat, user))
        done = self.db.execute(
            "UPDATE points SET streak=CASE WHEN checkin=? THEN streak+1 ELSE 1 END, total=total+1, checkin=? "
            "WHERE chat=? AND user=? AND checkin IS NOT ?", (yesterday, day, chat, user, day)
        ).rowcount
        if not done:
            return None
        rank = self.db.execute("SELECT COUNT(*) FROM points WHERE chat=? AND checkin=?", (chat, day)).fetchone()[0]
        streak, total = self.db.execute(
            "SELECT streak, total FROM points WHERE chat=? AND user=?", (chat, user)
        ).fetchone()
        return rank, streak, total

    def top_points(self, chat: int, limit: int) -> list[tuple[str, int]]:
        return self.db.execute(
            "SELECT COALESCE(m.name, 'ID ' || p.user), p.points FROM points p "
            "LEFT JOIN members m ON m.chat=p.chat AND m.user=p.user "
            "WHERE p.chat=? AND p.points>0 ORDER BY p.points DESC LIMIT ?", (chat, limit)
        ).fetchall()

    # ---- 积分兑换 ----
    def rewards(self, chat: int) -> list[tuple[int, str, int]]:
        return self.db.execute("SELECT id, name, cost FROM rewards WHERE chat=? ORDER BY cost", (chat,)).fetchall()

    def add_reward(self, chat: int, name: str, cost: int) -> None:
        self.db.execute("INSERT INTO rewards(chat,name,cost) VALUES(?,?,?)", (chat, name, cost))

    def remove_reward(self, chat: int, reward_id: int) -> bool:
        return self.db.execute("DELETE FROM rewards WHERE chat=? AND id=?", (chat, reward_id)).rowcount > 0

    def add_order(self, chat: int, user: int, name: str, reward: str, cost: int) -> int:
        return self.db.execute(
            "INSERT INTO orders(chat,user,name,reward,cost,status) VALUES(?,?,?,?,?,'待发货')",
            (chat, user, name, reward, cost),
        ).lastrowid

    def close_order(self, chat: int, order_id: int, status: str) -> tuple[int, int] | None:
        """只有待发货的能改状态，返回 (用户, 积分)。"""
        rows = self.db.execute(
            "UPDATE orders SET status=? WHERE chat=? AND id=? AND status='待发货' RETURNING user, cost",
            (status, chat, order_id),
        ).fetchall()
        return rows[0] if rows else None

    def orders(self, chat: int, limit: int) -> list[tuple[int, str, str, str]]:
        return self.db.execute(
            "SELECT id, name, reward, status FROM orders WHERE chat=? ORDER BY id DESC LIMIT ?", (chat, limit)
        ).fetchall()

    # ---- 邀请 ----
    def invite_link(self, chat: int, user: int) -> str:
        row = self.db.execute("SELECT link FROM invite_links WHERE chat=? AND user=?", (chat, user)).fetchone()
        return row[0] if row else ""

    def save_invite_link(self, chat: int, user: int, link: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO invite_links VALUES(?,?,?)", (chat, user, link))

    def link_owner(self, chat: int, link: str) -> int | None:
        row = self.db.execute("SELECT user FROM invite_links WHERE chat=? AND link=?", (chat, link)).fetchone()
        return row[0] if row else None

    def been_here(self, chat: int, user: int) -> bool:
        """以前在群里发过言或拿过积分，就不算新人。"""
        return any(
            self.db.execute(f"SELECT 1 FROM {table} WHERE chat=? AND user=?", (chat, user)).fetchone()
            for table in ("points", "activity")
        )

    def add_invite(self, chat: int, user: int, inviter: int, due: float) -> None:
        # 发过分又退群的 (void) 不再计，免得反复进出刷分
        self.db.execute(
            "INSERT INTO invites(chat,user,inviter,due,status) VALUES(?,?,?,?,'pending') "
            "ON CONFLICT(chat,user) DO UPDATE SET inviter=excluded.inviter, due=excluded.due, status='pending' "
            "WHERE status='left'", (chat, user, inviter, due),
        )

    def due_invites(self, now: float, limit: int) -> list[tuple[int, int, int]]:
        return self.db.execute(
            "SELECT chat, user, inviter FROM invites WHERE status='pending' AND due<=? ORDER BY due LIMIT ?", (now, limit)
        ).fetchall()

    def delay_invite(self, chat: int, user: int, due: float) -> None:
        self.db.execute("UPDATE invites SET due=? WHERE chat=? AND user=?", (due, chat, user))

    def pay_invite(self, chat: int, user: int, inviter: int, points: int) -> None:
        self.db.execute("UPDATE invites SET status='paid', points=? WHERE chat=? AND user=?", (points, chat, user))
        self.add_points(chat, inviter, points)

    def invitee_left(self, chat: int, user: int) -> None:
        """被邀请的人退群：没发分就作废，发过分就扣回来。"""
        row = self.db.execute(
            "SELECT inviter, status, points FROM invites WHERE chat=? AND user=?", (chat, user)
        ).fetchone()
        if row and row[1] == "paid":
            self.add_points(chat, row[0], -row[2])
            self.db.execute("UPDATE invites SET status='void' WHERE chat=? AND user=?", (chat, user))
        elif row and row[1] == "pending":
            self.db.execute("UPDATE invites SET status='left' WHERE chat=? AND user=?", (chat, user))

    def invite_counts(self, chat: int, inviter: int) -> tuple[int, int]:
        """(已算数, 等 24 小时)"""
        count = "SELECT COUNT(*) FROM invites WHERE chat=? AND inviter=? AND status=?"
        return tuple(self.db.execute(count, (chat, inviter, s)).fetchone()[0] for s in ("paid", "pending"))

    # ---- 抽奖 ----
    def add_lottery(self, chat: int, prize: str, winners: int, ends: float, cost: int) -> int:
        return self.db.execute(
            "INSERT INTO lotteries(chat,prize,winners,ends,cost) VALUES(?,?,?,?,?)", (chat, prize, winners, ends, cost)
        ).lastrowid

    def lottery(self, chat: int, lottery_id: int) -> Lottery | None:
        row = self.db.execute("SELECT * FROM lotteries WHERE chat=? AND id=?", (chat, lottery_id)).fetchone()
        return Lottery(*row) if row else None

    def due_lotteries(self, now: float) -> list[Lottery]:
        return [Lottery(*row) for row in self.db.execute("SELECT * FROM lotteries WHERE ends<=?", (now,))]

    def enter_lottery(self, lottery_id: int, user: int, name: str) -> bool:
        return self.db.execute("INSERT OR IGNORE INTO entries VALUES(?,?,?)", (lottery_id, user, name)).rowcount > 0

    def entries(self, lottery_id: int) -> list[tuple[int, str]]:
        return self.db.execute("SELECT user, name FROM entries WHERE lottery=?", (lottery_id,)).fetchall()

    def remove_lottery(self, lottery_id: int) -> None:
        self.db.execute("DELETE FROM entries WHERE lottery=?", (lottery_id,))
        self.db.execute("DELETE FROM lotteries WHERE id=?", (lottery_id,))

    # ---- 群 ----
    def migrate(self, old: int, new: int) -> None:
        """普通群升级成超级群后 chat id 会变。旧消息编号作废，所以广告要重新设。"""
        for table in CHAT_TABLES:
            self.db.execute(f"UPDATE OR REPLACE {table} SET chat=? WHERE chat=?", (new, old))
        self.db.execute("DELETE FROM ads WHERE chat=?", (old,))

    def drop_chat(self, chat: int) -> None:
        self.db.execute("DELETE FROM entries WHERE lottery IN (SELECT id FROM lotteries WHERE chat=?)", (chat,))
        for table in (*CHAT_TABLES, "ads"):
            self.db.execute(f"DELETE FROM {table} WHERE chat=?", (chat,))
