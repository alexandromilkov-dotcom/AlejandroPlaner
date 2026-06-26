"""
Бот «Сегодня» + Mini App API.
Python + aiogram 3 + aiohttp. Данные в PostgreSQL (neon.tech).
Бот шлёт напоминания, а красивое окно (Mini App) читает/пишет те же задачи
через защищённый API. Проверка пользователя — по подписи Telegram initData.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timedelta
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo, available_timezones

import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
)
from aiogram.fsm.storage.memory import MemoryStorage
from aiohttp import web

logging.basicConfig(level=logging.INFO)

# ---- настройки ----
TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
DEFAULT_TZ = os.getenv("TZ", "Europe/Madrid")
WEBAPP_URL = os.getenv("WEBAPP_URL", "")  # адрес окна на Netlify

if not TOKEN:
    raise SystemExit("Не задан BOT_TOKEN.")
if not DATABASE_URL:
    raise SystemExit("Не задан DATABASE_URL.")

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
pool: asyncpg.Pool | None = None

# ---- база ----
async def init_db():
    async with pool.acquire() as conn:
        await conn.execute("""CREATE TABLE IF NOT EXISTS users(
            user_id BIGINT PRIMARY KEY,
            tz TEXT NOT NULL DEFAULT 'Europe/Madrid'
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS tasks(
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            text TEXT NOT NULL,
            time TEXT,
            done INTEGER DEFAULT 0,
            remind_at TIMESTAMPTZ,
            reminded INTEGER DEFAULT 0,
            created TIMESTAMPTZ DEFAULT now()
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS notes(
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            text TEXT NOT NULL,
            created TIMESTAMPTZ DEFAULT now()
        )""")

async def get_user_tz(user_id) -> ZoneInfo:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT tz FROM users WHERE user_id=$1", user_id)
    tzname = row["tz"] if row else DEFAULT_TZ
    try:
        return ZoneInfo(tzname)
    except Exception:
        return ZoneInfo(DEFAULT_TZ)

async def ensure_user(user_id, tz=None):
    async with pool.acquire() as conn:
        if tz:
            await conn.execute(
                "INSERT INTO users(user_id, tz) VALUES($1,$2) "
                "ON CONFLICT (user_id) DO UPDATE SET tz=$2", user_id, tz)
        else:
            await conn.execute(
                "INSERT INTO users(user_id, tz) VALUES($1,$2) "
                "ON CONFLICT (user_id) DO NOTHING", user_id, DEFAULT_TZ)

# ---- /start ----
@dp.message(CommandStart())
async def start(m: Message):
    await ensure_user(m.from_user.id)
    kb = None
    if WEBAPP_URL:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🌞 Открыть планер", web_app=WebAppInfo(url=WEBAPP_URL))
        ]])
    await m.answer(
        "Привет! Я <b>Сегодня</b> — твой планер дня 🌞\n\n"
        "Нажми кнопку ниже, чтобы открыть красивый планер. "
        "Добавляй задачи со временем — и я пришлю напоминание 🔔",
        reply_markup=kb,
    )

# ---- проверка подписи Telegram initData ----
def check_init_data(init_data: str) -> dict | None:
    """Проверяет подпись данных от Telegram WebApp. Возвращает данные пользователя или None."""
    try:
        parsed = dict(parse_qsl(init_data, strict_parsing=True))
        recv_hash = parsed.pop("hash", None)
        if not recv_hash:
            return None
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calc_hash = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc_hash, recv_hash):
            return None
        user = json.loads(parsed.get("user", "{}"))
        return user if user.get("id") else None
    except Exception as e:
        logging.warning(f"initData check failed: {e}")
        return None

async def auth(request) -> int | None:
    """Достаёт и проверяет пользователя из заголовка запроса."""
    init_data = request.headers.get("X-Init-Data", "")
    user = check_init_data(init_data)
    if not user:
        return None
    return int(user["id"])

# ---- CORS ----
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Init-Data"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp

async def options_handler(request):
    return cors(web.Response())

# ---- API: получить все данные ----
async def api_state(request):
    uid = await auth(request)
    if not uid:
        return cors(web.json_response({"error": "auth"}, status=401))
    await ensure_user(uid)
    tz = await get_user_tz(uid)
    async with pool.acquire() as conn:
        tasks = await conn.fetch(
            "SELECT id,text,time,done FROM tasks WHERE user_id=$1 "
            "ORDER BY done, COALESCE(time,'99:99'), id", uid)
        notes = await conn.fetch(
            "SELECT id,text,created FROM notes WHERE user_id=$1 ORDER BY id DESC", uid)
    return cors(web.json_response({
        "tz": tz.key,
        "tasks": [dict(t) for t in tasks],
        "notes": [{"id": n["id"], "text": n["text"],
                   "created": n["created"].astimezone(tz).strftime("%d.%m %H:%M")}
                  for n in notes],
    }))

# ---- API: добавить задачу ----
async def api_add_task(request):
    uid = await auth(request)
    if not uid:
        return cors(web.json_response({"error": "auth"}, status=401))
    body = await request.json()
    text = (body.get("text") or "").strip()
    time_str = parse_time(body.get("time") or "")
    if not text:
        return cors(web.json_response({"error": "empty"}, status=400))
    remind_at = None
    if time_str:
        tz = await get_user_tz(uid)
        now = datetime.now(tz)
        hh, mm = map(int, time_str.split(":"))
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        remind_at = dt
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO tasks(user_id,text,time,remind_at) VALUES($1,$2,$3,$4) "
            "RETURNING id,text,time,done", uid, text, time_str, remind_at)
    return cors(web.json_response(dict(row)))

# ---- API: переключить/удалить задачу ----
async def api_toggle_task(request):
    uid = await auth(request)
    if not uid:
        return cors(web.json_response({"error": "auth"}, status=401))
    body = await request.json()
    tid = int(body.get("id", 0))
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT done FROM tasks WHERE id=$1 AND user_id=$2", tid, uid)
        if not row:
            return cors(web.json_response({"error": "notfound"}, status=404))
        new = 0 if row["done"] else 1
        await conn.execute("UPDATE tasks SET done=$1 WHERE id=$2", new, tid)
    return cors(web.json_response({"id": tid, "done": new}))

async def api_del_task(request):
    uid = await auth(request)
    if not uid:
        return cors(web.json_response({"error": "auth"}, status=401))
    body = await request.json()
    tid = int(body.get("id", 0))
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM tasks WHERE id=$1 AND user_id=$2", tid, uid)
    return cors(web.json_response({"ok": True}))

# ---- API: заметки ----
async def api_add_note(request):
    uid = await auth(request)
    if not uid:
        return cors(web.json_response({"error": "auth"}, status=401))
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        return cors(web.json_response({"error": "empty"}, status=400))
    tz = await get_user_tz(uid)
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO notes(user_id,text) VALUES($1,$2) RETURNING id,text,created",
            uid, text)
    return cors(web.json_response({
        "id": row["id"], "text": row["text"],
        "created": row["created"].astimezone(tz).strftime("%d.%m %H:%M")}))

async def api_del_note(request):
    uid = await auth(request)
    if not uid:
        return cors(web.json_response({"error": "auth"}, status=401))
    body = await request.json()
    nid = int(body.get("id", 0))
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM notes WHERE id=$1 AND user_id=$2", nid, uid)
    return cors(web.json_response({"ok": True}))

# ---- API: часовой пояс ----
async def api_set_tz(request):
    uid = await auth(request)
    if not uid:
        return cors(web.json_response({"error": "auth"}, status=401))
    body = await request.json()
    tzname = body.get("tz", "")
    if tzname not in available_timezones():
        return cors(web.json_response({"error": "badtz"}, status=400))
    await ensure_user(uid, tz=tzname)
    return cors(web.json_response({"tz": tzname}))

# ---- напоминания ----
async def reminder_loop():
    while True:
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT * FROM tasks WHERE remind_at IS NOT NULL "
                    "AND reminded=0 AND done=0 AND remind_at <= now()")
                for r in rows:
                    try:
                        await bot.send_message(
                            r["user_id"],
                            f"🔔 <b>Напоминание</b>\n\n«{esc(r['text'])}»\nВремя: {r['time']}")
                    except Exception as e:
                        logging.warning(f"reminder failed: {e}")
                    await conn.execute("UPDATE tasks SET reminded=1 WHERE id=$1", r["id"])
        except Exception as e:
            logging.error(f"reminder loop error: {e}")
        await asyncio.sleep(30)

# ---- утилиты ----
def parse_time(s):
    s = (s or "").replace(".", ":").replace(" ", "")
    if not s:
        return None
    if ":" not in s and len(s) in (3, 4) and s.isdigit():
        s = s[:-2] + ":" + s[-2:]
    try:
        hh, mm = s.split(":")
        hh, mm = int(hh), int(mm)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return f"{hh:02d}:{mm:02d}"
    except Exception:
        pass
    return None

def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

# ---- веб-сервер ----
async def health(request):
    return web.Response(text="Бот «Сегодня» работает 🌞")

async def start_web():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_post("/api/state", api_state)
    app.router.add_post("/api/task/add", api_add_task)
    app.router.add_post("/api/task/toggle", api_toggle_task)
    app.router.add_post("/api/task/del", api_del_task)
    app.router.add_post("/api/note/add", api_add_note)
    app.router.add_post("/api/note/del", api_del_note)
    app.router.add_post("/api/tz", api_set_tz)
    app.router.add_route("OPTIONS", "/api/{tail:.*}", options_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logging.info(f"Веб-сервер запущен на порту {port}")

# ---- запуск ----
async def main():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    await init_db()
    await start_web()
    asyncio.create_task(reminder_loop())
    logging.info("Бот запущен.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
