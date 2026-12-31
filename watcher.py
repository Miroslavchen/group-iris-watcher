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

def detect_punishment_type(text: str) -> str | None:
    low = text.lower()
    if any(w in low for w in ("размут", "разбан", "снят варн", "снято предупреждение")):
        return None
    if any(w in low for w in ("мут", "обеззвучен", "лишён права слова", "лишен права слова", "mute")):
        return "🔇 Мут"
    if any(w in low for w in ("бан", "заблокирован", "исключён из чата", "исключен из чата", "ban")):
        return "⛔ Бан"
    if any(w in low for w in ("варн", "предупреждение", "warn")):
        return "⚠️ Варн"
    if any(w in low for w in ("кик", "выгнан", "kick")):
        return "👢 Кик"
    return None

def extract_target_user_id(message: Message) -> str | None:
    entities = message.entities or message.caption_entities or []
    for ent in entities:
        if ent.type == "text_mention" and ent.user:
            return str(ent.user.id)
        if ent.type == "text_link" and ent.url and "tg://user?id=" in ent.url:
            m = re.search(r"tg://user\?id=(\d+)", ent.url)
            if m:
                return m.group(1)

    if message.reply_to_message and message.reply_to_message.from_user:
        if not message.reply_to_message.from_user.is_bot:
            return str(message.reply_to_message.from_user.id)

    return None

async def save_punishment_if_form_exists(tg_id: str, p_type: str, details: str):
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS punishments (
                id SERIAL PRIMARY KEY,
                target_tg_id TEXT NOT NULL,
                punish_type TEXT NOT NULL,
                details TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT NOW()
            );
        """)
        form_id = await conn.fetchval(
            "SELECT id FROM forms WHERE target_tg_id = $1 LIMIT 1;", str(tg_id)
        )
        if not form_id:
            return

        clean_details = details.strip().replace("\n", " ")[:350]
        await conn.execute(
            """
            INSERT INTO punishments (target_tg_id, punish_type, details)
            VALUES ($1, $2, $3);
            """,
            str(tg_id),
            p_type,
            clean_details,
        )
        logging.info(f"Записано наказание ({p_type}) для анкеты #{form_id} (TG ID {tg_id})")

dp = Dispatcher()

@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: Message):
    if not message.from_user or not message.from_user.is_bot:
        return

    text = message.text or message.caption or ""
    if not text:
        return

    p_type = detect_punishment_type(text)
    if not p_type:
        return

    target_id = extract_target_user_id(message)
    if target_id:
        await save_punishment_if_form_exists(target_id, p_type, text)

@dp.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated):
    new_st = event.new_chat_member.status
    old_st = event.old_chat_member.status
    target_user = event.new_chat_member.user
    if target_user.is_bot:
        return

    actor = event.from_user.full_name if event.from_user else "Администратор"
    if new_st == "kicked" and old_st != "kicked":
        await save_punishment_if_form_exists(
            str(target_user.id),
            "⛔ Бан (Telegram)",
            f"Заблокирован в чате (выдал: {actor})",
        )
    elif new_st == "restricted" and old_st == "member":
        await save_punishment_if_form_exists(
            str(target_user.id),
            "🔇 Мут (Telegram)",
            f"Ограничен в правах в чате (выдал: {actor})",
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
