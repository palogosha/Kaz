"""Кошелёк: пополнение звёздами (Telegram Stars) и GRAM (перевод в сети TON), заявки на вывод."""
import asyncio
import re

import httpx
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice

import config
import db
import rates
from db import GameError

TON_ADDR = re.compile(r"^([EU]Q[A-Za-z0-9_-]{46}|-?[01]:[0-9a-fA-F]{64})$")
MEMO = re.compile(r"^vg(\d{1,15})$")


def memo_of(uid: int) -> str:
    return f"vg{uid}"


def info(uid):
    w = db.user_wallet(uid)
    return {
        **w,
        "rates": rates.snapshot(),
        "gram": {"address": config.TON_WALLET, "memo": memo_of(uid), "min": config.MIN_DEPOSIT_GRAM,
                 "enabled": bool(config.TON_WALLET)},
        "stars": {"min": config.MIN_DEPOSIT_STARS, "max": config.MAX_DEPOSIT_STARS},
        "withdraw": {"min": config.MIN_WITHDRAW, "fee_pct": config.WITHDRAW_FEE_PCT, "wager_x": config.WAGER_X},
    }


# ---------------- Stars ----------------
async def stars_invoice(app, uid, amount):
    if isinstance(amount, bool) or not isinstance(amount, int) or not config.MIN_DEPOSIT_STARS <= amount <= config.MAX_DEPOSIT_STARS:
        raise GameError(f"Сумма пополнения: от {config.MIN_DEPOSIT_STARS} до {config.MAX_DEPOSIT_STARS} ★")
    bot = app.state.bot
    link = await bot.create_invoice_link(
        title=f"Пополнение {config.APP_NAME}",
        description=f"{amount} ★ на баланс",
        payload=f"dep:{uid}:{amount}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"{amount} ★", amount=amount)],
    )
    return {"link": link}


# ---------------- GRAM (TON) ----------------
async def _ton_poll(app, cl: httpx.AsyncClient):
    headers = {"X-API-Key": config.TONCENTER_KEY} if config.TONCENTER_KEY else {}
    r = await cl.get(f"{config.TONCENTER_URL}/getTransactions",
                     params={"address": config.TON_WALLET, "limit": 50}, headers=headers)
    data = r.json()
    if not data.get("ok"):
        return
    for t in reversed(data["result"]):
        m = t.get("in_msg") or {}
        if not m.get("source") or t.get("out_msgs"):
            continue  # исходящие и служебные
        mt = MEMO.match((m.get("message") or "").strip())
        if not mt:
            continue
        uid, nano = int(mt.group(1)), int(m.get("value") or 0)
        stars = rates.gram_to_stars(nano / 1e9)
        ref = "ton:" + t["transaction_id"]["hash"]
        new = await asyncio.to_thread(db.credit_deposit, uid, "gram", f"{nano / 1e9:.4f}", stars, ref)
        if new is not None:
            try:
                await app.state.bot.send_message(
                    uid, f"✅ Пополнение GRAM: +{stars} ★ ({nano / 1e9:.4f} GRAM)\n💰 Баланс: {new} ★")
            except Exception:
                pass


async def ton_loop(app):
    if not config.TON_WALLET:
        return
    async with httpx.AsyncClient(timeout=15) as cl:
        while True:
            try:
                await _ton_poll(app, cl)
            except Exception as e:
                print("ton poll error:", e)
            await asyncio.sleep(15)


# ---------------- Вывод ----------------
def wd_kb(wid):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Выплачено", callback_data=f"wd:ok:{wid}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"wd:no:{wid}"),
    ]])


def wd_text(w):
    what = f"{w['payout']} GRAM → {w['address']}" if w["method"] == "gram" else f"{w['payout']} ★ (Telegram Stars)"
    return f"📤 Заявка #{w['id']}\nИгрок: {w.get('name') or ''} [{w['user_id']}]\nСписано: {w['stars']} ★\nК выплате: {what}"


async def request_withdraw(app, uid, method, stars, address):
    if method not in ("gram", "stars"):
        raise GameError("Выберите способ вывода")
    if isinstance(stars, bool) or not isinstance(stars, int) or stars < config.MIN_WITHDRAW:
        raise GameError(f"Минимальный вывод: {config.MIN_WITHDRAW} ★")
    net = stars * (1 - config.WITHDRAW_FEE_PCT / 100)
    if method == "gram":
        address = (address or "").strip()
        if not TON_ADDR.match(address):
            raise GameError("Неверный TON-адрес")
        payout = f"{rates.stars_to_gram(net):.4f}"
    else:
        address, payout = f"tg:{uid}", str(int(net))
    wid, balance = await asyncio.to_thread(db.create_withdrawal, uid, method, stars, payout, address)
    if config.ADMIN_ID:
        try:
            w = {"id": wid, "user_id": uid, "stars": stars, "method": method, "payout": payout, "address": address}
            await app.state.bot.send_message(config.ADMIN_ID, wd_text(w), reply_markup=wd_kb(wid))
        except Exception:
            pass
    return {"id": wid, "payout": payout, "balance": balance}
