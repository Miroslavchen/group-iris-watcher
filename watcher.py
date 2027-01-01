import os
import re
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo
import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery, ChatMemberUpdated
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
DEV_IDS = [
    int(x.strip())
    for x in os.getenv("DEV_IDS", "").split(",")
    if x.strip().isdigit()
]

pool: asyncpg.Pool | None = None


class WatcherStates(StatesGroup):
    waiting_bot_id = State()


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


async def init_watcher_tables():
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
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS tracked_chats (
                chat_id BIGINT PRIMARY KEY,
                title TEXT NOT NULL,
                known_bot_ids BIGINT[] DEFAULT '{}',
                updated_at TIMESTAMP DEFAULT NOW()
            );
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_events (
                id SERIAL PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                chat_title TEXT NOT NULL,
                user_id BIGINT NOT NULL,
                full_name TEXT NOT NULL,
                username TEXT,
                is_bot BOOLEAN DEFAULT FALSE,
                event_type TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT NOW()
            );
        """)


async def has_access(user_id: int) -> bool:
    if user_id in DEV_IDS:
        return True
    if not pool:
        return False
    async with pool.acquire() as conn:
        role = await conn.fetchval(
            "SELECT role FROM users WHERE user_id = $1;", user_id
        )
        return role in ("dev", "owner")


async def sync_chat_info(
    bot: Bot, chat_id: int, chat_title: str, verify_members: bool = False
) -> set[int]:
    if not pool:
        return {bot.id}

    bot_ids = {bot.id}
    try:
        admins = await bot.get_chat_administrators(chat_id)
        for adm in admins:
            if adm.user.is_bot:
                bot_ids.add(adm.user.id)
    except Exception as e:
        logging.warning(f"Не удалось получить админов чата {chat_id}: {e}")

    async with pool.acquire() as conn:
        existing_bots = await conn.fetchval(
            "SELECT known_bot_ids FROM tracked_chats WHERE chat_id = $1;", chat_id
        )
        if existing_bots:
            bot_ids.update(existing_bots)

        ev_rows = await conn.fetch(
            """
            SELECT DISTINCT ON (user_id) user_id, event_type
            FROM chat_events
            WHERE chat_id = $1 AND is_bot = TRUE
            ORDER BY user_id, id DESC;
            """,
            chat_id,
        )
        for r in ev_rows:
            if r["event_type"] == "join":
                bot_ids.add(r["user_id"])
            elif r["event_type"] == "leave" and r["user_id"] != bot.id:
                bot_ids.discard(r["user_id"])

        if verify_members:
            verified_bots = {bot.id}
            for bid in list(bot_ids):
                if bid == bot.id:
                    continue
                try:
                    m = await bot.get_chat_member(chat_id, bid)
                    if m.user.is_bot and m.status in (
                        "member",
                        "administrator",
                        "creator",
                        "restricted",
                    ):
                        verified_bots.add(bid)
                except Exception:
                    pass
            bot_ids = verified_bots

        await conn.execute(
            """
            INSERT INTO tracked_chats (chat_id, title, known_bot_ids, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (chat_id) DO UPDATE SET
                title = EXCLUDED.title,
                known_bot_ids = EXCLUDED.known_bot_ids,
                updated_at = NOW();
            """,
            chat_id,
            chat_title or f"Чат {chat_id}",
            list(bot_ids),
        )
    return bot_ids

def parse_mod_command(text: str) -> tuple[str, str] | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    first_line = lines[0]
    low = first_line.lower()

    if re.match(r"^(?:!|/)?(?:размут|разбан|снять\s+варн|-варн|unmute|unban|unwarn)\b", low):
        return None

    p_type = None
    if re.match(r"^(?:!|/|\+)?(?:варн|warn)\b", low):
        p_type = "⚠️ Варн"
    elif re.match(r"^(?:!|/|\+)?(?:мут|mute)\b", low):
        dur_m = re.sub(r"^(?:!|/|\+)?(?:мут|mute)\s*", "", first_line, flags=re.IGNORECASE)
        dur_m = re.sub(r"@\w+", "", dur_m).strip()
        p_type = f"🔇 Мут ({dur_m})" if dur_m else "🔇 Мут"
    elif re.match(r"^(?:!|/|\+)?(?:бан|ban|чс)\b", low):
        p_type = "⛔ Бан"
    elif re.match(r"^(?:!|/|\+)?(?:кик|kick)\b", low):
        p_type = "👢 Кик"

    if not p_type:
        return None

    reason = "Не указана"
    if len(lines) > 1:
        reason = " ".join(lines[1:])
    else:
        r_m = re.search(r"причина\s*[:\-]\s*(.+)", first_line, re.IGNORECASE)
        if r_m:
            reason = r_m.group(1).strip()

    return p_type, reason


async def extract_target_id_from_command(message: Message) -> str | None:
    if message.reply_to_message and message.reply_to_message.from_user:
        if not message.reply_to_message.from_user.is_bot:
            return str(message.reply_to_message.from_user.id)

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


dp = Dispatcher()


def watcher_menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="💬 Выбрать чат (статистика и входы)", callback_data="w_chats")
    kb.button(text="🚪 Общая лента входов/выходов", callback_data="w_events_all")
    kb.button(text="⚖️ Последние наказания", callback_data="w_punish")
    kb.adjust(1)
    return kb.as_markup()


async def safe_edit(message: Message, text: str, reply_markup=None):
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


@dp.message(CommandStart(), F.chat.type == "private")
async def cmd_watcher_start(message: Message, state: FSMContext):
    await state.clear()
    if not await has_access(message.from_user.id):
        await message.answer(
            "🔒 Доступ к панели Надзирателя разрешён только <b>Владельцу</b> и <b>Разработчику</b>.",
            parse_mode="HTML",
        )
        return

    await message.answer(
        "👁 <b>Панель Надзирателя чатов</b>\n\n"
        "Выберите чат, чтобы посмотреть актуальное количество людей/ботов и историю входов/выходов:",
        reply_markup=watcher_menu_kb(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "w_menu")
async def cb_w_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    if not await has_access(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await safe_edit(
        callback.message,
        "👁 <b>Панель Надзирателя чатов</b>\n\nВыберите раздел:",
        reply_markup=watcher_menu_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data == "w_chats")
async def cb_w_chats(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    if not await has_access(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return

    async with pool.acquire() as conn:
        chats = await conn.fetch("SELECT * FROM tracked_chats ORDER BY updated_at DESC;")

    if not chats:
        kb = InlineKeyboardBuilder()
        kb.button(text="🔙 В меню", callback_data="w_menu")
        await safe_edit(
            callback.message,
            "💬 <b>Список чатов пуст</b>\n\n"
            "Добавьте меня администратором в группу и напишите там любое сообщение, чтобы чат появился здесь.",
            reply_markup=kb.as_markup(),
        )
        await callback.answer()
        return

    kb = InlineKeyboardBuilder()
    for c in chats:
        kb.button(
            text=f"📍 {c['title']}",
            callback_data=f"w_chat_card:{c['chat_id']}",
        )
    kb.button(text="🔙 В меню", callback_data="w_menu")
    kb.adjust(1)

    await safe_edit(
        callback.message,
        "💬 <b>Выберите чат для просмотра статистики и истории:</b>",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()

async def build_chat_card(
    bot: Bot, chat_id: int, show_updated_time: bool = False
) -> tuple[str, any]:
    async with pool.acquire() as conn:
        chat_row = await conn.fetchrow(
            "SELECT * FROM tracked_chats WHERE chat_id = $1;", chat_id
        )
        joins_24h = await conn.fetchval(
            "SELECT COUNT(*) FROM chat_events WHERE chat_id = $1 AND event_type = 'join' AND created_at > NOW() - INTERVAL '24 hours';",
            chat_id,
        )
        leaves_24h = await conn.fetchval(
            "SELECT COUNT(*) FROM chat_events WHERE chat_id = $1 AND event_type = 'leave' AND created_at > NOW() - INTERVAL '24 hours';",
            chat_id,
        )

    title = chat_row["title"] if chat_row else f"Чат {chat_id}"
    try:
        chat_obj = await bot.get_chat(chat_id)
        if chat_obj.title:
            title = chat_obj.title

        bot_ids = await sync_chat_info(bot, chat_id, title, verify_members=True)
        total_members = await bot.get_chat_member_count(chat_id)

        bot_names = []
        for bid in sorted(bot_ids):
            try:
                m = await bot.get_chat_member(chat_id, bid)
                uname = f" (@{m.user.username})" if m.user.username else ""
                bot_names.append(f"• {m.user.full_name}{uname}")
            except Exception:
                bot_names.append(f"• ID <code>{bid}</code>")

        bots_count = len(bot_ids)
        humans_count = max(0, total_members - bots_count)
        bots_list_str = "\n".join(bot_names) if bot_names else "• нет"

        prague_tz = ZoneInfo("Europe/Prague")
        now_str = datetime.now(prague_tz).strftime("%H:%M:%S")
        updated_line = f"\n\n🕒 <i>Обновлено: {now_str} (Прага)</i>" if show_updated_time else ""
        
        text = (
            f"📍 <b>Чат: {title}</b>\n"
            f"🆔 ID чата: <code>{chat_id}</code>\n\n"
            f"👥 <b>Всего участников:</b> {total_members}\n"
            f"👤 <b>Живых людей:</b> {humans_count}\n"
            f"🤖 <b>Ботов в чате:</b> {bots_count}\n"
            f"{bots_list_str}\n\n"
            f"⏱ <b>За последние 24 часа:</b>\n"
            f"📥 Вошли: <b>{joins_24h}</b> | 📤 Вышли: <b>{leaves_24h}</b>"
            f"{updated_line}"
        )
    except Exception:
        text = f"📍 <b>Чат: {title}</b>\n\n⚠️ <i>Не удалось получить актуальный счётчик.</i>"

    kb = InlineKeyboardBuilder()
    kb.button(text="🚪 История входов/выходов чата", callback_data=f"w_chat_ev:{chat_id}")
    kb.button(text="🤖 Добавить бота по ID (если без прав)", callback_data=f"w_add_bot:{chat_id}")
    kb.button(text="🔄 Обновить счётчики", callback_data=f"w_chat_refresh:{chat_id}")
    kb.button(text="🔙 К списку чатов", callback_data="w_chats")
    kb.adjust(1)
    return text, kb.as_markup()


@dp.callback_query(F.data.startswith("w_chat_card:"))
async def cb_w_chat_card(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    if not await has_access(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return

    chat_id = int(callback.data.split(":")[1])
    text, markup = await build_chat_card(bot, chat_id, show_updated_time=False)
    await safe_edit(callback.message, text, reply_markup=markup)
    await callback.answer()


@dp.callback_query(F.data.startswith("w_chat_refresh:"))
async def cb_w_chat_refresh(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    if not await has_access(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return

    await callback.answer("⏳ Обновляю данные чата...")
    chat_id = int(callback.data.split(":")[1])
    text, markup = await build_chat_card(bot, chat_id, show_updated_time=True)
    await safe_edit(callback.message, text, reply_markup=markup)


@dp.callback_query(F.data.startswith("w_add_bot:"))
async def cb_w_add_bot(callback: CallbackQuery, state: FSMContext):
    if not await has_access(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    chat_id = int(callback.data.split(":")[1])
    await state.set_state(WatcherStates.waiting_bot_id)
    await state.update_data(target_chat_id=chat_id)

    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data=f"w_chat_card:{chat_id}")
    await safe_edit(
        callback.message,
        "🤖 <b>Добавление бота в учёт чата</b>\n\n"
        "Если в чате есть бот без прав админа (который зашёл раньше Надзирателя и ещё ничего не писал), "
        "отправьте сюда его <b>числовой Telegram ID</b> (например, <code>707693258</code> для Iris).\n\n"
        "<i>Бот автоматически проверит, есть ли этот ID в группе.</i>",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@dp.message(WatcherStates.waiting_bot_id, F.chat.type == "private")
async def proc_add_bot_id(message: Message, bot: Bot, state: FSMContext):
    if not await has_access(message.from_user.id):
        return
    data = await state.get_data()
    chat_id = data.get("target_chat_id")
    raw = (message.text or "").strip()

    if not raw.isdigit():
        await message.answer("⚠️ Введите корректный числовой ID бота (только цифры).")
        return

    bot_id = int(raw)
    try:
        m = await bot.get_chat_member(chat_id, bot_id)
        if not m.user.is_bot:
            await message.answer("⚠️ Этот ID принадлежит обычному пользователю, а не боту.")
            return
        if m.status not in ("member", "administrator", "creator", "restricted"):
            await message.answer("⚠️ Этого бота сейчас нет в данном чате.")
            return

        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE tracked_chats
                SET known_bot_ids = array_append(known_bot_ids, $1)
                WHERE chat_id = $2 AND NOT ($1 = ANY(known_bot_ids));
                """,
                bot_id,
                chat_id,
            )
        await state.clear()
        text, markup = await build_chat_card(bot, chat_id, show_updated_time=True)
        await message.answer(
            f"✅ Бот <b>{m.user.full_name}</b> добавлен в подсчёт!\n\n{text}",
            reply_markup=markup,
            parse_mode="HTML",
        )
    except Exception:
        await message.answer(
            "⚠️ Не удалось найти бота с таким ID в этом чате. Проверьте ID и попробуйте снова."
        )

@dp.callback_query(F.data.startswith("w_chat_ev:"))
async def cb_w_chat_events(callback: CallbackQuery):
    if not await has_access(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return

    chat_id = int(callback.data.split(":")[1])
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM chat_events WHERE chat_id = $1 ORDER BY id DESC LIMIT 30;",
            chat_id,
        )

    if not rows:
        text = "🚪 <b>История входов и выходов этого чата</b>\n\n<i>Событий пока не зафиксировано.</i>"
    else:
        chat_title = rows[0]["chat_title"]
        lines = [f"🚪 <b>Входы и выходы — {chat_title}:</b>\n"]
        for r in rows:
            dt = r["created_at"].strftime("%d.%m %H:%M")
            ev_icon = "📥 Вошёл" if r["event_type"] == "join" else "📤 Вышел"
            kind = "🤖 Бот" if r["is_bot"] else "👤"
            uname = f" (@{r['username']})" if r["username"] else ""
            lines.append(
                f"• <code>[{dt}]</code> {ev_icon} {kind} <b>{r['full_name']}</b>{uname} [<code>{r['user_id']}</code>]"
            )
        text = "\n".join(lines)

    kb = InlineKeyboardBuilder()
    if rows:
        kb.button(text="🧹 Очистить историю чата", callback_data=f"w_clr_ev:{chat_id}")
    kb.button(text="🔙 Назад к статистике чата", callback_data=f"w_chat_card:{chat_id}")
    kb.adjust(1)

    await safe_edit(callback.message, text[:4000], reply_markup=kb.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("w_clr_ev:"))
async def cb_w_clear_chat_events(callback: CallbackQuery):
    if not await has_access(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    chat_id = int(callback.data.split(":")[1])
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM chat_events WHERE chat_id = $1;", chat_id)
    await callback.answer("История этого чата очищена!")
    await cb_w_chat_events(callback)


@dp.callback_query(F.data == "w_events_all")
async def cb_w_events_all(callback: CallbackQuery):
    if not await has_access(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM chat_events ORDER BY id DESC LIMIT 30;")
    if not rows:
        text = "🚪 <b>Общая лента входов и выходов</b>\n\n<i>Пока пусто.</i>"
    else:
        lines = ["🚪 <b>Последние 30 событий по всем чатам:</b>\n"]
        for r in rows:
            dt = r["created_at"].strftime("%d.%m %H:%M")
            ev_icon = "📥" if r["event_type"] == "join" else "📤"
            kind = "🤖" if r["is_bot"] else "👤"
            lines.append(
                f"• <code>[{dt}]</code> {ev_icon}{kind} <b>{r['full_name']}</b> — 📍 <i>{r['chat_title']}</i>"
            )
        text = "\n".join(lines)
    kb = InlineKeyboardBuilder()
    kb.button(text="🔙 В меню", callback_data="w_menu")
    await safe_edit(callback.message, text[:4000], reply_markup=kb.as_markup())
    await callback.answer()


@dp.callback_query(F.data == "w_punish")
async def cb_w_punish(callback: CallbackQuery):
    if not await has_access(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM punishments ORDER BY id DESC LIMIT 20;")
    if not rows:
        text = "⚖️ <b>Последние наказания</b>\n\n<i>Записей пока нет.</i>"
    else:
        lines = ["⚖️ <b>Последние 20 наказаний:</b>\n"]
        for r in rows:
            dt = r["created_at"].strftime("%d.%m %H:%M")
            lines.append(
                f"• <code>[{dt}]</code> ID <code>{r['target_tg_id']}</code> | "
                f"<b>{r['punish_type']}</b> (📍 {r['chat_title']})\n   └ <i>{r['details']}</i>"
            )
        text = "\n".join(lines)
    kb = InlineKeyboardBuilder()
    kb.button(text="🔙 В меню", callback_data="w_menu")
    await safe_edit(callback.message, text[:4000], reply_markup=kb.as_markup())
    await callback.answer()


async def record_member_event(
    bot: Bot, chat_id: int, chat_name: str, user, event_type: str
):
    if not pool or not user:
        return
    async with pool.acquire() as conn:
        dup = await conn.fetchval(
            """
            SELECT id FROM chat_events
            WHERE chat_id = $1 AND user_id = $2 AND event_type = $3
              AND created_at > NOW() - INTERVAL '3 seconds'
            LIMIT 1;
            """,
            chat_id,
            user.id,
            event_type,
        )
        if not dup:
            await conn.execute(
                """
                INSERT INTO chat_events (chat_id, chat_title, user_id, full_name, username, is_bot, event_type)
                VALUES ($1, $2, $3, $4, $5, $6, $7);
                """,
                chat_id,
                chat_name,
                user.id,
                user.full_name,
                user.username,
                user.is_bot,
                event_type,
            )
    await sync_chat_info(bot, chat_id, chat_name)


@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: Message, bot: Bot):
    chat_name = message.chat.title or f"Чат {message.chat.id}"

    if message.new_chat_members:
        for member in message.new_chat_members:
            await record_member_event(bot, message.chat.id, chat_name, member, "join")
        return

    if message.left_chat_member:
        await record_member_event(
            bot, message.chat.id, chat_name, message.left_chat_member, "leave"
        )
        return

    if message.from_user and message.from_user.is_bot and pool:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO tracked_chats (chat_id, title, known_bot_ids, updated_at)
                VALUES ($1, $2, ARRAY[$3::BIGINT], NOW())
                ON CONFLICT (chat_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    known_bot_ids = CASE
                        WHEN NOT ($3 = ANY(tracked_chats.known_bot_ids))
                        THEN array_append(tracked_chats.known_bot_ids, $3)
                        ELSE tracked_chats.known_bot_ids
                    END,
                    updated_at = NOW();
                """,
                message.chat.id,
                chat_name,
                message.from_user.id,
            )

    await sync_chat_info(bot, message.chat.id, chat_name)

    if not message.from_user or message.from_user.is_bot or not message.text:
        return

    parsed = parse_mod_command(message.text)
    if not parsed:
        return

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

    details = f"Причина: {reason} | Выдал: {message.from_user.full_name}"
    await save_punishment_if_form_exists(target_id, p_type, details, chat_name)


@dp.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated, bot: Bot):
    chat_id = event.chat.id
    chat_name = event.chat.title or f"Чат {chat_id}"
    new_st = event.new_chat_member.status
    if new_st in ("member", "administrator", "creator"):
        await sync_chat_info(bot, chat_id, chat_name)


@dp.chat_member()
async def on_chat_member_update(event: ChatMemberUpdated, bot: Bot):
    chat_id = event.chat.id
    chat_name = event.chat.title or f"Чат {chat_id}"
    old_st = event.old_chat_member.status
    new_st = event.new_chat_member.status
    target_user = event.new_chat_member.user

    was_in = old_st in ("member", "administrator", "creator", "restricted")
    is_in = new_st in ("member", "administrator", "creator", "restricted")

    if not was_in and is_in:
        await record_member_event(bot, chat_id, chat_name, target_user, "join")
    elif was_in and not is_in:
        await record_member_event(bot, chat_id, chat_name, target_user, "leave")
    else:
        await sync_chat_info(bot, chat_id, chat_name)

    if target_user.is_bot or (event.from_user and event.from_user.is_bot):
        return

    actor = event.from_user.full_name if event.from_user else "Администратор"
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
    await init_watcher_tables()

    bot = Bot(token=BOT_TOKEN)
    logging.info("Надзиратель с панелью чатов запущен!")
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(
            bot,
            allowed_updates=["message", "chat_member", "my_chat_member", "callback_query"],
        )
    finally:
        await pool.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
