import os
from dotenv import load_dotenv

load_dotenv()
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "S.env"))

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
PORT = int(os.getenv("PORT", "8000"))
DB_PATH = os.getenv("DB_PATH", "database.db")
DEV_USER_ID = os.getenv("DEV_USER_ID")  # только для локальной отладки

START_BALANCE = 1000   # приветственный бонус (виртуальные ★)
REF_BONUS = 500        # бонус обоим за приглашение
MIN_BET = 1
MAX_BET = 50000
DEFAULT_RTP = 94       # %
