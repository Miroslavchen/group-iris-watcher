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

def parse_mod_command(text: str) -> tuple[str, str] | None:
    """Разбирает команду модератора для Iris (Мут / Варн / Бан / Кик + причина на новой строке)."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None

    first_line = lines[0]
    low = first_line.lower()

    # Игнорируем команды снятия наказаний
    if re.match(r"^(?:!|/)?(?:размут|разбан|снять\s+варн|-варн|unmute|unban|unwarn)\b", low):
        return None

    p_type = None
    # 1. Варн (+варн, варн, !варн, /warn)
    if re.match(r"^(?:!|/|\+)?(?:варн|warn)\b", low):
        p_type = "⚠️ Варн"
    # 2. Мут (мут 10 минут, !мут 1 час, /mute)
    elif re.match(r"^(?:!|/|\+)?(?:мут|mute)\b", low):
        # Вытаскиваем срок из первой строки, если указан
        dur_m = re.sub(r"^(?:!|/|\+)?(?:мут|mute)\s*", "", first_line, flags=re.IGNORECASE)
        dur_m = re.sub(r"@\w+", "", dur_m).strip()
        p_type = f"🔇 Мут ({dur_m})" if dur_m else "🔇 Мут"
    # 3. Бан (бан, !бан, /ban, чс)
    elif re.match(r"^(?:!|/|\+)?(?:бан|ban|чс)\b", low):
        p_type = "⛔ Бан"
    # 4. Кик (кик, !кик, /kick)
    elif re.match(r"^(?:!|/|\+)?(?:кик|kick)\b", low):
        p_type = "👢 Кик"

    if not p_type:
        return None

    # Причина: всё, что написано со второй строки, либо после слова "причина:"
    reason = "Не указана"
    if len(lines) > 1:
        reason = " ".join(lines[1:])
    else:
        r_m = re.search(r"причина\s*[:\-]\s*(.+)", first_line, re.IGNORECASE)
        if r_m:
            reason = r_m.group(1).strip()

    return p_type, reason

async def extract_target_id_from_command(message: Message) -> str | None:
    # 1. Самый частый случай — модератор ответил (реплаем) на сообщение нарушителя
    if message.reply_to_message and message.reply_to_message.from_user:
        if not message.reply_to_message.from_user.is_bot:
            return str(message.reply_to_message.from_user.id)

    # 2. Если нарушителя упомянули без юзернейма (text_mention)
    for ent in (message.entities or []):
        if ent.type == "text_mention" and ent.user and not ent.user.is_bot:
            return str(ent.user.id)
        if ent.type == "mention" and message.text:
            uname = message.text[ent.offset + 1 : ent.offset + ent.length].lower()
            if pool:
                async with pool.acquire() as conn:
                    uid = await conn.fetchval(
                        "SELECT user_id FROM users WHERE LOWER(username) = $1 LIMIT 1;",
                        uname,
                    )
                    if uid:
                        return str(uid)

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

@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text)
async def on_group_mod_command(message: Message, bot: Bot):
    # Игнорируем сообщения от ботов
    if not message.from_user or message.from_user.is_bot:
        return

    parsed = parse_mod_command(message.text)
    if not parsed:
        return

    # Проверяем, что команду написал реальный администратор группы (а не обычный участник)
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
        if member.status not in ("administrator", "creator"):
            return
    except Exception:
        return

    p_type, reason = parsed
    target_id = await extract_target_id_from_command(message)
    if not target_id:
        return

    mod_name = message.from_user.full_name
    details = f"Причина: {reason} | Выдал: {mod_name}"
    chat_name = message.chat.title or f"Чат {message.chat.id}"
    await save_punishment_if_form_exists(target_id, p_type, details, chat_name)

@dp.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated):
    """Ловит только ручные баны/муты через меню Telegram от людей-админов."""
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
