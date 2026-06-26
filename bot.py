"""
Бот «Сегодня» — планер дня, заметки и напоминания.
Python + aiogram 3. Данные в PostgreSQL (neon.tech). Многопользовательский.
У каждого пользователя свой планер и свой часовой пояс.
"""

import asyncio
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, available_timezones

import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiohttp import web

logging.basicConfig(level=logging.INFO)

# ---- настройки ----
TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
DEFAULT_TZ = os.getenv("TZ", "Europe/Madrid")

if not TOKEN:
    raise SystemExit("Не задан BOT_TOKEN. Добавь переменную окружения BOT_TOKEN.")
if not DATABASE_URL:
    raise SystemExit("Не задан DATABASE_URL. Добавь строку подключения к базе neon.tech.")

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
pool: asyncpg.Pool | None = None

POPULAR_TZ = [
    ("🇪🇸 Мадрид", "Europe/Madrid"),
    ("🇷🇺 Москва", "Europe/Moscow"),
    ("🇺🇦 Киев", "Europe/Kyiv"),
    ("🇰🇿 Алматы", "Asia/Almaty"),
    ("🇬🇧 Лондон", "Europe/London"),
    ("🇩🇪 Берлин", "Europe/Berlin"),
    ("🇹🇷 Стамбул", "Europe/Istanbul"),
    ("🇦🇪 Дубай", "Asia/Dubai"),
    ("🇺🇸 Нью-Йорк", "America/New_York"),
    ("🇹🇭 Бангкок", "Asia/Bangkok"),
]

# ---- база данных ----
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

async def ensure_user(user_id):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users(user_id, tz) VALUES($1,$2) ON CONFLICT (user_id) DO NOTHING",
            user_id, DEFAULT_TZ,
        )

# ---- состояния ----
class AddTask(StatesGroup):
    text = State()
    time = State()

class AddNote(StatesGroup):
    text = State()

# ---- клавиатуры ----
def main_kb():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Задача"), KeyboardButton(text="📝 Заметка")],
            [KeyboardButton(text="✓ Мой день"), KeyboardButton(text="🕓 Таймлайн")],
            [KeyboardButton(text="💭 Заметки"), KeyboardButton(text="🌍 Часовой пояс")],
        ],
        resize_keyboard=True,
    )

def skip_time_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Без времени", callback_data="notime")]
    ])

def tz_kb():
    rows = []
    for i in range(0, len(POPULAR_TZ), 2):
        chunk = POPULAR_TZ[i:i+2]
        rows.append([InlineKeyboardButton(text=name, callback_data=f"tz:{val}") for name, val in chunk])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# ---- /start ----
@dp.message(CommandStart())
async def start(m: Message):
    await ensure_user(m.from_user.id)
    await m.answer(
        "Привет! Я <b>Сегодня</b> — твой планер дня 🌞\n\n"
        "• <b>➕ Задача</b> — добавить дело, можно со временем\n"
        "• <b>📝 Заметка</b> — записать мысль\n"
        "• <b>✓ Мой день</b> — список задач\n"
        "• <b>🕓 Таймлайн</b> — задачи по времени\n"
        "• <b>💭 Заметки</b> — все записи\n"
        "• <b>🌍 Часовой пояс</b> — настрой свой, чтобы напоминания приходили вовремя\n\n"
        "Если у задачи есть время — я <b>пришлю напоминание</b> 🔔\n\n"
        "Совет: сразу загляни в «🌍 Часовой пояс» и выбери свой город.",
        reply_markup=main_kb(),
    )

# ---- часовой пояс ----
@dp.message(F.text == "🌍 Часовой пояс")
async def tz_menu(m: Message):
    await ensure_user(m.from_user.id)
    tz = await get_user_tz(m.from_user.id)
    now = datetime.now(tz).strftime("%H:%M")
    await m.answer(
        f"Твой текущий пояс: <b>{tz.key}</b> (сейчас {now})\n\n"
        "Выбери город из списка — или напиши свой пояс "
        "в формате <code>Europe/Moscow</code>:",
        reply_markup=tz_kb(),
    )

@dp.callback_query(F.data.startswith("tz:"))
async def tz_set(cb: CallbackQuery):
    tzname = cb.data.split(":", 1)[1]
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users(user_id, tz) VALUES($1,$2) "
            "ON CONFLICT (user_id) DO UPDATE SET tz=$2",
            cb.from_user.id, tzname,
        )
    now = datetime.now(ZoneInfo(tzname)).strftime("%H:%M")
    await cb.message.edit_text(f"✅ Пояс установлен: <b>{tzname}</b>\nСейчас у тебя {now} 🕓")
    await cb.answer("Готово")

@dp.message(F.text.regexp(r"^[A-Za-z]+/[A-Za-z_]+$"))
async def tz_manual(m: Message, state: FSMContext):
    if await state.get_state() is not None:
        return
    tzname = m.text.strip()
    if tzname not in available_timezones():
        await m.answer("Не знаю такой пояс 🤔 Попробуй формат <code>Europe/Moscow</code> или выбери из списка.")
        return
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users(user_id, tz) VALUES($1,$2) "
            "ON CONFLICT (user_id) DO UPDATE SET tz=$2",
            m.from_user.id, tzname,
        )
    now = datetime.now(ZoneInfo(tzname)).strftime("%H:%M")
    await m.answer(f"✅ Пояс установлен: <b>{tzname}</b>\nСейчас у тебя {now} 🕓")

# ---- задачи ----
@dp.message(F.text == "➕ Задача")
async def task_start(m: Message, state: FSMContext):
    await ensure_user(m.from_user.id)
    await state.set_state(AddTask.text)
    await m.answer("Что нужно сделать? Напиши текст задачи 👇")

@dp.message(AddTask.text)
async def task_got_text(m: Message, state: FSMContext):
    await state.update_data(text=m.text.strip())
    await state.set_state(AddTask.time)
    await m.answer(
        "Во сколько напомнить? Напиши время в формате <b>ЧЧ:ММ</b> (например 14:30).\n"
        "Или нажми «Без времени».",
        reply_markup=skip_time_kb(),
    )

@dp.callback_query(F.data == "notime", AddTask.time)
async def task_notime(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await save_task(cb.from_user.id, data["text"], None)
    await state.clear()
    await cb.message.edit_text(f"✅ Добавил: <b>{esc(data['text'])}</b>")
    await cb.answer("Готово")

@dp.message(AddTask.time)
async def task_got_time(m: Message, state: FSMContext):
    t = parse_time(m.text.strip())
    if not t:
        await m.answer("Не понял время. Напиши в формате <b>ЧЧ:ММ</b>, например 09:15 🙏")
        return
    data = await state.get_data()
    await save_task(m.from_user.id, data["text"], t)
    await state.clear()
    await m.answer(f"✅ Добавил: <b>{esc(data['text'])}</b> на <b>{t}</b>\nНапомню в это время 🔔")

async def save_task(user_id, text, time_str):
    remind_at = None
    if time_str:
        tz = await get_user_tz(user_id)
        now = datetime.now(tz)
        hh, mm = map(int, time_str.split(":"))
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        remind_at = dt
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO tasks(user_id,text,time,remind_at) VALUES($1,$2,$3,$4)",
            user_id, text, time_str, remind_at,
        )

# ---- заметки ----
@dp.message(F.text == "📝 Заметка")
async def note_start(m: Message, state: FSMContext):
    await ensure_user(m.from_user.id)
    await state.set_state(AddNote.text)
    await m.answer("Запиши мысль, идею — что угодно 💭")

@dp.message(AddNote.text)
async def note_got(m: Message, state: FSMContext):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO notes(user_id,text) VALUES($1,$2)",
            m.from_user.id, m.text.strip(),
        )
    await state.clear()
    await m.answer("📌 Заметка сохранена!")

# ---- мой день ----
@dp.message(F.text == "✓ Мой день")
async def my_day(m: Message):
    rows = await get_tasks(m.from_user.id)
    if not rows:
        await m.answer("На сегодня задач нет 🌱\nДобавь первую через «➕ Задача».")
        return
    done = sum(1 for r in rows if r["done"])
    total = len(rows)
    bar = progress_bar(done, total)
    for r in rows:
        await send_task_card(m.chat.id, r)
    await m.answer(f"<b>Мой день</b>  ({done}/{total})\n{bar}", reply_markup=main_kb())

async def send_task_card(chat_id, r):
    mark = "✅" if r["done"] else "⬜️"
    time_part = f" · 🕓 {r['time']}" if r["time"] else ""
    text = f"{mark} <b>{esc(r['text'])}</b>{time_part}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Готово ✅" if not r["done"] else "Вернуть ↩️",
            callback_data=f"toggle:{r['id']}"),
        InlineKeyboardButton(text="🗑", callback_data=f"del:{r['id']}"),
    ]])
    await bot.send_message(chat_id, text, reply_markup=kb)

# ---- таймлайн ----
@dp.message(F.text == "🕓 Таймлайн")
async def timeline(m: Message):
    rows = [r for r in await get_tasks(m.from_user.id) if r["time"]]
    rows.sort(key=lambda r: r["time"])
    if not rows:
        await m.answer("Нет задач со временем 🕓\nДобавь задачу и укажи время — она появится в таймлайне.")
        return
    lines = ["<b>🕓 Таймлайн дня</b>\n"]
    for i, r in enumerate(rows):
        dot = "🟢" if r["done"] else "🟡"
        lines.append(f"<b>{r['time']}</b>  {dot}  {esc(r['text'])}")
        if i < len(rows) - 1:
            lines.append("        ┃")
    await m.answer("\n".join(lines))

# ---- список заметок ----
@dp.message(F.text == "💭 Заметки")
async def list_notes(m: Message):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM notes WHERE user_id=$1 ORDER BY id DESC", m.from_user.id
        )
    if not rows:
        await m.answer("Заметок пока нет 💭\nДобавь через «📝 Заметка».")
        return
    tz = await get_user_tz(m.from_user.id)
    await m.answer("<b>💭 Твои заметки</b>")
    for r in rows:
        when = r["created"].astimezone(tz).strftime("%d.%m %H:%M")
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"delnote:{r['id']}")
        ]])
        await bot.send_message(m.chat.id, f"📌 {esc(r['text'])}\n<i>{when}</i>", reply_markup=kb)

# ---- колбэки ----
@dp.callback_query(F.data.startswith("toggle:"))
async def cb_toggle(cb: CallbackQuery):
    tid = int(cb.data.split(":")[1])
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM tasks WHERE id=$1 AND user_id=$2", tid, cb.from_user.id)
        if not row:
            await cb.answer("Не найдено"); return
        new = 0 if row["done"] else 1
        await conn.execute("UPDATE tasks SET done=$1 WHERE id=$2", new, tid)
        row = await conn.fetchrow("SELECT * FROM tasks WHERE id=$1", tid)
    mark = "✅" if row["done"] else "⬜️"
    time_part = f" · 🕓 {row['time']}" if row["time"] else ""
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Готово ✅" if not row["done"] else "Вернуть ↩️", callback_data=f"toggle:{tid}"),
        InlineKeyboardButton(text="🗑", callback_data=f"del:{tid}"),
    ]])
    await cb.message.edit_text(f"{mark} <b>{esc(row['text'])}</b>{time_part}", reply_markup=kb)
    await cb.answer("🎉 Молодец!" if row["done"] else "Вернул в работу")

@dp.callback_query(F.data.startswith("del:"))
async def cb_del(cb: CallbackQuery):
    tid = int(cb.data.split(":")[1])
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM tasks WHERE id=$1 AND user_id=$2", tid, cb.from_user.id)
    await cb.message.edit_text("🗑 Удалено")
    await cb.answer()

@dp.callback_query(F.data.startswith("delnote:"))
async def cb_delnote(cb: CallbackQuery):
    nid = int(cb.data.split(":")[1])
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM notes WHERE id=$1 AND user_id=$2", nid, cb.from_user.id)
    await cb.message.edit_text("🗑 Заметка удалена")
    await cb.answer()

# ---- /clear ----
@dp.message(Command("clear"))
async def clear_done(m: Message):
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM tasks WHERE user_id=$1 AND done=1", m.from_user.id)
    await m.answer("🧹 Выполненные задачи убраны.")

# ---- напоминания ----
async def reminder_loop():
    while True:
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT * FROM tasks WHERE remind_at IS NOT NULL "
                    "AND reminded=0 AND done=0 AND remind_at <= now()"
                )
                for r in rows:
                    try:
                        await bot.send_message(
                            r["user_id"],
                            f"🔔 <b>Напоминание</b>\n\n«{esc(r['text'])}»\nВремя: {r['time']}",
                        )
                    except Exception as e:
                        logging.warning(f"send reminder failed: {e}")
                    await conn.execute("UPDATE tasks SET reminded=1 WHERE id=$1", r["id"])
        except Exception as e:
            logging.error(f"reminder loop error: {e}")
        await asyncio.sleep(30)

# ---- утилиты ----
async def get_tasks(user_id):
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT * FROM tasks WHERE user_id=$1 "
            "ORDER BY done, COALESCE(time,'99:99'), id",
            user_id,
        )

def parse_time(s):
    s = s.replace(".", ":").replace(" ", "")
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

def progress_bar(done, total, width=10):
    if total == 0:
        return "▱" * width
    filled = round(done / total * width)
    return "▰" * filled + "▱" * (width - filled)

def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

# ---- keep-alive ----
async def health(request):
    return web.Response(text="Бот «Сегодня» работает 🌞")

async def start_web():
    app = web.Application()
    app.router.add_get("/", health)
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
