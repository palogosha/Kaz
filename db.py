import json
import sqlite3
import threading
import time
from contextlib import contextmanager

import config


class GameError(Exception):
    """Ошибка, текст которой безопасно показывать игроку."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT,
    balance INTEGER NOT NULL DEFAULT 0,
    referred_by INTEGER,
    created_at INTEGER,
    last_seen INTEGER,
    luck INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS inventory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    gift TEXT NOT NULL,
    value INTEGER NOT NULL,
    ts INTEGER
);
CREATE INDEX IF NOT EXISTS idx_inv_user ON inventory (user_id);
CREATE TABLE IF NOT EXISTS market (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seller_id INTEGER NOT NULL,
    gift TEXT NOT NULL,
    value INTEGER NOT NULL,
    price INTEGER NOT NULL,
    ts INTEGER
);
CREATE TABLE IF NOT EXISTS referrals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER NOT NULL,
    referred_id INTEGER NOT NULL UNIQUE,
    bonus INTEGER,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS promos (
    code TEXT PRIMARY KEY,
    amount INTEGER NOT NULL,
    max_uses INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS promo_uses (
    code TEXT, user_id INTEGER, ts INTEGER,
    PRIMARY KEY (code, user_id)
);
CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    type TEXT,      -- bet | win | lose | bonus | referral | promo | admin
    game TEXT,
    amount INTEGER,
    details TEXT,
    ts INTEGER
);
CREATE INDEX IF NOT EXISTS idx_logs_user ON logs (user_id, id);
CREATE INDEX IF NOT EXISTS idx_logs_game ON logs (game, id);
CREATE TABLE IF NOT EXISTS roulette_rounds (
    round_id INTEGER PRIMARY KEY,
    color TEXT NOT NULL,
    ts INTEGER
);
CREATE TABLE IF NOT EXISTS roulette_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    color TEXT NOT NULL,
    amount INTEGER NOT NULL,
    payout INTEGER,
    settled INTEGER NOT NULL DEFAULT 0,
    ts INTEGER,
    UNIQUE (round_id, user_id, color)
);
CREATE INDEX IF NOT EXISTS idx_rb_open ON roulette_bets (settled, round_id);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS active_games (
    user_id INTEGER, game TEXT, bet INTEGER, data TEXT, started REAL,
    PRIMARY KEY (user_id, game)
);
"""

lock = threading.RLock()
conn = sqlite3.connect(config.DB_PATH, check_same_thread=False, isolation_level=None)
conn.row_factory = sqlite3.Row


def init():
    with lock:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)")]
        if "luck" not in cols:  # миграция старых баз
            conn.execute("ALTER TABLE users ADD COLUMN luck INTEGER NOT NULL DEFAULT 0")
        conn.execute("INSERT OR IGNORE INTO settings VALUES ('rtp', ?)", (str(config.DEFAULT_RTP),))


@contextmanager
def tx():
    """Атомарная транзакция (все операции с балансом — только внутри неё)."""
    with lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def q(sql, args=()):
    with lock:
        return conn.execute(sql, args).fetchall()


# ---------- настройки / RTP ----------
def get_rtp() -> float:
    rows = q("SELECT value FROM settings WHERE key='rtp'")
    pct = float(rows[0]["value"]) if rows else config.DEFAULT_RTP
    return min(99.0, max(50.0, pct)) / 100


def set_rtp(pct: float):
    if not 50 <= pct <= 99:
        raise GameError("RTP должен быть от 50 до 99")
    with tx() as c:
        c.execute("INSERT OR REPLACE INTO settings VALUES ('rtp', ?)", (str(pct),))
        log(c, 0, "admin", "rtp", int(pct), {"rtp": pct})


# ---------- логи и баланс ----------
def log(c, uid, typ, game, amount, details=None):
    c.execute(
        "INSERT INTO logs (user_id, type, game, amount, details, ts) VALUES (?,?,?,?,?,?)",
        (uid, typ, game, int(amount), json.dumps(details or {}, ensure_ascii=False), int(time.time())),
    )


def bal(c, uid) -> int:
    r = c.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()
    return r["balance"] if r else 0


def balance(uid) -> int:
    rows = q("SELECT balance FROM users WHERE id=?", (uid,))
    return rows[0]["balance"] if rows else 0


def take_bet(c, uid, game, bet):
    cur = c.execute("UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?", (bet, uid, bet))
    if cur.rowcount != 1:
        raise GameError("Недостаточно средств")
    log(c, uid, "bet", game, bet)


def pay(c, uid, game, bet, payout, details=None):
    d = dict(details or {})
    d["bet"] = bet
    if payout > 0:
        c.execute("UPDATE users SET balance = balance + ? WHERE id=?", (payout, uid))
    log(c, uid, "win" if payout > 0 else "lose", game, payout, d)


# ---------- активные раунды (мины, краш) ----------
def get_active(c, uid, game):
    r = c.execute("SELECT * FROM active_games WHERE user_id=? AND game=?", (uid, game)).fetchone()
    if not r:
        return None
    return {"bet": r["bet"], "data": json.loads(r["data"]), "started": r["started"]}


def set_active(c, uid, game, bet, data, started=None):
    c.execute(
        "INSERT OR REPLACE INTO active_games VALUES (?,?,?,?,?)",
        (uid, game, bet, json.dumps(data), started or time.time()),
    )


def del_active(c, uid, game):
    c.execute("DELETE FROM active_games WHERE user_id=? AND game=?", (uid, game))


# ---------- пользователи / рефералы ----------
def ensure_user(uid, name, ref=None):
    """Возвращает (is_new, referrer_id_if_bonus_given)."""
    now = int(time.time())
    with tx() as c:
        if c.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            c.execute("UPDATE users SET name=?, last_seen=? WHERE id=?", (name, now, uid))
            return False, None
        c.execute(
            "INSERT INTO users (id, name, balance, created_at, last_seen) VALUES (?,?,?,?,?)",
            (uid, name, config.START_BALANCE, now, now),
        )
        log(c, uid, "bonus", "welcome", config.START_BALANCE)
        if ref and ref != uid and c.execute("SELECT 1 FROM users WHERE id=?", (ref,)).fetchone():
            b = config.REF_BONUS
            c.execute("UPDATE users SET referred_by=?, balance=balance+? WHERE id=?", (ref, b, uid))
            c.execute("UPDATE users SET balance=balance+? WHERE id=?", (b, ref))
            c.execute("INSERT INTO referrals (referrer_id, referred_id, bonus, created_at) VALUES (?,?,?,?)",
                      (ref, uid, b, now))
            log(c, uid, "referral", "invited_by", b, {"referrer": ref})
            log(c, ref, "referral", "invited", b, {"referred": uid})
            return True, ref
        return True, None


def ref_count(uid) -> int:
    return q("SELECT COUNT(*) n FROM referrals WHERE referrer_id=?", (uid,))[0]["n"]


# ---------- промокоды ----------
def create_promo(code, amount, max_uses):
    code = code.strip().upper()
    with tx() as c:
        c.execute("INSERT OR REPLACE INTO promos VALUES (?,?,?,0,?)", (code, amount, max_uses, int(time.time())))
        c.execute("DELETE FROM promo_uses WHERE code=?", (code,))
        log(c, 0, "admin", "promo_create", amount, {"code": code, "max_uses": max_uses})


def redeem_promo(uid, code):
    code = code.strip().upper()
    with tx() as c:
        p = c.execute("SELECT * FROM promos WHERE code=?", (code,)).fetchone()
        if not p:
            raise GameError("Промокод не найден")
        if p["used"] >= p["max_uses"]:
            raise GameError("Промокод закончился")
        if c.execute("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, uid)).fetchone():
            raise GameError("Вы уже активировали этот промокод")
        c.execute("INSERT INTO promo_uses VALUES (?,?,?)", (code, uid, int(time.time())))
        c.execute("UPDATE promos SET used = used + 1 WHERE code=?", (code,))
        c.execute("UPDATE users SET balance = balance + ? WHERE id=?", (p["amount"], uid))
        log(c, uid, "promo", "promo", p["amount"], {"code": code})
        return p["amount"], bal(c, uid)


# ---------- админ ----------
def admin_change(uid, delta):
    with tx() as c:
        if not c.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            raise GameError("Игрок не найден")
        if bal(c, uid) + delta < 0:
            raise GameError("Баланс не может стать отрицательным")
        c.execute("UPDATE users SET balance = balance + ? WHERE id=?", (delta, uid))
        log(c, uid, "admin", "balance", delta)
        return bal(c, uid)


def stats():
    with lock:
        one = lambda s: conn.execute(s).fetchone()[0] or 0
        return {
            "users": one("SELECT COUNT(*) FROM users"),
            "rounds": one("SELECT COUNT(*) FROM logs WHERE type='bet'"),
            "bets": one("SELECT SUM(amount) FROM logs WHERE type='bet'"),
            "wins": one("SELECT SUM(amount) FROM logs WHERE type='win'"),
            "balances": one("SELECT SUM(balance) FROM users"),
        }


def recent_logs(limit=20, uid=None, hide_bets=False):
    sql, args = "SELECT * FROM logs WHERE 1=1", []
    if uid is not None:
        sql += " AND user_id=?"
        args.append(uid)
    if hide_bets:
        sql += " AND type!='bet'"
    if uid is not None:  # служебные записи (подкрутка) игрок видеть не должен
        sql += " AND NOT (type='admin' AND game='luck')"
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in q(sql, args)]


def wins_feed(game, uid=None, limit=30):
    """Лента результатов игры: для всех — только выигрыши, для одного игрока — выигрыши и проигрыши."""
    sql = ("SELECT l.id, l.user_id, l.type, l.amount, l.details, l.ts, u.name FROM logs l "
           "LEFT JOIN users u ON u.id = l.user_id WHERE l.game=? ")
    args = [game]
    if uid is None:
        sql += "AND l.type='win' "
    else:
        sql += "AND l.type IN ('win','lose') AND l.user_id=? "
        args.append(uid)
    sql += "ORDER BY l.id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in q(sql, args)]


# ---------- подкрутка (только админ, клиенту не отдаётся) ----------
LUCK_MAX = 100


def eff_rtp(c, uid) -> float:
    """Глобальный RTP с поправкой на персональную подкрутку игрока (%)."""
    r = c.execute("SELECT luck FROM users WHERE id=?", (uid,)).fetchone()
    luck = r["luck"] if r else 0
    return min(2.0, max(0.0, get_rtp() * (1 + luck / 100)))


def set_luck(uid, pct):
    if not -LUCK_MAX <= pct <= LUCK_MAX:
        raise GameError(f"Подкрутка: от -{LUCK_MAX} до {LUCK_MAX}")
    with tx() as c:
        if not c.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            raise GameError("Игрок не найден")
        c.execute("UPDATE users SET luck=? WHERE id=?", (int(pct), uid))
        log(c, uid, "admin", "luck", int(pct))


def luck_list():
    return [dict(r) for r in q("SELECT id, name, balance, luck FROM users WHERE luck!=0 ORDER BY luck DESC")]


def players(limit=20):
    return [dict(r) for r in q("SELECT id, name, balance, luck FROM users ORDER BY last_seen DESC LIMIT ?", (limit,))]


# ---------- инвентарь подарков ----------
def add_gift(c, uid, gift, value):
    cur = c.execute("INSERT INTO inventory (user_id, gift, value, ts) VALUES (?,?,?,?)",
                    (uid, gift, value, int(time.time())))
    return cur.lastrowid


def inventory(uid):
    return [dict(r) for r in q("SELECT id, gift, value FROM inventory WHERE user_id=? ORDER BY id DESC", (uid,))]


def sell_gifts(uid, item_ids=None):
    """Продать подарки за звёзды (item_ids=None — все)."""
    with tx() as c:
        rows = c.execute("SELECT id, gift, value FROM inventory WHERE user_id=?", (uid,)).fetchall()
        if item_ids is not None:
            rows = [r for r in rows if r["id"] in set(item_ids)]
        if not rows:
            raise GameError("Нечего продавать")
        total = sum(r["value"] for r in rows)
        for r in rows:
            c.execute("DELETE FROM inventory WHERE id=?", (r["id"],))
        c.execute("UPDATE users SET balance = balance + ? WHERE id=?", (total, uid))
        log(c, uid, "bonus", "sell", total, {"count": len(rows)})
        return total, bal(c, uid)
