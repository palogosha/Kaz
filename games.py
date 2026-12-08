"""Вся игровая математика — только на сервере.

Единый публичный RTP (config.RTP) одинаков для всех игроков и игр. Никаких персональных
поправок и скрытых механик: показанные игроку шансы и множители — реальные,
а преимущество заведения (1 - RTP) заложено в сами множители/таблицы выплат.
"""
import json
import math
import os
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
COIN_MULT = round(2 * config.RTP, 2)  # шанс честные 50%, выплата 2×RTP


def coinflip(uid, bet, side):
    _bet(bet)
    if side not in ("heads", "tails"):
        raise GameError("Выберите сторону")
    with db.tx() as c:
        db.take_bet(c, uid, "coinflip", bet)
        win = rng.random() < 0.5
        result = side if win else ("tails" if side == "heads" else "heads")
        payout = int(bet * COIN_MULT) if win else 0
        db.pay(c, uid, "coinflip", bet, payout, {"side": side, "result": result, "mult": COIN_MULT})
        return {"win": win, "result": result, "payout": payout, "mult": COIN_MULT, "balance": db.bal(c, uid)}


# (апгрейдер определён ниже, после каталога подарков)


# ---------------- Плинко ----------------
PLINKO_ROWS = (8, 10, 12)
_RISK = {"low": (0.4, 2.0), "medium": (0.3, 3.0), "high": (0.2, 4.5)}  # (минимум в центре, крутизна)


def _plinko_table(n, risk):
    """Множители лунок, масштабированные так, чтобы матожидание честного биномиального падения = RTP."""
    floor_, k = _RISK[risk]
    probs = [math.comb(n, i) / 2 ** n for i in range(n + 1)]
    shape = [(abs(i - n / 2) / (n / 2)) ** k for i in range(n + 1)]
    a = (1.0 - floor_) / sum(p * s for p, s in zip(probs, shape))
    raw = [floor_ + a * s for s in shape]
    ev = sum(p * m for p, m in zip(probs, raw))
    return [round(m * config.RTP / ev, 2) for m in raw], probs


PLINKO = {(n, r): _plinko_table(n, r) for n in PLINKO_ROWS for r in _RISK}


def apply_rtp():
    """Пересчитать таблицы, зависящие от config.RTP (коинфлип, плинко). Остальные игры считают RTP на лету."""
    global COIN_MULT
    COIN_MULT = round(2 * config.RTP, 2)
    PLINKO.update({(n, r): _plinko_table(n, r) for n in PLINKO_ROWS for r in _RISK})


def plinko_config():
    return {f"{n}:{r}": t[0] for (n, r), t in PLINKO.items()}


def plinko(uid, bet, rows, risk, balls=1):
    _bet(bet)
    if isinstance(balls, bool) or not isinstance(balls, int) or not 1 <= balls <= 10:
        raise GameError("Шаров: от 1 до 10")
    if rows not in PLINKO_ROWS or risk not in _RISK:
        raise GameError("Неверные параметры")
    table, _ = PLINKO[(rows, risk)]
    results = []
    with db.tx() as c:
        for _ in range(balls):
            db.take_bet(c, uid, "plinko", bet)
            path = [rng.randint(0, 1) for _ in range(rows)]  # честное падение: каждый колышек 50/50
            slot = sum(path)
            mult = table[slot]
            payout = int(bet * mult)
            db.pay(c, uid, "plinko", bet, payout, {"rows": rows, "risk": risk, "slot": slot, "mult": mult})
            results.append({"path": path, "slot": slot, "mult": mult, "payout": payout})
        return {"results": results, "payout": sum(r["payout"] for r in results), "balance": db.bal(c, uid)}


# ---------------- Мины ----------------
N = 25


def mines_mult(k, m):
    """Честный множитель (1/вероятность пройти k клеток) × RTP — преимущество уже в показанном множителе."""
    x = 1.0
    for i in range(k):
        x *= (N - i) / (N - m - i)
    return min(1000.0, math.floor(x * config.RTP * 100) / 100)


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
        a = db.get_active(c, uid, "mines")
        if not a:
            raise GameError("Нет активной игры")
        d, bet = a["data"], a["bet"]
        if cell in d["opened"]:
            raise GameError("Ячейка уже открыта")
        mines = set(d["mines"])
        if cell in mines:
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
        cp = min(1000.0, max(1.0, math.floor(100 * config.RTP / (1 - u)) / 100))  # EV = RTP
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
# Стоимость = реальный floor коллекции на рынке Telegram-подарков, в звёздах (снимок цен: декабрь 2026,
# источник — ygift.app/giftchecker). Рынок плавает: при необходимости обновите значения в GIFTS вручную.
GIFTS = {
    "chill_flame": ("Chill Flame", "🔥", 320, "common"),
    "big_year": ("Big Year", "🎆", 340, "common"),
    "lol_pop": ("Lol Pop", "🍭", 341, "common"),
    "lunar_snake": ("Lunar Snake", "🐍", 341, "common"),
    "jester_hat": ("Jester Hat", "🤡", 341, "common"),
    "candy_cane": ("Candy Cane", "🍬", 351, "common"),
    "homemade_cake": ("Homemade Cake", "🍰", 359, "common"),
    "spiced_wine": ("Spiced Wine", "🍷", 362, "common"),
    "easter_egg": ("Easter Egg", "🥚", 366, "common"),
    "ginger_cookie": ("Ginger Cookie", "🍪", 373, "common"),
    "snoop_dogg": ("Snoop Dogg", "🎤", 416, "common"),
    "light_sword": ("Light Sword", "⚔️", 475, "common"),
    "santa_hat": ("Santa Hat", "🎅", 533, "common"),
    "snow_globe": ("Snow Globe", "🔮", 533, "common"),
    "evil_eye": ("Evil Eye", "🧿", 639, "rare"),
    "jelly_bunny": ("Jelly Bunny", "🐰", 668, "rare"),
    "berry_box": ("Berry Box", "🍓", 683, "rare"),
    "top_hat": ("Top Hat", "🎩", 709, "rare"),
    "sakura": ("Sakura Flower", "🌸", 727, "rare"),
    "love_candle": ("Love Candle", "🕯️", 800, "rare"),
    "cupid_charm": ("Cupid Charm", "💘", 1648, "epic"),
    "eternal_rose": ("Eternal Rose", "🌹", 2086, "epic"),
    "electric_skull": ("Electric Skull", "💀", 2123, "epic"),
    "toy_bear": ("Toy Bear", "🧸", 2346, "epic"),
    "signet_ring": ("Signet Ring", "💍", 2346, "epic"),
    "genie_lamp": ("Genie Lamp", "🪔", 2356, "epic"),
    "neko_helmet": ("Neko Helmet", "🐱", 2719, "epic"),
    "bonded_ring": ("Bonded Ring", "🔗", 2922, "epic"),
    "vintage_cigar": ("Vintage Cigar", "🚬", 2933, "epic"),
    "swiss_watch": ("Swiss Watch", "⌚", 4020, "legendary"),
    "kissed_frog": ("Kissed Frog", "💋", 4378, "legendary"),
    "mini_oscar": ("Mini Oscar", "🏆", 4509, "legendary"),
    "ion_gem": ("Ion Gem", "💠", 5059, "legendary"),
    "perfume": ("Perfume Bottle", "🧴", 5134, "legendary"),
    "astral_shard": ("Astral Shard", "💎", 8126, "legendary"),
    "loot_bag": ("Loot Bag", "💰", 8848, "legendary"),
    "precious_peach": ("Precious Peach", "🍑", 16281, "mythic"),
    "durov_cap": ("Durov's Cap", "🧢", 23680, "mythic"),
    "heart_locket": ("Heart Locket", "💝", 90132, "mythic"),
    # --- обычные подарки Telegram (цена в ★ фиксирована магазином Telegram) ---
    "reg_heart": ("Сердце", "❤️", 15, "common"),
    "reg_bear": ("Мишка", "🧸", 15, "common"),
    "reg_rose": ("Роза", "🌹", 25, "common"),
    "reg_gift": ("Подарок", "🎁", 25, "common"),
    "reg_cake": ("Торт", "🎂", 50, "common"),
    "reg_bouquet": ("Букет", "💐", 50, "common"),
    "reg_rocket": ("Ракета", "🚀", 50, "common"),
    "reg_champagne": ("Шампанское", "🍾", 50, "common"),
    "reg_trophy": ("Кубок", "🏆", 100, "rare"),
    "reg_ring": ("Кольцо", "💍", 100, "rare"),
    "reg_diamond": ("Алмаз", "💎", 100, "rare"),
    # --- ещё NFT-подарки (цены ориентировочные, обновляйте по рынку) ---
    "hex_pot": ("Hex Pot", "🍯", 690, "rare"),
    "witch_hat": ("Witch Hat", "🧙", 760, "rare"),
    "star_notepad": ("Star Notepad", "📒", 840, "rare"),
    "desk_calendar": ("Desk Calendar", "📆", 395, "common"),
    "xmas_stocking": ("Xmas Stocking", "🧦", 380, "common"),
    "party_sparkler": ("Party Sparkler", "🎇", 330, "common"),
    "voodoo_doll": ("Voodoo Doll", "🪆", 1750, "epic"),
    "magic_potion": ("Magic Potion", "🧪", 2250, "epic"),
    "love_potion": ("Love Potion", "💗", 2480, "epic"),
    "mighty_arm": ("Mighty Arm", "💪", 2650, "epic"),
    "scared_cat": ("Scared Cat", "🙀", 3100, "legendary"),
    "diamond_ring": ("Diamond Ring", "💎", 5400, "legendary"),
    "nail_bracelet": ("Nail Bracelet", "📿", 6200, "legendary"),
    "bow_tie": ("Bow Tie", "🎀", 3550, "legendary"),
    "plush_pepe": ("Plush Pepe", "🐸", 435200, "mythic"),
    # --- ещё NFT-подарки, добавлены в кейсы (цены ориентировочные, обновляйте по рынку) ---
    "hypno_lollipop": ("Hypno Lollipop", "🌀", 350, "common"),
    "bunny_muffin": ("Bunny Muffin", "🧁", 345, "common"),
    "instant_ramen": ("Instant Ramen", "🍜", 350, "common"),
    "whip_cupcake": ("Whip Cupcake", "🧁", 355, "common"),
    "jolly_chimp": ("Jolly Chimp", "🐵", 360, "common"),
    "pet_snake": ("Pet Snake", "🐍", 365, "common"),
    "winter_wreath": ("Winter Wreath", "🎄", 370, "common"),
    "holiday_drink": ("Holiday Drink", "🥤", 375, "common"),
    "sleigh_bell": ("Sleigh Bell", "🔔", 385, "common"),
    "snow_mittens": ("Snow Mittens", "🧤", 400, "common"),
    "tama_gadget": ("Tama Gadget", "🎮", 430, "common"),
    "bday_candle": ("B-Day Candle", "🎂", 445, "common"),
    "lush_bouquet": ("Lush Bouquet", "💐", 620, "rare"),
    "restless_jar": ("Restless Jar", "🫙", 650, "rare"),
    "spy_agaric": ("Spy Agaric", "🍄", 700, "rare"),
    "snake_box": ("Snake Box", "📦", 740, "rare"),
    "jack_in_the_box": ("Jack-in-the-Box", "🤡", 780, "rare"),
    "crystal_ball": ("Crystal Ball", "🔮", 900, "rare"),
    "record_player": ("Record Player", "📀", 960, "rare"),
    "cookie_heart": ("Cookie Heart", "🍪", 1700, "epic"),
    "moon_pendant": ("Moon Pendant", "🌙", 1800, "epic"),
    "flying_broom": ("Flying Broom", "🧹", 1850, "epic"),
    "trapped_heart": ("Trapped Heart", "🖤", 1950, "epic"),
    "skull_flower": ("Skull Flower", "💀", 2000, "epic"),
    "mad_pumpkin": ("Mad Pumpkin", "🎃", 2200, "epic"),
    "sharp_tongue": ("Sharp Tongue", "👅", 2500, "epic"),
    "gem_signet": ("Gem Signet", "💍", 4700, "legendary"),
    "heroic_helmet": ("Heroic Helmet", "⛑️", 9500, "legendary"),
}

# id, название, эмодзи, цена ★, цвет, состав. Цена кейса ≈ средний дроп / RTP, состав подобран под реальные цены.
CASES = [
    ("starter", "Новичок", "🎁", 400, "#ff4d5a",
     ["chill_flame", "big_year", "lol_pop", "lunar_snake", "jester_hat", "candy_cane", "homemade_cake",
      "ginger_cookie", "snoop_dogg", "light_sword", "santa_hat", "jelly_bunny", "love_candle", "cupid_charm"]),
    ("sweet", "Сладкий", "🍬", 800, "#ff7a45",
     ["ginger_cookie", "snoop_dogg", "light_sword", "santa_hat", "snow_globe", "evil_eye", "jelly_bunny",
      "berry_box", "top_hat", "sakura", "love_candle", "cupid_charm", "toy_bear"]),
    ("cozy", "Уютный", "❄️", 1500, "#4da3ff",
     ["love_candle", "cupid_charm", "eternal_rose", "electric_skull", "toy_bear", "signet_ring",
      "genie_lamp", "neko_helmet", "bonded_ring", "vintage_cigar", "swiss_watch"]),
    ("love", "Любовь", "💘", 3000, "#ff4fa3",
     ["cupid_charm", "eternal_rose", "electric_skull", "toy_bear", "genie_lamp", "neko_helmet",
      "vintage_cigar", "swiss_watch", "kissed_frog", "mini_oscar", "ion_gem"]),
    ("magic", "Магия", "🔮", 6000, "#b46bff",
     ["neko_helmet", "vintage_cigar", "swiss_watch", "kissed_frog", "mini_oscar", "ion_gem", "perfume",
      "astral_shard", "loot_bag"]),
    ("gold", "Золото", "🪙", 12000, "#ffb020",
     ["swiss_watch", "ion_gem", "perfume", "astral_shard", "loot_bag", "precious_peach"]),
    ("platinum", "Платина", "💎", 25000, "#6fe3ff",
     ["ion_gem", "astral_shard", "loot_bag", "precious_peach", "durov_cap", "heart_locket"]),
    ("legend", "Легенда", "👑", 60000, "#ffd24a",
     ["loot_bag", "precious_peach", "durov_cap", "heart_locket"]),
    # --- новые кейсы ---
    ("simple", "Обычные", "🧸", 120, "#ff6b8b",
     ["reg_heart", "reg_bear", "reg_rose", "reg_gift", "reg_cake", "reg_bouquet", "reg_rocket",
      "reg_champagne", "reg_trophy", "reg_ring", "reg_diamond", "party_sparkler", "chill_flame"]),
    ("cherry", "Вишня", "🍒", 1100, "#e0244a",
     ["lol_pop", "candy_cane", "berry_box", "love_candle", "sakura", "xmas_stocking", "desk_calendar",
      "hex_pot", "witch_hat", "star_notepad", "cupid_charm", "voodoo_doll"]),
    ("potion", "Зелья", "🧪", 2200, "#a64dff",
     ["evil_eye", "hex_pot", "witch_hat", "voodoo_doll", "magic_potion", "love_potion", "electric_skull",
      "genie_lamp", "mighty_arm", "scared_cat"]),
    ("jewel", "Драгоценности", "💍", 4500, "#22c7c0",
     ["signet_ring", "bonded_ring", "bow_tie", "scared_cat", "swiss_watch", "mini_oscar", "diamond_ring",
      "nail_bracelet", "ion_gem", "perfume"]),
    ("royal", "Королевский", "👑", 9000, "#f2b632",
     ["bow_tie", "ion_gem", "perfume", "diamond_ring", "nail_bracelet", "astral_shard", "loot_bag",
      "precious_peach"]),
    ("mythic", "Мифик", "🐸", 150000, "#3ddc84",
     ["precious_peach", "durov_cap", "heart_locket", "plush_pepe"]),
]
CHEAP = ["reg_heart", "reg_bear", "reg_rose", "reg_gift", "reg_cake", "reg_bouquet"]
# Дополнительные NFT в каждом кейсе (к составу выше)
CASE_EXTRA = {
    "starter": ["hypno_lollipop", "bunny_muffin", "instant_ramen", "whip_cupcake", "jolly_chimp", "pet_snake",
                "winter_wreath", "holiday_drink", "sleigh_bell", "tama_gadget", "bday_candle", "lush_bouquet",
                "restless_jar", "spy_agaric"],
    "sweet": ["snow_mittens", "tama_gadget", "bday_candle", "lush_bouquet", "restless_jar", "spy_agaric",
              "snake_box", "jack_in_the_box", "crystal_ball", "record_player", "cookie_heart", "moon_pendant"],
    "cherry": ["bunny_muffin", "whip_cupcake", "hypno_lollipop", "lush_bouquet", "restless_jar", "spy_agaric",
               "jack_in_the_box", "record_player", "cookie_heart", "moon_pendant"],
    "cozy": ["cookie_heart", "moon_pendant", "flying_broom", "trapped_heart", "skull_flower", "record_player",
             "crystal_ball", "gem_signet"],
    "potion": ["spy_agaric", "crystal_ball", "flying_broom", "trapped_heart", "skull_flower", "mad_pumpkin",
               "sharp_tongue", "gem_signet"],
    "love": ["trapped_heart", "cookie_heart", "moon_pendant", "sharp_tongue", "gem_signet"],
    "jewel": ["gem_signet", "heroic_helmet", "moon_pendant", "sharp_tongue"],
    "magic": ["flying_broom", "mad_pumpkin", "sharp_tongue", "gem_signet", "scared_cat", "heroic_helmet"],
    "gold": ["scared_cat", "diamond_ring", "nail_bracelet", "bow_tie", "gem_signet", "heroic_helmet"],
    "royal": ["gem_signet", "heroic_helmet", "swiss_watch", "mini_oscar"],
    "platinum": ["heroic_helmet", "nail_bracelet", "diamond_ring", "perfume"],
    "legend": ["heroic_helmet", "astral_shard", "ion_gem", "perfume"],
    "mythic": ["loot_bag", "heroic_helmet", "astral_shard"],
    "simple": ["desk_calendar", "xmas_stocking"],
}
CASES = [(*c[:5], list(dict.fromkeys(list(c[5]) + CASE_EXTRA.get(c[0], [])))) for c in CASES]
CASES = [c if c[0] == "simple" else (*c[:5], list(dict.fromkeys(CHEAP + list(c[5])))) for c in CASES]

# ---- Лимит стоимости подарка в кейсах ----
# Подарки дороже CASE_MAX_GIFT_GRAM GRAM в кейсы не попадают (остаются в GIFTS: инвентарь, магазин, апгрейдер).
# Лимит считается по фиксированному курсу, чтобы состав кейсов не менялся при колебаниях GRAM.
CASE_MAX_GIFT_GRAM = 200
CASE_MAX_GIFT_STARS = int(CASE_MAX_GIFT_GRAM * config.GRAM_USD_FALLBACK / config.STAR_USD)   # 200 GRAM ≈ 12 800 ★
# Кейсы целиком из дорогих подарков теряют смысл после фильтра, их убираем
CASES_REMOVED = {"legend", "mythic"}
CASES = [(*c[:5], [g for g in c[5] if GIFTS[g][2] <= CASE_MAX_GIFT_STARS])
         for c in CASES if c[0] not in CASES_REMOVED]
def _gift(gid):
    n, e, v, r = GIFTS[gid]
    return {"id": gid, "name": n, "emoji": e, "value": v, "rarity": r, "regular": gid.startswith("reg_"), "slug": re.sub(r"[^a-z0-9]", "", n.lower())}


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


# ---- Шансы кейсов ----
# Форма распределения одинакова для всех кейсов:
#   • самая дешёвая группа (нижние ~35% состава) — суммарно 55% (шанс 50–60%);
#   • три самых дорогих подарка — 1% / 1.5% / 2% (самый дорогой — 1%);
#   • остальные («середина») делят оставшиеся ~40.5%.
# Цена кейса считается из состава так, чтобы матожидание дропа = RTP × цена (одинаковый публичный RTP),
# поэтому реальная цена кейса зависит от стоимости подарков внутри.
# Эти четыре параметра можно менять из админ-панели (🎛 Шансы и RTP), значения хранятся в базе (settings).
CASE_DEFAULTS = {"price_mult": 1.2, "top": (0.004, 0.006, 0.009), "cheap": 0.55}
CASE_PRICE_MULT = float(os.getenv("CASE_PRICE_MULT", CASE_DEFAULTS["price_mult"]))
CASE_CHEAP_SHARE = CASE_DEFAULTS["cheap"]
CASE_TOP_CHANCES = CASE_DEFAULTS["top"]          # шансы трёх самых дорогих подарков (от самого дорогого вниз)
# Базовые (прежние) параметры: от них считается «базовая» цена кейса и наклон `a`, чтобы цены не прыгали
# при изменении шансов или RTP игр. Менять не нужно.
CASE_TOP_CHANCES_BASE = (0.01, 0.015, 0.02)
CASE_CHEAP_SHARE_BASE = 0.55
CASE_BASE_RTP = 0.80


def _case_groups(vals):
    n = len(vals)
    order = sorted(range(n), key=lambda i: vals[i])
    k_top = len(CASE_TOP_CHANCES) if n >= 9 else 2
    k_cheap = max(2, math.ceil(n * 0.35))
    return order[:k_cheap], order[k_cheap:n - k_top], order[n - k_top:][::-1]   # дешёвые, середина, дорогие (от самого дорогого)


def _case_probs(vals, a, top_chances=None, cheap_share=None):
    """Вероятности предметов; a — крутизна наклона внутри «середины» (подбирается под RTP)."""
    top_chances = top_chances or CASE_TOP_CHANCES
    cheap_share = CASE_CHEAP_SHARE if cheap_share is None else cheap_share
    cheap, mid, top = _case_groups(vals)
    p = [0.0] * len(vals)
    for rank, i in enumerate(top):
        p[i] = top_chances[rank]
    cw = [(vals[i] + 1) ** -0.35 for i in cheap]
    for i, w in zip(cheap, cw):
        p[i] = cheap_share * w / sum(cw)
    rest = 1.0 - sum(p)
    mw = [(vals[i] + 1) ** -a for i in mid]
    for i, w in zip(mid, mw):
        p[i] = rest * w / sum(mw)
    return p


def _case_ev(vals, a, top_chances=None, cheap_share=None):
    return sum(x * v for x, v in zip(_case_probs(vals, a, top_chances, cheap_share), vals))


def _nice_price(x):
    step = 5 if x < 200 else 10 if x < 1000 else 50 if x < 5000 else 100 if x < 20000 else 500 if x < 100000 else 1000
    return max(step, int(round(x / step)) * step)


def _fit_case(vals):
    """Базовая цена и наклон считаются по базовым шансам (RTP 80% × цена = матожидание), затем цена
    умножается на CASE_PRICE_MULT, а шансы берутся текущие (CASE_TOP_CHANCES / CASE_CHEAP_SHARE).
    Наклон `a` остаётся базовым, поэтому реальный RTP кейса отличается от 80%. Он считается и показывается в приложении."""
    base, bc = CASE_TOP_CHANCES_BASE, CASE_CHEAP_SHARE_BASE
    price0 = _nice_price(_case_ev(vals, 0.5, base, bc) / CASE_BASE_RTP)
    target = CASE_BASE_RTP * price0
    lo, hi = -4.0, 8.0                       # EV убывает с ростом a
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _case_ev(vals, mid, base, bc) > target else (lo, mid)
    return _nice_price(price0 * CASE_PRICE_MULT), (lo + hi) / 2


_CASES_RAW = CASES          # состав кейсов без цен
_FIT, CASE_BY_ID = {}, {}


def rebuild_cases():
    """Пересчитать цены и шансы кейсов по текущим параметрам (вызывается при старте и из админки)."""
    global CASES, _FIT, CASE_BY_ID
    fit = {c[0]: _fit_case([GIFTS[g][2] for g in c[5]]) for c in _CASES_RAW}
    cases = sorted(((*c[:3], fit[c[0]][0], *c[4:]) for c in _CASES_RAW), key=lambda c: c[3])
    _FIT, CASES, CASE_BY_ID = fit, cases, {c[0]: c for c in cases}


rebuild_cases()


def case_probs(case_id):
    """Вероятности по порядку состава кейса (те же, что использует open_case)."""
    c = CASE_BY_ID[case_id]
    return _case_probs([GIFTS[g][2] for g in c[5]], _FIT[case_id][1])


def case_odds(case):
    """Реальные вероятности выпадения предметов кейса."""
    return dict(zip(case[5], case_probs(case[0])))


def _case_img(cid):
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cases")
    for ext in ("png", "webp", "jpg", "jpeg"):
        if os.path.exists(os.path.join(base, f"{cid}.{ext}")):
            return f"/cases/{cid}.{ext}"
    return None


def cases_config():
    out = []
    for c in CASES:
        odds = case_odds(c)
        items = sorted(({**_gift(g), "chance": round(odds[g] * 100, 2)} for g in c[5]), key=lambda g: g["value"])
        ev = sum(odds[g] * GIFTS[g][2] for g in c[5])
        out.append({"id": c[0], "name": c[1], "emoji": c[2], "price": c[3], "color": c[4], "img": _case_img(c[0]),
                    "rtp": round(ev / c[3] * 100, 1), "items": items})
    return out


def open_case(uid, case_id, count=1):
    if case_id not in CASE_BY_ID:
        raise GameError("Кейс не найден")
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10:
        raise GameError("Количество: от 1 до 10")
    _, _, _, price, _, pool = CASE_BY_ID[case_id]
    drops = []
    with db.tx() as c:
        w = case_probs(case_id)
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
PIN_TIERS = [(120, 1), (225, 2), (265, 3), (290, 4), (305, 5), (400, 6), (530, 8), (635, 12), (745, 20), (950, 320)]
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
        w = _tilt(stars, config.RTP * 5)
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
            chance = round(stake * config.RTP / tv * 100, 1)   # реальный шанс (уже с учётом RTP)
            if not 1 <= chance <= 90:
                raise GameError("Для этой цели ставка слишком мала или велика (шанс 1–90%)")
            mult = round(tv / stake, 2)
            prize = tv
        else:
            chance = round(float(chance), 1)                    # реальный шанс, как показано игроку
            mult = round(100 * config.RTP / chance, 2)          # выплата уже с учётом RTP
            prize = int(stake * mult)
        if bet:
            db.take_bet(c, uid, "upgrader", bet)
        for r in rows:
            c.execute("DELETE FROM inventory WHERE id=?", (r["id"],))
        win = rng.random() < chance / 100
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


# ---------------- Настройки шансов (админ-панель) ----------------
RTP_LIMITS = (0.50, 0.99)
CASE_MULT_LIMITS = (0.5, 3.0)
CASE_TOP_MAX = 0.05          # каждый из трёх топ-подарков: не больше 5%
CASE_CHEAP_LIMITS = (0.30, 0.80)


def _save_setting(c, key, value):
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(value)))


def load_settings():
    """Подтянуть сохранённые из админки настройки (вызывается при старте после db.init)."""
    global CASE_PRICE_MULT, CASE_CHEAP_SHARE, CASE_TOP_CHANCES
    st = {r["key"]: json.loads(r["value"]) for r in db.q("SELECT key, value FROM settings WHERE key LIKE 'cfg_%'")}
    if "cfg_rtp" in st:
        config.RTP = min(RTP_LIMITS[1], max(RTP_LIMITS[0], float(st["cfg_rtp"])))
        apply_rtp()
    if "cfg_case_mult" in st:
        CASE_PRICE_MULT = float(st["cfg_case_mult"])
    if "cfg_case_cheap" in st:
        CASE_CHEAP_SHARE = float(st["cfg_case_cheap"])
    if "cfg_case_top" in st:
        CASE_TOP_CHANCES = tuple(float(x) for x in st["cfg_case_top"])
    rebuild_cases()


def set_param(name, value):
    """Изменить параметр и сразу применить для всех игроков. name: rtp | case_mult | case_top | case_cheap | reset.
    Значения проверяются; ошибки — GameError. Возвращает текстовое описание."""
    global CASE_PRICE_MULT, CASE_CHEAP_SHARE, CASE_TOP_CHANCES
    if name == "reset":
        with db.tx() as c:
            c.execute("DELETE FROM settings WHERE key LIKE 'cfg_%'")
            db.log(c, 0, "admin", "cfg_reset", 0)
        config.RTP = min(RTP_LIMITS[1], max(RTP_LIMITS[0], float(os.getenv("RTP", "0.80"))))
        CASE_PRICE_MULT = float(os.getenv("CASE_PRICE_MULT", CASE_DEFAULTS["price_mult"]))
        CASE_CHEAP_SHARE, CASE_TOP_CHANCES = CASE_DEFAULTS["cheap"], CASE_DEFAULTS["top"]
        apply_rtp(); rebuild_cases()
        return "Настройки сброшены к значениям по умолчанию"
    if name == "rtp":
        v = float(value) / 100
        if not RTP_LIMITS[0] <= v <= RTP_LIMITS[1]:
            raise GameError(f"RTP игр: от {RTP_LIMITS[0] * 100:g} до {RTP_LIMITS[1] * 100:g}%")
        key, val, human = "cfg_rtp", v, f"RTP игр = {v * 100:g}%"
    elif name == "case_mult":
        v = float(value)
        if not CASE_MULT_LIMITS[0] <= v <= CASE_MULT_LIMITS[1]:
            raise GameError(f"Множитель цен: от {CASE_MULT_LIMITS[0]:g} до {CASE_MULT_LIMITS[1]:g}")
        key, val, human = "cfg_case_mult", v, f"Цены кейсов ×{v:g}"
    elif name == "case_top":
        t = [float(x) / 100 for x in value]
        if len(t) != 3 or any(not 0.0005 <= x <= CASE_TOP_MAX for x in t):
            raise GameError(f"Нужно три числа в %, каждое от 0.05 до {CASE_TOP_MAX * 100:g}")
        if 1 - CASE_CHEAP_SHARE - sum(t) < 0.05:
            raise GameError("Слишком большие шансы: для остальных подарков должно остаться хотя бы 5%")
        key, val, human = "cfg_case_top", t, "Шансы топ-3 подарков: " + " / ".join(f"{x * 100:g}%" for x in t)
    elif name == "case_cheap":
        v = float(value) / 100
        if not CASE_CHEAP_LIMITS[0] <= v <= CASE_CHEAP_LIMITS[1]:
            raise GameError(f"Доля дешёвых подарков: от {CASE_CHEAP_LIMITS[0] * 100:g} до {CASE_CHEAP_LIMITS[1] * 100:g}%")
        if 1 - v - sum(CASE_TOP_CHANCES) < 0.05:
            raise GameError("Слишком большая доля: для остальных подарков должно остаться хотя бы 5%")
        key, val, human = "cfg_case_cheap", v, f"Доля дешёвых подарков = {v * 100:g}%"
    else:
        raise GameError("Неизвестный параметр")
    with db.tx() as c:
        _save_setting(c, key, val)
        db.log(c, 0, "admin", "cfg", 0, {key: val})
    load_settings()
    return human


def settings_summary():
    """Текущие настройки и таблица кейсов (цена, RTP) для админ-панели."""
    lines = [f"🎲 RTP игр: {config.RTP * 100:g}% (коинфлип, плинко, мины, краш, апгрейдер, пинбол)",
             "🎰 Рулетка: фиксированный возврат ≈94.9%, не регулируется",
             "",
             f"🎁 Кейсы: цены ×{CASE_PRICE_MULT:g}",
             "Топ-3 дорогих: " + " / ".join(f"{x * 100:g}%" for x in CASE_TOP_CHANCES),
             f"Доля дешёвых: {CASE_CHEAP_SHARE * 100:g}%", ""]
    for c in cases_config():
        lines.append(f"• {c['name']}: {c['price']} ★ · RTP {c['rtp']}%")
    return "\n".join(lines)
