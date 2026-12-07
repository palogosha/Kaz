from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
                           PreCheckoutQuery, WebAppInfo)

import config
import db
import rates
import wallet

router = Router()
admin = Router()
admin.message.filter(F.from_user.id == config.ADMIN_ID)
admin.callback_query.filter(F.from_user.id == config.ADMIN_ID)


def play_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎁 Открыть VenxtyGifts", web_app=WebAppInfo(url=config.WEBAPP_URL))]
    ])


def fmt_bal(stars: int) -> str:
    return f"{stars:,} ★ ≈ {rates.stars_to_gram(stars):.2f} GRAM".replace(",", " ")


def name_of(m: Message):
    return m.from_user.full_name or "Игрок"


# ---------------- пользователи ----------------
@router.message(CommandStart())
async def start(m: Message, command: CommandObject, bot: Bot):
    ref = None
    if command.args and command.args.startswith("ref_") and command.args[4:].isdigit():
        ref = int(command.args[4:])
    is_new, ref_uid = db.ensure_user(m.from_user.id, name_of(m), ref)
    text = f"Привет, {m.from_user.first_name}! 👋\n\nДобро пожаловать в VenxtyGifts! Кейсы с NFT-подарками, Пинбол, Плинко, Мины, Краш, Апгрейдер и Коинфлип. Баланс в звёздах ★ и GRAM, пополнение и вывод — в разделе «Кошелёк». Возврат игроку (RTP) одинаков для всех: {config.RTP * 100:g}%."
    if is_new and config.START_BALANCE:
        text += f"\n\n🎁 Приветственный бонус: {config.START_BALANCE} ★."
        if ref_uid and config.REF_BONUS:
            text += f"\nЗа приглашение вам обоим начислено по {config.REF_BONUS}."
    text += f"\n\n💰 Баланс: {fmt_bal(db.balance(m.from_user.id))}"
    await m.answer(text, reply_markup=play_kb())
    if ref_uid and config.REF_BONUS:
        try:
            await bot.send_message(ref_uid, f"🎉 {name_of(m)} зашёл по вашей ссылке. Вам начислено {config.REF_BONUS} ★.")
        except Exception:
            pass


# ---------------- пополнение Telegram Stars ----------------
@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    ok = q.currency == "XTR" and q.invoice_payload.startswith(f"dep:{q.from_user.id}:")
    await q.answer(ok=ok, error_message=None if ok else "Платёж недействителен")


@router.message(F.successful_payment)
async def paid(m: Message):
    sp = m.successful_payment
    if sp.currency != "XTR" or not sp.invoice_payload.startswith(f"dep:{m.from_user.id}:"):
        return
    db.ensure_user(m.from_user.id, name_of(m))
    new = db.credit_deposit(m.from_user.id, "stars", sp.total_amount, sp.total_amount, "tg:" + sp.telegram_payment_charge_id)
    if new is not None:
        await m.answer(f"✅ Пополнение: +{sp.total_amount} ★\n💰 Баланс: {fmt_bal(new)}", reply_markup=play_kb())


@router.message(Command("wallet"))
async def wallet_cmd(m: Message):
    db.ensure_user(m.from_user.id, name_of(m))
    r = rates.snapshot()
    await m.answer(f"💳 Кошелёк\n💰 Баланс: {fmt_bal(db.balance(m.from_user.id))}\n"
                   f"Курс: 1 GRAM ≈ {r['stars_per_gram']:g} ★\n\nПополнение и вывод — в приложении, раздел «Кошелёк».",
                   reply_markup=play_kb())


@router.message(Command("balance"))
async def balance(m: Message):
    db.ensure_user(m.from_user.id, name_of(m))
    await m.answer(f"💰 Баланс: {fmt_bal(db.balance(m.from_user.id))}", reply_markup=play_kb())


@router.message(Command("ref"))
async def ref(m: Message, bot: Bot):
    db.ensure_user(m.from_user.id, name_of(m))
    me = await bot.get_me()
    await m.answer(
        f"🔗 Ваша ссылка:\nhttps://t.me/{me.username}?start=ref_{m.from_user.id}\n\n"
        f"Приглашено: {db.ref_count(m.from_user.id)}." + (f" За каждого друга вы оба получаете по {config.REF_BONUS} ★." if config.REF_BONUS else "")
    )


@router.message(Command("promo"))
async def promo(m: Message, command: CommandObject):
    db.ensure_user(m.from_user.id, name_of(m))
    if not command.args:
        return await m.answer("Использование: /promo КОД")
    try:
        amount, bal = db.redeem_promo(m.from_user.id, command.args)
        await m.answer(f"🎉 Промокод активирован: +{amount}\n💰 Баланс: {fmt_bal(bal)}")
    except db.GameError as e:
        await m.answer(f"❌ {e}")


@router.message(Command("history"))
async def history(m: Message):
    rows = db.recent_logs(15, m.from_user.id, hide_bets=True)
    await m.answer(fmt_logs(rows) or "История пуста.")


def fmt_logs(rows, with_user=False):
    import datetime as dt
    out = []
    for r in rows:
        t = dt.datetime.fromtimestamp(r["ts"]).strftime("%d.%m %H:%M")
        u = f"[{r['user_id']}] " if with_user else ""
        out.append(f"{t} {u}{r['type']}/{r['game']}: {r['amount']}")
    return "\n".join(out)


# ---------------- админ-панель ----------------
class A(StatesGroup):
    give = State()
    promo = State()
    gift = State()


def admin_kb():
    b = lambda t, d: InlineKeyboardButton(text=t, callback_data=d)
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("📊 Статистика", "adm:stats"), b("📜 Логи", "adm:logs")],
        [b("📤 Выводы", "adm:wd"), b("📥 Пополнения", "adm:deps")],
        [b("💰 Баланс игрока", "adm:give"), b("👥 Игроки", "adm:players")],
        [b("🎁 Выдать подарок", "adm:gift"), b("🎟 Создать промокод", "adm:promo")],
    ])


@admin.message(Command("admin"))
async def admin_panel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Админ-панель", reply_markup=admin_kb())


@admin.callback_query(F.data == "adm:stats")
async def a_stats(cq: CallbackQuery):
    s = db.stats()
    real = f"{s['wins'] / s['bets'] * 100:.1f}%" if s["bets"] else "—"
    await cq.message.answer(
        f"📊 Статистика\nИгроков: {s['users']}\nРаундов: {s['rounds']}\n"
        f"Сумма ставок: {s['bets']}\nСумма выигрышей: {s['wins']}\n"
        f"Прибыль заведения: {s['bets'] - s['wins']}\nФактический RTP: {real} (заявлен {config.RTP * 100:g}%)\n"
        f"★ на руках: {s['balances']}\n\n"
        f"Пополнено звёздами: {s['dep_stars']} ★\nПополнено GRAM: {s['dep_gram']} ★-экв.\n"
        f"Выплачено: {s['wd_paid']} ★ · в очереди: {s['wd_pending']} ★", reply_markup=admin_kb())
    await cq.answer()


@admin.callback_query(F.data == "adm:logs")
async def a_logs(cq: CallbackQuery):
    await cq.message.answer(fmt_logs(db.recent_logs(30), True) or "Логов нет.", reply_markup=admin_kb())
    await cq.answer()


@admin.callback_query(F.data == "adm:wd")
async def a_wd(cq: CallbackQuery):
    rows = db.pending_withdrawals()
    if not rows:
        await cq.message.answer("Заявок на вывод нет.", reply_markup=admin_kb())
    for w in rows:
        await cq.message.answer(wallet.wd_text(w), reply_markup=wallet.wd_kb(w["id"]))
    await cq.answer()


@admin.callback_query(F.data.startswith("wd:"))
async def a_wd_resolve(cq: CallbackQuery, bot: Bot):
    _, act, wid = cq.data.split(":")
    ok = act == "ok"
    try:
        w, new_bal = db.resolve_withdrawal(int(wid), ok)
    except db.GameError as e:
        return await cq.answer(str(e), show_alert=True)
    await cq.message.edit_text(wallet.wd_text(w) + ("\n\n✅ Выплачено" if ok else "\n\n❌ Отклонено, ★ возвращены"))
    try:
        if ok:
            await bot.send_message(w["user_id"], f"✅ Вывод #{wid} выплачен: {w['payout']} {'GRAM' if w['method'] == 'gram' else '★'}.")
        else:
            await bot.send_message(w["user_id"], f"❌ Вывод #{wid} отклонён, {w['stars']} ★ возвращены на баланс.")
    except Exception:
        pass
    await cq.answer("Готово")


@admin.callback_query(F.data == "adm:deps")
async def a_deps(cq: CallbackQuery):
    import datetime as dt
    rows = db.recent_deposits(20)
    text = "\n".join(f"{dt.datetime.fromtimestamp(r['ts']).strftime('%d.%m %H:%M')} [{r['user_id']}] "
                     f"{r['method']} {r['raw']} → +{r['stars']} ★" for r in rows)
    await cq.message.answer(text or "Пополнений нет.", reply_markup=admin_kb())
    await cq.answer()


@admin.callback_query(F.data == "adm:give")
async def a_give(cq: CallbackQuery, state: FSMContext):
    await state.set_state(A.give)
    await cq.message.answer("Введите: ID_игрока сумма\n(отрицательная сумма — списание)\nПример: 123456 500")
    await cq.answer()


@admin.message(A.give)
async def a_give_set(m: Message, state: FSMContext):
    p = (m.text or "").split()
    try:
        uid, delta = int(p[0]), int(p[1])
        new = db.admin_change(uid, delta)
    except (ValueError, IndexError):
        return await m.answer("Формат: ID сумма")
    except db.GameError as e:
        return await m.answer(f"❌ {e}")
    await state.clear()
    await m.answer(f"✅ Новый баланс игрока {uid}: {new}", reply_markup=admin_kb())


@admin.callback_query(F.data == "adm:promo")
async def a_promo(cq: CallbackQuery, state: FSMContext):
    await state.set_state(A.promo)
    await cq.message.answer("Введите: КОД СУММА АКТИВАЦИИ\nПример: WELCOME 300 100")
    await cq.answer()


@admin.message(A.promo)
async def a_promo_set(m: Message, state: FSMContext):
    p = (m.text or "").split()
    try:
        code, amount, uses = p[0], int(p[1]), int(p[2])
        assert amount > 0 and uses > 0
    except (ValueError, IndexError, AssertionError):
        return await m.answer("Формат: КОД СУММА АКТИВАЦИИ (числа > 0)")
    db.create_promo(code, amount, uses)
    await state.clear()
    await m.answer(f"✅ Промокод {code.upper()}: +{amount}, активаций: {uses}", reply_markup=admin_kb())


@admin.callback_query(F.data == "adm:players")
async def a_players(cq: CallbackQuery):
    rows = db.players(25)
    text = "\n".join(f"{r['id']} {r['name']} · {r['balance']}★ · пополнено {r['deposited']}★" for r in rows)
    await cq.message.answer(text or "Игроков нет.", reply_markup=admin_kb())
    await cq.answer()


@admin.callback_query(F.data == "adm:gift")
async def a_gift(cq: CallbackQuery, state: FSMContext):
    import games
    await state.set_state(A.gift)
    await cq.message.answer("Введите: ID_игрока id_подарка\nПример: 123456 plush_pepe\n\n" + ", ".join(games.GIFTS))
    await cq.answer()


@admin.message(A.gift)
async def a_gift_set(m: Message, state: FSMContext):
    import games
    p = (m.text or "").split()
    if len(p) != 2 or p[1] not in games.GIFTS or not p[0].isdigit():
        return await m.answer("Формат: ID id_подарка")
    try:
        with db.tx() as c:
            if not c.execute("SELECT 1 FROM users WHERE id=?", (int(p[0]),)).fetchone():
                raise db.GameError("Игрок не найден")
            db.add_gift(c, int(p[0]), p[1], games.GIFTS[p[1]][2])
            db.log(c, int(p[0]), "admin", "gift", games.GIFTS[p[1]][2], {"gift": p[1]})
    except db.GameError as e:
        return await m.answer(f"❌ {e}")
    await state.clear()
    await m.answer(f"✅ Подарок {p[1]} выдан игроку {p[0]}", reply_markup=admin_kb())
