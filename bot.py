"""
Standalone payment bot (manual approval) - Pyrogram 2.x + MongoDB (motor)

Writes premium into the same collection your Filter Bot / Stream Bot read:
    {"id": <user_id>, "expiry_time": <datetime>}

Features:
  - Plans + UPI "Pay" button (via https redirect page)
  - One pending request per user
  - Admin Approve / Reject (first click wins)
  - Approve extends existing premium instead of overwriting it
  - Expiry job that tells users when premium has ended
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from secrets import token_hex
from urllib.parse import urlencode, quote

from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, filters, enums, idle
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

import config as C

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("paybot")

app = Client("paybot", api_id=C.API_ID, api_hash=C.API_HASH, bot_token=C.BOT_TOKEN)

pays = None          # payments log (bot's own DB)
notices = None       # remembers which expiries the user was already told about
premium_col = None   # shared premium collection

HTML = enums.ParseMode.HTML

PREMIUM_TEXT = (
    "💎 <b>Premium Membership</b>\n\n"
    "✅ Ad-free direct links\n"
    "🚀 Server 2 (ultra fast / no buffering)\n"
    "⚡ No waiting, no shortener\n\n"
    "Choose a plan 👇"
)


# ---------------- time helpers ----------------
def _default_now():
    return datetime.now(timezone.utc) if C.PREMIUM_TZ_AWARE else datetime.now()


def _now_like(dt):
    """'Now' in the same style (naive/aware) as an existing expiry value."""
    return datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()


async def get_expiry(uid):
    doc = await premium_col.find_one({"id": int(uid)})
    exp = doc.get("expiry_time") if doc else None
    return exp if isinstance(exp, datetime) else None


async def extend_premium(uid: int, days: int) -> datetime:
    """Add days on top of the remaining time (or from now if expired / none)."""
    exp = await get_expiry(uid)
    if exp:
        now = _now_like(exp)
        base = exp if exp > now else now
    else:
        base = _default_now()
    new_exp = base + timedelta(days=days)
    await premium_col.update_one({"id": int(uid)}, {"$set": {"expiry_time": new_exp}}, upsert=True)
    return new_exp


# ---------------- keyboards / filters ----------------
def plan_kb():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"💎 {d} days — ₹{p}", callback_data=f"plan_{d}")]
         for d, p in sorted(C.PLANS.items())]
    )


async def _awaiting(_, __, m):
    return bool(m.from_user and await pays.find_one({"user_id": m.from_user.id, "status": "awaiting_ss"}))


async def _pending(_, __, m):
    return bool(m.from_user and await pays.find_one({"user_id": m.from_user.id, "status": "pending"}))


def _is_image(m):
    if m.photo:
        return True
    return bool(m.document and (m.document.mime_type or "").startswith("image/"))


awaiting = filters.create(_awaiting)
pending = filters.create(_pending)
image_msg = filters.create(lambda _, __, m: _is_image(m))


# ---------------- /start, /premium ----------------
@app.on_message(filters.command(["start", "premium"]) & filters.private)
async def premium_cmd(c, m):
    text = PREMIUM_TEXT
    exp = await get_expiry(m.from_user.id)
    if exp and exp > _now_like(exp):
        text = (f"✅ Your premium is active till <b>{exp:%d %b %Y}</b>.\n"
                "Buying again adds days on top of it.\n\n") + PREMIUM_TEXT
    await m.reply(text, reply_markup=plan_kb(), parse_mode=HTML)


@app.on_callback_query(filters.regex(r"^back_plans$"))
async def back_plans(c, q):
    await q.message.edit_text(PREMIUM_TEXT, reply_markup=plan_kb(), parse_mode=HTML)


# ---------------- plan selected ----------------
@app.on_callback_query(filters.regex(r"^plan_(\d+)$"))
async def choose_plan(c, q):
    days = int(q.matches[0].group(1))
    if days not in C.PLANS:
        return await q.answer("Invalid plan", show_alert=True)
    uid = q.from_user.id

    # one pending request per user
    if await pays.find_one({"user_id": uid, "status": "pending"}):
        return await q.answer(
            "⏳ You already have a payment waiting for admin approval. Please wait.",
            show_alert=True)

    await pays.delete_many({"user_id": uid, "status": "awaiting_ss"})
    amount = C.PLANS[days]
    ref = token_hex(3)
    await pays.insert_one({
        "_id": ref, "user_id": uid, "name": q.from_user.first_name,
        "days": days, "amount": amount,
        "status": "awaiting_ss", "created": datetime.utcnow(),
    })

    link = C.REDIRECT_URL + "?" + urlencode(
        {"pa": C.UPI_ID, "pn": C.PAYEE_NAME, "am": amount, "tn": f"Ref {ref}"},
        quote_via=quote)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"💸 Pay ₹{amount}", url=link)],
        [InlineKeyboardButton("⬅️ Change plan", callback_data="back_plans")],
    ])
    await q.message.edit_text(
        f"💎 <b>{days} days — ₹{amount}</b>\n\n"
        f"UPI ID: <code>{C.UPI_ID}</code>\n"
        f"Ref: <code>{ref}</code>\n\n"
        "1️⃣ Tap <b>Pay</b> (or pay manually to the UPI ID)\n"
        "2️⃣ Send the payment screenshot here",
        reply_markup=kb, parse_mode=HTML)
    await q.answer()


# ---------------- screenshot received ----------------
@app.on_message(filters.private & image_msg & awaiting)
async def got_screenshot(c, m):
    pay = await pays.find_one_and_update(
        {"user_id": m.from_user.id, "status": "awaiting_ss"},
        {"$set": {"status": "pending", "submitted": datetime.utcnow()}})
    if not pay:
        return
    await m.reply("✅ Screenshot received. The admin will verify your payment "
                  "shortly and you'll get a message here.")

    caption = (
        "💰 <b>New premium payment</b>\n\n"
        f"👤 {m.from_user.mention(style=HTML)}\n"
        f"🆔 <code>{m.from_user.id}</code>\n"
        f"📦 {pay['days']} days — ₹{pay['amount']}\n"
        f"🧾 Ref: <code>{pay['_id']}</code>")
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"pay_ok_{pay['_id']}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"pay_no_{pay['_id']}"),
    ]])
    for admin in C.ADMINS:
        try:
            await m.copy(admin, caption=caption, reply_markup=kb, parse_mode=HTML)
        except Exception as e:
            log.error("admin notify failed (%s): %s", admin, e)


@app.on_message(filters.private & image_msg & pending)
async def already_pending(c, m):
    await m.reply("⏳ Your payment is already waiting for approval. Please wait.")


# ---------------- admin approve / reject ----------------
@app.on_callback_query(filters.regex(r"^pay_(ok|no)_(\w+)$"))
async def decide(c, q):
    if q.from_user.id not in C.ADMINS:
        return await q.answer("Not allowed", show_alert=True)

    action, ref = q.matches[0].group(1), q.matches[0].group(2)
    status = "approved" if action == "ok" else "rejected"

    # atomic: only the first click wins
    pay = await pays.find_one_and_update(
        {"_id": ref, "status": "pending"},
        {"$set": {"status": status, "by": q.from_user.id, "decided": datetime.utcnow()}})
    if not pay:
        return await q.answer("Already handled", show_alert=True)

    tag = "✅ Approved" if status == "approved" else "❌ Rejected"
    try:
        if status == "approved":
            new_exp = await extend_premium(pay["user_id"], pay["days"])
            await pays.update_one({"_id": ref}, {"$set": {"new_expiry": new_exp}})
            await c.send_message(
                pay["user_id"],
                f"✅ Premium activated!\nValid till: <b>{new_exp:%d %b %Y}</b>",
                parse_mode=HTML)
        else:
            await c.send_message(
                pay["user_id"],
                "❌ Your payment could not be verified. If you have paid, please "
                "contact the owner with your UTR / transaction ID.\n"
                "You can try again with /premium")
    except Exception as e:
        log.error("approve/notify error for %s: %s", ref, e)

    try:
        await q.message.edit_caption(
            (q.message.caption or "") + f"\n\n{tag} by {q.from_user.first_name}",
            parse_mode=enums.ParseMode.DISABLED)
    except Exception:
        pass
    await q.answer(tag)


# ---------------- expiry job ----------------
async def expiry_loop(every=600):
    """Tells users when premium ended (once per expiry) and cleans stale requests.
    Streaming access itself already stops by itself: the other bots check expiry_time."""
    while True:
        try:
            now_n = datetime.now()
            async for d in premium_col.find(
                    {"expiry_time": {"$gte": now_n - timedelta(days=1), "$lte": now_n}}):
                exp, uid = d.get("expiry_time"), d.get("id")
                if not isinstance(exp, datetime) or uid is None or exp > _now_like(exp):
                    continue
                note = await notices.find_one({"_id": uid})
                if note and note.get("expiry_time") == exp:
                    continue
                try:
                    await app.send_message(
                        uid, "⌛ Your premium has expired. Use /premium to renew.")
                except Exception:
                    pass
                await notices.update_one({"_id": uid}, {"$set": {"expiry_time": exp}}, upsert=True)

            await pays.delete_many(
                {"status": "awaiting_ss",
                 "created": {"$lte": datetime.utcnow() - timedelta(hours=1)}})
        except Exception as e:
            log.error("expiry_loop error: %s", e)
        await asyncio.sleep(every)


# ---------------- optional built-in server for pay.html ----------------
async def start_web():
    from aiohttp import web
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pay.html")

    async def pay_page(_):
        return web.FileResponse(path)

    web_app = web.Application()
    web_app.router.add_get("/pay", pay_page)
    web_app.router.add_get("/pay.html", pay_page)
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", C.WEB_PORT).start()
    log.info("pay page served on port %s", C.WEB_PORT)


# ---------------- main ----------------
async def main():
    global pays, notices, premium_col
    own = AsyncIOMotorClient(C.MONGO_URL)[C.DB_NAME]
    pays, notices = own.payments, own.expiry_notices
    premium_col = AsyncIOMotorClient(C.PREMIUM_DB_URL)[C.PREMIUM_DB_NAME][C.PREMIUM_COLLECTION]

    await app.start()
    asyncio.create_task(expiry_loop())
    if C.WEB_PORT:
        await start_web()
    log.info("Payment bot started")
    await idle()
    await app.stop()


if __name__ == "__main__":
    asyncio.run(main())
    
