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
    deposited INTEGER NOT NULL DEFAULT 0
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
CREATE TABLE IF NOT EXISTS crash_rounds (
    round_id INTEGER PRIMARY KEY AUTOINCREMENT,
    cp REAL NOT NULL,              -- точка краша (клиентам не отдаётся до самого краша)
    salt TEXT NOT NULL,
    hash TEXT NOT NULL,            -- sha256("<cp>:<salt>") публикуется до раунда, salt открывается после краша
    bet_start REAL NOT NULL,
    run_start REAL NOT NULL,
    crash_ts REAL NOT NULL,
    end_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS crash_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    auto REAL,                     -- авто-вывод (множитель) или NULL
    cash_mult REAL,                -- множитель, на котором забрали
    payout INTEGER,
    settled INTEGER NOT NULL DEFAULT 0,
    ts INTEGER,
    UNIQUE (round_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_cb_open ON crash_bets (settled, round_id);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS deposits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    method TEXT NOT NULL,          -- stars | gram
    raw TEXT,                      -- сколько оплачено: звёзды или GRAM
    stars INTEGER NOT NULL,        -- сколько ★ зачислено
    ref TEXT NOT NULL UNIQUE,      -- id платежа Telegram / хеш транзакции TON (защита от двойного зачисления)
    ts INTEGER
);
CREATE INDEX IF NOT EXISTS idx_dep_user ON deposits (user_id, id);
CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    method TEXT NOT NULL,          -- stars | gram
    stars INTEGER NOT NULL,        -- списано ★
    payout TEXT,                   -- к выплате: ★ или GRAM (строкой)
    address TEXT,                  -- TON-адрес (для gram)
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | paid | rejected
    note TEXT,
    ts INTEGER,
    done_ts INTEGER
);
CREATE INDEX IF NOT EXISTS idx_wd_user ON withdrawals (user_id, id);
CREATE INDEX IF NOT EXISTS idx_wd_status ON withdrawals (status, id);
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
        if "deposited" not in cols:  # миграция старых баз
            conn.execute("ALTER TABLE users ADD COLUMN deposited INTEGER NOT NULL DEFAULT 0")
        if "banned" not in cols:  # блокировка игроков
            conn.execute("ALTER TABLE users ADD COLUMN banned INTEGER NOT NULL DEFAULT 0")
    # Одноразовый сброс после демо-режима: выполняется один раз и запоминается в settings
    if config.RESET_DEMO_ON_START:
        with tx() as c:
            done = c.execute("SELECT 1 FROM settings WHERE key='demo_reset_done'").fetchone()
        if not done:
            res = reset_demo()
            print(f"[demo-reset] обнулено: {res}")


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
            "dep_stars": one("SELECT SUM(stars) FROM deposits WHERE method='stars'"),
            "dep_gram": one("SELECT SUM(stars) FROM deposits WHERE method='gram'"),
            "wd_paid": one("SELECT SUM(stars) FROM withdrawals WHERE status='paid'"),
            "wd_pending": one("SELECT SUM(stars) FROM withdrawals WHERE status='pending'"),
        }


def recent_logs(limit=20, uid=None, hide_bets=False):
    sql, args = "SELECT * FROM logs WHERE 1=1", []
    if uid is not None:
        sql += " AND user_id=?"
        args.append(uid)
    if hide_bets:
        sql += " AND type!='bet'"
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


def players(limit=20):
    return [dict(r) for r in q("SELECT id, name, balance, deposited FROM users ORDER BY last_seen DESC LIMIT ?", (limit,))]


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


# ---------- кошелёк: пополнения и выводы ----------
def credit_deposit(uid, method, raw, stars, ref):
    """Зачислить пополнение. ref уникален: повторная обработка того же платежа ничего не делает.
    Возвращает новый баланс или None, если платёж уже был зачислен."""
    if stars <= 0:
        return None
    with tx() as c:
        if c.execute("SELECT 1 FROM deposits WHERE ref=?", (ref,)).fetchone():
            return None
        if not c.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            return None
        c.execute("INSERT INTO deposits (user_id, method, raw, stars, ref, ts) VALUES (?,?,?,?,?,?)",
                  (uid, method, str(raw), stars, ref, int(time.time())))
        c.execute("UPDATE users SET balance = balance + ?, deposited = deposited + ? WHERE id=?", (stars, stars, uid))
        log(c, uid, "deposit", method, stars, {"raw": str(raw), "ref": ref})
        return bal(c, uid)


def wagered(c, uid) -> int:
    r = c.execute("SELECT COALESCE(SUM(amount),0) s FROM logs WHERE user_id=? AND type='bet'", (uid,)).fetchone()
    return r["s"]


def wager_state(uid):
    """Сколько нужно прокрутить перед выводом: оборот >= WAGER_X * сумма пополнений."""
    with lock:
        c = conn
        dep = c.execute("SELECT deposited FROM users WHERE id=?", (uid,)).fetchone()
        dep = dep["deposited"] if dep else 0
        need = int(dep * config.WAGER_X)
        have = wagered(c, uid)
        return {"deposited": dep, "need": need, "have": have, "left": max(0, need - have)}


def create_withdrawal(uid, method, stars, payout, address):
    """Списать ★ и поставить заявку на вывод в очередь."""
    if stars < config.MIN_WITHDRAW:
        raise GameError(f"Минимальный вывод: {config.MIN_WITHDRAW} ★")
    with tx() as c:
        w = wager_state(uid)
        if w["deposited"] <= 0:
            raise GameError("Вывод доступен после первого пополнения")
        if w["left"] > 0:
            raise GameError(f"Сначала прокрутите ещё {w['left']} ★ в играх (оборот ≥ {config.WAGER_X:g}× от пополнений)")
        if c.execute("SELECT 1 FROM withdrawals WHERE user_id=? AND status='pending'", (uid,)).fetchone():
            raise GameError("У вас уже есть необработанная заявка на вывод")
        cur = c.execute("UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?", (stars, uid, stars))
        if cur.rowcount != 1:
            raise GameError("Недостаточно средств")
        cur = c.execute("INSERT INTO withdrawals (user_id, method, stars, payout, address, ts) VALUES (?,?,?,?,?,?)",
                        (uid, method, stars, str(payout), address, int(time.time())))
        log(c, uid, "withdraw", method, -stars, {"payout": str(payout), "address": address})
        return cur.lastrowid, bal(c, uid)


def resolve_withdrawal(wid, ok, note=""):
    """Админ: ok=True — выплачено, False — отклонено (★ возвращаются). Возвращает (заявка, новый баланс)."""
    with tx() as c:
        w = c.execute("SELECT * FROM withdrawals WHERE id=?", (wid,)).fetchone()
        if not w:
            raise GameError("Заявка не найдена")
        if w["status"] != "pending":
            raise GameError("Заявка уже обработана")
        c.execute("UPDATE withdrawals SET status=?, note=?, done_ts=? WHERE id=?",
                  ("paid" if ok else "rejected", note, int(time.time()), wid))
        if not ok:
            c.execute("UPDATE users SET balance = balance + ? WHERE id=?", (w["stars"], w["user_id"]))
            log(c, w["user_id"], "withdraw", "refund", w["stars"], {"id": wid})
        return dict(w), bal(c, w["user_id"])


def user_wallet(uid):
    deps = [dict(r) for r in q("SELECT id, method, raw, stars, ts FROM deposits WHERE user_id=? ORDER BY id DESC LIMIT 15", (uid,))]
    wds = [dict(r) for r in q("SELECT id, method, stars, payout, address, status, ts FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 15", (uid,))]
    return {"deposits": deps, "withdrawals": wds, "wager": wager_state(uid)}


def pending_withdrawals(limit=20):
    return [dict(r) for r in q("SELECT w.*, u.name FROM withdrawals w LEFT JOIN users u ON u.id=w.user_id "
                               "WHERE w.status='pending' ORDER BY w.id LIMIT ?", (limit,))]


def recent_deposits(limit=20):
    return [dict(r) for r in q("SELECT d.*, u.name FROM deposits d LEFT JOIN users u ON u.id=d.user_id ORDER BY d.id DESC LIMIT ?", (limit,))]


# ---------- сброс после демо-режима ----------
def reset_demo():
    """Обнулить балансы и подарки у ВСЕХ игроков (демо-период закончился).
    Затрагивает: users.balance, inventory, market (лоты), active_games (мины/краш) и открытые
    ставки рулетки/краша (закрываются с выплатой 0, чтобы фоновый расчёт не вернул деньги).
    НЕ трогает: историю пополнений/выводов, users.deposited, логи, промокоды, рефералов."""
    with tx() as c:
        users = c.execute("SELECT COUNT(*) n, COALESCE(SUM(balance),0) s FROM users WHERE balance != 0").fetchone()
        gifts = c.execute("SELECT COUNT(*) n, COALESCE(SUM(value),0) s FROM inventory").fetchone()
        lots = c.execute("SELECT COUNT(*) n FROM market").fetchone()
        c.execute("UPDATE users SET balance = 0")
        c.execute("DELETE FROM inventory")
        c.execute("DELETE FROM market")
        c.execute("DELETE FROM active_games")
        c.execute("UPDATE roulette_bets SET payout=0, settled=1 WHERE settled=0")
        c.execute("UPDATE crash_bets SET payout=0, settled=1 WHERE settled=0")
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('demo_reset_done', ?)", (str(int(time.time())),))
        res = {"players_with_balance": users["n"], "stars_removed": users["s"],
               "gifts_removed": gifts["n"], "gifts_value": gifts["s"], "market_lots_removed": lots["n"]}
        log(c, 0, "admin", "demo_reset", users["s"], res)
        return res


# ---------- админ: профиль, бан, отчёт, рассылка ----------
def is_banned(uid) -> bool:
    r = q("SELECT banned FROM users WHERE id=?", (uid,))
    return bool(r and r[0]["banned"])


def set_banned(uid, flag: bool):
    with tx() as c:
        if not c.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            raise GameError("Игрок не найден")
        c.execute("UPDATE users SET banned=? WHERE id=?", (1 if flag else 0, uid))
        log(c, uid, "admin", "ban" if flag else "unban", 0)


def all_user_ids(include_banned=False):
    sql = "SELECT id FROM users" + ("" if include_banned else " WHERE banned=0")
    return [r["id"] for r in q(sql)]


def player_profile(uid):
    """Полная карточка игрока для админа (None, если не найден)."""
    with lock:
        u = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not u:
            return None
        one = lambda s, a=(): conn.execute(s, a).fetchone()[0] or 0
        bets = one("SELECT SUM(amount) FROM logs WHERE user_id=? AND type='bet'", (uid,))
        wins = one("SELECT SUM(amount) FROM logs WHERE user_id=? AND type='win'", (uid,))
        gifts = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(value),0) s FROM inventory WHERE user_id=?", (uid,)).fetchone()
        wd_paid = one("SELECT SUM(stars) FROM withdrawals WHERE user_id=? AND status='paid'", (uid,))
        last = conn.execute("SELECT type, game, amount, ts FROM logs WHERE user_id=? AND type!='bet' "
                            "ORDER BY id DESC LIMIT 5", (uid,)).fetchall()
        return {
            "id": u["id"], "name": u["name"], "balance": u["balance"], "deposited": u["deposited"],
            "banned": bool(u["banned"]), "created_at": u["created_at"], "last_seen": u["last_seen"],
            "referred_by": u["referred_by"], "refs": one("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (uid,)),
            "bets": bets, "wins": wins, "rounds": one("SELECT COUNT(*) FROM logs WHERE user_id=? AND type='bet'", (uid,)),
            "gifts_n": gifts["n"], "gifts_value": gifts["s"], "withdrawn": wd_paid,
            "wager": wager_state(uid), "last": [dict(r) for r in last],
        }


def report(hours=24):
    """Сводка за последние N часов: по играм, новые игроки, деньги, топ по обороту."""
    since = int(time.time()) - hours * 3600
    with lock:
        games = conn.execute(
            "SELECT game, "
            "SUM(CASE WHEN type='bet' THEN 1 ELSE 0 END) rounds, "
            "SUM(CASE WHEN type='bet' THEN amount ELSE 0 END) bets, "
            "SUM(CASE WHEN type='win' THEN amount ELSE 0 END) wins "
            "FROM logs WHERE ts>=? AND type IN ('bet','win') GROUP BY game ORDER BY bets DESC", (since,)).fetchall()
        one = lambda s, a=(): conn.execute(s, a).fetchone()[0] or 0
        top = conn.execute(
            "SELECT l.user_id, u.name, SUM(l.amount) s FROM logs l LEFT JOIN users u ON u.id=l.user_id "
            "WHERE l.ts>=? AND l.type='bet' GROUP BY l.user_id ORDER BY s DESC LIMIT 5", (since,)).fetchall()
        return {
            "games": [dict(r) for r in games],
            "new_users": one("SELECT COUNT(*) FROM users WHERE created_at>=?", (since,)),
            "active": one("SELECT COUNT(DISTINCT user_id) FROM logs WHERE ts>=? AND type='bet'", (since,)),
            "deposits": one("SELECT SUM(stars) FROM deposits WHERE ts>=?", (since,)),
            "deposits_n": one("SELECT COUNT(*) FROM deposits WHERE ts>=?", (since,)),
            "withdrawn": one("SELECT SUM(stars) FROM withdrawals WHERE status='paid' AND done_ts>=?", (since,)),
            "top": [dict(r) for r in top],
        }
