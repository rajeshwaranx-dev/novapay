import json
import os
import re

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))

# ---- Telegram ----
# ---- Telegram ----
API_ID = int(os.environ.get("API_ID", "36628798"))
API_HASH = os.environ.get("API_HASH", "8aadda53b69b4182b02bfedecd8a67f7")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "8154343619:AAEPrL_0pI6dAv1kWon0FGHBSOoajYrYM18")
ADMINS = [int(x) for x in os.environ.get("ADMINS", "5371238852").replace(",", " ").split()]

# ---- Payment bot's own DB (payments log) ----
MONGO_URL = os.environ.get("MONGO_URL", "mongodb+srv://novasub:novasubx@cluster0.puacykp.mongodb.net/")
DB_NAME = os.environ.get("DB_NAME", "PayBot")
FILTER_DB_URL = os.environ.get("FILTER_DB_URL", "mongodb+srv://rajesh1162005_db_user:novafilter@cluster0.zyooqel.mongodb.net/
STORE_DB_URL = os.environ.get("STORE_DB_URL", "mongodb+srv://bharath:bharathx@cluster0.7zcyu4q.mongodb.net/?appName=Cluster0"
# ---- UPI ----
UPI_ID = os.environ.get("UPI_ID", "0sja8whuwhwh@slc")
PAYEE_NAME = os.environ.get("PAYEE_NAME", "AskMovies")
REDIRECT_URL = os.environ.get("REDIRECT_URL", "https://novapayments.vercel.app/")
# ---- Stats: "today" / "this month" are counted in this timezone ----
TIMEZONE = os.environ.get("TIMEZONE", "Asia/Kolkata")


def _load_products() -> dict:
    """products.json -> one entry per bot you sell premium for."""
    path = os.environ.get("PRODUCTS_FILE", os.path.join(HERE, "products.json"))
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    out = {}
    for key, v in raw.items():
        k = key.lower()
        if not re.fullmatch(r"[a-z0-9]{1,12}", k):
            raise ValueError(f"product key '{key}' must be 1-12 letters/digits")
        out[k] = {
            "title": v.get("title", k),
            "benefits": v.get("benefits") or ["✅ Premium access"],
            "plans": {int(d): int(p) for d, p in v["plans"].items()},
            # DB url comes from .env: FILTER_DB_URL / STREAM_DB_URL / STORE_DB_URL (falls back to MONGO_URL)
            "db_url": os.environ.get(f"{k.upper()}_DB_URL") or MONGO_URL,
            "db_name": v["db_name"],
            "collection": v["collection"],
            "user_field": v.get("user_field", "id"),
            "expiry_field": v.get("expiry_field", "expiry_time"),
            "tz_aware": bool(v.get("tz_aware", False)),
            # "datetime" = Mongo datetime, "epoch" = unix seconds (e.g. time.time())
            "expiry_type": v.get("expiry_type", "datetime"),
            # set false if that bot already tells users when premium expires
            "notify_expiry": bool(v.get("notify_expiry", True)),
        }
        if out[k]["expiry_type"] not in ("datetime", "epoch"):
            raise ValueError(f"{k}: expiry_type must be 'datetime' or 'epoch'")
    if not out:
        raise ValueError("products.json is empty")
    return out


PRODUCTS = _load_products()
