import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _plans(raw: str) -> dict:
    """'30:99,60:179' -> {30: 99, 60: 179}"""
    out = {}
    for part in raw.split(","):
        if ":" in part:
            d, p = part.split(":", 1)
            out[int(d.strip())] = int(p.strip())
    return out


# ---- Telegram ----
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMINS = [int(x) for x in os.environ["ADMINS"].replace(",", " ").split()]

# ---- Payment bot's own DB (payments log) ----
MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ.get("DB_NAME", "PayBot")

# ---- Premium DB: the SAME DB/collection your Filter Bot + Stream Bot read ----
PREMIUM_DB_URL = os.environ.get("PREMIUM_DB_URL", MONGO_URL)
PREMIUM_DB_NAME = os.environ["PREMIUM_DB_NAME"]
PREMIUM_COLLECTION = os.environ["PREMIUM_COLLECTION"]
# Set True only if your existing expiry_time values are timezone-aware (UTC)
PREMIUM_TZ_AWARE = os.environ.get("PREMIUM_TZ_AWARE", "False").strip().lower() in ("true", "1", "yes")

# ---- UPI ----
UPI_ID = os.environ["UPI_ID"]
PAYEE_NAME = os.environ.get("PAYEE_NAME", "AskMovies")
REDIRECT_URL = os.environ["REDIRECT_URL"]      # public URL of pay.html, e.g. https://askmovies.online/pay.html
# Optional: let this bot serve pay.html itself (0 = off). Then point a domain/proxy at this port.
WEB_PORT = int(os.environ.get("WEB_PORT", "0"))

# ---- Plans: days:price ----
PLANS = _plans(os.environ.get("PLANS", "30:99,60:179,90:249,365:799"))
