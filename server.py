import asyncio
import hashlib
import os
import hmac
import json
import re
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config
import crash_online
import db
import games
import rates
import roulette
import wallet


async def _roulette_loop():
    """Фоновый «крупье»: определяет результат и платит, даже если в раунде никого нет онлайн."""
    while True:
        try:
            await asyncio.to_thread(roulette.tick)
        except Exception as e:  # не даём циклу умереть
            print("roulette tick error:", e)
        await asyncio.sleep(0.5)


async def _crash_loop():
    """Фоновый «диспетчер» краша: запускает раунды и выплачивает авто-выводы, даже если никого нет онлайн."""
    while True:
        try:
            await asyncio.to_thread(crash_online.tick)
        except Exception as e:
            print("crash tick error:", e)
        await asyncio.sleep(0.25)


@asynccontextmanager
async def lifespan(_):
    tasks = [asyncio.create_task(_roulette_loop()), asyncio.create_task(_crash_loop()), asyncio.create_task(rates.loop()),
             asyncio.create_task(wallet.ton_loop(app))]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.state.bot_username = ""


@app.exception_handler(db.GameError)
async def _game_error(_, e):
    return JSONResponse({"detail": str(e)}, status_code=400)


def verify_init_data(init_data: str, max_age=86400):
    """Проверка подписи Telegram WebApp initData."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        h = pairs.pop("hash", None)
        if not h:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), h):
            return None
        if time.time() - int(pairs.get("auth_date", 0)) > max_age:
            return None
        return json.loads(pairs["user"])
    except Exception:
        return None


def auth(x_init_data: str = Header("")) -> int:
    user = verify_init_data(x_init_data) if x_init_data else None
    if not user and config.DEV_USER_ID:
        user = {"id": int(config.DEV_USER_ID), "first_name": "Dev"}
    if not user:
        raise HTTPException(401, "Откройте приложение через Telegram")
    name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")])) or "Игрок"
    db.ensure_user(user["id"], name)
    if db.is_banned(user["id"]):
        raise HTTPException(403, "Аккаунт заблокирован")
    return user["id"]


class Bet(BaseModel):
    bet: int = 0
    side: str = ""
    chance: float = 0
    auto: float = 0
    rows: int = 0
    risk: str = ""
    mines: int = 0
    cell: int = -1
    code: str = ""
    balls: int = 1
    case_id: str = ""
    count: int = 1
    price: int = 0
    amount: int = 0
    method: str = ""
    address: str = ""
    items: list[int] | None = None
    listing_id: int = 0
    gift_id: str = ""
    item_id: int = 0


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/me")
def me(uid: int = Depends(auth)):
    return {
        "balance": db.balance(uid),
        "ref_link": f"https://t.me/{app.state.bot_username}?start=ref_{uid}",
        "ref_count": db.ref_count(uid),
        "ref_bonus": config.REF_BONUS,
        "min_bet": config.MIN_BET,
        "max_bet": config.MAX_BET,
        "rtp": round(config.RTP * 100, 1),
        "roulette_mults": roulette.COLORS,
        "rates": rates.snapshot(),
        "app_name": config.APP_NAME,
    }


@app.get("/api/rates")
def get_rates(uid: int = Depends(auth)):
    return rates.snapshot()


@app.get("/api/wallet")
def get_wallet(uid: int = Depends(auth)):
    return wallet.info(uid)


@app.post("/api/deposit/stars")
async def deposit_stars(b: Bet, uid: int = Depends(auth)):
    return await wallet.stars_invoice(app, uid, b.amount)


@app.post("/api/withdraw")
async def withdraw(b: Bet, uid: int = Depends(auth)):
    return await wallet.request_withdraw(app, uid, b.method, b.amount, b.address)


@app.get("/api/history")
def history(uid: int = Depends(auth)):
    rows = db.recent_logs(30, uid, hide_bets=True)
    return {"items": [{**r, "details": json.loads(r["details"] or "{}")} for r in rows]}


@app.post("/api/promo")
def promo(b: Bet, uid: int = Depends(auth)):
    amount, balance = db.redeem_promo(uid, b.code)
    return {"amount": amount, "balance": balance}


@app.post("/api/coinflip")
def coinflip(b: Bet, uid: int = Depends(auth)):
    return games.coinflip(uid, b.bet, b.side)


@app.post("/api/upgrader")
def upgrader(b: Bet, uid: int = Depends(auth)):
    return games.upgrader(uid, b.bet, b.chance, b.items, b.gift_id)


@app.get("/api/plinko/config")
def plinko_cfg(uid: int = Depends(auth)):
    return games.plinko_config()


@app.post("/api/plinko")
def plinko(b: Bet, uid: int = Depends(auth)):
    return games.plinko(uid, b.bet, b.rows, b.risk, b.balls)


@app.get("/api/mines/state")
def mines_state(uid: int = Depends(auth)):
    return games.mines_state(uid)


@app.post("/api/mines/start")
def mines_start(b: Bet, uid: int = Depends(auth)):
    return games.mines_start(uid, b.bet, b.mines)


@app.post("/api/mines/open")
def mines_open(b: Bet, uid: int = Depends(auth)):
    return games.mines_open(uid, b.cell)


@app.post("/api/mines/cashout")
def mines_cashout(uid: int = Depends(auth)):
    return games.mines_cashout(uid)


@app.post("/api/crash/start")
def crash_start(b: Bet, uid: int = Depends(auth)):
    return games.crash_start(uid, b.bet)


@app.get("/api/crash/status")
def crash_status(uid: int = Depends(auth)):
    return games.crash_status(uid)


@app.post("/api/crash/cashout")
def crash_cashout(uid: int = Depends(auth)):
    return games.crash_cashout(uid)


@app.get("/api/crash/online/state")
def crash_online_state(uid: int = Depends(auth)):
    return crash_online.state(uid)


@app.post("/api/crash/online/bet")
def crash_online_bet(b: Bet, uid: int = Depends(auth)):
    return crash_online.bet(uid, b.bet, b.auto)


@app.post("/api/crash/online/cashout")
def crash_online_cashout(uid: int = Depends(auth)):
    return crash_online.cashout(uid)


@app.get("/api/roulette/state")
def roulette_state(uid: int = Depends(auth)):
    return roulette.state(uid)


@app.post("/api/roulette/bet")
def roulette_bet(b: Bet, uid: int = Depends(auth)):
    return roulette.bet(uid, b.bet, b.side)


@app.get("/api/feed")
def feed(game: str, scope: str = "all", uid: int = Depends(auth)):
    if game not in ("crash", "roulette"):
        raise HTTPException(400, "Неизвестная игра")
    return {"items": roulette.feed(game, uid, scope == "mine")}


@app.get("/api/cases")
def cases(uid: int = Depends(auth)):
    return games.cases_config()


@app.post("/api/cases/open")
def cases_open(b: Bet, uid: int = Depends(auth)):
    return games.open_case(uid, b.case_id, b.count)


@app.get("/api/inventory")
def inventory(uid: int = Depends(auth)):
    return {"items": games.inventory(uid)}


@app.post("/api/inventory/sell")
def inventory_sell(b: Bet, uid: int = Depends(auth)):
    total, balance = db.sell_gifts(uid, b.items)
    return {"total": total, "balance": balance}


@app.get("/api/pinball/config")
def pinball_cfg(uid: int = Depends(auth)):
    return games.pinball_config()


@app.post("/api/pinball/launch")
def pinball_launch(b: Bet, uid: int = Depends(auth)):
    return games.pinball(uid, b.price, b.balls)


@app.get("/api/gifts")
def gifts(uid: int = Depends(auth)):
    return games.gifts_catalog()


@app.post("/api/shop/buy")
def shop_buy(b: Bet, uid: int = Depends(auth)):
    return games.shop_buy(uid, b.gift_id)


@app.get("/api/market")
def market(uid: int = Depends(auth)):
    return {"items": games.market_list(uid)}


@app.post("/api/market/list")
def market_list(b: Bet, uid: int = Depends(auth)):
    return games.market_create(uid, b.item_id, b.price)


@app.post("/api/market/cancel")
def market_cancel(b: Bet, uid: int = Depends(auth)):
    return games.market_cancel(uid, b.listing_id)


@app.post("/api/market/buy")
def market_buy(b: Bet, uid: int = Depends(auth)):
    return games.market_buy(uid, b.listing_id)


BASE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(BASE, "webapp")
INDEX = os.path.join(WEB, "index.html") if os.path.isdir(WEB) else os.path.join(BASE, "index.html")
NOCACHE = {"Cache-Control": "no-store, max-age=0"}


@app.middleware("http")
async def _no_cache(request, call_next):
    """Страница мини-приложения не кешируется, чтобы после обновления сразу открывалась новая версия."""
    resp = await call_next(request)
    p = request.url.path
    if p == "/" or p.endswith(".html"):
        resp.headers.update(NOCACHE)
    return resp


@app.get("/version")
def version():
    """Диагностика: какой index.html реально отдаёт сервер."""
    try:
        data = open(INDEX, "rb").read()
        return {"file": INDEX, "size": len(data), "md5": hashlib.md5(data).hexdigest()[:10],
                "has_3d_cases": "Кейс как на референсе".encode() in data, "has_new_pinball": b"pbTouchPeg" in data}
    except Exception as e:
        return {"file": INDEX, "error": str(e)}


CASES_DIR = os.path.join(BASE, "cases")
os.makedirs(CASES_DIR, exist_ok=True)
app.mount("/cases", StaticFiles(directory=CASES_DIR), name="cases")

if os.path.isdir(WEB):
    app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
else:  # плоская структура: index.html лежит рядом с server.py
    @app.get("/")
    def index():
        return FileResponse(INDEX, headers=NOCACHE)
