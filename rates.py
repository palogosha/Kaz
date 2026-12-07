"""Курс GRAM/USD (CoinGecko) с кешем и запасным значением. 1 GRAM = GRAM_USD / STAR_USD ★."""
import asyncio
import time

import httpx

import config

_state = {"gram_usd": config.GRAM_USD_FALLBACK, "ts": 0.0, "live": False}
IDS = ("the-open-network", "toncoin")


async def refresh():
    async with httpx.AsyncClient(timeout=10) as cl:
        for cid in IDS:
            try:
                r = await cl.get("https://api.coingecko.com/api/v3/simple/price",
                                 params={"ids": cid, "vs_currencies": "usd"})
                v = float(r.json()[cid]["usd"])
                if v > 0:
                    _state.update(gram_usd=v, ts=time.time(), live=True)
                    return
            except Exception:
                continue
    # не получилось — остаёмся на прошлом значении


async def loop():
    while True:
        await refresh()
        await asyncio.sleep(120)


def snapshot():
    g = _state["gram_usd"]
    return {
        "gram_usd": round(g, 4),
        "star_usd": config.STAR_USD,
        "stars_per_gram": round(g / config.STAR_USD, 2),
        "live": _state["live"],
        "ts": int(_state["ts"]),
    }


def stars_to_gram(stars: float) -> float:
    return stars * config.STAR_USD / _state["gram_usd"]


def gram_to_stars(gram: float) -> int:
    return int(gram * _state["gram_usd"] / config.STAR_USD)
