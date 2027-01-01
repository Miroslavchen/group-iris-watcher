import os
import re
import asyncio
import logging
import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, ChatMemberUpdated

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")

pool: asyncpg.Pool | None = None

async def health_check(request):
    return web.Response(text="Watcher is alive!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

def parse_iris_punishment(text: str) -> tuple[str, str] | None:
    """Разбирает ответ Iris и возвращает (Тип наказания, Причина и модератор)."""
    low = text.lower()

    # Игнорируем снятие наказаний
    if any(w in low for w in ("размут", "разбан", "снят варн", "снято предупреждение", "снять варн", "возвращено право слова")):
        return None

    p_type = None

    # 1. Варн / Предупреждение
    if "получает предупреждение" in low or "выдано предупреждение" in low or "варн" in low:
        cnt = re.search(r"\((\d+/\d+)\)", text)
        p_type = f"⚠️ Варн ({cnt.group(1)})" if cnt else "⚠️ Варн"

    # 2. Мут / Лишение права слова
    elif any(w in low for w in ("лишается права слова", "лишен права слова", "лишён права слова", "обеззвучен", "мут")):
        dur = re.search(r"на\s+([^\n]+)", text, re.IGNORECASE)
        p_type = f"🔇 Мут (на {dur.group(1).strip()})" if dur else "🔇 Мут"

    # 3. Бан / Исключение
    elif any(w in low for w in ("заблокирован", "исключён из чата", "исключен из чата", "бан")):
        p_type = "⛔ Бан"

    # 4. Кик
    elif "кикнут" in low or "выгнан" in low:
        p_type = "👢 Кик"

    if not p_type:
        return None

    # Вытаскиваем причину (строка "Причина: ...")
    reason_m = re.search(r"причина\s*:\s*(.+)", text, re.IGNORECASE)
    reason = reason_m.group(1).strip() if reason_m else "Не указана"

    # Вытаскиваем модератора (строка "Модератор: ...")
    mod_m = re.search(r"модератор\s*:\s*(.+)", text, re.IGNORECASE)
    mod_name = mod_m.group(1).strip() if mod_m else "Неизвестно"

    details = f"Причина: {reason} | Выдал: {mod_name}"
    return p_type, details

def extract_target_user_id(message: Message) -> str | None:
    entities = message.entities or message.caption_entities or []
    for ent in entities:
        if ent.type == "text_mention" and ent.user and not ent.user.is_bot:
            return str(ent.user.id)
        if ent.type == "text_link" and ent.url and "tg://user?id=" in ent.url:
            m = re.search(r"tg://user\?id=(\d+)", ent.url)
            if m:
                return m.group(1)

    if message.reply_to_message and message.reply_to_message.from_user:
        if not message.reply_to_message.from_user.is_bot:
            return str(message.reply_to_message.from_user.id)

    return None

async def save_punishment_if_form_exists(
    tg_id: str, p_type: str, details: str, chat_title: str
):
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS punishments (
                id SERIAL PRIMARY KEY,
                target_tg_id TEXT NOT NULL,
                punish_type TEXT NOT NULL,
                details TEXT NOT NULL,
                chat_title TEXT DEFAULT 'Неизвестный чат',
                created_at TIMESTAMP DEFAULT NOW()
            );
        """)
        await conn.execute("""
            ALTER TABLE punishments
            ADD COLUMN IF NOT EXISTS chat_title TEXT DEFAULT 'Неизвестный чат';
        """)

        form_id = await conn.fetchval(
            "SELECT id FROM forms WHERE target_tg_id = $1 LIMIT 1;", str(tg_id)
        )
        if not form_id:
            return

        await conn.execute(
            """
            INSERT INTO punishments (target_tg_id, punish_type, details, chat_title)
            VALUES ($1, $2, $3, $4);
            """,
            str(tg_id),
            p_type,
            details[:400],
            chat_title or "Без названия",
        )
        logging.info(f"Записано: {p_type} | {details} (Анкета #{form_id})")

dp = Dispatcher()

@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: Message):
    # Слушаем только ответы ботов-модераторов (Iris и др.)
    if not message.from_user or not message.from_user.is_bot:
        return

    text = message.text or message.caption or ""
    if not text:
        return

    parsed = parse_iris_punishment(text)
    if not parsed:
        return

    p_type, details = parsed
    target_id = extract_target_user_id(message)
    if target_id:
        chat_name = message.chat.title or f"Чат {message.chat.id}"
        await save_punishment_if_form_exists(target_id, p_type, details, chat_name)

@dp.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated):
    """Ловит ТОЛЬКО ручные баны/муты от людей (игнорирует действия ботов, чтобы не дублировать Iris)."""
    if event.from_user and event.from_user.is_bot:
        return

    new_st = event.new_chat_member.status
    old_st = event.old_chat_member.status
    target_user = event.new_chat_member.user
    if target_user.is_bot:
        return

    actor = event.from_user.full_name if event.from_user else "Администратор"
    chat_name = event.chat.title or f"Чат {event.chat.id}"
    if new_st == "kicked" and old_st != "kicked":
        await save_punishment_if_form_exists(
            str(target_user.id),
            "⛔ Бан (вручную)",
            f"Выдал: {actor}",
            chat_name,
        )
    elif new_st == "restricted" and old_st == "member":
        await save_punishment_if_form_exists(
            str(target_user.id),
            "🔇 Мут (вручную)",
            f"Выдал: {actor}",
            chat_name,
        )

async def main():
    global pool
    if not BOT_TOKEN or not DATABASE_URL:
        raise ValueError("Не заданы BOT_TOKEN или DATABASE_URL!")

    await start_web_server()
    pool = await asyncpg.create_pool(dsn=DATABASE_URL, min_size=1, max_size=5)

    bot = Bot(token=BOT_TOKEN)
    logging.info("Бот-наблюдатель запущен!")
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(
            bot, allowed_updates=["message", "chat_member"]
        )
    finally:
        await pool.close()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
