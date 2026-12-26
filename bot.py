import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup
from aiohttp import web

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TOKEN")
DATA_DIR = Path(os.getenv("DATA_DIR", "."))
DATA_DIR.mkdir(parents=True, exist_ok=True)
INTERVAL = timedelta(hours=3, minutes=30)

db = sqlite3.connect(DATA_DIR / "bot.db")
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    tz TEXT NOT NULL DEFAULT 'Europe/Moscow',
    quiet_on INTEGER NOT NULL DEFAULT 1,
    quiet_from INTEGER NOT NULL DEFAULT 23,
    quiet_to INTEGER NOT NULL DEFAULT 7,
    remind_at INTEGER
);
CREATE TABLE IF NOT EXISTS meals (user_id INTEGER, ts INTEGER);
""")

dp = Dispatcher()

KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🍽 Я поела"), KeyboardButton(text="✏️ Внести приём пищи")],
        [KeyboardButton(text="📊 Статистика за сегодня"), KeyboardButton(text="🌙 Тихий час")],
    ],
    resize_keyboard=True,
    is_persistent=True,
)


def get_user(user_id):
    with db:
        db.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (user_id,))
    return db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def reminder_time(user, meal):
    """Когда напомнить. Если выпадает на тихий час, переносим на его конец."""
    t = (meal + INTERVAL).astimezone(ZoneInfo(user["tz"]))
    start, end = user["quiet_from"], user["quiet_to"]
    if not user["quiet_on"] or start == end:
        return t
    if start < end:
        quiet = start <= t.hour < end
    else:  # интервал через полночь
        quiet = t.hour >= start or t.hour < end
    if not quiet:
        return t
    morning = t.replace(hour=end, minute=0, second=0, microsecond=0)
    return morning if morning > t else morning + timedelta(days=1)


def reschedule(user_id):
    """Пересчитать ещё не отправленное напоминание после смены настроек."""
    user = get_user(user_id)
    row = db.execute("SELECT MAX(ts) AS ts FROM meals WHERE user_id = ?", (user_id,)).fetchone()
    if user["remind_at"] and row["ts"]:
        t = reminder_time(user, datetime.fromtimestamp(row["ts"], timezone.utc))
        with db:
            db.execute("UPDATE users SET remind_at = ? WHERE id = ?", (int(t.timestamp()), user_id))


@dp.message(CommandStart())
async def start(message: Message):
    get_user(message.chat.id)
    await message.answer(
        "Привет! Нажимай «🍽 Я поела», а я напомню о следующем перекусе через 3,5 часа.\n\n"
        "Часовой пояс: /tz Europe/Moscow\n"
        "Тихий час: /quiet 23 7",
        reply_markup=KEYBOARD,
    )


@dp.message(F.text == "🍽 Я поела")
async def ate(message: Message):
    user = get_user(message.chat.id)
    now = datetime.now(timezone.utc)
    remind = reminder_time(user, now)
    plain = (now + INTERVAL).astimezone(ZoneInfo(user["tz"]))
    with db:  # новый remind_at заменяет старый таймер
        db.execute("INSERT INTO meals VALUES (?, ?)", (user["id"], int(now.timestamp())))
        db.execute("UPDATE users SET remind_at = ? WHERE id = ?", (int(remind.timestamp()), user["id"]))
    if remind == plain:
        text = f"Умница! Напомню поесть через 3 с половиной часа (в {remind:%H:%M})"
    else:
        text = f"Умница! Через 3,5 часа будет тихий час, поэтому напомню в {remind:%H:%M}"
    await message.answer(text, reply_markup=KEYBOARD)


@dp.message(F.text == "✏️ Внести приём пищи")
async def ask_time(message: Message):
    await message.answer("Напиши, во сколько ты ела, например: 14:30", reply_markup=KEYBOARD)


@dp.message(F.text.regexp(r"^\s*([01]?\d|2[0-3])[:.]([0-5]\d)\s*$"))
async def add_meal(message: Message):
    user = get_user(message.chat.id)
    hour, minute = map(int, message.text.strip().replace(".", ":").split(":"))
    now = datetime.now(ZoneInfo(user["tz"]))
    meal = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if meal > now:  # это время сегодня ещё не наступило, значит речь о вчерашнем дне
        meal -= timedelta(days=1)
    day = "сегодня" if meal.date() == now.date() else "вчера"
    text = f"Записано: {day} в {meal:%H:%M}."
    with db:
        db.execute("INSERT INTO meals VALUES (?, ?)", (user["id"], int(meal.timestamp())))
    last = db.execute("SELECT MAX(ts) AS ts FROM meals WHERE user_id = ?", (user["id"],)).fetchone()["ts"]
    if last == int(meal.timestamp()):  # более ранняя запись таймер не меняет
        remind = reminder_time(user, meal)
        remind_at = int(remind.timestamp()) if remind > now else None
        with db:
            db.execute("UPDATE users SET remind_at = ? WHERE id = ?", (remind_at, user["id"]))
        text += f" Напомню в {remind:%H:%M}." if remind_at else " Уже пора перекусить!"
    await message.answer(text, reply_markup=KEYBOARD)


@dp.message(F.text == "📊 Статистика за сегодня")
async def stats(message: Message):
    user = get_user(message.chat.id)
    tz = ZoneInfo(user["tz"])
    midnight = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = db.execute(
        "SELECT ts FROM meals WHERE user_id = ? AND ts >= ? ORDER BY ts",
        (user["id"], int(midnight.timestamp())),
    ).fetchall()
    if not rows:
        await message.answer("Сегодня отметок пока нет.")
        return
    lines = [f"{i}. {datetime.fromtimestamp(r['ts'], tz):%H:%M}" for i, r in enumerate(rows, 1)]
    await message.answer("Приёмы пищи за сегодня:\n" + "\n".join(lines))


@dp.message(F.text == "🌙 Тихий час")
async def toggle_quiet(message: Message):
    user = get_user(message.chat.id)
    on = 0 if user["quiet_on"] else 1
    with db:
        db.execute("UPDATE users SET quiet_on = ? WHERE id = ?", (on, user["id"]))
    reschedule(user["id"])
    state = f"включён: {user['quiet_from']:02}:00–{user['quiet_to']:02}:00" if on else "выключен"
    await message.answer(f"Тихий час {state}.\nИзменить часы: /quiet 22 8")


@dp.message(Command("quiet"))
async def set_quiet(message: Message, command: CommandObject):
    try:
        start, end = map(int, (command.args or "").split())
        if not (0 <= start <= 23 and 0 <= end <= 23 and start != end):
            raise ValueError
    except ValueError:
        await message.answer("Напиши два разных часа от 0 до 23, например: /quiet 23 7")
        return
    get_user(message.chat.id)
    with db:
        db.execute(
            "UPDATE users SET quiet_on = 1, quiet_from = ?, quiet_to = ? WHERE id = ?",
            (start, end, message.chat.id),
        )
    reschedule(message.chat.id)
    await message.answer(f"Тихий час: {start:02}:00–{end:02}:00.")


@dp.message(Command("tz"))
async def set_tz(message: Message, command: CommandObject):
    name = (command.args or "").strip()
    try:
        now = datetime.now(ZoneInfo(name))
    except Exception:
        await message.answer("Пример: /tz Europe/Moscow или /tz Asia/Yekaterinburg")
        return
    get_user(message.chat.id)
    with db:
        db.execute("UPDATE users SET tz = ? WHERE id = ?", (name, message.chat.id))
    reschedule(message.chat.id)
    await message.answer(f"Готово. У тебя сейчас {now:%H:%M}.")


async def reminder_loop(bot: Bot):
    """Время напоминаний лежит в базе, поэтому перезапуск их не сбивает."""
    while True:
        now = int(datetime.now(timezone.utc).timestamp())
        due = db.execute("SELECT id, remind_at FROM users WHERE remind_at <= ?", (now,)).fetchall()
        for row in due:
            try:
                await bot.send_message(row["id"], "Пришло время перекусить!", reply_markup=KEYBOARD)
            except TelegramForbiddenError:
                pass  # бота заблокировали
            except Exception:
                logging.exception("Не удалось отправить, повторю позже")
                continue
            with db:  # не трогаем таймер, если его уже заменили
                db.execute(
                    "UPDATE users SET remind_at = NULL WHERE id = ? AND remind_at = ?",
                    (row["id"], row["remind_at"]),
                )
        await asyncio.sleep(20)


async def start_web(port):
    """Нужно только для Render: веб-сервис обязан слушать порт."""
    app = web.Application()
    app.router.add_get("/", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()


async def ok(request):
    return web.Response(text="OK")


async def main():
    logging.basicConfig(level=logging.INFO)
    if not TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")
    bot = Bot(TOKEN)
    if os.getenv("PORT"):
        await start_web(int(os.getenv("PORT")))
    task = asyncio.create_task(reminder_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
