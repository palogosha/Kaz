import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
WEBAPP_URL = (os.getenv("WEBAPP_URL") or os.getenv("APP_URL") or os.getenv("DOMAIN") or os.getenv("PUBLIC_BASE_URL") or "").strip()
if WEBAPP_URL and not WEBAPP_URL.startswith("http"):
    WEBAPP_URL = "https://" + WEBAPP_URL
PORT = int(os.getenv("PORT", "8000"))
# На bothost база должна лежать в постоянной папке (иначе сбросится при пересборке)
DATA_DIR = os.getenv("DATA_DIR", "")
DB_PATH = os.getenv("DB_PATH") or (os.path.join(DATA_DIR, "database.db") if DATA_DIR else "database.db")
if os.path.dirname(DB_PATH):
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
DEV_USER_ID = os.getenv("DEV_USER_ID")  # только для локальной отладки

APP_NAME = "ScreamGift"

# ---------- игра ----------
# Единый ПУБЛИЧНЫЙ возврат игроку (RTP). Один для всех игр и всех игроков, не меняется
# админом и не зависит от игрока. Показывается в приложении (/api/me -> rtp).
RTP = min(0.99, max(0.5, float(os.getenv("RTP", "0.80"))))
START_BALANCE = int(os.getenv("START_BALANCE", "0"))   # бонусы выключены: иначе их можно вывести
REF_BONUS = int(os.getenv("REF_BONUS", "0"))
MIN_BET = 1
MAX_BET = 50000

# ---------- кошелёк ----------
# Единица баланса — звезда ★. 1 Telegram Star, оплаченная в боте = 1 ★ на балансе.
# GRAM (бывший Toncoin) — нативная монета сети TON. Пополнение: перевод на TON_WALLET с комментарием vg<ID>.
TON_WALLET = os.getenv("TON_WALLET", "").strip()          # адрес приёма GRAM (UQ…/EQ…)
TONCENTER_URL = os.getenv("TONCENTER_URL", "https://toncenter.com/api/v2")
TONCENTER_KEY = os.getenv("TONCENTER_KEY", "")           # необязательно, но с ключом нет лимитов
STAR_USD = float(os.getenv("STAR_USD", "0.01875"))       # цена 1 ★ в $ (курс, по которому считаются GRAM-эквиваленты)
GRAM_USD_FALLBACK = float(os.getenv("GRAM_USD_FALLBACK", "1.2"))  # если API курса недоступен

MIN_DEPOSIT_STARS = int(os.getenv("MIN_DEPOSIT_STARS", "50"))
MAX_DEPOSIT_STARS = 100000
MIN_DEPOSIT_GRAM = float(os.getenv("MIN_DEPOSIT_GRAM", "0.5"))
MIN_WITHDRAW = int(os.getenv("MIN_WITHDRAW", "500"))     # в ★
WITHDRAW_FEE_PCT = float(os.getenv("WITHDRAW_FEE_PCT", "0"))
WAGER_X = float(os.getenv("WAGER_X", "1"))               # оборот не меньше N× от суммы пополнений перед выводом

# Одноразовый сброс балансов и подарков при первом запуске (после демо-режима).
# Выполняется один раз (флаг хранится в базе). Чтобы отключить: RESET_DEMO_ON_START=0
RESET_DEMO_ON_START = os.getenv("RESET_DEMO_ON_START", "1") != "0"
