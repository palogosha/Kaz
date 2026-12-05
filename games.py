"""Вся игровая математика — только на сервере. RTP читается из БД и нигде не отдаётся клиенту.

Принцип: игроку показываются «честные» множители/шансы, а реальная вероятность
выигрыша умножается на RTP, поэтому матожидание любой стратегии = RTP.
"""
import math
import random
import re
import time

import config
import db
from db import GameError

rng = random.SystemRandom()


def _bet(bet):
    if isinstance(bet, bool) or not isinstance(bet, int) or not config.MIN_BET <= bet <= config.MAX_BET:
        raise GameError(f"Ставка: от {config.MIN_BET} до {config.MAX_BET}")


# ---------------- Коинфлип ----------------
def coinflip(uid, bet, side):
    _bet(bet)
    if side not in ("heads", "tails"):
        raise GameError("Выберите сторону")
    with db.tx() as c:
        rtp = db.eff_rtp(c, uid)
        db.take_bet(c, uid, "coinflip", bet)
        win = rng.random() < rtp / 2  # выплата x2 -> EV = rtp
        result = side if win else ("tails" if side == "heads" else "heads")
        payout = bet * 2 if win else 0
        db.pay(c, uid, "coinflip", bet, payout, {"side": side, "result": result})
        return {"win": win, "result": result, "payout": payout, "balance": db.bal(c, uid)}


# (апгрейдер определён ниже, после каталога подарков)


# ---------------- Плинко ----------------
PLINKO_ROWS = (8, 10, 12)
_RISK = {"low": (0.4, 2.0), "medium": (0.3, 3.0), "high": (0.2, 4.5)}  # (минимум в центре, крутизна)


def _plinko_table(n, risk):
    floor_, k = _RISK[risk]
    probs = [math.comb(n, i) / 2 ** n for i in range(n + 1)]
    shape = [(abs(i - n / 2) / (n / 2)) ** k for i in range(n + 1)]
    a = (0.99 - floor_) / sum(p * s for p, s in zip(probs, shape))  # базовый EV таблицы = 0.99
    return [round(floor_ + a * s, 2) for s in shape], probs


PLINKO = {(n, r): _plinko_table(n, r) for n in PLINKO_ROWS for r in _RISK}


def plinko_config():
    return {f"{n}:{r}": t[0] for (n, r), t in PLINKO.items()}


def plinko(uid, bet, rows, risk, balls=1):
    _bet(bet)
    if isinstance(balls, bool) or not isinstance(balls, int) or not 1 <= balls <= 10:
        raise GameError("Шаров: от 1 до 10")
    if rows not in PLINKO_ROWS or risk not in _RISK:
        raise GameError("Неверные параметры")
    table, probs = PLINKO[(rows, risk)]
    r0 = sum(p * m for p, m in zip(probs, table))
    m_min = min(table)
    idx_min = table.index(m_min)
    results = []
    with db.tx() as c:
        rtp = db.eff_rtp(c, uid)
        # смесь: с вероятностью q — настоящий плинко, иначе — в «худшую» лунку. EV = rtp
        q = 1.0 if r0 <= m_min else min(1.0, max(0.0, (rtp - m_min) / (r0 - m_min)))
        m_max = max(table)
        idx_max = table.index(m_max)
        boost = min(1.0, (rtp - r0) / (m_max - r0)) if rtp > r0 and m_max > r0 else 0.0
        for _ in range(balls):
            db.take_bet(c, uid, "plinko", bet)
            if boost and rng.random() < boost:  # положительная подкрутка: шар чаще в крайнюю лунку
                path = [1] * idx_max + [0] * (rows - idx_max)
                rng.shuffle(path)
            elif rng.random() < q:
                path = [rng.randint(0, 1) for _ in range(rows)]
            else:
                path = [1] * idx_min + [0] * (rows - idx_min)
                rng.shuffle(path)
            slot = sum(path)
            mult = table[slot]
            payout = int(bet * mult)
            db.pay(c, uid, "plinko", bet, payout, {"rows": rows, "risk": risk, "slot": slot, "mult": mult})
            results.append({"path": path, "slot": slot, "mult": mult, "payout": payout})
        return {"results": results, "payout": sum(r["payout"] for r in results), "balance": db.bal(c, uid)}


# ---------------- Мины ----------------
N = 25


def mines_mult(k, m):
    x = 1.0
    for i in range(k):
        x *= (N - i) / (N - m - i)
    return min(1000.0, math.floor(x * 100) / 100)


def mines_start(uid, bet, m):
    _bet(bet)
    if isinstance(m, bool) or not isinstance(m, int) or not 1 <= m <= 24:
        raise GameError("Мин: от 1 до 24")
    with db.tx() as c:
        if db.get_active(c, uid, "mines"):
            raise GameError("Игра уже идёт")
        db.take_bet(c, uid, "mines", bet)
        db.set_active(c, uid, "mines", bet, {"mines": rng.sample(range(N), m), "opened": [], "m": m})
        return {"balance": db.bal(c, uid), "next_mult": mines_mult(1, m)}


def mines_state(uid):
    with db.tx() as c:
        a = db.get_active(c, uid, "mines")
        if not a:
            return {"active": False}
        d = a["data"]
        k = len(d["opened"])
        return {"active": True, "bet": a["bet"], "m": d["m"], "opened": d["opened"],
                "mult": mines_mult(k, d["m"]) if k else 1.0, "next_mult": mines_mult(k + 1, d["m"])}


def mines_open(uid, cell):
    if isinstance(cell, bool) or not isinstance(cell, int) or not 0 <= cell < N:
        raise GameError("Неверная ячейка")
    with db.tx() as c:
        rtp = db.eff_rtp(c, uid)
        a = db.get_active(c, uid, "mines")
        if not a:
            raise GameError("Нет активной игры")
        d, bet = a["data"], a["bet"]
        if cell in d["opened"]:
            raise GameError("Ячейка уже открыта")
        mines = set(d["mines"])
        hit = cell in mines
        if not hit and not d["opened"] and rng.random() >= rtp:
            # «скрытый» эдж на первом шаге: безопасная клетка превращается в мину
            mines.discard(rng.choice(sorted(mines)))
            mines.add(cell)
            hit = True
        if hit and rtp > 1 and rng.random() < min(0.9, rtp - 1):
            # положительная подкрутка: мина «уезжает» на свободную клетку
            free = [i for i in range(N) if i not in mines and i != cell and i not in d["opened"]]
            if free:
                mines.discard(cell); mines.add(rng.choice(free))
                d["mines"] = sorted(mines); hit = False
        if hit:
            db.del_active(c, uid, "mines")
            db.pay(c, uid, "mines", bet, 0, {"m": d["m"], "opened": len(d["opened"])})
            return {"safe": False, "finished": True, "mines": sorted(mines), "payout": 0, "balance": db.bal(c, uid)}
        d["opened"].append(cell)
        k = len(d["opened"])
        mult = mines_mult(k, d["m"])
        if k == N - d["m"]:  # открыты все безопасные — автозабор
            payout = int(bet * mult)
            db.del_active(c, uid, "mines")
            db.pay(c, uid, "mines", bet, payout, {"m": d["m"], "opened": k, "mult": mult})
            return {"safe": True, "finished": True, "mult": mult, "mines": sorted(mines),
                    "payout": payout, "balance": db.bal(c, uid)}
        db.set_active(c, uid, "mines", bet, d, a["started"])
        return {"safe": True, "finished": False, "mult": mult, "next_mult": mines_mult(k + 1, d["m"]),
                "balance": db.bal(c, uid)}


def mines_cashout(uid):
    with db.tx() as c:
        a = db.get_active(c, uid, "mines")
        if not a:
            raise GameError("Нет активной игры")
        d, bet = a["data"], a["bet"]
        k = len(d["opened"])
        if k == 0:
            raise GameError("Откройте хотя бы одну ячейку")
        mult = mines_mult(k, d["m"])
        payout = int(bet * mult)
        db.del_active(c, uid, "mines")
        db.pay(c, uid, "mines", bet, payout, {"m": d["m"], "opened": k, "mult": mult})
        return {"mines": sorted(d["mines"]), "mult": mult, "payout": payout, "balance": db.bal(c, uid)}


# ---------------- Краш ----------------
GROWTH = 0.12  # множитель(t) = e^(GROWTH * t)


def crash_mult(t):
    return math.floor(100 * math.exp(GROWTH * max(0.0, t))) / 100


def _crash_view(a):
    t = time.time() - a["started"]
    return t, crash_mult(t), a["data"]["cp"]


def crash_start(uid, bet):
    _bet(bet)
    crash_status(uid)  # закрыть «зависший» проигранный раунд
    with db.tx() as c:
        u = rng.random()
        cp = min(1000.0, max(1.0, math.floor(100 * db.eff_rtp(c, uid) / (1 - u)) / 100))  # EV = rtp
        if db.get_active(c, uid, "crash"):
            raise GameError("Раунд уже идёт")
        db.take_bet(c, uid, "crash", bet)
        db.set_active(c, uid, "crash", bet, {"cp": cp})
        return {"status": "running", "elapsed": 0.0, "balance": db.bal(c, uid)}


def crash_status(uid):
    with db.tx() as c:
        a = db.get_active(c, uid, "crash")
        if not a:
            return {"status": "idle", "balance": db.bal(c, uid)}
        t, m, cp = _crash_view(a)
        if cp <= m:
            db.del_active(c, uid, "crash")
            db.pay(c, uid, "crash", a["bet"], 0, {"crash_point": cp})
            return {"status": "crashed", "crash_point": cp, "balance": db.bal(c, uid)}
        return {"status": "running", "elapsed": t, "bet": a["bet"], "balance": db.bal(c, uid)}


def crash_cashout(uid):
    with db.tx() as c:
        a = db.get_active(c, uid, "crash")
        if not a:
            raise GameError("Нет активного раунда")
        t, m, cp = _crash_view(a)
        db.del_active(c, uid, "crash")
        if cp <= m:
            db.pay(c, uid, "crash", a["bet"], 0, {"crash_point": cp})
            return {"status": "crashed", "crash_point": cp, "balance": db.bal(c, uid)}
        payout = int(a["bet"] * m)
        db.pay(c, uid, "crash", a["bet"], payout, {"mult": m, "crash_point": cp})
        return {"status": "cashed", "mult": m, "payout": payout, "crash_point": cp, "balance": db.bal(c, uid)}


# ---------------- Подарки и кейсы ----------------
# id: (название, эмодзи, стоимость в ★, редкость)
GIFTS = {
    "ginger_cookie": ("Ginger Cookie", "🍪", 12, "common"),
    "candy_cane": ("Candy Cane", "🍬", 18, "common"),
    "lol_pop": ("Lol Pop", "🍭", 25, "common"),
    "easter_egg": ("Easter Egg", "🥚", 35, "common"),
    "homemade_cake": ("Homemade Cake", "🍰", 40, "common"),
    "santa_hat": ("Santa Hat", "🎅", 55, "common"),
    "snow_globe": ("Snow Globe", "🔮", 70, "common"),
    "jelly_bunny": ("Jelly Bunny", "🐰", 80, "rare"),
    "spiced_wine": ("Spiced Wine", "🍷", 90, "rare"),
    "toy_bear": ("Toy Bear", "🧸", 120, "rare"),
    "lunar_snake": ("Lunar Snake", "🐍", 140, "rare"),
    "love_candle": ("Love Candle", "🕯️", 150, "rare"),
    "big_year": ("Big Year", "🎆", 160, "rare"),
    "berry_box": ("Berry Box", "🍓", 180, "rare"),
    "evil_eye": ("Evil Eye", "🧿", 200, "rare"),
    "sakura": ("Sakura Flower", "🌸", 260, "epic"),
    "cupid_charm": ("Cupid Charm", "💘", 320, "epic"),
    "light_sword": ("Light Sword", "⚔️", 380, "epic"),
    "kissed_frog": ("Kissed Frog", "💋", 450, "epic"),
    "chill_flame": ("Chill Flame", "🔥", 455, "epic"),
    "jester_hat": ("Jester Hat", "🤡", 500, "epic"),
    "electric_skull": ("Electric Skull", "💀", 600, "epic"),
    "vintage_cigar": ("Vintage Cigar", "🚬", 700, "epic"),
    "swiss_watch": ("Swiss Watch", "⌚", 850, "legendary"),
    "perfume": ("Perfume Bottle", "🧴", 900, "legendary"),
    "snoop_dogg": ("Snoop Dogg", "🎤", 1000, "legendary"),
    "top_hat": ("Top Hat", "🎩", 1100, "legendary"),
    "bonded_ring": ("Bonded Ring", "🔗", 1250, "legendary"),
    "signet_ring": ("Signet Ring", "💍", 1400, "legendary"),
    "neko_helmet": ("Neko Helmet", "🐱", 1600, "legendary"),
    "loot_bag": ("Loot Bag", "💰", 1800, "legendary"),
    "genie_lamp": ("Genie Lamp", "🪔", 2200, "legendary"),
    "ion_gem": ("Ion Gem", "💠", 2600, "mythic"),
    "mini_oscar": ("Mini Oscar", "🏆", 2800, "mythic"),
    "astral_shard": ("Astral Shard", "💎", 3000, "mythic"),
    "heart_locket": ("Heart Locket", "💝", 3500, "mythic"),
    "precious_peach": ("Precious Peach", "🍑", 4500, "mythic"),
    "eternal_rose": ("Eternal Rose", "🌹", 6000, "mythic"),
    "durov_cap": ("Durov's Cap", "🧢", 9000, "mythic"),
    "plush_pepe": ("Plush Pepe", "🐸", 25000, "mythic"),
}

# id, название, эмодзи, цена ★, цвет, состав
CASES = [
    ("starter", "Новичок", "🎁", 25, "#ff4d5a",
     ["ginger_cookie", "candy_cane", "lol_pop", "homemade_cake", "santa_hat", "jelly_bunny", "toy_bear"]),
    ("sweet", "Сладкий", "🍬", 50, "#ff7a45",
     ["lol_pop", "homemade_cake", "santa_hat", "snow_globe", "spiced_wine", "lunar_snake", "love_candle", "evil_eye"]),
    ("cozy", "Уютный", "❄️", 100, "#4da3ff",
     ["snow_globe", "spiced_wine", "toy_bear", "big_year", "berry_box", "evil_eye", "sakura", "cupid_charm", "light_sword"]),
    ("love", "Любовь", "💘", 250, "#ff4fa3",
     ["berry_box", "sakura", "cupid_charm", "light_sword", "kissed_frog", "jester_hat", "electric_skull", "vintage_cigar", "perfume"]),
    ("magic", "Магия", "🔮", 500, "#b46bff",
     ["cupid_charm", "light_sword", "kissed_frog", "chill_flame", "electric_skull", "vintage_cigar", "swiss_watch", "top_hat"]),
    ("gold", "Золото", "🪙", 1000, "#ffb020",
     ["chill_flame", "vintage_cigar", "swiss_watch", "perfume", "snoop_dogg", "top_hat", "bonded_ring", "signet_ring", "neko_helmet", "loot_bag"]),
    ("platinum", "Платина", "💎", 2500, "#6fe3ff",
     ["snoop_dogg", "signet_ring", "neko_helmet", "loot_bag", "genie_lamp", "ion_gem", "mini_oscar", "astral_shard", "heart_locket", "precious_peach"]),
    ("legend", "Легенда", "👑", 5000, "#ffd24a",
     ["genie_lamp", "ion_gem", "mini_oscar", "astral_shard", "heart_locket", "precious_peach", "eternal_rose", "durov_cap"]),
    ("mythic", "Мифик", "🐸", 10000, "#3ddc84",
     ["heart_locket", "astral_shard", "precious_peach", "eternal_rose", "durov_cap", "plush_pepe"]),
]
CASE_BY_ID = {c[0]: c for c in CASES}


def _gift(gid):
    n, e, v, r = GIFTS[gid]
    return {"id": gid, "name": n, "emoji": e, "value": v, "rarity": r, "slug": re.sub(r"[^a-z0-9]", "", n.lower())}


def _tilt(vals, target):
    """Веса w=(v+1)^-a, подобранные так, чтобы матожидание ≈ target. Возвращает список весов."""
    def weights(a):
        return [(v + 1) ** -a for v in vals]

    def ev(a):
        w = weights(a)
        return sum(x * v for x, v in zip(w, vals)) / sum(w)

    lo, hi = -8.0, 12.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if ev(mid) > target else (lo, mid)
    return weights((lo + hi) / 2)


def _pick(weights):
    x = rng.random() * sum(weights)
    for i, w in enumerate(weights):
        x -= w
        if x <= 0:
            return i
    return len(weights) - 1


def cases_config():
    return [{"id": c[0], "name": c[1], "emoji": c[2], "price": c[3], "color": c[4],
             "items": sorted((_gift(g) for g in c[5]), key=lambda g: g["value"])} for c in CASES]


def open_case(uid, case_id, count=1):
    if case_id not in CASE_BY_ID:
        raise GameError("Кейс не найден")
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10:
        raise GameError("Количество: от 1 до 10")
    _, _, _, price, _, pool = CASE_BY_ID[case_id]
    vals = [GIFTS[g][2] for g in pool]
    drops = []
    with db.tx() as c:
        w = _tilt(vals, db.eff_rtp(c, uid) * price)
        for _ in range(count):
            db.take_bet(c, uid, "case", price)
            gid = pool[_pick(w)]
            g = _gift(gid)
            item_id = db.add_gift(c, uid, gid, g["value"])
            db.log(c, uid, "win", "case", g["value"], {"bet": price, "case": case_id, "gift": gid})
            drops.append({"item_id": item_id, **g})
        return {"drops": drops, "balance": db.bal(c, uid)}


def inventory(uid):
    return [{"item_id": r["id"], **_gift(r["gift"])} for r in db.inventory(uid) if r["gift"] in GIFTS]


# ---------------- Пинбол ----------------
# (порог очков, награда в ★ при цене шара 5★)
PIN_TIERS = [(120, 1), (225, 2), (265, 3), (290, 4), (305, 5), (400, 6), (530, 8), (635, 12), (745, 20), (950, 455)]
PIN_PRICES = (5, 10, 25, 50)
PIN_BALLS = (1, 2, 3, 5)


def pinball_config():
    return {"tiers": [{"points": p, "stars": s} for p, s in PIN_TIERS], "prices": list(PIN_PRICES),
            "balls": list(PIN_BALLS), "prize": {"name": "Chill Flame", "emoji": "🔥"}}


def _pin_events(target):
    """Набор событий (пег/зона/комбо/шар), сумма очков которых ровно target."""
    ev, pts, combo, extra = [], 0, 1, 0
    scale = max(1, target // 220)  # для больших очков — крупнее шаги
    while pts < target and len(ev) < 120:
        rest = target - pts
        r = rng.random()
        if rest >= 40 * combo and r < 0.30:
            ev.append({"k": "zone", "v": 40 * combo}); pts += 40 * combo
        elif r < 0.38 and combo < 4:
            combo += 1; ev.append({"k": "combo", "c": combo})
        elif r < 0.45 and extra < 2:
            extra += 1; ev.append({"k": "ball"})
        else:
            v = min(rest, rng.randint(3, 25) * combo * scale) if rest > 30 else rest
            ev.append({"k": "peg", "v": v}); pts += v
    if pts < target:
        ev.append({"k": "peg", "v": target - pts})
    return ev


def pinball(uid, price, balls):
    if price not in PIN_PRICES or balls not in PIN_BALLS:
        raise GameError("Неверные параметры")
    bet = price * balls
    mult = bet // 5  # награды в таблице — для 5★
    stars = [0] + [s for _, s in PIN_TIERS]
    with db.tx() as c:
        w = _tilt(stars, db.eff_rtp(c, uid) * 5)
        tier = _pick(w)  # 0 — ниже первой награды
        lo = PIN_TIERS[tier - 1][0] if tier else 0
        hi = (PIN_TIERS[tier][0] - 1) if tier < len(PIN_TIERS) else lo + 150
        if tier == 0:
            hi = PIN_TIERS[0][0] - 1
        points = rng.randint(lo, hi)
        payout = stars[tier] * mult
        db.take_bet(c, uid, "pinball", bet)
        db.pay(c, uid, "pinball", bet, payout, {"points": points, "tier": tier})
        return {"points": points, "tier": tier, "events": _pin_events(points),
                "payout": payout, "balance": db.bal(c, uid)}


# ---------------- Апгрейдер (звёзды и/или подарки) ----------------
def upgrader(uid, bet, chance, items=None, target=""):
    """Ставка = ★ + выбранные подарки. Выигрыш = ставка × множитель.
    С целью (target) шанс = ставка / цена цели, и выигрыш — именно этот подарок."""
    items = list(dict.fromkeys(items or []))
    if isinstance(bet, bool) or not isinstance(bet, int) or not 0 <= bet <= config.MAX_BET:
        raise GameError(f"Ставка: от 0 до {config.MAX_BET}")
    if len(items) > 20 or any(isinstance(i, bool) or not isinstance(i, int) for i in items):
        raise GameError("Слишком много подарков")
    if target and target not in GIFTS:
        raise GameError("Цель не найдена")
    if not target and (isinstance(chance, bool) or not isinstance(chance, (int, float)) or not 1 <= chance <= 90):
        raise GameError("Шанс: от 1% до 90%")
    with db.tx() as c:
        rows = []
        if items:
            rows = c.execute(f"SELECT id, gift, value FROM inventory WHERE user_id=? AND id IN ({','.join('?' * len(items))})",
                             [uid, *items]).fetchall()
            if len(rows) != len(items):
                raise GameError("Подарок не найден")
        stake = bet + sum(r["value"] for r in rows)
        if stake < 1:
            raise GameError("Добавьте ставку или подарок")
        if target:
            tv = GIFTS[target][2]
            chance = round(stake / tv * 100, 1)
            if not 1 <= chance <= 90:
                raise GameError("Для этой цели ставка слишком мала или велика (шанс 1–90%)")
            mult = round(tv / stake, 2)
            prize = tv
        else:
            chance = round(float(chance), 1)
            mult = round(100 / chance, 2)
            prize = int(stake * mult)
        rtp = db.eff_rtp(c, uid)
        if bet:
            db.take_bet(c, uid, "upgrader", bet)
        for r in rows:
            c.execute("DELETE FROM inventory WHERE id=?", (r["id"],))
        win = rng.random() < rtp * chance / 100  # EV = rtp
        pos = rng.uniform(0, chance) if win else rng.uniform(chance, 100)
        gift, stars = None, 0
        if win:
            if target:
                gid, stars = target, 0
            elif rows:
                fit = [k for k, v in GIFTS.items() if v[2] <= prize]
                gid = max(fit, key=lambda k: GIFTS[k][2]) if fit else None
                stars = prize - (GIFTS[gid][2] if gid else 0)
            else:
                gid, stars = None, prize
            if gid:
                gift = {"item_id": db.add_gift(c, uid, gid, GIFTS[gid][2]), **_gift(gid)}
            if stars:
                c.execute("UPDATE users SET balance = balance + ? WHERE id=?", (stars, uid))
        db.log(c, uid, "win" if win else "lose", "upgrader", prize if win else 0,
               {"bet": stake, "chance": chance, "mult": mult, "gift": gift["id"] if gift else None})
        return {"win": win, "mult": mult, "chance": chance, "pos": round(pos, 2), "payout": stars,
                "gift": gift, "prize": prize, "balance": db.bal(c, uid)}


# ---------------- Маркет подарков ----------------
SHOP_MARKUP = 1.25   # цена в магазине = стоимость × 1.25
MARKET_FEE = 0.05    # комиссия маркета игроков


def gifts_catalog():
    return sorted(({**_gift(g), "price": math.ceil(v[2] * SHOP_MARKUP)} for g, v in GIFTS.items()),
                  key=lambda x: x["value"])


def shop_buy(uid, gid):
    if gid not in GIFTS:
        raise GameError("Подарок не найден")
    price = math.ceil(GIFTS[gid][2] * SHOP_MARKUP)
    with db.tx() as c:
        cur = c.execute("UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?", (price, uid, price))
        if cur.rowcount != 1:
            raise GameError("Недостаточно средств")
        item_id = db.add_gift(c, uid, gid, GIFTS[gid][2])
        db.log(c, uid, "market", "shop_buy", -price, {"gift": gid})
        return {"item": {"item_id": item_id, **_gift(gid)}, "balance": db.bal(c, uid)}


def market_list(uid):
    rows = db.q("SELECT m.id, m.seller_id, m.gift, m.price, u.name FROM market m "
                "LEFT JOIN users u ON u.id = m.seller_id ORDER BY m.id DESC LIMIT 200")
    return [{"listing_id": r["id"], "price": r["price"], "mine": r["seller_id"] == uid,
             "seller": (r["name"] or "Игрок").split()[0], **_gift(r["gift"])} for r in rows if r["gift"] in GIFTS]


def market_create(uid, item_id, price):
    if isinstance(price, bool) or not isinstance(price, int) or not 1 <= price <= 10_000_000:
        raise GameError("Цена: от 1 до 10 000 000 ★")
    with db.tx() as c:
        if c.execute("SELECT COUNT(*) FROM market WHERE seller_id=?", (uid,)).fetchone()[0] >= 20:
            raise GameError("Не больше 20 лотов одновременно")
        r = c.execute("SELECT gift, value FROM inventory WHERE id=? AND user_id=?", (item_id, uid)).fetchone()
        if not r:
            raise GameError("Подарок не найден")
        c.execute("DELETE FROM inventory WHERE id=?", (item_id,))
        c.execute("INSERT INTO market (seller_id, gift, value, price, ts) VALUES (?,?,?,?,?)",
                  (uid, r["gift"], r["value"], price, int(time.time())))
        db.log(c, uid, "market", "list", 0, {"gift": r["gift"], "price": price})
        return {"ok": True}


def market_cancel(uid, listing_id):
    with db.tx() as c:
        r = c.execute("SELECT * FROM market WHERE id=? AND seller_id=?", (listing_id, uid)).fetchone()
        if not r:
            raise GameError("Лот не найден")
        c.execute("DELETE FROM market WHERE id=?", (listing_id,))
        db.add_gift(c, uid, r["gift"], r["value"])
        return {"ok": True}


def market_buy(uid, listing_id):
    with db.tx() as c:
        r = c.execute("SELECT * FROM market WHERE id=?", (listing_id,)).fetchone()
        if not r:
            raise GameError("Лот уже продан")
        if r["seller_id"] == uid:
            raise GameError("Это ваш лот")
        cur = c.execute("UPDATE users SET balance = balance - ? WHERE id=? AND balance >= ?", (r["price"], uid, r["price"]))
        if cur.rowcount != 1:
            raise GameError("Недостаточно средств")
        got = r["price"] - int(r["price"] * MARKET_FEE)
        c.execute("UPDATE users SET balance = balance + ? WHERE id=?", (got, r["seller_id"]))
        c.execute("DELETE FROM market WHERE id=?", (listing_id,))
        item_id = db.add_gift(c, uid, r["gift"], r["value"])
        db.log(c, uid, "market", "buy", -r["price"], {"gift": r["gift"]})
        db.log(c, r["seller_id"], "market", "sold", got, {"gift": r["gift"]})
        return {"item": {"item_id": item_id, **_gift(r["gift"])}, "balance": db.bal(c, uid)}
