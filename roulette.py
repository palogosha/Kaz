"""Онлайн-рулетка: один общий раунд для всех игроков, новый раунд каждые 10 секунд.

Раунды привязаны к часам сервера: round_id = floor(unix_time / 10).
  0.0 – 6.0 c   приём ставок
  6.0 – 9.2 c   вращение (результат определяется ровно в 6.0 c и ни от чьих ставок не зависит)
  9.3 c         выплаты, результат попадает в историю
Выплаты и расчёт делаются на сервере (tick() вызывается фоновой задачей и при каждом запросе).

Вероятности обратно пропорциональны множителям: 47,47% / 31,65% / 18,99% / 1,90%,
поэтому у любого множителя RTP одинаковый (~94,9%).
"""
import json
import time

import config
import db
from db import GameError
from games import _bet, rng

CYCLE = 10.0
BET_TIME = 6.0
SPIN_TIME = 3.2
REVEAL_AT = BET_TIME + SPIN_TIME      # клиент заканчивает анимацию
SETTLE_AT = REVEAL_AT + 0.1           # выплаты
KEEP_ROUNDS = 300                     # сколько раундов хранить в таблицах рулетки

COLORS = {"green": 2, "white": 3, "red": 5, "purple": 50}
_W = {c: 1 / m for c, m in COLORS.items()}
_TOT = sum(_W.values())
CHANCE = {c: w / _TOT for c, w in _W.items()}


def _pos(now=None):
    now = time.time() if now is None else now
    rid = int(now // CYCLE)
    return now, rid, now - rid * CYCLE


def _draw():
    x, acc = rng.random(), 0.0
    for c, p in CHANCE.items():
        acc += p
        if x < acc:
            return c
    return "green"


def _ensure_result(c, rid):
    r = c.execute("SELECT color FROM roulette_rounds WHERE round_id=?", (rid,)).fetchone()
    if r:
        return r["color"]
    color = _draw()
    c.execute("INSERT INTO roulette_rounds (round_id, color, ts) VALUES (?,?,?)", (rid, color, int(time.time())))
    old = rid - KEEP_ROUNDS
    c.execute("DELETE FROM roulette_rounds WHERE round_id < ?", (old,))
    c.execute("DELETE FROM roulette_bets WHERE settled=1 AND round_id < ?", (old,))
    return color


def _settle(c, rid):
    color = _ensure_result(c, rid)
    for b in c.execute("SELECT * FROM roulette_bets WHERE round_id=? AND settled=0", (rid,)).fetchall():
        mult = COLORS[b["color"]]
        payout = b["amount"] * mult if b["color"] == color else 0
        db.pay(c, b["user_id"], "roulette", b["amount"], payout,
               {"color": b["color"], "mult": mult, "result": color, "round": rid})
        c.execute("UPDATE roulette_bets SET payout=?, settled=1 WHERE id=?", (payout, b["id"]))


def tick():
    """Определить результат текущего раунда и рассчитать завершившиеся раунды."""
    _, rid, t = _pos()
    lim = rid if t >= SETTLE_AT else rid - 1
    need = t >= BET_TIME and not db.q("SELECT 1 FROM roulette_rounds WHERE round_id=?", (rid,))
    if not need:
        need = bool(db.q("SELECT 1 FROM roulette_bets WHERE settled=0 AND round_id<=? LIMIT 1", (lim,)))
    if not need:
        return
    with db.tx() as c:
        if t >= BET_TIME:
            _ensure_result(c, rid)
        for r in c.execute("SELECT DISTINCT round_id FROM roulette_bets WHERE settled=0 AND round_id<=?", (lim,)).fetchall():
            _settle(c, r["round_id"])


def bet(uid, amount, color):
    _bet(amount)
    if color not in COLORS:
        raise GameError("Выберите множитель")
    with db.tx() as c:
        _, rid, t = _pos()
        if t >= BET_TIME - 0.1:
            raise GameError("Приём ставок закрыт — дождитесь следующего раунда")
        row = c.execute("SELECT id, amount FROM roulette_bets WHERE round_id=? AND user_id=? AND color=?",
                        (rid, uid, color)).fetchone()
        if row and row["amount"] + amount > config.MAX_BET:
            raise GameError(f"Максимум на один множитель: {config.MAX_BET}")
        db.take_bet(c, uid, "roulette", amount)
        if row:
            c.execute("UPDATE roulette_bets SET amount = amount + ? WHERE id=?", (amount, row["id"]))
        else:
            c.execute("INSERT INTO roulette_bets (round_id, user_id, color, amount, ts) VALUES (?,?,?,?,?)",
                      (rid, uid, color, amount, int(time.time())))
        return {"balance": db.bal(c, uid), "round": rid}


def state(uid):
    tick()
    now, rid, t = _pos()
    with db.lock:
        c = db.conn
        res = c.execute("SELECT color FROM roulette_rounds WHERE round_id=?", (rid,)).fetchone()
        result = res["color"] if res and t >= BET_TIME else None
        sql = ("SELECT b.user_id, b.color, b.amount, b.payout, b.settled, u.name FROM roulette_bets b "
               "LEFT JOIN users u ON u.id=b.user_id WHERE b.round_id=? ")
        rows = c.execute(sql + "ORDER BY b.amount DESC, b.id LIMIT 60", (rid,)).fetchall()
        have = {(r["user_id"], r["color"]) for r in rows}
        rows += [r for r in c.execute(sql + "AND b.user_id=?", (rid, uid)).fetchall()
                 if (r["user_id"], r["color"]) not in have]
        total = c.execute("SELECT COUNT(*) FROM roulette_bets WHERE round_id=?", (rid,)).fetchone()[0]
        hist = c.execute("SELECT round_id, color FROM roulette_rounds WHERE round_id<? OR (round_id=? AND ?) "
                         "ORDER BY round_id DESC LIMIT 14", (rid, rid, 1 if t >= REVEAL_AT else 0)).fetchall()
        return {
            "round": rid, "t": round(t, 3), "cycle": CYCLE, "bet_time": BET_TIME, "spin_time": SPIN_TIME,
            "result": result,
            "players": [{"name": (r["name"] or "Игрок")[:16], "color": r["color"], "amount": r["amount"],
                         "payout": r["payout"] if r["settled"] else None, "me": r["user_id"] == uid} for r in rows],
            "total": total,
            "history": [{"r": h["round_id"], "c": h["color"]} for h in hist],
            "balance": db.balance(uid),
        }


def feed(game, uid, mine=False):
    """История выигрышей (краш / рулетка)."""
    out = []
    for r in db.wins_feed(game, uid if mine else None, 30):
        d = json.loads(r["details"] or "{}")
        win = r["type"] == "win"
        item = {"name": (r["name"] or "Игрок")[:16], "me": r["user_id"] == uid, "win": win,
                "bet": int(d.get("bet") or 0), "payout": r["amount"] if win else 0, "ts": r["ts"]}
        if game == "crash":
            item["mult"] = d.get("mult") if win else d.get("crash_point")
        else:
            item["mult"] = d.get("mult")
            item["color"] = d.get("color")
        out.append(item)
    return out
