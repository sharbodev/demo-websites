import os
import sys
from pathlib import Path

# Set before the bot is imported, so a real .env is never used by the tests
os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST"
os.environ["GEMINI_API_KEY"] = ""
os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_KEY"] = ""
os.environ["ADMIN_TELEGRAM_IDS"] = "999"
os.environ["TIMEZONE"] = "Asia/Bishkek"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
