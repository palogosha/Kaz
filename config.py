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

START_BALANCE = 1000   # приветственный бонус (виртуальные ★)
REF_BONUS = 500        # бонус обоим за приглашение
MIN_BET = 1
MAX_BET = 50000
DEFAULT_RTP = 94       # %
