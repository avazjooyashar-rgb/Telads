import asyncio, hashlib, hmac, html, json, math, os, re, sqlite3, time
from urllib.parse import parse_qsl
import httpx, uvicorn
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Message, WebAppInfo
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

load_dotenv()
ADMIN = int(os.environ["ADMIN_ID"])
URL = f"https://{os.environ['DOMAIN']}"
box = Fernet(os.environ["SECRET"].encode())
db = sqlite3.connect("data.db", check_same_thread=False)
db.execute("create table if not exists users(id integer primary key, name text, balance real default 0)")
db.execute("create table if not exists requests(id integer primary key, user_id integer, amount real, method text, ref text, status text default 'pending', at integer)")
db.execute("create table if not exists admins(id integer primary key)")
db.execute("create table if not exists ledger(at integer, by_id integer, user_id integer, amount real)")
db.execute("create table if not exists settings(k text primary key, v blob)")

def get_token(key):
    row = db.execute("select v from settings where k=?", (key,)).fetchone()
    if row:
        return box.decrypt(row[0]).decode()
    return os.getenv("BOT_TOKEN", "") if key == "bot" else ""

def set_token(key, value):
    db.execute("insert or replace into settings values(?,?)", (key, box.encrypt(value.encode())))
    db.commit()

BOT_TOKEN = get_token("bot")

def user(x_init_data: str = Header("")):
    data = dict(parse_qsl(x_init_data, keep_blank_values=True))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    good = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(got.encode(), good.encode()) or time.time() - int(data.get("auth_date", 0)) > 86400:
        raise HTTPException(401, "ورود نامعتبر")
    return json.loads(data["user"])

def admin(u=Depends(user)):
    if not is_admin(u["id"]):
        raise HTTPException(403, "دسترسی نداری")
    return u

def is_admin(uid):
    return uid == ADMIN or bool(db.execute("select 1 from admins where id=?", (uid,)).fetchone())

def boss(u=Depends(user)):
    if u["id"] != ADMIN:
        raise HTTPException(403, "فقط سوپر ادمین")
    return u

api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

@api.get("/")
def index():
    return HTMLResponse(INDEX_HTML)

@api.get("/app.js")
def js():
    return Response(APP_JS, media_type="text/javascript")

def num(key):
    try:
        return float(get_token(key) or 0)
    except ValueError:
        return 0

BOT = None

for col in ("toman integer", "hash text", "file_id text"):
    if col.split()[0] not in [r[1] for r in db.execute("pragma table_info(requests)")]:
        db.execute(f"alter table requests add column {col}")
db.commit()

def admin_ids():
    return {ADMIN, *(x[0] for x in db.execute("select id from admins"))}

@api.post("/api/pay")
async def pay(amount: float, request: Request, u=Depends(user)):
    rate = num("rate")
    if not get_token("card") or rate <= 0:
        raise HTTPException(400, "پرداخت هنوز فعال نشده")
    if not (math.isfinite(amount) and 0 < amount <= 1_000_000) or amount < num("minpay"):
        raise HTTPException(400, f"حداقل شارژ {num('minpay'):g} اعتباره")
    img = b""
    async for chunk in request.stream():
        img += chunk
        if len(img) > 8_000_000:
            raise HTTPException(400, "حجم عکس باید کمتر از ۸ مگابایت باشه")
    if not img.startswith((b"\xff\xd8\xff", b"\x89PNG")):
        raise HTTPException(400, "رسید باید عکس JPG یا PNG باشه")
    digest = hashlib.sha256(img).hexdigest()
    if db.execute("select 1 from requests where hash=? and status!='no'", (digest,)).fetchone():
        raise HTTPException(400, "این رسید قبلاً ثبت شده")
    if db.execute("select count(*) from requests where user_id=? and status='pending'", (u["id"],)).fetchone()[0] >= 3:
        raise HTTPException(400, "۳ درخواست در انتظار داری؛ صبر کن بررسی بشن")
    me(u)
    rid = db.execute("insert into requests(user_id,amount,method,ref,at,toman,hash) values(?,?,'card','',?,?,?)",
                     (u["id"], amount, int(time.time()), round(amount * rate), digest)).lastrowid
    db.commit()
    photo = BufferedInputFile(img, "receipt.jpg")
    sent = False
    for a in admin_ids():
        try:
            msg = await BOT.send_photo(a, photo, caption=request_text(rid), reply_markup=request_buttons(rid))
            photo = msg.photo[-1].file_id
            db.execute("update requests set file_id=? where id=?", (photo, rid))
            db.commit()
            sent = True
        except Exception:
            pass  # admin has not started the bot
    if not sent:
        db.execute("delete from requests where id=?", (rid,))
        db.commit()
        raise HTTPException(502, "رسید ارسال نشد؛ دوباره امتحان کن یا به پشتیبانی پیام بده")
    return {"ok": True}

@api.get("/api/history")
def history(u=Depends(user)):
    return db.execute("select amount,toman,status,at from requests where user_id=? order by id desc limit 5", (u["id"],)).fetchall()

async def send_receipt(chat, rid):
    row = db.execute("select file_id,status from requests where id=?", (rid,)).fetchone()
    if row and row[0]:
        await BOT.send_photo(chat, row[0], caption=request_text(rid),
                             reply_markup=request_buttons(rid) if row[1] == "pending" else None)
    elif row:
        await BOT.send_message(chat, request_text(rid), reply_markup=request_buttons(rid))

@api.post("/api/admin/receipt")
async def receipt(id: int, a=Depends(admin)):
    await send_receipt(a["id"], id)
    return {"ok": True}

def request_text(rid):
    uid, amount, toman = db.execute("select user_id,amount,toman from requests where id=?", (rid,)).fetchone()
    return (f"🧾 درخواست شارژ #{rid}\nکاربر: {uid}\nمقدار: {amount:g} اعتبار\n"
            f"مبلغ: {toman or 0:,} تومان\n\nقبل از تأیید، واریز رو توی حسابت چک کن.")

def request_buttons(rid):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ تأیید", callback_data=f"pay:ok:{rid}", style="success"),
        InlineKeyboardButton(text="❌ رد", callback_data=f"pay:no:{rid}", style="danger")]])

async def decide(c, verdict, rid):
    result = settle(rid, verdict == "ok", c.from_user.id)
    if not result:
        return await c.answer("قبلاً بررسی شده.", show_alert=True)
    await c.answer(result[2])
    done = f"{request_text(rid)}\n\n{result[2]}"
    await (c.message.edit_caption(caption=done) if c.message.photo else c.message.edit_text(done))
    await tell(rid, *result)

@api.get("/api/me")
def me(u=Depends(user)):
    name = u.get("first_name", "")
    db.execute("insert into users(id,name) values(?,?) on conflict(id) do update set name=excluded.name", (u["id"], name))
    db.commit()
    balance = db.execute("select balance from users where id=?", (u["id"],)).fetchone()[0]
    return {"id": u["id"], "name": name, "balance": balance, "admin": is_admin(u["id"]), "super": u["id"] == ADMIN,
            "support": get_token("support"), "card": get_token("card"),
            "holder": get_token("holder"),
            "minpay": num("minpay"), "rate": num("rate")}

@api.get("/api/tokens")
def tokens(_=Depends(boss)):
    return {k: ("•••• " + get_token(k)[-4:] if get_token(k) else "ثبت نشده") for k in ("bot", "ads")}

class Token(BaseModel):
    kind: str
    value: str

@api.post("/api/tokens")
async def save(t: Token, _=Depends(boss)):
    value = t.value.strip()
    if t.kind not in ("bot", "ads") or not value or any(c.isspace() for c in value) or not value.isascii() or (t.kind == "bot" and any(c in value for c in "/?#")):
        raise HTTPException(400, "مقدار نامعتبر")
    async with httpx.AsyncClient(timeout=15, transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0")) as c:  # IPv4 only
        try:
            if t.kind == "bot":
                r = await c.get(f"https://api.telegram.org/bot{value}/getMe")
            else:
                r = await c.post("https://promoteapi.telegram.org/getCurrentAccount",
                                 headers={"Authorization": f"Bearer {value}"}, json={})
            data = r.json()
            ok = r.status_code == 200 and data.get("ok")
            reason = str(data.get("error") or data.get("description") or f"HTTP {r.status_code}")[:200]
        except (httpx.HTTPError, ValueError) as e:
            ok, reason = False, "پاسخ نامعتبر یا قطعی اتصال: " + type(e).__name__
    if not ok:
        raise HTTPException(400, f"تست توکن رد شد: {reason}")
    set_token(t.kind, value)
    if t.kind == "bot":
        asyncio.get_running_loop().call_later(1, os._exit, 0)  # systemd restarts it
    return {"ok": True}

KEYS = ("support", "card", "holder", "minpay", "rate", "welcome")

@api.get("/api/admin")
def panel(_=Depends(admin)):
    rows = lambda q: db.execute(q).fetchall()
    count, total = db.execute("select count(*), coalesce(sum(balance),0) from users").fetchone()
    return {"count": count, "total": total,
            "users": rows("select id,name,balance from users order by rowid desc limit 50"),
            "requests": rows("select id,user_id,amount,toman from requests where status='pending' order by id limit 30"),
            "channels": rows("select id,title,username from channels order by id"),
            "admins": [r[0] for r in rows("select id from admins")],
            "settings": {k: get_token(k) for k in KEYS}}

class Setting(BaseModel):
    key: str
    value: str

@api.post("/api/admin/set")
def set_value(s: Setting, a=Depends(admin)):
    if s.key in ("card", "holder") and a["id"] != ADMIN:
        raise HTTPException(403, "فقط سوپر ادمین")
    value = s.value.strip()[:1000]
    if s.key not in KEYS:
        raise HTTPException(400, "تنظیم ناشناخته")
    try:
        if s.key == "support" and value:
            value = clean_username(value)
        if s.key in ("minpay", "rate") and value:
            value = f"{abs(float(value)):.12g}"
    except ValueError:
        raise HTTPException(400, "مقدار درست نیست")
    set_token(s.key, value)
    return {"ok": True}

class Channel(BaseModel):
    title: str = ""
    username: str = ""
    delete: int = 0

@api.post("/api/admin/channel")
def channel(c: Channel, _=Depends(admin)):
    if c.delete:
        db.execute("delete from channels where id=?", (c.delete,))
    else:
        try:
            name = clean_username(c.username.strip())
        except ValueError:
            raise HTTPException(400, "یوزرنیم درست نیست")
        if not c.title.strip():
            raise HTTPException(400, "اسم دکمه رو بنویس")
        db.execute("insert into channels(title,username) values(?,?)", (c.title.strip()[:40], name))
    db.commit()
    return {"ok": True}

class Decision(BaseModel):
    id: int
    ok: bool

@api.post("/api/admin/decide")
async def decide_api(d: Decision, a=Depends(admin)):
    result = settle(d.id, d.ok, a["id"])
    if not result:
        raise HTTPException(400, "قبلاً بررسی شده")
    await tell(d.id, *result)
    return {"ok": True}

def settle(rid, ok, by):
    if not db.execute("update requests set status=? where id=? and status='pending'", ("ok" if ok else "no", rid)).rowcount:
        return None
    uid, amount = db.execute("select user_id,amount from requests where id=?", (rid,)).fetchone()
    if ok:
        db.execute("update users set balance=balance+? where id=?", (amount, uid))
        db.execute("insert into ledger values(?,?,?,?)", (int(time.time()), by, uid, amount))
    db.commit()
    return uid, amount, "✅ تأیید شد" if ok else "❌ رد شد"

async def tell(rid, uid, amount, done):
    try:
        await BOT.send_message(uid, f"درخواست شارژ #{rid} ({amount:g} اعتبار): {done}")
    except Exception:
        pass

class Charge(BaseModel):
    id: int
    amount: float

@api.post("/api/admin/balance")
def charge(c: Charge, a=Depends(admin)):
    if not math.isfinite(c.amount):
        raise HTTPException(400, "مقدار نامعتبر")
    cur = db.execute("update users set balance=balance+? where id=? and balance+?>=0", (c.amount, c.id, c.amount))
    if not cur.rowcount:
        raise HTTPException(400, "کاربر پیدا نشد یا موجودی منفی می‌شه")
    db.execute("insert into ledger values(?,?,?,?)", (int(time.time()), a["id"], c.id, c.amount))
    db.commit()
    return {"ok": True}

class Member(BaseModel):
    id: int
    remove: bool = False

@api.post("/api/admin/admins")
def admins(m: Member, _=Depends(boss)):
    db.execute("delete from admins where id=?" if m.remove else "insert or ignore into admins values(?)", (m.id,))
    db.commit()
    return {"ok": True}

dp = Dispatcher()

def keyboard(uid):
    def app(text, tab, **kw):
        return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=f"{URL}/?tab={tab}"), **kw)
    rows = [[app("ثبت تبلیغ 🚀", "new", style="primary")],
            [app("پروفایل من 👤", "me"), app("تبلیغات من 👀", "ads")]]
    chans = [InlineKeyboardButton(text=t, url=f"https://t.me/{n}")
             for t, n in db.execute("select title,username from channels order by id")]
    rows += [chans[i:i + 2] for i in range(0, len(chans), 2)]
    s = get_token("support")
    rows.append([InlineKeyboardButton(text="پشتیبانی 💬", url=f"https://t.me/{s}") if s
                 else InlineKeyboardButton(text="پشتیبانی 💬", callback_data="nosupport")])
    if is_admin(uid):
        rows.append([InlineKeyboardButton(text="مدیریت ⚙️", callback_data="adm", style="success")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

@dp.message(CommandStart())
async def start(m: Message):
    u = m.from_user
    db.execute("insert or ignore into users(id,name) values(?,?)", (u.id, u.first_name))
    db.commit()
    custom = get_token("welcome")
    body = html.escape(custom) if custom else (
        "<blockquote>🚀 با تل ادز راحت و بی‌دردسر توی تلگرام تبلیغ کن</blockquote>\n"
        "<blockquote>✋ تبلیغ در #کانال‌ها ، #ربات‌ها و #جستجو</blockquote>")
    await m.answer(f"سلام <b>{html.escape(u.first_name)}</b> عزیز، به تل ادز خوش اومدی 👋\n\n{body}",
                   parse_mode="HTML", reply_markup=keyboard(u.id))

# ===== مدیریت داخل ربات =====
db.execute("create table if not exists channels(id integer primary key, title text, username text)")
for old_key, old_title in (("ch_fa", "کانال فارسی 🇮🇷"), ("ch_en", "کانال انگلیسی 🇬🇧"), ("community", "کامیونیتی 🗨")):
    if get_token(old_key):
        db.execute("insert into channels(title,username) values(?,?)", (old_title, get_token(old_key)))
        set_token(old_key, "")
db.commit()
pending = {}

def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)

def menu(*rows, back=True):
    return InlineKeyboardMarkup(inline_keyboard=list(rows) + ([[btn("🔙 برگشت", "adm")]] if back else []))

def section(name, uid):
    if name == "adm":
        mark = lambda ok: "🟢" if ok else "🔴"
        one = lambda q: db.execute(q).fetchone()[0]
        text = ("⚙️ پنل مدیریت تل ادز\n━━━━━━━━━━━━━━\n"
                f"👤 کاربرها: {one('select count(*) from users')}\n"
                f"""🧾 درخواست در انتظار: {one("select count(*) from requests where status='pending'")}\n"""
                f"📢 کانال‌ها: {one('select count(*) from channels')}\n━━━━━━━━━━━━━━\n"
                f"{mark(get_token('support'))} پشتیبانی (ربات و مینی‌اپ)\n"
                f"{mark(get_token('card') and num('rate') > 0)} پرداخت\n"
                f"{mark(get_token('ads'))} توکن ادز")
        pay_btn = InlineKeyboardButton(text="💳 پرداخت", callback_data="m:money", style="primary")
        rows = [[pay_btn, btn("🧾 درخواست‌ها", "m:req")],
                [btn("📢 کانال‌ها", "m:ch"), btn("💬 پشتیبانی", "m:sup")],
                [btn("👤 کاربرها", "m:users"), btn("📝 متن‌ها", "m:text")],
                [btn("📊 آمار", "m:stats")] + ([btn("👮 ادمین‌ها", "m:team")] if uid == ADMIN else [])]
        return text, menu(*rows, back=False)
    if name == "ch":
        rows = [[btn("❌ " + t, f"del:{i}")] for i, t in db.execute("select id,title from channels order by id")]
        return "📢 کانال‌ها\nبرای حذف روی اسمش بزن.", menu(*rows, [btn("➕ افزودن کانال", "set:chname")])
    if name == "sup":
        return f"💬 پشتیبانی ربات و مینی‌اپ\n\nآیدی فعلی: {get_token('support') or 'ثبت نشده'}", menu([btn("✏️ تغییر آیدی", "set:support")])
    if name == "money":
        show = lambda k: get_token(k) or "خالی"
        return (f"💳 تنظیمات پرداخت\n\nکارت: {show('card')}\nصاحب کارت: {show('holder')}\n"
                f"حداقل شارژ: {num('minpay'):g}\nقیمت هر اعتبار (تومان): {num('rate'):g}",
                menu([btn("شماره کارت", "set:card"), btn("صاحب کارت", "set:holder")],
                     [btn("حداقل شارژ", "set:minpay"), btn("قیمت اعتبار", "set:rate")]))
    if name == "req":
        rows = [[btn(f"#{i} | {a:g} | {u}", f"req:{i}")] for i, u, a in db.execute(
            "select id,user_id,amount from requests where status='pending' order by id limit 10")]
        return ("🧾 درخواست‌های در انتظار" if rows else "درخواست تازه‌ای نیست."), menu(*rows)
    if name == "users":
        lines = "\n".join(f"{i} | {n} | {b:g}" for i, n, b in db.execute(
            "select id,name,balance from users order by rowid desc limit 20"))
        return "👤 آخرین کاربرها (آیدی | اسم | موجودی)\n" + lines, menu([btn("➕ شارژ / کسر دستی", "set:charge")])
    if name == "text":
        return "📝 متن‌ها", menu([btn("👋 متن خوش‌آمد", "set:welcome")])
    if name == "stats":
        n, total = db.execute("select count(*), coalesce(sum(balance),0) from users").fetchone()
        return f"📊 کاربرها: {n}\nمجموع موجودی: {total}", menu()
    ids = "\n".join(str(r[0]) for r in db.execute("select id from admins")) or "ادمین دیگه‌ای نیست."
    return "👮 ادمین‌ها\n" + ids, menu([btn("➕ افزودن", "set:addadmin"), btn("➖ حذف", "set:deladmin")])

HINTS = {"chname": "اسم دکمه‌ی کانال رو بفرست.", "support": "آیدی پشتیبان رو بفرست. (برای پاک کردن: -)",
         "card": "شماره کارت رو بفرست. (پاک کردن: -)", "holder": "اسم صاحب کارت رو بفرست. (پاک کردن: -)",
         "wallet": "آدرس کیف پول و اسم شبکه رو بفرست. (پاک کردن: -)",
         "minpay": "حداقل شارژ (عدد) رو بفرست.", "rate": "قیمت هر اعتبار به تومان (عدد) رو بفرست.", "welcome": "متن خوش‌آمد رو بفرست. (متن پیش‌فرض: -)",
         "charge": "آیدی عددی و مقدار رو با فاصله بفرست:\n123456789 20",
         "addadmin": "آیدی عددی ادمین رو بفرست.", "deladmin": "آیدی عددی ادمین رو بفرست."}

@dp.callback_query()
async def on_button(c: CallbackQuery):
    uid, data = c.from_user.id, c.data or ""
    if data == "nosupport":
        return await c.answer("پشتیبانی هنوز تنظیم نشده.", show_alert=True)
    if not is_admin(uid) or c.message.chat.type != "private":
        return await c.answer("دسترسی نداری", show_alert=True)
    if uid != ADMIN and data in ("m:team", "set:addadmin", "set:deladmin", "set:card", "set:holder"):
        return await c.answer("فقط سوپر ادمین", show_alert=True)
    if data.startswith("pay:"):
        _, verdict, rid = data.split(":")
        return await decide(c, verdict, int(rid))
    await c.answer()
    pending.pop(uid, None)
    if data.startswith("req:"):
        rid = int(data[4:])
        return await send_receipt(c.message.chat.id, rid)
    if data.startswith("set:"):
        key = data[4:]
        pending[uid] = (key, "")
        return await c.message.answer(HINTS[key] + "\nانصراف: /cancel")
    if data.startswith("del:"):
        db.execute("delete from channels where id=?", (int(data[4:]),))
        db.commit()
        data = "m:ch"
    text, kb = section(data.removeprefix("m:"), uid)
    if data == "adm" and "مدیریت" not in (c.message.text or ""):
        await c.message.answer(text, reply_markup=kb)
    else:
        await c.message.edit_text(text, reply_markup=kb)

def clean_username(text):
    name = text.removeprefix("https://t.me/").lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", name):
        raise ValueError
    return name

@dp.message(lambda m: m.from_user.id in pending and m.text and m.chat.type == "private")
async def on_value(m: Message):
    uid, text = m.from_user.id, m.text.strip()
    key, extra = pending.pop(uid)
    if text == "/cancel" or not is_admin(uid):
        return await m.answer("لغو شد.")
    back = "adm"
    try:
        if key == "chname":
            pending[uid] = ("chuser", text[:40])
            return await m.answer("حالا یوزرنیم یا لینک عمومی کانال رو بفرست.")
        if key == "chuser":
            db.execute("insert into channels(title,username) values(?,?)", (extra, clean_username(text)))
            db.commit()
            back = "ch"
        elif key in ("support", "card", "welcome", "holder", "minpay", "rate"):
            value = "" if text == "-" else text[:1000]
            if key in ("minpay", "rate") and value not in ("", "-"):
                value = f"{abs(float(value)):.12g}"
            set_token(key, clean_username(value) if key == "support" and value else value)
            back = {"support": "sup", "welcome": "text"}.get(key, "money")
        elif key == "charge":
            target, amount = text.split()
            charge(Charge(id=int(target), amount=float(amount)), {"id": uid})
            back = "users"
        elif uid == ADMIN:
            admins(Member(id=int(text), remove=key == "deladmin"), None)
            back = "team"
    except (ValueError, HTTPException):
        pending[uid] = (key, extra)
        return await m.answer("مقدار درست نیست. دوباره بفرست یا /cancel")
    title, kb = section(back, uid)
    await m.answer("✅ ذخیره شد.\n\n" + title, reply_markup=kb)

async def main():
    global BOT
    bot = BOT = Bot(BOT_TOKEN)
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="تل ادز", web_app=WebAppInfo(url=URL)))
    server = uvicorn.Server(uvicorn.Config(api, host="127.0.0.1", port=int(os.getenv("PORT", "8010"))))
    polling = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    await server.serve()
    polling.cancel()

# ===== ظاهر مینی‌اپ =====
INDEX_HTML = r'''<!doctype html>
<html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>TelAds | تل ادز</title>
<meta name="claude:search" content="TelAds is a demo of a Persian Telegram ads mini app. You can fill in an ad with targeting, budget and live preview, see your ads, and top up a demo balance. Right-to-left, mobile cards with a floating bottom menu.">
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;600;700;900&display=swap" rel="stylesheet">
<style>
:root{--bg:#eef0fb;--card:#fff;--ink:#181a3a;--mute:#676a8c;--main:#4b3df0;--line:#dcdef2;--soft:#f5f6fd;box-sizing:border-box;padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px);color-scheme:light}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#111230;--card:#1b1d45;--ink:#eef0ff;--mute:#a3a6cc;--main:#8a80ff;--line:#2e3163;--soft:#15173a;color-scheme:dark}}
:root[data-theme=dark]{--bg:#111230;--card:#1b1d45;--ink:#eef0ff;--mute:#a3a6cc;--main:#8a80ff;--line:#2e3163;--soft:#15173a;color-scheme:dark}
*{box-sizing:border-box;margin:0}[hidden]{display:none!important}
body{background:var(--bg);color:var(--ink);font:15px/1.8 Vazirmatn,Tahoma,sans-serif}
main{max-width:460px;margin:auto;padding:14px 14px 120px}
header,.row{display:flex;justify-content:space-between;align-items:center;gap:8px}
h1{font-size:28px;font-weight:900;text-align:center;margin:14px 0}
h2{font-size:16px;font-weight:900;margin-bottom:10px}
h2 button{width:26px;height:26px;padding:0;border-radius:50%;margin-inline-start:8px;line-height:1}
.card{background:var(--card);border:1px solid var(--line);border-radius:24px;padding:16px;margin-top:14px}
.help,small,.mute{color:var(--mute);font-size:13px;display:block}
input,textarea,button,select{font:inherit;color:inherit}
button{cursor:pointer;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:9px 12px}
.f{width:100%;background:var(--soft);border:1px solid var(--line);border-radius:14px;padding:11px 12px;margin-top:8px}
:focus-visible{outline:3px solid #ffb020}
.g{display:grid;gap:8px;grid-template-columns:repeat(4,1fr);margin-top:8px}.g2{grid-template-columns:1fr 1fr}
.on,.cta{background:linear-gradient(100deg,#5b4bff,#b847c4)!important;color:#fff!important;border-color:transparent}
.cta{width:100%;font-weight:600;padding:14px;margin-top:12px;border-radius:18px}
label.opt{display:flex;gap:10px;align-items:center;margin-top:8px}
input[type=checkbox],input[type=radio]{width:20px;height:20px;accent-color:var(--main);flex:none}
.up{display:block;text-align:center;border:2px dashed var(--main);border-radius:18px;padding:22px;color:var(--main);cursor:pointer}
#media{max-width:100%;border-radius:10px;margin-top:8px}
.msg{border-inline-start:4px solid var(--main);background:var(--soft);border-radius:14px;padding:12px;overflow-wrap:anywhere}
.go{border-top:1px solid var(--line);text-align:center;color:var(--main);margin-top:8px;padding-top:6px}
nav{position:fixed;bottom:calc(10px + env(safe-area-inset-bottom,0px));left:12px;right:12px;max-width:430px;margin:auto;display:flex;gap:4px;background:var(--card);border:1px solid var(--line);border-radius:26px;padding:8px;box-shadow:0 12px 30px -12px #0007}
nav button{flex:1;border:0;font-size:13px;padding:8px 2px}
h1,h2,b{font-weight:700}
.ava{width:72px;height:72px;border-radius:50%;background:linear-gradient(135deg,#5b4bff,#e0489e);color:#fff;display:grid;place-items:center;font-size:30px;flex:none}
.who{display:flex;gap:14px;align-items:center}
.tag{display:inline-block;border:1px solid var(--line);border-radius:12px;padding:0 10px;font-size:13px;margin-inline-end:6px}
.wal{background:var(--soft);border-radius:18px;padding:14px;margin-top:14px}.wal .cta{width:auto;margin:0;padding:11px 16px}
.two{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px}
.tile{text-align:start;border-radius:22px;padding:16px}
.tile i,.line i{font-style:normal;width:46px;height:46px;border-radius:14px;background:color-mix(in srgb,var(--c) 16%,transparent);color:var(--c);display:grid;place-items:center;font-size:22px;flex:none}
.line{display:flex;gap:12px;align-items:center;width:100%;text-align:start;border:0;border-bottom:1px solid var(--line);border-radius:0;padding:14px 4px;color:inherit;text-decoration:none}
details.line{display:block}details summary{display:flex;gap:12px;align-items:center;cursor:pointer;list-style:none;font-weight:700}details summary::-webkit-details-marker{display:none}details summary::after{content:'‹';margin-inline-start:auto;font-size:22px}details[open] summary::after{transform:rotate(-90deg)}details p{color:var(--mute);margin-top:10px}
.empty{text-align:center}.hero{font-size:76px;line-height:1.4}.three{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:14px 0}.three span{border:1px solid var(--line);border-radius:18px;padding:10px 4px;font-size:12px}.soft{display:block;margin:10px auto 0}
</style></head><body>
<main>
<header><button id="bal"></button><button id="theme">تم روشن / تاریک</button></header>

<section id="new">
<h1>ایجاد تبلیغ جدید</h1>
<div class="card" id="low">موجودی کافی نیست. <button data-go="me">شارژ حساب</button></div>
<div class="card"><h2>هدف تبلیغ<button data-h="تبلیغت کجا دیده بشه.">؟</button></h2><div class="g g2" id="goal"><button class="on">کانال‌ها</button><button>ربات‌ها</button><button>جستجو</button><button>کاربران</button></div></div>
<div class="card"><h2>عنوان تبلیغ<button data-h="اسم کوتاه تبلیغ.">؟</button></h2><input class="f" id="t" maxlength="32" placeholder="عنوان را وارد کن"></div>
<div class="card"><h2>متن تبلیغ<button data-h="حداکثر ۱۶۰ حرف.">؟</button></h2><button id="ai">پیشنهاد متن آماده</button><textarea class="f" id="x" rows="4" maxlength="160" placeholder="متن تبلیغ"></textarea><small id="n"></small></div>
<div class="card"><h2>آدرس تبلیغ<button data-h="لینک کانال یا رباتت.">؟</button></h2><input class="f" id="l" dir="ltr" placeholder="https://t.me/..."><label class="opt"><input type="checkbox" id="ava">نمایش عکس پروفایل در تبلیغ</label></div>
<div class="card"><h2>عکس یا ویدیو<button data-h="اختیاریه.">؟</button></h2><label class="up">آپلود عکس یا ویدیو<input type="file" id="file" accept="image/*,video/*" hidden></label><small id="fname"></small></div>
<div class="card"><h2>وضعیت اولیه<button data-h="بعد از تأیید تلگرام چی بشه.">؟</button></h2><label class="opt"><input type="radio" name="st" value="فعال" checked>فعال بشه</label><label class="opt"><input type="radio" name="st" value="متوقف">متوقف بمونه</label></div>
<div class="card"><h2>بازدید روزانه هر کاربر<button data-h="هر نفر روزی چند بار ببینه.">؟</button></h2><div class="g" id="freq"><button class="on">۱</button><button>۲</button><button>۳</button><button>۴</button></div></div>
<div class="card"><h2>پیش‌نمایش</h2><div class="msg"><small>تبلیغ</small><b id="pt"></b><div id="px"></div><img id="media" alt="" hidden><div class="go" id="pg"></div></div></div>
<div class="card"><h2 id="tl"></h2><textarea class="f" id="inc" rows="3" dir="auto"></textarea></div>
<div class="card"><h2>زبان‌ها</h2><select class="f"><option>همه (اختیاری)</option><option>فارسی</option><option>انگلیسی</option><option>عربی</option></select></div>
<div class="card"><h2>دسته‌بندی‌های هدف</h2><select class="f cat"></select></div>
<div class="card"><h2>دسته‌بندی‌های مستثنا</h2><select class="f cat"></select></div>
<div class="card"><h2>کانال‌های مستثنا</h2><textarea class="f" rows="3" placeholder="یوزرنیم، هر خط یکی (اختیاری)"></textarea></div>
<div class="card"><h2>بودجه<button data-h="مبلغی که برای این تبلیغ کنار می‌ذاری.">؟</button></h2><input class="f" id="b" type="number" min="1" inputmode="decimal" placeholder="بودجه (اعتبار)"><div class="g" id="pct"><button data-p=".25">٪۲۵</button><button data-p=".5">٪۵۰</button><button data-p=".75">٪۷۵</button><button data-p="1">٪۱۰۰</button></div><input class="f" type="number" min="0" placeholder="محدودیت روزانه (اختیاری)"></div>
<div class="card"><h2>هزینه هر ۱۰۰۰ بازدید<button data-h="CPM بالاتر، شانس نمایش بیشتر.">؟</button></h2><div class="row"><button id="minus">−</button><b id="cv"></b><button id="plus">+</button></div><small id="views"></small></div>
<div class="card"><label class="opt"><input type="checkbox" id="ok">قوانین تبلیغات تلگرام رو خوندم و قبول دارم</label><button class="cta" id="send">ایجاد تبلیغ</button></div>
</section>

<section id="ads" hidden><div class="row" style="margin-top:14px"><span class="tag">📣 تبلیغات</span><span class="tag" style="color:#0f9f6e">● آماده برای شروع</span></div><div id="list"><div class="card empty"><div class="hero">📢</div><h2>هنوز تبلیغی ثبت نکردی</h2><p class="mute">اولین کمپینت رو بساز و پیامت رو به کاربرای تلگرام نشون بده.</p><div class="three"><span>🎯<br>هدفمندی دقیق</span><span>✅<br>بررسی تلگرام</span><span>📊<br>پیگیری وضعیت</span></div><button class="cta" data-go="new">🚀 ایجاد تبلیغ</button><button class="soft" data-go="me" data-s="calc">✨ بودجه‌ت چند بازدید می‌ده؟</button><button class="soft" data-go="me" data-s="tpl">📚 قالب‌های تبلیغ</button></div></div></section>
<section id="guide" hidden><h2 style="margin-top:18px">📖 راهنما</h2><div class="card"><details class="line"><summary><i style="--c:#0ea5e9">＋</i>راهنمای ثبت تبلیغ</summary><p>هدف رو انتخاب کن، عنوان و متن و لینک رو بنویس، بودجه و CPM رو تعیین کن، قوانین رو تأیید کن و ثبت کن.</p></details><details class="line"><summary><i style="--c:#10b981">▣</i>راهنمای شارژ حساب</summary><p>از پروفایل «شارژ حساب» رو بزن. مبلغ رو کارت به کارت کن، عکس رسید رو بفرست و منتظر تأیید بمون.</p></details><details class="line"><summary><i style="--c:#7c6cff">⋲</i>راهنمای دعوت دیگران</summary><p>لینک دعوتت توی پروفایله. لینک فعلی نمونه‌ست و پاداشش بعد از وصل شدن ربات فعال می‌شه.</p></details><details class="line"><summary><i style="--c:#f59e0b">⛨</i>راهنمای خطاها</summary><p>«موجودی کافی نیست»: حساب رو شارژ کن یا بودجه رو کم کن. «لینک ناقص»: آدرس باید با https://t.me/ شروع بشه.</p></details></div></section>
<section id="me" hidden>
<div class="card"><div class="who"><div class="ava">ت</div><div><h2 id="uname">کاربر تل‌ادز</h2><span class="tag">ID: 123456789</span><span class="tag">● فعال</span></div></div><div class="row wal"><div><small>موجودی حساب تبلیغات</small><b id="pbal"></b></div><button class="cta" data-s="charge">+ شارژ حساب</button></div></div>
<div class="two"><div class="card"><b>۰</b><small>کاربران دعوت‌شده</small></div><div class="card"><b>۰ اعتبار</b><small>پاداش دعوت</small></div></div>
<h2 style="margin-top:18px">تبلیغات</h2>
<div class="two"><button class="tile" data-s="charge"><i style="--c:#0ea5e9">＋</i><b>شارژ حساب</b><small>خرید اعتبار</small></button><button class="tile" data-s="send"><i style="--c:#7c6cff">⇄</i><b>انتقال اعتبار</b><small>به کاربران دیگه</small></button><button class="tile" data-s="tpl"><i style="--c:#f59e0b">❖</i><b>قالب‌های تبلیغ</b><small>متن‌های آماده</small></button><button class="tile" data-s="invite"><i style="--c:#10b981">⋲</i><b>دعوت دوستان</b><small>اعتبار هدیه بگیر</small></button></div>
<div class="card" id="sheet" hidden>
<div data-p2="charge"><h2>شارژ آزمایشی</h2><small>پول واقعی نمی‌گیره.</small><button class="cta" id="top">افزودن ۲۰ اعتبار</button></div>
<div data-p2="send"><h2>انتقال اعتبار</h2><input class="f" id="to" inputmode="numeric" placeholder="آیدی عددی گیرنده"><input class="f" id="amt" type="number" placeholder="مقدار"><button class="cta" id="give">انتقال</button></div>
<div data-p2="tpl"><h2>قالب‌ها</h2><button class="f tpl">تخفیف ویژه‌ی این هفته رو از دست نده!</button><button class="f tpl">هر روز یه نکته‌ی کاربردی، همین‌جا.</button></div>
<div data-p2="invite"><h2>لینک دعوت (نمونه)</h2><input class="f" dir="ltr" readonly value="https://t.me/YourBot?start=ref123"></div>
<div data-p2="edit"><h2>ویرایش پروفایل</h2><input class="f" id="newname" maxlength="30" placeholder="اسم نمایشی"><input class="f" type="email" dir="ltr" placeholder="email"></div>
<div data-p2="calc"><h2>محاسبه‌گر بازدید</h2><input class="f" id="coins" type="number" value="100"><small id="calc"></small></div>
</div>
<h2 style="margin-top:18px">پروفایل</h2>
<div class="card"><button class="line" data-s="edit"><i style="--c:#7c6cff">☺</i><span><b>ویرایش پروفایل</b><small>اسم و ایمیل</small></span></button><button class="line" data-s="calc"><i style="--c:#0ea5e9">✦</i><span><b>بودجه‌ت چند بازدید می‌ده؟</b><small>محاسبه‌گر</small></span></button><button class="line" data-h="آیدی پشتیبانی هنوز تنظیم نشده."><i style="--c:#10b981">☎</i><span><b>پشتیبانی آنلاین</b><small>ارتباط با ما</small></span></button><a class="line" href="https://ads.telegram.org/tos" target="_blank" rel="noopener"><i style="--c:#f59e0b">⛨</i><span><b>شرایط استفاده</b><small>Telegram Ad Platform Terms</small></span></a></div>
</section>
<p class="card" id="note" role="status" hidden></p>
</main>
<nav><button data-go="me">پروفایل</button><button data-go="guide">راهنما</button><button data-go="new" class="on">ثبت تبلیغ</button><button data-go="ads">تبلیغات من</button></nav>
<script>
const $=i=>document.getElementById(i),all=s=>document.querySelectorAll(s),fa=n=>n.toLocaleString('fa-IR');
let bal=0,cpm=2,timer,count=0;
const say=m=>{$('note').textContent=m;$('note').hidden=false;$('note').style.cssText='position:fixed;bottom:90px;left:14px;right:14px;max-width:430px;margin:auto';clearTimeout(timer);timer=setTimeout(()=>$('note').hidden=true,3000)};
const goals={'کانال‌ها':['کانال‌های هدف','مشاهده کانال'],'ربات‌ها':['ربات‌های هدف','باز کردن ربات'],'جستجو':['کلمات جستجو','مشاهده'],'کاربران':['موقعیت و علاقه‌مندی کاربران','مشاهده']};
let goal='کانال‌ها';
all('.cat').forEach(s=>['انتخاب (اختیاری)','تکنولوژی','فروشگاه','آموزش','سرگرمی','خبر'].forEach(o=>s.add(new Option(o))));
function draw(){
 $('pt').textContent=$('t').value||'عنوان تبلیغ';$('px').textContent=$('x').value||'متن تبلیغ اینجا دیده می‌شه.';
 $('n').textContent=fa($('x').value.length)+' از ۱۶۰';
 $('tl').textContent=goals[goal][0];$('pg').textContent=goals[goal][1];
 $('inc').placeholder='هر خط یک مورد';
 $('cv').textContent=fa(cpm)+' اعتبار';
 $('views').textContent='تخمین: '+fa(Math.round((+$('b').value||0)/cpm*1000))+' بازدید';
 $('bal').textContent='موجودی: '+fa(bal);$('low').hidden=bal>0;
 $('pbal').textContent=fa(bal)+' اعتبار';
 $('calc').textContent='حدود '+fa(Math.round((+$('coins').value||0)/cpm*1000))+' بازدید با CPM '+fa(cpm);
 $('uname').textContent=$('newname').value.trim()||'کاربر تل‌ادز';
}
function pick(id,b){all('#'+id+' button').forEach(x=>x.classList.toggle('on',x===b))}
document.onclick=e=>{
 const b=e.target.closest('button');if(!b)return;
 if(b.dataset.h)say(b.dataset.h);
 if(b.dataset.go){['new','ads','guide','me','adm'].filter(i=>$(i)).forEach(i=>$(i).hidden=i!==b.dataset.go);all('nav button').forEach(x=>x.classList.toggle('on',x.dataset.go===b.dataset.go));scrollTo(0,0)}
 const g=b.parentElement.id;
 if(g==='goal'){goal=b.textContent;pick(g,b)}
 if(g==='freq')pick(g,b);
 if(b.dataset.p){$('b').value=bal*b.dataset.p||'';pick('pct',b)}
 if(b.id==='plus')cpm+=.5;
 if(b.id==='minus')cpm=Math.max(1,cpm-.5);
 if(b.id==='top')bal+=20;
 if(b.id==='ai')$('x').value=($('t').value||'کانال ما')+'؛ هر روز مطالب تازه و کاربردی. همین الان یه سر بزن!';
 if(b.id==='theme'){const r=document.documentElement,d=r.dataset.theme?r.dataset.theme==='dark':matchMedia('(prefers-color-scheme:dark)').matches;r.dataset.theme=d?'light':'dark'}
 if(b.id==='send'){
  const v=+$('b').value;
  if(!$('t').value.trim()||!$('x').value.trim()||!$('l').value.startsWith('https://t.me/'))say('عنوان، متن و لینک t.me رو کامل کن.');
  else if(!(v>=1))say('بودجه رو وارد کن.');
  else if(v>bal)say('موجودی کافی نیست.');
  else if(!$('ok').checked)say('اول قوانین رو تأیید کن.');
  else{bal-=v;if(!count++)$('list').textContent='';const d=document.createElement('div');d.className='card';d.textContent=$('t').value+' | '+goal+' | بودجه '+fa(v)+' | در انتظار بررسی | بعد از تأیید: '+document.querySelector('[name=st]:checked').value;$('list').prepend(d);say('تبلیغ ثبت شد.')}
 }
 draw();
};
document.oninput=draw;
document.addEventListener('click',e=>{
 const b=e.target.closest('button');if(!b)return;
 if(b.dataset.s){$('sheet').hidden=false;all('[data-p2]').forEach(d=>d.hidden=d.dataset.p2!==b.dataset.s);$('sheet').scrollIntoView({block:'center'})}
 if(b.classList.contains('tpl')){$('x').value=b.textContent;document.querySelector('nav [data-go=new]').click()}
 if(b.id==='give'){const v=+$('amt').value;if(!$('to').value.trim()||!(v>0))say('آیدی و مقدار رو وارد کن.');else if(v>bal)say('موجودی کافی نیست.');else{bal-=v;draw();say('انتقال آزمایشی انجام شد.')}}
});
$('file').onchange=e=>{const f=e.target.files[0];if(!f)return;$('fname').textContent=f.name;const img=f.type.startsWith('image/');$('media').hidden=!img;if(img){const r=new FileReader();r.onload=()=>$('media').src=r.result;r.readAsDataURL(f)}};
draw();
</script><script src="https://telegram.org/js/telegram-web-app.js"></script><script src="/app.js"></script></body></html>
'''

# ===== اتصال و پنل مدیریت =====
APP_JS = r'''(async () => {
  const tg = window.Telegram && Telegram.WebApp;
  if (!tg || !tg.initData) return;
  tg.ready(); tg.expand();
  const q = s => document.querySelector(s);
  const call = async (url, body) => {
    const r = await fetch(url, {method: body ? 'POST' : 'GET', body: body && JSON.stringify(body),
      headers: {'X-Init-Data': tg.initData, 'Content-Type': 'application/json'}});
    const j = await r.json();
    if (!r.ok) throw new Error(j.detail);
    return j;
  };
  const me = await call('/api/me');
  q('#newname').value = me.name;
  q('.who .tag').textContent = 'ID: ' + me.id;
  bal = me.balance; draw();
  const box = q('[data-p2=charge]');
  box.innerHTML = `<h2>شارژ کیف پول</h2><input class="f" type="number" inputmode="numeric" placeholder="تعداد اعتبار"><small></small>
    <div class="g"></div><div class="msg" style="margin-top:12px"><small>مبلغ واریز</small><b></b><small>کارت به کارت به</small><b dir="ltr"></b><small></small><button>کپی شماره کارت</button></div>
    <label class="up" style="margin-top:12px"><span>📎 انتخاب عکس رسید</span><input type="file" accept="image/jpeg,image/png" hidden></label>
    <button class="cta">ارسال رسید</button><h2 style="margin-top:16px">شارژهای اخیر</h2><div></div>`;
  const amt = box.querySelector('[type=number]'), file = box.querySelector('[type=file]'), presets = box.querySelector('.g'),
    [price, cardNo] = box.querySelectorAll('.msg b'), holder = box.querySelectorAll('.msg small')[2], copy = box.querySelector('.msg button'),
    send = box.querySelector('.cta'), hist = box.lastElementChild, label = box.querySelector('.up span');
  const ready = me.card && me.rate > 0, min = me.minpay || 1;
  cardNo.textContent = me.card || 'پرداخت هنوز فعال نشده'; holder.textContent = me.holder; send.disabled = !ready;
  const show = () => price.textContent = ready && +amt.value > 0 ? Math.round(me.rate * amt.value).toLocaleString('fa-IR') + ' تومان' : 'تعداد اعتبار رو وارد کن';
  for (const k of [1, 5, 10, 30]) {
    const b = presets.appendChild(Object.assign(document.createElement('button'), {textContent: (min * k).toLocaleString('fa-IR')}));
    b.onclick = () => { amt.value = min * k; show(); };
  }
  amt.value = min; amt.oninput = show; show();
  copy.onclick = () => navigator.clipboard.writeText(me.card).then(() => say('کپی شد.'), () => say('کپی نشد؛ دستی کپی کن.'));
  file.onchange = () => label.textContent = file.files[0] ? '✅ ' + file.files[0].name : '📎 انتخاب عکس رسید';
  const history = async () => {
    const rows = await call('/api/history');
    hist.textContent = rows.length ? '' : 'هنوز شارژی نداری.';
    for (const [amount, toman, status, at] of rows)
      hist.appendChild(document.createElement('div')).textContent = `${(toman || 0).toLocaleString('fa-IR')} تومان | ${new Date(at * 1000).toLocaleDateString('fa-IR')} | ${{ok: '✅ تأیید شده', no: '❌ رد شده', pending: '⏳ در انتظار'}[status]}`;
  };
  send.onclick = async () => {
    const f = file.files[0];
    if (!f) return say('اول عکس رسید رو انتخاب کن.');
    send.disabled = true;
    try {
      const r = await fetch('/api/pay?amount=' + encodeURIComponent(+amt.value), {method: 'POST', body: f, headers: {'X-Init-Data': tg.initData}});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : 'ارسال نشد؛ مقدار و حجم عکس رو چک کن.');
      file.value = ''; file.onchange(); say('رسید ارسال شد؛ منتظر تأیید باش.'); await history();
    } catch (e) { say(e.message); }
    send.disabled = false;
  };
  history().catch(() => {});
  if (me.support) {
    const b = q('#me .line[data-h]');
    b.removeAttribute('data-h');
    b.onclick = () => tg.openTelegramLink('https://t.me/' + me.support);
  }
  const open = () => { const t = new URLSearchParams(location.search).get('tab'), b = t && q(`nav [data-go="${CSS.escape(t)}"]`); if (b) b.click(); };
  if (!me.admin) return open();

  const el = (tag, parent, props = {}) => parent.appendChild(Object.assign(document.createElement(tag), props));
  const sec = el('section', q('main'), {id: 'adm', hidden: true});
  el('button', q('nav'), {textContent: 'مدیریت'}).dataset.go = 'adm';
  el('h1', sec, {textContent: 'مدیریت'});
  const stats = el('div', sec, {className: 'two'}), menu = el('div', sec, {className: 'g g2'}), body = el('div', sec);
  let d, page = 'req';
  const card = title => { const c = el('div', body, {className: 'card'}); if (title) el('h2', c, {textContent: title}); return c; };
  const field = (c, placeholder, value = '') => el('input', c, {className: 'f', placeholder, value});
  const act = async fn => { try { await fn(); say('انجام شد.'); await load(); } catch (e) { say(e.message); } };
  const button = (c, text, fn) => el('button', c, {className: 'cta', textContent: text, onclick: () => act(fn)});
  const sure = text => new Promise(ok => tg.showConfirm(text, ok));
  const settings = (title, items) => {
    const c = card(title), inputs = items.map(([key, label]) => {
      el('small', c, {textContent: label});
      return [key, field(c, label, d.settings[key])];
    });
    button(c, 'ذخیره', async () => { for (const [key, i] of inputs) await call('/api/admin/set', {key, value: i.value}); });
  };
  const pages = {
    req: ['🧾 درخواست‌ها', () => {
      if (!d.requests.length) card().textContent = 'درخواست تازه‌ای نیست.';
      for (const [id, user, amount, toman] of d.requests) {
        const c = card(`#${id} | ${amount} اعتبار`);
        el('small', c, {textContent: `کاربر ${user} | ${(toman || 0).toLocaleString('fa-IR')} تومان`});
        button(c, '🖼 ارسال رسید به چت ربات', () => call('/api/admin/receipt?id=' + id, {}));
        const row = el('div', c, {className: 'two'});
        for (const [text, ok] of [['✅ تأیید', true], ['❌ رد', false]])
          button(row, text, async () => { if (!await sure(text + ' درخواست #' + id + '؟')) throw new Error('لغو شد.'); await call('/api/admin/decide', {id, ok}); });
      }
    }],
    pay: ['💳 پرداخت', () => {
      settings('کارت به کارت', [['card', 'شماره کارت'], ['holder', 'صاحب کارت']]);
      settings('قیمت‌گذاری', [['rate', 'قیمت هر اعتبار (تومان)'], ['minpay', 'حداقل شارژ']]);
    }],
    sup: ['💬 پشتیبانی', () => {
      settings('پشتیبانی ربات و مینی‌اپ', [['support', 'آیدی (بدون @)']]);
      settings('متن‌ها', [['welcome', 'متن خوش‌آمد ربات']]);
    }],
    ch: ['📢 کانال‌ها', () => {
      const add = card('افزودن کانال'), title = field(add, 'اسم دکمه'), name = field(add, 'یوزرنیم کانال');
      button(add, 'افزودن', () => call('/api/admin/channel', {title: title.value, username: name.value}));
      for (const [id, t, u] of d.channels) {
        const c = card(t); el('small', c, {textContent: '@' + u});
        button(c, 'حذف', async () => { if (!await sure('کانال حذف بشه؟')) throw new Error('لغو شد.'); await call('/api/admin/channel', {delete: id}); });
      }
    }],
    users: ['👤 کاربرها', () => {
      const c = card('شارژ / کسر دستی'), id = field(c, 'آیدی کاربر'), amount = field(c, 'مقدار (منفی = کسر)');
      button(c, 'اعمال', async () => { if (!await sure(`${id.value} : ${amount.value} ؟`)) throw new Error('لغو شد.'); await call('/api/admin/balance', {id: +id.value, amount: +amount.value}); });
      const list = card('۵۰ کاربر آخر');
      for (const [uid, name, balance] of d.users)
        el('button', list, {className: 'line', textContent: `${name} | ${uid} | ${balance}`, onclick: () => { id.value = uid; amount.focus(); }});
    }]
  };
  if (me.super) {
    pages.team = ['👮 ادمین‌ها', () => {
      const c = card('ادمین‌ها'); el('small', c, {textContent: d.admins.join('، ') || 'ادمین دیگه‌ای نیست.'});
      const id = field(c, 'آیدی عددی');
      button(c, 'افزودن', () => call('/api/admin/admins', {id: +id.value}));
      button(c, 'حذف', () => call('/api/admin/admins', {id: +id.value, remove: true}));
    }];
    pages.keys = ['🔑 توکن‌ها', () => {
      for (const [kind, label] of [['bot', 'توکن ربات'], ['ads', 'توکن ادز']]) {
        const c = card(label), st = el('small', c), input = field(c, 'توکن جدید');
        input.type = 'password';
        call('/api/tokens').then(t => st.textContent = t[kind]);
        button(c, 'تست و ذخیره', () => call('/api/tokens', {kind, value: input.value}));
      }
    }];
  }
  const render = () => {
    stats.innerHTML = menu.innerHTML = body.innerHTML = '';
    for (const [label, n] of [['کاربرها', d.count], ['در انتظار', d.requests.length]]) {
      const c = el('div', stats, {className: 'card'}); el('b', c, {textContent: n}); el('small', c, {textContent: label});
    }
    for (const [key, [label]] of Object.entries(pages))
      el('button', menu, {textContent: label, className: key === page ? 'on' : '', onclick: () => { page = key; render(); }});
    pages[page][1]();
  };
  async function load() { d = await call('/api/admin'); render(); }
  await load();
  open();
})();
'''

if __name__ == "__main__":
    asyncio.run(main())
