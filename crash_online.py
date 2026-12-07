"""Онлайн-краш: один общий раунд для всех игроков.

Жизненный цикл раунда (время сервера, всё считается на сервере):
  BET_TIME    приём ставок
  дальше      множитель растёт: mult(t) = floor(100 * e^(GROWTH * t)) / 100
  crash_ts    множитель достиг точки краша → краш; кто не успел забрать, проиграл
  PAUSE       пауза, затем сразу новый раунд

Честность:
  * точка краша выбирается при создании раунда и не зависит ни от ставок, ни от игроков;
    P(краш >= x) = RTP / x, поэтому у любого множителя вывода RTP одинаковый (config.RTP);
  * до раунда публикуется хэш sha256("<точка>:<соль>"), после краша открывается соль,
    так что игрок может проверить, что точку не подменили.

Авто-вывод считается точно: если цель ниже точки краша, выплата идёт ровно по цели,
независимо от задержки сети или тика сервера.
"""
import hashlib
import math
import secrets
import time

import config
import db
from db import GameError
from games import GROWTH, _bet, crash_mult, rng

BET_TIME = 6.0
PAUSE = 4.0                 # сколько показывать итог раунда
MAX_CP = 1000.0
KEEP_ROUNDS = 200
LOCK_BEFORE_START = 0.15    # за столько секунд до старта ставки уже не принимаются
FIRST_AUTO = 1.01


# ---------------- раунды ----------------
def _draw_cp():
    u = rng.random()
    return min(MAX_CP, max(1.0, math.floor(100 * config.RTP / (1 - u)) / 100))


def _hash(cp, salt):
    return hashlib.sha256(f"{cp:.2f}:{salt}".encode()).hexdigest()


def _latest(c):
    return c.execute("SELECT * FROM crash_rounds ORDER BY round_id DESC LIMIT 1").fetchone()


def _new_round(c, now, prev):
    # держим ритм: новый раунд стартует сразу после паузы предыдущего, если мы почти не опоздали
    start = prev["end_ts"] if prev and now - prev["end_ts"] < 2 else now
    cp, salt = _draw_cp(), secrets.token_hex(8)
    run_start = start + BET_TIME
    crash_ts = run_start + math.log(cp) / GROWTH
    c.execute("INSERT INTO crash_rounds (cp, salt, hash, bet_start, run_start, crash_ts, end_ts) VALUES (?,?,?,?,?,?,?)",
              (cp, salt, _hash(cp, salt), start, run_start, crash_ts, crash_ts + PAUSE))
    rid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    old = rid - KEEP_ROUNDS
    c.execute("DELETE FROM crash_bets WHERE settled=1 AND round_id < ?", (old,))
    c.execute("DELETE FROM crash_rounds WHERE round_id < ? AND round_id NOT IN "
              "(SELECT round_id FROM crash_bets)", (old,))
    return _latest(c)


def _ensure(c, now):
    r = _latest(c)
    if r is None or now >= r["end_ts"]:
        r = _new_round(c, now, r)
    return r


def _phase(r, now):
    if now < r["run_start"]:
        return "bet"
    return "run" if now < r["crash_ts"] else "crash"


# ---------------- выплаты ----------------
def _cash(c, b, mult):
    payout = int(b["amount"] * mult)
    c.execute("UPDATE crash_bets SET cash_mult=?, payout=?, settled=1 WHERE id=?", (mult, payout, b["id"]))
    # точку краша в лог выигрыша НЕ пишем: раунд может ещё идти, а история доступна игроку
    db.pay(c, b["user_id"], "crash", b["amount"], payout, {"mult": mult, "round": b["round_id"]})
    return payout


def _process(c, now):
    """Выплатить авто-выводы, до которых дорос множитель, и закрыть ставки завершившихся раундов."""
    rows = c.execute(
        "SELECT b.*, r.cp, r.run_start, r.crash_ts FROM crash_bets b JOIN crash_rounds r ON r.round_id=b.round_id "
        "WHERE b.settled=0 AND (r.crash_ts <= ? OR (b.auto IS NOT NULL AND r.run_start <= ?))", (now, now)).fetchall()
    for b in rows:
        auto, cp = b["auto"], b["cp"]
        if auto is not None and auto < cp and now - b["run_start"] >= math.log(auto) / GROWTH:
            _cash(c, b, auto)
        elif now >= b["crash_ts"]:
            c.execute("UPDATE crash_bets SET payout=0, settled=1 WHERE id=?", (b["id"],))
            db.pay(c, b["user_id"], "crash", b["amount"], 0, {"crash_point": cp, "round": b["round_id"]})


def tick():
    """Создать новый раунд и рассчитать то, что уже должно быть рассчитано (вызывается фоном и из запросов)."""
    now = time.time()
    last = db.q("SELECT end_ts FROM crash_rounds ORDER BY round_id DESC LIMIT 1")
    need = not last or now >= last[0]["end_ts"] or bool(db.q(
        "SELECT 1 FROM crash_bets b JOIN crash_rounds r ON r.round_id=b.round_id WHERE b.settled=0 AND "
        "(r.crash_ts <= ? OR (b.auto IS NOT NULL AND r.run_start <= ?)) LIMIT 1", (now, now)))
    if not need:
        return
    with db.tx() as c:
        _ensure(c, now)
        _process(c, now)


# ---------------- действия игрока ----------------
def _auto(v):
    if not v:
        return None
    try:
        v = round(float(v), 2)
    except (TypeError, ValueError):
        raise GameError("Неверный авто-вывод")
    if not FIRST_AUTO <= v <= MAX_CP:
        raise GameError(f"Авто-вывод: от ×{FIRST_AUTO:.2f} до ×{MAX_CP:.0f}")
    return v


def bet(uid, amount, auto=0):
    _bet(amount)
    auto = _auto(auto)
    with db.tx() as c:
        now = time.time()
        r = _ensure(c, now)
        _process(c, now)
        if _phase(r, now) != "bet" or now >= r["run_start"] - LOCK_BEFORE_START:
            raise GameError("Приём ставок закрыт — дождитесь следующего раунда")
        if c.execute("SELECT 1 FROM crash_bets WHERE round_id=? AND user_id=?", (r["round_id"], uid)).fetchone():
            raise GameError("Ставка в этом раунде уже сделана")
        db.take_bet(c, uid, "crash", amount)
        c.execute("INSERT INTO crash_bets (round_id, user_id, amount, auto, ts) VALUES (?,?,?,?,?)",
                  (r["round_id"], uid, amount, auto, int(now)))
        return {"balance": db.bal(c, uid), "round": r["round_id"]}


def cashout(uid):
    with db.tx() as c:
        now = time.time()
        r = _ensure(c, now)
        _process(c, now)   # сначала авто-выводы и уже случившийся краш
        b = c.execute("SELECT * FROM crash_bets WHERE round_id=? AND user_id=?", (r["round_id"], uid)).fetchone()
        if not b:
            raise GameError("Нет активной ставки")
        if b["settled"]:
            if b["cash_mult"] is None:   # краш случился раньше, чем дошёл запрос
                return {"status": "crashed", "crash_point": r["cp"], "balance": db.bal(c, uid)}
            return {"status": "cashed", "mult": b["cash_mult"], "payout": b["payout"], "balance": db.bal(c, uid)}
        if _phase(r, now) != "run":
            raise GameError("Раунд ещё не начался")
        m = crash_mult(now - r["run_start"])    # < точки краша: иначе _process уже закрыл бы ставку
        payout = _cash(c, b, m)
        return {"status": "cashed", "mult": m, "payout": payout, "balance": db.bal(c, uid)}


# ---------------- состояние для клиента ----------------
def state(uid):
    tick()
    now = time.time()
    with db.lock:
        c = db.conn
        r = _latest(c)
        ph = _phase(r, now)
        rid = r["round_id"]
        t = now - r["run_start"]
        sql = ("SELECT b.user_id, b.amount, b.auto, b.cash_mult, b.payout, b.settled, u.name FROM crash_bets b "
               "LEFT JOIN users u ON u.id=b.user_id WHERE b.round_id=? ")
        rows = c.execute(sql + "ORDER BY b.amount DESC, b.id LIMIT 40", (rid,)).fetchall()
        if not any(x["user_id"] == uid for x in rows):
            rows += c.execute(sql + "AND b.user_id=?", (rid, uid)).fetchall()
        total = c.execute("SELECT COUNT(*) FROM crash_bets WHERE round_id=?", (rid,)).fetchone()[0]
        hist = c.execute("SELECT round_id, cp FROM crash_rounds WHERE crash_ts <= ? ORDER BY round_id DESC LIMIT 15",
                         (now,)).fetchall()
        players, my = [], None
        for x in rows:
            me = x["user_id"] == uid
            p = {"name": (x["name"] or "Игрок")[:16], "amount": x["amount"], "me": me,
                 "cash": x["cash_mult"], "payout": x["payout"] if x["cash_mult"] is not None else None,
                 "lost": bool(x["settled"]) and x["cash_mult"] is None}
            players.append(p)
            if me:
                my = {**p, "auto": x["auto"]}
        out = {
            "round": rid, "phase": ph, "t": round(t, 3), "bet_time": BET_TIME, "growth": GROWTH,
            "hash": r["hash"], "next_in": round(max(0.0, r["end_ts"] - now), 2),
            "mult": crash_mult(t) if ph == "run" else None,
            "players": players, "total": total, "my": my,
            "history": [{"r": h["round_id"], "cp": h["cp"]} for h in hist],
            "balance": db.balance(uid),
        }
        if ph == "crash":   # точка и соль открываются только после краша
            out.update({"crash_point": r["cp"], "salt": r["salt"], "mult": r["cp"]})
        return out
