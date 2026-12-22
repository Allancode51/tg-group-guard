"""SQLite 存储。只存设置、登记地址、成员名字和广告排期，不存聊天内容。"""

import json
import sqlite3
from dataclasses import dataclass

FEATURES = {"translate": "自动翻译", "spam": "广告拦截", "wallet": "地址保护", "rename": "改名提醒"}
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


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript(SCHEMA)

    # ---- 设置 ----
    def _get(self, chat: int, key: str, default: str) -> str:
        row = self.db.execute("SELECT value FROM settings WHERE chat=? AND key=?", (chat, key)).fetchone()
        return row[0] if row else default

    def _set(self, chat: int, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)", (chat, key, value))

    def enabled(self, chat: int, feature: str) -> bool:
        return self._get(chat, feature, "1") == "1"

    def toggle(self, chat: int, feature: str) -> None:
        self._set(chat, feature, "0" if self.enabled(chat, feature) else "1")

    def langs(self, chat: int) -> list[str]:
        return self._get(chat, "langs", " ".join(DEFAULT_LANGS)).split()

    def set_langs(self, chat: int, langs: list[str]) -> None:
        self._set(chat, "langs", " ".join(langs))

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

    # ---- 群 ----
    def migrate(self, old: int, new: int) -> None:
        """普通群升级成超级群后 chat id 会变。旧消息编号作废，所以广告要重新设。"""
        for table in ("settings", "wallets", "words", "members", "usage"):
            self.db.execute(f"UPDATE OR REPLACE {table} SET chat=? WHERE chat=?", (new, old))
        self.db.execute("DELETE FROM ads WHERE chat=?", (old,))

    def drop_chat(self, chat: int) -> None:
        for table in ("settings", "wallets", "words", "members", "usage", "ads"):
            self.db.execute(f"DELETE FROM {table} WHERE chat=?", (chat,))
