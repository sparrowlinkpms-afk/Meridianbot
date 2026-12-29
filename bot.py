BOT_TOKEN = "9228605313:AAGQPX16xeKz5BoYuWyDmcyOVpUJXPWcV44"

import asyncio
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

from telegram import (
    Update, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ConversationHandler, ContextTypes, filters
)

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

ADMIN_IDS = [int(x) for x in os.environ.get("ADMIN_IDS", "9246655261").split(",")]
DEPOSIT_ADDRESS = "TBD"
BOT_NAME = "Meridian Investments"
MIN_WITHDRAWAL_USD = 50.0
WITHDRAWAL_NOTICE_DAYS = 7
DB = "meridian.db"
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://meridianbot-aixd.onrender.com")


def now():
    return datetime.utcnow().isoformat(timespec="seconds")


def conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    c = conn()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS investors(
        telegram_id INTEGER PRIMARY KEY, name TEXT, invite_code TEXT UNIQUE,
        kyc_status TEXT DEFAULT 'none', status TEXT DEFAULT 'active', created_at TEXT);
    CREATE TABLE IF NOT EXISTS units_ledger(
        id INTEGER PRIMARY KEY AUTOINCREMENT, investor_id INTEGER, type TEXT,
        units_delta REAL, nav_at_event REAL, cash_amount REAL, ref_id INTEGER, created_at TEXT);
    CREATE TABLE IF NOT EXISTS nav_history(
        date TEXT PRIMARY KEY, nav_per_unit REAL, note TEXT);
    CREATE TABLE IF NOT EXISTS deposits(
        id INTEGER PRIMARY KEY AUTOINCREMENT, investor_id INTEGER, asset TEXT,
        amount REAL, tx_hash TEXT, status TEXT DEFAULT 'pending', created_at TEXT, confirmed_at TEXT);
    CREATE TABLE IF NOT EXISTS withdrawals(
        id INTEGER PRIMARY KEY AUTOINCREMENT, investor_id INTEGER, units_requested REAL,
        cash_estimate REAL, destination_address TEXT, status TEXT DEFAULT 'pending',
        requested_at TEXT, eligible_at TEXT, processed_at TEXT, tx_hash TEXT);
    CREATE TABLE IF NOT EXISTS kyc_submissions(
        id INTEGER PRIMARY KEY AUTOINCREMENT, investor_id INTEGER, full_name TEXT, country TEXT,
        id_type TEXT, id_number TEXT, photo_file_id TEXT, status TEXT DEFAULT 'pending',
        submitted_at TEXT, reviewed_at TEXT);
    CREATE TABLE IF NOT EXISTS audit_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT, actor INTEGER, action TEXT, target_id INTEGER,
        payload TEXT, created_at TEXT);
    """)
    if c.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0] == 0:
        c.execute(
            "INSERT INTO nav_history(date,nav_per_unit,note) VALUES(?,?,?)",
            (datetime.utcnow().strftime("%Y-%m-%d"), 1.00, "inception")
        )
    c.commit()
    c.close()


def nav(c):
    r = c.execute("SELECT nav_per_unit FROM nav_history ORDER BY date DESC LIMIT 1").fetchone()
    return r["nav_per_unit"] if r else 1.00


def units_of(c, tid):
    return c.execute(
        "SELECT COALESCE(SUM(units_delta),0) u FROM units_ledger WHERE investor_id=?",
        (tid,)
    ).fetchone()["u"]


def inv(c, tid):
    return c.execute("SELECT * FROM investors WHERE telegram_id=?", (tid,)).fetchone()


def ensure_inv(c, tid, name):
    i = inv(c, tid)
    if not i:
        c.execute(
            "INSERT INTO investors(telegram_id,name,invite_code,kyc_status,created_at) VALUES(?,?,?,?,?)",
            (tid, name, None, "none", now())
        )
        c.commit()
        i = inv(c, tid)
    return i


def is_admin(uid):
    return uid in ADMIN_IDS


def log(c, actor, action, target=None, payload=None):
    c.execute(
        "INSERT INTO audit_log(actor,action,target_id,payload,created_at) VALUES(?,?,?,?,?)",
        (actor, action, target, str(payload) if payload else None, now())
    )
    c.commit()


async def reply(update, text, **kwargs):
    if update.message:
        return await update.message.reply_text(text, **kwargs)
    if update.callback_query and update.callback_query.message:
        return await update.callback_query.message.reply_text(text, **kwargs)


def main_menu(uid):
    rows = [
        [KeyboardButton("📊 Dashboard"), KeyboardButton("📈 Performance")],
        [KeyboardButton("💰 Deposit"), KeyboardButton("💸 Withdraw")],
        [KeyboardButton("🪪 KYC"), KeyboardButton("📞 Contact")],
    ]
    if is_admin(uid):
        rows.append([KeyboardButton("⚙️ Admin")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def open_app_kb():
    url = PUBLIC_URL.rstrip("/") + "/app"
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🚀 Open Meridian App", web_app=WebAppInfo(url=url))
    ]])


def dashboard_buttons():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Refresh", callback_data="refresh"),
         InlineKeyboardButton("📜 History", callback_data="history")],
        [InlineKeyboardButton("💰 Deposit", callback_data="go_deposit"),
         InlineKeyboardButton("💸 Withdraw", callback_data="go_withdraw")],
    ])


def admin_buttons():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Pending", callback_data="admin_pending"),
         InlineKeyboardButton("📈 Set NAV", callback_data="admin_setnav")],
        [InlineKeyboardButton("👤 Add Investor", callback_data="admin_addinv"),
         InlineKeyboardButton("📢 Broadcast", callback_data="admin_broadcast")],
    ])


def cancel_kb():
    return ReplyKeyboardMarkup([[KeyboardButton("❌ Cancel")]], resize_keyboard=True)


def dash_text(i, c):
    u = units_of(c, i["telegram_id"])
    n = nav(c)
    val = u * n
    cost = c.execute(
        "SELECT COALESCE(SUM(cash_amount),0) s FROM units_ledger WHERE investor_id=? AND type='deposit'",
        (i["telegram_id"],)
    ).fetchone()["s"]
    pnl = val - cost
    pct = (pnl / cost * 100) if cost else 0
    return (
        f"📊 {BOT_NAME} — Dashboard\n\n"
        f"👤 {i['name']}\n"
        f"🪪 KYC: {i['kyc_status']}\n\n"
        f"Units: {u:.4f}\n"
        f"Price/unit: ${n:.4f}\n"
        f"Value: ${val:,.2f}\n"
        f"Deposited: ${cost:,.2f}\n"
        f"P/L: ${pnl:,.2f} ({pct:+.2f}%)"
    )


def hist_text(i, c):
    rows = c.execute(
        "SELECT * FROM units_ledger WHERE investor_id=? ORDER BY id DESC LIMIT 15",
        (i["telegram_id"],)
    ).fetchall()
    if not rows:
        return "No transactions yet."
    return "📜 Recent activity\n\n" + "\n".join(
        f"{r['created_at'][:10]}  {r['type']:10s}  {r['units_delta']:+.4f}u @ ${r['nav_at_event']:.4f} (${r['cash_amount']:,.2f})"
        for r in rows
    )


async def start(update, ctx):
    uid = update.effective_user.id
    username = update.effective_user.username or update.effective_user.first_name or f"User{uid}"
    c = conn()
    i = ensure_inv(c, uid, username)
    c.close()

    await update.message.reply_text(
        f"Welcome to {BOT_NAME}, {i['name']}!\n\n"
        "Tap below to open the full Meridian dashboard inside Telegram:",
        reply_markup=open_app_kb()
    )


async def app_cmd(update, ctx):
    await start(update, ctx)


async def menu_router(update, ctx):
    text = update.message.text
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)

    if text == "📊 Dashboard":
        if not i:
            c.close()
            return await update.message.reply_text("Send /start first.")
        msg = dash_text(i, c)
        c.close()
        await update.message.reply_text(msg, reply_markup=open_app_kb())

    elif text == "📈 Performance":
        rows = c.execute("SELECT * FROM nav_history ORDER BY date").fetchall()
        c.close()
        if not rows:
            return await update.message.reply_text("No data yet.")
        f, l = rows[0]["nav_per_unit"], rows[-1]["nav_per_unit"]
        await update.message.reply_text(
            f"📈 Fund performance (self-reported, unaudited)\n\n"
            f"Since inception: {(l/f-1)*100:+.2f}%\n${f:.4f} → ${l:.4f}\nLast updated: {rows[-1]['date']}"
        )

    elif text == "📞 Contact":
        c.close()
        await update.message.reply_text("📞 Support: reply here and we'll get back to you.")

    elif text == "💰 Deposit":
        c.close()
        await dep_start(update, ctx)

    elif text == "💸 Withdraw":
        c.close()
        await wd_start(update, ctx)

    elif text == "🪪 KYC":
        c.close()
        await kyc_start(update, ctx)

    elif text == "⚙️ Admin":
        if not is_admin(uid):
            c.close()
            return await update.message.reply_text("Admin only.")
        c.close()
        await update.message.reply_text("⚙️ Admin Panel", reply_markup=admin_buttons())

    else:
        c.close()


async def cb(update, ctx):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    data = q.data
    c = conn()

    if data == "refresh":
        i = inv(c, uid)
        if i:
            await q.edit_message_text(dash_text(i, c), reply_markup=dashboard_buttons())
        c.close()
        return

    if data == "history":
        i = inv(c, uid)
        if i:
            await q.message.reply_text(hist_text(i, c))
        c.close()
        return

    if data == "go_deposit":
        c.close()
        return await dep_start(update, ctx)

    if data == "go_withdraw":
        c.close()
        return await wd_start(update, ctx)

    if data.startswith("admin_") and not is_admin(uid):
        c.close()
        return await q.message.reply_text("Admin only.")

    if data == "admin_pending":
        k = c.execute("SELECT * FROM kyc_submissions WHERE status='pending'").fetchall()
        d = c.execute("SELECT * FROM deposits WHERE status='pending'").fetchall()
        w = c.execute("SELECT * FROM withdrawals WHERE status='pending'").fetchall()
        c.close()
        lines = ["📋 PENDING\n"]
        for r in k:
            lines.append(f"KYC #{r['id']} — {r['investor_id']} — {r['full_name']} → /verifykyc {r['investor_id']}")
        for r in d:
            lines.append(f"DEP #{r['id']} — {r['investor_id']} — ${r['amount']:.2f} → /confirmdeposit {r['id']}")
        for r in w:
            lines.append(f"WD #{r['id']} — {r['investor_id']} — ${r['cash_estimate']:.2f} → /approvewithdraw {r['id']}")
        if len(lines) == 1:
            lines.append("Nothing pending.")
        await q.message.reply_text("\n".join(lines))
        return

    if data == "admin_setnav":
        c.close()
        await q.message.reply_text("To set NAV, send:\n\n/setnav 2026-12-29 1.05")
        return

    if data == "admin_addinv":
        c.close()
        await q.message.reply_text("To add an investor manually, send:\n\n/addinvestor Full Name")
        return

    if data == "admin_broadcast":
        c.close()
        await q.message.reply_text("To broadcast, send:\n\n/broadcast Your message here")
        return

    c.close()


K_NAME, K_COUNTRY, K_IDTYPE, K_IDNUM, K_PHOTO = range(5)


async def kyc_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    c.close()
    if not i:
        return await reply(update, "Send /start first.")
    await reply(update, "🪪 KYC — Step 1/5\n\nSend your full legal name.", reply_markup=cancel_kb())
    return K_NAME


async def kyc_name(update, ctx):
    ctx.user_data["k_name"] = update.message.text
    await update.message.reply_text("Step 2/5\n\nCountry of residence?", reply_markup=cancel_kb())
    return K_COUNTRY


async def kyc_country(update, ctx):
    ctx.user_data["k_country"] = update.message.text
    await update.message.reply_text("Step 3/5\n\nID type: passport / national ID / driver's license?", reply_markup=cancel_kb())
    return K_IDTYPE


async def kyc_idtype(update, ctx):
    ctx.user_data["k_idtype"] = update.message.text
    await update.message.reply_text("Step 4/5\n\nID number?", reply_markup=cancel_kb())
    return K_IDNUM


async def kyc_idnum(update, ctx):
    ctx.user_data["k_idnum"] = update.message.text
    await update.message.reply_text("Step 5/5\n\nSend a clear photo of your ID.", reply_markup=cancel_kb())
    return K_PHOTO


async def kyc_photo(update, ctx):
    if not update.message.photo:
        await update.message.reply_text("Please send a photo (not text).")
        return K_PHOTO
    fid = update.message.photo[-1].file_id
    c = conn()
    uid = update.effective_user.id
    c.execute(
        "INSERT INTO kyc_submissions(investor_id,full_name,country,id_type,id_number,photo_file_id,submitted_at) VALUES(?,?,?,?,?,?,?)",
        (uid, ctx.user_data["k_name"], ctx.user_data["k_country"], ctx.user_data["k_idtype"], ctx.user_data["k_idnum"], fid, now())
    )
    c.execute("UPDATE investors SET kyc_status='pending' WHERE telegram_id=?", (uid,))
    c.commit()
    c.close()
    await update.message.reply_text("✅ KYC submitted. We'll review it soon.", reply_markup=main_menu(uid))
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"🪪 KYC pending from {uid} ({ctx.user_data['k_name']})\n/verifykyc {uid}")
        except Exception:
            pass
    return ConversationHandler.END


D_AMT, D_ASSET, D_TX = range(10, 13)


async def dep_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    c.close()
    if not i:
        return await reply(update, "Send /start first.")
    await reply(
        update,
        f"💰 Deposit\n\nSend crypto to this address:\n\n{DEPOSIT_ADDRESS}\n\nThen reply with the amount in USD (e.g. 500).",
        reply_markup=cancel_kb()
    )
    return D_AMT


async def dep_amt(update, ctx):
    try:
        a = float(update.message.text.replace("$", "").replace(",", "").strip())
    except Exception:
        await update.message.reply_text("Enter a number, e.g. 500")
        return D_AMT
    if a <= 0:
        await update.message.reply_text("Must be positive.")
        return D_AMT
    ctx.user_data["d_amt"] = a
    await update.message.reply_text("Which asset did you send? (BTC / ETH / USDT / USDC)", reply_markup=cancel_kb())
    return D_ASSET


async def dep_asset(update, ctx):
    ctx.user_data["d_asset"] = update.message.text.strip()
    await update.message.reply_text("Paste the transaction hash (txid):", reply_markup=cancel_kb())
    return D_TX


async def dep_tx(update, ctx):
    tx = update.message.text.strip()
    c = conn()
    uid = update.effective_user.id
    cur = c.execute(
        "INSERT INTO deposits(investor_id,asset,amount,tx_hash,created_at) VALUES(?,?,?,?,?)",
        (uid, ctx.user_data["d_asset"], ctx.user_data["d_amt"], tx, now())
    )
    did = cur.lastrowid
    c.commit()
    c.close()
    await update.message.reply_text(
        f"✅ Deposit request #{did} submitted. We'll verify and credit you.",
        reply_markup=main_menu(uid)
    )
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"💵 Deposit #{did}: ${ctx.user_data['d_amt']:.2f} {ctx.user_data['d_asset']}\ntx: {tx}\n/confirmdeposit {did}")
        except Exception:
            pass
    return ConversationHandler.END


W_AMT, W_ADDR = range(20, 22)


async def wd_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    if not i:
        c.close()
        return await reply(update, "Send /start first.")
    if i["kyc_status"] != "verified":
        c.close()
        return await reply(
            update,
            "🪪 You must complete KYC before withdrawing. Tap 🪪 KYC to start.",
            reply_markup=main_menu(uid)
        )
    u = units_of(c, uid)
    n = nav(c)
    c.close()
    await reply(
        update,
        f"💸 Withdrawal\n\nMax: ${u*n:,.2f}\nMin: ${MIN_WITHDRAWAL_USD:.0f}\nNotice: {WITHDRAWAL_NOTICE_DAYS} days\n\nHow much (USD)?",
        reply_markup=cancel_kb()
    )
    return W_AMT


async def wd_amt(update, ctx):
    try:
        a = float(update.message.text.replace("$", "").replace(",", "").strip())
    except Exception:
        await update.message.reply_text("Enter a number.")
        return W_AMT
    c = conn()
    uid = update.effective_user.id
    u = units_of(c, uid)
    n = nav(c)
    c.close()
    if a < MIN_WITHDRAWAL_USD:
        await update.message.reply_text(f"Minimum is ${MIN_WITHDRAWAL_USD:.0f}.")
        return W_AMT
    if a > u * n:
        await update.message.reply_text(f"Exceeds position (${u*n:,.2f}).")
        return W_AMT
    ctx.user_data["w_amt"] = a
    ctx.user_data["w_units"] = a / n
    await update.message.reply_text("Send the wallet address to receive funds:", reply_markup=cancel_kb())
    return W_ADDR


async def wd_addr(update, ctx):
    addr = update.message.text.strip()
    c = conn()
    uid = update.effective_user.id
    elig = (datetime.utcnow() + timedelta(days=WITHDRAWAL_NOTICE_DAYS)).isoformat(timespec="seconds")
    cur = c.execute(
        "INSERT INTO withdrawals(investor_id,units_requested,cash_estimate,destination_address,requested_at,eligible_at) VALUES(?,?,?,?,?,?)",
        (uid, ctx.user_data["w_units"], ctx.user_data["w_amt"], addr, now(), elig)
    )
    wid = cur.lastrowid
    c.commit()
    c.close()
    await update.message.reply_text(
        f"✅ Withdrawal #{wid} submitted for ${ctx.user_data['w_amt']:,.2f}.\nEligible {elig[:10]} (notice period).",
        reply_markup=main_menu(uid)
    )
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"📤 Withdrawal #{wid}: ${ctx.user_data['w_amt']:,.2f} → {addr}\n/approvewithdraw {wid}")
        except Exception:
            pass
    return ConversationHandler.END


async def cancel_conv(update, ctx):
    uid = update.effective_user.id
    await reply(update, "Cancelled. You're back at the main menu.", reply_markup=main_menu(uid))
    return ConversationHandler.END


def admin_only(fn):
    async def w(update, ctx):
        if not is_admin(update.effective_user.id):
            await update.message.reply_text("Admin only.")
            return
        return await fn(update, ctx)
    return w


@admin_only
async def setnav(update, ctx):
    if len(ctx.args) != 2:
        return await update.message.reply_text("Usage: /setnav YYYY-MM-DD PRICE")
    d, p = ctx.args[0], float(ctx.args[1])
    c = conn()
    c.execute("INSERT OR REPLACE INTO nav_history(date,nav_per_unit) VALUES(?,?)", (d, p))
    log(c, update.effective_user.id, "setnav", None, f"{d} {p}")
    c.close()
    await update.message.reply_text(f"✅ NAV set to ${p:.4f} for {d}.")


@admin_only
async def addinvestor(update, ctx):
    if not ctx.args:
        return await update.message.reply_text("Usage: /addinvestor Full Name")
    name = " ".join(ctx.args)
    code = f"INV{datetime.utcnow().strftime('%y%m%d%H%M%S')}"
    c = conn()
    c.execute("INSERT INTO investors(telegram_id,name,invite_code,created_at) VALUES(0,?,?,?)", (name, code, now()))
    c.commit()
    c.close()
    await update.message.reply_text(f"✅ Created '{name}'.\nInvite code: {code}")


@admin_only
async def pending(update, ctx):
    c = conn()
    k = c.execute("SELECT * FROM kyc_submissions WHERE status='pending'").fetchall()
    d = c.execute("SELECT * FROM deposits WHERE status='pending'").fetchall()
    w = c.execute("SELECT * FROM withdrawals WHERE status='pending'").fetchall()
    c.close()
    lines = ["📋 PENDING\n"]
    for r in k:
        lines.append(f"KYC #{r['id']} — {r['investor_id']} — {r['full_name']} → /verifykyc {r['investor_id']}")
    for r in d:
        lines.append(f"DEP #{r['id']} — {r['investor_id']} — ${r['amount']:.2f} {r['asset']} → /confirmdeposit {r['id']}")
    for r in w:
        lines.append(f"WD #{r['id']} — {r['investor_id']} — ${r['cash_estimate']:.2f} → /approvewithdraw {r['id']}")
    if len(lines) == 1:
        lines.append("Nothing pending.")
    await update.message.reply_text("\n".join(lines))


@admin_only
async def confirmdeposit(updat PENDING\n"]
        for r in k:
            lines.append(f"KYC #{r['id']} — {r['investor_id']} — {r['full_name']} → /verifykyc {r['investor_id']}")
        for r in d:
            lines.append(f"DEP #{r['id']} — {r['investor_id']} — ${r['amount']:.2f} → /confirmdeposit {r['id']}")
        for r in w:
            lines.append(f"WD #{r['id']} — {r['investor_id']} — ${r['cash_estimate']:.2f} → /approvewithdraw {r['id']}")
        if len(lines) == 1:
            lines.append("Nothing pending.")
        await q.message.reply_text("\n".join(lines))
        return

    if data == "admin_setnav":
        c.close()
        await q.message.reply_text("To set NAV, send:\n\n/setnav 2026-12-29 1.05")
        return

    if data == "admin_addinv":
        c.close()
        await q.message.reply_text("To add an investor manually, send:\n\n/addinvestor Full Name")
        return

    if data == "admin_broadcast":
        c.close()
        await q.message.reply_text("To broadcast, send:\n\n/broadcast Your message here")
        return

    c.close()


K_NAME, K_COUNTRY, K_IDTYPE, K_IDNUM, K_PHOTO = range(5)


async def kyc_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    c.close()
    if not i:
        return await reply(update, "Send /start first.")
    await reply(update, "🪪 KYC — Step 1/5\n\nSend your full legal name.", reply_markup=cancel_kb())
    return K_NAME


async def kyc_name(update, ctx):
    ctx.user_data["k_name"] = update.message.text
    await update.message.reply_text("Step 2/5\n\nCountry of residence?", reply_markup=cancel_kb())
    return K_COUNTRY


async def kyc_country(update, ctx):
    ctx.user_data["k_country"] = update.message.text
    await update.message.reply_text("Step 3/5\n\nID type: passport / national ID / driver's license?", reply_markup=cancel_kb())
    return K_IDTYPE


async def kyc_idtype(update, ctx):
    ctx.user_data["k_idtype"] = update.message.text
    await update.message.reply_text("Step 4/5\n\nID number?", reply_markup=cancel_kb())
    return K_IDNUM


async def kyc_idnum(update, ctx):
    ctx.user_data["k_idnum"] = update.message.text
    await update.message.reply_text("Step 5/5\n\nSend a clear photo of your ID.", reply_markup=cancel_kb())
    return K_PHOTO


async def kyc_photo(update, ctx):
    if not update.message.photo:
        await update.message.reply_text("Please send a photo (not text).")
        return K_PHOTO
    fid = update.message.photo[-1].file_id
    c = conn()
    uid = update.effective_user.id
    c.execute(
        "INSERT INTO kyc_submissions(investor_id,full_name,country,id_type,id_number,photo_file_id,submitted_at) VALUES(?,?,?,?,?,?,?)",
        (uid, ctx.user_data["k_name"], ctx.user_data["k_country"], ctx.user_data["k_idtype"], ctx.user_data["k_idnum"], fid, now())
    )
    c.execute("UPDATE investors SET kyc_status='pending' WHERE telegram_id=?", (uid,))
    c.commit()
    c.close()
    await update.message.reply_text("✅ KYC submitted. We'll review it soon.", reply_markup=main_menu(uid))
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"🪪 KYC pending from {uid} ({ctx.user_data['k_name']})\n/verifykyc {uid}")
        except Exception:
            pass
    return ConversationHandler.END


D_AMT, D_ASSET, D_TX = range(10, 13)


async def dep_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    c.close()
    if not i:
        return await reply(update, "Send /start first.")
    await reply(
        update,
        f"💰 Deposit\n\nSend crypto to this address:\n\n{DEPOSIT_ADDRESS}\n\nThen reply with the amount in USD (e.g. 500).",
        reply_markup=cancel_kb()
    )
    return D_AMT


async def dep_amt(update, ctx):
    try:
        a = float(update.message.text.replace("$", "").replace(",", "").strip())
    except Exception:
        await update.message.reply_text("Enter a number, e.g. 500")
        return D_AMT
    if a <= 0:
        await update.message.reply_text("Must be positive.")
        return D_AMT
    ctx.user_data["d_amt"] = a
    await update.message.reply_text("Which asset did you send? (BTC / ETH / USDT / USDC)", reply_markup=cancel_kb())
    return D_ASSET


async def dep_asset(update, ctx):
    ctx.user_data["d_asset"] = update.message.text.strip()
    await update.message.reply_text("Paste the transaction hash (txid):", reply_markup=cancel_kb())
    return D_TX


async def dep_tx(update, ctx):
    tx = update.message.text.strip()
    c = conn()
    uid = update.effective_user.id
    cur = c.execute(
        "INSERT INTO deposits(investor_id,asset,amount,tx_hash,created_at) VALUES(?,?,?,?,?)",
        (uid, ctx.user_data["d_asset"], ctx.user_data["d_amt"], tx, now())
    )
    did = cur.lastrowid
    c.commit()
    c.close()
    await update.message.reply_text(
        f"✅ Deposit request #{did} submitted. We'll verify and credit you.",
        reply_markup=main_menu(uid)
    )
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"💵 Deposit #{did}: ${ctx.user_data['d_amt']:.2f} {ctx.user_data['d_asset']}\ntx: {tx}\n/confirmdeposit {did}")
        except Exception:
            pass
    return ConversationHandler.END


W_AMT, W_ADDR = range(20, 22)


async def wd_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    if not i:
        c.close()
        return await reply(update, "Send /start first.")
    if i["kyc_status"] != "verified":
        c.close()
        return await reply(
            update,
            "🪪 You must complete KYC before withdrawing. Tap 🪪 KYC to start.",
            reply_markup=main_menu(uid)
        )
    u = units_of(c, uid)
    n = nav(c)
    c.close()
    await reply(
        update,
        f"💸 Withdrawal\n\nMax: ${u*n:,.2f}\nMin: ${MIN_WITHDRAWAL_USD:.0f}\nNotice: {WITHDRAWAL_NOTICE_DAYS} days\n\nHow much (USD)?",
        reply_markup=cancel_kb()
    )
    return W_AMT


async def wd_amt(update, ctx):
    try:
        a = float(update.message.text.replace("$", "").replace(",", "").strip())
    except Exception:
        await update.message.reply_text("Enter a number.")
        return W_AMT
    c = conn()
    uid = update.effective_user.id
    u = units_of(c, uid)
    n = nav(c)
    c.close()
    if a < MIN_WITHDRAWAL_USD:
        await update.message.reply_text(f"Minimum is ${MIN_WITHDRAWAL_USD:.0f}.")
        return W_AMT
    if a > u * n:
        await update.message.reply_text(f"Exceeds position (${u*n:,.2f}).")
        return W_AMT
    ctx.user_data["w_amt"] = a
    ctx.user_data["w_units"] = a / n
    await update.message.reply_text("Send the wallet address to receive funds:", reply_markup=cancel_kb())
    return W_ADDR


async def wd_addr(update, ctx):
    addr = update.message.text.strip()
    c = conn()
    uid = update.effective_user.id
    elig = (datetime.utcnow() + timedelta(days=WITHDRAWAL_NOTICE_DAYS)).isoformat(timespec="seconds")
    cur = c.execute(
        "INSERT INTO withdrawals(investor_id,units_requested,cash_estimate,destination_address,requested_at,eligible_at) VALUES(?,?,?,?,?,?)",
        (uid, ctx.user_data["w_units"], ctx.user_data["w_amt"], addr, now(), elig)
    )
    wid = cur.lastrowid
    c.commit()
    c.close()
    await update.message.reply_text(
        f"✅ Withdrawal #{wid} submitted for ${ctx.user_data['w_amt']:,.2f}.\nEligible {elig[:10]} (notice period).",
        reply_markup=main_menu(uid)
    )
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"📤 Withdrawal #{wid}: ${ctx.user_data['w_amt']:,.2f} → {addr}\n/approvewithdraw {wid}")
        except Exception:
            pass
    return ConversationHandler.END


async def cancel_conv(update, ctx):
    uid = update.effective_user.id
    await reply(update, "Cancelled. You're back at the main menu.", reply_markup=main_menu(uid))
    return ConversationHandler.END


def admin_only(fn):
    async def w(update, ctx):
        if not is_admin(update.effective_user.id):
            await update.message.reply_text("Admin only.")
            return
        return await fn(update, ctx)
    return w


@admin_only
async def setnav(update, ctx):
    if len(ctx.args) != 2:
        return await update.message.reply_text("Usage: /setnav YYYY-MM-DD PRICE")
    d, p = ctx.args[0], float(ctx.args[1])
    c = conn()
    c.execute("INSERT OR REPLACE INTO nav_history(date,nav_per_unit) VALUES(?,?)", (d, p))
    log(c, update.effective_user.id, "setnav", None, f"{d} {p}")
    c.close()
    await update.message.reply_text(f"✅ NAV set to ${p:.4f} for {d}.")


@admin_only
async def addinvestor(update, ctx):
    if not ctx.args:
        return await update.message.reply_text("Usage: /addinvestor Full Name")
    name = " ".join(ctx.args)
    code = f"INV{datetime.utcnow().strftime('%y%m%d%H%M%S')}"
    c = conn()
    c.execute("INSERT INTO investors(telegram_id,name,invite_code,created_at) VALUES(0,?,?,?)", (name, code, now()))
    c.commit()
    c.close()
    await update.message.reply_text(f"✅ Created '{name}'.\nInvite code: {code}")


@admin_only
async def pending(update, ctx):
    c = conn()
    k = c.execute("SELECT * FROM kyc_submissions WHERE status='pending'").fetchall()
    d = c.execute("SELECT * FROM deposits WHERE status='pending'").fetchall()
    w = c.execute("SELECT * FROM withdrawals WHERE status='pending'").fetchall()
    c.close()
    lines = ["📋 PENDING\n"]
    for r in k:
        lines.append(f"KYC #{r['id']} — {r['investor_id']} — {r['full_name']} → /verifykyc {r['investor_id']}")
    for r in d:
        lines.append(f"DEP #{r['id']} — {r['investor_id']} — ${r['amount']:.2f} {r['asset']} → /confirmdeposit {r['id']}")
    for r in w:
        lines.append(f"WD #{r['id']} — {r['investor_id']} — ${r['cash_estimate']:.2f} → /approvewithdraw {r['id']}")
    if len(lines) == 1:
        lines.append("Nothing pending.")
    await update.message.reply_text("\n".join(lines))


@admin_only
async def confirmdeposit(updat PENDING\n"]
        for r in k:
            lines.append(f"KYC #{r['id']} — {r['investor_id']} — {r['full_name']} → /verifykyc {r['investor_id']}")
        for r in d:
            lines.append(f"DEP #{r['id']} — {r['investor_id']} — ${r['amount']:.2f} → /confirmdeposit {r['id']}")
        for r in w:
            lines.append(f"WD #{r['id']} — {r['investor_id']} — ${r['cash_estimate']:.2f} → /approvewithdraw {r['id']}")
        if len(lines) == 1:
            lines.append("Nothing pending.")
        await q.message.reply_text("\n".join(lines))
        return

    if data == "admin_setnav":
        c.close()
        await q.message.reply_text("To set NAV, send:\n\n/setnav 2026-12-29 1.05")
        return

    if data == "admin_addinv":
        c.close()
        await q.message.reply_text("To add an investor manually, send:\n\n/addinvestor Full Name")
        return

    if data == "admin_broadcast":
        c.close()
        await q.message.reply_text("To broadcast, send:\n\n/broadcast Your message here")
        return

    c.close()


K_NAME, K_COUNTRY, K_IDTYPE, K_IDNUM, K_PHOTO = range(5)


async def kyc_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    c.close()
    if not i:
        return await reply(update, "Send /start first.")
    await reply(update, "🪪 KYC — Step 1/5\n\nSend your full legal name.", reply_markup=cancel_kb())
    return K_NAME


async def kyc_name(update, ctx):
    ctx.user_data["k_name"] = update.message.text
    await update.message.reply_text("Step 2/5\n\nCountry of residence?", reply_markup=cancel_kb())
    return K_COUNTRY


async def kyc_country(update, ctx):
    ctx.user_data["k_country"] = update.message.text
    await update.message.reply_text("Step 3/5\n\nID type: passport / national ID / driver's license?", reply_markup=cancel_kb())
    return K_IDTYPE


async def kyc_idtype(update, ctx):
    ctx.user_data["k_idtype"] = update.message.text
    await update.message.reply_text("Step 4/5\n\nID number?", reply_markup=cancel_kb())
    return K_IDNUM


async def kyc_idnum(update, ctx):
    ctx.user_data["k_idnum"] = update.message.text
    await update.message.reply_text("Step 5/5\n\nSend a clear photo of your ID.", reply_markup=cancel_kb())
    return K_PHOTO


async def kyc_photo(update, ctx):
    if not update.message.photo:
        await update.message.reply_text("Please send a photo (not text).")
        return K_PHOTO
    fid = update.message.photo[-1].file_id
    c = conn()
    uid = update.effective_user.id
    c.execute(
        "INSERT INTO kyc_submissions(investor_id,full_name,country,id_type,id_number,photo_file_id,submitted_at) VALUES(?,?,?,?,?,?,?)",
        (uid, ctx.user_data["k_name"], ctx.user_data["k_country"], ctx.user_data["k_idtype"], ctx.user_data["k_idnum"], fid, now())
    )
    c.execute("UPDATE investors SET kyc_status='pending' WHERE telegram_id=?", (uid,))
    c.commit()
    c.close()
    await update.message.reply_text("✅ KYC submitted. We'll review it soon.", reply_markup=main_menu(uid))
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"🪪 KYC pending from {uid} ({ctx.user_data['k_name']})\n/verifykyc {uid}")
        except Exception:
            pass
    return ConversationHandler.END


D_AMT, D_ASSET, D_TX = range(10, 13)


async def dep_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    c.close()
    if not i:
        return await reply(update, "Send /start first.")
    await reply(
        update,
        f"💰 Deposit\n\nSend crypto to this address:\n\n{DEPOSIT_ADDRESS}\n\nThen reply with the amount in USD (e.g. 500).",
        reply_markup=cancel_kb()
    )
    return D_AMT


async def dep_amt(update, ctx):
    try:
        a = float(update.message.text.replace("$", "").replace(",", "").strip())
    except Exception:
        await update.message.reply_text("Enter a number, e.g. 500")
        return D_AMT
    if a <= 0:
        await update.message.reply_text("Must be positive.")
        return D_AMT
    ctx.user_data["d_amt"] = a
    await update.message.reply_text("Which asset did you send? (BTC / ETH / USDT / USDC)", reply_markup=cancel_kb())
    return D_ASSET


async def dep_asset(update, ctx):
    ctx.user_data["d_asset"] = update.message.text.strip()
    await update.message.reply_text("Paste the transaction hash (txid):", reply_markup=cancel_kb())
    return D_TX


async def dep_tx(update, ctx):
    tx = update.message.text.strip()
    c = conn()
    uid = update.effective_user.id
    cur = c.execute(
        "INSERT INTO deposits(investor_id,asset,amount,tx_hash,created_at) VALUES(?,?,?,?,?)",
        (uid, ctx.user_data["d_asset"], ctx.user_data["d_amt"], tx, now())
    )
    did = cur.lastrowid
    c.commit()
    c.close()
    await update.message.reply_text(
        f"✅ Deposit request #{did} submitted. We'll verify and credit you.",
        reply_markup=main_menu(uid)
    )
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"💵 Deposit #{did}: ${ctx.user_data['d_amt']:.2f} {ctx.user_data['d_asset']}\ntx: {tx}\n/confirmdeposit {did}")
        except Exception:
            pass
    return ConversationHandler.END


W_AMT, W_ADDR = range(20, 22)


async def wd_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    if not i:
        c.close()
        return await reply(update, "Send /start first.")
    if i["kyc_status"] != "verified":
        c.close()
        return await reply(
            update,
            "🪪 You must complete KYC before withdrawing. Tap 🪪 KYC to start.",
            reply_markup=main_menu(uid)
        )
    u = units_of(c, uid)
    n = nav(c)
    c.close()
    await reply(
        update,
        f"💸 Withdrawal\n\nMax: ${u*n:,.2f}\nMin: ${MIN_WITHDRAWAL_USD:.0f}\nNotice: {WITHDRAWAL_NOTICE_DAYS} days\n\nHow much (USD)?",
        reply_markup=cancel_kb()
    )
    return W_AMT


async def wd_amt(update, ctx):
    try:
        a = float(update.message.text.replace("$", "").replace(",", "").strip())
    except Exception:
        await update.message.reply_text("Enter a number.")
        return W_AMT
    c = conn()
    uid = update.effective_user.id
    u = units_of(c, uid)
    n = nav(c)
    c.close()
    if a < MIN_WITHDRAWAL_USD:
        await update.message.reply_text(f"Minimum is ${MIN_WITHDRAWAL_USD:.0f}.")
        return W_AMT
    if a > u * n:
        await update.message.reply_text(f"Exceeds position (${u*n:,.2f}).")
        return W_AMT
    ctx.user_data["w_amt"] = a
    ctx.user_data["w_units"] = a / n
    await update.message.reply_text("Send the wallet address to receive funds:", reply_markup=cancel_kb())
    return W_ADDR


async def wd_addr(update, ctx):
    addr = update.message.text.strip()
    c = conn()
    uid = update.effective_user.id
    elig = (datetime.utcnow() + timedelta(days=WITHDRAWAL_NOTICE_DAYS)).isoformat(timespec="seconds")
    cur = c.execute(
        "INSERT INTO withdrawals(investor_id,units_requested,cash_estimate,destination_address,requested_at,eligible_at) VALUES(?,?,?,?,?,?)",
        (uid, ctx.user_data["w_units"], ctx.user_data["w_amt"], addr, now(), elig)
    )
    wid = cur.lastrowid
    c.commit()
    c.close()
    await update.message.reply_text(
        f"✅ Withdrawal #{wid} submitted for ${ctx.user_data['w_amt']:,.2f}.\nEligible {elig[:10]} (notice period).",
        reply_markup=main_menu(uid)
    )
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"📤 Withdrawal #{wid}: ${ctx.user_data['w_amt']:,.2f} → {addr}\n/approvewithdraw {wid}")
        except Exception:
            pass
    return ConversationHandler.END


async def cancel_conv(update, ctx):
    uid = update.effective_user.id
    await reply(update, "Cancelled. You're back at the main menu.", reply_markup=main_menu(uid))
    return ConversationHandler.END


def admin_only(fn):
    async def w(update, ctx):
        if not is_admin(update.effective_user.id):
            await update.message.reply_text("Admin only.")
            return
        return await fn(update, ctx)
    return w


@admin_only
async def setnav(update, ctx):
    if len(ctx.args) != 2:
        return await update.message.reply_text("Usage: /setnav YYYY-MM-DD PRICE")
    d, p = ctx.args[0], float(ctx.args[1])
    c = conn()
    c.execute("INSERT OR REPLACE INTO nav_history(date,nav_per_unit) VALUES(?,?)", (d, p))
    log(c, update.effective_user.id, "setnav", None, f"{d} {p}")
    c.close()
    await update.message.reply_text(f"✅ NAV set to ${p:.4f} for {d}.")


@admin_only
async def addinvestor(update, ctx):
    if not ctx.args:
        return await update.message.reply_text("Usage: /addinvestor Full Name")
    name = " ".join(ctx.args)
    code = f"INV{datetime.utcnow().strftime('%y%m%d%H%M%S')}"
    c = conn()
    c.execute("INSERT INTO investors(telegram_id,name,invite_code,created_at) VALUES(0,?,?,?)", (name, code, now()))
    c.commit()
    c.close()
    await update.message.reply_text(f"✅ Created '{name}'.\nInvite code: {code}")


@admin_only
async def pending(update, ctx):
    c = conn()
    k = c.execute("SELECT * FROM kyc_submissions WHERE status='pending'").fetchall()
    d = c.execute("SELECT * FROM deposits WHERE status='pending'").fetchall()
    w = c.execute("SELECT * FROM withdrawals WHERE status='pending'").fetchall()
    c.close()
    lines = ["📋 PENDING\n"]
    for r in k:
        lines.append(f"KYC #{r['id']} — {r['investor_id']} — {r['full_name']} → /verifykyc {r['investor_id']}")
    for r in d:
        lines.append(f"DEP #{r['id']} — {r['investor_id']} — ${r['amount']:.2f} {r['asset']} → /confirmdeposit {r['id']}")
    for r in w:
        lines.append(f"WD #{r['id']} — {r['investor_id']} — ${r['cash_estimate']:.2f} → /approvewithdraw {r['id']}")
    if len(lines) == 1:
        lines.append("Nothing pending.")
    await update.message.reply_text("\n".join(lines))


@admin_only
async def confirmdeposit(updat'investor_id']} — ${r['amount']:.2f} → /confirmdeposit {r['id']}")
        for r in w:
            lines.append(f"WD #{r['id']} — {r['investor_id']} — ${r['cash_estimate']:.2f} → /approvewithdraw {r['id']}")
        if len(lines) == 1:
            lines.append("Nothing pending.")
        await q.message.reply_text("\n".join(lines))
        return

    if data == "admin_setnav":
        c.close()
        await q.message.reply_text("To set NAV, send:\n\n/setnav 2026-12-27 1.05")
        return

    if data == "admin_addinv":
        c.close()
        await q.message.reply_text("To add an investor manually, send:\n\n/addinvestor Full Name")
        return

    if data == "admin_broadcast":
        c.close()
        await q.message.reply_text("To broadcast, send:\n\n/broadcast Your message here")
        return

    c.close()


K_NAME, K_COUNTRY, K_IDTYPE, K_IDNUM, K_PHOTO = range(5)


async def kyc_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    c.close()
    if not i:
        return await reply(update, "Send /start first.")
    await reply(update, "🪪 KYC — Step 1/5\n\nSend your full legal name.", reply_markup=cancel_kb())
    return K_NAME


async def kyc_name(update, ctx):
    ctx.user_data["k_name"] = update.message.text
    await update.message.reply_text("Step 2/5\n\nCountry of residence?", reply_markup=cancel_kb())
    return K_COUNTRY


async def kyc_country(update, ctx):
    ctx.user_data["k_country"] = update.message.text
    await update.message.reply_text("Step 3/5\n\nID type: passport / national ID / driver's license?", reply_markup=cancel_kb())
    return K_IDTYPE


async def kyc_idtype(update, ctx):
    ctx.user_data["k_idtype"] = update.message.text
    await update.message.reply_text("Step 4/5\n\nID number?", reply_markup=cancel_kb())
    return K_IDNUM


async def kyc_idnum(update, ctx):
    ctx.user_data["k_idnum"] = update.message.text
    await update.message.reply_text("Step 5/5\n\nSend a clear photo of your ID.", reply_markup=cancel_kb())
    return K_PHOTO


async def kyc_photo(update, ctx):
    if not update.message.photo:
        await update.message.reply_text("Please send a photo (not text).")
        return K_PHOTO
    fid = update.message.photo[-1].file_id
    c = conn()
    uid = update.effective_user.id
    c.execute(
        "INSERT INTO kyc_submissions(investor_id,full_name,country,id_type,id_number,photo_file_id,submitted_at) VALUES(?,?,?,?,?,?,?)",
        (uid, ctx.user_data["k_name"], ctx.user_data["k_country"], ctx.user_data["k_idtype"], ctx.user_data["k_idnum"], fid, now())
    )
    c.execute("UPDATE investors SET kyc_status='pending' WHERE telegram_id=?", (uid,))
    c.commit()
    c.close()
    await update.message.reply_text("✅ KYC submitted. We'll review it soon.", reply_markup=main_menu(uid))
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"🪪 KYC pending from {uid} ({ctx.user_data['k_name']})\n/verifykyc {uid}")
        except Exception:
            pass
    return ConversationHandler.END


D_AMT, D_ASSET, D_TX = range(10, 13)


async def dep_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    c.close()
    if not i:
        return await reply(update, "Send /start first.")
    await reply(
        update,
        f"💰 Deposit\n\nSend crypto to this address:\n\n{DEPOSIT_ADDRESS}\n\nThen reply with the amount in USD (e.g. 500).",
        reply_markup=cancel_kb()
    )
    return D_AMT


async def dep_amt(update, ctx):
    try:
        a = float(update.message.text.replace("$", "").replace(",", "").strip())
    except Exception:
        await update.message.reply_text("Enter a number, e.g. 500")
        return D_AMT
    if a <= 0:
        await update.message.reply_text("Must be positive.")
        return D_AMT
    ctx.user_data["d_amt"] = a
    await update.message.reply_text("Which asset did you send? (BTC / ETH / USDT / USDC)", reply_markup=cancel_kb())
    return D_ASSET


async def dep_asset(update, ctx):
    ctx.user_data["d_asset"] = update.message.text.strip()
    await update.message.reply_text("Paste the transaction hash (txid):", reply_markup=cancel_kb())
    return D_TX


async def dep_tx(update, ctx):
    tx = update.message.text.strip()
    c = conn()
    uid = update.effective_user.id
    cur = c.execute(
        "INSERT INTO deposits(investor_id,asset,amount,tx_hash,created_at) VALUES(?,?,?,?,?)",
        (uid, ctx.user_data["d_asset"], ctx.user_data["d_amt"], tx, now())
    )
    did = cur.lastrowid
    c.commit()
    c.close()
    await update.message.reply_text(
        f"✅ Deposit request #{did} submitted. We'll verify and credit you.",
        reply_markup=main_menu(uid)
    )
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"💵 Deposit #{did}: ${ctx.user_data['d_amt']:.2f} {ctx.user_data['d_asset']}\ntx: {tx}\n/confirmdeposit {did}")
        except Exception:
            pass
    return ConversationHandler.END


W_AMT, W_ADDR = range(20, 22)


async def wd_start(update, ctx):
    uid = update.effective_user.id
    c = conn()
    i = inv(c, uid)
    if not i:
        c.close()
        return await reply(update, "Send /start first.")
    if i["kyc_status"] != "verified":
        c.close()
        return await reply(
            update,
            "🪪 You must complete KYC before withdrawing. Tap 🪪 KYC to start.",
            reply_markup=main_menu(uid)
        )
    u = units_of(c, uid)
    n = nav(c)
    c.close()
    await reply(
        update,
        f"💸 Withdrawal\n\nMax: ${u*n:,.2f}\nMin: ${MIN_WITHDRAWAL_USD:.0f}\nNotice: {WITHDRAWAL_NOTICE_DAYS} days\n\nHow much (USD)?",
        reply_markup=cancel_kb()
    )
    return W_AMT


async def wd_amt(update, ctx):
    try:
        a = float(update.message.text.replace("$", "").replace(",", "").strip())
    except Exception:
        await update.message.reply_text("Enter a number.")
        return W_AMT
    c = conn()
    uid = update.effective_user.id
    u = units_of(c, uid)
    n = nav(c)
    c.close()
    if a < MIN_WITHDRAWAL_USD:
        await update.message.reply_text(f"Minimum is ${MIN_WITHDRAWAL_USD:.0f}.")
        return W_AMT
    if a > u * n:
        await update.message.reply_text(f"Exceeds position (${u*n:,.2f}).")
        return W_AMT
    ctx.user_data["w_amt"] = a
    ctx.user_data["w_units"] = a / n
    await update.message.reply_text("Send the wallet address to receive funds:", reply_markup=cancel_kb())
    return W_ADDR


async def wd_addr(update, ctx):
    addr = update.message.text.strip()
    c = conn()
    uid = update.effective_user.id
    elig = (datetime.utcnow() + timedelta(days=WITHDRAWAL_NOTICE_DAYS)).isoformat(timespec="seconds")
    cur = c.execute(
        "INSERT INTO withdrawals(investor_id,units_requested,cash_estimate,destination_address,requested_at,eligible_at) VALUES(?,?,?,?,?,?)",
        (uid, ctx.user_data["w_units"], ctx.user_data["w_amt"], addr, now(), elig)
    )
    wid = cur.lastrowid
    c.commit()
    c.close()
    await update.message.reply_text(
        f"✅ Withdrawal #{wid} submitted for ${ctx.user_data['w_amt']:,.2f}.\nEligible {elig[:10]} (notice period).",
        reply_markup=main_menu(uid)
    )
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_message(a, f"📤 Withdrawal #{wid}: ${ctx.user_data['w_amt']:,.2f} → {addr}\n/approvewithdraw {wid}")
        except Exception:
            pass
    return ConversationHandler.END


async def cancel_conv(update, ctx):
    uid = update.effective_user.id
    await reply(update, "Cancelled. You're back at the main menu.", reply_markup=main_menu(uid))
    return ConversationHandler.END


def admin_only(fn):
    async def w(update, ctx):
        if not is_admin(update.effective_user.id):
            await update.message.reply_text("Admin only.")
            return
        return await fn(update, ctx)
    return w


@admin_only
async def setnav(update, ctx):
    if len(ctx.args) != 2:
        return await update.message.reply_text("Usage: /setnav YYYY-MM-DD PRICE")
    d, p = ctx.args[0], float(ctx.args[1])
    c = conn()
    c.execute("INSERT OR REPLACE INTO nav_history(date,nav_per_unit) VALUES(?,?)", (d, p))
    log(c, update.effective_user.id, "setnav", None, f"{d} {p}")
    c.close()
    await update.message.reply_text(f"✅ NAV set to ${p:.4f} for {d}.")


@admin_only
async def addinvestor(update, ctx):
    if not ctx.args:
        return await update.message.reply_text("Usage: /addinvestor Full Name")
    name = " ".join(ctx.args)
    code = f"INV{datetime.utcnow().strftime('%y%m%d%H%M%S')}"
    c = conn()
    c.execute("INSERT INTO investors(telegram_id,name,invite_code,created_at) VALUES(0,?,?,?)", (name, code, now()))
    c.commit()
    c.close()
    await update.message.reply_text(f"✅ Created '{name}'.\nInvite code: {code}")


@admin_only
async def pending(update, ctx):
    c = conn()
    k = c.execute("SELECT * FROM kyc_submissions WHERE status='pending'").fetchall()
    d = c.execute("SELECT * FROM deposits WHERE status='pending'").fetchall()
    w = c.execute("SELECT * FROM withdrawals WHERE status='pending'").fetchall()
    c.close()
    lines = ["📋 PENDING\n"]
    for r in k:
        lines.append(f"KYC #{r['id']} — {r['investor_id']} — {r['full_name']} → /verifykyc {r['investor_id']}")
    for r in d:
        lines.append(f"DEP #{r['id']} — {r['investor_id']} — ${r['amount']:.2f} {r['asset']} → /confirmdeposit {r['id']}")
    for r in w:
        lines.append(f"WD #{r['id']} — {r['investor_id']} — ${r['cash_estimate']:.2f} → /approvewithdraw {r['id']}")
    if len(lines) == 1:
        lines.append("Nothing pending.")
    await update.message.reply_text("\n".join(lines))


@admin_only
async def confirmdeposit(update, ctx):
    if not ctx.args:
        return await update.message.reply_text("Usage: /confirmdeposit ID")
    did = int(ctx.args[0])
    c = conn()
    dep = c.execute("SELECT * FROM deposits WHERE id=? AND status='pending'", (did,)).fetchone()
    if not dep:
        c.close()
        return await update.message.reply_text("Not found or already processed.")
    n = nav(c)
    u = dep["amount"] / n
    c.execute("UPDATE deposits SET status='confirmed',confirmed_at=? WHERE id=?", (now(), did))
    c.execute(
        "INSERT INTO units_ledger(investor_id,type,units_delta,nav_at_event,cash_amount,ref_id,created_at) VALUES(?,?,?,?,?,?,?)",
        (dep["investor_id"], "deposit", u, n, dep["amount"], did, now())
    )
    log(c, update.effective_user.id, "confirmdeposit", did, u)
    c.commit()
    c.close()
    await update.message.reply_text(f"✅ Deposit #{did} confirmed: {u:.4f} units @ ${n:.4f}.")
    try:
        await ctx.bot.send_message(dep["investor_id"], f"✅ Deposit of ${dep['amount']:.2f} confirmed. You hold {u:.4f} units.")
    except Exception:
        pass


@admin_only
async def approvewithdraw(update, ctx):
    if not ctx.args:
        return await update.message.reply_text("Usage: /approvewithdraw ID")
    wid = int(ctx.args[0])
    c = conn()
    w = c.execute("SELECT * FROM withdrawals WHERE id=? AND status='pending'", (wid,)).fetchone()
    if not w:
        c.close()
        return await update.message.reply_text("Not found or already processed.")
    if datetime.utcnow() < datetime.fromisoformat(w["eligible_at"]):
        c.close()
        return await update.message.reply_text(f"Not eligible until {w['eligible_at'][:10]}.")
    n = nav(c)
    u = w["cash_estimate"] / n
    c.execute("UPDATE withdrawals SET status='approved' WHERE id=?", (wid,))
    c.execute(
        "INSERT INTO units_ledger(investor_id,type,units_delta,nav_at_event,cash_amount,ref_id,created_at) VALUES(?,?,?,?,?,?,?)",
        (w["investor_id"], "withdrawal", -u, n, w["cash_estimate"], wid, now())
    )
    log(c, update.effective_user.id, "approvewithdraw", wid, u)
    c.commit()
    c.close()
    await update.message.reply_text(f"✅ Approved #{wid}. Send crypto then run /markpaid {wid} TXHASH")


@admin_only
async def markpaid(update, ctx):
    if len(ctx.args) < 2:
        return await update.message.reply_text("Usage: /markpaid ID TX")
    wid, tx = int(ctx.args[0]), ctx.args[1]
    c = conn()
    w = c.execute("SELECT * FROM withdrawals WHERE id=?", (wid,)).fetchone()
    if not w:
        c.close()
        return await update.message.reply_text("Not found.")
    c.execute("UPDATE withdrawals SET status='paid',processed_at=?,tx_hash=? WHERE id=?", (now(), tx, wid))
    log(c, update.effective_user.id, "markpaid", wid, tx)
    c.commit()
    c.close()
    await update.message.reply_text(f"✅ Withdrawal #{wid} marked paid.")
    try:
        await ctx.bot.send_message(w["investor_id"], f"✅ Withdrawal #{wid} paid. tx: {tx}")
    except Exception:
        pass


@admin_only
async def verifykyc(update, ctx):
    if not ctx.args:
        return await update.message.reply_text("Usage: /verifykyc INVESTOR_ID")
    iid = int(ctx.args[0])
    c = conn()
    c.execute("UPDATE investors SET kyc_status='verified' WHERE telegram_id=?", (iid,))
    c.execute("UPDATE kyc_submissions SET status='verified',reviewed_at=? WHERE investor_id=?", (now(), iid))
    log(c, update.effective_user.id, "verifykyc", iid)
    c.commit()
    c.close()
    await update.message.reply_text(f"✅ KYC verified for {iid}.")
    try:
        await ctx.bot.send_message(iid, "✅ Your identity is verified. You can now withdraw.")
    except Exception:
        pass


@admin_only
async def reject(update, ctx):
    if len(ctx.args) < 2:
        return await update.message.reply_text("Usage: /reject deposit|withdrawal|kyc ID")
    t, rid = ctx.args[0].lower(), int(ctx.args[1])
    tbl = {"deposit": "deposits", "withdrawal": "withdrawals", "kyc": "kyc_submissions"}.get(t)
    if not tbl:
        return await update.message.reply_text("Type must be deposit/withdrawal/kyc")
    c = conn()
    c.execute(f"UPDATE {tbl} SET status='rejected' WHERE id=?", (rid,))
    c.commit()
    c.close()
    await update.message.reply_text(f"Rejected {t} #{rid}.")


@admin_only
async def broadcast(update, ctx):
    if not ctx.args:
        return await update.message.reply_text("Usage: /broadcast MSG")
    msg = " ".join(ctx.args)
    c = conn()
    rows = c.execute("SELECT telegram_id FROM investors WHERE telegram_id>0").fetchall()
    c.close()
    ok = 0
    for r in rows:
        try:
            await ctx.bot.send_message(r["telegram_id"], msg)
            ok += 1
        except Exception:
            pass
    await update.message.reply_text(f"Broadcast sent to {ok} investors.")


def run_web():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Meridian Bot is live")

        def log_message(self, format, *args):
            pass

    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    cancel_handler = MessageHandler(filters.Regex("^❌ Cancel$"), cancel_conv)

    kyc_conv = ConversationHandler(
        entry_points=[CommandHandler("kyc", kyc_start), MessageHandler(filters.Regex("^🪪 KYC$"), kyc_start)],
        states={
            K_NAME: [cancel_handler, MessageHandler(filters.TEXT & ~filters.COMMAND, kyc_name)],
            K_COUNTRY: [cancel_handler, MessageHandler(filters.TEXT & ~filters.COMMAND, kyc_country)],
            K_IDTYPE: [cancel_handler, MessageHandler(filters.TEXT & ~filters.COMMAND, kyc_idtype)],
            K_IDNUM: [cancel_handler, MessageHandler(filters.TEXT & ~filters.COMMAND, kyc_idnum)],
            K_PHOTO: [cancel_handler, MessageHandler(filters.PHOTO, kyc_photo)],
        },
        fallbacks=[CommandHandler("cancel", cancel_conv)],
    )

    dep_conv = ConversationHandler(
        entry_points=[CommandHandler("deposit", dep_start), MessageHandler(filters.Regex("^💰 Deposit$"), dep_start)],
        states={
            D_AMT: [cancel_handler, MessageHandler(filters.TEXT & ~filters.COMMAND, dep_amt)],
            D_ASSET: [cancel_handler, MessageHandler(filters.TEXT & ~filters.COMMAND, dep_asset)],
            D_TX: [cancel_handler, MessageHandler(filters.TEXT & ~filters.COMMAND, dep_tx)],
        },
        fallbacks=[CommandHandler("cancel", cancel_conv)],
    )

    wd_conv = ConversationHandler(
        entry_points=[CommandHandler("withdraw", wd_start), MessageHandler(filters.Regex("^💸 Withdraw$"), wd_start)],
        states={
            W_AMT: [cancel_handler, MessageHandler(filters.TEXT & ~filters.COMMAND, wd_amt)],
            W_ADDR: [cancel_handler, MessageHandler(filters.TEXT & ~filters.COMMAND, wd_addr)],
        },
        fallbacks=[CommandHandler("cancel", cancel_conv)],
    )

    app.add_handler(kyc_conv)
    app.add_handler(dep_conv)
    app.add_handler(wd_conv)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("setnav", setnav))
    app.add_handler(CommandHandler("addinvestor", addinvestor))
    app.add_handler(CommandHandler("pending", pending))
    app.add_handler(CommandHandler("confirmdeposit", confirmdeposit))
    app.add_handler(CommandHandler("approvewithdraw", approvewithdraw))
    app.add_handler(CommandHandler("markpaid", markpaid))
    app.add_handler(CommandHandler("verifykyc", verifykyc))
    app.add_handler(CommandHandler("reject", reject))
    app.add_handler(CommandHandler("broadcast", broadcast))
    app.add_handler(CallbackQueryHandler(cb))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, menu_router))

    print("Meridian bot starting...")
    app.run_polling()


if __name__ == "__main__":
    run_web()
    main()
