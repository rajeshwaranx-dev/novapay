"""
Payment bot (manual approval) - Pyrogram 2.x + MongoDB (motor)

One payment bot for several bots. Each bot is a "product" in products.json with
its own plans, prices and premium collection ({"id": user_id, "expiry_time": datetime}).

Entry links from your bots:
    https://t.me/<PayBot>?start=filter      (key = name in products.json)

Features:
  - Plans + UPI payment page link per product
  - One pending request per user
  - Admin Approve / Reject (first click wins)
  - Approve extends existing premium instead of overwriting it
  - Expiry job: tells users when their premium ended
  - /stats for admins (today / month / all time, split by product)
"""
import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone
from secrets import token_hex
from urllib.parse import urlencode, quote
from zoneinfo import ZoneInfo

from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, filters, enums, idle
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

import config as C

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("paybot")

app = Client("paybot", api_id=C.API_ID, api_hash=C.API_HASH, bot_token=C.BOT_TOKEN, in_memory=True)

pays = None        # payments log
notices = None     # which expiries a user was already told about
sessions = None    # which product a user is looking at
prem = {}          # product key -> premium collection
_clients = {}      # db url -> shared client

HTML = enums.ParseMode.HTML
PICK_TEXT = "💎 <b>Premium</b>\n\nWhich bot do you want premium for? 👇"


# ---------------- products ----------------
def title(key):
    return C.PRODUCTS[key]["title"]


def premium_text(key):
    return (f"💎 <b>Premium Membership — {title(key)}</b>\n\n"
            + "\n".join(C.PRODUCTS[key]["benefits"])
            + "\n\nChoose a plan 👇")


def product_kb():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"🤖 {P['title']}", callback_data=f"prod_{k}")]
         for k, P in C.PRODUCTS.items()])


def plan_kb(key):
    rows = [[InlineKeyboardButton(f"💎 {d} days — ₹{p}", callback_data=f"plan_{key}_{d}")]
            for d, p in sorted(C.PRODUCTS[key]["plans"].items())]
    if len(C.PRODUCTS) > 1:
        rows.append([InlineKeyboardButton("🔄 Change bot", callback_data="products")])
    return InlineKeyboardMarkup(rows)


async def set_product(uid, key):
    await sessions.update_one({"_id": uid}, {"$set": {"product": key}}, upsert=True)


async def get_product(uid):
    if len(C.PRODUCTS) == 1:
        return next(iter(C.PRODUCTS))
    doc = await sessions.find_one({"_id": uid})
    key = doc.get("product") if doc else None
    return key if key in C.PRODUCTS else None


# ---------------- premium helpers ----------------
def _default_now(key):
    P = C.PRODUCTS[key]
    return datetime.now(timezone.utc) if (P["tz_aware"] and P["expiry_type"] == "datetime") else datetime.now()


def _now_like(dt):
    """'Now' in the same style (naive/aware) as an existing expiry value."""
    return datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()


def _to_dt(P, val):
    """DB value -> datetime (None if missing). Supports datetime or epoch seconds."""
    if P["expiry_type"] == "epoch":
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return datetime.fromtimestamp(float(val))
        return None
    return val if isinstance(val, datetime) else None


def _db_val(P, dt):
    """datetime -> value stored / compared in the DB."""
    return dt.timestamp() if P["expiry_type"] == "epoch" else dt


async def get_expiry(key, uid):
    P = C.PRODUCTS[key]
    doc = await prem[key].find_one({P["user_field"]: int(uid)})
    return _to_dt(P, doc.get(P["expiry_field"])) if doc else None


async def extend_premium(key, uid, days):
    """Add days on top of the remaining time (or from now if expired / none)."""
    P = C.PRODUCTS[key]
    exp = await get_expiry(key, uid)
    if exp:
        now = _now_like(exp)
        base = exp if exp > now else now
    else:
        base = _default_now(key)
    new_exp = base + timedelta(days=days)
    await prem[key].update_one(
        {P["user_field"]: int(uid)}, {"$set": {P["expiry_field"]: _db_val(P, new_exp)}}, upsert=True)
    return new_exp


async def plans_text(key, uid):
    text = premium_text(key)
    exp = await get_expiry(key, uid)
    if exp and exp > _now_like(exp):
        text = (f"✅ Your premium is active till <b>{exp:%d %b %Y}</b>.\n"
                "Buying again adds days on top of it.\n\n") + text
    return text


# ---------------- filters ----------------
async def _awaiting(_, __, m):
    return bool(m.from_user and await pays.find_one(
        {"user_id": m.from_user.id, "status": {"$in": ["created", "awaiting_ss"]}}))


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
    uid = m.from_user.id
    key = None
    if len(m.command) > 1 and m.command[1].lower() in C.PRODUCTS:   # deep link from a bot
        key = m.command[1].lower()
        await set_product(uid, key)
    else:
        key = await get_product(uid)
    if not key:
        return await m.reply(PICK_TEXT, reply_markup=product_kb(), parse_mode=HTML)
    await m.reply(await plans_text(key, uid), reply_markup=plan_kb(key), parse_mode=HTML)


@app.on_callback_query(filters.regex(r"^products$"))
async def show_products(c, q):
    await q.message.edit_text(PICK_TEXT, reply_markup=product_kb(), parse_mode=HTML)
    await q.answer()


@app.on_callback_query(filters.regex(r"^(?:prod|back)_([a-z0-9]+)$"))
async def show_plans(c, q):
    key = q.matches[0].group(1)
    if key not in C.PRODUCTS:
        return await q.answer("Invalid option", show_alert=True)
    await set_product(q.from_user.id, key)
    await q.message.edit_text(await plans_text(key, q.from_user.id),
                              reply_markup=plan_kb(key), parse_mode=HTML)
    await q.answer()


# ---------------- order screens ----------------
def order_view(pay):
    """Order details screen: Pay button + Send Payment Screenshot button."""
    key, days, amount, ref = pay["product"], pay["days"], pay["amount"], pay["_id"]
    bot_name = app.me.username if getattr(app, "me", None) else ""
    link = C.REDIRECT_URL + "?" + urlencode(
        {"order": ref, "amount": amount, "name": title(key), "duration": days, "bot": bot_name},
        quote_via=quote)
    text = (
        "🛍 <b>Your Order Details</b>\n\n"
        f"📦 Bot: <b>{title(key)}</b>\n"
        f"⏰ Duration: <b>{days} days</b>\n"
        f"💵 Amount: <b>₹{amount}</b>\n"
        f"🏷 Order ID: <code>{ref}</code>\n\n"
        f"UPI ID: <code>{C.UPI_ID}</code>\n\n"
        f"1️⃣ Tap <b>Pay</b> and pay exactly ₹{amount}\n"
        "2️⃣ Then tap <b>Send Payment Screenshot</b>")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"💸 Pay ₹{amount}", url=link)],
        [InlineKeyboardButton("📸 Send Payment Screenshot", callback_data=f"ss_{ref}")],
        [InlineKeyboardButton("⬅️ Change plan", callback_data=f"back_{key}")],
    ])
    return text, kb


def screenshot_view(pay):
    """'Ready to send payment screenshot?' screen."""
    ref, amount = pay["_id"], pay["amount"]
    text = (
        "📸 <b>Ready to Send Payment Screenshot?</b>\n\n"
        f"🏷 Order ID: <code>{ref}</code>\n"
        f"💵 Amount: <b>₹{amount}</b>\n"
        f"📦 Plan: {title(pay['product'])} — {pay['days']} days\n\n"
        "📤 <b>Next step:</b> Send your payment screenshot as a <b>new message</b>\n\n"
        "✅ <b>Screenshot checklist:</b>\n"
        f"• Transaction amount: ₹{amount}\n"
        f"• Order ID in the payment note: {ref}\n"
        "• Payment status: Success / Completed\n"
        "• Date and time visible\n"
        "• Clear and readable image\n\n"
        "📝 <b>How to send:</b>\n"
        "1️⃣ Take a clear screenshot of the payment confirmation\n"
        "2️⃣ Send it as a new photo message (not a reply)\n"
        "3️⃣ Wait for admin approval\n\n"
        "⏳ Waiting for your payment screenshot…")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ Back to Order", callback_data=f"order_{ref}")],
        [InlineKeyboardButton("🚫 Cancel Order", callback_data=f"cancel_{ref}")],
    ])
    return text, kb


# ---------------- plan selected ----------------
@app.on_callback_query(filters.regex(r"^plan_([a-z0-9]+)_(\d+)$"))
async def choose_plan(c, q):
    key, days = q.matches[0].group(1), int(q.matches[0].group(2))
    if key not in C.PRODUCTS or days not in C.PRODUCTS[key]["plans"]:
        return await q.answer("Invalid plan", show_alert=True)
    uid = q.from_user.id

    # one pending request per user
    if await pays.find_one({"user_id": uid, "status": "pending"}):
        return await q.answer(
            "⏳ You already have a payment waiting for admin approval. Please wait.",
            show_alert=True)

    await pays.delete_many({"user_id": uid, "status": {"$in": ["created", "awaiting_ss"]}})
    pay = {
        "_id": token_hex(3), "user_id": uid, "name": q.from_user.first_name,
        "product": key, "days": days, "amount": C.PRODUCTS[key]["plans"][days],
        "status": "created", "created": datetime.utcnow(),
    }
    await pays.insert_one(pay)
    text, kb = order_view(pay)
    await q.message.edit_text(text, reply_markup=kb, parse_mode=HTML)
    await pays.update_one({"_id": pay["_id"]}, {"$set": {"msg_id": q.message.id}})
    await q.answer()


async def _my_open_order(q, ref):
    """The user's own order that has not been submitted yet (or None, after telling the user)."""
    pay = await pays.find_one(
        {"_id": ref, "user_id": q.from_user.id, "status": {"$in": ["created", "awaiting_ss"]}})
    if not pay:
        await q.answer("This order has expired or was already submitted. Use /premium to start again.",
                       show_alert=True)
    return pay


# "Send Payment Screenshot" button -> instructions screen
@app.on_callback_query(filters.regex(r"^ss_([a-f0-9]+)$"))
async def ask_screenshot(c, q):
    pay = await _my_open_order(q, q.matches[0].group(1))
    if not pay:
        return
    await pays.update_one({"_id": pay["_id"]}, {"$set": {"status": "awaiting_ss"}})
    text, kb = screenshot_view(pay)
    await q.message.edit_text(text, reply_markup=kb, parse_mode=HTML)
    await q.answer()


# back from the instructions screen to the order screen
@app.on_callback_query(filters.regex(r"^order_([a-f0-9]+)$"))
async def back_to_order(c, q):
    pay = await _my_open_order(q, q.matches[0].group(1))
    if not pay:
        return
    await pays.update_one({"_id": pay["_id"]}, {"$set": {"status": "created"}})
    text, kb = order_view(pay)
    await q.message.edit_text(text, reply_markup=kb, parse_mode=HTML)
    await q.answer()


@app.on_callback_query(filters.regex(r"^cancel_([a-f0-9]+)$"))
async def cancel_order(c, q):
    pay = await _my_open_order(q, q.matches[0].group(1))
    if not pay:
        return
    await pays.delete_one({"_id": pay["_id"]})
    await q.message.edit_text("🚫 Order cancelled.\n\nUse /premium to start again.")
    await q.answer("Order cancelled")


# ---------------- screenshot received ----------------
@app.on_message(filters.private & image_msg & awaiting)
async def got_screenshot(c, m):
    pay = await pays.find_one_and_update(
        {"user_id": m.from_user.id, "status": {"$in": ["created", "awaiting_ss"]}},
        {"$set": {"status": "pending", "submitted": datetime.utcnow()}})
    if not pay:
        return
    await m.reply("✅ Screenshot received. The admin will verify your payment "
                  "shortly and you'll get a message here.")

    # remove the old buttons (Cancel etc.) from the order message
    if pay.get("msg_id"):
        try:
            await c.edit_message_text(
                m.chat.id, pay["msg_id"],
                f"✅ Screenshot received for order <code>{pay['_id']}</code>.\n"
                "Waiting for admin approval…", parse_mode=HTML)
        except Exception:
            pass

    caption = (
        "💰 <b>New premium payment</b>\n\n"
        f"🤖 {title(pay['product'])}\n"
        f"👤 {m.from_user.mention(style=HTML)}\n"
        f"🆔 <code>{m.from_user.id}</code>\n"
        f"📦 {pay['days']} days — ₹{pay['amount']}\n"
        f"🧾 Ref: <code>{pay['_id']}</code>")
    note = (m.caption or "").strip()[:200]
    if note:
        caption += f"\n📝 Note: {html.escape(note)}"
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


# screenshot sent without choosing a plan first
@app.on_message(filters.private & image_msg & ~awaiting & ~pending & ~filters.user(C.ADMINS))
async def photo_outside_flow(c, m):
    await m.reply(
        "ℹ️ Choose a plan with /premium first.\n"
        "Then pay and send your payment screenshot here.",
        parse_mode=HTML)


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

    new_exp = None
    if status == "approved":
        # save the premium FIRST; if that fails, put the payment back to pending and tell the admin
        try:
            new_exp = await extend_premium(pay["product"], pay["user_id"], pay["days"])
            await pays.update_one({"_id": ref}, {"$set": {"new_expiry": new_exp}})
        except Exception as e:
            log.error("could not save premium for %s: %s", ref, e)
            await pays.update_one({"_id": ref}, {"$set": {"status": "pending"}})
            return await q.answer(
                "⚠️ Premium NOT saved. The payment is still pending, so fix the problem "
                "and approve again.\n\n" + str(e)[:120], show_alert=True)

    try:
        if status == "approved":
            await c.send_message(
                pay["user_id"],
                f"✅ <b>{title(pay['product'])}</b> premium activated!\n"
                f"Valid till: <b>{new_exp:%d %b %Y}</b>",
                parse_mode=HTML)
        else:
            await c.send_message(
                pay["user_id"],
                "❌ Your payment could not be verified. If you have paid, please "
                "contact the owner with your UTR / transaction ID.\n"
                "You can try again with /premium")
    except Exception as e:
        log.error("could not notify user for %s: %s", ref, e)

    try:
        await q.message.edit_caption(
            (q.message.caption or "") + f"\n\n{tag} by {q.from_user.first_name}",
            parse_mode=enums.ParseMode.DISABLED)
    except Exception:
        pass
    await q.answer(tag)


# ---------------- /stats (admins) ----------------
async def _sum_by_product(since=None):
    match = {"status": "approved"}
    if since is not None:
        match["decided"] = {"$gte": since}
    res = await pays.aggregate([
        {"$match": match},
        {"$group": {"_id": "$product", "count": {"$sum": 1}, "total": {"$sum": "$amount"}}},
    ]).to_list(None)
    return {r["_id"]: (r["count"], r["total"]) for r in res}


def _fmt(label, data):
    cnt = sum(v[0] for v in data.values())
    tot = sum(v[1] for v in data.values())
    lines = [f"{label}: <b>{cnt}</b> payments — <b>₹{tot}</b>"]
    for key, (n, t) in sorted(data.items(), key=lambda x: -x[1][1]):
        name = title(key) if key in C.PRODUCTS else str(key)
        lines.append(f"   • {name}: {n} — ₹{t}")
    return "\n".join(lines)


@app.on_message(filters.command("stats") & filters.private & filters.user(C.ADMINS))
async def stats_cmd(c, m):
    tz = ZoneInfo(C.TIMEZONE)
    today_local = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    month_local = today_local.replace(day=1)
    to_utc = lambda d: d.astimezone(timezone.utc).replace(tzinfo=None)  # payments store UTC

    today = await _sum_by_product(to_utc(today_local))
    month = await _sum_by_product(to_utc(month_local))
    total = await _sum_by_product()
    pending_cnt = await pays.count_documents({"status": "pending"})

    active_lines = []
    for key, P in C.PRODUCTS.items():
        n = await prem[key].count_documents({P["expiry_field"]: {"$gt": _db_val(P, datetime.now())}})
        active_lines.append(f"   • {P['title']}: {n}")

    await m.reply(
        "📊 <b>Payment Stats</b>\n\n"
        f"📅 {_fmt('Today', today)}\n\n"
        f"🗓 {_fmt('This month', month)}\n\n"
        f"💰 {_fmt('All time', total)}\n\n"
        f"⏳ Pending approval: <b>{pending_cnt}</b>\n"
        "💎 Active premium users:\n" + "\n".join(active_lines) + "\n\n"
        f"<i>Times in {C.TIMEZONE}</i>",
        parse_mode=HTML)


# ---------------- expiry job ----------------
async def expiry_loop(every=600):
    """Tells users when premium ended (once per expiry) and cleans stale requests.
    Access itself already stops by itself: your bots check the expiry time."""
    while True:
        try:
            now_n = datetime.now()
            for key, P in C.PRODUCTS.items():
                if not P["notify_expiry"]:
                    continue
                ef, uf = P["expiry_field"], P["user_field"]
                async for d in prem[key].find(
                        {ef: {"$gte": _db_val(P, now_n - timedelta(days=1)), "$lte": _db_val(P, now_n)}}):
                    exp, uid = _to_dt(P, d.get(ef)), d.get(uf)
                    if exp is None or uid is None or exp > _now_like(exp):
                        continue
                    nid = f"{key}:{uid}"
                    note = await notices.find_one({"_id": nid})
                    if note and note.get("expiry_time") == exp:
                        continue
                    try:
                        await app.send_message(
                            uid, f"⌛ Your {P['title']} premium has expired.\n"
                                 f"Renew here: https://t.me/{app.me.username}?start={key}")
                    except Exception:
                        pass
                    await notices.update_one({"_id": nid}, {"$set": {"expiry_time": exp}}, upsert=True)

            await pays.delete_many(
                {"status": {"$in": ["created", "awaiting_ss"]},
                 "created": {"$lte": datetime.utcnow() - timedelta(hours=1)}})
        except Exception as e:
            log.error("expiry_loop error: %s", e)
        await asyncio.sleep(every)


# ---------------- main ----------------
def _client(url):
    if url not in _clients:
        _clients[url] = AsyncIOMotorClient(url, serverSelectionTimeoutMS=8000)
    return _clients[url]


async def main():
    global pays, notices, sessions
    own = _client(C.MONGO_URL)[C.DB_NAME]
    pays, notices, sessions = own.payments, own.expiry_notices, own.sessions
    for key, P in C.PRODUCTS.items():
        prem[key] = _client(P["db_url"])[P["db_name"]][P["collection"]]

    # fail loudly at startup if MongoDB is unreachable (wrong URL, or VPS IP not allowed in Atlas)
    for i, cl in enumerate(_clients.values(), 1):
        try:
            await cl.admin.command("ping")
        except Exception as e:
            log.error("MongoDB #%s is NOT reachable: %s", i, e)
            raise SystemExit("Fix the MongoDB connection (URL / Atlas Network Access) and start again.")
    log.info("MongoDB connections OK (%s)", len(_clients))

    log.info("Config token belongs to bot id %s", C.BOT_TOKEN.split(":")[0])
    await app.start()
    me = await app.get_me()
    log.info("Logged in as @%s (id %s)  ->  open https://t.me/%s", me.username, me.id, me.username)
    asyncio.create_task(expiry_loop())
    log.info("Payment bot started with products: %s", ", ".join(C.PRODUCTS))
    await idle()
    await app.stop()


if __name__ == "__main__":
    # NOT asyncio.run(): Pyrogram binds its handlers to the default event loop,
    # asyncio.run() would start a new loop and the handlers would never run.
    asyncio.get_event_loop().run_until_complete(main())
