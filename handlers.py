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
        [InlineKeyboardButton(text="🎁 Открыть ScreamGift", web_app=WebAppInfo(url=config.WEBAPP_URL))]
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
    text = f"Привет, {m.from_user.first_name}! 👋\n\nДобро пожаловать в ScreamGift! Кейсы с NFT-подарками, Пинбол, Плинко, Мины, Краш, Апгрейдер и Коинфлип. Баланс в звёздах ★ и GRAM, пополнение и вывод — в разделе «Кошелёк»."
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
    profile = State()
    bcast = State()
    cfg = State()


def admin_kb():
    b = lambda t, d: InlineKeyboardButton(text=t, callback_data=d)
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("📊 Статистика", "adm:stats"), b("📜 Логи", "adm:logs")],
        [b("📤 Выводы", "adm:wd"), b("📥 Пополнения", "adm:deps")],
        [b("💰 Баланс игрока", "adm:give"), b("👥 Игроки", "adm:players")],
        [b("🎁 Выдать подарок", "adm:gift"), b("🎟 Создать промокод", "adm:promo")],
        [b("🔍 Профиль игрока", "adm:profile"), b("📈 Отчёт за 24 ч", "adm:report")],
        [b("🎛 Шансы и RTP", "adm:cfg"), b("📣 Рассылка", "adm:bcast")],
        [b("🧹 Обнулить всех", "adm:reset")],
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


@admin.callback_query(F.data == "adm:reset")
async def a_reset(cq: CallbackQuery):
    s = db.stats()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, обнулить всех", callback_data="adm:reset_yes"),
        InlineKeyboardButton(text="Отмена", callback_data="adm:reset_no"),
    ]])
    await cq.message.answer(
        f"⚠️ Это обнулит баланс ВСЕХ игроков ({s['users']} чел., сейчас на руках {s['balances']} ★), "
        "удалит все подарки из инвентарей и лоты с маркета, закроет текущие игры и ставки. "
        "Отменить нельзя. Продолжить?", reply_markup=kb)
    await cq.answer()


@admin.callback_query(F.data == "adm:reset_no")
async def a_reset_no(cq: CallbackQuery):
    await cq.message.edit_text("Отменено.")
    await cq.answer()


@admin.callback_query(F.data == "adm:reset_yes")
async def a_reset_yes(cq: CallbackQuery):
    r = db.reset_demo()
    await cq.message.edit_text(
        f"✅ Готово.\nИгроков с балансом: {r['players_with_balance']}, снято: {r['stars_removed']} ★\n"
        f"Подарков удалено: {r['gifts_removed']} (на {r['gifts_value']} ★)\n"
        f"Лотов маркета удалено: {r['market_lots_removed']}")
    await cq.answer()


# ---------------- профиль игрока + бан ----------------
def _dt(ts):
    import datetime as dt
    return dt.datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M") if ts else "—"


def profile_text(p):
    pnl = p["bets"] - p["wins"]  # + = заведение в плюсе
    w = p["wager"]
    last = "\n".join(f"  {_dt(r['ts'])} {r['type']}/{r['game']}: {r['amount']}" for r in p["last"]) or "  —"
    return (f"👤 {p['name']} [{p['id']}]{' 🚫 ЗАБЛОКИРОВАН' if p['banned'] else ''}\n"
            f"Регистрация: {_dt(p['created_at'])}\nБыл онлайн: {_dt(p['last_seen'])}\n\n"
            f"💰 Баланс: {p['balance']} ★\n🎁 Подарков: {p['gifts_n']} на {p['gifts_value']} ★\n"
            f"📥 Пополнено: {p['deposited']} ★ · 📤 выведено: {p['withdrawn']} ★\n"
            f"🎲 Раундов: {p['rounds']} · оборот {p['bets']} ★ · выигрыши {p['wins']} ★\n"
            f"📊 Результат для заведения: {pnl:+d} ★\n"
            f"🔁 Отыгрыш до вывода: {w['have']}/{w['need']} ★\n"
            f"👥 Приглашено: {p['refs']}" + (f" · пришёл от {p['referred_by']}" if p["referred_by"] else "") +
            f"\n\nПоследние события:\n{last}")


def profile_kb(p):
    b = lambda t, d: InlineKeyboardButton(text=t, callback_data=d)
    ban = b("✅ Разблокировать", f"adm:unban:{p['id']}") if p["banned"] else b("🚫 Заблокировать", f"adm:ban:{p['id']}")
    return InlineKeyboardMarkup(inline_keyboard=[[ban], [b("⬅️ В админку", "adm:menu")]])


@admin.callback_query(F.data == "adm:menu")
async def a_menu(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    await cq.message.answer("Админ-панель", reply_markup=admin_kb())
    await cq.answer()


@admin.callback_query(F.data == "adm:profile")
async def a_profile(cq: CallbackQuery, state: FSMContext):
    await state.set_state(A.profile)
    await cq.message.answer("Введите ID игрока (число):")
    await cq.answer()


@admin.message(A.profile)
async def a_profile_show(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    p = db.player_profile(int(t)) if t.isdigit() else None
    if not p:
        return await m.answer("Игрок не найден. Введите ID ещё раз или /admin для выхода.")
    await state.clear()
    await m.answer(profile_text(p), reply_markup=profile_kb(p))


@admin.callback_query(F.data.regexp(r"^adm:(ban|unban):\d+$"))
async def a_ban(cq: CallbackQuery):
    _, act, uid = cq.data.split(":")
    uid = int(uid)
    if uid == config.ADMIN_ID:
        return await cq.answer("Себя блокировать нельзя", show_alert=True)
    try:
        db.set_banned(uid, act == "ban")
    except db.GameError as e:
        return await cq.answer(str(e), show_alert=True)
    p = db.player_profile(uid)
    await cq.message.edit_text(profile_text(p), reply_markup=profile_kb(p))
    await cq.answer("Заблокирован" if act == "ban" else "Разблокирован")


# ---------------- отчёт за сутки ----------------
@admin.callback_query(F.data == "adm:report")
async def a_report(cq: CallbackQuery):
    r = db.report(24)
    lines = []
    tb = tw = 0
    for g in r["games"]:
        tb += g["bets"]; tw += g["wins"]
        lines.append(f"• {g['game']}: {g['rounds']} раунд., ставки {g['bets']}, выплаты {g['wins']}, "
                     f"итог {g['bets'] - g['wins']:+d} ★")
    top = "\n".join(f"  {i}. {t['name'] or t['user_id']} [{t['user_id']}] — {t['s']} ★"
                    for i, t in enumerate(r["top"], 1)) or "  —"
    await cq.message.answer(
        "📈 Отчёт за 24 часа\n"
        f"Новых игроков: {r['new_users']} · играли: {r['active']}\n"
        f"Пополнений: {r['deposits_n']} на {r['deposits']} ★ · выплачено: {r['withdrawn']} ★\n\n"
        + ("\n".join(lines) if lines else "Игр не было.") +
        f"\n\nИтого: ставки {tb}, выплаты {tw}, прибыль {tb - tw:+d} ★"
        + (f" (RTP {tw / tb * 100:.1f}%)" if tb else "") +
        f"\n\n🏆 Топ по обороту:\n{top}", reply_markup=admin_kb())
    await cq.answer()


# ---------------- рассылка ----------------
@admin.callback_query(F.data == "adm:bcast")
async def a_bcast(cq: CallbackQuery, state: FSMContext):
    await state.set_state(A.bcast)
    await cq.message.answer("Отправьте текст рассылки одним сообщением. Получат все незаблокированные игроки. "
                            "/admin — отмена.")
    await cq.answer()


@admin.message(A.bcast)
async def a_bcast_preview(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("Нужен обычный текст.")
    await state.update_data(text=m.text)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"✅ Отправить ({len(db.all_user_ids())})", callback_data="adm:bcast_yes"),
        InlineKeyboardButton(text="Отмена", callback_data="adm:menu"),
    ]])
    await m.answer("Предпросмотр:\n\n" + m.text, reply_markup=kb)


@admin.callback_query(F.data == "adm:bcast_yes")
async def a_bcast_send(cq: CallbackQuery, state: FSMContext, bot: Bot):
    import asyncio
    text = (await state.get_data()).get("text")
    await state.clear()
    if not text:
        return await cq.answer("Нет текста, начните заново", show_alert=True)
    await cq.message.edit_text("Рассылка запущена…")
    ok = fail = 0
    for uid in db.all_user_ids():
        try:
            await bot.send_message(uid, text, reply_markup=play_kb())
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)  # ~20 сообщений/с, в рамках лимитов Telegram
    await cq.message.answer(f"📣 Готово: доставлено {ok}, не доставлено {fail} (заблокировали бота).", reply_markup=admin_kb())
    await cq.answer()


# ---------------- управление шансами и RTP ----------------
# Настройки глобальные: действуют на всех игроков одинаково, шансы и RTP в приложении пересчитываются сами.
CFG_PROMPTS = {
    "rtp": ("RTP игр, % (50–99). Пример: 80", "rtp"),
    "mult": ("Множитель цен кейсов (0.5–3). Пример: 1.2", "case_mult"),
    "top": ("Шансы трёх самых дорогих подарков, % — от самого дорогого вниз (каждый 0.05–5). Пример: 0.4 0.6 0.9", "case_top"),
    "cheap": ("Суммарная доля самых дешёвых подарков в кейсе, % (30–80). Пример: 55", "case_cheap"),
}


def cfg_kb():
    b = lambda t, d: InlineKeyboardButton(text=t, callback_data=d)
    return InlineKeyboardMarkup(inline_keyboard=[
        [b("🎲 RTP игр", "adm:cfgset:rtp"), b("💲 Цены кейсов", "adm:cfgset:mult")],
        [b("💎 Шансы топ-3", "adm:cfgset:top"), b("🪙 Доля дешёвых", "adm:cfgset:cheap")],
        [b("↩️ Сбросить к умолчанию", "adm:cfgreset"), b("⬅️ В админку", "adm:menu")],
    ])


@admin.callback_query(F.data == "adm:cfg")
async def a_cfg(cq: CallbackQuery, state: FSMContext):
    import games
    await state.clear()
    await cq.message.answer("🎛 Шансы и RTP\n\n" + games.settings_summary() +
                            "\n\nИзменения действуют сразу для всех. В приложении шансы и RTP кейсов "
                            "показываются игрокам автоматически, поэтому они всегда соответствуют реальным.",
                            reply_markup=cfg_kb())
    await cq.answer()


@admin.callback_query(F.data.regexp(r"^adm:cfgset:(rtp|mult|top|cheap)$"))
async def a_cfg_ask(cq: CallbackQuery, state: FSMContext):
    key = cq.data.split(":")[2]
    await state.set_state(A.cfg)
    await state.update_data(param=CFG_PROMPTS[key][1])
    await cq.message.answer(CFG_PROMPTS[key][0] + "\n(/admin — отмена)")
    await cq.answer()


@admin.message(A.cfg)
async def a_cfg_set(m: Message, state: FSMContext):
    import games
    param = (await state.get_data()).get("param")
    parts = (m.text or "").replace(",", ".").split()
    try:
        value = parts if param == "case_top" else parts[0]
        done = games.set_param(param, value)
    except (ValueError, IndexError):
        return await m.answer("Не понял число. Попробуйте ещё раз или /admin для отмены.")
    except db.GameError as e:
        return await m.answer(f"❌ {e}")
    await state.clear()
    await m.answer(f"✅ {done}\n\n" + games.settings_summary(), reply_markup=cfg_kb())


@admin.callback_query(F.data == "adm:cfgreset")
async def a_cfg_reset(cq: CallbackQuery):
    import games
    done = games.set_param("reset", None)
    await cq.message.answer(f"✅ {done}\n\n" + games.settings_summary(), reply_markup=cfg_kb())
    await cq.answer()
